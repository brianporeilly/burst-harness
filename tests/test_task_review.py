"""A review of a task's open PR, asked for from the orchestrator (TaskRunner.review, `harness review`): Claude Code
with a model, or a profile, with a fresh context; the task as it was afterwards."""

import threading

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from orchestrator.app import create_app
from orchestrator.tasks import TasksError

from .test_orchestrator import CHANGE, FakeBackend
from .test_tasks import _runner, _settled, harness  # noqa: F401 (harness: a fixture)

PR = "https://github.com/me/proj/pull/7"


def _with_pr(tmp_path, harness, **options):  # noqa: F811
    runner = _runner(tmp_path, **options)
    runner.create({"repo": "me/proj", "prompt": "Add f", "slug": "t", "engine": "strands", "provider": "llamacpp",
                   "base_url": "http://llm.lan:8080"})
    harness.started[0][1].finish(0, state="pr", pr=PR, said={"summary": "added f"})
    _settled(runner, "t", "pr")
    return runner


def test_a_review_runs_claude_code_on_the_prs_branch_and_leaves_the_task_as_it_was(tmp_path, harness,  # noqa: F811
                                                                                    monkeypatch):
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "reviewer-secret")
    runner = _with_pr(tmp_path, harness)
    assert "GITHUB_REVIEWER_TOKEN" not in harness.started[0][1].env  # the author's burst: never the reviewer's
    runner.review("t", {"model": "claude-sonnet-5-5"}, user="brian")
    argv, process = harness.started[1]
    assert argv[argv.index("--engine") + 1] == "claude-code" and "bypassPermissions" in argv
    at = argv.index("review")
    assert argv[at - 2:at] == ["--model", "claude-sonnet-5-5"]
    assert argv[at:] == ["review", "t", "--pr", PR, "--branch", "harness/t"]
    assert "HARNESS_PROVIDER" not in process.env and "HARNESS_BASE_URL" not in process.env  # not the task's model
    assert process.env["GITHUB_REVIEWER_TOKEN"] == "reviewer-secret"  # the review posts as the reviewer
    assert runner.task("t")["state"] == "running"

    process.finish(0, state="reviewed", said={"review": "f.py:2 returns 1.", "by": "Claude Code (claude-sonnet-5-5)",
                                              "comment": PR + "#issuecomment-1"})
    done = _settled(runner, "t", "pr")
    burst = done["bursts"][-1]
    assert burst["state"] == "reviewed" and burst["review"] == {"model": "claude-sonnet-5-5", "by": "brian"}
    assert burst["said"]["comment"] == PR + "#issuecomment-1"
    assert done["said"] == {"summary": "added f"} and done["pr"] == PR  # the task's own, as they were
    assert "review" not in done and "after" not in done
    assert "=== review 2," in runner.task("t")["output"]

    runner.resume("t", "address the review")  # continuing is a burst of the task again, on its own model
    argv = harness.argv()
    assert argv[argv.index("--engine") + 1] == "strands" and "run" in argv and "review" not in argv


def test_a_profile_reviews_and_a_failed_review_still_leaves_the_task_as_it_was(tmp_path, harness, monkeypatch):  # noqa: F811
    runner = _with_pr(tmp_path, harness)
    with pytest.raises(TasksError, match="No profile named nobody"):
        runner.review("t", {"profile": "nobody"})
    runner.base = runner.base.__class__(**{**runner.base.__dict__, "agents": {"critic": {"provider": "anthropic"}}})
    runner.review("t", {"profile": "critic"})
    argv, process = harness.started[1]
    assert argv[argv.index("--engine") + 1] == "strands" and argv[-2:] == ["--by", "critic"]
    process.finish(1)
    done = _settled(runner, "t", "pr")
    assert done["bursts"][-1]["state"] == "failed" and done["state"] == "pr"


def test_only_an_open_pr_of_an_idle_task_is_reviewed(tmp_path, harness):  # noqa: F811
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "Add f", "slug": "t"})
    with pytest.raises(TasksError, match="has no PR to review"):
        runner.review("t", {})
    harness.started[0][1].finish(0, state="pr", pr=PR)
    _settled(runner, "t", "pr")
    with pytest.raises(TasksError, match="a profile or a model, not both"):
        runner.review("t", {"profile": "p", "model": "m"})
    with pytest.raises(TasksError, match="a model's id"):
        runner.review("t", {"model": "two words"})
    runner.review("t", {})
    with pytest.raises(TasksError, match="the task is running"):
        runner.review("t", {})
    harness.started[1][1].finish(0, state="reviewed", said={"review": "NO FINDINGS", "by": "Claude Code"})
    _settled(runner, "t", "pr")
    harness.prs[PR] = "merged"
    with pytest.raises(TasksError, match="not open to review"):
        runner.review("t", {})


def test_a_queued_review_cancelled_leaves_the_task_as_it_was(tmp_path, harness):  # noqa: F811
    runner = _with_pr(tmp_path, harness, limit=1)
    runner.create({"repo": "me/other", "prompt": "Busy", "slug": "busy"})  # takes the one slot
    runner.review("t", {"model": "claude-opus-5-5"})
    assert runner.task("t")["state"] == "queued"
    runner.cancel("t")
    assert runner.task("t")["state"] == "pr" and "review" not in runner.task("t")


def test_the_review_api(tmp_path, harness):  # noqa: F811
    runner = _with_pr(tmp_path, harness)
    client = TestClient(create_app(FakeBackend(), tasks=runner, hosts=("orchestrator.lan",), user_header="Remote-User"),
                        base_url="http://orchestrator.lan")
    signed_in = {**CHANGE, "Remote-User": "brian"}
    assert client.post("/api/tasks/t/review", json={}, headers={"Remote-User": "b"}).status_code == 403
    asked = client.post("/api/tasks/t/review", json={"model": "claude-opus-5-5"}, headers=signed_in)
    assert asked.status_code == 202 and asked.json()["state"] in ("queued", "running")
    assert client.post("/api/tasks/t/review", json={}, headers=signed_in).status_code == 400  # one at a time


def test_slack_says_a_review_started_and_where_its_comment_is():
    from orchestrator.slack import SlackBot

    about = SlackBot._about
    record = {"repo": "me/proj", "review": {"model": "claude-sonnet-5-5"}, "bursts": [{}]}
    assert about(None, "started", record) == ":mag: Reviewing the PR with Claude Code (claude-sonnet-5-5)."
    done = {"repo": "me/proj", "bursts": [{"state": "reviewed", "review": {"profile": "critic"},
                                           "said": {"by": "critic", "comment": PR + "#c1"}}]}
    assert about(None, "reviewed", done) == f":mag: critic reviewed the PR: {PR}#c1."
    done["bursts"][0]["said"] = {"by": "critic", "verdict": "request_changes", "posted": PR + "#r2"}
    assert about(None, "reviewed", done) == f":mag: critic reviewed the PR and asked for changes: {PR}#r2."
    failed = {"repo": "me/proj", "bursts": [{"state": "failed", "review": {"profile": "critic"}}]}
    assert about(None, "reviewed", failed) == ":x: The review by critic failed."


BASE, HEAD = "a" * 40, "b" * 40


def test_a_replay_reviews_a_merged_change_as_it_stood_posting_nothing(tmp_path, harness, monkeypatch):  # noqa: F811
    """To compare reviewers on changes whose review is known: the task's repo at a commit, against another, with
    no reviewer token, none of the review loop, and nothing told; the task as it was afterwards."""
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "reviewer-secret")
    told = []
    runner = _runner(tmp_path)
    runner.base = runner.base.__class__(**{**runner.base.__dict__, "agents": {"critic": {"provider": "anthropic"}}})
    runner.create({"repo": "me/proj", "prompt": "Add f", "slug": "t", "engine": "strands", "provider": "llamacpp",
                   "base_url": "http://llm.lan:8080", "auto_review": {"profile": "critic", "max_cycles": 2}})
    harness.started[0][1].finish(0, state="pr", pr=PR, said={"summary": "added f"})
    for _ in range(200):  # the loop's review of the PR
        if len(harness.started) == 2:
            break
        threading.Event().wait(0.02)
    harness.started[1][1].finish(0, state="reviewed", said={"review": "Fine.", "by": "critic", "verdict": "approve",
                                                            "posted": PR + "#review-1"})
    _settled(runner, "t", "pr")
    runner.watchers.append(lambda event, record: told.append(event))
    harness.prs[PR] = "merged"
    runner.check_pr("t", 0, auto=False)
    status = runner.task("t").get("review_status")
    assert runner.task("t")["state"] == "merged"

    for bad, match in (({"profile": "critic", "base": "main", "head": HEAD}, "base is a commit's id"),
                       ({"profile": "critic", "base": BASE, "head": ""}, "head is a commit's id"),
                       ({"profile": "critic", "base": BASE, "head": HEAD, "pr": "not a url"}, "the PR's URL"),
                       ({"profile": "nobody", "base": BASE, "head": HEAD}, "No profile named nobody")):
        with pytest.raises(TasksError, match=match):
            runner.replay("t", bad)

    runner.replay("t", {"profile": "critic", "base": BASE, "head": HEAD, "pr": PR}, user="controller")
    argv, process = harness.started[-1]
    at = argv.index("review")
    assert argv[at:] == ["review", "t", "--replay", "--base", BASE, "--head", HEAD, "--pr", PR, "--by", "critic"]
    assert "--branch" not in argv
    assert "GITHUB_REVIEWER_TOKEN" not in process.env  # nothing to post with
    assert "started" not in told

    process.finish(0, state="reviewed", said={"review": "f.py:2 returns 1.", "by": "critic",
                                              "verdict": "request_changes",
                                              "replay": {"base": BASE, "head": HEAD, "pr": PR}},
                   delegated={"critic": {"metrics": {"tokens": {"input": 10, "output": 2}}}})
    done = _settled(runner, "t", "merged")
    burst = done["bursts"][-1]
    assert burst["state"] == "reviewed" and burst["said"]["verdict"] == "request_changes"
    assert burst["review"] == {"profile": "critic", "replay": {"base": BASE, "head": HEAD, "pr": PR},
                               "by": "controller"}
    assert burst["delegated"]["critic"]["metrics"]["tokens"]["input"] == 10
    assert done.get("review_status") == status  # the loop is left alone: no fix queued, no cycle counted
    assert len(harness.started) == 3 and told == []

    with pytest.raises(TasksError, match="a question"):
        runner.create({"prompt": "What is f?", "slug": "q"})
        runner.replay("q", {"base": BASE, "head": HEAD})


def test_the_replay_api(tmp_path, harness):  # noqa: F811
    runner = _with_pr(tmp_path, harness)
    client = TestClient(create_app(FakeBackend(), tasks=runner, hosts=("orchestrator.lan",), user_header="Remote-User"),
                        base_url="http://orchestrator.lan")
    signed_in = {**CHANGE, "Remote-User": "brian"}
    asked = client.post("/api/tasks/t/replay", json={"base": BASE[:7], "head": HEAD}, headers=signed_in)
    assert asked.status_code == 202 and asked.json()["state"] in ("queued", "running")
    assert client.post("/api/tasks/t/replay", json={"base": BASE, "head": HEAD}, headers=signed_in).status_code == 400


def test_a_replay_takes_its_own_instructions_paths_left_out_and_limits(tmp_path, harness):  # noqa: F811
    """The same instructions for each of the repos compared, rather than the harness's; checked before queueing."""
    runner = _with_pr(tmp_path, harness)
    for bad, match in (({"instructions": 7}, "instructions are text"),
                       ({"instructions": "x" * 20001}, "instructions are text"),
                       ({"exclude": "Cargo.lock"}, "exclude is a list"),
                       ({"exclude": [":(top)x"]}, "exclude is a list"),
                       ({"exclude": ["a\nb"]}, "exclude is a list"),
                       ({"max_minutes": 0}, "max_minutes is a whole number from 1 to 240"),
                       ({"max_calls": "150"}, "max_calls is a whole number"),
                       ({"max_calls": True}, "max_calls is a whole number")):
        with pytest.raises(TasksError, match=match):
            runner.replay("t", {"base": BASE, "head": HEAD, **bad})
    runner.replay("t", {"base": BASE, "head": HEAD, "instructions": " -Score it, in a table. ",
                        "exclude": ["Cargo.lock", "-odd/"], "max_minutes": 60, "max_calls": 150})
    argv = harness.started[-1][0]
    assert argv[argv.index("review"):] == ["review", "t", "--replay", "--base", BASE, "--head", HEAD,
                                           "--instructions=-Score it, in a table.", "--exclude=Cargo.lock",
                                           "--exclude=-odd/", "--max-minutes=60", "--max-calls=150"]
    assert runner.task("t")["review"]["replay"]["max_calls"] == 150


def test_claude_codes_review_can_be_given_an_effort_in_a_review_the_loop_and_a_replay(tmp_path, harness):  # noqa: F811
    """`claude --effort` for the reviewer, not the task's own effort: kept in the burst's review spec."""
    runner = _with_pr(tmp_path, harness)
    runner.base = runner.base.__class__(**{**runner.base.__dict__, "agents": {"critic": {"provider": "anthropic"}}})
    for bad, match in (({"model": "claude-sonnet-5-5", "effort": "huge"}, "effort is one of low, medium"),
                       ({"profile": "critic", "effort": "high"}, "a profile's reviews use the profile's own")):
        with pytest.raises(TasksError, match=match):
            runner.review("t", bad)
        with pytest.raises(TasksError, match=match):
            runner.replay("t", {"base": BASE, "head": HEAD, **bad})
        with pytest.raises(TasksError, match=match):
            runner.auto_review("t", {"on": True, **bad})

    runner.review("t", {"model": "claude-sonnet-5-5", "effort": "xhigh"}, user="brian")
    argv, process = harness.started[-1]
    at = argv.index("review")
    assert argv[at - 4:at] == ["--model", "claude-sonnet-5-5", "--effort", "xhigh"]
    assert runner.task("t")["review"] == {"model": "claude-sonnet-5-5", "effort": "xhigh"}
    process.finish(0, state="reviewed", said={"review": "Fine.", "by": "Claude Code (claude-sonnet-5-5, effort xhigh)"})
    burst = _settled(runner, "t", "pr")["bursts"][-1]
    assert burst["review"] == {"model": "claude-sonnet-5-5", "effort": "xhigh", "by": "brian"}

    runner.replay("t", {"effort": "high", "base": BASE, "head": HEAD})  # Claude Code's default model
    argv = harness.started[-1][0]
    at = argv.index("review")
    assert argv[at - 2:at] == ["--effort", "high"] and "--model" not in argv[at - 4:at]
    assert runner.task("t")["review"]["effort"] == "high"
    harness.started[-1][1].finish(0, state="reviewed", said={"review": "Fine."})
    _settled(runner, "t", "pr")

    runner.auto_review("t", {"on": True, "model": "claude-opus-5-5", "effort": "max", "max_cycles": 3})
    assert runner.task("t")["auto_review"] == {"model": "claude-opus-5-5", "effort": "max", "max_cycles": 3}
    argv = harness.started[-1][0]  # it reviews the open PR now
    at = argv.index("review")
    assert argv[at - 4:at] == ["--model", "claude-opus-5-5", "--effort", "max"]
