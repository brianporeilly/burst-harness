"""`harness session --agent claude-remote`, on a cluster: Claude Code you use from the Claude app.

The session's terminal runs `claude remote-control`, which serves the sandbox to claude.ai/code and the Claude
mobile app. Claude and its commands run in the sandbox; the app shows the conversations and starts new ones. It
needs a claude.ai login, made once by a person in the session's terminal and kept in the workspace. A token of
the driver's (CLAUDE_CODE_OAUTH_TOKEN, an API key) can't stand in for it, so none is given to the session.

What it can reach, beyond the default allowlist:

- **Repos**, each cloned at /workspace/NAME: `https://host/owner/repo.git`, or with `=CREDENTIAL` after it, the name
  of a credential of the driver's holding a token for it. The gateway adds the token on that repo's paths, so
  the sandbox never holds it. Without one, the repo is read as anyone would. Never the forge's own token
  instead: which repos and what rights a session has is for whoever makes that token to say.
- **The orchestrator's Tasks API**, when `task_credential` names a credential holding one of its API tokens (a
  limited one: orchestrator/tokens.py), added by the gateway the same way, at `orchestrator_url`.

Claude Code brings its conversations back when it is started again in the same directory within about four
hours. The orchestrator starts a session again when its pod was replaced (orchestrator/keeper.py).
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any
from urllib.parse import urlsplit

from . import credentials, forge, mcp
from .config import HarnessConfig
from .session import WORKSPACE, SessionError

AGENT = "claude-remote"
# Signing in, and what the app's connection needs besides api.anthropic.com (in the default allowlist).
HOSTS = ("claude.ai", "claude.com", "platform.claude.com", "code.claude.com")
# Written to the agent's home at each start, and run by its terminal (session.TERMINAL_COMMANDS).
SCRIPT = ".burst/remote"
NOTES = f"{WORKSPACE}/.burst-session.md"
REPO = re.compile(r"(?P<url>https://[A-Za-z0-9.-]+(?::[0-9]+)?/[A-Za-z0-9._-]+/(?P<name>[A-Za-z0-9._-]+?)(?:\.git)?)/?"
                  r"(?:=(?P<credential>[A-Z][A-Z0-9_]{0,63}))?")
CREDENTIAL = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


def repos(entries: tuple[str, ...] | list[str]) -> dict[str, tuple[str, str]]:
    """The repos as {directory name: (URL, the credential's name or "")}, checked. Raises SessionError."""
    found: dict[str, tuple[str, str]] = {}
    for entry in entries:
        match = REPO.fullmatch(entry.strip())
        if not match or match["name"] in (".", "..", ".git"):
            raise SessionError(f"{entry!r} is not a repo: https://host/owner/repo.git, or with =CREDENTIAL after it.")
        name = match["name"]
        if name in found or name.startswith("."):
            raise SessionError(f"Two repos would be cloned at {WORKSPACE}/{name}." if name in found
                               else f"A repo named {name} would be hidden in the workspace.")
        found[name] = (match["url"].removesuffix(".git") + ".git", match["credential"] or "")
    return found


def _value(name: str, what: str) -> str:
    if not CREDENTIAL.fullmatch(name) or not credentials.is_secret(name) \
            or name in (*credentials.MODEL, *credentials.GATEWAY, *credentials.SLACK):
        raise SessionError(f"{what}: {name!r} is not the name of a credential for it.")
    if not (value := credentials.get(name)):
        raise SessionError(f"{what}: the credential {name} has no value here. Set it in Settings, Credentials, first.")
    return value


def _orchestrator(cfg: HarnessConfig) -> str:
    parts = urlsplit(cfg.orchestrator_url)
    if parts.scheme != "https" or not parts.hostname or parts.path.strip("/") or parts.query:
        raise SessionError("A session that creates tasks needs orchestrator_url: the https:// address the "
                           f"orchestrator is reached at (got {cfg.orchestrator_url!r}).")
    return parts.netloc


def access(cfg: HarnessConfig, entries: tuple[str, ...] | list[str],
           task_credential: str) -> tuple[tuple[str, ...], tuple[dict[str, object], ...]]:
    """The hosts the session reaches, and the gateway's rules adding its credentials. Raises SessionError."""
    allow, rules = list(HOSTS), []
    for url, name in repos(entries).values():
        host, _, path = url.removeprefix("https://").partition("/")
        allow.append(host)
        if name:
            basic = forge.basic_credential(_value(name, url))
            # As for a task's repo (containers.inject_rules): its paths alone, with and without .git.
            rules += [_rule(host, f"/{path.removesuffix('.git')}{suffix}/*", f"Basic {basic}") for suffix in (".git", "")]
    if task_credential:
        token = _value(task_credential, "The orchestrator's token")
        host = _orchestrator(cfg)
        allow.append(host)
        rules += [_rule(host, path, f"Bearer {token}") for path in ("/api/tasks", "/api/tasks/*", "/version")]
    return tuple(dict.fromkeys(allow)), tuple(rules)


def _rule(netloc: str, path: str, authorization: str) -> dict[str, object]:
    host, _, port = netloc.partition(":")
    return {"host": host, **({"port": int(port)} if port else {}), "path": path,
            "headers": {"Authorization": authorization}}


def claude_json(cfg: HarnessConfig) -> dict[str, str]:
    """burst-sandbox-init's CLAUDE_JSON layer: the MCP servers, and the two questions Claude Code would wait on
    (whether to trust the workspace, and to allow Remote Control), which making this kind of session answered."""
    return {"CLAUDE_JSON": json.dumps({
        **(mcp.claude(cfg) if mcp.servers(cfg) else {}),
        "remoteDialogSeen": True, "projects": {WORKSPACE: {"hasTrustDialogAccepted": True}}})}


def script(name: str) -> str:
    """What the terminal runs: a login when there is none, then Remote Control, started again when it stops."""
    return f"""#!/bin/bash
# Written by the harness at each start (harness/remote_session.py). Ctrl+C stops it and leaves a shell.
# Remote Control needs the claude.ai login alone, and is off while the first of these is set.
unset CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
trap 'echo; exit' INT
cd {WORKSPACE} || exit 1
while :; do
  if claude auth status >/dev/null 2>&1; then
    # It brings back the conversations it was serving, if it stopped less than about four hours ago.
    claude remote-control --name {shlex.quote(name)} --permission-mode auto
    echo "Remote Control stopped ($?). Starting again in 15 seconds; Ctrl+C for a shell."
    echo "If it asks for a login: Ctrl+C, then claude auth login, then bash ~/{SCRIPT}"
  else
    echo "Log in to claude.ai to use this session from the Claude app."
    claude auth login || echo "Not logged in. Asking again in 15 seconds; Ctrl+C for a shell."
  fi
  sleep 15
done
"""


def notes(cfg: HarnessConfig, name: str, entries: tuple[str, ...] | list[str], task_credential: str) -> str:
    """What the agent is told about where it is, imported by the workspace's CLAUDE.md."""
    found = repos(entries)
    lines = [
        f"# This session: {name}", "",
        "Written by the harness each time the session starts; changes here are lost.", "",
        "You run in a sandbox on a cluster, and the user talks to you from the Claude app. Only this directory "
        f"({WORKSPACE}) outlives a restart. The network goes through a gateway that refuses hosts not allowed for this "
        "session: when it refuses one you need, tell the user which.", "",
        "## Repos", ""]
    lines += [f"- `{WORKSPACE}/{where}`: {url}" + ("" if credential else " (no credential: read only, if it is public)")
              for where, (url, credential) in found.items()] or ["None were given."]
    lines += [
        "",
        "- The gateway adds the credentials for git over HTTPS. Never look for or ask for a token. A push that is "
        "refused is not allowed: say so.",
        "- Work on a branch, and never push to the default branch or merge a PR: the user merges.",
        "- On Forgejo, `git push origin HEAD:refs/for/BASE -o topic=NAME -o title=\"...\" -o description=\"...\"` opens a "
        "PR, and the same command with the same topic updates it. Elsewhere, push the branch and give the user the link."]
    if task_credential:
        base = f"https://{_orchestrator(cfg)}/api/tasks"
        lines += [
            "", "## Tasks", "",
            "Real coding work goes to the burst orchestrator, which runs each task in a sandbox of its own and opens a "
            "PR. Do small changes, such as plans and docs, here. The gateway adds the token.", "",
            f"- Create: `curl -sS -H 'Content-Type: application/json' {base} -d '{{\"repo\": \"https://...\", "
            "\"prompt\": \"...\", \"slug\": \"short-name\"}'`. With no `repo` it is a question, answered without a checkout.",
            "- For a fix or a small change in a repo whose PLAN.md another task is working through, add `\"side\": true`: "
            "its PR then leaves the plan's files alone, so the two don't conflict there.",
            f"- Look: `curl -sS {base}` lists the tasks you may see (those you made, and, if your token allows it, others "
            f"on its repos), and `{base}/SLUG` is one of them with its output.",
            f"- Continue: `POST {base}/SLUG/continue` with `{{\"message\": \"...\"}}`. The message replaces what that "
            f"burst would have done. Stop one you made: `POST {base}/SLUG/cancel`.",
            f"- Leave a note: `POST {base}/SLUG/notes` with `{{\"text\": \"...\"}}`. It starts nothing, works while the "
            "task runs, and its next burst gets it beside its own work. For steering a chain of work the user is "
            "watching, prefer it to continuing.",
            "- Create, continue or leave a note for a task when the user asked for that. The task sees only its prompt and its repo, "
            "so put in the prompt what it needs to know."]
    return "\n".join(lines) + "\n"


def files(cfg: HarnessConfig, name: str, entries: tuple[str, ...] | list[str],
          task_credential: str) -> tuple[str, dict[str, str]]:
    """A shell script that writes the session's files, run in the sandbox with HOME set, and the environment it
    takes their text from."""
    folder, note = SCRIPT.rsplit("/", 1)[0], NOTES.rsplit("/", 1)[1]
    write = (f'mkdir -p "$HOME/{folder}" && printf %s "$BURST_SCRIPT" > "$HOME/{SCRIPT}" && '
             f'printf %s "$BURST_NOTES" > {NOTES} && '
             f"{{ [ -e {WORKSPACE}/CLAUDE.md ] || echo @{note} > {WORKSPACE}/CLAUDE.md; }}")
    return write, {"BURST_SCRIPT": script(name), "BURST_NOTES": notes(cfg, name, entries, task_credential)}


def describe(record: dict[str, Any]) -> list[str]:
    """The record's lines about this kind of session."""
    return [f"  app:       claude.ai/code or the Claude app, as \"{record['name']}\", once logged in at the UI above",
            *(f"  repo:      {url}" + (f" (with {name})" if name else "")
              for url, name in repos(record.get("repos") or []).values()),
            *([f"  tasks:     with {record['task_credential']}"] if record.get("task_credential") else [])]
