"""Shared task instructions and outcome handling for target-side agents."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from . import git, ow_hook, project, project_tool, resources, state, steering, terminal

OUTCOME_PATH = ".harness/outcome.json"

RULES = """You are working on one task in a git repository, driven by burst-harness.

Branch: {branch} -- already created from {remote}/{base}. Do not create or switch branches, and do not push: the harness commits, pushes, and opens pull requests.
To take in newer commits from {remote}/{base}, merge it. Do not rebase or amend commits already pushed: the harness pushes without force.

Task document: {doc} -- committed, and the authoritative record of this task. Read it first and trust it over re-deriving context from the codebase. Keep it current as you work, in its existing sections: Goal, Constraints, Done (outcomes, terse), Decisions (why), Open questions, Next step (one item). Keep it under {cap} bytes: summarise rather than append.

When you stop, write {outcome} -- a JSON object in exactly one of these shapes -- and then end your turn:
  {{"state": "finish", "title": "PR title", "body": "what changed and why", "next_step": "optional follow-up"}}  -- the work is reviewable; the harness opens a PR.
  {{"state": "pause", "summary": "what was accomplished", "next_step": "the single next step", "questions": "optional: what a human must decide"}}  -- mid-flight, or blocked on a decision.
  {{"state": "abandon", "reason": "why"}}  -- the task should not continue.
If unsure which applies, pause. You may commit as you go; anything left uncommitted is committed for you.
Your session ends when your turn does, and any background job with it: don't end a turn to wait on one. Run builds and tests in the foreground, or wait for a background one to finish before you end your turn.
To wait for a background command, use its process ID, saved as you start it (`COMMAND & echo $! > /tmp/build.pid`): `tail --pid=$(cat /tmp/build.pid) -f /dev/null` returns when it ends. Don't loop on `pgrep -f` or `ps | grep` with the command's name: the loop's own command line has that name in it too, so it finds itself and never ends."""

# The setup round (setup_round.py): the plan is what this round writes.
SETUP_RECORD = """Task document: none. This round sets the repo up as a project: your first prompt says what to write, and in what layout. Write no product code: the next rounds build it. Run the harness's plan check, `python3 {tool} check` from the repo, until it passes: finishing runs it too, and is refused until it does."""

# In a project (project.py) the record is the repo's PLAN.md and PROGRESS.md, in place of the task document.
PROJECT_RECORD = """Task document: none. This repo is a project with a plan, and these files are the record instead: the next session has only them and git.
- PLAN.md is the contract: the goal, the design, and a roadmap of milestones (`### M3 — Title`), each with Accept items (`- M3.1 ...`). Work through the current milestone's in order, each with its tests. Read the rest of the plan only where an item needs it.
- Keep the record with the harness's project tool, which writes each file in the format the harness reads: `python3 {tool} <command>`, run from the repo (`--help` lists them). Where a text argument is `-`, it is read from stdin.
  - `status`: the current milestone, its Accept items, blockers, and the last log entry. Start here.
  - `plan <a heading, or M3>`: one part of PLAN.md, when an item needs it.
  - `tick M3.1 "<evidence: the test or command, and its result>"`: an Accept item met. Finishing checks the ticks, and the PR lists each item as met or not.
  - `log --done "<outcomes, one a line>" --next "<the next step>"`: this session's log entry, added to as you go.
  - `blocker "<text>"`, `resolve "<a few of its words>"`, `measure "<what>" "<value>" [--target "<target>"]`.
  - `decide "<title>" --what ... --why ... [--alternatives ...]`: a choice or a deviation from the plan, numbered for you.
  - `backlog "<idea>"`: anything outside the plan goes here, never into code.
  - `amend <M3 | "after M3" | a heading> --text - --title ... --why ...`: when the work shows the plan is wrong. Keep items' ids, strike an item through (`- ~~M3.2 ...~~`) rather than deleting it, and give a new item the next number. It is recorded as a decision; a change to the roadmap makes the next round wait for a person.
- Don't edit PLAN.md, PROGRESS.md, DECISIONS.md or BACKLOG.md by hand where the tool does it.
- FEEDBACK.md, if present, is the person's steering: read it first, and never edit it.
- Don't restate the situation in your replies: say only what is new."""

NO_OUTCOME = """You stopped without writing {outcome}. Write it now (finish, pause, or abandon, in the shapes given in your instructions), then end your turn."""

BAD_OUTCOME = """{outcome} could not be applied: {error}
Fix the problem and write {outcome} again, then end your turn."""

class TaskOutcome:
    """Task record and outcome protocol for agents running in the target."""

    def _install_project_tool(self) -> None:
        """project_tool.py and the project.py it runs, beside each other in the target, with what only the harness
        knows: this burst's log heading (or, before there is a plan, when it started and its branch)."""
        self.target.run_shell(f"rm -rf {shlex.quote(self.project_dir)}", check=False, cwd="/")
        for module in (project, project_tool):
            self._upload(f"{self.project_dir}/{Path(module.__file__).name}", Path(module.__file__).read_text())
        settings = ({"heading": terminal.log_heading(self.ctx)} if getattr(self.ctx, "project", False)
                    else {"started": self.ctx.started, "branch": self.ctx.branch})
        self._upload(f"{self.project_dir}/project_tool.json", json.dumps(settings))
        self.has_project_tool = True

    def _count_project_records(self) -> None:
        """What the agent recorded through the project tool, into the burst's metrics (and a plan change it made)."""
        found = self.target.run_shell(f"cat {shlex.quote(self.project_dir + '/records.jsonl')} 2>/dev/null",
                                      check=False, cwd="/")
        for line in (found.stdout or "").splitlines():
            try:
                said = json.loads(line)
            except ValueError:
                continue
            kind = str(said.get("kind") or "")
            if kind:
                self.ctx.records[kind] = self.ctx.records.get(kind, 0) + 1
            if (change := said.get("plan_change")) and (change == "roadmap" or not self.ctx.plan_change):
                self.ctx.plan_change = change

    def _exclude_outcome(self) -> None:
        # The outcome file is the agent's message to the harness, never a commit.
        self.target.run_shell(
            f'exclude="$(git rev-parse --git-path info/exclude)" && mkdir -p "$(dirname "$exclude")" '
            f'&& (grep -qxF {shlex.quote("/" + OUTCOME_PATH)} "$exclude" 2>/dev/null '
            f'|| echo {shlex.quote("/" + OUTCOME_PATH)} >> "$exclude") && rm -f {shlex.quote(OUTCOME_PATH)}'
        )

    def state_dir(self) -> Path:
        """The driver's state for this run: where a delegate keeps what it offloads, for a local target."""
        return self.ctx.cfg.resolve_state_dir(self.ctx.state_key)

    def _upload(self, path: str, content: str) -> None:
        """Write a file in the target through stdin, so contents never touch argv."""
        parent = shlex.quote(str(Path(path).parent))
        self.target.run_shell(f"umask 077 && mkdir -p {parent} && cat > {shlex.quote(path)}", stdin=content, cwd="/")

    # --- invocation ------------------------------------------------------

    def shell_default(self) -> int:
        """The seconds a shell call gets when it gives no timeout of its own."""
        return self.ctx.cfg.shell_timeout

    def rules(self) -> str:
        cfg = self.ctx.cfg
        limits = "\n\n".join(line for line in (resources.note(self.target), resources.cache_note(self.target),
                                                 resources.toolchain_note(self.target),
                                                 resources.android_note(self.target),
                                                 resources.shots_note(self.target, see="Read")) if line)
        rules = RULES.format(
            branch=self.ctx.branch, remote=cfg.remote, base=cfg.base_branch,
            doc=state.doc_relpath(cfg, self.ctx.slug), cap=cfg.doc_max_bytes, outcome=OUTCOME_PATH,
        )
        task_doc = next(line for line in rules.splitlines() if line.startswith("Task document:"))
        if getattr(self.ctx, "setup_round", False):
            rules = rules.replace(task_doc, SETUP_RECORD.format(tool=self.project_tool))
        elif getattr(self.ctx, "project", False):
            rules = rules.replace(task_doc, PROJECT_RECORD.format(tool=self.project_tool))
        return (rules + (f"\n\n{limits}" if limits else "") + ow_hook.note(cfg, self.shell_default() if cfg.ow_hook != "off" else None)
                + terminal.check_note(cfg)
                + steering.docs_note(cfg, self.target))

    def _read_outcome(self) -> tuple[dict[str, Any] | None, str | None]:
        text = self.target.read_file(OUTCOME_PATH)
        if text is None:
            return None, None
        self.target.run_shell(f"rm -f {shlex.quote(OUTCOME_PATH)}")
        try:
            outcome = json.loads(text)
        except ValueError as err:
            return None, f"not valid JSON ({err})"
        if not isinstance(outcome, dict):
            return None, "not a JSON object"
        return outcome, None

    def apply(self, outcome: dict[str, Any]) -> str | None:
        """Apply an outcome through the terminal-state functions. Returns an error to fix, or None."""
        ctx = self.ctx
        current = git.current_branch(ctx.target)
        if current != ctx.branch:
            return f"you are on '{current}', not the task branch '{ctx.branch}'. Switch back to it first."

        def field(name: str, required: bool = True) -> str | None:
            value = outcome.get(name)
            if value is None and not required:
                return None
            if not isinstance(value, str) or not value.strip():
                raise KeyError(name)
            return value

        try:
            match outcome.get("state"):
                case "finish":
                    print(terminal.finish(ctx, title=field("title"), body=field("body"), next_step=field("next_step", False)))
                case "pause":
                    print(terminal.pause(ctx, summary=field("summary"), next_step=field("next_step"),
                                         questions=field("questions", False)))
                case "abandon":
                    print(terminal.abandon(ctx, reason=field("reason")))
                case other:
                    return f'"state" must be "finish", "pause", or "abandon" (got {other!r}).'
        except KeyError as missing:
            return f"{missing.args[0]!r} is required for state {outcome.get('state')!r} and must be a non-empty string."
        except ValueError as err:  # the task document is over its cap
            return str(err)
        return None

    # --- interactive -----------------------------------------------------
