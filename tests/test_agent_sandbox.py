from datetime import datetime, timezone

from harness.agent_sandbox import LABEL_TASK, claim_manifest, label_value
from harness.exec_target import KubectlTarget


def test_claim_manifest():
    m = claim_manifest(
        pool="coding-agent", slug="Fix the/thing!", branch="harness/x",
        repo_url="https://user:tok@github.com/o/r", ttl_seconds=3600,
        now=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    assert m["spec"] == {
        "warmPoolRef": {"name": "coding-agent"},
        "lifecycle": {"shutdownTime": "2026-01-01T01:00:00Z", "shutdownPolicy": "Delete"},
    }
    assert "env" not in m["spec"] and "additionalPodMetadata" not in m["spec"]  # keep claims warm
    assert m["metadata"]["labels"][LABEL_TASK] == "Fix-the-thing"
    assert "tok" not in str(m)


def test_label_value_limits():
    assert len(label_value("a" * 100)) == 63
    assert label_value("--") == "task"


def test_kubectl_target_argv():
    t = KubectlTarget(repo="/workspace/repo", pod="p", namespace="ns")
    assert t._wrap("git status", cwd="/") == ["kubectl", "-n", "ns", "exec", "p", "--", "sh", "-c", "cd / && git status"]
    assert t.exec_prefix(stdin=True, tty=True) == ["kubectl", "-n", "ns", "exec", "-i", "-t", "p", "--"]


def test_docker_target_argv():
    from harness.exec_target import DockerTarget
    t = DockerTarget(repo="/workspace/repo", container="c", binary="podman")
    assert t._wrap("ls") == ["podman", "exec", "c", "sh", "-c", "cd /workspace/repo && ls"]


def test_a_claimed_sandbox_knows_its_deadline(monkeypatch):
    """So the burst's budget can pause before the controller deletes it (budget.py)."""
    import time
    from dataclasses import replace

    from harness import agent_sandbox
    from harness.config import HarnessConfig

    monkeypatch.setattr(agent_sandbox, "create_claim", lambda cfg, **kw: "pool-abc")
    monkeypatch.setattr(agent_sandbox, "wait_ready", lambda cfg, claim: "pod-abc")
    monkeypatch.setattr(agent_sandbox.AgentSandboxTarget, "missing_commands", lambda self, names: [])
    cfg = replace(HarnessConfig(), target="agent-sandbox", pool="pool", claim_ttl=3600, gateway_control="")
    before = time.time()
    target = agent_sandbox.acquire(cfg, repo="/workspace/repo", slug="t", branch="b")
    assert before + 3600 - 1 <= target.deadline <= time.time() + 3600

    monkeypatch.setattr(agent_sandbox, "claim_exists", lambda cfg, claim: True)
    monkeypatch.setattr(agent_sandbox, "renew_claim", lambda cfg, claim: 600)  # a kept one, renewed: 10 minutes
    target = agent_sandbox.acquire(replace(cfg, claim_name="kept"), repo="/workspace/repo", slug="t", branch="b")
    assert time.time() + 590 <= target.deadline <= time.time() + 600


class _Cluster:
    """A claim whose sandbox is scheduled, pulls its image, then is ready: what kubectl would say at each look."""

    def __init__(self, stages):
        self.stages, self.looks = stages, 0

    def kubectl(self, cfg, *args, **kw):
        import json

        stage = self.stages[min(self.looks, len(self.stages) - 1)]
        if args[:2] == ("get", "sandboxclaim"):
            self.looks += 1
            return json.dumps({"status": {"sandbox": {"name": "pod-abc"} if stage != "unassigned" else {},
                                          "conditions": [{"type": "Ready",
                                                          "status": "True" if stage == "ready" else "False"}]}})
        if args[:2] == ("get", "pod"):
            waiting = {"waiting": {"reason": "ImagePullBackOff", "message": "pull access denied"}} \
                if stage == "backoff" else {"waiting": {"reason": "ContainerCreating"}}
            return json.dumps({"spec": {"nodeName": "node-1"},
                               "status": {"phase": "Pending", "containerStatuses": [{"state": waiting}]}})
        if args[:2] == ("get", "events"):
            events = [{"reason": "Scheduled", "message": "assigned", "lastTimestamp": "2026-01-01T00:00:00Z"}]
            if stage == "pulling":
                events.append({"reason": "Pulling", "message": 'Pulling image "ghcr.io/example/sandbox:1.2.0"',
                               "lastTimestamp": "2026-01-01T00:00:05Z"})
            return json.dumps({"items": events})
        raise AssertionError(args)


def _clock():
    now = [0.0]
    return (lambda: now[0]), (lambda seconds: now.__setitem__(0, now[0] + seconds))


def test_a_sandbox_slow_to_start_is_said_to_be_waiting_and_on_what(monkeypatch, capsys):
    from dataclasses import replace

    from harness import agent_sandbox
    from harness.config import HarnessConfig

    cluster = _Cluster(["unassigned", "scheduled", *["pulling"] * 30, "ready"])
    monkeypatch.setattr(agent_sandbox, "_kubectl", cluster.kubectl)
    clock, sleep = _clock()
    cfg = replace(HarnessConfig(), claim_ready_timeout=900)
    assert agent_sandbox.wait_ready(cfg, "claim-1", clock=clock, sleep=sleep) == "pod-abc"
    out = capsys.readouterr().out
    assert "Waiting for claim-1 to be ready (0s so far, at most 15m00s): no sandbox assigned yet." in out
    assert "pulling its image ghcr.io/example/sandbox:1.2.0 on node-1 (a node's first pull" in out
    # Said when it changes and every minute, not at each look.
    lines = [line for line in out.splitlines() if line.startswith("Waiting")]
    assert 4 <= len(lines) <= 6, lines
    assert "claim-1 is ready after 2m40s." in out


def test_a_sandbox_not_ready_in_time_says_what_it_was_doing(monkeypatch):
    from dataclasses import replace

    import pytest

    from harness import agent_sandbox
    from harness.config import HarnessConfig

    monkeypatch.setattr(agent_sandbox, "_kubectl", _Cluster(["pulling"]).kubectl)
    clock, sleep = _clock()
    cfg = replace(HarnessConfig(), claim_ready_timeout=300, claim_pull_timeout=0)
    with pytest.raises(agent_sandbox.AgentSandboxError) as err:
        agent_sandbox.wait_ready(cfg, "claim-1", clock=clock, sleep=sleep)
    assert str(err.value).startswith("claim-1 was not ready after 5m00s: pulling its image ghcr.io/example/sandbox:1.2.0")
    assert "Nothing ran in it." in str(err.value)

    monkeypatch.setattr(agent_sandbox, "_kubectl", _Cluster(["backoff"]).kubectl)
    with pytest.raises(agent_sandbox.AgentSandboxError) as err:
        agent_sandbox.wait_ready(replace(HarnessConfig(), claim_ready_timeout=60), "claim-1", clock=clock, sleep=sleep)
    assert "its container can't start: ImagePullBackOff: pull access denied" in str(err.value)


def _wait(monkeypatch, stages, **settings):
    from dataclasses import replace

    from harness import agent_sandbox
    from harness.config import HarnessConfig

    # The fake's pod is a stage ahead of its claim, so the first stage is given twice to be seen once.
    monkeypatch.setattr(agent_sandbox, "_kubectl", _Cluster(["unassigned", stages[0], *stages]).kubectl)
    clock, sleep = _clock()
    return agent_sandbox.wait_ready(replace(HarnessConfig(), **settings), "claim-1", clock=clock, sleep=sleep)


def test_time_spent_pulling_the_image_does_not_count_towards_the_wait(monkeypatch, capsys):
    """A pull of 15m02s, then a start of its own: each look is 5 seconds."""
    stages = ["scheduled"] * 5 + ["pulling"] * 181 + ["scheduled"] * 60 + ["ready"]
    assert _wait(monkeypatch, stages) == "pod-abc"
    out = capsys.readouterr().out
    assert "(0s so far, at most 15m00s)" in out
    assert "(30s so far, at most 45m00s): pulling its image" in out


def test_a_pull_has_a_limit_and_so_does_what_comes_after_it(monkeypatch):
    import pytest

    from harness.agent_sandbox import AgentSandboxError

    with pytest.raises(AgentSandboxError, match="not ready after 45m00s: pulling its image"):
        _wait(monkeypatch, ["pulling"])
    # Ten minutes pulling, and then 15 of something else.
    with pytest.raises(AgentSandboxError, match="not ready after 25m00s: its pod pod-abc is pending"):
        _wait(monkeypatch, ["pulling"] * 120 + ["scheduled"])
    # Never past the longest wait, however much of it was the pull.
    with pytest.raises(AgentSandboxError, match="not ready after 45m00s: its pod pod-abc is pending"):
        _wait(monkeypatch, ["pulling"] * 480 + ["scheduled"])
    # A pull that fails gets no extra time.
    with pytest.raises(AgentSandboxError, match="not ready after 15m00s: its container can't start"):
        _wait(monkeypatch, ["backoff"])


def test_a_burst_with_no_sandbox_says_so_plainly(monkeypatch):
    import pytest

    from harness import agent_sandbox, cli

    def fail(*args, **kw):
        raise agent_sandbox.AgentSandboxError("claim-1 was not ready after 15m00s: pulling its image x on node-1")

    monkeypatch.setattr(cli, "_build_target", fail)
    with pytest.raises(SystemExit) as err:
        cli.main(["--target", "agent-sandbox", "--pool", "pool", "start", "t", "--task", "do it"])
    assert str(err.value) == "! No sandbox to work in: claim-1 was not ready after 15m00s: pulling its image x on node-1"
