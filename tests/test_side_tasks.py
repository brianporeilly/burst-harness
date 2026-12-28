"""A side task (run --side) in a project whose plan another task works through: a task document of its own, and a PR
that leaves the plan's files alone."""

import pytest

from harness import cli, terminal

from . import fake_llama
from .conftest import git as sh
from .test_agents import llama  # noqa: F401 -- the fixture
from .test_base_branch import FINISH, PAUSE, shell, task  # noqa: F401 -- task: a fixture
from .test_project import PLAN, _project_origin

EDIT = shell("echo hi > fix.txt; echo more >> PLAN.md; echo idea > BACKLOG.md; git rm -q PROGRESS.md")


@pytest.fixture
def side(tmp_path, task, origin):  # noqa: F811
    _project_origin(tmp_path, origin)
    for checkout in ("other", "work"):
        sh(tmp_path / checkout, "pull", "-q", "origin", "main")
    return task


def _run(task, *steps, args=()):  # noqa: F811
    return task.burst("run", "t", "--task", "Fix the button.", "--side", *args, steps=steps)


def _files(origin):
    return set(sh(origin, "diff", "--name-only", "main...harness/t").splitlines())


def test_it_keeps_a_task_document_and_is_told_whose_the_plan_is(side, origin):
    result = _run(side, shell("echo hi > fix.txt"), PAUSE)
    system = fake_llama._text(side.requests[0]["messages"][0]["content"])
    assert "This is a side task" in side.prompt() and "This repo is a project with a plan" not in system
    assert "Fix the button." in side.prompt() and "Current milestone" not in side.prompt()
    assert result["state"] == "paused" and not result["project"]
    assert _files(origin) == {"fix.txt", "docs/tasks/t.md"}
    _run(side, PAUSE)
    assert "This is a side task" in side.prompt() and "<task-document" in side.prompt()


def test_its_pr_is_refused_once_for_the_plans_files_then_they_are_put_back(side, origin):
    result = _run(side, EDIT, FINISH, FINISH)
    said = side.answer(2)
    assert "BACKLOG.md, PLAN.md, PROGRESS.md, which another task keeps" in said
    assert result["state"] == "pushed_no_pr" and _files(origin) == {"fix.txt", "docs/tasks/t.md"}


def test_the_files_are_put_back_before_the_merge_they_would_conflict_in(side, origin):
    _run(side, EDIT, side.landing("PLAN.md", PLAN.replace("orbital toy", "orbital game").replace("'", "")), FINISH, FINISH)
    assert "orbital game" in side.pushed("PLAN.md") and side.mergeable()
    assert _files(origin) == {"fix.txt", "docs/tasks/t.md"}


def test_put_back_by_the_agent_nothing_more_is_said(side, origin):
    result = _run(side, EDIT, FINISH, shell("git checkout origin/main -- PLAN.md PROGRESS.md; rm BACKLOG.md"), FINISH)
    assert result["state"] == "pushed_no_pr" and "Put back" not in side.out
    assert _files(origin) == {"fix.txt", "docs/tasks/t.md"}


def test_without_a_plan_it_is_a_task_like_any_other(task, origin):  # noqa: F811
    result = _run(task, shell("echo idea > BACKLOG.md"), FINISH)
    assert "side task" not in task.prompt() and result["state"] == "pushed_no_pr"
    assert "BACKLOG.md" in _files(origin)


def test_it_needs_a_task_and_no_setup_round(side):
    with pytest.raises(SystemExit, match="--task is needed"):
        cli.main(["--repo", str(side.work), "run", "t", "--side"])
    with pytest.raises(SystemExit, match="one or the other"):
        cli.main(["--repo", str(side.work), "run", "t", "--side", "--setup"])


def test_the_files_are_the_projects_record():
    assert terminal.RECORD_FILES == {"PLAN.md", "PROGRESS.md", "DECISIONS.md", "BACKLOG.md", "FEEDBACK.md"}
