"""What a run used of its sandbox, for `metrics.sandbox`: whether its limits fit, and whether the machine under it kept up.

  memory_limit           the sandbox's memory limit, in bytes; None when it has none
  memory_peak            the most its processes held at once, in bytes: anonymous and shared memory, sampled every
                         SAMPLE_SECONDS, so a shorter spike can be missed. The file cache is left out, which the
                         kernel's own memory.peak counts: it is given back when memory runs short, and a build's
                         fills any limit. When something was killed for memory, the limit, which it reached
  out_of_memory          whether something in it was killed for memory
  cpu_seconds            CPU time used, all cores together
  cpu_throttled_seconds  time held back by the CPU limit
  memory_wait_seconds    time in which all its running work was stalled on memory, and
  io_wait_seconds        on disk (the kernel's pressure figures, `full`)
  disk_read_bytes, disk_written_bytes   what reached a disk of its machine's (a network filesystem's isn't counted)

All of it is read inside the sandbox, from its cgroup (v2). `metrics.sandbox` is None on this machine, on a plain
host, and wherever that can't be read. The counters are the run's own, end less start; a sandbox that restarted in
between lost them, so they are None then, rather than what was counted since.
"""

from __future__ import annotations

import secrets
import shlex
import time
from typing import Any

from .exec_target import LocalTarget

SAMPLE_SECONDS = 5
SAMPLES_MOST = 24 * 3600 // SAMPLE_SECONDS  # the sampler of a driver that died ends by itself
OUT_OF_MEMORY = "ran out of memory"  # how ExecTarget.why_killed says it

# Lines of "NAME VALUE". `started` is when the container's first process started: another one, another container.
# A machine's own cgroup, the root, has no memory.max, so a plain host answers nothing.
READ = r"""cd /sys/fs/cgroup 2>/dev/null && [ -f memory.max ] && {
echo "started $(sed 's/.*) //' /proc/1/stat | cut -d' ' -f20)"
echo "limit $(cat memory.max)"
awk '$1 == "oom_kill" {print "oom_kill", $2}' memory.events
awk '$1 == "usage_usec" {print "cpu", $2} $1 == "throttled_usec" {print "throttled", $2}' cpu.stat
awk '$1 == "full" {sub("total=", "", $5); print "memory_wait", $5}' memory.pressure
awk '$1 == "full" {sub("total=", "", $5); print "io_wait", $5}' io.pressure
awk '{for (i = 2; i <= NF; i++) {split($i, p, "="); if (p[1] == "rbytes") r += p[2]; if (p[1] == "wbytes") w += p[2]}}
     END {printf "read %.0f\nwritten %.0f\n", r, w}' io.stat
true; } 2>/dev/null"""

# The largest anon + shmem so far, in $1; it ends when the file goes.
SAMPLER = r"""peak=0; n=0
while [ "$n" -lt "$2" ] && [ -f "$1" ]; do
  now=0
  while read -r key value; do case "$key" in anon|shmem) now=$((now + value));; esac; done < /sys/fs/cgroup/memory.stat
  if [ "$now" -gt "$peak" ]; then peak=$now; echo "$peak" > "$1"; fi
  n=$((n + 1)); sleep "$3"
done"""

COUNTERS = {"cpu_seconds": "cpu", "cpu_throttled_seconds": "throttled", "memory_wait_seconds": "memory_wait",
            "io_wait_seconds": "io_wait"}
BYTES = {"disk_read_bytes": "read", "disk_written_bytes": "written"}


class Meter:
    """One run's use of its sandbox, from `start` to `stop`. Neither ever fails the run."""

    def __init__(self, target: Any) -> None:
        self.target = target
        self.file = f"/tmp/burst-harness-usage-{secrets.token_hex(6)}"
        self.before: dict[str, int] = {}
        self.since = time.time()

    def start(self) -> "Meter":
        if isinstance(self.target, LocalTarget):
            return self
        file = shlex.quote(self.file)
        self.before = self._read(
            f"{READ} && {{ : > {file}; sh -c {shlex.quote(SAMPLER)} sampler {file} {SAMPLES_MOST} {SAMPLE_SECONDS} "
            f"</dev/null >/dev/null 2>&1 & echo $! > {file}.pid; }}")
        return self

    def stop(self) -> dict[str, Any] | None:
        """`metrics.sandbox`. Call it before the sandbox is released."""
        if not self.before:
            return None
        file = shlex.quote(self.file)
        after = self._read(f"{READ}; echo \"peak $(cat {file} 2>/dev/null)\"; "
                           f"kill \"$(cat {file}.pid 2>/dev/null)\" 2>/dev/null; rm -f {file} {file}.pid")
        limit = self.before.get("limit")
        if not after.get("started") or after["started"] != self.before.get("started"):
            killed = self._ran_out()
            return {"memory_limit": limit, "memory_peak": limit if killed else None, "out_of_memory": killed,
                    **dict.fromkeys((*COUNTERS, *BYTES))}
        used = {name: after[name] - self.before[name] for name in after if name in self.before}
        killed = used["oom_kill"] > 0 if "oom_kill" in used else None
        return {"memory_limit": limit, "memory_peak": limit if killed and limit else after.get("peak"),
                "out_of_memory": killed,
                **{key: round(used[name] / 1e6, 1) if name in used else None for key, name in COUNTERS.items()},
                **{key: used.get(name) for key, name in BYTES.items()}}

    def _ran_out(self) -> bool | None:
        """Whether a sandbox that restarted, or is gone, ran out of memory; None when that can't be asked."""
        try:
            return OUT_OF_MEMORY in self.target.why_killed(self.since)
        except Exception:  # noqa: BLE001 -- a number the metrics go without
            return None

    def _read(self, command: str) -> dict[str, int]:
        """The numbers `command` prints, by name: those that aren't one (no limit is "max") left out."""
        try:
            found = self.target.run_shell(command, check=False, cwd="/")
        except Exception:  # noqa: BLE001 -- as above
            return {}
        pairs = (line.split() for line in found.stdout.splitlines())
        return {pair[0]: int(pair[1]) for pair in pairs if len(pair) == 2 and pair[1].isdigit()}
