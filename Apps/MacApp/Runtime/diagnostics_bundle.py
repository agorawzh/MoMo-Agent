"""Privacy-safe redacted diagnostic ZIP builder, local exporter, and one-click uploader.

Privacy invariants (strict allowlist):
- NEVER reads user chat messages, recording transcripts, audio clips, memory notes,
  `.env`, `auth.json`, `api-key`, `push-gateway.json`, or pairing credentials.
- Every included log/text artifact passes through `redact_text` + `redact_paths`.
- Uploads are strictly opt-in (triggered by explicit user action) to a write-only
  endpoint (`https://diag.momoagent.im` by default, overridable for self-hosters)
  without following HTTP redirects.
"""
from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import platform
import sqlite3
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

from llm_usage_ledger import summarize_llm_usage
from runtime_logging import (
    read_app_version_info,
    redact_paths,
    redact_text,
    safe_endpoint_host,
)

log = logging.getLogger("momo.diagnostics")

DEFAULT_DIAGNOSTICS_UPLOAD_URL = "https://diag.momoagent.im"
MAX_UPLOAD_BUNDLE_BYTES = 3_500_000  # 3.5 MiB hard ceiling (< 4 MiB Worker cap)
MAX_LOCAL_EXPORTS_RETAINED = 5
MAX_NOTE_CHARS = 280
MAX_CLIENT_DIAG_BYTES = 128 * 1024

# (relative_to_data_dir, archive_name, max_tail_bytes, optional_for_trim)
_LOG_SPECS: tuple[tuple[str, str, int, bool], ...] = (
    ("runtime/desktop-momo_agent.log", "logs/desktop-momo_agent.log", 512 * 1024, False),
    ("runtime/desktop-momo_agent.log.1", "logs/desktop-momo_agent.log.1", 256 * 1024, True),
    ("superagent/dsh.log", "logs/dsh.log", 512 * 1024, False),
    ("superagent/dsh.log.1", "logs/dsh.log.1", 256 * 1024, True),
    ("runtime/desktop-access_server.log", "logs/desktop-access_server.log", 256 * 1024, False),
    ("runtime/desktop-access_server.log.1", "logs/desktop-access_server.log.1", 128 * 1024, True),
    ("access/phone-link.log", "logs/phone-link.log", 256 * 1024, False),
    ("access/phone-link.log.1", "logs/phone-link.log.1", 128 * 1024, True),
)


class DiagnosticsUploadError(RuntimeError):
    """Structured error raised when diagnostic bundle upload fails."""

    def __init__(self, message: str, *, code: str = "upload_failed", status: int = 502) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "Redirects are disabled for diagnostic uploads",
            headers,
            fp,
        )


def validate_upload_url(raw_url: str) -> str:
    """Validate diagnostic upload gateway base URL (HTTPS or loopback HTTP for tests)."""
    cleaned = str(raw_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    is_loopback = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
    if (
        (parsed.scheme != "https" and not is_loopback)
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError("Invalid diagnostics upload endpoint")
    return cleaned


def resolve_upload_url(data: Path) -> str:
    """Resolve diagnostics upload base URL from env, optional local override file, or default."""
    env_url = os.environ.get("MOMO_DIAGNOSTICS_UPLOAD_URL", "").strip()
    if env_url:
        return validate_upload_url(env_url)
    cfg_path = Path(data) / "diagnostics-gateway.json"
    if cfg_path.is_file() and not cfg_path.is_symlink():
        with suppress(Exception):
            doc = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and doc.get("url"):
                return validate_upload_url(str(doc["url"]))
    return DEFAULT_DIAGNOSTICS_UPLOAD_URL


def _read_tail_redacted(path: Path, max_bytes: int) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            total = fh.tell()
            start = max(0, total - max_bytes)
            fh.seek(start)
            raw = fh.read(max_bytes)
    except OSError:
        return None
    text = raw.decode("utf-8", errors="replace")
    prefix = f"[... truncated earlier {start} bytes ...]\n" if start > 0 else ""
    return prefix + redact_paths(redact_text(text))


def _pid_status(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {"present": False, "pid": None, "alive": False}
    try:
        stat = path.stat()
        payload = json.loads(path.read_text(encoding="utf-8"))
        pid = int(payload.get("pid", 0)) or None
    except Exception:
        return {"present": True, "pid": None, "alive": False}
    alive = False
    if pid is not None and pid > 1:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
    return {
        "present": True,
        "pid": pid,
        "alive": alive,
        "mtime": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
    }


def _read_profile_model_metadata(data: Path) -> dict[str, str]:
    """Read ONLY provider, model name, and endpoint hostname from config.yaml (never secrets)."""
    candidates = [data / "profile/config.yaml", data / "hermes/config.yaml"]
    for path in candidates:
        if not path.is_file() or path.is_symlink():
            continue
        with suppress(Exception):
            text = path.read_text(encoding="utf-8")
            doc = json.loads(text)
            model_cfg = doc.get("model") if isinstance(doc, dict) else None
            if isinstance(model_cfg, dict):
                return {
                    "provider": str(model_cfg.get("provider") or ""),
                    "model": str(model_cfg.get("default") or ""),
                    "endpoint_host": safe_endpoint_host(str(model_cfg.get("base_url") or "")),
                }
    return {"provider": "", "model": "", "endpoint_host": ""}


def _read_engine_metadata(data: Path) -> dict[str, Any]:
    path = data / "runtime/engine.json"
    if not path.is_file() or path.is_symlink():
        return {}
    with suppress(Exception):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict):
            return {
                k: doc[k]
                for k in ("engine", "proactive_mode")
                if k in doc and isinstance(doc[k], (str, bool, int, float))
            }
    return {}


def _read_provider_notice_metadata(data: Path) -> dict[str, Any] | None:
    path = data / "runtime/provider_notice.json"
    if not path.is_file() or path.is_symlink():
        return None
    with suppress(Exception):
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            return None
        return {
            "kind": str(doc.get("kind") or ""),
            "provider": str(doc.get("provider") or ""),
            "scope": str(doc.get("scope") or ""),
            "updated_at": doc.get("updated_at"),
            "short_error": redact_text(str(doc.get("short_error") or ""), max_len=200),
        }
    return None


def _read_bridge_metadata(data: Path) -> dict[str, Any]:
    """Read metadata-only chat_runs & api_runs rows from superagent/bridge.sqlite (ZERO user text)."""
    db_path = data / "superagent/bridge.sqlite"
    if not db_path.is_file() or db_path.is_symlink():
        return {"present": False, "recent_chat_runs": [], "recent_api_runs": [], "pending_failure_replies": 0}
    out: dict[str, Any] = {
        "present": True,
        "db_size_kb": round(db_path.stat().st_size / 1024.0, 1),
        "recent_chat_runs": [],
        "recent_api_runs": [],
        "pending_failure_replies": 0,
    }
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            chat_rows = conn.execute(
                """
                SELECT
                    r.run_id, r.status, r.intent, r.delivery_state, r.execution_generation,
                    r.wait_reason, r.cancel_requested, r.ticket_id, r.trigger_id,
                    r.error, r.created_at, r.updated_at,
                    t.kind AS trigger_kind, t.polled_at AS trigger_polled_at
                FROM chat_runs r
                LEFT JOIN triggers t ON t.id = r.trigger_id
                ORDER BY r.seq DESC
                LIMIT 30
                """
            ).fetchall()
            for r in chat_rows:
                created = r["created_at"]
                updated = r["updated_at"]
                polled = r["trigger_polled_at"]
                out["recent_chat_runs"].append({
                    "run_id": r["run_id"],
                    "status": r["status"],
                    "intent": r["intent"],
                    "delivery_state": r["delivery_state"],
                    "generation": r["execution_generation"],
                    "wait_reason": r["wait_reason"],
                    "cancel_requested": bool(r["cancel_requested"]),
                    "ticket_id": r["ticket_id"],
                    "trigger_id": r["trigger_id"],
                    "trigger_kind": r["trigger_kind"],
                    "polled": polled is not None,
                    "poll_delay_s": round(polled - created, 2) if (polled is not None and created is not None) else None,
                    "duration_s": round(updated - created, 2) if (updated is not None and created is not None) else None,
                    "error": redact_text(str(r["error"]), max_len=160) if r["error"] else None,
                    "created_at": created,
                    "updated_at": updated,
                })
            with suppress(sqlite3.Error):
                api_rows = conn.execute(
                    """
                    SELECT run_id, status, error_text, created_at, updated_at
                    FROM api_runs
                    ORDER BY created_at DESC
                    LIMIT 20
                    """
                ).fetchall()
                for r in api_rows:
                    out["recent_api_runs"].append({
                        "run_id": r["run_id"],
                        "status": r["status"],
                        "error": redact_text(str(r["error_text"]), max_len=160) if r["error_text"] else None,
                        "created_at": r["created_at"],
                        "updated_at": r["updated_at"],
                    })
            with suppress(sqlite3.Error):
                cnt = conn.execute("SELECT COUNT(*) FROM pending_chat_failure_replies").fetchone()
                out["pending_failure_replies"] = int(cnt[0]) if cnt else 0
            with suppress(sqlite3.Error):
                trig_counts = conn.execute(
                    "SELECT kind, COUNT(*), SUM(CASE WHEN polled_at IS NULL THEN 1 ELSE 0 END) "
                    "FROM triggers GROUP BY kind"
                ).fetchall()
                out["trigger_counts"] = {
                    str(row[0]): {"total": int(row[1]), "unpolled": int(row[2] or 0)}
                    for row in trig_counts
                }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        out["sqlite_error"] = type(exc).__name__
    return out


def _read_context_db_stats(data: Path) -> dict[str, Any]:
    """Read job state counts only from context/context.sqlite (ZERO transcripts or memories)."""
    db_path = data / "context/context.sqlite"
    if not db_path.is_file() or db_path.is_symlink():
        return {"present": False}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            stale_unadmitted = conn.execute(
                """
                SELECT COUNT(*)
                FROM jobs j
                LEFT JOIN sources s ON s.id = j.source_id
                WHERE j.first_attempt IS NULL
                  AND j.state NOT IN ('done', 'superseded', 'running')
                  AND (s.id IS NULL OR s.deleted = 1 OR j.source_revision != s.revision)
                """
            ).fetchone()[0]
            states = {
                str(state): int(count)
                for state, count in conn.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state").fetchall()
            }
        finally:
            conn.close()
        return {
            "present": True,
            "db_size_mb": round(db_path.stat().st_size / (1024 * 1024), 2),
            "job_states": states,
            "stale_unadmitted_jobs": int(stale_unadmitted),
        }
    except sqlite3.Error as exc:
        return {"present": True, "sqlite_error": type(exc).__name__}


def _read_network_timing_summary(data: Path) -> dict[str, Any] | None:
    """Extract strictly allowlisted timing & WebRTC stats (no IPs, addresses, or credentials)."""
    nt_path = data / "tailscale/network-timing.json"
    if not nt_path.is_file() or nt_path.is_symlink():
        return None
    try:
        doc = json.loads(nt_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    raw_events = doc.get("requests")
    if not isinstance(raw_events, list):
        return None
    allowed_scalar_keys = ("at", "category", "event", "stage", "lane", "http", "status", "durationMs", "method")
    entries: list[dict[str, Any]] = []
    for item in raw_events[-80:]:
        if not isinstance(item, dict):
            continue
        clean: dict[str, Any] = {}
        for k in allowed_scalar_keys:
            if k in item and isinstance(item[k], (str, int, float, bool)):
                clean[k] = redact_text(str(item[k]), max_len=120) if isinstance(item[k], str) else item[k]
        if isinstance(item.get("statistics"), dict):
            stats = item["statistics"]
            clean["stats"] = {
                sk: stats[sk]
                for sk in (
                    "outbound-rtp.frameWidth",
                    "outbound-rtp.frameHeight",
                    "outbound-rtp.framesPerSecond",
                    "outbound-rtp.qualityLimitationReason",
                    "pair.rttMs",
                    "pair.localType",
                    "pair.remoteType",
                    "codec.mimeType",
                )
                if sk in stats
            }
        if clean:
            entries.append(clean)
    return {"recent_events": entries, "total_recorded": len(raw_events)}


def _select_newest_records(items: list[Any], *, limit: int, time_keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """Return up to `limit` newest dict entries regardless of whether caller passed newest-first or oldest-first."""
    dicts = [item for item in items if isinstance(item, dict)]
    if len(dicts) <= limit:
        return dicts
    has_ts = any(any(isinstance(item.get(k), str) and item.get(k) for k in time_keys) for item in dicts)
    if not has_ts:
        return dicts[:limit]
    indexed = list(enumerate(dicts))
    indexed.sort(
        key=lambda pair: (
            next((str(pair[1][k]) for k in time_keys if isinstance(pair[1].get(k), str) and pair[1].get(k)), ""),
            -pair[0],
        ),
        reverse=True,
    )
    return [pair[1] for pair in indexed[:limit]]


def _sanitize_orchestrator_error(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("turn", "seq", "status"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            out[key] = val
    for key, max_len in (("at", 64), ("code", 80), ("provider", 80), ("message", 200)):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = redact_paths(redact_text(val.strip(), max_len=max_len))
    raw_triggers = raw.get("triggerIds")
    if isinstance(raw_triggers, list):
        out["trigger_count"] = len(raw_triggers)
    return out or None


def _sanitize_master_session(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("status", "lastTurnEndReason"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()[:40]
    for key in (
        "inboxPending",
        "eventCount",
        "sizeBytes",
        "estimatedTokens",
        "contextWindow",
        "consecutiveMaxTokensTurns",
        "compactionFailures",
    ):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            out[key] = val
    raw_events = raw.get("recentEvents")
    if isinstance(raw_events, list):
        events: list[dict[str, Any]] = []
        for item in raw_events[-12:]:
            if not isinstance(item, dict):
                continue
            clean_ev: dict[str, Any] = {}
            for k in ("seq", "status", "retry", "inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens", "toolCalls"):
                v = item.get(k)
                if isinstance(v, int) and not isinstance(v, bool):
                    clean_ev[k] = v
            for k, lim in (("at", 64), ("type", 40), ("kind", 40), ("code", 64), ("provider", 64)):
                v = item.get(k)
                if isinstance(v, str) and v.strip():
                    clean_ev[k] = redact_text(v.strip(), max_len=lim)
            if clean_ev:
                events.append(clean_ev)
        out["recent_events"] = events
    raw_usage = raw.get("sessionUsage")
    if isinstance(raw_usage, dict):
        clean_usage: dict[str, dict[str, int]] = {}
        for role in ("master", "worker", "memory"):
            bucket = raw_usage.get(role)
            if isinstance(bucket, dict):
                clean_bucket = {
                    k: v
                    for k in ("calls", "inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens", "totalTokens")
                    if isinstance((v := bucket.get(k)), int) and not isinstance(v, bool) and v >= 0
                }
                if clean_bucket:
                    clean_usage[role] = clean_bucket
        if clean_usage:
            out["session_usage"] = clean_usage
    return out or None


def _sanitize_dsh_snapshot(gateway_state: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(gateway_state, dict):
        return None
    snap: dict[str, Any] = {}
    if isinstance(gateway_state.get("health"), dict):
        sanitized_health: dict[str, Any] = {}
        for section, val in gateway_state["health"].items():
            if isinstance(val, dict):
                sanitized_health[str(section)] = {
                    k: (redact_text(str(v), max_len=200) if isinstance(v, str) else v)
                    for k, v in val.items()
                    if k in ("state", "detail", "code", "status", "at", "provider")
                }
        snap["health"] = sanitized_health
    if "paused" in gateway_state:
        snap["paused"] = bool(gateway_state["paused"])
    orch_err = _sanitize_orchestrator_error(gateway_state.get("orchestratorError"))
    if orch_err:
        snap["orchestrator_error"] = orch_err
    master_sess = _sanitize_master_session(gateway_state.get("masterSession"))
    if master_sess:
        snap["master_session"] = master_sess
    raw_decisions = gateway_state.get("decisions")
    if isinstance(raw_decisions, list):
        decs: list[dict[str, Any]] = []
        for dec in _select_newest_records(raw_decisions, limit=25, time_keys=("at",)):
            reason_codes: list[str] = []
            raw_reason = dec.get("reason")
            if isinstance(raw_reason, list):
                for item in raw_reason:
                    if isinstance(item, dict) and item.get("code"):
                        reason_codes.append(str(item["code"]))
            decs.append({
                "id": dec.get("id"),
                "kind": dec.get("kind"),
                "decision": dec.get("decision"),
                "at": dec.get("at"),
                "ticketId": dec.get("ticketId"),
                "triggerIds": dec.get("triggerIds") if isinstance(dec.get("triggerIds"), list) else (
                    [dec["triggerId"]] if dec.get("triggerId") else []
                ),
                "reason_codes": reason_codes,
            })
        snap["recent_decisions"] = decs
    raw_tickets = gateway_state.get("tickets")
    if isinstance(raw_tickets, list):
        tks: list[dict[str, Any]] = []
        for t in _select_newest_records(raw_tickets, limit=20, time_keys=("updatedAt", "createdAt")):
            ended = t.get("ended")
            tks.append({
                "id": t.get("id"),
                "state": t.get("state"),
                "stage": t.get("stage"),
                "action": t.get("action"),
                "strength": t.get("strength"),
                "outcome": ended.get("outcome") if isinstance(ended, dict) else t.get("outcome"),
                "ended_reason": ended.get("reason") if isinstance(ended, dict) else None,
                "resultDelivery": t.get("resultDelivery"),
                "createdAt": t.get("createdAt"),
                "updatedAt": t.get("updatedAt"),
            })
        snap["recent_tickets"] = tks
    return snap


def _sanitize_client_context(raw: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, limit in (("platform", 32), ("client_version", 32), ("client_build", 32), ("note", MAX_NOTE_CHARS)):
        val = raw.get(key)
        if isinstance(val, str):
            cleaned = redact_paths(redact_text(val.strip(), max_len=limit))
            if cleaned:
                out[key] = cleaned
    return out


def build_diagnostics_summary(
    data: Path,
    *,
    gateway_state: dict[str, Any] | None = None,
    client_context: dict[str, Any] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Build the redacted, metadata-only `summary.json` document."""
    data = Path(data)
    app_info = read_app_version_info(repo_root)
    profile_meta = _read_profile_model_metadata(data)
    engine_meta = _read_engine_metadata(data)
    mac_ver = ""
    if sys.platform == "darwin":
        with suppress(Exception):
            mac_ver = platform.mac_ver()[0]

    gw = gateway_state if isinstance(gateway_state, dict) else {}
    runtime_info: dict[str, Any] = {
        "engine": str(gw.get("engine") or engine_meta.get("engine") or ""),
        "proactive_mode": engine_meta.get("proactive_mode"),
        "provider": str(gw.get("provider") or profile_meta.get("provider") or ""),
        "model": str(gw.get("model") or profile_meta.get("model") or ""),
        "endpoint_host": str(gw.get("endpoint_host") or profile_meta.get("endpoint_host") or ""),
        "wire_api": gw.get("wire_api"),
        "context_window": gw.get("context_window"),
        "dsh_ready": gw.get("dsh_ready"),
        "dsh_error": redact_text(str(gw["dsh_error"]), max_len=200) if gw.get("dsh_error") else None,
        "uptime_s": gw.get("uptime_s"),
        "gateway_process": _pid_status(data / "runtime/desktop-momo_agent.pid"),
        "access_process": _pid_status(data / "runtime/desktop-access_server.pid"),
        "dsh_process": _pid_status(data / "superagent/dsh.pid"),
    }

    summary: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "app": {
            "version": app_info["version"],
            "build": app_info["build"],
            "macos_version": mac_ver or platform.platform(),
            "arch": platform.machine(),
            "python_version": platform.python_version(),
        },
        "runtime": runtime_info,
        "provider_notice": _read_provider_notice_metadata(data),
        "bridge": _read_bridge_metadata(data),
        "context_db": _read_context_db_stats(data),
    }
    llm_usage = summarize_llm_usage(data, hours=48)
    if llm_usage is not None:
        summary["llm_usage_48h"] = llm_usage
    dsh_snap = _sanitize_dsh_snapshot(gw)
    if dsh_snap:
        summary["live_orchestrator"] = dsh_snap
    clean_client = _sanitize_client_context(client_context)
    if clean_client:
        summary["client_context"] = clean_client
    return summary


def build_diagnostics_zip_bytes(
    data: Path,
    *,
    gateway_state: dict[str, Any] | None = None,
    client_context: dict[str, Any] | None = None,
    client_diagnostics: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    max_zip_bytes: int = MAX_UPLOAD_BUNDLE_BYTES,
) -> tuple[bytes, dict[str, Any]]:
    """Build a privacy-safe redacted `.zip` archive in memory and return `(zip_bytes, metadata)`."""
    data = Path(data)
    summary = build_diagnostics_summary(
        data,
        gateway_state=gateway_state,
        client_context=client_context,
        repo_root=repo_root,
    )

    artifacts: list[tuple[str, bytes, bool]] = []
    for rel_path, arc_name, tail_bytes, optional in _LOG_SPECS:
        content = _read_tail_redacted(data / rel_path, tail_bytes)
        if content is not None:
            artifacts.append((arc_name, content.encode("utf-8"), optional))

    prepare_log = data.parent / "momo-prepare.log"
    prepare_text = _read_tail_redacted(prepare_log, 128 * 1024)
    if prepare_text is not None:
        artifacts.append(("logs/momo-prepare.log", prepare_text.encode("utf-8"), True))

    net_summary = _read_network_timing_summary(data)
    if net_summary is not None:
        artifacts.append((
            "logs/network-timing-summary.json",
            (json.dumps(net_summary, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            True,
        ))

    if isinstance(client_diagnostics, dict) and client_diagnostics:
        raw_client = json.dumps(client_diagnostics, ensure_ascii=False, indent=2)
        redacted_client = redact_paths(redact_text(raw_client, max_len=MAX_CLIENT_DIAG_BYTES))
        artifacts.append(("logs/client-diagnostics.json", (redacted_client + "\n").encode("utf-8"), False))

    def _pack(items: list[tuple[str, bytes, bool]]) -> tuple[bytes, list[str]]:
        included = ["summary.json", *[name for name, _, _ in items]]
        summary_with_files = {
            **summary,
            "included_files": [
                {"name": name, "uncompressed_bytes": len(payload)}
                for name, payload, _ in items
            ],
        }
        summary_bytes = (json.dumps(summary_with_files, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("summary.json", summary_bytes)
            for name, payload, _ in items:
                zf.writestr(name, payload)
        return buf.getvalue(), included

    zip_bytes, included_files = _pack(artifacts)
    if len(zip_bytes) > max_zip_bytes:
        # Drop optional rotated/secondary files first if the archive ever exceeds the cap.
        trimmed = [item for item in artifacts if not item[2]]
        zip_bytes, included_files = _pack(trimmed)
    if len(zip_bytes) > max_zip_bytes:
        # Still oversized (extremely unlikely for text logs): halve primary log tails.
        compact = [
            (name, payload[-(128 * 1024):], opt)
            for name, payload, opt in artifacts
            if not opt
        ]
        zip_bytes, included_files = _pack(compact)

    sha256 = hashlib.sha256(zip_bytes).hexdigest()
    meta = {
        "size_bytes": len(zip_bytes),
        "sha256": sha256,
        "included_files": included_files,
        "summary": summary,
    }
    return zip_bytes, meta


def export_diagnostics_zip(
    data: Path,
    *,
    destination: Path | None = None,
    gateway_state: dict[str, Any] | None = None,
    client_context: dict[str, Any] | None = None,
    client_diagnostics: dict[str, Any] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Write a redacted diagnostic `.zip` to disk (0600) and prune older exports."""
    data = Path(data)
    zip_bytes, meta = build_diagnostics_zip_bytes(
        data,
        gateway_state=gateway_state,
        client_context=client_context,
        client_diagnostics=client_diagnostics,
        repo_root=repo_root,
    )
    if destination is None:
        out_dir = data / "runtime/diagnostics"
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = out_dir / f"momo-diag-{stamp}.zip"
    else:
        target = Path(destination).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(zip_bytes)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        os.chmod(target, 0o600)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise

    if destination is None:
        existing = sorted(
            (p for p in target.parent.glob("momo-diag-*.zip") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in existing[MAX_LOCAL_EXPORTS_RETAINED:]:
            with suppress(OSError):
                stale.unlink()

    log.info("diagnostics.exported filename=%s size_bytes=%d files=%d", target.name, meta["size_bytes"], len(meta["included_files"]))
    return {
        "ok": True,
        "path": str(target),
        "filename": target.name,
        "size_bytes": meta["size_bytes"],
        "sha256": meta["sha256"],
        "included_files": meta["included_files"],
    }


def upload_diagnostics_zip(
    data: Path,
    *,
    upload_url: str | None = None,
    gateway_state: dict[str, Any] | None = None,
    client_context: dict[str, Any] | None = None,
    client_diagnostics: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Build a redacted diagnostic `.zip` and upload it to the Diagnostics Gateway."""
    data = Path(data)
    base_url = validate_upload_url(upload_url) if upload_url else resolve_upload_url(data)
    zip_bytes, meta = build_diagnostics_zip_bytes(
        data,
        gateway_state=gateway_state,
        client_context=client_context,
        client_diagnostics=client_diagnostics,
        repo_root=repo_root,
    )
    if len(zip_bytes) > MAX_UPLOAD_BUNDLE_BYTES:
        raise DiagnosticsUploadError(
            "诊断日志压缩包过大，请改为导出到本地 ZIP 手动发送。",
            code="payload_too_large",
            status=413,
        )

    app_info = read_app_version_info(repo_root)
    clean_client = _sanitize_client_context(client_context)
    app_ver = clean_client.get("client_version") or app_info["version"]
    app_build = clean_client.get("client_build") or app_info["build"]
    platform_label = clean_client.get("platform") or "macOS"
    note = clean_client.get("note") or ""

    headers = {
        "Content-Type": "application/zip",
        "User-Agent": f"MoMoAgent/{app_ver} ({platform_label})",
        "X-MoMo-App-Version": f"{app_ver} ({app_build})",
        "X-MoMo-Platform": platform_label,
    }
    if note:
        # Percent-encode UTF-8 so non-ASCII Chinese descriptions pass safely through HTTP headers.
        headers["X-MoMo-Note"] = urllib.parse.quote(note, safe=" -_.,:;!?()/")

    endpoint = f"{base_url}/v1/bundles"
    req = urllib.request.Request(endpoint, data=zip_bytes, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    t0 = time.monotonic()
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            raw_body = resp.read(65536).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        log.warning("diagnostics.upload_http_error status=%d host=%s elapsed_ms=%d", exc.code, safe_endpoint_host(base_url), elapsed_ms)
        if exc.code == 429:
            raise DiagnosticsUploadError("上传过于频繁，请稍后再试，或先导出到本地 ZIP。", code="rate_limited", status=429) from exc
        if exc.code == 413:
            raise DiagnosticsUploadError("诊断包超出服务器大小限制，请先导出到本地 ZIP。", code="payload_too_large", status=413) from exc
        if exc.code == 503:
            raise DiagnosticsUploadError("诊断接收服务暂未就绪，请稍后再试或先导出到本地 ZIP。", code="service_unavailable", status=503) from exc
        raise DiagnosticsUploadError(f"上传失败（HTTP {exc.code}），请稍后重试或先导出到本地 ZIP。", code="http_error", status=502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        log.warning("diagnostics.upload_network_error host=%s elapsed_ms=%d error_type=%s", safe_endpoint_host(base_url), elapsed_ms, type(exc).__name__)
        raise DiagnosticsUploadError("无法连接诊断上传服务，请检查网络或先导出到本地 ZIP。", code="network_error", status=503) from exc

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise DiagnosticsUploadError("诊断服务返回格式异常，请稍后重试。", code="invalid_response", status=502) from exc

    bundle_id = str(payload.get("id") or "").strip()
    if status not in (200, 201) or not bundle_id:
        raise DiagnosticsUploadError("诊断服务未返回有效的诊断码，请稍后重试。", code="invalid_response", status=502)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    log.info(
        "diagnostics.uploaded bundle_id=%s size_bytes=%d elapsed_ms=%d host=%s platform=%s",
        bundle_id,
        meta["size_bytes"],
        elapsed_ms,
        safe_endpoint_host(base_url),
        platform_label,
    )
    return {
        "ok": True,
        "bundle_id": bundle_id,
        "uploaded_at": str(payload.get("created_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")),
        "expires_at": str(payload.get("expires_at") or ""),
        "size_bytes": meta["size_bytes"],
        "sha256": str(payload.get("sha256") or meta["sha256"]),
        "included_files": meta["included_files"],
        "gateway": base_url,
    }
