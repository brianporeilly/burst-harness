"""What each tool call was, one line in the log, so a run can be followed while it goes.

Strands prints `Tool #N: name` as the model starts a tool call, before its input has streamed. Under it, when
the call runs, the harness prints what it was and, when it has run, how it went:

    Tool #57: sandbox_shell
      #57 > cd /workspace && rm -f scratch/inf_test.db && python3 << 'EOF' import sqlite3 ...  (same as #50, 8th time)
      #57 < exit 1, 2.3 kB

A shell's command; a file tool's path (its contents left out), with its numbers (a range, an offset); anything
else as compact JSON. Newlines are collapsed and the line is cut at `tool_log_chars` (0: neither line). A call
repeats one made before when it is the same tool with the same input, a browser's element references and its
numbers aside: what the cycle check counts (loops.Cycles), so a loop shows at a glance. Tokens the harness sends (git's, a forge's)
and a URL's credentials are masked; a secret written into a command is not, short of the cut.

The `Tool #N` line is Strands' own, kept as it is: local-llm-benchmark reads it. These lines start indented, so
they never match it.
"""

from __future__ import annotations

import json
import re
from typing import Any

from . import loops
from .git import _redact

USERINFO = re.compile(r"(\w+://)[^@/\s]+@")


def _flat(text: str) -> str:
    return " ".join(str(text).split())


def summary(tool_input: Any) -> str:
    """A tool call's input in one line, uncut."""
    if isinstance(tool_input, dict):
        path = tool_input.get("path") or tool_input.get("file_path")
        command = tool_input.get("command")
        if isinstance(path, str):
            # A file editor's command is its action (view, create, str_replace); its text fields are contents.
            action = f"{command} " if isinstance(command, str) and command.isidentifier() else ""
            numbers = " ".join(f"{k}={json.dumps(v)}" for k, v in tool_input.items()
                               if isinstance(v, (int, float)) and not isinstance(v, bool)
                               or isinstance(v, list) and all(isinstance(n, int) for n in v))
            return _flat(f"{action}{path} {numbers}")
        if isinstance(command, str):
            return _flat(command)
    return _flat(json.dumps(tool_input, default=str, ensure_ascii=False))


def outcome(result: Any, exception: Exception | None = None) -> str:
    """How a call went, in a few words: its exit code and output size, or its error's first line."""
    text = loops._text(result)
    if exception is not None or (result or {}).get("status") == "error":
        first = next((line for line in (str(exception) if exception is not None else text).splitlines()
                      if line.strip()), "")
        return f"error: {first.strip()}" if first else "error"
    found = loops.EXIT_CODE.search(text)
    size = len(text.encode())
    shown = f"{size} B" if size < 1000 else f"{size / 1000:.1f} kB"
    return f"exit {found.group(1) or found.group(2)}, {shown}" if found else shown


def _cut(text: str, chars: int) -> str:
    text = USERINFO.sub(r"\1***@", _redact(text))
    return text if len(text) <= chars else text[:chars - 3] + "..."


class ToolLog:
    def __init__(self, chars: int) -> None:
        self.chars = chars
        self.numbers: dict[str, int] = {}  # each call's toolUseId: Strands' number for it
        self.first: dict[str, int] = {}  # each call, by what it was: the number it first had
        self.times: dict[str, int] = {}  # each call, by what it was: how often it has been made

    def line(self, number: Any, name: str, tool_input: Any) -> str:
        call = loops.same_call(name, tool_input)
        self.times[call] = times = self.times.get(call, 0) + 1
        first = self.first.setdefault(call, number)
        again = f"  (same as #{first}, {_nth(times)} time)" if times > 1 else ""
        return f"  #{number} > {_cut(summary(tool_input), self.chars)}{again}"

    def watch(self, agent: Any) -> None:
        """Print its calls' lines under Strands' own. Not for an agent that doesn't print those (callback_handler
        None, a router's), nor with tool_log_chars 0."""
        from strands.handlers.callback_handler import PrintingCallbackHandler
        from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent

        printer = agent.callback_handler
        if not self.chars or not isinstance(printer, PrintingCallbackHandler):
            return

        def numbered(**kwargs: Any) -> None:
            printer(**kwargs)
            use = kwargs.get("event", {}).get("contentBlockStart", {}).get("start", {}).get("toolUse")
            if use:
                self.numbers[str(use.get("toolUseId"))] = printer.tool_count

        def number(use: dict) -> Any:
            return self.numbers.get(str(use.get("toolUseId")), "?")

        def before(event: BeforeToolCallEvent) -> None:
            use = event.tool_use or {}
            print(self.line(number(use), str(use.get("name")), use.get("input")), flush=True)

        def after(event: AfterToolCallEvent) -> None:
            use = event.tool_use or {}
            print(f"  #{number(use)} < {_cut(outcome(event.result, event.exception), self.chars)}", flush=True)

        agent.callback_handler = numbered
        agent.hooks.add_callback(BeforeToolCallEvent, before)
        agent.hooks.add_callback(AfterToolCallEvent, after)


def _nth(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def watch(agent: Any, cfg: Any) -> None:
    """Log the agent's tool calls (the module's docstring), as cfg.tool_log_chars says."""
    ToolLog(getattr(cfg, "tool_log_chars", 160)).watch(agent)
