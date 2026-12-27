"""The single agent factory.

Strands does not snapshot tools, model config, hooks, or interventions -- only
messages and state. So resume depends on rebuilding the agent identically, which
is why there is exactly one construction path.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import signal
import threading
import weakref
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from strands import Agent, tool
from strands.agent.conversation_manager import SlidingWindowConversationManager
from strands.agent.conversation_manager.compression.pin_message import is_pinned
from strands.hooks import AfterToolsEvent
from strands.session import SnapshotSessionManager
from strands.storage import LocalFileStorage
from strands.types.exceptions import MaxTokensReachedException
from strands.vended_plugins.context_offloader import ContextOffloader
from strands.vended_plugins.skills import AgentSkills
from strands.vended_tools import handoff_to_user, shell

from . import (agents, budget, handover, images, loops, mcp, metrics, ow_hook, ow_policy, repo_rules, resources,
               setup_round, skills, steering, terminal, tool_log, transcript)
from .exec_sandbox import WRITING, file_tools
from .exec_target import ExecTarget, LocalTarget
from .guardrails import GitGuardrails
from .models import build_model, model_name, retry_strategy
from .tools import STOPPED, HarnessContext, make_tools

if TYPE_CHECKING:
    from .config import HarnessConfig

logger = logging.getLogger(__name__)

# Fixed so a resumed run addresses the same snapshot; the session id is the slug.
AGENT_ID = "harness"

SYSTEM_PROMPT = """You are a coding agent working in one git repository on one task.

Working in: {repo}
Branch: {branch} — already created from {remote}/{base} by the harness. Do not create or switch branches.
To take in newer commits from {remote}/{base}, merge it. Don't rebase or amend commits already pushed: the harness \
pushes without force.
Task document: {doc}

How to work:
- Call read_task_doc first, unless the prompt already gives you the task document. It is the authoritative record of this task and what has already happened. Trust it over re-deriving context by reading the codebase.
- Keep it current with update_task_doc as you go. Done is outcomes, not narrative. Decisions is why. Open questions is what you need a human to settle.
- The document is size-capped. If a write is rejected, summarise rather than append.
- Use handoff_to_user to ask a question mid-task; you will be resumed with the answer.
- The shell stops a command after {shell_timeout} seconds unless you pass a longer `timeout` (in seconds): give a build or a test run as long as it needs, rather than backgrounding it.

End every session in exactly one terminal state:
- finish_with_pr — the work is reviewable.
- pause_for_review — the work is mid-flight, not yet usable, or blocked on a decision. It commits everything so nothing is stranded.
- abandon — the task should not continue.

Never leave uncommitted changes behind. If you are unsure which state applies, use pause_for_review."""

# A project's (project.py): its PLAN.md and PROGRESS.md are the record, kept through the tools.
PROJECT_SYSTEM_PROMPT = """You are a coding agent working in one git repository on one project.

Working in: {repo}
Branch: {branch} — already created from {remote}/{base} by the harness. Do not create or switch branches.
To take in newer commits from {remote}/{base}, merge it. Don't rebase or amend commits already pushed: the harness \
pushes without force.

This repo is a project with a plan. PLAN.md is the contract: the goal, the design, and a roadmap of milestones, each with acceptance criteria (Accept items, M3.1, M3.2...). PROGRESS.md says where the work stands, DECISIONS.md why things are as they are, BACKLOG.md what is out of scope. These files and git are the whole record: the next session has nothing else.

How to work:
- Start from the current milestone: it is in your first prompt, and current_milestone gives it again. Read other parts of PLAN.md with read_plan only when an item needs them; don't read the whole plan.
- If FEEDBACK.md or the burst's message changes the work, do that first.
- Work through the current milestone's Accept items in order, each with its tests. When one is met, tick_criterion it with the evidence (the test or command, and its result), then commit.
- Record as you go, tersely, with the tools; don't edit PLAN.md, PROGRESS.md, DECISIONS.md or BACKLOG.md by hand. record_progress for a finished step, the next step, a blocker, a blocker resolved, or a measurement; record_decision for a choice or a deviation from the plan, and why; add_backlog for anything outside the plan, rather than building it.
- If the work shows the plan is wrong (an item that can't be met as written, a milestone too big for one PR, a step it missed), change it with amend_plan and say why. The reviewer sees every change first.
- Don't restate the situation in your replies: say only what is new.
- Use handoff_to_user to ask a question mid-task; you will be resumed with the answer.
- The shell stops a command after {shell_timeout} seconds unless you pass a longer `timeout` (in seconds): give a build or a test run as long as it needs, rather than backgrounding it.

End every session in exactly one terminal state:
- finish_with_pr — the current milestone's Accept items are met and the work is reviewable.
- pause_for_review — the work is mid-flight, not yet usable, or blocked on a decision. It commits everything so nothing is stranded.
- abandon — the task should not continue.

Never leave uncommitted changes behind. If you are unsure which state applies, use pause_for_review."""

def _limits(target: Any, sees: bool = False) -> str:
    """The sandbox's memory limit, its build cache, its toolchain, Flutter's Android SDK and its screenshot tools, for the prompt
    (resources.py): paragraphs, or "". `sees`: the agent has view_image."""
    lines = [line for line in (resources.note(target), resources.cache_note(target), resources.toolchain_note(target),
                               resources.android_note(target),
                               resources.shots_note(target, see="view_image" if sees else "")) if line]
    return "".join(f"\n\n{line}" for line in lines)


# Added to the lead's prompt when it has a delegate tool.
LEAD_PROMPT = """

Other agents can take pieces of this work, with the delegate tool:
{roster}
Hand a piece to the one it suits when that is cheaper or better than doing it yourself. A delegate starts with no \
context: say everything it needs, including what to leave alone. It does not commit; you do, and you decide when \
the work is done, so check what it reports before relying on it."""

DELEGATE_PROMPT = """You are helping a lead agent with one piece of a larger piece of work.

Working in: {repo}

Do the piece you are given, and nothing else. Do not commit, push, or switch branches: the lead does that. When you \
are done, reply with a short report: what you did (the files you changed), what you found, and anything left \
unresolved. That reply is all the lead sees of your work."""

# Added for a read-only profile (see agents.py), before its own prompt.
READ_ONLY_PROMPT = """

You are read-only: read, run and report, but change no files. What needs changing goes in your report, for the \
lead to do."""

# A read-only delegate's checkout, compared before and after: a hash per file
# that differs from HEAD (changed or untracked), and the tracked files deleted.
CHANGED_FILES = ("if git rev-parse --git-dir >/dev/null 2>&1; then "
                 "git ls-files -m -o --exclude-standard -z | xargs -0 -r sha256sum 2>/dev/null; "
                 "git ls-files -d | sed 's/^/deleted  /'; else exit 3; fi")
CHANGED_SHOWN = 20

# The most of a delegate's report that goes back to the lead.
REPORT_CHARS = 12000


# Where the context offloader keeps large tool results when the target is not
# this machine. Strands binds the offloader's storage to the agent's sandbox, so
# its path is one in the target; the driver's state_dir does not exist there.
SANDBOX_OFFLOAD_DIR = "/tmp/burst-harness-offload"


def offload_storage(target: ExecTarget, state_dir: str) -> LocalFileStorage:
    """Storage for ContextOffloader: state_dir for a local target, else a path in the target."""
    return LocalFileStorage(state_dir if isinstance(target, LocalTarget) else SANDBOX_OFFLOAD_DIR)


class ChunkedWindow(SlidingWindowConversationManager):
    """The sliding window, trimmed in chunks rather than a message at a time.

    Upstream trims back to exactly `window_size` before every model call once a
    run is past it, so the oldest message changes on every call. Prompt caching
    is a prefix match, so every call then re-reads the whole conversation:
    llama-server re-processes it, Anthropic bills it as uncached input. Measured
    on long local runs, that was 55-78% of wall time. Cutting back to half the
    window (or half the conversation, when proactive compression fires before
    the window is full) keeps the prefix stable until the next cut. A context
    overflow (`e` set) is left to upstream, which truncates tool results first.
    """

    def __init__(self, *args: Any, on_cut: Callable[[], str] | None = None, **kwargs: Any) -> None:
        """on_cut: more for the note left where the conversation was cut (a task's document and git)."""
        super().__init__(*args, **kwargs)
        self.on_cut = on_cut

    def reduce_context(self, agent: Agent, e: Exception | None = None, **kwargs: Any) -> None:
        before = len(agent.messages)
        try:
            if e is not None or self.window_size == 0:
                return super().reduce_context(agent, e, **kwargs)
            full = self.window_size
            self.window_size = max(min(full, len(agent.messages)) // 2, 2)
            try:
                super().reduce_context(agent, **kwargs)
            finally:
                self.window_size = full
            return None
        finally:
            if (dropped := before - len(agent.messages)) > 0:
                metrics.count(agent, "window_drops", dropped)
                metrics.count(agent, "window_cuts")
                transcript.cut(agent, dropped, before)
                self._note(agent, dropped)

    def _note(self, agent: Agent, dropped: int) -> None:
        """Say where the conversation was cut, on the first message after the pinned ones that the model's
        side didn't write. Without it a model finds its own earlier work gone without being told, and, seeing
        the task's first prompt again at the top, takes it that it is starting over. Only the latest cut's note
        is kept. Every cut breaks the prompt cache's prefix anyway, so the note costs nothing more."""
        messages = agent.messages
        for message in messages:
            message["content"][:] = [block for block in message["content"] if not _is_cut_note(block)]
        at = next((i for i, message in enumerate(messages)
                   if message["role"] == "user" and not is_pinned(messages, i) and i > 0), None)
        if at is None:
            return
        more = ""
        if self.on_cut is not None:
            try:
                more = self.on_cut()
            except Exception as err:  # noqa: BLE001 -- the note is a help; the cut stands either way
                logger.warning("Could not add to the note at a window cut: %s", err)
        messages[at]["content"].append({"text": CUT_NOTE.format(dropped=dropped) + (f"\n\n{more}" if more else "")})


def skill_sources(target: ExecTarget, cfg: Any) -> list[str]:
    """Knowledge loaded on demand, so only one description line per skill sits in the prompt: your setup's
    (skills) and the repo's own (skills_dir). Strands reads them through the target, so yours are copied there
    unless the target is this machine."""
    sources: list[str] = []
    if found := skills.found(cfg):
        if isinstance(target, LocalTarget):
            sources += [str(skill.path) for skill in found]
        else:
            skills.put(target, found, skills.TARGET_DIR)
            sources.append(skills.TARGET_DIR)
    if cfg.skills_dir and target.is_dir(cfg.skills_dir):
        sources.append(str(target.path(cfg.skills_dir)))
    return sources


CUT_NOTE = ("[harness] The conversation was cut here to stay within its window: {dropped} earlier messages were "
            "removed. The work they did is not lost: it is in the repo. Carry on from where the messages below leave "
            "off. Don't start over, and don't restate the situation: take the next step.")
# A task's lead is also given the task document and git as they are now (handover.where_you_are).
CUT_WHERE = ("Any copy of the record (the task document, or the milestone and its progress) earlier in this "
             "conversation may be out of date. As they are now:\n\n"
             "{where}")


def _is_cut_note(block: Any) -> bool:
    return isinstance(block, dict) and str(block.get("text", "")).startswith(CUT_NOTE[:40])


# How many replies in a row may be cut off at the output limit before the run gives up.
CUT_OFF_RETRIES = 2
CUT_OFF = ("[harness] Your last reply hit the output limit and was discarded, unfinished. Do not reason at "
           "length: take the next step with a tool call, or say less in one reply.")


class OutputLimit(RuntimeError):
    """The model's replies kept being cut off at the output limit."""


# Strands recurses once per tool call (event_loop_cycle -> recurse_event_loop),
# so a run past about 310 of them ended in a RecursionError, and each tool call
# was slower than the last as the recursion deepened. Every RESTART_EVERY tool
# calls, once its tools have run, the loop is stopped (a cancel after the current
# tools) and call() starts it again from the messages it left: the model carries
# on as if it had not stopped.
# Not needed once Strands loops instead (strands-agents/harness-sdk#4989).
RESTART_EVERY = 100
RESTART = "harness_restart"  # in request_state: the stop was the harness's, not a tool's or a SIGINT's
_restarting: "weakref.WeakSet[Agent]" = weakref.WeakSet()


def _restart_now_and_then(event: AfterToolsEvent) -> None:
    state = event.invocation_state  # one per agent(...): the count starts again with each
    state["harness_tool_cycles"] = cycles = state.get("harness_tool_cycles", 0) + 1
    request = state.setdefault("request_state", {})
    # A tool's stop (a terminal state, finish_report), or a SIGINT's, has cancelled it already: left as it is.
    if cycles % RESTART_EVERY == 0 and not request.get(STOPPED) and not request.get(budget.STOPPED) \
            and not request.get(loops.STOPPED) \
            and not event.agent.cancel_signal.is_set():
        request[RESTART] = True
        event.agent.cancel(after_current_tools=True)


# Strands runs each agent(...) in a thread of its own and waits for it, so a
# Ctrl-C (or the orchestrator's Stop, a SIGINT) raised KeyboardInterrupt in the
# waiting thread only once the run had finished: up to RESTART_EVERY tool calls
# later, and the orchestrator kills a burst it has stopped after 30s. Instead
# every agent running in a call(), delegates too, is cancelled first: each stops
# at its next safe point (within a model reply, or between tool calls), then
# the KeyboardInterrupt goes on as before. A tool already running is not cut short.
_running: "weakref.WeakSet[Agent]" = weakref.WeakSet()


def _interrupted(signum: int, frame: Any) -> None:
    for agent in list(_running):
        agent.cancel()
    signal.default_int_handler(signum, frame)


@contextlib.contextmanager
def sigint_cancels() -> Iterator[None]:
    """While it lasts, a SIGINT cancels the agents running in call() before raising KeyboardInterrupt: for call()
    itself, and for what waits on delegates in other threads (claude_lead.py). Only the main thread may set it, and
    only Python's own handler is replaced; elsewhere, or within another, it does nothing."""
    previous = None
    if threading.current_thread() is threading.main_thread() \
            and signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        previous = signal.signal(signal.SIGINT, _interrupted)
    try:
        yield
    finally:
        if previous is not None:
            signal.signal(signal.SIGINT, previous)


def call(agent: Agent, prompt: Any = None) -> Any:
    """`agent(prompt)`, carrying on when a reply is cut off at the output limit,
    and when the harness stopped the loop to start it again (RESTART_EVERY). A
    tool's own stop (a terminal state, finish_report) ends it. A SIGINT cancels
    it, then raises KeyboardInterrupt.

    Strands raises at the output limit, with the partial reply in the history. That reply is
    dropped (a model shown its own cut-off reasoning tends to resume the loop it
    was in), the model is told why, and the run goes on: up to CUT_OFF_RETRIES
    times in a row, the count starting again once a reply is finished. Past
    that, OutputLimit.
    """
    if isinstance(agent, Agent):
        _running.add(agent)
    try:
        with sigint_cancels():  # a delegate's call, in another thread, is cancelled by its lead's
            return _call(agent, prompt)
    finally:
        _running.discard(agent)


def _call(agent: Agent, prompt: Any) -> Any:
    if isinstance(agent, Agent) and agent not in _restarting:
        agent.hooks.add_callback(AfterToolsEvent, _restart_now_and_then)
        metrics.watch(agent)
        _restarting.add(agent)
    last = agent.messages[-1] if agent.messages else None
    if isinstance(prompt, str) and last is not None and last.get("role") == "user":
        # The history ends with a user turn: the tool results a tool stopped the loop on (a terminal state, the
        # next burst resuming after it). The prompt joins it, as two user messages in a row are refused by some.
        last["content"] = [*last["content"], {"text": prompt}]
        prompt = None
    cut, mark = 0, -1
    while True:
        try:
            result = agent(prompt)
            state = result.state or {}
            if state.pop(RESTART, False) and not state.get(budget.STOPPED) and not state.get(loops.STOPPED) \
                    and result.stop_reason in ("cancelled", "tool_use"):
                prompt = None  # the tool results are the last message: the model answers them
                continue
            return result
        except MaxTokensReachedException:
            metrics.count(agent, "cut_off")
            if agent.messages and agent.messages[-1].get("role") == "assistant":
                agent.messages.pop()
            cut = 1 if len(agent.messages) > mark else cut + 1  # finished replies since the last cut start it again
            if cut > CUT_OFF_RETRIES:
                raise OutputLimit(f"the model's replies hit the output limit {cut} times in a row") from None
            logger.warning("A reply hit the output limit and was discarded; telling the model (%d of %d).",
                           cut, CUT_OFF_RETRIES)
            last = agent.messages[-1] if agent.messages else None
            if last is not None and last.get("role") == "user":
                # In the same user turn (a prompt, or tool results): two user messages in a row are refused by some.
                last["content"] = [*last["content"], {"text": CUT_OFF}]
                prompt = None
            else:
                prompt = CUT_OFF
            mark = len(agent.messages) + (prompt is not None)  # the history as the retry starts


def delegate_tool(target: ExecTarget, cfg: HarnessConfig, usage: dict[str, dict[str, Any]], state_dir: str,
                  limits: budget.Budget | None = None, record: transcript.Transcript | None = None,
                  ow: ow_policy.Record | None = None) -> Any:
    """The lead's delegate tool, for cfg.delegate_to's profiles; None when there are none."""
    delegate = delegate_function(target, cfg, usage, state_dir, limits, record, ow=ow)
    return tool(delegate, name="delegate", description=delegate_description(cfg)) if delegate else None


def delegate_description(cfg: HarnessConfig) -> str:
    return ("Hand a piece of the work to another agent, and get its report back. The agents:\n"
            + agents.roster(cfg, cfg.delegate_to))


def delegate_function(target: ExecTarget, cfg: HarnessConfig, usage: dict[str, dict[str, Any]],
                      state_dir: str, limits: budget.Budget | None = None,
                      record: transcript.Transcript | None = None,
                      watch: Callable[[Agent], None] | None = None,
                      ow: ow_policy.Record | None = None) -> Callable[[str, str], str] | None:
    """What a delegate call does, for cfg.delegate_to's profiles: delegate(to, task) -> the report.
    None when there are none. A Strands lead has it as a tool; a Claude Code lead over MCP (claude_lead.py).

    Each call runs a fresh agent with that profile's model, the same sandbox and
    tools, and the git guardrails, and returns its final reply. Calls run one at
    a time, as they share one checkout. What each uses is added to `usage`. With `limits`, the burst's budget
    (budget.py), a delegate is stopped once one is reached. With `record`, the burst's transcript, each is
    recorded in it. `watch`, when given, is called with each delegate's agent before it starts. With `ow`, the
    burst's record of ow_hook's checks (ow_hook.py), the delegates' shell calls are counted in it.
    """
    names = cfg.delegate_to
    if not names:
        return None
    one_at_a_time = threading.Lock()

    def delegate(to: str, task: str) -> str:  # not `agent`: Strands passes the calling Agent as that
        """Hand a piece of the work to another agent, and get its report back.

        Args:
            to: Which agent: one of the names listed.
            task: What it should do, with everything it needs to know. It sees nothing else.
        """
        if to not in names:
            return f"Rejected: no agent {to!r}. Choose from: {', '.join(names)}."
        agent, helper_cfg = to, agents.as_profile(cfg, to)
        prompt, read_only = agents.role(cfg, to)
        with one_at_a_time:
            print(f"\n--- delegating to {agents.describe(cfg, agent)} ---", flush=True)
            helper = None
            before = _files(target) if read_only else None
            try:
                helper = _helper(target, helper_cfg, state_dir, prompt=prompt, read_only=read_only, ow=ow)
                if limits is not None:
                    limits.watch(helper, helper_cfg)
                looping = loops.Loops(helper_cfg, delegate=True)
                looping.watch(helper)
                tool_log.watch(helper, helper_cfg)
                if record is not None:
                    record.watch(helper, agent, task)
                if watch is not None:
                    watch(helper)
                text = str(call(helper, task)).strip() or "(it gave no report)"
                if limits is not None and limits.reason:
                    text += f"\n[harness] {agent} was stopped at the burst's budget ({limits.reason})."
                elif looping.reason:
                    text += f"\n[harness] {agent} was stopped in a loop: {looping.reason}."
            except OutputLimit as err:
                text = f"{agent} stopped: {err}. Nothing it changed was committed."
            except Exception as err:  # noqa: BLE001 -- the lead hears of it and carries on
                logger.warning("Delegate %s failed: %s: %s", agent, type(err).__name__, err)
                text = f"{agent} failed: {type(err).__name__}: {err}"
            finally:
                _add_usage(usage, agent, helper_cfg, agents.usage_of(helper) if helper else {},
                           metrics.of_agent(helper, model_name(helper_cfg), helper_cfg.provider) if helper else None)
                if limits is not None and helper is not None:
                    limits.done(helper)
            if before is not None and (changed := _changed(before, _files(target))):
                shown = ", ".join(changed[:CHANGED_SHOWN]) + (" and more" if len(changed) > CHANGED_SHOWN else "")
                warning = (f"\n[harness] {agent} is read-only but changed: {shown}. Nothing was undone: "
                           "check those changes before keeping them.")
                print(warning.strip(), flush=True)
            else:
                warning = ""
            print(f"\n--- back from {agent} ---", flush=True)
        if len(text) > REPORT_CHARS:
            text = text[:REPORT_CHARS] + "\n[harness] The rest of the report was cut."
        return text + warning

    return delegate


def _helper(target: ExecTarget, cfg: HarnessConfig, state_dir: str, *, prompt: str = "",
            read_only: bool = False, ow: ow_policy.Record | None = None) -> Agent:
    """A delegate: the sandbox and its tools, no session, no task tools, no delegating.

    `prompt` is added to its instructions; a read-only one can read files but not write or edit them.
    """
    sandbox = target.sandbox()
    if read_only and sandbox.get_tools():
        sandbox = _read_only(sandbox)
    exec_tools = exec_tools_for(sandbox, read_only=read_only)
    sees = images.sees_images(cfg)
    return Agent(
        model=build_model(cfg),
        retry_strategy=retry_strategy(cfg),
        sandbox=sandbox,
        system_prompt=DELEGATE_PROMPT.format(repo=target.describe()) + (READ_ONLY_PROMPT if read_only else "")
        + _limits(target, sees) + ow_hook.note(cfg) + repo_rules.prompt(target, cfg)
        + (f"\n\n{prompt}" if prompt else ""),
        tools=[*exec_tools, *mcp.clients(cfg), *([images.view_image_tool(target)] if sees else [])],
        plugins=[ContextOffloader(storage=offload_storage(target, state_dir),
                                  max_result_tokens=cfg.offload_max_result_tokens,
                                  preview_tokens=cfg.offload_preview_tokens)],
        interventions=[GitGuardrails(target, cfg),
                       ow_hook.OwHook(target, cfg, ow if ow is not None else ow_policy.Record(ow_policy.check_mode(cfg.ow_hook)))],
        conversation_manager=conversation_manager(cfg),
    )


def _read_only(sandbox: Any) -> Any:
    """The sandbox, vending its tools but write and edit (Agent registers what get_tools gives)."""
    limited = copy.copy(sandbox)
    vended = sandbox.get_tools
    limited.get_tools = lambda: [t for t in vended() if t.tool_name.removeprefix("sandbox_") not in WRITING]
    return limited


def exec_tools_for(sandbox: Any, *, read_only: bool = False) -> list[Any]:
    """The shell and the file tools, for a sandbox that vends none of its own (the local target's). One that
    does (podman, docker, kubectl, a claimed sandbox) has its own auto-registered by Agent: passing these as
    well would put two shells and two of each file tool in the schema, doubling their tokens."""
    if sandbox.get_tools():
        return []
    return [shell, *file_tools(sandbox, root=str(getattr(sandbox, "root", "") or ""), read_only=read_only)]


def _files(target: ExecTarget) -> dict[str, str] | None:
    """Each file differing from HEAD, with its hash; None when the checkout cannot be read (no git repo)."""
    try:
        result = target.run_shell(CHANGED_FILES, check=False)
    except Exception:  # noqa: BLE001 -- no comparison is better than a failed delegate
        return None
    if result.returncode != 0:
        return None
    files = {}
    for line in result.stdout.splitlines():
        digest, _, path = line.partition("  ")
        if path:
            files[path] = digest
    return files


def _changed(before: dict[str, str], after: dict[str, str] | None) -> list[str]:
    if after is None:
        return []
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


def _add_usage(usage: dict[str, dict[str, Any]], name: str, cfg: HarnessConfig, used: dict[str, int],
               numbers: dict[str, Any] | None = None) -> None:
    entry = usage.setdefault(name, {"provider": cfg.provider, "model_id": model_name(cfg), "calls": 0})
    entry["calls"] += 1
    for key in ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens"):
        entry[key] = entry.get(key, 0) + (used.get(key) or 0)
    if numbers is not None:  # metrics.py's, for HARNESS_RESULT
        entry["metrics"] = metrics.add(entry.get("metrics"), numbers)


def conversation_manager(cfg: HarnessConfig, on_cut: Callable[[], str] | None = None) -> ChunkedWindow:
    """The one conversation manager, for tasks and jobs alike."""
    return ChunkedWindow(window_size=cfg.window_size, per_turn=True, pin_first=cfg.pin_first,
                         proactive_compression=cfg.proactive_compression, on_cut=on_cut)


def build_agent(ctx: HarnessContext) -> tuple[Agent, SnapshotSessionManager]:
    """Construct the agent for a run. Returns the agent and its session manager.

    The session manager is returned because there is no public accessor for it on
    Agent, and the caller needs it for snapshot inspection.
    """
    cfg, target = ctx.cfg, ctx.target
    state_dir = cfg.resolve_state_dir(ctx.state_key)
    state_dir.mkdir(parents=True, exist_ok=True)

    model = build_model(cfg)
    sandbox = target.sandbox()
    exec_tools = exec_tools_for(sandbox)

    # One storage backend; the session manager and offloader both resolve from
    # the agent-level storage when not given their own.
    storage = LocalFileStorage(str(state_dir))
    session = SnapshotSessionManager(ctx.slug, storage=storage)

    plugins: list[object] = [
        ContextOffloader(
            storage=offload_storage(target, str(state_dir)),
            max_result_tokens=cfg.offload_max_result_tokens,
            preview_tokens=cfg.offload_preview_tokens,
        )
    ]
    if sources := skill_sources(target, cfg):
        plugins.append(AgentSkills(sources))

    doc_rel = f"{cfg.docs_dir}/{ctx.slug}.md"
    rules = repo_rules.prompt(target, cfg, ctx.context_files) + terminal.check_note(cfg)
    limits = budget.of(ctx)
    delegate = delegate_tool(target, cfg, ctx.delegated, str(state_dir), limits, transcript.of(ctx), ow=ow_hook.of(ctx))
    sees = images.sees_images(cfg)
    agent = Agent(
        model=model,
        retry_strategy=retry_strategy(cfg),
        agent_id=AGENT_ID,
        session_manager=session,
        storage=storage,
        sandbox=sandbox,
        system_prompt=(setup_round.SETUP_SYSTEM_PROMPT if ctx.setup_round else PROJECT_SYSTEM_PROMPT if ctx.project
                       else SYSTEM_PROMPT).format(
            repo=target.describe(),
            branch=ctx.branch,
            remote=cfg.remote,
            base=cfg.base_branch,
            doc=doc_rel,
            shell_timeout=cfg.shell_timeout,
        ) + _limits(target, sees) + ow_hook.note(cfg) + rules + steering.docs_note(cfg, target) + (LEAD_PROMPT.format(roster=agents.roster(cfg, cfg.delegate_to)) if delegate else ""),
        tools=[*exec_tools, handoff_to_user, *make_tools(ctx), *mcp.clients(cfg), *([delegate] if delegate else []),
               *([images.view_image_tool(target)] if sees else [])],
        plugins=plugins,
        interventions=[GitGuardrails(target, cfg), ow_hook.OwHook(target, cfg, ow_hook.of(ctx))],
        conversation_manager=conversation_manager(cfg, lambda: CUT_WHERE.format(where=handover.where_you_are(ctx))),
    )
    limits.watch(agent, cfg, lead=True)
    loops.of(ctx).watch(agent)
    tool_log.watch(agent, cfg)
    steering.Watch(cfg, ctx).watch(agent)
    transcript.of(ctx).watch(agent)
    return agent, session
