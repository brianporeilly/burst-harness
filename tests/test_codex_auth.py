"""A ChatGPT subscription login for Codex tasks and jobs, without an API key."""

import base64
import copy
from dataclasses import replace
import json
import stat
import threading
import time
from urllib.parse import parse_qs

import pytest

from harness import cli, codex_auth
from harness.codex import CodexProcess, mcp_config, model_label, named_model
from harness.config import HarnessConfig

from .test_cli import _args


def _jwt(payload):
    def part(value):
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(payload)}.signature"


ID_TOKEN = _jwt({
    "email": "user@example.com",
    "https://api.openai.com/auth": {
        "chatgpt_account_id": "account-1",
        "chatgpt_plan_type": "plus",
    },
})
AUTH = {
    "auth_mode": "chatgpt",
    "tokens": {
        "id_token": ID_TOKEN,
        "access_token": "access-one",
        "refresh_token": "refresh-one",
        "account_id": "account-1",
    },
    "last_refresh": "2026-01-01T00:00:00Z",
}


def config(tmp_path, auth="auto"):
    return HarnessConfig(state_dir=str(tmp_path / "state"), codex_auth=auth)


def test_an_api_key_or_a_saved_subscription_can_authenticate(tmp_path):
    cfg = config(tmp_path)
    assert codex_auth.mode(cfg, "") == "none"
    assert codex_auth.mode(cfg, "key") == "api-key"

    codex_auth.save(cfg, AUTH)
    assert codex_auth.mode(cfg, "") == "chatgpt"
    assert codex_auth.mode(cfg, "key") == "api-key"  # auto keeps the existing API-key path
    assert codex_auth.mode(config(tmp_path, "chatgpt"), "key") == "chatgpt"
    assert codex_auth.has_login(cfg)
    missing = HarnessConfig(state_dir=str(tmp_path / "no-login"), codex_auth="chatgpt")
    with pytest.raises(codex_auth.CodexAuthError, match="harness codex login"):
        codex_auth.required(missing, "an-api-key")


def test_login_uses_codex_device_flow_and_saves_only_on_the_driver(tmp_path, monkeypatch, capsys):
    calls = []

    def post(url, body, content_type, *, timeout=30):
        found = ({key: values[0] for key, values in parse_qs(body.decode()).items()}
                 if content_type == "application/x-www-form-urlencoded" else json.loads(body))
        calls.append((url, content_type, found))
        if url.endswith("/api/accounts/deviceauth/usercode"):
            assert found == {"client_id": codex_auth.CLIENT_ID}
            return 200, json.dumps({"device_auth_id": "device-1", "user_code": "ABCD-EFGH",
                                    "interval": 1}).encode()
        if url.endswith("/api/accounts/deviceauth/token"):
            assert found == {"device_auth_id": "device-1", "user_code": "ABCD-EFGH"}
            return 200, json.dumps({"authorization_code": "code", "code_verifier": "verifier"}).encode()
        assert url.endswith("/oauth/token")
        assert found["code"] == "code" and found["code_verifier"] == "verifier"
        assert found["redirect_uri"].endswith("/deviceauth/callback")
        return 200, json.dumps({"access_token": "access-two", "refresh_token": "refresh-two",
                                "id_token": ID_TOKEN}).encode()

    monkeypatch.setattr(codex_auth, "_post", post)
    cfg = config(tmp_path)
    found = codex_auth.login(cfg)
    out = capsys.readouterr().out

    assert "ABCD-EFGH" in out and "https://auth.openai.com/codex/device" in out
    assert found == {"logged_in": True, "email": "user@example.com", "plan": "plus",
                     "account_id": "account-1"}
    assert codex_auth.load(cfg)["tokens"]["refresh_token"] == "refresh-two"
    assert stat.S_IMODE(codex_auth.auth_path(cfg).stat().st_mode) == 0o600
    shown = codex_auth.status(cfg)
    assert shown["email"] == "user@example.com" and "tokens" not in shown
    assert "access-two" not in json.dumps(shown) and "refresh-two" not in json.dumps(shown)
    assert [call[0] for call in calls] == [
        "https://auth.openai.com/api/accounts/deviceauth/usercode",
        "https://auth.openai.com/api/accounts/deviceauth/token",
        "https://auth.openai.com/oauth/token",
    ]


def test_refreshed_auth_is_written_back_and_a_bad_copy_does_not_destroy_it(tmp_path):
    cfg = config(tmp_path, "chatgpt")
    codex_auth.save(cfg, AUTH)
    rotated = copy.deepcopy(AUTH)
    rotated["tokens"]["access_token"] = "access-two"
    rotated["tokens"]["refresh_token"] = "refresh-two"

    assert codex_auth.write_back(cfg, json.dumps(rotated))
    assert codex_auth.load(cfg)["tokens"]["refresh_token"] == "refresh-two"
    assert not codex_auth.write_back(cfg, json.dumps(rotated))
    assert not codex_auth.write_back(cfg, "")
    assert not codex_auth.write_back(cfg, "not json")
    assert not codex_auth.write_back(cfg, json.dumps({"tokens": {"access_token": "no refresh"}}))
    assert codex_auth.load(cfg)["tokens"]["refresh_token"] == "refresh-two"
    with pytest.raises(codex_auth.CodexAuthError, match="had no usable"):
        codex_auth.write_back(cfg, json.dumps({"tokens": {"access_token": "no refresh"}}), required=True)
    with pytest.raises(codex_auth.CodexAuthError, match="empty"):
        codex_auth.write_back(cfg, "", required=True)


def test_subscription_runs_are_serialized(tmp_path):
    cfg = config(tmp_path, "chatgpt")
    acquired = threading.Event()
    release = threading.Event()
    second = threading.Event()

    def first():
        with codex_auth.exclusive(cfg, "the first run"):
            acquired.set()
            assert release.wait(5)

    def waiting():
        assert acquired.wait(5)
        with codex_auth.exclusive(cfg, "the second run"):
            second.set()

    one = threading.Thread(target=first)
    two = threading.Thread(target=waiting)
    one.start()
    two.start()
    assert acquired.wait(5)
    assert not second.wait(0.2)
    release.set()
    one.join(5)
    two.join(5)
    assert second.is_set()
    assert not one.is_alive() and not two.is_alive()


def test_codex_cli_status_and_logout_never_print_tokens(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    monkeypatch.setenv("HARNESS_STATE_DIR", str(state))
    cfg = config(tmp_path)
    codex_auth.save(cfg, AUTH)

    assert cli.cmd_codex(_args(action="status")) == 0
    out = capsys.readouterr().out
    assert "user@example.com" in out and "plus" in out
    assert "access-one" not in out and "refresh-one" not in out

    assert cli.cmd_codex(_args(action="logout")) == 0
    assert not codex_auth.auth_path(cfg).exists()
    assert cli.cmd_codex(_args(action="status")) == 1
    assert "access-one" not in capsys.readouterr().out


def test_codex_shell_cannot_inherit_or_read_the_auth_home(tmp_path, monkeypatch):
    """The CLI needs its home; commands it starts must not inherit the path to auth.json."""
    cfg = config(tmp_path, "chatgpt")
    ctx = type("Ctx", (), {"cfg": cfg, "target": object()})()
    process = object.__new__(CodexProcess)
    process.ctx = ctx
    process.target = ctx.target
    process._guard_auth = True
    process.dir = "/tmp/burst-codex-test"
    args = process._options()
    assert "--sandbox" not in args  # it would bypass the guarding permissions profile
    setting = next(arg for arg in args if arg.startswith("shell_environment_policy.exclude="))
    assert "CODEX_HOME" in json.loads(setting.split("=", 1)[1])
    settings = mcp_config(cfg, process.dir, network=True)
    assert "default_permissions = \"burst\"" in settings
    assert f'{json.dumps(process.dir)} = "deny"' in settings
    assert "[permissions.burst.network]\nenabled = true" in settings


def test_two_orchestrator_login_clicks_share_one_device_code(tmp_path, monkeypatch):
    release = threading.Event()
    calls = []

    def request(**kwargs):
        calls.append(1)
        return {"device_auth_id": "device-1", "user_code": "ABCD-EFGH", "interval": 1,
                "verification_url": "https://auth.openai.com/codex/device", "expires_in": 900}

    def complete(device, **kwargs):
        assert release.wait(5)
        return AUTH

    monkeypatch.setattr(codex_auth, "request_device_code", request)
    monkeypatch.setattr(codex_auth, "complete_device_code", complete)
    flows = codex_auth.LoginFlows()
    first = flows.start(config(tmp_path, "chatgpt"))
    second = flows.start(config(tmp_path, "chatgpt"))
    assert first["id"] == second["id"]
    assert len(calls) == 1
    release.set()
    for _ in range(100):
        if flows.get(first["id"])["state"] == "complete":
            break
        time.sleep(0.01)
    assert flows.get(first["id"])["state"] == "complete"


def test_settings_errors_do_not_carry_exception_text(tmp_path):
    cfg = config(tmp_path, "chatgpt")
    codex_auth.auth_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    codex_auth.auth_path(cfg).write_text("{not json")

    shown = codex_auth.status(cfg)

    assert shown["logged_in"] is False
    assert shown["error"] == codex_auth.STATUS_ERROR
    assert str(codex_auth.auth_path(cfg)) not in shown["error"]


def test_login_flow_errors_are_fixed_messages(tmp_path, monkeypatch):
    def refuse(**kwargs):
        raise codex_auth.CodexAuthError(f"{tmp_path}/private: boom")

    monkeypatch.setattr(codex_auth, "request_device_code", refuse)
    found = codex_auth.LoginFlow(config(tmp_path, "chatgpt")).start()

    assert found["state"] == "error"
    assert found["error"] == codex_auth.CodexAuthError.public
    assert str(tmp_path) not in found["error"]


def test_an_expired_device_code_has_its_own_fixed_message(tmp_path, monkeypatch):
    def expire(*args, **kwargs):
        raise codex_auth.CodexSignInExpired("the device code expired. Start the sign-in again.")

    monkeypatch.setattr(codex_auth, "complete_device_code", expire)
    flow = codex_auth.LoginFlow(config(tmp_path, "chatgpt"))
    flow.device = {"device_auth_id": "device-1", "user_code": "ABCD-EFGH",
                   "verification_url": "https://auth.openai.com/codex/device"}
    flow._finish()
    found = flow.public()

    assert found["state"] == "error"
    assert found["error"] == codex_auth.CodexSignInExpired.public


def test_expiry_is_a_distinct_device_code_error(monkeypatch):
    monkeypatch.setattr(codex_auth, "_post", lambda *args, **kwargs: (403, b""))
    with pytest.raises(codex_auth.CodexSignInExpired):
        codex_auth.complete_device_code({"device_auth_id": "device-1", "user_code": "ABCD-EFGH",
                                         "expires_in": 0.001})


class _Container:
    """A target that is not this machine: what `git rev-parse` and `$HOME` answer there."""

    def __init__(self, git_dir="/work/repo/.git", home="/home/agent"):
        self.answers = {"git rev-parse": git_dir, 'printf %s "$HOME"': home}

    def run_shell(self, command, *, check=True, stdin=None, cwd=None):
        found = next((value for key, value in self.answers.items() if command.startswith(key)), None)
        return type("Result", (), {"returncode": 0 if found else 1, "stdout": found or "", "stderr": ""})()


def _process(cfg, target, *, subscription=True):
    process = object.__new__(CodexProcess)
    process.ctx = type("Ctx", (), {"cfg": cfg, "target": target})()
    process.target = target
    process.subscription = subscription
    process._guard_auth = subscription
    process.local = False
    process.dir = "/tmp/burst-codex-test"
    return process


def test_a_container_subscription_run_can_commit_and_write_its_home_but_not_read_the_login(tmp_path):
    """Codex's workspace profile left .git and the home read-only: `git commit` asked for an approval that
    `codex exec` rejects, and tools' caches failed. In a container both are writable; the login stays denied."""
    cfg = config(tmp_path, "chatgpt")
    settings = _process(cfg, _Container())._settings()
    assert '"/work/repo/.git" = "write"' in settings and '"/home/agent" = "write"' in settings
    assert '"/tmp/burst-codex-test" = "deny"' in settings
    assert str(codex_auth.home(cfg)) not in settings  # the saved login is the driver's, not in the container
    filesystem = settings.split("[permissions.burst.filesystem]")[1].split("[permissions.burst.network]")[0]
    assert filesystem.index('= "write"') < filesystem.index('= "deny"')

    # No repo (a job, `ask`), and a home that is no directory: neither is made writable.
    settings = _process(cfg, _Container(git_dir="", home="/"))._settings()
    assert '= "write"' not in settings and '"/tmp/burst-codex-test" = "deny"' in settings


def test_approvals_are_never_asked_for_and_a_named_model_wins(tmp_path):
    cfg = replace(config(tmp_path, "api-key"), model_id="gpt-6.2-astra", target="kubectl")
    process = _process(cfg, _Container(), subscription=False)
    process.git_dir = "/work/repo/.git"
    args = process._options()
    assert args[args.index('approval_policy="never"') - 1] == "-c" and "-a" not in args
    assert args[args.index("--sandbox") + 1] == "danger-full-access"  # a container's sandbox is the container
    assert not any(arg.startswith("sandbox_workspace_write") for arg in args)
    assert args[args.index("--model") + 1] == "gpt-6.2-astra"
    assert named_model(cfg) == "gpt-6.2-astra"
    assert named_model(replace(cfg, model_id="")) == "" and named_model(HarnessConfig()) == ""
    ctx = type("Ctx", (), {"cfg": replace(cfg, model_id="", provider="openai"), "engine_model": ""})()
    assert model_label(ctx) == "openai default"  # was "openai " with nothing after it


def test_a_container_subscription_run_can_write_the_build_cache_it_was_given(tmp_path):
    """The harness points CARGO_HOME and CARGO_TARGET_DIR (and a pool its NUGET_PACKAGES) at build_cache, which the
    workspace profile left read-only: builds failed to write there. Writable when the sandbox has it, not otherwise."""
    cfg = replace(config(tmp_path, "chatgpt"), build_cache="/cache")
    given = _Container()
    given.env = (("CARGO_HOME", "/cache/cargo"), ("CARGO_TARGET_DIR", "/cache/target/repo"))
    assert '"/cache" = "write"' in _process(cfg, given)._settings()
    assert '"/cache" = "write"' not in _process(cfg, _Container())._settings()  # not there in this sandbox
