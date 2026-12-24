"""`ow_hook` and `shell_timeout` for the Strands engine, the prompt's paragraph about outwait, and the jobs a
burst leaves running.

The modes and what is recorded are in ow_policy.py, which the Claude Code engine runs as its hook. Here:

* OwHook, an intervention next to the git guardrails on every Strands agent (lead and delegates). Before a shell
  call it gives it `shell_timeout` when the model set none, notes what the call did after the last decision,
  and asks the target's `ow suggest` about the line (in advise, refuse and run); a refusal is a Deny, advice is
  added to the call's result afterwards, and in run the line becomes ow's `line`, with time for its waits, and
  the result says what ran; an `ow run` of a command already running as a job waits on that job instead
  (ow_policy.duplicate). A call that ran out of time ("Execution timed out after N seconds") is
  counted in every mode, off included: metrics' `shell_timeouts`.
* note(): the paragraph about ow for the system prompt, in every mode but off.
* stop_jobs(): before the harness commits, in every mode but off, any ow job still running is recorded
  (metrics.ow.left_running) and stopped, so nothing goes on writing into the worktree.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any

from strands import InterventionHandler
from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent
from strands.interventions import Deny, InterventionAction, Proceed, Transform

from . import loops, ow_policy
from .exec_target import ExecTarget

DEFAULT_SHELL_TIMEOUT = 120  # Strands' shell's own, and Claude Code's Bash tool's
SHELLS = ("shell", "sandbox_shell")
TIMED_OUT = re.compile(r"Execution timed out after ([\d.]+) seconds")
LIVE = "starting,running,draining"

NOTE = """outwait (`ow`) is installed, for commands that take a while. `ow run --name NAME --wait --timeout 100s -- COMMAND` runs a build or a test suite as a job: it waits up to the timeout and then returns while the job goes on, and it keeps the command's exit code and all of its output. `ow wait NAME --timeout 100s` waits for it again; `ow read NAME --max-bytes 0` prints all of its output, to filter with grep or tail (piping the command itself into a filter loses its exit code). For something ow didn't start, `ow wait --file FILE --until REGEX --timeout 100s` or `ow wait --pid PID --timeout 100s` replaces a sleep loop. Each shell call is cut off after its timeout ({timeout}s unless you give it one), and ow's waits only report if they end before that: the `--timeout` values in one call must add up to less than it (ow's own is 9 minutes when none is given). For longer, wait again in the next call: the job goes on. `ow --help` has the rest."""


def note(cfg: Any, timeout: int | None = None) -> str:
    """The prompt's paragraph about ow, with its leading blank line; "" when ow_hook is off. `timeout`: the seconds
    a shell call gets when it gives none, when that is not shell_timeout (Claude Code's Bash default)."""
    return f"\n\n{NOTE.format(timeout=timeout or cfg.shell_timeout)}" if ow_policy.check_mode(cfg.ow_hook) != "off" else ""


def of(ctx: Any) -> ow_policy.Record:
    """The burst's record, made the first time it is asked for."""
    if ctx.ow is None:
        ctx.ow = ow_policy.Record(ow_policy.check_mode(ctx.cfg.ow_hook))
    return ctx.ow


def numbers(ctx: Any, *, timeouts_known: bool) -> dict[str, Any]:
    """metrics' `ow` (None when off and nothing was left running) and `shell_timeouts` (None when the engine's
    shell calls were not seen)."""
    record: ow_policy.Record | None = ctx.ow
    ow = record.numbers() if record is not None and (record.mode != "off" or record.left_running) else None
    timeouts = record.timeouts if record is not None else []
    return {"ow": ow,
            "shell_timeouts": {"count": len(timeouts), "seconds": round(sum(timeouts), 1)} if timeouts_known
            else None}


class OwHook(InterventionHandler):
    """shell_timeout, and ow_hook's check, on one Strands agent's shell calls."""

    name = "harness:ow-hook"

    def __init__(self, target: ExecTarget, cfg: Any, record: ow_policy.Record) -> None:
        self.target = target
        self.timeout = cfg.shell_timeout
        self.record = record
        self.advice: dict[str, str] = {}  # toolUseId: the advice to add to its result

    @property
    def on_error(self) -> str:
        return "proceed"  # an experiment's setting: a failing check lets the line run

    def _ask(self, shell: str) -> tuple[int, str]:
        result = self.target.run_shell(shell, check=False)
        return result.returncode, result.stdout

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
        if self.record.mode in ow_policy.CHECKED:
            given = tool_input.get("timeout") or changes.get("timeout") or DEFAULT_SHELL_TIMEOUT
            found, line = ow_policy.suggestions(self._ask, command)
            own = tool_input.get("timeout")
            own = own if isinstance(own, (int, float)) and not isinstance(own, bool) and own > 0 else None
            starts = ow_policy.STARTS_JOB.search(command) or self.record.mode == "run" and ow_policy.STARTS_JOB.search(line)
            now = ow_policy.running(self._ask) if starts else None
            action, text = self.record.decide(command, found, line, ow_policy.over_timeout(command, given), own, now)
            if action == "refused":
                return Deny(reason=text)
            if action == "advised":
                self.advice[str(use.get("toolUseId"))] = text
            if action == "rewritten":
                # The line's waits (100s a build in ow's own): its call is given that long, at least.
                changes |= {"command": text, "timeout": max(given, ow_policy.line_timeout(text))}
                self.advice[str(use.get("toolUseId"))] = ow_policy.ran_as(text)
            if action == "rewaited":
                changes |= {"command": text, "timeout": max(given, ow_policy.line_timeout(text))}
                self.advice[str(use.get("toolUseId"))] = ow_policy.rewaited(self.record.decisions[-1]["job"], text)
            if action == "lengthened":
                changes["timeout"] = max(given, ow_policy.line_timeout(command))
                self.advice[str(use.get("toolUseId"))] = ow_policy.lengthened(changes["timeout"])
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
    """Record and stop the ow jobs still running in the target. Nothing with ow_hook off (the model was told
    nothing of ow), and quietly nothing without ow there."""
    if ctx.cfg.ow_hook == "off":
        return
    target = ctx.target
    listed = target.run_shell(f"command -v ow >/dev/null 2>&1 || exit 0; ow ls --all --state {LIVE} --json",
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
