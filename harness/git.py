"""git, executed in whichever environment the agent is working in; PRs, from the driver.

Credentials belong to the driver, never the target. The harness passes a token
only on its own clone/fetch/push invocations (``git -c http.extraHeader=...``,
which is not persisted to the repo's config), and opens pull requests from the
driver: with ``gh --repo`` on GitHub, through a Forgejo's API on one listed in
``forges`` (forge.py). Each forge's token goes to its own host alone. The
agent's shell in the target therefore has no credential to push with or to
exfiltrate.

With ``egress_inject = git`` the harness passes nothing at all: the target's
gateway adds the token to requests for the repo (see containers.py), so git in
the target -- the harness's and the agent's alike -- authenticates without the
token ever being there.
"""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import PurePosixPath

from typing import TYPE_CHECKING

from . import credentials, forge
from .exec_target import ExecError, ExecTarget

if TYPE_CHECKING:
    from .config import HarnessConfig

# Checked in order. GH_TOKEN/GITHUB_TOKEN are what gh itself reads, so a driver
# already set up for gh needs nothing extra.
TOKEN_ENV_VARS = credentials.GIT

Auth = tuple[str, ...]


class GitError(RuntimeError):
    """A git or gh command failed."""


# Every token the harness has sent, kept out of what it shows (error text reaches the model).
_sent: set[str] = set()


def token() -> str:
    """GitHub's token."""
    return credentials.first(TOKEN_ENV_VARS)


def auth_args(url: str, cfg: HarnessConfig | None = None) -> Auth:
    """`git -c` arguments that authenticate one invocation against an HTTPS remote: its forge's token
    (forge.py), as HTTP Basic credentials. Empty for SSH remotes, for a host that is no forge of `cfg`'s
    (without one, github.com alone), and when its token is not set; git then falls back to whatever the
    target already has."""
    basic = basic_credential(url, cfg)
    if not basic or not url.startswith("https://"):
        return ()
    return ("-c", f"http.extraHeader=Authorization: Basic {basic}")


def basic_credential(url: str = "https://github.com/", cfg: HarnessConfig | None = None) -> str:
    """The token for `url`'s forge as HTTP Basic credentials, or "" when there is none."""
    secret = forge.token_for(cfg, url)
    if secret:
        _sent.add(secret)
    return forge.basic_credential(secret)


def default_branch(url: str, cfg: HarnessConfig | None = None) -> str:
    """A remote repo's default branch, asked from the driver with its forge's token. Raises GitError if
    the repo cannot be read (missing, private without a token, or not reachable)."""
    try:
        # Only the token: no credential helper or password dialog to wait on.
        proc = subprocess.run(["git", "-c", "credential.helper=", *auth_args(url, cfg), "ls-remote", "--symref", url,
                               "HEAD"],
                              check=False, capture_output=True, text=True, timeout=30,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""})
    except (OSError, subprocess.TimeoutExpired) as err:
        raise GitError(f"could not ask {url} for its default branch: {err}") from err
    if proc.returncode != 0:
        raise GitError(_redact(f"cannot read {url}: {proc.stderr.strip() or 'git ls-remote failed'}"))
    if found := re.search(r"^ref: refs/heads/(\S+)\s+HEAD$", proc.stdout, re.MULTILINE):
        return found.group(1)
    raise GitError(f"{url} has no default branch (an empty repo?).")


def _redact(text: str) -> str:
    """Strip the tokens (raw or encoded) from anything that may reach the model: GitHub's, and any sent."""
    for secret in {*_sent, *([token()] if token() else [])}:
        text = text.replace(base64.b64encode(f"x-access-token:{secret}".encode()).decode(), "***")
        text = text.replace(secret, "***")
    return text


def run(
    target: ExecTarget, *args: str, check: bool = True, auth: Auth = (), cwd: str | None = None
) -> str:
    """Run a git command in the target's repo and return stdout.

    `auth` is prepended to the argv but never appears in an error message:
    GitError text is returned to the model by the terminal-state tools.
    """
    try:
        proc = target.run(["git", *auth, *args], check=False, cwd=cwd)
    except ExecError as err:  # the target itself was unreachable
        raise GitError(_redact(str(err))) from err
    if check and proc.returncode != 0:
        raise GitError(_redact(f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}"))
    return proc.stdout.strip()


def is_repo(target: ExecTarget) -> bool:
    return target.exists() and run(target, "rev-parse", "--git-dir", check=False) != ""


def current_branch(target: ExecTarget) -> str:
    return run(target, "rev-parse", "--abbrev-ref", "HEAD")


def is_dirty(target: ExecTarget) -> bool:
    """True if anything is uncommitted, including untracked files."""
    return bool(run(target, "status", "--porcelain"))


def dirty_summary(target: ExecTarget, limit: int = 20) -> str:
    lines = run(target, "status", "--porcelain").splitlines()
    shown = "\n".join(lines[:limit])
    if len(lines) > limit:
        shown += f"\n... and {len(lines) - limit} more"
    return shown


def unpushed(target: ExecTarget, remote: str) -> int:
    """How many commits HEAD has that no branch of `remote` has (as last fetched or pushed). 0 when it
    cannot tell: no commits yet, or not a repo."""
    count = run(target, "rev-list", "--count", "HEAD", "--not", f"--remotes={remote}", check=False)
    return int(count) if count.isdigit() else 0


def has_identity(target: ExecTarget) -> bool:
    """True if git can already resolve a committer identity."""
    return bool(run(target, "config", "--get", "user.email", check=False))


def remote_url(target: ExecTarget, remote: str) -> str:
    return run(target, "remote", "get-url", remote, check=False)


def clone(target: ExecTarget, url: str, *, auth: Auth | None = None) -> str:
    """Clone `url` to the target's repo path. The parent directory must be writable."""
    dest = PurePosixPath(target.repo)
    target.run_shell(f"mkdir -p {shlex.quote(str(dest.parent))}", cwd="/")
    run(target, "clone", "--quiet", url, dest.name, auth=auth_args(url) if auth is None else auth, cwd=str(dest.parent))
    return f"Cloned {redact_url(url)} into {dest}."


def remote_has_branch(target: ExecTarget, branch: str, *, remote: str, auth: Auth = ()) -> bool:
    return bool(run(target, "ls-remote", "--heads", remote, branch, auth=auth))


def start_branch(target: ExecTarget, branch: str, *, base: str, remote: str, auth: Auth = ()) -> str:
    """Fetch the remote base and create `branch` from it.

    This is the whole point of the harness: the branch is based on freshly
    fetched `remote/base`, never on whatever happened to be checked out.
    """
    run(target, "fetch", remote, base, auth=auth)
    if run(target, "branch", "--list", branch):
        run(target, "switch", branch)
        return f"Switched to existing branch {branch}."
    run(target, "switch", "-c", branch, f"{remote}/{base}")
    return f"Created {branch} from {remote}/{base} (freshly fetched)."


def sync_branch(target: ExecTarget, branch: str, *, remote: str, auth: Auth = ()) -> str:
    """Switch to `branch` and fast-forward it to the remote, if the remote has it.

    A fresh clone gets a tracking branch from `switch`; a reused checkout picks
    up anything pushed since (review fixes, a human's commits). A branch that has
    diverged is left alone rather than merged: that is a human's call.
    """
    fetched = target.run(["git", *auth, "fetch", remote, branch], check=False).returncode == 0
    if current_branch(target) != branch:
        run(target, "switch", branch)
    if not fetched:
        return f"On {branch} (could not fetch {remote}/{branch}; working from the local copy)."
    merged = target.run(["git", "merge", "--ff-only", f"{remote}/{branch}"], check=False)
    if merged.returncode != 0:
        return f"On {branch}; it has diverged from {remote}/{branch}, left as-is."
    return f"On {branch}, up to date with {remote}/{branch}."


# The subject of the harness's own merges of the base branch, which are nobody's work (last_work).
BASE_MERGE = "Merge the base branch"
MERGED_COMMITS = 20  # of the base's commits, how many are listed


@dataclass(frozen=True)
class BaseMerge:
    """How merging the base branch into the task's went. `status`: "current" (nothing to merge), "merged",
    "conflict" (undone: the branch is as it was), or "failed" (not fetched, or refused for another reason: `why`)."""

    status: str
    files: tuple[str, ...] = ()  # in conflict
    commits: str = ""  # the base's new commits, a line each: with a conflict, those to its files
    why: str = ""


def merging(target: ExecTarget) -> bool:
    """A merge is under way, not yet committed."""
    return bool(run(target, "rev-parse", "--quiet", "--verify", "MERGE_HEAD", check=False))


def unresolved(target: ExecTarget) -> tuple[str, ...]:
    """The files still in conflict."""
    return tuple(run(target, "-c", "core.quotePath=off", "diff", "--name-only", "--diff-filter=U",
                     check=False).splitlines())


def with_markers(target: ExecTarget, files: tuple[str, ...]) -> tuple[str, ...]:
    """Which of `files` hold conflict markers."""
    return tuple(run(target, "-c", "core.quotePath=off", "grep", "-lE", "^(<{7}|>{7}) ", "--",
                     *(f":(top,literal){name}" for name in files), check=False).splitlines())


def _fetch_base(target: ExecTarget, base: str, *, remote: str, auth: Auth) -> str:
    """Fetch the base branch. Why it could not be, or ""."""
    try:
        run(target, "fetch", remote, base, auth=auth)
    except GitError as err:
        return str(err)
    return ""


def _has(target: ExecTarget, commit: str) -> bool:
    return target.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], check=False).returncode == 0


def behind(target: ExecTarget, base: str, *, remote: str, auth: Auth = ()) -> bool:
    """Whether the remote's base branch, fetched now, has commits this branch doesn't. False when it can't be
    fetched, which is said."""
    if why := _fetch_base(target, base, remote=remote, auth=auth):
        print(f"! Could not look at {remote}/{base} for changes: {why}", flush=True)
        return False
    return not _has(target, f"{remote}/{base}")


def merge_in(target: ExecTarget, base: str, *, remote: str, auth: Auth = (), name: str = "",
             email: str = "") -> BaseMerge:
    """Merge the remote's base branch, fetched now, into the current one. The working tree must be clean. One that
    conflicts is undone, and its files are returned."""
    if why := _fetch_base(target, base, remote=remote, auth=auth):
        return BaseMerge("failed", why=why)
    ref = f"{remote}/{base}"
    if _has(target, ref):
        return BaseMerge("current")
    log = ("log", "--oneline", "--no-decorate", f"-{MERGED_COMMITS}", f"HEAD..{ref}")
    commits = run(target, *log, check=False)
    try:
        proc = target.run(["git", *_identity(name, email), "merge", "--no-verify", "-m", f"{BASE_MERGE} ({ref})", ref],
                          check=False)
    except ExecError as err:
        raise GitError(_redact(str(err))) from err
    if proc.returncode == 0:
        return BaseMerge("merged", commits=commits)
    files = unresolved(target)
    if merging(target):
        run(target, "merge", "--abort")
    if not files:
        return BaseMerge("failed", why=_redact((proc.stderr or proc.stdout).strip()))
    return BaseMerge("conflict", files=files,
                     commits=run(target, *log, "--", *(f":(top,literal){f}" for f in files), check=False))


def last_work(target: ExecTarget) -> str:
    """When the branch was last worked on: its last commit's time (ISO), the harness's merges of the base, and what
    they brought, aside. "" with no commits."""
    return run(target, "log", "-1", "--first-parent", "--invert-grep", f"--grep=^{BASE_MERGE} (", "--format=%cI",
               check=False)


def commit_all(target: ExecTarget, message: str, *, name: str = "", email: str = "") -> str:
    """Stage everything and commit.

    Identity is passed with -c rather than written into the repo config, so the
    harness never mutates a checkout it does not own.
    """
    if not is_dirty(target) and not merging(target):  # a merge that changed no file is still one to commit
        return "Nothing to commit; working tree already clean."
    run(target, "add", "-A")
    run(target, *_identity(name, email), "commit", "-m", message)
    return f"Committed: {run(target, 'log', '-1', '--pretty=%h %s')}"


def push(target: ExecTarget, branch: str, *, remote: str, auth: Auth = (), name: str = "", email: str = "") -> str:
    """Push `branch`, never with force. Refused because its pushed commits were rewritten here (a rebase, an amend),
    it is joined to them and pushed again: see _join_rewritten."""
    try:
        run(target, "push", "-u", remote, branch, auth=auth)
    except GitError:
        old = _join_rewritten(target, branch, remote=remote, auth=auth, identity=_identity(name, email))
        if not old:
            raise
        run(target, "push", "-u", remote, branch, auth=auth)
        return (f"Pushed {branch} to {remote}. Its commits there had been rewritten here (a rebase or an amend), so a "
                f"merge commit joins them ({old[:8]}): the files are as they were here.")
    return f"Pushed {branch} to {remote}."


def _identity(name: str, email: str) -> list[str]:
    return [*(("-c", f"user.name={name}") if name else ()), *(("-c", f"user.email={email}") if email else ())]


def _join_rewritten(target: ExecTarget, branch: str, *, remote: str, auth: Auth, identity: list[str]) -> str:
    """Merge the remote's `branch` into this one keeping this one's files (`merge -s ours`), so that a plain push
    is a fast-forward. Returns the remote's commit, or "" having changed nothing.

    Only when this branch was once at that very commit (its reflog), so everything there was here before it was
    rewritten. Commits someone else pushed since were never here, and are left for a person.
    """
    if current_branch(target) != branch or target.run(["git", *auth, "fetch", remote, branch], check=False).returncode:
        return ""
    old = run(target, "rev-parse", "FETCH_HEAD", check=False)
    if not old or target.run(["git", "merge-base", "--is-ancestor", old, "HEAD"], check=False).returncode != 1:
        return ""  # nothing rewritten: the push was refused for some other reason
    if old not in run(target, "reflog", "show", "--format=%H", f"refs/heads/{branch}", check=False).split():
        return ""
    message = f"Merge the commits of {branch} pushed before it was rewritten"
    merge = target.run(["git", *identity, "merge", "--no-verify", "-s", "ours", "-m", message, old], check=False)
    return old if merge.returncode == 0 else ""


# https://host/owner/repo(.git), ssh://git@host/owner/repo(.git), git@host:owner/repo(.git)
_REMOTE = re.compile(
    r"^(?:https?://(?:[^@/]+@)?|ssh://(?:[^@/]+@)?|[^@/]+@)"
    r"(?P<host>[^/:]+)(?::\d+)?[/:](?P<path>[^/]+/[^/]+?)(?:\.git)?/?$"
)


def repo_slug(url: str) -> str | None:
    """`host/owner/repo` for a remote URL, the form `gh --repo` accepts."""
    match = _REMOTE.match(url.strip())
    return f"{match['host']}/{match['path']}" if match else None


def redact_url(url: str) -> str:
    """Drop any userinfo (an embedded token) from a URL before printing it."""
    return re.sub(r"^(\w+://)[^@/]+@", r"\1", url)


PR_URL = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/pull/[0-9]+")


def _forge(cfg: HarnessConfig | None, url: str) -> forge.Forge:
    try:
        found = forge.for_url(cfg, url)
    except forge.ForgeError as err:
        raise GitError(str(err)) from err
    if found is None:
        raise GitError(f"{forge._host(url) or url!r} is not a forge the harness knows: github.com, or one "
                       "listed in forges (NAME=https://host).")
    return found


def pr_state(url: str, cfg: HarnessConfig | None = None) -> str:
    """A PR's state, asked of its forge from the driver with its token: "open", "merged" or "closed"."""
    host = _forge(cfg, url)
    if host.kind == "forgejo":
        try:
            return forge.forgejo_pr_state(host, url)
        except forge.ForgeError as err:
            raise GitError(_redact(str(err))) from err
    if not PR_URL.fullmatch(url):
        raise GitError(f"{url!r} is not a PR's URL.")
    env = dict(os.environ)
    if secret := token():
        env["GH_TOKEN"] = secret
    try:
        proc = subprocess.run(["gh", "pr", "view", url, "--json", "state", "--jq", ".state"],
                              capture_output=True, text=True, env=env, timeout=60, check=False)
    except FileNotFoundError as err:
        raise GitError("gh is not installed on the driver.") from err
    except subprocess.TimeoutExpired as err:
        raise GitError(f"gh pr view {url} took too long.") from err
    state = proc.stdout.strip().lower()
    if proc.returncode != 0 or state not in ("open", "merged", "closed"):
        raise GitError(_redact(f"gh pr view failed: {(proc.stderr or proc.stdout).strip()}"))
    return state


def pr_conflicts(url: str, cfg: HarnessConfig | None = None) -> bool | None:
    """Whether an open PR conflicts with its base branch, as its forge says; None when it doesn't know (yet: a
    forge works it out after each push). A Forgejo says only that a PR can't be merged, which it also does while
    it is still looking, so one answer alone isn't to be relied on."""
    host = _forge(cfg, url)
    if host.kind == "forgejo":
        try:
            return forge.forgejo_pr_conflicts(host, url)
        except forge.ForgeError as err:
            raise GitError(_redact(str(err))) from err
    if not PR_URL.fullmatch(url):
        raise GitError(f"{url!r} is not a PR's URL.")
    said = _gh(["pr", "view", url, "--json", "mergeable", "--jq", ".mergeable"], f"gh pr view {url}").strip().upper()
    return {"CONFLICTING": True, "MERGEABLE": False}.get(said)


def _gh(args: list[str], what: str, *, as_token: str = "") -> str:
    env = dict(os.environ)
    if secret := as_token or token():
        env["GH_TOKEN"] = secret
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, env=env, timeout=60, check=False)
    except FileNotFoundError as err:
        raise GitError("gh is not installed on the driver.") from err
    except subprocess.TimeoutExpired as err:
        raise GitError(f"{what} took too long.") from err
    if proc.returncode != 0:
        raise GitError(_redact(f"{what} failed: {(proc.stderr or proc.stdout).strip()}"))
    return proc.stdout


def find_pr(repo: str, head: str, cfg: HarnessConfig | None = None) -> str | None:
    """The open PR from branch `head` of `repo` (host/owner/repo, as repo_slug gives it), if there is one."""
    if (host := _forge(cfg, f"https://{repo}")).kind == "forgejo":
        try:
            return forge.forgejo_find_pr(host, f"https://{repo}", head)
        except forge.ForgeError as err:
            raise GitError(_redact(str(err))) from err
    found = _gh(["pr", "list", "--repo", repo, "--head", head, "--state", "open", "--json", "url",
                 "--jq", ".[0].url // \"\""], f"gh pr list --head {head}").strip()
    return found or None


def feedback(url: str, cfg: HarnessConfig | None = None, *, since: str = "") -> list[dict[str, str]]:
    """What people said on a PR, oldest first: its comments, its reviews, and the reviews' comments on lines, each
    {who, when, where, text}, after `since` (an ISO time; empty for all). Bots' are left out."""
    host = _forge(cfg, url)
    if host.kind == "forgejo":
        try:
            found = forge.forgejo_feedback(host, url)
        except forge.ForgeError as err:
            raise GitError(_redact(str(err))) from err
    else:
        match = PR_URL.fullmatch(url)
        if not match:
            raise GitError(f"{url!r} is not a PR's URL.")
        owner, repo, number = url.rstrip("/").split("/")[-4], url.rstrip("/").split("/")[-3], url.rstrip("/").split("/")[-1]
        base = f"repos/{owner}/{repo}"
        jq = ("[.[] | {who: (.user.login // \"\"), bot: (.user.type // \"\"), when: (.%s // \"\"), "
              "where: %s, text: (.body // \"\")}]")
        found = []
        for path, when, where in ((f"{base}/issues/{number}/comments", "created_at", '""'),
                                  (f"{base}/pulls/{number}/reviews", "submitted_at",
                                   '("review (" + ((.state // "") | ascii_downcase) + ")")'),
                                  (f"{base}/pulls/{number}/comments", "created_at",
                                   '((.path // "") + ":" + ((.line // .original_line // "") | tostring))')):
            said = _gh(["api", "--paginate", path, "--jq", jq % (when, where)], f"gh api {path}")
            for page in said.splitlines():  # --paginate with --jq: an array a page
                if page.strip():
                    found += json.loads(page)
    after = _utc(since) if since else None
    kept = [item for item in found if item.get("text", "").strip() and item.get("bot") != "Bot"
            and not item.get("who", "").endswith("[bot]") and (after is None or _utc(item.get("when", "")) > after)]
    return sorted(kept, key=lambda item: _utc(item.get("when", "")))


def _utc(when: str) -> datetime:
    """An ISO time as GitHub (`...Z`), Forgejo or git (`...+01:00`) writes it; the epoch when there is none."""
    try:
        found = datetime.fromisoformat(when.strip().replace("Z", "+00:00"))
    except ValueError:
        return datetime.fromtimestamp(0, UTC)
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def review_pr(url: str, verdict: str, body: str, cfg: HarnessConfig | None = None) -> str | None:
    """Post a review on a PR as its forge's reviewer (forge.py): `verdict` approve, request_changes or comment.
    The review's URL, or None when the forge has no reviewer token (then a review can only be a comment)."""
    host = _forge(cfg, url)
    if not (secret := host.reviewer_token()):
        return None
    _sent.add(secret)  # kept out of anything shown, as the git token is
    if host.kind == "forgejo":
        try:
            return forge.forgejo_review(host, url, verdict, body)
        except forge.ForgeError as err:
            raise GitError(_redact(str(err))) from err
    if not PR_URL.fullmatch(url):
        raise GitError(f"{url!r} is not a PR's URL.")
    owner, repo, _, number = url.rstrip("/").split("/")[-4:]
    event = {"approve": "APPROVE", "request_changes": "REQUEST_CHANGES", "comment": "COMMENT"}[verdict]
    return _gh(["api", f"repos/{owner}/{repo}/pulls/{number}/reviews", "-f", f"event={event}", "-f", f"body={body}",
                "--jq", ".html_url"], f"gh api pulls/{number}/reviews", as_token=secret).strip() or url


def comment_pr(url: str, body: str, cfg: HarnessConfig | None = None) -> str:
    """Comment on a PR from the driver, with its forge's token; the comment's URL."""
    host = _forge(cfg, url)
    if host.kind == "forgejo":
        try:
            return forge.forgejo_comment(host, url, body)
        except forge.ForgeError as err:
            raise GitError(_redact(str(err))) from err
    if not PR_URL.fullmatch(url):
        raise GitError(f"{url!r} is not a PR's URL.")
    owner, repo, _, number = url.rstrip("/").split("/")[-4:]
    return _gh(["api", f"repos/{owner}/{repo}/issues/{number}/comments", "-f", f"body={body}", "--jq", ".html_url"],
               f"commenting on {url}").strip() or url


def open_pr(*, repo: str, head: str, title: str, body: str, base: str, draft: bool,
            cfg: HarnessConfig | None = None) -> str:
    """Create a PR from the driver and return its URL. `repo` is `host/owner/repo` (repo_slug), or
    `owner/repo` on GitHub.

    Runs on the driver, not in the target: the target has no gh and no token.
    """
    if repo.count("/") >= 2 and (host := _forge(cfg, f"https://{repo}")).kind == "forgejo":
        try:
            return forge.forgejo_open_pr(host, f"https://{repo}", head=head, base=base, title=title, body=body,
                                         draft=draft)
        except forge.ForgeError as err:
            raise GitError(_redact(str(err))) from err
    args = ["gh", "pr", "create", "--repo", repo, "--head", head,
            "--title", title, "--body", body, "--base", base]
    if draft:
        args.append("--draft")
    env = dict(os.environ)
    if secret := token():
        env["GH_TOKEN"] = secret
    try:
        proc = subprocess.run(args, capture_output=True, text=True, env=env, timeout=120)
    except FileNotFoundError as err:
        raise GitError("gh is not installed on the driver.") from err
    if proc.returncode != 0:
        # A later burst of a task with a PR open: the push updated it, so it is the PR.
        if "already exists" in proc.stderr and (found := re.search(r"https://\S+/pull/[0-9]+", proc.stderr)):
            return found.group(0)
        raise GitError(_redact(f"gh pr create failed: {(proc.stderr or proc.stdout).strip()}"))
    return proc.stdout.strip()
