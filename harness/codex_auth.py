"""ChatGPT subscription auth for Codex tasks and jobs.

Codex can use an OpenAI API key, or the ChatGPT login kept in a Codex home's
``auth.json``. The second is what a ChatGPT Plus/Pro subscription has. The
login is made once (``harness codex login``, or the orchestrator's Settings),
kept harness-side in ``state_dir/codex`` with mode 0600, and copied into the
run's own temporary Codex home. Codex refreshes the access token there; the
refreshed file is copied back before the next run can use it.

Refresh tokens rotate. Two independent copies of one login must not run at
once: the second copy's refresh token may already be spent. A subscription
run therefore holds an exclusive lock on the auth home for its whole life;
API-key runs do not take the lock. A plain file lock is enough for local and
SSH runs, and for bursts that share the harness state volume on a cluster.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import HarnessConfig

logger = logging.getLogger(__name__)

API_URL = "https://api.openai.com"
CHATGPT_URL = "https://chatgpt.com/backend-api/codex"
AUTH_URL = "https://auth.openai.com"
# The public client id of the Codex CLI (its login crate). Overridable in the
# same way Codex's own login is, for a compatible deployment.
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CLIENT_ID_ENV = "CODEX_APP_SERVER_LOGIN_CLIENT_ID"
AUTH_MODES = ("auto", "api-key", "chatgpt")
AUTH_FILE = "auth.json"
LOCK_FILE = "burst-auth.lock"
LOGIN_SECONDS = 15 * 60
# Suggestions only: a Codex subscription uses Codex's own current default when
# the model is left empty, and a run may always name another id. The newest
# models listed in the catalog of the Codex CLI the sandbox image installs
# (`codex debug models`, 0.174.0), default first.
CODEX_MODELS = ("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-astra")
# Settings is a browser: it gets these fixed messages, never an exception's
# text. The detailed error stays in the orchestrator's log.
STATUS_ERROR = "The saved Codex login is unusable. Sign in again."
LOGIN_SAVE_ERROR = "The Codex login could not be saved. Check the orchestrator's log for details."


class CodexAuthError(RuntimeError):
    """A Codex login failure. ``public`` is what a browser may be shown."""

    public = "The Codex sign-in could not be completed. Check the orchestrator's log for details."


class CodexSignInExpired(CodexAuthError):
    """The device code expired before the person approved it."""

    public = "The device code expired. Start the sign-in again."


def home(cfg: HarnessConfig) -> Path:
    """The persistent auth home, beside (not inside) a run's temporary one."""
    return cfg.resolve_state_dir("codex")


def auth_path(cfg: HarnessConfig) -> Path:
    return home(cfg) / AUTH_FILE


def lock_path(cfg: HarnessConfig) -> Path:
    return home(cfg) / LOCK_FILE


def configured_mode(cfg: HarnessConfig) -> str:
    mode = getattr(cfg, "codex_auth", "auto")
    return mode if mode in AUTH_MODES else "auto"


def has_login(cfg: HarnessConfig) -> bool:
    try:
        return bool(load(cfg).get("tokens", {}).get("refresh_token"))
    except (CodexAuthError, OSError, ValueError):
        return False


def mode(cfg: HarnessConfig, api_key: str = "") -> str:
    """Which auth a Codex run uses: an explicit choice wins, then an API key, then a login."""
    chosen = configured_mode(cfg)
    if chosen != "auto":
        return chosen
    if api_key:
        return "api-key"
    return "chatgpt" if has_login(cfg) else "none"


def is_subscription(cfg: HarnessConfig) -> bool:
    """Whether a run's network is the ChatGPT backend's rather than the API's.

    ``credentials`` is imported lazily: it reads config, and config imports no
    auth code.
    """
    from . import credentials

    return mode(cfg, credentials.get("OPENAI_API_KEY")) == "chatgpt"


def required(cfg: HarnessConfig, api_key: str = "") -> str:
    """The run's auth mode, or a message saying how to set one up."""
    found = mode(cfg, api_key)
    if found == "chatgpt" and not has_login(cfg):
        raise CodexAuthError(
            f"No Codex ChatGPT login in {home(cfg)}. Run `harness codex login`, or set one up in the "
            "orchestrator's Settings."
        )
    if found != "none":
        return found
    raise CodexAuthError(
        "Codex needs an API key (OPENAI_API_KEY) or a ChatGPT subscription. Run `harness codex login` "
        "for ChatGPT, or set OPENAI_API_KEY."
    )


def _mode_of(data: Mapping[str, Any]) -> str:
    return str(data.get("auth_mode") or data.get("authMode") or "")


def load(cfg: HarnessConfig) -> dict[str, Any]:
    """The saved login, checked to be a ChatGPT one. Never returns it to a caller that logs it."""
    path = auth_path(cfg)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError as err:
        raise CodexAuthError(f"No Codex login in {home(cfg)}.") from err
    except (OSError, ValueError) as err:
        raise CodexAuthError(f"{path}: {err}") from err
    if not isinstance(data, dict):
        raise CodexAuthError(f"{path} is not a Codex auth.json.")
    tokens = data.get("tokens")
    if (not isinstance(tokens, dict)
            or not all(isinstance(tokens.get(name), str) and tokens.get(name)
                       for name in ("access_token", "refresh_token"))):
        raise CodexAuthError(f"{path} has no usable ChatGPT tokens. Run `harness codex login` again.")
    return data


def save(cfg: HarnessConfig, data: Mapping[str, Any]) -> None:
    """Write a login atomically, owner-only. The caller holds the auth lock."""
    directory = home(cfg)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = auth_path(cfg)
    part = directory / f".{AUTH_FILE}.{secrets.token_hex(4)}.part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, separators=(",", ":"))
            handle.write("\n")
        part.replace(path)
        path.chmod(0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink()
        raise


def remove(cfg: HarnessConfig) -> bool:
    with exclusive(cfg, "Removing the Codex login"):
        try:
            auth_path(cfg).unlink()
            return True
        except FileNotFoundError:
            return False


def read_json(cfg: HarnessConfig) -> str:
    """The auth file as text, for the run's private Codex home. Never log this."""
    return json.dumps(load(cfg), separators=(",", ":"))


@contextlib.contextmanager
def exclusive(cfg: HarnessConfig, why: str = "A Codex subscription run") -> Iterator[None]:
    """Serialize subscription runs: a refresh token is single-use.

    The lock is the auth home's, not a run's, so two targets on one driver (or
    burst pods sharing the state volume) cannot refresh the same login at once.
    """
    directory = home(cfg)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = open(lock_path(cfg), "a+b")
    announced = False
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not announced:
                    print(f"{why} is waiting: another Codex subscription run is using this login.", flush=True)
                    announced = True
                time.sleep(0.2)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def hold(cfg: HarnessConfig) -> contextlib.AbstractContextManager[None]:
    """Acquire the run-wide subscription lock; release it in cleanup."""
    return exclusive(cfg)


def write_back(cfg: HarnessConfig, text: str, *, required: bool = False) -> bool:
    """Persist the auth.json a run's Codex refreshed. Invalid JSON is not allowed to destroy a login.

    ``required`` is for a run that received a login: an absent or corrupt
    auth file there is a failure to report, not a reason to leave the next
    run on a refresh token the old one may already have spent.
    """
    def refuse(message: str) -> bool:
        if required:
            raise CodexAuthError(message)
        return False

    if not text.strip():
        return refuse("the run's Codex home had an empty auth.json")
    try:
        data = json.loads(text)
    except ValueError:
        return refuse("the run's Codex home had an unreadable auth.json")
    if not isinstance(data, dict) or not isinstance(data.get("tokens"), dict):
        return refuse("the run's auth.json had no tokens")
    if not all(isinstance(data["tokens"].get(name), str) and data["tokens"].get(name)
               for name in ("access_token", "refresh_token")):
        return refuse("the run's auth.json had no usable ChatGPT tokens")
    if json.dumps(data, separators=(",", ":")) == json.dumps(load(cfg), separators=(",", ":")):
        return False
    save(cfg, data)
    return True


def _jwt_claims(token: str) -> dict[str, Any]:
    """The payload of a JWT for display (email/plan/account). No signature check: this is not a login decision."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        found = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, TypeError):
        return {}
    return found if isinstance(found, dict) else {}


def identity(data: Mapping[str, Any]) -> dict[str, str]:
    """Non-secret account details for Settings: never a token."""
    tokens = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}
    claims = _jwt_claims(str((tokens or {}).get("id_token") or ""))
    auth = claims.get("https://api.openai.com/auth")
    auth = auth if isinstance(auth, dict) else {}
    profile = claims.get("https://api.openai.com/profile")
    profile = profile if isinstance(profile, dict) else {}
    return {
        "email": str(claims.get("email") or profile.get("email") or ""),
        "plan": str(auth.get("chatgpt_plan_type") or ""),
        "account_id": str(auth.get("chatgpt_account_id") or tokens.get("account_id") or ""),
    }


def status(cfg: HarnessConfig) -> dict[str, Any]:
    """What Settings may show. It contains no access or refresh token."""
    if not auth_path(cfg).is_file():
        return {"logged_in": False, "mode": "api-key" if configured_mode(cfg) == "api-key" else "none", "home": str(home(cfg))}
    try:
        data = load(cfg)
    except CodexAuthError:
        return {"logged_in": False, "mode": "none", "home": str(home(cfg)), "error": STATUS_ERROR}
    return {
        "logged_in": True,
        "mode": "chatgpt",
        "home": str(home(cfg)),
        **identity(data),
        "last_refresh": str(data.get("last_refresh") or ""),
    }


def _client_id() -> str:
    return os.environ.get(CLIENT_ID_ENV, "").strip() or CLIENT_ID


def _post(url: str, body: bytes, content_type: str, *, timeout: float = 30) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": content_type,
        "Accept": "application/json",
        "User-Agent": "burst-harness (Codex subscription login)",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()
    except OSError as err:
        raise CodexAuthError(f"could not reach {urllib.parse.urlsplit(url).netloc}: {err}") from err


def _json(body: bytes) -> dict[str, Any]:
    try:
        found = json.loads(body)
    except ValueError as err:
        raise CodexAuthError("the sign-in service returned an unreadable answer") from err
    if not isinstance(found, dict):
        raise CodexAuthError("the sign-in service returned an unexpected answer")
    return found


def request_device_code(*, base_url: str = AUTH_URL) -> dict[str, Any]:
    """Start Codex's device-code flow; the returned user code is safe to show, tokens are not."""
    base = base_url.rstrip("/")
    body = json.dumps({"client_id": _client_id()}).encode()
    code, answer = _post(f"{base}/api/accounts/deviceauth/usercode", body, "application/json")
    if code != 200:
        raise CodexAuthError("Codex device sign-in is not available right now "
                             f"(the sign-in service answered {code}).")
    found = _json(answer)
    if not found.get("device_auth_id") or not (found.get("user_code") or found.get("usercode")):
        raise CodexAuthError("the sign-in service did not return a device code")
    try:
        interval = max(1, int(str(found.get("interval") or "5")))
    except ValueError:
        interval = 5
    return {
        "device_auth_id": str(found["device_auth_id"]),
        "user_code": str(found.get("user_code") or found.get("usercode")),
        "interval": interval,
        "verification_url": f"{base}/codex/device",
        "expires_in": LOGIN_SECONDS,
    }


def _exchange_code(code: str, verifier: str, *, base_url: str) -> dict[str, Any]:
    base = base_url.rstrip("/")
    form = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": _client_id(),
        "code": code,
        "redirect_uri": f"{base}/deviceauth/callback",
        "code_verifier": verifier,
    }).encode()
    status, answer = _post(f"{base}/oauth/token", form, "application/x-www-form-urlencoded")
    if status != 200:
        raise CodexAuthError(f"the sign-in service could not complete the login (answered {status}).")
    return _json(answer)


def complete_device_code(device: Mapping[str, Any], *, base_url: str = AUTH_URL,
                         sleep: Any = time.sleep) -> dict[str, Any]:
    """Poll until the person approves, then exchange the one-time code for tokens."""
    base = base_url.rstrip("/")
    started = time.monotonic()
    while True:
        body = json.dumps({"device_auth_id": device["device_auth_id"],
                           "user_code": device["user_code"]}).encode()
        code, answer = _post(f"{base}/api/accounts/deviceauth/token", body, "application/json")
        if code == 200:
            granted = _json(answer)
            tokens = _exchange_code(str(granted.get("authorization_code") or ""),
                                    str(granted.get("code_verifier") or ""), base_url=base)
            break
        if code not in (403, 404):
            raise CodexAuthError(f"device sign-in failed (the sign-in service answered {code}).")
        expires_in = int(device.get("expires_in") or LOGIN_SECONDS)
        if time.monotonic() - started >= expires_in:
            raise CodexSignInExpired("the device code expired. Start the sign-in again.")
        sleep(max(0, min(float(device.get("interval") or 5),
                         expires_in - (time.monotonic() - started))))
    if not tokens.get("access_token") or not tokens.get("refresh_token"):
        raise CodexAuthError("the sign-in service did not return Codex tokens")
    data: dict[str, Any] = {
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": str(tokens.get("id_token") or ""),
            "access_token": str(tokens["access_token"]),
            "refresh_token": str(tokens["refresh_token"]),
            "account_id": identity({"tokens": {"id_token": tokens.get("id_token")}})["account_id"],
        },
        "last_refresh": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    return data


def login(cfg: HarnessConfig, *, base_url: str = AUTH_URL) -> dict[str, Any]:
    """``harness codex login``: show a code, wait, and save the resulting login."""
    device = request_device_code(base_url=base_url)
    print(f"To sign in with ChatGPT, open {device['verification_url']} and enter {device['user_code']}.")
    print("Waiting for the sign-in (the code expires in 15 minutes)...", flush=True)
    data = complete_device_code(device, base_url=base_url)
    with exclusive(cfg, "Saving the Codex login"):
        save(cfg, data)
    who = identity(data)
    return {"logged_in": True, **{k: v for k, v in who.items() if v}}


class LoginFlow:
    """One orchestrator Settings device-code login, in a thread of its own."""

    def __init__(self, cfg: HarnessConfig, *, base_url: str = AUTH_URL) -> None:
        self.cfg = cfg
        self.base_url = base_url
        self.id = secrets.token_urlsafe(12)
        self.state = "starting"
        self.error = ""
        self.device: dict[str, Any] = {}
        self.created = time.monotonic()
        self.lock = threading.Lock()

    def _fail(self, message: str) -> None:
        with self.lock:
            self.state, self.error = "error", message

    def start(self) -> dict[str, Any]:
        try:
            self.device = request_device_code(base_url=self.base_url)
        except CodexAuthError:
            logger.warning("Codex device sign-in could not start", exc_info=True)
            self._fail(CodexAuthError.public)
            return self.public()
        self.state = "pending"
        threading.Thread(target=self._finish, name=f"codex-login-{self.id[:6]}", daemon=True).start()
        return self.public()

    def _finish(self) -> None:
        try:
            data = complete_device_code(self.device, base_url=self.base_url)
            with exclusive(self.cfg, "Saving the Codex login"):
                save(self.cfg, data)
        except CodexSignInExpired:
            self._fail(CodexSignInExpired.public)
        except CodexAuthError:
            logger.warning("Codex sign-in failed", exc_info=True)
            self._fail(CodexAuthError.public)
        except Exception:  # noqa: BLE001 -- a background login reports rather than dying silently
            logger.exception("could not save the Codex login")
            self._fail(LOGIN_SAVE_ERROR)
        else:
            with self.lock:
                self.state = "complete"

    def public(self) -> dict[str, Any]:
        with self.lock:
            found = {"id": self.id, "state": self.state, "error": self.error,
                     "expires_in": max(0, int(LOGIN_SECONDS - (time.monotonic() - self.created)))}
            if self.device:
                found |= {"verification_url": self.device["verification_url"],
                          "user_code": self.device["user_code"]}
            return found


class LoginFlows:
    """The Settings' logins, keyed by the id the page polls with."""

    def __init__(self) -> None:
        self.flows: dict[str, LoginFlow] = {}
        self.lock = threading.Lock()
        self.start_lock = threading.Lock()

    def start(self, cfg: HarnessConfig, *, base_url: str = AUTH_URL) -> dict[str, Any]:
        with self.start_lock:
            now = time.monotonic()
            with self.lock:
                self.flows = {k: v for k, v in self.flows.items() if now - v.created < LOGIN_SECONDS}
                pending = next((flow for flow in self.flows.values() if flow.state == "pending"), None)
                if pending is not None:
                    # Two clicks must not leave two codes racing to write the login.
                    return pending.public()
                flow = LoginFlow(cfg, base_url=base_url)
                self.flows[flow.id] = flow
            return flow.start()

    def get(self, ident: str) -> dict[str, Any] | None:
        with self.lock:
            flow = self.flows.get(ident)
        if flow is None:
            return None
        found = flow.public()
        if found["state"] == "complete":
            found["codex"] = status(flow.cfg)
        return found