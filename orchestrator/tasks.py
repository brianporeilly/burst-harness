"""Tasks, for the orchestrator: a repo and a prompt, worked on until there is a PR.

A task is `harness run SLUG --task PROMPT` against a repo URL, as a subprocess
or on a cluster a Kubernetes Job (launch.py), exactly what the command line would do, with the orchestrator's environment
(its credentials, its target: podman or docker here, agent-sandbox on a
cluster). Each run of it is a burst. A burst ends in a PR, a pause (the work pushed, with
questions in the task document), an abandon, or no terminal state at all.
Continuing a task is another burst, `harness run SLUG --message REPLY`, which
picks up from the pushed branch in a fresh sandbox, so nothing waits in memory.

The orchestrator keeps a record per task (tasks/SLUG/task.json under its own
state directory, settings.orchestrator_dir) and the bursts' output in
tasks/SLUG/ under the harness's, which a burst run as a Job shares. At most `limit` tasks run at once;
the rest wait in the order they came, in their records, so a restart keeps the
queue. A burst that was running when the orchestrator stopped is followed
again if it is a Job that is still there, and otherwise queued again on the
next start, up to RESTARTS times, which picks the task up from its
branch: what was pushed is kept, anything not yet pushed is redone.

A task with no repo is a question (harness/ask.py): each burst is
`harness ask SLUG --task PROMPT`, one run in a fresh sandbox that ends in an
answer, kept with the burst. Continuing it with a message is a follow-up,
answered with the earlier questions and answers in view; continuing one that
gave no answer asks it again.

A burst that ends with work it has not pushed (it failed, or was stopped)
keeps its sandbox, and says so. The next burst is attached to that sandbox, so
it carries on with the work there; once a burst pushes (a PR, a pause) or
gives up, or the task is removed, the orchestrator releases it.

Whatever wants to hear about a task's bursts (the Slack bot, slack.py) is
told with `watch`: each burst's start and end, with the task's record. A task
started from Slack keeps where to answer in its record (`slack`). One started elsewhere (the page, the API)
with `notify` is told to the listed Slack users when a burst of it ends (but for a cancel): the bot keeps the
direct messages it said that in (`dm`), and its later bursts are told in their threads, where a reply
continues it, as in a task started from Slack.

A task's PR is looked at on GitHub while the task is idle (when its page is read, at most every
PR_FRESH seconds, and every PR_CHECK seconds in the background): once it is merged, the task is
`merged`, and continuing it starts its next round rather than another burst on the merged branch. A
round is a fresh branch from the base (the first round's branch, with -2, -3... after it) and a PR of
its own; its first burst carries on from the task document, which came to the base with the merge
(harness `run --branch`). The task keeps its earlier rounds' branches and PRs (`rounds`).

A note (`notes`) is something said to a task without starting anything: left at any time, also while a burst runs,
and given to its next burst beside that burst's own work (harness `run --note`), whoever or whatever starts it. A
review and a burst for a conflict alone (below) leave the notes for the one after. A burst that failed or was cut
short gives its notes back, so the next one has them too.

A task can opt in to carrying on by itself (`auto_continue`): when a look finds the PR of a round that
ended in a PR merged, the next round is started then, as if Continue had been pressed with no message.
A round that ends any other way (paused, waiting on a question, abandoned, failed) stops there, so the
task runs until the work runs out or it needs someone.

An idle task's open PR is looked at for a conflict with its base too, which another PR's merge can cause. The
forge has to say so twice, a look apart (`conflict`): it works it out after each push, and a Forgejo answers the
same while it is still looking. The task then says so (`attention`), or, having opted in (`fix_conflicts`), starts
a burst for that alone (harness `run --fix-conflict`): the base is merged in, and the model runs only when
something has to be resolved. CONFLICT_FIXES of those a round, counted again when a person continues the task.

A task can opt in to a review loop (`auto_review`: a reviewer, Claude Code or Codex with a model, or a profile, and how
many times its findings may be fixed, `max_cycles`). When a burst ends in a PR, a review of it is queued (as the
Review button does: harness review, posted as the forge's reviewer). When the reviewer asks for changes, the
task carries on by itself, the review in its next burst's prompt, and that burst's PR is reviewed again. When it
approves, a person merges (the gate at each milestone: nothing is merged for them). The loop stops, for a person
to look, when the reviewer still asks for changes after `max_cycles` fixes, raises a blocking point again that
was raised before (the author and the reviewer disagree), gives no verdict, or fails. Where it stands is the
task's `review_status`. A person continuing the task starts the count again; a new round starts it afresh.

A task can run on a runner (runners.py, harness/runner.py), a host of your own, which it keeps for every burst:
the one it picked, or Settings' default runner when it picked none. On a podman or docker runner it is a
container there, with its gateway as here; on a plain host it has no gateway, so its network is open, and a
question (which reads through a gateway) or a task asking for a recorded or wider network cannot go there.

A burst that will call a llama.cpp server of ours takes it first (servers.py). While another run has it, or
it is busy, the task stays queued with the reason in its record (`server_wait`), and is tried again when a
server is given back, and every RETRY seconds (`start`), since what keeps a server busy may not be ours.
A queued task says what it waits for (`wait`, worked out when it is read): that, or a task slot, with
`limit` running.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Callable
from typing import Any

from harness import agents, ask, credentials, egress, forge, git, job, models, runner
from harness.config import HarnessConfig
from harness.gateway_control import Gateway, GatewayError

from . import reads
from .backend import EFFORTS, SpecError, check_model, model_choice, model_settings, task_providers
from .jobs import OUTPUT, _iso, _tail, json_file
from .launch import REPO, Launched, LaunchError, Subprocess, granted
from .mcp_servers import McpServersError, McpServerStore
from .profiles import ProfilesError, ProfileStore, check, names_given
from .runners import RunnerStore, RunnersError
from .task_settings import MODEL_CHARS, TaskSettings
from .servers import CODEX_LOGIN, ModelServers, models_for

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
SHA = re.compile(r"[0-9a-fA-F]{7,40}")  # a commit's id, as a replay names its base and head
# A replay's own brief and limits (TaskRunner.replay): its instructions, paths left out, and how long it may take.
INSTRUCTIONS_CHARS, EXCLUDED, REPLAY_MINUTES, REPLAY_CALLS = 20000, 50, 240, 500
# owner/repo on GitHub, or a repo's https URL.
SHORT_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
URL_REPO = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/[A-Za-z0-9._/-]+")
BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,100}")
ENGINES = ("strands", "claude-code", "codex")
RESULT = "HARNESS_RESULT "
SANDBOX_LINE = "HARNESS_SANDBOX "  # which sandbox the gateway knows a burst by (harness/agent_sandbox.py)
EGRESS_MODES = ("allowlist", "log")
ALLOW_SCOPES = ("now", "task", "everywhere")
JOB_RESULT = "HARNESS_JOB "  # what a question's burst ends with
# A sandbox a burst kept, as the harness gives the flags that reattach to it. The output carries what
# the model printed too, so only these shapes are taken from it.
SANDBOX = re.compile(r"(?:--runner [a-z][a-z0-9_-]{0,31} )?--target (?:podman|docker) --docker-container burst-[a-z0-9-]{1,60}"
                     r"|--target agent-sandbox --claim [a-z0-9][a-z0-9-]{0,62}"
                     r"|--runner [a-z][a-z0-9_-]{0,31} --runner-workdir /[A-Za-z0-9_@%+=:./-]{1,300}")
# The directory a plain-host runner made for a run: its last part, which harness/runner.acquire names.
RUN_DIR = re.compile(r"[a-z0-9-]{1,40}-[0-9a-f]{6}")
# The burst ended where a kept sandbox is no longer needed: the work is pushed, or given up.
FINISHED = ("pr", "pushed_no_pr", "paused", "abandoned")
TASK_FILE = "task.json"
# How many times a burst cut short by the orchestrator stopping is started again.
RESTARTS = 2
# Who asks for a review the loop starts (auto_review).
AUTO_REVIEW = "auto-review"
AUTO_REVIEW_CYCLES = 3
# How many bursts a round may start by itself to fix its PR's conflicts (fix_conflicts).
CONFLICT_FIXES = 3
# A reviewer marks a blocking point it raised before, and still sees, so (review.PR_SYSTEM).
STILL_BLOCKING = re.compile(r"\bstill blocking\b", re.IGNORECASE)
# States in which nothing is running or waiting to run.
IDLE = ("pr", "pushed_no_pr", "push_failed", "paused", "abandoned", "waiting", "max_tokens", "failed", "interrupted", "cancelled",
        "answered", "merged")
# How old a look at an idle task's PR may be when its page is read, and between looks in the background (s).
PR_FRESH = 60
PR_CHECK = 300
# A task's waiting notes: how many, and how long each may be.
NOTES, NOTE_CHARS = 20, 4000


class TasksError(ValueError):
    """A task that does not exist, or a request that cannot be done now."""


def repo_url(text: str) -> str:
    text = text.strip().removesuffix("/")
    if SHORT_REPO.fullmatch(text):
        return f"https://github.com/{text.removesuffix('.git')}.git"
    if URL_REPO.fullmatch(text) and ".." not in text:
        return text
    raise TasksError(f"{text!r} is not a repo: give owner/repo (GitHub) or its https URL (GitHub, or a forge).")


def same_repo(url: str) -> str:
    """A repo's URL as two spellings of it are compared: forges ignore case, and .git is optional."""
    return url.lower().removesuffix(".git")


def slug_for(prompt: str) -> str:
    """A slug from the prompt's first words, made unique with a few random characters."""
    words = re.findall(r"[a-z0-9]+", prompt.lower())[:5]
    stem = "-".join(words)[:36].strip("-") or "task"
    return f"{stem}-{secrets.token_hex(2)}"


class TaskRunner:
    RETRY = 30

    def __init__(self, base: HarnessConfig, *, limit: int = 1, claim_ttl: int = 4 * 3600,
                 launcher: Any = None, records: Path | None = None, profiles: ProfileStore | None = None,
                 servers: ModelServers | None = None, mcp_servers: McpServerStore | None = None,
                 settings: TaskSettings | None = None, runners: RunnerStore | None = None) -> None:
        self.base, self.limit, self.claim_ttl = base, max(1, limit), claim_ttl
        self.profiles = profiles  # set in Settings (profiles.py); None: the configuration's alone
        self.mcp_servers = mcp_servers  # saved in Settings (mcp_servers.py); None: the configuration's alone
        self.settings = settings  # set in Settings (task_settings.py); None: the configuration's alone
        self.runners = runners  # saved in Settings (runners.py); None: the configuration's alone
        self.launcher = launcher or Subprocess()  # launch.Subprocess or launch.Jobs
        # The records, the orchestrator's alone; the bursts' output, where the bursts write it.
        self.outputs = base.resolve_state_dir("tasks")
        self.root = records or self.outputs
        self.lock = threading.Lock()
        # slug -> burst, for bursts this orchestrator started (or followed again) and that have not ended.
        self.running: dict[str, Launched] = {}
        # Marks the records of bursts this orchestrator started, so one left "running" by another is known.
        self.boot = secrets.token_hex(6)
        self.watchers: list[Callable[[str, dict[str, Any]], None]] = []
        self.servers = servers or ModelServers()

    def watch(self, watcher: Callable[[str, dict[str, Any]], None]) -> None:
        """Call watcher("started" or "ended", record) for each burst. It must not block: it may be called
        with the lock held."""
        self.watchers.append(watcher)

    def _tell(self, event: str, record: dict[str, Any]) -> None:
        for watcher in self.watchers:
            try:
                watcher(event, dict(record))
            except Exception as err:  # a watcher's trouble is not the task's
                print(f"tasks: telling {watcher} about {record.get('slug')}: {err}")

    # --- records ---

    def _dir(self, slug: str) -> Path:
        if not SLUG.fullmatch(slug):
            raise TasksError(f"No task named {slug!r}.")
        return self.root / slug

    def _output(self, slug: str) -> Path:
        directory = self.outputs / self._dir(slug).name
        directory.mkdir(parents=True, exist_ok=True)
        return directory / OUTPUT

    def _read(self, slug: str) -> dict[str, Any]:
        try:
            return json_file(self._dir(slug) / TASK_FILE)
        except (OSError, ValueError) as err:
            raise TasksError(f"No task named {slug!r}.") from err

    def _write(self, record: dict[str, Any]) -> None:
        directory = self._dir(record["slug"])
        directory.mkdir(parents=True, exist_ok=True)
        temporary = directory / (TASK_FILE + ".new")
        temporary.write_text(json.dumps(record, indent=1))
        temporary.replace(directory / TASK_FILE)

    def _records(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        found = []
        for directory in self.root.iterdir():
            try:
                found.append(json_file(directory / TASK_FILE))
            except (OSError, ValueError):
                continue
        return sorted(found, key=lambda r: r.get("created", ""), reverse=True)

    # --- what the API does ---

    def tasks(self, *, token: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Every task, or those a limited token (its record) sees."""
        return [_summary(r) | {"wait": self._waiting_for(r)} for r in self._records()
                if token is None or _access(r, token)]

    def access(self, slug: str, token: dict[str, Any]) -> str:
        """What this task is to a limited token (its record): "own", which it made; "repo", another's on one of its
        repos, for a token with `repo_tasks`; or "", none it may know of."""
        try:
            return _access(self._read(slug), token)
        except TasksError:
            return ""

    def _waiting_for(self, record: dict[str, Any]) -> str:
        """What a queued task is waiting for, or "": a model server (server_wait), or a slot while `limit` tasks
        run, then the tasks queued before it."""
        if record.get("state") != "queued":
            return ""
        if record.get("server_wait"):
            why = record["server_wait"]
            return why if why.startswith(CODEX_LOGIN) else f"its model server: {why}"
        running = sorted(self.running)
        if mine := self._token_full(record):
            return (f"its token: {_counted(record)['name']} runs {_counted(record)['max_tasks']} at a time, and "
                    f"{', '.join(mine)} {'is' if len(mine) == 1 else 'are'} running")
        if len(running) >= self.limit:
            return (f"a task slot: {self.limit} at a time (ORCHESTRATOR_TASK_LIMIT), and "
                    f"{', '.join(running)} {'is' if len(running) == 1 else 'are'} running")
        return ""

    def _token_full(self, record: dict[str, Any]) -> list[str]:
        """The running tasks of the limited token this one counts for, when they are as many as it may run."""
        token = _counted(record)
        if not token:
            return []
        mine = []
        for slug in sorted(self.running):
            with contextlib.suppress(TasksError):
                if _counted(self._read(slug)).get("id") == token["id"]:
                    mine.append(slug)
        return mine if len(mine) >= token["max_tasks"] else []

    def in_thread(self, channel: str, thread: str) -> str | None:
        """The task started from this Slack thread, or told in it, if any."""
        where = {"channel": channel, "thread": thread}
        for record in self._records():
            if record.get("slack") == where or where in (record.get("dm") or []):
                return str(record["slug"])
        return None

    def task(self, slug: str) -> dict[str, Any]:
        self.check_pr(slug, PR_FRESH)
        record = self._read(slug)

        def output() -> str | None:
            path = self._output(slug)
            return _tail(path) if path.is_file() else None

        return {**record, "wait": self._waiting_for(record), "attention": attention(record),
                **reads.shown(("task", str(self.outputs), slug), output)}

    def create(self, raw: dict[str, Any], *, user: str = "", slack: dict[str, str] | None = None,
               token: dict[str, Any] | None = None) -> dict[str, Any]:
        """Queue a new task. `token`: the limited API token it is made with (tokens.py), which has checked `raw`."""
        prompt = str(raw.get("prompt") or "").strip()
        if not prompt:
            raise TasksError("Say what to do: a prompt.")
        # No repo: a question, answered rather than turned into a PR.
        url = repo_url(str(raw["repo"])) if str(raw.get("repo") or "").strip() else None
        slug = str(raw.get("slug") or "").strip() or slug_for(prompt)
        if not SLUG.fullmatch(slug):
            raise TasksError(f"{slug!r} is not a slug: lowercase letters, digits and dashes, up to 48.")
        if url is None and self._asked(slug).exists():
            raise TasksError(f"A question named {slug} was asked before (from the command line?): pick another name.")
        engine = str(raw.get("engine") or self.base.engine)
        if engine not in ENGINES:
            raise TasksError(f"The engine is one of {', '.join(ENGINES)}.")
        git_credential = _credential(raw, "git_credential", url)
        reviewer_credential = _credential(raw, "reviewer_credential", url)
        base_branch = str(raw.get("base_branch") or "").strip()
        if base_branch and not BRANCH.fullmatch(base_branch):
            raise TasksError(f"{base_branch!r} is not a branch name.")
        if url is None:
            base_branch = ""
        elif not base_branch:
            # The repo's own default, not a guess: and a repo that cannot be read is refused now, not in a burst.
            try:
                with self._forge_overlay(url, git_credential):
                    base_branch = git.default_branch(url, self.base)
            except git.GitError as err:
                raise TasksError(f"{err} (the orchestrator reads it with the token of the repo's forge, if it "
                                 "has one)") from err
        provider, base_url, model = (str(raw.get(key) or "").strip() for key in ("provider", "base_url", "model"))
        # Or a profile (Settings') to lead it, in place of a model of its own: the Strands engine on the profile's
        # model and settings, and whoever the profile delegates to.
        profile = str(raw.get("profile") or "").strip()
        if profile:
            engine, uses = self._lead_profile(raw, profile)
            context_window, settings = 0, {}
        else:
            provider, context_window, settings, uses = self._own_model(raw, engine, provider, base_url, model)
        if raw.get("side") and raw.get("setup"):
            raise TasksError("A side task is for a project that has its plan, and the setup round writes one: choose "
                             "one or the other.")
        delegate_to = self._delegates(raw)
        mcp_chosen = self._mcp(raw, engine)
        egress_mode = str(raw.get("egress") or "").strip()
        if egress_mode not in ("", *EGRESS_MODES):
            raise TasksError("egress is allowlist, or log: everything let through, and recorded.")
        allow = _hosts(raw.get("allow"))
        on = self._choose_runner(raw.get("runner"), question=url is None, network=bool(egress_mode or allow))
        pool = self._pool(raw.get("pool"), runner=on)
        record = {
            "slug": slug, "repo": url, "prompt": prompt, "engine": engine, "model": model,
            "provider": provider, "base_url": base_url, "context_window": context_window, "settings": settings,
            "profile": profile or None, "uses": uses,
            "delegate_to": delegate_to, "mcp": mcp_chosen,
            # Its network: the orchestrator's unless it chose log, and hosts added to the allowlist for it alone.
            "egress": egress_mode or None, "allow": allow, "runner": on or None,
            # The warm pool its sandboxes are claimed from, in place of the orchestrator's: one of task_pools.
            "pool": pool or None,
            "base_branch": base_branch, "draft": bool(raw.get("draft")) and url is not None,
            # The credentials holding its forge's tokens, in place of the forge's own: a token that reaches this
            # repo alone keeps its bursts from reading the forge's other repos. "" for the forge's.
            "git_credential": git_credential, "reviewer_credential": reviewer_credential,
            "auto_continue": bool(raw.get("auto_continue")) and url is not None,
            # A PR that comes to conflict with its base gets a burst to fix that by itself.
            "fix_conflicts": bool(raw.get("fix_conflicts")) and url is not None,
            # Each PR reviewed, and the reviewer's findings fixed by itself: None, or the reviewer and max_cycles.
            "auto_review": self._auto_review(raw.get("auto_review")) if url is not None else None,
            # Each burst carries on the last one's conversation, rather than starting from the repo (the task
            # document and git): the harness's resume_from = "snapshot". Off unless chosen.
            "keep_conversation": bool(raw.get("keep_conversation")) and url is not None,
            # The setup round (harness --setup): its first round turns a foundation document, or the prompt, into the
            # project's plan, ending in a PR; merging it approves the plan, and later rounds build it.
            "setup": bool(raw.get("setup")) and url is not None,
            # A side task (harness --side) in a project whose plan another task works through.
            "side": bool(raw.get("side")) and url is not None,
            "branch": self.base.branch_prefix + slug if url else None, "created": _now(), "created_by": user,
            "state": "queued", "queued": time.time_ns(), "pr": None, "message": None, "restarts": 0, "bursts": [],
            "sandbox": None, "said": None, "slack": slack,
            # The limited token that made it: the only tasks that token sees, and how many of them run at once.
            "token": _for_token(token),
            # Told in Slack when a burst ends: a task from Slack is told in its own thread anyway.
            "notify": bool(raw.get("notify")) and slack is None, "dm": [],
        }
        with self.lock:
            if (self._dir(slug) / TASK_FILE).exists():
                raise TasksError(f"There is already a task named {slug}: continue it, or pick another name.")
            self._write(record)
        self.dispatch()
        return _summary(self._read(slug))

    def clone_spec(self, slug: str) -> dict[str, Any]:
        """What a task was created with, as create() takes it: for a new task like it, its prompt and settings
        changed as wanted. The clone starts from the repo alone (its document, or its project's record and git):
        nothing of the old task's bursts, sandbox, branch or PR comes with it."""
        record = self._read(slug)
        spec: dict[str, Any] = {
            key: record.get(key) for key in (
                "repo", "prompt", "engine", "provider", "base_url", "model", "profile", "delegate_to", "mcp", "egress",
                "allow", "runner", "pool", "base_branch", "git_credential", "reviewer_credential")}
        spec["context_window"] = record.get("context_window") or 0
        spec.update(record.get("settings") or {})  # effort, thinking, max_tokens, model_params
        for key in ("draft", "auto_continue", "fix_conflicts", "keep_conversation", "setup", "side", "notify"):
            spec[key] = bool(record.get(key))
        spec["auto_review"] = record.get("auto_review")
        spec["from"] = slug
        return spec

    def clone(self, slug: str, changes: dict[str, Any], *, user: str = "") -> dict[str, Any]:
        """A new task like `slug`, with `changes` over its spec (a new prompt, model, settings, name...)."""
        spec = {key: value for key, value in self.clone_spec(slug).items() if key != "from"}
        return self.create({**spec, **{key: value for key, value in changes.items() if key != "from"}}, user=user)

    def _runner(self, name: str) -> runner.Runner:
        try:
            return self.runners.find(name) if self.runners is not None else runner.find(self.base, name)
        except (RunnersError, runner.RunnerError) as err:
            raise TasksError(str(err)) from err

    def _runner_entries(self) -> tuple[str, ...]:
        return self.runners.entries() if self.runners is not None else self.base.runners

    def _choose_runner(self, value: Any, *, question: bool, network: bool) -> str:
        """Where a new task runs: a runner's name, or "" for the orchestrator's own target. None asks for
        Settings' default runner, which a task that cannot go to it (a plain host) passes by."""
        if value is None:
            name = self.runners.default() if self.runners is not None else ""
            if name and self._runner(name).kind == "ssh" and question:
                return ""
        else:
            name = str(value).strip()
        if not name:
            return ""
        if self._runner(name).kind == "ssh":
            if question:
                raise TasksError(f"Runner {name} is a plain host, and a question runs through a gateway that only "
                                 "reads: ask it on a podman or docker runner, or where the orchestrator runs.")
            if network:
                raise TasksError(f"Runner {name} is a plain host, with no gateway to record its network or add "
                                 "hosts to an allowlist: its network is its own. Pick another runner for that.")
        return name

    def _delegates(self, raw: dict[str, Any]) -> list[str] | None:
        """Who the task's lead may hand work to: the names given, or Settings' default; kept with the task so
        continuing it hands work to the same profiles. None without Settings' profiles: the configuration's."""
        if self.profiles is None:
            if raw.get("delegate_to") is not None:
                raise TasksError("This orchestrator has no Settings, so a task cannot name its delegates.")
            return None
        try:
            names = names_given(raw["delegate_to"]) if raw.get("delegate_to") is not None else self.profiles.default()
            check(self.base, self.profiles.profiles(), names)
        except ProfilesError as err:
            raise TasksError(str(err)) from err
        return list(names)

    def _mcp(self, raw: dict[str, Any], engine: str) -> list[str] | None:
        """The task's MCP servers, as NAME=URL: those named or given, or Settings' defaults; kept with the task
        so continuing it uses the same ones. None without Settings: the configuration's."""
        if self.mcp_servers is None:
            if raw.get("mcp") is not None:
                raise TasksError("This orchestrator has no Settings, so a task cannot choose its MCP servers.")
            return None
        try:
            return list(self.mcp_servers.choose(raw.get("mcp"), engine=engine))
        except McpServersError as err:
            raise TasksError(str(err)) from err

    def review(self, slug: str, raw: dict[str, Any], *, user: str = "") -> dict[str, Any]:
        """Queue a review of the task's open PR (harness review): by Claude Code, or Codex (`engine`), with `model`
        or its own default, or by `profile`. A fresh context, read-only on the PR's branch; its findings are a comment on the PR, which
        the task's next burst reads. The task is as it was afterwards."""
        spec = self._reviewer(raw)
        self.check_pr(slug, 0, auto=False)  # merged or closed since it was last looked at?
        with self.lock:
            record = self._read(slug)
            if not record.get("repo") or not record.get("pr"):
                raise TasksError(f"{slug} has no PR to review.")
            if record["state"] not in IDLE or record["state"] == "merged" or record.get("pr_state") in ("merged",
                                                                                                         "closed"):
                raise TasksError(f"{slug}'s PR is not open to review"
                                 + (f": the task is {record['state']}." if record["state"] not in IDLE else "."))
            record.update(review=spec, after=record["state"],
                          state="queued", queued=time.time_ns(), message=None, restarts=0, by_merge=False,
                          review_by=user)
            self._write(record)
        self.dispatch()
        return _summary(self._read(slug))

    def replay(self, slug: str, raw: dict[str, Any], *, user: str = "") -> dict[str, Any]:
        """Queue a replay of a review (harness review --replay): the task's repo at `head`, against `base`, reviewed
        by `profile` or Claude Code (`model`) with the brief a PR's review gets, but nothing said on the PR, and
        nothing posted: no reviewer token, and none of the review loop. `pr` (optional) is only named in the
        brief. Optional too: `instructions` in place of the harness's (what to look for, and the reply's form),
        `exclude` (git glob pathspecs left out of the brief's diff), and limits `max_minutes` and `max_calls`. For any idle task, its PR merged or not; the task is as it was afterwards, the findings, verdict
        and the reviewer's numbers in its bursts. Told to nobody: a replay is a measurement, not news."""
        spec = self._reviewer(raw)
        replay = {name: str(raw.get(name) or "").strip() for name in ("base", "head")}
        for name, sha in replay.items():
            if not SHA.fullmatch(sha):
                raise TasksError(f"{name} is a commit's id: 7 to 40 hex digits.")
        pr = str(raw.get("pr") or "").strip()
        if pr and (len(pr) > 300 or not re.fullmatch(r"https?://\S+", pr)):
            raise TasksError("pr is the PR's URL, or nothing.")
        replay.update(_replay_brief(raw))
        if spec.get("engine") == "codex" and replay.get("max_calls"):
            raise TasksError("Codex reports no count of its model calls: limit its review with max_minutes.")
        with self.lock:
            record = self._read(slug)
            if not record.get("repo"):
                raise TasksError(f"{slug} is a question: it has no repo to replay a review in.")
            if record["state"] not in IDLE:
                raise TasksError(f"{slug} is {record['state']}: wait for it to stop first.")
            record.update(review={**spec, "replay": {**replay, "pr": pr or None}}, after=record["state"],
                          state="queued", queued=time.time_ns(), message=None, restarts=0, by_merge=False,
                          review_by=user)
            self._write(record)
        self.dispatch()
        return _summary(self._read(slug))

    def _own_model(self, raw: dict[str, Any], engine: str, provider: str, base_url: str,
                   model: str) -> tuple[str, int, dict[str, Any], dict[str, str]]:
        """A new task's own model, checked: its provider (as the engine has it), context window and settings, and
        what that comes to, the orchestrator's defaults filled in (for showing which model works on it)."""
        try:
            context_window = int(raw.get("context_window") or 0)
            if context_window < 0:
                raise ValueError
            # Claude Code uses Anthropic, unless the provider is a plugin that gives it an endpoint of its own.
            if engine == "claude-code" and models.provider_attr(provider or self.base.provider,
                                                                 "target_endpoint") is None:
                if provider not in ("", "anthropic"):
                    raise SpecError("Claude Code always uses Anthropic (the orchestrator's Claude token or key): "
                                    "leave the provider as it is, or use the Strands engine.")
                provider = "anthropic"  # and not the orchestrator's other provider's URL or model
            if engine == "codex":
                if provider not in ("", "openai") or base_url:
                    raise SpecError("Codex tasks use the Codex API endpoint.")
                provider = "openai"
            check_model(provider, base_url, model, task_providers())
            settings = model_settings(raw)
            if engine == "claude-code" and (others := sorted(set(settings) - {"effort"})):
                raise SpecError(f"Claude Code takes effort alone of the model settings, not {', '.join(others)}.")
            if engine == "codex":
                if set(settings) - {"effort"}:
                    raise SpecError("Codex takes effort as its only model setting.")
                chosen = {"provider": provider, "base_url": "", "model_id": model, **settings}
            else:
                chosen = model_choice(self.base, provider, base_url, model, context_window, settings)
            uses = {"provider": chosen.get("provider", self.base.provider),
                    "model": models.model_name(replace(self.base, **chosen)),
                    "base_url": chosen.get("base_url", self.base.base_url)}
        except ValueError as err:  # SpecError is one
            raise TasksError(str(err) if isinstance(err, SpecError) else "The context window is a number of tokens.") from err
        return provider, context_window, settings, uses

    def _known_profiles(self) -> dict[str, dict[str, Any]]:
        return self.profiles.profiles() if self.profiles is not None else dict(self.base.agents)

    def _lead_profile(self, raw: dict[str, Any], name: str) -> tuple[str, dict[str, str]]:
        """A new task led by a profile: its engine (Strands, the one a profile is a model for) and the model it
        comes to, for showing. Refused with a model of the task's own, or another engine."""
        if str(raw.get("engine") or "strands") != "strands":
            raise TasksError("A profile leads on the Strands engine: leave the engine as Strands, or give a model "
                             "rather than a profile.")
        try:
            given = [key for key in ("provider", "base_url", "model") if str(raw.get(key) or "").strip()]
            given += ["context_window"] if int(raw.get("context_window") or 0) else []
            given += sorted(model_settings(raw))
        except (TypeError, ValueError) as err:
            raise TasksError(str(err) if isinstance(err, SpecError) else "The context window is a number of tokens.") from err
        if given:
            raise TasksError(f"A profile brings its own model and settings: give it, or {', '.join(given)}, not both.")
        known = self._known_profiles()
        if name not in known:
            raise TasksError(f"No profile named {name}.")
        try:
            cfg = agents.as_profile(replace(self.base, agents=known), name)
        except agents.AgentsError as err:
            raise TasksError(str(err)) from err
        return "strands", {"provider": cfg.provider, "model": models.model_name(cfg), "base_url": cfg.base_url,
                           "agent": name}

    def _reviewer(self, raw: dict[str, Any]) -> dict[str, str]:
        """Who reviews: {"profile": NAME}, or {"model": ID} ("" for the engine's default) with its `effort` when
        given: Claude Code, or Codex with {"engine": "codex"}."""
        engine = str(raw.get("engine") or "claude-code").strip()
        if engine not in ("claude-code", "codex"):
            raise TasksError("A review's engine is claude-code or codex (or give a profile).")
        profile = str(raw.get("profile") or "").strip()
        model = str(raw.get("model") or "").strip()
        effort = str(raw.get("effort") or "").strip()
        if profile and model:
            raise TasksError("Give a profile or a model, not both.")
        if profile and engine == "codex":
            raise TasksError("Give a profile or engine codex, not both.")
        if effort and profile:
            raise TasksError("effort is Claude Code's or Codex's: a profile's reviews use the profile's own settings.")
        if effort and effort not in EFFORTS:
            raise TasksError(f"effort is one of {', '.join(EFFORTS)}.")
        if model and (len(model) > MODEL_CHARS or any(c.isspace() for c in model)):
            raise TasksError("model is a model's id, such as claude-sonnet-5-6.")
        if profile and profile not in self._known_profiles():
            raise TasksError(f"No profile named {profile}.")
        if profile:
            return {"profile": profile}
        return {**({"engine": "codex"} if engine == "codex" else {}), "model": model,
                **({"effort": effort} if effort else {})}

    def _auto_review(self, raw: Any) -> dict[str, Any] | None:
        """A task's review loop as asked for: None (off), or its reviewer and max_cycles."""
        if not raw:
            return None
        if not isinstance(raw, dict):
            raise TasksError("auto_review is {model (and effort, engine) or profile, max_cycles}, or nothing.")
        try:
            given = raw.get("max_cycles")
            cycles = AUTO_REVIEW_CYCLES if given in (None, "") else int(given)
        except (TypeError, ValueError) as err:
            raise TasksError("max_cycles is how many times the reviewer's findings may be fixed: 1 to 10.") from err
        if not 1 <= cycles <= 10:
            raise TasksError("max_cycles is how many times the reviewer's findings may be fixed: 1 to 10.")
        return {**self._reviewer(raw), "max_cycles": cycles}

    def auto_review(self, slug: str, raw: dict[str, Any]) -> dict[str, Any]:
        """Turn the review loop on (`on`, with a reviewer and max_cycles) or off. Turned on for an idle task with
        an open PR, it reviews that PR now."""
        loop = self._auto_review(raw) if raw.get("on") else None
        with self.lock:
            record = self._read(slug)
            if not record.get("repo"):
                raise TasksError(f"{slug} is a question: it has no PR to review.")
            record["auto_review"] = loop
            record["review_status"] = {**(record.get("review_status") or {}), "cycles": 0, "stopped": None} \
                if loop else None
            self._write(record)
            now = bool(loop and record["state"] == "pr" and record.get("pr") and record.get("pr_state") != "merged")
        if now:
            return self.review(slug, loop, user=AUTO_REVIEW)
        return _summary(record)

    def _after_review(self, record: dict[str, Any], state: str, said: dict[str, Any] | None) -> bool:
        """The review loop's next step, once a review ends: True to carry on fixing what it asked for; otherwise
        it waits for a person, review_status saying why (or that the PR is approved)."""
        loop = record.get("auto_review")
        if not loop:
            return False
        status = {"cycles": 0, **(record.get("review_status") or {})}
        said = said or {}
        verdict = said.get("verdict") if state == "reviewed" else None
        status.update(verdict=verdict, stopped=None, approved_as_comment=False)
        if state != "reviewed":
            status["stopped"] = "the review failed"
        elif verdict == "approve":
            status["approved_as_comment"] = not said.get("posted")  # not the forge's reviewer: no approval counts
        elif verdict != "request_changes":
            status["stopped"] = "the review gave no verdict"
        elif status["cycles"] >= loop.get("max_cycles", AUTO_REVIEW_CYCLES):
            status["stopped"] = f"the reviewer still asks for changes after {status['cycles']} rounds of fixes"
        elif status["cycles"] and STILL_BLOCKING.search(str(said.get("review") or "")):
            status["stopped"] = "the reviewer raised a blocking point again: the author and the reviewer disagree"
        else:
            status["cycles"] += 1
        record["review_status"] = status
        return verdict == "request_changes" and not status["stopped"]

    @staticmethod
    def _reviewed(record: dict[str, Any]) -> None:
        """A review's end, however it ended: the task as it was before it."""
        record["state"] = record.pop("after", None) or "pr"
        record.pop("review", None), record.pop("review_by", None)

    def resume(self, slug: str, message: str = "", *, merged: bool = False, model: str = "",
               fixing: bool = False, conflict: bool = False,
               token: dict[str, Any] | None = None) -> dict[str, Any]:
        """Queue another burst: with the user's reply, or to carry on from where it stopped. Once the task's
        PR is merged, the burst starts the task's next round. `merged`: started by auto_continue, not a person.
        `model`: the task's model from this burst on (its provider and engine stay), "" to keep its own.
        `fixing`: started by the review loop, for what the reviewer asked; a person continuing starts its count
        again. `conflict`: started by fix_conflicts, for the open PR's conflict alone; likewise. `token`: the limited
        token it is continued with, which its bursts then count for (max_tasks)."""
        model = model.strip()
        if model:
            try:
                check_model("", "", model)
            except SpecError as err:
                raise TasksError(str(err)) from err
        self.check_pr(slug, 0, auto=False)  # merged since it was last looked at?
        with self.lock:
            record = self._read(slug)
            if record["state"] not in IDLE:
                raise TasksError(f"{slug} is {record['state']}: wait for it to stop first.")
            if record["state"] == "answered" and not message.strip():
                raise TasksError(f"{slug} is answered: say what to ask next.")
            if conflict and (record["state"] != "pr" or record.get("pr_state") != "open"):
                raise TasksError(f"{slug}'s PR is no longer open: there is no conflict to fix.")
            kept = record.get("sandbox") if record["state"] == "merged" else None
            if record["state"] == "merged":
                self._next_round(record)
            if model and model != record.get("model"):
                if record.get("profile"):  # no longer led by the profile: its provider and server, on this model
                    uses = record.get("uses") or {}
                    record.update(provider=uses.get("provider") or "", base_url=uses.get("base_url") or "",
                                  profile=None)
                record.update(model=model, switched_model=model)
                record.pop("uses", None)  # a profile a router chose: the model chosen now is what works on it
            if conflict:
                record["conflict_fixes"] = int(record.get("conflict_fixes") or 0) + 1
            elif not fixing:
                record["conflict_fixes"] = 0
            if not fixing and not conflict:
                record["continued_with"] = _for_token(token)
            if not fixing and not conflict and record.get("auto_review"):
                record["review_status"] = {**(record.get("review_status") or {}), "cycles": 0, "stopped": None}
            record.update(state="queued", queued=time.time_ns(), message=message.strip() or None, restarts=0,
                          by_merge=merged, by_conflict=conflict)
            self._write(record)
        if kept:
            self._release(slug, kept)  # on the merged branch: of no use to the next round
        self.dispatch()
        return _summary(self._read(slug))

    # --- its network: what the gateway refused it, and letting that through ---

    def _sandbox(self, record: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        """The last burst's sandbox (_sandbox_line), and whether that burst is still running. Raises reads.Unanswered."""
        burst = (record.get("bursts") or [None])[-1]
        if not burst:
            return None, False
        found = reads.READS.read(("sandbox", str(self.outputs), record["slug"], len(record["bursts"])),
                                 lambda: _sandbox_line(self._output(record["slug"]), burst))
        return found, record.get("state") == "running" and not burst.get("ended")

    def refusals(self, slug: str) -> dict[str, Any]:
        """What the gateway refused the task's last burst and nothing has let through since: from the gateway
        while the burst runs, from the events it kept once the burst ended."""
        record = self._read(slug)
        unread = None
        try:
            found, running = self._sandbox(record)
        except reads.Unanswered as err:
            found, running, unread = None, record.get("state") == "running", str(err)
        answer: dict[str, Any] = {"egress": record.get("egress") or self.base.egress, "allow": record.get("allow") or [],
                                  "running": running, "sandbox": (found or {}).get("claim"), "refusals": []}
        if unread:
            answer["error"] = unread
        if found is None:
            return answer
        events: list[dict[str, Any]] = []
        approvals: list[dict[str, Any]] = []
        gateway = Gateway.from_config(self.base) if running else None
        if gateway is not None:
            try:
                events = gateway.events(found["claim"]).get("events") or []
                approvals = gateway.approvals(found["claim"]).get("approvals") or []
            except GatewayError as err:
                print(f"tasks: {slug}: the gateway's refusals: {err}", flush=True)  # the detail, for the log
                answer["error"] = "The gateway could not be asked what it refused (the orchestrator's log says why)."
        elif found.get("events"):
            try:
                with open(found["events"]) as handle:
                    events = [json.loads(line) for line in handle if line.strip()]
            except (OSError, ValueError):
                events = []  # not kept, or not readable from here
        allowed = set(answer["allow"])
        answer["refusals"] = [{"destination": event["destination"], "times": event["times"],
                               "last": event.get("ts") or "", "id": event.get("id") or ""}
                              for event in egress.unapproved(events, approvals) if event["destination"] not in allowed]
        return answer

    def allow(self, slug: str, host: str, scope: str, *, everywhere_ok: bool = True) -> dict[str, str]:
        """Let `host` through for the task: `now`, for its running burst; `task`, for every burst of it from now
        on (and the running one); `everywhere`, for every task and job from now on (and the running burst)."""
        if scope not in ALLOW_SCOPES:
            raise TasksError(f"scope is one of {', '.join(ALLOW_SCOPES)}.")
        if scope == "everywhere" and not everywhere_ok:
            raise TasksError("Allowing a host for every task is for the page, not an API token.")
        (entry,) = _hosts([host]) or [""]
        if not entry:
            raise TasksError("Say which host to allow.")
        said = []
        with self.lock:
            record = self._read(slug)
            if scope == "task" and entry not in (record.get("allow") or []):
                record["allow"] = [*(record.get("allow") or []), entry]
                self._write(record)
                said.append(f"{slug}'s bursts reach {entry} from now on.")
        if scope == "everywhere":
            said.append(egress.allow(self.base, entry).replace(
                " (gateways already running are not changed; approve a refusal for those)", ""))
        try:
            found, running = self._sandbox(record)
        except reads.Unanswered as err:
            if scope == "now":
                raise TasksError(str(err)) from err
            found, running = None, False
            said.append(f"The burst running now, if any, was not told: {err}")
        gateway = Gateway.from_config(self.base) if running and found else None
        if gateway is not None:
            try:
                gateway.approve(found["claim"], {"allow": entry})
                said.append(f"The running burst reaches {entry} now.")
            except GatewayError as err:
                said.append(f"The running burst could not be told: {err}")
        elif scope == "now":
            raise TasksError(f"No burst of {slug} is running on a cluster's gateway: allow it for the task instead.")
        return {"message": " ".join(said)}

    @staticmethod
    def _next_round(record: dict[str, Any]) -> None:
        """Put the merged round with the earlier ones and give the task a fresh branch and no PR."""
        rounds = [*record.get("rounds", []), {"branch": record["branch"], "pr": record.get("pr"),
                                              "pr_state": record.get("pr_state")}]
        record.update(rounds=rounds, branch=f"{rounds[0]['branch']}-{len(rounds) + 1}", pr=None, pr_state=None,
                      pr_checked=None, sandbox=None, review_status=None, conflict=None, conflict_seen=None,
                      conflict_fixes=0)

    def auto_continue(self, slug: str, on: bool) -> dict[str, Any]:
        """Turn carrying on by itself on or off. Turned on for a task whose PR is already merged, it starts
        the next round now, as the look that found it merged would have."""
        with self.lock:
            record = self._read(slug)
            if not record.get("repo"):
                raise TasksError(f"{slug} is a question: it has no PR to be merged.")
            record["auto_continue"] = bool(on)
            self._write(record)
        if on and record["state"] == "merged":
            return self.resume(slug)
        return _summary(record)

    def fix_conflicts(self, slug: str, on: bool) -> dict[str, Any]:
        """Turn fixing its PR's conflicts by itself on or off. One already seen is acted on at the next look."""
        with self.lock:
            record = self._read(slug)
            if not record.get("repo"):
                raise TasksError(f"{slug} is a question: it has no PR to conflict with anything.")
            record["fix_conflicts"] = bool(on)
            self._write(record)
        return _summary(record)

    def add_note(self, slug: str, text: str, *, user: str = "") -> dict[str, Any]:
        """Leave a note for the task's next burst. It starts nothing."""
        text = text.strip()
        if not text:
            raise TasksError("Say something in the note.")
        if len(text) > NOTE_CHARS:
            raise TasksError(f"A note is at most {NOTE_CHARS} characters. Put more in a file in the repo, and name it.")
        with self.lock:
            record = self._read(slug)
            if not record.get("repo"):
                raise TasksError(f"{slug} is a question: continue it with a follow-up instead.")
            waiting = record.get("notes") or []
            if len(waiting) >= NOTES:
                raise TasksError(f"{slug} has {NOTES} notes waiting already: remove one, or continue it.")
            record["notes"] = [*waiting, {"id": secrets.token_hex(4), "text": text, "by": user, "at": _now()}]
            self._write(record)
        return _summary(record)

    def remove_note(self, slug: str, ident: str) -> dict[str, Any]:
        """Take back a note no burst was given yet."""
        with self.lock:
            record = self._read(slug)
            kept = [note for note in record.get("notes") or [] if note["id"] != ident]
            if len(kept) == len(record.get("notes") or []):
                raise TasksError(f"No such note is waiting on {slug}: a burst may have been given it.")
            record["notes"] = kept
            self._write(record)
        return _summary(record)

    def notify(self, slug: str, on: bool) -> dict[str, Any]:
        """Turn telling the listed Slack users of the task's bursts ending on or off."""
        with self.lock:
            record = self._read(slug)
            if record.get("slack"):
                raise TasksError(f"{slug} was started from Slack: it is told in its thread there.")
            record["notify"] = bool(on)
            self._write(record)
        return _summary(record)

    def told_in(self, slug: str, threads: list[dict[str, str]]) -> None:
        """Keep the Slack direct messages a task was told in, whose threads its later bursts are told in."""
        with self.lock:
            record = self._read(slug)
            record["dm"] = [*(record.get("dm") or []), *threads]
            self._write(record)

    def check_pr(self, slug: str, fresh: int, *, auto: bool = True) -> None:
        """Look at the task's PR on GitHub, unless it was looked at in the last `fresh` seconds, and note
        its state; a merged PR makes an idle task `merged`, and, with `auto` and the task's auto_continue,
        starts its next round if the round ended in that PR. With `auto`, an open one is looked at for a conflict
        with its base too, which starts a burst to fix it if the task has fix_conflicts. Trouble asking is printed,
        not raised."""
        try:
            record = self._read(slug)
        except TasksError:
            return
        pr = record.get("pr")
        if (not pr or not record.get("repo") or record.get("state") not in IDLE or record["state"] == "merged"
                or time.time() - float(record.get("pr_checked") or 0) < fresh):
            return
        try:
            with self._forge_overlay(record["repo"], record.get("git_credential") or ""):
                found: str | None = git.pr_state(pr, self.base)
        except git.GitError as err:
            print(f"tasks: {slug}: {err}", flush=True)
            found = None
        conflicts = None  # not known, or not asked
        if auto and found == "open" and record["state"] == "pr":
            try:
                with self._forge_overlay(record["repo"], record.get("git_credential") or ""):
                    conflicts = git.pr_conflicts(pr, self.base)
            except git.GitError as err:
                print(f"tasks: {slug}: {err}", flush=True)
        carry_on = fix = False
        with self.lock:
            try:
                record = self._read(slug)
            except TasksError:
                return
            if record.get("pr") != pr:
                return  # a new round, or a burst, since
            record["pr_checked"] = time.time()
            if found:
                record["pr_state"] = found
                if found == "merged" and record.get("state") in IDLE:
                    carry_on = auto and bool(record.get("auto_continue")) and record["state"] == "pr"
                    if carry_on and _roadmap_changed(record):
                        carry_on = False
                        print(f"tasks: {slug}: its PR is merged, but it changed the project's roadmap: the next "
                              "round waits for a person to continue it.", flush=True)
                    record["state"] = "merged"
            if conflicts is not None and record.get("state") == "pr":
                record["conflict"] = conflicts and bool(record.get("conflict_seen"))  # said twice
                record["conflict_seen"] = conflicts
                fix = record["conflict"] and _fixes_conflict(record)
            self._write(record)
        if fix:
            print(f"tasks: {slug}: its PR conflicts with {record.get('base_branch')}; fixing it (fix_conflicts).",
                  flush=True)
            try:
                self.resume(slug, conflict=True)
            except TasksError as err:  # merged, removed or continued meanwhile
                print(f"tasks: {slug}: {err}", flush=True)
        if carry_on:
            print(f"tasks: {slug}: its PR is merged; starting its next round (auto_continue).", flush=True)
            try:
                self.resume(slug, merged=True)
            except TasksError as err:  # removed or continued meanwhile
                print(f"tasks: {slug}: {err}", flush=True)

    def by_pr(self, url: str) -> list[str]:
        """The tasks whose PR (this round's) is at that URL: for a forge's webhook (hooks.py)."""
        want = url.strip().lower().rstrip("/")
        return [str(r["slug"]) for r in self._records() if str(r.get("pr") or "").lower().rstrip("/") == want]

    def check_prs(self) -> None:
        """Look at every idle task's PR that was not looked at in the last PR_CHECK seconds."""
        for record in self._records():
            if record.get("pr") and record.get("state") in IDLE and record.get("state") != "merged":
                self.check_pr(str(record["slug"]), PR_CHECK)

    def cancel(self, slug: str) -> dict[str, Any]:
        with self.lock:
            record = self._read(slug)
            if record["state"] == "queued":
                if record.get("review"):
                    self._reviewed(record)
                else:
                    record["state"] = "cancelled"
                self._write(record)
                return _summary(record)
            launched = self.running.get(slug)
            if record["state"] != "running" or launched is None:
                raise TasksError(f"{slug} is not running or queued.")
            record["cancelling"] = True
            self._write(record)
        # The harness gets a SIGINT, as for Ctrl-C, and releases its sandbox (or keeps one with work not pushed).
        self.launcher.stop(launched)
        return _summary(record)

    def handoff(self, token: str) -> dict[str, str] | None:
        """The credentials kept for a burst's pod under this token, once (launch.Handoffs); None if there are none."""
        handoffs = getattr(self.launcher, "handoffs", None)
        return handoffs.take(token) if handoffs is not None and token else None

    def remove(self, slug: str) -> None:
        with self.lock:
            record = self._read(slug)
            if record["state"] not in IDLE:
                raise TasksError(f"{slug} is {record['state']}: cancel it first.")
            if record.get("sandbox"):
                self._release(slug, record["sandbox"])
            for directory in dict.fromkeys((self._dir(slug), self._output(slug).parent)):
                for path in directory.iterdir():
                    path.unlink()
                directory.rmdir()
            if not record.get("repo"):
                shutil.rmtree(self._asked(slug), ignore_errors=True)  # its conversation, which a follow-up reads

    def _asked(self, slug: str) -> Path:
        """Where a question's runs are kept (harness/ask.py)."""
        return job.runs_dir(self.base, slug, ask.ROOT).parent

    # --- running ---

    def recover(self) -> list[str]:
        """On start: a burst another orchestrator left running is followed again if it is still there (a Job),
        else queued again, or failed after RESTARTS."""
        done, followed = [], []
        with self.lock:
            for record in self._records():
                if record.get("state") != "running" or record.get("boot") == self.boot:
                    continue
                if (launched := self.launcher.reattach(record)) is not None:
                    record["boot"] = self.boot
                    self._write(record)
                    self.running[record["slug"]] = launched
                    self.servers.hold(f"task {record['slug']}", list(self._models(record)))
                    followed.append((record["slug"], launched, bool(record.get("cancelling"))))
                    done.append(f"{record['slug']}: its burst is still there ({launched.job}), followed again")
                    continue
                if record.get("bursts"):
                    record["bursts"][-1].update(ended=_now(), state="interrupted")
                    _give_back(record)
                if record.get("review") and (record.get("cancelling") or record.get("restarts", 0) >= RESTARTS):
                    record["cancelling"] = False
                    self._reviewed(record)
                    done.append(f"{record['slug']}: its review was cut short by a restart")
                elif record.get("cancelling"):
                    record.update(state="cancelled", cancelling=False)
                elif record.get("restarts", 0) < RESTARTS:
                    record.update(state="queued", restarts=record.get("restarts", 0) + 1)
                    done.append(f"{record['slug']}: cut short by a restart, queued again")
                else:
                    record["state"] = "interrupted"
                    done.append(f"{record['slug']}: cut short by a restart {RESTARTS + 1} times, left interrupted")
                self._write(record)
        for slug, launched, cancelling in followed:
            if cancelling:  # stopped before the restart: make sure of it
                self.launcher.stop(launched)
            threading.Thread(target=self._wait, args=(slug, launched), daemon=True).start()
        return done

    def dispatch(self) -> None:
        """Start queued tasks, oldest first, while fewer than `limit` are running. One whose model server is
        taken or busy stays queued, and the next is looked at."""
        with self.lock:
            queued = sorted((r for r in self._records() if r.get("state") == "queued"), key=lambda r: r.get("queued", 0))
            for record in queued:
                if len(self.running) >= self.limit:
                    break
                if self._token_full(record):
                    continue
                why = self.servers.take(f"task {record['slug']}", self._models(record))
                if why:
                    if record.get("server_wait") != why:
                        record["server_wait"] = why
                        self._write(record)
                    continue
                record.pop("server_wait", None)
                self._start(record)

    def start(self) -> None:
        """Look at the queue every RETRY seconds, in a thread of its own, for tasks waiting on a model server
        that something other than this orchestrator keeps busy; and at idle tasks' PRs (check_prs)."""
        def loop() -> None:
            while True:
                time.sleep(self.RETRY)
                try:
                    if any(r.get("server_wait") and r.get("state") == "queued" for r in self._records()):
                        self.dispatch()
                    self.check_prs()
                except Exception as err:  # noqa: BLE001 -- the next look tries again
                    print(f"tasks: {type(err).__name__}: {err}", flush=True)

        threading.Thread(target=loop, name="task-queue", daemon=True).start()

    def _argv(self, record: dict[str, Any]) -> list[str]:
        review = record.get("review")
        engine = _review_engine(review) if review else record["engine"]
        argv = [sys.executable, "-m", "harness", "--engine", engine, "--claim-ttl", str(self.claim_ttl)]
        if record.get("pool"):
            argv += ["--pool", record["pool"]]  # its reviews too: a reviewer may run the tests, on the same toolchain
        if engine == "claude-code":
            # Nobody is there to approve a command, and a task is always in a sandbox: it may run anything
            # (the git rules still hold, as a hook).
            argv += ["--permission-mode", "bypassPermissions"]
        if self.base.target in ("local", "podman", "docker"):
            # Never on the orchestrator's own machine: in a container, through a gateway.
            runtime = "docker" if self.base.target == "docker" else "podman"
            argv += ["--target", runtime] + (["--egress", "allowlist"] if self.base.egress == "open" else [])
        elif not record.get("repo") and self.base.egress == "open":
            argv += ["--egress", "allowlist"]  # a question runs as a job does: through a gateway
        if record.get("runner"):  # the target is the runner's (harness/runner.resolve)
            try:
                kind = self._runner(record["runner"]).kind
            except TasksError:
                kind = ""  # removed from Settings since: the burst says so
            argv += ["--runner", record["runner"]]
            if kind == "ssh":
                argv += ["--egress", "open"]  # a plain host has no gateway (the cluster's is for its sandboxes)
            elif self.base.egress == "open":
                argv += ["--egress", "allowlist"]  # a container: through its gateway, as on this machine
        if record.get("egress") == "log":
            argv += ["--egress", "log"]  # chosen for the task: after the above, so it wins
        if record.get("allow"):
            argv += ["--egress-add", ",".join(record["allow"])]
        if not record.get("repo"):
            return argv + ["ask", record["slug"], "--task", record["prompt"]] + (
                ["--message", record["message"]] if record.get("message") else [])
        argv += ["--repo-url", record["repo"], "--draft-pr" if record.get("draft") else "--no-draft-pr"]
        if record.get("base_branch"):
            argv += ["--base-branch", record["base_branch"]]
        if review and (replay := review.get("replay")):  # in a fresh sandbox; no branch of the task's
            return argv + [*(["--model", review["model"]] if review.get("model") else []),
                           *(["--effort", review["effort"]] if review.get("effort") else []),
                           "review", record["slug"], "--replay", "--base", replay["base"], "--head", replay["head"],
                           *(["--side"] if record.get("side") else []),
                           *(["--pr", replay["pr"]] if replay.get("pr") else []),
                           *([f"--instructions={replay['instructions']}"] if replay.get("instructions") else []),
                           *(f"--exclude={path}" for path in replay.get("exclude") or ()),
                           *([f"--max-minutes={replay['max_minutes']}"] if replay.get("max_minutes") else []),
                           *([f"--max-calls={replay['max_calls']}"] if replay.get("max_calls") else []),
                           *(["--by", review["profile"]] if review.get("profile") else [])]
        if review:  # in a fresh sandbox, not the one the task's last burst kept
            return argv + [*(["--model", review["model"]] if review.get("model") else []),
                           *(["--effort", review["effort"]] if review.get("effort") else []),
                           "review", record["slug"], "--pr", record["pr"],
                           *(["--side"] if record.get("side") else []),
                           *(["--branch", record["branch"]] if record.get("branch") else []),
                           *(["--by", review["profile"]] if review.get("profile") else [])]
        if record.get("sandbox"):
            argv += shlex.split(record["sandbox"])  # the sandbox the last burst kept, after --target to win
        argv += ["run", record["slug"]]
        if record.get("setup") and not record.get("rounds"):
            argv += ["--task", record["prompt"], "--setup"]  # until the plan's PR is merged: then the rounds that build it
        elif not record.get("setup"):
            argv += ["--task", record["prompt"]]
        # A setup task's prompt was how to write the plan, so once that is merged it is left out: the plan is the
        # task, and each round carries on with its current milestone (or the message, if there is one).
        if record.get("rounds"):
            argv += ["--branch", record["branch"]]  # a later round's own branch, which the harness starts from the base
        if record.get("message"):
            argv += ["--message", record["message"]]
        if record.get("side"):
            argv += ["--side"]
        if record.get("by_conflict"):
            argv += ["--fix-conflict"]
        return argv + [f"--note={note['text']}" for note in _notes_for_burst(record)]

    def _config(self, record: dict[str, Any]) -> HarnessConfig:
        """The orchestrator's settings with the task's model on top: what its burst runs with, for what
        it is granted (a provider plugin's credentials go to the tasks that use it)."""
        cfg = replace(self.base, **self._chosen(record))
        if review := record.get("review"):
            if not review.get("profile"):
                cfg = replace(cfg, engine=_review_engine(review))  # no model server of the task's to wait for
        if record.get("engine") == "codex" and not (review and not review.get("profile")):
            cfg = replace(cfg, engine="codex")
        if record.get("runner"):
            cfg = replace(cfg, runners=self._runner_entries(), runner=record["runner"])  # its SSH key
        if self.profiles is not None:
            cfg = replace(cfg, agents=self.profiles.profiles())
        if record.get("delegate_to") is not None:
            cfg = replace(cfg, delegate_to=tuple(record["delegate_to"]))
        if record.get("mcp") is not None:
            cfg = replace(cfg, mcp=tuple(record["mcp"]))
        if self.settings is not None:  # a review or a fallback set in Settings: the profiles it calls take turns too
            cfg = replace(cfg, **self.settings.values())
        return cfg

    def _models(self, record: dict[str, Any]) -> dict[str, str]:
        """The model servers a burst calls, each with the model it asks for (servers.models_for), which it takes
        turns on. A review calls its reviewer alone: a profile, and whoever that profile delegates to, Codex
        (its login), or Claude Code, none. Not the orchestrator's own model, nor the profiles the task delegates to."""
        review = record.get("review")
        if not review:
            return models_for(self._config(record))
        if not review.get("profile"):
            return models_for(replace(self._config(record), agent="", router="", delegate_to=(), review_with="",
                                      fallback_to=""))
        alone = replace(self._config(record), engine="strands", agent="", router="", delegate_to=(), review_with="",
                        fallback_to="")
        try:
            return models_for(agents.as_profile(alone, review["profile"]))
        except (agents.AgentsError, KeyError):
            return {}  # the run reports a bad profile itself

    def _chosen(self, record: dict[str, Any]) -> dict[str, Any]:
        if record.get("review"):  # the reviewer's model (--model), not the task's
            return {}
        if record.get("profile"):  # led by a profile: --agent, its model and settings the profile's
            return {"agent": record["profile"]}
        if record.get("engine") == "codex":
            return {"provider": "openai", "base_url": "", "model_id": record.get("model") or "",
                    **(record.get("settings") or {})}
        chosen = model_choice(self.base, record.get("provider") or "", record.get("base_url") or "",
                              record.get("model") or "", record.get("context_window") or 0, record.get("settings"))
        if record.get("engine") == "claude-code" and "effort" in chosen:
            chosen["claude_effort"] = chosen.pop("effort")  # `claude --effort`, not the Messages API's
        return chosen

    def _model_env(self, record: dict[str, Any]) -> dict[str, str]:
        """The task's provider and model as the burst's HARNESS_* settings, over the orchestrator's."""
        chosen = self._chosen(record)
        if chosen:
            chosen["router"] = ""  # a task given its model or its settings is not routed (harness/agents.py)
        elif not record.get("repo") and (record.get("uses") or {}).get("agent"):
            # A question's follow-ups stay with the profile the router chose for it (a repo's task keeps
            # its own choice, in the harness's state).
            chosen = {"agent": record["uses"]["agent"], "router": ""}
        # Its MCP servers, even none: over the orchestrator's HARNESS_MCP, which the burst would otherwise inherit.
        servers = {"HARNESS_MCP": ",".join(record["mcp"])} if record.get("mcp") is not None else {}
        kept = {"HARNESS_RESUME_FROM": "snapshot"} if record.get("keep_conversation") else {}
        return {f"HARNESS_{name.upper()}": str(value).lower() if isinstance(value, bool) else str(value)
                for name, value in chosen.items()} | self._profile_env(record) | servers \
            | (self.settings.environment() if self.settings is not None else {}) | kept

    def _profile_env(self, record: dict[str, Any]) -> dict[str, str]:
        """The profiles, and who this task's lead may hand work to, as the burst's HARNESS_AGENTS and
        HARNESS_DELEGATE_TO: a burst run as a Job has no config file of the orchestrator's to read them from."""
        return self.profiles.environment(record.get("delegate_to")) if self.profiles is not None else {}

    def _pool(self, raw: Any, *, runner: str) -> str:
        """A task's pool: "" for the orchestrator's own, or one of its task_pools, on a cluster and not on a runner."""
        name = str(raw or "").strip()
        if not name or name == self.base.pool:
            return ""
        if self.base.target != "agent-sandbox":
            raise TasksError("A pool is for a cluster's sandboxes: this orchestrator runs its tasks in containers.")
        if runner:
            raise TasksError("A task on a runner runs there, not in a cluster's pool: choose one or the other.")
        if name not in self.base.task_pools:
            offered = ", ".join(self.base.task_pools) or "none (task_pools is empty)"
            raise TasksError(f"No pool named {name} for tasks. The ones there are: {offered}.")
        return name

    def _granted(self, record: dict[str, Any]) -> dict[str, str]:
        """The credentials a burst is given: for_task's, and a reviewer's token for a review. A repo's task gets
        its own forge's tokens and no other forge's, taken from its git_credential and reviewer_credential when
        it names them."""
        cfg = self._config(record)
        # A replay posts nothing, so it gets no reviewer's token to post with.
        review = bool(record.get("review")) and not record["review"].get("replay")
        values = granted(credentials.for_task(cfg) + (credentials.reviewer_tokens(cfg) if review else []))
        if not record.get("repo"):
            # A question clones nothing of its own. A limited token's gets no forge's token: with one, it could
            # read repos the token doesn't name.
            return without_forges(cfg, values) if _token(record) else values
        return own_forge(cfg, record["repo"], values, record.get("git_credential") or "",
                         (record.get("reviewer_credential") or "") if review else "")

    def _forge_overlay(self, url: str, name: str) -> contextlib.AbstractContextManager[None]:
        """The orchestrator's own calls to a repo's forge as the task's git_credential, when it names one."""
        home = forge.for_url(self.base, url) if name else None
        if home is None:
            return contextlib.nullcontext()
        return credentials.overlay({var: "" for var in home.token_vars} | {home.token_vars[0]: credentials.get(name)})

    def _start(self, record: dict[str, Any]) -> None:
        """Start a burst of a queued task. Called with the lock held."""
        with open(self._output(record["slug"]), "ab") as output:
            offset = output.tell()  # where this burst's output starts: its HARNESS_SANDBOX line is after it
            heading = f"\n=== {'review' if record.get('review') else 'burst'} {len(record['bursts']) + 1}, {_now()}"
            output.write((heading + (f": {record['message']}" if record.get("message") else "") + " ===\n").encode())
            output.flush()
        # A question's run is found by its id, which is set here.
        run = {} if record.get("repo") else {job.RUN_ID_ENV: job.new_run_id()}
        try:
            launched = self.launcher.start(
                record["slug"], len(record["bursts"]) + 1, self._argv(record),
                credentials.for_run([], {"PYTHONUNBUFFERED": "1", **self._model_env(record), **run}),
                self._granted(record),
                self._output(record["slug"]))
        except LaunchError as err:
            with open(self._output(record["slug"]), "ab") as output:
                output.write(f"! could not start the burst: {err}\n".encode())
            record["bursts"].append({"started": _now(), "ended": _now(), "message": record.get("message"),
                                     "state": "failed"})
            record.update(state="failed", message=None)
            self._write(record)
            self._tell("ended", {**record, "exit": None})
            self.servers.give_back(f"task {record['slug']}", wake=False)  # the lock is held: dispatch goes on
            return
        given = _notes_for_burst(record)
        record["bursts"].append({"started": _now(), "message": record.get("message"), "offset": offset,
                                 **({"notes": given} if given else {}),
                                 **({"by_merge": True} if record.get("by_merge") else {}),
                                 **({"by_conflict": True} if record.get("by_conflict") and not record.get("review")
                                    else {}),
                                 **({"review": {**record["review"], "by": record.get("review_by") or ""}}
                                    if record.get("review") else {}),
                                 **({"model": record.pop("switched_model")}
                                    if record.get("switched_model") and not record.get("review") else {}),
                                 **({"run": run[job.RUN_ID_ENV]} if run else {"branch": record.get("branch")})})
        if given:
            record["notes"] = []
        record.update(state="running", boot=self.boot, **launched.record())
        self._write(record)
        self.running[record["slug"]] = launched
        if not (record.get("review") or {}).get("replay"):
            self._tell("started", record)
        threading.Thread(target=self._wait, args=(record["slug"], launched), daemon=True).start()

    def _wait(self, slug: str, launched: Launched) -> None:
        code = self.launcher.wait(launched)
        self.servers.give_back(f"task {slug}")
        try:
            if not self._read(slug).get("repo"):
                self._answered(slug, code)
                return
        except TasksError:
            pass  # removed meanwhile
        result = self._result(slug)
        sandbox = None
        # Read before the lock is taken, as the result is: storage that hangs holds up this task alone.
        with contextlib.suppress(TasksError, IndexError):
            sandbox = _sandbox_line(self._output(slug), self._read(slug)["bursts"][-1])
        done_with, fix, review = None, False, None
        with self.lock:
            self.running.pop(slug, None)
            try:
                record = self._read(slug)
            except TasksError:
                record = None  # removed meanwhile
            if record is not None and record.get("review"):
                said = result.get("said") if isinstance(result.get("said"), dict) else None
                record["bursts"][-1].update(
                    ended=_now(), exit=code, said=said, metrics=result.get("metrics"), config=result.get("config"),
                    delegated=result.get("delegated"),
                    state="cancelled" if record.get("cancelling") else
                    "reviewed" if result.get("state") == "reviewed" else "failed")
                replayed = bool(record["review"].get("replay"))  # not this round's review: the loop is left alone
                fix = not replayed and record["bursts"][-1]["state"] != "cancelled" and \
                    self._after_review(record, record["bursts"][-1]["state"], said)
                self._reviewed(record)
                record.update(cancelling=False)
                record.pop("pid", None), record.pop("job", None)
                self._write(record)
                if not replayed:
                    self._tell("reviewed", {**record, "exit": code})
                record = None  # told: not as a burst of the task's
            elif record is not None:
                state = "cancelled" if record.get("cancelling") else _state(code, result)
                record["bursts"][-1].update(ended=_now(), exit=code, state=state, delegated=result.get("delegated"),
                                            metrics=result.get("metrics"), config=result.get("config"),
                                            fallback=result.get("fallback"), project=result.get("project"),
                                            egress=sandbox)
                if state in ("failed", "cancelled"):
                    _give_back(record)
                if isinstance(result.get("project"), dict):  # a project's milestone, its ticks, a plan change
                    criteria = (result.get("metrics") or {}).get("criteria")
                    record["project"] = {**result["project"], "criteria": criteria}
                if result.get("agent"):  # routed to a profile (harness/agents.py): that is what works on it
                    provider, _, model = str(result.get("model") or "").partition(" ")
                    record["uses"] = {"provider": provider, "model": model, "base_url": result.get("base_url") or "",
                                      "agent": result["agent"]}
                if result.get("pr") and result["pr"] != record.get("pr"):
                    record.update(pr_state="open", pr_checked=time.time())  # just opened
                record.update(state=state, pr=result.get("pr") or record.get("pr"), message=None, cancelling=False,
                              said=result.get("said") if isinstance(result.get("said"), dict) else None,
                              conflict=None, conflict_seen=None)  # pushed since: looked at afresh
                record.pop("pid", None), record.pop("job", None)
                kept = str(result.get("target") or "")
                if result.get("kept") and self._keepable(kept):
                    record["sandbox"] = kept
                elif record.get("sandbox") and state in FINISHED:
                    # Attached to an earlier burst's sandbox, which the harness leaves alone: release it here.
                    done_with, record["sandbox"] = record["sandbox"], None
                untouched = bool((record["said"] or {}).get("conflict"))  # a --fix-conflict no model had to run for
                if state == "pr" and record.get("auto_review") and not record.get("cancelling") and not untouched:
                    review = record["auto_review"]
                self._write(record)
        if done_with:
            self._release(slug, done_with)
        if record is not None:
            self._tell("ended", {**record, "exit": code})
        try:  # the review loop's next step
            if fix:
                print(f"tasks: {slug}: the reviewer asked for changes; carrying on (auto_review).", flush=True)
                self.resume(slug, fixing=True)
            elif review:
                print(f"tasks: {slug}: its PR is up; reviewing it (auto_review).", flush=True)
                self.review(slug, review, user=AUTO_REVIEW)
        except TasksError as err:  # merged, removed or continued meanwhile
            print(f"tasks: {slug}: {err}", flush=True)
        self.dispatch()

    def _result(self, slug: str, prefix: str = RESULT) -> dict[str, Any]:
        """What the task's last burst said it came to: {} when it printed no result, whatever the bursts before it
        in the same output said."""
        try:
            burst = (self._read(slug).get("bursts") or [{}])[-1]
        except TasksError:
            return {}  # removed meanwhile
        return _result(self._output(slug), prefix, start=int(burst.get("offset") or 0))

    def _answered(self, slug: str, code: int) -> None:
        """A question's burst ended: keep its answer, if it gave one."""
        result = self._result(slug, JOB_RESULT)
        with self.lock:
            self.running.pop(slug, None)
            try:
                record = self._read(slug)
            except TasksError:
                record = None
            if record is not None:
                burst = record["bursts"][-1]
                report = job.runs_dir(self.base, slug, ask.ROOT) / str(burst.get("run")) / "report.md"
                answer = report.read_text() if burst.get("run") and report.is_file() else None
                state = "cancelled" if record.get("cancelling") else "answered" if answer is not None else "failed"
                burst.update(ended=_now(), exit=code, state=state, answer=answer, reason=result.get("reason"),
                             delegated=result.get("delegated"), metrics=result.get("metrics"),
                             config=result.get("config"))
                if result.get("agent"):
                    provider, _, model = str(result.get("model") or "").partition(" ")
                    record["uses"] = {**record.get("uses", {}), "provider": provider, "model": model,
                                      "agent": result["agent"]}
                record.update(state=state, message=None, cancelling=False)
                record.pop("pid", None), record.pop("job", None)
                self._write(record)
                self._tell("ended", {**record, "exit": code})
        self.dispatch()

    def _keepable(self, kept: str) -> bool:
        """Whether a burst's kept sandbox is one to attach to and release: one of SANDBOX's shapes, and on a
        plain-host runner a directory the harness made there, under the runner's path (release removes it)."""
        if not SANDBOX.fullmatch(kept):
            return False
        args = shlex.split(kept)
        if "--runner-workdir" not in args:
            return True
        try:
            found = self._runner(args[1])
        except TasksError:
            return False
        parent, _, last = args[3].rstrip("/").rpartition("/")
        if found.kind != "ssh" or ".." in parent.split("/") or not RUN_DIR.fullmatch(last):
            return False
        return parent == found.path if found.path.startswith("/") else parent.endswith("/" + found.path)

    def _release(self, slug: str, sandbox: str) -> None:
        """Remove a kept sandbox (`harness ... release`), noting it in the task's output."""
        args = shlex.split(sandbox)
        on = args[args.index("--runner") + 1] if "--runner" in args else ""
        cfg = replace(self.base, runners=self._runner_entries(), runner=on) if on else self.base
        with open(self._output(slug), "ab") as output:
            output.write(f"\n=== releasing the kept sandbox ({sandbox}) ===\n".encode())
            output.flush()
            subprocess.run([sys.executable, "-m", "harness", *shlex.split(sandbox), "release"], cwd=REPO,
                           env=credentials.for_run(credentials.for_task(cfg), {"PYTHONUNBUFFERED": "1"}),
                           stdin=subprocess.DEVNULL, stdout=output,
                           stderr=subprocess.STDOUT, timeout=300, check=False)


def _state(code: int, result: dict[str, Any]) -> str:
    """What a burst ended in: its HARNESS_RESULT's terminal state, or failed when it has none."""
    state = result.get("state")
    if state in (*FINISHED, "push_failed", "waiting", "max_tokens"):
        return state
    return "failed"


def _result(output: Path, prefix: str = RESULT, *, start: int = 0) -> dict[str, Any]:
    """The last HARNESS_RESULT (or `prefix`) line in the output from `start` on, or {} if there is none."""
    try:
        text = _tail(output, start)
    except OSError:
        return {}
    for line in reversed(text.splitlines()):
        if line.startswith(prefix):
            try:
                return json.loads(line[len(prefix):])
            except ValueError:
                return {}
    return {}


def _review_engine(review: dict[str, Any]) -> str:
    """The engine a review runs on (_reviewer's): Strands for a profile, else Claude Code or Codex."""
    return "strands" if review.get("profile") else review.get("engine") or "claude-code"


def _replay_brief(raw: dict[str, Any]) -> dict[str, Any]:
    """A replay's own brief and limits, checked: instructions, exclude, max_minutes, max_calls (those given)."""
    given: dict[str, Any] = {}
    instructions = raw.get("instructions") or ""
    if not isinstance(instructions, str) or len(instructions) > INSTRUCTIONS_CHARS:
        raise TasksError(f"instructions are text, at most {INSTRUCTIONS_CHARS} characters.")
    if instructions.strip():
        given["instructions"] = instructions.strip()
    exclude = raw.get("exclude") or []
    if not isinstance(exclude, list) or len(exclude) > EXCLUDED or not all(
            isinstance(path, str) and path.strip() and len(path) <= 200 and "\n" not in path
            and not path.strip().startswith(":") for path in exclude):
        raise TasksError(f"exclude is a list of paths (git glob pathspecs, such as docs/vendor/ or **/*.png), "
                         f"at most {EXCLUDED}.")
    if exclude:
        given["exclude"] = [path.strip() for path in exclude]
    for name, most in (("max_minutes", REPLAY_MINUTES), ("max_calls", REPLAY_CALLS)):
        value = raw.get(name)
        if value in (None, ""):
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= most:
            raise TasksError(f"{name} is a whole number from 1 to {most}.")
        given[name] = value
    return given


def _hosts(raw: Any) -> list[str]:
    """Allowlist entries as given (a list, or a string of them separated by commas or spaces), checked."""
    entries = re.split(r"[,\s]+", raw) if isinstance(raw, str) else raw or []
    if not isinstance(entries, list):
        raise TasksError("allow is a list of hosts (host, host:port or *.domain).")
    found = []
    for entry in (str(e).strip().lower() for e in entries):
        if not entry:
            continue
        if not egress.HOST.fullmatch(entry):
            raise TasksError(f"{entry!r} is not a host to allow: host, host:port or *.domain.")
        found.append(entry)
    return list(dict.fromkeys(found))


def _sandbox_line(output: Path, burst: dict[str, Any]) -> dict[str, Any] | None:
    """A burst's HARNESS_SANDBOX: which sandbox the gateway knows it by, its mode, and where its events are
    kept once it ends. None before it has one (still starting), or for a burst with no shared gateway."""
    if burst.get("egress"):
        return dict(burst["egress"])
    try:
        with open(output, "rb") as handle:
            handle.seek(int(burst.get("offset") or 0))
            text = handle.read().decode(errors="replace")
    except OSError:
        return None
    found = None
    for line in text.splitlines():
        if line.startswith(SANDBOX_LINE):
            try:
                found = json.loads(line[len(SANDBOX_LINE):])
            except ValueError:
                continue
    return found if isinstance(found, dict) and found.get("claim") else None


def attention(record: dict[str, Any]) -> dict[str, str] | None:
    """What the task needs from a person now, if anything: {"why", "text"}, for a controller, the page and Slack.
    `why`: question, review_stopped, conflict (its PR can't be merged as the base is now), failed, abandoned, push_failed, plan_limit, paused, roadmap_changed,
    checkpoint, approved, pr (no review loop: the PR is yours to review), or merged (the next round waits for you).
    None while it runs or is queued, or when nothing is waiting on a person."""
    state = str(record.get("state") or "")
    said = record.get("said") if isinstance(record.get("said"), dict) else {}
    loop = record.get("review_status") or {}
    found = record.get("project") if isinstance(record.get("project"), dict) else {}
    if state in ("queued", "running", "cancelled", "answered", ""):
        return None
    if state == "waiting" or said.get("questions"):
        asks = said.get("asks") or [said.get("questions") or "(no detail)"]
        return {"why": "question", "text": " / ".join(str(ask) for ask in asks)}
    if state in ("failed", "interrupted", "max_tokens"):
        return {"why": "failed", "text": str(said.get("reason") or f"the burst ended {state}")}
    if state in ("abandoned", "push_failed"):
        return {"why": state, "text": str(said.get("reason") or "")}
    if state == "paused":
        if isinstance(limit := said.get("plan_limit"), dict):
            return {"why": "plan_limit", "text": f"Claude's plan limit ({limit.get('window')}); it resets at "
                                                 f"{limit.get('resets') or 'an unknown time'}"}
        return {"why": "paused", "text": str(said.get("next_step") or said.get("summary") or "")}
    if state == "merged":
        if record.get("auto_continue") and not _roadmap_changed(record):
            return None
        return {"why": "roadmap_changed" if _roadmap_changed(record) else "merged",
                "text": "the next round waits for you to continue it"}
    if state == "pushed_no_pr":
        return {"why": "pushed_no_pr", "text": "pushed, but no PR was opened"}
    if state != "pr" or record.get("pr_state") in ("merged", "closed"):
        return None
    if loop.get("stopped"):
        return {"why": "review_stopped", "text": str(loop["stopped"])}
    if record.get("conflict") and not _fixes_conflict(record):
        tried = int(record.get("conflict_fixes") or 0)
        return {"why": "conflict", "text": f"the PR conflicts with {record.get('base_branch') or 'its base'}"
                + (f", still after {tried} burst(s) to fix it" if tried else "") + ": continue the task to resolve it"}
    if found.get("plan_change") == "roadmap":
        return {"why": "roadmap_changed", "text": "the PR changes the roadmap: review the plan changes at its top"}
    if found.get("checkpoint"):
        return {"why": "checkpoint", "text": str(found["checkpoint"])}
    if loop.get("verdict") == "approve":
        return {"why": "approved", "text": "approved" + (" as a comment, which counts for nothing in the branch "
                                                         "rules" if loop.get("approved_as_comment") else "")
                + ": yours to merge"}
    if record.get("auto_review"):
        return None  # its review comes next, by itself
    return {"why": "pr", "text": "the PR is yours to review and merge"}


def _fixes_conflict(record: dict[str, Any]) -> bool:
    """Whether a conflict of the task's PR is fixed by itself: it opted in, and has bursts left for it."""
    return bool(record.get("fix_conflicts")) and int(record.get("conflict_fixes") or 0) < CONFLICT_FIXES


def _roadmap_changed(record: dict[str, Any]) -> bool:
    """The round changed a project's roadmap (harness project.plan_change): a person continues it, not auto_continue."""
    return (record.get("project") or {}).get("plan_change") == "roadmap"


# A credential's name, as Settings keeps it.
CREDENTIAL = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# Credentials that are never a forge's token: a task naming one would send it to the forge.
NOT_GIT = frozenset((*credentials.MODEL, *credentials.GATEWAY, *credentials.SLACK))


def _credential(raw: dict[str, Any], key: str, url: str | None) -> str:
    """A task's git_credential or reviewer_credential: the name of a credential that has a value, or ""."""
    name = str(raw.get(key) or "").strip()
    if not name:
        return ""
    if url is None:
        raise TasksError(f"{key} is for a task with a repo: a question clones nothing.")
    if not CREDENTIAL.fullmatch(name) or not credentials.is_secret(name) or name in NOT_GIT:
        raise TasksError(f"{key}: {name!r} is not the name of a forge token's credential (such as PROJ_A_TOKEN).")
    if not credentials.get(name):
        raise TasksError(f"{key}: {name} has no value. Set it in Settings, Credentials, first.")
    return name


def without_forges(cfg: HarnessConfig, values: dict[str, str]) -> dict[str, str]:
    """`values` with every forge's token taken out."""
    every = set(credentials.GIT) | {var for found in forge.forges(cfg)
                                    for var in (*found.token_vars, *found.reviewer_vars)}
    return {name: value for name, value in values.items() if name not in every}


def own_forge(cfg: HarnessConfig, repo: str, values: dict[str, str], git_credential: str = "",
              reviewer_credential: str = "") -> dict[str, str]:
    """`values` with every forge's token taken out except the repo's own forge's. The token (and the reviewer's)
    is taken from git_credential (reviewer_credential) when given, and is left out when that has no value,
    rather than falling back to the forge's own."""
    home = forge.for_url(cfg, repo)
    own = (set(home.token_vars) | set(home.reviewer_vars)) if home else set()
    kept = without_forges(cfg, values) | {name: value for name, value in values.items() if name in own}
    if home is not None:
        for chosen, names in ((git_credential, home.token_vars), (reviewer_credential, home.reviewer_vars)):
            if chosen:
                for name in names:
                    kept.pop(name, None)
                if value := credentials.get(chosen):
                    kept[names[0]] = value
    return kept


def _token(record: dict[str, Any]) -> dict[str, Any]:
    """The limited token a task was made with: its id, name and max_tasks, or {}."""
    return record.get("token") or {}


def _for_token(token: dict[str, Any] | None) -> dict[str, Any] | None:
    """What a task keeps of a limited token: enough to know it by, and to count its bursts."""
    return {"id": token["id"], "name": token["name"], "max_tasks": token["limits"]["max_tasks"]} if token else None


def _counted(record: dict[str, Any]) -> dict[str, Any]:
    """The limited token whose max_tasks a task's bursts count for: the one it was last continued with, or the one
    it was made with; or {}."""
    return record.get("continued_with") or _token(record)


def _access(record: dict[str, Any], token: dict[str, Any]) -> str:
    """TaskRunner.access, of a record."""
    if _token(record).get("id") == token["id"]:
        return "own"
    limits = token["limits"]
    named = {same_repo(repo) for repo in limits["repos"]} if limits.get("repo_tasks") is True else set()
    return "repo" if record.get("repo") and same_repo(record["repo"]) in named else ""


def _notes_for_burst(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The waiting notes the burst about to start is given: none for a review, or one for a conflict alone (in which
    no model may run)."""
    return [] if record.get("review") or record.get("by_conflict") else list(record.get("notes") or [])


def _give_back(record: dict[str, Any]) -> None:
    """The last burst's notes wait again: it failed or was cut short, perhaps before it read them."""
    record["notes"] = [*(record["bursts"][-1].get("notes") or []), *(record.get("notes") or [])]


def _summary(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record.get(key) for key in (
        "slug", "repo", "prompt", "engine", "provider", "base_url", "model", "profile", "context_window", "settings", "uses", "delegate_to", "mcp", "base_branch", "git_credential", "reviewer_credential", "draft", "auto_continue", "fix_conflicts", "conflict", "auto_review", "review_status", "keep_conversation", "setup", "side", "project", "branch", "created", "created_by",
        "state", "pr", "pr_state", "rounds", "message", "restarts", "notes", "sandbox", "said", "server_wait", "egress",
        "allow", "runner", "pool", "notify")} | {"from_slack": bool(record.get("slack")), "told": bool(record.get("dm")),
        "bursts": len(record.get("bursts", [])), "last_burst": (record.get("bursts") or [None])[-1],
        "attention": attention(record)}


def _now() -> str:
    return _iso(datetime.now(UTC))
