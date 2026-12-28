"""The orchestrator's web app: create, list, start, stop and remove sessions,
watch what their gateways see, and approve what they refused.

It has no login of its own. Run on a laptop, two things stand in for one:

* It refuses requests whose Host is not this machine, so a web page cannot
  reach it by pointing a name of its own at 127.0.0.1 (DNS rebinding).
* Anything that changes something needs the `X-Orchestrator: 1` header. A page
  on another site cannot send a custom header here without a CORS preflight,
  which this app never answers, so it cannot drive the API from your browser.

In a cluster it sits behind a proxy that signs people in (Envoy Gateway's
OIDC, in home-ops): `hosts` adds the name it is reached by to the Host check,
and `user_header` names the header the proxy sets to who signed in. A request
without that header is refused, and the header is only as good as the network
policy that lets nothing but the proxy reach this app.

Scripts, other machines and bots use an API token instead (tokens.py), which
reaches /api/tasks only: never the Settings (settings.py, profiles.py), where
credentials and the profiles tasks hand work to are set. With `local_browser` (listening beyond this machine
with no signing-in proxy), the browser's way in is for this machine alone, and
anyone else needs a token.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from harness import codex_auth, containers, credentials, egress, git, mcp, session
from harness.config import HarnessConfig
from harness.exec_target import ExecError

from . import model_list
from .backend import Backend, SessionSpec, SpecError, check_model, probe, task_providers
from .jobs import JobRunner, JobsError
from .launch import HANDOFF_PATH, LaunchError
from .hooks import PATH as HOOKS_PATH, HookError, Hooks
from .mcp_servers import McpServersError, McpServerStore
from .runners import RunnersError, RunnerStore
from .sources import SourcesError
from .profiles import ProfilesError, ProfileStore
from .task_settings import TaskSettings, TaskSettingsError
from .settings import CredentialStore, SettingsError
from .slack import SlackBot
from .tasks import TaskRunner, TasksError
from .tokens import OWN_ONLY, TokenError, TokenStore, limited_task, limits_from, reaches, user_of
from .version import about

STATIC = Path(__file__).parent / "static"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
CHANGE_HEADER = "x-orchestrator"
# What the harness raises for something the user can fix: shown to them, not a 500.
USER_ERRORS = (LaunchError, SpecError, session.SessionError, codex_auth.CodexAuthError, egress.EgressError,
               containers.ContainerError, git.GitError, ExecError,
               JobsError, TasksError, TokenError, SettingsError, ProfilesError, McpServersError,
               SourcesError, TaskSettingsError, RunnersError)
LOOPBACK = ("127.0.0.1", "::1")


def create_app(backend: Backend, jobs: JobRunner | None = None, *, tasks: TaskRunner | None = None,
               tokens: TokenStore | None = None, settings: CredentialStore | None = None,
               profiles: ProfileStore | None = None, mcp_servers: McpServerStore | None = None,
               task_settings: TaskSettings | None = None, runners: RunnerStore | None = None,
               hooks: Hooks | None = None, slack: SlackBot | None = None,
               hosts: tuple[str, ...] = (), user_header: str = "", local_browser: bool = False) -> FastAPI:
    app = FastAPI(title="burst orchestrator", docs_url=None, redoc_url=None, openapi_url=None)
    allowed = {*LOCAL_HOSTS, *(host.lower() for host in hosts)}
    codex_flows = codex_auth.LoginFlows()

    def codex_config() -> Any:
        """The orchestrator's harness config: a real backend has it, a test's may not."""
        return getattr(backend, "base", None) or HarnessConfig.load(None, {})

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Any:
        port = (request.scope.get("server") or ("", 0))[1]
        if hooks is not None and hooks.port and port == hooks.port and not request.url.path.startswith(HOOKS_PATH):
            # The port a forge inside the cluster reaches (hooks.py): webhooks, and nothing else.
            return JSONResponse({"error": "This port answers webhooks (/hooks/NAME) only."}, status_code=404)
        if request.url.path.startswith(HOOKS_PATH) and request.method == "POST":
            return await call_next(request)  # a forge: the delivery's signature is checked there
        if request.url.path == HANDOFF_PATH:
            return await call_next(request)  # a burst's pod, by its address: its one-time token is checked there
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            record = tokens.check(presented) if tokens is not None else None
            if record is None:
                return JSONResponse({"error": "That token is not valid (revoked, or mistyped)."}, status_code=401)
            path = request.url.path
            if path != "/api/tasks" and not path.startswith("/api/tasks/") and path != "/version":
                return JSONResponse({"error": "A token reaches /api/tasks (and /version) only."}, status_code=403)
            request.state.user, request.state.token = user_of(record), True
            request.state.limited = record if record.get("limits") else None
            if request.state.limited:
                may, slug = reaches(request.method, request.scope["path"])
                if not may:
                    return JSONResponse({"error": "This token is limited: it can create tasks, and read, continue, "
                                         "leave notes for and cancel its own."}, status_code=403)
                access = await run_in_threadpool(tasks.access, slug, record) if slug and tasks is not None else ""
                if slug and not access:
                    # The same for another's task as for none, so it can't find out which there are.
                    return JSONResponse({"error": f"No task named {slug!r} made with this token."}, status_code=404)
                if access == "repo" and OWN_ONLY.fullmatch(request.scope["path"]):
                    return JSONResponse({"error": f"{slug} was not made with this token, which can stop only its own "
                                         "tasks."}, status_code=403)
                request.state.own = access == "own"
            return await call_next(request)
        if local_browser and (request.client is None or request.client.host not in LOOPBACK):
            return JSONResponse({"error": "From another machine, use an API token (Authorization: Bearer ...)."},
                                status_code=401)
        request.state.user = request.headers.get(user_header, "").strip() if user_header else ""
        request.state.token, request.state.limited = False, None
        host = request.headers.get("host", "").rsplit(":", 1)[0] if not request.headers.get("host", "").startswith("[") \
            else request.headers.get("host", "").split("]")[0] + "]"
        if host.lower() not in allowed:
            return JSONResponse({"error": f"This orchestrator does not answer to {host or 'no host'}."}, status_code=403)
        if user_header and not request.headers.get(user_header, "").strip():
            return JSONResponse({"error": "Not signed in."}, status_code=401)
        if request.method not in ("GET", "HEAD") and request.headers.get(CHANGE_HEADER) != "1":
            return JSONResponse({"error": f"Missing the {CHANGE_HEADER} header."}, status_code=403)
        return await call_next(request)

    async def user_error(request: Request, err: Exception) -> JSONResponse:
        return JSONResponse({"error": str(err)}, status_code=400)

    for kind in USER_ERRORS:
        app.add_exception_handler(kind, user_error)

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/version")
    def version() -> dict[str, Any]:
        return about()

    @app.get("/api/info")
    def info(request: Request) -> dict[str, Any]:
        return {**backend.info(), "user": request.state.user, "slack": slack.status if slack else None,
                "version": about()}

    @app.get("/api/sessions")
    def sessions() -> list[dict[str, Any]]:
        return backend.sessions()

    @app.post("/api/sessions", status_code=202)
    async def create(request: Request) -> dict[str, str]:
        try:
            raw = await request.json()
        except ValueError as err:
            raise HTTPException(400, "The body must be JSON.") from err
        if not isinstance(raw, dict):
            raise HTTPException(400, "The body must be a JSON object.")
        if mcp_servers is not None:  # the servers named, or Settings' defaults, as NAME=URL
            raw = {**raw, "mcp": list(mcp_servers.choose(raw.get("mcp")))}
        spec = SessionSpec.parse(raw)
        await run_in_threadpool(backend.create, spec)
        return {"name": spec.name, "status": "starting"}

    @app.post("/api/sessions/{name}/start", status_code=202)
    def start(name: str) -> dict[str, str]:
        backend.start(name)
        return {"name": name, "status": "starting"}

    @app.post("/api/sessions/{name}/stop")
    def stop(name: str) -> dict[str, str]:
        return {"message": backend.stop(name)}

    @app.delete("/api/sessions/{name}")
    def remove(name: str) -> dict[str, str]:
        return {"message": backend.remove(name)}

    @app.get("/api/sessions/{name}/pending")
    def pending(name: str) -> list[dict[str, Any]]:
        return backend.pending(name)

    @app.post("/api/approve")
    async def approve(request: Request) -> dict[str, str]:
        raw = await request.json()
        if not isinstance(raw, dict) or not raw.get("id"):
            raise HTTPException(400, "Say which refusal: {\"id\": ..., \"scope\": ...}.")
        return {"message": await run_in_threadpool(backend.approve, str(raw["id"]), str(raw.get("scope") or "session"))}

    @app.get("/api/sessions/{name}/events")
    async def events(name: str) -> StreamingResponse:
        session.container_name(name)  # checks the name before it reaches a command line

        async def stream() -> Any:
            async for line in backend.events(name):
                yield f"data: {json.dumps(json.loads(line))}\n\n"
            yield "event: end\ndata: {}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    # --- jobs ---

    def runner() -> JobRunner:
        if jobs is None:
            raise JobsError("Jobs are not on in this orchestrator.")
        return jobs

    @app.get("/api/jobs")
    def list_jobs() -> dict[str, Any]:
        if jobs is None:
            return {"directories": [], "sources": [], "jobs": [], "waiting": []}
        return {"directories": [str(d) for d in jobs.directories], "jobs": jobs.jobs(),
                "sources": list(jobs.sources.sources()) if jobs.sources else [],
                "waiting": jobs.sources.waiting() if jobs.sources else [],
                "schedule": {"on": jobs.schedule, "timezone": str(jobs.zone)}}

    @app.get("/api/jobs/{name}")
    def job_detail(name: str) -> dict[str, Any]:
        return runner().job(name)

    @app.post("/api/jobs/{name}/run", status_code=202)
    def run_job(name: str) -> dict[str, str]:
        return {"name": name, "run": runner().run(name)}

    @app.post("/api/jobs/{name}/pause")
    def pause_job(name: str) -> dict[str, Any]:
        runner().pause(name, True)
        return {"name": name, "paused": True}

    @app.post("/api/jobs/{name}/resume")
    def resume_job(name: str) -> dict[str, Any]:
        runner().pause(name, False)
        return {"name": name, "paused": False}

    @app.get("/api/jobs/{name}/runs/{run_id}")
    def run_detail(name: str, run_id: str) -> dict[str, Any]:
        return runner().run_detail(name, run_id)

    @app.get("/api/jobs/{name}/plans/{run_id}")
    def plan_detail(name: str, run_id: str) -> dict[str, Any]:
        return runner().plan(name, run_id)

    @app.post("/api/jobs/{name}/plans/{run_id}/decide")
    async def decide_plan(name: str, run_id: str, request: Request) -> dict[str, Any]:
        """{"decisions": {"ITEM": "approve" | "reject", "*": ... for all that are left}}. When it leaves every
        item decided with something approved, the apply run starts (the plan's apply_run)."""
        decisions = (await body(request)).get("decisions")
        return await run_in_threadpool(runner().decide, name, run_id, decisions, by=request.state.user or "page")

    @app.post("/api/jobs/{name}/plans/{run_id}/apply", status_code=202)
    def apply_plan(name: str, run_id: str) -> dict[str, str]:
        return {"name": name, "run": runner().apply(name, run_id)}

    # --- tasks ---

    def task_runner() -> TaskRunner:
        if tasks is None:
            raise TasksError("Tasks are not on in this orchestrator.")
        return tasks

    async def body(request: Request) -> dict[str, Any]:
        try:
            raw = await request.json()
        except ValueError as err:
            raise HTTPException(400, "The body must be JSON.") from err
        if not isinstance(raw, dict):
            raise HTTPException(400, "The body must be a JSON object.")
        return raw

    @app.get("/api/tasks")
    def list_tasks(request: Request) -> dict[str, Any]:
        if tasks is None:
            return {"on": False, "tasks": []}
        limited = request.state.limited
        return {"on": True, "limit": tasks.limit, "tasks": tasks.tasks(token=limited)}

    @app.post("/api/tasks", status_code=202)
    async def create_task(request: Request) -> dict[str, Any]:
        raw, limited = await body(request), request.state.limited
        if limited:
            raw = limited_task(limited["limits"], raw)
        return await run_in_threadpool(task_runner().create, raw, user=request.state.user, token=limited)

    @app.post(HANDOFF_PATH)
    def handoff(request: Request) -> dict[str, Any]:
        """A burst's pod, or a job run's, trading its one-time token for its credentials (launch.py, burst.py)."""
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        # Tasks and jobs share one launcher, and so its tokens, when both are on.
        runner = tasks if tasks is not None else jobs
        values = runner.handoff(presented.strip()) if runner is not None and scheme.lower() == "bearer" else None
        if values is None:
            return JSONResponse({"error": "No credentials are kept under that token (used, expired, or not one)."},
                                status_code=401)
        return {"env": values}

    @app.post("/api/probe")
    async def probe_server(request: Request) -> dict[str, Any]:
        """A llama-server's own description, for the Tasks form (backend.probe). A POST, so it needs the
        change header: a page elsewhere cannot have a signed-in browser make the orchestrator fetch a URL."""
        return await run_in_threadpool(probe, str((await body(request)).get("base_url") or ""))

    @app.post("/api/models")
    async def provider_models(request: Request) -> dict[str, Any]:
        """The models a provider offers, as suggestions for the model fields (model_list). A POST, as for probe:
        it may send a key from Settings to the base URL given, so a page elsewhere must not be able to ask."""
        raw = await body(request)
        provider, base_url = str(raw.get("provider") or ""), str(raw.get("base_url") or "")
        engine = raw.get("engine") if raw.get("engine") in ("claude-code", "codex") else ""
        check_model(provider, base_url, "", task_providers())  # SpecError: a 400
        cfg = codex_config()
        return await run_in_threadpool(model_list.models, provider, base_url, engine,
                                       codex_auth.is_subscription(cfg))

    @app.get("/api/tasks/{slug}")
    def task_detail(slug: str) -> dict[str, Any]:
        return task_runner().task(slug)

    @app.post("/api/tasks/{slug}/continue", status_code=202)
    async def continue_task(slug: str, request: Request) -> dict[str, Any]:
        raw = await body(request) if await request.body() else {}
        limited, model = request.state.limited, str(raw.get("model") or "")
        if limited and model.strip() and not request.state.own:
            raise TokenError(f"{slug} was not made with this token, which can't change its model.")
        return await run_in_threadpool(lambda: task_runner().resume(slug, str(raw.get("message") or ""), model=model,
                                                                    token=limited))

    @app.post("/api/tasks/{slug}/notes", status_code=201)
    async def add_note(slug: str, request: Request) -> dict[str, Any]:
        """{"text": ...}: something for the task's next burst to take into account. It starts nothing."""
        raw = await body(request)
        return await run_in_threadpool(lambda: task_runner().add_note(slug, str(raw.get("text") or ""),
                                                                      user=request.state.user))

    @app.delete("/api/tasks/{slug}/notes/{ident}")
    def remove_note(slug: str, ident: str) -> dict[str, Any]:
        return task_runner().remove_note(slug, ident)

    @app.post("/api/tasks/{slug}/review", status_code=202)
    async def review_task(slug: str, request: Request) -> dict[str, Any]:
        raw = await body(request) if await request.body() else {}
        return await run_in_threadpool(lambda: task_runner().review(slug, raw, user=request.state.user))

    @app.post("/api/tasks/{slug}/replay", status_code=202)
    async def replay_task(slug: str, request: Request) -> dict[str, Any]:
        raw = await body(request)
        return await run_in_threadpool(lambda: task_runner().replay(slug, raw, user=request.state.user))

    @app.post("/api/tasks/{slug}/notify")
    async def notify_task(slug: str, request: Request) -> dict[str, Any]:
        raw = await body(request)
        return await run_in_threadpool(task_runner().notify, slug, raw.get("on") is True)

    @app.get("/api/tasks/{slug}/clone")
    def clone_spec(slug: str) -> dict[str, Any]:
        """What a new task like this one would be created with: for the page's Clone, to change before creating."""
        return task_runner().clone_spec(slug)

    @app.post("/api/tasks/{slug}/clone", status_code=202)
    async def clone_task(slug: str, request: Request) -> dict[str, Any]:
        """A new task like this one, with what the body gives changed (prompt, model, settings, slug...)."""
        return await run_in_threadpool(task_runner().clone, slug, await body(request), user=request.state.user)

    @app.post("/api/tasks/{slug}/auto-continue")
    async def auto_continue_task(slug: str, request: Request) -> dict[str, Any]:
        raw = await body(request)
        return await run_in_threadpool(task_runner().auto_continue, slug, raw.get("on") is True)

    @app.post("/api/tasks/{slug}/fix-conflicts")
    async def fix_conflicts_task(slug: str, request: Request) -> dict[str, Any]:
        raw = await body(request)
        return await run_in_threadpool(task_runner().fix_conflicts, slug, raw.get("on") is True)

    @app.post("/api/tasks/{slug}/auto-review")
    async def auto_review_task(slug: str, request: Request) -> dict[str, Any]:
        """The review loop: {"on": true, "model" or "profile", "max_cycles"}, or {"on": false}."""
        return await run_in_threadpool(task_runner().auto_review, slug, await body(request))

    @app.get("/api/tasks/{slug}/refusals")
    def task_refusals(slug: str) -> dict[str, Any]:
        return task_runner().refusals(slug)

    @app.post("/api/tasks/{slug}/allow")
    async def allow_for_task(slug: str, request: Request) -> dict[str, str]:
        raw = await body(request)
        return await run_in_threadpool(task_runner().allow, slug, str(raw.get("host") or ""),
                                       str(raw.get("scope") or "task"), everywhere_ok=not request.state.token)

    @app.post("/api/tasks/{slug}/cancel")
    def cancel_task(slug: str) -> dict[str, Any]:
        return task_runner().cancel(slug)

    @app.delete("/api/tasks/{slug}")
    def remove_task(slug: str) -> dict[str, str]:
        task_runner().remove(slug)
        return {"message": f"Removed {slug}; its branch and PR are left as they are."}

    # --- API tokens (never with a token: see the guard) ---

    def token_store() -> TokenStore:
        if tokens is None:
            raise TokenError("API tokens are not on in this orchestrator.")
        return tokens

    @app.get("/api/tokens")
    def list_tokens() -> list[dict[str, Any]]:
        return token_store().tokens()

    @app.post("/api/tokens", status_code=201)
    async def create_token(request: Request) -> dict[str, Any]:
        """{"name": ...}, and for a limited token "limited": true, "repos", "max_tasks" and "git_credential"."""
        raw = await body(request)
        record, token = token_store().create(str(raw.get("name") or ""), user=request.state.user,
                                             limits=limits_from(raw))
        return {**record, "token": token}

    @app.delete("/api/tokens/{ident}")
    def revoke_token(ident: str) -> dict[str, str]:
        record = token_store().revoke(ident)
        return {"message": f"Revoked {record['name']}."}

    # --- webhooks: a forge saying something changed (hooks.py); signed, so outside the guard ---

    @app.post(HOOKS_PATH + "{forge_name}", status_code=202)
    async def webhook(forge_name: str, request: Request) -> Any:
        if hooks is None:
            return JSONResponse({"error": "Webhooks are not on in this orchestrator."}, status_code=404)
        body = await request.body()
        try:
            return await run_in_threadpool(hooks.receive, forge_name, dict(request.headers), body)
        except HookError as err:
            return JSONResponse({"error": err.reason}, status_code=err.status)

    @app.get("/api/settings/hooks")
    def list_hooks() -> dict[str, Any]:
        if hooks is None:
            raise SettingsError("Webhooks are not on in this orchestrator.")
        return hooks.listing()

    # --- Settings: credentials (never with a token: see the guard) ---

    def credential_store() -> CredentialStore:
        if settings is None:
            raise SettingsError("Settings are not on in this orchestrator.")
        return settings

    def named_credentials() -> list[str]:
        # What this orchestrator's sessions, tasks and jobs would use: its MCP servers' keys, its jobs' secrets.
        base = getattr(backend, "base", None)
        return [*(name for name in credentials.GIT if os.environ.get(name)),
                *(credentials.forge_tokens(base) if base else []),
                *(credentials.reviewer_tokens(base) if base else []),
                *(var for name in (mcp.servers(base) if base else {}) for var in mcp.key_vars(name)),
                *(var for name in (mcp_servers.servers() if mcp_servers else {}) for var in mcp.key_vars(name)),
                *(jobs.secret_names() if jobs else []),
                *(s.token for s in (jobs.sources.sources().values() if jobs and jobs.sources else [])),
                *(var for r in (runners.listing()["runners"] if runners else []) for var in (r["key"], r["known_hosts"])),
                *(f["secret"] for f in (hooks.listing()["forges"] if hooks else []))]

    @app.get("/api/settings/credentials")
    def list_credentials() -> list[dict[str, Any]]:
        return credential_store().listing(named_credentials())

    @app.put("/api/settings/credentials/{name}")
    async def set_credential(name: str, request: Request) -> dict[str, str]:
        credential_store().set(name, str((await body(request)).get("value") or ""), user=request.state.user,
                               named=named_credentials())
        return {"message": f"Set {name}. What starts from now on uses it."}

    @app.delete("/api/settings/credentials/{name}")
    def clear_credential(name: str) -> dict[str, str]:
        if not credential_store().clear(name, named=named_credentials()):
            raise SettingsError(f"{name} is not set here.")
        back = "the environment's value" if credentials.source(name) else "nothing: it has no value now"
        return {"message": f"Cleared {name}; from now on it is {back}."}

    # --- Settings: Codex's ChatGPT login (not an API key) ---

    @app.get("/api/settings/codex")
    def codex_status() -> dict[str, Any]:
        return codex_auth.status(codex_config())

    @app.post("/api/settings/codex/login", status_code=202)
    async def start_codex_login() -> dict[str, Any]:
        # The device-code request is a network call: not on the event loop.
        return await run_in_threadpool(codex_flows.start, codex_config())

    @app.get("/api/settings/codex/login/{ident}")
    def codex_login_status(ident: str) -> dict[str, Any]:
        found = codex_flows.get(ident)
        if found is None:
            raise HTTPException(404, "No such Codex sign-in (it expired, or the orchestrator restarted).")
        return found

    @app.delete("/api/settings/codex")
    async def remove_codex_login() -> dict[str, str]:
        removed = await run_in_threadpool(codex_auth.remove, codex_config())
        return {"message": "Removed the Codex login." if removed else "No Codex login was saved."}

    # --- Settings: profiles, the other agents a task's lead may hand work to (never with a token) ---

    def profile_store() -> ProfileStore:
        if profiles is None:
            raise ProfilesError("Settings are not on in this orchestrator.")
        return profiles

    @app.get("/api/settings/profiles")
    def list_profiles() -> dict[str, Any]:
        return profile_store().listing()

    @app.put("/api/settings/profiles/{name}")
    async def set_profile(name: str, request: Request) -> dict[str, str]:
        profile_store().set(name, await body(request), user=request.state.user)
        return {"message": f"Set {name}. Bursts that start from now on use it."}

    @app.delete("/api/settings/profiles/{name}")
    def remove_profile(name: str) -> dict[str, str]:
        now = profile_store().remove(name)
        return {"message": f"Removed {name}." + (" The configuration's is used again." if now != "gone" else "")}

    # --- Settings: for every task (task_settings.py) ---

    def task_settings_store() -> TaskSettings:
        if task_settings is None:
            raise TaskSettingsError("Settings are not on in this orchestrator.")
        return task_settings

    @app.get("/api/settings/tasks")
    def list_task_settings() -> dict[str, Any]:
        return task_settings_store().listing()

    @app.put("/api/settings/tasks")
    async def set_task_settings(request: Request) -> dict[str, str]:
        raw = await body(request)
        task_settings_store().set(raw, user=request.state.user)
        now = task_settings_store().listing()
        said = []
        if "claude_attribution" in raw:
            said.append("Claude Code " + ("adds" if now["claude_attribution"] else "leaves out")
                        + " its attribution in tasks' commits and PRs")
        if "claude_compact_window" in raw:
            window = now["claude_compact_window"]
            said.append(f"Claude Code compacts its conversation at {window:,} tokens" if window
                        else "Claude Code compacts its conversation at its own default")
        if "review_with" in raw:
            said.append(f"the {now['review_with']} profile reviews each change before its PR" if now["review_with"]
                        else "no review before a PR")
        if "fallback_to" in raw or "fallback_model" in raw:
            to = now["fallback_to"]
            said.append("no fallback when the local model is down" if not to else
                        "a burst falls back to " + ("Claude Code" + (f" ({now['fallback_model']})"
                                                                     if now["fallback_model"] else "")
                                                    if to == "claude-code" else f"the {to} profile")
                        + " when the local model is down")
        message = "; ".join(said)
        reset = all(now[f"{key}_source"] == "configuration" for key in raw)  # each put back to the configuration's
        return {"message": message[:1].upper() + message[1:] + " from now on"
                + (" (the configuration's)." if reset else ".")}

    # --- Settings: MCP servers saved for sessions and tasks to choose from (never with a token) ---

    def mcp_store() -> McpServerStore:
        if mcp_servers is None:
            raise McpServersError("Settings are not on in this orchestrator.")
        return mcp_servers

    @app.get("/api/settings/mcp")
    def list_mcp() -> dict[str, Any]:
        return mcp_store().listing()

    @app.put("/api/settings/mcp/{name}")
    async def set_mcp(name: str, request: Request) -> dict[str, str]:
        mcp_store().set(name, await body(request), user=request.state.user)
        default = mcp_store().servers()[name]["default"]
        return {"message": f"Saved {name}: {'on' if default else 'off'} by default for new sessions and tasks."}

    @app.delete("/api/settings/mcp/{name}")
    def remove_mcp(name: str) -> dict[str, str]:
        now = mcp_store().remove(name)
        return {"message": f"Removed {name}." + (" The configuration's is used again." if now != "gone" else "")}

    # --- Settings: runners, hosts of your own that tasks and jobs run on (never with a token) ---

    def runner_store() -> RunnerStore:
        if runners is None:
            raise RunnersError("Settings are not on in this orchestrator.")
        return runners

    @app.get("/api/settings/runners")
    def list_runners() -> dict[str, Any]:
        return runner_store().listing()

    @app.put("/api/settings/runners/{name}")
    async def set_runner(name: str, request: Request) -> dict[str, str]:
        runner_store().set(name, await body(request), user=request.state.user)
        default = runner_store().default() == name
        return {"message": f"Saved {name}" + (": new tasks run there unless they pick another." if default else ".")}

    @app.delete("/api/settings/runners/{name}")
    def remove_runner(name: str) -> dict[str, str]:
        now = runner_store().remove(name)
        return {"message": f"Removed {name}." + (" The configuration's is used again." if now != "gone" else "")}

    # --- Settings: git repos of jobs (sources.py; never with a token: the token is a credential) ---

    def source_store() -> Any:
        if jobs is None or jobs.sources is None:
            raise SourcesError("Job repos are not on in this orchestrator.")
        return jobs.sources

    def source_message(name: str, status: dict[str, Any]) -> str:
        if status.get("error"):
            return f"Saved {name}, but it could not be synced: {status['error']}"
        listed = next((r for r in source_store().listing(jobs.clashes, jobs.discover())["sources"]
                       if r["name"] == name), {})
        found = ", ".join(listed.get("jobs") or []) or "no jobs"
        waiting = listed.get("waiting") or []
        return f"{name} is at {listed.get('commit', '')[:12]}: {found}." + (
            f" Waiting for your Accept in the Jobs tab: {', '.join(waiting)}." if waiting else "")

    @app.get("/api/settings/job-sources")
    def list_sources() -> dict[str, Any]:
        found = jobs.discover() if jobs else {}
        return source_store().listing(jobs.clashes if jobs else {}, found)

    @app.put("/api/settings/job-sources/{name}")
    async def set_source(name: str, request: Request) -> dict[str, str]:
        source_store().set(name, await body(request), user=request.state.user)
        status = (await run_in_threadpool(source_store().sync, name))[name]
        return {"message": source_message(name, status)}

    @app.post("/api/settings/job-sources/{name}/sync")
    async def sync_source(name: str) -> dict[str, str]:
        status = (await run_in_threadpool(source_store().sync, name))[name]
        if status.get("error"):
            raise SourcesError(f"{name} could not be synced: {status['error']}")
        return {"message": source_message(name, status)}

    @app.post("/api/settings/job-sources/{name}/accept")
    async def accept_job(name: str, request: Request) -> dict[str, str]:
        raw = await body(request)
        job_name, commit = str(raw.get("job") or ""), str(raw.get("commit") or "")
        source_store().accept(name, job_name, commit, user=request.state.user)
        return {"message": f"Accepted {job_name} at {commit[:12]}: it runs from that commit from now on."}

    @app.delete("/api/settings/job-sources/{name}")
    def remove_source(name: str) -> dict[str, str]:
        source_store().remove(name)
        return {"message": f"Removed {name}: its jobs are gone from the list. Their runs are kept."}

    @app.put("/api/settings/delegate_to")
    async def set_delegates(request: Request) -> dict[str, str]:
        raw = await body(request)
        profile_store().set_default(raw.get("names"), user=request.state.user)
        return {"message": "New tasks hand work to " + (", ".join(profile_store().default()) or "no one")
                + (" (the configuration's)." if raw.get("names") is None else ".")}

    return app
