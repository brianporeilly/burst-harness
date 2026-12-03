"""A task's forge credentials: a repo's task is given its own forge's tokens and no other's, taken from the
credentials it names (git_credential, reviewer_credential) in place of the forge's own."""

from dataclasses import replace

import pytest

pytest.importorskip("fastapi")

from harness import credentials
from harness.config import HarnessConfig
from orchestrator import tasks as tasks_module
from orchestrator.tasks import TaskRunner, TasksError

from .test_tasks import _settled, harness  # noqa: F401 (harness: a fixture)

REPO = "https://forge.example.com/me/proj.git"
PR = "https://forge.example.com/me/proj/pulls/7"


def _runner(tmp_path, **options):
    base = replace(HarnessConfig.load(None, {}), state_dir=str(tmp_path / "state"), target="local", egress="open",
                   engine="strands", branch_prefix="harness/", forges=("forgejo=https://forge.example.com",))
    return TaskRunner(base, **options)


@pytest.fixture
def tokens(monkeypatch):
    for name, value in {"GH_TOKEN": "github-secret", "FORGEJO_TOKEN": "forge-wide", "PROJ_A_TOKEN": "proj-a-only",
                        "FORGEJO_REVIEWER_TOKEN": "reviewer-wide", "PROJ_A_REVIEWER_TOKEN": "reviewer-a-only",
                        "ANTHROPIC_API_KEY": "model-key"}.items():
        monkeypatch.setenv(name, value)


def test_a_repos_task_gets_its_own_forges_token_and_no_other(tmp_path, harness, tokens):  # noqa: F811
    runner = _runner(tmp_path, limit=2)
    runner.create({"repo": REPO, "prompt": "x", "slug": "forgejo"})
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "github"})
    on_forge, on_github = harness.started[0][1].env, harness.started[1][1].env
    assert on_forge["FORGEJO_TOKEN"] == "forge-wide" and "GH_TOKEN" not in on_forge
    assert on_github["GH_TOKEN"] == "github-secret" and "FORGEJO_TOKEN" not in on_github
    assert on_forge["ANTHROPIC_API_KEY"] == "model-key" == on_github["ANTHROPIC_API_KEY"]
    assert "PROJ_A_TOKEN" not in on_forge


def test_a_question_still_gets_every_forges_token(tmp_path, harness, tokens):  # noqa: F811
    _runner(tmp_path).create({"prompt": "What changed this week?", "slug": "q"})
    env = harness.started[0][1].env
    assert env["GH_TOKEN"] == "github-secret" and env["FORGEJO_TOKEN"] == "forge-wide"


def test_git_credential_stands_in_for_the_forges_token_everywhere_the_task_uses_it(tmp_path, harness, tokens,  # noqa: F811
                                                                                 monkeypatch):
    seen = []
    monkeypatch.setattr(tasks_module.git, "default_branch",
                        lambda url, cfg=None: seen.append(("branch", credentials.get("FORGEJO_TOKEN"))) or "main")
    monkeypatch.setattr(tasks_module.git, "pr_state",
                        lambda url, cfg=None: seen.append(("pr", credentials.get("FORGEJO_TOKEN"))) or "open")
    runner = _runner(tmp_path)
    created = runner.create({"repo": REPO, "prompt": "x", "slug": "t", "git_credential": "PROJ_A_TOKEN"})
    assert created["git_credential"] == "PROJ_A_TOKEN" and created["base_branch"] == "main"
    env = harness.started[0][1].env
    assert env["FORGEJO_TOKEN"] == "proj-a-only" and "PROJ_A_TOKEN" not in env and "GH_TOKEN" not in env
    harness.started[0][1].finish(0, state="pr", pr=PR, said={"summary": "done"})
    _settled(runner, "t", "pr")
    runner.check_pr("t", 0)
    assert seen == [("branch", "proj-a-only"), ("pr", "proj-a-only")]
    assert credentials.get("FORGEJO_TOKEN") == "forge-wide"  # the orchestrator's own, outside those calls
    assert runner.clone_spec("t")["git_credential"] == "PROJ_A_TOKEN"


def test_a_cleared_git_credential_gives_no_token_rather_than_the_forges(tmp_path, harness, tokens, monkeypatch):  # noqa: F811
    runner = _runner(tmp_path)
    runner.create({"repo": REPO, "prompt": "x", "slug": "t", "git_credential": "PROJ_A_TOKEN"})
    harness.started[0][1].finish(0, state="paused", said={"summary": "half"})
    _settled(runner, "t", "paused")
    monkeypatch.delenv("PROJ_A_TOKEN")
    runner.resume("t", "go on")
    assert "FORGEJO_TOKEN" not in harness.started[1][1].env


def test_on_github_git_credential_is_the_harness_git_token_and_the_others_are_withheld(tmp_path, harness, tokens,  # noqa: F811
                                                                                     monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "github-other")
    _runner(tmp_path).create({"repo": "me/proj", "prompt": "x", "slug": "t", "git_credential": "PROJ_A_TOKEN"})
    env = harness.started[0][1].env
    assert env["HARNESS_GIT_TOKEN"] == "proj-a-only" and "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env


def test_a_review_posts_with_the_tasks_reviewer_credential(tmp_path, harness, tokens):  # noqa: F811
    runner = _runner(tmp_path)
    runner.create({"repo": REPO, "prompt": "x", "slug": "t", "git_credential": "PROJ_A_TOKEN",
                   "reviewer_credential": "PROJ_A_REVIEWER_TOKEN"})
    author = harness.started[0][1]
    assert "FORGEJO_REVIEWER_TOKEN" not in author.env  # an author's burst never gets the reviewer's
    author.finish(0, state="pr", pr=PR, said={"summary": "done"})
    _settled(runner, "t", "pr")
    runner.review("t", {"model": "claude-sonnet-5-5"})
    env = harness.started[1][1].env
    assert env["FORGEJO_REVIEWER_TOKEN"] == "reviewer-a-only" and env["FORGEJO_TOKEN"] == "proj-a-only"
    assert "PROJ_A_REVIEWER_TOKEN" not in env


@pytest.mark.parametrize("raw, error", [
    ({"git_credential": "PROJ_B_TOKEN"}, "PROJ_B_TOKEN has no value"),
    ({"git_credential": "proj_a_token"}, "is not the name of a forge token's credential"),
    ({"git_credential": "PLAIN_NAME"}, "is not the name of a forge token's credential"),
    ({"git_credential": "ANTHROPIC_API_KEY"}, "is not the name of a forge token's credential"),
    ({"reviewer_credential": "SLACK_BOT_TOKEN"}, "is not the name of a forge token's credential"),
    ({"git_credential": "PROJ_A_TOKEN", "repo": ""}, "is for a task with a repo"),
])
def test_a_credential_that_cannot_be_used_is_refused_when_the_task_is_made(tmp_path, harness, tokens, raw, error):  # noqa: F811
    with pytest.raises(TasksError, match=error):
        _runner(tmp_path).create({"repo": REPO, "prompt": "x", "slug": "t", **raw})
    assert not harness.started
