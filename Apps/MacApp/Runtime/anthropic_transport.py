"""Native MoMo Claude Code OAuth credentials and Anthropic Messages API transport.

Owns:
- Claude Code CLI lookup (`find_claude_code_cli`) and credential discovery / locked single-use
  OAuth refresh across `~/.claude/.credentials.json` and macOS Keychain (`Claude Code-credentials`).
- Anthropic Messages SDK client construction (`build_anthropic_client`) with OAuth Claude Code
  identity headers, Kimi/MiniMax/Azure endpoint handling, and `sdk.Omit()` dual-auth guards.
- OpenAI-style messages/tools conversion (`build_anthropic_kwargs`) with orphaned tool_use/tool_result
  stripping, third-party base_url OAuth guard, and streaming message helper (`create_anthropic_message`)
  with MiniMax `usage: null` normalization.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
import errno
import fcntl
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from codex_transport import get_proxy_for_base_url, normalize_proxy_env_vars

CLAUDE_MODELS: tuple[str, ...] = (
    "claude-fable-5.1",
    "claude-fable-5",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-opus-4-5-20251101",
    "claude-sonnet-4-5-20250929",
    "claude-opus-4-20250514",
    "claude-sonnet-4-20250514",
    "claude-haiku-4-5-20251001",
)

_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
_OAUTH_TOKEN_URLS = (
    "https://platform.claude.com/v1/oauth/token",
    "https://console.anthropic.com/v1/oauth/token",
)
# Anthropic 429s token-endpoint requests whose UA starts with `claude-code/`.
_OAUTH_TOKEN_USER_AGENT = "axios/1.7.9"
_CLAUDE_CODE_KEYCHAIN_SERVICE = "Claude Code-credentials"
_CLAUDE_CODE_NAMES = ("claude", "claude-code")
_CLAUDE_CODE_PREFIXES = (
    "~/.local/bin",
    "~/.claude/local",
    "~/bin",
    "~/.npm-global/bin",
    "~/.bun/bin",
    "~/.volta/bin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
)
_CLAUDE_CODE_VERSION_FALLBACK = "2.1.74"
_CLAUDE_CODE_SYSTEM_PREFIX = "You are Claude Code, Anthropic's official CLI for Claude."
_MCP_TOOL_PREFIX = "mcp__"

_TOOL_STREAMING_BETA = "fine-grained-tool-streaming-2025-05-14"
_COMMON_BETAS = ["interleaved-thinking-2025-05-14", _TOOL_STREAMING_BETA]
_CONTEXT_1M_BETA = "context-1m-2025-08-07"
_OAUTH_ONLY_BETAS = ["claude-code-20250219", "oauth-2025-04-20"]

_MINIMAX_ANTHROPIC_PREFIXES = (
    "https://api.minimax.io/anthropic",
    "https://api.minimaxi.com/anthropic",
)
_LEGACY_MANUAL_THINKING_CLAUDE = (
    "claude-3",
    "claude-opus-4-0",
    "claude-opus-4.0",
    "claude-opus-4-1",
    "claude-opus-4.1",
    "claude-sonnet-4-0",
    "claude-sonnet-4.0",
    "claude-opus-4-2025",
    "claude-sonnet-4-2025",
    "claude-opus-4-5",
    "claude-opus-4.5",
    "claude-sonnet-4-5",
    "claude-sonnet-4.5",
    "claude-haiku-4-5",
    "claude-haiku-4.5",
)
_MANDATORY_THINKING_CLAUDE = ("claude-fable", "claude-opus-5-5", "claude-opus-5.5")
_BETWEEN_TOOLS_OFF_CLAUDE = ("claude-sonnet-5-5", "claude-sonnet-5.5")
_OUTPUT_LIMITS = {
    "claude-fable": 128_000,
    "claude-sonnet-5": 128_000,
    "claude-opus-4-8": 128_000,
    "claude-opus-4-7": 128_000,
    "claude-opus-4-6": 128_000,
    "claude-sonnet-4-6": 64_000,
    "claude-opus-4-5": 64_000,
    "claude-sonnet-4-5": 64_000,
    "claude-haiku-4-5": 64_000,
    "claude-opus-4": 32_000,
    "claude-sonnet-4": 64_000,
    "claude-3-7-sonnet": 128_000,
    "claude-3-5-sonnet": 8_192,
    "claude-3-5-haiku": 8_192,
    "claude-3-opus": 4_096,
    "claude-3-sonnet": 4_096,
    "claude-3-haiku": 4_096,
    "minimax": 131_072,
    "qwen3": 65_536,
}

_KEYCHAIN_ATTR = r'(?:0x(?P<hex>[0-9A-Fa-f]+)\b.*|"(?P<text>.*)")'
_claude_code_version_cache: str | None = None
_DEAD_REFRESH_FINGERPRINTS: set[str] = set()
_DEAD_REFRESH_LOCK = threading.Lock()


class AnthropicAuthError(RuntimeError):
    """Structured Claude / Anthropic OAuth error."""

    relogin_required = True


def is_oauth_token(key: str) -> bool:
    """True for Anthropic OAuth/setup tokens (`sk-ant-oat*`, `eyJ*`, `cc-*`); False for Console API keys."""
    if not key or key.startswith(("sk-ant-api", "sk-ant-usr", "sk-ant-svc", "sk-ant-admin")):
        return False
    return key.startswith(("sk-ant-", "eyJ", "cc-"))


_is_oauth_token = is_oauth_token


def find_claude_code_cli(command: str = "claude") -> str | None:
    """Locate Claude Code CLI on PATH or well-known macOS user install prefixes."""
    if command not in _CLAUDE_CODE_NAMES:
        return None
    hit = shutil.which(command)
    if hit:
        return hit
    for prefix in _CLAUDE_CODE_PREFIXES:
        candidate = os.path.join(os.path.expanduser(prefix), command)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _get_claude_code_version() -> str:
    global _claude_code_version_cache
    if _claude_code_version_cache is not None:
        return _claude_code_version_cache
    for name in _CLAUDE_CODE_NAMES:
        cmd = find_claude_code_cli(name)
        if not cmd:
            continue
        with suppress(OSError, subprocess.SubprocessError):
            res = subprocess.run(
                [cmd, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                version = res.stdout.strip().split()[0]
                if version and version[0].isdigit():
                    _claude_code_version_cache = version
                    return version
    _claude_code_version_cache = _CLAUDE_CODE_VERSION_FALLBACK
    return _claude_code_version_cache


def claude_code_credentials_path() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    root = Path(override).expanduser() if override else Path.home() / ".claude"
    return root / ".credentials.json"


def _normalize_oauth_record(data: Any, source: str) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    oauth = data.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return None
    access = str(oauth.get("accessToken") or "").strip()
    if not access:
        return None
    return {
        "accessToken": access,
        "refreshToken": str(oauth.get("refreshToken") or "").strip(),
        "expiresAt": oauth.get("expiresAt", 0) or 0,
        "source": source,
    }


def _decode_keychain_attr(match: re.Match[str] | None) -> str:
    if match is None:
        return ""
    if match.group("hex"):
        try:
            return bytes.fromhex(match.group("hex")).decode("utf-8")
        except ValueError:
            return ""
    return match.group("text") or ""


def _read_keychain_payload() -> dict[str, Any] | None:
    if platform.system() != "Darwin":
        return None
    try:
        res = subprocess.run(
            ["security", "find-generic-password", "-s", _CLAUDE_CODE_KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        parsed = json.loads(res.stdout.strip())
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _find_keychain_item() -> tuple[str, dict[str, Any]] | None:
    if platform.system() != "Darwin":
        return None
    try:
        res = subprocess.run(
            ["security", "find-generic-password", "-s", _CLAUDE_CODE_KEYCHAIN_SERVICE, "-g"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    account = _decode_keychain_attr(re.search(r'^\s*"acct"<blob>=' + _KEYCHAIN_ATTR + r"\s*$", res.stdout, re.MULTILINE))
    raw = _decode_keychain_attr(re.search(r"^password: " + _KEYCHAIN_ATTR + r"\s*$", res.stderr, re.MULTILINE))
    if not account or not raw:
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    return (account, payload) if isinstance(payload, dict) else None


def _coerce_expires_ms(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if math.isfinite(raw) else 0
    if isinstance(raw, str):
        with suppress(ValueError):
            parsed = float(raw.strip())
            return int(parsed) if math.isfinite(parsed) else 0
    return 0


def is_claude_code_token_valid(creds: dict[str, Any]) -> bool:
    expires_at = _coerce_expires_ms(creds.get("expiresAt", 0))
    return int(time.time() * 1000) < (expires_at - 60_000) if expires_at > 0 else bool(creds.get("accessToken"))


def read_claude_code_credentials() -> dict[str, Any] | None:
    """Read Claude Code OAuth credentials from macOS Keychain and/or `~/.claude/.credentials.json`."""
    kc_payload = _read_keychain_payload()
    kc_creds = _normalize_oauth_record(kc_payload, "macos_keychain") if kc_payload else None

    file_creds: dict[str, Any] | None = None
    cred_path = claude_code_credentials_path()
    if cred_path.is_file():
        with suppress(OSError, ValueError):
            file_creds = _normalize_oauth_record(
                json.loads(cred_path.read_text(encoding="utf-8-sig")),
                "claude_code_credentials_file",
            )

    if not (kc_creds and file_creds):
        return kc_creds or file_creds
    kc_valid = is_claude_code_token_valid(kc_creds)
    file_valid = is_claude_code_token_valid(file_creds)
    if kc_valid != file_valid:
        return kc_creds if kc_valid else file_creds
    return kc_creds if _coerce_expires_ms(kc_creds.get("expiresAt", 0)) >= _coerce_expires_ms(file_creds.get("expiresAt", 0)) else file_creds


@contextmanager
def _credentials_lock(cred_path: Path, timeout_seconds: float = 25.0):
    lock_path = cred_path.with_name(cred_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout_seconds
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        yield
    finally:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


def _atomic_write_credentials_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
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


def _mirror_to_keychain(access_token: str, refresh_token: str, expires_at_ms: int, *, spent_refresh_token: str) -> bool:
    """Update Claude Code's macOS Keychain item if it held the spent refresh token; return True if updated."""
    if platform.system() != "Darwin" or not spent_refresh_token:
        return False
    try:
        item = _find_keychain_item()
        if item is None:
            return False
        account, existing = item
        oauth = existing.get("claudeAiOauth")
        if not isinstance(oauth, dict) or oauth.get("refreshToken") != spent_refresh_token:
            return False
        merged = dict(existing)
        merged_oauth = dict(oauth)
        merged_oauth.update({"accessToken": access_token, "refreshToken": refresh_token, "expiresAt": expires_at_ms})
        merged["claudeAiOauth"] = merged_oauth
        quoted_acct = '"' + account.replace("\\", "\\\\").replace('"', '\\"') + '"'
        quoted_svc = '"' + _CLAUDE_CODE_KEYCHAIN_SERVICE.replace("\\", "\\\\").replace('"', '\\"') + '"'
        encoded = json.dumps(merged, separators=(",", ":"), ensure_ascii=True).encode("utf-8").hex()
        line = f"add-generic-password -U -a {quoted_acct} -s {quoted_svc} -X {encoded}\n"
        res = subprocess.run(
            ["security", "-i"],
            input=line,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _refresh_claude_code_token(creds: dict[str, Any]) -> str | None:
    cred_path = claude_code_credentials_path()
    try:
        with _credentials_lock(cred_path):
            current = read_claude_code_credentials() or {}
            current_token = str(current.get("accessToken") or "").strip()
            if (
                current_token
                and current_token != creds.get("accessToken", "")
                and _coerce_expires_ms(current.get("expiresAt", 0)) > 0
                and is_claude_code_token_valid(current)
            ):
                return current_token

            refresh_token = str(current.get("refreshToken") or creds.get("refreshToken") or "").strip()
            if not refresh_token:
                return None
            fp = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()[:32]
            with _DEAD_REFRESH_LOCK:
                if fp in _DEAD_REFRESH_FINGERPRINTS:
                    return None

            body = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": _OAUTH_CLIENT_ID,
            }).encode("utf-8")
            result: dict[str, Any] | None = None
            for endpoint in _OAUTH_TOKEN_URLS:
                req = urllib.request.Request(
                    endpoint,
                    data=body,
                    method="POST",
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "User-Agent": _OAUTH_TOKEN_USER_AGENT,
                    },
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        parsed = json.loads(resp.read().decode("utf-8"))
                        if isinstance(parsed, dict) and parsed.get("access_token"):
                            result = parsed
                            break
                except urllib.error.HTTPError as exc:
                    err_code = ""
                    with suppress(OSError, ValueError):
                        err_body = json.loads(exc.read().decode("utf-8") or "{}")
                        if isinstance(err_body, dict):
                            err_code = str(err_body.get("error") or "")
                    if exc.code in (400, 401) and err_code in {"invalid_grant", "invalid_token", "refresh_token_reused"}:
                        with _DEAD_REFRESH_LOCK:
                            _DEAD_REFRESH_FINGERPRINTS.add(fp)
                        return None
                except (OSError, ValueError):
                    continue

            if not result:
                return None
            new_access = str(result.get("access_token") or "").strip()
            new_refresh = str(result.get("refresh_token") or "").strip() or refresh_token
            expires_in = int(result.get("expires_in") or 3600)
            expires_at_ms = int(time.time() * 1000) + expires_in * 1000

            # Mirror to macOS Keychain regardless of `.credentials.json` health so single-use
            # rotations from Keychain-backed Claude Code >=2.1.114 are never lost on file errors.
            kc_existing = _read_keychain_payload()
            kc_mirrored = _mirror_to_keychain(
                new_access,
                new_refresh,
                expires_at_ms,
                spent_refresh_token=refresh_token,
            )

            file_committed = False
            try:
                existing: dict[str, Any] = {}
                if cred_path.is_file():
                    parsed_file = json.loads(cred_path.read_text(encoding="utf-8-sig"))
                    if isinstance(parsed_file, dict):
                        existing = parsed_file
                elif isinstance(kc_existing, dict):
                    existing = dict(kc_existing)
                prev_oauth = existing.get("claudeAiOauth")
                oauth_data = dict(prev_oauth) if isinstance(prev_oauth, dict) else {}
                oauth_data.update({
                    "accessToken": new_access,
                    "refreshToken": new_refresh,
                    "expiresAt": expires_at_ms,
                })
                existing["claudeAiOauth"] = oauth_data
                _atomic_write_credentials_file(cred_path, existing)
                file_committed = True
            except (OSError, ValueError):
                file_committed = False

            if not (file_committed or kc_mirrored):
                # Refresh POST spent the single-use token, but neither store persisted the replacement:
                # fail closed and mark the spent token dead so callers never replay it.
                with _DEAD_REFRESH_LOCK:
                    _DEAD_REFRESH_FINGERPRINTS.add(fp)
                return None
            return new_access
    except (OSError, ValueError):
        return None


def resolve_anthropic_credentials(
    model: str | None = None,
    *,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Resolve Claude subscription / Anthropic credentials for runtime execution and verification."""
    del model
    resolved_base = (base_url or os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").strip().rstrip("/")
    creds = read_claude_code_credentials()
    if creds:
        if is_claude_code_token_valid(creds):
            return {
                "provider": "anthropic",
                "api_mode": "anthropic_messages",
                "base_url": resolved_base,
                "api_key": creds["accessToken"],
                "source": creds.get("source") or "claude_code",
            }
        refreshed = _refresh_claude_code_token(creds)
        if refreshed:
            return {
                "provider": "anthropic",
                "api_mode": "anthropic_messages",
                "base_url": resolved_base,
                "api_key": refreshed,
                "source": "claude_code_refreshed",
            }

    for env_key in ("ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return {
                "provider": "anthropic",
                "api_mode": "anthropic_messages",
                "base_url": resolved_base,
                "api_key": val,
                "source": env_key,
            }
    raise AnthropicAuthError("请先通过 Claude Code 登录 Claude 订阅账号。")


def _parsed_hostname(base_url: str | None) -> str:
    text = str(base_url or "").strip()
    if not text:
        return ""
    return (urllib.parse.urlparse(text).hostname or "").lower()


def _host_matches_domain(hostname: str, domain: str) -> bool:
    return bool(hostname) and (hostname == domain or hostname.endswith("." + domain))


def _normalized_url(base_url: str | None) -> str:
    return str(base_url or "").strip().rstrip("/").lower()


def _is_kimi_coding(base_url: str | None) -> bool:
    return _normalized_url(base_url).startswith("https://api.kimi.com/coding")


def _is_minimax(base_url: str | None) -> bool:
    return _normalized_url(base_url).startswith(_MINIMAX_ANTHROPIC_PREFIXES)


def _is_azure(base_url: str | None) -> bool:
    return _host_matches_domain(_parsed_hostname(base_url), "azure.com")


def _is_third_party(base_url: str | None) -> bool:
    host = _parsed_hostname(base_url)
    return bool(host) and not _host_matches_domain(host, "anthropic.com")


def _requires_bearer(base_url: str | None) -> bool:
    return _is_minimax(base_url) or _is_azure(base_url)


def _common_betas(base_url: str | None) -> list[str]:
    betas = list(_COMMON_BETAS)
    if _is_azure(base_url):
        betas.append(_CONTEXT_1M_BETA)
    if _is_minimax(base_url):
        return [b for b in betas if b not in (_TOOL_STREAMING_BETA, _CONTEXT_1M_BETA)]
    return betas


def build_anthropic_client(api_key: str, base_url: str | None = None, timeout: float | None = None) -> Any:
    """Create an `anthropic.Anthropic` client sending exactly one auth header (never dual-auth)."""
    import anthropic as sdk

    normalize_proxy_env_vars()
    read_timeout = float(timeout) if isinstance(timeout, (int, float)) and timeout > 0 else 900.0
    timeout_arg: Any = (
        sdk.Timeout(timeout=read_timeout, connect=10.0) if hasattr(sdk, "Timeout") else read_timeout
    )
    kwargs: dict[str, Any] = {
        "timeout": timeout_arg,
        "max_retries": 0,
    }
    normalized_base = re.sub(r"/v1/?$", "", str(base_url or "").strip().rstrip("/"))
    target_url = normalized_base or "https://api.anthropic.com"
    if normalized_base:
        kwargs["base_url"] = normalized_base
        if _is_azure(normalized_base) and "api-version" not in normalized_base:
            kwargs["default_query"] = {"api-version": "2025-04-15"}
    if hasattr(sdk, "DefaultHttpxClient"):
        proxy = get_proxy_for_base_url(target_url)
        http_mod_name = sdk.DefaultHttpxClient.__mro__[1].__module__.split(".")[0]
        http_mod = importlib.import_module(http_mod_name)
        transport_cls = getattr(http_mod, "HTTPTransport", None)
        if transport_cls is not None:
            transport = transport_cls(proxy=proxy) if proxy is not None else transport_cls()
            kwargs["http_client"] = sdk.DefaultHttpxClient(transport=transport, timeout=timeout_arg)

    betas = _common_betas(normalized_base)
    if _is_kimi_coding(base_url):
        style = "kimi"
    elif _requires_bearer(normalized_base):
        style = "bearer"
    elif _is_third_party(base_url):
        style = "api_key"
    elif is_oauth_token(api_key):
        style = "oauth"
    else:
        style = "api_key"

    if style in ("bearer", "oauth"):
        kwargs["auth_token"] = api_key
    else:
        kwargs["api_key"] = api_key

    full_betas = betas + _OAUTH_ONLY_BETAS if style == "oauth" else betas
    headers: dict[str, Any] = {}
    if full_betas:
        headers["anthropic-beta"] = ",".join(full_betas)
    if style == "kimi":
        headers["User-Agent"] = "MoMoAgent/1.0"
    elif style == "oauth":
        headers["user-agent"] = f"claude-code/{_get_claude_code_version()} (external, cli)"
        headers["x-app"] = "cli"

    # Prevent the Anthropic SDK from filling the other auth header from ambient env vars.
    if "api_key" in kwargs and "auth_token" not in kwargs:
        headers["Authorization"] = sdk.Omit()
    elif "auth_token" in kwargs and "api_key" not in kwargs:
        headers["X-Api-Key"] = sdk.Omit()
    if headers:
        kwargs["default_headers"] = headers
    return sdk.Anthropic(**kwargs)


def _normalize_model_name(model: str) -> str:
    if model.lower().startswith("anthropic/"):
        model = model[len("anthropic/") :]
    if model.lower().startswith("claude-"):
        model = model.replace(".", "-")
    return model


def _sanitize_tool_id(tool_id: Any) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", str(tool_id or ""))
    return cleaned or "tool_0"


def _strip_nullable_unions(schema: Any) -> Any:
    if isinstance(schema, list):
        return [_strip_nullable_unions(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if isinstance(schema.get("anyOf"), list):
        non_null = [branch for branch in schema["anyOf"] if not (isinstance(branch, dict) and branch.get("type") == "null")]
        if len(non_null) == 1 and isinstance(non_null[0], dict):
            merged = {k: v for k, v in schema.items() if k != "anyOf"}
            merged.update(non_null[0])
            return _strip_nullable_unions(merged)
    return {k: _strip_nullable_unions(v) for k, v in schema.items()}


def _convert_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        raw_schema = _strip_nullable_unions(fn.get("parameters") or {})
        if not isinstance(raw_schema, dict):
            raw_schema = {"type": "object", "properties": {}}
        for banned in ("oneOf", "allOf", "anyOf"):
            raw_schema.pop(banned, None)
        raw_schema.setdefault("type", "object")
        if raw_schema.get("type") == "object" and not isinstance(raw_schema.get("properties"), dict):
            raw_schema["properties"] = {}
        converted.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "input_schema": raw_schema,
        })
    return converted


def _convert_content_part(part: Any) -> dict[str, Any] | None:
    if part is None:
        return None
    if not isinstance(part, dict):
        text = str(part)
        return {"type": "text", "text": text} if text.strip() else None
    ptype = part.get("type")
    if ptype in ("text", "input_text"):
        text = str(part.get("text") or "")
        return {"type": "text", "text": text} if text.strip() else None
    if ptype in ("image_url", "input_image"):
        img = part.get("image_url")
        url = (img.get("url", "") if isinstance(img, dict) else str(img or "")).strip()
        if not url:
            return None
        if url.startswith("data:"):
            header, _, data = url.partition(",")
            mime = header[len("data:") :].split(";", 1)[0].strip().lower()
            if mime == "image/jpg":
                mime = "image/jpeg"
            if not mime.startswith("image/"):
                mime = "image/jpeg"
            return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}
        return {"type": "image", "source": {"type": "url", "url": url}}
    return dict(part)


def _strip_orphaned_tool_blocks(result: list[dict[str, Any]]) -> None:
    """Ensure every `tool_use` has a matching `tool_result` in the immediately following `user` message."""
    for i, msg in enumerate(result):
        if msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            continue
        tool_use_ids = {b.get("id") for b in msg["content"] if isinstance(b, dict) and b.get("type") == "tool_use"}
        if not tool_use_ids:
            continue
        next_result_ids: set[Any] = set()
        if i + 1 < len(result):
            nxt = result[i + 1]
            if nxt.get("role") == "user" and isinstance(nxt.get("content"), list):
                next_result_ids = {
                    b.get("tool_use_id")
                    for b in nxt["content"]
                    if isinstance(b, dict) and b.get("type") == "tool_result"
                }
        orphaned = tool_use_ids - next_result_ids
        if orphaned:
            kept = [b for b in msg["content"] if not (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") in orphaned)]
            msg["content"] = kept or [{"type": "text", "text": "(tool call removed)"}]

    for i, msg in enumerate(result):
        if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
            continue
        prev_ids: set[Any] = set()
        if i > 0:
            prev = result[i - 1]
            if prev.get("role") == "assistant" and isinstance(prev.get("content"), list):
                prev_ids = {
                    b.get("id") for b in prev["content"] if isinstance(b, dict) and b.get("type") == "tool_use"
                }
        kept = [
            b
            for b in msg["content"]
            if not (isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") not in prev_ids)
        ]
        if len(kept) != len(msg["content"]):
            msg["content"] = kept or [{"type": "text", "text": "(tool result removed)"}]


def _convert_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    system_blocks: list[dict[str, Any]] = []
    converted: list[dict[str, Any]] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                system_blocks.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for part in content:
                    blk = _convert_content_part(part)
                    if blk and blk.get("type") == "text":
                        system_blocks.append(blk)
            continue

        if role == "tool":
            tool_result = {
                "type": "tool_result",
                "tool_use_id": _sanitize_tool_id(msg.get("tool_call_id")),
                "content": (content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)) or "(no output)",
            }
            if converted and converted[-1]["role"] == "user" and isinstance(converted[-1]["content"], list):
                converted[-1]["content"].append(tool_result)
            else:
                converted.append({"role": "user", "content": [tool_result]})
            continue

        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            if isinstance(content, list):
                for part in content:
                    blk = _convert_content_part(part)
                    if blk:
                        blocks.append(blk)
            elif isinstance(content, str) and content.strip():
                blocks.append({"type": "text", "text": content})
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except ValueError:
                    parsed_args = {}
                if not isinstance(parsed_args, dict):
                    parsed_args = {}
                blocks.append({
                    "type": "tool_use",
                    "id": _sanitize_tool_id(tc.get("id")),
                    "name": str(fn.get("name") or ""),
                    "input": parsed_args,
                })
            converted.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(empty)"}]})
            continue

        if isinstance(content, list):
            blocks = [b for b in (_convert_content_part(p) for p in content) if b is not None]
            converted.append({"role": "user", "content": blocks or [{"type": "text", "text": "(empty message)"}]})
        else:
            text = str(content or "")
            converted.append({"role": "user", "content": text if text.strip() else "(empty message)"})

    merged: list[dict[str, Any]] = []
    for item in converted:
        if merged and merged[-1]["role"] == item["role"]:
            prev = merged[-1]["content"]
            curr = item["content"]
            prev_blocks = [{"type": "text", "text": prev}] if isinstance(prev, str) else list(prev)
            curr_blocks = [{"type": "text", "text": curr}] if isinstance(curr, str) else list(curr)
            merged[-1]["content"] = prev_blocks + curr_blocks
        else:
            merged.append(item)

    if not merged or merged[0]["role"] != "user":
        merged.insert(0, {"role": "user", "content": "(empty message)"})
    _strip_orphaned_tool_blocks(merged)
    return system_blocks, merged


def _wire_tool_name(name: str) -> str:
    if name.startswith(_MCP_TOOL_PREFIX):
        return name
    return _MCP_TOOL_PREFIX + name.removeprefix("mcp_")


def _max_output_tokens(requested: int | None, model: str) -> int:
    if isinstance(requested, int) and not isinstance(requested, bool) and requested > 0:
        return requested
    m = model.lower().replace(".", "-")
    best = max((k for k in _OUTPUT_LIMITS if k in m), key=len, default=None)
    return _OUTPUT_LIMITS[best] if best else 128_000


def _thinking_kwargs(reasoning_config: dict[str, Any], model: str) -> dict[str, Any]:
    m = model.lower()
    if reasoning_config.get("enabled") is False:
        if any(s in m for s in _BETWEEN_TOOLS_OFF_CLAUDE):
            return {"thinking": {"type": "between_tools"}}
        is_adaptive_claude = "claude" in m and not any(s in m for s in _LEGACY_MANUAL_THINKING_CLAUDE)
        is_mandatory = any(s in m for s in _MANDATORY_THINKING_CLAUDE)
        return {"thinking": {"type": "disabled"}} if (is_adaptive_claude and not is_mandatory) else {}
    return {}


def build_anthropic_kwargs(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    max_tokens: int | None,
    reasoning_config: dict[str, Any] | None = None,
    *,
    tool_choice: str | None = None,
    is_oauth: bool = False,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Build Anthropic Messages API kwargs from OpenAI-shaped messages and tools."""
    system_blocks, anthropic_messages = _convert_messages(messages)
    anthropic_tools = _convert_tools(tools)
    normalized_model = _normalize_model_name(model)
    effective_max_tokens = _max_output_tokens(max_tokens, normalized_model)
    # Never apply Claude Code OAuth identity or `mcp__` tool renaming on third-party relays
    # (e.g. MiniMax Coding Plan JWTs starting with `eyJ...`).
    effective_oauth = bool(is_oauth and not _is_third_party(base_url))

    if effective_oauth:
        system_blocks = [{"type": "text", "text": _CLAUDE_CODE_SYSTEM_PREFIX}, *system_blocks]
        for tool in anthropic_tools:
            tool["name"] = _wire_tool_name(tool["name"])
        for msg in anthropic_messages:
            if isinstance(msg.get("content"), list):
                for blk in msg["content"]:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use" and blk.get("name"):
                        blk["name"] = _wire_tool_name(str(blk["name"]))

    kwargs: dict[str, Any] = {
        "model": normalized_model,
        "messages": anthropic_messages,
        "max_tokens": effective_max_tokens,
    }
    if system_blocks:
        kwargs["system"] = system_blocks
    if anthropic_tools and tool_choice != "none":
        kwargs["tools"] = anthropic_tools
        if tool_choice in (None, "auto"):
            kwargs["tool_choice"] = {"type": "auto"}
        elif tool_choice == "required":
            kwargs["tool_choice"] = {"type": "any"}
        else:
            kwargs["tool_choice"] = {
                "type": "tool",
                "name": _wire_tool_name(tool_choice) if effective_oauth else tool_choice,
            }
    if isinstance(reasoning_config, dict):
        kwargs.update(_thinking_kwargs(reasoning_config, normalized_model))
    return kwargs


class _UsageNormalizingStream:
    """Fill `usage: null` on MiniMax Anthropic-compatible SSE frames before SDK accumulation."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __iter__(self):
        from anthropic.types import MessageDeltaUsage, Usage

        output_tokens = 0
        for event in self._inner:
            etype = getattr(event, "type", None)
            if etype == "message_start":
                message = getattr(event, "message", None)
                usage = getattr(message, "usage", None)
                if message is not None and usage is None:
                    message.usage = Usage(input_tokens=0, output_tokens=0)
                elif usage is not None:
                    output_tokens = getattr(usage, "output_tokens", 0) or 0
            elif etype == "message_delta" and getattr(event, "usage", None) is None:
                event.usage = MessageDeltaUsage(output_tokens=output_tokens)
            yield event


def create_anthropic_message(client: Any, api_kwargs: dict[str, Any], *, prefer_stream: bool = True) -> Any:
    """Invoke Anthropic Messages API, preferring streaming with fallback to `messages.create()`."""
    clean_kwargs = {k: v for k, v in api_kwargs.items() if k != "stream"}
    messages_api = getattr(client, "messages", None)
    stream_fn = getattr(messages_api, "stream", None)
    if prefer_stream and callable(stream_fn):
        try:
            with stream_fn(**clean_kwargs) as stream:
                raw = getattr(stream, "_raw_stream", None)
                if raw is not None and hasattr(raw, "__iter__"):
                    stream._raw_stream = _UsageNormalizingStream(raw)
                saw_stop = False
                for event in stream:
                    if getattr(event, "type", None) == "message_stop":
                        saw_stop = True
                if not saw_stop:
                    raise RuntimeError("Anthropic Messages stream ended before message_stop.")
                return stream.get_final_message()
        except TimeoutError:
            raise
        except Exception as exc:
            err_lower = str(exc).lower()
            if not (("stream" in err_lower and "not supported" in err_lower) or "unexpected event order" in err_lower):
                raise
    return messages_api.create(**clean_kwargs)
