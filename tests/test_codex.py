"""Codex task bursts use the real harness and a fake CLI."""

import json
import os
import sys
import time
from pathlib import Path

import pytest

from harness import ask, cli, job, transcript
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
prompt = sys.stdin.read()
if "--skip-git-repo-check" in sys.argv:
    assert "Write the digest." in prompt and "report.md" in prompt
    pathlib.Path("report.md").write_text("# Digest\nFrom the fake CLI")
    print(json.dumps({"type": "turn.completed"}), flush=True)
    sys.exit(0)
assert "do the task" in prompt or "could not be applied" in prompt
pathlib.Path("work.txt").write_text("work")
pathlib.Path(".harness").mkdir(exist_ok=True)
mode = os.environ["TEST_CODEX_MODE"]
if mode == "slow":
    time.sleep(60)
outcome = {"state": "pause", "summary": "did the work", "next_step": "check it"}
if mode == "fixup" and "could not be applied" not in prompt:
    outcome = {"state": "wrong"}
pathlib.Path(".harness/outcome.json").write_text(json.dumps(outcome))
if mode == "failed":
    print(json.dumps({"type": "turn.failed", "error": {"message": "fake failure"}}), flush=True)
    sys.exit(1)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 3,
                                                    "output_tokens": 5}}), flush=True)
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
