"""outwait's `ow suggest` as a check on the agent's shell commands (`ow_hook`), and what came of it.

outwait (`ow`, in the sandbox images) runs long commands as jobs that keep their exit code and all their output.
`ow suggest --json -- LINE` says when a shell line would do better with it: a build or a test piped into a filter
(which hides its exit code), or a loop polling a file or a process. `ow_hook` decides what the harness does then:

  off      nothing (the default); ow is on PATH but nothing mentions it
  prompt   a paragraph in the system prompt about ow (ow_hook.note), and no check
  advise   the paragraph; the line runs, and ow's suggestion is added to the end of its result
  refuse   the paragraph; a line ow would refuse (its `refuse`: what ow can replace exactly) does not run, and the
           model is told why and what to run instead. The same line refused twice before is let through the
           third time, recorded as `overrode`, so a model that can't comply is not stuck
  run      the paragraph; a line ow would refuse runs as ow's `line` instead (each refused part replaced: the build
           as a job, waited on for up to 100s, the model's own filters over all its output, the job's exit code),
           and the result says so. Strands only. A refused line with no `line` (ow can't replace it with
           certainty: `if make | grep x`, inside `bash -c '...'`) is refused as in refuse, and counted (`no_line`)

What each check decided, and what the model's next shell call did after it (ran ow, ran the same line again,
something else), is recorded for HARNESS_RESULT's `metrics.ow` (numbers()), so an A/B of the modes needs no
transcript reading. A check that fails (no ow in the target, bad JSON) lets the line run: this is an
experiment's setting, not a guardrail.

The Strands engine's adapter is ow_hook.py. The Claude Code engine uploads this very file and runs it as its
PreToolUse (refuse) or PostToolUse (advise) Bash hook, with its records in a JSON-lines file: so it imports
nothing but the standard library.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from typing import Any

MODES = ("off", "prompt", "advise", "refuse", "run")
CHECKED = ("advise", "refuse", "run")
WAIT_SECONDS = 100  # each `ow wait` in a `line` waits this long at most
WAIT_MARGIN = 60  # and the rest of the line this long, for its shell call's timeout
OVERRIDE_AT = 3  # the time the same refused line is let through
DECISIONS_KEPT = 100  # in numbers(): the first this many, each command cut to COMMAND_CHARS
COMMAND_CHARS = 200

# A shell line that runs ow: the model took it up.
USES_OW = re.compile(r"(?:^|[\s;&|(`]|\$\()ow\s+(?:run|wait|read|status|watch|kill|ls)\b")


def check_mode(mode: str) -> str:
    if mode not in MODES:
        raise ValueError(f"ow_hook must be one of {', '.join(MODES)} (got {mode!r}).")
    return mode


def suggestions(run: Callable[[str], tuple[int, str]], command: str) -> tuple[list[dict[str, Any]], str]:
    """ow's suggestions for one line, and its `line` to run instead ("" when it gives none); `run(shell)` gives a
    shell command's exit code and output. Nothing when it has no suggestion, or the check could not be made."""
    code, out = run(f"ow suggest --json -- {shlex.quote(command)}")
    if code != 1:  # 0: nothing to suggest; anything else: no ow, or it failed
        return [], ""
    try:
        parsed = json.loads(out)
        found, line = parsed.get("suggestions") or [], parsed.get("line")
    except (ValueError, AttributeError):
        return [], ""
    return [s for s in found if isinstance(s, dict)], line if isinstance(line, str) else ""


def line_timeout(line: str) -> int:
    """The seconds a `line`'s shell call needs: each of its waits, and some for the rest."""
    return WAIT_SECONDS * max(1, line.count("ow wait ")) + WAIT_MARGIN


def ran_as(line: str) -> str:
    return (f"[harness] outwait: this ran as `{line}`: the build as an ow job, with your filters over its output "
            "and its exit code. `ow wait NAME` waits for a job still running, `ow read NAME` shows its output.")


def advice(found: list[dict[str, Any]]) -> str:
    return "\n".join(f"[harness] outwait: {s.get('why', '').strip()} Instead: {s.get('use', '').strip()}"
                     for s in found)


def refusal(found: list[dict[str, Any]]) -> str:
    return "Not run. " + "\n".join(f"{s.get('why', '').strip()} Instead: {s.get('use', '').strip()}"
                                   for s in found)


def next_kind(command: str, decided: str) -> str:
    """What a shell call after a decision did: ran ow, ran the decided line again, or something else."""
    if USES_OW.search(command):
        return "ow"
    return "same" if command.strip() == decided.strip() else "other"


class Record:
    """The checks' decisions and what followed each; a timed-out shell call's seconds; jobs left running."""

    def __init__(self, mode: str = "off") -> None:
        self.mode = mode
        self.decisions: list[dict[str, Any]] = []  # {action, code, command, next}
        self.timeouts: list[float] = []
        self.left_running: list[dict[str, Any]] = []

    @classmethod
    def from_lines(cls, mode: str, text: str) -> Record:
        """A record from the JSON lines the Claude Code hook wrote (lines()); bad lines are skipped."""
        record = cls(mode)
        for line in text.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and "next" in entry and set(entry) == {"next"}:
                record.followed(entry["next"])
            elif isinstance(entry, dict) and "action" in entry:
                record.decisions.append({**entry, "next": None})
        return record

    def pending(self) -> dict[str, Any] | None:
        """The last decision, while no shell call has followed it yet."""
        last = self.decisions[-1] if self.decisions else None
        return last if last is not None and last["next"] is None else None

    def followed(self, kind: str) -> None:
        if (last := self.pending()) is not None:
            last["next"] = kind

    def before(self, command: str) -> str:
        """Note a shell call: what it did after the decision before it, if one is waiting. Returns that, or ""."""
        if (last := self.pending()) is None:
            return ""
        kind = next_kind(command, last["command"])
        self.followed(kind)
        return kind

    def decide(self, command: str, found: list[dict[str, Any]], line: str = "") -> tuple[str, str]:
        """In this mode, for this line, ow's suggestions and its `line`: the action ("", advised, refused,
        overrode, rewritten) and its text (the advice, the refusal's reason, or the line to run)."""
        if self.mode == "advise" and found:
            self._add("advised", found, command)
            return "advised", advice(found)
        refusing = [s for s in found if s.get("refuse")]
        if self.mode not in ("refuse", "run") or not refusing:
            return "", ""
        if self.mode == "run" and line:
            self._add("rewritten", refusing, command)
            return "rewritten", line
        before = sum(1 for d in self.decisions if d["action"] == "refused" and d["command"] == command)
        if before + 1 >= OVERRIDE_AT:
            self._add("overrode", refusing, command)
            return "overrode", ""
        self._add("refused", refusing, command, no_line=self.mode == "run")
        return "refused", refusal(refusing)

    def _add(self, action: str, found: list[dict[str, Any]], command: str, *, no_line: bool = False) -> None:
        self.decisions.append({"action": action, "code": ",".join(sorted({str(s.get("code")) for s in found})),
                               "command": command, "next": None, **({"no_line": True} if no_line else {})})

    def numbers(self) -> dict[str, Any]:
        """HARNESS_RESULT's metrics.ow."""
        count = {action: sum(1 for d in self.decisions if d["action"] == action)
                 for action in ("advised", "refused", "overrode", "rewritten")}
        return {
            "mode": self.mode,
            **count,
            "no_line": sum(1 for d in self.decisions if d.get("no_line")),  # run: refused, ow had no line for it
            "next": {kind: sum(1 for d in self.decisions if d["next"] == kind) for kind in ("ow", "same", "other")},
            "decisions": [{"action": d["action"], "code": d["code"], "command": d["command"][:COMMAND_CHARS],
                           "next": d["next"]} for d in self.decisions[:DECISIONS_KEPT]],
            "left_running": self.left_running,
        }


def _run_here(shell: str) -> tuple[int, str]:
    proc = subprocess.run(["sh", "-c", shell], capture_output=True, text=True)
    return proc.returncode, proc.stdout


def _append(path: str, entries: list[dict[str, Any]]) -> None:
    with open(path, "a", encoding="utf-8") as log:
        log.writelines(json.dumps(entry) + "\n" for entry in entries)


def main(argv: list[str] | None = None, run: Callable[[str], tuple[int, str]] = _run_here) -> int:
    """Claude Code's hook: `--phase pre` refuses (exit 2, the reason on stderr), `--phase post` advises (its JSON
    on stdout). Every call is noted in --log, so the next one after a decision is classified."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True, choices=("advise", "refuse"))
    parser.add_argument("--phase", required=True, choices=("pre", "post"))
    parser.add_argument("--log", required=True)
    args = parser.parse_args(argv)
    try:
        event = json.load(sys.stdin)
        command = (event.get("tool_input") or {}).get("command", "") if event.get("tool_name") == "Bash" else ""
    except (ValueError, AttributeError):
        return 0
    if not isinstance(command, str) or not command.strip():
        return 0
    try:
        with open(args.log, encoding="utf-8") as log:
            record = Record.from_lines(args.mode, log.read())
    except OSError:
        record = Record(args.mode)
    new: list[dict[str, Any]] = []
    if args.phase == "pre" and (kind := record.before(command)):
        new.append({"next": kind})
    checked = args.mode == "refuse" and args.phase == "pre" or args.mode == "advise" and args.phase == "post"
    action, text = record.decide(command, suggestions(run, command)[0]) if checked else ("", "")
    if action:
        last = record.decisions[-1]
        new.append({"action": last["action"], "code": last["code"], "command": last["command"]})
    if new:
        _append(args.log, new)
    if action == "refused":
        print(text, file=sys.stderr)
        return 2
    if action == "advised":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
