"""A task's warm pool: on a cluster, one of task_pools in place of the orchestrator's pool, for its bursts and
its reviews; kept on their templates with the others."""

from dataclasses import replace

import pytest

pytest.importorskip("fastapi")

from harness.config import HarnessConfig
from orchestrator.recycle import Recycler
from orchestrator.tasks import TaskRunner, TasksError

from .test_tasks import _settled, harness  # noqa: F401 (harness: a fixture)


def _runner(tmp_path, **cfg):
    settings = {"target": "agent-sandbox", "egress": "open", "engine": "strands", "branch_prefix": "harness/",
                "pool": "coding-agent", "task_pools": ("coding-agent-dotnet",), **cfg}
    base = replace(HarnessConfig.load(None, {}), state_dir=str(tmp_path / "state"), **settings)
    return TaskRunner(base, limit=3)


def test_a_task_is_claimed_from_the_pool_it_chose_and_so_are_its_reviews(tmp_path, harness):  # noqa: F811
    runner = _runner(tmp_path)
    created = runner.create({"repo": "me/proj", "prompt": "x", "slug": "t", "pool": "coding-agent-dotnet"})
    assert created["pool"] == "coding-agent-dotnet"
    argv = harness.argv()
    assert argv[argv.index("--pool") + 1] == "coding-agent-dotnet" and argv.index("--pool") < argv.index("run")
    harness.started[0][1].finish(0, state="pr", pr="https://github.com/me/proj/pull/3", said={"summary": "done"})
    _settled(runner, "t", "pr")
    runner.review("t", {"model": "claude-opus-5-5"})
    argv = harness.argv()
    assert "review" in argv and argv[argv.index("--pool") + 1] == "coding-agent-dotnet"
    assert runner.clone_spec("t")["pool"] == "coding-agent-dotnet"


def test_the_default_pool_is_the_orchestrators_own(tmp_path, harness):  # noqa: F811
    runner = _runner(tmp_path)
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "a"})
    runner.create({"repo": "me/proj", "prompt": "x", "slug": "b", "pool": "coding-agent"})
    assert all("--pool" not in argv for argv, _ in harness.started)
    assert runner.task("b")["pool"] is None


@pytest.mark.parametrize("cfg, raw, error", [
    ({}, {"pool": "somebody-elses"}, "No pool named somebody-elses for tasks. The ones there are: coding-agent-dotnet"),
    ({"target": "podman"}, {"pool": "coding-agent-dotnet"}, "this orchestrator runs its tasks in containers"),
    ({"runners": ("box=ssh://agent@box.example.com",)}, {"pool": "coding-agent-dotnet", "runner": "box"},
     "choose one or the other"),
])
def test_a_pool_that_is_not_offered_is_refused(tmp_path, harness, cfg, raw, error):  # noqa: F811
    with pytest.raises(TasksError, match=error):
        _runner(tmp_path, **cfg).create({"repo": "me/proj", "prompt": "x", "slug": "t", **raw})
    assert not harness.started


def test_task_pools_are_kept_on_their_templates_and_offered_by_a_cluster(tmp_path):
    from orchestrator.backend import ClusterBackend

    base = HarnessConfig(target="agent-sandbox", namespace="ns", pool="coding-agent", root_pool="coding-agent-root",
                         task_pools=("coding-agent-dotnet", "coding-agent"), state_dir=str(tmp_path))
    assert Recycler(base).pools == ("coding-agent", "coding-agent-root", "coding-agent-dotnet")
    assert ClusterBackend(base).info()["task_pools"] == ["coding-agent", "coding-agent-dotnet"]
