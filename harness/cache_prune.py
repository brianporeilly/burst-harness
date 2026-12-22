"""Keeping the build cache (build_cache) from filling its volume: run at the start of each burst, in the sandbox,
by its python3, this file's source sent on stdin (cli._build_cache). So it imports nothing of the harness.

  python3 - ROOT KEY DAYS MAX_GB [TOTAL_GB]

What fills it is cargo's output in ROOT/target/<repo>: each time a crate is built with something changed (its
features, its dependencies, the workspace's code for its tests and binaries) cargo writes the crate again under a
new hash, and never removes the old one. A game's test binaries are a gigabyte each. Cargo has two layouts for a
profile's directory (`debug/`, `wasm32-unknown-unknown/release/`...), and a unit is a crate's output under one hash:

- the old one: its files in `deps/` and its `.fingerprint/` entry, sharing a name and a hash;
- the new one (cargo 1.100's build-dir): the directory `build/NAME/HASH/`, its `fingerprint/` and its `out/`.

A crate's incremental-compilation directory, `incremental/NAME-HASH`, is a unit of its own too. For KEY's target
directory:

- a unit is removed when it was last built more than DAYS days ago and the same crate (the same target of it, in
  the new layout) has been built since under another hash;
- then, if the directory is still over MAX_GB, the units built longest ago are removed until it is under;
- any other repo's target directory nothing has been built in for STALE_DAYS days is removed whole;
- and if the target directories together are still over TOTAL_GB, the units built longest ago in any of them that
  are not being built are removed until they are under.

A unit removed that a build still wanted is built again by cargo (its output is missing, so it is out of date):
pruning costs time, never a broken build. Cargo locks a target directory while it builds, so a directory is
pruned only with its locks taken (without waiting: one a build holds is left for the next burst), and a build
that starts meanwhile waits for them."""

import fcntl
import os
import re
import shutil
import sys
import time

# The files cargo locks a profile's directory with (`debug/`, `wasm32-unknown-unknown/release/`...).
LOCKS = (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock")
# A unit's file or directory: libNAME-HASH.rlib, NAME-HASH.d, NAME-HASH (a test or a binary), .fingerprint/NAME-HASH.
UNIT = re.compile(r"^(?:lib)?(?P<name>.+)-(?P<hash>[0-9a-f]{16})(?:\.[^-]*)?$")
# A crate's incremental-compilation directory: NAME-HASH, the hash in base 36.
INCREMENTAL = re.compile(r"^(?P<name>.+)-(?P<hash>[0-9a-z]{10,16})$")
# The new layout's unit: build/NAME/HASH/.
HASH = re.compile(r"^[0-9a-f]{16}$")
# A profile's directories that are cargo's output, not more profiles: not looked into for locks or profiles.
OUTPUT = {"deps", "build", ".fingerprint", "incremental", "examples", "out"}
STALE_DAYS = 30
DAY = 86400
GB = 1 << 30


def new_layout(profile):
    """Whether a profile directory has the new layout's units: `build/NAME/HASH/fingerprint`."""
    try:
        crates = list(os.scandir(os.path.join(profile, "build")))
    except OSError:
        return False
    for crate in crates:
        try:
            if crate.is_dir() and any(HASH.match(unit.name) and os.path.isdir(os.path.join(unit.path, "fingerprint"))
                                      for unit in os.scandir(crate.path)):
                return True
        except OSError:
            continue
    return False


def profiles(top):
    """The profile directories under a target directory: those holding a `.fingerprint`, or the new layout's units."""
    found = []
    for path, dirs, _ in os.walk(top):
        if ".fingerprint" in dirs or ("build" in dirs and new_layout(path)):
            found.append(path)
        dirs[:] = [name for name in dirs if name not in OUTPUT]
    return found


def lock(top):
    """Every cargo lock under TOP, taken without waiting: the open files, or None when a build holds one."""
    held = []
    for path, dirs, files in os.walk(top):
        dirs[:] = [name for name in dirs if name not in OUTPUT]
        for name in files:
            if name not in LOCKS:
                continue
            fd = os.open(os.path.join(path, name), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                unlock(held)
                return None
            held.append(fd)
    return held


def unlock(held):
    for fd in held:
        os.close(fd)


def size(path):
    """Bytes on disk under PATH, a file hard-linked twice (cargo links a profile's outputs from `deps/`) once."""
    seen, total = set(), 0
    for where, _, files in os.walk(path):
        for name in files:
            try:
                st = os.lstat(os.path.join(where, name))
            except OSError:
                continue
            if (st.st_dev, st.st_ino) not in seen:
                seen.add((st.st_dev, st.st_ino))
                total += st.st_blocks * 512
    return total


def on_disk(path):
    try:
        return os.lstat(path).st_blocks * 512
    except OSError:
        return 0


def built_at(path):
    """When a unit's path was last built: its own mtime, or for a directory the newest of it and its entries."""
    when = os.lstat(path).st_mtime
    if os.path.isdir(path) and not os.path.islink(path):
        for entry in os.scandir(path):
            when = max(when, entry.stat(follow_symlinks=False).st_mtime)
    return when


def target_of(fingerprint):
    """The target a new-layout unit builds, from its fingerprint's file named for it (`lib-NAME.json`,
    `test-integration-test-NAME.json`...): one crate's library, tests and build script are not each other's builds."""
    try:
        return ",".join(sorted(name for name in os.listdir(fingerprint) if name.endswith(".json")))
    except OSError:
        return ""


def units(profile):
    """A profile's units: {(crate, hash): (when last built, [paths])}, `crate` the name a newer build of it has."""
    found = {}

    def add(crate, hash_, path, built_from=None):
        try:
            built = built_at(built_from or path)
        except OSError:
            return
        when, paths = found.get((crate, hash_), (0.0, []))
        found[(crate, hash_)] = (max(when, built), paths + [path])

    for sub in ("deps", ".fingerprint"):
        try:
            entries = list(os.scandir(os.path.join(profile, sub)))
        except OSError:
            continue
        for entry in entries:
            if match := UNIT.match(entry.name):
                add(match["name"], match["hash"], entry.path)
    try:
        crates = [entry for entry in os.scandir(os.path.join(profile, "build")) if entry.is_dir()]
    except OSError:
        crates = []
    for crate in crates:
        try:
            hashes = [entry for entry in os.scandir(crate.path) if HASH.match(entry.name) and entry.is_dir()]
        except OSError:
            continue
        for unit in hashes:
            fingerprint = os.path.join(unit.path, "fingerprint")
            if os.path.isdir(fingerprint):
                add(f"{crate.name}/{target_of(fingerprint)}", unit.name, unit.path, fingerprint)
    try:
        entries = list(os.scandir(os.path.join(profile, "incremental")))
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_dir() and (match := INCREMENTAL.match(entry.name)):
            add(f"incremental/{match['name']}", match["hash"], entry.path)
    return found


def unit_size(paths):
    return sum(size(path) if os.path.isdir(path) and not os.path.islink(path) else on_disk(path) for path in paths)


def remove(paths):
    for path in paths:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass


def superseded(found, now, days):
    """The units built more than DAYS ago whose crate has been built since under another hash."""
    newest = {}
    for (name, _), (when, _) in found.items():
        newest[name] = max(newest.get(name, 0.0), when)
    return [key for key, (when, _) in found.items() if when < now - days * DAY and when < newest[key[0]]]


def prune(top, now, days, max_bytes):
    """Prune one repo's target directory (its locks held): the bytes it had, and has."""
    before, left = size(top), []
    for profile in profiles(top):
        its = units(profile)
        for key in superseded(its, now, days):
            remove(its.pop(key)[1])
        left += its.values()
    after = size(top)
    for _, paths in sorted(left, key=lambda unit: unit[0]):  # over the cap: those built longest ago first
        if after <= max_bytes:
            break
        after -= unit_size(paths)
        remove(paths)
    return before, size(top)


def newest_build(top):
    """When anything was last built in a target directory: its newest unit, or without any, the directory's mtime."""
    when = 0.0
    for profile in profiles(top):
        for built, _ in units(profile).values():
            when = max(when, built)
    return when or os.stat(top).st_mtime


def shrink(targets, total_bytes):
    """Remove the units built longest ago in any target directory not being built, until they are all under
    TOTAL_BYTES together: the bytes removed."""
    total, held, left = 0, [], []
    try:
        for other in sorted(os.listdir(targets)):
            top = os.path.join(targets, other)
            if not os.path.isdir(top):
                continue
            total += size(top)
            if (locks := lock(top)) is None:
                continue
            held.append(locks)
            for profile in profiles(top):
                left += units(profile).values()
        removed = 0
        for _, paths in sorted(left, key=lambda unit: unit[0]):
            if total - removed <= total_bytes:
                break
            removed += unit_size(paths)
            remove(paths)
        return removed
    finally:
        for locks in held:
            unlock(locks)


def main(root, key, days, max_gb, total_gb=0, now=None):
    now = time.time() if now is None else now
    targets = os.path.join(root, "target")
    said = []
    mine = os.path.join(targets, key)
    if os.path.isdir(mine):
        if (held := lock(mine)) is None:
            said.append(f"{key} is being built in another sandbox: not pruned this time.")
        else:
            try:
                before, after = prune(mine, now, days, max_gb * GB)
            finally:
                unlock(held)
            if after < before:
                said.append(f"removed {(before - after) / GB:.1f}G of old build output from {key}, "
                            f"which has {after / GB:.1f}G (at most {max_gb}G).")
    for other in sorted(os.listdir(targets)) if os.path.isdir(targets) else ():
        top = os.path.join(targets, other)
        if other == key or not os.path.isdir(top) or newest_build(top) > now - STALE_DAYS * DAY:
            continue
        if (held := lock(top)) is None:
            continue
        try:
            gone = size(top)
            shutil.rmtree(top, ignore_errors=True)
        finally:
            unlock(held)
        said.append(f"removed {other} ({gone / GB:.1f}G), where nothing was built in {STALE_DAYS} days.")
    if total_gb > 0 and os.path.isdir(targets) and (removed := shrink(targets, total_gb * GB)):
        said.append(f"removed {removed / GB:.1f}G built longest ago, to keep the build cache under {total_gb}G.")
    for line in said:
        print(f"Build cache: {line}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]) if len(sys.argv) > 5 else 0)
