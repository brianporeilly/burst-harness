"""python -m orchestrator [--port 8700]: the orchestrator, on this machine only
unless told otherwise.

Sessions run on this machine's podman (docker with HARNESS_TARGET=docker), or,
with target = agent-sandbox in the configuration (HARNESS_TARGET and the rest
of a cluster session's settings: README "On a cluster"), on that cluster,
behind its shared gateway.

Credentials it can hand to sessions come from its own environment, as for the
harness: HARNESS_GIT_TOKEN (or GH_TOKEN), ANTHROPIC_API_KEY,
CLAUDE_CODE_OAUTH_TOKEN. Your ~/.config/burst-harness/config.toml supplies the
defaults (model, images, egress_allow).

--jobs DIR (repeatable, or ORCHESTRATOR_JOBS, separated by ":") adds jobs: a
job's directory, or one whose subdirectories are jobs. Their runs get the same
environment, so a job's secrets (GITHUB_TOKEN, ...) are set here too.

Jobs also come from git repos (sources.py): ORCHESTRATOR_JOB_REPOS, entries
of [NAME=]URL[#BRANCH[:FOLDER]], and those saved in the Settings tab, read with
JOBS_GIT_TOKEN and synced every ORCHESTRATOR_JOB_SYNC seconds (default 300).

--schedule (or ORCHESTRATOR_SCHEDULE=1) also runs each job whose trigger is a
cron schedule when it is due, in --timezone (ORCHESTRATOR_TIMEZONE; by default
this machine's). A time missed by up to --catch-up (ORCHESTRATOR_CATCH_UP,
default 1h) is run late, once; one missed for longer is skipped. With
--start-paused (ORCHESTRATOR_START_PAUSED=1), a job starts paused until it is
resumed in the Jobs tab. See jobs.py.

Runs that call a llama.cpp server take turns on it, across jobs and tasks. With
--wait-for-idle-servers (ORCHESTRATOR_WAIT_FOR_IDLE_SERVERS=1), one also waits
while the server's /health says it is busy with someone else's. A run that names
its model (model_id) waits while the server serves another. See servers.py.

Webhooks (hooks.py): a forge posts to /hooks/NAME (github, or a forge of HARNESS_FORGES), signed with
<NAME>_WEBHOOK_SECRET, when a PR closes or a branch is pushed, and the task or job repo it concerns is looked
at then rather than at the next poll. ORCHESTRATOR_HOOKS_PORT also listens on a port that answers /hooks/ and
nothing else, for a forge that may reach the orchestrator directly (inside a cluster) but must not reach the
rest of it.

On a cluster, the warm pools' idle sandboxes that are out of date with their template (an image bump) are
replaced every ORCHESTRATOR_RECYCLE seconds (default 300, 0 for never). See recycle.py.

Tasks (tasks.py): a repo and a prompt, worked on in a sandbox until there is a
PR, with this orchestrator's credentials and target (podman or docker here,
never this machine itself). --task-limit (ORCHESTRATOR_TASK_LIMIT, default 1)
of them run at once, the rest queued; --task-ttl (ORCHESTRATOR_TASK_TTL,
default 4h) is how long a burst's sandbox claim lives on a cluster. --no-tasks
turns them off.

Settings (settings.py, the Settings tab): credentials set in the page, used
in place of the environment's, kept encrypted with ORCHESTRATOR_SECRETS_KEY (or
a key it makes in the state directory). And the profiles (profiles.py) a
task's lead may hand work to, with who new tasks hand work to by default.

Slack (slack.py): with SLACK_APP_TOKEN and SLACK_BOT_TOKEN (set in Settings, or
here), tasks are started from Slack messages and reported in their threads,
for the Slack users in --slack-user (ORCHESTRATOR_SLACK_USERS: IDs such as
U012ABC). Without the tokens it does nothing.

API tokens (tokens.py, made in the Settings tab) let scripts, other machines and
bots use the Tasks API: `Authorization: Bearer orch_...`. --listen 0.0.0.0
with no --user-header serves the browser to this machine alone and the Tasks
API to anyone with a token. That is plain HTTP, so only on a network you
trust (or put TLS in front).

Behind a proxy that signs people in (in a cluster): --listen 0.0.0.0 to take
connections from it, --host NAME (repeatable) for the name it is reached by,
and --user-header HEADER for the header the proxy sets to who signed in;
requests without it are refused. Only with a network policy that lets nothing
else reach it: see app.py.
"""

from __future__ import annotations

import argparse
import os
import socket
from datetime import UTC, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import uvicorn

from harness.config import HarnessConfig
from harness.session import SessionError, seconds

from .app import create_app
from .backend import ClusterBackend, PodmanBackend
from .jobs import JobRunner
from .launch import Jobs, LaunchError
from .mcp_servers import McpServerStore
from .runners import RunnerStore, RunnersError
from .profiles import ProfileStore
from .keeper import Keeper
from .hooks import PORT_ENV as HOOKS_PORT_ENV, Hooks
from .recycle import ENV as RECYCLE_ENV, INTERVAL as RECYCLE_INTERVAL, Recycler
from .task_settings import TaskSettings
from .settings import CredentialStore, SettingsError, load_key, orchestrator_dir
from .slack import USERS_ENV, SlackBot, users_from
from .tasks import TaskRunner
from .servers import ModelServers
from .sources import ENV as SOURCES_ENV, INTERVAL as SYNC_INTERVAL, JobSources, SourcesError, parse as parse_sources
from .tokens import TokenStore
from .version import line as version_line


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m orchestrator", description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=8700)
    parser.add_argument("--listen", default="127.0.0.1", metavar="ADDRESS",
                        help="Where to take connections (default 127.0.0.1). Beyond this machine, without --user-header, others need an API token.")
    parser.add_argument("--host", action="append", default=[], metavar="NAME",
                        help="A name it is reached by, besides this machine's. Repeatable.")
    parser.add_argument("--user-header", default="", metavar="HEADER",
                        help="The header a signing-in proxy sets to who signed in; requests without it are refused.")
    parser.add_argument("--jobs", action="append", default=[], metavar="DIR",
                        help="A job's directory, or one of job directories. Repeatable.")
    parser.add_argument("--schedule", action="store_true", default=_flag("ORCHESTRATOR_SCHEDULE"),
                        help="Run jobs with a cron trigger when they are due.")
    parser.add_argument("--timezone", default=os.environ.get("ORCHESTRATOR_TIMEZONE", ""), metavar="ZONE",
                        help="The schedules' timezone, such as America/Anchorage (default: this machine's).")
    parser.add_argument("--catch-up", default=os.environ.get("ORCHESTRATOR_CATCH_UP", "1h"), metavar="DURATION",
                        help="How late a missed time is still run (default 1h).")
    parser.add_argument("--start-paused", action="store_true", default=_flag("ORCHESTRATOR_START_PAUSED"),
                        help="A job starts paused until it is resumed.")
    parser.add_argument("--wait-for-idle-servers", action="store_true",
                        default=_flag("ORCHESTRATOR_WAIT_FOR_IDLE_SERVERS"),
                        help="A run also waits while its llama.cpp server is busy with someone else's requests.")
    parser.add_argument("--tasks", action=argparse.BooleanOptionalAction, default=not _flag("ORCHESTRATOR_NO_TASKS"),
                        help="Take tasks: a repo and a prompt, worked on until there is a PR (default on).")
    parser.add_argument("--task-limit", type=int, default=int(os.environ.get("ORCHESTRATOR_TASK_LIMIT") or 1),
                        metavar="N", help="How many tasks run at once; the rest wait (default 1).")
    parser.add_argument("--task-ttl", default=os.environ.get("ORCHESTRATOR_TASK_TTL", "4h"), metavar="DURATION",
                        help="How long a task's sandbox claim lives, on a cluster (default 4h).")
    parser.add_argument("--bursts", choices=("subprocess", "job"),
                        default=os.environ.get("ORCHESTRATOR_BURSTS", "").strip() or "subprocess",
                        help="How a task's bursts and a job's runs run: subprocesses of this orchestrator (default), "
                             "or on a cluster Kubernetes Jobs of their own (ORCHESTRATOR_BURST_*; docs/burst-jobs.md).")
    parser.add_argument("--slack-user", action="append", default=[], metavar="ID",
                        help="A Slack user ID that may start tasks from Slack. Repeatable.")
    args = parser.parse_args()
    local_browser = args.listen not in ("127.0.0.1", "localhost", "::1") and not args.user_header
    try:
        zone = ZoneInfo(args.timezone) if args.timezone else _local_zone()
        catch_up = timedelta(seconds=seconds(args.catch_up))
        task_ttl = seconds(args.task_ttl)
    except (ZoneInfoNotFoundError, ValueError, SessionError) as err:
        parser.error(f"--timezone / --catch-up / --task-ttl: {err}")
    base = HarnessConfig.load(None, {})
    directories = [*args.jobs, *filter(None, os.environ.get("ORCHESTRATOR_JOBS", "").split(os.pathsep))]
    launcher = None
    if args.bursts == "job":
        try:
            launcher = Jobs.from_env(base, args.port)
        except LaunchError as err:
            parser.error(f"--bursts job: {err}")
    state = orchestrator_dir(base)
    # Before anything that runs: tasks recovered and jobs scheduled read credentials from here.
    try:
        key, key_note = load_key(state)
        settings = CredentialStore(state / "credentials.enc", key)
    except SettingsError as err:
        parser.error(str(err))
    profiles = ProfileStore(state / "profiles.json", base)
    mcp_servers = McpServerStore(state / "mcp.json", base)
    task_settings = TaskSettings(state / "task-settings.json", base, profiles.profiles)
    try:  # before jobs and tasks: it sets HARNESS_RUNNERS, which what they run reads
        runners = RunnerStore(state / "runners.json", base)
    except RunnersError as err:
        parser.error(str(err))
    try:
        sources = JobSources(state / "sources", state / "job-sources.json",
                             parse_sources(os.environ.get(SOURCES_ENV, "")),
                             interval=int(os.environ.get("ORCHESTRATOR_JOB_SYNC") or SYNC_INTERVAL))
    except (SourcesError, ValueError) as err:
        parser.error(f"{SOURCES_ENV} / ORCHESTRATOR_JOB_SYNC: {err}")
    # Our own llama.cpp servers, one run at a time across jobs and tasks (servers.py).
    servers = ModelServers(wait_for_idle=args.wait_for_idle_servers)
    # Always on: a repo of jobs can be added in Settings at any time.
    jobs = JobRunner([Path(d) for d in directories], schedule=args.schedule, zone=zone, catch_up=catch_up,
                     start_paused=args.start_paused, launcher=launcher, servers=servers, sources=sources)
    backend = ClusterBackend(base) if base.target == "agent-sandbox" else PodmanBackend(base)
    try:
        recycle_every = int(os.environ.get(RECYCLE_ENV) or RECYCLE_INTERVAL)
    except ValueError:
        parser.error(f"{RECYCLE_ENV} is a number of seconds (0 for never).")
    if backend.name == "agent-sandbox" and recycle_every > 0 and (base.pool or base.root_pool or base.task_pools):
        # After an image bump, the warm pools' idle sandboxes are replaced from their templates (recycle.py).
        print(f"Warm pools kept on their templates: every {recycle_every}s ({RECYCLE_ENV})")
        Recycler(base, recycle_every).start()
    if isinstance(backend, ClusterBackend):
        Keeper(backend).start()
    where = f"sessions in {base.namespace} on the cluster" if backend.name == "agent-sandbox" else f"sessions on {backend.name}"
    if args.user_header:
        names = ", ".join(args.host) or "this machine"
        print(f"Orchestrator {version_line()} on {args.listen}:{args.port} for {names}, signed in by {args.user_header}, {where}")
    elif local_browser:
        print(f"Orchestrator {version_line()} on {args.listen}:{args.port}: the browser from this machine only "
              f"(http://127.0.0.1:{args.port}/), the Tasks API from anywhere with a token (plain HTTP), {where}")
    else:
        print(f"Orchestrator {version_line()} on http://127.0.0.1:{args.port}/ (this machine only), {where}")
    print(f"Credentials set in Settings: {state / 'credentials.enc'}, {key_note}")
    print("llama.cpp servers: one run at a time" + (", once idle" if servers.wait_for_idle else ""))
    if jobs:
        froms = [*(str(d) for d in jobs.directories), *(f"repo {name}" for name in sources.sources())]
        print(f"Jobs from {', '.join(froms) or 'nowhere yet (Settings, Job repos)'}: "
              f"{', '.join(jobs.discover()) or 'none found'}" + (f", runs {launcher.describe()}" if launcher else ""))
        sources.start()
        if jobs.schedule:
            print(f"Scheduled in {zone}, missed times run up to {args.catch_up} late"
                  + (", new jobs paused" if args.start_paused else ""))
        try:
            followed = jobs.recover()  # before the schedule: a run still under way is not started again
        except LaunchError as err:
            raise SystemExit(f"jobs: could not look at the runs left under way: {err}") from err
        for line in followed:
            print(f"jobs: {line}")
        jobs.start()
    tasks = TaskRunner(base, limit=args.task_limit, claim_ttl=task_ttl, launcher=launcher,
                       records=state / "tasks", profiles=profiles, servers=servers,
                       mcp_servers=mcp_servers, settings=task_settings, runners=runners) if args.tasks else None
    if tasks:
        print(f"Tasks in {tasks.root}, {tasks.limit} at a time" + (f", bursts {launcher.describe()}" if launcher else ""))
        try:
            recovered = tasks.recover()
        except LaunchError as err:
            # Not taken for bursts that are gone: starting them again beside ones still running would be worse.
            raise SystemExit(f"tasks: could not look at the bursts left running: {err}") from err
        for line in recovered:
            print(f"tasks: {line}")
        servers.on_release.append(tasks.dispatch)  # a job's run ending frees a server a task may wait for
        tasks.dispatch()
        tasks.start()
    slack = SlackBot(tasks, users_from(" ".join([*args.slack_user, os.environ.get(USERS_ENV, "")])),
                     jobs=jobs) if tasks or jobs else None
    if slack:
        slack.start()
    tokens = TokenStore(state / "tokens.json")
    try:
        hooks_port = int(os.environ.get(HOOKS_PORT_ENV) or 0)
    except ValueError:
        parser.error(f"{HOOKS_PORT_ENV} is a port number.")
    if hooks_port == args.port:
        parser.error(f"{HOOKS_PORT_ENV} is a port of its own, not --port's.")
    hooks = Hooks(base, tasks=tasks, sources=sources, port=hooks_port)
    print("Webhooks at /hooks/NAME" + (f", and on port {hooks_port} alone ({HOOKS_PORT_ENV})" if hooks_port else "")
          + ": " + ", ".join(f"{row['name']} ({'signed' if row['secret_set'] else 'off until its secret is set'})"
                             for row in hooks.listing()["forges"]))
    app = create_app(backend, jobs, tasks=tasks, tokens=tokens, settings=settings, profiles=profiles,
                     mcp_servers=mcp_servers, task_settings=task_settings, runners=runners, hooks=hooks, slack=slack,
                     hosts=tuple(args.host),
                     user_header=args.user_header, local_browser=local_browser)
    if not hooks_port:
        uvicorn.run(app, host=args.listen, port=args.port, log_level="warning")
        return
    # One server, two sockets: the app tells them apart by the port a request came in on (app.py's guard).
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    server.run(sockets=[_bind(args.listen, args.port), _bind(args.listen, hooks_port)])


def _bind(host: str, port: int) -> socket.socket:
    family, kind, proto, _, address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                                         flags=socket.AI_PASSIVE)[0]
    sock = socket.socket(family, kind, proto)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(address)
    sock.set_inheritable(True)
    return sock


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _local_zone() -> tzinfo:
    """This machine's timezone, with its summer time: TZ, or /etc/localtime, or UTC."""
    if name := os.environ.get("TZ", "").lstrip(":"):
        return ZoneInfo(name)
    try:
        with open("/etc/localtime", "rb") as handle:
            return ZoneInfo.from_file(handle, key="localtime")
    except OSError:
        return UTC


if __name__ == "__main__":
    main()
