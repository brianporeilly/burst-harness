"""Command line entry point: start, resume, run, or chat about one task; ask a question; list tasks."""

from __future__ import annotations

import argparse
import json
import shlex
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import (
    agent_sandbox,
    agents,
    base_branch,
    budget,
    cache_prune,
    ask,
    cluster_session,
    codex_auth,
    containers,
    egress,
    git,
    handover,
    project,
    setup_round,
    job,
    loops,
    mcp,
    skills,
    metrics,
    models,
    ow_hook,
    repo_commands,
    review,
    runner,
    session,
    state,
    terminal,
    transcript,
    usage,
)
from .agent import OutputLimit, build_agent, call
from .claude_code import ClaudeCodeEngine
from .codex import CodexError, CodexTask, model_label
from .config import CONFIG_FILES_ENV, CONFIG_FILENAME, HarnessConfig
from .context import HarnessContext
from .exec_target import ExecError, ExecTarget, KubectlTarget, LocalTarget
from .gateway_control import GatewayError

ENGINES = ("strands", "claude-code", "codex")

# Exit codes, so a Job's status means something. Any terminal state -- a PR, a
# pause, an abandon -- is the harness working as designed, hence success.
EXIT_DONE = 0
EXIT_NO_TERMINAL_STATE = 1
EXIT_NEEDS_INPUT = 3
# Each text in HARNESS_RESULT's `said`: enough for a question or a reason, not a whole document.
SAID_LIMIT = 2000
# A review is the whole of what a review burst gives (a replay's is posted nowhere else): more than a delegate's
# report can be (agent.REPORT_CHARS).
SAID_LIMITS = {"review": 16000}

# Where a remote target's checkout lives when --repo is not given.
DEFAULT_REMOTE_REPO = "/workspace/repo"

NO_STRANDED_WORK = """You stopped without reaching a terminal state, and the working tree still has uncommitted changes:

{status}

Do not leave work stranded. Either finish_with_pr if it is reviewable, or pause_for_review with a summary and the next step."""

RESUME_PROMPT = """Resume this task. Call read_task_doc first and continue from its Next step. Do not re-read the codebase to rebuild context that the document already records."""
# A run on a new branch of a task whose document is already in the base: its earlier work was merged.
NEXT_ROUND_PROMPT = """This task's earlier work was merged into {base}. You are on {branch}, a fresh branch from it, for the task's next round, which ends in a PR of its own. Call read_task_doc first; do not redo what it records as done. {instruction}"""
NEXT_STEP = "Continue from its Next step."
# resume_from = "repo" (handover.py): a fresh conversation, given the task document and git as they are now.
FROM_THE_REPO = """This is a fresh conversation: earlier bursts' messages are not here, and nothing needs them. The repo is the record of this task. Its task document, the branch's commits and anything uncommitted, as they are now, are below: they stand in for a first read_task_doc. Do not re-read the codebase to rebuild what they record.

{where}"""
REPO_RESUME_PROMPT = "Resume this task. " + FROM_THE_REPO + "\n\n{instruction}"
REPO_NEXT_ROUND_PROMPT = ("""This task's earlier work was merged into {base}. You are on {branch}, a fresh branch from it, for the task's next round, which ends in a PR of its own. """ + FROM_THE_REPO + """

The document's Done and Decisions are from earlier rounds, already merged: do not redo that work, and where a decision says something was left for later, that was then. This round starts from its Next step. Record this round's progress in it as you go.

{instruction}""")
# A project (project.py): PLAN.md's current milestone and PROGRESS.md are the record, not a task document.
PROJECT_PROMPT = """You are on {branch}, a branch from {base}. This is a fresh conversation: earlier sessions' messages are not here, and nothing needs them. The repo is the record. Where the current milestone stands (from PLAN.md and PROGRESS.md), the branch's commits and anything uncommitted, as they are now, are below. Do not re-read the codebase to rebuild what they record.

{where}

{instruction}"""
PROJECT_CARRY_ON = "Carry on with the current milestone."
PROJECT_RESUME_PROMPT = "Resume. Call current_milestone, and carry on from where it stands."
ANSWERED = "The last burst ended by asking:\n{asks}\n\nThe answer: {answer}"
# A branch named with --branch: what git takes, and nothing an option could be read from.
BRANCH_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")

# Prices and which providers count cache reads outside their input: metrics.py's.
CACHE_OUTSIDE_INPUT = metrics.CACHE_OUTSIDE_INPUT


def _report(agent: Any, model_id: str, provider: str = "anthropic",
            delegated: dict[str, dict[str, Any]] | None = None) -> str:
    return _usage(agents.usage_of(agent), model_id, provider) + _delegated(delegated)


def _delegated(delegated: dict[str, dict[str, Any]] | None) -> str:
    """What each delegate used, for a burst report (Strands' or Claude Code's)."""
    return "".join(f"\n delegated to {name} ({used['provider']} {used['model_id']}), {used['calls']} time(s):\n"
                   + _usage(used, str(used["model_id"]), str(used["provider"]), lead=False)
                   for name, used in (delegated or {}).items())


def _usage(usage: dict[str, Any], model_id: str, provider: str, *, lead: bool = True) -> str:
    inp = usage.get("inputTokens", 0)
    out = usage.get("outputTokens", 0)
    cache_read = usage.get("cacheReadInputTokens", 0) or 0
    cache_write = usage.get("cacheWriteInputTokens", 0) or 0
    lines = [f"  input {inp:,}  output {out:,}  cache read {cache_read:,}  cache write {cache_write:,}"]
    if provider not in CACHE_OUTSIDE_INPUT:
        inp = max(inp - cache_read, 0)  # the uncached part, as the others report it
    billable_in = inp + cache_write
    if cache_read:
        share = cache_read / (cache_read + billable_in) * 100 if (cache_read + billable_in) else 0
        lines.append(f"  {share:.0f}% of input served from cache")
    elif lead:  # a delegate starts afresh every time
        lines.append(
            "  no cache hits — expected on a first burst. On a resume it usually means "
            "the model or effort changed since the previous burst."
        )
    if model_id in metrics.PRICES and (cost := metrics.cost(usage, model_id, provider)) is not None:
        lines.append(f"  approx ${cost:.3f}")
    return "\n".join(lines)


def _run(agent: Any, ctx: HarnessContext, prompt: Any, *, interactive: bool) -> Any:
    """Run the agent, resolving interrupts and refusing to leave work stranded. A model whose
    replies keep hitting the output limit stops the run, as max_tokens."""
    try:
        return _turns(agent, ctx, prompt, interactive=interactive)
    except OutputLimit as err:
        print(f"\n! Stopped: {err}. Work not pushed stays in the sandbox; continuing carries on there "
              "(a lower effort or another model may help).", file=sys.stderr)
        if not interactive:
            ctx.stopped = "max_tokens"
        return None


def _turns(agent: Any, ctx: HarnessContext, prompt: Any, *, interactive: bool) -> Any:
    result = call(agent, prompt)
    fixups = 0
    while True:
        if budget.pause(ctx) or loops.pause(ctx):
            return result
        if result.stop_reason == "interrupt":
            if not interactive:
                asks = [str(getattr(itr, "reason", None) or "(no detail)") for itr in result.interrupts]
                for ask in asks:
                    print(f"\n[agent needs input] {ask}")
                ctx.said = {"asks": asks}
                ctx.handoffs += len(asks)
                # For the burst that brings the answer, which starts from the repo, not this conversation.
                handover.keep_asks(ctx.cfg.resolve_state_dir(ctx.state_key), ctx.slug, asks)
                print("\nRe-run with `chat` to answer, or `resume --message '...'`.")
                ctx.waiting = True
                return result
            responses = []
            ctx.handoffs += len(result.interrupts)
            for itr in result.interrupts:
                print(f"\n[agent asks] {getattr(itr, 'reason', '(no detail)')}")
                responses.append({"interruptResponse": {"interruptId": itr.id, "response": input("answer> ")}})
            result = call(agent, responses)
            continue
        if ctx.terminal or not ctx.cfg.require_clean_tree:
            return result
        if not git.is_dirty(ctx.target):
            return result
        if fixups >= ctx.cfg.max_fixup_attempts:
            print(
                f"\n! Still uncommitted after {fixups} attempt(s). Left as-is:\n"
                f"{git.dirty_summary(ctx.target)}",
                file=sys.stderr,
            )
            return result
        fixups += 1
        ctx.fixups += 1
        result = call(agent, NO_STRANDED_WORK.format(status=git.dirty_summary(ctx.target)))


def _overrides(args: argparse.Namespace) -> dict[str, Any]:
    # A run that names its model has nothing to route.
    named = args.provider or args.model or args.base_url or args.agent
    return {
        "provider": args.provider,
        "model_id": args.model,
        "effort": args.effort,
        "claude_effort": args.effort,  # --effort is Claude Code's too, when it is the engine
        "max_tokens": args.max_tokens,
        "base_url": args.base_url,
        "base_branch": args.base_branch,
        "pr_draft": args.draft_pr,
        "auto_push": args.push,
        "offload_max_result_tokens": args.offload_max_tokens,
        "target": args.target,
        "repo_url": args.repo_url,
        "pod": args.pod,
        "namespace": args.namespace,
        "container": args.container,
        "kube_context": args.kube_context,
        "docker_container": args.docker_container,
        "image": args.image,
        "container_root": args.root,
        "egress": args.egress,
        "gateway_image": args.gateway_image,
        "egress_inject": tuple(w.strip() for w in args.egress_inject.split(",") if w.strip()) if args.egress_inject else None,
        "egress_webhook": args.egress_webhook,
        "egress_allow": tuple(h.strip() for h in args.egress_allow.split(",") if h.strip()) if args.egress_allow else None,
        "egress_extra": tuple(h.strip() for h in args.egress_add.split(",") if h.strip())
        if getattr(args, "egress_add", None) else None,
        "engine": args.engine,
        "codex_auth": getattr(args, "codex_auth", None),
        "agent": args.agent,
        "delegate_to": tuple(n.strip() for n in args.delegate_to.split(",") if n.strip()) if args.delegate_to is not None else None,
        "router": "" if named else args.router,
        "mcp": tuple(args.mcp) if args.mcp else None,
        "skills": tuple(args.skills) if getattr(args, "skills", None) else None,
        "forges": tuple(args.forges) if getattr(args, "forges", None) else None,
        "runners": tuple(args.runners) if getattr(args, "runners", None) else None,
        "runner": getattr(args, "runner", None),
        "runner_workdir": getattr(args, "runner_workdir", None),
        "claude_json": args.claude_json,
        "claude_settings": args.claude_settings,
        "claude_permission_mode": args.permission_mode,
        "pool": args.pool,
        "claim_name": args.claim,
        "claim_ttl": args.claim_ttl,
        "keep_claim": args.keep_claim,
    }


def _branch(cfg: HarnessConfig, args: argparse.Namespace) -> str:
    """The branch the task works on: --branch, or the prefix and the slug."""
    named = getattr(args, "branch", None)
    if not named:
        return cfg.branch_prefix + args.slug
    if not BRANCH_NAME.fullmatch(named) or ".." in named or named.endswith((".lock", "/", ".")):
        raise SystemExit(f"{named!r} is not a branch name.")
    return named


def _build_target(cfg: HarnessConfig, repo_arg: str | None, slug: str, branch: str = "") -> ExecTarget:
    """Construct the execution target. For `local`, the path is resolved here."""
    kind = cfg.target
    if kind == "local":
        return LocalTarget(repo=str(Path(repo_arg or ".").expanduser().resolve()))
    repo = repo_arg or DEFAULT_REMOTE_REPO
    if kind == "ssh":
        if not cfg.repo_url and not cfg.runner_workdir:
            raise SystemExit("A runner's host starts from an empty directory: pass --repo-url.")
        try:
            return runner.acquire(cfg, slug=slug)
        except (runner.RunnerError, ExecError) as err:
            raise SystemExit(str(err)) from err
    if kind in ("docker", "podman"):
        if not cfg.docker_container and not cfg.repo_url:
            raise SystemExit(f"target={kind} starts a fresh container: pass --repo-url (or --docker-container to attach).")
        try:
            runner.connect_engine(cfg)
        except runner.RunnerError as err:
            raise SystemExit(str(err)) from err
        return containers.acquire(cfg, binary=kind, repo=repo, slug=slug)
    if kind == "agent-sandbox":
        if not cfg.repo_url and not cfg.claim_name:
            raise SystemExit("target=agent-sandbox starts from an empty sandbox: pass --repo-url.")
        return agent_sandbox.acquire(cfg, repo=repo, slug=slug, branch=branch or cfg.branch_prefix + slug)
    if kind == "kubectl":
        if not cfg.pod:
            raise SystemExit("--pod (or HARNESS_POD) is required for target=kubectl.")
        return KubectlTarget(
            repo=repo,
            pod=cfg.pod,
            namespace=cfg.namespace or None,
            container=cfg.container or None,
            context=cfg.kube_context or None,
            kubectl=cfg.kubectl,
        )
    raise SystemExit(f"Unknown target {kind!r}. Use local, docker, podman, kubectl, agent-sandbox, or ssh.")


def _git_auth(cfg: HarnessConfig, url: str) -> git.Auth:
    """What the harness adds to its own git commands: nothing when the gateway adds the token."""
    return () if "git" in cfg.egress_inject else git.auth_args(url, cfg)


def _open(args: argparse.Namespace) -> HarnessContext:
    """Resolve config, acquire the target, and make sure the repo is checked out."""
    overrides = _overrides(args)
    cfg = HarnessConfig.load(None, overrides)
    if cfg.engine not in ENGINES:
        raise SystemExit(f"Unknown engine {cfg.engine!r}. Use {' or '.join(ENGINES)}.")
    if cfg.resume_from not in handover.RESUME_FROM:
        raise SystemExit(f"Unknown resume_from {cfg.resume_from!r}. Use {' or '.join(handover.RESUME_FROM)}.")
    try:
        agents.check_providers(cfg)  # before a sandbox starts, not when a delegate is first called
        mcp.check_keys(cfg)  # a server's key that cannot be used, before anything starts
        skills.found(cfg)  # a skill that isn't there, likewise
    except (agents.AgentsError, mcp.MCPError, skills.SkillsError) as err:
        raise SystemExit(str(err)) from err
    repo_toml_read = False
    if cfg.target == "local" and not cfg.repo_url:
        # An existing local checkout: its config file is readable before anything else.
        path = Path(args.repo or ".").expanduser() / CONFIG_FILENAME
        if path.is_file():
            cfg = HarnessConfig.load(path.read_text(), overrides)
        repo_toml_read = True

    if cfg.egress_inject and cfg.target not in ("docker", "podman"):
        raise SystemExit("--egress-inject needs a gateway: --target podman or docker, with --egress log or allowlist.")
    try:
        target = _build_target(cfg, args.repo, args.slug, _branch(cfg, args))
    except agent_sandbox.AgentSandboxError as err:  # no sandbox to work in: said plainly, not as a traceback
        raise SystemExit(f"! No sandbox to work in: {err}") from err
    cloned = False
    try:
        if cfg.repo_url:
            if git.is_repo(target):
                print(f"Using the existing checkout at {target.repo}.")
            else:
                print(git.clone(target, cfg.repo_url, auth=_git_auth(cfg, cfg.repo_url)))
                cloned = True
        if not git.is_repo(target):
            raise SystemExit(f"No git repository at {target.describe()}.")
        if not repo_toml_read and (text := target.read_file(CONFIG_FILENAME)):
            cfg = HarnessConfig.load(text, overrides)
        has_identity = git.has_identity(target)
        if not cfg.git_user_name and not cfg.git_user_email and not has_identity:
            cfg = replace(
                cfg,
                git_user_name="burst-harness",
                git_user_email="burst-harness@users.noreply.github.com",
            )
            print(f"No git identity found; commits will be authored as {cfg.git_user_name}.")
        url = git.remote_url(target, cfg.remote)
        key = state.state_key(url, target.repo)
        if not has_identity and not isinstance(target, LocalTarget):
            # The agent's own commits as well as the harness's: without one, each `git commit` it ran failed.
            target = replace(target, env=(*target.env, *_git_identity(cfg)))
        if cfg.build_cache and not isinstance(target, LocalTarget):
            target = replace(target, env=(*target.env, *_build_cache(target, cfg.build_cache, key, cfg)))
        return HarnessContext(
            target=target,
            cfg=cfg,
            slug=args.slug,
            branch=_branch(cfg, args),  # with the repo's own config, read from the clone
            state_key=key,
            auth=_git_auth(cfg, url),
            repo_slug=git.repo_slug(url),
            cloned=cloned,
        )
    except BaseException:
        target.release()
        raise


def _git_identity(cfg: HarnessConfig) -> tuple[tuple[str, str], ...]:
    """The agent's git identity, for a target that has none: the harness's own (git_user_name and _email)."""
    found = []
    if cfg.git_user_name:
        found += [("GIT_AUTHOR_NAME", cfg.git_user_name), ("GIT_COMMITTER_NAME", cfg.git_user_name)]
    if cfg.git_user_email:
        found += [("GIT_AUTHOR_EMAIL", cfg.git_user_email), ("GIT_COMMITTER_EMAIL", cfg.git_user_email)]
    return tuple(found)


def _build_cache(target: Any, root: str, key: str, cfg: HarnessConfig | None = None) -> tuple[tuple[str, str], ...]:
    """The agent's build environment for build_cache, made in the target: () when it is not there (a sandbox
    without the volume) or cannot be written. Pruned first (cache_prune.py), unless cfg turns that off."""
    cargo, built = f"{root}/cargo", f"{root}/target/{key}"
    made = target.run_shell(f"test -d {shlex.quote(root)} && mkdir -p {shlex.quote(cargo)} {shlex.quote(built)}",
                            check=False, cwd="/")
    if made.returncode != 0:
        print(f"build_cache {root} is not there in the sandbox (or not writable): builds start from nothing.")
        return ()
    print(f"Builds keep their output in {root}: CARGO_HOME={cargo}, CARGO_TARGET_DIR={built}.")
    if cfg is not None and cfg.build_cache_days > 0 and cfg.build_cache_max_gb > 0:
        _prune_cache(target, root, key, cfg)
    return (("CARGO_HOME", cargo), ("CARGO_TARGET_DIR", built))


def _prune_cache(target: Any, root: str, key: str, cfg: HarnessConfig) -> None:
    """Prune the build cache in the sandbox, with its python3 (cache_prune.py says how); without one, not."""
    args = " ".join(shlex.quote(str(arg)) for arg in (root, key, cfg.build_cache_days, cfg.build_cache_max_gb,
                                                         cfg.build_cache_total_gb))
    pruned = target.run_shell(f"command -v python3 >/dev/null || exit 0; python3 - {args}", check=False, cwd="/",
                              stdin=Path(cache_prune.__file__).read_text())
    if pruned.stdout.strip():
        print(pruned.stdout.strip())
    if pruned.returncode != 0:
        print(f"Could not prune the build cache: {(pruned.stderr.strip().splitlines() or ['no output'])[-1]}")


def _close(ctx: HarnessContext) -> None:
    """Remove a target this run created -- unless that would throw work away."""
    target, cfg = ctx.target, ctx.cfg
    if not target.owned:
        return
    hint = f"Reattach with: harness {target.attach_hint()} ... {ctx.slug}"
    if cfg.keep_claim:
        print(f"Kept {target.describe()} (--keep-claim). {hint}")
        ctx.kept = True
        return
    if ctx.detached:
        print(f"Kept {target.describe()}: a session is still running in it. {hint}")
        ctx.kept = True
        return
    if ctx.push_error:
        print(f"Kept {target.describe()}: the push was refused, so its commits exist only there. {hint}")
        ctx.kept = True
        return
    try:
        dirty = git.is_dirty(target)
        ahead = 0 if dirty or ctx.terminal else git.unpushed(target, cfg.remote)
        if ahead == 1 and ctx.base_merge and git.run(target, "rev-parse", "HEAD") == ctx.base_merge:
            ahead = 0  # only the harness's merge of the base, which the next burst does again
    except git.GitError:
        dirty, ahead = False, 0  # the target is gone or broken; nothing left to save
    if (dirty or ahead) and not ctx.terminal:
        what = "uncommitted work" if dirty else f"{ahead} commit(s) not pushed"
        print(f"Kept {target.describe()}: it has {what}. {hint}")
        ctx.kept = True
        return
    print(target.release())


def _finish(report: str | None, ctx: HarnessContext) -> int:
    print("\n" + "-" * 60)
    if ctx.terminal == "pr":
        print(f"Finished: {ctx.pr_url}")
    elif ctx.terminal == "pushed_no_pr":
        print("Committed and pushed, but the PR could not be opened (see above).")
    elif ctx.terminal == "push_failed":
        print("Committed, but the push was refused (see above); the sandbox is kept with the commits.")
    elif ctx.terminal == "paused":
        print(f"Paused. State: {project.PROGRESS if ctx.project else state.doc_relpath(ctx.cfg, ctx.slug)}")
    elif ctx.terminal == "abandoned":
        print("Abandoned.")
    elif ctx.terminal == "reviewed":
        print("Reviewed: nothing committed or pushed.")
    elif ctx.waiting:
        print("Waiting for an answer from the user.")
    elif ctx.stopped == "max_tokens":
        print("Stopped: the model's replies kept hitting the output limit.")
    else:
        print("Ended with no terminal state recorded.")
    if report:
        print(report)
    _result_line(ctx, ctx.terminal or ("waiting" if ctx.waiting else ctx.stopped or "none"))
    if ctx.terminal:
        return EXIT_DONE
    return EXIT_NEEDS_INPUT if ctx.waiting else EXIT_NO_TERMINAL_STATE


def _project_end(ctx: HarnessContext) -> None:
    """A project's milestone and its Accept items' ticks as the burst ends, kept for the result line, which is said
    after the target is released."""
    if not (ctx.project or ctx.setup_round and project.is_project(ctx.target)):
        return
    try:
        record = project.Record(ctx.target)
        current, criteria = record.current(), record.criteria()
        # However it changed (amend_plan, or by hand, as Claude Code does): against the base.
        base = git.run(ctx.target, "show", f"{ctx.cfg.remote}/{ctx.cfg.base_branch}:{project.PLAN}", check=False)
        found = project.plan_change(base, record.read(project.PLAN) or "") if base and not ctx.setup_round else ""
        if found == "roadmap" or not ctx.plan_change:
            ctx.plan_change = found or ctx.plan_change
    except Exception as err:  # noqa: BLE001 -- the result line is said regardless
        print(f"! Could not read the project's record: {type(err).__name__}: {err}", file=sys.stderr)
        return
    ctx.project_end = {"milestone": current.id if current else None, "criteria": criteria,
                       "checkpoint": current.checkpoint if current else ""}


def _project_result(ctx: HarnessContext) -> dict[str, object] | None:
    if not (ctx.project or ctx.setup_round):
        return None
    end = ctx.project_end or {}
    criteria = end.get("criteria")
    return {"milestone": end.get("milestone"),
            "complete": not ctx.setup_round and bool(criteria) and criteria["ticked"] == criteria["total"],
            "plan_change": ctx.plan_change or None, "setup": ctx.setup_round,
            # The milestone's question for a person (PLAN.md's Checkpoint): theirs to answer, not just a merge.
            "checkpoint": end.get("checkpoint") or None}


def _ran_on(ctx: HarnessContext) -> tuple[str, str]:
    """The provider and model a run used, and its endpoint, as HARNESS_RESULT shows them. Codex, and Claude Code
    unless the provider gives it an endpoint, don't read the provider and base_url set for the harness's own
    engine, which may be a local model's (an orchestrator's default, say)."""
    cfg = ctx.cfg
    if cfg.engine == "codex":
        return model_label(ctx), ""
    if cfg.engine == "claude-code" and cfg.provider != "anthropic" \
            and models.provider_attr(cfg.provider, "target_endpoint") is None:
        return f"anthropic {cfg.model_id}", ""
    return f"{cfg.provider} {models.model_name(cfg)}", cfg.base_url


def _result_line(ctx: HarnessContext, state_name: str) -> None:
    """One machine-readable line for whatever launched this (a Job, the orchestrator). `target`
    reattaches a later run to this one's sandbox, which is still there if `kept`. `said` is what the
    agent said its end was about (ctx.said), each text cut to SAID_LIMIT."""
    said = {key: [_cut(v) for v in value] if isinstance(value, list) else _cut(value, SAID_LIMITS.get(key, SAID_LIMIT))
            for key, value in ctx.said.items()}
    criteria = (ctx.project_end or {}).get("criteria")
    model, base_url = _ran_on(ctx)
    result = {
        "slug": ctx.slug, "branch": ctx.branch, "state": state_name, "pr": ctx.pr_url,
        "engine": ctx.cfg.engine, "target": ctx.target.attach_hint() or None, "kept": ctx.kept,
        "model": model, "base_url": base_url, "agent": ctx.agent or None,
        "delegated": {name: {"calls": used["calls"], "input": used.get("inputTokens", 0),
                             "output": used.get("outputTokens", 0),
                             **({"metrics": {"schema": metrics.METRICS_SCHEMA, **used["metrics"]}}
                                if used.get("metrics") else {})}
                      for name, used in ctx.delegated.items()} or None,
        "said": said or None,
        "context_files": ctx.context_files or None,
        "fallback": ctx.fallback,
        # A project's (project.py): its milestone at the end, whether its Accept items are all ticked, and the
        # plan's change this burst, if any ("roadmap" holds auto-continue in the orchestrator).
        "project": _project_result(ctx),
        "metrics": metrics.burst(ctx.lead_metrics, ctx.delegated, seconds=time.time() - ctx.started,
                                 fixups=ctx.fixups, handoffs=ctx.handoffs, checks=ctx.checks,
                                 setup=ctx.setup, review=ctx.review, criteria=criteria, records=ctx.records,
                                 ow=ow_hook.numbers(ctx, timeouts_known=ctx.cfg.engine == "strands",
                                                    capped_known=ctx.cfg.engine == "strands"
                                                    or ctx.cfg.engine == "claude-code" and ctx.lead_metrics is not None),
                                 sandbox=ctx.sandbox_usage),
        "config": metrics.config_label(ctx.cfg),
    }
    try:
        path = transcript.of(ctx).write(ctx, state_name, result)
    except Exception as err:  # noqa: BLE001 -- a record of the burst; the burst's end is what it is either way
        print(f"! Could not write the transcript: {type(err).__name__}: {err}", file=sys.stderr)
        path = None
    print("HARNESS_RESULT " + json.dumps({**result, "transcript": str(path) if path else None}))


def _cut(value: object, limit: int = SAID_LIMIT) -> Any:
    """A said value, its texts cut to `limit`: a dict stays one (said.plan_limit, said.replay)."""
    if isinstance(value, dict):
        return {str(key): None if item is None else _cut(item, limit) for key, item in value.items()}
    text = str(value)
    return text if len(text) <= limit else text[:limit] + " [...]"


def _killed(ctx: HarnessContext, since: float) -> None:
    """A run that ended short of a terminal state: say so if its target ran out of memory or was evicted,
    before it is released, and pass it on as the reason (HARNESS_RESULT's `said`)."""
    if ctx.terminal or ctx.waiting:
        return
    try:
        why = ctx.target.why_killed(since)
    except Exception:  # noqa: BLE001 -- only an explanation; the run's end is what it is either way
        return
    if why:
        print(f"! {why}", flush=True)
        ctx.said = {**ctx.said, "reason": ctx.said.get("reason") or why}


def _session(args: argparse.Namespace, body: Callable[[HarnessContext], str | None]) -> int:
    ctx = _open(args)
    report = None
    since = time.time()
    meter = usage.Meter(ctx.target).start()
    try:
        print(f"Working in: {ctx.target.describe()} (engine: {ctx.cfg.engine})")
        ow_hook.settle(ctx)
        report = body(ctx)
    except BaseException:
        _killed(ctx, since)
        ctx.sandbox_usage = meter.stop()
        _close(ctx)
        # Said even when the run dies, so a launcher knows whether the sandbox was kept.
        _result_line(ctx, ctx.terminal or "error")
        raise
    _killed(ctx, since)
    ctx.sandbox_usage = meter.stop()
    _close(ctx)
    return _finish(report, ctx)


def _fall_back(ctx: HarnessContext) -> None:
    """fallback_to: a lead on llama.cpp whose server can't be reached as the burst starts is replaced, for this
    burst, by Claude Code or the profile it names. The task's next burst tries its own model again."""
    cfg = ctx.cfg
    if not cfg.fallback_to or cfg.engine != "strands" or cfg.provider != "llamacpp":
        return
    url = models.llamacpp_url(cfg)
    if models.reachable(url):
        return
    if cfg.fallback_to == "claude-code":
        from .claude_code import BYPASS

        # In a sandbox nobody is there to approve a command, as for the orchestrator's Claude Code tasks; on this
        # machine, the mode stays as set.
        mode = cfg.claude_permission_mode if isinstance(ctx.target, LocalTarget) else BYPASS
        ctx.cfg = replace(cfg, engine="claude-code", provider="anthropic", base_url="", model_id=cfg.fallback_model,
                          claude_permission_mode=mode)
        ctx.agent = ""
    else:
        ctx.cfg, ctx.agent = agents.as_profile(cfg, cfg.fallback_to), cfg.fallback_to
    ctx.fallback = {"from": url, "to": cfg.fallback_to}
    print(f"! The model server at {url} can't be reached: this burst falls back to {cfg.fallback_to}.", flush=True)


NOTES = """The person left these notes for this task while it ran or waited, oldest first:
<notes>
{notes}
</notes>
They are not all of the work: carry on with the rest of it too. Where a note changes what you would do now, the note \
comes first. What doesn't belong in this burst goes in the task's record, for a later one (BACKLOG.md in a project, \
otherwise the task document): you are given a note once. A burst that was cut short may have acted on one already, so \
check. When you finish or pause, say for each note what you did with it, and answer any that is a question."""


SIDE = """This is a side task. The repo is a project, and another task works through its plan at the same time. Your \
record is the task document. Leave {files} as they are, whatever the repo's instructions say about keeping them: \
changes to them would conflict with the other task's, and they are kept out of this PR. Read PLAN.md where you need \
the design, but don't start on its milestones. If the plan, its progress or the backlog should change because of this \
work, say so in the PR's body. Keep to what this task asks."""


def _project_or_side(ctx: HarnessContext) -> bool:
    """Decide, with the branch checked out, whether this burst is one of the project's (ctx.project). A side task
    never is; in a repo with no plan it is a task like any other."""
    found = project.is_project(ctx.target)
    ctx.project, ctx.side = found and not ctx.side, found and ctx.side
    return ctx.project


def _drive(ctx: HarnessContext, prompt: str, *, resume: bool) -> str | None:
    """Run one headless burst with the configured engine. Returns the usage report."""
    if ctx.cfg.engine != "codex":
        agents.lead_for(ctx, None if resume else prompt)
    _fall_back(ctx)
    if ctx.side:
        prompt = f"{prompt}\n\n{SIDE.format(files=', '.join(sorted(terminal.RECORD_FILES)))}"
    if ctx.notes:
        prompt = f"{prompt}\n\n{NOTES.format(notes=chr(10).join(f'- {note.strip()}' for note in ctx.notes))}"
    if ctx.base_note:
        prompt = f"{prompt}\n\n{ctx.base_note}"
    if note := repo_commands.setup(ctx):
        prompt = f"{prompt}\n\n{note}"
    if ctx.cfg.engine == "codex":
        engine = CodexTask(ctx)
        try:
            engine.prepare()
            return engine.headless(prompt)
        except CodexError as err:
            raise SystemExit(str(err)) from err
        finally:
            engine.cleanup()
            _project_end(ctx)
    if ctx.cfg.engine == "claude-code":
        engine = ClaudeCodeEngine(ctx)
        try:
            engine.prepare()
            engine.headless(prompt)
        finally:
            engine.cleanup()
            _project_end(ctx)
        return engine.report()
    state_dir = ctx.cfg.resolve_state_dir(ctx.state_key)
    if ctx.cfg.resume_from == "repo" and handover.set_aside(state_dir, ctx.slug):
        print("Starting a fresh conversation from the repo; the last burst's is set aside (resume_from = repo).")
    agent, _ = build_agent(ctx)
    if resume and ctx.cfg.resume_from == "snapshot":
        restored = len(agent.messages)
        print(
            f"Restored {restored} message(s) from snapshot."
            if restored
            else "No snapshot; resuming from the task document."
        )
    try:
        _run(agent, ctx, prompt, interactive=False)
    finally:
        ctx.lead_metrics = metrics.of_agent(agent, models.model_name(ctx.cfg), ctx.cfg.provider)
        _project_end(ctx)
    return _report(agent, models.model_name(ctx.cfg), ctx.cfg.provider, ctx.delegated)


def _setup(ctx: HarnessContext, task: str, message: str | None, *, resume: bool) -> str | None:
    """A burst of the setup round (setup_round.py)."""
    if not resume and not setup_round.ready(ctx):
        raise SystemExit(f"{project.PLAN} already passes the plan check: this repo is set up. Run the task without "
                         "--setup.")
    ctx.setup_round = True
    print("The setup round: writing the project's plan.")
    prompt = setup_round.prompt(ctx, task, message, project.today())
    if resume:
        prompt += "\n\nSome of this may be done already, on this branch:\n\n" + handover.where_you_are(ctx)
    return _drive(ctx, prompt, resume=resume)


def _start(ctx: HarnessContext, task: str, message: str | None = None, *, setup: bool = False) -> str | None:
    if git.is_dirty(ctx.target):
        raise SystemExit(
            "The working tree has uncommitted changes. Commit or stash them first — "
            "the harness will not branch over your work."
        )
    # Branch setup happens here, deterministically, rather than being asked of the model.
    print(git.start_branch(ctx.target, ctx.branch, base=ctx.cfg.base_branch, remote=ctx.cfg.remote, auth=ctx.auth))
    if setup:
        return _setup(ctx, task, message, resume=False)
    if _project_or_side(ctx):
        print(f"{project.PLAN} has a roadmap: a project, recorded in {project.PROGRESS}.")
        instruction = "\n\n".join(part for part in (f"The person's message: {task}" if task else "", message or "")
                                    if part) or PROJECT_CARRY_ON
        return _drive(ctx, _project_prompt(ctx, instruction), resume=False)
    if ctx.target.read_file(state.doc_relpath(ctx.cfg, ctx.slug)) is not None:
        # The task's document came with the base: its earlier work was merged (and its branch is gone, or
        # this round has a branch of its own). Carry on from the document rather than start over.
        print(f"{state.doc_relpath(ctx.cfg, ctx.slug)} is in {ctx.cfg.base_branch}: the task's next round.")
        if ctx.cfg.resume_from == "repo":
            return _drive(ctx, REPO_NEXT_ROUND_PROMPT.format(base=ctx.cfg.base_branch, branch=ctx.branch,
                                                             where=handover.where_you_are(ctx),
                                                             instruction=message or NEXT_STEP), resume=False)
        return _drive(ctx, NEXT_ROUND_PROMPT.format(base=ctx.cfg.base_branch, branch=ctx.branch,
                                                    instruction=message or NEXT_STEP), resume=False)
    state.write(ctx.target, ctx.cfg, state.merge(state.read(ctx.target, ctx.cfg, ctx.slug), goal=task))
    return _drive(ctx, task, resume=False)


REVIEWED = """The person reviewed this task's PR ({pr}) since the last burst:
<review>
{items}
</review>{more}
Address each point: change the work, or say why not. Finishing again updates the same PR, and the body you finish \
with is posted on it as your answer to the review: for each point, what you changed, or why you didn't."""
REVIEW_MORE = """
That is not all of it: every comment, in full, is in {path} (never committed). Read it before you start."""
# What of a review goes into the prompt; all of it, when it is longer, is in REVIEW_FILE (the burst can't ask the
# forge itself: its token stays with the driver).
REVIEW_CHARS = 24000
REVIEW_FILE = ".harness/review.md"


def _review_feedback(ctx: HarnessContext) -> str:
    """What people said on the branch's open PR since its last commit (the last burst's work), for the next burst's
    first prompt; "" when there is no PR, nothing new, or the forge can't be asked. Each comment whole: what doesn't
    fit the prompt is in REVIEW_FILE, written for this burst (and one an earlier burst had removed)."""
    if not ctx.repo_slug:
        return ""
    ctx.target.run_shell(f"rm -f {shlex.quote(REVIEW_FILE)}", check=False)
    try:
        pr = git.find_pr(ctx.repo_slug, ctx.branch, ctx.cfg)
        if not pr:
            return ""
        since = git.last_work(ctx.target)
        said = git.feedback(pr, ctx.cfg, since=since)
    except git.GitError as err:
        print(f"! Could not read the PR's review: {err}", file=sys.stderr)
        return ""
    if not said:
        return ""
    said = [item for item in said if not item["text"].lstrip().startswith(review.ANSWER_MARK)]  # its own answers
    if not said:
        return ""
    ctx.answering_review = True
    lines = [f"- {item['who'] or 'someone'}" + (f" on {item['where']}" if item.get("where") else "")
             + f": {item['text'].strip()}" for item in said]
    shown, size = [], 0
    for line in lines:
        if size + len(line) > REVIEW_CHARS:
            break
        shown.append(line)
        size += len(line) + 1
    more = ""
    if len(shown) < len(lines):
        _exclude(ctx.target, REVIEW_FILE)
        ctx.target.write_file(REVIEW_FILE, f"# The review of {pr} since the last burst\n\n" + "\n\n".join(lines) + "\n")
        shown.append(f"- ... and {len(lines) - len(shown)} more, in {REVIEW_FILE}.")
        more = REVIEW_MORE.format(path=REVIEW_FILE)
        print(f"The PR's review is longer than the prompt takes: all of it is in {REVIEW_FILE}.")
    print(f"The PR has {len(said)} new comment(s) from review; they are in the first prompt.")
    return REVIEWED.format(pr=pr, items="\n".join(shown), more=more)


def _exclude(target: ExecTarget, relative: str) -> None:
    """Keep a file the harness writes in the work tree out of every commit (the repo's own info/exclude)."""
    line = shlex.quote("/" + relative)
    target.run_shell(f'exclude="$(git rev-parse --git-path info/exclude)" && mkdir -p "$(dirname "$exclude")" '
                     f'&& (grep -qxF {line} "$exclude" 2>/dev/null || echo {line} >> "$exclude")', check=False)


def _project_prompt(ctx: HarnessContext, instruction: str) -> str:
    # The current milestone's PR was merged since (its ticks are in the base): on to the next one.
    base = git.run(ctx.target, "show", f"{ctx.cfg.remote}/{ctx.cfg.base_branch}:{project.PROGRESS}", check=False)
    if moved := project.Record(ctx.target).advance(base):
        print(f"The last milestone was merged: on to {moved}.")
    return PROJECT_PROMPT.format(branch=ctx.branch, base=f"{ctx.cfg.remote}/{ctx.cfg.base_branch}",
                                 where=handover.where_you_are(ctx), instruction=instruction)


FIX_CONFLICT = """This task's PR can no longer be merged: {base} changed while it waited. This burst is only for that. Do the merge described below, make sure the work still holds with what it brought, and finish, which updates the same PR. Start nothing else."""


def _nothing_to_resolve(ctx: HarnessContext, how: str) -> None:
    """A burst for a PR's conflict that found none: the harness's merge, if there was one, is pushed, and the PR is
    as done as it was. No model runs. `how`: at_start's."""
    known = how in ("merged", "current")
    ctx.terminal, ctx.said = "pr", {"conflict": "none" if known else "unknown"}
    print("Nothing conflicts" + (": the base branch is merged in." if how == "merged" else ".") if known else
          "Whether it conflicts could not be worked out: the PR is left as it is.")
    try:
        if how == "merged":
            print(git.push(ctx.target, ctx.branch, remote=ctx.cfg.remote, auth=ctx.auth))
    except git.GitError as err:
        ctx.terminal, ctx.push_error, ctx.said = "push_failed", str(err), {"error": str(err)}
        return
    try:
        ctx.pr_url = git.find_pr(ctx.repo_slug, ctx.branch, ctx.cfg) if ctx.repo_slug else None
    except git.GitError as err:
        print(f"! Could not look up the PR: {err}", file=sys.stderr)


def _resume(ctx: HarnessContext, message: str | None, *, setup: bool = False, task: str = "",
            fix_conflict: bool = False) -> str | None:
    print(git.sync_branch(ctx.target, ctx.branch, remote=ctx.cfg.remote, auth=ctx.auth))
    how = base_branch.at_start(ctx, always=fix_conflict)
    if fix_conflict:
        if how != "conflict":
            return _nothing_to_resolve(ctx, how)
        fix = FIX_CONFLICT.format(base=f"{ctx.cfg.remote}/{ctx.cfg.base_branch}")
        message = f"{fix}\n\n{message}" if message else fix
    if review := _review_feedback(ctx):
        message = f"{review}\n\n{message}" if message else review
    if setup:
        return _setup(ctx, task, message, resume=True)
    _project_or_side(ctx)
    asks = handover.take_asks(ctx.cfg.resolve_state_dir(ctx.state_key), ctx.slug)
    if ctx.cfg.resume_from == "snapshot":  # the question is in the restored conversation
        return _drive(ctx, message or (PROJECT_RESUME_PROMPT if ctx.project else RESUME_PROMPT), resume=True)
    if asks and message:
        instruction = ANSWERED.format(asks="\n".join(f"- {ask}" for ask in asks), answer=message)
    else:
        instruction = message or (PROJECT_CARRY_ON if ctx.project else NEXT_STEP)
    if ctx.project:
        return _drive(ctx, _project_prompt(ctx, instruction), resume=True)
    return _drive(ctx, REPO_RESUME_PROMPT.format(where=handover.where_you_are(ctx), instruction=instruction),
                  resume=True)


def _branch_exists(ctx: HarnessContext) -> bool:
    remote = git.remote_has_branch(ctx.target, ctx.branch, remote=ctx.cfg.remote, auth=ctx.auth)
    return remote or bool(git.run(ctx.target, "branch", "--list", ctx.branch))


SETUP_HELP = ("The setup round: turn a foundation document in the repo, or --task, into a project's PLAN.md, "
              "PROGRESS.md and the rest (docs/project-layout.md), ending in a PR to review. Refused once the repo is "
              "a project whose plan passes the check.")


SIDE_HELP = ("A side task in a project whose plan another task works through: it keeps a task document of its own, and "
             "its PR leaves PLAN.md, PROGRESS.md and the rest of the record alone. In a repo with no plan it changes "
             "nothing.")


def cmd_start(args: argparse.Namespace) -> int:
    return _session(args, lambda ctx: _start(ctx, args.task, setup=args.setup))


def cmd_resume(args: argparse.Namespace) -> int:
    return _session(args, lambda ctx: _resume(ctx, args.message))


def cmd_run(args: argparse.Namespace) -> int:
    """Start the task if its branch does not exist yet, otherwise resume it.

    Idempotent, so a CronJob or a button can fire the same command every time.
    """
    def body(ctx: HarnessContext) -> str | None:
        ctx.side = bool(getattr(args, "side", False))
        if ctx.side and args.setup:
            raise SystemExit("--side is for a project that has its plan, and --setup writes one: give one or the other.")
        ctx.notes = tuple(note for note in getattr(args, "note", None) or () if note.strip())
        if _branch_exists(ctx):
            print(f"{ctx.branch} exists; resuming.")
            return _resume(ctx, args.message, setup=args.setup, task=args.task or "",
                           fix_conflict=getattr(args, "fix_conflict", False))
        if getattr(args, "fix_conflict", False):
            raise SystemExit(f"{ctx.branch} does not exist: it has no conflict to fix.")
        if not args.task and not args.setup and (ctx.side or not project.is_project(ctx.target)):
            # A project's plan is the task: a round with nothing more to say carries on with its milestone.
            raise SystemExit(f"{ctx.branch} does not exist yet, so --task is needed to start it.")
        return _start(ctx, args.task or "", args.message, setup=args.setup)

    return _session(args, body)


def cmd_review(args: argparse.Namespace) -> int:
    """Review an open PR with a fresh context (review.of_pr), read-only on its branch, and post it: as a review by
    the forge's reviewer with its verdict, or as a comment when there is none. Nothing is committed or pushed.

    --replay reviews a change as it stood, from --base to --head (a PR's merge base and its head then), with the
    same brief but nothing said on the PR, and posts nothing: the findings and verdict are in HARNESS_RESULT, to
    compare reviewers on changes whose review is already known."""
    if args.replay:
        for name in ("base", "head"):
            if not SHA.fullmatch(getattr(args, name) or ""):
                raise SystemExit(f"--replay needs --{name}, a commit's id (7 to 40 hex digits).")
    elif not args.pr:
        raise SystemExit("harness review needs --pr, the PR's URL (or --replay with --base and --head).")
    elif args.instructions or args.exclude:
        raise SystemExit("--instructions and --exclude are for a --replay: a PR's review has the harness's brief.")
    for name in ("max_minutes", "max_calls"):
        if getattr(args, name) is not None and getattr(args, name) < 1:
            raise SystemExit(f"--{name.replace('_', '-')} is at least 1.")

    def body(ctx: HarnessContext) -> str | None:
        cfg = ctx.cfg
        if args.replay:
            replay = _replay_checkout(ctx, args.base, args.head)
        else:
            if not git.remote_has_branch(ctx.target, ctx.branch, remote=cfg.remote, auth=ctx.auth):
                raise SystemExit(f"{ctx.branch} is not on {cfg.remote}: nothing to review.")
            print(git.sync_branch(ctx.target, ctx.branch, remote=cfg.remote, auth=ctx.auth))
        if args.max_calls and cfg.engine == "codex" and not args.by:
            raise SystemExit("Codex reports no count of its model calls: limit its review with --max-minutes.")
        minutes, calls = args.max_minutes or cfg.pr_review_max_minutes, args.max_calls or cfg.pr_review_max_calls
        ctx.cfg = replace(cfg, review_max_minutes=minutes, review_max_calls=calls, max_model_calls=calls,
                          max_burst_minutes=minutes, max_cost_usd=0.0)
        ctx.side = bool(getattr(args, "side", False))
        _project_or_side(ctx)  # a project's brief carries the milestone, not a task document
        try:
            # Before the reviewer starts. A replay's own instructions say what it judges by.
            rules = "" if args.instructions else review.repo_rules(ctx, fetch=not args.replay)
            if rules:
                print(f"What is blocking is the repo's to say: {review.RULES_FILE} on {cfg.remote}/{cfg.base_branch}.")
            findings, by = review.of_pr(ctx, args.pr or "", args.by or "", replay=args.replay, rules=rules,
                                        instructions=args.instructions or "", exclude=tuple(args.exclude))
        except ValueError as err:
            raise SystemExit(str(err)) from err
        finally:
            ctx.project = False  # a review is no burst of the project's
        print("\n" + findings)
        said, text = review.verdict(findings)
        ctx.terminal, ctx.said = "reviewed", {"review": text, "by": by, "verdict": said}
        if rules:
            ctx.said["rules"] = review.rules_label(rules)
        if args.replay:
            ctx.said["replay"] = {**replay, "pr": args.pr or None}
            print(f"\nReplayed ({said.replace('_', ' ')}): nothing was posted.")
            return None
        body = review.pr_comment(by, text, said)
        try:  # as the forge's reviewer, who can approve or request changes
            if posted := git.review_pr(args.pr, said, body, ctx.cfg):
                ctx.said["posted"] = posted
                print(f"\nReviewed {args.pr} ({said.replace('_', ' ')}): {posted}")
                return None
            print("The forge has no reviewer token: the review is a comment, and approves nothing.")
        except git.GitError as err:
            print(f"! Could not post the review as the reviewer, so it is a comment: {err}", file=sys.stderr)
        try:
            ctx.said["comment"] = git.comment_pr(args.pr, body, ctx.cfg)
            print(f"\nCommented on {args.pr}: {ctx.said['comment']}")
        except git.GitError as err:
            print(f"! Could not comment on {args.pr}: {err}", file=sys.stderr)
            ctx.said["reason"] = f"the comment could not be posted: {err}"
        return None

    return _session(args, body)


SHA = re.compile(r"[0-9a-fA-F]{7,40}")


def _replay_checkout(ctx: HarnessContext, base: str, head: str) -> dict[str, str]:
    """Check out `head`, detached, with the remote's base branch set to `base` in this clone alone: the brief, and
    any git command the reviewer runs, then see the change as it stood. A merged PR's head may be on no branch any
    more, so a forge's PR heads are fetched too (refs/pull/N/head).

    What came later (the fix the review asked for among it) is then taken out of the reviewer's sight: every other
    ref goes. Only in a clone this run made: in a checkout that was already there they may be someone's work."""
    target, cfg = ctx.target, ctx.cfg
    git.run(target, "fetch", "--quiet", cfg.remote, f"+refs/pull/*/head:refs/remotes/{cfg.remote}/pull/*",
            check=False, auth=ctx.auth)
    found = {}
    for name, sha in (("base", base), ("head", head)):
        full = git.run(target, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False)
        if not full and len(sha) == 40:
            git.run(target, "fetch", "--quiet", cfg.remote, sha, check=False, auth=ctx.auth)
            full = git.run(target, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False)
        if not full:
            raise SystemExit(f"The {name} commit {sha} is not in {cfg.remote} (on a branch, or a PR's head): "
                             "nothing to replay.")
        found[name] = full
    git.run(target, "checkout", "--quiet", "--detach", found["head"])
    git.run(target, "update-ref", f"refs/remotes/{cfg.remote}/{cfg.base_branch}", found["base"])
    if ctx.cloned:
        _only_the_replay(target, f"refs/remotes/{cfg.remote}/{cfg.base_branch}")
    else:
        print(f"! {target.repo} was already there, so its other branches are left: the reviewer can see commits "
              "later than the change it is given.", file=sys.stderr)
    print(f"Replaying the change at {found['head'][:12]} against {found['base'][:12]} "
          f"(as {cfg.remote}/{cfg.base_branch}): nothing will be posted.")
    return found


def _only_the_replay(target: Any, base: str) -> None:
    """Remove every ref but `base` from a replay's clone, and what else names a later commit: the reflogs,
    FETCH_HEAD and ORIG_HEAD. HEAD is detached, so it stays. Raises GitError if anything later can still be reached."""
    # In one go: a repo has a ref for each of its PRs. --no-deref: origin/HEAD goes, not the branch it names.
    target.run_shell(
        "git for-each-ref --format='delete %(refname)' | grep -vxF " + shlex.quote(f"delete {base}")
        + " | git update-ref --no-deref --stdin; git reflog expire --expire=now --expire-unreachable=now --all; "
        'rm -f "$(git rev-parse --git-path FETCH_HEAD)" "$(git rev-parse --git-path ORIG_HEAD)"', check=False)
    if left := git.run(target, "rev-list", "--all", "--reflog", "--not", "HEAD", base, "--max-count=1"):
        raise git.GitError(f"a commit later than the replayed change is still in the clone: {left}")


def cmd_chat(args: argparse.Namespace) -> int:
    def body(ctx: HarnessContext) -> str | None:
        if _branch_exists(ctx):
            print(git.sync_branch(ctx.target, ctx.branch, remote=ctx.cfg.remote, auth=ctx.auth))
        else:
            print(git.start_branch(ctx.target, ctx.branch, base=ctx.cfg.base_branch, remote=ctx.cfg.remote, auth=ctx.auth))
        repo_commands.setup(ctx)  # you are the one at the prompt: it says how setup went
        if ctx.cfg.engine == "codex":
            ctx.project = project.is_project(ctx.target)
            engine = CodexTask(ctx)
            try:
                engine.prepare()
                engine.interactive("Work with the user on the current task.")
            except CodexError as err:
                raise SystemExit(str(err)) from err
            finally:
                engine.cleanup()
                _project_end(ctx)
            return None
        if ctx.cfg.engine == "claude-code":
            engine = ClaudeCodeEngine(ctx)
            try:
                engine.prepare()
                engine.interactive()
            finally:
                engine.cleanup()
            return None
        agents.lead_for(ctx, None)
        ctx.project = project.is_project(ctx.target)
        agent, _ = build_agent(ctx)
        restored = len(agent.messages)
        print(f"Restored {restored} message(s)." if restored else "Fresh session.")
        print("Type a message, or /quit to stop (state is saved after every turn).")
        while not ctx.terminal:
            try:
                line = input("\nyou> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line in {"/quit", "/exit"}:
                break
            _run(agent, ctx, line, interactive=True)
        ctx.lead_metrics = metrics.of_agent(agent, models.model_name(ctx.cfg), ctx.cfg.provider)
        return _report(agent, models.model_name(ctx.cfg), ctx.cfg.provider, ctx.delegated)

    return _session(args, body)


def cmd_plan(args: argparse.Namespace) -> int:
    """`plan check`: a project's layout, read from the repo's files on this machine (--repo, or here)."""
    root = Path(args.repo or ".").expanduser()
    plan_file = root / project.PLAN
    if not plan_file.is_file():
        print(f"No {project.PLAN} in {root}.", file=sys.stderr)
        return 1
    progress_file = root / project.PROGRESS
    problems = project.check_plan(plan_file.read_text(),
                                  progress_file.read_text() if progress_file.is_file() else None)
    for problem in problems:
        print(f"- {problem}")
    if problems:
        return 1
    milestones = project.parse_plan(plan_file.read_text()).milestones
    print(f"{project.PLAN}: {len(milestones)} milestones, "
          f"{sum(len([i for i in m.items if not i.struck]) for m in milestones)} Accept items. Fine.")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """Tasks in flight: sandbox claims and harness Jobs, found by their labels."""
    cfg = HarnessConfig.load(None, _overrides(args))
    rows = [("KIND", "NAME", "TASK", "STATUS", "DETAIL")]
    for item in containers.list_containers():
        rows.append((item["binary"], item["name"], item["task"], item["status"], item["image"]))
    try:
        claims = agent_sandbox.list_claims(cfg)
    except agent_sandbox.AgentSandboxError as err:
        claims = []
        print(f"(sandbox claims unavailable: {err})", file=sys.stderr)
    for claim in claims:
        meta, status = claim["metadata"], claim.get("status", {})
        ready = next((c for c in status.get("conditions", []) if c.get("type") == "Ready"), {})
        rows.append((
            "claim",
            meta["name"],
            meta.get("labels", {}).get(agent_sandbox.LABEL_TASK, "?"),
            "ready" if ready.get("status") == "True" else ready.get("reason", "pending"),
            f"until {claim['spec'].get('lifecycle', {}).get('shutdownTime', '?')}  "
            f"{meta.get('annotations', {}).get(agent_sandbox.ANNOTATION_REPO, '')}",
        ))
    for job_row in agent_sandbox.list_jobs(cfg):
        meta, status = job_row["metadata"], job_row.get("status", {})
        phase = "running" if status.get("active") else "succeeded" if status.get("succeeded") else \
            "failed" if status.get("failed") else "pending"
        rows.append((
            "job",
            f"{meta['namespace']}/{meta['name']}",
            meta.get("labels", {}).get(agent_sandbox.LABEL_TASK, "?"),
            phase,
            f"started {status.get('startTime', '-')}",
        ))
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[4])
    return 0


def cmd_session(args: argparse.Namespace) -> int:
    """Long-lived interactive sandboxes: see session.py."""
    cfg = HarnessConfig.load(None, _overrides(args))
    if cfg.target not in ("local", "podman", "docker", "agent-sandbox"):
        raise SystemExit(f"harness session runs on podman, docker or agent-sandbox (target is {cfg.target}).")
    if cfg.runner:
        raise SystemExit("Sessions don't run on a runner yet: their UI would be served on the runner, which "
                         "nothing forwards. Run tasks and jobs there.")
    session.use(cfg.target)
    # On a cluster: the same commands, on a claimed sandbox behind the shared gateway.
    sessions: Any = cluster_session if cfg.target == "agent-sandbox" else session
    try:
        if args.action == "list":
            rows = sessions.list_sessions(cfg)
            if not rows:
                print("No sessions.")
            for row in rows:
                print(f"{row['name']:<24} {row['status']:<8} {row['agent']:<12} {row['ui']:<34} {row['repo']}")
            return 0
        if args.action == "reap":
            if sessions is not cluster_session:
                raise SystemExit("harness session reap is for sessions on a cluster: on podman, --idle stops a "
                                 "session by itself.")
            print(cluster_session.reap(cfg))
            return 0
        if not args.name:
            raise SystemExit(f"harness session {args.action} needs a session name.")
        if args.action == "start":
            given = {} if args.repos is None else {"repos": tuple(r.strip() for r in args.repos.split(",") if r.strip())}
            if args.task_credential is not None:
                given["task_credential"] = args.task_credential
            if given and sessions is not cluster_session:
                raise SystemExit("--repos and --task-credential are for a claude-remote session, on a cluster.")
            print(sessions.start(cfg, args.name, port=args.port or 0, bind=args.bind or "", config_file=args.opencode_config or "",
                                terminal=args.terminal, terminal_port=args.terminal_port or 0,
                                idle=args.idle, lifetime=args.lifetime, agent=args.session_agent,
                                allow=tuple(h.strip() for h in args.allow.split(",") if h.strip())
                                if args.allow is not None else None, **given))
        elif args.action == "stop":
            print(sessions.stop(cfg, args.name))
        else:
            print(sessions.remove(cfg, args.name))
    except (session.SessionError, containers.ContainerError, git.GitError, ExecError, agent_sandbox.AgentSandboxError,
            GatewayError, mcp.MCPError) as err:
        raise SystemExit(str(err)) from err
    return 0


def cmd_egress(args: argparse.Namespace) -> int:
    """What gateways refused, and approving it: see egress.py."""
    cfg = HarnessConfig.load(None, _overrides(args))
    try:
        if args.action == "pending":
            rows = egress.pending()
            if not rows:
                print("Nothing refused and unapproved on a running gateway.")
            for row in rows:
                print(f"{row['id']:<12} {row['destination']:<36} x{row['times']:<4} {row['last']}  {row['sandbox']}")
            if rows:
                print("\nApprove one with: harness egress approve ID [--scope once|session|2h|permanent]")
        elif args.action == "list":
            hosts = containers.approved(cfg)
            print("\n".join(hosts) if hosts else "Nothing is allowed for good beyond egress_allow.")
        elif not args.what:
            raise SystemExit(f"harness egress {args.action} needs {'an id' if args.action == 'approve' else 'a host'}.")
        elif args.action == "approve":
            print(egress.approve(cfg, args.what, args.scope))
        elif args.action == "allow":
            print(egress.allow(cfg, args.what))
        else:
            print(egress.revoke(cfg, args.what))
    except (egress.EgressError, containers.ContainerError) as err:
        raise SystemExit(str(err)) from err
    return 0


def cmd_job(args: argparse.Namespace) -> int:
    """Scheduled or triggered runs that end in a report: see job.py."""
    try:
        spec = job.load(args.dir)
        cfg = job.config(spec, _overrides(args))
        if args.action == "check":
            print(job.describe(spec, cfg))
            job.check(spec)
            return 0
        if args.action == "runs":
            runs = job.list_runs(cfg, spec.name)
            for item in runs:
                refused = (item.get("egress") or {}).get("refused_count")
                print(f"{item['id']}  {item.get('state', '?'):8}  {item.get('seconds', '-'):>5}s  "
                      f"{item.get('engine', '')}"
                      + (f"  {refused} refused" if refused else "")
                      + (f"  {item['reason']}" if item.get("reason") else ""))
            if not runs:
                print(f"No runs of {spec.name} yet.")
            return 0
        if args.action == "memory":
            return _job_memory(spec, cfg, args)
        if args.action in ("plans", "approve", "reject"):
            return _job_plans(spec, cfg, args)
        if args.action == "apply":
            return job.apply(spec, cfg, args.plan or "")
        mcp.check_keys(cfg)
        skills.found(cfg)
        return job.run(spec, cfg)
    except (job.JobError, containers.ContainerError, mcp.MCPError, skills.SkillsError) as err:
        raise SystemExit(str(err)) from err


def _job_plans(spec: job.JobSpec, cfg: Any, args: argparse.Namespace) -> int:
    """An act-mode job's plans: list them, or approve or reject items of one (the newest by default)."""
    import getpass

    from . import plans

    try:
        if args.action != "plans":
            run_id = args.plan or plans.load(cfg, spec.name)["run"]
            decision = "approve" if args.action == "approve" else "reject"
            plan = plans.decide(cfg, spec.name, run_id, {item: decision for item in args.items or ["*"]},
                                by=f"cli:{getpass.getuser()}")
            shown = [plan]
        else:
            shown = [plans.load(cfg, spec.name, args.plan)] if args.plan else plans.list_plans(cfg, spec.name, limit=5)
    except plans.PlanError as err:
        raise SystemExit(str(err)) from err
    marks = {"approve": "+", "reject": "-", None: "?"}
    for plan in shown:
        print(f"Plan from run {plan['run']}: {plan['state']}"
              + (f", open until {plan['expires']}" if plan["state"] == "open" else ""))
        for item in plan["items"]:
            print(f"  [{marks[item['decision']]}] {item['id']}: {item['title']}")
    if not shown:
        print(f"{spec.name} has no plans." + ("" if spec.mode == "act" else " (Only a job with mode = \"act\" makes them.)"))
    elif shown[0]["state"] == "open" and all(i["decision"] for i in shown[0]["items"]):
        print(f"Every item is decided: `harness job apply {args.dir}` does what was approved.")
    return 0


def _job_memory(spec: job.JobSpec, cfg: Any, args: argparse.Namespace) -> int:
    """What a job keeps between runs: show it, --clear it, or --restore a run's."""
    from . import memory

    where = memory.directory(cfg, spec.name)
    if args.clear:
        memory.clear(cfg, spec.name)
        print(f"Cleared {spec.name}'s memory: its next run starts with none.")
        return 0
    if args.restore:
        try:
            kept = memory.restore(cfg, spec.name, job.runs_dir(cfg, spec.name), args.restore)
        except memory.JobMemoryError as err:
            raise SystemExit(str(err)) from err
        print(f"{spec.name}'s memory is what run {args.restore} left: {kept['files']} files, {kept['bytes']} bytes.")
        return 0
    if not spec.memory:
        print(f"{spec.name} keeps no memory ([job] memory = true in its job.toml to keep it).")
    files = sorted(p for p in where.rglob("*") if p.is_file()) if where.is_dir() else []
    for path in files:
        print(f"{path.stat().st_size:>9}  {path.relative_to(where)}")
    print(f"{len(files)} files in {where}." if files else f"Nothing kept in {where}.")
    kept = [r["id"] for r in job.list_runs(cfg, spec.name) if (job.runs_dir(cfg, spec.name) / r["id"] / memory.SNAPSHOT).is_file()]
    if kept:
        print(f"Runs whose memory can be restored (--restore RUN-ID): {', '.join(kept)}")
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    """A task with no repo, ending in an answer: see ask.py."""
    return ask.run(args.slug, args.task, args.message, _overrides(args))


def cmd_codex(args: argparse.Namespace) -> int:
    """Sign this harness in to a ChatGPT subscription for Codex tasks and jobs."""
    cfg = HarnessConfig.load(None, _overrides(args))
    try:
        if args.action == "login":
            found = codex_auth.login(cfg)
            who = " ".join(value for value in (found.get("email"), found.get("plan")) if value)
            print(f"Codex is signed in{f' as {who}' if who else ''}. Tasks and jobs can use this login.")
        elif args.action == "status":
            found = codex_auth.status(cfg)
            if found["logged_in"]:
                who = " ".join(value for value in (found.get("email"), found.get("plan")) if value)
                print(f"Signed in to ChatGPT{f' as {who}' if who else ''}; login in {found['home']}.")
            else:
                print(f"No ChatGPT login for Codex in {found['home']}. Run `harness codex login`.")
                return 1
        elif args.action == "logout":
            print("Removed the Codex login." if codex_auth.remove(cfg) else "No Codex login was saved.")
    except (codex_auth.CodexAuthError, OSError) as err:
        raise SystemExit(str(err)) from err
    return 0


def cmd_oauth(args: argparse.Namespace) -> int:
    """Sign in once, for a job's refresh token: see oauth.py."""
    from . import oauth

    try:
        out = oauth.sign_in(Path(args.client_file), Path(args.out), tuple(args.scope) or oauth.DEFAULT_SCOPES,
                            paste=(lambda: input("Address: ")) if args.paste else None)
    except oauth.OAuthError as err:
        raise SystemExit(str(err)) from err
    print(f"Saved the refresh token to {out}, readable by you alone. Set it where the job's credentials are read "
          "(the orchestrator's Settings, as the job's env, such as GOOGLE_REFRESH_TOKEN), with the client's id "
          f"and secret from {args.client_file}, then delete {out}.")
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    """Remove a target a run kept: a sandbox claim, or a container with its egress sidecar."""
    cfg = HarnessConfig.load(None, _overrides(args))
    if cfg.claim_name:
        target: ExecTarget = agent_sandbox.AgentSandboxTarget(
            repo=DEFAULT_REMOTE_REPO, pod="", claim=cfg.claim_name, owned=True,
            namespace=cfg.namespace or None, context=cfg.kube_context or None, kubectl=cfg.kubectl,
        )
    elif cfg.runner_workdir:
        found = runner.find(cfg, cfg.runner) if cfg.runner else None
        if found is None or found.kind != "ssh":
            raise SystemExit("--runner-workdir is a directory on a plain-host runner: name it with --runner.")
        target = runner.SshTarget(repo=cfg.runner_workdir, ssh=runner.connection(found).argv, runner=found.name,
                                  destination=found.destination, workdir=cfg.runner_workdir, owned=True)
    elif cfg.docker_container:
        runner.connect_engine(cfg)
        target = containers.kept(cfg, binary=cfg.target if cfg.target in ("docker", "podman") else "podman")
    else:
        raise SystemExit("Name what to release: --claim NAME, --docker-container NAME (with --target docker/podman), "
                         "or --runner-workdir PATH (with --runner).")
    print(target.release())
    return 0


def cmd_recycle_warm(args: argparse.Namespace) -> int:
    """Replace the idle sandboxes of the pools (pool, root_pool, task_pools) that differ from their templates now."""
    from . import warm_pool

    cfg = HarnessConfig.load(None, _overrides(args))
    pools = tuple(dict.fromkeys(p for p in (cfg.pool, cfg.root_pool, *cfg.task_pools) if p))
    if not pools:
        raise SystemExit("Name the warm pools: --pool (and root_pool in the configuration).")
    try:
        done = warm_pool.recycle(cfg, pools)
    except agent_sandbox.AgentSandboxError as err:
        raise SystemExit(str(err)) from err
    print("\n".join(done) or f"The idle sandboxes of {', '.join(pools)} are up to date.")
    return 0


def main(argv: list[str] | None = None) -> int:
    # Progress should reach whatever is reading as it happens, even through a pipe.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(
        prog="harness",
        description=__doc__,
        epilog="Every setting is also a HARNESS_* environment variable; see HarnessConfig.env_var_names().",
    )
    parser.add_argument("--repo", help=f"Repo path. Local default: the current directory. "
                                       f"For remote targets, the path inside the container or pod "
                                       f"(default {DEFAULT_REMOTE_REPO}).")
    parser.add_argument("--repo-url", dest="repo_url",
                        help="Clone this into the target first. Required for agent-sandbox.")
    parser.add_argument("--config", action="append", metavar="FILE",
                        help="A config file layered over your own (repeatable, later ones win): a scenario's "
                             f"profiles and settings, say. Also {CONFIG_FILES_ENV}, os.pathsep-separated.")

    where = parser.add_argument_group("where work happens")
    where.add_argument("--target", choices=["local", "docker", "podman", "kubectl", "agent-sandbox", "ssh"],
                       help="Execution target (default: local). ssh is a runner's: --runner picks it.")
    where.add_argument("--runners", action="append", metavar="NAME=URL",
                       help="A host of your own to run on (repeatable; replaces the runners setting): "
                            "ssh://user@host (a plain host), podman+ssh://user@host/SOCKET or docker+ssh://user@host "
                            "(its engine). See harness/runner.py.")
    where.add_argument("--runner", help="Run on this runner (one of runners); it decides the target.")
    where.add_argument("--runner-workdir", dest="runner_workdir",
                       help="Attach to this directory on a plain-host runner, which an earlier run kept.")
    where.add_argument("--pod", help="Pod name, for target=kubectl.")
    where.add_argument("--namespace", help="Namespace of the pod, or of the sandbox claims.")
    where.add_argument("--container", help="Container within the pod.")
    where.add_argument("--kube-context", dest="kube_context", help="kubeconfig context.")
    where.add_argument("--docker-container", dest="docker_container",
                       help="Attach to this container, for target=docker/podman. Default: start a fresh one.")
    where.add_argument("--image", help="Image a fresh docker/podman container starts from.")
    where.add_argument("--root", action=argparse.BooleanOptionalAction, default=None,
                       help="Run a fresh container as root, so the agent can install packages. Rootless podman "
                            "only, where that is still your own user outside the container; for a session on a "
                            "cluster, claimed from root_pool (a user-namespace template).")
    where.add_argument("--egress", choices=["open", "log", "allowlist"],
                       help="Network for a fresh docker/podman container. log: no route out except a gateway "
                            "that records everything. allowlist: the gateway only reaches --egress-allow hosts, "
                            "over HTTPS (default: open).")
    where.add_argument("--egress-inject", dest="egress_inject",
                       help="Comma-separated credentials the gateway adds so the container never holds them. "
                            "git: the driver's git token, on requests to the repo. model: Claude Code's API "
                            "key or token (engine=claude-code). Needs --egress log or allowlist.")
    where.add_argument("--egress-webhook", dest="egress_webhook",
                       help="URL the gateway POSTs each refusal to, as JSON (--egress allowlist).")
    where.add_argument("--gateway-image", dest="gateway_image",
                       help="Image of the gateway sidecar, for --egress log/allowlist.")
    where.add_argument("--egress-allow", dest="egress_allow",
                       help="Comma-separated hosts for --egress allowlist; replaces the default list. "
                            "'*.example.com' matches subdomains. The repo's host is always added.")
    where.add_argument("--egress-add", dest="egress_add",
                       help="Comma-separated hosts added to the allowlist, keeping egress_allow (a task's own).")
    where.add_argument("--pool", help="SandboxWarmPool to claim a sandbox from, for target=agent-sandbox.")
    where.add_argument("--claim", help="Attach to an existing SandboxClaim instead of claiming a new one.")
    where.add_argument("--claim-ttl", type=int, dest="claim_ttl",
                       help="Seconds until the controller deletes the claim regardless (default 4h).")
    where.add_argument("--keep-claim", dest="keep_claim", action=argparse.BooleanOptionalAction, default=None,
                       help="Keep the claim after the run instead of releasing it.")

    engine = parser.add_argument_group("engine")
    engine.add_argument("--engine", choices=list(ENGINES),
                        help="strands (default): the harness's own agent. claude-code or codex: run that CLI in the target.")
    engine.add_argument("--codex-auth", dest="codex_auth", choices=list(codex_auth.AUTH_MODES),
                        help="engine=codex: auto (an API key, else a ChatGPT login), api-key, or chatgpt. "
                             "ChatGPT runs are serialized because their refresh token rotates.")
    engine.add_argument("--mcp", action="append", metavar="NAME=URL",
                        help="An MCP server the agent connects to, over HTTPS (repeatable; replaces the mcp "
                             "setting): context7=https://mcp.context7.com/mcp. A key in the driver's "
                             "NAME_API_KEY is sent as a bearer token, added by the gateway for a sandbox.")
    engine.add_argument("--skills", action="append", metavar="PATH",
                        help="A skill of your own (a directory with a SKILL.md) or a folder of them, on this "
                             "machine, for any engine (repeatable; replaces the skills setting).")
    engine.add_argument("--forges", action="append", metavar="NAME=URL",
                        help="A Forgejo (or Gitea) besides github.com (repeatable; replaces the forges setting): "
                             "forgejo=https://forgejo.example.com. Its token is the driver's NAME_TOKEN.")
    engine.add_argument("--claude-json", dest="claude_json",
                        help="JSON file merged into the target's ~/.claude.json (engine=claude-code).")
    engine.add_argument("--claude-settings", dest="claude_settings",
                        help="JSON file merged into the target's ~/.claude/settings.json (engine=claude-code).")
    engine.add_argument("--permission-mode", dest="permission_mode",
                        choices=["default", "acceptEdits", "plan", "bypassPermissions"],
                        help="Claude Code permission mode (default: acceptEdits; bypassPermissions runs "
                             "anything without asking, in a sandbox only).")

    model = parser.add_argument_group("model")
    model.add_argument("--provider", help="anthropic (default), openai, bedrock, llamacpp, ollama, gemini, "
                       "an installed plugin, or module:function.")
    model.add_argument("--model", help="Override model_id.")
    model.add_argument("--base-url", dest="base_url", help="Endpoint override.")
    model.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    model.add_argument("--max-tokens", type=int, dest="max_tokens")
    model.add_argument("--agent", help="Run as this [agents.NAME] profile instead of the top-level model.")
    model.add_argument("--delegate-to", dest="delegate_to", metavar="NAMES",
                       help="Comma-separated profiles the lead may hand work to (engine=strands; '' for none).")
    model.add_argument("--router", help="A profile that picks which profile does a new task (see harness/agents.py; "
                                        "'' for no routing).")
    model.add_argument("--offload-max-tokens", type=int, dest="offload_max_tokens",
                       help="Offload tool results larger than this. Set very high to disable.")

    flow = parser.add_argument_group("workflow")
    flow.add_argument("--base-branch", dest="base_branch", help="Branch to base work on.")
    flow.add_argument("--draft-pr", dest="draft_pr", action=argparse.BooleanOptionalAction, default=None,
                      help="Open pull requests as drafts.")
    flow.add_argument("--push", action=argparse.BooleanOptionalAction, default=None,
                      help="Push the branch when finishing (default: on).")

    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", help="Begin a new task on a fresh branch.")
    start.add_argument("slug")
    start.add_argument("--task", required=True, help="What to do.")
    start.add_argument("--setup", action="store_true", help=SETUP_HELP)
    start.set_defaults(func=cmd_start)

    resume = sub.add_parser("resume", help="Continue a task headlessly.")
    resume.add_argument("slug")
    resume.add_argument("--message", help="Instruction for this burst.")
    resume.set_defaults(func=cmd_resume)

    run = sub.add_parser("run", help="Start the task if its branch is new, else resume it. For Jobs and cron.")
    run.add_argument("slug")
    run.add_argument("--task", help="What to do. Needed only when the task has not started yet.")
    run.add_argument("--message", help="Instruction for this burst, when resuming, or for a next round.")
    run.add_argument("--side", action="store_true", help=SIDE_HELP)
    run.add_argument("--note", action="append", metavar="TEXT",
                     help="Something to take into account besides the work this burst would do anyway, which "
                          "--message replaces. Can be given more than once.")
    run.add_argument("--branch", help="The branch to work on (default: the branch prefix and the slug). A new one, "
                                      "when the task's document is already in the base branch, is a next round: "
                                      "it carries on from the document, after earlier work was merged.")
    run.add_argument("--setup", action="store_true", help=SETUP_HELP)
    run.add_argument("--fix-conflict", action="store_true",
                     help="Only make the task's PR mergeable again: merge the base branch in, and have the model "
                          "resolve what conflicts. With nothing in conflict no model runs.")
    run.set_defaults(func=cmd_run)

    rv = sub.add_parser("review", help="Review a task's open PR with a fresh context, read-only, and post it as the "
                                       "forge's reviewer, approving or requesting changes (a comment without a "
                                       "reviewer token): with --by a profile, or with engine=claude-code (--model).")
    rv.add_argument("slug")
    rv.add_argument("--pr", help="The PR's URL. With --replay, only named in the brief.")
    rv.add_argument("--side", action="store_true", help="The PR is a side task's (run --side): reviewed against its "
                                                        "task document, not the project's milestone.")
    rv.add_argument("--branch", help="The PR's branch (default: the branch prefix and the slug).")
    rv.add_argument("--by", help="A profile ([agents.NAME]) to review with, rather than the engine's "
                                   "own model (claude-code or codex).")
    rv.add_argument("--replay", action="store_true", help="Review the change from --base to --head as it stood, "
                                                          "without what was said on the PR, and post nothing.")
    rv.add_argument("--base", help="With --replay: the commit the change is against (the PR's merge base).")
    rv.add_argument("--head", help="With --replay: the change's commit (the PR's head when it was reviewed).")
    rv.add_argument("--instructions", help="With --replay: what the reviewer is to look for and the form of its "
                                           "reply, in place of the harness's (findings, then a verdict).")
    rv.add_argument("--exclude", action="append", default=[], metavar="PATHSPEC",
                    help="With --replay: a path left out of the brief's diff and file list, as a git glob pathspec "
                         "(Cargo.lock, docs/vendor/, **/*.png). Repeat for more.")
    rv.add_argument("--max-minutes", type=int, help="The review's limit in minutes (default: pr_review_max_minutes).")
    rv.add_argument("--max-calls", type=int, help="The review's limit in model calls (default: pr_review_max_calls).")
    rv.set_defaults(func=cmd_review)

    chat = sub.add_parser("chat", help="Drive a task interactively, starting it if needed.")
    chat.add_argument("slug")
    chat.set_defaults(func=cmd_chat)

    ls = sub.add_parser("list", help="Show containers, sandbox claims, and harness Jobs in flight.")
    ls.set_defaults(func=cmd_list)

    plan = sub.add_parser("plan", help="A project's PLAN.md and PROGRESS.md (docs/project-layout.md).")
    plan.add_argument("action", choices=["check"], help="check: whether they are laid out as the harness reads "
                                                        "them; exit 1 with what is wrong, if not.")
    plan.set_defaults(func=cmd_plan)

    sess = sub.add_parser("session", help="Long-lived interactive sandboxes with a web UI (podman, or "
                                          "agent-sandbox behind the cluster's gateway).")
    sess.add_argument("action", choices=["start", "stop", "rm", "list", "reap"],
                      help="start: start it, or show a running one. stop: remove the containers, keep the "
                           "workspace. rm: delete the workspace too. list: sessions and where they are. "
                           "reap (on a cluster): stop each session idle for longer than its --idle.")
    sess.add_argument("name", nargs="?", help="The session's name.")
    sess.add_argument("--port", type=int, help="Host port for the UI (default: a free one, then the same one).")
    sess.add_argument("--bind", help="Host address the UI listens on (default 127.0.0.1; a LAN address or "
                                     "0.0.0.0 to reach it from other machines).")
    # Its own dest: `agent` is the global --agent, a model profile's name.
    sess.add_argument("--agent", dest="session_agent", choices=session.CLUSTER_AGENTS,
                      help="Use opencode's web UI or a browser terminal running Claude Code or Codex, or on a cluster "
                           "claude-remote: Claude Code, used from the Claude app. "
                           "Default: as the session was last started; opencode for a new one.")
    sess.add_argument("--allow", help="The session's own allowlist entries, comma-separated (host or host:port), "
                                      "kept with it and added to the defaults each start. Replaces what it had.")
    sess.add_argument("--repos", help="For claude-remote: the repos to clone, comma-separated, each "
                                      "https://host/owner/repo.git, with =CREDENTIAL after it to name the credential "
                                      "holding a token for it. Replaces what it had.")
    sess.add_argument("--task-credential", dest="task_credential", metavar="NAME",
                      help="For claude-remote: the credential holding a (limited) orchestrator API token, to create "
                           "tasks with. Needs orchestrator_url.")
    sess.add_argument("--terminal", action=argparse.BooleanOptionalAction, default=None,
                      help="Also serve a terminal in the browser (zellij), behind its own login token. "
                           "Default: as the session was last started; off for a new one.")
    sess.add_argument("--terminal-port", type=int, dest="terminal_port", help="Host port for the terminal.")
    sess.add_argument("--idle", help="Stop the session after this long with nothing going in or out: 90m, 2h, "
                                     "1d, or seconds. 0 for never. Default: as last started; never for a new one.")
    sess.add_argument("--lifetime", help="Stop the session this long after it starts, whatever it is doing. "
                                         "Same forms as --idle.")
    sess.add_argument("--opencode-config", dest="opencode_config",
                      help="An opencode.json to use as is, instead of one written from the harness's model settings.")
    sess.set_defaults(func=cmd_session)

    eg = sub.add_parser("egress", help="See what a gateway refused, and approve it.")
    eg.add_argument("action", choices=["pending", "approve", "allow", "revoke", "list"],
                    help="pending: refusals on running gateways. approve ID: let one through. allow / revoke "
                         "HOST[:PORT]: for good. list: what is allowed for good.")
    eg.add_argument("what", nargs="?", help="A refusal's id (approve), or a host (allow, revoke).")
    eg.add_argument("--scope", default="session",
                    help="For approve: once, session (until that gateway stops; the default), a duration "
                         "(90m, 2h, 1d), or permanent.")
    eg.set_defaults(func=cmd_egress)

    jb = sub.add_parser("job", help="Run a job: a directory with job.toml and prompt.md, ending in a report.")
    jb.add_argument("action", choices=["run", "check", "runs", "memory", "plans", "approve", "reject", "apply"],
                    help="run: one run, in a fresh container, its report sent to the job's outputs. "
                         "check: show what a run would use, and what is missing. "
                         "runs: its recent runs. "
                         "memory: what it keeps from one run to the next ([job] memory = true). "
                         "plans: what a job in act mode proposed; approve, reject: items of its newest plan (all "
                         "that are left, with none named); apply: do what was approved.")
    jb.add_argument("dir", help="The job's directory.")
    jb.add_argument("items", nargs="*", help="For approve and reject: the plan's item ids (default: all left).")
    jb.add_argument("--plan", metavar="RUN_ID", help="For plans, approve, reject, apply: the plan from that run "
                    "(default: the newest).")
    jb.add_argument("--restore", metavar="RUN_ID", help="For memory: go back to what that run left.")
    jb.add_argument("--clear", action="store_true", help="For memory: forget it all.")
    jb.set_defaults(func=cmd_job)

    question = sub.add_parser("ask", help="A task with no repo, ending in an answer rather than a PR: a question, "
                                           "a summary, research. Runs in a fresh sandbox, as a job does.")
    question.add_argument("slug")
    question.add_argument("--task", help="The question. Needed only for the first run.")
    question.add_argument("--message", help="A follow-up, answered with the earlier questions and answers in view.")
    question.set_defaults(func=cmd_ask)

    cx = sub.add_parser("codex", help="Sign in to ChatGPT for Codex tasks and jobs (a Plus/Pro subscription, "
                                      "not API billing): login, status, or logout.")
    cx.add_argument("action", choices=["login", "status", "logout"])
    cx.set_defaults(func=cmd_codex)

    sign = sub.add_parser("oauth", help="Sign in once, for the refresh token a job's secret is exchanged from "
                                         "(token_url). Writes it to a file; never prints it.")
    sign.add_argument("client_file", help="The OAuth client's JSON, of the \"Desktop app\" kind.")
    sign.add_argument("--out", default="refresh-token.txt", help="Where to write it (default refresh-token.txt).")
    sign.add_argument("--scope", action="append", default=[],
                      help="A scope to ask for (repeatable; default: read Gmail and Google Calendar).")
    sign.add_argument("--paste", action="store_true",
                      help="Sign in in a browser elsewhere and paste back the address it ends on (over ssh).")
    sign.set_defaults(func=cmd_oauth)

    release = sub.add_parser("release",help="Remove a kept target (--claim, or --docker-container).")
    release.set_defaults(func=cmd_release)

    recycle = sub.add_parser("recycle-warm", help="Replace the warm pools' idle sandboxes that are out of date "
                             "with their template (--pool and root_pool, --namespace).")
    recycle.set_defaults(func=cmd_recycle_warm)

    args = parser.parse_args(argv)
    if args.config:
        # Through the environment, so every load (and a job's run) layers them.
        os.environ[CONFIG_FILES_ENV] = os.pathsep.join(
            [*filter(None, os.environ.get(CONFIG_FILES_ENV, "").split(os.pathsep)), *args.config])
    try:
        return args.func(args)
    except KeyboardInterrupt:
        # Ctrl-C, or the orchestrator's Stop: what the run held was let go of on the way here, so no traceback.
        print("\nStopped.", file=sys.stderr)
        return 130  # as a shell reports a SIGINT


if __name__ == "__main__":
    raise SystemExit(main())
