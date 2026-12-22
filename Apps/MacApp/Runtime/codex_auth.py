"""Native MoMo OpenAI Codex OAuth store, login flows, token refresh, and model catalog.

Owns MoMo's isolated Codex OAuth session in `<profile>/auth.json` (mode 0600) with
cross-process `fcntl.flock` locking on `<profile>/auth.lock`. Never silently adopts or
writes `~/.codex/auth.json` so single-use refresh-token rotation cannot revoke the user's
Codex CLI or VS Code session.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

import httpx

from codex_transport import codex_account_headers, get_proxy_for_base_url, normalize_proxy_env_vars

CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_OAUTH_ISSUER = "https://auth.openai.com"
CODEX_OAUTH_AUTHORIZE_URL = f"{CODEX_OAUTH_ISSUER}/oauth/authorize"
CODEX_OAUTH_TOKEN_URL = f"{CODEX_OAUTH_ISSUER}/oauth/token"
CODEX_OAUTH_BROWSER_SCOPE = "openid profile email offline_access"
CODEX_BROWSER_CALLBACK_PORT = 1455
CODEX_BROWSER_CALLBACK_PATH = "/auth/callback"
CODEX_BROWSER_CALLBACK_TIMEOUT_SECONDS = 300.0
CODEX_BROWSER_PORT_BUSY_CODE = "codex_browser_port_busy"
CODEX_RATE_LIMITED_CODE = "codex_rate_limited"
DEFAULT_CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
CODEX_OAUTH_USER_AGENT = "MoMoAgent/1.0"
CODEX_ACCESS_TOKEN_REFRESH_SKEW_SECONDS = 120
AUTH_LOCK_TIMEOUT_SECONDS = 15.0
MAX_OAUTH_RESPONSE_BYTES = 1024 * 1024

DEFAULT_CODEX_MODELS: tuple[str, ...] = (
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5.5",
    "gpt-5.4-mini",
    "gpt-5.4",
    "gpt-5.3-codex-spark",
)

_LOCK_GUARD = threading.Lock()
_LOCK_DEPTH: dict[Path, int] = {}
_LOCK_OWNERS: dict[Path, int] = {}


class CodexAuthError(RuntimeError):
    """Structured Codex OAuth error carrying error code, HTTP status, and relogin classification."""

    def __init__(
        self,
        message: str,
        code: str = "codex_auth_error",
        *,
        provider: str = "openai-codex",
        relogin_required: bool = False,
        retry_after: int | None = None,
        retryable: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.code = code
        self.relogin_required = relogin_required
        self.retry_after = retry_after
        self.retryable = retryable
        self.status_code = status_code


def _utc_now_z() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _codex_base_url() -> str:
    override = os.environ.get("MOMO_CODEX_BASE_URL", "").strip() or os.environ.get("HERMES_CODEX_BASE_URL", "").strip()
    return (override or DEFAULT_CODEX_BASE_URL).rstrip("/")


def resolve_auth_dir(auth_dir: Path | None = None) -> Path | None:
    """Resolve the MoMo profile directory holding `auth.json` without falling back to `~/.codex` or `~/.hermes`."""
    if auth_dir is not None:
        return Path(auth_dir).expanduser()
    for env_key in ("MOMO_PROFILE_DIR", "HERMES_HOME"):
        value = os.environ.get(env_key, "").strip()
        if value:
            return Path(value).expanduser()
    return None


def _auth_store_path(auth_dir: Path | None = None) -> Path:
    resolved = resolve_auth_dir(auth_dir)
    if resolved is None:
        raise CodexAuthError(
            "MoMo profile directory is not configured for Codex credentials.",
            code="codex_auth_missing_profile",
            relogin_required=True,
        )
    return resolved / "auth.json"


@contextmanager
def _auth_store_lock(auth_path: Path, timeout_seconds: float = AUTH_LOCK_TIMEOUT_SECONDS):
    """Reentrant per-path cross-process flock guarding read-modify-write token rotations."""
    lock_path = auth_path.with_name("auth.lock").resolve()
    tid = threading.get_ident()
    reentered = False
    with _LOCK_GUARD:
        if _LOCK_OWNERS.get(lock_path) == tid and _LOCK_DEPTH.get(lock_path, 0) > 0:
            _LOCK_DEPTH[lock_path] += 1
            reentered = True
    if reentered:
        try:
            yield
        finally:
            with _LOCK_GUARD:
                _LOCK_DEPTH[lock_path] -= 1
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise CodexAuthError(
                        "Timed out waiting for Codex auth store lock.",
                        code="codex_auth_lock_timeout",
                        retryable=True,
                    ) from exc
                time.sleep(0.05)
        with _LOCK_GUARD:
            _LOCK_OWNERS[lock_path] = tid
            _LOCK_DEPTH[lock_path] = 1
        yield
    finally:
        if acquired:
            with _LOCK_GUARD:
                _LOCK_DEPTH.pop(lock_path, None)
                _LOCK_OWNERS.pop(lock_path, None)
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def _load_auth_store(auth_path: Path, *, backup_corrupt: bool = False) -> dict[str, Any]:
    if not auth_path.is_file():
        return {"version": 1, "providers": {}}
    try:
        text = auth_path.read_text(encoding="utf-8-sig")
    except OSError:
        if backup_corrupt:
            # Never rename or wipe a valid auth.json on transient filesystem/FD errors during writes.
            raise
        return {"version": 1, "providers": {}}
    try:
        raw = json.loads(text)
    except ValueError:
        if backup_corrupt:
            with suppress(OSError):
                os.replace(auth_path, auth_path.with_name(auth_path.name + ".corrupt"))
        return {"version": 1, "providers": {}}
    if not isinstance(raw, dict):
        if backup_corrupt:
            with suppress(OSError):
                os.replace(auth_path, auth_path.with_name(auth_path.name + ".corrupt"))
        return {"version": 1, "providers": {}}
    if not isinstance(raw.get("providers"), dict):
        raw["providers"] = {}
    return raw


def _read_singleton_tokens(store: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    providers = store.get("providers")
    state = providers.get("openai-codex") if isinstance(providers, dict) else None
    if not isinstance(state, dict):
        return None, None
    tokens = state.get("tokens")
    if not isinstance(tokens, dict):
        return None, None
    access = str(tokens.get("access_token") or "").strip()
    refresh = str(tokens.get("refresh_token") or "").strip()
    if not access or not refresh or access.startswith("sk-"):
        return None, None
    return dict(tokens), (str(state.get("last_refresh")) if state.get("last_refresh") else None)


def _read_pool_token(store: dict[str, Any]) -> tuple[str, str]:
    pool = store.get("credential_pool")
    entries = pool.get("openai-codex") if isinstance(pool, dict) else None
    if not isinstance(entries, list):
        return "", ""
    now = time.time()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("auth_type") or "").strip().lower() == "api_key":
            continue
        if str(entry.get("last_status") or "").strip().lower() == "dead":
            continue
        token = str(entry.get("access_token") or "").strip()
        if not token or token.startswith("sk-"):
            continue
        reset_at = entry.get("last_error_reset_at")
        if isinstance(reset_at, (int, float)):
            epoch = reset_at / 1000.0 if reset_at > 10_000_000_000 else float(reset_at)
            if epoch > now:
                continue
        return token, str(entry.get("base_url") or "").strip()
    return "", ""


def _jwt_exp_epoch(access_token: str) -> float | None:
    parts = access_token.split(".")
    if len(parts) < 2:
        return None
    try:
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    return float(exp) if isinstance(exp, (int, float)) else None


def _access_token_is_expiring(access_token: str, skew_seconds: int = CODEX_ACCESS_TOKEN_REFRESH_SKEW_SECONDS) -> bool:
    exp = _jwt_exp_epoch(access_token)
    if exp is None:
        return False
    return exp <= (time.time() + max(0, int(skew_seconds)))


def get_codex_auth_status(auth_dir: Path | None = None) -> dict[str, Any]:
    """Strictly read-only Codex login check against MoMo's `auth.json` (zero writes, zero locks)."""
    resolved = resolve_auth_dir(auth_dir)
    if resolved is None:
        return {"logged_in": False, "source": None}
    auth_path = resolved / "auth.json"
    if not auth_path.is_file():
        return {"logged_in": False, "source": None}
    store = _load_auth_store(auth_path, backup_corrupt=False)
    tokens, last_refresh = _read_singleton_tokens(store)
    if tokens is not None:
        return {
            "logged_in": True,
            "source": "momo-auth-store",
            "api_key": tokens["access_token"],
            "last_refresh": last_refresh,
            "auth_mode": "chatgpt",
        }
    pool_token, pool_base = _read_pool_token(store)
    if pool_token:
        return {
            "logged_in": True,
            "source": "credential_pool",
            "api_key": pool_token,
            "base_url": pool_base or _codex_base_url(),
            "auth_mode": "chatgpt",
        }
    return {"logged_in": False, "source": None}


def save_codex_tokens(
    tokens: dict[str, Any],
    *,
    last_refresh: str | None = None,
    auth_dir: Path | None = None,
) -> None:
    """Atomically save Codex OAuth tokens to MoMo's `auth.json` (mode 0600) under `auth.lock`."""
    access = str(tokens.get("access_token") or "").strip()
    refresh = str(tokens.get("refresh_token") or "").strip()
    if not access or not refresh:
        raise CodexAuthError("Codex tokens must include both access_token and refresh_token.", code="codex_invalid_tokens")
    auth_path = _auth_store_path(auth_dir)
    stamp = last_refresh or _utc_now_z()
    with _auth_store_lock(auth_path):
        store = _load_auth_store(auth_path, backup_corrupt=True)
        prev_tokens, _ = _read_singleton_tokens(store)
        prev_access = (prev_tokens or {}).get("access_token")
        store.setdefault("version", 1)
        store["active_provider"] = "openai-codex"
        store["updated_at"] = datetime.now(timezone.utc).isoformat()
        store["providers"]["openai-codex"] = {
            "auth_mode": "chatgpt",
            "last_refresh": stamp,
            "tokens": {"access_token": access, "refresh_token": refresh},
        }
        pool = store.get("credential_pool")
        entries = pool.get("openai-codex") if isinstance(pool, dict) else None
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                src = str(entry.get("source") or "")
                if src == "device_code" or (src == "manual:device_code" and prev_access and entry.get("access_token") == prev_access):
                    entry["access_token"] = access
                    entry["refresh_token"] = refresh
                    entry["last_refresh"] = stamp
        _atomic_write_json(auth_path, store)


def _cap_response_body(response: httpx.Response) -> None:
    content_length = response.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_OAUTH_RESPONSE_BYTES:
        raise CodexAuthError("Codex OAuth response exceeded size limit.", code="codex_response_too_large")
    buf = bytearray()
    for chunk in response.iter_bytes():
        buf.extend(chunk)
        if len(buf) > MAX_OAUTH_RESPONSE_BYTES:
            response.close()
            raise CodexAuthError("Codex OAuth response exceeded size limit.", code="codex_response_too_large")
    response._content = bytes(buf)


def _oauth_http_client(*, base_url: str = CODEX_OAUTH_ISSUER, **kwargs: Any) -> httpx.Client:
    normalize_proxy_env_vars()
    proxy = get_proxy_for_base_url(base_url)
    if proxy is not None:
        kwargs.setdefault("proxy", proxy)
    else:
        kwargs.setdefault("transport", httpx.HTTPTransport())
    return httpx.Client(event_hooks={"response": [_cap_response_body]}, **kwargs)


def _parse_retry_after(headers: Any) -> int | None:
    if not headers:
        return None
    raw = str(headers.get("retry-after") or headers.get("Retry-After") or "").strip()
    if raw.isdigit():
        return max(1, int(raw))
    return None


def _rate_limited_error(response: httpx.Response, *, during: str = "") -> CodexAuthError:
    retry_after = _parse_retry_after(getattr(response, "headers", None))
    hint = f" Retry after {retry_after}s." if retry_after else ""
    return CodexAuthError(
        f"OpenAI is rate-limiting Codex requests (HTTP 429){during}.{hint}",
        code=CODEX_RATE_LIMITED_CODE,
        relogin_required=False,
        retry_after=retry_after,
        retryable=True,
        status_code=429,
    )


def _post_with_transient_retries(
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    failure_code: str = "codex_request_failed",
) -> httpx.Response:
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with _oauth_http_client(base_url=url, timeout=httpx.Timeout(timeout)) as client:
                return client.post(url, json=json_body, data=data, headers=headers)
        except (httpx.TransportError, OSError) as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    raise CodexAuthError(f"Codex OAuth request failed: {last_exc}", code=failure_code, retryable=True) from last_exc


def _decode_refresh_error(response: httpx.Response) -> CodexAuthError:
    code = "codex_refresh_failed"
    message = f"Codex token refresh failed (HTTP {response.status_code})."
    try:
        err = response.json()
    except ValueError:
        err = None
    if isinstance(err, dict):
        err_obj = err.get("error")
        if isinstance(err_obj, dict):
            nested_code = str(err_obj.get("code") or err_obj.get("type") or "").strip()
            if nested_code:
                code = nested_code
            nested_msg = str(err_obj.get("message") or "").strip()
            if nested_msg:
                message = f"Codex token refresh failed ({code}): {nested_msg}"
        elif isinstance(err_obj, str) and err_obj.strip():
            code = err_obj.strip()
            desc = str(err.get("error_description") or err.get("message") or "").strip()
            if desc:
                message = f"Codex token refresh failed ({code}): {desc}"
    relogin = (
        code in {"invalid_grant", "invalid_token", "invalid_request", "refresh_token_reused"}
        or response.status_code in {401, 403}
    )
    return CodexAuthError(message, code=code, relogin_required=relogin, status_code=int(response.status_code))


def refresh_codex_oauth_pure(refresh_token: str, *, timeout_seconds: float = 20.0) -> dict[str, str]:
    """Exchange a Codex refresh token for a fresh access/refresh pair without touching disk."""
    rt = str(refresh_token or "").strip()
    if not rt:
        raise CodexAuthError("Codex refresh token is missing.", code="codex_auth_missing_refresh_token", relogin_required=True)
    with _oauth_http_client(
        timeout=httpx.Timeout(max(5.0, float(timeout_seconds))),
        headers={"Accept": "application/json", "User-Agent": CODEX_OAUTH_USER_AGENT},
    ) as client:
        response = client.post(
            CODEX_OAUTH_TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt,
                "client_id": CODEX_OAUTH_CLIENT_ID,
            },
        )
    if response.status_code == 429:
        raise _rate_limited_error(response, during=" during token refresh")
    if response.status_code != 200:
        raise _decode_refresh_error(response)
    try:
        payload = response.json()
    except ValueError as exc:
        raise CodexAuthError("Codex token refresh returned invalid JSON.", code="codex_refresh_invalid_json", retryable=True) from exc
    if not isinstance(payload, dict):
        raise CodexAuthError("Codex token refresh returned malformed payload.", code="codex_refresh_invalid_json", retryable=True)
    new_access = str(payload.get("access_token") or "").strip()
    if not new_access:
        raise CodexAuthError("Codex token refresh response was missing access_token.", code="codex_refresh_missing_access_token")
    new_refresh = str(payload.get("refresh_token") or "").strip() or rt
    return {"access_token": new_access, "refresh_token": new_refresh, "last_refresh": _utc_now_z()}


def resolve_codex_runtime_credentials(
    *,
    auth_dir: Path | None = None,
    force_refresh: bool = False,
    refresh_if_expiring: bool = True,
    refresh_skew_seconds: int = CODEX_ACCESS_TOKEN_REFRESH_SKEW_SECONDS,
    read_only: bool = False,
) -> dict[str, Any]:
    """Resolve runtime Codex credentials from MoMo's own `auth.json` (refreshing under lock when needed)."""
    auth_path = _auth_store_path(auth_dir)
    store = _load_auth_store(auth_path, backup_corrupt=False)
    tokens, last_refresh = _read_singleton_tokens(store)
    if tokens is None:
        pool_token, pool_base = _read_pool_token(store)
        if pool_token:
            return {
                "provider": "openai-codex",
                "base_url": pool_base or _codex_base_url(),
                "api_key": pool_token,
                "source": "credential_pool",
                "last_refresh": None,
                "auth_mode": "chatgpt",
            }
        raise CodexAuthError("No MoMo Codex OAuth credentials found.", code="codex_auth_missing", relogin_required=True)

    access = str(tokens["access_token"]).strip()
    refresh = str(tokens["refresh_token"]).strip()
    should_refresh = (not read_only) and (
        bool(force_refresh)
        or (refresh_if_expiring and _access_token_is_expiring(access, refresh_skew_seconds))
    )

    if should_refresh:
        timeout_seconds = 20.0
        lock_timeout = max(AUTH_LOCK_TIMEOUT_SECONDS, timeout_seconds + 5.0)
        with _auth_store_lock(auth_path, timeout_seconds=lock_timeout):
            latest_store = _load_auth_store(auth_path, backup_corrupt=False)
            latest_tokens, latest_stamp = _read_singleton_tokens(latest_store)
            if latest_tokens is None:
                raise CodexAuthError(
                    "MoMo Codex OAuth credentials were removed before refresh completed.",
                    code="codex_auth_missing",
                    relogin_required=True,
                )
            stored_access = str(latest_tokens["access_token"]).strip()
            stored_refresh = str(latest_tokens["refresh_token"]).strip()
            # Adopt peer-rotated tokens (even under force_refresh) as long as the peer produced
            # a newer non-expiring access_token, avoiding double-spending single-use refresh tokens.
            peer_rotated = stored_refresh != refresh or stored_access != access
            if peer_rotated and not _access_token_is_expiring(stored_access, refresh_skew_seconds):
                access, last_refresh = stored_access, latest_stamp
            else:
                refreshed = refresh_codex_oauth_pure(stored_refresh, timeout_seconds=timeout_seconds)
                save_codex_tokens(refreshed, last_refresh=refreshed["last_refresh"], auth_dir=auth_path.parent)
                access = refreshed["access_token"]
                last_refresh = refreshed["last_refresh"]

    return {
        "provider": "openai-codex",
        "base_url": _codex_base_url(),
        "api_key": access,
        "source": "momo-auth-store",
        "last_refresh": last_refresh,
        "auth_mode": "chatgpt",
    }


def request_device_code(issuer: str = CODEX_OAUTH_ISSUER, client_id: str = CODEX_OAUTH_CLIENT_ID) -> dict[str, Any]:
    """Step 1 of Codex device-code login."""
    max_attempts = 4
    resp: httpx.Response | None = None
    for attempt in range(1, max_attempts + 1):
        resp = _post_with_transient_retries(
            f"{issuer}/api/accounts/deviceauth/usercode",
            json_body={"client_id": client_id},
            headers={"Content-Type": "application/json"},
            failure_code="device_code_request_failed",
        )
        if resp.status_code != 429:
            break
        if attempt < max_attempts:
            retry_after = _parse_retry_after(getattr(resp, "headers", None))
            delay = max(1, min(int(retry_after if retry_after is not None else 2 ** attempt), 60))
            time.sleep(delay)
    assert resp is not None
    if resp.status_code == 429:
        raise _rate_limited_error(resp)
    if resp.status_code != 200:
        raise CodexAuthError(
            f"Device code request returned status {resp.status_code}.",
            code="device_code_request_error",
            status_code=int(resp.status_code),
        )
    data = resp.json()
    data["interval"] = max(3, int(data.get("interval") or 5))
    if not data.get("user_code") or not data.get("device_auth_id"):
        raise CodexAuthError("Device code response missing required fields.", code="device_code_incomplete")
    return data


def poll_authorization_code(
    issuer: str = CODEX_OAUTH_ISSUER,
    *,
    device_auth_id: str,
    user_code: str,
    poll_interval: int,
    max_wait: float = 15 * 60,
) -> dict[str, Any]:
    """Step 2 of Codex device-code login: poll until approved (403/404 = still pending)."""
    deadline = time.monotonic() + max_wait
    consecutive_blips = 0
    poll_url = f"{issuer}/api/accounts/deviceauth/token"
    with _oauth_http_client(base_url=poll_url, timeout=httpx.Timeout(15.0)) as client:
        while time.monotonic() < deadline:
            time.sleep(poll_interval)
            try:
                resp = client.post(
                    poll_url,
                    json={"device_auth_id": device_auth_id, "user_code": user_code},
                    headers={"Content-Type": "application/json"},
                )
            except (httpx.TransportError, OSError) as exc:
                consecutive_blips += 1
                if consecutive_blips >= 6:
                    raise CodexAuthError(f"Device auth polling failed: {exc}", code="device_code_poll_error") from exc
                continue
            consecutive_blips = 0
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code not in {403, 404}:
                raise CodexAuthError(
                    f"Device auth polling returned status {resp.status_code}.",
                    code="device_code_poll_error",
                    status_code=int(resp.status_code),
                )
    raise CodexAuthError("Login timed out.", code="device_code_timeout")


def exchange_authorization_code(
    issuer: str = CODEX_OAUTH_ISSUER,
    client_id: str = CODEX_OAUTH_CLIENT_ID,
    code_resp: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Step 3 of Codex device-code login: exchange authorization code for tokens."""
    payload = code_resp or {}
    auth_code = str(payload.get("authorization_code") or "").strip()
    verifier = str(payload.get("code_verifier") or "").strip()
    if not auth_code or not verifier:
        raise CodexAuthError("Device auth response missing authorization_code or code_verifier.", code="device_code_incomplete_exchange")
    resp = _post_with_transient_retries(
        CODEX_OAUTH_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": f"{issuer}/deviceauth/callback",
            "client_id": client_id,
            "code_verifier": verifier,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        failure_code="token_exchange_failed",
    )
    if resp.status_code == 429:
        raise _rate_limited_error(resp, during=" during token exchange")
    if resp.status_code != 200:
        raise CodexAuthError(
            f"Token exchange returned status {resp.status_code}.",
            code="token_exchange_error",
            status_code=int(resp.status_code),
        )
    tokens = resp.json()
    if not tokens.get("access_token"):
        raise CodexAuthError("Token exchange did not return an access_token.", code="token_exchange_no_access_token")
    return tokens


def _pkce_verifier() -> str:
    return base64.urlsafe_b64encode(os.urandom(64)).decode("ascii").rstrip("=")[:128]


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


class _ReusableLoopbackHTTPServer(HTTPServer):
    allow_reuse_address = True


def _codex_browser_exchange_code(code: str, *, redirect_uri: str, code_verifier: str) -> dict[str, Any]:
    resp = _post_with_transient_retries(
        CODEX_OAUTH_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": CODEX_OAUTH_CLIENT_ID,
            "code_verifier": code_verifier,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        failure_code="token_exchange_failed",
    )
    if resp.status_code == 429:
        raise _rate_limited_error(resp, during=" during token exchange")
    if resp.status_code != 200:
        raise CodexAuthError(
            f"Token exchange returned status {resp.status_code}.",
            code="token_exchange_error",
            status_code=int(resp.status_code),
        )
    tokens = resp.json()
    if not tokens.get("access_token"):
        raise CodexAuthError("Token exchange did not return an access_token.", code="token_exchange_no_access_token")
    return tokens


def codex_browser_login(
    *,
    open_browser: bool = False,
    timeout_seconds: float | None = None,
    on_authorize: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Authorization-code + PKCE login on 127.0.0.1:1455 (calls `on_authorize(url)` before waiting)."""
    verifier = _pkce_verifier()
    state = secrets.token_urlsafe(32)
    callback_result: dict[str, str] = {}
    received = threading.Event()

    class _CallbackHandler(BaseHTTPRequestHandler):
        # Bound per-connection socket reads so speculative browser preconnects cannot wedge shutdown.
        timeout = 5.0

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            if parsed.path != CODEX_BROWSER_CALLBACK_PATH:
                self.send_response(404)
                self.end_headers()
                return
            params = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
            if not (params.get("code") or params.get("error")):
                # Ignore stray prefetches / favicon probes without aborting the real OAuth redirect.
                self.send_response(400)
                self.end_headers()
                return
            callback_result.update(params)
            try:
                body = (
                    "<!doctype html><html><body style='font-family:-apple-system,sans-serif;padding:40px;text-align:center'>"
                    "<h2>Authorization received</h2><p>You may return to MoMo Agent and close this tab.</p>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                received.set()

        def log_message(self, format: str, *args: Any) -> None:
            return

    try:
        server = _ReusableLoopbackHTTPServer(("127.0.0.1", CODEX_BROWSER_CALLBACK_PORT), _CallbackHandler)
    except OSError as exc:
        raise CodexAuthError(
            f"Port {CODEX_BROWSER_CALLBACK_PORT} is already in use.",
            code=CODEX_BROWSER_PORT_BUSY_CODE,
        ) from exc

    server.timeout = 0.25
    redirect_uri = f"http://localhost:{server.server_address[1]}{CODEX_BROWSER_CALLBACK_PATH}"
    auth_url = f"{CODEX_OAUTH_AUTHORIZE_URL}?" + urlencode({
        "response_type": "code",
        "client_id": CODEX_OAUTH_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "scope": CODEX_OAUTH_BROWSER_SCOPE,
        "code_challenge": _pkce_challenge(verifier),
        "code_challenge_method": "S256",
        "id_token_add_organizations": "true",
        "state": state,
    })

    stop_serving = threading.Event()

    def _serve_loop() -> None:
        while not received.is_set() and not stop_serving.is_set():
            with suppress(OSError, ValueError):
                server.handle_request()

    worker: threading.Thread | None = None
    try:
        if on_authorize is not None:
            on_authorize(auth_url)
        if open_browser:
            with suppress(Exception):
                webbrowser.open(auth_url)
        wait = float(timeout_seconds or CODEX_BROWSER_CALLBACK_TIMEOUT_SECONDS)
        worker = threading.Thread(target=_serve_loop, daemon=True)
        worker.start()
        received.wait(timeout=wait)
    finally:
        stop_serving.set()
        if worker is not None:
            worker.join(timeout=0.5)
        with suppress(OSError):
            server.server_close()

    if not received.is_set():
        raise CodexAuthError("Browser login timed out waiting for callback.", code="codex_browser_callback_timeout")
    if callback_result.get("error"):
        detail = callback_result.get("error_description") or callback_result["error"]
        raise CodexAuthError(f"OpenAI authorization failed: {detail}", code="codex_browser_auth_denied")
    if not hmac.compare_digest(str(callback_result.get("state") or ""), state):
        raise CodexAuthError("Authorization callback state mismatch.", code="codex_browser_state_mismatch")
    code = str(callback_result.get("code") or "").strip()
    if not code:
        raise CodexAuthError("Authorization callback did not carry a code.", code="codex_browser_no_code")

    tokens = _codex_browser_exchange_code(code, redirect_uri=redirect_uri, code_verifier=verifier)
    return {
        "tokens": {
            "access_token": str(tokens.get("access_token") or ""),
            "refresh_token": str(tokens.get("refresh_token") or ""),
        },
        "base_url": _codex_base_url(),
        "last_refresh": _utc_now_z(),
        "auth_mode": "chatgpt",
        "source": "loopback_pkce",
    }


def _fetch_live_codex_models(access_token: str, base_url: str) -> list[str]:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": CODEX_OAUTH_USER_AGENT,
        "originator": "momo-agent",
        **codex_account_headers(access_token),
    }
    base = base_url.rstrip("/")
    for version in ("99.0.0", "0.0.0"):
        try:
            with _oauth_http_client(base_url=base, timeout=httpx.Timeout(10.0)) as client:
                resp = client.get(f"{base}/models", params={"client_version": version}, headers=headers)
        except (httpx.HTTPError, OSError, CodexAuthError):
            return []
        if resp.status_code != 200:
            continue
        try:
            payload = resp.json()
        except ValueError:
            continue
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            continue
        ranked: list[tuple[int, str]] = []
        for item in models:
            if not isinstance(item, dict):
                continue
            slug = str(item.get("slug") or item.get("id") or "").strip()
            vis = str(item.get("visibility") or "").strip().lower()
            if not slug or vis in {"hide", "hidden"}:
                continue
            prio = item.get("priority")
            ranked.append((int(prio) if isinstance(prio, (int, float)) else 9999, slug))
        ranked.sort(key=lambda pair: (pair[0], pair[1]))
        deduped = list(dict.fromkeys(slug for _, slug in ranked))
        if deduped:
            return deduped
    return []


def _read_local_codex_cache_models() -> list[str]:
    codex_dir = Path(os.environ.get("CODEX_HOME", "").strip() or (Path.home() / ".codex")).expanduser()
    found: list[str] = []
    cache_path = codex_dir / "models_cache.json"
    if cache_path.is_file():
        with suppress(OSError, ValueError):
            payload = json.loads(cache_path.read_text(encoding="utf-8-sig"))
            models = payload.get("models") if isinstance(payload, dict) else None
            if isinstance(models, list):
                for item in models:
                    if not isinstance(item, dict):
                        continue
                    slug = str(item.get("slug") or item.get("id") or "").strip()
                    vis = str(item.get("visibility") or "").strip().lower()
                    if slug and vis not in {"hide", "hidden"}:
                        found.append(slug)
    return list(dict.fromkeys(found))


def get_codex_model_ids(access_token: str | None = None, base_url: str | None = None) -> list[str]:
    """Return available Codex model slugs (live endpoint when a JWT token is provided, else curated fallback)."""
    token = str(access_token or "").strip()
    target_base = (base_url or _codex_base_url()).rstrip("/")
    if token and not token.startswith("sk-"):
        live = _fetch_live_codex_models(token, target_base)
        if live:
            return live
    merged = _read_local_codex_cache_models() + list(DEFAULT_CODEX_MODELS)
    return list(dict.fromkeys(merged))
