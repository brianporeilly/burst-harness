"""Our own llama.cpp servers, one run at a time, only once idle and serving the model asked for
(orchestrator/servers.py), across jobs and tasks. No model is called: a fake /health and /v1/models, and runs
faked as processes."""

import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi")

from harness.config import HarnessConfig
from orchestrator import launch as launch_module
from orchestrator.jobs import JobRunner, ServerBusy
from orchestrator.servers import ModelServers, busy_slots, models_for, served_models, servers_for

from .test_tasks import _runner, _settled, harness  # noqa: F401 -- the fixture

SERVER = "http://127.0.0.1:9"  # nothing listens: no run here reaches a model


def test_a_run_needs_the_llamacpp_servers_of_its_model_and_of_whom_it_may_hand_work_to():
    base = HarnessConfig()
    assert servers_for(replace(base, provider="llamacpp", base_url="http://LLM.lan:8080/v1")) == ["http://llm.lan:8080"]
    assert servers_for(replace(base, provider="anthropic")) == []
    profiles = {"local": {"provider": "llamacpp", "base_url": "http://typhon:8080", "use_for": "x"},
                "claude": {"provider": "anthropic", "use_for": "y"}}
    lead = replace(base, engine="claude-code", provider="llamacpp", base_url="http://unused:1", agents=profiles,
                   delegate_to=("local", "claude"))
    assert servers_for(lead) == ["http://typhon:8080"]  # Claude Code is its own model; its delegate is not
    assert servers_for(replace(lead, engine="strands")) == ["http://unused:1", "http://typhon:8080"]


def test_a_server_is_one_runs_at_a_time_and_only_once_it_is_idle():
    busy = {"http://a:1": 0, "http://b:1": 2}
    servers = ModelServers(wait_for_idle=True, busy=lambda s: busy[s])
    woken = []
    servers.on_release.append(lambda: woken.append(True))
    assert servers.take("job x", ["http://a:1"]) == ""
    assert servers.take("job x", ["http://a:1"]) == ""  # its own again
    assert servers.take("task y", ["http://a:1"]) == "http://a:1 is in use by job x"
    assert servers.take("task y", ["http://b:1"]) == "http://b:1 is busy (2 slots processing)"
    assert servers.status() == {"http://a:1": "job x"}  # nothing taken by a refusal
    servers.give_back("task y")
    assert woken == []  # it had nothing
    servers.give_back("job x")
    assert woken == [True] and servers.status() == {}
    servers.hold("job z", ["http://b:1"])  # followed again after a restart: busy or not, it is ours
    assert servers.take("task y", ["http://b:1"]) == "http://b:1 is in use by job z"
    servers.give_back("job z", wake=False)
    assert woken == [True]
    # Not asked to wait for idle (the default): only our own runs take turns, and /health is not asked.
    assert ModelServers(busy=lambda s: 1 / 0).take("task y", ["http://b:1"]) == ""


def test_busy_is_what_llama_servers_health_says_and_nothing_when_it_says_nothing():
    answers = iter([{"status": "ok", "slots_idle": 1, "slots_processing": 1}, {"status": "ok"}])

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(next(answers)).encode()
            self.send_response(200 if self.path == "/health" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        assert busy_slots(url) == 1
        assert busy_slots(url) == 0  # not llama.cpp, or an older one
    finally:
        server.shutdown()
        server.server_close()
    assert busy_slots(SERVER) == 0  # unreachable: the run finds out for itself


def _local_jobs(tmp_path, trigger="manual"):
    root = tmp_path / "jobs"
    for name in ("brief", "watcher"):
        (root / name).mkdir(parents=True)
        (root / name / "prompt.md").write_text("do it")
        (root / name / "job.toml").write_text(f'provider = "llamacpp"\nbase_url = "{SERVER}"\n'
                                              f'[job]\ntrigger = "{trigger}"\n')
    return root


class Runs:
    """Stands in for `harness job run` processes, each ended by the test."""

    def __init__(self, bursts=None):
        self.started, self.ends, self.bursts = [], [], bursts  # a task's bursts go to the tasks' fake

    def __call__(self, argv, **kwargs):
        if self.bursts is not None and argv[-3:-1] != ["job", "run"]:
            return self.bursts(argv, **kwargs)
        done = threading.Event()
        self.started.append(argv[-1])
        self.ends.append(done)
        runs = self

        class Process:
            pid = 4242

            def wait(self):
                done.wait(10)
                return 0

            def poll(self):
                return 0 if done.is_set() else None

        runs.last = Process()
        return runs.last


def test_a_job_waits_while_another_run_has_its_server_and_a_task_starts_once_it_is_given_back(
        tmp_path, monkeypatch, harness):  # noqa: F811 -- the fixture
    runs = Runs(bursts=harness)  # one subprocess module: both fakes are behind its Popen
    monkeypatch.setattr(launch_module.subprocess, "Popen", runs)
    servers = ModelServers(busy=lambda s: 0)
    jobs = JobRunner([_local_jobs(tmp_path)], servers=servers)
    tasks = _runner(tmp_path, servers=servers)
    tasks.base = replace(tasks.base, provider="llamacpp", base_url=SERVER)
    servers.on_release.append(tasks.dispatch)

    jobs.run("brief")
    with pytest.raises(ServerBusy, match=r"watcher waits for its model server: http://127.0.0.1:9 is in use by job brief"):
        jobs.run("watcher")
    made = tasks.create({"repo": "me/proj", "prompt": "x"})
    assert made["state"] == "queued" and "in use by job brief" in tasks.task(made["slug"])["server_wait"]
    assert tasks.task(made["slug"])["wait"] == "its model server: http://127.0.0.1:9 is in use by job brief"
    assert harness.started == []

    runs.ends[0].set()  # the job's run ends: the server is given back, and the queued task takes it
    _settled(tasks, made["slug"], "running")
    assert len(harness.started) == 1 and servers.status() == {SERVER: f"task {made['slug']}"}
    assert not tasks.task(made["slug"]).get("server_wait")
    with pytest.raises(ServerBusy, match="in use by task"):
        jobs.run("watcher")
    harness.started[0][1].finish(0, state="pr", pr="https://github.com/me/proj/pull/1")
    _settled(tasks, made["slug"], "pr")
    assert servers.status() == {}
    jobs.run("watcher")


def test_a_scheduled_run_whose_server_is_busy_is_tried_again_on_each_tick(tmp_path, monkeypatch):
    runs = Runs()
    monkeypatch.setattr(launch_module.subprocess, "Popen", runs)
    busy = {"slots": 1}
    servers = ModelServers(wait_for_idle=True, busy=lambda s: busy["slots"])
    jobs = JobRunner([_local_jobs(tmp_path, trigger="0 8 * * *")], schedule=True, zone=ZoneInfo("America/Anchorage"),
                     catch_up=timedelta(hours=1), servers=servers)
    at = datetime(2026, 11, 10, 17, 5, tzinfo=UTC)  # 08:05 in Anchorage
    first = jobs.tick(at)
    assert all("waiting" in line and "1 slot processing" in line for line in first) and len(first) == 2
    assert jobs.tick(at + timedelta(seconds=30)) == []  # still waiting, not said again
    assert jobs.job("brief")["waiting"].endswith("busy (1 slot processing).")
    busy["slots"] = 0  # the benchmark is done
    started = jobs.tick(at + timedelta(minutes=1))
    assert [line.split(":")[0] for line in started if "started run" in line] == ["brief"]  # one at a time
    assert any(line.startswith("watcher:") and "in use by job brief" in line for line in started)  # a new reason
    assert "in use by job brief" in jobs.job("watcher")["waiting"] and jobs.job("brief")["waiting"] == ""


def test_a_run_that_names_its_model_waits_while_the_server_serves_another():
    base = replace(HarnessConfig(), provider="llamacpp", base_url="http://typhon:8080")
    assert models_for(base) == {"http://typhon:8080": ""}  # none named: whatever it serves
    assert models_for(replace(base, model_id="Qwen-27B")) == {"http://typhon:8080": "Qwen-27B"}

    serving = {"http://typhon:8080": ["Qwen-9B"]}
    servers = ModelServers(busy=lambda s: 0, served=lambda s: serving[s])
    assert servers.take("job brief", {"http://typhon:8080": "Qwen-27B"}) == \
        "http://typhon:8080 is serving Qwen-9B, not Qwen-27B"
    assert servers.status() == {}
    assert servers.take("job other", {"http://typhon:8080": ""}) == ""  # names none: not asked
    servers.give_back("job other")
    serving["http://typhon:8080"] = ["Qwen-27B"]  # the benchmark is over, and its model back
    assert servers.take("job brief", {"http://typhon:8080": "/models/Qwen-27B.gguf"}) == ""  # as llama.cpp names it
    servers.give_back("job brief")
    assert ModelServers(served=lambda s: None).take("job brief", {"http://typhon:8080": "Qwen-27B"}) == ""  # can't tell


def test_served_models_are_those_the_server_has_loaded():
    answers = iter([
        {"object": "list", "data": [{"id": "/models/Qwen3.5-9B-Q8_0.gguf", "object": "model"}]},
        {"data": [{"id": "big", "status": {"value": "unloaded"}}, {"id": "small", "status": {"value": "loaded"},
                                                                   "aliases": ["s"]}]},
        {"error": "no"},
    ])

    class Models(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(next(answers)).encode()
            self.send_response(200 if self.path == "/v1/models" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Models)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        assert served_models(url) == ["Qwen3.5-9B-Q8_0"]
        assert served_models(url) == ["small", "s"]  # one that loads on demand: only what is loaded
        assert served_models(url) is None
    finally:
        server.shutdown()
        server.server_close()
    assert served_models(SERVER) is None


def test_a_job_started_while_its_model_is_not_served_is_refused_and_a_scheduled_one_waits(tmp_path, monkeypatch):
    runs = Runs()
    monkeypatch.setattr(launch_module.subprocess, "Popen", runs)
    root = _local_jobs(tmp_path, trigger="0 8 * * *")
    toml = root / "brief" / "job.toml"
    toml.write_text(toml.read_text().replace('[job]', 'model_id = "Qwen-27B"\n[job]'))
    serving = {"models": ["Qwen-9B"]}
    servers = ModelServers(busy=lambda s: 0, served=lambda s: serving["models"])
    jobs = JobRunner([root], schedule=True, zone=ZoneInfo("America/Anchorage"), catch_up=timedelta(hours=1),
                     servers=servers)
    with pytest.raises(ServerBusy, match=f"brief waits for its model server: {SERVER} is serving Qwen-9B, not Qwen-27B"):
        jobs.run("brief")
    at = datetime(2026, 11, 10, 17, 5, tzinfo=UTC)  # 08:05 in Anchorage
    first = jobs.tick(at)
    assert [line.split(":")[0] for line in first if "started run" in line] == ["watcher"]  # names no model
    assert any(line.startswith("brief:") and "serving Qwen-9B" in line for line in first)
    runs.ends[0].set()
    serving["models"] = ["Qwen-27B"]
    for _ in range(250):
        if not jobs.running:
            break
        threading.Event().wait(0.02)
    assert any(line.startswith("brief:") and "started run" in line for line in jobs.tick(at + timedelta(minutes=1)))


def test_a_profile_review_takes_turns_only_on_its_profiles_server(tmp_path, harness):  # noqa: F811 -- the fixture
    """A review calls its reviewer alone: two reviews by a remote profile run at once, though the orchestrator's
    own model is on a llama.cpp server; a review by a profile on one takes its turn there."""
    servers = ModelServers(busy=lambda s: 0)
    tasks = _runner(tmp_path, servers=servers, limit=2)
    tasks.base = replace(tasks.base, provider="llamacpp", base_url=SERVER, agents={
        "remote": {"provider": "anthropic", "model_id": "claude-sonnet-5-5"},
        "local": {"provider": "llamacpp", "base_url": "http://127.0.0.1:7"}})
    for n, slug in enumerate(("a", "b")):
        tasks.create({"repo": f"me/{slug}", "prompt": "x", "slug": slug, "engine": "claude-code"})
        harness.started[n][1].finish(0, state="pr", pr=f"https://github.com/me/{slug}/pull/1")
        _settled(tasks, slug, "pr")
    assert servers.status() == {}

    tasks.review("a", {"profile": "remote"})
    tasks.replay("b", {"profile": "remote", "base": "a" * 40, "head": "b" * 40})
    _settled(tasks, "a", "running"), _settled(tasks, "b", "running")
    assert servers.status() == {}  # not the orchestrator's own model
    harness.started[2][1].finish(0, state="reviewed", said={"review": "NO FINDINGS", "by": "remote"})
    harness.started[3][1].finish(0, state="reviewed", said={"review": "NO FINDINGS", "by": "remote"})
    _settled(tasks, "a", "pr"), _settled(tasks, "b", "pr")

    tasks.review("a", {"profile": "local"})
    _settled(tasks, "a", "running")
    assert servers.status() == {"http://127.0.0.1:7": "task a"}
    tasks.review("b", {"profile": "local"})
    assert "http://127.0.0.1:7 is in use by task a" in tasks.task("b")["server_wait"]
