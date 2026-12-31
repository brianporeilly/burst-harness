"""A Strands sandbox that executes through an argv prefix (`kubectl exec ...`,
`podman exec ...`, `docker exec ...`).

Mirrors the shape of :class:`strands.sandbox.docker.DockerSandbox`: a thin
:class:`PosixShellSandbox` backend where file and code operations are inherited
as shell commands, so only ``execute_streaming`` needs implementing. Unlike
DockerSandbox it is not tied to one binary: the target supplies the prefix, so
the agent's tools and the harness's own commands cannot drift apart.
"""

from __future__ import annotations

import asyncio
import shlex
import time
from collections.abc import AsyncGenerator
from typing import Any

from strands.sandbox.base import Sandbox
from strands.sandbox.errors import SandboxTimeoutError
from strands.sandbox.posix_shell import PosixShellSandbox, validate_env_keys
from strands.sandbox.stream_process import _stream_process
from strands.sandbox.types import ExecutionResult, StreamChunk
from strands.types.tools import AgentTool
from strands.vended_tools.edit import make_edit
from strands.vended_tools.edit.edit import DEFAULT_EDIT_DESCRIPTION
from strands.vended_tools.read import make_read
from strands.vended_tools.read.read import DEFAULT_READ_DESCRIPTION
from strands.vended_tools.shell import make_shell
from strands.vended_tools.shell.types import SANDBOX_SHELL_DESCRIPTION
from strands.vended_tools.write import make_write
from strands.vended_tools.write.write import DEFAULT_WRITE_DESCRIPTION

from . import ow_policy

# Runs a command ($1) for at most $0 seconds, stopped inside the target. Ending the exec client here, which is all
# Strands' own timeout can do, leaves the command running there. coreutils' timeout signals its process group:
# GNU's kills the group outright; uutils' (Ubuntu's) would only kill the shell that way, so any other ends the
# group with TERM first. What has a group of its own (a `timeout` in the command, and all it runs) is missed by
# that, so past the time everything left in the session is stopped, until a look finds nothing running, and then
# killed: a shell whose command is killed first would go on to its next one. What has a session of its own (an
# `ow` job) is left running. An exec leads its session in a container; elsewhere setsid makes one, and without it
# only the group is ended: the session may be the caller's.
TIMED = r"""
leads() { read -r stat <"/proc/$$/stat" && set -- ${stat##*) } && [ "$4" = "$$" ]; } 2>/dev/null
command -v timeout >/dev/null 2>&1 || exec sh -c "$1"
if [ -z "$2" ] && ! leads && command -v setsid >/dev/null 2>&1; then exec setsid sh -c "$3" "$0" "$1" again "$3"; fi
how="-k 2"; case "$(timeout --version 2>/dev/null)" in *GNU*) how="-s KILL";; esac
began=$(date +%s)
exec 3>&2 2>/dev/null  # the command's stderr, without this shell's own "Killed"
(exec 2>&3 3>&-; exec timeout $how "$0" sh -c "$1")
code=$?
exec 3>&-
case $code in 124|137) ;; *) exit $code;; esac
[ $(($(date +%s) - began)) -ge "${0%.*}" ] && leads || exit $code
sweep() {  # signal $1 to all in the session but this shell and those in a state of $2; `left` says if there were any
  signal=$1; but=$2; left=
  for stat in /proc/[0-9]*/stat; do
    pid=${stat#/proc/}; pid=${pid%/stat}
    { read -r stat <"$stat"; } 2>/dev/null || continue
    set -- ${stat##*) }
    [ "$4" = "$$" ] && [ "$pid" != "$$" ] || continue
    case $but in *$1*) ;; *) kill -"$signal" "$pid"; left=yes;; esac
  done
}
left=yes; looks=0
while [ -n "$left" ] && [ $looks -lt 20 ]; do sweep STOP ZXTt; looks=$((looks + 1)); done
sweep KILL ZX
exit $code
"""
STOPPED = (124, 137)  # timeout's exit codes for a command it ended: by TERM, by KILL
TIMEOUT_GRACE = 10  # seconds past the timeout before the exec client is given up on: the target didn't answer

# What a read-only agent is not given (agents.py's read_only): it reads, and runs, but changes no files.
WRITING = ("write", "edit")


def file_tools(sandbox: Sandbox, *, root: str, where: str = "", prefix: str = "",
               read_only: bool = False) -> list[AgentTool]:
    """Strands' read, write and edit tools, bound to `sandbox`: read alone for a read-only agent.

    They take absolute paths, so each description says where the repository is. read describes images
    and documents in text rather than returning them as media, which a local model's server refuses.
    """
    said = f"{where} Paths are absolute: the repository is at {root}." if root else where
    tools = [make_read(sandbox=sandbox, media=False, name=f"{prefix}read", description=DEFAULT_READ_DESCRIPTION + said)]
    if not read_only:
        tools += [make_write(sandbox=sandbox, name=f"{prefix}write", description=DEFAULT_WRITE_DESCRIPTION + said),
                  make_edit(sandbox=sandbox, name=f"{prefix}edit", description=DEFAULT_EDIT_DESCRIPTION + said)]
    return tools


class CommandSandbox(PosixShellSandbox):
    """Execute commands by prefixing them with an exec argv."""

    timeout_env = ""  # set in each command that has a timeout, to that timeout ("180s"); "": nothing is (ow_hook)
    timeout_with: dict[str, str] = {}  # set next to it

    def __init__(self, prefix: list[str], *, working_dir: str | None = None, where: str = "",
                 stdin_prefix: list[str] | None = None, env: dict[str, str] | None = None) -> None:
        """Initialize the sandbox.

        Args:
            prefix: Argv that runs what follows inside the target, ending where
                the command goes (e.g. ``[..., "exec", pod, "--"]``).
            working_dir: Directory commands run in. None uses the target's own.
            where: How to describe the target to the model.
            stdin_prefix: The same, passing stdin through (`exec -i`), which
                write_file uses. None writes as PosixShellSandbox does.
            env: Set for every command, under what a command is given itself.
        """
        if not prefix:
            raise ValueError("CommandSandbox needs a non-empty exec prefix.")
        self.prefix = list(prefix)
        self.working_dir = working_dir
        self.where = where
        self.stdin_prefix = list(stdin_prefix) if stdin_prefix else None
        self.env = dict(env or {})

    def _shell(self, command: str, *, cwd: str | None, env: dict[str, str] | None = None) -> str:
        effective_cwd = cwd if cwd is not None else self.working_dir
        prefix = ""
        env = {**self.env, **(env or {})}
        if env:
            validate_env_keys(env)
            # Values are interpolated into a shell string here (as the SSH backend
            # does), so each one must be quoted.
            prefix = "".join(f"export {key}={shlex.quote(value)}; " for key, value in env.items())
        if effective_cwd:
            return f"cd {shlex.quote(effective_cwd)} && {prefix}{command}"
        return f"{prefix}{command}"

    async def execute_streaming(
        self,
        command: str,
        *,
        timeout: float | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[StreamChunk | ExecutionResult]:
        """Execute a command in the target, streaming output. At `timeout` it is killed there, and what it
        started with it, before SandboxTimeoutError is raised."""
        if timeout is not None and self.timeout_env:
            env = {self.timeout_env: ow_policy.duration(timeout), **self.timeout_with, **(env or {})}
        shell = self._shell(command, cwd=cwd, env=env)
        run = ["sh", "-c", shell] if timeout is None else ["sh", "-c", TIMED, f"{timeout:f}", shell, "", TIMED]
        started = time.monotonic()
        try:
            async for chunk in _stream_process(
                self.prefix[0],
                [*self.prefix[1:], *run],
                timeout=None if timeout is None else timeout + TIMEOUT_GRACE,
                enoent_message=f"{self.prefix[0]} is not installed or not on PATH",
            ):
                if timeout is not None and isinstance(chunk, ExecutionResult) and chunk.exit_code in STOPPED \
                        and time.monotonic() - started >= timeout:
                    raise SandboxTimeoutError(timeout, chunk.stdout, chunk.stderr)
                yield chunk
        except SandboxTimeoutError as err:  # the grace ran out: say the timeout that was asked for
            raise SandboxTimeoutError(timeout, err.stdout, err.stderr) from None

    async def write_file(self, path: str, content: bytes, **kwargs: Any) -> None:
        """Write bytes to a file in the target, sent on stdin.

        PosixShellSandbox puts the content, base64-encoded, in the command,
        which is one argument here: past 128 KiB (Linux's limit on a single
        argument) the exec fails before reaching the target.
        """
        if self.stdin_prefix is None:
            await super().write_file(path, content, **kwargs)
            return
        quoted = shlex.quote(path)
        command = self._shell(f'mkdir -p "$(dirname {quoted})" && cat > {quoted}', cwd=None)
        try:
            proc = await asyncio.create_subprocess_exec(
                self.stdin_prefix[0], *self.stdin_prefix[1:], "sh", "-c", command,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as err:
            raise OSError(f"{self.stdin_prefix[0]} is not installed or not on PATH") from err
        _, stderr = await proc.communicate(content)
        if proc.returncode != 0:
            # Named here: not every mkdir says which path it failed on (uutils' does not).
            detail = stderr.decode(errors="replace").strip()
            raise OSError(f"Failed to write file: {path}" + (f": {detail}" if detail else ""))

    def get_tools(self) -> list[AgentTool]:
        """Sandbox-bound tools, described so the model knows where it is working."""
        cwd = f" Working directory: {self.working_dir}." if self.working_dir else ""
        where = f" Runs in {self.where}." if self.where else ""
        return [
            *file_tools(self, root=self.working_dir or "", where=where, prefix="sandbox_"),
            make_shell(
                sandbox=self,
                name="sandbox_shell",
                description=f"{SANDBOX_SHELL_DESCRIPTION}{where}{cwd}",
            ),
        ]
