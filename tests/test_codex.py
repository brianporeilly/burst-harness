"""Codex task bursts use the real harness and a fake CLI."""

import json
import os
import sys
import time
from pathlib import Path

import pytest

from harness import ask, cli, codex, codex_auth, job, transcript
from harness.exec_target import LocalTarget
from harness.task_outcome import OUTCOME_PATH

from .conftest import git
from .test_cli import _args

FAKE = r"""#!PYTHON
import json, os, pathlib, sys, time

if "login" in sys.argv:
    assert sys.stdin.read().strip() == "fake-key"
    sys.exit(0)
assert os.environ.get("CODEX_API_KEY") == "fake-key"
assert "--json" in sys.argv and "-" == sys.argv[-1]
# Nobody approves: -a before exec never reached it, so the policy is config that exec reads.
assert sys.argv[1] == "exec" and "-a" not in sys.argv
assert sys.argv[sys.argv.index('approval_policy="never"') - 1] == "-c"
home = pathlib.Path(os.environ["CODEX_HOME"])
(home / "sessions").mkdir(exist_ok=True)
(home / "sessions" / "rollout.jsonl").write_text('{"type":"turn_context","payload":{"model":"gpt-6.2-sol"}}\n')
prompt = sys.stdin.read()
if "--skip-git-repo-check" in sys.argv:
    assert "Write the digest." in prompt and "report.md" in prompt
    pathlib.Path("report.md").write_text("# Digest\nFrom the fake CLI")
    print(json.dumps({"type": "turn.completed"}), flush=True)
    sys.exit(0)
assert "do the task" in prompt or "could not be applied" in prompt
import subprocess
git_dir = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                         text=True, check=True).stdout.strip()
# On this machine Codex's workspace-write sandbox, with .git writable: the agent may commit as it goes.
assert sys.argv[sys.argv.index("--sandbox") + 1] == "workspace-write"
assert f"sandbox_workspace_write.writable_roots={json.dumps([git_dir])}" in sys.argv
pathlib.Path("work.txt").write_text("work")
pathlib.Path(".harness").mkdir(exist_ok=True)
mode = os.environ["TEST_CODEX_MODE"]
if mode == "slow":
    time.sleep(60)
outcome = {"state": "pause", "summary": "did the work", "next_step": "check it"}
if mode == "fixup" and "could not be applied" not in prompt:
    outcome = {"state": "wrong"}
elif mode == "fixup":
    assert "resume" in sys.argv and "--last" in sys.argv and "--ephemeral" not in sys.argv
pathlib.Path(".harness/outcome.json").write_text(json.dumps(outcome))
if mode == "failed":
    print(json.dumps({"type": "turn.failed", "error": {"message": "fake failure"}}), flush=True)
    sys.exit(1)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 3,
                                                    "output_tokens": 5}}), flush=True)
"""


SUBSCRIPTION_FAKE = r"""#!PYTHON
import json, os, pathlib, sys

if "--version" in sys.argv:
    print("codex-cli 0.174.0")
    sys.exit(0)
assert "CODEX_API_KEY" not in os.environ
assert "OPENAI_BASE_URL" not in os.environ
home = pathlib.Path(os.environ["CODEX_HOME"])
auth = json.loads((home / "auth.json").read_text())
assert auth["tokens"]["refresh_token"] == "refresh-one"
config = (home / "config.toml").read_text()
assert 'default_permissions = "burst"' in config
assert f'"{home}" = "deny"' in config
assert sys.argv[1] == "exec" and "-a" not in sys.argv and 'approval_policy="never"' in sys.argv
import subprocess
git_dir = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True,
                         text=True, check=True).stdout.strip()
assert f'"{git_dir}" = "write"' in config
# On this machine, the saved login is denied too, and the user's home stays read-only.
saved = pathlib.Path(os.environ["HARNESS_STATE_DIR"]) / "codex"
assert f'"{saved}" = "deny"' in config
assert f'"{os.environ["HOME"]}" = "write"' not in config
assert "[permissions.burst.network]\nenabled = true" in config
assert not (home / "env").exists(), "the private env file is sourced, then removed, before Codex starts"
auth["tokens"]["access_token"] = "access-two"
auth["tokens"]["refresh_token"] = "refresh-two"
(home / "auth.json").write_text(json.dumps(auth))
pathlib.Path(".harness").mkdir(exist_ok=True)
pathlib.Path(".harness/outcome.json").write_text(json.dumps({
    "state": "pause", "summary": "subscription work", "next_step": "check it"}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 1}}), flush=True)
"""


@pytest.fixture
def codex_cli(tmp_path, monkeypatch):
    script = tmp_path / "codex"
    script.write_text(FAKE.replace("PYTHON", sys.executable))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")


@pytest.mark.parametrize("mode,turns", [("pause", 1), ("fixup", 2), ("failed", 0), ("slow", 0)])
def test_codex_burst(origin, tmp_path, monkeypatch, codex_cli, mode, turns):
    monkeypatch.setenv("TEST_CODEX_MODE", mode)
    ctx = cli._open(_args(repo=str(tmp_path / "work"), repo_url=str(origin), engine="codex"))
    cli.git.start_branch(ctx.target, ctx.branch, base="main", remote="origin")
    if mode == "slow":
        started = time.time()
        monkeypatch.setattr(cli.budget.Budget, "stop_at", lambda self: started + 1)
    report = cli._drive(ctx, "do the task", resume=False)
    assert report == f"  {turns} Codex turn(s)"
    # No model named: the result says the one Codex chose, from its session record.
    assert codex.model_label(ctx) == f"{ctx.cfg.provider} gpt-6.2-sol"
    assert ctx.lead_metrics["tokens"]["cache_read"] == (3 * turns if turns else None)
    found = transcript.of(ctx).data(ctx, ctx.terminal, {})
    assert found["agents"][0]["format"] == "codex"
    assert "fake-key" not in json.dumps(found)
    if mode == "failed":
        assert not ctx.terminal
    else:
        assert ctx.terminal == "paused"
        pushed = git(origin, "ls-tree", "-r", "--name-only", "harness/t").split()
        assert "work.txt" in pushed and OUTCOME_PATH not in pushed
        if mode == "slow":
            assert "time is up" in ctx.said["budget"]


def test_codex_chatgpt_subscription_has_no_api_key_and_keeps_rotated_auth(origin, tmp_path, monkeypatch):
    state = tmp_path / "state"
    cfg = cli.HarnessConfig(state_dir=str(state), codex_auth="chatgpt")
    codex_auth.save(cfg, {
        "auth_mode": "chatgpt",
        "tokens": {"id_token": "", "access_token": "access-one", "refresh_token": "refresh-one"},
        "last_refresh": "2026-01-01T00:00:00Z",
    })
    monkeypatch.setenv("HARNESS_STATE_DIR", str(state))
    monkeypatch.setenv("HARNESS_CODEX_AUTH", "chatgpt")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    script = tmp_path / "codex"
    script.write_text(SUBSCRIPTION_FAKE.replace("PYTHON", sys.executable))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    ctx = cli._open(_args(repo=str(tmp_path / "work"), repo_url=str(origin), engine="codex"))
    cli.git.start_branch(ctx.target, ctx.branch, base="main", remote="origin")
    assert cli._drive(ctx, "use the subscription", resume=False) == "  1 Codex turn(s)"
    assert ctx.terminal == "paused"
    assert codex_auth.load(cfg)["tokens"]["refresh_token"] == "refresh-two"
    found = transcript.of(ctx).data(ctx, ctx.terminal, {})
    assert "access-one" not in json.dumps(found) and "refresh-two" not in json.dumps(found)


@pytest.mark.parametrize("asking", [False, True])
def test_codex_report(tmp_path, codex_cli, capsys, asking):
    overrides = {"engine": "codex", "state_dir": str(tmp_path / "state"), "target": "podman"}

    def acquire(cfg, spec):
        return LocalTarget(repo=str(tmp_path / "work"))

    if asking:
        status = ask.run("digest", "Write the digest.", None, overrides, acquire=acquire)
    else:
        spec = job.JobSpec(name="digest", path=tmp_path, prompt="Write the digest.", settings={})
        cfg = job.config(spec, overrides)
        status = job.run(spec, cfg, acquire=acquire)
        writes = job.write_rules(spec, cfg)
        assert len(writes) == len(job.RUN_WRITES) + 1
        assert writes[-1]["path"] == "/v1/responses"
    assert status == 0
    out = capsys.readouterr().out
    payload = json.loads(out.split("HARNESS_JOB ", 1)[1].splitlines()[0])
    assert payload["state"] == "reported" and payload["metrics"]["codex_turns"] == 1
    assert "From the fake CLI" in out


def test_codex_subscription_job_writes_cover_chatgpt_and_token_refresh(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = cli.HarnessConfig(engine="codex", codex_auth="chatgpt", state_dir=str(tmp_path / "state"))
    codex_auth.save(cfg, {"auth_mode": "chatgpt", "tokens": {
        "id_token": "", "access_token": "access", "refresh_token": "refresh"}})
    spec = job.JobSpec(name="digest", path=tmp_path, prompt="report", settings={})

    writes = job.write_rules(spec, cfg)
    assert writes[0] == job.RUN_WRITES[0]
    assert {(write["host"], write["path"]) for write in writes[1:]} == {
        ("chatgpt.com", "/backend-api/codex/responses*"),
        ("chatgpt.com", "/backend-api/codex/analytics-events/events"),
        ("auth.openai.com", "/oauth/token"),
    }


def test_codex_task_chat_applies_the_outcome(origin, tmp_path, codex_cli, monkeypatch):
    def interactive(target, command, **kwargs):
        assert "codex" in command and "current task" in command and "fake-key" not in command
        outcome = Path(target.repo) / OUTCOME_PATH
        outcome.parent.mkdir(exist_ok=True)
        outcome.write_text(json.dumps({"state": "pause", "summary": "Discussed it", "next_step": "Carry on"}))
        return 0

    monkeypatch.setattr(LocalTarget, "interactive_shell", interactive)
    args = _args(repo=str(tmp_path / "work"), repo_url=str(origin), engine="codex")
    assert cli.cmd_chat(args) == 0
    assert "Discussed it" in git(origin, "show", "harness/t:docs/tasks/t.md")


PROJECT_FAKE = r"""#!PYTHON
import json, os, pathlib, re, subprocess, sys

if "--version" in sys.argv:
    print("codex-cli 0.174.0")
    sys.exit(0)
home = pathlib.Path(os.environ["CODEX_HOME"])
prompt = sys.stdin.read()
tool = re.search(r"python3 (\S+project_tool\.py)", prompt).group(1)
# The run's Codex home is denied to the shell (config.toml): the tool the agent runs must not be in it.
assert f'"{home}" = "deny"' in (home / "config.toml").read_text()
assert not pathlib.Path(tool).resolve().is_relative_to(home.resolve()), tool
status = subprocess.run([sys.executable, tool, "status"], capture_output=True, text=True)
assert status.returncode == 0 and "M1" in status.stdout, status.stderr
pathlib.Path(os.environ["TEST_TOOL_FILE"]).write_text(tool)
pathlib.Path(".harness").mkdir(exist_ok=True)
pathlib.Path(".harness/outcome.json").write_text(json.dumps({
    "state": "pause", "summary": "read the milestone", "next_step": "build it"}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 1}}), flush=True)
"""


def test_a_subscription_runs_project_tool_is_outside_the_denied_codex_home(origin, tmp_path, monkeypatch):
    """The project tool was put in the run's Codex home, which a subscription run's shell is denied: in a project
    the agent could not run it ("the project tool is inaccessible"), so it could not tick, log or decide."""
    from .test_project import _project_origin

    _project_origin(tmp_path, origin)
    state = tmp_path / "state"
    cfg = cli.HarnessConfig(state_dir=str(state), codex_auth="chatgpt")
    codex_auth.save(cfg, {"auth_mode": "chatgpt", "tokens": {"id_token": "", "access_token": "a", "refresh_token": "r"},
                          "last_refresh": "2026-01-01T00:00:00Z"})
    monkeypatch.setenv("HARNESS_STATE_DIR", str(state))
    monkeypatch.setenv("HARNESS_CODEX_AUTH", "chatgpt")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("TEST_TOOL_FILE", str(tmp_path / "tool-path"))
    script = tmp_path / "codex"
    script.write_text(PROJECT_FAKE.replace("PYTHON", sys.executable))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    ctx = cli._open(_args(repo=str(tmp_path / "work"), repo_url=str(origin), engine="codex"))
    assert cli._start(ctx, "") == "  1 Codex turn(s)"
    assert ctx.project and ctx.terminal == "paused"
    assert not Path((tmp_path / "tool-path").read_text()).parent.exists()  # removed with the run's Codex home
