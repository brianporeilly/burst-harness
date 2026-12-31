"""`ow_hook`, `shell_timeout` and `shell_timeout_max` for the Strands engine, what the prompt says of
the timeout and of outwait, and the jobs a burst leaves running.

The modes and what is recorded are in ow_policy.py, which the Claude Code engine runs as its hook. Here:

* OwHook, an intervention next to the git guardrails on every Strands agent (lead and delegates). Before a shell
  call it gives it `shell_timeout` when the model set none, cuts a timeout over `shell_timeout_max` to it (metrics'
  `shell_timeout_capped`), notes what the call did after the last decision,
  and asks the target's `ow suggest` about the line (in advise, refuse and run); a refusal is a Deny, advice is
  added to the call's result afterwards, and in run the line becomes ow's `line`, with time for its waits, and
  the result says what ran; an `ow run` of a command already running as a job waits on that job instead
  (ow_policy.duplicate). A call that ran out of time ("Execution timed out after N seconds") is
  counted in every mode, off included: metrics' `shell_timeouts`.
* shell_limit(): the prompt's line about the shell's timeout.
* tell_limit(): has the sandbox tell ow, in each shell call, how long that call may run, and tag its jobs (TAG).
* settle(): turns ow_tell_limit off for a run whose target has no ow that keeps to it.
* note(): the paragraph about ow for the system prompt (`ow_note`), in every mode but off.
* stop_jobs(): before the harness commits, when ow was told, any ow job of the run still running is recorded
  (metrics.ow.left_running) and stopped, so nothing goes on writing into the worktree.
"""

from __future__ import annotations

import json
import re
import secrets
import shlex
from dataclasses import replace
from typing import Any

from strands import InterventionHandler
from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent
from strands.interventions import Deny, InterventionAction, Proceed, Transform

from . import loops, ow_policy
from .exec_target import ExecTarget

DEFAULT_SHELL_TIMEOUT = 120  # Strands' shell's own, and Claude Code's Bash tool's
TAG = f"harness-{secrets.token_hex(6)}"  # on this run's ow jobs: a machine of someone's may have others
SHELLS = ("shell", "sandbox_shell")
TIMED_OUT = re.compile(r"Execution timed out after ([\d.]+) seconds")
LIVE = "starting,running,draining"

NOTE = """outwait (`ow`) is installed, for commands that take a while. `ow run --name NAME --wait --timeout 100s -- COMMAND` runs a build or a test suite as a job: it waits up to the timeout and then returns while the job goes on, and it keeps the command's exit code and all of its output. `ow wait NAME --timeout 100s` waits for it again; `ow read NAME --max-bytes 0` prints all of its output, to filter with grep or tail (piping the command itself into a filter loses its exit code). For something ow didn't start, `ow wait --file FILE --until REGEX --timeout 100s` or `ow wait --pid PID --timeout 100s` replaces a sleep loop. Each shell call is cut off after its timeout ({limit}), and ow's waits only report if they end before that: the `--timeout` values in one call must add up to less than it (a single wait without one ends shortly before it by itself). For longer, wait again in the next call: the job goes on, and `still running` (exit code 124) is not a failure. Don't put `timeout` before a command ow runs. `ow --help` has the rest."""


def capped(cfg: Any, seconds: float) -> float:
    """`seconds`, or shell_timeout_max when there is one and it is less."""
    return min(seconds, cfg.shell_timeout_max) if cfg.shell_timeout_max > 0 else seconds


def _number(value: Any) -> float | None:
    """A timeout the model gave, in seconds, or None. A quoted number ("300") counts: the shell takes it as one."""
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def shell_limit(cfg: Any, *, advice: bool = True) -> str:
    """The prompt's line about how long a shell call may take. `advice`: and to give a build the time it needs,
    which is left out under a cap, where it may not be able to."""
    default, most = capped(cfg, cfg.shell_timeout), cfg.shell_timeout_max
    if most > 0 and default >= most:
        return f"The shell stops a command after {most} seconds, whatever `timeout` you pass."
    text = f"The shell stops a command after {default} seconds unless you pass a longer `timeout` (in seconds"
    if most > 0:
        return f"{text}, at most {most})."
    return text + ("): give a build or a test run as long as it needs, rather than backgrounding it." if advice else ").")


def note(cfg: Any, timeout: int | None = None) -> str:
    """The prompt's paragraph about ow, with its leading blank line: ow_note, or NOTE; "" when ow_hook is off or
    ow_note is empty. `timeout`: the seconds a shell call gets when it gives none, when that is not shell_timeout
    (Claude Code's Bash default)."""
    if ow_policy.check_mode(cfg.ow_hook) == "off" or not cfg.ow_note.strip():
        return ""
    if cfg.ow_note != "default":
        return f"\n\n{cfg.ow_note}"
    default, most = capped(cfg, timeout or cfg.shell_timeout), cfg.shell_timeout_max
    limit = f"{default}s unless you give it one" + (f", at most {most}s" if most > 0 else "")
    return f"\n\n{NOTE.format(limit=limit)}"


def told(cfg: Any) -> bool:
    """Whether ow is told how long a shell call may run: in every mode but off, the prompt's alone included, and
    with ow_tell_limit."""
    return ow_policy.check_mode(cfg.ow_hook) != "off" or cfg.ow_tell_limit


def settle(ctx: Any) -> None:
    """Before the engine starts: ow_tell_limit goes off for this run where no ow keeps to it. A recipe that runs
    ow when the limit is set would fail without ow, and with an older one wait past the end of the call."""
    if not ctx.cfg.ow_tell_limit or ctx.cfg.ow_hook != "off":
        return

    def run(command: str) -> tuple[int, str]:
        done = ctx.target.run_shell(command, check=False)
        return done.returncode, done.stdout

    if not ow_policy.follows_limit(run):
        print("! ow_tell_limit is on, but there is no ow 0.5.0 or later here: shell calls run as without it.")
        ctx.cfg = replace(ctx.cfg, ow_tell_limit=False)


def tell_limit(sandbox: Any, cfg: Any) -> Any:
    """The sandbox, each of whose timed commands is now told its timeout, as settled for that call, in
    OUTWAIT_SHELL_TIMEOUT: ow ends its waits before it. Its jobs get TAG."""
    if told(cfg):
        sandbox.timeout_env, sandbox.timeout_with = ow_policy.LIMIT, {ow_policy.TAGS: TAG}
    return sandbox


def of(ctx: Any) -> ow_policy.Record:
    """The burst's record, made the first time it is asked for."""
    if ctx.ow is None:
        ctx.ow = ow_policy.Record(ow_policy.check_mode(ctx.cfg.ow_hook))
    return ctx.ow


def numbers(ctx: Any, *, timeouts_known: bool, capped_known: bool = False) -> dict[str, Any]:
    """metrics' `ow` (None when off and nothing was left running), `shell_timeouts` (None when the engine's
    shell calls were not seen) and `shell_timeout_capped` (None then too, by `capped_known`, or without a cap)."""
    record: ow_policy.Record | None = ctx.ow
    ow = record.numbers() if record is not None and (record.mode != "off" or record.left_running) else None
    timeouts = record.timeouts if record is not None else []
    asked = record.capped if record is not None else []
    most = ctx.cfg.shell_timeout_max
    return {"ow": ow,
            "shell_timeout_capped": {"max": most, "count": len(asked), "asked": asked[:ow_policy.DECISIONS_KEPT]}
            if capped_known and most > 0 else None,
            "shell_timeouts": {"count": len(timeouts), "seconds": round(sum(timeouts), 1)} if timeouts_known
            else None}


class OwHook(InterventionHandler):
    """shell_timeout, shell_timeout_max, and ow_hook's check, on one Strands agent's shell calls."""

    name = "harness:ow-hook"

    def __init__(self, target: ExecTarget, cfg: Any, record: ow_policy.Record) -> None:
        self.target = target
        self.cfg = cfg
        self.timeout = capped(cfg, cfg.shell_timeout)
        self.record = record
        self.advice: dict[str, str] = {}  # toolUseId: the advice to add to its result

    @property
    def on_error(self) -> str:
        return "proceed"  # an experiment's setting: a failing check lets the line run

    def _ask(self, shell: str) -> tuple[int, str]:
        result = self.target.run_shell(shell, check=False)
        return result.returncode, result.stdout

    def _time_for(self, given: float, line: str) -> float:
        """The seconds a call is given for the ow waits in its line: `given` at least, shell_timeout_max at most."""
        return capped(self.cfg, max(given, ow_policy.line_timeout(line)))

    def before_tool_call(self, event: BeforeToolCallEvent, **kwargs: object) -> InterventionAction:
        use = event.tool_use or {}
        tool_input = use.get("input")
        if use.get("name") not in SHELLS or not isinstance(tool_input, dict):
            return Proceed()
        command = tool_input.get("command")
        if not isinstance(command, str):
            return Proceed()
        self.record.before(command)
        changes: dict[str, Any] = {}
        if tool_input.get("timeout") is None and self.timeout != DEFAULT_SHELL_TIMEOUT:
            changes["timeout"] = self.timeout
        own = _number(tool_input.get("timeout"))
        if own is not None and (most := capped(self.cfg, own)) < own:
            self.record.capped.append(own)
            own = changes["timeout"] = most
        if self.record.mode in ow_policy.CHECKED:
            given = changes.get("timeout") or own or DEFAULT_SHELL_TIMEOUT
            found, line = ow_policy.suggestions(self._ask, command, limit=given)
            starts = ow_policy.STARTS_JOB.search(command) or self.record.mode == "run" and ow_policy.STARTS_JOB.search(line)
            now = ow_policy.running(self._ask) if starts else None
            over = ow_policy.over_timeout(command, given, self._ask)
            action, text = self.record.decide(command, found, line, over, own, now)
            if action == "refused":
                return Deny(reason=text)
            if action == "advised":
                self.advice[str(use.get("toolUseId"))] = text
            if action == "rewritten":
                # The line's waits (100s a build in ow's own): its call is given that long, at least.
                changes |= {"command": text, "timeout": self._time_for(given, text)}
                self.advice[str(use.get("toolUseId"))] = ow_policy.ran_as(text)
            if action == "rewaited":
                changes |= {"command": text, "timeout": self._time_for(given, text)}
                self.advice[str(use.get("toolUseId"))] = ow_policy.rewaited(self.record.decisions[-1]["job"], text)
            if action == "lengthened":
                changes["timeout"] = self._time_for(given, command)
                self.advice[str(use.get("toolUseId"))] = ow_policy.lengthened(changes["timeout"]) \
                    if changes["timeout"] > given else ow_policy.advice([over])
        if not changes:
            return Proceed()
        return Transform(apply=lambda e: e.tool_use["input"].update(changes), reason=f"ow_hook: {sorted(changes)}")

    def after_tool_call(self, event: AfterToolCallEvent, **kwargs: object) -> InterventionAction:
        use = event.tool_use or {}
        if use.get("name") not in SHELLS:
            return Proceed()
        text = str(event.exception) if event.exception is not None else loops._text(event.result)
        if found := TIMED_OUT.search(text):
            self.record.timeouts.append(float(found.group(1)))
        advice = self.advice.pop(str(use.get("toolUseId")), "")
        if not advice or not isinstance(event.result, dict):
            return Proceed()

        def add(e: AfterToolCallEvent) -> None:
            e.result = {**e.result, "content": [*(e.result.get("content") or []), {"text": advice}]}

        return Transform(apply=add, reason="ow_hook's note")


def stop_jobs(ctx: Any) -> None:
    """Record and stop the run's ow jobs (TAG) still running in the target. Nothing when ow was not told (told),
    and quietly nothing without ow there."""
    if not told(ctx.cfg):
        return
    target = ctx.target
    listed = target.run_shell(f"command -v ow >/dev/null 2>&1 || exit 0; ow ls --all --state {LIVE} --tag {TAG} --json",
                              check=False)
    if listed.returncode != 0 or not listed.stdout.strip():
        return
    try:
        jobs = json.loads(listed.stdout).get("jobs") or []
    except (ValueError, AttributeError):
        return
    for job in jobs:
        job_id = str(job.get("id", ""))
        if not job_id:
            continue
        killed = target.run_shell(f"ow kill {shlex.quote(job_id)} --grace 5s", check=False)
        of(ctx).left_running.append({"id": job_id, "argv": " ".join(map(str, job.get("argv") or []))[:200],
                                     "seconds": job.get("elapsed_s"), "stopped": killed.returncode == 0})
    if jobs:
        print(f"Stopped {len(jobs)} ow job(s) left running: {', '.join(str(j.get('id')) for j in jobs)}.")
