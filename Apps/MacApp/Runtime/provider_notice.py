"""Provider service reminder classification and durable state (quota, auth, rate-limit).

Only app-owned reminder copy crosses the UI boundary — raw SDK errors, URLs,
headers, tokens, and stack traces never leave the local runtime process.
"""
from __future__ import annotations

import contextlib
from datetime import datetime
from email.utils import parsedate_to_datetime
import math
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid
from urllib.parse import urlsplit

PROVIDER_NOTICE_REL = "runtime/provider-notice.json"
NOTICE_COALESCE_SECONDS = 120.0
NOTICE_MAX_AGE_SECONDS = 43200.0  # 12 hours
QUOTA_REMINDER_INTERVAL = 24 * 60 * 60

_PROVIDER_CANONICAL = {
    "codex": "openai-codex",
    "openai-codex": "openai-codex",
    "claude": "anthropic",
    "anthropic": "anthropic",
    "custom": "custom",
    "momo-custom": "custom",
    "google": "custom",
    "openai": "custom",
    "api": "custom",
}

_PROVIDER_LABELS = {
    "openai-codex": "Codex",
    "anthropic": "Claude",
    "custom": "自定义 API",
}

_PROVIDER_TEXT_HINTS: dict[str, tuple[str, ...]] = {
    "anthropic": ("anthropic", "claude"),
    "openai-codex": ("codex", "chatgpt"),
}

_SUBSCRIPTION_FAMILIES: set[str] = {"openai-codex", "anthropic"}


def register_provider_label(
    canonical: str,
    label: str,
    *,
    aliases: tuple[str, ...] = (),
    text_hints: tuple[str, ...] = (),
) -> None:
    """Register a pluggable backend's canonical provider id, display label, and error text hints."""
    canon = str(canonical or "").strip().lower()
    if not canon:
        return
    _PROVIDER_CANONICAL[canon] = canon
    if canon != "custom":
        _SUBSCRIPTION_FAMILIES.add(canon)
    for alias in aliases:
        akey = str(alias or "").strip().lower()
        if akey:
            _PROVIDER_CANONICAL[akey] = canon
    if label:
        _PROVIDER_LABELS[canon] = label
    if text_hints:
        _PROVIDER_TEXT_HINTS[canon] = tuple(str(h).lower() for h in text_hints if h)

_NON_PROVIDER_NOISE = (
    "gateway_restarted",
    "dsh_startup_timeout",
    "prepare command failed",
    "preparefailed",
    "launch authorization changed",
    "the ticket ended",
    "dsh-superagent is stopping",
    "processing is paused",
    "connection refused",
    "operation_conflict",
)

_QUOTA_PATTERNS = (
    r"\binsufficient[_\s-]*quota\b",
    r"\bbilling[_\s-]*hard[_\s-]*limit",
    r"\bquota[_\s-]*exceeded\b",
    r"\bexceeded\s+your\s+current\s+quota\b",
    r"\busage[_\s-]*limit(?:[_\s-]*reached)?\b",
    r"\bhit\s+your\s+(?:usage\s+)?limit\b",
    r"\b(?:reached|exceeded|hit)\s+(?:your|the)\s+(?:[\w-]+\s+){0,3}(?:usage|plan|model|credit|quota|billing|spending|daily|weekly|monthly|account|subscription)\s+limit\b",
    r"\b(?:usage|plan|token\s+plan|coding\s+plan|subscription|billing|spending|credit|free\s+tier)\s+(?:usage\s+)?(?:limit|quota|cap)\s+(?:reached|exceeded|exhausted|hit)\b",
    r"\bexhausted\s+your\s+(?:capacity|quota)\b",
    r"\bno\s+capacity\s+available\b",
    r"\bcredit\s+balance\s+is\s+too\s+low\b",
    r"\binsufficient[_\s-]*(?:balance|credits?|funds)\b",
    r"\bbudget[_\s-]*exceeded\b",
    r"\bbudget\s+has\s+been\s+exceeded\b",
    r"\bover\s+its\s+model\s+budget\b",
    r"\bout\s+of\s+(?:credits?|quota)\b",
    r"\bno\s+credits?\s+remaining\b",
    r"\b(?:quota|credits?|balance|allowance)\s+(?:has\s+been\s+|is\s+)?(?:exhausted|depleted|used\s+up)\b",
    r"\bpayment[_\s-]*required\b",
    r"\baccount[_\s-]*quota\b",
    r"\b(?:error\s+code|code)\s*[:=]\s*quota\b",
    r"(?:额度|配额|余额|积分|点数|算力|资源包|套餐(?:用量|额度|配额)?)(?:已)?(?:不足|用完|用尽|耗尽|超限|用罄|归零|为\s*0)",
    r"(?:用量|额度|配额|积分|套餐)(?:已)?(?:达|达到|到达|超出|超过|触及)上限",
    r"(?:已)?(?:达到|到达|超出|超过|触及)[^。\n]{0,24}(?:用量|额度|配额|套餐|积分|消费|账单)(?:上限|限额)",
    r"欠费",
)

_AUTH_PATTERNS = (
    r"\binvalid[_\s-]*api[_\s-]*key\b",
    r"\bapi\s+key\s+not\s+valid\b",
    r"\binvalid\s+x-api-key\b",
    r"\bauthentication[_\s-]*(?:error|failed)\b",
    r"\bunauthenticated\b",
    r"\b(?:401\s+)?unauthorized\b",
    r"\b403\s+forbidden\b",
    r"\btoken(?:[_\s-]+(?:is|has))?[_\s-]*expired\b",
    r"\brefresh[_\s-]*token[_\s-]*(?:expired|invalid|revoked|reused)\b",
    r"\binvalid[_\s-]*grant\b",
    r"\bnot\s+logged\s+in\b",
    r"\bplease\s+(?:log\s*in|sign\s*in)\b",
    r"\blogin\s+required\b",
    r"\bre-?authenticate\b",
    r"\baccount[_\s-]*deactivated\b",
    r"\baccount[_\s-]*sign[_\s-]*in[_\s-]*required\b",
    r"\baccount[_\s-]*token[_\s-]*invalid\b",
    r"\binvalid[_\s-]*credential\b",
    r"\bmissing[_\s-]*credential\b",
    r"\b(?:error\s+code|code)\s*[:=]\s*auth\b",
    r"请先(?:登录|(?:使用|通过).*登录)",
    r"登录(?:已失效|已过期|状态失效)",
)

_RATE_LIMIT_PATTERNS = (
    r"\brate[_\s-]*limit(?:[_\s-]*(?:exceeded|error))?\b",
    r"\btoo\s+many\s+requests\b",
    r"\boverloaded[_\s-]*error\b",
    r"\bmodel[_\s-]*overloaded\b",
    r"\b(?:currently\s+)?overloaded\b",
    r"\btemporarily\s+rate-limited\b",
    r"\bresource[_\s-]*exhausted\b",
    r"请求过于频繁",
    r"触发限流",
    r"当前请求较忙",
    r"(?:服务|集群|系统|模型)[^。\n]{0,8}(?:繁忙|过载|拥挤|负载(?:过|较)高)",
    r"(?:速率|频率|并发)(?:限制|超限|达到上限|过高)",
)

_LOG_ISSUE_PREFILTER_RE = re.compile(
    r"\b(?:401|402|403|429|529|insufficient[_\s-]*quota|usage[_\s-]*limit|quota|credit\s+balance|"
    r"overloaded[_\s-]*error|authentication[_\s-]*error|invalid[_\s-]*api[_\s-]*key|"
    r"budget[_\s-]*exceeded|rate[_\s-]*limit|resource[_\s-]*exhausted|payment[_\s-]*required)\b|"
    r"(?:额度|配额|余额|积分|点数|算力|资源包|套餐(?:用量|额度|配额)?)(?:已)?(?:不足|用完|用尽|耗尽|超限|用罄|归零|为\s*0)|"
    r"(?:用量|额度|配额|积分|套餐)(?:已)?(?:达|达到|到达|超出|超过|触及)上限|"
    r"(?:已)?(?:达到|到达|超出|超过|触及)[^。\n]{0,24}(?:用量|额度|配额|套餐|积分|消费|账单)(?:上限|限额)|"
    r"欠费|(?:服务|集群|系统|模型)[^。\n]{0,8}(?:繁忙|过载|拥挤|负载(?:过|较)高)|"
    r"请求过于频繁|触发限流|登录(?:已失效|已过期|状态失效)",
    re.IGNORECASE,
)


def looks_like_provider_issue_line(line: str) -> bool:
    """Fast prefilter for runtime log lines so provider errors are classified without scanning prompt echoes."""
    return bool(line and _LOG_ISSUE_PREFILTER_RE.search(line))

_HTTP_STATUS_RE = re.compile(
    r"(?:\bstatus(?:[_\s-]*code)?\s*[:=]\s*|\bHTTP(?:/\d(?:\.\d)?)?\s+|\bError\s+code:\s*)(401|402|403|422|429|502|503|504|529)\b",
    re.IGNORECASE,
)

_CONTENT_REJECTION_PATTERNS = (
    r"\bunprocessable[_\s-]*entity[_\s-]*error\b",
    r"\bnew_sensitive\b",
    r"\bdata_inspection_failed\b",
    r"\bcontent[_\s-]*(?:filter|moderation|policy|blocked|violation)\b",
    r"\bsafety[_\s-]*(?:filter|violation|blocked)\b",
    r"敏感内容|内容安全|审核未通过",
)


def is_non_retryable_content_error(raw_error: object, *, status_code: int | None = None) -> bool:
    """Return True for deterministic HTTP 422 / content-moderation rejections that must not be retried."""
    if raw_error is None and status_code is None:
        return False
    text, status = _extract_error_signals(raw_error, status_code)
    if status is None:
        resp_obj = getattr(raw_error, "response", None)
        resp_status = getattr(resp_obj, "status_code", None)
        if isinstance(resp_status, int):
            status = resp_status
    if status == 422:
        return True
    if not text:
        return False
    return any(re.search(pat, text, re.IGNORECASE) for pat in _CONTENT_REJECTION_PATTERNS)


def canonical_provider(provider: str | None) -> str:
    raw = str(provider or "").strip().lower()
    if raw.startswith("custom:"):
        return "custom"
    return _PROVIDER_CANONICAL.get(raw, raw or "unknown")


def custom_base_url(provider, model, dotenv):
    return str(model.get("base_url") or dotenv.get("OPENAI_BASE_URL")
               or ("https://api.deepseek.com/v1" if provider == "deepseek" else "")).strip()


def provider_scope(data_dir, provider=None, *, base_url=None):
    """Use subscription identity or a digest of the effective custom endpoint (no credentials)."""
    if provider and re.fullmatch(r"custom:[0-9a-f]{64}", provider):
        return provider
    family = canonical_provider(provider)
    if family in _SUBSCRIPTION_FAMILIES:
        return family
    if family not in _PROVIDER_CANONICAL and family != "unknown":
        with contextlib.suppress(Exception):
            import backends  # ensure pluggable subscription providers register themselves
            _ = backends
        family = canonical_provider(provider)
        if family in _SUBSCRIPTION_FAMILIES:
            return family
    if not base_url:
        from model_setup import load_config, profile_directory
        from superagent_runtime import _parse_dotenv
        model = load_config(Path(data_dir)).get("model") or {}
        configured = str(model.get("provider") or "").strip().lower()
        if not provider or family == "unknown":
            if configured and configured not in _PROVIDER_CANONICAL:
                with contextlib.suppress(Exception):
                    import backends
                    _ = backends
            family = canonical_provider(configured)
        if family in _SUBSCRIPTION_FAMILIES or family == "unknown":
            return family
        # The runtime also accepts OPENAI_BASE_URL from the active profile.
        dotenv = {} if model.get("base_url") else _parse_dotenv(profile_directory(Path(data_dir)) / ".env")
        base_url = custom_base_url(configured or family, model, dotenv)
    if not base_url:
        return family
    with contextlib.suppress(Exception):
        from model_catalog import canonical_custom_endpoint_url
        canonical_url = canonical_custom_endpoint_url(base_url)
        if canonical_url:
            base_url = canonical_url
    try:
        parsed = urlsplit(base_url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return family
    if not host or parsed.scheme not in ("http", "https"):
        return family
    if ":" in host:
        host = "[" + host + "]"
    scheme = parsed.scheme.lower()
    if port and (scheme, port) not in (("http", 80), ("https", 443)):
        host += f":{port}"
    endpoint = f"{scheme}://{host}{parsed.path.rstrip('/')}"
    return "custom:" + hashlib.sha256(endpoint.encode()).hexdigest()


def provider_display_label(provider: str | None) -> str:
    canon = canonical_provider(provider)
    return _PROVIDER_LABELS.get(canon, "当前模型服务")


def _extract_error_signals(raw_error: object, explicit_status: int | None) -> tuple[str, int | None]:
    parts: list[str] = []
    status = explicit_status if isinstance(explicit_status, int) else None

    if raw_error is not None:
        parts.append(str(raw_error))
        for attr in ("status_code", "status"):
            val = getattr(raw_error, attr, None)
            if status is None and isinstance(val, int):
                status = val
        for attr in ("code", "type", "failure_reason"):
            val = getattr(raw_error, attr, None)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
        body = getattr(raw_error, "body", None)
        if isinstance(body, (dict, list)):
            with contextlib.suppress(Exception):
                parts.append(json.dumps(body, ensure_ascii=False))
        elif isinstance(body, str) and body.strip():
            parts.append(body.strip())

    combined = "\n".join(parts)[:16384]
    if status is None and combined:
        m = _HTTP_STATUS_RE.search(combined)
        if m:
            status = int(m.group(1))
    return combined, status


def build_provider_notice(kind: str, *, provider: str = "", now: float | None = None, notice_id: str | None = None) -> dict:
    ts = float(now if now is not None else time.time())
    canon = canonical_provider(provider)
    label = provider_display_label(canon)
    has_named_provider = label != "当前模型服务"

    if kind == "quota":
        title = f"{label} 当前额度已用完" if has_named_provider else "当前模型服务额度已用完"
        message = (
            f"{label} 的可用额度或本周期用量已达上限。你的对话和任务记录都已保留，"
            "可以在「设置 → 模型」中切换到其他模型服务继续使用，或等待额度恢复后再试。"
        )
        short_error = f"{label} 当前额度已用完，可在「设置 → 模型」切换其他服务，或等待额度恢复后再试。"
    elif kind == "auth":
        if canon == "custom":
            title = "自定义 API 密钥需要更新"
            message = (
                "当前自定义 API 的密钥或授权不可用。你的对话和任务记录都已保留，"
                "请前往「设置 → 模型」检查 API 密钥，或切换到其他模型服务。"
            )
            short_error = "自定义 API 密钥不可用，请前往「设置 → 模型」更新或切换服务。"
        else:
            title = f"{label} 需要重新登录" if has_named_provider else "模型服务需要重新登录"
            message = (
                f"{label} 的登录授权已过期或当前账号不可用。你的对话和任务记录都已保留，"
                "请前往「设置 → 模型」重新登录，或切换到其他模型服务继续使用。"
            )
            short_error = f"{label} 登录状态已过期，请前往「设置 → 模型」重新登录或切换服务。"
    elif kind == "rate_limit":
        title = f"{label} 当前请求较忙" if has_named_provider else "当前模型服务请求较忙"
        message = (
            f"{label} 触发了短时速率限制或服务正忙。你的对话和任务记录都已保留，"
            "稍等片刻即可恢复，也可以在「设置 → 模型」中临时切换其他模型服务。"
        )
        short_error = f"{label} 当前请求较忙，请稍候再试或在「设置 → 模型」切换其他服务。"
    else:
        raise ValueError(f"Unsupported provider notice kind: {kind}")

    return {
        "id": notice_id or f"pnotice-{uuid.uuid4().hex[:16]}",
        "kind": kind,
        "provider": canon,
        "provider_label": label,
        "title": title,
        "message": message,
        "short_error": short_error,
        "created_at": ts,
        "updated_at": ts,
    }


def classify_provider_issue(
    raw_error: object,
    *,
    provider: str = "",
    status_code: int | None = None,
    now: float | None = None,
) -> dict | None:
    """Classify an LLM/provider failure into an app-owned reminder dict, or None if not a provider limit/auth issue."""
    if raw_error is None and status_code is None:
        return None

    text, status = _extract_error_signals(raw_error, status_code)
    lowered = text.lower().strip()
    if not lowered and status is None:
        return None

    if any(noise in lowered for noise in _NON_PROVIDER_NOISE):
        return None

    # Infer provider from error text if caller didn't pass a specific one.
    canon = canonical_provider(provider)
    if canon == "unknown":
        for hint_canon, tokens in _PROVIDER_TEXT_HINTS.items():
            if any(tok in lowered for tok in tokens):
                canon = hint_canon
                break

    # 1. Quota / billing / usage cap exhaustion (check before generic 429 rate-limit!)
    if status == 402 or any(re.search(pat, text, re.IGNORECASE) for pat in _QUOTA_PATTERNS):
        return build_provider_notice("quota", provider=canon, now=now)

    # 2. Authentication / login expiration
    relogin_required = getattr(raw_error, "relogin_required", False) is True
    if status in (401, 403) or relogin_required or any(re.search(pat, text, re.IGNORECASE) for pat in _AUTH_PATTERNS):
        # Guard against local OS/tool "Permission denied" unrelated to API auth when status is absent.
        if (
            status not in (401, 403)
            and not relogin_required
            and re.search(r"\berrno\s+13\b|\beacces\b|\boperation not permitted\b", text, re.IGNORECASE)
        ):
            return None
        return build_provider_notice("auth", provider=canon, now=now)

    # 3. Short-term rate limit / overloaded
    if status in (429, 529) or any(re.search(pat, text, re.IGNORECASE) for pat in _RATE_LIMIT_PATTERNS):
        return build_provider_notice("rate_limit", provider=canon, now=now)

    return None


# Provider availability outlives the dismissible UI banner and is scoped to the provider.
_BACKOFF_SECONDS = {"auth": 86400, "quota": 86400, "rate_limit": 60, "unavailable": 300}


def background_issue_kind(error, *, provider="", status_code=None):
    if isinstance(error, BackgroundProviderPaused):
        return error.hold["kind"]
    notice = classify_provider_issue(error, provider=provider, status_code=status_code)
    if notice and notice["kind"] in _BACKOFF_SECONDS:
        return notice["kind"]
    text, status = _extract_error_signals(error, status_code)
    if status in (502, 503, 504) or re.search(
        r"model[_ -](?:unavailable|not[_ -](?:found|available))|模型(?:暂时)?不可用|service unavailable", text, re.I
    ):
        return "unavailable"
    return None


def _provider_deadline(error, now):
    text, _ = _extract_error_signals(error, None)
    for key in ("resets_at", "reset_at", "resets_in_seconds", "retry_after_seconds"):
        match = re.search(r"""['"]?""" + key + r"""['"]?\s*[:=]\s*['"]?([0-9eET:+.Z-]+)""", text, re.I)
        if not match:
            continue
        value = match[1]
        try:
            seconds = float(value)
            if key in ("resets_in_seconds", "retry_after_seconds"):
                seconds += now
            elif seconds >= 1e17:
                seconds /= 1e9
            elif seconds >= 1e14:
                seconds /= 1e6
            elif seconds >= 1e11:
                seconds /= 1e3
        except ValueError:
            try:
                seconds = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except (ValueError, OverflowError):
                continue
        if math.isfinite(seconds) and now < seconds <= now + 14 * 86400:
            return seconds
    headers = getattr(getattr(error, "response", None), "headers", None) or getattr(error, "headers", {})
    retry_after = (headers or {}).get("retry-after") or (headers or {}).get("Retry-After")
    if retry_after:
        try:
            deadline = now + float(retry_after)
        except (TypeError, ValueError):
            try:
                deadline = parsedate_to_datetime(retry_after).timestamp()
            except (TypeError, ValueError, OverflowError):
                return None
        if math.isfinite(deadline) and now < deadline <= now + 14 * 86400:
            return deadline
    return None


def provider_refusal(error):
    """A refusal before gateway admission can safely release the replay deadline."""
    from urllib.error import HTTPError
    if not isinstance(error, HTTPError) or error.code != 429:
        return None
    try:
        details = json.loads(error.read(2048))["error"]
        return details["kind"] if details["code"] == "provider_wait" else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def check_stream_failure(event):
    def field(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)

    if field(event, "type") in ("response.failed", "error"):
        def serialize(value):
            if hasattr(value, "model_dump_json"):
                return json.loads(value.model_dump_json())
            return vars(value) if hasattr(value, "__dict__") else str(value)

        error = RuntimeError("Provider stream failed")
        # Keep nested error metadata and outer reset fields local to classification.
        failure = field(field(event, "response"), "error") or field(event, "error")
        error.body = json.loads(json.dumps({"error": failure, "event": event}, default=serialize, ensure_ascii=False))
        for obj in (failure, event):
            status = field(obj, "status_code") or field(obj, "status")
            if isinstance(status, int):
                error.status_code = status
                break
        raise error


def _valid_hold(value, key, now):
    if not isinstance(value, dict) or not isinstance(value.get("kind"), str) or value["kind"] not in _BACKOFF_SECONDS:
        return None
    until = value.get("until")
    if type(until) not in (float, int) or not now < until <= now + 14 * 86400:
        return None
    return {"kind": value["kind"], "provider": key, "until": until}


def _holds_path(data_dir):
    return Path(data_dir) / "runtime/background-provider-holds.json"


def background_provider_hold(data_dir, provider, now=None):
    now = time.time() if now is None else now
    key = provider_scope(data_dir, provider)
    path = _holds_path(data_dir)
    holds = _read_state(path)
    if key in holds:
        return _valid_hold(holds[key], key, now)
    notice_path = _notice_path(data_dir)
    old = _current_notice(_read_state(notice_path))
    if old and (old.get("scope") or old["provider"]) == key:
        return _notice_hold(old, key, now)
    legacy_keys = holds.keys() - (_SUBSCRIPTION_FAMILIES | {"unknown"})
    legacy_notice = old and not old.get("scope") and old["provider"] not in _SUBSCRIPTION_FAMILIES
    if not key.startswith("custom:") or (not any(not k.startswith("custom:") for k in legacy_keys) and not legacy_notice):
        return None
    # Historical custom holds lacked an address. Bind one once to the configured endpoint.
    if key != provider_scope(data_dir):
        return None
    from model_setup import load_config
    name = (load_config(Path(data_dir)).get("model") or {}).get("provider")
    aliases = {canonical_provider(name), "custom", "momo-custom"}
    with contextlib.suppress(OSError), _notice_lock(notice_path):
        holds = _read_state(path)
        if key in holds:
            return _valid_hold(holds[key], key, now)
        state = _read_state(notice_path)
        old = _current_notice(state)
        candidates = [_valid_hold(holds.get(alias), key, now) for alias in aliases]
        if old and not old.get("scope") and old["provider"] in aliases:
            candidates.append(_notice_hold(old, key, now))
            _write_private_json(notice_path, {**state, "scope": key})
        valid = [hold for hold in candidates if hold]
        if valid:
            for alias in aliases:
                holds.pop(alias, None)
            holds[key] = max(valid, key=lambda hold: hold["until"])
            _write_private_json(path, holds)
            return holds[key]
    return None


def _notice_hold(notice, key, now):
    kind = notice["kind"]
    if kind in _BACKOFF_SECONDS:
        return _valid_hold({"kind": kind, "until": notice["updated_at"] + _BACKOFF_SECONDS[kind]}, key, now)
    return None


class BackgroundProviderPaused(RuntimeError):
    def __init__(self, hold):
        super().__init__(hold["kind"])
        self.hold = hold


def require_background_provider(data_dir, provider):
    hold = background_provider_hold(data_dir, provider)
    if hold:
        raise BackgroundProviderPaused(hold)


@contextlib.contextmanager
def background_provider_request(data_dir, scope):
    """Attribute failures to the route that actually sent the request, even after a settings change."""
    require_background_provider(data_dir, scope)
    try:
        yield
    except BackgroundProviderPaused:
        raise
    except Exception as error:
        if background_issue_kind(error):
            record_provider_issue(data_dir, error, provider=scope)
            hold = background_provider_hold(data_dir, scope)
            if hold:
                raise BackgroundProviderPaused(hold) from error
        raise


def record_background_hold(data_dir, error, *, provider, status_code=None, now=None):
    with contextlib.suppress(OSError), _notice_lock(_notice_path(data_dir)):
        return _record_background_hold_locked(data_dir, error, provider=provider, status_code=status_code, now=now)
    return None


def _record_background_hold_locked(data_dir, error, *, provider, status_code=None, now=None):
    now = time.time() if now is None else now
    if isinstance(error, BackgroundProviderPaused):
        return error.hold
    kind = background_issue_kind(error, provider=provider, status_code=status_code)
    if kind is None:
        return None
    key = provider_scope(data_dir, provider)
    path = _holds_path(data_dir)
    deadline = _provider_deadline(error, now)
    holds = _read_state(path)
    old = _valid_hold(holds.get(key), key, now)
    until = deadline or now + _BACKOFF_SECONDS[kind]
    if old and (old["until"] >= until or (old["kind"] == kind and deadline is None)):
        kind, until = old["kind"], old["until"]
    hold = {"kind": kind, "provider": key, "until": until, "observed_at": now}
    holds[key] = hold
    _write_private_json(path, holds)
    return hold


def _notice_path(data_dir: Path) -> Path:
    return Path(data_dir) / PROVIDER_NOTICE_REL


def _write_private_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".provider-notice-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


@contextlib.contextmanager
def _notice_lock(path: Path):
    # Gateway, recording and illustration workers can report the same failure concurrently.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _read_state(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _current_notice(raw: dict) -> dict | None:
    required = ("id", "kind", "provider", "provider_label", "title", "message", "short_error", "created_at")
    if not all(isinstance(raw.get(k), str) and raw[k] for k in required[:-1]):
        return None
    try:
        created_at = float(raw["created_at"])
        updated_at = float(raw.get("updated_at", created_at))
    except (KeyError, TypeError, ValueError):
        return None
    return {
        **({"scope": raw["scope"]} if isinstance(raw.get("scope"), str) else {}),
        "id": raw["id"],
        "kind": raw["kind"],
        "provider": raw["provider"],
        "provider_label": raw["provider_label"],
        "title": raw["title"],
        "message": raw["message"],
        "short_error": raw["short_error"],
        "created_at": created_at,
        "updated_at": updated_at,
    }


def read_provider_notice(data_dir: Path, *, now: float | None = None) -> dict | None:
    notice = _current_notice(_read_state(_notice_path(data_dir)))
    ref_now = time.time() if now is None else now
    if notice and ref_now - notice["updated_at"] <= NOTICE_MAX_AGE_SECONDS:
        return notice
    return None


def _quota_episodes(state: dict, current: dict | None) -> dict:
    stored = state.get("quota_episodes")
    episodes = {}
    if isinstance(stored, dict):
        for provider, entry in stored.items():
            if (isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]
                    and isinstance(entry.get("created_at"), (int, float))):
                episodes[provider] = entry
    # Carry an already dismissed ID across upgrades from the single-notice format.
    if current and current["kind"] == "quota":
        episodes[current.get("scope") or current["provider"]] = {"id": current["id"], "created_at": current["created_at"]}
    return episodes


def record_provider_issue(
    data_dir: Path,
    raw_error: object,
    *,
    provider: str = "",
    status_code: int | None = None,
    coalesce_seconds: float = NOTICE_COALESCE_SECONDS,
    now: float | None = None,
) -> dict | None:
    ref_now = float(now if now is not None else time.time())
    classified = classify_provider_issue(raw_error, provider=provider, status_code=status_code, now=ref_now)
    path = _notice_path(data_dir)
    if isinstance(raw_error, BackgroundProviderPaused):
        return None
    with contextlib.suppress(OSError), _notice_lock(path):
        key = provider_scope(data_dir, provider or (classified or {}).get("provider"))
        _record_background_hold_locked(data_dir, raw_error, provider=key, status_code=status_code, now=ref_now)
        if classified is None:
            return None
        classified["scope"] = key
        state = _read_state(path)
        current = _current_notice(state)
        episodes = _quota_episodes(state, current)
        if classified["kind"] == "quota":
            episode = episodes.get(key)
            # A successful lightweight request can briefly clear the status while
            # other requests still hit quota. Keep the first reminder for the day.
            if episode and (not episode.get("recovered") or ref_now - episode["created_at"] < QUOTA_REMINDER_INTERVAL):
                classified["id"] = episode["id"]
                classified["created_at"] = episode["created_at"]
            episodes[key] = {"id": classified["id"], "created_at": classified["created_at"]}
        elif (
            current and (current.get("scope") or current["provider"]) == key and current["kind"] == classified["kind"]
            and ref_now - current["updated_at"] <= coalesce_seconds
        ):
            classified["id"] = current["id"]
            classified["created_at"] = current["created_at"]
        _write_private_json(path, {**classified, "quota_episodes": episodes})
    return classified


def clear_provider_notice(data_dir: Path, *, provider: str | None = None) -> bool:
    path = _notice_path(data_dir)
    if not path.is_file():
        return False
    try:
        with _notice_lock(path):
            if provider is None:
                path.unlink()
                return True
            state = _read_state(path)
            current = _current_notice(state)
            episodes = _quota_episodes(state, current)
            canon = provider_scope(data_dir, provider)
            recovered = False
            for key in {canon, "unknown"}:
                episode = episodes.get(key)
                if episode and not episode.get("recovered"):
                    episode["recovered"] = True
                    recovered = True
            if current and (current.get("scope") or current["provider"]) in (canon, "unknown"):
                current = None
            elif not recovered:
                return False
            if current or episodes:
                _write_private_json(path, {**(current or {}), "quota_episodes": episodes})
            else:
                path.unlink()
            return True
    except OSError:
        return False



def clear_verified_provider(data_dir, provider, *, base_url=None, probe_started=None):
    """Clear only a verified route under the same lock as error ingestion."""
    key = provider_scope(data_dir, provider, base_url=base_url)
    # Before settings replace the active endpoint, bind any legacy unscoped hold to it.
    previous = provider_scope(data_dir)
    if previous != key and previous.startswith("custom:"):
        background_provider_hold(data_dir, previous)
    notice_path = _notice_path(data_dir)
    holds_path = _holds_path(data_dir)
    with _notice_lock(notice_path):
        notice = _read_state(notice_path)
        holds = _read_state(holds_path)
        legacy = {key}
        if key.startswith("custom:") and key == provider_scope(data_dir):
            from model_setup import load_config
            configured = (load_config(Path(data_dir)).get("model") or {}).get("provider")
            legacy.update(("custom", "momo-custom", canonical_provider(configured)))
        current = _current_notice(notice)
        if probe_started is not None:
            # A failure observed since the probe began can be newer than its successful reply.
            for alias in legacy:
                entry = holds.get(alias)
                observed = entry.get("observed_at") if isinstance(entry, dict) else None
                if isinstance(observed, (int, float)) and observed >= probe_started:
                    return None
            if current and (current.get("scope") or current["provider"]) in legacy and current["updated_at"] >= probe_started:
                return None
        cleared_id = None
        episodes = _quota_episodes(notice, current)
        for alias in legacy:
            holds.pop(alias, None)
            episodes.pop(alias, None)
        if current and (current.get("scope") or current["provider"]) in legacy:
            cleared_id = current["id"]
            current = None
        # Write the banner first: even if writing the holds file fails, no stale notice can revive it.
        if notice:
            _write_private_json(notice_path, {**(current or {}), "quota_episodes": episodes})
        if holds_path.exists():
            _write_private_json(holds_path, holds)
        return cleared_id
