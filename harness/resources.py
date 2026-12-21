"""What a sandbox may use, for the agent's instructions: its memory limit, and its CPUs.

A sandbox's processes share a memory limit (a pod's, a container's), and one that goes over it is killed, with
what was running beside it: a build that runs as many jobs as the machine has CPUs can get there on its own. The
agent is told the limit, so it can keep its builds and tests within it (fewer parallel jobs, one build at a
time) rather than learning it by being killed.

The limit is read inside the sandbox, from its cgroup (v2's memory.max and cpu.max, or v1's), which is what the
kernel holds it to whatever kind of target it is. A sandbox with no limit of its own (a plain host, this
machine) gets no note. It is read once per sandbox, for the lead, its delegates and a job alike.
"""

from __future__ import annotations

import re
from typing import Any

from .exec_target import LocalTarget

# memory|cpu.max (v2: "QUOTA PERIOD" or "max PERIOD")|v1 quota|v1 period|the machine's CPUs
PROBE = (
    "m=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null); "
    "c=$(cat /sys/fs/cgroup/cpu.max 2>/dev/null); "
    "q=$(cat /sys/fs/cgroup/cpu/cpu.cfs_quota_us 2>/dev/null); p=$(cat /sys/fs/cgroup/cpu/cpu.cfs_period_us 2>/dev/null); "
    "t=$(awk '/^MemTotal:/ {print $2 * 1024}' /proc/meminfo 2>/dev/null); n=$(nproc 2>/dev/null); "
    'echo "$m|$c|$q|$p|$t|$n"'
)
NOTE = ("Resources: this sandbox may use at most {memory} of memory{cpus}. A process that goes over the memory is "
        "killed, and the sandbox's other processes may go with it, so keep what runs at once within that: give "
        "builds and test runners fewer parallel jobs (CARGO_BUILD_JOBS, make -j, a test runner's workers) when they "
        "use a lot of memory, and run one heavy build at a time.")
# Read once per sandbox: the lead's prompt, its delegates', a job's.
_seen: dict[str, str] = {}


def note(target: Any) -> str:
    """The line for the agent's instructions, or "" when the sandbox has no memory limit of its own (or it
    could not be read)."""
    if isinstance(target, LocalTarget) or not hasattr(target, "run_shell"):
        return ""
    where = target.describe()
    if where not in _seen:
        try:
            found = target.run_shell(PROBE, check=False, cwd="/")
            memory, cpus = limits(found.stdout.strip()) if found.returncode == 0 else ("", "")
        except Exception:  # noqa: BLE001 -- a note the agent goes without, never a failed run
            memory, cpus = "", ""
        _seen[where] = NOTE.format(memory=memory, cpus=f" and {cpus}" if cpus else "") if memory else ""
        if memory:
            print(f"The agent is told the sandbox's limits: {memory} of memory" + (f", {cpus}." if cpus else "."))
    return _seen[where]


# Rust without rustup (the sandbox image's: Fedora's rustc and cargo): its version and installed targets.
TOOLCHAIN_PROBE = ('command -v rustc >/dev/null 2>&1 && ! command -v rustup >/dev/null 2>&1 && '
                   'rustc --version && ls "$(rustc --print sysroot)/lib/rustlib" && '
                   '{ grep -qs cc-mold /.cargo/config.toml && echo "LINKER mold" || true; }')
TOOLCHAIN_NOTE = ("Rust here is the system's ({version}), with the targets {targets}. There is no rustup, so a "
                  "rust-toolchain.toml is not applied and no other toolchain or target can be installed: build with "
                  "this one. If the repo pins another, don't try to install it or work around it: record it (a "
                  "blocker or a decision) and carry on with this one.")
MOLD_NOTE = (" It links with mold, set outside the repo (/.cargo/config.toml): don't add a linker setting to the repo "
             "for it, since CI and other machines may not have mold.")
TRIPLE = re.compile(r"[a-z0-9_]+-[a-z0-9_]+-[a-z0-9_.-]+")
_toolchains: dict[str, str] = {}


def toolchain_note(target: Any) -> str:
    """The line for the agent's instructions when the sandbox has Rust without rustup, or ""."""
    if isinstance(target, LocalTarget) or not hasattr(target, "run_shell"):
        return ""
    where = target.describe()
    if where not in _toolchains:
        try:
            found = target.run_shell(TOOLCHAIN_PROBE, check=False, cwd="/")
            text = found.stdout.strip().splitlines() if found.returncode == 0 else []
        except Exception:  # noqa: BLE001 -- a note the agent goes without, never a failed run
            text = []
        version = text[0].strip() if text else ""
        # lib/rustlib holds a directory per target triple, and files and directories of its own (etc, src,
        # components, manifest-*, rust-installer-version).
        targets = [name.strip() for name in text[1:] if TRIPLE.fullmatch(name.strip())
                   and not name.strip().startswith(("manifest-", "rust-installer"))]
        mold = MOLD_NOTE if "LINKER mold" in (name.strip() for name in text) else ""
        _toolchains[where] = TOOLCHAIN_NOTE.format(version=version, targets=", ".join(targets) or "of its host") \
            + mold if version else ""
    return _toolchains[where]


# Flutter without the Android SDK (the Flutter sandbox image's): android-sdk-install puts it in $ANDROID_HOME.
ANDROID_PROBE = ('command -v android-sdk-install >/dev/null 2>&1 && command -v flutter >/dev/null 2>&1 && '
                 'echo "ANDROID_HOME $ANDROID_HOME" && '
                 'sed -n \'s/.*"frameworkVersion": *"\\([^"]*\\)".*/FLUTTER \\1/p\' '
                 '"$(dirname "$(command -v flutter)")/cache/flutter.version.json"')
ANDROID_NOTE = ("Flutter {version} is here, with a JDK, but not the Android SDK: its license keeps it out of the image. "
                "Before an Android build (flutter build apk, flutter run, flutter doctor), run `android-sdk-install`: "
                "it installs the packages this Flutter builds with into {home}, which outlasts this sandbox when it is "
                "on the cache volume, and returns at once when they are already there. It downloads from "
                "dl.google.com; if that is refused, record it as a blocker rather than installing the SDK some other "
                "way. There is no Xcode here: iOS builds and checks can't run, so record them as not run.")
_android: dict[str, str] = {}


def android_note(target: Any) -> str:
    """The line for the agent's instructions when the sandbox has Flutter and android-sdk-install, or ""."""
    if isinstance(target, LocalTarget) or not hasattr(target, "run_shell"):
        return ""
    where = target.describe()
    if where not in _android:
        try:
            found = target.run_shell(ANDROID_PROBE, check=False, cwd="/")
            lines = found.stdout.splitlines() if found.returncode == 0 else []
        except Exception:  # noqa: BLE001 -- a note the agent goes without, never a failed run
            lines = []
        said = dict(line.strip().partition(" ")[::2] for line in lines if line.strip())
        home = said.get("ANDROID_HOME", "").strip()
        _android[where] = ANDROID_NOTE.format(version=said.get("FLUTTER", "").strip() or "(its version unread)",
                                              home=f"$ANDROID_HOME ({home})" if home else "$ANDROID_HOME") \
            if "ANDROID_HOME" in said else ""
    return _android[where]


SHOTS_PROBE = "command -v web-shot >/dev/null 2>&1 && command -v window-shot >/dev/null 2>&1 && echo SHOTS"
SHOTS_NOTE = ("To see what a program draws, this sandbox has screenshot tools. `web-shot` loads a page, or serves a built "
              "web app's directory (dist/), in headless Chromium, saves a screenshot and prints whether WebGL2 works, "
              "the console's messages and the page's uncaught errors (a WASM panic shows there). `window-shot -- "
              "COMMAND` runs a native program on a virtual display and saves a screenshot of it (with `--until-exit`, "
              "for a program that saves its own screenshot and exits: it waits for that, and exits with the "
              "program's status). Both send input first "
              "if asked (`--step tap:X,Y`, `key:NAME`, `wait:SECONDS`, `shot:FILE`); `--help` says more. For a game, "
              "input it replays and screenshots it takes itself (a debug flag, a replay file) are steadier than input "
              "sent from outside. Rendering here is in software, with no GPU: what is drawn is right, but frame rates "
              "and timings measured here say nothing about a real device, so don't tune performance by them.")
SEE_NOTE = " The screenshots are PNG files: open one with {tool} to look at it."
UNSEEN_NOTE = " You can't view images here: go by the tools' exit status and what they print."
_shots: dict[str, bool] = {}


def shots_note(target: Any, *, see: str) -> str:
    """The line for the agent's instructions when the sandbox has web-shot and window-shot, or "". `see`: the tool
    the agent looks at an image file with (Claude Code's Read, the Strands engine's view_image), or "" for none."""
    if isinstance(target, LocalTarget) or not hasattr(target, "run_shell"):
        return ""
    where = target.describe()
    if where not in _shots:
        try:
            found = target.run_shell(SHOTS_PROBE, check=False, cwd="/")
            _shots[where] = found.returncode == 0 and "SHOTS" in found.stdout
        except Exception:  # noqa: BLE001 -- a note the agent goes without, never a failed run
            _shots[where] = False
    return SHOTS_NOTE + (SEE_NOTE.format(tool=see) if see else UNSEEN_NOTE) if _shots[where] else ""


CACHE_NOTE = """Builds here keep their output between bursts: {settings} {are} set for you, on a volume \
that outlives this sandbox. Don't set {them} to anything else, in a command or in the task document: a build \
anywhere else starts from nothing in every burst, and a large one takes many minutes each time."""

# The settings build_cache sets (cli._build_cache), in the order they are named.
CACHED = ("CARGO_HOME", "CARGO_TARGET_DIR")


def cache_note(target: Any) -> str:
    """The line for the agent's instructions when its builds are cached (build_cache), or ""."""
    env = dict(getattr(target, "env", ()) or ())
    found = [f"{name}={env[name]}" for name in CACHED if env.get(name)]
    if not found:
        return ""
    return CACHE_NOTE.format(settings=" and ".join(found), are="are" if len(found) > 1 else "is",
                             them="them" if len(found) > 1 else "it")


def limits(probe: str) -> tuple[str, str]:
    """From PROBE's output: the memory limit ("8Gi"), "" for none of its own; and its CPUs ("6 CPUs"), or ""."""
    parts = (probe.split("|") + [""] * 6)[:6]
    memory, cpu_max, quota, period, total, cpus = (part.strip() for part in parts)
    if not memory.isdigit():
        return "", ""  # "max", or nothing: no limit of its own
    limit = int(memory)
    if total.isdigit() and limit >= int(total):
        return "", ""  # v1's "unlimited" is a huge number, and a limit above the machine is none
    count = _cpus(cpu_max, quota, period) or (int(cpus) if cpus.isdigit() else 0)
    return size(limit), f"{_number(count)} CPU{'s' if count != 1 else ''}" if count else ""


def _cpus(cpu_max: str, quota: str, period: str) -> float:
    """The CPUs a cgroup's quota allows, or 0 for none."""
    if cpu_max:
        quota, _, period = cpu_max.partition(" ")
    try:
        allowed, every = int(quota), int(period)
    except ValueError:
        return 0
    return allowed / every if allowed > 0 and every > 0 else 0


def _number(value: float) -> str:
    return str(int(value)) if value == int(value) else f"{value:.1f}"


def size(count: int) -> str:
    for unit, scale in (("Gi", 2**30), ("Mi", 2**20)):
        if count >= scale:
            value = count / scale
            return f"{value:.0f}{unit}" if value == int(value) or value >= 10 else f"{value:.1f}{unit}"
    return f"{count} bytes"
