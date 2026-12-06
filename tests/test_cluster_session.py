"""`harness session` on agent-sandbox: claim or resume, register with the shared
gateway (inbound names included), serve the UI, route to it, suspend, delete.

A fake kubectl keeps the cluster's claims, sandboxes and routes in a JSON file;
what would run in the pod is stubbed, except in the test of `_exec` itself,
which runs its script here.
"""

import json
import subprocess
import sys
import textwrap
from dataclasses import dataclass

import pytest

from harness import cluster_session
from harness.config import HarnessConfig
from harness.exec_target import KubectlTarget
from harness.gateway_control import Gateway
from harness.session import SessionError

FAKE_KUBECTL = textwrap.dedent('''\
    #!{python}
    """kubectl, as much of it as cluster_session uses, over a JSON file."""
    import json, sys
    path = {state!r}
    args = sys.argv[1:]
    with open(path) as f:
        state = json.load(f)
    state["calls"].append(args)
    while args and args[0] in ("-n", "--context"):
        args = args[2:]
    verb = args[0]

    def save():
        with open(path, "w") as f:
            json.dump(state, f)

    def get(kind, name):
        return state.setdefault(kind, {{}}).get(name)

    if verb == "get" and args[1] in ("sandboxclaim", "sandbox", "configmap"):
        found = get(args[1], args[2])
        print(json.dumps(found) if found else "")
    elif verb == "get" and args[1] == "sandboxclaims":
        print(json.dumps({{"items": list(state.get("sandboxclaim", {{}}).values())}}))
    elif verb == "get" and args[1] == "configmaps":
        print(json.dumps({{"items": list(state.get("configmap", {{}}).values())}}))
    elif verb == "get" and args[1] == "sandboxes":
        print(json.dumps({{"items": list(state.get("sandbox", {{}}).values())}}))
    elif verb == "get" and args[1] == "pod":
        state["pods"] = state.get("pods", 0)
        pod = {{"metadata": {{}}, "status": {{"podIP": "10.246.0.%d" % (10 + state["pods"]),
                                         "conditions": [{{"type": "Ready", "status": "True"}}]}}}}
        if state.get("terminating"):  # a suspended pod, in its grace period
            pod["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
        print(json.dumps(pod))
    elif verb == "get" and args[1] == "securitypolicies":
        print(json.dumps({{"items": list(state.get("securitypolicy", {{}}).values())}}))
    elif verb == "create" and (thing := json.loads(sys.stdin.read()))["kind"] == "Secret":
        if thing["metadata"]["name"] in state.setdefault("secret", {{}}):
            sys.exit("Error from server (AlreadyExists)")
        state["secret"][thing["metadata"]["name"]] = thing
    elif verb == "create":
        claim = thing
        name = claim["metadata"]["name"]
        claim["metadata"]["uid"] = "uid-" + name
        claim["status"] = {{"sandbox": {{"name": "pool-abc12"}}}}
        state.setdefault("sandboxclaim", {{}})[name] = claim
        state.setdefault("sandbox", {{}})["pool-abc12"] = {{"metadata": {{"name": "pool-abc12"}}, "spec": {{}}}}
        print(json.dumps(claim))
    elif verb == "patch":
        mode = json.loads(args[args.index("-p") + 1])["spec"]["operatingMode"]
        get("sandbox", args[2])["spec"]["operatingMode"] = mode
        if mode == "Running":
            state["pods"] = state.get("pods", 0) + 1  # a new pod, at a new address
        else:
            state["terminating"] = True
    elif verb == "wait":
        if "--for=delete" in args:
            state["terminating"] = False
    elif verb == "apply":
        thing = json.loads(sys.stdin.read())
        state.setdefault(thing["kind"].lower(), {{}})[thing["metadata"]["name"]] = thing
    elif verb == "delete":
        claim = state.get("sandboxclaim", {{}}).pop(args[2], None)
        if claim:  # the routes and the record are the claim's
            for kind in ("httproute", "configmap", "secret", "httproutefilter"):
                state[kind] = {{k: r for k, r in state.get(kind, {{}}).items()
                               if r["metadata"]["ownerReferences"][0]["name"] != args[2]}}
    else:
        sys.exit("fake kubectl: " + " ".join(args))
    save()
''')


@dataclass
class Cluster:
    path: object

    @property
    def state(self) -> dict:
        return json.loads(self.path.read_text())


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    state = tmp_path / "cluster.json"
    state.write_text(json.dumps({"calls": []}))
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(FAKE_KUBECTL.format(python=sys.executable, state=str(state)))
    kubectl.chmod(0o755)
    monkeypatch.setenv("HARNESS_GATEWAY_TOKEN", "t" * 32)
    return Cluster(state), str(kubectl)


@pytest.fixture
def pod(monkeypatch):
    """What runs in the pod: recorded, and answered as a working sandbox would."""
    ran: list[dict] = []
    registered: list[tuple[str, dict]] = []
    unregistered: list[str] = []
    sessions: list[dict] = []  # opencode's, kept in its home on the workspace

    def fake_exec(target, argv, *, env=None, detach=False, workdir="/workspace"):
        ran.append({"argv": argv, "env": env or {}, "detach": detach, "workdir": workdir})
        out = ""
        if len(argv) > 2 and "/command/login" in argv[2]:  # zellij's web login, as _terminal_cookie makes it
            assert env["ZELLIJ_TOKEN"] == "token-1" and "token-1" not in argv[2]
            out = "HTTP/1.1 200 OK\r\nset-cookie: session_token=zj-cookie-1; HttpOnly; Path=/\r\n\r\n{}"
        elif len(argv) > 2 and "curl" in argv[2]:  # opencode's API, as _opencode_api calls it
            method, path = argv[3], argv[4]
            if method == "POST":
                sessions.append({"id": f"ses_{len(sessions) + 1}", "directory": path.split("directory=")[1],
                                 "time": {"updated": len(sessions)}, **json.loads(env["BODY"])})
                out = json.dumps(sessions[-1])
            else:
                out = json.dumps(sessions)
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(cluster_session, "_exec", fake_exec)
    monkeypatch.setattr(cluster_session, "_wait_for", lambda target, port, timeout=60: True)
    monkeypatch.setattr(cluster_session, "terminal_in", lambda run, agent="opencode": "token-1")
    monkeypatch.setattr(KubectlTarget, "missing_commands", lambda self, needed: [])
    monkeypatch.setattr(KubectlTarget, "run_shell", lambda self, command, **kw: subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr(Gateway, "register", lambda self, name, body: registered.append((name, body)) or {})
    monkeypatch.setattr(Gateway, "unregister", lambda self, name: unregistered.append(name) or [])
    monkeypatch.setattr("harness.containers.approved", lambda cfg: [])
    return ran, registered, unregistered


def _cfg(tmp_path, kubectl, **settings) -> HarnessConfig:
    return HarnessConfig(**{
        "target": "agent-sandbox", "pool": "coding-agent", "namespace": "agent-sandbox-system", "kubectl": kubectl,
        "gateway_control": "http://gw:8081", "session_domain": "internal.example.com",
        "session_route_parent": "network/envoy-internal/https", "state_dir": str(tmp_path / "state"),
        "provider": "llamacpp", "base_url": "http://192.0.2.11:8080", "model_id": "qwen", "egress": "allowlist",
        **settings,
    })


def test_a_session_is_claimed_registered_served_and_routed(tmp_path, cluster, pod):
    state, kubectl = cluster
    ran, registered, _ = pod
    out = cluster_session.start(_cfg(tmp_path, kubectl), "demo", terminal=True)

    claim = state.state["sandboxclaim"]["session-demo"]
    assert claim["spec"] == {"warmPoolRef": {"name": "coding-agent"}}  # no deadline: it lasts until removed
    assert claim["metadata"]["labels"]["burst-harness/session"] == "demo"

    name, body = registered[-1]
    assert name == "session-demo" and body["address"] == "10.246.0.10" and body["ttl"] == 0
    assert body["inbound"] == {"session-demo.internal.example.com": 4096, "session-demo-term.internal.example.com": 8083}
    assert "192.0.2.11:8080" in body["allow"]  # the model, from the sandbox
    assert "models.opencode.ai" in body["allow"]  # opencode's catalog of models

    serve = next(r for r in ran if r["detach"] and "opencode web" in r["argv"][-1])
    assert serve["env"]["OPENCODE_SERVER_PASSWORD"] and serve["env"]["OPENCODE_SERVER_PASSWORD"] not in serve["argv"][-1]

    routes = state.state["httproute"]
    assert sorted(routes) == ["session-demo", "session-demo-term"]
    route = routes["session-demo"]
    assert route["spec"]["hostnames"] == ["session-demo.internal.example.com"]
    assert route["spec"]["parentRefs"][0] == {"group": "gateway.networking.k8s.io", "kind": "Gateway",
                                              "name": "envoy-internal", "namespace": "network", "sectionName": "https"}
    assert route["spec"]["rules"][0]["backendRefs"] == [{"name": "burst-gateway", "port": 8080}]
    assert route["metadata"]["ownerReferences"][0] == {"apiVersion": "extensions.agents.x-k8s.io/v1beta1",
                                                       "kind": "SandboxClaim", "name": "session-demo",
                                                       "uid": "uid-session-demo"}
    # The UI opens on an opencode session in the workspace, created for it.
    created = next(r for r in ran if r["argv"][3:4] == ("POST",))
    assert created["argv"][4] == "/session?directory=/workspace" and json.loads(created["env"]["BODY"]) == {"title": "demo"}
    assert created["env"]["OPENCODE_SERVER_PASSWORD"] not in " ".join(created["argv"])
    assert "is up" in out and "https://session-demo.internal.example.com/L3dvcmtzcGFjZQ/session/ses_1" in out
    assert "token-1" in out
    assert "https://session-demo-term.internal.example.com/shell" in out


def test_stop_suspends_and_start_resumes_at_a_new_address(tmp_path, cluster, pod):
    state, kubectl = cluster
    ran, registered, unregistered = pod
    cfg = _cfg(tmp_path, kubectl)
    cluster_session.start(cfg, "demo")
    password = cluster_session.load_record(cfg, "demo")["password"]

    assert "workspace is kept" in cluster_session.stop(cfg, "demo")
    assert not state.state.get("terminating")  # stop waited for the pod to go
    assert unregistered == ["session-demo"]
    assert state.state["sandbox"]["pool-abc12"]["spec"]["operatingMode"] == "Suspended"
    assert cluster_session.list_sessions(cfg)[0]["status"] == "stopped"

    out = cluster_session.start(cfg, "demo")
    assert "is resumed" in out and password in out  # the same password
    assert "is running" in cluster_session.start(cfg, "demo")  # started again while running
    assert "/session/ses_1" in out  # and the same opencode session
    assert sum(1 for r in ran if r["argv"][3:4] == ("POST",)) == 1
    assert state.state["sandbox"]["pool-abc12"]["spec"]["operatingMode"] == "Running"
    assert registered[-1][1]["address"] == "10.246.0.11"
    assert len(state.state["sandboxclaim"]) == 1
    assert cluster_session.list_sessions(cfg) == [{"name": "demo", "status": "running", "agent": "opencode",
                                                   "ui": "https://session-demo.internal.example.com/L3dvcmtzcGFjZQ/"
                                                         "session/ses_1", "repo": "-"}]


def test_rm_deletes_the_claim_and_its_routes(tmp_path, cluster, pod):
    state, kubectl = cluster
    cfg = _cfg(tmp_path, kubectl)
    cluster_session.start(cfg, "demo")
    assert "deleted" in cluster_session.remove(cfg, "demo")
    assert state.state["sandboxclaim"] == {} and state.state["httproute"] == {}
    assert state.state["configmap"] == {}  # the record went with the claim


def test_claude_code_is_its_terminal_and_a_lifetime_is_a_deadline(tmp_path, cluster, pod):
    state, kubectl = cluster
    ran, registered, _ = pod
    out = cluster_session.start(_cfg(tmp_path, kubectl), "cc", agent="claude-code", lifetime="2h")
    assert registered[-1][1]["inbound"] == {"session-cc.internal.example.com": 8083}
    assert "models.opencode.ai" not in registered[-1][1]["allow"]
    assert not any("curl" in r["argv"][-1] for r in ran if len(r["argv"]) > 2)
    assert 7000 < registered[-1][1]["ttl"] <= 7200
    lifecycle = state.state["sandboxclaim"]["session-cc"]["spec"]["lifecycle"]
    assert lifecycle["shutdownPolicy"] == "Delete" and lifecycle["shutdownTime"].endswith("Z")
    assert any(r["argv"] == ("burst-sandbox-init",) for r in ran)
    assert "Claude Code, in a terminal" in out and "https://session-cc.internal.example.com/claude" in out


def test_what_a_cluster_session_cannot_do_is_refused_before_claiming(tmp_path, cluster, pod):
    state, kubectl = cluster
    for options, match in [({"port": 8080}, "--port"), ({"bind": "0.0.0.0"}, "--bind")]:
        with pytest.raises(SessionError, match=match):
            cluster_session.start(_cfg(tmp_path, kubectl), "demo", **options)
    with pytest.raises(SessionError, match="--root"):
        cluster_session.start(_cfg(tmp_path, kubectl, container_root=True), "demo")
    with pytest.raises(SessionError, match="session_domain"):
        cluster_session.start(_cfg(tmp_path, kubectl, session_domain=""), "demo")
    with pytest.raises(SessionError, match="lowercase"):
        cluster_session.start(_cfg(tmp_path, kubectl), "Demo")
    assert "sandboxclaim" not in state.state


class LocalPod(KubectlTarget):
    """A KubectlTarget whose commands run here: for testing what `_exec` sends."""

    def exec_prefix(self, *, stdin=False, tty=False):
        return []


def test_exec_passes_variables_on_stdin_never_on_the_command_line(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster_session, "HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    target = LocalPod(repo=str(work), pod="p")
    secret = "s3cr=t with spaces\nand a newline"
    proc = cluster_session._exec(target, ("sh", "-c", 'printf "%s|%s|%s" "$PASSWORD" "$HOME" "$PWD"'),
                                 env={"PASSWORD": secret}, workdir=str(work))
    assert proc.returncode == 0
    assert proc.stdout == f"{secret}|{tmp_path / 'home'}|{work}"
    assert (tmp_path / "home").is_dir()

    proc = cluster_session._exec(target, ("sh", "-c", f'sleep 0.2; echo done > {tmp_path}/flag'), detach=True,
                                 workdir=str(work))
    assert proc.returncode == 0 and not (tmp_path / "flag").exists()  # it returned without waiting


def test_opencode_api_runs_curl_in_the_pod_with_the_password_on_stdin(tmp_path, monkeypatch):
    """What `_opencode_api` sends, through `_exec`, to a server standing in for opencode's."""
    import base64
    import http.server
    import threading

    seen: list[dict] = []

    class Opencode(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen.append({"method": self.command, "path": self.path, "auth": self.headers.get("Authorization"),
                         "body": self.rfile.read(length).decode() if length else None})
            data = json.dumps({"id": "ses_9"} if self.command == "POST" else []).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Opencode)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(cluster_session, "UI_PORT", server.server_address[1])
    monkeypatch.setattr(cluster_session, "HOME", str(tmp_path / "home"))
    try:
        api = cluster_session._opencode_api(LocalPod(repo=str(tmp_path), pod="p"), "pw-123")
        assert cluster_session.open_in(api, "/workspace/repo", "demo", notes := []) == \
            "L3dvcmtzcGFjZS9yZXBv/session/ses_9" and notes == []
    finally:
        server.shutdown()
    auth = "Basic " + base64.b64encode(b"opencode:pw-123").decode()
    assert seen == [
        {"method": "GET", "path": "/session?directory=/workspace/repo&roots=true", "auth": auth, "body": None},
        {"method": "POST", "path": "/session?directory=/workspace/repo", "auth": auth, "body": '{"title": "demo"}'},
    ]


def test_an_opencode_that_will_not_answer_leaves_a_note_not_a_failure(tmp_path, cluster, pod, monkeypatch):
    _, kubectl = cluster
    answering = cluster_session._exec

    def refusing(target, argv, **kw):
        if len(argv) > 2 and "curl" in argv[2]:
            return subprocess.CompletedProcess(argv, 22, "", "curl: (22) The requested URL returned error: 500")
        return answering(target, argv, **kw)

    monkeypatch.setattr(cluster_session, "_exec", refusing)
    out = cluster_session.start(_cfg(tmp_path, kubectl), "demo")
    assert "Could not open an opencode session in /workspace (curl: (22)" in out
    assert "https://session-demo.internal.example.com/\n" in out + "\n"


def test_start_waits_for_a_pod_still_going_rather_than_using_it(tmp_path, cluster, pod):
    """The Sandbox says Ready while its suspended pod is in its grace period: a start
    then must not register, or serve on, the pod that is going."""
    state, kubectl = cluster
    _, registered, _ = pod
    cfg = _cfg(tmp_path, kubectl)
    cluster_session.start(cfg, "demo")
    cluster_session._set_mode(cfg, "pool-abc12", "Suspended")  # a stop that has not finished
    assert state.state["terminating"]

    cluster_session.start(cfg, "demo")
    calls = state.state["calls"]
    waited = next(i for i, call in enumerate(calls) if "--for=delete" in call)
    resumed = next(i for i, call in enumerate(calls) if "patch" in call and "Running" in call[-1])
    assert waited < resumed
    assert registered[-1][1]["address"] == "10.246.0.11"


def test_idle_is_registered_and_kept_for_the_next_start(tmp_path, cluster, pod):
    _, kubectl = cluster
    _, registered, _ = pod
    cfg = _cfg(tmp_path, kubectl)
    out = cluster_session.start(cfg, "demo", idle="2h")
    assert registered[-1][1]["idle"] == 7200 and "suspended: after 7200s" in out
    cluster_session.start(cfg, "demo")  # as last started
    assert registered[-1][1]["idle"] == 7200
    cluster_session.start(cfg, "demo", idle="0")  # 0: never
    assert "idle" not in registered[-1][1]


def test_reap_suspends_the_sessions_idle_for_too_long_and_nothing_else(tmp_path, cluster, pod, monkeypatch):
    state, kubectl = cluster
    _, _, unregistered = pod
    cfg = _cfg(tmp_path, kubectl)
    cluster_session.start(cfg, "demo", idle="1h")
    listing = [
        {"name": "session-demo", "active": 1000.0, "idle": 3600},  # quiet for 3601s
        {"name": "session-busy", "active": 4000.0, "idle": 3600},  # not long enough
        {"name": "session-forever", "active": 0.0, "idle": None},  # no --idle
        {"name": "burst-job-1", "active": 0.0, "idle": 60},  # not a session
    ]
    monkeypatch.setattr(Gateway, "sandboxes", lambda self: listing)
    out = cluster_session.reap(cfg, now=4601.0)
    assert "Stopped session demo" in out and "idle 3601s, --idle 3600s" in out
    assert unregistered == ["session-demo"]
    assert state.state["sandbox"]["pool-abc12"]["spec"]["operatingMode"] == "Suspended"

    listing[0]["active"] = 4600.0
    assert cluster_session.reap(cfg, now=4601.0) == "No session has been idle too long."


def test_reap_leaves_a_claim_that_is_not_a_session_of_that_name(tmp_path, cluster, pod, monkeypatch):
    state, kubectl = cluster
    _, _, unregistered = pod
    cfg = _cfg(tmp_path, kubectl)
    cluster_session.start(cfg, "demo")
    data = state.state
    data["sandboxclaim"]["session-demo"]["metadata"]["labels"] = {}  # someone else's claim
    state.path.write_text(json.dumps(data))
    monkeypatch.setattr(Gateway, "sandboxes", lambda self: [{"name": "session-demo", "active": 0.0, "idle": 60}])
    assert cluster_session.reap(cfg, now=1000.0) == "No session has been idle too long." and unregistered == []


def test_routes_carry_the_annotations_set_for_them(tmp_path, cluster, pod):
    state, kubectl = cluster
    cfg = _cfg(tmp_path, kubectl, session_route_annotations=("gatus.home-operations.com/enabled=false",))
    cluster_session.start(cfg, "demo", terminal=True)
    for route in state.state["httproute"].values():
        assert route["metadata"]["annotations"] == {"gatus.home-operations.com/enabled": "false"}


def test_routes_have_no_annotations_unless_set(tmp_path, cluster, pod):
    state, kubectl = cluster
    cluster_session.start(_cfg(tmp_path, kubectl), "demo")
    assert all("annotations" not in route["metadata"] for route in state.state["httproute"].values())


@pytest.mark.parametrize("annotations", [("no-equals",), ("=false",), ("a=1", "a=2")])
def test_malformed_route_annotations_are_refused(tmp_path, annotations):
    cfg = _cfg(tmp_path, "kubectl", session_route_annotations=annotations)
    with pytest.raises(SessionError, match="session_route_annotations"):
        cluster_session.route_manifests(cfg, "demo", {"name": "session-demo", "uid": "u"}, {"session-demo.x": 4096})


def test_a_root_session_is_claimed_from_the_root_pool(tmp_path, cluster, pod):
    state, kubectl = cluster
    cluster_session.start(_cfg(tmp_path, kubectl, container_root=True, root_pool="coding-agent-root"), "demo")
    assert state.state["sandboxclaim"]["session-demo"]["spec"] == {"warmPoolRef": {"name": "coding-agent-root"}}
    assert cluster_session.load_record(_cfg(tmp_path, kubectl), "demo")["root"] is True


def test_a_session_is_started_again_as_it_was_created(tmp_path, cluster, pod):
    _, kubectl = cluster
    plain, root = _cfg(tmp_path, kubectl, root_pool="coding-agent-root"), \
        _cfg(tmp_path, kubectl, container_root=True, root_pool="coding-agent-root")
    cluster_session.start(plain, "demo")
    with pytest.raises(SessionError, match="created without --root"):
        cluster_session.start(root, "demo")
    cluster_session.start(root, "rooted")
    with pytest.raises(SessionError, match=r"created with --root \(from pool coding-agent-root\)"):
        cluster_session.start(plain, "rooted")
    cluster_session.start(root, "rooted")  # the same way is fine


def test_a_sessions_record_is_a_configmap_owned_by_its_claim(tmp_path, cluster, pod):
    state, kubectl = cluster
    cfg = _cfg(tmp_path, kubectl)
    cluster_session.start(cfg, "demo", idle="1h")
    configmap = state.state["configmap"]["session-demo"]
    assert configmap["metadata"]["ownerReferences"][0] == {"apiVersion": "extensions.agents.x-k8s.io/v1beta1",
                                                        "kind": "SandboxClaim", "name": "session-demo",
                                                        "uid": "uid-session-demo"}
    assert configmap["metadata"]["labels"]["burst-harness/session"] == "demo"
    assert "secret" not in state.state  # reading records is not reading the namespace's Secrets
    record = json.loads(configmap["data"]["record"])
    assert record["idle"] == 3600 and record["password"]
    assert not (tmp_path / "state" / "sessions").exists() or not list((tmp_path / "state" / "sessions").iterdir())
    apply = next(c for c in state.state["calls"] if "apply" in c and "--server-side" in c)
    assert "--force-conflicts" in apply  # no last-applied annotation holding the password

    # Another driver, with nothing of its own, sees the same session.
    other = _cfg(tmp_path / "elsewhere", kubectl)
    assert cluster_session.load_record(other, "demo") == record
    assert cluster_session.list_sessions(other)[0]["ui"].startswith("https://session-demo.internal.example.com/")


def test_a_session_from_before_cluster_records_is_read_from_its_file_and_moved(tmp_path, cluster, pod):
    from harness import session

    state, kubectl = cluster
    cfg = _cfg(tmp_path, kubectl)
    cluster_session.start(cfg, "demo")
    record = cluster_session.load_record(cfg, "demo")
    state.path.write_text(json.dumps({**state.state, "configmap": {}}))  # as it was before
    session.save_record(cfg, "demo", record)
    assert cluster_session.load_record(cfg, "demo")["password"] == record["password"]
    cluster_session.start(cfg, "demo")
    assert cluster_session.load_record(cfg, "demo")["password"] == record["password"]  # kept
    assert "session-demo" in state.state["configmap"] and not session.record_path(cfg, "demo").exists()


def test_an_entry_is_added_to_a_sessions_own_allowlist(tmp_path, cluster, pod):
    cfg = _cfg(tmp_path, kubectl := cluster[1])
    cluster_session.start(cfg, "demo")
    assert cluster_session.add_allow(cfg, "demo", "pypi.org") is True
    assert cluster_session.add_allow(cfg, "demo", "pypi.org") is False
    assert cluster_session.load_record(cfg, "demo")["allow"] == ["pypi.org"]
    with pytest.raises(SessionError, match="No session named nope"):
        cluster_session.add_allow(_cfg(tmp_path, kubectl), "nope", "x.com")


SIGN_IN_POLICY = {"metadata": {"name": "burst-sessions"}, "spec": {
    "targetSelectors": [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute",
                         "matchLabels": {"app.kubernetes.io/managed-by": "burst-harness"}}],
    "oidc": {"provider": {"issuer": "https://auth.example.com/application/o/burst-sessions/"}}}}


def _policies(state, *policies):
    state.path.write_text(json.dumps({**state.state, "securitypolicy": {p["metadata"]["name"]: p for p in policies}}))


@pytest.mark.parametrize("policies", [
    (),
    ({**SIGN_IN_POLICY, "spec": {**SIGN_IN_POLICY["spec"], "oidc": None, "cors": {"allowOrigins": ["*"]}}},),
    ({**SIGN_IN_POLICY, "spec": {**SIGN_IN_POLICY["spec"], "targetSelectors": [
        {"kind": "HTTPRoute", "matchLabels": {"app.kubernetes.io/name": "grocy"}}]}},),
    ({**SIGN_IN_POLICY, "spec": {**SIGN_IN_POLICY["spec"], "targetSelectors": [{"kind": "HTTPRoute"}]}},),
], ids=["none", "no-sign-in", "other-routes", "no-labels"])
def test_sign_in_is_refused_before_claiming_without_a_policy_that_signs_people_in(tmp_path, cluster, pod, policies):
    state, kubectl = cluster
    _policies(state, *policies)
    with pytest.raises(SessionError, match="no SecurityPolicy in agent-sandbox-system signs people in"):
        cluster_session.start(_cfg(tmp_path, kubectl, session_sign_in=True), "demo", terminal=True)
    assert "sandboxclaim" not in state.state


def test_signed_in_sessions_have_envoy_add_each_uis_own_login(tmp_path, cluster, pod):
    import base64

    state, kubectl = cluster
    _policies(state, SIGN_IN_POLICY)
    out = cluster_session.start(_cfg(tmp_path, kubectl, session_sign_in=True), "demo", terminal=True)
    record = cluster_session.load_record(_cfg(tmp_path, kubectl), "demo")
    assert record["sign_in"] is True

    filters, secrets = state.state["httproutefilter"], state.state["secret"]
    assert sorted(filters) == ["session-demo", "session-demo-term"]
    for route, header in (("session-demo", "Authorization"), ("session-demo-term", "Cookie")):
        injection = filters[route]["spec"]["credentialInjection"]
        assert injection["header"] == header and injection["overwrite"] is True
        secret = secrets[injection["credential"]["valueRef"]["name"]]
        assert secret["metadata"]["ownerReferences"][0]["name"] == "session-demo"  # goes with the claim
        assert state.state["httproute"][route]["spec"]["rules"][0]["filters"] == [{"type": "ExtensionRef", "extensionRef": {
            "group": "gateway.envoyproxy.io", "kind": "HTTPRouteFilter", "name": route}}]
    ui = secrets[filters["session-demo"]["spec"]["credentialInjection"]["credential"]["valueRef"]["name"]]
    assert ui["stringData"]["credential"] == "Basic " + base64.b64encode(f"opencode:{record['password']}".encode()).decode()
    term = secrets[filters["session-demo-term"]["spec"]["credentialInjection"]["credential"]["valueRef"]["name"]]
    assert term["stringData"]["credential"] == "session_token=zj-cookie-1"

    # Created on stdin, never on a command line; and nothing to show the user.
    assert not any(record["password"] in " ".join(call) for call in state.state["calls"])
    assert record["password"] not in out and "token-1" not in out and "no password or token needed" in out

    # Each start has new credentials (Secrets are never read or changed), named for it.
    cluster_session.start(_cfg(tmp_path, kubectl, session_sign_in=True), "demo")
    assert len(state.state["secret"]) == 4
    cluster_session.remove(_cfg(tmp_path, kubectl), "demo")
    assert not state.state["secret"] and not state.state["httproutefilter"]


def test_a_signed_in_claude_code_session_has_its_terminals_cookie_added(tmp_path, cluster, pod):
    state, kubectl = cluster
    _policies(state, SIGN_IN_POLICY)
    out = cluster_session.start(_cfg(tmp_path, kubectl, session_sign_in=True), "demo", agent="claude-code")
    (only,) = state.state["httproutefilter"].values()
    assert only["metadata"]["name"] == "session-demo" and only["spec"]["credentialInjection"]["header"] == "Cookie"
    assert "token-1" not in out


def test_routes_have_no_filters_without_sign_in(tmp_path, cluster, pod):
    state, kubectl = cluster
    cluster_session.start(_cfg(tmp_path, kubectl), "demo", terminal=True)
    assert all("filters" not in r["spec"]["rules"][0] for r in state.state["httproute"].values())
    assert "secret" not in state.state and "httproutefilter" not in state.state
    assert not any("securitypolicies" in call for call in state.state["calls"])


def test_a_terminal_login_that_fails_says_so(tmp_path, cluster, pod, monkeypatch):
    state, kubectl = cluster
    _policies(state, SIGN_IN_POLICY)
    monkeypatch.setattr(cluster_session, "_exec", lambda target, argv, **kw: subprocess.CompletedProcess(
        argv, 0, "HTTP/1.1 401 Unauthorized\r\n\r\n" if "/command/login" in argv[-1] else "[]", ""))
    with pytest.raises(SessionError, match="Could not log in to the terminal for the browser: HTTP/1.1 401"):
        cluster_session.start(_cfg(tmp_path, kubectl, session_sign_in=True), "demo", terminal=True)


def test_codex_session_routes_only_its_terminal(tmp_path, cluster, pod, monkeypatch):
    _, kubectl = cluster
    ran, registered, _ = pod
    started = []
    monkeypatch.setattr(cluster_session, "terminal_in", lambda run, *, agent: started.append(agent) or "token-1")
    cfg = _cfg(tmp_path, kubectl, model_id="")
    out = cluster_session.start(cfg, "codex", agent="codex")
    assert started == ["codex"]
    assert "https://session-codex.internal.example.com/codex" in out
    assert "codex login --device-auth" in out
    body = registered[-1][1]
    assert body["inbound"] == {"session-codex.internal.example.com": 8083}
    assert "auth.openai.com" in body["allow"] and "chatgpt.com" in body["allow"]
    assert not any(call["detach"] for call in ran)  # only the terminal launcher starts a UI
