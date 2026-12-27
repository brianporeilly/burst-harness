"""`harness session`: a long-lived sandbox you talk to, rather than a task that runs.

A session is a container behind a gateway, a workspace that outlives it, and an
agent you reach from the browser: opencode's web UI (`--agent opencode`, the
default), or Claude Code running in a terminal in the browser (`--agent
claude-code`). There is no branch, no task document and no terminal state: you
(and the agent) decide what happens in it. A repo is optional -- without
`--repo-url` the workspace starts empty.

    harness session start NAME     start it, or say where a running one is
    harness session list           sessions, running and stopped
    harness session stop NAME      remove the containers; the workspace stays
    harness session rm NAME        stop, and delete the workspace too

`start --terminal` adds a terminal in the browser (zellij), on its own port and
behind its own login token, reached the same way. It is a shell in the sandbox:
whoever can log in to it can do what the agent can. A Claude Code session is
that terminal, opened on a zellij session running `claude`.

`start --allow a.com,llm.lan:8080` sets the session's own allowlist entries,
kept with the session and added to the gateway's allowlist each time it starts
(as is anything approved for it with `harness egress approve --scope
permanent`).

`start --idle 2h` stops a session that has had nothing go in or out for that
long, and `--lifetime` stops it regardless. No process of the harness's outlives
`start`, so it is the gateway that keeps count and exits; the sandbox watches
for that and exits too. A session stopped this way is as if you had run `stop`:
`start` brings it back.

What persists is two volumes -- the workspace (`/workspace`) and the agent's
home (opencode's conversations and settings) -- so a stopped or crashed session
starts again where it was. What does not is anything installed outside them.

The UI's address opens on an opencode session in the workspace: the latest
one there, or one created through opencode's API (which calls no model), so
the UI does not start with no project to add by hand.

The UI is never published from the sandbox itself, which has no way in or out
except its gateway: the gateway listens on the host and passes connections in,
recording each. opencode asks for a password, generated per session and kept in
`state_dir`/sessions (0600) so `start` can show it again.

On podman, or on docker with `--target docker` (`use`). Either way the
gateway is told the sandbox's address ahead of time, on a network with a subnet
of its own. Only podman also routes what ignores the proxy into the gateway; on
docker the sandbox has no route out at all.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from . import containers, credentials, git, mcp
from .agent_sandbox import REQUIRED_COMMANDS
from .codex import mcp_config as codex_mcp_config
from .config import HarnessConfig
from .containers import ContainerError
from .exec_target import DockerTarget, SubprocessTarget

# The container runtime sessions run on: podman unless `use` says docker.
BINARY = "podman"
RUNTIMES = ("podman", "docker")
UI_PORT = 4096
UI_USER = "opencode"
# zellij's web server listens on loopback only (anything else needs a
# certificate); socat on TERMINAL_PORT is what the gateway passes connections to.
ZELLIJ_PORT = 8082
TERMINAL_PORT = 8083
# web_sharing: zellij lets the browser into a session started from the command
# line (as the harness's are) only with it on; "off" is its default.
ZELLIJ_CONFIG = 'web_server true\nweb_sharing "on"\nshow_startup_tips false\nshow_release_notes false\n'
# What the harness wrote before, without it: replaced, where nobody has edited it.
OLD_ZELLIJ_CONFIG = "web_server true\nshow_startup_tips false\nshow_release_notes false\n"
AGENTS = ("opencode", "claude-code", "codex")
# On a cluster alone (remote_session.py): Claude Code, used from the Claude app.
CLUSTER_AGENTS = (*AGENTS, "claude-remote")
TERMINAL_AGENTS = {"claude-code": "Claude Code", "codex": "Codex", "claude-remote": "Claude Code, for the Claude app"}
CODEX_SESSION_HOSTS = ("auth.openai.com", "chatgpt.com")
CODEX_SIGN_IN = "Sign in with device code in the Codex terminal, or run codex login --device-auth."
TERMINAL_COMMANDS = {"claude-code": "claude", "codex": "codex --profile burst-session",
                     "claude-remote": "bash ~/.burst/remote"}
# opencode fetches its catalog of models (names, limits, prices) from here when it starts.
OPENCODE_HOSTS = ("models.opencode.ai",)
# The zellij session the terminal opens on, started in the workspace before the
# web server, so the browser goes straight to it rather than to zellij's session
# picker. Terminal agents fall back to a shell when they exit.
CLAUDE_ZELLIJ_SESSION = "claude"
SHELL_ZELLIJ_SESSION = "shell"
AGENT_LAYOUT = """layout {
    pane size=1 borderless=true { plugin location="tab-bar"; }
    pane command="bash" { args "-lc" "claude; exec bash"; }
    pane size=2 borderless=true { plugin location="status-bar"; }
}
"""
# What Claude Code reads from its environment, passed from the driver's (or as
# placeholders, with `--egress-inject model`).
CLAUDE_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
WORKSPACE = "/workspace"
HOME = "/home/agent"
OPENCODE_CONFIG = f"{HOME}/.config/opencode/opencode.json"


class SessionError(RuntimeError):
    """A session could not be started, found, or removed."""


def container_name(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
        raise SessionError("A session name is lowercase letters, digits and dashes, at most 40 characters.")
    return f"burst-session-{name}"


def volumes(name: str) -> dict[str, str]:
    """Volume name -> mount point. These are the session; the containers are replaceable."""
    base = container_name(name)
    return {f"{base}-work": WORKSPACE, f"{base}-home": HOME}


def record_path(cfg: HarnessConfig, name: str) -> Path:
    return Path(cfg.state_dir).expanduser() / "sessions" / f"{name}.json"


def load_record(cfg: HarnessConfig, name: str) -> dict[str, Any]:
    path = record_path(cfg, name)
    return json.loads(path.read_text()) if path.is_file() else {}


def save_record(cfg: HarnessConfig, name: str, record: dict[str, Any]) -> None:
    path = record_path(cfg, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(json.dumps(record, indent=2) + "\n")


DURATION = re.compile(r"(\d+)([smhd]?)")
UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def seconds(text: str) -> int:
    """90m, 2h, 1d, or a number of seconds."""
    if not (match := DURATION.fullmatch(text.strip().lower())):
        raise SessionError(f"Not a duration: {text!r}. Use 90m, 2h, 1d, or seconds.")
    return int(match[1]) * UNITS[match[2]]


def model_env(cfg: HarnessConfig) -> dict[str, str]:
    """Model credentials opencode gets in its environment: the driver's Anthropic
    key, or its placeholder when the gateway is the one that holds the key."""
    if cfg.provider != "anthropic" or not credentials.get("ANTHROPIC_API_KEY"):
        return {}
    if "model" in cfg.egress_inject:
        return {"ANTHROPIC_API_KEY": containers.MODEL_CREDENTIALS["ANTHROPIC_API_KEY"][1]}
    return {"ANTHROPIC_API_KEY": credentials.get("ANTHROPIC_API_KEY")}


def opencode_config(cfg: HarnessConfig) -> dict[str, Any] | None:
    """opencode's config for the harness's model settings: Anthropic with a key on
    the driver, or an OpenAI-compatible endpoint (llama.cpp's server is one).
    None for anything else."""
    if model_env(cfg):
        # opencode knows Anthropic already; it only needs telling which model.
        return {"$schema": "https://opencode.ai/config.json", "model": f"anthropic/{cfg.model_id}",
                "autoupdate": False, "share": "disabled", **_mcp(cfg)}
    if cfg.provider == "llamacpp" and cfg.base_url:
        # As for the Strands engine: base_url is the server's root.
        base = cfg.base_url.rstrip("/") + "/v1"
    elif cfg.provider == "openai" and cfg.base_url:
        base = cfg.base_url
    else:
        return None
    model, name = cfg.model_id, cfg.model_id
    if cfg.provider == "llamacpp" and cfg.model_id == HarnessConfig.model_id:
        # No model chosen, so the harness's default (a Claude model) is all we
        # have: ask the server what it serves instead. A model switcher in front
        # of llama.cpp needs the right name; llama.cpp itself answers to any, and
        # names its model by the file's path, which opencode would misread
        # (`harness/<model>`), so only the file's name is kept.
        model = name = (served_model(base) or "llama.cpp").rsplit("/", 1)[-1].removesuffix(".gguf")
    return {
        "$schema": "https://opencode.ai/config.json",
        "provider": {"harness": {
            "npm": "@ai-sdk/openai-compatible",
            "name": cfg.provider,
            "options": {"baseURL": base, "apiKey": credentials.get("OPENAI_API_KEY") or "none"},
            "models": {model: {
                "name": name,
                "limit": {"context": cfg.context_window_limit,
                          "output": min(cfg.max_tokens, cfg.context_window_limit // 2)},
            }},
        }},
        "model": f"harness/{model}",
        # The image is immutable and pinned; nothing is shared to opencode's service.
        "autoupdate": False,
        "share": "disabled",
        **_mcp(cfg),
    }


def opencode_file(cfg: HarnessConfig, config: dict[str, Any] | None) -> dict[str, Any] | None:
    """What to write as opencode.json: `config`, or without a model to describe, the MCP servers alone."""
    if config is not None or not mcp.servers(cfg):
        return config
    return {"$schema": "https://opencode.ai/config.json", "autoupdate": False, "share": "disabled", **_mcp(cfg)}


def _mcp(cfg: HarnessConfig) -> dict[str, Any]:
    """opencode.json's MCP servers, when there are any."""
    return {"mcp": servers} if (servers := mcp.opencode(cfg)) else {}


# How a container reaches its host, which the driver, on that host, reaches as itself.
HOST_ALIASES = ("host.containers.internal", "host.docker.internal")


def served_model(base: str) -> str | None:
    """The first model an OpenAI-compatible server at `base` lists, or None if it
    cannot be asked from here."""
    url = urlsplit(base)
    if url.hostname in HOST_ALIASES:
        url = url._replace(netloc=url.netloc.replace(url.hostname, "127.0.0.1", 1))
    try:
        with urllib.request.urlopen(url.geturl().rstrip("/") + "/models", timeout=3) as response:
            listed = json.load(response).get("data") or []
    except (OSError, ValueError, AttributeError):
        return None
    first = listed[0] if listed and isinstance(listed[0], dict) else {}
    return str(first["id"]) if first.get("id") else None


def model_endpoint(config: dict[str, Any] | None) -> tuple[str, ...]:
    """The allowlist entry that lets the session reach the model in `config`."""
    if not config or "provider" not in config:
        return ()
    url = urlsplit(config["provider"]["harness"]["options"]["baseURL"])
    if not url.hostname:
        return ()
    port = url.port or (443 if url.scheme == "https" else 80)
    return (url.hostname if port == 443 else f"{url.hostname}:{port}",)


def opencode_session(api: Callable[[str, str, dict[str, Any] | None], Any], directory: str, title: str) -> str:
    """The opencode session the UI opens on: the latest one in `directory`, or a new
    one titled `title`. `api(method, path, body)` calls opencode's server and returns
    its JSON. Creating a session calls no model."""
    where = quote(directory, safe="/")
    listed = api("GET", f"/session?directory={where}&roots=true", None)
    found = [s for s in listed or [] if isinstance(s, dict) and s.get("directory") == directory and s.get("id")]
    if found:
        return str(max(found, key=lambda s: (s.get("time") or {}).get("updated") or 0)["id"])
    return str(api("POST", f"/session?directory={where}", {"title": title})["id"])


def open_in(api: Callable[[str, str, dict[str, Any] | None], Any], directory: str, title: str,
             notes: list[str]) -> str:
    """The UI's path to an opencode session in `directory`, or "" (and a note) if there is none."""
    try:
        return opencode_link(directory, opencode_session(api, directory, title))
    except (OSError, ValueError, KeyError, TypeError, SessionError) as err:
        notes.append(f"Could not open an opencode session in {directory} ({err}): add it as a project in the UI.")
        return ""


def opencode_link(directory: str, session_id: str) -> str:
    """The web UI's path to a session, which opens its directory as a project too."""
    encoded = base64.urlsafe_b64encode(directory.encode()).decode().rstrip("=")
    return f"{encoded}/session/{session_id}"


def _opencode_api(base: str, password: str) -> Callable[[str, str, dict[str, Any] | None], Any]:
    """opencode's server at `base`, from this machine."""
    auth = base64.b64encode(f"{UI_USER}:{password}".encode()).decode()

    def call(method: str, path: str, body: dict[str, Any] | None) -> Any:
        request = urllib.request.Request(base + path, method=method,
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)
    return call


def use(target: str) -> None:
    """Run sessions on docker when that is the target, and on podman otherwise."""
    global BINARY
    BINARY = target if target in RUNTIMES else "podman"


def _podman(*args: str, env: dict[str, str] | None = None, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([BINARY, *args], capture_output=True, text=True, input=stdin,
                          env={**os.environ, **env} if env else None)


def state(name: str) -> str:
    """running, stopped (the container is there but not up), or absent."""
    proc = _podman("inspect", container_name(name), "--format", "{{.State.Running}}")
    if proc.returncode != 0:
        return "absent"
    return "running" if proc.stdout.strip() == "true" else "stopped"


def _target(cfg: HarnessConfig, name: str, repo: str) -> DockerTarget:
    box = container_name(name)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return DockerTarget(repo=repo, container=box, binary=BINARY, owned=True, proxy=f"{box}-egress", network=f"{box}-net",
                        events=containers.events_path(cfg, f"{box}-{stamp}"))


def _free_port(bind: str) -> int:
    with socket.socket() as probe:
        probe.bind((bind, 0))
        return probe.getsockname()[1]


def _local(bind: str) -> str:
    """An address on this machine that reaches something bound to `bind`."""
    return "127.0.0.1" if bind == "0.0.0.0" else bind


def _wait_for_ui(bind: str, port: int, timeout: float = 60) -> bool:
    """True once something answers HTTP there (a 401 counts: it is asking for the password)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://{_local(bind)}:{port}/", timeout=3)
            return True
        except urllib.error.HTTPError:
            return True
        except OSError:
            time.sleep(0.5)
    return False


def urls(record: dict[str, Any]) -> dict[str, str]:
    """Where the session's UI and terminal are, from this machine."""
    host = _local(record["bind"])
    found = {}
    if terminal := record.get("terminal"):
        found["terminal"] = f"http://{host}:{terminal['port']}/" + (terminal.get("path") or "")
    found["ui"] = found["terminal"] if record.get("agent") in TERMINAL_AGENTS \
        else f"http://{host}:{record['port']}/" + record.get("link", "")
    return found


def describe(record: dict[str, Any]) -> str:
    where = urls(record)["ui"]
    if record["bind"] == "0.0.0.0":
        where += f"  (and on this machine's other addresses, port {record['port']})"
    if record.get("agent") in TERMINAL_AGENTS:
        lines = [f"  UI:        {where}  ({TERMINAL_AGENTS[record["agent"]]}, in a terminal)", f"  token:     {record['terminal']['token']}"]
    else:
        lines = [f"  UI:        {where}", f"  user:      {UI_USER}", f"  password:  {record['password']}"]
    if record.get("allow"):
        lines.append(f"  allows:    {', '.join(record['allow'])} (as well as the defaults)")
    limits = [f"{what} {record[key]}s" for what, key in (("idle", "idle"), ("lifetime", "lifetime")) if record.get(key)]
    if limits:
        lines.append(f"  stops:     after {', '.join(limits)}")
    if (terminal := record.get("terminal")) and record.get("agent") not in TERMINAL_AGENTS:
        lines += [f"  terminal:  {urls(record)['terminal']}", f"  token:     {terminal['token']}"]
    return "\n".join(lines)


def claude_env(cfg: HarnessConfig) -> dict[str, str]:
    """What a Claude Code session's terminal gets in its environment."""
    found = {name: value for name in CLAUDE_ENV if (value := credentials.get(name))}
    if "model" in cfg.egress_inject:
        found = {name: containers.MODEL_CREDENTIALS[name][1] if name in containers.MODEL_CREDENTIALS else value
                 for name, value in found.items()}
    return found


def claude_json(cfg: HarnessConfig) -> dict[str, str]:
    """burst-sandbox-init's CLAUDE_JSON layer adding the MCP servers to ~/.claude.json, if there are any."""
    return {"CLAUDE_JSON": json.dumps(mcp.claude(cfg))} if mcp.servers(cfg) else {}


def prepare_codex_session(target: SubprocessTarget, cfg: HarnessConfig, *, home: str) -> None:
    """Write the session profile while keeping the user's existing Codex settings and login."""
    model = f"model = {json.dumps(cfg.model_id)}\n" if cfg.model_id not in ("", HarnessConfig.model_id) else ""
    profile = model + "check_for_update_on_startup = false\n" + codex_mcp_config(cfg)
    directory = shlex.quote(f"{home}/.codex")
    target.run_shell(f'umask 077 && mkdir -p {directory} && cat > {directory}/burst-session.config.toml',
                     stdin=profile, cwd="/")


def terminal_session(agent: str) -> str:
    return {"claude-code": CLAUDE_ZELLIJ_SESSION, "codex": "codex", "claude-remote": "remote"}.get(agent, SHELL_ZELLIJ_SESSION)


def start_terminal(box: str, workdir: str, *, env: dict[str, str] | None = None, agent: str = "opencode") -> str:
    """Start zellij's web server and the relay in front of it. Returns a new login token.

    `env` is passed, by name, to zellij and so to every shell it opens. A zellij
    session is started in `workdir` for the browser to attach to.
    """
    env = env or {}

    def run(*argv: str, detach: bool = False) -> subprocess.CompletedProcess[str]:
        names = [arg for key in env for arg in ("-e", key)]
        return _podman("exec", *(["--detach"] if detach else []), "--workdir", workdir, *names, box, *argv, env=env)

    return terminal_in(run, agent=agent)


def terminal_in(run: Callable[..., subprocess.CompletedProcess[str]], *, agent: str = "opencode") -> str:
    """start_terminal's work, given `run(*argv, detach=False)`, which runs a command in the sandbox."""
    # zellij will not start its web server without a config file. One you have
    # edited (it is in the home volume) is left alone.
    kdl = '"$HOME/.config/zellij/config.kdl"'
    setup = (f'mkdir -p "$HOME/.config/zellij" && {{ [ -f {kdl} ] && ! printf %s {shlex.quote(OLD_ZELLIJ_CONFIG)} | '
             f'cmp -s - {kdl} || printf %s {shlex.quote(ZELLIJ_CONFIG)} > {kdl}; }}')
    layout_name = f"harness-{terminal_session(agent)}"
    if command := TERMINAL_COMMANDS.get(agent):
        layout = f'"$HOME/.config/zellij/layouts/{layout_name}.kdl"'
        content = AGENT_LAYOUT.replace("claude; exec bash", command + "; exec bash")
        setup += f' && mkdir -p "$HOME/.config/zellij/layouts" && printf %s {shlex.quote(content)} > {layout}'
    if (proc := run("sh", "-c", setup)).returncode != 0:
        raise SessionError(f"Could not write zellij's config: {proc.stderr.strip()}")
    for command in (f"exec zellij web --start --port {ZELLIJ_PORT} >> /tmp/zellij-web.log 2>&1",
                    f"exec socat TCP-LISTEN:{TERMINAL_PORT},fork,reuseaddr TCP:127.0.0.1:{ZELLIJ_PORT}"):
        if (proc := run("sh", "-c", command, detach=True)).returncode != 0:
            raise SessionError(f"Could not start the terminal: {proc.stderr.strip()}")
    # A fresh one each start: zellij would otherwise offer to resurrect the last
    # container's, with its commands waiting for a keypress.
    session = terminal_session(agent)
    run("zellij", "delete-session", "--force", session)
    proc = run("zellij", *(("--layout", layout_name) if agent in TERMINAL_AGENTS else ()), "attach", "--create-background", session)
    if proc.returncode != 0:
        raise SessionError(f"Could not start the terminal's zellij session: {(proc.stderr or proc.stdout).strip()}")
    # Tokens are shown once and stored hashed, so each start makes a fresh one
    # and retires the rest: the one on record is always the one that works.
    run("zellij", "web", "--revoke-all-tokens")
    proc = run("zellij", "web", "--create-token")
    match = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", proc.stdout)
    if proc.returncode != 0 or not match:
        raise SessionError(f"Could not create a login token for the terminal: {(proc.stderr or proc.stdout).strip()}")
    return match[0]


def start(cfg: HarnessConfig, name: str, **options: Any) -> str:
    """Start the session, or report a running one. Returns what to tell the user. See launch()."""
    record, notes, already = launch(cfg, name, **options)
    if already:
        return f"Session {name} is already running.\n{describe(record)}"
    box = container_name(name)
    return "\n".join([f"Session {name} is up ({box}, egress {record['egress']} via {box}-egress).", *notes, describe(record)])


def launch(
    cfg: HarnessConfig, name: str, *, port: int = 0, bind: str = "", config_file: str = "",
    terminal: bool | None = None, terminal_port: int = 0, idle: str | None = None, lifetime: str | None = None,
    agent: str | None = None, allow: tuple[str, ...] | None = None,
) -> tuple[dict[str, Any], list[str], bool]:
    """Start the session, or find it running. Returns (its record, notes for the
    user, whether it was already running).

    `terminal`, `idle`, `lifetime`, `agent` and `allow` None keep whatever the
    session had last time. `allow` replaces the session's own allowlist entries.
    """
    box = container_name(name)
    if not shutil.which(BINARY):
        raise SessionError(f"{BINARY} is not installed or not on PATH.")
    record = load_record(cfg, name)
    if state(name) == "running" and record:
        return record, [], True
    agent = agent or record.get("agent") or "opencode"
    if agent not in AGENTS:
        raise SessionError("A claude-remote session runs on a cluster (target agent-sandbox)." if agent in CLUSTER_AGENTS
                           else f"A session's agent is one of {', '.join(AGENTS)} (got {agent!r}).")
    terminal_ui = agent in TERMINAL_AGENTS
    allowed = list(dict.fromkeys(allow if allow is not None else record.get("allow") or []))
    # Whatever is left of an earlier run goes; the volumes are what carry over.
    _target(cfg, name, WORKSPACE).release()

    if terminal_ui:
        config, endpoint = None, CODEX_SESSION_HOSTS if agent == "codex" else ()
    elif config_file:
        try:
            config = json.loads(Path(config_file).expanduser().read_text())
            if not isinstance(config, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as err:
            raise SessionError(f"{config_file}: {err}") from err
        endpoint: tuple[str, ...] = ()
    else:
        config = opencode_config(cfg)
        endpoint = model_endpoint(config)
    if not terminal_ui:
        endpoint = (*endpoint, *OPENCODE_HOSTS)

    # A session is reached through its gateway, so it always has one. Its model
    # calls come from the container, which is what `--egress-inject model` is for.
    cfg = replace(cfg, egress="log" if cfg.egress == "open" else cfg.egress,
                  engine="codex" if agent == "codex" else "opencode")
    if record and bool(record.get("root")) != cfg.container_root:
        raise SessionError(
            f"Session {name} was created {'with' if record.get('root') else 'without'} --root, and its files are "
            "owned accordingly. Start it the same way, or `session rm` it and start afresh."
        )
    try:
        containers.check_root(cfg, BINARY)
    except ContainerError as err:
        raise SessionError(str(err)) from err
    limits = {key: seconds(given) if given is not None else int(record.get(key) or 0)
              for key, given in (("idle", idle), ("lifetime", lifetime))}
    gateway_env = tuple(f"EGRESS_{key.upper()}={value}" for key, value in limits.items() if value)
    bind = bind or record.get("bind") or "127.0.0.1"
    port = port or record.get("port") or _free_port(bind)
    password = record.get("password") or secrets.token_urlsafe(18)
    had_terminal = record.get("terminal") or {}
    if terminal is None:
        terminal = bool(had_terminal)
    if terminal_ui:
        # The session uses the terminal as its primary UI.
        terminal, terminal_port = True, port
        inbound = [(bind, port, TERMINAL_PORT)]
    else:
        inbound = [(bind, port, UI_PORT)]
        if terminal:
            terminal_port = terminal_port or (had_terminal.get("port") if had_terminal.get("port") != port else 0) \
                or _free_port(bind)
            inbound.append((bind, terminal_port, TERMINAL_PORT))
    repo = f"{WORKSPACE}/repo" if cfg.repo_url else WORKSPACE
    label = ("--label", f"{containers.LABEL_SESSION}={name}")
    slug = f"session-{name}"

    try:
        network, proxy, flags = containers.start_egress(
            cfg, binary=BINARY, name=box, slug=slug, allow=(*endpoint, *allowed), inbound=tuple(inbound), labels=label,
            gateway_env=gateway_env,
        )
    except ContainerError as err:
        raise SessionError(str(err)) from err
    target = DockerTarget(repo=repo, container=box, binary=BINARY, owned=True, proxy=proxy, network=network)
    try:
        mounts = [arg for volume, path in volumes(name).items() for arg in ("--volume", f"{volume}:{path}")]
        # Up for as long as the gateway is: when that exits (idle, lifetime, or a crash), so does this.
        wait = ["burst-sandbox-wait", containers.gateway_address(flags), str(containers.PROXY_PORT)]
        proc = _podman(*containers.run_argv(cfg, binary=BINARY, name=box, slug=slug,
                                             network_args=[*flags, *label, *mounts])[1:], *wait)
        if proc.returncode != 0:
            raise SessionError(f"{BINARY} run {cfg.image} failed: {proc.stderr.strip()}")
        needed = (*REQUIRED_COMMANDS, TERMINAL_COMMANDS[agent].split()[0] if terminal_ui else "opencode", *(("zellij", "socat") if terminal else ()))
        if missing := target.missing_commands(needed):
            raise SessionError(f"{cfg.image} is missing: {', '.join(missing)}. See images/sandbox/Containerfile.")
        if cfg.egress_inject or mcp.inject_rules(cfg):
            containers.trust_gateway(BINARY, proxy=proxy, name=box)

        notes = []
        if cfg.repo_url:
            if git.is_repo(target):
                notes.append(f"Using the checkout already in {repo}.")
            else:
                auth = () if "git" in cfg.egress_inject else git.auth_args(cfg.repo_url, cfg)
                notes.append(git.clone(target, cfg.repo_url, auth=auth))
        if agent == "codex":
            prepare_codex_session(target, cfg, home=HOME)
            notes.append(CODEX_SIGN_IN)
        elif agent == "claude-code":
            # burst-sandbox-init composed Claude Code's config at start; the MCP servers are added to it.
            if extra := claude_json(cfg):
                proc = _podman("exec", "-e", "CLAUDE_JSON", box, "burst-sandbox-init", env=extra)
                if proc.returncode != 0:
                    raise SessionError(f"Could not add the MCP servers to Claude Code's config: {proc.stderr.strip()}")
        else:
            if (written := opencode_file(cfg, config)) is not None:
                target.run_shell(f"umask 077 && mkdir -p {shlex.quote(str(Path(OPENCODE_CONFIG).parent))} && "
                                 f"cat > {shlex.quote(OPENCODE_CONFIG)}", stdin=json.dumps(written, indent=2) + "\n", cwd="/")
            if config is None:
                notes.append(
                    f"No model configured for opencode: provider={cfg.provider} is not one the harness can describe "
                    "to it. Set one up in the UI, or pass --opencode-config FILE."
                )

        # The password, and any model key, go in by name from this process's
        # environment: they are in neither a command line nor the container's
        # own configuration.
        link = ""
        if not terminal_ui:
            serve = f"exec opencode web --hostname 0.0.0.0 --port {UI_PORT} >> /tmp/opencode.log 2>&1"
            secret_env = {"OPENCODE_SERVER_PASSWORD": password, **model_env(cfg)}
            proc = _podman("exec", "--detach", "--workdir", repo, *(arg for key in secret_env for arg in ("-e", key)),
                           box, "sh", "-c", serve, env=secret_env)
            if proc.returncode != 0:
                raise SessionError(f"Could not start opencode: {proc.stderr.strip()}")
            if not _wait_for_ui(bind, port):
                log = target.run_shell("tail -n 20 /tmp/opencode.log", check=False, cwd="/").stdout.strip()
                raise SessionError(f"opencode's UI did not come up on port {port}.\n{log}")
            link = open_in(_opencode_api(f"http://{_local(bind)}:{port}", password), repo, name, notes)
        elif agent == "claude-code" and not claude_env(cfg):
            notes.append(f"No Claude Code credential on the driver ({', '.join(CLAUDE_ENV[:2])}): log in from "
                         "the terminal, or start the session again with one set.")
        token = ""
        if terminal:
            token = start_terminal(box, repo, env=claude_env(cfg) if agent == "claude-code" else None, agent=agent)
            if not _wait_for_ui(bind, terminal_port):
                log = target.run_shell("tail -n 20 /tmp/zellij-web.log", check=False, cwd="/").stdout.strip()
                raise SessionError(f"The terminal did not come up on port {terminal_port}.\n{log}")
    except BaseException:
        target.release()
        raise

    record = {
        "name": name, "bind": bind, "port": port, "password": password,
        "repo_url": git.redact_url(cfg.repo_url), "image": cfg.image, "egress": cfg.egress,
        "started": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "root": cfg.container_root, **limits, "agent": agent, "allow": allowed, "link": link,
    }
    if terminal:
        record["terminal"] = {"port": terminal_port, "token": token, "path": terminal_session(agent)}
    save_record(cfg, name, record)
    return record, notes, False


def add_allow(cfg: HarnessConfig, name: str, entry: str) -> bool:
    """Add an entry to a session's own allowlist, for its next start. False if it had it already."""
    record = load_record(cfg, name)
    if not record:
        raise SessionError(f"No session named {name}.")
    if entry in record.get("allow", []):
        return False
    save_record(cfg, name, {**record, "allow": [*record.get("allow", []), entry]})
    return True


def stop(cfg: HarnessConfig, name: str) -> str:
    """Remove the session's containers and network. Its volumes, and so its work, stay."""
    if state(name) == "absent" and not load_record(cfg, name):
        raise SessionError(f"No session named {name}.")
    done = _target(cfg, name, WORKSPACE).release()
    return f"Stopped session {name}; its workspace is kept. {done}"


def remove(cfg: HarnessConfig, name: str) -> str:
    """Stop the session and delete its volumes and record: everything in its workspace goes."""
    _target(cfg, name, WORKSPACE).release()
    gone = [v for v in volumes(name) if _podman("volume", "rm", "--force", v).returncode == 0]
    record_path(cfg, name).unlink(missing_ok=True)
    return f"Removed session {name} and its volumes ({', '.join(gone) or 'none found'})."


def list_sessions(cfg: HarnessConfig) -> list[dict[str, str]]:
    """Every session with a record or a volume, and whether it is running."""
    names = {path.stem for path in (Path(cfg.state_dir).expanduser() / "sessions").glob("*.json")
             if load_record(cfg, path.stem).get("target") != "agent-sandbox"}  # a cluster's: cluster_session
    proc = _podman("volume", "ls", "--format", "{{.Name}}")
    for volume in proc.stdout.split() if proc.returncode == 0 else []:
        if match := re.fullmatch(r"burst-session-(.+)-work", volume):
            names.add(match[1])
    rows = []
    for name in sorted(names):
        record = load_record(cfg, name)
        running = state(name) == "running"
        rows.append({
            "name": name,
            "status": "running" if running else "stopped",
            "agent": record.get("agent") or "opencode",
            "ui": urls(record)["ui"] if running and record else "-",
            "repo": record.get("repo_url") or "-",
        })
    return rows
