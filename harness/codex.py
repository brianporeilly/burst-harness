"""Run the Codex CLI inside a Burst execution target."""

from __future__ import annotations

import json
import re
import shlex
import sys
import threading
import time
import uuid
from pathlib import PurePosixPath
from typing import Any

from . import budget, codex_auth, credentials, mcp, transcript
from .config import HarnessConfig
from .context import HarnessContext
from .exec_target import LocalTarget, SubprocessTarget
from .task_outcome import BAD_OUTCOME, NO_OUTCOME, OUTCOME_PATH, TaskOutcome

API_KEY = "OPENAI_API_KEY"
API_URL = "https://api.openai.com"
MIN_CODEX_VERSION = (0, 174, 0)  # auth.json-protecting permission profiles


def mcp_config(cfg: HarnessConfig, protected: str = "", network: bool = False) -> str:
    """The target's MCP servers, plus the permissions of a subscription run.

    Codex reads auth.json in its own process, outside its shell sandbox. A
    workspace profile with the run's auth home denied keeps the shell tool
    from reading it back out. API-key runs need no such profile.
    """
    keys = mcp.direct(cfg)
    lines = []
    if protected:
        lines += ["default_permissions = \"burst\"",
                  "[permissions.burst]",
                  'extends = ":workspace"',
                  "[permissions.burst.filesystem]",
                  f"{json.dumps(protected)} = \"deny\""]
        if network:
            lines += ["[permissions.burst.network]", "enabled = true"]
    for name, url in mcp.servers(cfg).items():
        section = f"mcp_servers.{json.dumps(name)}"
        lines += [f"[{section}]", f"url = {json.dumps(url)}"]
        if headers := keys.get(name):
            lines.append(f"[{section}.http_headers]")
            lines.extend(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in headers.items())
    return "\n".join(lines)


class CodexError(RuntimeError):
    pass


class CodexProcess:
    """A run's credentials, process, and streamed events."""

    def __init__(self, ctx: HarnessContext) -> None:
        if not isinstance(ctx.target, SubprocessTarget):
            raise CodexError(f"Codex cannot run in {ctx.target.describe()}.")
        self.ctx = ctx
        self.target = ctx.target
        self.dir = f"/tmp/burst-codex-{uuid.uuid4().hex}"
        self.pid_file = f"{self.dir}/pid"
        self.usage: dict[str, int] = {}
        self.turns = 0
        self.completed = False
        self.tools = 0
        self.errors = 0

    def prepare(self) -> None:
        if missing := self.target.missing_commands(("codex",)):
            raise CodexError(f"Install {', '.join(missing)} in {self.target.describe()}.")
        if "model" in self.ctx.cfg.egress_inject:
            raise CodexError("Codex keeps its credentials in the target. Remove model from egress_inject.")
        cfg = self.ctx.cfg
        if cfg.max_cost_usd or cfg.max_model_calls:
            raise CodexError("Codex supports wall-time budgets. Set max_cost_usd and max_model_calls to zero.")
        key = credentials.get(API_KEY)
        try:
            self.auth_mode = codex_auth.required(cfg, key)
        except codex_auth.CodexAuthError as err:
            raise CodexError(str(err)) from err
        self.subscription = self.auth_mode == "chatgpt"
        self._guard_auth = self.subscription
        self.key = ""
        self._auth_lock = None
        self._auth_uploaded = False
        if self.subscription:
            version = self.target.run_shell("codex --version", check=False, cwd="/")
            found = re.search(r"(\d+)\.(\d+)\.(\d+)", version.stdout)
            if version.returncode or found is None or tuple(map(int, found.groups())) < MIN_CODEX_VERSION:
                raise CodexError(
                    "Codex subscription auth needs Codex CLI 0.174.0 or newer (for its auth-file-protecting "
                    f"permission profiles) in {self.target.describe()}."
                )
            # One copy of a login at a time: Codex rotates its refresh token.
            self._auth_lock = codex_auth.hold(cfg)
            self._auth_lock.__enter__()
            try:
                self._upload(f"{self.dir}/{codex_auth.AUTH_FILE}", codex_auth.read_json(cfg))
                self._auth_uploaded = True
            except codex_auth.CodexAuthError as err:
                self._auth_lock.__exit__(None, None, None)
                self._auth_lock = None
                raise CodexError(str(err)) from err
            except BaseException:
                self._auth_lock.__exit__(None, None, None)
                self._auth_lock = None
                raise
        else:
            if not key:
                raise CodexError(f"Set {API_KEY} for unattended Codex runs.")
            self.key = key
        # A subscription's shell must not read the login. Codex's workspace
        # profile can deny that one directory while keeping the network a
        # workspace-write run had; a container's egress is its target's.
        self._upload(f"{self.dir}/config.toml",
                     mcp_config(cfg, self.dir if self.subscription else "", network=self.subscription))

    def _upload(self, path: str, content: str) -> None:
        parent = shlex.quote(str(PurePosixPath(path).parent))
        self.target.run_shell(f"umask 077 && mkdir -p {parent} && cat > {shlex.quote(path)}",
                              stdin=content, cwd="/")

    def cleanup(self) -> None:
        failure: BaseException | None = None
        try:
            if getattr(self, "_auth_uploaded", False):
                found = self.target.run_shell(
                    f"cat {shlex.quote(f'{self.dir}/{codex_auth.AUTH_FILE}')}", check=False, cwd="/")
                try:
                    if found.returncode:
                        raise codex_auth.CodexAuthError("the run's Codex home had no auth.json")
                    codex_auth.write_back(self.ctx.cfg, found.stdout, required=True)
                except BaseException as err:
                    # Do not replace the run's own error with this one.
                    if sys.exception() is not None:
                        print(f"! Could not save the refreshed ChatGPT login: {err}",
                              file=sys.stderr, flush=True)
                    else:
                        failure = err
        finally:
            self.target.run_shell(f"rm -rf {shlex.quote(self.dir)}", cwd="/", check=False)
            lock = getattr(self, "_auth_lock", None)
            if lock is not None:
                lock.__exit__(None, None, None)
                self._auth_lock = None
        if failure is not None:
            raise CodexError(f"could not save the refreshed ChatGPT login: {failure}") from failure

    def _on_line(self, line: str) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            print(line, flush=True)
            return
        if not isinstance(event, dict):
            return
        transcript.of(self.ctx).codex(event)
        match event.get("type"):
            case "turn.completed":
                self.completed = True
                self.turns += 1
                for key, value in event.get("usage", {}).items():
                    if isinstance(value, int):
                        self.usage[key] = self.usage.get(key, 0) + value
                self.ctx.lead_metrics = self.metrics()
            case "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message":
                    print(item.get("text", ""), flush=True)
                elif item.get("type") in ("command_execution", "mcp_tool_call", "file_change", "web_search"):
                    self.tools += 1
                    self.errors += int(item.get("status") == "failed" or bool(item.get("exit_code")))
            case "error" | "turn.failed":
                print(event.get("message") or event.get("error") or event, flush=True)

    def _time_up(self) -> None:
        limits = budget.of(self.ctx)
        limits.reason = limits.check() or "the burst's time is up"
        pid = shlex.quote(self.pid_file)
        stop = shlex.quote(f"{self.dir}/stop")
        self.target.run_shell(f': > {stop} && test -f {pid} && kill -TERM "$(cat {pid})"', check=False, cwd="/")

    def _options(self) -> list[str]:
        cfg = self.ctx.cfg
        excluded = ["OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL", "CODEX_HOME"]
        args = []
        if not getattr(self, "_guard_auth", False):
            # --sandbox selects Codex's legacy policy and would bypass the
            # default_permissions profile that guards auth.json.
            sandbox = "workspace-write" if isinstance(self.target, LocalTarget) or cfg.target == "ssh" else "danger-full-access"
            args += ["--sandbox", sandbox]
        args += ["-c", f"shell_environment_policy.exclude={json.dumps(excluded)}",
                 "-c", "check_for_update_on_startup=false"]
        if cfg.model_id and cfg.model_id != HarnessConfig.model_id:
            args += ["--model", cfg.model_id]
        if cfg.effort:
            args += ["-c", f"model_reasoning_effort={json.dumps(cfg.effort)}"]
        return args

    def _env(self) -> dict[str, str]:
        """The target environment for Codex: no API key in ChatGPT mode.

        A local target inherits the driver's environment, so the command also
        unsets these before sourcing its private env file.
        """
        values = {key: value for key, value in self.target.env
                  if key not in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL")}
        values["CODEX_HOME"] = self.dir
        if self.auth_mode == "api-key":
            values["CODEX_API_KEY"] = self.key
            values["OPENAI_BASE_URL"] = f"{API_URL}/v1"
        return values

    def run(self, prompt: str, *, no_repo: bool = False, resume: bool = False) -> bool:
        self.completed = False
        values = self._env()
        self._upload(f"{self.dir}/env", "".join(f"export {name}={shlex.quote(value)}\n"
                                                for name, value in values.items()))
        self._upload(f"{self.dir}/prompt", prompt)
        transcript.of(self.ctx).codex({"type": "prompt", "text": prompt})
        args = ["codex", "-a", "never", "exec", "--json", *self._options()]
        if no_repo:
            args.append("--skip-git-repo-check")
        if resume:
            # A fixup is another turn of the same thread, not a fresh agent
            # that has to reconstruct what the last one did.
            args += ["resume", "--last"]
        args.append("-")
        location = shlex.quote(self.dir)
        command = (f'unset OPENAI_API_KEY CODEX_API_KEY CODEX_ACCESS_TOKEN OPENAI_BASE_URL; '
                   f'. {location}/env && rm -f {location}/env && echo "$$" > {location}/pid && '
                   f'test ! -f {location}/stop && '
                   f'exec {shlex.join(args)} < {location}/prompt')
        timer = None
        if stop := budget.of(self.ctx).stop_at():
            if stop <= time.time():
                self._time_up()
                return False
            timer = threading.Timer(stop - time.time(), self._time_up)
            timer.daemon = True
            timer.start()
        try:
            code = self.target.stream_shell(command, self._on_line)
        finally:
            if timer is not None:
                timer.cancel()
                timer.join()
            self.target.run_shell(f"rm -f {location}/pid", cwd="/", check=False)
            self.ctx.lead_metrics = self.metrics()
        if code != 0 and not budget.of(self.ctx).reason:
            print(f"! Codex exited with status {code}.", flush=True)
        return code == 0 and self.completed

    def metrics(self) -> dict[str, Any]:
        return {"tool_calls": self.tools, "tool_errors": self.errors, "codex_turns": self.turns,
                "tokens": {"input": self.usage.get("input_tokens"), "output": self.usage.get("output_tokens"),
                           "cache_read": self.usage.get("cached_input_tokens"), "cache_write": None}}


class CodexTask(CodexProcess, TaskOutcome):
    """Apply Codex's task outcome through the existing Burst terminal states."""

    def prepare(self) -> None:
        super().prepare()
        self._exclude_outcome()
        self.project_dir = f"{self.dir}/project"
        self.project_tool = f"{self.project_dir}/project_tool.py"
        self.has_project_tool = False
        if self.ctx.project or self.ctx.setup_round:
            self._install_project_tool()

    def cleanup(self) -> None:
        try:
            if getattr(self, "has_project_tool", False):
                self._count_project_records()
        finally:
            super().cleanup()

    def interactive(self, prompt: str) -> None:
        values = {name: value for name, value in self._env().items() if name != "CODEX_API_KEY"}
        env = shlex.join(f"{name}={value}" for name, value in values.items())
        prefix = f"env {env} codex"
        if self.auth_mode == "api-key":
            login = self.target.run_shell(f"{prefix} login --with-api-key", stdin=self.key + "\n", check=False)
            if login.returncode:
                raise CodexError("Codex could not log in with the task's API key.")
        opts = shlex.join(["-a", "never", *self._options()])
        command = f"exec {prefix} {opts}"
        for attempt in range(self.ctx.cfg.max_fixup_attempts + 1):
            self.ctx.fixups += int(attempt > 0)
            # The same temporary Codex home holds the thread while the human is in this chat.
            turn = "resume --last" if attempt else ""
            message = f"{self.rules()}\n\n{prompt}" if not attempt else prompt
            if self.target.interactive_shell(f"{command} {turn} {shlex.quote(message)}") != 0:
                return
            outcome, error = self._read_outcome()
            if outcome is None and error is None:
                return  # the human can exit without recording an outcome
            if outcome is not None:
                error = self.apply(outcome)
                if error is None:
                    return
            prompt = BAD_OUTCOME.format(outcome=OUTCOME_PATH, error=error)

    def headless(self, prompt: str) -> str:
        rules = self.rules()
        for attempt in range(self.ctx.cfg.max_fixup_attempts + 1):
            self.ctx.fixups += int(attempt > 0)
            ok = self.run(prompt if attempt else f"{rules}\n\n{prompt}", resume=attempt > 0)
            if budget.pause(self.ctx) or not ok:
                break
            outcome, error = self._read_outcome()
            if outcome is not None:
                error = self.apply(outcome)
                if error is None:
                    break
            prompt = (BAD_OUTCOME.format(outcome=OUTCOME_PATH, error=error) if error
                      else NO_OUTCOME.format(outcome=OUTCOME_PATH))
        return f"  {self.turns} Codex turn(s)"
