"""Run the Codex CLI inside a Burst execution target."""

from __future__ import annotations

import json
import shlex
import threading
import time
import uuid
from pathlib import PurePosixPath
from typing import Any

from . import budget, credentials, mcp, transcript
from .config import HarnessConfig
from .context import HarnessContext
from .exec_target import LocalTarget, SubprocessTarget
from .task_outcome import BAD_OUTCOME, NO_OUTCOME, OUTCOME_PATH, TaskOutcome

API_KEY = "OPENAI_API_KEY"
API_URL = "https://api.openai.com"


def mcp_config(cfg: HarnessConfig) -> str:
    """The target's configured MCP servers, as Codex TOML."""
    keys = mcp.direct(cfg)
    lines = []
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
            raise CodexError("Codex needs its API key in the target. Remove model from egress_inject.")
        if not (key := credentials.get(API_KEY)):
            raise CodexError(f"Set {API_KEY} for unattended Codex runs.")
        cfg = self.ctx.cfg
        if cfg.max_cost_usd or cfg.max_model_calls:
            raise CodexError("Codex supports wall-time budgets. Set max_cost_usd and max_model_calls to zero.")
        self.key = key
        self._upload(f"{self.dir}/config.toml", mcp_config(cfg))

    def _upload(self, path: str, content: str) -> None:
        parent = shlex.quote(str(PurePosixPath(path).parent))
        self.target.run_shell(f"umask 077 && mkdir -p {parent} && cat > {shlex.quote(path)}",
                              stdin=content, cwd="/")

    def cleanup(self) -> None:
        self.target.run_shell(f"rm -rf {shlex.quote(self.dir)}", cwd="/", check=False)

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
        sandbox = "workspace-write" if isinstance(self.target, LocalTarget) or cfg.target == "ssh" else "danger-full-access"
        args = ["--sandbox", sandbox, "-c", 'shell_environment_policy.exclude=["OPENAI_API_KEY","CODEX_API_KEY"]',
                "-c", "check_for_update_on_startup=false"]
        if cfg.model_id and cfg.model_id != HarnessConfig.model_id:
            args += ["--model", cfg.model_id]
        if cfg.effort:
            args += ["-c", f"model_reasoning_effort={json.dumps(cfg.effort)}"]
        return args

    def run(self, prompt: str, *, no_repo: bool = False) -> bool:
        self.completed = False
        values = {**dict(self.target.env), "CODEX_API_KEY": self.key, "CODEX_HOME": self.dir,
                  "OPENAI_BASE_URL": f"{API_URL}/v1"}
        self._upload(f"{self.dir}/env", "".join(f"export {name}={shlex.quote(value)}\n"
                                                for name, value in values.items()))
        self._upload(f"{self.dir}/prompt", prompt)
        transcript.of(self.ctx).codex({"type": "prompt", "text": prompt})
        args = ["codex", "-a", "never", "exec", "--json", "--ephemeral", *self._options()]
        if no_repo:
            args.append("--skip-git-repo-check")
        args.append("-")
        location = shlex.quote(self.dir)
        command = (f'. {location}/env && rm -f {location}/env && echo "$$" > {location}/pid && '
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
        env = shlex.join([*(f"{name}={value}" for name, value in self.target.env),
                          f"CODEX_HOME={self.dir}", f"OPENAI_BASE_URL={API_URL}/v1"])
        prefix = f"env {env} codex"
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
            ok = self.run(f"{rules}\n\n{prompt}")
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
