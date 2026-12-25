"""Noticing a loop: the same tool call failing the same way, again and again.

A model that is stuck (small local ones, most often) tends to repeat itself: the same command, the same error,
a few edits apart. Each failed tool call is remembered by what it was (the tool and its input) and how it failed
(its result, with durations and timestamps taken out, so two runs of one failing test match). The calls need not
be one after another for the warning; for the stop they must be with nothing new working in between.

  loop_warn   (3)  the time it happens: the model is told, in that tool result, to change its approach
  loop_stop   (5)  the time it happens since anything new worked: the agent is stopped once its tools have
                   run. A lead's burst pauses for review, everything committed, with the loop as the next step
                   (HARNESS_RESULT's `said.loop`); a delegate's report says so, and its lead goes on; a job stops

"Anything new worked": a call that succeeded and had not succeeded before (another tool, or other input). It
sets every count toward the stop back to 0, not the warning's. A model retrying a service that is down now and
then, between other work, is not stuck; one alternating a failing call with the same successful one (`ls`)
is. Replayed over local-llm-benchmark's runs, counting every repeat stopped 9 of 298 that went on to finish
well, nearly all retrying a service the task had down on purpose.

0 turns either off. A call counts as failed when its tool raised or returned an error, or when a shell's exit
code is not 0. A call that succeeds is never counted, however often it is repeated.

Cycles (`cycle_window`, `cycle_ratio`, `cycle_stop`) are a loop with every call working and every reply different:
the same few calls over and over (a browser's snapshot, click, fill form, 400 times over, in a run that went on for
2.5 hours). Neither count above sees it. A call repeats when the same tool was called with the same input before,
whatever came of it, a browser's element references aside (each snapshot renumbers them: e16, then f96e16, f97e16),
and every number in it aside: a model writing and running the same probe program as /tmp/probe5.rs, probe6.rs, on
to probe990.rs (1,432 shell calls in 120 minutes, every one different and working) is going round too. The
harness's own record tools (record_progress...) are left out, so obeying a nudge to record doesn't hide the
cycle. When at least cycle_ratio of the last cycle_window calls repeat, the model is told
to step back, and the window starts afresh; at the cycle_stop-th time, the agent is stopped as for a loop. A window
rather than "since anything new": a cycle with one call that differs each time (a CAPTCHA answer guessed afresh) is
still a cycle, while reading a long file a chunk at a time (each chunk the same call, numbers aside) takes more
than cycle_ratio of a window in chunks to look like one: 31 in 50 calls.

Replayed over 422 local-llm-benchmark runs (21,488 tool calls), window 50, ratio 0.6, stop at the 3rd: it stopped
6 runs, all stuck (the same `ls` 380 times, `pytest -v` 72 times, finish_with_pr with one body 44 times, a tracker
down on purpose, two CAPTCHA loops; the 150-minute one at call 204 of 1,255), and no good run. It warned some good
ones (browser runs re-snapshotting, finish_with_pr retried until it went through) and they went on. One notch
looser (ratio 0.5, window 30) stopped good runs, as did stopping at the 2nd warning. Numbers aside, replayed over
769 runs' transcripts (37,023 calls, each run's last window of them): 3 more stopped, all failed ones, and no good
run more.

Repeats (`repeat_notice`) are the other kind of loop: every call succeeds and differs, but the replies keep
restating the same thing ("the picture is now clear: X is done, this session's job is Y..."), each restatement
priming the next. A reply repeats when its first REPEAT_WORDS content words overlap (Jaccard, at least
REPEAT_OVERLAP) those of 2 of the REPEAT_LOOKBACK replies before it. Paraphrase defeats n-grams, which is why it is
words. One such reply is often a model working on one thing with one vocabulary; two within REPEAT_CLOSE replies of
each other is a loop, and from then on each repeat tells the model, in its next tool result, that it is settled
(metrics' `repeats`). Replayed over 350 local-llm-benchmark and cluster runs, it fired in 11, nearly all models
restating the same plan or the same failed finish_with_pr; in the cluster run it came from, at the first of the
recaps that went on for 35 minutes.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

STOPPED = "harness_loop"
REPEAT_WORDS, REPEAT_OVERLAP, REPEAT_LOOKBACK, REPEAT_CLOSE, REPEAT_MIN = 60, 0.3, 6, 3, 8
STOPWORDS = frozenset(
    "the a an and or of to in is are was were be been it this that with for on as at by from i i'm my we our now "
    "let me have has not no but so can will should which what then there their its into all any also just only more "
    "most other some such than too very".split())
REPEATING = ("\n[harness] Your recent replies keep restating the same summary. It is settled: don't restate it. Take "
             "the next step with a tool call, and record anything new in the task document.")
REPEATING_DELEGATE = ("\n[harness] Your recent replies keep restating the same summary. It is settled: take the "
                      "next step, or report.")  # in request_state: the stop was a loop's (agent._call does not restart it)

CYCLING = ("\n[harness] Of your last {window} tool calls, {repeated} repeated calls you had already made, with the "
           "same input: you are going round in a cycle. Doing it again will not get a different result. Step back: "
           "what are you trying to get, and why hasn't it come? Try something different, or pause_for_review with "
           "what is blocking you.")
CYCLING_DELEGATE = ("\n[harness] Of your last {window} tool calls, {repeated} repeated calls you had already made, "
                    "with the same input: you are going round in a cycle. Try something different, or stop and "
                    "report what is blocking you.")
# A browser's element references, renumbered by each snapshot: the same button is e16, then f96e16, f97e16.
ELEMENT_REF = re.compile(r"^(f\d+)?e\d+$")
REF_FIELDS = frozenset({"ref", "target"})


NUMBER = re.compile(r"\d+")


def _unref(value: Any) -> Any:
    """A tool's input with a browser's element references (in "ref" and "target") as "#"."""
    if isinstance(value, dict):
        return {k: "#" if k in REF_FIELDS and isinstance(v, str) and ELEMENT_REF.match(v) else _unref(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_unref(v) for v in value]
    return value


def _numberless(value: Any) -> Any:
    """A tool's input with every number in it as "#": in its text, and a number of its own (an offset)."""
    if isinstance(value, str):
        return NUMBER.sub("#", value)
    if isinstance(value, dict):
        return {k: _numberless(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_numberless(v) for v in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "#"
    return value


def same_call(name: str, tool_input: Any) -> str:
    """What a call was, for the cycle check and the tool log's "same as": its tool and input, a browser's element
    references and every number aside (/tmp/probe5.rs, then /tmp/probe6.rs, is the same call)."""
    return _key(name, _numberless(_unref(tool_input)))


# The harness's own record tools: called again and again by design (and when nudged), so they neither make nor
# break a cycle.
RECORD_TOOLS = frozenset({"read_task_doc", "update_task_doc", "record_progress", "record_decision", "add_backlog",
                          "tick_criterion", "amend_plan", "current_milestone", "read_plan", "check_plan"})

WARNING = ("\n[harness] This exact call has now failed the same way {count} times. Repeating it will not help: "
           "change your approach (read the error, look at the code it points to, try something else), or "
           "pause_for_review with what is blocking you.")
WARNING_DELEGATE = ("\n[harness] This exact call has now failed the same way {count} times. Repeating it will not "
                    "help: change your approach, or stop and report what is blocking you.")

# Run to run noise in an error: durations (0.52s, 1.2 seconds, 12ms), clock times and dates, memory addresses.
NOISE = re.compile(r"\d+(\.\d+)?\s?(ms|s|sec|seconds)\b|\d{4}-\d\d-\d\d[T ][\d:.]+Z?|\b\d\d:\d\d:\d\d(\.\d+)?|0x[0-9a-f]+")
EXIT_CODE = re.compile(r'"?exit_code"?\s*[:=]\s*(-?\d+)|exit (?:code|status) (-?\d+)', re.I)


def _text(result: Any) -> str:
    parts = []
    for block in (result or {}).get("content") or []:
        if "text" in block:
            parts.append(str(block["text"]))
        elif "json" in block:
            parts.append(json.dumps(block["json"], sort_keys=True))
    return "\n".join(parts)


def failed(result: Any, exception: Exception | None = None) -> bool:
    if exception is not None or (result or {}).get("status") == "error":
        return True
    found = EXIT_CODE.search(_text(result))
    return bool(found) and int(found.group(1) or found.group(2)) != 0


def _key(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def _words(text: str) -> frozenset[str]:
    found = (w for w in re.findall(r"[a-z0-9_]+", text.lower()) if len(w) > 2 and w not in STOPWORDS)
    return frozenset(w for _, w in zip(range(REPEAT_WORDS), found))


def _overlap(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


class Repeats:
    """Replies restating the same thing, though every call works (the module's docstring)."""

    def __init__(self) -> None:
        self.replies: list[frozenset[str]] = []  # each reply with text: its first content words
        self.flagged: list[int] = []  # which of them repeated earlier ones

    def note(self, text: str) -> bool:
        """Count a reply's text. True when it is a repeat of a loop: the model should be told."""
        if not text.strip():
            return False
        words, at = _words(text), len(self.replies)
        earlier = self.replies[max(0, at - REPEAT_LOOKBACK):]
        self.replies.append(words)
        if len(words) < REPEAT_MIN or sum(_overlap(words, e) >= REPEAT_OVERLAP for e in earlier) < 2:
            return False
        close = any(at - before <= REPEAT_CLOSE for before in self.flagged)
        self.flagged.append(at)
        return close


class Cycles:
    """The same calls over and over, though they work (the module's docstring)."""

    def __init__(self, window: int, ratio: float, stop: int) -> None:
        self.window, self.ratio, self.stop = window, ratio, stop
        self.made: set[str] = set()  # every call made, by what it was
        self.recent: list[bool] = []  # the last `window` calls: whether each repeated an earlier one
        self.times = 0  # how often a cycle was found
        self.repeated = 0  # of the window that found the last one, how many calls repeated

    def note(self, name: str, tool_input: Any) -> int:
        """Count a call. The how-many-th cycle this call completes (the model should be told), or 0."""
        if not self.window or name in RECORD_TOOLS:
            return 0
        call = same_call(name, tool_input)
        self.recent.append(call in self.made)
        self.made.add(call)
        del self.recent[:-self.window]
        if len(self.recent) < self.window or sum(self.recent) < self.ratio * self.window:
            return 0
        self.times += 1
        self.repeated = sum(self.recent)
        self.recent.clear()  # told: a whole window more before it is told again
        return self.times


class Loops:
    def __init__(self, cfg: Any, *, delegate: bool = False) -> None:
        self.warn, self.stop = cfg.loop_warn, cfg.loop_stop
        self.repeats = Repeats() if getattr(cfg, "repeat_notice", True) else None
        self.cycles = Cycles(getattr(cfg, "cycle_window", 0), getattr(cfg, "cycle_ratio", 0.8),
                             getattr(cfg, "cycle_stop", 0))
        self.cycled = 0  # the cycle the last call completed, its model still to be told; 0 for none
        self.delegate = delegate
        self.seen: dict[str, int] = {}  # each failure, how often: for the warning
        self.streak: dict[str, int] = {}  # each failure, how often since anything new worked: for the stop
        self.worked: set[str] = set()  # the calls that have succeeded
        self.reason = ""

    def note(self, name: str, tool_input: Any, result: Any, exception: Exception | None = None) -> int:
        """Count a call, if it failed: how many times it has failed this way (0 for one that did not fail). A
        cycle it completes (Cycles) is in `cycled`, and its stop in `reason`."""
        self.cycled = self.cycles.note(name, tool_input)
        if self.cycled and self.cycles.stop and self.cycled >= self.cycles.stop and not self.reason:
            self.reason = (f"going round in a cycle: {self.cycled} times, at least {self.cycles.ratio:.0%} of "
                           f"{self.cycles.window} tool calls in a row repeated earlier ones (the last: {name})")
        if not failed(result, exception):
            call = _key(name, tool_input)
            if call not in self.worked:  # something new worked: the model is getting somewhere
                self.worked.add(call)
                self.streak.clear()
            return 0
        how = str(exception) if exception is not None else _text(result)
        key = _key(name, tool_input, NOISE.sub("#", how))
        self.seen[key] = count = self.seen.get(key, 0) + 1
        self.streak[key] = streak = self.streak.get(key, 0) + 1
        if self.stop and streak >= self.stop and not self.reason:
            command = json.dumps(tool_input, default=str)
            self.reason = (f"the same {name} call failed the same way {streak} times with nothing new working "
                           f"in between ({command[:150] + '...' if len(command) > 150 else command})")
        return count

    def watch(self, agent: Any) -> None:
        if not (self.warn or self.stop or self.repeats or self.cycles.window):
            return
        from strands.hooks import AfterToolCallEvent, MessageAddedEvent

        from . import metrics

        told: list[bool] = [False]  # a repeat's notice, still to go into the next tool result

        def added(event: MessageAddedEvent) -> None:
            message = event.message or {}
            if self.repeats is None or message.get("role") != "assistant":
                return
            text = " ".join(str(block.get("text", "")) for block in message.get("content") or []
                            if isinstance(block, dict) and "text" in block)
            if self.repeats.note(text):
                metrics.count(event.agent, "repeats")
                told[0] = True

        def after_call(event: AfterToolCallEvent) -> None:
            use = event.tool_use or {}
            count = self.note(str(use.get("name")), use.get("input"), event.result, event.exception)
            notes = []
            if self.warn and count == self.warn:
                notes.append((WARNING_DELEGATE if self.delegate else WARNING).format(count=count))
            if told[0]:
                notes.append(REPEATING_DELEGATE if self.delegate else REPEATING)
                told[0] = False
            if self.cycled:
                metrics.count(event.agent, "cycles")
                notes.append((CYCLING_DELEGATE if self.delegate else CYCLING).format(
                    window=self.cycles.window, repeated=self.cycles.repeated))
            if notes and isinstance(event.result, dict):
                event.result = {**event.result, "content": [*(event.result.get("content") or []),
                                                            *({"text": note} for note in notes)]}
            if self.reason:
                event.invocation_state.setdefault("request_state", {})[STOPPED] = True
                event.agent.cancel(after_current_tools=True)

        agent.hooks.add_callback(MessageAddedEvent, added)
        agent.hooks.add_callback(AfterToolCallEvent, after_call)


NEXT_STEP = ("Stopped in a loop: {reason}. Look at why it keeps failing before carrying on; continuing starts "
             "afresh.")


def pause(ctx: Any) -> bool:
    """Pause a lead's burst stopped in a loop, unless it ended some other way meanwhile. True if it did."""
    loops = ctx.loops
    if loops is None or not loops.reason or ctx.terminal or ctx.waiting:
        return False
    from . import terminal

    print(f"\n! Stopped in a loop: {loops.reason}.", flush=True)
    try:
        print(terminal.pause(ctx, summary=f"Stopped in a loop: {loops.reason}.",
                             next_step=NEXT_STEP.format(reason=loops.reason), by_harness=True))
    except Exception as err:  # noqa: BLE001 -- the run ends either way; the sandbox is kept with the work
        print(f"! Could not pause: {type(err).__name__}: {err}")
    ctx.said = {**ctx.said, "loop": loops.reason}
    return True


def of(ctx: Any) -> Loops:
    """The lead's, made the first time it is asked for."""
    if ctx.loops is None:
        ctx.loops = Loops(ctx.cfg)
    return ctx.loops
