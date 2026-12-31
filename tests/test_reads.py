"""Output on storage that stops answering: the page and the API say so, and go on."""

import threading
import time

import pytest

pytest.importorskip("fastapi")

from orchestrator import reads
from orchestrator import tasks as tasks_module

from .test_tasks import _runner, _settled, harness  # noqa: F401


@pytest.fixture
def storage(monkeypatch):
    """Reads of a file's end hang until `storage.set()`, which the test's end does too."""
    answers, tail = threading.Event(), tasks_module._tail
    calls = []

    def hang(path, start=0):
        calls.append(path)
        answers.wait(30)
        return tail(path, start)

    monkeypatch.setattr(reads, "WAIT", 0.2)
    monkeypatch.setattr(tasks_module, "_tail", hang)
    answers.calls = calls
    yield answers
    answers.set()


def _readers():
    return [t for t in threading.enumerate() if t.name == "output-read"]


def test_a_read_gives_its_value_or_its_error():
    found = reads.Reads()
    assert found.read("a", lambda: "text") == "text"
    with pytest.raises(FileNotFoundError):
        found.read("a", lambda: open("/nowhere/at/all"))
    assert found._under_way == {}


def test_a_task_is_shown_while_its_output_cannot_be_read_and_asking_again_takes_no_more_threads(
        tmp_path, harness, storage):  # noqa: F811
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "Add a flag", "slug": "t"})
    before = len(_readers())
    for _ in range(5):
        task = runner.task("t")
        assert task["state"] == "running" and task["output"] is None
        assert "isn't answering" in task["output_error"]
    assert len(storage.calls) == 1 and len(_readers()) == before + 1
    started = time.monotonic()
    runner.task("t")  # the read has had its time: no wait of its own
    assert time.monotonic() - started < 0.15

    storage.set()
    for _ in range(100):
        if runner.task("t")["output_error"] is None:
            break
        time.sleep(0.02)
    assert "burst 1" in runner.task("t")["output"]


def test_what_the_gateway_refused_says_why_it_is_not_known(tmp_path, harness, monkeypatch):  # noqa: F811
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "Add a flag", "slug": "t"})
    answers = threading.Event()
    monkeypatch.setattr(reads, "WAIT", 0.1)
    monkeypatch.setattr(tasks_module, "_sandbox_line", lambda output, burst: answers.wait(30) and None)
    try:
        found = runner.refusals("t")
        assert found["running"] and found["refusals"] == [] and "isn't answering" in found["error"]
    finally:
        answers.set()


def test_a_burst_whose_output_hangs_as_it_ends_holds_up_no_other_task(tmp_path, harness, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ORCHESTRATOR_TASK_LIMIT", "2")
    runner = _runner(tmp_path)
    runner.create({"repo": "me/one", "prompt": "Add a flag", "slug": "one"})
    answers, asked = threading.Event(), threading.Event()
    monkeypatch.setattr(tasks_module, "_sandbox_line", lambda output, burst: asked.set() or answers.wait(30) and None)
    try:
        harness.started[0][1].finish(state="paused")
        assert asked.wait(5)
        assert runner.lock.acquire(timeout=1)  # what every other task's start and end needs
        runner.lock.release()
    finally:
        answers.set()
    _settled(runner, "one", "paused")
