"""Notes for a task (TaskRunner.add_note): given to its next burst beside its own work, and never starting one."""

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from orchestrator.app import create_app
from orchestrator.tasks import NOTE_CHARS, NOTES, TaskRunner, TasksError
from orchestrator.tokens import TokenStore

from .test_base_branch import PAUSE, shell, task  # noqa: F401 -- task: a fixture
from .test_agents import llama  # noqa: F401 -- the fixture
from .test_orchestrator import CHANGE, FakeBackend
from .test_tasks import PR1, _runner, _settled, harness  # noqa: F401 (harness: a fixture)


def _given(harness, index=-1):  # noqa: F811
    return [arg.removeprefix("--note=") for arg in harness.argv(index) if arg.startswith("--note=")]


def _waiting(runner):
    return [note["text"] for note in runner.task("t").get("notes") or []]


def _task(tmp_path, **options):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "Add f", "slug": "t", **options})
    return runner


def test_a_note_left_while_a_burst_runs_goes_to_the_next(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path)
    runner.add_note("t", " Use a blue button. ", user="brian")
    runner.add_note("t", "-- and a\nsmaller title", user="brian")
    assert len(harness.started) == 1 and _given(harness) == []
    harness.started[0][1].finish(0, state="paused")
    _settled(runner, "t", "paused")
    assert len(harness.started) == 1 and len(_waiting(runner)) == 2  # it starts nothing
    runner.resume("t", "Go on.")
    assert _given(harness) == ["Use a blue button.", "-- and a\nsmaller title"]
    assert harness.argv()[harness.argv().index("--message") + 1] == "Go on."
    found = runner.task("t")
    assert not found["notes"] and [n["by"] for n in found["bursts"][1]["notes"]] == ["brian", "brian"]
    harness.started[1][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    runner.resume("t")
    assert _given(harness) == []  # once


def test_a_round_that_starts_by_itself_has_the_notes(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path, auto_continue=True)
    runner.add_note("t", "Mind the gap.")
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    harness.prs[PR1] = "merged"
    runner.check_pr("t", 0)
    assert len(harness.started) == 2 and _given(harness) == ["Mind the gap."]


def test_a_review_and_a_burst_for_a_conflict_alone_leave_the_notes(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path, fix_conflicts=True)
    runner.add_note("t", "Later.")
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    runner.review("t", {})
    assert "review" in harness.argv() and _given(harness) == []
    harness.started[1][1].finish(0, state="reviewed", said={"review": "Fine.", "verdict": "approve"})
    _settled(runner, "t", "pr")
    harness.conflicts[PR1] = True
    runner.check_pr("t", 0), runner.check_pr("t", 0)
    assert "--fix-conflict" in harness.argv() and _given(harness) == [] and _waiting(runner) == ["Later."]


def test_a_burst_that_failed_or_was_stopped_gives_its_notes_back(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path)
    runner.add_note("t", "One.")
    harness.started[0][1].finish(0, state="paused")
    _settled(runner, "t", "paused")
    runner.resume("t")
    runner.add_note("t", "Two.")
    harness.started[1][1].finish(1)
    _settled(runner, "t", "failed")
    assert _waiting(runner) == ["One.", "Two."]
    runner.resume("t")
    assert _given(harness) == ["One.", "Two."]
    # And one an orchestrator's restart cut short.
    again = TaskRunner(runner.base)
    again.recover()
    assert _waiting(again) == ["One.", "Two."]
    again.dispatch()
    assert _given(harness) == ["One.", "Two."]


def test_what_is_not_a_note(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path)
    with pytest.raises(TasksError, match="Say something"):
        runner.add_note("t", " \n")
    with pytest.raises(TasksError, match="at most"):
        runner.add_note("t", "x" * (NOTE_CHARS + 1))
    for _ in range(NOTES):
        runner.add_note("t", "x")
    with pytest.raises(TasksError, match="waiting already"):
        runner.add_note("t", "x")
    runner.create({"prompt": "Why?", "slug": "q"})
    with pytest.raises(TasksError, match="a question"):
        runner.add_note("q", "x")


def test_notes_over_the_api(tmp_path, harness):  # noqa: F811
    runner = _task(tmp_path)
    page = TestClient(create_app(FakeBackend(), tasks=runner), base_url="http://127.0.0.1:8700", headers=CHANGE)
    made = page.post("/api/tasks/t/notes", json={"text": "Blue."})
    assert made.status_code == 201 and page.get("/api/tasks").json()["tasks"][0]["notes"][0]["text"] == "Blue."
    ident = made.json()["notes"][0]["id"]
    assert page.delete(f"/api/tasks/t/notes/{ident}").json()["notes"] == []
    assert page.delete(f"/api/tasks/t/notes/{ident}").status_code == 400
    assert page.post("/api/tasks/none/notes", json={"text": "x"}).status_code == 400


def _token(page, name, **limits):
    made = page.post("/api/tokens", json={"name": name, "limited": True, "repos": ["me/proj"], **limits}).json()
    return TestClient(page.app, base_url="http://10.0.0.5:8700", headers={"Authorization": f"Bearer {made['token']}"})


def test_a_token_with_repo_tasks_steers_the_tasks_others_made_on_its_repos(tmp_path, harness):  # noqa: F811
    runner = _runner(tmp_path, limit=4)
    page = TestClient(create_app(FakeBackend(), tasks=runner, tokens=TokenStore(tmp_path / "tokens.json")),
                      base_url="http://127.0.0.1:8700", headers=CHANGE)
    wide, narrow = _token(page, "wide", repo_tasks=True), _token(page, "narrow")
    for slug, repo in (("t", "Me/Proj"), ("elsewhere", "me/other"), ("q", None)):
        page.post("/api/tasks", json={"prompt": "x", "slug": slug, **({"repo": repo} if repo else {})})
    assert [t["slug"] for t in wide.get("/api/tasks").json()["tasks"]] == ["t"]
    assert narrow.get("/api/tasks").json()["tasks"] == []
    for slug in ("elsewhere", "q"):
        assert wide.post(f"/api/tasks/{slug}/notes", json={"text": "x"}).status_code == 404
    assert narrow.post("/api/tasks/t/notes", json={"text": "x"}).status_code == 404
    assert wide.post("/api/tasks/t/notes", json={"text": "Blue."}).status_code == 201
    stopped = wide.post("/api/tasks/t/cancel", json={})
    assert stopped.status_code == 403 and "stop only its own" in stopped.json()["error"]
    harness.started[0][1].finish(0, state="paused")
    _settled(runner, "t", "paused")
    assert "model" in wide.post("/api/tasks/t/continue", json={"model": "claude-opus-5-5"}).json()["error"]
    assert runner.task("t")["state"] == "paused"
    # What it continues counts for its max_tasks, until someone else continues it.
    assert wide.post("/api/tasks/t/continue", json={}).json()["state"] == "running"
    assert wide.post("/api/tasks", json={"repo": "me/proj", "prompt": "x", "slug": "mine"}).json()["state"] == "queued"
    assert runner.task("mine")["wait"].startswith("its token: wide runs 1 at a time, and t is running")
    harness.started[-1][1].finish(0, state="paused")
    _settled(runner, "mine", "running")
    assert page.post("/api/tasks/t/continue", json={}).json()["state"] == "running"


@pytest.mark.parametrize("raw", [{"repo_tasks": True}, {"limited": True, "repo_tasks": True},
                                 {"limited": True, "repos": ["me/proj"], "repo_tasks": "yes"}])
def test_repo_tasks_is_for_a_limited_token_with_repos(tmp_path, raw):
    page = TestClient(create_app(FakeBackend(), tokens=TokenStore(tmp_path / "tokens.json")),
                      base_url="http://127.0.0.1:8700", headers=CHANGE)
    assert page.post("/api/tokens", json={"name": "a", **raw}).status_code == 400


def test_the_agent_is_given_a_note_beside_its_work(task):  # noqa: F811
    task.burst("run", "t", "--task", "Greet.", "--note=In French.", steps=[shell("echo hi > greet.txt"), PAUSE])
    assert "Greet." in task.prompt() and "- In French." in task.prompt()
    task.burst("run", "t", steps=[PAUSE])
    plain = task.prompt()
    task.burst("run", "t", "--note=Louder.", "--note=  ", "--note=- twice", steps=[PAUSE])
    assert "- Louder.\\n- - twice\\n</notes>" in task.prompt() and "<notes>" not in plain
    # The rest of the prompt is what it would have been: the note doesn't stand in for the next step.
    assert "next step" in plain.lower() and "next step" in task.prompt().split("<notes>")[0].lower()
