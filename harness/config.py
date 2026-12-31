"""Layered configuration: defaults -> user file -> repo .harness.toml -> env -> CLI."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

CONFIG_FILENAME = ".harness.toml"
USER_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser() / "burst-harness" / "config.toml"

# Every field is settable as HARNESS_<FIELD_NAME_UPPERCASED>, which is how a
# container image gets configured: the CLI subcommand is the entrypoint, and
# everything else arrives through the pod spec.
ENV_PREFIX = "HARNESS_"
# More config files, layered over the user's (os.pathsep-separated): what
# `--config FILE` sets, so a run's own variations (one per benchmark scenario,
# say) live in their own file.
CONFIG_FILES_ENV = "HARNESS_CONFIG"

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _coerce(current: Any, raw: str, *, name: str) -> Any:
    """Parse an environment string into the shape the field already has."""
    # bool before int: bool is a subclass of int.
    if isinstance(current, bool):
        lowered = raw.strip().lower()
        if lowered in _TRUTHY:
            return True
        if lowered in _FALSY:
            return False
        raise ValueError(f"{name} must be a boolean (got {raw!r}).")
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError as err:
            raise ValueError(f"{name} must be an integer (got {raw!r}).") from err
    if isinstance(current, float):
        try:
            return float(raw)
        except ValueError as err:
            raise ValueError(f"{name} must be a number (got {raw!r}).") from err
    if isinstance(current, tuple):
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    if isinstance(current, dict):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as err:
            raise ValueError(f"{name} must be a JSON object ({err}).") from err
        if not isinstance(value, dict):
            raise ValueError(f"{name} must be a JSON object (got {raw!r}).")
        return value
    return raw


def _shaped(current: Any, value: Any, *, name: str, source: str) -> Any:
    """`value` in the type the field already has, or a ValueError naming it.

    A quoted number in a TOML file ("65536") is read as the number, as it would
    be from the environment; anything else of the wrong type is refused here
    rather than failing deep inside a run.
    """
    if isinstance(current, tuple):
        # TOML has no tuple type; match the shape of the existing value.
        if isinstance(value, (list, tuple)):
            return tuple(value)
        if isinstance(value, str):
            return _coerce(current, value, name=f"{name} in {source}")
    elif isinstance(current, bool):
        if isinstance(value, bool):
            return value
    elif isinstance(current, (int, float)):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and (isinstance(current, float) or isinstance(value, int)):
            return value
    elif isinstance(current, str):
        if isinstance(value, str):
            return value
        if name == "model_params" and isinstance(value, dict):
            # A TOML table reads better than JSON in a string; it is kept as the JSON it would be.
            return json.dumps(value)
    elif isinstance(current, dict):
        if isinstance(value, dict):
            return value
    else:
        return value
    if isinstance(value, str) and not isinstance(current, str):
        return _coerce(current, value, name=f"{name} in {source}")
    raise ValueError(f"{name} in {source} must be {_kind(current)} (got {value!r}).")


def _kind(current: Any) -> str:
    if isinstance(current, bool):
        return "true or false"
    if isinstance(current, int):
        return "a whole number"
    if isinstance(current, float):
        return "a number"
    if isinstance(current, tuple):
        return "a list"
    if isinstance(current, dict):
        return "a table"
    return "a string"


@dataclass(frozen=True)
class HarnessConfig:
    """Every knob the harness exposes. Add a field here and it is automatically
    settable from .harness.toml; add a flag in cli.py to expose it per-run."""

    # --- model ---
    # A built-in name, an installed plugin's entry-point name, or module:function.
    provider: str = "anthropic"
    # Endpoint override. Empty means the provider's own default.
    base_url: str = ""
    # Bearer-token source for an Anthropic-compatible proxy, in place of an API
    # key. A command whose stdout is the token, or a file holding it.
    token_command: str = ""
    token_file: str = ""
    # Raw JSON merged into the provider's sampling params, last. The escape
    # hatch for any knob the harness does not model (temperature, top_p, ...).
    # A TOML file may give it as a table instead.
    model_params: str = ""
    # Seconds to wait on a model request. Only llama.cpp needs it set: Strands'
    # LlamaCppModel defaults to 30s, and prompt prefill on a modest GPU can take
    # minutes. The other providers' SDKs already default to ~10 minutes.
    model_timeout: int = 600
    # How often a model request that timed out is tried again (0: give up at
    # the first). Throttling (429, 503) is retried by Strands' own backoff.
    # Every retry of either kind is logged.
    model_retries: int = 2
    # Whether the model takes images, for the view_image tool (images.py): "yes", "no", or "auto" (Anthropic's
    # models do; a llama-server is asked, and does with a vision projector loaded; other providers are taken not to).
    vision: str = "auto"
    model_id: str = "claude-opus-5-6"
    max_tokens: int = 32000
    effort: str = "high"
    thinking: bool = True
    # Strands falls back to 200K when this is unset, which would trip every
    # utilization gate at a fifth of the real window on a 1M-context model.
    context_window_limit: int = 1_000_000

    # --- other agents (harness/agents.py) ---
    # Named model profiles, [agents.NAME] tables: provider, model_id, base_url
    # and the other model settings above, plus use_for (what it is good at,
    # which is what a router or a lead goes by), delegate_to, and as a delegate
    # its prompt and read_only (see harness/agents.py). What a profile
    # leaves out is the default, not the top-level setting.
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Run as this profile rather than the top-level model (and without routing).
    agent: str = ""
    # Profiles the lead may hand work to with its delegate tool (a Strands lead, or Claude Code's headless runs).
    delegate_to: tuple[str, ...] = ()
    # A profile that picks which profile does a new task or job, from route_to
    # (all profiles but the router, when empty). Skipped when a run names its
    # model or agent; the top-level model does it when the router cannot say.
    router: str = ""
    route_to: tuple[str, ...] = ()

    # --- which agent loop ---
    # strands: the harness's own Strands agent, driven from outside the target.
    # claude-code: Claude Code running inside the target, headless or in tmux.
    # codex: Codex CLI running inside the target.
    engine: str = "strands"
    # engine=codex's credentials: "auto" (an API key, else a ChatGPT login),
    # "api-key" (OPENAI_API_KEY), or "chatgpt" (the login in state_dir/codex).
    # ChatGPT runs are serialized because Codex rotates their refresh token.
    codex_auth: str = "auto"
    # When a burst's lead is on llama.cpp and its server can't be reached as the burst starts (cli._fall_back):
    # "claude-code" runs the burst on Claude Code instead (its credentials, a subscription's token or a key, as for
    # any Claude Code run), with fallback_model ("" for Claude Code's own default); any other value names a
    # profile ([agents.NAME]) to lead it. "" (the default): no fallback, the burst finds out for itself.
    fallback_to: str = ""
    fallback_model: str = ""

    # --- where work happens ---
    target: str = "local"  # local | docker | podman | kubectl | agent-sandbox | ssh (a runner's)
    # Clone this into the target rather than expecting a checkout to be there.
    # Required for agent-sandbox, whose sandboxes start empty.
    repo_url: str = ""
    pod: str = ""
    namespace: str = ""
    container: str = ""
    kube_context: str = ""
    # target=docker/podman: attach to this container, or else start one from
    # `image` for the run and remove it afterwards.
    docker_container: str = ""
    image: str = "ghcr.io/brianporeilly/burst-harness-sandbox:main"
    # Extra `run` flags for a started container (resource limits, --network...).
    container_args: str = ""
    # Run a started container as root, with the few capabilities a package
    # manager needs, so the agent can `dnf install`. Rootless podman only: there
    # root in the container is your own unprivileged user outside it.
    container_root: bool = False
    # Network access for a started container. "open": its normal network.
    # "log" and "allowlist": no route out at all except a gateway sidecar (see
    # gateway/), which records everything that passes. "log" lets it all
    # through; "allowlist" reaches only egress_allow (plus the repo's host and
    # ANTHROPIC_BASE_URL's), over HTTPS.
    egress: str = "open"
    gateway_image: str = "ghcr.io/brianporeilly/burst-harness-gateway:main"
    # Credentials the gateway adds on the way out, so the target never holds
    # them. Needs egress = log or allowlist.
    # "git": the driver's git token, on requests to the repo being worked on.
    # Without it the harness passes the token itself, per command.
    # "model": engine=claude-code's API key or token. The target is given
    # placeholders, made real at the gateway. Without it they are written to a
    # file in the target for the run.
    egress_inject: tuple[str, ...] = ()
    # A URL the gateway POSTs each refusal to, as JSON (an ntfy topic, a chat
    # webhook). Once per destination every few minutes.
    egress_webhook: str = ""
    egress_allow: tuple[str, ...] = (
        "api.anthropic.com",
        "github.com", "*.githubusercontent.com",
        "pypi.org", "files.pythonhosted.org",
        "registry.npmjs.org",
        "crates.io", "index.crates.io", "static.crates.io",
        # Rust's API documentation, and GitHub's source archives (a tag's tarball).
        "docs.rs", "static.docs.rs", "codeload.github.com",
    )
    # Hosts added to the allowlist, without replacing egress_allow: a task's
    # own (the orchestrator's task form), or `--egress-add`.
    egress_extra: tuple[str, ...] = ()
    # A directory in a sandbox kept between sandboxes (a shared volume): the
    # agent's builds keep their downloads and output there, so a burst does not
    # build again what the last one built. For Rust: CARGO_HOME is
    # BUILD_CACHE/cargo, and each repo's CARGO_TARGET_DIR is
    # BUILD_CACHE/target/<repo>. Unset, or not there in the sandbox: nothing.
    build_cache: str = ""
    # Pruning it at the start of each burst (harness/cache_prune.py): a crate's
    # output built more than build_cache_days days ago is removed once the crate
    # has been built since with something changed, and a repo's output is kept
    # under build_cache_max_gb by removing what was built longest ago. 0: never.
    build_cache_days: int = 3
    build_cache_max_gb: int = 30
    # And every repo's output together kept under build_cache_total_gb (keep it
    # below the volume's size), what was built longest ago in any repo removed
    # first. 0: no limit but each repo's.
    build_cache_total_gb: int = 150
    # MCP servers the agent connects to, as NAME=URL (remote ones, over HTTPS):
    # say, context7=https://mcp.context7.com/mcp. A key in the driver's
    # <NAME>_API_KEY is sent as a bearer token; <NAME>_BASIC_AUTH, as
    # user:secret, with Basic auth. See harness/mcp.py.
    mcp: tuple[str, ...] = ()
    # Git hosts besides github.com, as NAME=https://host: each a Forgejo (or
    # Gitea), say forgejo=https://forgejo.example.com. A repo there is cloned and
    # pushed with the credential <NAME>_TOKEN, and its PRs opened and read
    # through the forge's API. See harness/forge.py.
    forges: tuple[str, ...] = ()
    # Hosts of your own to run on, as NAME=URL (harness/runner.py): ssh://user@host for a plain host,
    # podman+ssh://user@host/SOCKET or docker+ssh://user@host for its container engine. `runner` picks one,
    # and with it the target (ssh, podman or docker); <NAME>_SSH_KEY and <NAME>_SSH_KNOWN_HOSTS are its key.
    runners: tuple[str, ...] = ()
    runner: str = ""
    # A plain host's directory an earlier run kept, to attach to (as docker_container is a container).
    runner_workdir: str = ""
    kubectl: str = "kubectl"
    # target=agent-sandbox (kubernetes-sigs/agent-sandbox)
    pool: str = ""
    # The pool `--root` sessions are claimed from: its template runs pods as
    # root in a user namespace (hostUsers: false), so root there is an
    # unprivileged uid on the node. Unset: --root is refused on a cluster.
    root_pool: str = ""
    # Other pools an orchestrator's task may choose, by name, in place of `pool`: one whose template runs another
    # image, such as the sandbox with .NET and Godot (images/sandbox, target dotnet). Kept on their templates
    # along with `pool` (recycle-warm).
    task_pools: tuple[str, ...] = ()
    claim_name: str = ""
    # Hard deadline on a claim: the controller deletes it after this even if the
    # driver died mid-burst. Longer than any burst, shorter than forgotten.
    claim_ttl: int = 4 * 3600
    # How long a burst waits for its claimed sandbox to be ready, not counting
    # the time its node spends pulling the image.
    claim_ready_timeout: int = 900
    # The longest it waits in all when the image is being pulled: a new one's
    # first pull onto a node, after a release, can take many minutes. No longer
    # than claim_ready_timeout: a pull gets no extra time.
    claim_pull_timeout: int = 2700
    # The cluster's shared egress gateway: the URL of its control API, which
    # every claimed sandbox is registered with (harness/gateway_control.py).
    # Its token comes from HARNESS_GATEWAY_TOKEN, or this file. Unset: claimed
    # sandboxes have no gateway, and egress settings do not apply to them.
    gateway_control: str = ""
    gateway_token_file: str = ""
    # `harness session` on agent-sandbox: each session's UI (and terminal) gets
    # a host name under session_domain, routed by an HTTPRoute attached to
    # session_route_parent (NAMESPACE/GATEWAY/LISTENER) and sent to
    # session_route_backend (SERVICE:PORT, the gateway's EGRESS_INBOUND_HTTP),
    # which passes it to the sandbox. The domain needs a wildcard DNS record and
    # certificate at that Gateway. session_route_annotations (KEY=VALUE, ...)
    # go on each route: say, to keep an uptime checker that probes every route
    # from counting as a session's activity (and holding off --idle).
    session_domain: str = ""
    session_route_parent: str = ""
    session_route_backend: str = "burst-gateway:8080"
    session_route_annotations: tuple[str, ...] = ()
    # The cluster signs people in on the session routes (an Envoy Gateway
    # SecurityPolicy that selects them by label): the harness then has Envoy
    # add each UI's own password or token, so the browser needs neither. A
    # session is refused unless such a policy is there. See cluster_session.py.
    session_sign_in: bool = False
    # Where the orchestrator is reached (https://orchestrator.example.com), for a claude-remote session that
    # creates tasks there (harness/remote_session.py).
    orchestrator_url: str = ""
    # Keep the claim or started container after a terminal state (to inspect it).
    keep_claim: bool = False

    # --- engine=claude-code ---
    # Claude Code permission mode for headless runs: default | acceptEdits | plan |
    # bypassPermissions (anything, without asking: sandboxed targets only).
    # What it may run beyond that comes from your settings (claude_settings).
    claude_permission_mode: str = "acceptEdits"
    # Driver-side JSON files merged into the target's ~/.claude.json and
    # ~/.claude/settings.json (over the image's defaults) before the run.
    claude_json: str = ""
    claude_settings: str = ""
    # Extra arguments for every `claude` invocation, e.g. "--model opus".
    claude_args: str = ""
    # Claude Code's effort (`claude --effort`): low, medium, high, xhigh or max. Empty: Claude Code's own default.
    # (`effort` above is the Messages API's, for the Strands engine on Anthropic.)
    claude_effort: str = ""
    # Claude Code's own attribution in what it commits and the PRs it opens (a
    # trailer on each commit, a line at the end of a PR's description). false
    # leaves both out.
    claude_attribution: bool = True
    # How full Claude Code's context gets, in tokens, before it compacts the conversation
    # (CLAUDE_CODE_AUTO_COMPACT_WINDOW; Claude Code takes 100000 at the least). Its own default, on a model with
    # a 1M window, is about 967K: every model call re-reads all of that, and one burst of a project read 20M
    # tokens that way. The record in the repo (PLAN.md, PROGRESS.md, the task document) carries what a burst
    # needs, not its conversation. 0: Claude Code's own.
    claude_compact_window: int = 200000

    # --- git / PR ---
    base_branch: str = "main"
    branch_prefix: str = "harness/"
    protected_branches: tuple[str, ...] = ("main", "master")
    remote: str = "origin"
    pr_draft: bool = False
    # A fresh container has no git identity, so `git commit` fails outright.
    # Empty means "use whatever git already resolves".
    git_user_name: str = ""
    git_user_email: str = ""
    auto_push: bool = True

    # --- state ---
    docs_dir: str = "docs/tasks"
    doc_max_bytes: int = 6144
    # Absolute by default so the harness never writes into the target repo and
    # snapshots can't be committed by accident. A relative value resolves
    # against the repo root instead.
    state_dir: str = "~/.burst-harness"
    skills_dir: str = ".harness/skills"
    # Skills of your own, as the driver's paths: each a skill (a directory with a SKILL.md) or a folder of them,
    # for every engine (harness/skills.py). For what belongs to your setup, not a repo: never a repo's setting.
    skills: tuple[str, ...] = ()
    # The repo's own instructions for agents, added to the agent's prompt (repo_rules.py): the first of these
    # files the repo has, at its root. Empty: none read.
    repo_instructions: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")
    repo_instructions_max_bytes: int = 16384
    # Where a headless burst starts from (handover.py): "repo", a fresh conversation given the task document
    # and git as they are now; or "snapshot", the previous burst's conversation restored. `chat` restores it.
    resume_from: str = "repo"

    # --- context / tokens ---
    offload_max_result_tokens: int = 2500
    offload_preview_tokens: int = 1000
    # Messages kept; past it the oldest are cut back to half (see agent.ChunkedWindow).
    window_size: int = 200
    pin_first: int = 2
    proactive_compression: bool = True
    cache_ttl: str = "1h"

    # --- loop ---
    # Limits on one burst (budget.py), 0 for none: its model calls and approximate dollars, its delegates'
    # included, and its minutes. One reached pauses the burst for review.
    max_model_calls: int = 0
    max_cost_usd: float = 0.0
    max_burst_minutes: int = 0
    # A sandbox with a deadline (an agent-sandbox claim's) pauses the burst this long before it, whatever the
    # limits above: long enough to commit and push.
    deadline_margin_minutes: int = 15
    # The same tool call failing the same way (loops.py): told to change approach at loop_warn times, stopped
    # (a burst paused for review) at loop_stop. 0 turns either off.
    loop_warn: int = 3
    loop_stop: int = 5
    # Replies that keep restating the same thing (loops.Repeats): the model is told it is settled.
    repeat_notice: bool = True
    # Going round in a cycle with every call working (loops.Cycles): of the last cycle_window tool calls, at least
    # cycle_ratio repeated calls already made (the same tool, the same input, a browser's element references
    # aside). The model is told to step back; at the cycle_stop-th time running, the agent is stopped (0: never).
    # cycle_window 0 turns it off. Set from replays of 422 local-llm-benchmark runs: the loosest that stopped no
    # good run (one notch looser, ratio 0.5 or window 30, did; stopping at the 2nd time did too).
    cycle_window: int = 50
    cycle_ratio: float = 0.6
    cycle_stop: int = 3
    # Under each `Tool #N` line in the log, what the call was and how it went (tool_log.py), cut at this many
    # characters. 0: neither line.
    tool_log_chars: int = 160
    # The seconds a shell call may take when the model gives no timeout of its own: the Strands shell's
    # default, and Claude Code's Bash tool's (its maximum raised to match). The prompt says so.
    shell_timeout: int = 120
    # The most seconds a shell call may take, whatever timeout the model gives it: a longer one is cut to this,
    # and counted (metrics' `shell_timeout_capped`). The Strands shell's timeout, and Claude Code's Bash tool's. A
    # `timeout 1200` inside the command itself is not seen. 0: no cap.
    shell_timeout_max: int = 0
    # What the harness does with outwait's `ow suggest` on the agent's shell commands (ow_policy.py): "off",
    # "prompt" (a paragraph about ow in the system prompt), "advise" (the paragraph, and ow's suggestion added
    # to a flagged command's result), or "refuse" (the paragraph, and a command ow can replace exactly is not
    # run; the model is told what to run instead), or "run" (Strands only: the paragraph, and such a command runs
    # as ow's replacement for it, the build as a job). For measuring them against each other: metrics' `ow`.
    ow_hook: str = "off"
    # The paragraph about ow, in every mode but off: "default" is the harness's own (ow_hook.NOTE), anything else
    # is used as it is, and "" is no paragraph.
    ow_note: str = "default"
    # Tell ow how long each shell call may run (OUTWAIT_SHELL_TIMEOUT) with ow_hook off too, where ow 0.5.0 or later
    # is installed: for a repo whose own recipes run their long commands through ow when that is set (README).
    ow_tell_limit: bool = False
    # This many tool calls with nothing recorded (steering.py): the next tool result says to record. 0: never.
    record_nudge_calls: int = 40
    # A burst that ends after real work having recorded nothing is sent back once to record (steering.py).
    record_send_back: bool = True
    # The documentation guidance in the prompt (steering.py): "diataxis", "none", or a path to a file in the repo
    # describing the project's own style.
    docs_style: str = "diataxis"
    max_fixup_attempts: int = 3
    require_clean_tree: bool = True
    # Each burst's transcript (transcript.py) is written to the driver's state directory; the newest this many
    # are kept for each task. 0: none written.
    transcripts_kept: int = 20
    # Merge the base branch into the task's as each burst resumes it, and again before its PR (base_branch.py), so a
    # conflict is the model's to resolve while it works rather than yours to find when merging.
    merge_base: bool = True
    # A command finish_with_pr runs in the repo before anything is pushed (its tests, say: `uv run pytest -q`).
    # Failing, the PR is refused with its output for the model to fix; after max_fixup_attempts failures it is
    # told to pause_for_review instead. Stopped after check_timeout seconds. Empty: no check.
    check_command: str = ""
    check_timeout: int = 900
    # A command the harness runs in the repo before each burst's model starts (installing its dependencies,
    # say: `uv sync`). Its result and the end of its output go into the burst's first prompt; a failure is
    # the model's to deal with, not the end of the burst. Stopped after setup_timeout seconds. Empty: none.
    setup_command: str = ""
    setup_timeout: int = 1800
    # A profile ([agents.NAME]) that reviews the change, read-only, before a PR opens (review.py). Its findings go
    # back to the lead once; the PR's body carries the review. Not a repo's to set: it says where requests go.
    review_with: str = ""
    # The review's own limits (review.py): told to report when it is nearly at one, stopped at it.
    review_max_minutes: int = 20
    review_max_calls: int = 30
    # A review of an open PR asked for from the orchestrator (`harness review`, review.of_pr): its own limits, a
    # whole PR's diff being more to read than one burst's.
    pr_review_max_minutes: int = 30
    pr_review_max_calls: int = 60

    @classmethod
    def load(
        cls,
        repo_toml: str | None = None,
        overrides: dict[str, Any] | None = None,
        *,
        user_config: Path | None = USER_CONFIG,
        job: dict[str, Any] | None = None,
    ) -> "HarnessConfig":
        """Build config in increasing order of specificity.

        defaults -> the user's config file -> HARNESS_CONFIG's files (--config)
        -> the repo's .harness.toml -> HARNESS_* env vars -> CLI flags. Env beats the repo file so a deployment
        can override a repo's checked-in preference; CLI beats everything because
        it is the most specific.

        The repo file is limited to REPO_SETTABLE: it is written by whoever
        controls the repo, and settings like token_command or base_url would let
        it run commands on, or redirect credentials from, the driver.

        A job's settings (`job`, from its job.toml) go between the user's file
        and the repo's. They are not limited: a job is the user's own
        configuration, like their config file.
        """
        cfg = cls()
        if user_config is not None and user_config.is_file():
            cfg = cfg._merge(tomllib.loads(user_config.read_text()), source=str(user_config))
        for extra in filter(None, os.environ.get(CONFIG_FILES_ENV, "").split(os.pathsep)):
            path = Path(extra).expanduser()
            if not path.is_file():
                raise ValueError(f"No config file at {path} ({CONFIG_FILES_ENV}, or --config).")
            cfg = cfg._merge(tomllib.loads(path.read_text()), source=str(path))
        if job:
            cfg = cfg._merge(job, source="job.toml")
        if repo_toml:
            values = tomllib.loads(repo_toml)
            if refused := sorted(set(values) - REPO_SETTABLE):
                raise ValueError(
                    f"{CONFIG_FILENAME} may not set: {', '.join(refused)}. Those are driver "
                    f"settings; put them in {USER_CONFIG}, HARNESS_* env vars, or flags."
                )
            cfg = cfg._merge(values, source=CONFIG_FILENAME)
        cfg = cfg._merge(cfg._env_values(), source="environment")
        if overrides:
            cfg = cfg._merge({k: v for k, v in overrides.items() if v is not None}, source="command line")
        from . import agents
        from .forge import forges
        from .mcp import servers
        servers(cfg)  # a bad entry fails here, not halfway through starting a sandbox
        forges(cfg)
        agents.check(cfg)
        from .runner import resolve
        return resolve(cfg)

    def _env_values(self) -> dict[str, Any]:
        """Read HARNESS_* overrides, coerced to each field's type."""
        found: dict[str, Any] = {}
        for name in (item.name for item in fields(self)):
            raw = os.environ.get(ENV_PREFIX + name.upper())
            if raw is not None:
                found[name] = _coerce(getattr(self, name), raw, name=ENV_PREFIX + name.upper())
        return found

    @classmethod
    def env_var_names(cls) -> list[str]:
        """Every recognised environment variable, for documentation and --help."""
        return [ENV_PREFIX + f.name.upper() for f in fields(cls())]

    def _merge(self, values: dict[str, Any], *, source: str) -> "HarnessConfig":
        known = {f.name: f for f in fields(self)}
        unknown = set(values) - set(known)
        if unknown:
            raise ValueError(
                f"Unknown setting(s) in {source}: {', '.join(sorted(unknown))}. "
                f"Valid settings: {', '.join(sorted(known))}"
            )
        coerced: dict[str, Any] = {}
        for key, value in values.items():
            coerced[key] = _shaped(getattr(self, key), value, name=key, source=source)
        if "agents" in coerced:  # profiles add up across files, each named one replaced whole
            coerced["agents"] = {**self.agents, **coerced["agents"]}
        return replace(self, **coerced)

    def resolve_state_dir(self, name: str) -> Path:
        """Where snapshots and offloaded blobs live. Always harness-side.

        The conversation snapshot belongs to whoever runs the harness, not to the
        pod being driven -- a pod is disposable and the snapshot must outlive it.
        """
        return Path(self.state_dir).expanduser() / name


# What a repo's own .harness.toml may set: how work on that repo is done, never
# where it runs, what it authenticates with, or what the driver executes.
REPO_SETTABLE = frozenset({
    "model_id", "max_tokens", "effort", "thinking", "context_window_limit",
    "base_branch", "branch_prefix", "protected_branches", "remote", "pr_draft",
    "git_user_name", "git_user_email", "auto_push",
    "docs_dir", "doc_max_bytes", "skills_dir", "repo_instructions", "repo_instructions_max_bytes", "resume_from",
    "offload_max_result_tokens", "offload_preview_tokens", "window_size", "pin_first",
    "proactive_compression", "cache_ttl",
    "max_fixup_attempts", "require_clean_tree", "merge_base", "check_command",
    "check_timeout",
    "setup_command", "setup_timeout", "record_nudge_calls", "record_send_back", "docs_style",
    "ow_tell_limit",
})
