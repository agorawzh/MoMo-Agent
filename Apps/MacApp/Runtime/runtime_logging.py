"""Unified privacy-safe runtime logging, size-based rotation, and secret redaction for MoMo Agent.

Designed to work cleanly with macOS desktop process launches where stdout/stderr are
redirected to `runtime/desktop-momo_agent.log` or `runtime/desktop-access_server.log`,
as well as terminal/test invocations where stderr is a TTY or buffer.
"""
from __future__ import annotations

from contextlib import suppress
from datetime import datetime
import logging
import os
from pathlib import Path
import platform
import plistlib
import re
import sys
import threading
from typing import Any
from urllib.parse import urlsplit

DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB per generation
DEFAULT_LOG_BACKUP_COUNT = 3
DEFAULT_LOG_LINE_MAX_CHARS = 4000

_LOG_HANDLER_ATTR = "_momo_runtime_handler"

# Ordered redaction patterns: more specific secret forms first, generic KV patterns after.
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
_AUTH_SCHEME_RE = re.compile(
    r"(?i)\b(Bearer|Basic|Token)\s+([A-Za-z0-9._~+/=-]{12,})"
)
_KNOWN_SECRET_PREFIX_RE = re.compile(
    r"\b(?:"
    r"sk-ant-[A-Za-z0-9_-]{12,}"
    r"|sk-(?:proj-|svcacct-|live-|test-)?[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|m1_[0-9a-fA-F]{32}_[A-Za-z0-9_-]{16,}"
    r"|ya29\.[A-Za-z0-9._-]{20,}"
    r")\b"
)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{6,}\b"
)
_HEADER_SECRET_RE = re.compile(
    r"(?i)(\b(?:authorization|proxy-authorization|x-api-key|cookie|set-cookie)\b\s*[:=]\s*)"
    r"(?:(Bearer|Basic|Token)\s+)?(['\"]?)([^\r\n'\",;}{\s]{6,})\3"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(['\"]?\b(?:"
    r"api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"oauth[_-]?token|auth[_-]?token|device[_-]?token|routing[_-]?token|"
    r"session[_-]?token|bearer[_-]?token|bridge[_-]?secret|registration[_-]?key|"
    r"client[_-]?secret|secret[_-]?key|admin[_-]?secret|webhook[_-]?secret|"
    r"private[_-]?key|password|passwd|credential|"
    r"momo_llm_api_key|openai_api_key|anthropic_api_key|anthropic_oauth_token|gemini_api_key"
    r")\b['\"]?\s*[:=]\s*)"
    r"(['\"]?)([^'\"\s,&;}\]\r\n]{4,})\2"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:[a-z0-9_-]*(?:api_?key|token|secret|password|passwd|auth|sig|signature)|key)=)"
    r"([^&\s'\"<>]+)"
)
_USER_HOME_PATH_RE = re.compile(r"(/(?:Users|home)/)([^/\s'\":;,\)\]}]+)")

_NOISY_THIRD_PARTY_LOGGERS = (
    "httpx",
    "httpcore",
    "urllib3",
    "aiohttp.access",
    "openai",
    "anthropic",
    "asyncio",
)


def redact_text(text: str, *, max_len: int | None = None) -> str:
    """Redact API keys, Bearer/JWT tokens, cookies, PEM keys, and query secrets."""
    if not text:
        return ""
    out = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", out)
    out = _KNOWN_SECRET_PREFIX_RE.sub("[REDACTED]", out)
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    out = _HEADER_SECRET_RE.sub(
        lambda m: f"{m.group(1)}{(m.group(2) + ' ') if m.group(2) else ''}{m.group(3)}[REDACTED]{m.group(3)}",
        out,
    )
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]{m.group(2)}", out)
    out = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", out)
    if max_len is not None and len(out) > max_len:
        omitted = len(out) - max_len
        out = out[:max_len] + f"... [truncated {omitted} chars]"
    return out


def redact_paths(text: str) -> str:
    """Mask local macOS/Linux login usernames in filesystem paths for exported diagnostics."""
    if not text:
        return ""
    return _USER_HOME_PATH_RE.sub(r"\1<user>", text)


def safe_endpoint_host(raw_url: str | None) -> str:
    """Extract only `hostname[:port]` from an endpoint URL; never return credentials/path/query."""
    if not raw_url or not isinstance(raw_url, str):
        return ""
    cleaned = raw_url.strip()
    if not cleaned:
        return ""
    try:
        parts = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    except ValueError:
        return ""
    host = (parts.hostname or "").strip().lower()
    if not host:
        return ""
    with suppress(ValueError):
        port = parts.port
        if port and port not in (80, 443):
            return f"{host}:{port}"
    return host


def read_app_version_info(repo_root: Path | None = None) -> dict[str, str]:
    """Resolve app version & build from env, bundled Info.plist, or Config/App.xcconfig."""
    env_ver = os.environ.get("MOMO_APP_VERSION", "").strip()
    env_build = os.environ.get("MOMO_APP_BUILD", "").strip()
    if env_ver and env_build:
        return {"version": env_ver, "build": env_build}

    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[3]
    version = env_ver
    build = env_build

    # Bundled macOS app layout: <App>.app/Contents/Resources/AgentRuntime/Apps/MacApp/Runtime/...
    for parent in (root, *root.parents):
        if parent.name == "Contents":
            plist_path = parent / "Info.plist"
            if plist_path.is_file():
                with suppress(Exception):
                    with plist_path.open("rb") as fh:
                        info = plistlib.load(fh)
                    version = version or str(info.get("CFBundleShortVersionString") or "").strip()
                    build = build or str(info.get("CFBundleVersion") or "").strip()
            break

    if not version or not build:
        xcconfig = root / "Config/App.xcconfig"
        if xcconfig.is_file():
            with suppress(OSError):
                for raw_line in xcconfig.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if line.startswith("MARKETING_VERSION") and "=" in line and not version:
                        version = line.split("=", 1)[1].strip()
                    elif line.startswith("CURRENT_PROJECT_VERSION") and "=" in line and not build:
                        build = line.split("=", 1)[1].strip()

    return {"version": version or "unknown", "build": build or "0"}


def build_startup_banner(
    data: Path,
    *,
    engine: str,
    provider: str = "",
    model: str = "",
    base_url: str = "",
    repo_root: Path | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured, secret-free startup banner for desktop-momo_agent.log."""
    app_info = read_app_version_info(repo_root)
    mac_ver = ""
    if sys.platform == "darwin":
        with suppress(Exception):
            mac_ver = platform.mac_ver()[0]
    banner: dict[str, Any] = {
        "application": "MoMoAgent",
        "engine": engine,
        "app_version": app_info["version"],
        "app_build": app_info["build"],
        "macos_version": mac_ver or platform.platform(),
        "arch": platform.machine(),
        "python_version": platform.python_version(),
        "pid": os.getpid(),
        "started_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "provider": str(provider or ""),
        "model": str(model or ""),
        "endpoint_host": safe_endpoint_host(base_url),
        "data_directory": str(data),
    }
    if extra:
        for key, value in extra.items():
            if value is not None:
                banner[key] = value
    return banner


def rotate_log_file(
    path: Path,
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> bool:
    """Rotate `path` -> `path.1` .. `path.<backup_count>` when size >= `max_bytes`."""
    path = Path(path)
    if backup_count < 1 or max_bytes <= 0:
        return False
    try:
        if not path.is_file() or path.is_symlink():
            return False
        size = path.stat().st_size
    except OSError:
        return False
    if size < max_bytes:
        return False

    oldest = path.with_name(f"{path.name}.{backup_count}")
    with suppress(OSError):
        if oldest.exists():
            oldest.unlink()
    for idx in range(backup_count - 1, 0, -1):
        src = path.with_name(f"{path.name}.{idx}")
        dst = path.with_name(f"{path.name}.{idx + 1}")
        if src.exists():
            with suppress(OSError):
                os.replace(src, dst)
                os.chmod(dst, 0o600)
    first_backup = path.with_name(f"{path.name}.1")
    try:
        os.replace(path, first_backup)
        with suppress(OSError):
            os.chmod(first_backup, 0o600)
        return True
    except OSError:
        return False


def write_dsh_launch_header(
    log_fd: int,
    *,
    gateway_pid: int,
    provider: str,
    model: str,
    base_url: str = "",
    repo_root: Path | None = None,
) -> None:
    """Write a timestamped launch delimiter into `superagent/dsh.log` before spawning `dsh`."""
    app_info = read_app_version_info(repo_root)
    ts = datetime.now().astimezone().isoformat(timespec="milliseconds")
    host = safe_endpoint_host(base_url) or "-"
    header = (
        f"\n=== DSH start {ts} gateway_pid={gateway_pid} "
        f"app={app_info['version']}({app_info['build']}) "
        f"provider={provider or '-'} model={model or '-'} host={host} ===\n"
    )
    with suppress(OSError):
        os.write(log_fd, header.encode("utf-8", errors="replace"))


class SecretRedactingFormatter(logging.Formatter):
    """Consistent millisecond-timestamp formatter that redacts secrets and bounds line length."""

    def __init__(self, *, max_chars: int = DEFAULT_LOG_LINE_MAX_CHARS) -> None:
        super().__init__(
            fmt="%(asctime)s [%(levelname)s] [pid=%(process)d] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        self._max_chars = max_chars

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created).astimezone()
        base = dt.strftime(datefmt or "%Y-%m-%d %H:%M:%S")
        return f"{base}.{int(record.msecs):03d}"

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return redact_text(rendered, max_len=self._max_chars)


class RotatingStdioHandler(logging.StreamHandler):
    """StreamHandler to stderr that rotates the underlying log file via POSIX dup2 when oversized.

    When stderr is not pointing to `log_path` (e.g., interactive terminal, pipe, or unittest),
    rotation is skipped safely and writes continue normally to the stream.
    """

    def __init__(
        self,
        *,
        log_path: Path | None = None,
        max_bytes: int = DEFAULT_LOG_MAX_BYTES,
        backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
        check_interval: int = 200,
        stream: Any = None,
    ) -> None:
        super().__init__(stream if stream is not None else sys.stderr)
        self._log_path = Path(log_path) if log_path is not None else None
        self._max_bytes = max_bytes
        self._backup_count = backup_count
        self._check_interval = max(1, check_interval)
        self._emit_count = 0
        self._rotate_lock = threading.Lock()
        setattr(self, _LOG_HANDLER_ATTR, True)

    def _stderr_matches_log_path(self) -> bool:
        if self._log_path is None:
            return False
        try:
            fd = self.stream.fileno()
        except Exception:
            return False
        if fd != 2:
            return False
        try:
            fd_stat = os.fstat(fd)
            path_stat = self._log_path.stat()
            return fd_stat.st_ino == path_stat.st_ino and fd_stat.st_dev == path_stat.st_dev
        except OSError:
            return False

    def _maybe_rotate_stdio(self) -> None:
        if self._log_path is None:
            return
        with self._rotate_lock:
            if not self._stderr_matches_log_path():
                return
            try:
                if self._log_path.stat().st_size < self._max_bytes:
                    return
            except OSError:
                return
            with suppress(Exception):
                self.flush()
                sys.stdout.flush()
            if not rotate_log_file(self._log_path, max_bytes=self._max_bytes, backup_count=self._backup_count):
                return
            try:
                new_fd = os.open(self._log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            except OSError:
                return
            try:
                with suppress(OSError):
                    os.chmod(self._log_path, 0o600)
                # Rebind both stderr and stdout if stdout shared the rotated file inode.
                rebind_stdout = False
                with suppress(OSError):
                    s1 = os.fstat(1)
                    s2 = os.fstat(2)
                    rebind_stdout = (s1.st_ino == s2.st_ino and s1.st_dev == s2.st_dev)
                os.dup2(new_fd, 2)
                if rebind_stdout:
                    os.dup2(new_fd, 1)
            finally:
                os.close(new_fd)

    def emit(self, record: logging.LogRecord) -> None:
        self._emit_count += 1
        if self._log_path is not None and (self._emit_count % self._check_interval == 0):
            self._maybe_rotate_stdio()
        super().emit(record)


def _resolve_log_level(default: int) -> int:
    raw = os.environ.get("MOMO_LOG_LEVEL", "").strip().upper()
    if not raw:
        return default
    level = getattr(logging, raw, None)
    return level if isinstance(level, int) else default


def configure_runtime_logging(
    service_name: str,
    *,
    log_path: Path | None = None,
    level: int = logging.INFO,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
    stream: Any = None,
) -> logging.Logger:
    """Configure root logging with millisecond timestamps, secret redaction, and safe rotation."""
    resolved_level = _resolve_log_level(level)
    root = logging.getLogger()

    # Replace any previously installed MoMo runtime handler to remain idempotent across re-init/tests.
    for existing in list(root.handlers):
        if getattr(existing, _LOG_HANDLER_ATTR, False):
            root.removeHandler(existing)
            with suppress(Exception):
                existing.close()

    handler = RotatingStdioHandler(
        log_path=log_path,
        max_bytes=max_bytes,
        backup_count=backup_count,
        stream=stream,
    )
    handler.setLevel(resolved_level)
    handler.setFormatter(SecretRedactingFormatter())
    root.setLevel(resolved_level)
    root.addHandler(handler)

    if resolved_level > logging.DEBUG:
        for noisy in _NOISY_THIRD_PARTY_LOGGERS:
            logging.getLogger(noisy).setLevel(logging.WARNING)

    return logging.getLogger(service_name)
