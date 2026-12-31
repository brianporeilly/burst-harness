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

A line that starts an `ow run` of a command already running as an ow job, in the same directory, starts a
second one to compete with the first (`already_running`): advise says so, refuse refuses it, and run waits on
the running job instead (`rewaited`): that `ow run` becomes `ow wait JOB` with its wait options, or `echo JOB`
when it didn't wait, so the rest of the line works as it was. ow's own replacement line is checked the same
way. In refuse and run, the third try of the same line is let through, as with ow's suggestions.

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
import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MODES = ("off", "prompt", "advise", "refuse", "run")
CHECKED = ("advise", "refuse", "run")
WAIT_SECONDS = 100  # each `ow wait` in a `line` waits this long at most
WAIT_MARGIN = 60  # and the rest of the line this long, for its shell call's timeout
WAIT_DEFAULT = 540  # ow's own --timeout when none is given: 9 minutes
LIMIT = "OUTWAIT_SHELL_TIMEOUT"  # what tells ow how long the shell call may run
TAGS = "OUTWAIT_TAGS"  # tags each job started where it is set
FOLLOWS_LIMIT = (0, 5)  # the first ow whose waits without a --timeout end before LIMIT
WAIT_MOST = 1800  # run: the longest timeout given to a shell call for its waits
OWN_TIMEOUT = WAIT_SECONDS + WAIT_MARGIN  # a call the model gave this long or longer: ow's suggestions set aside
OVERRIDE_AT = 3  # the time the same refused line is let through
DECISIONS_KEPT = 100  # in numbers(): the first this many, each command cut to COMMAND_CHARS
COMMAND_CHARS = 200

# A shell line that runs ow: the model took it up.
USES_OW = re.compile(r"(?:^|[\s;&|(`]|\$\()ow\s+(?:run|wait|read|status|watch|kill|ls)\b")
STARTS_JOB = re.compile(r"\bow\s+run\b")  # a line that may start one: only then are the running jobs looked up
RUNNING = "ow ls --all --state starting,running --json"
RUN_VALUES = frozenset({"--name", "--tag", "--env", "--cwd", "--io", "--color-env", "--max-log", "--until", "--fail-on",
                        "--stall", "--timeout", "--tail", "--max-bytes"})  # `ow run`'s options that take a value
WAIT_OPTIONS = frozenset({"--until", "--fail-on", "--stall", "--timeout", "--tail", "--max-bytes", "--json"})
OW_WRAPPER = ("sh", "-c", 'exec "$@" 2>&1', "sh")  # how ow's own `line` runs a command: left out to compare
DIRECTORY = frozenset({"cd", "pushd", "popd"})  # before an `ow run` in the line: its directory isn't known


def check_mode(mode: str) -> str:
    if mode not in MODES:
        raise ValueError(f"ow_hook must be one of {', '.join(MODES)} (got {mode!r}).")
    return mode


def suggestions(run: Callable[[str], tuple[int, str]], command: str, *,
                background: bool = False, limit: float | None = None) -> tuple[list[dict[str, Any]], str]:
    """ow's suggestions for one line, and its `line` to run instead ("" when it gives none); `run(shell)` gives a
    shell command's exit code and output. Nothing when it has no suggestion, or the check could not be made.
    `background`: the line runs in the background (Claude Code's run_in_background), where ow lets wait loops and
    sleeps pass. `limit`: the seconds the line's call may run, which the waits ow suggests keep to (0.4.0; an
    older ow suggests 100 s)."""
    flags = " --background" if background else ""
    told = f"{LIMIT}={duration(limit)} " if limit else ""
    code, out = run(f"{told}ow suggest --json{flags} -- {shlex.quote(command)}")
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


def duration(seconds: float) -> str:
    """Seconds as ow reads them, rounded down to whole ones: at least 1."""
    return f"{max(1, int(seconds))}s"


def follows_limit(run: Callable[[str], tuple[int, str]]) -> bool:
    """Whether the ow there keeps its waits to LIMIT. False without ow, or when its version can't be told."""
    code, out = run("ow --version")
    found = re.search(r"(\d+)\.(\d+)", out) if code == 0 else None
    return bool(found) and (int(found.group(1)), int(found.group(2))) >= FOLLOWS_LIMIT


def default_wait(run: Callable[[str], tuple[int, str]], limit: float) -> float:
    """The seconds an ow wait without a --timeout takes at most, in a call told `limit` (LIMIT): from FOLLOWS_LIMIT
    on, 20 s less than the limit, or a sixth less when that is shorter. Before it, or when ow's version can't be
    told, WAIT_DEFAULT."""
    if not follows_limit(run):
        return WAIT_DEFAULT
    limit = max(1, int(limit))
    return max(1, int(limit - min(limit / 6, 20)))


def _timeout(options: list[str], default: float) -> float:
    """The --timeout the options give: the last one, as ow takes it (0.3.0: a repeated one is no error)."""
    found = default
    for i, option in enumerate(options):
        value = option[len("--timeout="):] if option.startswith("--timeout=") else (
            options[i + 1] if option == "--timeout" and i + 1 < len(options) else None)
        if value is not None and (seconds := _seconds(value)) is not None:
            found = seconds
    return found


def waits(command: str, default: float = WAIT_DEFAULT) -> float:
    """The seconds a shell line's ow waits can take, one after another: each `ow wait`, and each `ow run` that
    waits (--wait, --until, --fail-on, --stall), up to its --timeout (`default` when none is given; `none`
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
                total += _timeout(options, default)
            i = end
            continue
        start = tokens[i] in SEPARATORS or tokens[i] in STARTS
        i += 1
    return total


@dataclass
class Running:
    """The ow jobs running (`ow ls --json`'s) and the directory the line runs in; `started`: looked up after the
    line ran, so one of them is its own."""

    cwd: str
    jobs: list[dict[str, Any]] = field(default_factory=list)
    started: bool = False


def running(run: Callable[[str], tuple[int, str]], cwd: str | None = None, *, started: bool = False) -> Running | None:
    """The jobs running, and the directory: `cwd`, or the one `run` runs in. None when it can't be told."""
    code, out = run(RUNNING if cwd else f"pwd && {RUNNING}")
    if code != 0:
        return None
    here, _, listed = (cwd + "\n" + out if cwd else out).partition("\n")
    try:
        jobs = json.loads(listed).get("jobs") or []
    except (ValueError, AttributeError):
        return None
    return Running(here.strip(), [j for j in jobs if isinstance(j, dict)], started) if here.strip() else None


def _words(command: str) -> list[tuple[str, int, int]]:
    """The line's words, each with where it starts and ends in the line; [] for a line that can't be read."""
    text = command.replace("\n", ";")  # the same length: the places are the line's own
    lexer = shlex.shlex(io.StringIO(text), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    words = []
    try:
        while True:
            before = lexer.instream.tell() - len(lexer._pushback_chars)
            word = lexer.get_token()
            if word is None:
                return words
            end = lexer.instream.tell() - len(lexer._pushback_chars)
            start = before + len(text[before:]) - len(text[before:].lstrip())
            while end > start and text[end - 1].isspace():
                end -= 1
            words.append((word, start, end))
    except ValueError:
        return []


def _ends(word: str) -> bool:
    """A word that ends a simple command's words: only punctuation (`;`, `&&`, `)`, `>`, `);`...)."""
    return bool(word) and set(word) <= set("();<>|&")


def _plain(argv: list[str]) -> tuple[str, ...]:
    return tuple(argv[len(OW_WRAPPER):] if tuple(argv[:len(OW_WRAPPER)]) == OW_WRAPPER else argv)


def duplicate(command: str, now: Running | None) -> dict[str, Any] | None:
    """The harness's own suggestion, ow's shape, when the line's `ow run` starts a command already running as a
    job in the same directory; its `line` waits on that job instead."""
    if now is None or not now.jobs or not STARTS_JOB.search(command):
        return None
    words = _words(command)
    found: list[tuple[int, int, str, list[str], dict[str, Any], dict[str, Any] | None]] = []
    i, start, moved = 0, True, False
    while i < len(words):
        word = words[i][0]
        if start and word in DIRECTORY:
            moved = True
        if start and word == "ow" and i + 1 < len(words) and words[i + 1][0] == "run":
            end = i + 2
            while end < len(words) and not _ends(words[end][0]):
                end += 1
            args = [w[0] for w in words[i + 2:end]]
            j = 0
            while j < len(args) and args[j].startswith("-") and args[j] != "--":
                j += 2 if args[j] in RUN_VALUES else 1
            options, argv = args[:j], args[j + 1:] if j < len(args) and args[j] == "--" else args[j:]
            cwd = _value(options, "--cwd")
            where = os.path.normpath(os.path.join(now.cwd, cwd)) if cwd else now.cwd
            if argv and not (moved and not (cwd and cwd.startswith("/"))):
                same = sorted((job for job in now.jobs if _plain([str(a) for a in job.get("argv") or []]) == _plain(argv)
                               and os.path.normpath(str(job.get("cwd") or "")) == where),
                              key=lambda job: job.get("created_unix_ms") or 0)
                if len(same) > (1 if now.started else 0):
                    found.append((words[i][1], words[end - 1][2], shlex.join(_plain(argv)), options, same[0],
                                  same[-1] if now.started else None))
            i = end
            continue
        start = _ends(word) and bool(set(word) & set(";&|(")) or word in STARTS
        i += 1
    if not found:
        return None
    line = command
    for begin, end, _, options, job, _ in reversed(found):
        line = line[:begin] + _instead(str(job.get("id")), options) + line[end:]
    _, _, what, _, job, new = found[0]
    job_id = str(job.get("id"))
    since = f" for {float(job['elapsed_s']):.0f}s" if isinstance(job.get("elapsed_s"), (int, float)) else ""
    started = f"; this call started another ({new.get('id')}), and" if new else ", and another run"
    return {"code": "already_running", "refuse": True, "job": job_id, "line": line,
            "why": f"`{what}` is already running as ow job {job_id}{since}{started} the two compete for the machine, "
                   "so neither may finish in time.",
            "use": f"`ow wait {job_id} --timeout 100s` waits for it again; if the code changed since it started, "
                   f"`ow kill {job_id}` first" + (f", and `ow kill {new.get('id')}` stops the new one" if new else "")}


def _value(options: list[str], name: str) -> str | None:
    for i, option in enumerate(options):
        if option.startswith(f"{name}="):
            return option[len(name) + 1:]
        if option == name and i + 1 < len(options):
            return options[i + 1]
    return None


def _instead(job_id: str, options: list[str]) -> str:
    """What waits on job_id in place of an `ow run` with these options: `ow wait` with its wait options when it
    waited, else `echo` of the id it would have printed."""
    if not any(o.split("=")[0] in RUN_WAITS for o in options):
        return f"echo {shlex.quote(job_id)}"
    kept, i = [], 0
    while i < len(options):
        name = options[i].split("=")[0]
        takes = name in RUN_VALUES and "=" not in options[i]
        if name in WAIT_OPTIONS:
            kept += options[i:i + 2] if takes else options[i:i + 1]
        i += 2 if takes else 1
    return shlex.join(["ow", "wait", job_id, *kept])


def over_timeout(command: str, timeout: float, run: Callable[[str], tuple[int, str]] | None = None,
                 limit: float | None = None) -> dict[str, Any] | None:
    """The harness's own suggestion, ow's shape, when a line's ow waits could outlast its shell call. `run`, to ask
    which ow is there: a newer one keeps its waits to `limit`, what it is told of the call (its timeout, when
    not given)."""
    seconds = waits(command)
    if seconds >= timeout and run is not None:
        seconds = waits(command, default_wait(run, limit or timeout))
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


def rewaited(job_id: str, line: str) -> str:
    return (f"[harness] outwait: what this started was already running as ow job {job_id}, so this ran as `{line}`, "
            f"waiting on that job instead of starting another. If the code changed since it started, "
            f"`ow kill {job_id}` and run it again.")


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
        self.capped: list[float] = []  # the seconds asked for by each call cut to shell_timeout_max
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
               over: dict[str, Any] | None = None, own_timeout: float | None = None,
               now: Running | None = None) -> tuple[str, str]:
        """In this mode, for this line, ow's suggestions and its `line`, and over_timeout()'s: the action ("",
        advised, refused, overrode, rewritten, lengthened, rewaited) and its text (the advice, the refusal's
        reason, or the line to run). `own_timeout`, the seconds the model gave the call itself (None: it gave
        none): at OWN_TIMEOUT or more, ow's suggestions are set aside. `now`, the jobs running, for duplicate()."""
        if found and self.mode in CHECKED and own_timeout is not None and own_timeout >= OWN_TIMEOUT:
            self.set_aside.append(",".join(sorted({str(s.get("code")) for s in found})))
            found, line = [], ""
        dup = duplicate(command, now) if self.mode in CHECKED else None
        if self.mode == "advise" and (found := [*found, *([over] if over else []), *([dup] if dup else [])]):
            self._add("advised", found, command)
            return "advised", advice(found)
        refusing = [s for s in found if s.get("refuse")]
        if self.mode == "run" and dup and self._tried("rewaited", command) + 1 < OVERRIDE_AT:
            self._add("rewaited", [dup], command)
            return "rewaited", dup["line"]
        if self.mode == "run" and over and not refusing:
            self._add("lengthened", [over], command)
            return "lengthened", ""
        refusing += [s for s in (over, dup) if s] if self.mode == "refuse" else []
        if self.mode not in ("refuse", "run") or not refusing:
            return "", ""
        if self.mode == "run" and line:
            if (again := duplicate(line, now)) and self._tried("rewaited", command) + 1 < OVERRIDE_AT:
                self._add("rewaited", [*refusing, again], command)
                return "rewaited", again["line"]
            self._add("rewritten", refusing, command)
            return "rewritten", line
        if self._tried("refused", command) + 1 >= OVERRIDE_AT:
            self._add("overrode", refusing, command)
            return "overrode", ""
        self._add("refused", refusing, command, no_line=self.mode == "run")
        return "refused", refusal(refusing)

    def _tried(self, action: str, command: str) -> int:
        return sum(1 for d in self.decisions if d["action"] == action and d["command"] == command)

    def _add(self, action: str, found: list[dict[str, Any]], command: str, *, no_line: bool = False) -> None:
        job = next((str(s["job"]) for s in found if s.get("job")), "")
        self.decisions.append({"action": action, "code": ",".join(sorted({str(s.get("code")) for s in found})),
                               "command": command, "next": None, **({"no_line": True} if no_line else {}),
                               **({"job": job} if job else {})})

    def numbers(self) -> dict[str, Any]:
        """HARNESS_RESULT's metrics.ow."""
        count = {action: sum(1 for d in self.decisions if d["action"] == action)
                 for action in ("advised", "refused", "overrode", "rewritten", "lengthened", "rewaited")}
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
    parser.add_argument("--ow-limit", type=int)  # the seconds LIMIT tells ow, in every call; None: LIMIT is not set
    args = parser.parse_args(argv)
    try:
        event = json.load(sys.stdin)
        tool_input = (event.get("tool_input") or {}) if event.get("tool_name") == "Bash" else {}
        command = tool_input.get("command", "")
        given = tool_input.get("timeout")  # milliseconds
        own = given / 1000 if isinstance(given, (int, float)) and given > 0 else None
        timeout = own or args.shell_timeout
        # In the background, the call returns at once: its waits outlast nothing.
        background = tool_input.get("run_in_background") is True
        over = None if background else over_timeout(str(command), timeout, run if args.ow_limit else None,
                                                        args.ow_limit)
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
    now = running(run, str(event.get("cwd") or os.getcwd()), started=args.phase == "post") \
        if checked and STARTS_JOB.search(command) else None
    action, text = record.decide(command, suggestions(run, command, background=background, limit=timeout)[0], over=over, own_timeout=own, now=now) \
        if checked else ("", "")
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
