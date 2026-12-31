"""Codex as a PR's reviewer (codex.CodexReview, review.of_pr): read-only, its last message the review; and in the
orchestrator, chosen for a review or the review loop, and waiting for the ChatGPT login in the queue."""

import json
import os
import sys

import pytest

pytest.importorskip("fastapi")

from harness import cli, codex_auth
from harness.config import HarnessConfig
from orchestrator import servers as model_servers
from orchestrator.servers import CODEX_LOGIN, ModelServers
from orchestrator.slack import _reviewer
from orchestrator.tasks import TasksError

from .conftest import git as sh_git
from .test_review_pr import PR, _result, comments, earlier, pushed  # noqa: F401 -- fixtures
from .test_task_review import _with_pr
from .test_tasks import _runner, _settled, harness  # noqa: F401 -- harness: a fixture

FAKE = r"""#!PYTHON
import json, os, pathlib, sys, time
if "--version" in sys.argv:
    print("codex-cli 0.174.0")
    sys.exit(0)
home = pathlib.Path(os.environ["CODEX_HOME"])
pathlib.Path(os.environ["CODEX_SEEN"]).write_text(json.dumps({
    "argv": sys.argv[1:], "config": (home / "config.toml").read_text(), "home": str(home), "prompt": sys.stdin.read()}))
said = lambda text: print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}), flush=True)
said("I'll read the change first.")
mode = os.environ.get("CODEX_MODE", "")
if mode == "slow":
    time.sleep(60)
if mode == "failed":
    print(json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}}), flush=True)
    sys.exit(1)
said("1. **blocking** f.py:2 returns 1.\n\nVERDICT: REQUEST_CHANGES")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 3, "output_tokens": 5}}), flush=True)
"""


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """A fake codex on PATH; what it was run with."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "codex").write_text(FAKE.replace("PYTHON", sys.executable))
    (bin_dir / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CODEX_SEEN", str(tmp_path / "seen.json"))
    return lambda: json.loads((tmp_path / "seen.json").read_text())


def _login(cfg):
    codex_auth.save(cfg, {"auth_mode": "chatgpt", "last_refresh": "2026-01-01T00:00:00Z",
                          "tokens": {"id_token": "", "access_token": "one", "refresh_token": "two"}})


def _review(tmp_path, origin, *more):
    return cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "codex",
                     "--model", "gpt-6.2-astra", "--effort", "high", "review", "t1", "--pr", PR, *more])


@pytest.mark.parametrize("auth", ["api-key", "chatgpt"])
def test_codex_reviews_the_pr_read_only(tmp_path, origin, pushed, comments, codex, monkeypatch, capsys, auth):  # noqa: F811
    if auth == "api-key":
        monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    else:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("HARNESS_STATE_DIR", str(tmp_path / "state"))
        _login(HarnessConfig(state_dir=str(tmp_path / "state")))
    # The harness's own engine is set to a local model, as an orchestrator's may be: not what Codex runs on.
    monkeypatch.setenv("HARNESS_PROVIDER", "llamacpp")
    monkeypatch.setenv("HARNESS_BASE_URL", "http://127.0.0.1:9")
    assert _review(tmp_path, origin) == cli.EXIT_DONE
    result = _result(capsys.readouterr().out)
    assert result["state"] == "reviewed"
    # Its last message is the review, not what it said on the way.
    assert result["said"] == {"review": "1. **blocking** f.py:2 returns 1.", "verdict": "request_changes",
                              "by": "Codex (gpt-6.2-astra, effort high)", "comment": f"{PR}#issuecomment-1"}
    assert "I'll read the change first" not in comments[0][1]
    assert result["metrics"]["tokens"]["output"] == 5
    assert (result["model"], result["base_url"]) == ("openai gpt-6.2-astra", "")
    seen = codex()
    assert 'extends = ":read-only"' in seen["config"] and '= "write"' not in seen["config"]
    assert f'"{seen["home"]}" = "deny"' in seen["config"]
    assert "--sandbox" not in seen["argv"]  # it would take the profile's place
    assert 'approval_policy="never"' in seen["argv"] and 'model_reasoning_effort="high"' in seen["argv"]
    assert "return 1" in seen["prompt"] and "VERDICT: REQUEST_CHANGES" in seen["prompt"]
    assert "You have about 30 minutes and are stopped then" in seen["prompt"]
    assert "model calls" not in seen["prompt"]  # it counts none
    assert sh_git(origin, "rev-parse", "harness/t1").strip() == pushed


@pytest.mark.parametrize(("mode", "why"), [("failed", "Codex ended without finishing"), ("slow", "minute")])
def test_a_codex_review_that_does_not_finish_posts_nothing(tmp_path, origin, pushed, comments, codex,  # noqa: F811
                                                           monkeypatch, capsys, mode, why):
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    monkeypatch.setenv("CODEX_MODE", mode)
    if mode == "slow":
        import time

        stop = time.time() + 5
        monkeypatch.setattr(cli.budget.Budget, "stop_at", lambda self: stop)
        monkeypatch.setattr(cli.budget.Budget, "check", lambda self: "30 minutes")
    with pytest.raises(SystemExit, match=f"The review failed, and nothing was posted: .*{why}"):
        _review(tmp_path, origin)
    assert comments == [] and _result(capsys.readouterr().out)["state"] == "error"


def test_codex_is_not_held_to_a_number_of_calls_it_does_not_count(tmp_path, origin, pushed, comments):  # noqa: F811
    with pytest.raises(SystemExit, match="limit its review with --max-minutes"):
        _review(tmp_path, origin, "--max-calls", "5")


# --- the orchestrator ---------------------------------------------------------------------------------------------


def test_a_review_by_codex_from_the_orchestrator(tmp_path, harness, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    runner = _with_pr(tmp_path, harness)
    runner.review("t", {"engine": "codex", "model": "gpt-6.2-astra", "effort": "high"}, user="brian")
    argv, process = harness.started[1]
    assert argv[argv.index("--engine") + 1] == "codex" and "bypassPermissions" not in argv
    at = argv.index("review")
    assert argv[at - 4:at] == ["--model", "gpt-6.2-astra", "--effort", "high"]
    assert process.env["OPENAI_API_KEY"] == "fake-key"
    process.finish(0, state="reviewed", said={"review": "x", "by": "Codex", "verdict": "approve"})
    burst = _settled(runner, "t", "pr")["bursts"][-1]
    assert burst["review"] == {"engine": "codex", "model": "gpt-6.2-astra", "effort": "high", "by": "brian"}
    assert _reviewer(burst["review"]) == "Codex (gpt-6.2-astra)" and _reviewer({"engine": "codex"}) == "Codex"


def test_the_review_loop_takes_codex_and_bad_choices_are_refused(tmp_path, harness):  # noqa: F811
    runner = _with_pr(tmp_path, harness)
    loop = runner._auto_review({"engine": "codex", "model": "gpt-6.2-astra", "max_cycles": 2})
    assert loop == {"engine": "codex", "model": "gpt-6.2-astra", "max_cycles": 2}
    assert runner._auto_review({"engine": "claude-code", "model": "m"}) == {"model": "m", "max_cycles": 3}
    for bad, why in (({"engine": "strands"}, "claude-code or codex"), ({"engine": "codex", "effort": "huge"}, "effort is")):
        with pytest.raises(TasksError, match=why):
            runner._auto_review(bad)
    with pytest.raises(TasksError, match="max_minutes"):
        runner.replay("t", {"engine": "codex", "base": "a" * 40, "head": "b" * 40, "max_calls": 5})


def test_runs_on_the_chatgpt_login_wait_for_it_in_the_queue_not_in_a_slot(tmp_path, harness, monkeypatch):  # noqa: F811
    monkeypatch.setattr(model_servers.codex_auth, "is_subscription", lambda cfg: True)
    asked = []
    runner = _runner(tmp_path, limit=2, servers=ModelServers(wait_for_idle=True, busy=lambda s: asked.append(s) or 0))
    for slug in ("one", "two"):
        runner.create({"repo": "me/proj", "prompt": "x", "slug": slug, "engine": "codex"})
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "three", "engine": "claude-code"})
    assert runner.task("one")["state"] == "running" and runner.task("three")["state"] == "running"  # the free slot
    waiting = runner.task("two")
    assert waiting["state"] == "queued" and waiting["wait"] == f"{CODEX_LOGIN} is in use by task one"
    assert asked == []  # it is no server to ask
    harness.started[0][1].finish(0, state="pr", pr=PR)
    _settled(runner, "one", "pr")
    assert runner.task("two")["state"] == "running"


def test_a_codex_review_takes_the_login_and_a_claude_review_of_a_codex_task_does_not(tmp_path, harness,  # noqa: F811
                                                                                     monkeypatch):
    monkeypatch.setattr(model_servers.codex_auth, "is_subscription", lambda cfg: True)
    runner = _runner(tmp_path)
    task = {"slug": "t", "repo": "me/proj", "engine": "codex", "model": "", "provider": "openai"}
    assert runner._models(task) == {CODEX_LOGIN: ""}
    assert runner._models({**task, "review": {"model": "claude-opus-5-6"}}) == {}
    assert runner._models({**task, "engine": "claude-code", "review": {"engine": "codex", "model": ""}}) == {CODEX_LOGIN: ""}
