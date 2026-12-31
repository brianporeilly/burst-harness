"""engine=claude-code: Claude Code does the work inside the target; the harness
does everything around it.

The harness still claims or starts the target, clones, creates the branch,
commits, pushes, opens the PR from the driver, and releases the target. What
changes is the agent loop: instead of a Strands agent driven from outside,
`claude` runs in the target --

* headless (`start`, `resume`, `run`): ``claude -p`` with ``--output-format
  stream-json``, streamed back and summarised. Claude cannot call the harness's
  terminal-state tools, so it ends by writing an outcome file
  (``.harness/outcome.json``: finish, pause, or abandon) that the harness then
  applies exactly as the Strands tools would.
* interactive (`chat`): ``claude`` in a tmux session, attached to this terminal.
  Detach with the usual tmux keys and the session keeps running; `chat` again
  reattaches. When the session ends, its outcome (or, failing that, a pause if
  work is uncommitted) is applied.

Permissions are Claude Code's own: headless runs use ``claude_permission_mode``
(default ``acceptEdits``), and what else Claude may run comes from the settings
you supply (``claude_settings``, merged into the target's
``~/.claude/settings.json``). ``bypassPermissions`` lets Claude run anything
without asking, which is what a sandbox is for: it is refused on the local
target, where Claude would run as you on your machine, and orchestrator tasks
(always in a sandbox) use it. The harness answers no prompts on your behalf.
The git rules (git_policy.py) are added to every invocation as a PreToolUse
hook via ``--settings``; a hook that refuses a command blocks it in every
permission mode, bypassPermissions included. With ``claude_attribution =
false`` the same settings leave out Claude Code's attribution, in commits and
in PR descriptions; being given on the command line, they win over any file's.

With ``delegate_to``, Claude Code leads and hands pieces of the work to Strands
profiles through a ``delegate`` tool: headless runs then go through the Claude
Agent SDK, its tool answered by the driver (see claude_lead.py).

Credentials: unlike the Strands engine, the agent loop runs *in* the target, so
model credentials must be there while it runs. They are written to a 0600 file
in the target from the driver's environment (never argv) and removed afterwards.
The git token still never enters the target.

With ``egress_inject = model`` they are not there either: the file holds
placeholders, and the target's gateway puts the real credential in their place
on requests to the API (see containers.py).

A provider plugin with a ``target_endpoint`` (models.py) replaces all of that:
Claude Code talks to the plugin's endpoint (ANTHROPIC_BASE_URL), and none of
the driver's Anthropic settings are passed. Its token, which may last only an
hour, is in a 0600 file that Claude Code reads through ``apiKeyHelper``, asking
again every few minutes and after a 401; a thread on the driver asks the
plugin for the token while Claude Code runs (at half its remaining life, and
at least once a minute) and rewrites the file when it changes. Not yet with
``egress_inject = model``, which is refused.
"""

from __future__ import annotations

import json
import shlex
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import (agents, budget, credentials, git, git_policy, mcp, models, ow_hook, ow_policy, skills, terminal,
               transcript)
from .agent_sandbox import label_value
from .claude_usage import ClaudeUsage
from .containers import MODEL_CREDENTIALS
from .context import HarnessContext
from .exec_target import LocalTarget, SubprocessTarget
from .task_outcome import BAD_OUTCOME, NO_OUTCOME, TaskOutcome

from .task_outcome import OUTCOME_PATH as OUTCOME_PATH
# Harness-owned scratch space in a remote target. Outside the repo, so nothing
# here can be committed.
REMOTE_DIR = "/tmp/burst-harness"
ENV_FILE = f"{REMOTE_DIR}/claude.env"
# Forwarded from the driver's environment into a remote target, when set.
CREDENTIAL_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
# A provider plugin's target endpoint: its token, which Claude Code reads with apiKeyHelper this often (and
# after a 401), and the longest the driver goes without asking the plugin for it.
TOKEN_FILE = f"{REMOTE_DIR}/model-token"
# The MCP servers with their keys' headers, when no gateway adds them (mcp.direct()): a file, never argv.
MCP_FILE = "mcp.json"
SKILLS_PLUGIN = "skills-plugin"  # the `skills` setting's, as a plugin given with --plugin-dir
OW_LOG = "ow-log.jsonl"  # ow_hook's record (ow_policy.py), written by its hook
BASH_MAX_MS = 600_000  # Claude Code's own most for a Bash call
HELPER_TTL_MS = 5 * 60 * 1000
REFRESH_MAX_SECONDS = 60

# A burst stopped by the plan's limit (a subscription's window refusing calls): paused, to carry on once it resets.
PLAN_LIMIT = "Stopped at Claude's plan limit: its {window} window is refusing calls{resets}."
PLAN_NEXT_STEP = ("Stopped at Claude's plan limit ({window} window{resets}). Continue once it has reset, to carry on "
                  "from here.")


# Claude Code's headless permission modes; BYPASS runs anything without asking, only in a sandbox.
BYPASS = "bypassPermissions"
PERMISSION_MODES = ("default", "acceptEdits", "plan", BYPASS)


class ClaudeCodeError(RuntimeError):
    """The target cannot run Claude Code, or its setup failed."""


class TokenKeeper:
    """Keeps a target endpoint's token current in a file in the target, while Claude Code runs."""

    def __init__(self, endpoint: models.TargetEndpoint, write: Callable[[str], None]) -> None:
        self.endpoint, self.write = endpoint, write
        self.current = ""
        self.expires: float | None = None
        self.stopping = threading.Event()
        self.thread: threading.Thread | None = None

    def refresh(self) -> None:
        """Ask the plugin for the token, and write it if it changed."""
        got = self.endpoint.token()
        token, expires = (got, None) if isinstance(got, str) else (getattr(got, "token", ""), getattr(got, "expires_at", None))
        if not isinstance(token, str) or not token.strip():
            raise ClaudeCodeError("the provider's target endpoint gave no token")
        if token != self.current:
            self.write(token.strip())
            self.current = token
        self.expires = float(expires) if expires is not None else None

    def delay(self) -> float:
        """Until the next ask: half the token's remaining life, at least a second, at most REFRESH_MAX_SECONDS."""
        if self.expires is None:
            return REFRESH_MAX_SECONDS
        return max(1.0, min(REFRESH_MAX_SECONDS, (self.expires - time.time()) / 2))

    def start(self) -> None:
        self.refresh()  # the first token, before Claude Code starts: a failure here stops the burst
        self.thread = threading.Thread(target=self._keep, name="token-keeper", daemon=True)
        self.thread.start()

    def _keep(self) -> None:
        while not self.stopping.wait(self.delay()):
            try:
                self.refresh()
            except Exception as err:  # noqa: BLE001 -- said, and tried again; Claude Code has the last token
                self.expires = None
                print(f"! Could not refresh the model endpoint's token: {type(err).__name__}: {err}", file=sys.stderr)

    def stop(self) -> None:
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(timeout=10)


class ClaudeCodeEngine(TaskOutcome):
    """Runs one task's Claude Code sessions in `ctx.target`."""

    # Keeping a provider plugin's endpoint token current, from prepare() to cleanup(); None without one.
    keeper: TokenKeeper | None = None
    # delegate(to, task) for cfg.delegate_to's profiles, from prepare(); None without them.
    delegate: Callable[[str, str], str] | None = None
    # The MCP servers' config with their keys, when no gateway adds them (prepare()); "" otherwise.
    mcp_file: str = ""
    # ow_hook's check (ow_policy.py, run as a hook) and its record, in advise and refuse; "" otherwise.
    ow_path: str = ""
    bash_default: int | None = None  # shell_default(), once looked up
    ow_log: str = ""
    skills_dir: str = ""  # the target's copy of your skills, as a plugin

    def __init__(self, ctx: HarnessContext) -> None:
        if not isinstance(ctx.target, SubprocessTarget):
            raise ClaudeCodeError(f"engine=claude-code cannot drive {ctx.target.describe()}.")
        self.ctx = ctx
        self.target: SubprocessTarget = ctx.target
        self.remote = not isinstance(ctx.target, LocalTarget)
        # The target's place for the harness's files: REMOTE_DIR, but a run's own directory on a shared host.
        self.dir = getattr(ctx.target, "scratch", REMOTE_DIR) if self.remote else REMOTE_DIR
        self.env_file, self.token_file = f"{self.dir}/claude.env", f"{self.dir}/model-token"
        self.has_env_file = False
        self.hook_path = ""
        self.result: dict[str, Any] | None = None
        self.cost = 0.0
        self.turns = 0
        # For HARNESS_RESULT's metrics (metrics.py), summed over the burst's `claude` runs.
        self.usage: dict[str, int] = {}
        self.api_ms = 0
        self.tool_calls = 0
        self.tool_errors = 0
        self.compactions = 0  # Claude Code's own compactions of its conversation (claude_compact_window)
        self.seen = ClaudeUsage()  # the rest of what it says of its usage: per model, the plan, the largest prompt
        # Where the running claude's process id is kept, and whether the harness ended it (_end): once its outcome
        # is written and its turn is over, or when the burst's time is up.
        self.pid_file = f"{self.dir}/claude-{uuid.uuid4().hex[:12]}.pid"
        self.ended = False
        # The plan's window that refused Claude's calls, and when it resets (ClaudeUsage.rejected): the burst pauses.
        self.plan_limit: tuple[str, str | None] | None = None
        # The project tool (project_tool.py), in a project or its setup round: where it is put, and whether it was.
        self.project_dir = f"{self.dir}/project" if self.remote else str(self.state_dir() / "project")
        self.project_tool = f"{self.project_dir}/project_tool.py"
        self.has_project_tool = False

    # --- setup -----------------------------------------------------------

    def prepare(self) -> None:
        """Check the target, install the git hook and credentials, apply your config."""
        cfg = self.ctx.cfg
        if cfg.claude_permission_mode not in PERMISSION_MODES:
            raise ClaudeCodeError(f"claude_permission_mode is one of {', '.join(PERMISSION_MODES)}, "
                                  f"not {cfg.claude_permission_mode!r}.")
        if cfg.claude_permission_mode == BYPASS and not self.remote:
            raise ClaudeCodeError(f"claude_permission_mode {BYPASS} runs anything without asking: only in a sandbox "
                                  "(a container or a cluster target), not on the local target.")
        if cfg.ow_hook == "run":
            raise ClaudeCodeError("ow_hook = run is for the Strands engine only, so far: use advise or refuse.")
        if missing := self.target.missing_commands(("claude", "python3")):
            raise ClaudeCodeError(
                f"engine=claude-code needs {', '.join(missing)} in {self.target.describe()} "
                "(the burst-harness-sandbox image has both)."
            )
        self._exclude_outcome()
        if getattr(self.ctx, "project", False) or getattr(self.ctx, "setup_round", False):
            self._install_project_tool()
        mcp.check_keys(cfg)
        if found := skills.found(cfg):
            # Your skills, as a plugin for this run only: Claude Code's own config is left as it is.
            self.skills_dir = f"{self.dir}/{SKILLS_PLUGIN}" if self.remote else str(self.state_dir() / SKILLS_PLUGIN)
            self.target.run_shell(f"rm -rf {shlex.quote(self.skills_dir)}", check=False, cwd="/")
            for path, content in skills.uploads(found, self.skills_dir, plugin=True).items():
                self._upload(path, content)
            print(f"Skills of your own: {', '.join(skill.name for skill in found)}.")
        if mcp.direct(cfg):
            # No gateway to add the servers' keys: Claude Code sends them, from a file only its user can read.
            self.mcp_file = f"{self.dir}/{MCP_FILE}" if self.remote else str(self.state_dir() / MCP_FILE)
            self._upload(self.mcp_file, json.dumps(mcp.claude(cfg)))
            print(f"MCP keys: no gateway to add them, so Claude Code sends them itself ({self.mcp_file}, for the run).")
        if cfg.delegate_to:
            from .agent import delegate_function
            from .claude_lead import SERVER

            if SERVER in mcp.servers(cfg):
                raise ClaudeCodeError(f"mcp {SERVER} is the name of the harness's own server, for delegate_to: "
                                      "rename yours.")
            state_dir = self.state_dir()
            state_dir.mkdir(parents=True, exist_ok=True)
            self.delegate = delegate_function(self.target, cfg, self.ctx.delegated, str(state_dir),
                                              record=transcript.of(self.ctx))
            print(f"Claude Code may delegate to: {', '.join(agents.describe(cfg, n) for n in cfg.delegate_to)}.")
        if not self.remote:
            # Local: Claude runs as you, with your own ~/.claude config and
            # environment. The harness does not touch either.
            self.hook_path = git_policy.__file__
            if cfg.ow_hook in ow_policy.CHECKED:
                self.ow_path, self.ow_log = ow_policy.__file__, str(self.state_dir() / OW_LOG)
                self._upload(self.ow_log, "")
            if cfg.claude_json or cfg.claude_settings:
                print("Local target: ignoring claude_json/claude_settings; your own ~/.claude config applies.")
            return

        self._upload(f"{self.dir}/git_policy.py", Path(git_policy.__file__).read_text())
        self.hook_path = f"{self.dir}/git_policy.py"
        if cfg.ow_hook in ow_policy.CHECKED:
            self.ow_path, self.ow_log = f"{self.dir}/ow_policy.py", f"{self.dir}/{OW_LOG}"
            self._upload(self.ow_path, Path(ow_policy.__file__).read_text())
            self._upload(self.ow_log, "")

        endpoint = models.target_endpoint(cfg)
        if endpoint is not None:
            # The plugin's endpoint and token, and none of the driver's Anthropic settings: a developer's
            # shell often has its own ANTHROPIC_BASE_URL, and mixing the two sends credentials astray.
            if "model" in cfg.egress_inject:
                raise ClaudeCodeError(f"provider {cfg.provider} gives Claude Code its own endpoint and token, "
                                      "which egress_inject = model cannot hold yet: drop model from egress_inject.")
            self.keeper = TokenKeeper(endpoint, lambda token: self._upload(self.token_file, token))
            self.keeper.start()
            creds = {"ANTHROPIC_BASE_URL": endpoint.base_url, "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": str(HELPER_TTL_MS),
                     **endpoint.env}
            print(f"Claude Code talks to {endpoint.base_url} (provider {cfg.provider}), its token kept current.")
        else:
            creds = {name: value for name in CREDENTIAL_VARS if (value := credentials.get(name))}
        if "model" in cfg.egress_inject:
            # The gateway holds the real ones and swaps them in for these.
            creds = {name: MODEL_CREDENTIALS[name][1] if name in MODEL_CREDENTIALS else value
                     for name, value in creds.items()}
            print("Model credentials stay at the gateway; the target has placeholders.")
        if creds or self.target.env:
            # With what the target gives the agent (build_cache), which Claude's commands inherit.
            values = {**dict(self.target.env), **creds}
            self._upload(self.env_file, "".join(f"export {k}={shlex.quote(v)}\n" for k, v in values.items()))
            self.has_env_file = True
        if not creds:
            print(
                f"! No {' / '.join(CREDENTIAL_VARS[:2])} in the driver's environment; "
                "Claude Code will use whatever login the target already has.",
                file=sys.stderr,
            )

        seeds = []
        for flag, source in (("--claude-json", cfg.claude_json), ("--settings", cfg.claude_settings)):
            if not source:
                continue
            path = Path(source).expanduser()
            try:
                content = path.read_text()
                if not isinstance(json.loads(content), dict):
                    raise ValueError("not a JSON object")
            except (OSError, ValueError) as err:
                raise ClaudeCodeError(f"{path}: {err}") from err
            remote = f"{self.dir}/seed-{flag.strip('-')}.json"
            self._upload(remote, content)
            seeds += [flag, remote]
        if seeds:
            if self.target.missing_commands(("burst-sandbox-init",)):
                raise ClaudeCodeError(
                    "claude_json/claude_settings need burst-sandbox-init in the target "
                    "(the burst-harness-sandbox image has it)."
                )
            self.target.run_shell(shlex.join(["burst-sandbox-init", *seeds]), cwd="/")
            print("Applied your Claude Code config to the target.")

    def cleanup(self) -> None:
        """Remove the credentials file from a remote target, and the endpoint's token with its keeper."""
        self.ctx.lead_metrics = self.metrics()  # report() isn't reached when the run, or this, raises
        if self.keeper is not None:
            self.keeper.stop()
            self.keeper = None
            self.target.run_shell(f"rm -f {shlex.quote(self.token_file)}", check=False, cwd="/")
        if self.has_env_file:
            self.target.run_shell(f"rm -f {shlex.quote(self.env_file)}", check=False, cwd="/")
            self.has_env_file = False
        if self.mcp_file:
            self.target.run_shell(f"rm -f {shlex.quote(self.mcp_file)}", check=False, cwd="/")
            self.mcp_file = ""
        if self.skills_dir:
            self.target.run_shell(f"rm -rf {shlex.quote(self.skills_dir)}", check=False, cwd="/")
            self.skills_dir = ""
        self.target.run_shell(f"rm -f {shlex.quote(self.pid_file)}", check=False, cwd="/")
        if self.has_project_tool:
            self._count_project_records()
            self.target.run_shell(f"rm -rf {shlex.quote(self.project_dir)}", check=False, cwd="/")
            self.has_project_tool = False

    def shell_default(self) -> int:
        """The seconds a Bash call gets when it gives no timeout: shell_timeout when it is set (hook_settings gives
        the Bash tool it), else the target's BASH_DEFAULT_TIMEOUT_MS, at most its BASH_MAX_TIMEOUT_MS (Claude
        Code's own 10 minutes when unset): the sandbox image's is 30 minutes. Claude Code's own 2 minutes
        without either. At most shell_timeout_max."""
        cfg = self.ctx.cfg
        if cfg.shell_timeout != ow_hook.DEFAULT_SHELL_TIMEOUT:
            return ow_hook.capped(cfg, cfg.shell_timeout)
        if self.bash_default is None:
            found = self.target.run_shell('printf "%s,%s" "${BASH_DEFAULT_TIMEOUT_MS:-}" "${BASH_MAX_TIMEOUT_MS:-}"',
                                          check=False, cwd="/")
            given, _, most = found.stdout.strip().partition(",") if found.returncode == 0 else ("", "", "")
            if given.isdigit() and int(given) > 0:
                cap = int(most) if most.isdigit() and int(most) > 0 else BASH_MAX_MS
                self.bash_default = max(1, min(int(given), cap) // 1000)
            else:
                self.bash_default = ow_hook.DEFAULT_SHELL_TIMEOUT
        return ow_hook.capped(cfg, self.bash_default)

    def ow_limit(self) -> int:
        """The seconds ow is told a Bash call may run, for its waits to end before that: the default, and at most
        the 10 minutes Claude Code gives a command in the background. One value for every call: only rewriting
        the model's command could give each its own, and permission rules go by the command. A call with a
        shorter timeout of its own loses nothing, as Claude Code moves it to the background."""
        return min(self.shell_default(), BASH_MAX_MS // 1000)

    def hook_settings(self) -> str:
        cfg = self.ctx.cfg
        command = shlex.join([
            "python3", self.hook_path,
            "--protected", ",".join(cfg.protected_branches),
            "--remote", cfg.remote, "--base", cfg.base_branch,
        ])
        settings: dict[str, Any] = {"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": command}]}
        ]}}
        if self.ow_path:
            # refuse: before the command, as the git rules are; advise: after it, adding to its result.
            phase, event = ("pre", "PreToolUse") if cfg.ow_hook == "refuse" else ("post", "PostToolUse")
            ow = shlex.join(["python3", self.ow_path, "--mode", cfg.ow_hook, "--phase", phase, "--log", self.ow_log,
                             "--shell-timeout", str(self.shell_default()),
                             "--ow-limit", str(self.ow_limit())])
            settings["hooks"].setdefault(event, []).append(
                {"matcher": "Bash", "hooks": [{"type": "command", "command": ow}]})
            if phase == "post":  # the call after a decision is noted before it runs, in either mode
                note = shlex.join(["python3", self.ow_path, "--mode", cfg.ow_hook, "--phase", "pre",
                                   "--log", self.ow_log])
                settings["hooks"]["PreToolUse"].append({"matcher": "Bash", "hooks": [{"type": "command",
                                                                                       "command": note}]})
        if cfg.shell_timeout_max > 0:
            # Claude Code cuts a longer timeout to its maximum itself, and tells the model what that is. A command
            # still running then is moved to the background, not stopped.
            settings["env"] = {"BASH_DEFAULT_TIMEOUT_MS": str(self.shell_default() * 1000),
                               "BASH_MAX_TIMEOUT_MS": str(cfg.shell_timeout_max * 1000)}
        elif cfg.shell_timeout != ow_hook.DEFAULT_SHELL_TIMEOUT:
            # The Bash tool's default, and its most allowed, so the default is never cut back to it.
            ms = cfg.shell_timeout * 1000
            settings["env"] = {"BASH_DEFAULT_TIMEOUT_MS": str(ms), "BASH_MAX_TIMEOUT_MS": str(max(ms, BASH_MAX_MS))}
        if ow_hook.told(cfg):
            settings.setdefault("env", {}).update({ow_policy.LIMIT: f"{self.ow_limit()}s", ow_policy.TAGS: ow_hook.TAG})
        if self.keeper is not None:
            settings["apiKeyHelper"] = f"cat {shlex.quote(self.token_file)}"
        if not cfg.claude_attribution:
            settings["attribution"] = {"commit": "", "pr": ""}  # empty: none, rather than Claude Code's own
        return json.dumps(settings)

    def command(self, *args: str, pid_file: str = "", system: str | None = None) -> str:
        """A shell string running `claude` with the harness's settings and yours. With `pid_file`, claude's
        process id is written there (the shell execs it), so the harness can end that claude and no other.
        `system`: what to add to Claude Code's system prompt instead of a task's rules (a review's)."""
        cfg = self.ctx.cfg
        yours = shlex.split(cfg.claude_args)
        # model_id, unless claude_args picks one: without it Claude Code uses
        # its own default, whatever the harness's settings say.
        model = [] if not cfg.model_id or any(arg == "--model" or arg.startswith("--model=") for arg in yours) \
            else ["--model", cfg.model_id]
        # claude_effort, likewise unless claude_args gives one: left out, Claude Code chooses.
        effort = [] if not cfg.claude_effort or any(arg == "--effort" or arg.startswith("--effort=") for arg in yours) \
            else ["--effort", cfg.claude_effort]
        # The MCP servers you configured, with their tools allowed: you chose them, and
        # nobody is there to approve each call. On the command line without keys, or from
        # the file that has them (prepare()).
        configured = {} if self.mcp_file else mcp.claude(cfg, keys=False)["mcpServers"]
        allowed = mcp.claude_tools(cfg)
        lead = ""
        if self.delegate is not None:
            from .agent import LEAD_PROMPT
            from .claude_lead import SERVER, TOOL

            # Answered in the driver, over this claude's stdin and stdout (claude_lead.py).
            configured, allowed = {**configured, SERVER: {"type": "sdk", "name": SERVER}}, [*allowed, TOOL]
            lead = LEAD_PROMPT.format(roster=agents.roster(cfg, cfg.delegate_to))
        configs = [*([self.mcp_file] if self.mcp_file else []),
                   *([json.dumps({"mcpServers": configured})] if configured else [])]
        servers = ["--mcp-config", *configs, "--allowedTools", ",".join(allowed)] if configs else []
        argv = [
            "claude", *args, *model, *effort,
            "--permission-mode", cfg.claude_permission_mode,
            "--settings", self.hook_settings(),
            "--append-system-prompt", self.rules() + lead if system is None else system,
            *servers,
            *(["--plugin-dir", self.skills_dir] if self.skills_dir else []),
            *yours,
        ]
        env = f"set -a && . {shlex.quote(self.env_file)} && set +a && " if self.has_env_file else ""
        if cfg.claude_compact_window > 0:
            env += f"export CLAUDE_CODE_AUTO_COMPACT_WINDOW={int(cfg.claude_compact_window)} && "
        own = (f"mkdir -p {shlex.quote(str(Path(pid_file).parent))} && echo $$ > {shlex.quote(pid_file)} && exec "
               if pid_file else "")
        return env + own + shlex.join(argv)

    # --- headless --------------------------------------------------------

    def headless(self, prompt: str) -> None:
        """Run until Claude records an outcome the harness can apply.

        A failed `claude` invocation (not logged in, bad flag, API down) ends the
        run: asking again would fail the same way.
        """
        if not self._run(prompt, resume=False) or self._stopped():
            return
        for attempt in range(self.ctx.cfg.max_fixup_attempts + 1):
            outcome, error = self._read_outcome()
            if outcome is not None:
                error = self.apply(outcome)
                if error is None:
                    return
            if attempt == self.ctx.cfg.max_fixup_attempts:
                break
            follow_up = BAD_OUTCOME.format(outcome=OUTCOME_PATH, error=error) if error else NO_OUTCOME.format(outcome=OUTCOME_PATH)
            if not self._run(follow_up, resume=True) or self._stopped():
                return
        if git.is_dirty(self.target):
            print(f"\n! No usable outcome. Uncommitted work left as-is:\n{git.dirty_summary(self.target)}", file=sys.stderr)

    def _stopped(self) -> bool:
        """Pause a burst that reached the plan's limit or its budget. True if it did."""
        return self._plan_pause() or budget.pause(self.ctx)

    def _plan_pause(self) -> bool:
        """Pause a burst whose calls the plan's limit refused, saying which window and when it resets (in `said`,
        for the orchestrator), unless it ended some other way meanwhile. True if it did."""
        ctx = self.ctx
        if self.plan_limit is None or ctx.terminal or ctx.waiting:
            return False
        window, resets = self.plan_limit
        when = f", which resets at {resets}" if resets else ""
        summary = PLAN_LIMIT.format(window=window, resets=when)
        print(f"\n! {summary}", flush=True)
        try:
            print(terminal.pause(ctx, summary=summary, next_step=PLAN_NEXT_STEP.format(window=window, resets=when),
                                 by_harness=True))
        except Exception as err:  # noqa: BLE001 -- the run ends either way; the sandbox is kept with the work
            print(f"! Could not pause: {type(err).__name__}: {err}")
        ctx.said = {**ctx.said, "plan_limit": {"window": window, "resets": resets}}
        return True

    def ask(self, prompt: str, system: str) -> str:
        """One `claude -p` with `system` in place of a task's rules (a review): its last reply, "" for none. The
        budget's limits apply (its calls as max turns, its minutes by a timer)."""
        transcript.of(self.ctx).claude({}, prompt=prompt)
        limits = budget.of(self.ctx)
        timer = None
        if stop := limits.stop_at():
            timer = threading.Timer(max(stop - time.time(), 0.0), self._time_up)
            timer.daemon = True
            timer.start()
        try:
            code = self.target.stream_shell(
                self.command("-p", prompt, "--output-format", "stream-json", "--verbose",
                             *limits.claude_args(self.turns, self.cost), pid_file=self.pid_file, system=system),
                self._on_line)
        finally:
            if timer is not None:
                timer.cancel()
        if self.plan_limit is not None:  # its reply is the limit's notice, not a review
            window, resets = self.plan_limit
            raise ValueError(PLAN_LIMIT.format(window=window, resets=f", which resets at {resets}" if resets else ""))
        said = str((self.result or {}).get("result") or "").strip()
        if code != 0 and not said:
            print(f"! claude exited with status {code}.", file=sys.stderr)
        return said

    def _run(self, prompt: str, *, resume: bool) -> bool:
        """One `claude -p` invocation (a session through the SDK, when delegating). False if claude itself failed."""
        transcript.of(self.ctx).claude({}, prompt=prompt)
        limits = budget.of(self.ctx)
        args = ["--output-format", "stream-json", "--verbose", *(["--continue"] if resume else []),
                *limits.claude_args(self.turns, self.cost)]
        # Minutes and the sandbox's deadline, which claude has no flag for: a timer ends it, and the burst pauses.
        timer = None
        if stop := limits.stop_at():
            timer = threading.Timer(max(stop - time.time(), 0.0), self._time_up)
            timer.daemon = True
            timer.start()
        self.ended = False
        try:
            if self.delegate is not None:
                from . import claude_lead
                from .agent import delegate_description

                # The prompt goes on stdin, as the SDK's first message.
                argv = self.target._wrap(self.command(*args, *claude_lead.STREAM_INPUT, pid_file=self.pid_file),
                                         stdin=True)
                code = claude_lead.run(argv, prompt, self._on_line, self.delegate,
                                       delegate_description(self.ctx.cfg))
            else:
                code = self.target.stream_shell(self.command("-p", prompt, *args, pid_file=self.pid_file),
                                                self._on_line)
        finally:
            if timer is not None:
                timer.cancel()
        if self.ended:  # the harness ended it: its outcome is written, or the time is up
            return True
        if code != 0 and not limits.reason and self.plan_limit is None:
            print(f"! claude exited with status {code}; not retrying.", file=sys.stderr)
            return False
        return True

    def _end(self) -> None:
        """End the running claude, the one this engine started."""
        self.ended = True
        quoted = shlex.quote(self.pid_file)
        self.target.run_shell(f"test -f {quoted} && kill -TERM \"$(cat {quoted})\" 2>/dev/null; true",
                              check=False, cwd="/")

    def _time_up(self) -> None:
        limits = budget.of(self.ctx)
        limits.reason = limits.check() or limits.reason or "the burst's time is up"
        print(f"\n! Stopping Claude Code: {limits.reason}.", file=sys.stderr, flush=True)
        self._end()

    def _note_timeout(self, block: dict[str, Any]) -> None:
        """Count a Bash call that asked for more than shell_timeout_max. Not one run in the background, whose
        timeout is another limit's."""
        given = block.get("input") or {}
        asked = given.get("timeout")  # milliseconds
        if block.get("name") != "Bash" or given.get("run_in_background") is True \
                or not isinstance(asked, (int, float)) or isinstance(asked, bool):
            return
        if ow_hook.capped(self.ctx.cfg, asked / 1000) < asked / 1000:
            ow_hook.of(self.ctx).capped.append(asked / 1000)

    def _on_line(self, line: str) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            print(line)
            return
        kind = event.get("type")
        transcript.of(self.ctx).claude(event)
        if kind == "assistant":
            if isinstance((event.get("message") or {}).get("usage"), dict):
                self.seen.message(event["message"])
            for block in (event.get("message") or {}).get("content") or []:
                if block.get("type") == "text" and block.get("text", "").strip():
                    print(block["text"].strip())
                elif block.get("type") == "tool_use":
                    self.tool_calls += 1
                    self._note_timeout(block)
                    print(f"  -> {block.get('name')}: {_brief(block.get('input'))}")
        elif kind == "user":
            content = (event.get("message") or {}).get("content")
            self.tool_errors += sum(1 for block in content if isinstance(block, dict)
                                    and block.get("type") == "tool_result" and block.get("is_error")) \
                if isinstance(content, list) else 0
        elif kind == "system" and event.get("subtype") == "compact_boundary":
            self.compactions += 1
            said = event.get("compact_metadata") or {}
            print("  (Claude Code compacted its conversation"
                  + (f" at {said['pre_tokens']:,} tokens" if isinstance(said.get("pre_tokens"), int) else "") + ")")
        elif kind == "rate_limit_event":
            if isinstance(event.get("rate_limit_info"), dict):
                self.seen.rate_limit(event["rate_limit_info"])
        elif kind == "result":
            self.result = event
            self.seen.result(event)
            self.cost += event.get("total_cost_usd") or 0.0
            self.turns += event.get("num_turns") or 0
            self.api_ms += event.get("duration_api_ms") or 0
            for key, value in (event.get("usage") or {}).items():
                if isinstance(value, int):
                    self.usage[key] = self.usage.get(key, 0) + value
            if event.get("is_error") and (refused := self.seen.rejected()):
                # The plan refused the call: nothing more will run until it resets. Ended now, as claude does
                # not always exit by itself after saying so.
                self.plan_limit = refused
                if not self.ended:
                    self._end()
            elif why := _budget_stop(str(event.get("subtype") or ""), self.ctx.cfg, self.turns, self.cost):
                limits = budget.of(self.ctx)
                limits.reason = limits.reason or why
            elif not self.ended and self.target.read_file(OUTCOME_PATH) is not None:
                # Its turn is over and its outcome written: done. Ended now, rather than left running for its
                # background jobs and wake-ups, which kept one burst waiting 45 minutes for nothing.
                self._end()
            if event.get("is_error"):
                print(f"! Claude Code: {event.get('subtype')}: {event.get('result') or ''}".rstrip(), file=sys.stderr)

    # --- outcomes --------------------------------------------------------

    def session_name(self) -> str:
        return f"burst-{label_value(self.ctx.slug)}"

    def interactive(self) -> None:
        """Attach this terminal to Claude Code in the target, in tmux when available."""
        ctx = self.ctx
        if self.delegate is not None:
            print("! A chat has no delegate tool: delegate_to is for headless runs (run, start, resume, jobs).")
            self.delegate = None
        claude = self.command()
        use_tmux = not self.target.missing_commands(("tmux",))
        if use_tmux:
            name = self.session_name()
            print(f"Attaching to tmux session {name}. Detach with Ctrl-b d; it keeps running.")
            self.target.interactive_shell(f"tmux new-session -A -s {shlex.quote(name)} {shlex.quote(claude)}")
            if self.target.run_shell(f"tmux has-session -t {shlex.quote(name)}", check=False).returncode == 0:
                ctx.detached = True
                print(f"Detached; {name} is still running. Reattach: harness {ctx.target.attach_hint()} chat {ctx.slug}")
                return
        else:
            self.target.interactive_shell(claude)

        outcome, error = self._read_outcome()
        if outcome is not None:
            error = self.apply(outcome)
        if error:
            print(f"! Outcome not applied: {error}", file=sys.stderr)
        if not ctx.terminal and git.is_dirty(ctx.target):
            print(terminal.pause(
                ctx,
                summary="Interactive Claude Code session ended with uncommitted work.",
                next_step=f"Review the work and continue with `harness chat {ctx.slug}`.",
            ))

    # --- reporting -------------------------------------------------------

    def report(self) -> str:
        from .cli import _delegated

        self.ctx.lead_metrics = self.metrics()
        if self.ow_log:
            found = self.target.run_shell(f"cat {shlex.quote(self.ow_log)} 2>/dev/null", check=False, cwd="/")
            ow_hook.of(self.ctx).decisions = ow_policy.Record.from_lines(self.ctx.cfg.ow_hook, found.stdout).decisions
        if self.result is None:
            return "  no Claude Code result recorded" + _delegated(self.ctx.delegated)
        usage = self.result.get("usage") or {}
        return (
            f"  {self.turns} turn(s)  input {usage.get('input_tokens', 0):,}  "
            f"output {usage.get('output_tokens', 0):,}  "
            f"cache read {usage.get('cache_read_input_tokens', 0):,}  "
            f"cost ${self.cost:.3f} (as reported by Claude Code)"
        ) + _delegated(self.ctx.delegated)


    def metrics(self) -> dict[str, Any] | None:
        """The lead's numbers for metrics.burst, as Claude Code reported them: its turns as model calls, the
        time its API calls took, and its own cost (at API list prices), with what claude_usage.py reads besides:
        per model, the plan's utilization, the largest prompt. What it does not report (tool time, cut-off
        replies, window drops, retries) is None; its compactions are window_cuts. A run killed before its result (out of memory) has its
        totals None, and what its messages said in `unreported`. None when it recorded nothing at all."""
        if self.result is None:
            if not self.seen.calls:
                return None
            return {"tool_calls": self.tool_calls, "tool_errors": self.tool_errors, "window_cuts": self.compactions,
                    "cost_usd": None, **self.seen.numbers(), "api_errors": None, "subagents": None}
        usage = self.usage
        return {"model_seconds": round(self.api_ms / 1000, 1), "tool_seconds": None, "model_calls": self.turns,
                "tool_calls": self.tool_calls, "tool_errors": self.tool_errors,
                "tokens": {"input": usage.get("input_tokens", 0), "output": usage.get("output_tokens", 0),
                           "cache_read": usage.get("cache_read_input_tokens", 0),
                           "cache_write": usage.get("cache_creation_input_tokens", 0)},
                "cut_off": None, "window_drops": None, "window_cuts": self.compactions, "model_retries": None,
                "lost_server": None, "cost_usd": round(self.cost, 4), **self.seen.numbers()}


def _budget_stop(subtype: str, cfg: Any, turns: int, cost: float) -> str:
    """Claude Code stopped at the limit the burst's budget gave it (budget.claude_args): which, or ""."""
    if subtype == "error_max_turns" and cfg.max_model_calls:
        return f"max_model_calls: {turns} turns, the limit is {cfg.max_model_calls}"
    if subtype.startswith("error_max_budget") and cfg.max_cost_usd:
        return f"max_cost_usd: ${cost:.2f} as Claude Code reports it, the limit is ${cfg.max_cost_usd:.2f}"
    return ""


def _brief(value: Any, limit: int = 120) -> str:
    """One line describing a tool call's input."""
    if isinstance(value, dict):
        for key in ("command", "file_path", "path", "pattern", "url", "description"):
            if isinstance(value.get(key), str):
                value = value[key]
                break
    text = value if isinstance(value, str) else json.dumps(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."
