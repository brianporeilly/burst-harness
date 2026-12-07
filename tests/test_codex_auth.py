"""A ChatGPT subscription login for Codex tasks and jobs, without an API key."""

import base64
import copy
import json
import stat
import threading
import time
from urllib.parse import parse_qs

import pytest

from harness import cli, codex_auth
from harness.codex import CodexProcess, mcp_config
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
