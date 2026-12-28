"""API tokens: how a script, another machine or a bot reaches the orchestrator's Tasks API.

A token is `orch_ID_SECRET`, shown once when it is made. The orchestrator
keeps only its ID, name, who made it, and a SHA-256 of the whole token, in
tokens.json under its state directory (readable only by its user), so the file
gives nothing away. Sent as `Authorization: Bearer orch_...`, a token reaches
/api/tasks and nothing else: not sessions, jobs, or the tokens themselves,
which are made and revoked only by someone signed in, or on this machine.

A limited token (`limits` in its record) is for something that starts work by
itself, such as an agent. It may do what ROUTES lists and nothing else: create
tasks on the repos it names, and questions, with the settings in FIELDS; and
read, continue, leave notes for and cancel the tasks it created. No other task
exists for it, unless it has `repo_tasks`: then it may also read, continue (on
the model they have) and leave notes for anyone's tasks on its repos.
At most `max_tasks` of its tasks, those it continued among them, run at once (tasks.py's queue holds the rest).
What it may do is listed, rather than what it may not, so a route or a setting
added later is closed to it until someone adds it here.

A token needs neither the Host check nor the X-Orchestrator header. Those stop
a web page from using the browser's way in; a browser never sends a token of
its own accord, so a page cannot borrow one.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .tasks import TasksError, repo_url, same_repo

PREFIX = "orch_"
TOKEN = re.compile(r"orch_([0-9a-f]{8})_[A-Za-z0-9_-]{20,64}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,47}")
# last_used is written at most this often per token, so a busy client does not rewrite the file each request.
TOUCH_EVERY = 60
MAX_REPOS, MAX_TASKS = 50, 20
CREDENTIAL = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# What a limited token may ask for: a method, and a path whose group, if it has one, is a task it created.
ROUTES = (
    ("GET", re.compile(r"/version")),
    ("GET", re.compile(r"/api/tasks")),
    ("POST", re.compile(r"/api/tasks")),
    ("GET", re.compile(r"/api/tasks/([a-z0-9-]+)")),
    ("GET", re.compile(r"/api/tasks/([a-z0-9-]+)/refusals")),
    ("POST", re.compile(r"/api/tasks/([a-z0-9-]+)/continue")),
    ("POST", re.compile(r"/api/tasks/([a-z0-9-]+)/notes")),
    ("POST", re.compile(r"/api/tasks/([a-z0-9-]+)/cancel")),
)
# Of those, what it may ask for only on a task it created itself, whatever repo_tasks says.
OWN_ONLY = re.compile(r"/api/tasks/[a-z0-9-]+/cancel")
# What it may set on a task it creates. Not here: what widens the task's network (egress, allow) or picks its
# credentials, servers or host (git_credential, reviewer_credential, base_url, mcp, runner).
FIELDS = frozenset((
    "repo", "prompt", "slug", "base_branch", "engine", "provider", "model", "profile", "effort", "thinking",
    "max_tokens", "context_window", "delegate_to", "pool", "draft", "auto_continue", "auto_review", "fix_conflicts",
    "keep_conversation", "setup", "side", "notify"))


class TokenError(ValueError):
    """A token that cannot be made or revoked as asked."""


class TokenStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()

    def _load(self) -> list[dict[str, Any]]:
        try:
            records = json.loads(self.path.read_text())
        except FileNotFoundError:
            return []
        return records if isinstance(records, list) else []

    def _save(self, records: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(records, handle, indent=2)
        part.replace(self.path)

    def tokens(self) -> list[dict[str, Any]]:
        """Every token, without its hash."""
        with self.lock:
            return [_public(r) for r in self._load()]

    def create(self, name: str, *, user: str = "", limits: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
        """A new token: its record, and the token itself, which is not kept and cannot be shown again.
        `limits`, from limits_from, makes it a limited one."""
        name = name.strip()
        if not NAME.fullmatch(name):
            raise TokenError("Name the token (what uses it): letters, digits, spaces, . _ -, up to 48.")
        with self.lock:
            records = self._load()
            if any(r["name"] == name for r in records):
                raise TokenError(f"There is already a token named {name!r}: revoke it, or pick another name.")
            ident = secrets.token_hex(4)
            while any(r["id"] == ident for r in records):
                ident = secrets.token_hex(4)
            token = f"{PREFIX}{ident}_{secrets.token_urlsafe(32)}"
            record = {"id": ident, "name": name, "created": _now(), "created_by": user, "last_used": None,
                      "hash": _digest(token), **({"limits": limits} if limits else {})}
            self._save([*records, record])
        return _public(record), token

    def revoke(self, ident: str) -> dict[str, Any]:
        with self.lock:
            records = self._load()
            found = next((r for r in records if r["id"] == ident), None)
            if found is None:
                raise TokenError(f"No token {ident!r}.")
            self._save([r for r in records if r["id"] != ident])
        return _public(found)

    def check(self, token: str) -> dict[str, Any] | None:
        """The record of a valid token, or None."""
        match = TOKEN.fullmatch(token.strip())
        if not match:
            return None
        digest = _digest(token.strip())
        with self.lock:
            records = self._load()
            found = next((r for r in records if r["id"] == match.group(1)), None)
            if found is None or not hmac.compare_digest(found["hash"], digest):
                return None
            if time.time() - found.get("touched", 0) > TOUCH_EVERY:
                found.update(last_used=_now(), touched=time.time())
                self._save(records)
        return _public(found)


def limits_from(raw: dict[str, Any]) -> dict[str, Any] | None:
    """The limits a new token is asked for: None unless `limited`. Limits given without it are refused, so a
    token meant to be limited is never made with full access."""
    given = [key for key in ("repos", "max_tasks", "git_credential", "repo_tasks") if raw.get(key) not in (None, "", [])]
    for flag in ("limited", "repo_tasks"):
        if raw.get(flag) is not None and not isinstance(raw[flag], bool):
            raise TokenError(f"{flag} is true or false.")
    if not raw.get("limited"):
        if given:
            raise TokenError(f"{', '.join(given)}: for a limited token. Say \"limited\": true as well.")
        return None
    repos = raw.get("repos") or []
    if not isinstance(repos, list) or len(repos) > MAX_REPOS:
        raise TokenError(f"repos is a list of up to {MAX_REPOS} repos: owner/repo, or an https URL.")
    try:
        repos = list(dict.fromkeys(repo_url(str(repo)) for repo in repos))
    except TasksError as err:
        raise TokenError(str(err)) from err
    most = raw.get("max_tasks", 1)
    if isinstance(most, bool) or not isinstance(most, int) or not 1 <= most <= MAX_TASKS:
        raise TokenError(f"max_tasks is how many of its tasks run at once: 1 to {MAX_TASKS}.")
    credential = str(raw.get("git_credential") or "").strip()
    if credential and not CREDENTIAL.fullmatch(credential):
        raise TokenError(f"git_credential: {credential!r} is not a credential's name (such as PROJ_A_TOKEN).")
    if raw.get("repo_tasks") and not repos:
        raise TokenError("repo_tasks is for the tasks on the token's repos: name one.")
    return {"repos": repos, "max_tasks": most, "git_credential": credential,
            **({"repo_tasks": True} if raw.get("repo_tasks") else {})}


def reaches(method: str, path: str) -> tuple[bool, str]:
    """Whether a limited token may ask for this at all, and the task it is about ("" for none)."""
    for allowed, pattern in ROUTES:
        if method == allowed and (match := pattern.fullmatch(path)):
            return True, match.group(1) if pattern.groups else ""
    return False, ""


def limited_task(limits: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    """The task a limited token asks for, checked against its limits, with the token's git credential."""
    extra = sorted(set(raw) - FIELDS)
    if extra:
        raise TokenError(f"A limited token can't set {', '.join(extra)}.")
    if not str(raw.get("repo") or "").strip():
        return raw
    try:
        repo = repo_url(str(raw["repo"]))
    except TasksError as err:
        raise TokenError(str(err)) from err
    if same_repo(repo) not in {same_repo(allowed) for allowed in limits["repos"]}:
        raise TokenError(f"This token can't create tasks on {raw['repo']}. Its repos: "
                         f"{', '.join(limits['repos']) or 'none (questions only)'}.")
    return {**raw, **({"git_credential": limits["git_credential"]} if limits.get("git_credential") else {})}


def user_of(record: dict[str, Any]) -> str:
    """Who a request with this token is from, as a task's created_by shows it."""
    return f"{record['created_by']} via {record['name']}" if record.get("created_by") else f"token {record['name']}"


def _public(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k not in ("hash", "touched")}


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
