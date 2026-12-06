"""Codex task bursts use the real harness and a fake CLI."""

import json
import os
import sys
import time

import pytest

from harness import cli, transcript
from harness.task_outcome import OUTCOME_PATH

from .conftest import git
from .test_cli import _args

FAKE = r"""#!PYTHON
import json, os, pathlib, sys, time

assert os.environ.get("CODEX_API_KEY") == "fake-key"
assert "--json" in sys.argv and "-" == sys.argv[-1]
prompt = sys.stdin.read()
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
