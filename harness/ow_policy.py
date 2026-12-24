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

The checked modes also look at the line's own ow waits (waits()): `ow wait`, and `ow run` that waits, each up to
its `--timeout` (ow's 9 minutes when not given). When they add up to the shell call's timeout or more, the call
is cut off before ow can report, so advise and refuse treat that as a suggestion of their own
(`wait_over_timeout`), and run gives the call the time instead (`lengthened`).

A call the model gave a timeout of its own, OWN_TIMEOUT or longer, has ow's suggestions set aside (`set_aside`):
the model has chosen to wait for the line, and waiting it out works (what ow mostly adds is not being cut
off). The check of the line's own ow waits still applies.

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
import math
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
WAIT_DEFAULT = 540  # ow's own --timeout when none is given: 9 minutes
WAIT_MOST = 1800  # run: the longest timeout given to a shell call for its waits
OWN_TIMEOUT = WAIT_SECONDS + WAIT_MARGIN  # a call the model gave this long or longer: ow's suggestions set aside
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


# Where a simple command ends, and the words after which one starts.
SEPARATORS = frozenset({";", ";;", "&", "&&", "|", "||", "|&", "(", ")"})
STARTS = frozenset({"{", "}", "!", "if", "then", "else", "elif", "while", "until", "do", "time"})
RUN_WAITS = frozenset({"--wait", "--until", "--fail-on", "--stall"})  # an `ow run` with one of these waits


def _seconds(text: str) -> float | None:
    """ow's duration (500ms, 10s, 2m, 1h, 7d, or a bare number of seconds; `none`: no limit), in seconds."""
    if text == "none":
        return math.inf
    found = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)(ms|s|m|h|d)?", text)
    if not found:
        return None
    return float(found.group(1)) * {"ms": 0.001, "s": 1, None: 1, "m": 60, "h": 3600, "d": 86400}[found.group(2)]


def _timeout(options: list[str]) -> float:
    for i, option in enumerate(options):
        value = option[len("--timeout="):] if option.startswith("--timeout=") else (
            options[i + 1] if option == "--timeout" and i + 1 < len(options) else None)
        if value is not None and (seconds := _seconds(value)) is not None:
            return seconds
    return WAIT_DEFAULT


def waits(command: str) -> float:
    """The seconds a shell line's ow waits can take, one after another: each `ow wait`, and each `ow run` that
    waits (--wait, --until, --fail-on, --stall), up to its --timeout (ow's 9 minutes when none is given; `none`
    is no limit). One sent to the background (`&`) waits for nothing. 0 for a line that can't be read."""
    try:
        lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return 0
    total, i, start = 0.0, 0, True
    while i < len(tokens):
        if start and tokens[i] == "ow" and i + 1 < len(tokens) and tokens[i + 1] in ("run", "wait"):
            end = i + 2
            while end < len(tokens) and tokens[end] not in SEPARATORS:
                end += 1
            words = tokens[i + 2:end]
            options = words[:words.index("--")] if "--" in words else words
            waiting = tokens[i + 1] == "wait" or any(o.split("=")[0] in RUN_WAITS for o in options)
            if waiting and not (end < len(tokens) and tokens[end] == "&"):
                total += _timeout(options)
            i = end
            continue
        start = tokens[i] in SEPARATORS or tokens[i] in STARTS
        i += 1
    return total


def over_timeout(command: str, timeout: float) -> dict[str, Any] | None:
    """The harness's own suggestion, ow's shape, when a line's ow waits could outlast its shell call."""
    seconds = waits(command)
    if seconds < timeout:
        return None
    took = "have no limit" if math.isinf(seconds) else f"add up to {seconds:g}s"
    return {"code": "wait_over_timeout", "refuse": True,
            "why": f"The ow waits in this line {took}, and this shell call is cut off after {timeout:g}s: what "
                   "ow would have reported is lost then (the job goes on).",
            "use": f"`--timeout` values that add up to less than {timeout:g}s in one call, and `ow wait NAME "
                   "--timeout 100s` in the next call while the job goes on"}


def line_timeout(line: str) -> int:
    """The seconds a line's shell call needs, at most WAIT_MOST: its waits (at least one of WAIT_SECONDS), and
    some for the rest."""
    return int(min(max(waits(line), WAIT_SECONDS) + WAIT_MARGIN, WAIT_MOST))


def lengthened(timeout: int) -> str:
    return (f"[harness] outwait: this call's ow waits were longer than its timeout, so it was given {timeout}s. "
            "Keep the waits in one call under its timeout, and `ow wait NAME --timeout 100s` again in the next call.")


def ran_as(line: str) -> str:
    return (f"[harness] outwait: this ran as `{line}`: the build as an ow job, with your filters over its output "
            "and its exit code. `ow wait NAME --timeout 100s` waits for a job still running, `ow read NAME` shows its output.")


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
        self.set_aside: list[str] = []  # the codes of suggestions set aside for the call's own long timeout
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
            elif isinstance(entry, dict) and set(entry) == {"set_aside"}:
                record.set_aside.append(str(entry["set_aside"]))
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

    def decide(self, command: str, found: list[dict[str, Any]], line: str = "",
               over: dict[str, Any] | None = None, own_timeout: float | None = None) -> tuple[str, str]:
        """In this mode, for this line, ow's suggestions and its `line`, and over_timeout()'s: the action ("",
        advised, refused, overrode, rewritten, lengthened) and its text (the advice, the refusal's reason, or
        the line to run). `own_timeout`, the seconds the model gave the call itself (None: it gave none): at
        OWN_TIMEOUT or more, ow's suggestions are set aside."""
        if found and self.mode in CHECKED and own_timeout is not None and own_timeout >= OWN_TIMEOUT:
            self.set_aside.append(",".join(sorted({str(s.get("code")) for s in found})))
            found, line = [], ""
        if self.mode == "advise" and (found := [*found, *([over] if over else [])]):
            self._add("advised", found, command)
            return "advised", advice(found)
        refusing = [s for s in found if s.get("refuse")]
        if self.mode == "run" and over and not refusing:
            self._add("lengthened", [over], command)
            return "lengthened", ""
        refusing += [over] if over and self.mode == "refuse" else []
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
                 for action in ("advised", "refused", "overrode", "rewritten", "lengthened")}
        return {
            "mode": self.mode,
            **count,
            "no_line": sum(1 for d in self.decisions if d.get("no_line")),  # run: refused, ow had no line for it
            "set_aside": len(self.set_aside),  # ow's suggestions, for a call the model gave OWN_TIMEOUT or more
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
    parser.add_argument("--shell-timeout", type=int, default=120)  # the Bash call's timeout when it gives none
    args = parser.parse_args(argv)
    try:
        event = json.load(sys.stdin)
        tool_input = (event.get("tool_input") or {}) if event.get("tool_name") == "Bash" else {}
        command = tool_input.get("command", "")
        given = tool_input.get("timeout")  # milliseconds
        own = given / 1000 if isinstance(given, (int, float)) and given > 0 else None
        timeout = own or args.shell_timeout
        # In the background, the call returns at once: its waits outlast nothing.
        over = None if tool_input.get("run_in_background") else over_timeout(str(command), timeout)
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
    aside = len(record.set_aside)
    action, text = record.decide(command, suggestions(run, command)[0], over=over, own_timeout=own) if checked \
        else ("", "")
    new += [{"set_aside": code} for code in record.set_aside[aside:]]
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
