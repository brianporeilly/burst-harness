"""What a run used of its sandbox (harness/usage.py)."""

import subprocess
from pathlib import Path

import pytest

from harness import metrics, usage
from harness.exec_target import CommandResult, LocalTarget

GI = 2**30
BEFORE = f"""started 100
limit {8 * GI}
oom_kill 1
cpu 5000000
throttled 0
memory_wait 0
io_wait 1000000
read 10
written 20
"""
AFTER = f"""started 100
limit {8 * GI}
oom_kill 1
cpu 65000000
throttled 2500000
memory_wait 40000
io_wait 31000000
read 110
written 1020
peak {6 * GI}
"""


class Sandbox:
    """A target whose shell gives these answers in turn (an exception is raised)."""

    repo = "/workspace"

    def __init__(self, *answers, why=""):
        self.answers, self.why, self.commands = list(answers), why, []

    def run_shell(self, command, **kwargs):
        self.commands.append(command)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return CommandResult(0, answer, "")

    def why_killed(self, since):
        return self.why


def _used(*answers, **kwargs):
    return usage.Meter(Sandbox(*answers, **kwargs)).start().stop()


def test_the_counters_are_the_runs_own_and_the_peak_is_what_was_sampled():
    assert _used(BEFORE, AFTER) == {
        "memory_limit": 8 * GI, "memory_peak": 6 * GI, "out_of_memory": False, "cpu_seconds": 60.0,
        "cpu_throttled_seconds": 2.5, "memory_wait_seconds": 0.0, "io_wait_seconds": 30.0,
        "disk_read_bytes": 100, "disk_written_bytes": 1000}


def test_a_process_killed_for_memory_in_a_sandbox_that_lived_on():
    used = _used(BEFORE, AFTER.replace("oom_kill 1", "oom_kill 2"))
    assert used["out_of_memory"] is True and used["cpu_seconds"] == 60.0
    assert used["memory_peak"] == 8 * GI  # it got there between two samples


@pytest.mark.parametrize("after", [AFTER.replace("started 100", "started 900"), "peak \n", OSError("gone")])
def test_a_sandbox_that_restarted_or_went_lost_its_counters(after):
    killed = _used(BEFORE, after, why="pod x ran out of memory: its container was killed")
    assert killed["out_of_memory"] is True and killed["memory_peak"] == killed["memory_limit"] == 8 * GI
    assert all(killed[key] is None for key in (*usage.COUNTERS, *usage.BYTES))
    other = _used(BEFORE, after, why="pod x was evicted")
    assert other["out_of_memory"] is False and other["memory_peak"] is None


def test_what_cannot_be_read_is_null_and_no_limit_is_none():
    bare = _used("started 100\nlimit max\ncpu 0\n", "started 100\nlimit max\ncpu 1000000\npeak \n")
    assert bare == {**dict.fromkeys(bare), "cpu_seconds": 1.0}


def test_nothing_is_said_of_this_machine_a_plain_host_or_a_sandbox_that_cannot_be_asked():
    assert usage.Meter(LocalTarget(repo="/tmp")).start().stop() is None
    host = Sandbox("")
    assert usage.Meter(host).start().stop() is None and len(host.commands) == 1
    assert _used(OSError("gone")) is None


def test_why_killed_says_it_in_the_words_looked_for():
    from harness.exec_target import oom_killed

    pod = {"status": {"containerStatuses": [{"name": "a", "lastState": {"terminated": {
        "reason": "OOMKilled", "finishedAt": "2026-01-02T00:00:00Z"}}}]}, "spec": {"containers": [{"name": "a"}]}}
    assert usage.OUT_OF_MEMORY in oom_killed(pod, None, 0, "pod x")


def test_metrics_carry_it():
    assert metrics.burst(None, {}, seconds=1, fixups=0, handoffs=0)["sandbox"] is None
    assert metrics.burst(None, {}, seconds=1, fixups=0, handoffs=0, sandbox={"cpu_seconds": 1})["sandbox"] == {
        "cpu_seconds": 1}


def test_the_sampler_keeps_the_most_and_ends_when_its_file_goes(tmp_path):
    stat, kept = tmp_path / "memory.stat", tmp_path / "kept"
    kept.touch()
    stat.write_text("anon 500\nfile 9000\nshmem 70\nanon_thp 4000\n")
    script = usage.SAMPLER.replace("/sys/fs/cgroup/memory.stat", str(stat))

    def sample(most):
        subprocess.run(["sh", "-c", script, "sampler", str(kept), str(most), "0"], check=True, timeout=20)
        return kept.read_text().strip() if kept.exists() else None

    assert sample(3) == "570"  # neither the file cache nor a longer name that starts the same
    kept.unlink()
    assert sample(10**9) is None  # at once, not after its billion samples, and it leaves no file behind


def test_the_whole_is_read_by_a_real_shell(tmp_path):
    """READ, against a cgroup's files as the kernel writes them."""
    for name, text in {
        "memory.max": f"{8 * GI}\n", "memory.events": "low 0\noom 3\noom_kill 2\noom_group_kill 0\n",
        "cpu.stat": "usage_usec 77\nuser_usec 70\nthrottled_usec 5\n",
        "memory.pressure": "some avg10=0.00 avg60=0.00 avg300=0.09 total=22\nfull avg10=0.00 avg60=0.00 avg300=0.08 total=19\n",
        "io.pressure": "some avg10=0.00 avg60=0.00 avg300=0.00 total=9\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=8\n",
        "io.stat": "253:80 rbytes=3000000000 wbytes=5 rios=1\n259:0 rbytes=1 wbytes=6 rios=1\n",
    }.items():
        (tmp_path / name).write_text(text)

    def read(root: Path) -> dict[str, int]:
        class Shell(Sandbox):
            def run_shell(self, command, **kwargs):
                done = subprocess.run(["sh", "-c", command.replace("/sys/fs/cgroup", str(root))],
                                      capture_output=True, text=True)
                return CommandResult(done.returncode, done.stdout, done.stderr)

        return usage.Meter(Shell())._read(usage.READ)

    found = read(tmp_path)
    assert found.pop("started") >= 0
    assert found == {"limit": 8 * GI, "oom_kill": 2, "cpu": 77, "throttled": 5, "memory_wait": 19, "io_wait": 8,
                     "read": 3000000001, "written": 11}
    (tmp_path / "memory.max").unlink()
    assert read(tmp_path) == {}  # a machine's own cgroup
