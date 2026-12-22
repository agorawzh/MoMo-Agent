"""Unified multi-provider model quota and balance inspection for MoMo Agent.

Queries official provider usage/balance endpoints read-only using the user's already-configured
subscription tokens or API keys, strictly scoped to each provider's canonical HTTPS origin.
Never follows redirects with credentials, never rotates OAuth refresh tokens, and never returns
raw upstream bodies, headers, URLs, or secrets across the UI boundary.
"""
from __future__ import annotations

import base64
from collections.abc import Callable
import contextlib
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from backends.protocols import QuotaBucket, QuotaSnapshot

DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 65_536
QUOTA_CACHE_TTL_SECONDS = 60.0

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
MINIMAX_CN_USAGE_URL = "https://www.minimaxi.com/v1/api/openplatform/coding_plan/remains"
MINIMAX_OVERSEAS_USAGE_URL = "https://platform.minimax.io/v1/api/openplatform/coding_plan/remains"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
ZHIPU_SUPPORTED_HOSTS = frozenset({"open.bigmodel.cn", "api.z.ai"})

# Requester signature: (url, headers, timeout) -> (http_status, raw_body_bytes)
QuotaRequester = Callable[[str, dict[str, str], float], tuple[int, bytes]]


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({msg})", headers, fp)


def _default_requester(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            body = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("Quota response exceeded size limit")
            return status, body
    except urllib.error.HTTPError as exc:
        body = b""
        with contextlib.suppress(Exception):
            body = exc.read(MAX_RESPONSE_BYTES)
        return int(exc.code), body


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
            return num if math.isfinite(num) else None
        except ValueError:
            return None
    return None


def _epoch_to_iso(value: Any) -> str:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ""
        num = _as_float(stripped)
        if num is None:
            # Already an ISO timestamp string? Validate and normalize to UTC ISO.
            try:
                dt = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                return ""
        value = num
    num = _as_float(value)
    if num is None or num <= 0:
        return ""
    # Threshold 1e10 separates epoch seconds (up to year 2286) from milliseconds (since 2001).
    seconds = num / 1000.0 if num > 10_000_000_000 else num
    if seconds < 946_684_800 or seconds > 4_102_444_800:
        return ""
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _duration_ms_to_iso(remains_ms: Any, now: float) -> str:
    ms = _as_float(remains_ms)
    if ms is None or ms <= 0:
        return ""
    return datetime.fromtimestamp(now + ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clamp_fraction(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _format_window_summary(buckets: tuple[QuotaBucket, ...], balance_text: str = "") -> str:
    parts: list[str] = []
    for b in buckets:
        used = max(0, min(100, 100 - int(round(b.remaining_fraction * 100))))
        label = b.name or b.window or b.id
        parts.append(f"{label} 已用 {used}%")
    if balance_text:
        parts.append(balance_text)
    return " · ".join(parts)


def _format_currency(code: str, amount: float) -> str:
    symbol = {"USD": "$", "CNY": "¥", "EUR": "€", "GBP": "£"}.get(code.upper(), f"{code.upper()} ")
    return f"{symbol}{amount:.2f}"


def _error_snapshot(
    provider: str,
    provider_label: str,
    *,
    error: str,
    status: str = "error",
    supported: bool = True,
    now: float | None = None,
) -> QuotaSnapshot:
    return QuotaSnapshot(
        provider=provider,
        provider_label=provider_label,
        supported=supported,
        status=status,
        error=error,
        fetched_at=float(now if now is not None else time.time()),
    )


def _http_error_message(http_status: int) -> str:
    if http_status in (401, 403):
        return "登录已过期或密钥无效，请在「设置 → 模型」重新登录或更新密钥。"
    if http_status == 429:
        return "额度查询过于频繁，请稍后再试。"
    return "暂时无法获取额度信息，请稍后重试。"


def _decode_json_object(body: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _prettify_plan(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    known = {
        "free": "Free",
        "plus": "Plus",
        "pro": "Pro",
        "max": "Max",
        "team": "Team",
        "enterprise": "Enterprise",
        "edu": "Edu",
        "go": "Go",
        "lite": "Lite",
    }
    return known.get(text.lower(), text[:40])


# ── Codex (ChatGPT OAuth) ─────────────────────────────────────────────────────


def _extract_codex_jwt_account_id(access_token: str) -> str:
    parts = access_token.split(".")
    if len(parts) < 2:
        return ""
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(claims, dict):
        return ""
    auth_claim = claims.get("https://api.openai.com/auth")
    if isinstance(auth_claim, dict) and isinstance(auth_claim.get("chatgpt_account_id"), str):
        return auth_claim["chatgpt_account_id"].strip()
    return ""


def _read_codex_oauth_credentials(auth_dir: Path | None = None) -> tuple[str, str] | None:
    """Read Codex OAuth (access_token, account_id) strictly read-only from MoMo's auth.json.

    Reads `<auth_dir>/auth.json` directly as JSON without mutating `os.environ`, acquiring
    write locks, persisting `credential_pool`, refreshing tokens, or falling back to local
    Codex CLI (`~/.codex/auth.json`) or global `~/.hermes/auth.json`.
    """
    resolved_dir = auth_dir
    if resolved_dir is None:
        env_home = os.environ.get("MOMO_PROFILE_DIR", "").strip() or os.environ.get("HERMES_HOME", "").strip()
        if not env_home:
            return None
        resolved_dir = Path(env_home).expanduser()
    auth_path = resolved_dir / "auth.json"
    if not auth_path.is_file():
        return None
    try:
        store = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(store, dict):
        return None

    providers = store.get("providers")
    state = providers.get("openai-codex") if isinstance(providers, dict) else None
    tokens = state.get("tokens") if isinstance(state, dict) else None
    if isinstance(tokens, dict):
        access = str(tokens.get("access_token") or "").strip()
        refresh = str(tokens.get("refresh_token") or "").strip()
        if access and refresh and not access.startswith("sk-"):
            acct = str(tokens.get("account_id") or "").strip() or _extract_codex_jwt_account_id(access)
            return access, acct

    pool = store.get("credential_pool")
    entries = pool.get("openai-codex") if isinstance(pool, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            access = str(entry.get("access_token") or "").strip()
            if access and not access.startswith("sk-"):
                acct = str(entry.get("account_id") or "").strip() or _extract_codex_jwt_account_id(access)
                return access, acct
    return None


def parse_codex_usage_payload(payload: dict[str, Any], *, fetched_at: float | None = None) -> QuotaSnapshot | None:
    now = float(fetched_at if fetched_at is not None else time.time())
    plan_type = _prettify_plan(payload.get("plan_type"))
    rate_limit = payload.get("rate_limit") if isinstance(payload.get("rate_limit"), dict) else {}
    raw_windows = [w for w in (rate_limit.get("primary_window"), rate_limit.get("secondary_window")) if isinstance(w, dict)]

    session_win: dict[str, Any] | None = None
    weekly_win: dict[str, Any] | None = None
    for win in raw_windows:
        sec = _as_float(win.get("limit_window_seconds"))
        if sec is not None and sec <= 6 * 3600:
            session_win = win
        elif sec is not None and sec >= 5 * 86400:
            weekly_win = win
    if session_win is None and weekly_win is None and raw_windows:
        session_win = raw_windows[0]
        if len(raw_windows) > 1:
            weekly_win = raw_windows[1]

    buckets: list[QuotaBucket] = []

    def _append_window(win: dict[str, Any] | None, bid: str, name: str, code: str) -> None:
        if not isinstance(win, dict):
            return
        used_pct = _as_float(win.get("used_percent"))
        if used_pct is None:
            return
        rem_frac = _clamp_fraction((100.0 - used_pct) / 100.0)
        buckets.append(
            QuotaBucket(
                id=bid,
                name=name,
                window=code,
                remaining_fraction=rem_frac,
                reset_time=_epoch_to_iso(win.get("reset_at")),
            )
        )

    _append_window(session_win, "session", "5h 限额", "5h")
    _append_window(weekly_win, "weekly", "周限额", "7d")

    if not buckets:
        spend = payload.get("spend_control") if isinstance(payload.get("spend_control"), dict) else {}
        indiv = spend.get("individual_limit") if isinstance(spend.get("individual_limit"), dict) else {}
        rem_pct = _as_float(indiv.get("remaining_percent"))
        if rem_pct is not None:
            buckets.append(
                QuotaBucket(
                    id="monthly",
                    name="月限额",
                    window="30d",
                    remaining_fraction=_clamp_fraction(rem_pct / 100.0),
                    reset_time=_epoch_to_iso(indiv.get("reset_at")),
                )
            )

    balance_text = ""
    credits = payload.get("credits") if isinstance(payload.get("credits"), dict) else None
    if credits:
        if credits.get("unlimited") is True:
            balance_text = "额外额度：无上限"
        elif credits.get("has_credits") is True:
            bal = _as_float(credits.get("balance"))
            if bal is not None:
                balance_text = f"额外额度 {_format_currency('USD', bal)}"

    if not buckets and not balance_text:
        return None
    btuple = tuple(buckets)
    exhausted = bool(btuple) and any(b.remaining_fraction <= 0.0001 for b in btuple)
    return QuotaSnapshot(
        provider="openai-codex",
        provider_label="Codex",
        plan_type=plan_type,
        buckets=btuple,
        summary=_format_window_summary(btuple, balance_text),
        balance_text=balance_text,
        exhausted=exhausted,
        supported=True,
        status="ok",
        fetched_at=now,
    )


def fetch_codex_quota(
    *,
    data_dir: Path | None = None,
    requester: QuotaRequester = _default_requester,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
) -> QuotaSnapshot:
    ref_now = float(now if now is not None else time.time())
    auth_dir: Path | None = None
    if data_dir is not None:
        from momo_agent import profile_directory

        auth_dir = profile_directory(Path(data_dir))
    creds = _read_codex_oauth_credentials(auth_dir)
    if creds is None:
        return _error_snapshot("openai-codex", "Codex", error="尚未登录 Codex 订阅账号。", status="unavailable", now=ref_now)
    access_token, account_id = creds
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": "MoMoAgent",
        "OpenAI-Beta": "codex-1",
        "originator": "momo-agent",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    try:
        http_status, body = requester(CODEX_USAGE_URL, headers, timeout)
    except Exception:
        return _error_snapshot("openai-codex", "Codex", error="暂时无法连接 Codex 额度服务。", now=ref_now)
    if http_status != 200:
        return _error_snapshot("openai-codex", "Codex", error=_http_error_message(http_status), now=ref_now)
    payload = _decode_json_object(body)
    if payload is None:
        return _error_snapshot("openai-codex", "Codex", error="Codex 额度响应格式异常。", now=ref_now)
    snap = parse_codex_usage_payload(payload, fetched_at=ref_now)
    if snap is None:
        return _error_snapshot("openai-codex", "Codex", error="当前账号未返回可用额度窗口。", status="unavailable", now=ref_now)
    return snap


# ── Claude (Claude Code OAuth) ────────────────────────────────────────────────


def _read_claude_oauth_token() -> str | None:
    from anthropic_transport import is_oauth_token, read_claude_code_credentials

    creds = read_claude_code_credentials()
    if isinstance(creds, dict):
        token = str(creds.get("accessToken") or "").strip()
        if token and is_oauth_token(token):
            return token
    return None


def parse_claude_usage_payload(payload: dict[str, Any], *, fetched_at: float | None = None) -> QuotaSnapshot | None:
    now = float(fetched_at if fetched_at is not None else time.time())
    buckets: list[QuotaBucket] = []

    def _append(key: str, bid: str, name: str, code: str) -> None:
        raw = payload.get(key)
        if not isinstance(raw, dict):
            return
        used = _as_float(raw.get("utilization"))
        if used is None:
            used = _as_float(raw.get("used_percentage"))
        if used is None:
            return
        buckets.append(
            QuotaBucket(
                id=bid,
                name=name,
                window=code,
                remaining_fraction=_clamp_fraction((100.0 - used) / 100.0),
                reset_time=_epoch_to_iso(raw.get("resets_at")),
            )
        )

    _append("five_hour", "session", "5h 限额", "5h")
    _append("seven_day", "weekly", "周限额", "7d")

    balance_text = ""
    extra = payload.get("extra_usage") if isinstance(payload.get("extra_usage"), dict) else None
    if extra and extra.get("is_enabled") is True:
        used_credits = _as_float(extra.get("used_credits"))
        limit_credits = _as_float(extra.get("monthly_limit"))
        if used_credits is not None and limit_credits is not None and limit_credits > 0:
            # Anthropic OAuth extra_usage reports cents.
            balance_text = f"额外用量 {_format_currency('USD', used_credits / 100.0)} / {_format_currency('USD', limit_credits / 100.0)}"

    if not buckets and not balance_text:
        return None
    btuple = tuple(buckets)
    exhausted = bool(btuple) and any(b.remaining_fraction <= 0.0001 for b in btuple)
    return QuotaSnapshot(
        provider="anthropic",
        provider_label="Claude",
        plan_type="Subscription",
        buckets=btuple,
        summary=_format_window_summary(btuple, balance_text),
        balance_text=balance_text,
        exhausted=exhausted,
        supported=True,
        status="ok",
        fetched_at=now,
    )


def fetch_claude_quota(
    *,
    requester: QuotaRequester = _default_requester,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
) -> QuotaSnapshot:
    ref_now = float(now if now is not None else time.time())
    token = _read_claude_oauth_token()
    if not token:
        return _error_snapshot("anthropic", "Claude", error="尚未登录 Claude 订阅账号。", status="unavailable", now=ref_now)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-code/2.1.0",
    }
    try:
        http_status, body = requester(CLAUDE_USAGE_URL, headers, timeout)
    except Exception:
        return _error_snapshot("anthropic", "Claude", error="暂时无法连接 Claude 额度服务。", now=ref_now)
    if http_status != 200:
        return _error_snapshot("anthropic", "Claude", error=_http_error_message(http_status), now=ref_now)
    payload = _decode_json_object(body)
    if payload is None:
        return _error_snapshot("anthropic", "Claude", error="Claude 额度响应格式异常。", now=ref_now)
    snap = parse_claude_usage_payload(payload, fetched_at=ref_now)
    if snap is None:
        return _error_snapshot("anthropic", "Claude", error="当前账号未返回可用额度窗口。", status="unavailable", now=ref_now)
    return snap


# ── MiniMax Token Plan / Coding Plan ──────────────────────────────────────────


def _minimax_usage_url(host: str) -> str | None:
    clean = host.strip().lower()
    if clean == "minimaxi.com" or clean.endswith(".minimaxi.com") or clean == "minimax.chat" or clean.endswith(".minimax.chat"):
        return MINIMAX_CN_USAGE_URL
    if clean == "minimax.io" or clean.endswith(".minimax.io"):
        return MINIMAX_OVERSEAS_USAGE_URL
    return None


def _select_minimax_item(items: list[dict[str, Any]], model_id: str) -> dict[str, Any] | None:
    if not items:
        return None
    wanted = model_id.strip().lower()
    stripped = re.sub(r"[-_](?:highspeed|fast|preview)$", "", wanted)
    by_name: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        name = str(item.get("model_name") or "").strip().lower()
        if name:
            by_name.append((name, item))
    if wanted:
        for name, item in by_name:
            if name == wanted:
                return item
        for name, item in by_name:
            if name == stripped or (stripped and name.startswith(stripped)):
                return item
    for name, item in by_name:
        if name == "general":
            return item
    media_prefixes = ("speech", "video", "image", "music", "tts", "hailuo")
    for name, item in by_name:
        if not name.startswith(media_prefixes):
            return item
    return items[0]


def parse_minimax_usage_payload(
    payload: dict[str, Any],
    *,
    model_id: str = "",
    fetched_at: float | None = None,
) -> QuotaSnapshot:
    now = float(fetched_at if fetched_at is not None else time.time())
    base_resp = payload.get("base_resp") if isinstance(payload.get("base_resp"), dict) else {}
    status_code = base_resp.get("status_code")
    if status_code is not None and status_code != 0:
        if status_code == 1004:
            return _error_snapshot("custom", "MiniMax", error="MiniMax API 密钥已失效或无权限查询额度。", now=now)
        return _error_snapshot("custom", "MiniMax", error="当前密钥未开通 Token Plan 或暂不支持额度查询。", status="unavailable", now=now)

    raw_items = payload.get("model_remains")
    valid_items = [x for x in raw_items if isinstance(x, dict)] if isinstance(raw_items, list) else []
    selected = _select_minimax_item(valid_items, model_id)
    if selected is None:
        return _error_snapshot("custom", "MiniMax", error="未找到当前模型的 Token Plan 额度信息。", status="unavailable", now=now)

    buckets: list[QuotaBucket] = []
    rem_5h = _as_float(selected.get("current_interval_remaining_percent"))
    if rem_5h is None:
        total_cnt = _as_float(selected.get("current_interval_total_count"))
        usage_cnt = _as_float(selected.get("current_interval_usage_count"))
        if total_cnt is not None and total_cnt > 0 and usage_cnt is not None:
            rem_5h = max(0.0, min(100.0, (usage_cnt / total_cnt) * 100.0))
    if rem_5h is not None:
        reset_5h = _epoch_to_iso(selected.get("end_time")) or _duration_ms_to_iso(selected.get("remains_time"), now)
        buckets.append(
            QuotaBucket(
                id="session",
                name="5h 限额",
                window="5h",
                remaining_fraction=_clamp_fraction(rem_5h / 100.0),
                reset_time=reset_5h,
            )
        )

    rem_week = _as_float(selected.get("current_weekly_remaining_percent"))
    if rem_week is None:
        w_total = _as_float(selected.get("current_weekly_total_count"))
        w_usage = _as_float(selected.get("current_weekly_usage_count"))
        if w_total is not None and w_total > 0 and w_usage is not None:
            rem_week = max(0.0, min(100.0, (w_usage / w_total) * 100.0))
    if rem_week is not None:
        reset_week = _epoch_to_iso(selected.get("weekly_end_time")) or _duration_ms_to_iso(
            selected.get("weekly_remains_time"), now
        )
        buckets.append(
            QuotaBucket(
                id="weekly",
                name="周限额",
                window="7d",
                remaining_fraction=_clamp_fraction(rem_week / 100.0),
                reset_time=reset_week,
            )
        )

    if not buckets:
        return _error_snapshot("custom", "MiniMax", error="MiniMax 额度响应缺少有效配额窗口。", status="unavailable", now=now)

    btuple = tuple(buckets)
    exhausted = any(b.remaining_fraction <= 0.0001 for b in btuple)
    return QuotaSnapshot(
        provider="custom",
        provider_label="MiniMax",
        plan_type="Token Plan",
        buckets=btuple,
        summary=_format_window_summary(btuple),
        exhausted=exhausted,
        supported=True,
        status="ok",
        fetched_at=now,
    )


def fetch_minimax_quota(
    api_key: str,
    base_url: str,
    *,
    model_id: str = "",
    requester: QuotaRequester = _default_requester,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
) -> QuotaSnapshot:
    ref_now = float(now if now is not None else time.time())
    host = (urlsplit(base_url).hostname or "").lower()
    endpoint = _minimax_usage_url(host)
    if not endpoint or not api_key.strip():
        return _error_snapshot("custom", "MiniMax", error="", status="unavailable", supported=False, now=ref_now)
    headers = {"Authorization": f"Bearer {api_key.strip()}", "Accept": "application/json"}
    try:
        http_status, body = requester(endpoint, headers, timeout)
    except Exception:
        return _error_snapshot("custom", "MiniMax", error="暂时无法连接 MiniMax 额度服务。", now=ref_now)
    if http_status != 200:
        return _error_snapshot("custom", "MiniMax", error=_http_error_message(http_status), now=ref_now)
    payload = _decode_json_object(body)
    if payload is None:
        return _error_snapshot("custom", "MiniMax", error="MiniMax 额度响应格式异常。", now=ref_now)
    return parse_minimax_usage_payload(payload, model_id=model_id, fetched_at=ref_now)


# ── DeepSeek Prepaid Balance ──────────────────────────────────────────────────


def parse_deepseek_balance_payload(payload: dict[str, Any], *, fetched_at: float | None = None) -> QuotaSnapshot | None:
    now = float(fetched_at if fetched_at is not None else time.time())
    is_available = payload.get("is_available")
    if not isinstance(is_available, bool):
        return None
    raw_infos = payload.get("balance_infos")
    if not isinstance(raw_infos, list):
        return None
    entries: list[tuple[str, float]] = []
    seen: set[str] = set()
    for row in raw_infos[:8]:
        if not isinstance(row, dict):
            continue
        code = str(row.get("currency") or "").strip().upper()
        total = _as_float(row.get("total_balance"))
        if not re.fullmatch(r"[A-Z]{3}", code) or total is None or code in seen:
            continue
        seen.add(code)
        entries.append((code, total))
    order = {"CNY": 0, "USD": 1}
    entries.sort(key=lambda item: (order.get(item[0], 2), item[0]))
    balance_text = " / ".join(_format_currency(code, amt) for code, amt in entries)
    if balance_text:
        balance_text = f"可用余额 {balance_text}"
    elif not is_available:
        balance_text = "余额不足"
    return QuotaSnapshot(
        provider="custom",
        provider_label="DeepSeek",
        plan_type="按量余额",
        buckets=(),
        summary=balance_text or "账户可用",
        balance_text=balance_text,
        exhausted=not is_available,
        supported=True,
        status="ok",
        fetched_at=now,
    )


def fetch_deepseek_quota(
    api_key: str,
    *,
    requester: QuotaRequester = _default_requester,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
) -> QuotaSnapshot:
    ref_now = float(now if now is not None else time.time())
    if not api_key.strip():
        return _error_snapshot("custom", "DeepSeek", error="", status="unavailable", supported=False, now=ref_now)
    headers = {"Authorization": f"Bearer {api_key.strip()}", "Accept": "application/json"}
    try:
        http_status, body = requester(DEEPSEEK_BALANCE_URL, headers, timeout)
    except Exception:
        return _error_snapshot("custom", "DeepSeek", error="暂时无法连接 DeepSeek 余额服务。", now=ref_now)
    if http_status != 200:
        return _error_snapshot("custom", "DeepSeek", error=_http_error_message(http_status), now=ref_now)
    payload = _decode_json_object(body)
    if payload is None:
        return _error_snapshot("custom", "DeepSeek", error="DeepSeek 余额响应格式异常。", now=ref_now)
    snap = parse_deepseek_balance_payload(payload, fetched_at=ref_now)
    if snap is None:
        return _error_snapshot("custom", "DeepSeek", error="DeepSeek 余额响应格式异常。", now=ref_now)
    return snap


# ── Zhipu / Z.ai Coding Plan ──────────────────────────────────────────────────


def parse_zhipu_quota_payload(
    payload: dict[str, Any],
    *,
    host: str = "open.bigmodel.cn",
    fetched_at: float | None = None,
) -> QuotaSnapshot | None:
    now = float(fetched_at if fetched_at is not None else time.time())
    label = "Z.ai" if host.lower() == "api.z.ai" else "智谱 GLM"
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_limits = data.get("limits") if isinstance(data, dict) else None
    if not isinstance(raw_limits, list):
        return None

    unit_minutes = {1: 1440, 3: 60, 5: 1, 6: 10080}
    buckets_by_window: dict[str, QuotaBucket] = {}
    for item in raw_limits:
        if not isinstance(item, dict):
            continue
        ltype = str(item.get("type") or "").strip().upper()
        if ltype not in ("TOKENS_LIMIT", "CREDIT_LIMIT", "TIME_LIMIT"):
            continue
        used_pct: float | None = None
        total = _as_float(item.get("usage"))
        if total is not None and total > 0:
            cur = _as_float(item.get("currentValue"))
            rem = _as_float(item.get("remaining"))
            if cur is not None:
                used_pct = (cur / total) * 100.0
            elif rem is not None:
                used_pct = ((total - rem) / total) * 100.0
        if used_pct is None:
            used_pct = _as_float(item.get("percentage"))
        if used_pct is None:
            continue
        unit = int(_as_float(item.get("unit")) or 0)
        count = int(_as_float(item.get("number")) or 0)
        if ltype == "TIME_LIMIT" and unit == 5 and count == 1:
            mins = 30 * 1440
        else:
            mult = unit_minutes.get(unit)
            if not mult or count <= 0:
                continue
            mins = count * mult
        if mins == 300:
            bid, name, code = "session", "5h 限额", "5h"
        elif mins == 10080:
            bid, name, code = "weekly", "周限额", "7d"
        elif mins >= 28 * 1440:
            bid, name, code = "monthly", "月限额", "30d"
        else:
            bid, name, code = f"win-{mins}m", f"{mins // 60}h 限额" if mins >= 60 else f"{mins}m 限额", f"{mins}m"
        buckets_by_window.setdefault(
            bid,
            QuotaBucket(
                id=bid,
                name=name,
                window=code,
                remaining_fraction=_clamp_fraction((100.0 - used_pct) / 100.0),
                reset_time=_epoch_to_iso(item.get("nextResetTime")),
            ),
        )

    ordered = tuple(buckets_by_window[k] for k in ("session", "weekly", "monthly") if k in buckets_by_window) or tuple(buckets_by_window.values())
    if not ordered:
        return None
    plan = _prettify_plan(data.get("level") if isinstance(data, dict) else "") or "Coding Plan"
    return QuotaSnapshot(
        provider="custom",
        provider_label=label,
        plan_type=plan,
        buckets=ordered,
        summary=_format_window_summary(ordered),
        exhausted=any(b.remaining_fraction <= 0.0001 for b in ordered),
        supported=True,
        status="ok",
        fetched_at=now,
    )


def fetch_zhipu_quota(
    api_key: str,
    base_url: str,
    *,
    requester: QuotaRequester = _default_requester,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
) -> QuotaSnapshot:
    ref_now = float(now if now is not None else time.time())
    parsed = urlsplit(base_url)
    host = (parsed.hostname or "").lower()
    label = "Z.ai" if host == "api.z.ai" else "智谱 GLM"
    if parsed.scheme != "https" or host not in ZHIPU_SUPPORTED_HOSTS or (parsed.port not in (None, 443)) or not api_key.strip():
        return _error_snapshot("custom", label, error="", status="unavailable", supported=False, now=ref_now)
    endpoint = f"https://{host}/api/monitor/usage/quota/limit"
    headers = {"Authorization": api_key.strip(), "Accept": "application/json", "Content-Type": "application/json"}
    try:
        http_status, body = requester(endpoint, headers, timeout)
    except Exception:
        return _error_snapshot("custom", label, error=f"暂时无法连接 {label} 额度服务。", now=ref_now)
    if http_status != 200:
        return _error_snapshot("custom", label, error=_http_error_message(http_status), now=ref_now)
    payload = _decode_json_object(body)
    if payload is None:
        return _error_snapshot("custom", label, error=f"{label} 额度响应格式异常。", now=ref_now)
    snap = parse_zhipu_quota_payload(payload, host=host, fetched_at=ref_now)
    if snap is None:
        return _error_snapshot("custom", label, error="未找到 Coding Plan 配额信息。", status="unavailable", now=ref_now)
    return snap


# ── Kimi Coding Plan ──────────────────────────────────────────────────────────


def parse_kimi_usage_payload(payload: dict[str, Any], *, fetched_at: float | None = None) -> QuotaSnapshot | None:
    now = float(fetched_at if fetched_at is not None else time.time())

    def _detail_used_fraction(detail: Any) -> tuple[float, str] | None:
        if not isinstance(detail, dict):
            return None
        limit = _as_float(detail.get("limit"))
        if limit is None or limit <= 0:
            return None
        used = _as_float(detail.get("used"))
        if used is None:
            rem = _as_float(detail.get("remaining"))
            if rem is not None:
                used = limit - rem
        if used is None:
            return None
        reset = _epoch_to_iso(detail.get("resetTime") or detail.get("resetAt"))
        return _clamp_fraction(used / limit), reset

    session_bucket: QuotaBucket | None = None
    best_delta: float | None = None
    raw_limits = payload.get("limits")
    if isinstance(raw_limits, list):
        for entry in raw_limits:
            if not isinstance(entry, dict):
                continue
            parsed_detail = _detail_used_fraction(entry.get("detail"))
            if parsed_detail is None:
                continue
            used_frac, reset = parsed_detail
            win = entry.get("window") if isinstance(entry.get("window"), dict) else {}
            dur = _as_float(win.get("duration")) or 300.0
            unit = str(win.get("timeUnit") or "").upper()
            mins = dur * 60.0 if "HOUR" in unit else dur * 1440.0 if "DAY" in unit else dur / 60.0 if "SECOND" in unit else dur
            delta = abs(mins - 300.0)
            if best_delta is None or delta < best_delta:
                best_delta = delta
                session_bucket = QuotaBucket(
                    id="session",
                    name="5h 限额",
                    window="5h",
                    remaining_fraction=_clamp_fraction(1.0 - used_frac),
                    reset_time=reset,
                )

    buckets: list[QuotaBucket] = []
    if session_bucket is not None:
        buckets.append(session_bucket)

    weekly_detail = _detail_used_fraction(payload.get("usage"))
    if weekly_detail is not None:
        used_frac, reset = weekly_detail
        buckets.append(
            QuotaBucket(
                id="weekly",
                name="周限额",
                window="7d",
                remaining_fraction=_clamp_fraction(1.0 - used_frac),
                reset_time=reset,
            )
        )

    usages = payload.get("usages") if isinstance(payload.get("usages"), dict) else {}
    month_total = usages.get("limit_month_total") if isinstance(usages.get("limit_month_total"), dict) else None
    if month_total is not None:
        ratio = _as_float(month_total.get("used_ratio"))
        if ratio is not None:
            buckets.append(
                QuotaBucket(
                    id="monthly",
                    name="月限额",
                    window="30d",
                    remaining_fraction=_clamp_fraction(1.0 - ratio),
                    reset_time=_epoch_to_iso(month_total.get("reset_time")),
                )
            )

    if not buckets:
        return None
    btuple = tuple(buckets)
    return QuotaSnapshot(
        provider="custom",
        provider_label="Kimi",
        plan_type="Coding Plan",
        buckets=btuple,
        summary=_format_window_summary(btuple),
        exhausted=any(b.remaining_fraction <= 0.0001 for b in btuple),
        supported=True,
        status="ok",
        fetched_at=now,
    )


def fetch_kimi_quota(
    api_key: str,
    base_url: str,
    *,
    requester: QuotaRequester = _default_requester,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
) -> QuotaSnapshot:
    ref_now = float(now if now is not None else time.time())
    parsed = urlsplit(base_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host != "api.kimi.com" or "/coding" not in parsed.path.lower() or not api_key.strip():
        return _error_snapshot("custom", "Kimi", error="", status="unavailable", supported=False, now=ref_now)
    endpoint = base_url.rstrip("/") + "/usages"
    headers = {"Authorization": f"Bearer {api_key.strip()}", "Accept": "application/json"}
    try:
        http_status, body = requester(endpoint, headers, timeout)
    except Exception:
        return _error_snapshot("custom", "Kimi", error="暂时无法连接 Kimi 额度服务。", now=ref_now)
    if http_status != 200:
        return _error_snapshot("custom", "Kimi", error=_http_error_message(http_status), now=ref_now)
    payload = _decode_json_object(body)
    if payload is None:
        return _error_snapshot("custom", "Kimi", error="Kimi 额度响应格式异常。", now=ref_now)
    snap = parse_kimi_usage_payload(payload, fetched_at=ref_now)
    if snap is None:
        return _error_snapshot("custom", "Kimi", error="未找到 Kimi Coding Plan 配额信息。", status="unavailable", now=ref_now)
    return snap


# ── Active Provider Dispatch & Cache ──────────────────────────────────────────


def fetch_custom_api_quota(
    api_key: str,
    base_url: str,
    *,
    model_id: str = "",
    requester: QuotaRequester = _default_requester,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
) -> QuotaSnapshot:
    ref_now = float(now if now is not None else time.time())
    parsed = urlsplit(base_url or "")
    host = (parsed.hostname or "").lower()
    if _minimax_usage_url(host):
        return fetch_minimax_quota(api_key, base_url, model_id=model_id, requester=requester, timeout=timeout, now=ref_now)
    if host == "api.deepseek.com" or host.endswith(".deepseek.com"):
        return fetch_deepseek_quota(api_key, requester=requester, timeout=timeout, now=ref_now)
    if host in ZHIPU_SUPPORTED_HOSTS:
        return fetch_zhipu_quota(api_key, base_url, requester=requester, timeout=timeout, now=ref_now)
    if host == "api.kimi.com" and "/coding" in (parsed.path or "").lower():
        return fetch_kimi_quota(api_key, base_url, requester=requester, timeout=timeout, now=ref_now)
    return QuotaSnapshot(
        provider="custom",
        provider_label="自定义 API",
        supported=False,
        status="unavailable",
        fetched_at=ref_now,
    )


def _load_configured_custom_endpoint(data_dir: Path) -> tuple[str, str, str]:
    from model_setup import load_config
    from momo_agent import profile_directory
    from provider_notice import custom_base_url
    from superagent_runtime import _parse_dotenv

    cfg = load_config(data_dir)
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    provider = str(model_cfg.get("provider") or "").strip().lower()
    model_id = str(model_cfg.get("default") or "").strip()
    dotenv = _parse_dotenv(profile_directory(data_dir) / ".env")
    base_url = custom_base_url(provider, model_cfg, dotenv)
    api_key = (
        dotenv.get("OPENAI_API_KEY")
        or dotenv.get("DEEPSEEK_API_KEY")
        or dotenv.get("CUSTOM_API_KEY")
        or dotenv.get("GEMINI_API_KEY")
        or ""
    ).strip()
    return api_key, base_url, model_id


def fetch_active_model_quota(
    data_dir: Path,
    *,
    provider_override: str | None = None,
    base_url_override: str | None = None,
    model_override: str | None = None,
    requester: QuotaRequester = _default_requester,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now: float | None = None,
) -> QuotaSnapshot:
    ref_now = float(now if now is not None else time.time())
    from model_setup import load_config

    cfg = load_config(Path(data_dir))
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    raw_provider = str(provider_override or model_cfg.get("provider") or "").strip().lower()
    model_id = str(model_override or model_cfg.get("default") or "").strip()

    if raw_provider in ("codex", "openai-codex"):
        return fetch_codex_quota(data_dir=Path(data_dir), requester=requester, timeout=timeout, now=ref_now)
    if raw_provider in ("claude", "anthropic"):
        return fetch_claude_quota(requester=requester, timeout=timeout, now=ref_now)
    if raw_provider in ("agy", "antigravity"):
        try:
            from backends.agy.auth import AgyAuthProvider

            snap = AgyAuthProvider().quota()
            if snap is None:
                return _error_snapshot("agy", "Antigravity", error="暂时无法获取 Antigravity 额度。", status="unavailable", now=ref_now)
            return QuotaSnapshot(
                provider=snap.provider,
                provider_label=snap.provider_label or "Antigravity",
                plan_type=snap.plan_type,
                buckets=snap.buckets,
                summary=snap.summary,
                balance_text=snap.balance_text,
                exhausted=snap.exhausted,
                supported=True,
                status="ok",
                fetched_at=snap.fetched_at or ref_now,
            )
        except Exception:
            return _error_snapshot("agy", "Antigravity", error="暂时无法获取 Antigravity 额度。", now=ref_now)

    api_key, configured_url, configured_model = _load_configured_custom_endpoint(Path(data_dir))
    effective_url = (base_url_override or configured_url or "").strip()
    effective_model = model_id or configured_model
    if not effective_url:
        return QuotaSnapshot(
            provider="custom",
            provider_label="自定义 API",
            supported=False,
            status="unavailable",
            fetched_at=ref_now,
        )
    if base_url_override and configured_url:
        override_host = (urlsplit(base_url_override).hostname or "").lower()
        configured_host = (urlsplit(configured_url).hostname or "").lower()
        if override_host and configured_host and override_host != configured_host:
            # Never send a saved API key to a different unsaved host.
            api_key = ""
    return fetch_custom_api_quota(
        api_key,
        effective_url,
        model_id=effective_model,
        requester=requester,
        timeout=timeout,
        now=ref_now,
    )


def _file_fingerprint(path: Path) -> tuple[int, int, int]:
    try:
        st = path.stat()
    except OSError:
        return (0, 0, 0)
    return (st.st_mtime_ns, st.st_size, st.st_ino)


class QuotaCache:
    """Thread-safe TTL cache for active model quota reads."""

    def __init__(self, ttl_seconds: float = QUOTA_CACHE_TTL_SECONDS) -> None:
        self._ttl = float(ttl_seconds)
        self._lock = threading.Lock()
        self._cached_key: tuple[str, str, str, tuple[int, int, int], tuple[int, int, int]] | None = None
        self._cached_at: float = 0.0
        self._cached_snap: QuotaSnapshot | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._cached_key = None
            self._cached_at = 0.0
            self._cached_snap = None

    def get(
        self,
        data_dir: Path,
        *,
        force: bool = False,
        requester: QuotaRequester = _default_requester,
        now: float | None = None,
    ) -> QuotaSnapshot:
        ref_now = float(now if now is not None else time.time())
        from model_setup import load_config
        from momo_agent import profile_directory

        cfg = load_config(Path(data_dir))
        model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
        profile_dir = profile_directory(Path(data_dir))
        key = (
            str(model_cfg.get("provider") or "").strip().lower(),
            str(model_cfg.get("base_url") or "").strip(),
            str(model_cfg.get("default") or "").strip(),
            _file_fingerprint(profile_dir / ".env"),
            _file_fingerprint(profile_dir / "auth.json"),
        )
        with self._lock:
            if (
                not force
                and self._cached_snap is not None
                and self._cached_key == key
                and (ref_now - self._cached_at) < self._ttl
            ):
                return self._cached_snap
        snap = fetch_active_model_quota(Path(data_dir), requester=requester, now=ref_now)
        with self._lock:
            self._cached_key = key
            self._cached_at = ref_now
            self._cached_snap = snap
        return snap
