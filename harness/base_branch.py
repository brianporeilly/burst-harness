"""Keeping a task's branch mergeable: the base branch is merged into it as a burst starts, and again before its PR.

Other PRs are merged while a task works, or while its PR waits. Without this nobody noticed that the two conflict
until a person came to merge. So (`merge_base`, on by default):

- As a burst resumes a branch, the harness fetches the base and merges it in. What it brought (a plan changed on the
  base, say) is said in the first prompt. When it conflicts, the merge is undone, so the branch is as it was, and
  the prompt's first job is to do that merge.
- When the burst finishes, the same again, before check_command: the check then runs on the work as it would be
  merged. A conflict refuses the PR (BaseConflict), as a failed check does, up to max_fixup_attempts times.

The base is merged in, never rebased onto: what was pushed stays, and nothing needs a forced push. A base that
can't be fetched, or a merge that fails for another reason than a conflict, holds nothing up.
"""

from __future__ import annotations

from . import git
from .context import HarnessContext

HOW = """Run `git merge {base}` (it is fetched already), resolve each file so that what both sides meant is kept, `git add` them and commit the merge. Don't rebase, and don't drop the other side's change to make the conflict go away. Where {base} has this branch's own earlier work (a squash-merged PR), keep the newer version. If the two can't both hold, `git merge --abort` and pause for review, saying what has to be decided."""
CONFLICT = """{base} has changed, and merging it into this branch conflicts in:
{files}
Its commits to those files that this branch doesn't have:
{commits}
"""
AT_START = "Do this before anything else. " + CONFLICT + HOW
MERGED = """{base} had changed, so the harness merged it into this branch before you started. Its new commits:
{commits}
Where they change the plan, or what this task was doing, they are the newer word."""


class BaseConflict(ValueError):
    """The work conflicts with the base branch: finish_with_pr is refused, for the model to do the merge."""


def _bring_in(ctx: HarnessContext) -> git.BaseMerge:
    cfg = ctx.cfg
    found = git.merge_in(ctx.target, cfg.base_branch, remote=cfg.remote, auth=ctx.auth, name=cfg.git_user_name,
                         email=cfg.git_user_email)
    base = f"{cfg.remote}/{cfg.base_branch}"
    if found.status == "merged":
        ctx.base_merge = git.run(ctx.target, "rev-parse", "HEAD")
        print(f"Merged {base} into {ctx.branch}: it had changed.", flush=True)
    elif found.status == "conflict":
        ctx.conflict_files = found.files
        print(f"{base} conflicts with {ctx.branch} in: {', '.join(found.files)}", flush=True)
    elif found.status == "failed":
        print(f"! Could not merge {base} into {ctx.branch}, so it is left as it is: {found.why}", flush=True)
    return found


def _say(text: str, ctx: HarnessContext, found: git.BaseMerge) -> str:
    return text.format(base=f"{ctx.cfg.remote}/{ctx.cfg.base_branch}", files="\n".join(f"- {f}" for f in found.files),
                       commits=found.commits or "(none listed)")


def at_start(ctx: HarnessContext, *, always: bool = False) -> str:
    """Merge the base into the branch a burst resumes, and leave what to say of it in ctx.base_note. Returns how it
    went: git.BaseMerge's status, or "skipped" (turned off, unless `always`; or work a kept sandbox still has
    uncommitted, which finishing looks after)."""
    if not ctx.cfg.merge_base and not always:
        return "skipped"
    if git.is_dirty(ctx.target) or git.merging(ctx.target):
        print("There is uncommitted work here: the base branch is merged in when the burst finishes.", flush=True)
        return "skipped"
    found = _bring_in(ctx)
    if found.status == "merged":
        ctx.base_note = _say(MERGED, ctx, found)
    elif found.status == "conflict":
        ctx.base_note = _say(AT_START, ctx, found)
    return found.status


def _refuse(ctx: HarnessContext, why: str) -> BaseConflict:
    ctx.conflicts += 1
    then = ("Then finish again." if ctx.conflicts < ctx.cfg.max_fixup_attempts else
            f"That is {ctx.conflicts} times now: if it can't be resolved, don't finish again. Pause for review "
            "instead, saying what conflicts.")
    return BaseConflict(f"No PR yet: {why} {then}")


def unfinished(ctx: HarnessContext) -> None:
    """Raises BaseConflict for a merge left half done, before anything is committed: conflict markers and all."""
    if not git.merging(ctx.target):
        return
    if files := git.unresolved(ctx.target):
        raise _refuse(ctx, "the merge you started still has files in conflict:\n" + "\n".join(f"- {f}" for f in files)
                      + "\nResolve each, `git add` it and commit the merge.")


def before_pr(ctx: HarnessContext, message: str) -> None:
    """Merge the base in before the PR; `message` commits the work first, when there is anything to merge. Raises
    BaseConflict when it conflicts, or when files that did still hold conflict markers (said once)."""
    if ctx.conflict_files:
        marked = git.with_markers(ctx.target, ctx.conflict_files)
        ctx.conflict_files = ()  # said once: a file may hold such lines on purpose
        if marked:
            raise _refuse(ctx, "these files were in conflict and still have conflict markers (<<<<<<<, >>>>>>>):\n"
                          + "\n".join(f"- {f}" for f in marked) + "\nResolve them.")
    cfg = ctx.cfg
    if not cfg.merge_base or not git.behind(ctx.target, cfg.base_branch, remote=cfg.remote, auth=ctx.auth):
        return
    print(git.commit_all(ctx.target, message, name=cfg.git_user_name, email=cfg.git_user_email), flush=True)
    found = _bring_in(ctx)
    if found.status == "conflict":
        raise _refuse(ctx, _say(CONFLICT + "Your work so far is committed. " + HOW, ctx, found))
