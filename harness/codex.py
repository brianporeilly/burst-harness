"""Run the Codex CLI inside a Burst execution target."""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

from . import budget, codex_auth, credentials, mcp, skills, transcript
from .config import HarnessConfig
from .context import HarnessContext
from .exec_target import ExecError, LocalTarget, SubprocessTarget
from .task_outcome import BAD_OUTCOME, NO_OUTCOME, OUTCOME_PATH, TaskOutcome

API_KEY = "OPENAI_API_KEY"
API_URL = "https://api.openai.com"
MIN_CODEX_VERSION = (0, 174, 0)  # auth.json-protecting permission profiles


def mcp_config(cfg: HarnessConfig, protected: str | tuple[str, ...] = (), network: bool = False,
               writable: tuple[str, ...] = (), read_only: bool = False) -> str:
    """The target's MCP servers, plus the permissions of a subscription run.

    Codex reads auth.json in its own process, outside its shell sandbox. A
    workspace profile with the auth homes denied (`protected`) keeps the shell
    tool from reading it back out. The workspace profile leaves .git and the
    home directory read-only, so `writable` names what the agent's commands
    must still write: the repo's git directory (to commit) and, in a container,
    its home (tools' caches). A denied path wins over a writable one around it.
    API-key runs need no such profile. `read_only` (a review): the profile starts from Codex's
    read-only one, so its commands write nowhere, /tmp included.
    """
    keys = mcp.direct(cfg)
    lines = []
    denied = (protected,) if isinstance(protected, str) else protected
    if any(denied):
        lines += ["default_permissions = \"burst\"",
                  "[permissions.burst]",
                  f'extends = "{":read-only" if read_only else ":workspace"}"',
                  "[permissions.burst.filesystem]"]
        lines += [f"{json.dumps(path)} = \"write\"" for path in writable]
        lines += [f"{json.dumps(path)} = \"deny\"" for path in denied if path]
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


def named_model(cfg: HarnessConfig) -> str:
    """The model a Codex run asks for: "" for Codex's own default (the harness's default is a Claude model)."""
    return cfg.model_id if cfg.model_id and cfg.model_id != HarnessConfig.model_id else ""


def model_label(ctx: HarnessContext) -> str:
    """The run's provider and model, as HARNESS_RESULT shows them: the model Codex says it used when none was
    named, or "default" when it said nothing. The provider is OpenAI's whatever the configuration names for
    the harness's own engine: Codex doesn't read that."""
    return f"openai {named_model(ctx.cfg) or ctx.engine_model or 'default'}"


class CodexProcess:
    """A run's credentials, process, and streamed events."""

    read_only = False  # CodexReview's: a permissions profile that writes nowhere, whatever the auth
    said = ""  # Codex's last message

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
        self.plan: dict[str, Any] | None = None  # a ChatGPT login's limits (_plan)
        self.local = isinstance(ctx.target, LocalTarget) or ctx.cfg.target == "ssh"
        self.git_dir = ""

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
        self._guard_auth = self.subscription or self.read_only  # a permissions profile, not --sandbox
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
        self._upload(f"{self.dir}/config.toml", self._settings())
        if found := skills.found(cfg):
            if self.subscription:
                # Codex's shell can't read its CODEX_HOME then (the login is there), so a skill's files can't be read.
                print(f"! Skills of your own are not given to Codex with a ChatGPT login: "
                      f"{', '.join(skill.name for skill in found)} left out.", file=sys.stderr)
            else:
                # In this run's CODEX_HOME, removed with it: never your ~/.codex.
                for path, content in skills.uploads(found, f"{self.dir}/skills", plugin=False).items():
                    self._upload(path, content)
                print(f"Skills of your own: {', '.join(skill.name for skill in found)}.")

    def _settings(self) -> str:
        """The run's config.toml: its MCP servers and, for a subscription, the permissions guarding the login.

        A subscription's shell must not read the login. Codex's workspace
        profile can deny that directory (and, on this machine, the saved login
        too) while keeping the network a workspace-write run had; a container's
        egress is its target's. In a container, the container is the boundary:
        its home and the build cache are writable too, for the tools' caches. Either way the repo's
        git directory is writable, which Codex's sandboxes leave read-only: the
        agent may commit as it goes.
        """
        cfg = self.ctx.cfg
        # None for a job or `ask` without a repo.
        found = self.target.run_shell("git rev-parse --path-format=absolute --git-common-dir", check=False)
        self.git_dir = found.stdout.strip() if found.returncode == 0 else ""
        if not self.subscription and not self.read_only:
            return mcp_config(cfg)
        denied = (self.dir, str(codex_auth.home(cfg))) if isinstance(self.target, LocalTarget) else (self.dir,)
        if self.read_only:
            return mcp_config(cfg, denied, network=True, read_only=True)
        writable = (self.git_dir,) if self.git_dir else ()
        if not self.local:
            home = self.target.run_shell('printf %s "$HOME"', check=False, cwd="/").stdout.strip()
            writable += (home,) if home.startswith("/") and home != "/" else ()
            # The build cache, when the sandbox has it (cli._build_cache put CARGO_HOME in the agent's environment):
            # builds write there (CARGO_HOME, CARGO_TARGET_DIR, a pool's NUGET_PACKAGES).
            if cfg.build_cache.startswith("/") and "CARGO_HOME" in dict(getattr(self.target, "env", ())):
                writable += (cfg.build_cache,)
        return mcp_config(cfg, denied, network=True, writable=writable)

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
                    self.said = item.get("text") or ""
                    print(self.said, flush=True)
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
        # Nobody is there to approve a command. `codex -a never exec` does not reach exec (-a is the
        # interactive CLI's), so the policy is set as config, which exec and exec resume both read.
        args = ["-c", 'approval_policy="never"']
        if not getattr(self, "_guard_auth", False):
            # --sandbox selects Codex's legacy policy and would bypass the
            # default_permissions profile that guards auth.json.
            local = getattr(self, "local", isinstance(self.target, LocalTarget) or cfg.target == "ssh")
            args += ["--sandbox", "workspace-write" if local else "danger-full-access"]
            if local and getattr(self, "git_dir", ""):
                # workspace-write keeps .git read-only: the agent may commit as it goes.
                args += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps([self.git_dir])}"]
        args += ["-c", f"shell_environment_policy.exclude={json.dumps(excluded)}",
                 "-c", "check_for_update_on_startup=false"]
        if model := named_model(cfg):
            args += ["--model", model]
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
        args = ["codex", "exec", "--json", *self._options()]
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
            with contextlib.suppress(ExecError):  # the run's own error is the one to show
                self.plan = self._plan() or self.plan
            self.ctx.lead_metrics = self.metrics()
        if code != 0 and not budget.of(self.ctx).reason:
            print(f"! Codex exited with status {code}.", flush=True)
        if not named_model(self.ctx.cfg) and not self.ctx.engine_model:
            self.ctx.engine_model = self._session_model()
        return code == 0 and self.completed

    def _session_model(self) -> str:
        """The model Codex chose itself, from its session record in the run's Codex home; "" if it is not there."""
        found = self.target.run_shell(
            f"grep -rhom1 '\"model\":\"[^\"]*\"' {shlex.quote(self.dir)}/sessions 2>/dev/null | head -n1",
            check=False, cwd="/")
        name = re.fullmatch(r'"model":"([^"]*)"', found.stdout.strip())
        return name.group(1) if name and len(name.group(1)) <= 100 else ""

    def _plan(self) -> dict[str, Any] | None:
        """The ChatGPT login's limits, from the run's session records: each window's use in percent after the
        run's first model call and after its last, and when it resets. None on an API key, which has none."""
        found = self.target.run_shell(
            f"find {shlex.quote(self.dir)}/sessions -name '*.jsonl' -exec grep -h '\"rate_limits\":{{' {{}} + "
            "2>/dev/null | sort | sed -n '1p;$p'", check=False, cwd="/")  # by time: a line starts with its own
        seen = []
        for line in found.stdout.splitlines():
            with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError):
                limits = json.loads(line)["payload"]["rate_limits"]
                seen.append({_window(w["window_minutes"]): w for w in (limits.get("primary"), limits.get("secondary"))
                             if w and w.get("window_minutes")})
        if not seen or not seen[-1]:
            return None
        return {name: {"start": seen[0].get(name, {}).get("used_percent"), "end": now.get("used_percent"),
                       "resets": datetime.fromtimestamp(now["resets_at"], UTC).isoformat(timespec="seconds")
                       if now.get("resets_at") else None}
                for name, now in seen[-1].items()}

    def metrics(self) -> dict[str, Any]:
        return {"tool_calls": self.tools, "tool_errors": self.errors, "codex_turns": self.turns,
                "tokens": {"input": self.usage.get("input_tokens"), "output": self.usage.get("output_tokens"),
                           "cache_read": self.usage.get("cached_input_tokens"), "cache_write": None},
                "plan": self.plan}


def _window(minutes: int) -> str:
    """A limit window's name, as Claude Code's are named."""
    return {300: "five_hour", 10080: "seven_day"}.get(minutes, f"{minutes}_minutes")


class CodexReview(CodexProcess):
    """One read-only `codex exec` for a review of an open PR (review.of_pr): its last message is the review."""

    read_only = True

    def ask(self, prompt: str) -> str:
        """Codex's reply. A CodexError when it did not finish: what it said last is then no review."""
        if not self.run(prompt):
            raise CodexError(budget.of(self.ctx).reason or "Codex ended without finishing its reply")
        if not self.said.strip():
            raise CodexError("Codex gave no reply")
        return self.said.strip()


class CodexTask(CodexProcess, TaskOutcome):
    """Apply Codex's task outcome through the existing Burst terminal states."""

    def prepare(self) -> None:
        super().prepare()
        self._exclude_outcome()
        # Beside the run's Codex home, not in it: a subscription run's shell is denied that home (mcp_config), and
        # the agent runs this tool, which writes its records here.
        self.project_dir = f"{self.dir}-project"
        self.project_tool = f"{self.project_dir}/project_tool.py"
        self.has_project_tool = False
        if self.ctx.project or self.ctx.setup_round:
            self._install_project_tool()

    def cleanup(self) -> None:
        try:
            if getattr(self, "has_project_tool", False):
                self._count_project_records()
        finally:
            try:
                super().cleanup()
            finally:
                if getattr(self, "project_dir", ""):
                    self.target.run_shell(f"rm -rf {shlex.quote(self.project_dir)}", cwd="/", check=False)

    def interactive(self, prompt: str) -> None:
        values = {name: value for name, value in self._env().items() if name != "CODEX_API_KEY"}
        env = shlex.join(f"{name}={value}" for name, value in values.items())
        prefix = f"env {env} codex"
        if self.auth_mode == "api-key":
            login = self.target.run_shell(f"{prefix} login --with-api-key", stdin=self.key + "\n", check=False)
            if login.returncode:
                raise CodexError("Codex could not log in with the task's API key.")
        opts = shlex.join(self._options())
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
