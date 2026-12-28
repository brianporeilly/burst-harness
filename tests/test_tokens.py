"""API tokens: made and revoked by someone signed in, kept only as a hash, and reaching /api/tasks alone."""

import json
import re
import stat

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from orchestrator.app import create_app
from orchestrator.tokens import TokenError, TokenStore

from .test_orchestrator import CHANGE, FakeBackend
from .test_tasks import _runner, _settled, harness  # noqa: F401 (the fixture)


def test_a_token_is_shown_once_and_kept_only_as_a_hash(tmp_path):
    store = TokenStore(tmp_path / "tokens.json")
    record, token = store.create("laptop script", user="brian")
    assert token.startswith(f"orch_{record['id']}_") and "hash" not in record
    on_disk = (tmp_path / "tokens.json").read_text()
    assert token not in on_disk and token.split("_", 2)[2] not in on_disk
    assert stat.S_IMODE((tmp_path / "tokens.json").stat().st_mode) == 0o600
    checked = store.check(token)
    assert checked["name"] == "laptop script" and checked["last_used"] and "hash" not in checked
    assert store.check(token[:-1] + ("A" if token[-1] != "A" else "B")) is None
    assert store.check("orch_00000000_" + "x" * 43) is None and store.check("nonsense") is None
    with pytest.raises(TokenError, match="already"):
        store.create("laptop script")
    with pytest.raises(TokenError, match="Name the token"):
        store.create("")
    store.revoke(record["id"])
    assert store.check(token) is None and store.tokens() == []


def _app(tmp_path, **options):
    store = TokenStore(tmp_path / "tokens.json")
    app = create_app(FakeBackend(), tasks=_runner(tmp_path), tokens=store, **options)
    return app, store


@pytest.mark.usefixtures("harness")
def test_a_token_reaches_the_tasks_api_and_nothing_else(tmp_path):
    app, _ = _app(tmp_path, hosts=("orchestrator.lan",), user_header="Remote-User")
    browser = TestClient(app, base_url="http://orchestrator.lan")
    made = browser.post("/api/tokens", json={"name": "ci"}, headers={**CHANGE, "Remote-User": "brian"})
    assert made.status_code == 201 and made.json()["created_by"] == "brian"
    token = made.json()["token"]
    # From anywhere, by any name: no Host check, no X-Orchestrator header, no proxy's sign-in.
    api = TestClient(app, base_url="http://10.0.0.5:8700", headers={"Authorization": f"Bearer {token}"})
    task = api.post("/api/tasks", json={"repo": "me/proj", "prompt": "x", "slug": "t"})
    assert task.status_code == 202 and task.json()["created_by"] == "brian via ci"
    assert [t["slug"] for t in api.get("/api/tasks").json()["tasks"]] == ["t"]
    assert api.get("/api/tasks/t").status_code == 200
    for method, path in [("GET", "/api/sessions"), ("GET", "/api/info"), ("GET", "/"), ("GET", "/api/jobs"),
                         ("GET", "/api/tokens"), ("POST", "/api/tokens"), ("DELETE", f"/api/tokens/{made.json()['id']}")]:
        assert api.request(method, path).status_code == 403, path
    bad = TestClient(app, base_url="http://10.0.0.5:8700", headers={"Authorization": "Bearer orch_nope"})
    assert bad.get("/api/tasks").status_code == 401
    listed = browser.get("/api/tokens", headers={"Remote-User": "brian"}).json()
    assert [t["name"] for t in listed] == ["ci"] and "token" not in listed[0] and listed[0]["last_used"]
    assert browser.delete(f"/api/tokens/{made.json()['id']}", headers={**CHANGE, "Remote-User": "brian"}).status_code == 200
    assert api.get("/api/tasks").status_code == 401


@pytest.mark.usefixtures("harness")
def test_listening_beyond_this_machine_without_a_proxy_the_browser_is_this_machines(tmp_path):
    app, store = _app(tmp_path, local_browser=True)
    here = TestClient(app, base_url="http://127.0.0.1:8700", client=("127.0.0.1", 50000))
    assert here.get("/api/tasks").status_code == 200
    _, token = store.create("other machine")
    away = TestClient(app, base_url="http://192.168.1.20:8700", client=("192.168.1.30", 50000))
    refused = away.get("/api/tasks")
    assert refused.status_code == 401 and "API token" in refused.json()["error"]
    assert away.get("/api/tasks", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert json.loads(away.get("/").text)["error"]  # not the page either


FORGE = "https://forge.example.com/me/proj.git"


def _limited(tmp_path, runner=None, **limits):
    """The page's client, a limited token's client, the token's record and the task runner."""
    runner = runner or _runner(tmp_path)
    app = create_app(FakeBackend(), tasks=runner, tokens=TokenStore(tmp_path / "tokens.json"))
    page = TestClient(app, base_url="http://127.0.0.1:8700", headers=CHANGE)
    made = page.post("/api/tokens", json={"name": "agent", "limited": True, **limits})
    assert made.status_code == 201, made.text
    return page, TestClient(app, base_url="http://10.0.0.5:8700",
                            headers={"Authorization": f"Bearer {made.json()['token']}"}), made.json(), runner


@pytest.mark.usefixtures("harness")
def test_a_limited_token_creates_tasks_on_its_repos_alone(tmp_path):
    _, api, made, _ = _limited(tmp_path, repos=["me/proj", FORGE])
    assert made["limits"] == {"repos": ["https://github.com/me/proj.git", FORGE], "max_tasks": 1, "git_credential": ""}
    for slug, repo in [("a", "me/proj"), ("b", "https://github.com/Me/Proj"), ("c", FORGE.removesuffix(".git") + "/")]:
        assert api.post("/api/tasks", json={"repo": repo, "prompt": "x", "slug": slug}).status_code == 202, repo
    for repo in ("me/other", "you/proj", "https://forge.example.com/me/proj2.git", "https://evil.example.com/me/proj.git",
                 "https://github.com/me/x/../proj", "me/proj.git.git"):
        refused = api.post("/api/tasks", json={"repo": repo, "prompt": "x", "slug": "no"})
        assert refused.status_code == 400, repo
    assert {t["slug"] for t in api.get("/api/tasks").json()["tasks"]} == {"a", "b", "c"}


@pytest.mark.usefixtures("harness")
@pytest.mark.parametrize("key, value", [
    ("egress", "log"), ("allow", ["evil.example.com"]), ("git_credential", "OTHER_TOKEN"),
    ("reviewer_credential", "OTHER_TOKEN"), ("base_url", "https://evil.example.com"), ("mcp", ["x=https://evil"]),
    ("runner", "mine"), ("model_params", {"a": 1}), ("something_new", True)])
def test_a_limited_token_cannot_widen_its_task(tmp_path, key, value):
    _, api, _, runner = _limited(tmp_path, repos=["me/proj"])
    refused = api.post("/api/tasks", json={"repo": "me/proj", "prompt": "x", key: value})
    assert refused.status_code == 400 and f"can't set {key}" in refused.json()["error"]
    assert runner.tasks() == []


@pytest.mark.usefixtures("harness")
def test_a_limited_token_sees_and_changes_only_its_own_tasks(tmp_path):
    page, api, _, runner = _limited(tmp_path, repos=["me/proj"])
    other = page.post("/api/tokens", json={"name": "agent 2", "limited": True, "repos": ["me/proj"]}).json()["token"]
    assert page.post("/api/tasks", json={"repo": "me/proj", "prompt": "x", "slug": "page"}).status_code == 202
    assert api.post("/api/tasks", json={"repo": "me/proj", "prompt": "x", "slug": "mine"}).status_code == 202
    assert [t["slug"] for t in api.get("/api/tasks").json()["tasks"]] == ["mine"]
    assert {t["slug"] for t in page.get("/api/tasks").json()["tasks"]} == {"mine", "page"}
    assert api.get("/api/tasks/mine").status_code == 200
    # Another's task and one that isn't there look the same.
    for method, path in [("GET", ""), ("GET", "/refusals"), ("POST", "/continue"), ("POST", "/notes"),
                         ("POST", "/cancel")]:
        for slug in ("page", "none"):
            got = api.request(method, f"/api/tasks/{slug}{path}", json={} if method == "POST" else None)
            assert (got.status_code, got.json()["error"]) == (404, f"No task named '{slug}' made with this token."), path
    api.headers["Authorization"] = f"Bearer {other}"
    assert api.get("/api/tasks").json()["tasks"] == [] and api.get("/api/tasks/mine").status_code == 404
    assert runner.task("page")["state"] != "cancelled"


@pytest.mark.usefixtures("harness")
def test_a_limited_token_reaches_no_other_route_even_for_its_own_task(tmp_path):
    page, api, made, _ = _limited(tmp_path, repos=["me/proj"])
    api.post("/api/tasks", json={"repo": "me/proj", "prompt": "x", "slug": "mine"})
    reached = {("GET", "/api/tasks"), ("POST", "/api/tasks"), ("GET", "/version"), ("GET", "/api/tasks/{slug}"),
               ("GET", "/api/tasks/{slug}/refusals"), ("POST", "/api/tasks/{slug}/continue"),
               ("POST", "/api/tasks/{slug}/notes"), ("POST", "/api/tasks/{slug}/cancel")}
    tried = 0
    for route in page.app.routes:  # every route there is, so one added later is tried too
        for method in getattr(route, "methods", None) or ():
            if (method, route.path) in reached or not route.path.startswith("/api/"):
                continue
            tried += 1
            got = api.request(method, re.sub(r"\{\w+\}", "mine", route.path), json={})
            assert got.status_code == 403, (method, route.path)
    assert tried > 20
    assert api.delete(f"/api/tokens/{made['id']}").status_code == 403


def test_a_limited_token_reaches_the_version(tmp_path):
    _, api, _, _ = _limited(tmp_path)
    assert api.get("/version").status_code == 200


def test_a_limited_tokens_tasks_wait_for_each_other_and_not_for_others(tmp_path, harness):  # noqa: F811
    page, api, _, runner = _limited(tmp_path, _runner(tmp_path, limit=3), repos=["me/proj"])
    for slug in ("one", "two"):
        api.post("/api/tasks", json={"repo": "me/proj", "prompt": "x", "slug": slug})
    page.post("/api/tasks", json={"repo": "me/proj", "prompt": "x", "slug": "page"})
    assert set(runner.running) == {"one", "page"}
    assert api.get("/api/tasks/two").json()["wait"] == "its token: agent runs 1 at a time, and one is running"
    harness.started[0][1].finish(0, state="paused", said={"summary": "half"})
    _settled(runner, "two", "running")
    # Continuing the first waits as well: the limit is on what runs, not on what is created.
    assert api.post("/api/tasks/one/continue", json={"message": "go on"}).json()["state"] == "queued"


def test_a_limited_tokens_question_gets_no_forges_token(tmp_path, harness, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GH_TOKEN", "github-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    page, api, _, _ = _limited(tmp_path, _runner(tmp_path, limit=2))
    assert api.post("/api/tasks", json={"prompt": "What is in you/private?", "slug": "q"}).status_code == 202
    assert page.post("/api/tasks", json={"prompt": "What changed?", "slug": "p"}).status_code == 202
    limited, full = harness.started[0][1].env, harness.started[1][1].env
    assert "GH_TOKEN" not in limited and limited["ANTHROPIC_API_KEY"] == "model-key"
    assert full["GH_TOKEN"] == "github-secret"
    assert "questions only" in api.post("/api/tasks", json={"repo": "me/proj", "prompt": "x"}).json()["error"]


def test_a_limited_tokens_git_credential_is_its_tasks(tmp_path, harness, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GH_TOKEN", "github-wide")
    monkeypatch.setenv("PROJ_A_TOKEN", "proj-a-only")
    _, api, _, _ = _limited(tmp_path, repos=["me/proj"], git_credential="PROJ_A_TOKEN")
    assert api.post("/api/tasks", json={"repo": "me/proj", "prompt": "x"}).json()["git_credential"] == "PROJ_A_TOKEN"
    env = harness.started[0][1].env
    assert env["HARNESS_GIT_TOKEN"] == "proj-a-only" and "GH_TOKEN" not in env


@pytest.mark.parametrize("raw, error", [
    ({"repos": ["me/proj"]}, "limited"), ({"max_tasks": 2}, "limited"), ({"limited": "true"}, "true or false"), ({"limited": 1}, "true or false"),
    ({"limited": True, "repos": ["nonsense"]}, "not a repo"), ({"limited": True, "repos": "me/proj"}, "a list"),
    ({"limited": True, "max_tasks": 0}, "1 to 20"), ({"limited": True, "max_tasks": True}, "1 to 20"),
    ({"limited": True, "git_credential": "lower"}, "credential's name")])
def test_limits_that_make_no_sense_make_no_token(tmp_path, raw, error):
    store = TokenStore(tmp_path / "tokens.json")
    page = TestClient(create_app(FakeBackend(), tokens=store), base_url="http://127.0.0.1:8700", headers=CHANGE)
    refused = page.post("/api/tokens", json={"name": "agent", **raw})
    assert refused.status_code == 400 and error in refused.json()["error"]
    assert store.tokens() == []
