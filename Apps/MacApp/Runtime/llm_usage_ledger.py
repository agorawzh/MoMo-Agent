"""Lightweight, privacy-safe hourly LLM token & cache-hit ledger stored in `bridge.sqlite`.

Privacy invariants:
- Stores ONLY integer counters + normalized source tag, model ID, and wire protocol.
- NEVER stores prompts, user text, URLs, credentials, or error messages.
- All writes are best-effort and never fail or block an LLM request.
"""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing, nullcontext, suppress
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any

log = logging.getLogger("momo.llm_usage")

RETENTION_SECONDS = 7 * 86400
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY_PATHS: set[str] = set()
_LAST_PRUNE_HOUR: dict[str, int] = {}

_ALLOWED_SOURCES = frozenset({
    "master",
    "worker",
    "memory",
    "triage",
    "summary",
    "today_briefing",
    "today_todos",
    "weekly_wrapped",
    "curator",
    "memory_review",
    "chat_feedback",
    "api_run",
    "oneshot",
    "other",
})
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._:/-]+")

_UPSERT_SQL = """
INSERT INTO llm_usage_hourly (
    bucket_hour, source, model, wire_api,
    calls, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
    total_tokens, timeouts, errors
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(bucket_hour, source, model, wire_api) DO UPDATE SET
    calls = calls + excluded.calls,
    input_tokens = input_tokens + excluded.input_tokens,
    output_tokens = output_tokens + excluded.output_tokens,
    cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens,
    cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens,
    total_tokens = total_tokens + excluded.total_tokens,
    timeouts = timeouts + excluded.timeouts,
    errors = errors + excluded.errors
"""


def _pos_int(obj: Any, attr: str) -> int:
    val = obj.get(attr) if isinstance(obj, dict) else getattr(obj, attr, None)
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return val
    return 0


def _sanitize_source(source: str | None) -> str:
    cleaned = str(source or "").strip().lower()
    if cleaned in _ALLOWED_SOURCES:
        return cleaned
    return "other"


def _sanitize_label(value: str | None, max_len: int) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("", str(value or "").strip())
    return cleaned[:max_len]


def extract_usage_breakdown(response: Any) -> dict[str, int]:
    """Normalize provider token usage into uncached input, output, cache read/write, and total.

    Normalizes Anthropic (`input_tokens` excludes cache reads/writes), OpenAI/Codex
    (`prompt_tokens`/`input_tokens` includes `cached_tokens`), and DeepSeek (`prompt_tokens`
    includes `prompt_cache_hit_tokens`) so `input_tokens` consistently represents uncached input.
    """
    usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    if usage is None:
        return {}

    anthropic_cache_read = _pos_int(usage, "cache_read_input_tokens")
    anthropic_cache_write = _pos_int(usage, "cache_creation_input_tokens")
    prompt_details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else getattr(usage, "prompt_tokens_details", None)
    input_details = usage.get("input_tokens_details") if isinstance(usage, dict) else getattr(usage, "input_tokens_details", None)
    openai_cached = (
        _pos_int(prompt_details, "cached_tokens")
        or _pos_int(input_details, "cached_tokens")
        or _pos_int(usage, "prompt_cache_hit_tokens")
    )

    raw_input = _pos_int(usage, "input_tokens") or _pos_int(usage, "prompt_tokens")
    output_tokens = _pos_int(usage, "output_tokens") or _pos_int(usage, "completion_tokens")
    total_tokens = _pos_int(usage, "total_tokens")

    if anthropic_cache_read or anthropic_cache_write:
        input_tokens = raw_input
        cache_read_tokens = anthropic_cache_read
        cache_write_tokens = anthropic_cache_write
        if not total_tokens:
            total_tokens = input_tokens + output_tokens + cache_read_tokens + cache_write_tokens
    else:
        cache_read_tokens = openai_cached
        cache_write_tokens = 0
        input_tokens = max(0, raw_input - cache_read_tokens) if raw_input else 0
        if not total_tokens:
            total_tokens = raw_input + output_tokens

    if not any((input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, total_tokens)):
        return {}
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_tokens": total_tokens,
    }


def _ledger_db_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "superagent/bridge.sqlite"


def _connect_rw(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(str(db_path), timeout=3.0)
    with suppress(OSError):
        os.chmod(db_path, 0o600)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=3000")
    return conn


def _ensure_schema(db_path: Path, conn: sqlite3.Connection) -> None:
    key = str(db_path.resolve())
    with _SCHEMA_LOCK:
        if key in _SCHEMA_READY_PATHS and db_path.is_file():
            return
        # `bucket_hour` is the leftmost column of the composite PRIMARY KEY, so SQLite's
        # autoindex already accelerates `bucket_hour >= ?` range scans without a duplicate index.
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS llm_usage_hourly (
                bucket_hour INTEGER NOT NULL,
                source TEXT NOT NULL,
                model TEXT NOT NULL,
                wire_api TEXT NOT NULL,
                calls INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                timeouts INTEGER NOT NULL DEFAULT 0,
                errors INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (bucket_hour, source, model, wire_api)
            );
            """
        )
        _SCHEMA_READY_PATHS.add(key)


def _normalize_row_params(entry: dict[str, Any], bucket_hour: int) -> tuple[Any, ...] | None:
    clean_source = _sanitize_source(entry.get("source"))
    clean_model = _sanitize_label(entry.get("model"), 80) or "unknown"
    clean_wire = _sanitize_label(entry.get("wire_api"), 40) or "unknown"
    in_tok = max(0, int(entry.get("input_tokens") or 0))
    out_tok = max(0, int(entry.get("output_tokens") or 0))
    cr_tok = max(0, int(entry.get("cache_read_tokens") or 0))
    cw_tok = max(0, int(entry.get("cache_write_tokens") or 0))
    tot_tok = max(0, int(entry.get("total_tokens") or 0)) or (in_tok + out_tok + cr_tok + cw_tok)
    n_calls = max(0, int(entry.get("calls", 1) or 0))
    n_timeout = 1 if entry.get("timeout") else 0
    n_error = 1 if entry.get("error") else 0
    if not any((n_calls, in_tok, out_tok, cr_tok, cw_tok, tot_tok, n_timeout, n_error)):
        return None
    return (
        bucket_hour,
        clean_source,
        clean_model,
        clean_wire,
        n_calls,
        in_tok,
        out_tok,
        cr_tok,
        cw_tok,
        tot_tok,
        n_timeout,
        n_error,
    )


def record_llm_usage_batch(
    data_dir: Path | str,
    entries: Sequence[dict[str, Any]],
    *,
    conn: sqlite3.Connection | None = None,
    now: float | None = None,
) -> None:
    """Persist a batch of hourly usage increments in one SQLite transaction (best-effort, never raises)."""
    if not entries:
        return
    try:
        db_path = _ledger_db_path(data_dir)
        ts = time.time() if now is None else float(now)
        bucket_hour = int(ts // 3600) * 3600
        rows = [
            params
            for entry in entries
            if (params := _normalize_row_params(entry, bucket_hour)) is not None
        ]
        if not rows:
            return
        key = str(db_path.resolve())
        cm = nullcontext(conn) if conn is not None else closing(_connect_rw(db_path))
        with cm as active_conn:
            _ensure_schema(db_path, active_conn)
            with active_conn:
                active_conn.executemany(_UPSERT_SQL, rows)
                should_prune = False
                with _SCHEMA_LOCK:
                    if _LAST_PRUNE_HOUR.get(key) != bucket_hour:
                        _LAST_PRUNE_HOUR[key] = bucket_hour
                        should_prune = True
                if should_prune:
                    active_conn.execute(
                        "DELETE FROM llm_usage_hourly WHERE bucket_hour < ?",
                        (bucket_hour - RETENTION_SECONDS,),
                    )
    except Exception:
        log.debug("Failed to record llm usage ledger batch", exc_info=True)


def record_llm_usage(
    data_dir: Path | str,
    *,
    source: str,
    model: str = "",
    wire_api: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    total_tokens: int = 0,
    calls: int = 1,
    timeout: bool = False,
    error: bool = False,
    conn: sqlite3.Connection | None = None,
    now: float | None = None,
) -> None:
    """Increment one hourly aggregated usage bucket in `bridge.sqlite` (best-effort, never raises)."""
    record_llm_usage_batch(
        data_dir,
        [
            {
                "source": source,
                "model": model,
                "wire_api": wire_api,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read_tokens,
                "cache_write_tokens": cache_write_tokens,
                "total_tokens": total_tokens,
                "calls": calls,
                "timeout": timeout,
                "error": error,
            }
        ],
        conn=conn,
        now=now,
    )


def record_response_usage(
    data_dir: Path | str,
    *,
    source: str,
    model: str,
    wire_api: str,
    response: Any,
    conn: sqlite3.Connection | None = None,
    now: float | None = None,
) -> None:
    """Extract normalized token usage from an SDK response and record one ledger call."""
    breakdown = extract_usage_breakdown(response)
    record_llm_usage(
        data_dir,
        source=source,
        model=model,
        wire_api=wire_api,
        input_tokens=breakdown.get("input_tokens", 0),
        output_tokens=breakdown.get("output_tokens", 0),
        cache_read_tokens=breakdown.get("cache_read_tokens", 0),
        cache_write_tokens=breakdown.get("cache_write_tokens", 0),
        total_tokens=breakdown.get("total_tokens", 0),
        calls=1,
        conn=conn,
        now=now,
    )


def _format_bucket_stats(row: dict[str, int]) -> dict[str, Any]:
    in_tok = int(row.get("input_tokens", 0))
    out_tok = int(row.get("output_tokens", 0))
    cr_tok = int(row.get("cache_read_tokens", 0))
    cw_tok = int(row.get("cache_write_tokens", 0))
    tot_tok = int(row.get("total_tokens", 0))
    prompt_denom = in_tok + cr_tok + cw_tok
    cache_hit_ratio = round(cr_tok / prompt_denom, 4) if prompt_denom > 0 else None
    return {
        "calls": int(row.get("calls", 0)),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cr_tok,
        "cache_write_tokens": cw_tok,
        "total_tokens": tot_tok,
        "cache_hit_ratio": cache_hit_ratio,
        "timeouts": int(row.get("timeouts", 0)),
        "errors": int(row.get("errors", 0)),
    }


def summarize_llm_usage(
    data_dir: Path | str,
    *,
    hours: int = 48,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Read-only summary of recent LLM usage & cache hit ratio for diagnostics (ZERO user text)."""
    db_path = _ledger_db_path(data_dir)
    if not db_path.is_file() or db_path.is_symlink():
        return None
    ts = time.time() if now is None else float(now)
    cutoff_bucket = int((ts - max(1, int(hours)) * 3600) // 3600) * 3600
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)) as conn:
            conn.row_factory = sqlite3.Row
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_usage_hourly'"
            ).fetchone()
            if exists is None:
                return None
            rows = conn.execute(
                """
                SELECT source, model, wire_api,
                       SUM(calls) AS calls,
                       SUM(input_tokens) AS input_tokens,
                       SUM(output_tokens) AS output_tokens,
                       SUM(cache_read_tokens) AS cache_read_tokens,
                       SUM(cache_write_tokens) AS cache_write_tokens,
                       SUM(total_tokens) AS total_tokens,
                       SUM(timeouts) AS timeouts,
                       SUM(errors) AS errors
                FROM llm_usage_hourly
                WHERE bucket_hour >= ?
                GROUP BY source, model, wire_api
                ORDER BY total_tokens DESC, calls DESC
                """,
                (cutoff_bucket,),
            ).fetchall()
    except sqlite3.Error:
        return None

    if not rows:
        return None

    totals = {k: 0 for k in ("calls", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens", "timeouts", "errors")}
    by_source_acc: dict[str, dict[str, int]] = {}
    by_model_acc: dict[tuple[str, str], dict[str, int]] = {}

    for r in rows:
        src = str(r["source"])
        mdl = str(r["model"])
        wire = str(r["wire_api"])
        src_bucket = by_source_acc.setdefault(src, {k: 0 for k in totals})
        mdl_bucket = by_model_acc.setdefault((mdl, wire), {k: 0 for k in totals})
        for k in totals:
            val = int(r[k] or 0)
            totals[k] += val
            src_bucket[k] += val
            mdl_bucket[k] += val

    by_source = {
        src: _format_bucket_stats(stats)
        for src, stats in sorted(by_source_acc.items(), key=lambda kv: (-kv[1]["total_tokens"], -kv[1]["calls"], kv[0]))
    }
    by_model_protocol = [
        {"model": mdl, "wire_api": wire, **_format_bucket_stats(stats)}
        for (mdl, wire), stats in sorted(by_model_acc.items(), key=lambda kv: (-kv[1]["total_tokens"], -kv[1]["calls"], kv[0]))
    ]
    return {
        "window_hours": int(hours),
        "totals": _format_bucket_stats(totals),
        "by_source": by_source,
        "by_model_protocol": by_model_protocol,
    }
