"""Antigravity (`agy`) CLI discovery, Google subscription auth, model catalog, and quota inspection."""
from __future__ import annotations

from collections.abc import Callable
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from backends.protocols import AuthStatus, ModelSetupError, QuotaBucket, QuotaSnapshot
from provider_notice import classify_provider_issue, record_provider_issue

DEFAULT_AGY_MODELS: tuple[str, ...] = (
    "gemini-4-neon-high",
    "gemini-4-neon-medium",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-low",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
)

# Shared end-to-end budget across `resolve_credentials` + `probe` + process teardown,
# staying strictly inside Swift's 60s `verify` watchdog (`DesktopModelConnection.swift`).
VERIFY_TOTAL_BUDGET_SECONDS = 52.0

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
_TRUSTED_AUTH_HOST = "accounts.google.com"
_TRUSTED_AUTH_PATHS = frozenset({"/o/oauth2/auth", "/o/oauth2/v2/auth"})

_TRANSIENT_NETWORK_HINTS = (
    "timed out",
    "timeout",
    "connection refused",
    "connection reset",
    "econnreset",
    "enotfound",
    "eai_again",
    "network is unreachable",
    "temporary failure in name resolution",
    "could not resolve host",
    "tls handshake",
    "eof",
    "proxy",
    "socket hang up",
)

_UNAUTH_HINTS = (
    "not logged in",
    "login required",
    "unauthenticated",
    "no credentials",
    "invalid_grant",
    "please run",
    "sign in",
    "unauthorized",
    "401",
)


def _is_transient_network_error(text: str) -> bool:
    low = (text or "").lower()
    if any(h in low for h in _UNAUTH_HINTS):
        return False
    return any(h in low for h in _TRANSIENT_NETWORK_HINTS)


def find_agy_binary(explicit: str | None = None) -> str | None:
    """Locate the official local `agy` CLI binary without probing undocumented services."""
    pinned = (explicit or os.environ.get("MOMO_AGY_BIN") or "").strip()
    if pinned:
        path = Path(pinned).expanduser()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    candidates: list[str] = []
    which_hit = shutil.which("agy")
    if which_hit:
        candidates.append(which_hit)
    home = Path.home()
    candidates.extend([
        str(home / ".local/bin/agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ])
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def parse_agy_models_output(raw_stdout: str, *, gemini_only: bool = True) -> list[str]:
    """Parse `agy models` stdout (`<model_id>\\t<Display Name>` or whitespace-aligned columns).

    Defaults to `gemini_only=True` because official `agy acp` restricts non-IDE ACP clients to
    Gemini models (filtering out Claude/third-party entries that would fail at `verify` time).
    """
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_stdout or "")
    models: list[str] = []
    seen: set[str] = set()
    for raw_line in cleaned.splitlines():
        line = raw_line.split("\r")[-1].strip()
        if not line or line.lower().startswith(("fetching ", "available models", "error:")):
            continue
        if "\t" in line:
            model_id = line.split("\t", 1)[0].strip()
        else:
            parts = line.split()
            if not parts:
                continue
            model_id = parts[0].strip()
        if not model_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{1,127}", model_id):
            continue
        if model_id not in seen:
            seen.add(model_id)
            models.append(model_id)
    gemini = [m for m in models if m.lower().startswith("gemini")]
    if gemini_only:
        return gemini
    others = [m for m in models if not m.lower().startswith("gemini")]
    return gemini + others


def parse_agy_usage_json(raw_stdout: str, *, fetched_at: float | None = None) -> tuple[bool, QuotaSnapshot | None, str]:
    """Parse `agy usage --json` output into (connected, QuotaSnapshot, error_text).

    Returns connected=True iff the CLI reports status == 'SUCCESS' with valid JSON envelope.
    """
    text = (raw_stdout or "").strip()
    if not text:
        return False, None, "empty usage output"
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return False, None, "unparseable usage output"
        try:
            payload = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return False, None, "unparseable usage output"
    if not isinstance(payload, dict):
        return False, None, "invalid usage payload"

    status = str(payload.get("status") or "").strip().upper()
    if status != "SUCCESS":
        err = str(payload.get("error") or payload.get("response") or status or "usage error").strip()
        return False, None, err

    command = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    data = command.get("data") if isinstance(command.get("data"), dict) else {}
    groups = data.get("groups") if isinstance(data.get("groups"), list) else []

    buckets: list[QuotaBucket] = []
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        grp_name = str(grp.get("name") or "").strip()
        raw_buckets = grp.get("buckets") if isinstance(grp.get("buckets"), list) else []
        for b in raw_buckets:
            if not isinstance(b, dict):
                continue
            bid = str(b.get("id") or "").strip()
            bname = str(b.get("name") or bid).strip()
            window = str(b.get("window") or "").strip()
            raw_frac = b.get("remaining_fraction")
            try:
                frac = max(0.0, min(1.0, float(raw_frac)))
            except (TypeError, ValueError):
                continue
            buckets.append(
                QuotaBucket(
                    id=bid or f"{grp_name}:{window}",
                    name=bname,
                    window=window,
                    remaining_fraction=frac,
                    reset_time=str(b.get("reset_time") or "").strip(),
                    description=str(b.get("description") or "").strip(),
                    group=grp_name,
                )
            )

    gemini_buckets = [b for b in buckets if "gemini" in b.id.lower() or "gemini" in b.group.lower()]
    primary = gemini_buckets or buckets
    exhausted = any(b.remaining_fraction <= 0.0001 for b in primary)

    parts: list[str] = []
    for b in primary:
        pct = max(0, min(100, int(round(b.remaining_fraction * 100))))
        win_label = {"5h": "5h", "weekly": "7d"}.get(b.window.lower(), b.window or b.name)
        parts.append(f"{win_label} {pct}%")
    summary = " · ".join(parts)

    snapshot = QuotaSnapshot(
        provider="agy",
        provider_label="Antigravity",
        buckets=tuple(buckets),
        summary=summary,
        exhausted=exhausted,
        fetched_at=float(fetched_at if fetched_at is not None else time.time()),
    )
    return True, snapshot, ""


def record_quota_notice_if_exhausted(data_dir: Path, quota: QuotaSnapshot | None) -> dict[str, Any] | None:
    """Map an exhausted AGY quota snapshot into MoMo's app-owned provider_notice."""
    if quota is None or not quota.exhausted:
        return None
    return record_provider_issue(
        Path(data_dir),
        "insufficient_quota: Antigravity subscription usage limit reached",
        provider="agy",
    )


class AgyAuthProvider:
    """Official `agy` CLI / Google subscription AuthProvider (zero Gemini API Key)."""

    provider_id = "agy"
    config_provider = "agy"

    def __init__(
        self,
        *,
        binary: str | None = None,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._explicit_binary = binary
        self._client_factory = client_factory

    def binary(self) -> str | None:
        return find_agy_binary(self._explicit_binary)

    def _run_cli(self, args: list[str], *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        cli = self.binary()
        if not cli:
            raise ModelSetupError("未检测到 Antigravity CLI (agy)，请先安装后再使用。")
        with tempfile.TemporaryDirectory(prefix="momo-agy-cli-") as tmp:
            return subprocess.run(
                [cli, *args],
                cwd=tmp,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )

    def catalog(self, credentials: dict[str, Any] | None = None) -> list[str]:
        cli = (credentials or {}).get("binary") or self.binary()
        if not cli:
            return list(DEFAULT_AGY_MODELS)
        try:
            proc = self._run_cli(["models"], timeout=15.0)
        except (OSError, subprocess.SubprocessError):
            return list(DEFAULT_AGY_MODELS)
        parsed = parse_agy_models_output(proc.stdout, gemini_only=True)
        return parsed if parsed else list(DEFAULT_AGY_MODELS)

    def quota(self) -> QuotaSnapshot | None:
        cli = self.binary()
        if not cli:
            return None
        try:
            proc = self._run_cli(["usage", "--json"], timeout=12.0)
        except (OSError, subprocess.SubprocessError):
            return None
        connected, snapshot, _ = parse_agy_usage_json(proc.stdout)
        return snapshot if connected else None

    def status(self) -> AuthStatus:
        cli = self.binary()
        if not cli:
            return AuthStatus(
                provider=self.provider_id,
                connected=False,
                models=(),
                login_available=False,
                quota=None,
            )
        connected = False
        quota_snap: QuotaSnapshot | None = None
        try:
            proc = self._run_cli(["usage", "--json"], timeout=12.0)
        except subprocess.TimeoutExpired as exc:
            raise ModelSetupError("检查 Antigravity 登录状态超时，请检查网络或代理后重试。") from exc
        except OSError:
            return AuthStatus(
                provider=self.provider_id,
                connected=False,
                models=DEFAULT_AGY_MODELS,
                login_available=False,
                quota=None,
            )
        connected, quota_snap, err = parse_agy_usage_json(proc.stdout)
        if not connected:
            combined_err = f"{err} {proc.stderr or ''}".strip()
            if _is_transient_network_error(combined_err):
                raise ModelSetupError("暂时无法连接 Antigravity 服务，请检查网络或代理设置后重试。")
        models = tuple(self.catalog({"binary": cli})) if connected else DEFAULT_AGY_MODELS
        return AuthStatus(
            provider=self.provider_id,
            connected=connected,
            models=models,
            login_available=True,
            quota=quota_snap,
        )

    def is_valid_auth_url(self, value: str) -> bool:
        """Strictly pin Google OAuth URLs emitted by official `agy` authentication."""
        try:
            url = urlsplit(value)
        except ValueError:
            return False
        if url.scheme != "https" or url.username or url.password or url.port not in {None, 443}:
            return False
        host = (url.hostname or "").lower()
        return host == _TRUSTED_AUTH_HOST and url.path in _TRUSTED_AUTH_PATHS

    def login(
        self,
        authorize: Callable[..., None] = lambda **fields: None,
        flow: str = "device",
    ) -> None:
        """Authenticate via official ACP `initialize` -> `authenticate(methodId='oauth-personal')`.

        Empirically verified against `agy 1.5.27`: unlike `agy acp --login` (which blocks on stdin
        paste and fails immediately on `stdin=DEVNULL`), ACP `authenticate(methodId='oauth-personal')`
        starts a real loopback OAuth callback server and launches browser sign-in automatically.
        """
        from .acp_client import AcpError, AcpTimeoutError, AgyAcpClient

        cli = self.binary()
        if not cli:
            raise ModelSetupError("请先安装 Antigravity CLI (agy)，再使用 Antigravity 订阅登录。")

        stop_ev = threading.Event()
        seen_urls: set[str] = set()

        def _on_stderr(line: str) -> None:
            for url in re.findall(r"https://[^\s\x1b<>\"']+", line):
                if url not in seen_urls and self.is_valid_auth_url(url):
                    seen_urls.add(url)
                    with contextlib.suppress(Exception):
                        authorize(url=url, expiresAt=time.time() + 300)

        with tempfile.TemporaryDirectory(prefix="momo-agy-login-") as tmp:
            work_dir = Path(tmp)
            client = (
                self._client_factory(binary=cli, cwd=work_dir, on_stderr_line=_on_stderr)
                if self._client_factory is not None
                else AgyAcpClient(
                    binary=cli,
                    cwd=work_dir,
                    on_stderr_line=_on_stderr,
                    dangerously_skip_permissions=False,
                )
            )
            previous = signal.getsignal(signal.SIGTERM) if threading.current_thread() is threading.main_thread() else None

            def _cancel(signum: int, frame: Any) -> None:
                stop_ev.set()
                client.close()
                raise SystemExit(130)

            if previous is not None:
                signal.signal(signal.SIGTERM, _cancel)
            try:
                client.start(init_timeout=20.0)
                method_id = "oauth-personal"
                if client.auth_methods:
                    ids = [str(m.get("id") or "") for m in client.auth_methods if isinstance(m, dict)]
                    if "oauth-personal" not in ids:
                        raise ModelSetupError(
                            "当前 Antigravity CLI 未提供 Google 订阅 OAuth 登录方式，请升级 agy 后在终端运行 `agy` 登录。"
                        )
                client.authenticate(method_id=method_id, timeout=280.0, stop=stop_ev)
                with contextlib.suppress(Exception):
                    from .illustrations import clear_availability_cache

                    clear_availability_cache()
            except AcpTimeoutError as exc:
                raise TimeoutError("Antigravity 登录已超时，请重试。") from exc
            except AcpError as exc:
                raise ModelSetupError(
                    "Antigravity 浏览器登录未能自动完成，请在终端运行一次 `agy` 完成 Google 登录后，再回到 MoMo 点击重试。"
                ) from exc
            finally:
                if previous is not None:
                    signal.signal(signal.SIGTERM, previous)
                client.close()

    def resolve_credentials(self, model: str) -> dict[str, Any]:
        verify_deadline = time.monotonic() + VERIFY_TOTAL_BUDGET_SECONDS
        cli = self.binary()
        if not cli:
            raise ModelSetupError("请先安装 Antigravity CLI (agy)。")
        try:
            proc = self._run_cli(["usage", "--json"], timeout=10.0)
        except subprocess.TimeoutExpired as exc:
            raise ModelSetupError("检查 Antigravity 登录状态超时，请检查网络或代理后重试。") from exc
        except OSError as exc:
            raise ModelSetupError("无法启动 Antigravity CLI，请检查安装状态。") from exc

        connected, quota_snap, err = parse_agy_usage_json(proc.stdout)
        if not connected:
            combined_err = f"{err} {proc.stderr or ''}".strip()
            if _is_transient_network_error(combined_err):
                raise ModelSetupError("暂时无法连接 Antigravity 服务，请检查网络或代理设置后重试。")
            notice = classify_provider_issue(combined_err, provider="agy")
            if notice is not None:
                raise ModelSetupError(notice["short_error"])
            raise ModelSetupError("请先登录 Antigravity 订阅账号。")
        if quota_snap is not None and quota_snap.exhausted:
            raise ModelSetupError("Antigravity 当前额度已用完，请稍后重试或切换其他服务。")
        # Skip redundant `agy models` subprocess on verify to stay comfortably inside Swift's 60s watchdog.
        models = list(dict.fromkeys([model, *DEFAULT_AGY_MODELS]))
        return {
            "provider": "agy",
            "binary": cli,
            "model": model,
            "models": models,
            "quota": quota_snap.to_dict() if quota_snap else None,
            "_verify_deadline": verify_deadline,
        }

    def probe(self, model: str, credentials: dict[str, Any]) -> None:
        from .acp_client import AgyAcpClient, DenyAllPolicy

        cli = str(credentials.get("binary") or self.binary() or "").strip()
        if not cli:
            raise ModelSetupError("请先安装 Antigravity CLI (agy)。")
        now = time.monotonic()
        raw_deadline = credentials.get("_verify_deadline")
        total_deadline = float(raw_deadline) if isinstance(raw_deadline, (int, float)) else (now + 46.0)
        # Reserve 4s for session/close + subprocess group teardown so total runtime stays <= 52s.
        work_deadline = min(total_deadline - 4.0, now + 42.0)

        def _remaining_or_timeout(cap: float) -> float:
            rem = work_deadline - time.monotonic()
            if rem <= 0.5:
                raise ModelSetupError("Antigravity 连接验证超时，请检查网络或代理后重试。")
            return min(cap, rem)

        stop_ev = threading.Event()
        with tempfile.TemporaryDirectory(prefix="momo-agy-probe-") as tmp:
            work_dir = Path(tmp)
            client = (
                self._client_factory(binary=cli, cwd=work_dir)
                if self._client_factory is not None
                else AgyAcpClient(binary=cli, cwd=work_dir, dangerously_skip_permissions=False)
            )
            previous = signal.getsignal(signal.SIGTERM) if threading.current_thread() is threading.main_thread() else None

            def _cancel(signum: int, frame: Any) -> None:
                stop_ev.set()
                client.close()
                raise SystemExit(130)

            if previous is not None:
                signal.signal(signal.SIGTERM, _cancel)
            try:
                client.start(init_timeout=_remaining_or_timeout(12.0))
                sid = client.new_session(
                    cwd=work_dir,
                    model=model,
                    system_prompt_append="Connection test only. Reply OK without calling any tools.",
                    timeout=_remaining_or_timeout(12.0),
                )
                try:
                    turn = client.prompt(
                        sid,
                        "Connection test. Reply OK.",
                        policy=DenyAllPolicy(),
                        timeout=_remaining_or_timeout(18.0),
                        stop=stop_ev,
                    )
                finally:
                    rem_close = max(0.2, min(1.0, total_deadline - time.monotonic()))
                    with contextlib.suppress(Exception):
                        client.close_session(sid, timeout=rem_close)
                if not turn.text.strip():
                    raise ModelSetupError("Antigravity 没有完成连接验证，请重试。")
                with contextlib.suppress(Exception):
                    from .illustrations import clear_availability_cache

                    clear_availability_cache()
            except ModelSetupError:
                raise
            except Exception as exc:
                notice = classify_provider_issue(exc, provider="agy")
                if notice is not None:
                    raise ModelSetupError(notice["short_error"]) from exc
                raise ModelSetupError("Antigravity 连接验证失败，请检查登录状态或更换模型。") from exc
            finally:
                if previous is not None:
                    signal.signal(signal.SIGTERM, previous)
                client.close()
