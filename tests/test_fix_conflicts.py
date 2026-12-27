"""A task's open PR that comes to conflict with its base (TaskRunner.check_pr): said to a person, or, with
fix_conflicts, fixed by a burst of its own."""

import pytest

pytest.importorskip("fastapi")

from orchestrator.slack import SlackBot
from orchestrator.tasks import CONFLICT_FIXES, TasksError

from .test_tasks import PR1, _runner, _settled, harness  # noqa: F401 (harness: a fixture)


def _task(tmp_path, harness, **options):  # noqa: F811
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "Add f", "slug": "t", **options})
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    return runner


def _look(runner, times=1):
    for _ in range(times):
        runner.check_pr("t", 0)


def test_a_conflict_is_said_once_the_forge_has_said_it_twice(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path, harness)
    harness.conflicts[PR1] = True
    _look(runner)
    assert runner.task("t")["attention"]["why"] == "pr"  # a Forgejo says so while it is still looking
    _look(runner)
    assert runner.task("t")["attention"] == {
        "why": "conflict", "text": "the PR conflicts with trunk: continue the task to resolve it"}
    assert len(harness.started) == 1  # not opted in
    harness.conflicts[PR1] = None  # the forge doesn't know: as it was
    _look(runner)
    assert runner.task("t")["attention"]["why"] == "conflict"
    harness.conflicts[PR1] = False
    _look(runner)
    assert runner.task("t")["attention"]["why"] == "pr"


def test_opted_in_a_conflict_starts_a_burst_for_it_alone(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path, harness, fix_conflicts=True)
    harness.conflicts[PR1] = True
    _look(runner, 2)
    assert len(harness.started) == 2 and harness.argv(1)[-1] == "--fix-conflict"
    assert runner.task("t")["bursts"][1]["by_conflict"] is True
    harness.started[1][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    harness.conflicts[PR1] = False
    _look(runner, 2)
    assert len(harness.started) == 2
    runner.resume("t", "And g.")  # a person's: an ordinary burst
    assert "--fix-conflict" not in harness.argv(2)


def test_after_so_many_bursts_the_conflict_is_a_persons(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path, harness, fix_conflicts=True)
    harness.conflicts[PR1] = True
    for n in range(1, CONFLICT_FIXES + 1):
        _look(runner, 2)
        assert len(harness.started) == n + 1
        harness.started[n][1].finish(0, state="pr", pr=PR1)
        _settled(runner, "t", "pr")
    _look(runner, 3)
    assert len(harness.started) == CONFLICT_FIXES + 1
    said = runner.task("t")["attention"]
    assert said["why"] == "conflict" and f"still after {CONFLICT_FIXES} burst(s)" in said["text"]
    runner.resume("t", "Take theirs.")  # a person's continuing starts the count again
    harness.started[-1][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    _look(runner, 2)
    assert harness.argv(len(harness.started) - 1)[-1] == "--fix-conflict"


def test_only_an_open_pr_is_fixed(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path, harness, fix_conflicts=True)
    harness.conflicts[PR1] = True
    harness.prs[PR1] = "closed"
    _look(runner, 3)
    assert len(harness.started) == 1
    harness.prs[PR1] = "merged"  # merged just as the burst would start: no next round is started for it
    with pytest.raises(TasksError, match="no longer open"):
        runner.resume("t", conflict=True)
    assert len(harness.started) == 1 and runner.task("t")["state"] == "merged"


def test_a_merge_with_nothing_to_resolve_is_not_reviewed_again(tmp_path, harness):  # noqa: F811
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "Add f", "slug": "t", "fix_conflicts": True,
                   "auto_review": {"model": "claude-opus-5-5", "max_cycles": 2}})
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    for _ in range(200):
        if len(harness.started) == 2:
            break
        __import__("threading").Event().wait(0.02)
    harness.started[1][1].finish(0, state="reviewed", said={"review": "Good.", "verdict": "approve", "posted": "x"})
    _settled(runner, "t", "pr")
    harness.conflicts[PR1] = True
    _look(runner, 2)
    assert harness.argv(2)[-1] == "--fix-conflict"
    harness.started[2][1].finish(0, state="pr", pr=PR1, said={"conflict": "none"})
    _settled(runner, "t", "pr")
    __import__("threading").Event().wait(0.3)
    assert len(harness.started) == 3 and runner.task("t")["review_status"]["verdict"] == "approve"

    harness.conflicts[PR1] = True
    _look(runner, 2)
    harness.started[3][1].finish(0, state="pr", pr=PR1)  # resolved by a model: new work, reviewed as any
    for _ in range(200):
        if len(harness.started) == 5:
            break
        __import__("threading").Event().wait(0.02)
    assert "review" in harness.argv(4)


def test_it_is_turned_on_and_off_and_cloned(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path, harness)
    assert runner.task("t")["fix_conflicts"] is False
    assert runner.fix_conflicts("t", True)["fix_conflicts"] is True and runner.clone_spec("t")["fix_conflicts"] is True
    assert runner.fix_conflicts("t", False)["fix_conflicts"] is False
    runner.create({"prompt": "Why?", "slug": "q", "fix_conflicts": True})
    assert runner.task("q")["fix_conflicts"] is False
    with pytest.raises(TasksError, match="question"):
        runner.fix_conflicts("q", True)


def test_slack_says_why_the_burst_started_and_that_nothing_had_to_be_resolved(tmp_path, harness):  # noqa: F811
    bot = SlackBot.__new__(SlackBot)
    record = {"slug": "t", "repo": "r", "base_branch": "main", "bursts": [{}, {}], "by_conflict": True, "pr": PR1}
    assert "The PR conflicts with `main`, so burst 2 started by itself" in bot._about("started", record)
    assert "Nothing had to be resolved" in bot._about("ended", {**record, "state": "pr", "said": {"conflict": "none"}})
