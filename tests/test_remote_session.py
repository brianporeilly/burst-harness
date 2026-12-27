"""claude-remote sessions: Claude Code served to the Claude app from a cluster's sandbox, with its credentials at the
gateway, and started again by the orchestrator when its pod is replaced. test_cluster_session's fake cluster."""

import json
import os
import subprocess
from dataclasses import replace

import pytest

from harness import cluster_session, remote_session, session
from harness.gateway_control import Gateway
from harness.session import SessionError

from .test_cluster_session import _cfg, cluster, pod  # noqa: F401 (the fixtures)

NOTES_REPO = "https://forge.example.com/me/notes.git"


@pytest.fixture
def tokens(monkeypatch):
    for name, value in {"PLANNER_TOKEN": "forge-secret", "PLANNER_TASKS_TOKEN": "orch_secret", "GH_TOKEN": "github-wide",
                        "CLAUDE_CODE_OAUTH_TOKEN": "claude-secret"}.items():
        monkeypatch.setenv(name, value)


def _start(tmp_path, kubectl, **options):
    cfg = _cfg(tmp_path, kubectl, orchestrator_url="https://orchestrator.example.com", egress_inject=("git", "model"),
               git_user_name="Planner")
    return cfg, cluster_session.launch(cfg, "planner", agent="claude-remote", **options)


def test_its_credentials_are_the_gateways_and_only_where_they_belong(tmp_path, cluster, pod, tokens):  # noqa: F811
    state, kubectl = cluster
    ran, registered, _ = pod
    cfg, (record, _, _) = _start(tmp_path, kubectl, repos=(f"{NOTES_REPO}=PLANNER_TOKEN", "https://github.com/me/open"),
                                 task_credential="PLANNER_TASKS_TOKEN")
    body = registered[-1][1]
    basic = "Basic eC1hY2Nlc3MtdG9rZW46Zm9yZ2Utc2VjcmV0"  # x-access-token:forge-secret
    bearer = "Bearer orch_secret"
    assert [(r["host"], r["path"], r["headers"]["Authorization"]) for r in body["inject"]] == [
        ("forge.example.com", "/me/notes.git/*", basic), ("forge.example.com", "/me/notes/*", basic),
        ("orchestrator.example.com", "/api/tasks", bearer), ("orchestrator.example.com", "/api/tasks/*", bearer),
        ("orchestrator.example.com", "/version", bearer)]
    assert {"claude.ai", "platform.claude.com", "forge.example.com", "github.com",
            "orchestrator.example.com"} <= set(body["allow"])
    # Nothing secret goes into the sandbox, or its record: not even the driver's Claude token, or GitHub's.
    inside = json.dumps([[r["argv"], r["env"]] for r in ran]) + json.dumps(state.state["configmap"])
    for secret in ("forge-secret", "eC1hY2Nlc3", "orch_secret", "claude-secret", "github-wide"):
        assert secret not in inside
    assert record["repos"] == [f"{NOTES_REPO}=PLANNER_TOKEN", "https://github.com/me/open"]


def test_started_again_it_keeps_its_repos_and_credentials(tmp_path, cluster, pod, tokens):  # noqa: F811
    _, kubectl = cluster
    _, registered, _ = pod
    cfg, _ = _start(tmp_path, kubectl, repos=(f"{NOTES_REPO}=PLANNER_TOKEN",), task_credential="PLANNER_TASKS_TOKEN")
    record, _, how = cluster_session.launch(cfg, "planner")
    assert how == "running" and record["agent"] == "claude-remote" and record["task_credential"] == "PLANNER_TASKS_TOKEN"
    assert registered[0][1]["inject"] == registered[1][1]["inject"]
    shown = cluster_session.describe(record)
    assert "Claude app" in shown and "PLANNER_TOKEN" in shown and "forge-secret" not in shown


@pytest.mark.parametrize("options, error", [
    ({"repos": ("git@forge.example.com:me/notes.git",)}, "is not a repo"),
    ({"repos": ("https://user:pw@forge.example.com/me/notes.git",)}, "is not a repo"),
    ({"repos": (NOTES_REPO, "https://github.com/you/notes")}, "Two repos"),
    ({"repos": ("https://github.com/you/.home",)}, "hidden"),
    ({"repos": (f"{NOTES_REPO}=MISSING_TOKEN",)}, "MISSING_TOKEN has no value"),
    ({"repos": (f"{NOTES_REPO}=CLAUDE_CODE_OAUTH_TOKEN",)}, "is not the name of a credential"),
    ({"repos": (f"{NOTES_REPO}=HOME",)}, "is not the name of a credential"),
    ({"task_credential": "HARNESS_GATEWAY_TOKEN"}, "is not the name of a credential"),
])
def test_what_cannot_be_used_is_refused_before_claiming(tmp_path, cluster, pod, tokens, options, error):  # noqa: F811
    state, kubectl = cluster
    with pytest.raises(SessionError, match=error):
        _start(tmp_path, kubectl, **options)
    assert "sandboxclaim" not in state.state


def test_tasks_need_the_orchestrators_address(tmp_path, cluster, pod, tokens):  # noqa: F811
    _, kubectl = cluster
    for url in ("", "http://orchestrator.example.com", "https://orchestrator.example.com/x"):
        with pytest.raises(SessionError, match="orchestrator_url"):
            cluster_session.launch(_cfg(tmp_path, kubectl, orchestrator_url=url), "p", agent="claude-remote",
                                   task_credential="PLANNER_TASKS_TOKEN")
    with pytest.raises(SessionError, match="are for a claude-remote session"):
        cluster_session.launch(_cfg(tmp_path, kubectl), "p", agent="claude-code", repos=(NOTES_REPO,))


def test_it_is_not_for_podman(tmp_path, monkeypatch):
    monkeypatch.setattr(session.shutil, "which", lambda name: "/usr/bin/podman")
    monkeypatch.setattr(session, "state", lambda name: "absent")
    with pytest.raises(SessionError, match="runs on a cluster"):
        session.launch(_cfg(tmp_path, "kubectl"), "p", agent="claude-remote")


def _shell(tmp_path, script, **env):
    """Run what would run in the sandbox here, with /workspace moved to tmp_path."""
    return subprocess.run(["bash", "-c", script.replace("/workspace", str(tmp_path))], capture_output=True, text=True,
                          timeout=20, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path / ".home"), **env})


def test_its_files_are_written_and_a_claude_md_of_yours_is_kept(tmp_path):
    cfg = _cfg(tmp_path, "kubectl", orchestrator_url="https://orchestrator.example.com")
    write, texts = remote_session.files(cfg, "planner", (f"{NOTES_REPO}=PLANNER_TOKEN",), "PLANNER_TASKS_TOKEN")
    assert _shell(tmp_path, write, **texts).returncode == 0
    assert (tmp_path / ".home" / ".burst" / "remote").read_text() == remote_session.script("planner")
    said = (tmp_path / ".burst-session.md").read_text()
    assert "notes`: https://forge.example.com/me/notes.git\n" in said
    assert "https://orchestrator.example.com/api/tasks" in said and "never push to the default branch" in said
    assert (tmp_path / "CLAUDE.md").read_text() == "@.burst-session.md\n"
    (tmp_path / "CLAUDE.md").write_text("mine")
    write, texts = remote_session.files(cfg, "planner", (), "")
    assert _shell(tmp_path, write, **texts).returncode == 0
    assert (tmp_path / "CLAUDE.md").read_text() == "mine"
    assert "/api/tasks" not in (tmp_path / ".burst-session.md").read_text()


def test_the_terminal_logs_in_first_and_starts_remote_control_again(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "claude").write_text(f'''#!/bin/bash
echo "$* oauth=${{CLAUDE_CODE_OAUTH_TOKEN:-none}}" >> {tmp_path}/ran
case "$1 $2" in
  "auth status") [ -e {tmp_path}/logged-in ];;
  "auth login") touch {tmp_path}/logged-in;;
esac''')
    # A second Remote Control is enough to see that it is started again.
    (fake / "sleep").write_text(f'#!/bin/bash\n[ "$(grep -c "^remote-control" {tmp_path}/ran)" -lt 2 ] || kill $PPID\n')
    for name in ("claude", "sleep"):
        (fake / name).chmod(0o755)
    _shell(tmp_path, remote_session.script("planner"), PATH=f"{fake}:{os.environ['PATH']}", CLAUDE_CODE_OAUTH_TOKEN="x")
    remote = "remote-control --name planner --permission-mode auto oauth=none"
    assert (tmp_path / "ran").read_text().splitlines() == [
        "auth status oauth=none", "auth login oauth=none", "auth status oauth=none", remote,
        "auth status oauth=none", remote]


def test_the_first_questions_claude_code_asks_are_answered(tmp_path):
    made = json.loads(remote_session.claude_json(_cfg(tmp_path, "kubectl", mcp=("docs=https://mcp.example.com/mcp",)))[
        "CLAUDE_JSON"])
    assert made["remoteDialogSeen"] is True and made["projects"]["/workspace"]["hasTrustDialogAccepted"] is True


# --- kept up -------------------------------------------------------------------


@pytest.fixture
def kept(tmp_path, cluster, pod, tokens, monkeypatch):  # noqa: F811
    """A running session, its orchestrator's keeper, and the starts it asked for."""
    pytest.importorskip("fastapi")
    from orchestrator.backend import ClusterBackend
    from orchestrator.keeper import Keeper

    state, kubectl = cluster
    ran, registered, _ = pod
    cfg, _ = _start(tmp_path, kubectl)
    monkeypatch.setattr(Gateway, "sandboxes", lambda self: [{"name": name, "address": body["address"]}
                                                            for name, body in dict(registered).items()])
    backend, started = ClusterBackend(cfg), []
    monkeypatch.setattr(backend, "start", started.append)
    return state, backend, Keeper(backend), started, registered


def _change(state, **changes):
    found = state.state
    found.update(changes)
    state.path.write_text(json.dumps(found))


def test_a_session_whose_pod_was_replaced_is_started_again_once(kept):
    state, _, keeper, started, _ = kept
    assert keeper.once() == [] and started == []
    _change(state, pods=1)  # a new pod, at a new address
    assert keeper.once() == ["planner: its pod was replaced; starting it again"] and started == ["planner"]
    assert keeper.once() == [] and started == ["planner"]  # not again at every look, while it starts or if it failed
    keeper.tried.clear()
    assert keeper.once() and started == ["planner", "planner"]


def test_a_session_whose_processes_are_gone_is_started_again(kept, monkeypatch):
    _, _, keeper, started, _ = kept
    code = 255  # kubectl could not ask: that says nothing of the session
    monkeypatch.setattr(cluster_session, "_exec", lambda target, argv, **kw: subprocess.CompletedProcess(argv, code, "", ""))
    assert keeper.once() == [] and started == []
    code = 1
    assert keeper.once() == ["planner: its terminal is gone; starting it again"] and started == ["planner"]


def test_a_stopped_session_and_a_pod_on_its_way_are_left_alone(kept):
    state, backend, keeper, started, _ = kept
    _change(state, pods=1, terminating=True)
    assert keeper.once() == []
    backend.stop("planner")
    _change(state, pods=2, terminating=False)
    assert keeper.once() == [] and started == []


def test_only_claude_remote_sessions_are_kept_up(tmp_path, kept):
    state, backend, keeper, started, _ = kept
    cluster_session.launch(replace(backend.base, egress_inject=()), "planner", agent="claude-code")
    _change(state, pods=1)
    assert keeper.once() == [] and started == []


def test_the_form_makes_one_on_a_cluster_and_starts_it_again_as_made(tmp_path, cluster, pod, tokens):  # noqa: F811
    pytest.importorskip("fastapi")
    from orchestrator.backend import ClusterBackend, PodmanBackend, SessionSpec, SpecError

    _, kubectl = cluster
    _, registered, _ = pod
    backend = ClusterBackend(_cfg(tmp_path, kubectl, orchestrator_url="https://orchestrator.example.com"))
    backend._run = lambda name, work: work()
    backend.config = lambda chosen=None: replace(backend.base, **(chosen or {}))
    spec = SessionSpec.parse({"name": "planner", "agent": "claude-remote", "repos": f"{NOTES_REPO}=PLANNER_TOKEN\n",
                              "task_credential": "PLANNER_TASKS_TOKEN"})
    backend.create(spec)
    assert backend.saved_spec("planner") == spec
    assert backend.sessions()[0]["repo"] == NOTES_REPO
    backend.start("planner")
    assert len(registered) == 2 and registered[0][1]["inject"] == registered[1][1]["inject"]
    assert "claude-remote" in backend.info()["agents"]
    for raw, error in [({"repo_url": NOTES_REPO}, "takes repos"), ({"inject": ["git"]}, "takes repos"),
                       ({"agent": "opencode", "repos": NOTES_REPO}, "are for a claude-remote"), ({"repos": "x"}, "not a repo")]:
        with pytest.raises(SpecError, match=error):
            SessionSpec.parse({"name": "p", "agent": "claude-remote", **raw})
    here = PodmanBackend(_cfg(tmp_path, kubectl, target="podman"))
    assert "claude-remote" not in here.info()["agents"]
    with pytest.raises(SpecError, match="here"):
        here.create(spec)
