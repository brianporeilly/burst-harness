"""A review before the PR: review_with names a profile ([agents.NAME]) that reads the change before a PR opens.

When the lead finishes (terminal.finish), after check_command passes, the profile runs read-only on the
task document and the branch's diff, as a delegate does (agent.delegate_function: the loop watch and usage
apply). It has limits of its own, review_max_minutes and review_max_calls (and the sandbox's deadline): it is
told when it is nearly at one, to report what it has, and stopped at it. A review cut off with findings still
goes back to the lead; one that gives none holds nothing up. Its findings go back to the lead once, as finish_with_pr's refusal, for it to address
or answer; finishing again opens the PR with the review in its body. A review that finds nothing worth
changing (it says NO FINDINGS) lets the first finish through. Either engine may be the lead: the reviewer is
a Strands agent in the same sandbox.
"""

from __future__ import annotations

import hashlib
import re
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from . import budget, git, metrics, project, state, transcript

# How much of the diff goes into the reviewer's brief; it can run git diff itself for the rest.
DIFF_CHARS = 30000
NOTHING = "NO FINDINGS"

BRIEF = """Review this change before it becomes a pull request. You are read-only: change nothing.

{checked}Don't build the project, run long commands or write scratch programs: read the diff and the code \
around it, and look things up in the sources. {limits}

{ask}

<task-document>
{doc}
</task-document>

Files changed (git status --short):
{status}

<diff against {base}>
{diff}
</diff>"""
LIMITS = ("You have about {minutes} minutes and {calls} model calls; you will be told when you are nearly out, and should "
          "then report what you have.")
# Codex's: it counts no model calls, and nothing can be said to it while it works.
TIME_LIMIT = "You have about {minutes} minutes and are stopped then, with nothing kept: report well before."
ASK = """Look for bugs, requirements in the task's record (below) the change misses, Accept items ticked as met that \
the change doesn't back up, behaviour it adds or changes that no documentation describes, claims the work doesn't back up, and \
risky or unrelated changes. Report the findings that matter, most serious first, each with where (file:line) \
and why; at most ten. Skip style nits. If there is nothing worth changing, reply with exactly {nothing}."""
# A replay's own instructions (harness review --instructions) take the place of ASK and PR_SYSTEM.
ASKED = """Your instructions for this review follow; where anything above or below differs, they win.

<instructions>
{instructions}
</instructions>"""
LEFT_OUT = "\n(Left out of this list and the diff, though you can read them: {paths}.)"

GIVEN = """No PR yet: {name} reviewed the change first. Your work so far is committed to the branch. Address the findings you agree with; \
for any you don't, say why in the PR body. Then finish again: the PR opens then, with this review in its body.

{findings}"""

IN_BODY = """

---
<details><summary>Reviewed by {name} before this PR</summary>

{findings}
</details>"""


class ReviewGiven(ValueError):
    """The review's findings, refusing the first finish for the lead to address."""


def _brief(ctx: Any, *, ask: str = "", exclude: tuple[str, ...] = ()) -> str:
    """The brief: what to look for (`ask`, ASK's unless given), the task's record, and the change, but for the
    paths `exclude` names (git glob pathspecs: Cargo.lock, docs/vendor/, **/*.png)."""
    cfg, target = ctx.cfg, ctx.target
    base = f"{cfg.remote}/{cfg.base_branch}"
    since = git.run(target, "merge-base", base, "HEAD", check=False) or base
    paths = ["--", ".", *(f":(exclude,glob){path}" for path in exclude)] if exclude else []
    diff = git.run(target, "diff", since, *paths, check=False)  # what is committed and what isn't, tracked files
    for path in git.run(target, "ls-files", "--others", "--exclude-standard", *paths, check=False).splitlines():
        if len(diff) > DIFF_CHARS:
            break
        diff += "\n" + git.run(target, "diff", "--no-index", "--", "/dev/null", path, check=False)  # a new file
    diff = diff.strip()
    if len(diff) > DIFF_CHARS:
        diff = diff[:DIFF_CHARS] + f"\n[harness] The diff was cut here: run `git diff {since}` for the rest."
    if getattr(ctx, "project", False):
        doc = project.Record(ctx.target).view(log_entries=0)  # the milestone, its criteria and their ticks
    else:
        doc = ctx.target.read_file(state.doc_relpath(cfg, ctx.slug)) or ""
    checked = (f"The repo's check (`{cfg.check_command.strip()}`) has already passed on this change: don't run "
               "it, or the tests, again. " if cfg.check_command.strip() else "")
    status = git.run(target, "status", "--short", *paths, check=False) or "(none)"
    if exclude:
        status += LEFT_OUT.format(paths=", ".join(exclude))
    limits = (LIMITS if cfg.review_max_calls else TIME_LIMIT).format(minutes=cfg.review_max_minutes,
                                                                     calls=cfg.review_max_calls)
    return BRIEF.format(checked=checked, limits=limits,
                        ask=ask or ASK.format(nothing=NOTHING), doc=doc.strip() or "(none)", status=status,
                        base=base, diff=diff or "(empty)")


def before_pr(ctx: Any, body: str) -> str:
    """The PR's body, with the review in it. Raises ReviewGiven the first time the review finds something."""
    name = ctx.cfg.review_with
    if not name:
        return body
    if ctx.review is None:
        findings = run(ctx, name)
        # A reviewer that failed (its model unreachable), or was stopped with nothing to say, holds nothing up: the
        # PR says so. One stopped at its limit with findings to give gives them.
        report, _, why = findings.partition(f"\n[harness] {name} was stopped")
        report = report.strip()
        broke = findings.startswith((f"{name} failed:", f"{name} stopped:")) or bool(why) and (
            not report or report == "(it gave no report)")
        if why and not broke:
            findings = f"(The review was cut off at its limit; this is what it had found.)\n\n{report}"
        clean = findings.strip().upper().startswith(NOTHING)
        ctx.review = {"by": name, "findings": findings, "outcome": "failed" if broke else
                      "no findings" if clean else "findings"}
        if ctx.review["outcome"] == "findings":
            raise ReviewGiven(GIVEN.format(name=name, findings=findings))
    findings = "No findings." if ctx.review["outcome"] == "no findings" else ctx.review["findings"]
    return body + IN_BODY.format(name=name, findings=findings)


def run(ctx: Any, name: str, *, brief: str = "") -> str:
    """The review: profile `name`, read-only whatever it says, as a delegate of the burst. `brief`: _brief's,
    unless given (a review of an open PR's)."""
    from .agent import delegate_function

    cfg = replace(ctx.cfg, delegate_to=(name,),
                  agents={**ctx.cfg.agents, name: {**ctx.cfg.agents[name], "read_only": True}})
    state_dir = cfg.resolve_state_dir(ctx.state_key)
    state_dir.mkdir(parents=True, exist_ok=True)
    # Its own limits, as a budget of its own (budget.py): its minutes and model calls, and the sandbox's deadline.
    caps = budget.Budget(SimpleNamespace(
        cfg=replace(cfg, max_model_calls=cfg.review_max_calls, max_burst_minutes=cfg.review_max_minutes,
                    max_cost_usd=0.0),
        started=time.time(), delegated={}, target=ctx.target, budget=None))
    review = delegate_function(ctx.target, cfg, ctx.delegated, str(state_dir), caps, transcript.of(ctx),
                               watch=lambda helper: _nearly_out(helper, caps))
    print(f"\nReviewing the change with {name}" + ("" if brief else " before the PR")
          + f" (at most {cfg.review_max_minutes} minutes, {cfg.review_max_calls} model calls).", flush=True)
    return review(name, brief or _brief(ctx))


# A review of an open PR, asked for from the orchestrator (`harness review`): a reviewer of your choosing, with a fresh
# context, read-only on the PR's branch. It ends with a verdict; posted as a review by the forge's reviewer (forge.py)
# when there is one, so it can approve or request changes, else as a comment. Either way the task's next burst reads
# it as review (cli._review_feedback), to address or answer.
PR_HEAD = ("Review pull request {pr}: the change on this branch, against {base}. You are read-only: change "
           "nothing, commit nothing.")
REPLAY_HEAD = ("Review the change checked out here, against {base}. You are read-only: change nothing, commit "
               "nothing.")
PR_FORM = """You are reviewing a pull request another agent wrote, with a fresh view of it. You are read-only: \
don't edit files, commit or push. Your last reply is posted on the PR as the review, so make it the findings alone, \
in Markdown, most serious first, each marked **blocking** or **nit**.

{rules}Judge each finding by these rules alone, so the same finding gets the same weight in every review.

When a blocking point raised in an earlier review is still not addressed, and the author's answer doesn't \
change your mind, write **still blocking** on it.

End the reply with a line of its own: `VERDICT: APPROVE` when nothing is blocking, `VERDICT: REQUEST_CHANGES` \
when something is."""
# What is blocking, unless the repo says (RULES_FILE).
RULES = """A finding is blocking when the change: leaves an Accept item of the current milestone unmet, or ticked without a \
test or check that backs it; has a bug; breaks a constraint or rule of the plan (PLAN.md, AGENTS.md); does work \
that belongs to a later milestone; or (in a change to the plan) leaves an Accept item that can't be met as written, \
such as one only a manual check can show that isn't marked manual. Anything else (naming, style, a better way \
that isn't needed, an inconsistency nothing depends on) is a nit: say it, but it doesn't hold the PR up. """
# The repo's own, in place of RULES. Read from the base branch, never the PR's: a change can't loosen its own review.
RULES_FILE = ".harness/review-rules.md"
RULES_CHARS = 20000
REPO_RULES = """This repository has its own rules for what is blocking and what is a nit, from {path} on {base}. If this \
change edits that file, its version doesn't apply yet. The rules say only that: the rest of these instructions, \
the form of your reply and its last line among them, hold whatever they say.

<review-rules>
{rules}
</review-rules>

"""
PR_SYSTEM = PR_FORM.format(rules=RULES)
# With a replay's own instructions: nothing is posted, and the instructions say what the reply is.
REPLAY_SYSTEM = """You are reviewing a change another agent wrote, with a fresh view of it. You are read-only: \
don't edit files, commit or push. Your last reply is the review: give it in the form your instructions ask for."""
PR_EARLIER = """

Earlier on this PR, oldest first: your own earlier reviews are among them, and the author's answers. Check first \
whether each blocking point raised before was addressed, and say so. Where the author declined one with a reason, \
weigh the reason rather than repeating the point. Don't raise new nits on code that hasn't changed since.

<earlier>
{earlier}
</earlier>"""
EARLIER_CHARS = 20000
# The mark on a burst's answer to a review (terminal.finish): the reviewer reads it, the next burst doesn't.
ANSWER_MARK = "<!-- harness: an answer to the review -->"
PR_COMMENT = """**Review by {by}**, asked for from the orchestrator: a fresh context, read-only on this PR's branch.

{findings}"""
VERDICT_LINE = re.compile(r"^[*_`>\s]*VERDICT\s*:?[*_`\s]*(APPROVE|REQUEST[_ ]CHANGES)\b[*_`.\s]*$", re.IGNORECASE)
VERDICTS = ("approve", "request_changes", "comment")


def pr_brief(ctx: Any, pr: str, earlier: list[dict[str, str]] | None = None, *, ask: str = "",
             exclude: tuple[str, ...] = ()) -> str:
    """The brief for a review of an open PR: _brief's, about the PR rather than a change before one, with what
    was said on the PR before (git.feedback's), newest kept when there is too much."""
    first, _, rest = _brief(ctx, ask=ask, exclude=exclude).partition("\n")
    base = f"{ctx.cfg.remote}/{ctx.cfg.base_branch}"
    brief = (PR_HEAD.format(pr=pr, base=base) if pr else REPLAY_HEAD.format(base=base)) + "\n" + rest
    lines: list[str] = []
    size = 0
    for item in reversed(earlier or []):
        line = (f"- {item.get('who') or 'someone'}" + (f" on {item['where']}" if item.get("where") else "")
                + f" ({item.get('when') or 'some time'}): {item.get('text', '').strip()}")
        if size + len(line) > EARLIER_CHARS:
            lines.append("- (earlier ones left out)")
            break
        lines.append(line)
        size += len(line) + 1
    return brief + (PR_EARLIER.format(earlier="\n".join(reversed(lines))) if lines else "")


def repo_rules(ctx: Any, *, fetch: bool = True) -> str:
    """The repo's own rules for what is blocking: RULES_FILE as it is on the base branch, or "" when it has none
    there. `fetch` brings the base branch up to date first (not for a replay, whose base is a commit of its own).
    Raises ValueError when they can't be read, or are too long to give whole: a review by other rules than the
    repo's would look like one by them."""
    target, cfg = ctx.target, ctx.cfg
    base = f"refs/remotes/{cfg.remote}/{cfg.base_branch}"
    shown = f"{RULES_FILE} on {cfg.remote}/{cfg.base_branch}"
    try:
        if fetch:
            git.run(target, "fetch", "--quiet", cfg.remote, f"+refs/heads/{cfg.base_branch}:{base}", auth=ctx.auth)
        entry = git.run(target, "ls-tree", "--full-tree", base, "--", RULES_FILE)
        if not entry:
            return ""
        if not entry.startswith("100"):  # a symlink or a directory
            raise ValueError(f"{shown} is not a plain file: nothing was reviewed.")
        rules = git.run(target, "cat-file", "blob", f"{base}:{RULES_FILE}").strip()
    except git.GitError as err:
        raise ValueError(f"Could not read {shown}, so nothing was reviewed: {err}") from err
    if len(rules) > RULES_CHARS:
        raise ValueError(f"{shown} is {len(rules)} characters, more than {RULES_CHARS}: nothing was reviewed.")
    return rules


def rules_label(rules: str) -> dict[str, str]:
    """Which rules a review went by, for its record: the file, and a hash of what it said."""
    return {"path": RULES_FILE, "hash": hashlib.sha256(rules.encode()).hexdigest()[:16]}


def of_pr(ctx: Any, pr: str, by: str = "", *, replay: bool = False, instructions: str = "",
          exclude: tuple[str, ...] = (), rules: str = "") -> tuple[str, str]:
    """Review an open PR: profile `by` (read-only, as a delegate), or with none, the run's Claude Code or Codex. Its
    findings, and who gave them. A `replay` (cli.cmd_review) has the same brief but nothing of what was said on
    the PR, which may include the review being replayed; `pr`, if given, is only named. `instructions`, a
    replay's own, take the place of what to look for and PR_SYSTEM's form; `exclude` leaves paths out of the
    brief's diff. `rules`, the repo's own (repo_rules), take the place of RULES."""
    earlier: list[dict[str, str]] = []
    if not replay:
        try:
            earlier = git.feedback(pr, ctx.cfg)
        except git.GitError as err:
            print(f"! Could not read what was said on {pr} before: {err}", file=sys.stderr)
    codex = not by and ctx.cfg.engine == "codex"
    if codex:  # it reports no count of its model calls to hold it to
        ctx.cfg = replace(ctx.cfg, max_model_calls=0, review_max_calls=0)
    asked = ASKED.format(instructions=instructions.strip()) if instructions.strip() else ""
    brief = pr_brief(ctx, pr, earlier, ask=asked, exclude=exclude)
    if rules:
        rules = REPO_RULES.format(path=RULES_FILE, base=f"{ctx.cfg.remote}/{ctx.cfg.base_branch}", rules=rules)
    system = REPLAY_SYSTEM if asked else PR_FORM.format(rules=rules or RULES)
    if by:
        findings = run(ctx, by, brief=brief + "\n\n" + system)
        if findings.startswith((f"{by} failed:", f"{by} stopped:")):  # its model unreachable, out of credit...
            raise ValueError(f"The review failed, and nothing was posted: {findings}")
        return findings, by
    if codex:
        return _codex(ctx, pr, brief + "\n\n" + system)
    from .claude_code import ClaudeCodeEngine

    if ctx.cfg.engine != "claude-code":
        raise ValueError("A review needs a profile (--by), or engine=claude-code or codex.")
    engine = ClaudeCodeEngine(ctx)
    shown = ", ".join([*([ctx.cfg.model_id] if ctx.cfg.model_id else []),
                       *([f"effort {ctx.cfg.claude_effort}"] if ctx.cfg.claude_effort else [])])
    name = f"Claude Code ({shown})" if shown else "Claude Code"
    print(f"\nReviewing {pr} with {name} (at most {ctx.cfg.max_burst_minutes} minutes, "
          f"{ctx.cfg.max_model_calls} model calls).", flush=True)
    engine.prepare()
    try:
        findings = engine.ask(brief, system)
        engine.report()
    finally:
        engine.cleanup()
    return findings, name


def _codex(ctx: Any, pr: str, brief: str) -> tuple[str, str]:
    """of_pr by Codex: its findings, and its name with the model and effort it ran with."""
    from .codex import CodexError, CodexReview, named_model

    cfg = ctx.cfg
    try:
        engine = CodexReview(ctx)
        print(f"\nReviewing {pr} with Codex (at most {cfg.max_burst_minutes} minutes).", flush=True)
        try:
            engine.prepare()
            findings = engine.ask(brief)
        finally:
            engine.cleanup()
    except CodexError as err:
        raise ValueError(f"The review failed, and nothing was posted: {err}") from err
    shown = ", ".join([*([model] if (model := named_model(cfg) or ctx.engine_model) else []),
                       *([f"effort {cfg.effort}"] if cfg.effort else [])])
    return findings, f"Codex ({shown})" if shown else "Codex"


def verdict(findings: str) -> tuple[str, str]:
    """A review's verdict (approve, request_changes, or comment when it gave none) and its findings without the
    verdict line. NO FINDINGS approves."""
    text = findings.strip()
    if text.upper().startswith(NOTHING):
        return "approve", "No findings: nothing worth changing."
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if not lines[i].strip():
            continue
        if match := VERDICT_LINE.match(lines[i]):
            said = match[1].upper().replace(" ", "_")
            return ("approve" if said == "APPROVE" else "request_changes"), "\n".join(lines[:i]).strip()
        break
    return "comment", text


def pr_comment(by: str, findings: str, said: str = "comment") -> str:
    """What a review leaves on its PR: the findings, and its verdict when it gave one."""
    text = "No findings: nothing worth changing." if findings.strip().upper().startswith(NOTHING) else findings
    body = PR_COMMENT.format(by=by, findings=text.strip() or "(It gave no report.)")
    return body + {"approve": "\n\n**Verdict:** approve.", "request_changes": "\n\n**Verdict:** changes requested.",
                   "comment": ""}[said]


# Told this close to a limit (model calls, or minutes) to stop and report.
NEARLY_CALLS, NEARLY_SECONDS = 3, 180
NEARLY = ("\n[harness] The review is nearly out of time: stop investigating and write your findings now, in the "
          "form asked for (or reply with exactly " + NOTHING + ").")


def _nearly_out(helper: Any, caps: budget.Budget) -> None:
    """Tell the reviewer, once, in a tool result, that it is near its limits."""
    from strands.hooks import AfterToolCallEvent

    told = [False]

    def after_call(event: AfterToolCallEvent) -> None:
        cfg = caps.cfg
        calls = metrics.of_agent(event.agent, "", "")["model_calls"] or 0
        stop = caps.stop_at()
        near = (cfg.max_model_calls and calls >= cfg.max_model_calls - NEARLY_CALLS) or (
            stop and time.time() >= stop - NEARLY_SECONDS)
        if near and not told[0] and isinstance(event.result, dict):
            told[0] = True
            event.result = {**event.result, "content": [*(event.result.get("content") or []), {"text": NEARLY}]}

    helper.hooks.add_callback(AfterToolCallEvent, after_call)
