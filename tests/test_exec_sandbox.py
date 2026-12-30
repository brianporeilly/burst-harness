import asyncio
import os
import time

import pytest
from strands.sandbox.errors import SandboxTimeoutError

from harness import exec_sandbox
from harness.agent import SANDBOX_OFFLOAD_DIR, offload_storage
from harness.exec_sandbox import CommandSandbox
from harness.exec_target import DockerTarget, LocalTarget


def test_write_file_sends_content_on_stdin(tmp_path):
    # `env` stands in for `podman exec -i box`: it runs what follows, here.
    sandbox = CommandSandbox(["env"], stdin_prefix=["env"])
    content = b"x" * 300_000  # past Linux's 128 KiB limit on one argument
    target = tmp_path / "deep" / "file.bin"
    asyncio.run(sandbox.write_file(str(target), content))
    assert target.read_bytes() == content


def test_write_file_reports_failure(tmp_path):
    sandbox = CommandSandbox(["env"], stdin_prefix=["env"])
    (tmp_path / "taken").write_text("a file, not a directory")
    try:
        asyncio.run(sandbox.write_file(str(tmp_path / "taken" / "x"), b"data"))
    except OSError as err:
        assert str(err).startswith(f"Failed to write file: {tmp_path / 'taken' / 'x'}: mkdir")
    else:
        raise AssertionError("expected OSError")


def test_container_targets_pass_stdin_for_writes():
    sandbox = DockerTarget(binary="podman", container="box", repo="/workspace").sandbox()
    assert "-i" in sandbox.stdin_prefix and "-i" not in sandbox.prefix


def test_offloader_storage_is_in_the_target_unless_local(tmp_path):
    assert offload_storage(LocalTarget(repo=str(tmp_path)), "/state").base_dir == "/state"
    remote = DockerTarget(binary="podman", container="box", repo="/workspace")
    assert offload_storage(remote, "/state").base_dir == SANDBOX_OFFLOAD_DIR


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


# `setsid -w` stands in for `podman exec box`: the command is out of reach of a kill of the client's process group.
# Like podman, it exits 137 for a command that was killed.
AWAY = ["setsid", "-w", "sh", "-c", '"$@"; exit $?', "sh"]


def test_a_command_that_times_out_is_killed_in_the_target_with_what_it_started(tmp_path):
    command = (f"echo partial; sleep 60 & echo $! > {tmp_path}/child; setsid sleep 60 >/dev/null 2>&1 & echo $! > {tmp_path}/own; "
               f"echo $$ > {tmp_path}/shell; sleep 60; true")
    started = time.monotonic()
    with pytest.raises(SandboxTimeoutError, match="Execution timed out after 1 seconds") as raised:
        asyncio.run(CommandSandbox(AWAY).execute(command, timeout=1))
    assert raised.value.stdout == "partial\n" and time.monotonic() - started < exec_sandbox.TIMEOUT_GRACE
    pids = {name: int((tmp_path / name).read_text()) for name in ("shell", "child", "own")}
    try:
        assert not _alive(pids["shell"]) and not _alive(pids["child"])
        assert _alive(pids["own"])  # in a session of its own, as an ow job is
    finally:
        os.kill(pids["own"], 9)


# Once as the leader of its session, as an exec is in a container, and once not.
@pytest.mark.parametrize("prefix", [["setsid", "-w"], AWAY, ["env"]])
def test_a_command_under_a_timeout_of_its_own_is_killed_too(tmp_path, prefix):
    # The inner timeout leads a process group of its own, which a kill of the outer one's group misses.
    command = f"timeout 60 sh -c 'echo $$ > {tmp_path}/inner; sleep 60 & echo $! > {tmp_path}/child; wait; true'"
    with pytest.raises(SandboxTimeoutError) as raised:
        asyncio.run(CommandSandbox(prefix).execute(command, timeout=1))
    assert raised.value.stderr == ""
    assert not [name for name in ("inner", "child") if _alive(int((tmp_path / name).read_text()))]


def test_no_shell_goes_on_to_its_next_command_when_the_time_is_up(tmp_path):
    nested = f"sleep 60; echo on >> {tmp_path}/on"
    command = " & ".join([f"timeout 60 sh -c '{nested}'"] * 30) + " & wait; true"
    with pytest.raises(SandboxTimeoutError) as raised:
        asyncio.run(CommandSandbox(["setsid", "-w"]).execute(command, timeout=1))
    assert raised.value.stderr == "" and not (tmp_path / "on").exists()


def test_a_command_killed_before_its_timeout_leaves_what_it_started(tmp_path):
    command = f"timeout 60 sleep 60 >/dev/null 2>&1 & echo $! > {tmp_path}/server; exit 137"
    assert asyncio.run(CommandSandbox(["setsid", "-w"]).execute(command, timeout=30)).exit_code == 137
    server = int((tmp_path / "server").read_text())
    assert _alive(server)
    os.kill(server, 15)  # timeout passes TERM on to its sleep


def test_a_timed_command_keeps_its_output_and_exit_code(tmp_path):
    sandbox = CommandSandbox(AWAY, working_dir=str(tmp_path), env={"NAME": "it's"})
    done = asyncio.run(sandbox.execute("pwd; echo \"$NAME\" >&2; exit 137", timeout=30))  # 137 of its own: no timeout
    assert (done.exit_code, done.stdout, done.stderr) == (137, f"{tmp_path}\n", "it's\n")


def test_a_timed_command_is_told_its_timeout_when_asked_for(tmp_path):
    sandbox = CommandSandbox(["env"], env={"LIMIT": "7s"})
    say = "echo $LIMIT"
    assert asyncio.run(sandbox.execute(say, timeout=30)).stdout == "7s\n"
    sandbox.timeout_env = "LIMIT"
    assert asyncio.run(sandbox.execute(say, timeout=30)).stdout == "30s\n"  # over the target's own
    assert asyncio.run(sandbox.execute(say)).stdout == "7s\n"  # no timeout: nothing to tell


def test_a_target_that_does_not_stop_the_command_is_given_up_on(tmp_path, monkeypatch):
    # No `timeout` in the target: the exec client is ended after the grace, and the error says the timeout asked for.
    monkeypatch.setattr(exec_sandbox, "TIMEOUT_GRACE", 0.5)
    monkeypatch.setattr(exec_sandbox, "TIMED", 'exec sh -c "$1"')
    with pytest.raises(SandboxTimeoutError, match="Execution timed out after 1 seconds"):
        asyncio.run(CommandSandbox(["env"]).execute("sleep 20", timeout=1))
