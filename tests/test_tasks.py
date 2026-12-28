"""The orchestrator's tasks: a repo and a prompt, run as bursts of `harness run`, queued, continued, cancelled."""

import json
import signal
import threading
from dataclasses import replace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from harness import git
from harness.config import HarnessConfig
from orchestrator import launch as launch_module
from orchestrator import tasks as tasks_module
from orchestrator.app import create_app
from orchestrator.tasks import TaskRunner, TasksError, repo_url

from .test_orchestrator import CHANGE, FakeBackend


class Harness:
    """Stands in for `harness run` subprocesses: each waits until the test ends it, with a result or none."""

    def __init__(self):
        self.started = []  # (argv, process)

    def __call__(self, argv, **kwargs):
        # Through the burst wrapper, which writes the output: the harness's argv is what follows "--".
        assert argv[1:3] == ["-m", "orchestrator.burst"] and argv[4] == "--", argv
        output, argv = argv[3], argv[5:]
        process = FakeProcess(argv, output)
        process.env = kwargs["env"]
        self.started.append((argv, process))
        return process

    def argv(self, index=-1):
        return self.started[index][0]


class FakeProcess:
    count = 1000

    def __init__(self, argv, output):
        FakeProcess.count += 1
        self.pid, self.argv, self.output = FakeProcess.count, argv, output
        self.done, self.code = threading.Event(), None

    def finish(self, code=0, **result):
        with open(self.output, "a") as handle:
            handle.write("working...\n")
            if result:
                handle.write("HARNESS_RESULT " + json.dumps(result) + "\n")
        self.code = code
        self.done.set()

    def wait(self):
        # For good, if the test never ends it (the thread is a daemon): one that gave up would start the next queued
        # task, in whichever test was running by then.
        self.done.wait()
        return self.code

    def poll(self):
        return self.code


@pytest.fixture
def harness(monkeypatch):
    fake = Harness()
    monkeypatch.setattr(tasks_module.subprocess, "Popen", fake)
    monkeypatch.setattr(tasks_module.git, "default_branch", lambda url, cfg=None: "trunk")
    fake.prs = {}  # PR URL -> what GitHub says of it; "open" if not given
    fake.asked = []
    monkeypatch.setattr(tasks_module.git, "pr_state", lambda url, cfg=None: fake.asked.append(url) or fake.prs.get(url, "open"))
    fake.conflicts = {}  # PR URL -> whether it conflicts with its base; False if not given
    monkeypatch.setattr(tasks_module.git, "pr_conflicts", lambda url, cfg=None: fake.conflicts.get(url, False))
    return fake


def _runner(tmp_path, target="local", **options):
    base = replace(HarnessConfig.load(None, {}), state_dir=str(tmp_path / "state"), target=target, egress="open",
                   engine="strands", branch_prefix="harness/")
    return TaskRunner(base, **options)


def _settled(runner, slug, state):
    """Wait for a task to be in that state, with no burst of it running unless that is the state."""
    for _ in range(200):
        if runner.task(slug)["state"] == state and (state == "running") == (slug in runner.running):
            return runner.task(slug)
        threading.Event().wait(0.02)
    raise AssertionError(f"{slug} is {runner.task(slug)['state']}, not {state}")


def test_repos_are_owner_slash_name_or_an_https_url():
    assert repo_url("me/proj") == "https://github.com/me/proj.git"
    assert repo_url(" https://git.lan/me/proj.git/ ") == "https://git.lan/me/proj.git"
    for bad in ("", "proj", "git@github.com:me/proj.git", "http://x/y", "https://x/../y", "me/proj --upload-pack=x"):
        with pytest.raises(TasksError):
            repo_url(bad)


def test_a_task_runs_on_docker_when_that_is_the_target(tmp_path, harness):
    _runner(tmp_path, target="docker").create({"repo": "me/proj", "prompt": "x"})
    argv = harness.argv()
    assert ["--target", "docker", "--egress", "allowlist"] == argv[argv.index("--target"):argv.index("--target") + 4]


def test_a_task_is_checked_then_run_as_harness_run_in_a_container(tmp_path, harness):
    runner = _runner(tmp_path)
    with pytest.raises(TasksError, match="prompt"):
        runner.create({"repo": "me/proj"})
    with pytest.raises(TasksError, match="slug"):
        runner.create({"repo": "me/proj", "prompt": "x", "slug": "Bad Slug"})
    with pytest.raises(TasksError, match="engine"):
        runner.create({"repo": "me/proj", "prompt": "x", "engine": "vim"})
    made = runner.create({"repo": "me/proj", "prompt": "Fix the flaky test, please!", "base_branch": "dev",
                          "draft": True, "model": "claude-opus-5-5"}, user="brian")
    assert made["slug"].startswith("fix-the-flaky-test-please-") and made["state"] == "running"
    assert made["branch"] == "harness/" + made["slug"] and made["created_by"] == "brian"
    argv = harness.argv()
    assert argv[argv.index("--repo-url") + 1] == "https://github.com/me/proj.git"
    assert ["--target", "podman", "--egress", "allowlist"] == argv[argv.index("--target"):argv.index("--target") + 4]
    assert "--draft-pr" in argv and argv[argv.index("--base-branch") + 1] == "dev"
    assert harness.started[0][1].env["HARNESS_MODEL_ID"] == "claude-opus-5-5"
    assert argv[-4:] == ["run", made["slug"], "--task", "Fix the flaky test, please!"]
    with pytest.raises(TasksError, match="already"):
        runner.create({"repo": "me/proj", "prompt": "again", "slug": made["slug"]})
    harness.started[0][1].finish(0, state="pr", pr="https://github.com/me/proj/pull/7")
    done = _settled(runner, made["slug"], "pr")
    assert done["pr"] == "https://github.com/me/proj/pull/7" and done["bursts"][0]["exit"] == 0
    assert "working..." in done["output"] and "=== burst 1" in done["output"]


def test_without_a_base_branch_a_task_is_based_on_the_repos_default(tmp_path, harness, monkeypatch):
    runner = _runner(tmp_path)
    made = runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    assert made["base_branch"] == "trunk" and harness.argv()[harness.argv().index("--base-branch") + 1] == "trunk"

    def unreadable(url, cfg=None):
        raise git.GitError(f"cannot read {url}: fatal: could not read Username")

    monkeypatch.setattr(tasks_module.git, "default_branch", unreadable)
    with pytest.raises(TasksError, match="cannot read https://github.com/me/secret.git"):
        runner.create({"repo": "me/secret", "prompt": "x", "slug": "u"})
    assert len(harness.started) == 1


def test_a_task_on_a_forge_is_read_and_followed_with_its_forge(tmp_path, harness, monkeypatch):
    runner = _runner(tmp_path)
    runner.base = replace(runner.base, forges=("forgejo=https://forgejo.example.com",))
    asked = []
    monkeypatch.setattr(tasks_module.git, "default_branch", lambda url, cfg=None: asked.append((url, cfg)) or "main")
    seen = []
    monkeypatch.setattr(tasks_module.git, "pr_state", lambda url, cfg=None: seen.append(cfg) or "merged")
    made = runner.create({"repo": "https://forgejo.example.com/me/proj.git", "prompt": "x", "slug": "t"})
    assert made["repo"] == "https://forgejo.example.com/me/proj.git"
    assert asked[0][0] == made["repo"] and asked[0][1].forges == ("forgejo=https://forgejo.example.com",)
    assert "--repo-url" in harness.argv() and made["repo"] in harness.argv()
    harness.started[0][1].finish(0, state="pr", pr="https://forgejo.example.com/me/proj/pulls/3")
    _settled(runner, "t", "pr")
    runner.check_pr("t", 0)
    assert seen and seen[-1].forges == runner.base.forges and runner.task("t")["state"] == "merged"


def test_a_repos_default_branch_is_asked_of_the_remote(monkeypatch):
    calls = []

    class Done:
        returncode, stderr = 0, ""
        stdout = "ref: refs/heads/master\tHEAD\n7fd1a60b01f91b314f59955a4e4d4e80d8edf11d\tHEAD\n"

    def run(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        return Done()

    monkeypatch.setattr(git.subprocess, "run", run)
    monkeypatch.setenv("GH_TOKEN", "tok")
    assert git.default_branch("https://github.com/octocat/Hello-World.git") == "master"
    (argv, env), = calls
    assert argv[:3] == ["git", "-c", "credential.helper="] and argv[-3:] == ["--symref", "https://github.com/octocat/Hello-World.git", "HEAD"]
    assert any(a.startswith("http.extraHeader=Authorization: Basic ") for a in argv) and env["GIT_TERMINAL_PROMPT"] == "0"
    Done.returncode, Done.stderr = 128, "fatal: could not read Username for 'https://github.com'"
    with pytest.raises(git.GitError, match="cannot read"):
        git.default_branch("https://github.com/me/secret.git")


def test_a_burst_gets_the_git_token_and_model_key_not_every_credential(tmp_path, harness, monkeypatch):
    for name in ("GH_TOKEN", "ANTHROPIC_API_KEY", "KUBE_TOKEN", "SLACK_BOT_TOKEN"):
        monkeypatch.setenv(name, name.lower())
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    env = harness.started[0][1].env
    assert env["GH_TOKEN"] == "gh_token" and env["ANTHROPIC_API_KEY"] == "anthropic_api_key"
    assert "KUBE_TOKEN" not in env and "SLACK_BOT_TOKEN" not in env and env["PYTHONUNBUFFERED"] == "1"


def test_a_task_on_a_plugin_provider_is_granted_its_credentials(tmp_path, harness, monkeypatch):
    from .fake_provider import PROVIDER

    monkeypatch.setenv("EXAMPLE_CLIENT_SECRET", "s3cret")
    monkeypatch.setattr(tasks_module, "check_model", lambda *args: None)
    runner = _runner(tmp_path, limit=2)  # Anthropic by default
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "plain"})
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "plugin", "provider": PROVIDER})
    assert "EXAMPLE_CLIENT_SECRET" not in harness.started[0][1].env
    assert harness.started[1][1].env["EXAMPLE_CLIENT_SECRET"] == "s3cret"


def test_a_task_can_use_an_installed_provider_plugin_but_a_session_cannot(tmp_path, harness, monkeypatch):
    from types import SimpleNamespace

    from harness import models
    from orchestrator.backend import PodmanBackend, SessionSpec, SpecError

    from . import fake_provider

    installed = [SimpleNamespace(name="example-gateway", load=lambda: fake_provider.plain)]
    monkeypatch.setattr(models, "entry_points", lambda group, name=None: [
        ep for ep in installed if name in (None, ep.name)])
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t", "provider": "example-gateway", "model": "big"})
    env = harness.started[0][1].env
    assert (env["HARNESS_PROVIDER"], env["HARNESS_MODEL_ID"], env["HARNESS_BASE_URL"]) == ("example-gateway", "big", "")
    info = PodmanBackend(replace(runner.base)).info()
    assert "example-gateway" in info["task_providers"] and "anthropic" in info["task_providers"]
    assert "example-gateway" not in info["providers"]  # a session's opencode knows only its own
    with pytest.raises(SpecError, match="provider is one of"):
        SessionSpec.parse({"name": "box", "provider": "example-gateway"})


def test_claude_code_keeps_a_default_provider_that_gives_it_an_endpoint(tmp_path, harness):
    from orchestrator.backend import PodmanBackend

    runner = _runner(tmp_path, limit=2)
    runner.base = replace(runner.base, provider="llamacpp", base_url="http://typhon:8080")
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "plain", "engine": "claude-code"})
    assert harness.started[0][1].env["HARNESS_PROVIDER"] == "anthropic"  # not the default's llama.cpp
    runner.base = replace(runner.base, provider="tests.fake_provider:gateway")
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "gateway", "engine": "claude-code"})
    assert "HARNESS_PROVIDER" not in harness.started[1][1].env  # the orchestrator's own: the plugin
    assert PodmanBackend(runner.base).info()["defaults"]["claude_endpoint"] is True


def test_a_task_on_a_llamacpp_server_with_no_model_chosen_shows_the_served_one(tmp_path, harness):
    from .test_models import _models_server

    url, _, stop = _models_server("/models/Qwen3-Coder-30B.gguf")
    try:
        runner = _runner(tmp_path, limit=10)
        runner.base = replace(runner.base, provider="llamacpp", base_url=url)
        made = runner.create({"repo": "me/proj", "prompt": "x", "slug": "served"})
    finally:
        stop()
    assert made["uses"]["model"] == "Qwen3-Coder-30B"  # not the harness's default, a Claude model
    assert "HARNESS_MODEL_ID" not in harness.started[-1][1].env  # the burst asks the server itself


def test_a_task_can_choose_its_provider_and_model(tmp_path, harness, monkeypatch):
    runner = _runner(tmp_path, limit=10)
    runner.base = replace(runner.base, provider="llamacpp", base_url="http://typhon:8080", model_id="raon",
                          context_window_limit=65536)
    monkeypatch.setenv("HARNESS_BASE_URL", "http://typhon:8080")  # as a deployment sets it
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "same"})
    env = harness.started[-1][1].env  # nothing chosen: the orchestrator's own settings
    assert env["HARNESS_BASE_URL"] == "http://typhon:8080"
    assert not {"HARNESS_PROVIDER", "HARNESS_MODEL_ID", "HARNESS_CONTEXT_WINDOW_LIMIT", "HARNESS_ROUTER"} & set(env)
    # The burst was routed to a profile (harness/agents.py): the task shows what worked on it.
    harness.started[-1][1].finish(0, state="paused", model="anthropic claude-haiku-5-5", base_url="", agent="quick",
                                  delegated={"coder": {"calls": 2, "input": 10, "output": 5}},
                                  metrics={"schema": 1, "seconds": 61.5, "model_calls": 7, "cost_usd": 0.03},
                                  config={"layers": ["strict"], "hash": "0123456789abcdef"})
    routed = _settled(runner, "same", "paused")
    assert routed["uses"] == {"provider": "anthropic", "model": "claude-haiku-5-5", "base_url": "", "agent": "quick"}
    assert routed["bursts"][-1]["delegated"]["coder"]["calls"] == 2
    # Its numbers and the variant it ran as, kept with the burst for the page (and whatever compares runs).
    assert routed["bursts"][-1]["metrics"]["model_calls"] == 7 and routed["bursts"][-1]["config"]["layers"] == ["strict"]
    # Anthropic: none of llama.cpp's URL, label or window goes with it.
    made = runner.create({"repo": "me/proj", "prompt": "x", "slug": "claude", "provider": "anthropic"})
    env = harness.started[-1][1].env
    assert (env["HARNESS_PROVIDER"], env["HARNESS_BASE_URL"], env["HARNESS_MODEL_ID"]) == ("anthropic", "", "claude-opus-5-6")
    assert env["HARNESS_CONTEXT_WINDOW_LIMIT"] == "1000000" and made["provider"] == "anthropic"
    assert env["HARNESS_ROUTER"] == ""  # given its model: not routed
    assert made["uses"] == {"provider": "anthropic", "model": "claude-opus-5-6", "base_url": ""}
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "other", "provider": "openai",
                   "base_url": "http://other:8000/v1", "model": "qwen3", "context_window": 32768})
    env = harness.started[-1][1].env
    assert (env["HARNESS_BASE_URL"], env["HARNESS_MODEL_ID"], env["HARNESS_CONTEXT_WINDOW_LIMIT"]) == (
        "http://other:8000/v1", "qwen3", "32768")
    # Claude Code is Anthropic's, whatever the orchestrator's provider.
    made = runner.create({"repo": "me/proj", "prompt": "x", "slug": "cc", "engine": "claude-code"})
    assert made["provider"] == "anthropic" and harness.started[-1][1].env["HARNESS_BASE_URL"] == ""
    for raw, message in [({"provider": "openai"}, "OpenAI's own API needs a model id"), ({"provider": "vertex"}, "provider is one of"),
                         ({"base_url": "file:///etc"}, "not a base URL"), ({"model": "a b"}, "not a model id"),
                         ({"context_window": "lots"}, "number of tokens"),
                         ({"engine": "claude-code", "provider": "llamacpp"}, "always uses Anthropic")]:
        with pytest.raises(TasksError, match=message):
            runner.create({"repo": "me/proj", "prompt": "x", "slug": "bad", **raw})


def test_a_task_keeps_its_model_settings_for_every_burst(tmp_path, harness, monkeypatch):
    runner = _runner(tmp_path, limit=10)
    runner.base = replace(runner.base, provider="llamacpp", base_url="http://typhon:8080", model_id="raon",
                          model_params='{"temperature": 0.7}')
    made = runner.create({"repo": "me/proj", "prompt": "x", "slug": "tuned", "provider": "anthropic", "effort": "low",
                          "thinking": "off", "max_tokens": "8000", "model_params": '{"top_k": 5}'})
    assert made["settings"] == {"effort": "low", "thinking": False, "max_tokens": 8000, "model_params": {"top_k": 5}}
    env = harness.started[-1][1].env
    assert (env["HARNESS_EFFORT"], env["HARNESS_THINKING"], env["HARNESS_MAX_TOKENS"]) == ("low", "false", "8000")
    assert json.loads(env["HARNESS_MODEL_PARAMS"]) == {"top_k": 5}  # the orchestrator's llama.cpp ones are not sent
    # What the burst's harness reads from that environment.
    with monkeypatch.context() as patch:
        patch.setattr("os.environ", {**env})
        cfg = HarnessConfig.load(None, {})
    assert (cfg.effort, cfg.thinking, cfg.max_tokens, cfg.model_params) == ("low", False, 8000, '{"top_k": 5}')
    harness.started[-1][1].finish(0, state="paused")
    _settled(runner, "tuned", "paused")
    runner.resume("tuned", "go on")
    assert harness.started[-1][1].env["HARNESS_THINKING"] == "false"  # every burst, not only the first

    # Settings alone, on the orchestrator's own model: that model with them, and not routed.
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "warm", "model_params": {"chat_template_kwargs": {
        "enable_thinking": False}}})
    env = harness.started[-1][1].env
    assert "HARNESS_PROVIDER" not in env and env["HARNESS_ROUTER"] == ""
    assert json.loads(env["HARNESS_MODEL_PARAMS"]) == {"chat_template_kwargs": {"enable_thinking": False}}
    harness.started[-1][1].finish(0, state="paused")  # it has typhon, which the next one needs (servers.py)
    _settled(runner, "warm", "paused")
    # None given: nothing set, as before.
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "plain", "effort": "", "thinking": "", "model_params": ""})
    env = harness.started[-1][1].env
    assert not {"HARNESS_EFFORT", "HARNESS_THINKING", "HARNESS_MODEL_PARAMS", "HARNESS_ROUTER"} & set(env)
    assert runner.task("plain")["settings"] == {}
    for raw, message in [({"effort": "huge"}, "effort is one of"), ({"thinking": "maybe"}, "thinking is on or off"),
                         ({"max_tokens": "-1"}, "number of tokens"), ({"max_tokens": "many"}, "number of tokens"),
                         ({"model_params": "{nope"}, "not JSON"), ({"model_params": "[1]"}, "a JSON object"),
                         ({"model_params": "{" + " " * 9000 + "}"}, "at most")]:
        with pytest.raises(TasksError, match=message):
            runner.create({"repo": "me/proj", "prompt": "x", "slug": "bad", **raw})


def test_a_claude_code_task_takes_an_effort_for_claude_and_no_other_model_setting(tmp_path, harness, monkeypatch):
    runner = _runner(tmp_path, limit=10)
    made = runner.create({"repo": "me/proj", "prompt": "x", "slug": "cc", "engine": "claude-code",
                          "model": "claude-opus-5-5", "effort": "high"})
    assert made["settings"] == {"effort": "high"}
    env = harness.started[-1][1].env
    assert env["HARNESS_CLAUDE_EFFORT"] == "high" and "HARNESS_EFFORT" not in env
    with monkeypatch.context() as patch:
        patch.setattr("os.environ", {**env})
        assert HarnessConfig.load(None, {}).claude_effort == "high"
    harness.started[-1][1].finish(0, state="paused")
    _settled(runner, "cc", "paused")
    runner.resume("cc", "go on")
    assert harness.started[-1][1].env["HARNESS_CLAUDE_EFFORT"] == "high"  # every burst
    for raw in ({"thinking": "off"}, {"max_tokens": "8000"}, {"model_params": {"top_k": 5}}):
        with pytest.raises(TasksError, match="Claude Code takes effort alone"):
            runner.create({"repo": "me/proj", "prompt": "x", "slug": "bad", "engine": "claude-code", **raw})


def test_a_llama_server_is_read_for_the_form(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from orchestrator.backend import SpecError, probe

    seen = []

    class Props(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = json.dumps({"default_generation_settings": {"n_ctx": 65536}, "total_slots": 2,
                               "model_path": "/models/qwen3.8-27b-q4_0.gguf",
                               "chat_template": "{% if enable_thinking is defined and not enable_thinking %}"}).encode()
            self.send_response(200 if self.path == "/props" else 404)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Props)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        assert probe(url) == {"found": True, "model": "qwen3.8-27b-q4_0.gguf", "context_window": 65536, "slots": 2,
                              "thinking": True}
        assert probe(url + "/v1")["found"] and seen == ["/props", "/props"]  # an OpenAI-style URL: its server's root
        client = TestClient(create_app(FakeBackend()), base_url="http://127.0.0.1:8700")
        assert client.post("/api/probe", json={"base_url": url}, headers=CHANGE).json()["context_window"] == 65536
        # Never fetched for a request without the change header, or for a GET (a link, an image, a form elsewhere).
        assert client.post("/api/probe", json={"base_url": url}).status_code == 403
        assert client.get("/api/probe", params={"base_url": url}).status_code == 405
        assert seen == ["/props", "/props", "/props"]
    finally:
        server.shutdown()
    gone = probe("http://127.0.0.1:9")
    assert gone["found"] is False and "no llama-server description at http://127.0.0.1:9/props" in gone["why"]
    with pytest.raises(SpecError, match="not a base URL"):
        probe("file:///etc/passwd")


def test_on_a_cluster_the_target_is_the_orchestrators_own(tmp_path, harness):
    runner = _runner(tmp_path, claim_ttl=7200)
    runner.base = replace(runner.base, target="agent-sandbox")
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "one"})
    argv = harness.argv()
    assert "--target" not in argv and argv[argv.index("--claim-ttl") + 1] == "7200"


def test_tasks_queue_beyond_the_limit_and_start_in_order(tmp_path, harness):
    runner = _runner(tmp_path, limit=1)
    runner.create({"repo": "me/proj", "prompt": "first", "slug": "a"})
    second = runner.create({"repo": "me/proj", "prompt": "second", "slug": "b"})
    runner.create({"repo": "me/proj", "prompt": "third", "slug": "c"})
    assert second["state"] == "queued" and len(harness.started) == 1
    # Said, so a queued task is not taken for one waiting on a model server.
    slot = "a task slot: 1 at a time (ORCHESTRATOR_TASK_LIMIT), and a is running"
    assert runner.task("b")["wait"] == slot
    assert {t["slug"]: t["wait"] for t in runner.tasks()} == {"a": "", "b": slot, "c": slot}
    harness.started[0][1].finish(1)  # no result line: no terminal state
    assert _settled(runner, "a", "failed")["bursts"][0]["state"] == "failed"
    assert _settled(runner, "b", "running") and runner.task("c")["state"] == "queued"
    assert runner.task("c")["wait"] == "a task slot: 1 at a time (ORCHESTRATOR_TASK_LIMIT), and b is running"
    assert runner.task("b")["wait"] == "" and harness.argv()[-1] == "second"


def test_continuing_a_paused_task_is_another_burst_with_the_reply(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "do it", "slug": "t"})
    with pytest.raises(TasksError, match="wait"):
        runner.resume("t", "now")
    harness.started[0][1].finish(0, state="paused")
    _settled(runner, "t", "paused")
    assert runner.resume("t", "  Use the v2 API.  ")["state"] == "running"
    assert harness.argv()[-2:] == ["--message", "Use the v2 API."]
    harness.started[1][1].finish(0, state="pr", pr="https://github.com/me/proj/pull/8")
    done = _settled(runner, "t", "pr")
    assert [b["message"] for b in done["bursts"]] == [None, "Use the v2 API."] and done["message"] is None
    runner.resume("t")  # carry on, with no reply: no --message
    assert "--message" not in harness.argv()


def _answer(runner, process, answer, **outcome):
    """End a question's burst as `harness ask` would: its answer kept with its run, and HARNESS_JOB said."""
    run = process.env["HARNESS_JOB_RUN_ID"]
    slug = process.argv[process.argv.index("ask") + 1]
    if answer is not None:
        directory = runner.base.resolve_state_dir(f"asks/{slug}/runs/{run}")
        directory.mkdir(parents=True)
        (directory / "report.md").write_text(answer)
    with open(process.output, "a") as handle:
        handle.write("HARNESS_JOB " + json.dumps({"state": "reported" if answer is not None else "failed",
                                                  "run": run, **outcome}) + "\n")
    process.code = 0 if answer is not None else 1
    process.done.set()


def test_a_task_with_no_repo_is_a_question_answered_then_followed_up(tmp_path, harness):
    runner = _runner(tmp_path)
    made = runner.create({"prompt": "Ten uses for a brick?", "slug": "bricks", "base_branch": "x", "draft": True})
    assert (made["repo"], made["branch"], made["base_branch"], made["draft"]) == (None, None, "", False)
    argv, process = harness.started[0]
    assert argv[-4:] == ["ask", "bricks", "--task", "Ten uses for a brick?"] and "--repo-url" not in argv
    assert ["--target", "podman", "--egress", "allowlist"] == argv[argv.index("--target"):argv.index("--target") + 4]
    _answer(runner, process, "1. A doorstop.", agent="local-quick", model="llamacpp lfm3", reason=None)
    done = _settled(runner, "bricks", "answered")
    assert done["bursts"][0]["answer"] == "1. A doorstop." and done["uses"]["agent"] == "local-quick"

    with pytest.raises(TasksError, match="say what to ask next"):
        runner.resume("bricks", " ")
    runner.resume("bricks", "Which is safest?")
    argv, process = harness.started[1]
    assert argv[-2:] == ["--message", "Which is safest?"]
    assert process.env["HARNESS_AGENT"] == "local-quick" and process.env["HARNESS_ROUTER"] == ""  # the same profile
    _answer(runner, process, None, reason="the model ended without calling finish_report")
    failed = _settled(runner, "bricks", "failed")
    assert failed["bursts"][1]["reason"] == "the model ended without calling finish_report"
    runner.resume("bricks")  # asked again: `harness ask` knows the last one gave no answer
    assert "--message" not in harness.argv()
    _answer(runner, harness.started[2][1], "The doorstop.")
    _settled(runner, "bricks", "answered")

    asked = runner.base.resolve_state_dir("asks/bricks")
    assert asked.is_dir()
    runner.remove("bricks")
    assert not asked.exists()  # a new question of that name starts afresh
    asked.mkdir(parents=True)
    with pytest.raises(TasksError, match="asked before"):
        runner.create({"prompt": "again", "slug": "bricks"})


def test_the_records_can_be_kept_apart_from_the_output_bursts_write(tmp_path, harness, monkeypatch):
    from orchestrator.settings import orchestrator_dir

    base = replace(HarnessConfig.load(None, {}), state_dir=str(tmp_path / "state"))
    assert orchestrator_dir(base) == tmp_path / "state"  # by default, the harness's
    monkeypatch.setenv("ORCHESTRATOR_STATE_DIR", str(tmp_path / "own"))
    assert orchestrator_dir(base) == tmp_path / "own"

    runner = _runner(tmp_path, records=tmp_path / "own" / "tasks")
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "a"})
    process = harness.started[0][1]
    assert (tmp_path / "own" / "tasks" / "a" / "task.json").is_file()
    assert not (tmp_path / "state" / "tasks" / "a" / "task.json").exists()
    assert process.output == str(tmp_path / "state" / "tasks" / "a" / "output.log")  # where a Job's pod writes
    process.finish(0, state="paused")
    assert "working..." in _settled(runner, "a", "paused")["output"]
    assert [r["slug"] for r in runner.tasks()] == ["a"]
    runner.remove("a")
    assert not (tmp_path / "own" / "tasks" / "a").exists() and not (tmp_path / "state" / "tasks" / "a").exists()


def test_cancelling_a_queued_task_or_stopping_a_running_one(tmp_path, harness, monkeypatch):
    signals = []
    monkeypatch.setattr(launch_module.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(launch_module, "CANCEL_GRACE", 0.01)
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "a"})
    runner.create({"repo": "me/proj", "prompt": "y", "slug": "b"})
    assert runner.cancel("b")["state"] == "cancelled"
    with pytest.raises(TasksError, match="cancel it first"):
        runner.remove("a")
    process = harness.started[0][1]
    runner.cancel("a")
    assert signals[0] == (process.pid, signal.SIGINT)
    threading.Event().wait(0.1)
    assert (process.pid, signal.SIGKILL) in signals  # it had not ended within the grace
    process.finish(130)
    _settled(runner, "a", "cancelled")
    with pytest.raises(TasksError, match="not running"):
        runner.cancel("a")
    runner.remove("a")
    with pytest.raises(TasksError):
        runner.task("a")
    assert len(harness.started) == 1  # b was never started


def test_a_kept_sandbox_is_where_the_next_burst_carries_on_until_the_work_is_pushed(tmp_path, harness, monkeypatch):
    released = []
    monkeypatch.setattr(tasks_module.subprocess, "run", lambda argv, **kwargs: released.append(argv))
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    kept = "--target podman --docker-container burst-t-1a2b3c"
    harness.started[0][1].finish(1, state="error", kept=True, target=kept)
    assert _settled(runner, "t", "failed")["sandbox"] == kept
    runner.resume("t")
    argv = harness.argv()
    assert argv[argv.index("--docker-container") + 1] == "burst-t-1a2b3c" and argv.index("--docker-container") < argv.index("run")
    assert argv[::-1].index("--target") < argv[::-1].index("--egress")  # the kept target's --target comes last
    harness.started[1][1].finish(1, state="error", kept=False, target=kept)  # attached: the harness keeps nothing itself
    assert _settled(runner, "t", "failed")["sandbox"] == kept and not released
    runner.resume("t")
    harness.started[2][1].finish(0, state="paused", kept=False, target=kept)
    assert _settled(runner, "t", "paused")["sandbox"] is None
    for _ in range(200):  # the release comes just after the state is written, outside the lock
        if released:
            break
        threading.Event().wait(0.02)
    assert released == [[*released[0][:3], "--target", "podman", "--docker-container", "burst-t-1a2b3c", "release"]]
    assert "releasing the kept sandbox" in runner.task("t")["output"]


def test_a_burst_stopped_by_the_output_limit_keeps_its_sandbox_for_the_next(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    hint = "--target podman --docker-container burst-t-abc123"
    harness.started[0][1].finish(1, state="max_tokens", target=hint, kept=True)
    done = _settled(runner, "t", "max_tokens")
    assert done["sandbox"] == hint
    runner.resume("t")
    assert hint in " ".join(harness.argv())


def test_only_the_harness_shapes_of_a_kept_sandbox_are_taken(tmp_path, harness, monkeypatch):
    released = []
    monkeypatch.setattr(tasks_module.subprocess, "run", lambda argv, **kwargs: released.append(argv))
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    harness.started[0][1].finish(1, state="error", kept=True, target="--target local --repo /home")
    assert _settled(runner, "t", "failed")["sandbox"] is None
    runner.resume("t")
    claim = "--target agent-sandbox --claim harness-t-x9"
    harness.started[1][1].finish(1, state="error", kept=True, target=claim)
    assert _settled(runner, "t", "failed")["sandbox"] == claim
    runner.remove("t")  # removing the task releases what it kept
    assert released[0][-5:] == ["--target", "agent-sandbox", "--claim", "harness-t-x9", "release"]


def test_a_burst_cut_short_by_a_restart_is_queued_again_a_few_times(tmp_path, harness):
    first = _runner(tmp_path)
    first.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    first.create({"repo": "me/proj", "prompt": "y", "slug": "u"})
    first.cancel("u")
    for restart in range(1, tasks_module.RESTARTS + 2):
        later = _runner(tmp_path)  # another orchestrator, after this one stopped
        lines = later.recover()
        record = later.task("t")
        if restart <= tasks_module.RESTARTS:
            assert record["state"] == "queued" and record["restarts"] == restart and "queued again" in lines[0]
            later.dispatch()
            assert later.task("t")["state"] == "running"
        else:
            assert record["state"] == "interrupted" and "left interrupted" in lines[0]
    assert [b["state"] for b in record["bursts"]] == ["interrupted"] * (tasks_module.RESTARTS + 1)
    assert later.task("u")["state"] == "cancelled"


def test_the_tasks_api(tmp_path, harness):
    runner = _runner(tmp_path)
    app = create_app(FakeBackend(), tasks=runner, hosts=("orchestrator.lan",), user_header="Remote-User")
    client = TestClient(app, base_url="http://orchestrator.lan")
    signed_in = {**CHANGE, "Remote-User": "brian"}
    assert client.post("/api/tasks", json={"repo": "me/proj", "prompt": "x"}, headers={"Remote-User": "b"}).status_code == 403
    made = client.post("/api/tasks", json={"repo": "me/proj", "prompt": "Add a README", "slug": "readme"},
                       headers=signed_in)
    assert made.status_code == 202 and made.json()["created_by"] == "brian"
    listed = client.get("/api/tasks", headers=signed_in).json()
    assert listed["on"] and [t["slug"] for t in listed["tasks"]] == ["readme"]
    switched = client.post("/api/tasks/readme/auto-continue", json={"on": True}, headers=signed_in)
    assert switched.status_code == 200 and switched.json()["auto_continue"] is True
    assert client.post("/api/tasks/readme/auto-continue", json={"on": True}, headers={"Remote-User": "b"}).status_code == 403
    fixing = client.post("/api/tasks/readme/fix-conflicts", json={"on": True}, headers=signed_in)
    assert fixing.status_code == 200 and fixing.json()["fix_conflicts"] is True
    bad = client.post("/api/tasks", json={"repo": "nope", "prompt": "x"}, headers=signed_in)
    assert bad.status_code == 400 and "not a repo" in bad.json()["error"]
    assert client.post("/api/tasks/readme/continue", headers=signed_in).status_code == 400  # still running
    harness.started[0][1].finish(0, state="paused")
    _settled(runner, "readme", "paused")
    assert client.post("/api/tasks/readme/continue", headers=signed_in).status_code == 202
    harness.started[1][1].finish(0, state="abandoned")
    _settled(runner, "readme", "abandoned")
    assert client.get("/api/tasks/readme", headers=signed_in).json()["output"].count("=== burst") == 2
    assert client.delete("/api/tasks/readme", headers=signed_in).status_code == 200
    assert client.get("/api/tasks/readme", headers=signed_in).status_code == 400
    assert client.get("/api/tasks/..%2Fetc", headers=signed_in).status_code in (400, 404)


def test_without_tasks_the_api_says_so():
    client = TestClient(create_app(FakeBackend()), base_url="http://127.0.0.1:8700")
    assert client.get("/api/tasks").json() == {"on": False, "tasks": []}
    assert client.post("/api/tasks", json={}, headers=CHANGE).status_code == 400


def test_a_pr_that_already_exists_is_the_tasks_pr(monkeypatch):
    class Done:
        returncode, stdout = 1, ""
        stderr = 'a pull request for branch "harness/t" into branch "main" already exists:\nhttps://github.com/me/proj/pull/9\n'

    monkeypatch.setattr(git.subprocess, "run", lambda *a, **k: Done())
    assert git.open_pr(repo="me/proj", head="harness/t", title="t", body="b", base="main", draft=False) \
        == "https://github.com/me/proj/pull/9"
    Done.stderr = "HTTP 422: Validation Failed"
    with pytest.raises(git.GitError):
        git.open_pr(repo="me/proj", head="harness/t", title="t", body="b", base="main", draft=False)


def test_a_claude_code_task_runs_anything_without_asking_in_its_sandbox(tmp_path, harness):
    runner = _runner(tmp_path, limit=3)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "cc", "engine": "claude-code"})
    argv = harness.argv()
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"
    assert argv[argv.index("--target") + 1] == "podman"  # never the orchestrator's own machine
    runner.create({"prompt": "why?", "slug": "asked", "engine": "claude-code"})
    assert "bypassPermissions" in harness.argv()
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "strands"})
    assert "--permission-mode" not in harness.argv()


PR1, PR2 = "https://github.com/me/proj/pull/8", "https://github.com/me/proj/pull/12"


def test_once_its_pr_is_merged_continuing_a_task_starts_its_next_round(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "build it in phases", "slug": "t"})
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    done = _settled(runner, "t", "pr")
    assert done["pr_state"] == "open" and done["bursts"][0]["branch"] == "harness/t"
    harness.prs[PR1] = "merged"
    assert runner.task("t")["state"] == "pr"  # looked at moments ago, when the PR was opened
    runner.check_pr("t", 0)
    merged = runner.task("t")
    assert (merged["state"], merged["pr_state"]) == ("merged", "merged")

    runner.resume("t", "now phase 2")
    argv = harness.argv()
    assert argv[argv.index("--branch") + 1] == "harness/t-2" and argv[-2:] == ["--message", "now phase 2"]
    assert argv[argv.index("run") + 1:argv.index("run") + 4] == ["t", "--task", "build it in phases"]
    record = runner.task("t")
    assert record["rounds"] == [{"branch": "harness/t", "pr": PR1, "pr_state": "merged"}]
    assert (record["branch"], record["pr"], record["pr_state"]) == ("harness/t-2", None, None)

    harness.started[1][1].finish(0, state="pr", pr=PR2)
    done = _settled(runner, "t", "pr")
    assert (done["pr"], done["pr_state"], done["bursts"][1]["branch"]) == (PR2, "open", "harness/t-2")
    runner.resume("t", "a review fix")  # an open PR: more on the same round's branch
    assert harness.argv()[harness.argv().index("--branch") + 1] == "harness/t-2"
    harness.started[2][1].finish(0, state="pr", pr=PR2)
    _settled(runner, "t", "pr")
    harness.prs[PR2] = "merged"
    runner.resume("t")  # merged since it was last looked at: Continue finds out, and starts round 3
    assert harness.argv()[harness.argv().index("--branch") + 1] == "harness/t-3"
    assert [r["branch"] for r in runner.task("t")["rounds"]] == ["harness/t", "harness/t-2"]


def test_with_auto_continue_a_merged_pr_starts_the_next_round_by_itself(tmp_path, harness, capsys):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "build it in phases", "slug": "t", "auto_continue": True})
    assert runner.task("t")["auto_continue"] is True
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    harness.prs[PR1] = "merged"
    runner.check_prs()
    assert len(harness.started) == 1  # looked at moments ago, when the PR was opened
    runner.check_pr("t", 0)  # as the background look does, once PR_CHECK has gone by
    assert len(harness.started) == 2
    argv = harness.argv()
    assert argv[argv.index("--branch") + 1] == "harness/t-2" and "--message" not in argv
    record = runner.task("t")
    assert record["rounds"] == [{"branch": "harness/t", "pr": PR1, "pr_state": "merged"}]
    assert record["bursts"][1]["by_merge"] is True and "by_merge" not in record["bursts"][0]
    assert "starting its next round (auto_continue)" in capsys.readouterr().out

    # A round that ends without a PR stops it: a pause waits for a person, whatever happens to the old PR.
    harness.started[1][1].finish(0, state="paused")
    _settled(runner, "t", "paused")
    runner.check_prs()
    assert len(harness.started) == 2
    runner.resume("t", "go on")  # a person's Continue is not marked as the merge's
    assert "by_merge" not in runner.task("t")["bursts"][2]


def test_a_merged_pr_waits_for_continue_unless_the_round_ended_in_it(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t", "auto_continue": True})
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    runner.resume("t", "a review fix")
    harness.started[1][1].finish(0, state="paused")  # paused on the PR's branch, with a question
    _settled(runner, "t", "paused")
    harness.prs[PR1] = "merged"
    runner.check_pr("t", 0)
    assert runner.task("t")["state"] == "merged" and len(harness.started) == 2


def test_auto_continue_is_off_unless_asked_and_can_be_turned_on_later(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    assert runner.task("t")["auto_continue"] is False
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    harness.prs[PR1] = "merged"
    runner.check_pr("t", 0)
    assert runner.task("t")["state"] == "merged" and len(harness.started) == 1
    # Turned on once merged: the next round starts now, as the look would have started it.
    runner.auto_continue("t", True)
    assert len(harness.started) == 2
    assert harness.argv()[harness.argv().index("--branch") + 1] == "harness/t-2"
    assert runner.auto_continue("t", False)["auto_continue"] is False
    runner.create({"prompt": "why?", "slug": "q", "auto_continue": True})
    assert runner.task("q")["auto_continue"] is False  # a question has no PR
    with pytest.raises(TasksError, match="no PR"):
        runner.auto_continue("q", True)


def test_a_pr_is_looked_at_only_while_its_task_is_idle_and_not_too_often(tmp_path, harness):
    runner = _runner(tmp_path, limit=2)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    runner.create({"prompt": "why?", "slug": "q"})  # a question has no PR
    runner.check_prs()
    assert harness.asked == []  # running, and no PR yet
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    runner.check_prs()
    assert harness.asked == []  # just opened
    runner.check_pr("t", 0)
    runner.check_prs()
    runner.task("t")
    assert harness.asked == [PR1]  # once: the background look and the page's go by how fresh it is

    harness.prs[PR1] = "closed"  # closed without merging: still the task's PR, continued on the same branch
    runner.check_pr("t", 0)
    assert (runner.task("t")["state"], runner.task("t")["pr_state"]) == ("pr", "closed")
    runner.resume("t")
    assert "--branch" not in harness.argv()


def test_trouble_asking_about_a_pr_leaves_the_task_as_it_was(tmp_path, harness, monkeypatch, capsys):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")

    def refused(url, cfg=None):
        raise git.GitError("gh pr view failed: HTTP 401")

    monkeypatch.setattr(tasks_module.git, "pr_state", refused)
    runner.check_pr("t", 0)
    assert (runner.task("t")["state"], runner.task("t")["pr_state"]) == ("pr", "open")
    assert "HTTP 401" in capsys.readouterr().out
    runner.resume("t", "go on")  # continued on its branch, as before
    assert "--branch" not in harness.argv()


def test_a_prs_state_is_asked_of_github_with_gh(monkeypatch):
    calls = []

    class Done:
        returncode, stdout, stderr = 0, "MERGED\n", ""

    monkeypatch.setenv("GH_TOKEN", "a-token")
    monkeypatch.setattr(git.subprocess, "run", lambda argv, **k: calls.append((argv, k["env"])) or Done())
    assert git.pr_state(PR1) == "merged"
    assert calls[0][0][:4] == ["gh", "pr", "view", PR1] and calls[0][1]["GH_TOKEN"] == "a-token"
    Done.returncode, Done.stdout, Done.stderr = 1, "", "HTTP 401 a-token"
    with pytest.raises(git.GitError) as err:
        git.pr_state(PR1)
    assert "a-token" not in str(err.value)
    with pytest.raises(git.GitError, match="not a PR"):
        git.pr_state("https://github.com/me/proj/pull/8 --repo x")


def test_a_task_can_keep_each_bursts_conversation(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "build it", "slug": "kept", "keep_conversation": True})
    runner.create({"repo": "me/proj", "prompt": "build it", "slug": "fresh"})
    runner.create({"prompt": "what is new?", "slug": "q", "keep_conversation": True})  # a question has no bursts to carry
    tasks = {slug: runner.task(slug) for slug in ("kept", "fresh", "q")}
    assert [tasks[slug]["keep_conversation"] for slug in ("kept", "fresh", "q")] == [True, False, False]
    envs = {slug: runner._model_env(record) for slug, record in tasks.items()}  # what each one's bursts are given
    assert envs["kept"]["HARNESS_RESUME_FROM"] == "snapshot" and harness.started[0][1].env["HARNESS_RESUME_FROM"] == "snapshot"
    assert "HARNESS_RESUME_FROM" not in envs["fresh"] and "HARNESS_RESUME_FROM" not in envs["q"]


def test_a_task_is_cloned_with_its_prompt_and_settings_to_change(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "build it in phases", "slug": "orig", "engine": "strands",
                   "provider": "anthropic", "model": "claude-sonnet-5", "effort": "high", "thinking": True,
                   "max_tokens": 8000, "allow": "docs.example.com", "base_branch": "dev", "draft": True,
                   "auto_continue": True, "keep_conversation": True, "setup": True})
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "orig", "pr")

    spec = runner.clone_spec("orig")
    assert spec["from"] == "orig" and spec["prompt"] == "build it in phases"
    assert spec["repo"] == "https://github.com/me/proj.git" and spec["base_branch"] == "dev"
    assert (spec["provider"], spec["model"], spec["effort"], spec["thinking"], spec["max_tokens"]) == \
        ("anthropic", "claude-sonnet-5", "high", True, 8000)
    assert spec["allow"] == ["docs.example.com"]
    assert all(spec[key] is True for key in ("draft", "auto_continue", "keep_conversation", "setup"))
    assert not {"pr", "branch", "bursts", "sandbox", "rounds", "slug", "state"} & set(spec)  # none of its history

    copy = runner.clone("orig", {"prompt": "build it in one go", "effort": "low", "setup": False, "from": "x"})
    record = runner.task(copy["slug"])
    assert copy["slug"] != "orig" and record["prompt"] == "build it in one go"
    assert record["settings"] == {"effort": "low", "thinking": True, "max_tokens": 8000}
    assert (record["base_branch"], record["draft"], record["setup"], record["pr"]) == ("dev", True, False, None)
    assert record["branch"] == f"harness/{copy['slug']}"  # a branch of its own, from the base: the repo alone

    with pytest.raises(TasksError, match="No task named 'gone'"):
        runner.clone_spec("gone")


def test_cloning_over_the_api(tmp_path, harness):
    runner = _runner(tmp_path)
    client = TestClient(create_app(FakeBackend(), tasks=runner), base_url="http://127.0.0.1:8700")
    runner.create({"repo": "me/proj", "prompt": "fix the flaky test", "slug": "flaky"})
    spec = client.get("/api/tasks/flaky/clone").json()
    assert spec["from"] == "flaky" and spec["prompt"] == "fix the flaky test"
    assert client.post("/api/tasks/flaky/clone", json={}).status_code == 403  # a change: the page's header needed
    made = client.post("/api/tasks/flaky/clone", json={"slug": "flaky-2", "prompt": "fix it properly"}, headers=CHANGE)
    assert made.status_code == 202 and made.json()["slug"] == "flaky-2"
    assert runner.task("flaky-2")["prompt"] == "fix it properly"
    assert client.get("/api/tasks/gone/clone").status_code == 400


def test_a_profile_leads_a_task_on_strands_with_its_own_model(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.base = replace(runner.base, provider="anthropic", agents={
        "local": {"provider": "llamacpp", "base_url": "http://127.0.0.1:9", "model_id": "qwen", "use_for": "x"}})
    for wrong, why in (({"profile": "nobody"}, "No profile named nobody"),
                       ({"profile": "local", "engine": "claude-code"}, "leads on the Strands engine"),
                       ({"profile": "local", "model": "claude-opus-5-5"}, "give it, or model, not both"),
                       ({"profile": "local", "effort": "high"}, "give it, or effort, not both")):
        with pytest.raises(TasksError, match=why):
            runner.create({"repo": "me/proj", "prompt": "build it", "slug": "t", **wrong})
    made = runner.create({"repo": "me/proj", "prompt": "build it", "slug": "t", "profile": "local", "engine": "",
                          "model": "", "effort": ""})
    assert made["engine"] == "strands" and made["profile"] == "local"
    assert made["uses"] == {"provider": "llamacpp", "model": "qwen", "base_url": "http://127.0.0.1:9",
                            "agent": "local"}
    env = harness.started[0][1].env
    assert env["HARNESS_AGENT"] == "local" and env["HARNESS_ROUTER"] == "" and "HARNESS_MODEL_ID" not in env
    # The servers it waits for are the profile's alone, not the orchestrator's own model's.
    assert runner._models(runner._read("t")) == {"http://127.0.0.1:9": "qwen"}
    assert runner.clone_spec("t")["profile"] == "local"
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    runner.resume("t", "carry on", model="qwen-2")  # another model: the profile no longer leads
    env = harness.started[1][1].env
    assert env["HARNESS_MODEL_ID"] == "qwen-2" and env["HARNESS_PROVIDER"] == "llamacpp" and "HARNESS_AGENT" not in env
    record = runner.task("t")
    assert record["profile"] is None and (record["provider"], record["base_url"]) == ("llamacpp", "http://127.0.0.1:9")


def test_continuing_on_another_model_is_the_tasks_model_from_then_on(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "build it", "slug": "t", "engine": "claude-code",
                   "model": "claude-opus-5-5"})
    assert harness.started[0][1].env["HARNESS_MODEL_ID"] == "claude-opus-5-5"
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    with pytest.raises(TasksError, match="is not a model id"):
        runner.resume("t", model="two words")
    runner.resume("t", "carry on", model="claude-sonnet-5-5")
    assert harness.started[1][1].env["HARNESS_MODEL_ID"] == "claude-sonnet-5-5"
    assert runner.task("t")["bursts"][-1]["model"] == "claude-sonnet-5-5"
    harness.started[1][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    runner.resume("t")  # no model: the one it was switched to
    assert harness.started[2][1].env["HARNESS_MODEL_ID"] == "claude-sonnet-5-5"
    record = runner.task("t")
    assert record["model"] == "claude-sonnet-5-5" and "model" not in record["bursts"][-1]
    assert runner.clone_spec("t")["model"] == "claude-sonnet-5-5"  # a clone is like it is now


def test_a_burst_that_says_nothing_of_how_it_ended_failed_whatever_the_last_one_said(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t"})
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    runner.resume("t", "And g.")
    harness.started[1][1].finish(137)  # killed: its output has only the first burst's result
    found = _settled(runner, "t", "failed")
    assert found["bursts"][1]["state"] == "failed" and found["attention"]["why"] == "failed" and found["pr"] == PR1


def test_a_side_task_is_one_in_every_burst_and_its_reviews(tmp_path, harness):
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "t", "side": True})
    assert harness.argv()[-1] == "--side" and runner.clone_spec("t")["side"] is True
    harness.started[0][1].finish(0, state="pr", pr=PR1)
    _settled(runner, "t", "pr")
    runner.review("t", {})
    assert "review" in harness.argv() and "--side" in harness.argv()
    harness.started[1][1].finish(0, state="reviewed", said={"review": "Fine.", "verdict": "approve"})
    _settled(runner, "t", "pr")
    harness.prs[PR1] = "merged"
    runner.resume("t", "More.")
    assert "--side" in harness.argv()
    with pytest.raises(TasksError, match="one or the other"):
        runner.create({"repo": "me/proj", "prompt": "x", "side": True, "setup": True})
    runner.create({"prompt": "Why?", "slug": "q", "side": True})
    assert runner.task("q")["side"] is False
