"""Mac-as-Backend Audio Ingestion, Single-Pass CoreML Transcription, Range Streaming & Remote Settings.

Pipeline architecture:
  1. iPhone/Watch/Mac uploads 60s AAC chunks (~180 KB) idempotently to `POST /v1/audio/chunks`
     (SHA-256 verified, stored under `context/audio/<YYYY-MM-DD>/<session_id>/<chunk_seq>.m4a`).
  2. Single-pass Mac dispatch worker runs Silero VAD CoreML on each new chunk:
       - Pure silence chunks are immediately marked `silent` (no MOSS invocation).
       - Speech chunks are grouped into bounded natural conversation windows (<= 180s speech or
         closed when trailing silence / gap >= 12s or session ends).
       - Each window is sent ONCE to native `MoMoMacSpeech` loopback server (`127.0.0.1:<port+3>`)
         running MOSS-Transcribe-Diarize 0.9B CoreML (with dynamic hotwords) + ReDimNet2+ CoreML.
  3. Speaker embeddings are matched via `VoiceprintStore` (enrolled profiles + session continuity),
     and authoritative transcript spans (preserving exact `wall_clock_anchor`, `timezone_offset`,
     `span_id` UUIDs) are committed directly into `ContextStore.sources`, triggering MoMo's
     existing proactive/memory/summary/illustration pipeline!
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import mimetypes
import os
import re
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from context_store import Conflict, canonical
from voiceprint_store import VoiceprintStore

AUDIO_RETENTION_PRESET_DAYS: tuple[int, ...] = (7, 30, 90, 365, 0)

# Dual-lane scheduling constants:
# - Live Lane prioritizes recent speech (<= 10 min old) in chronological order, capped at 60s
#   (MOSS fast short-KV slot: ~76 tok/s, ~5s/min) so live proactivity never stalls behind backfill.
# - Backfill Lane drains historical audio (> 10 min old) newest-session-first (split on >15 min
#   gaps) and chronologically within each session so recently finished meetings appear cleanly first.
LIVE_LANE_HORIZON_SEC: float = 600.0
LIVE_LANE_WINDOW_MAX_SEC: float = 60.0
BACKFILL_SESSION_GAP_SEC: float = 900.0

DEFAULT_SPEECH_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "paused": False,
    "vad_threshold": 0.45,
    "speaker_lock_threshold": 0.56,
    "speaker_lock_margin": 0.08,
    "window_max_seconds": 60,
    "window_flush_silence_seconds": 12,
    "language_hint": "auto",
    "custom_hotwords": [],
    "audio_retention_days": 30,
    "audio_max_gb": 10.0,
    "auto_enroll_from_confirm": True,
    "auto_adapt_voiceprints": True,
    "auto_claim_guests": True,
}


_AUDIO_CHUNK_COLUMNS = (
    "chunk_id, library_id, session_id, source_id, device_id, chunk_seq, "
    "recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate, "
    "sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals, "
    "transcription_status, window_id, error, created_at, updated_at"
)
_SCHEMA_LOCK = threading.Lock()
_AUDIO_SCHEMA_READY_PATHS: set[str] = set()
_COMMIT_LOCKS_GUARD = threading.Lock()
_COMMIT_LOCKS: dict[str, threading.RLock] = {}


def _get_commit_lock(directory: Path) -> threading.RLock:
    key = str(Path(directory).resolve())
    with _COMMIT_LOCKS_GUARD:
        lock = _COMMIT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _COMMIT_LOCKS[key] = lock
        return lock


class _WindowClaimConflict(Exception):
    """Raised internally when another worker atomically claims a chunk before us."""


def parse_acoustic_tags_json(raw: Any) -> dict[str, Any] | None:
    """Safely parses a stored `acoustic_tags` JSON blob or dict; returns None on empty/malformed input."""
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw if raw.get("total_windows") or raw.get("tags") or raw.get("scene_hints") else None
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except Exception:
            return None
        if isinstance(obj, dict) and (obj.get("total_windows") or obj.get("tags") or obj.get("scene_hints")):
            return obj
    return None


def aggregate_acoustic_tags(items: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    """Aggregates per-chunk `AcousticAnalysisResult` payloads using multi-window coverage (Lesson #4).

    Never relies on single-frame peaks: weights speech/music ratios and tag ratios by total window
    counts across chunks, preserves max consecutive window runs, and applies fail-open BGM gating
    (`music_ratio >= 0.60 and music_ratio > speech_ratio * 1.5`).
    """
    valid: list[dict[str, Any]] = []
    for item in items:
        parsed = parse_acoustic_tags_json(item)
        if parsed and int(parsed.get("total_windows") or 0) > 0:
            valid.append(parsed)
    if not valid:
        return None

    total_windows = 0
    total_duration = 0.0
    speech_weighted = 0.0
    music_weighted = 0.0
    media_weighted = 0.0
    engines: list[str] = []
    seen_engines: set[str] = set()
    tag_acc: dict[str, dict[str, Any]] = {}
    hint_scores: dict[str, float] = {}

    for chunk in valid:
        w = max(1, int(chunk.get("total_windows") or 0))
        total_windows += w
        total_duration += float(chunk.get("duration_sec") or 0.0)
        sr = float(chunk.get("speech_ratio") or 0.0)
        mr = float(chunk.get("music_ratio") or 0.0)
        speech_weighted += sr * w
        music_weighted += mr * w
        if chunk.get("media_likely"):
            media_weighted += w
        eng = str(chunk.get("engine") or "").strip()
        if eng and eng not in seen_engines:
            seen_engines.add(eng)
            engines.append(eng)
        for hint in chunk.get("scene_hints") or []:
            h = str(hint or "").strip()
            if h and h != "背景音乐/外放占比高":
                hint_scores[h] = hint_scores.get(h, 0.0) + w
        for tag in chunk.get("tags") or []:
            if not isinstance(tag, dict):
                continue
            label = str(tag.get("label") or "").strip()
            if not label:
                continue
            hits = int(tag.get("hit_windows") or round(float(tag.get("window_ratio") or 0.0) * w))
            hits = max(1, hits)
            consec = int(tag.get("consecutive_windows") or 1)
            mean_c = float(tag.get("mean_confidence") or 0.0)
            peak_c = float(tag.get("peak_confidence") or mean_c)
            entry = tag_acc.get(label)
            if entry is None:
                tag_acc[label] = {
                    "label": label,
                    "raw_label": str(tag.get("raw_label") or label),
                    "category": str(tag.get("category") or "other"),
                    "hit_windows": hits,
                    "consecutive_windows": consec,
                    "conf_weighted": mean_c * hits,
                    "peak_confidence": peak_c,
                    "_best_raw_conf": peak_c,
                }
            else:
                entry["hit_windows"] += hits
                entry["consecutive_windows"] = max(entry["consecutive_windows"], consec)
                entry["conf_weighted"] += mean_c * hits
                if peak_c > entry["peak_confidence"]:
                    entry["peak_confidence"] = peak_c
                if peak_c > entry["_best_raw_conf"] and tag.get("raw_label"):
                    entry["_best_raw_conf"] = peak_c
                    entry["raw_label"] = str(tag["raw_label"])

    if total_windows <= 0:
        return None

    speech_ratio = round(min(1.0, speech_weighted / total_windows), 3)
    music_ratio = round(min(1.0, music_weighted / total_windows), 3)
    media_ratio = media_weighted / total_windows
    bgm_dominant = music_ratio >= 0.60 and music_ratio > speech_ratio * 1.5
    media_likely = bgm_dominant or (media_ratio >= 0.65 and speech_ratio <= 0.35)

    tags_out: list[dict[str, Any]] = []
    for entry in tag_acc.values():
        hits = int(entry["hit_windows"])
        ratio = min(1.0, hits / total_windows)
        mean_c = entry["conf_weighted"] / max(1, hits)
        tags_out.append(
            {
                "label": entry["label"],
                "raw_label": entry["raw_label"],
                "category": entry["category"],
                "window_ratio": round(ratio, 3),
                "consecutive_windows": int(entry["consecutive_windows"]),
                "hit_windows": hits,
                "total_windows": total_windows,
                "mean_confidence": round(mean_c, 3),
                "peak_confidence": round(float(entry["peak_confidence"]), 3),
            }
        )

    tags_out.sort(
        key=lambda t: (
            t["label"] != "speech",
            round(t["window_ratio"], 2),
            t["consecutive_windows"],
            t["mean_confidence"],
        ),
        reverse=True,
    )
    tags_out = tags_out[:8]

    scene_hints: list[str] = []
    if bgm_dominant:
        scene_hints.append("背景音乐/外放占比高")
    for h, _ in sorted(hint_scores.items(), key=lambda kv: kv[1], reverse=True):
        if bgm_dominant and h in ("背景音乐", "歌声/演唱", "乐器/音乐"):
            continue
        if h not in scene_hints:
            scene_hints.append(h)
        if len(scene_hints) >= 5:
            break

    return {
        "engine": engines[0] if len(engines) == 1 else (",".join(engines) if engines else "none"),
        "chunk_count": len(valid),
        "duration_sec": round(total_duration, 2),
        "total_windows": total_windows,
        "speech_ratio": speech_ratio,
        "music_ratio": music_ratio,
        "bgm_dominant": bgm_dominant,
        "media_likely": media_likely,
        "tags": tags_out,
        "scene_hints": scene_hints,
    }


def format_acoustic_cue(acoustic: dict[str, Any] | None, *, max_hints: int = 3) -> str:
    """Renders a concise Chinese acoustic atmosphere cue for prompts and situational summaries."""
    parsed = parse_acoustic_tags_json(acoustic)
    if not parsed:
        return ""
    hints = [str(h).strip() for h in (parsed.get("scene_hints") or []) if str(h).strip()]
    if parsed.get("bgm_dominant") and "背景音乐/外放占比高" not in hints:
        hints.insert(0, "背景音乐/外放占比高")
    if hints:
        return "、".join(hints[:max_hints])
    non_speech = [
        str(t.get("label") or "").strip()
        for t in (parsed.get("tags") or [])
        if isinstance(t, dict) and str(t.get("label") or "").strip() not in ("", "speech")
    ]
    return "、".join(non_speech[:max_hints])


def query_acoustic_chunks(
    db: sqlite3.Connection,
    *,
    since_ts: float,
    until_ts: float | None = None,
    limit: int = 120,
) -> list[dict[str, Any]]:
    """Queries audio chunks (BOTH speech and silent!) with stored `acoustic_tags` overlapping a time range."""
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(audio_chunks)").fetchall()}
    except Exception:
        return []
    if "acoustic_tags" not in cols:
        return []
    if until_ts is not None:
        rows = db.execute(
            """
            SELECT chunk_id, source_id, recorded_at, duration_sec, timezone_offset,
                   vad_status, transcription_status, acoustic_tags
            FROM audio_chunks
            WHERE acoustic_tags IS NOT NULL
              AND (recorded_at + duration_sec) >= ?
              AND recorded_at <= ?
            ORDER BY recorded_at ASC, chunk_seq ASC
            LIMIT ?
            """,
            (float(since_ts), float(until_ts), int(limit)),
        ).fetchall()
    else:
        rows = db.execute(
            """
            SELECT chunk_id, source_id, recorded_at, duration_sec, timezone_offset,
                   vad_status, transcription_status, acoustic_tags
            FROM audio_chunks
            WHERE acoustic_tags IS NOT NULL
              AND (recorded_at + duration_sec) >= ?
            ORDER BY recorded_at DESC, chunk_seq DESC
            LIMIT ?
            """,
            (float(since_ts), int(limit)),
        ).fetchall()
        rows = list(reversed(rows))

    out: list[dict[str, Any]] = []
    for r in rows:
        parsed = parse_acoustic_tags_json(r["acoustic_tags"])
        if not parsed:
            continue
        rec = float(r["recorded_at"])
        dur = float(r["duration_sec"] or 0.0)
        out.append(
            {
                "chunk_id": r["chunk_id"],
                "source_id": r["source_id"],
                "recorded_at": rec,
                "end_at": rec + dur,
                "duration_sec": dur,
                "timezone_offset": r["timezone_offset"],
                "vad_status": r["vad_status"],
                "transcription_status": r["transcription_status"],
                "acoustic": parsed,
            }
        )
    return out


def init_audio_pipeline_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS audio_chunks (
            chunk_id TEXT PRIMARY KEY,
            library_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            chunk_seq INTEGER NOT NULL,
            recorded_at REAL NOT NULL,
            duration_sec REAL NOT NULL,
            timezone_offset INTEGER,
            source_kind TEXT NOT NULL DEFAULT 'watch',
            codec TEXT NOT NULL DEFAULT 'aac',
            sample_rate INTEGER NOT NULL DEFAULT 16000,
            sha256 TEXT NOT NULL,
            byte_size INTEGER NOT NULL,
            relative_path TEXT NOT NULL,
            vad_status TEXT NOT NULL DEFAULT 'pending',
            speech_seconds REAL NOT NULL DEFAULT 0.0,
            vad_intervals TEXT NOT NULL DEFAULT '[]',
            transcription_status TEXT NOT NULL DEFAULT 'pending',
            window_id TEXT,
            error TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    # Migrate legacy databases that had UNIQUE(source_id, chunk_seq) so out-of-order Watch chunks never overwrite.
    ddl_row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='audio_chunks'").fetchone()
    ddl = str(ddl_row[0] or "") if ddl_row else ""
    if "UNIQUE(source_id, chunk_seq)" in ddl or "UNIQUE (source_id, chunk_seq)" in ddl:
        started_tx = False
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
            started_tx = True
        try:
            # Re-verify inside lock so concurrent threads do not double-migrate.
            ddl_locked = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='audio_chunks'").fetchone()
            ddl_text = str(ddl_locked[0] or "") if ddl_locked else ""
            if "UNIQUE(source_id, chunk_seq)" in ddl_text or "UNIQUE (source_id, chunk_seq)" in ddl_text:
                db.execute("DROP TABLE IF EXISTS audio_chunks_v2")
                db.execute(
                    """
                    CREATE TABLE audio_chunks_v2 (
                        chunk_id TEXT PRIMARY KEY,
                        library_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        source_id TEXT NOT NULL,
                        device_id TEXT NOT NULL,
                        chunk_seq INTEGER NOT NULL,
                        recorded_at REAL NOT NULL,
                        duration_sec REAL NOT NULL,
                        timezone_offset INTEGER,
                        source_kind TEXT NOT NULL DEFAULT 'watch',
                        codec TEXT NOT NULL DEFAULT 'aac',
                        sample_rate INTEGER NOT NULL DEFAULT 16000,
                        sha256 TEXT NOT NULL,
                        byte_size INTEGER NOT NULL,
                        relative_path TEXT NOT NULL,
                        vad_status TEXT NOT NULL DEFAULT 'pending',
                        speech_seconds REAL NOT NULL DEFAULT 0.0,
                        vad_intervals TEXT NOT NULL DEFAULT '[]',
                        transcription_status TEXT NOT NULL DEFAULT 'pending',
                        window_id TEXT,
                        error TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                db.execute(
                    f"INSERT OR IGNORE INTO audio_chunks_v2({_AUDIO_CHUNK_COLUMNS}) "
                    f"SELECT {_AUDIO_CHUNK_COLUMNS} FROM audio_chunks"
                )
                db.execute("DROP TABLE audio_chunks")
                db.execute("ALTER TABLE audio_chunks_v2 RENAME TO audio_chunks")
            if started_tx:
                db.execute("COMMIT")
        except Exception:
            if started_tx and db.in_transaction:
                db.execute("ROLLBACK")
            raise
    if "retry_at" not in {r[1] for r in db.execute("PRAGMA table_info(audio_chunks)")}:
        own_transaction = not db.in_transaction
        if own_transaction:
            db.execute("BEGIN IMMEDIATE")
        try:
            if "retry_at" not in {r[1] for r in db.execute("PRAGMA table_info(audio_chunks)")}:
                db.execute("ALTER TABLE audio_chunks ADD COLUMN retry_at REAL NOT NULL DEFAULT 0")
                # Older engines returned a generic 422 even for recoverable inference errors.
                db.execute("""UPDATE audio_chunks SET transcription_status='pending', error=NULL, window_id=NULL
                              WHERE transcription_status='failed' AND (error IN
                                  ('HTTP Error 422: Unprocessable Entity', 'timed out', 'Remote end closed connection without response')
                                  OR error LIKE '<urlopen error %>')""")
            if own_transaction:
                db.commit()
        except Exception:
            if own_transaction:
                db.rollback()
            raise
    if "acoustic_tags" not in {r[1] for r in db.execute("PRAGMA table_info(audio_chunks)")}:
        own_transaction = not db.in_transaction
        if own_transaction:
            db.execute("BEGIN IMMEDIATE")
        try:
            if "acoustic_tags" not in {r[1] for r in db.execute("PRAGMA table_info(audio_chunks)")}:
                db.execute("ALTER TABLE audio_chunks ADD COLUMN acoustic_tags TEXT")
            if own_transaction:
                db.commit()
        except Exception:
            if own_transaction:
                db.rollback()
            raise
    if "acoustic_status" not in {r[1] for r in db.execute("PRAGMA table_info(audio_chunks)")}:
        own_transaction = not db.in_transaction
        if own_transaction:
            db.execute("BEGIN IMMEDIATE")
        try:
            if "acoustic_status" not in {r[1] for r in db.execute("PRAGMA table_info(audio_chunks)")}:
                db.execute("ALTER TABLE audio_chunks ADD COLUMN acoustic_status TEXT NOT NULL DEFAULT 'pending'")
                db.execute(
                    """
                    UPDATE audio_chunks
                    SET acoustic_status = CASE
                        WHEN acoustic_tags IS NOT NULL THEN 'done'
                        WHEN vad_status = 'pending' THEN 'pending'
                        ELSE 'skipped'
                    END
                    """
                )
            if own_transaction:
                db.commit()
        except Exception:
            if own_transaction:
                db.rollback()
            raise
    db.execute("CREATE INDEX IF NOT EXISTS idx_audio_chunks_status ON audio_chunks(transcription_status, recorded_at)")
    # Drop legacy full-table indexes that tricked SQLite's planner into scanning all historical 'speech' rows
    # (and using a temp B-tree for acoustic ORDER BY). Partial indexes cover only the ~0-5 pending rows.
    db.execute("DROP INDEX IF EXISTS idx_audio_chunks_vad")
    db.execute("DROP INDEX IF EXISTS idx_audio_chunks_acoustic")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_audio_chunks_vad_pending ON audio_chunks(recorded_at DESC, chunk_seq DESC) WHERE vad_status = 'pending'"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_audio_chunks_acoustic_pending ON audio_chunks(recorded_at DESC, chunk_seq DESC) WHERE acoustic_status = 'pending'"
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_audio_chunks_source_time ON audio_chunks(source_id, recorded_at, chunk_seq, chunk_id)")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS transcription_windows (
            window_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            library_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            chunk_ids TEXT NOT NULL,
            start_at REAL NOT NULL,
            end_at REAL NOT NULL,
            timezone_offset INTEGER,
            status TEXT NOT NULL DEFAULT 'pending',
            raw_text TEXT,
            duration_sec REAL DEFAULT 0.0,
            elapsed_sec REAL DEFAULT 0.0,
            acoustic_tags TEXT,
            error TEXT,
            created_at REAL NOT NULL,
            finished_at REAL
        )
        """
    )
    if "acoustic_tags" not in {r[1] for r in db.execute("PRAGMA table_info(transcription_windows)")}:
        own_transaction = not db.in_transaction
        if own_transaction:
            db.execute("BEGIN IMMEDIATE")
        try:
            if "acoustic_tags" not in {r[1] for r in db.execute("PRAGMA table_info(transcription_windows)")}:
                db.execute("ALTER TABLE transcription_windows ADD COLUMN acoustic_tags TEXT")
            if own_transaction:
                db.commit()
        except Exception:
            if own_transaction:
                db.rollback()
            raise
    db.execute("CREATE INDEX IF NOT EXISTS idx_tx_windows_source ON transcription_windows(source_id, start_at)")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS speech_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    # One-time migration: legacy default window_max_seconds=180 forced slow 4096-KV long_slot and
    # triggered 71% recursive bisection on dense Chinese speech. Upgrade legacy default 180 -> 60
    # (short-KV sweet spot: ~76 tok/s, ~12x realtime) once while still honoring future user edits.
    if not db.execute("SELECT 1 FROM speech_settings WHERE key='_migrated_short_kv_window_v1'").fetchone():
        own_transaction = not db.in_transaction
        if own_transaction:
            db.execute("BEGIN IMMEDIATE")
        try:
            if not db.execute("SELECT 1 FROM speech_settings WHERE key='_migrated_short_kv_window_v1'").fetchone():
                cur = db.execute("SELECT value FROM speech_settings WHERE key='window_max_seconds'").fetchone()
                now = time.time()
                if cur is not None and str(cur[0]).strip() == "180":
                    db.execute(
                        "UPDATE speech_settings SET value='60', updated_at=? WHERE key='window_max_seconds'",
                        (now,),
                    )
                db.execute(
                    "INSERT OR IGNORE INTO speech_settings(key, value, updated_at) VALUES('_migrated_short_kv_window_v1', 'true', ?)",
                    (now,),
                )
            if own_transaction:
                db.commit()
        except Exception:
            if own_transaction:
                db.rollback()
            raise


class MacSpeechBridgeClient:
    """Thin loopback HTTP client talking to native Swift `MoMoMacSpeech` (`127.0.0.1:<port+3>`)."""

    def __init__(self, speech_url: str, api_key: str):
        self.speech_url = speech_url.rstrip("/")
        self.api_key = api_key
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._health_cache: tuple[float, dict[str, Any]] | None = None

    def _call(self, method: str, path: str, body: dict | None = None, timeout: float = 180.0) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.speech_url + path, data=data, headers=headers, method=method)
        with self._opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def health(self, timeout: float = 3.0) -> dict[str, Any]:
        res = self._call("GET", "/internal/v1/health", timeout=timeout)
        self._health_cache = (time.monotonic(), dict(res))
        return res

    def health_cached(self, ttl_sec: float = 5.0, timeout: float = 1.5) -> dict[str, Any]:
        now = time.monotonic()
        cached = self._health_cache
        if cached is not None and (now - cached[0]) < ttl_sec:
            return dict(cached[1])
        try:
            return self.health(timeout=timeout)
        except Exception:
            if cached is not None and (now - cached[0]) < 30.0:
                stale = dict(cached[1])
                stale["busy"] = True
                return stale
            raise

    def vad(
        self,
        audio_path: str,
        threshold: float = 0.45,
        *,
        analyze_acoustic: bool = True,
        acoustic_engine: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "audio_path": audio_path,
            "threshold": threshold,
            "analyze_acoustic": bool(analyze_acoustic),
        }
        if acoustic_engine:
            payload["acoustic_engine"] = acoustic_engine
        return self._call("POST", "/internal/v1/vad", payload, timeout=45.0)

    def acoustic(self, audio_path: str, *, engine: str = "auto") -> dict[str, Any]:
        return self._call(
            "POST",
            "/internal/v1/acoustic",
            {"audio_path": audio_path, "engine": engine},
            timeout=120.0,
        )

    def transcribe_window(
        self,
        audio_paths: list[str],
        *,
        hotwords: list[str] | None = None,
        language_hint: str | None = None,
        extract_speaker_embeddings: bool = True,
        lane: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "audio_paths": audio_paths,
            "hotwords": hotwords or [],
            "language_hint": language_hint,
            "extract_speaker_embeddings": extract_speaker_embeddings,
            "allow_bisect_retry": True,
        }
        if lane:
            payload["lane"] = lane
        return self._call(
            "POST",
            "/internal/v1/transcribe-window",
            payload,
            timeout=300.0,
        )

    def embed(
        self,
        audio_path: str,
        *,
        start_sec: float | None = None,
        end_sec: float | None = None,
        apply_vad: bool = True,
        min_seconds: float = 1.6,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "audio_path": audio_path,
            "apply_vad": apply_vad,
            "min_seconds": min_seconds,
        }
        if start_sec is not None and end_sec is not None and end_sec > start_sec:
            payload["start_sec"] = start_sec
            payload["end_sec"] = end_sec
        return self._call("POST", "/internal/v1/embed", payload, timeout=60.0)

    def dictate(self, audio_path: str, hotwords: list[str] | None = None) -> dict[str, Any]:
        return self._call(
            "POST",
            "/internal/v1/dictate",
            {"audio_path": audio_path, "hotwords": hotwords or []},
            timeout=120.0,
        )

    def unload(self) -> dict[str, Any]:
        return self._call("POST", "/internal/v1/unload", {}, timeout=10.0)


class AudioPipeline:
    def __init__(self, context_store, data_dir: Path | None = None):
        self.store = context_store
        self.db = context_store.db
        self.data_dir = Path(data_dir) if data_dir else context_store.directory.parent
        self.audio_root = context_store.directory / "audio"
        db_key = str((context_store.directory / "context.sqlite").resolve())
        if not getattr(context_store, "_audio_pipeline_schema_ready", False):
            with _SCHEMA_LOCK:
                needs_init = db_key not in _AUDIO_SCHEMA_READY_PATHS
            if needs_init:
                self.audio_root.mkdir(parents=True, exist_ok=True)
                init_audio_pipeline_schema(self.db)
                with _SCHEMA_LOCK:
                    _AUDIO_SCHEMA_READY_PATHS.add(db_key)
            context_store._audio_pipeline_schema_ready = True
        self._voiceprints: VoiceprintStore | None = None

    @property
    def voiceprints(self) -> VoiceprintStore:
        if self._voiceprints is None:
            self._voiceprints = VoiceprintStore(self.store, data_dir=self.data_dir)
        return self._voiceprints

    def recover_interrupted(self) -> int:
        """Resets any chunks/windows left in 'processing'/'running' after a crash or app quit."""
        now = time.time()
        with self.store.write():
            recovered = self.db.execute(
                "UPDATE audio_chunks SET transcription_status='pending', error=NULL, retry_at=0, updated_at=? WHERE transcription_status='processing'",
                (now,),
            ).rowcount
            self.db.execute(
                "UPDATE audio_chunks SET vad_status='pending', retry_at=0, updated_at=? WHERE vad_status='processing'",
                (now,),
            )
            self.db.execute(
                "UPDATE audio_chunks SET acoustic_status='pending', updated_at=? WHERE acoustic_status='processing'",
                (now,),
            )
            self.db.execute(
                "UPDATE transcription_windows SET status='failed', error='Recovered after restart', finished_at=? WHERE status='running'",
                (now,),
            )
        return recovered

    # ------------------------------------------------------------------
    # Remote Speech Settings (Editable from both Mac and iPhone)
    # ------------------------------------------------------------------

    def read_settings(self) -> dict[str, Any]:
        settings = dict(DEFAULT_SPEECH_SETTINGS)
        for row in self.db.execute("SELECT key, value FROM speech_settings"):
            key = str(row["key"])
            if key.startswith("_"):
                continue
            try:
                settings[key] = json.loads(row["value"])
            except Exception:
                pass
        if settings.get("audio_retention_days") not in AUDIO_RETENTION_PRESET_DAYS:
            settings["audio_retention_days"] = DEFAULT_SPEECH_SETTINGS["audio_retention_days"]
        return settings

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Speech settings patch must be a JSON object")
        current = self.read_settings()
        now = time.time()
        updates: dict[str, Any] = {}

        if "enabled" in patch:
            updates["enabled"] = bool(patch["enabled"])
        if "paused" in patch:
            updates["paused"] = bool(patch["paused"])
        if "vad_threshold" in patch:
            v = float(patch["vad_threshold"])
            if not 0.1 <= v <= 0.9:
                raise ValueError("vad_threshold must be between 0.1 and 0.9")
            updates["vad_threshold"] = round(v, 3)
        if "speaker_lock_threshold" in patch:
            v = float(patch["speaker_lock_threshold"])
            if not 0.35 <= v <= 0.85:
                raise ValueError("speaker_lock_threshold must be between 0.35 and 0.85")
            updates["speaker_lock_threshold"] = round(v, 3)
        if "speaker_lock_margin" in patch:
            v = float(patch["speaker_lock_margin"])
            if not 0.0 <= v <= 0.30:
                raise ValueError("speaker_lock_margin must be between 0.0 and 0.30")
            updates["speaker_lock_margin"] = round(v, 3)
        if "window_max_seconds" in patch:
            v = int(patch["window_max_seconds"])
            if not 30 <= v <= 300:
                raise ValueError("window_max_seconds must be between 30 and 300")
            updates["window_max_seconds"] = v
        if "window_flush_silence_seconds" in patch:
            v = int(patch["window_flush_silence_seconds"])
            if not 4 <= v <= 60:
                raise ValueError("window_flush_silence_seconds must be between 4 and 60")
            updates["window_flush_silence_seconds"] = v
        if "language_hint" in patch:
            v = str(patch["language_hint"] or "auto").strip()[:32] or "auto"
            updates["language_hint"] = v
        if "custom_hotwords" in patch:
            raw_hw = patch["custom_hotwords"]
            if not isinstance(raw_hw, list) or len(raw_hw) > 100:
                raise ValueError("custom_hotwords must be a list of at most 100 terms")
            clean = []
            seen = set()
            for item in raw_hw:
                t = str(item or "").strip()
                if t and len(t) <= 40 and t.casefold() not in seen:
                    seen.add(t.casefold())
                    clean.append(t)
            updates["custom_hotwords"] = clean
        if "audio_retention_days" in patch:
            v = int(patch["audio_retention_days"])
            if v not in AUDIO_RETENTION_PRESET_DAYS:
                raise ValueError("audio_retention_days must be one of 0 (forever), 7, 30, 90, 365")
            updates["audio_retention_days"] = v
        if "audio_max_gb" in patch:
            v = float(patch["audio_max_gb"])
            if not 0.5 <= v <= 200.0:
                raise ValueError("audio_max_gb must be between 0.5 and 200.0")
            updates["audio_max_gb"] = round(v, 2)
        if "auto_enroll_from_confirm" in patch:
            updates["auto_enroll_from_confirm"] = bool(patch["auto_enroll_from_confirm"])
        if "auto_adapt_voiceprints" in patch:
            updates["auto_adapt_voiceprints"] = bool(patch["auto_adapt_voiceprints"])
        if "auto_claim_guests" in patch:
            updates["auto_claim_guests"] = bool(patch["auto_claim_guests"])

        if updates:
            with self.store.write():
                for k, v in updates.items():
                    self.db.execute(
                        """
                        INSERT INTO speech_settings(key, value, updated_at)
                        VALUES(?,?,?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (k, json.dumps(v, ensure_ascii=False), now),
                    )
                self.store.advance()
            current.update(updates)
        return current

    # ------------------------------------------------------------------
    # Audio Chunk Ingestion & Status (Idempotent SHA-256)
    # ------------------------------------------------------------------

    @staticmethod
    def _atomic_write_bytes(
        dest_file: Path,
        data: bytes,
        *,
        fsync_file: bool = False,
        fsync_dir: bool = False,
    ) -> None:
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=str(dest_file.parent),
                prefix=".chunk-",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(data)
                tmp.flush()
                if fsync_file:
                    os.fsync(tmp.fileno())
            os.replace(tmp_path, dest_file)
            tmp_path = None
            if fsync_dir:
                try:
                    dir_fd = os.open(str(dest_file.parent), os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except OSError:
                    pass
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _file_matches_receipt(path: Path, size: int, sha256: str) -> bool:
        try:
            if not path.is_file():
                return False
            with path.open("rb") as audio:
                return (
                    os.fstat(audio.fileno()).st_size == size
                    and hashlib.file_digest(audio, "sha256").hexdigest() == sha256
                )
        except OSError:
            return False

    def _verify_or_repair_existing_chunk(
        self,
        *,
        existing: sqlite3.Row,
        source_id: str,
        actual_sha: str,
        audio_bytes: bytes,
    ) -> dict[str, Any]:
        chunk_id = existing["chunk_id"]
        if existing["source_id"] != source_id:
            raise ValueError("Chunk already belongs to another source")
        if existing["sha256"] != actual_sha:
            raise ValueError(
                f"Conflicting audio payload for chunk_id {chunk_id}: "
                f"existing {existing['sha256'][:12]} != incoming {actual_sha[:12]}"
            )
        existing_file = self.store.directory / existing["relative_path"]
        intact = self._file_matches_receipt(existing_file, len(audio_bytes), actual_sha)
        repaired = False
        tx_status = existing["transcription_status"]
        if not intact:
            self._atomic_write_bytes(existing_file, audio_bytes, fsync_file=True, fsync_dir=True)
            repaired = True
            with self.store.write():
                self.db.execute(
                    """
                    UPDATE audio_chunks
                    SET vad_status='pending', transcription_status='pending', acoustic_status='pending',
                        retry_at=0, error=NULL, updated_at=?
                    WHERE chunk_id=? AND (vad_status='error' OR transcription_status='failed')
                    """,
                    (time.time(), chunk_id),
                )
            refreshed = self.db.execute(
                "SELECT transcription_status FROM audio_chunks WHERE chunk_id=?",
                (chunk_id,),
            ).fetchone()
            if refreshed:
                tx_status = refreshed["transcription_status"]
        return {
            "accepted": True,
            "deduplicated": not repaired,
            "repaired": repaired,
            "chunk_id": chunk_id,
            "source_id": source_id,
            "sha256": actual_sha,
            "transcription_status": tx_status,
        }

    def ingest_audio_chunk(
        self,
        *,
        meta: dict[str, Any],
        audio_bytes: bytes,
    ) -> dict[str, Any]:
        if not audio_bytes or len(audio_bytes) > 7_500_000:
            raise ValueError("Audio chunk size must be between 1 byte and 7.5 MB")
        library_id = str(uuid.UUID(str(meta["library_id"]))).lower()
        session_id = str(uuid.UUID(str(meta["session_id"]))).lower()
        device_id = str(uuid.UUID(str(meta.get("device_id") or meta["library_id"]))).lower()
        chunk_id = str(meta.get("chunk_id") or f"{session_id}:{int(meta['chunk_seq']):06d}").strip().lower()
        chunk_seq = int(meta["chunk_seq"])
        if chunk_seq < 0:
            raise ValueError("chunk_seq must be >= 0")
        recorded_at = float(meta["recorded_at"])
        duration_sec = float(meta.get("duration_sec") or 60.0)
        if duration_sec <= 0 or duration_sec > 3600:
            raise ValueError("duration_sec out of range")
        tz_offset = meta.get("timezone_offset")
        if tz_offset is not None:
            tz_offset = int(tz_offset)
        source_kind = str(meta.get("source_kind") or "watch").strip()[:32]
        codec = str(meta.get("codec") or "aac").strip().lower()[:16]
        sample_rate = int(meta.get("sample_rate") or 16000)

        actual_sha = hashlib.sha256(audio_bytes).hexdigest()
        expected_sha = str(meta.get("sha256") or "").strip().lower()
        if expected_sha and expected_sha != actual_sha:
            raise ValueError(f"Audio chunk SHA-256 mismatch: expected {expected_sha[:12]}, got {actual_sha[:12]}")

        source_id = f"{library_id}/{session_id}"
        # Identify chunks strictly by immutable chunk_id so out-of-order Watch delivery never overwrites another chunk.
        existing = self.db.execute(
            "SELECT chunk_id, source_id, sha256, vad_status, transcription_status, relative_path, error FROM audio_chunks WHERE chunk_id=?",
            (chunk_id,),
        ).fetchone()
        if existing:
            return self._verify_or_repair_existing_chunk(
                existing=existing,
                source_id=source_id,
                actual_sha=actual_sha,
                audio_bytes=audio_bytes,
            )

        ext = "wav" if codec in ("wav", "pcm", "pcmint16", "pcmfloat32") else "m4a"
        day_str = _dt.datetime.fromtimestamp(recorded_at).strftime("%Y-%m-%d")
        dest_dir = self.audio_root / day_str / session_id
        safe_cid = re.sub(r"[^a-z0-9_-]", "", chunk_id)[:16] or "chunk"
        dest_file = dest_dir / f"{int(recorded_at)}_{safe_cid}_{actual_sha[:8]}.{ext}"
        self._atomic_write_bytes(dest_file, audio_bytes)
        rel_path = str(dest_file.relative_to(self.store.directory))

        now = time.time()
        try:
            with self.store.write():
                self.db.execute(
                    """
                    INSERT INTO audio_chunks(
                        chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                        recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate,
                        sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals,
                        transcription_status, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',0.0,'[]','pending',?,?)
                    """,
                    (
                        chunk_id,
                        library_id,
                        session_id,
                        source_id,
                        device_id,
                        chunk_seq,
                        recorded_at,
                        duration_sec,
                        tz_offset,
                        source_kind,
                        codec,
                        sample_rate,
                        actual_sha,
                        len(audio_bytes),
                        rel_path,
                        now,
                        now,
                    ),
                )
                # Ensure a source stub exists so Mac UI / iPhone immediately know this recording is being processed
                self._ensure_source_stub(
                    source_id=source_id,
                    library_id=library_id,
                    session_id=session_id,
                    device_id=device_id,
                    recorded_at=recorded_at,
                    end_at=recorded_at + duration_sec,
                    timezone_offset=tz_offset,
                )
                self.store.advance()
        except sqlite3.IntegrityError:
            # Concurrent duplicate upload raced past the pre-check; fall back to verify/repair instead of HTTP 500.
            raced = self.db.execute(
                "SELECT chunk_id, source_id, sha256, vad_status, transcription_status, relative_path, error FROM audio_chunks WHERE chunk_id=?",
                (chunk_id,),
            ).fetchone()
            if raced:
                return self._verify_or_repair_existing_chunk(
                    existing=raced,
                    source_id=source_id,
                    actual_sha=actual_sha,
                    audio_bytes=audio_bytes,
                )
            raise

        return {
            "accepted": True,
            "deduplicated": False,
            "chunk_id": chunk_id,
            "source_id": source_id,
            "sha256": actual_sha,
            "transcription_status": "pending",
        }

    def ingest_audio_chunks_batch(
        self,
        items: list[tuple[dict[str, Any], bytes]],
    ) -> dict[str, Any]:
        """Batch-ingests up to 64 audio chunks in one SQLite transaction with per-chunk SHA-256 verification.

        Isolates malformed/corrupt entries per-chunk so healthy chunks in the same batch always commit.
        """
        if not items:
            return {"results": []}
        if len(items) > 64:
            raise ValueError("Batch exceeds maximum of 64 chunks")

        parsed: list[dict[str, Any] | None] = [None] * len(items)
        results: list[dict[str, Any] | None] = [None] * len(items)
        candidate_ids: list[str] = []

        for idx, (meta, audio_bytes) in enumerate(items):
            raw_cid = str((meta or {}).get("chunk_id") or "").strip().lower()
            try:
                if not isinstance(meta, dict):
                    raise ValueError("Chunk metadata must be a JSON object")
                if not audio_bytes or len(audio_bytes) > 7_500_000:
                    raise ValueError("Audio chunk size must be between 1 byte and 7.5 MB")
                library_id = str(uuid.UUID(str(meta["library_id"]))).lower()
                session_id = str(uuid.UUID(str(meta["session_id"]))).lower()
                device_id = str(uuid.UUID(str(meta.get("device_id") or meta["library_id"]))).lower()
                chunk_id = str(meta.get("chunk_id") or f"{session_id}:{int(meta['chunk_seq']):06d}").strip().lower()
                chunk_seq = int(meta["chunk_seq"])
                if chunk_seq < 0:
                    raise ValueError("chunk_seq must be >= 0")
                recorded_at = float(meta["recorded_at"])
                duration_sec = float(meta.get("duration_sec") or 60.0)
                if duration_sec <= 0 or duration_sec > 3600:
                    raise ValueError("duration_sec out of range")
                tz_offset = meta.get("timezone_offset")
                if tz_offset is not None:
                    tz_offset = int(tz_offset)
                source_kind = str(meta.get("source_kind") or "watch").strip()[:32]
                codec = str(meta.get("codec") or "aac").strip().lower()[:16]
                sample_rate = int(meta.get("sample_rate") or 16000)

                actual_sha = hashlib.sha256(audio_bytes).hexdigest()
                expected_sha = str(meta.get("sha256") or "").strip().lower()
                if expected_sha and expected_sha != actual_sha:
                    raise ValueError(f"Audio chunk SHA-256 mismatch: expected {expected_sha[:12]}, got {actual_sha[:12]}")

                source_id = f"{library_id}/{session_id}"
                parsed[idx] = {
                    "idx": idx,
                    "chunk_id": chunk_id,
                    "library_id": library_id,
                    "session_id": session_id,
                    "source_id": source_id,
                    "device_id": device_id,
                    "chunk_seq": chunk_seq,
                    "recorded_at": recorded_at,
                    "duration_sec": duration_sec,
                    "tz_offset": tz_offset,
                    "source_kind": source_kind,
                    "codec": codec,
                    "sample_rate": sample_rate,
                    "actual_sha": actual_sha,
                    "audio_bytes": audio_bytes,
                }
                candidate_ids.append(chunk_id)
            except (ValueError, KeyError, TypeError) as exc:
                results[idx] = {
                    "accepted": False,
                    "deduplicated": False,
                    "chunk_id": raw_cid,
                    "source_id": "",
                    "sha256": "",
                    "transcription_status": "failed",
                    "status": 400,
                    "error": str(exc),
                }

        existing_map: dict[str, sqlite3.Row] = {}
        if candidate_ids:
            uniq_ids = list(dict.fromkeys(candidate_ids))
            placeholders = ",".join("?" for _ in uniq_ids)
            for row in self.db.execute(
                f"SELECT chunk_id, source_id, sha256, vad_status, transcription_status, relative_path, error "
                f"FROM audio_chunks WHERE chunk_id IN ({placeholders})",
                tuple(uniq_ids),
            ).fetchall():
                existing_map[row["chunk_id"]] = row

        # Write new files atomically to disk OUTSIDE SQLite write lock so DB lock time stays < 2ms.
        pending_inserts: list[dict[str, Any]] = []
        seen_new_ids: dict[str, dict[str, Any]] = {}
        for item in parsed:
            if item is None:
                continue
            idx = item["idx"]
            cid = item["chunk_id"]
            if cid in existing_map:
                try:
                    results[idx] = self._verify_or_repair_existing_chunk(
                        existing=existing_map[cid],
                        source_id=item["source_id"],
                        actual_sha=item["actual_sha"],
                        audio_bytes=item["audio_bytes"],
                    )
                except ValueError as exc:
                    results[idx] = {
                        "accepted": False,
                        "deduplicated": False,
                        "chunk_id": cid,
                        "source_id": item["source_id"],
                        "sha256": item["actual_sha"],
                        "transcription_status": "failed",
                        "status": 400,
                        "error": str(exc),
                    }
                continue
            if cid in seen_new_ids:
                prev = seen_new_ids[cid]
                if prev["actual_sha"] != item["actual_sha"] or prev["source_id"] != item["source_id"]:
                    results[idx] = {
                        "accepted": False,
                        "deduplicated": False,
                        "chunk_id": cid,
                        "source_id": item["source_id"],
                        "sha256": item["actual_sha"],
                        "transcription_status": "failed",
                        "status": 400,
                        "error": f"Conflicting duplicate chunk_id {cid} inside batch",
                    }
                else:
                    results[idx] = {
                        "accepted": True,
                        "deduplicated": True,
                        "chunk_id": cid,
                        "source_id": item["source_id"],
                        "sha256": item["actual_sha"],
                        "transcription_status": "pending",
                    }
                continue

            ext = "wav" if item["codec"] in ("wav", "pcm", "pcmint16", "pcmfloat32") else "m4a"
            day_str = _dt.datetime.fromtimestamp(item["recorded_at"]).strftime("%Y-%m-%d")
            dest_dir = self.audio_root / day_str / item["session_id"]
            safe_cid = re.sub(r"[^a-z0-9_-]", "", cid)[:16] or "chunk"
            dest_file = dest_dir / f"{int(item['recorded_at'])}_{safe_cid}_{item['actual_sha'][:8]}.{ext}"
            self._atomic_write_bytes(dest_file, item["audio_bytes"])
            item["rel_path"] = str(dest_file.relative_to(self.store.directory))
            seen_new_ids[cid] = item
            pending_inserts.append(item)

        if pending_inserts:
            now = time.time()
            raced_items: list[dict[str, Any]] = []
            with self.store.write():
                stub_sources: set[str] = set()
                inserted_any = False
                for item in pending_inserts:
                    cur = self.db.execute(
                        """
                        INSERT OR IGNORE INTO audio_chunks(
                            chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                            recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate,
                            sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals,
                            transcription_status, created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',0.0,'[]','pending',?,?)
                        """,
                        (
                            item["chunk_id"],
                            item["library_id"],
                            item["session_id"],
                            item["source_id"],
                            item["device_id"],
                            item["chunk_seq"],
                            item["recorded_at"],
                            item["duration_sec"],
                            item["tz_offset"],
                            item["source_kind"],
                            item["codec"],
                            item["sample_rate"],
                            item["actual_sha"],
                            len(item["audio_bytes"]),
                            item["rel_path"],
                            now,
                            now,
                        ),
                    )
                    if cur.rowcount == 0:
                        raced_items.append(item)
                        continue
                    inserted_any = True
                    if item["source_id"] not in stub_sources:
                        stub_sources.add(item["source_id"])
                        self._ensure_source_stub(
                            source_id=item["source_id"],
                            library_id=item["library_id"],
                            session_id=item["session_id"],
                            device_id=item["device_id"],
                            recorded_at=item["recorded_at"],
                            end_at=item["recorded_at"] + item["duration_sec"],
                            timezone_offset=item["tz_offset"],
                        )
                    results[item["idx"]] = {
                        "accepted": True,
                        "deduplicated": False,
                        "chunk_id": item["chunk_id"],
                        "source_id": item["source_id"],
                        "sha256": item["actual_sha"],
                        "transcription_status": "pending",
                    }
                if inserted_any:
                    self.store.advance()

            for item in raced_items:
                raced = self.db.execute(
                    "SELECT chunk_id, source_id, sha256, vad_status, transcription_status, relative_path, error FROM audio_chunks WHERE chunk_id=?",
                    (item["chunk_id"],),
                ).fetchone()
                if raced:
                    try:
                        results[item["idx"]] = self._verify_or_repair_existing_chunk(
                            existing=raced,
                            source_id=item["source_id"],
                            actual_sha=item["actual_sha"],
                            audio_bytes=item["audio_bytes"],
                        )
                    except ValueError as exc:
                        results[item["idx"]] = {
                            "accepted": False,
                            "deduplicated": False,
                            "chunk_id": item["chunk_id"],
                            "source_id": item["source_id"],
                            "sha256": item["actual_sha"],
                            "transcription_status": "failed",
                            "status": 400,
                            "error": str(exc),
                        }

        return {"results": [r for r in results if r is not None]}

    def batch_chunk_status(self, chunk_ids: list[str], *, verify_files: bool = False) -> dict[str, Any]:
        if verify_files and len(chunk_ids) > 24:
            raise ValueError("At most 24 audio files can be verified per request")
        clean = [str(cid).strip() for cid in chunk_ids if str(cid).strip()][:200]
        if not clean:
            return {"statuses": {}}
        placeholders = ",".join("?" for _ in clean)
        rows = self.db.execute(
            f"SELECT chunk_id, sha256, vad_status, transcription_status, speech_seconds, error, relative_path, byte_size, source_id FROM audio_chunks WHERE chunk_id IN ({placeholders})",
            tuple(clean),
        ).fetchall()
        found: dict[str, dict[str, Any]] = {}
        for r in rows:
            tx_status = r["transcription_status"]
            # If Mac lost the audio file for a failed/pending chunk (never pruned while unsettled),
            # report uploaded=False so iPhone can automatically re-upload its intact copy to heal it.
            if tx_status in ("failed", "pending"):
                fpath = self.store.directory / r["relative_path"]
                if not fpath.is_file():
                    found[r["chunk_id"]] = {
                        "uploaded": False,
                        "sha256": r["sha256"],
                        "vad_status": r["vad_status"],
                        "transcription_status": tx_status,
                        "speech_seconds": round(float(r["speech_seconds"] or 0.0), 2),
                        "error": r["error"] or "Missing audio file",
                    }
                    continue
            found[r["chunk_id"]] = {
                "uploaded": True,
                "sha256": r["sha256"],
                "vad_status": r["vad_status"],
                "transcription_status": tx_status,
                "speech_seconds": round(float(r["speech_seconds"] or 0.0), 2),
                "error": r["error"],
            }
        if verify_files:
            for row in rows:
                entry = found.get(row["chunk_id"])
                if not entry or not entry.get("uploaded"):
                    continue
                path = self.store.directory / row["relative_path"]
                if self._file_matches_receipt(path, row["byte_size"], row["sha256"]):
                    entry["verified_source_id"] = row["source_id"]
        response = {"statuses": {cid: found.get(cid, {"uploaded": False}) for cid in clean}}
        if verify_files:
            response["files_verified"] = True
        return response

    def transcription_status(self, speech_bridge: MacSpeechBridgeClient | None = None) -> dict[str, Any]:
        counts = dict(
            self.db.execute(
                "SELECT transcription_status, COUNT(*) FROM audio_chunks GROUP BY transcription_status"
            ).fetchall()
        )
        vad_pending = int(
            self.db.execute("SELECT COUNT(*) FROM audio_chunks WHERE vad_status='pending'").fetchone()[0]
        )
        acoustic_pending = int(
            self.db.execute(
                "SELECT COUNT(*) FROM audio_chunks WHERE acoustic_status='pending' AND vad_status IN ('speech', 'silent')"
            ).fetchone()[0]
        )
        live_cutoff = time.time() - LIVE_LANE_HORIZON_SEC
        live_pending = int(
            self.db.execute(
                "SELECT COUNT(*) FROM audio_chunks WHERE vad_status='speech' AND transcription_status='pending' AND (recorded_at + duration_sec) >= ?",
                (live_cutoff,),
            ).fetchone()[0]
        )
        backfill_pending = int(
            self.db.execute(
                "SELECT COUNT(*) FROM audio_chunks WHERE vad_status='speech' AND transcription_status='pending' AND (recorded_at + duration_sec) < ?",
                (live_cutoff,),
            ).fetchone()[0]
        )
        total_chunks, total_bytes = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(byte_size), 0) FROM audio_chunks"
        ).fetchone()
        latest_win = self.db.execute(
            "SELECT window_id, source_id, status, duration_sec, elapsed_sec, finished_at, error FROM transcription_windows ORDER BY created_at DESC LIMIT 1"
        ).fetchone()

        engine_health = None
        if speech_bridge is not None:
            try:
                engine_health = speech_bridge.health_cached(ttl_sec=5.0, timeout=1.5)
            except Exception as exc:
                engine_health = {"reachable": False, "error": str(exc)}
            else:
                engine_health["reachable"] = True

        return {
            "settings": self.read_settings(),
            "queue": {
                "pending": int(counts.get("pending", 0)),
                "processing": int(counts.get("processing", 0)),
                "done": int(counts.get("done", 0)),
                "silent": int(counts.get("silent", 0)),
                "failed": int(counts.get("failed", 0)),
                "vad_pending": vad_pending,
                "acoustic_pending": acoustic_pending,
                "live_pending": live_pending,
                "backfill_pending": backfill_pending,
            },
            "storage": {
                "chunk_count": int(total_chunks or 0),
                "total_bytes": int(total_bytes or 0),
                "total_mb": round(float(total_bytes or 0) / (1024 * 1024), 2),
            },
            "latest_window": dict(latest_win) if latest_win else None,
            "engine": engine_health,
            "voiceprint_count": int(self.db.execute("SELECT COUNT(*) FROM voice_profiles").fetchone()[0]),
        }

    def request_retranscribe(self, source_id: str, *, only_failed: bool = False) -> dict[str, Any]:
        clean = str(source_id or "").strip().lower()
        now = time.time()
        with self.store.write():
            if only_failed:
                # Surgical retry: only requeue failed/error chunks individually without re-transcribing healthy chunks.
                updated = self.db.execute(
                    """
                    UPDATE audio_chunks
                    SET vad_status=CASE WHEN vad_status='error' THEN 'pending' ELSE vad_status END,
                        transcription_status='pending',
                        retry_at=0,
                        window_id=NULL,
                        error='[isolate] Manual retry',
                        updated_at=?
                    WHERE source_id=? AND (transcription_status='failed' OR vad_status='error')
                    """,
                    (now, clean),
                ).rowcount
            else:
                updated = self.db.execute(
                    """
                    UPDATE audio_chunks
                    SET vad_status='pending', transcription_status='pending', acoustic_status='pending',
                        acoustic_tags=NULL, retry_at=0, window_id=NULL, error=NULL, updated_at=?
                    WHERE source_id=?
                    """,
                    (now, clean),
                ).rowcount
                self.db.execute("DELETE FROM session_speaker_clusters WHERE source_id=? AND locked_by_user=0", (clean,))
            if updated:
                self.store.advance()
        return {"requeued_chunks": updated, "source_id": clean, "only_failed": bool(only_failed)}

    # ------------------------------------------------------------------
    # Single-Pass VAD + Window Assembly + MOSS CoreML + ReDimNet2+ CoreML
    # ------------------------------------------------------------------

    @staticmethod
    def _read_http_error_info(exc: urllib.error.HTTPError) -> tuple[str, dict[str, Any] | None]:
        raw = b""
        try:
            raw = exc.read(4096) or b""
        except Exception:
            raw = b""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        detail = ""
        payload: dict[str, Any] | None = None
        if raw:
            text = raw.decode("utf-8", errors="replace").strip()
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    payload = parsed
                    err = parsed.get("error")
                    if isinstance(err, dict):
                        detail = str(err.get("message") or err.get("code") or "").strip()
                    elif err:
                        detail = str(err).strip()
            except Exception:
                detail = text
        return (detail or str(exc)), payload

    @classmethod
    def _read_http_error_detail(cls, exc: urllib.error.HTTPError) -> str:
        detail, _ = cls._read_http_error_info(exc)
        return detail

    @staticmethod
    def _needs_single_chunk_isolation(row: sqlite3.Row) -> bool:
        err = str(row["error"] or "")
        return "[isolate]" in err or err.startswith("[retry ")

    def _defer_vad(self, chunk_id):
        with self.store.write():
            self.db.execute(
                "UPDATE audio_chunks SET vad_status='pending', retry_at=?, updated_at=? WHERE chunk_id=? AND vad_status IN ('pending', 'processing')",
                (time.time() + 30, time.time(), chunk_id),
            )

    def process_pending_vad_batch(
        self,
        speech_bridge: MacSpeechBridgeClient,
        *,
        limit: int = 12,
        analyze_acoustic: bool = False,
    ) -> dict[str, int]:
        """Drains pending CPU Silero VAD newest-first so live chunks reach ASR in ~0.13s."""
        settings = self.read_settings()
        if not settings.get("enabled", True) or settings.get("paused", False):
            return {"processed": 0, "speech": 0, "silent": 0, "failed": 0}

        vad_pending = self.db.execute(
            """
            SELECT * FROM audio_chunks
            WHERE vad_status='pending' AND retry_at<=?
            ORDER BY recorded_at DESC, chunk_seq DESC
            LIMIT ?
            """,
            (time.time(), max(1, int(limit))),
        ).fetchall()

        processed = 0
        speech_cnt = 0
        silent_cnt = 0
        failed_cnt = 0

        for row in vad_pending:
            chunk_id = row["chunk_id"]
            with self.store.write():
                claimed = self.db.execute(
                    "UPDATE audio_chunks SET vad_status='processing', updated_at=? WHERE chunk_id=? AND vad_status='pending'",
                    (time.time(), chunk_id),
                ).rowcount
            if claimed != 1:
                continue

            fpath = self.store.directory / row["relative_path"]
            if not fpath.is_file():
                with self.store.write():
                    self.db.execute(
                        """
                        UPDATE audio_chunks
                        SET vad_status='error', transcription_status='failed', acoustic_status='skipped',
                            error='Missing audio file', updated_at=?
                        WHERE chunk_id=?
                        """,
                        (time.time(), chunk_id),
                    )
                processed += 1
                failed_cnt += 1
                continue
            try:
                vad_res = speech_bridge.vad(
                    str(fpath),
                    threshold=float(settings.get("vad_threshold", 0.45)),
                    analyze_acoustic=analyze_acoustic,
                )
            except urllib.error.HTTPError as exc:
                detail = self._read_http_error_detail(exc)
                if 400 <= int(exc.code) < 500:
                    err_msg = f"VAD HTTP {exc.code}: {detail}"[:400]
                    logging.warning("MacSpeech VAD permanent error for %s: %s", chunk_id, err_msg)
                    with self.store.write():
                        self.db.execute(
                            """
                            UPDATE audio_chunks
                            SET vad_status='error', transcription_status='failed', acoustic_status='skipped',
                                error=?, updated_at=?
                            WHERE chunk_id=?
                            """,
                            (err_msg, time.time(), chunk_id),
                        )
                    processed += 1
                    failed_cnt += 1
                    continue
                logging.warning("MacSpeech VAD transient HTTP %s for %s: %s", exc.code, chunk_id, detail)
                self._defer_vad(chunk_id)
                continue
            except Exception as exc:
                logging.warning("MacSpeech VAD transient failure for %s: %s", chunk_id, exc)
                self._defer_vad(chunk_id)
                continue

            has_speech = bool(vad_res.get("has_speech"))
            speech_sec = float(vad_res.get("speech_seconds") or 0.0)
            intervals = vad_res.get("intervals") or []
            actual_dur = float(vad_res.get("duration_sec") or row["duration_sec"])
            # Fail-open acoustic tagging: persist structured acoustic_tags if returned inline;
            # otherwise leave acoustic_status='pending' for the decoupled GPU acoustic worker.
            acoustic_obj = parse_acoustic_tags_json(vad_res.get("acoustic"))
            acoustic_json = json.dumps(acoustic_obj, ensure_ascii=False) if acoustic_obj else None
            if acoustic_json is not None:
                next_acoustic_status = "done"
            elif analyze_acoustic:
                next_acoustic_status = "skipped"
            else:
                next_acoustic_status = "pending"
            now = time.time()
            with self.store.write():
                self.db.execute(
                    """
                    UPDATE audio_chunks
                    SET vad_status=?, speech_seconds=?, vad_intervals=?, duration_sec=?,
                        acoustic_tags=?, acoustic_status=?, transcription_status=?, retry_at=0, updated_at=?
                    WHERE chunk_id=?
                    """,
                    (
                        "speech" if has_speech else "silent",
                        speech_sec,
                        json.dumps(intervals),
                        actual_dur,
                        acoustic_json,
                        next_acoustic_status,
                        "pending" if has_speech else "silent",
                        now,
                        chunk_id,
                    ),
                )
            processed += 1
            if has_speech:
                speech_cnt += 1
            else:
                silent_cnt += 1

        return {"processed": processed, "speech": speech_cnt, "silent": silent_cnt, "failed": failed_cnt}

    def process_pending_acoustic_batch(
        self,
        speech_bridge: MacSpeechBridgeClient,
        *,
        limit: int = 6,
    ) -> dict[str, int]:
        """Drains pending Metal GPU acoustic tagging newest-first without ever blocking VAD or ASR."""
        settings = self.read_settings()
        if not settings.get("enabled", True) or settings.get("paused", False):
            return {"processed": 0, "tagged": 0, "skipped": 0, "failed": 0}
        if not hasattr(speech_bridge, "acoustic"):
            return {"processed": 0, "tagged": 0, "skipped": 0, "failed": 0}

        rows = self.db.execute(
            """
            SELECT chunk_id, source_id, relative_path
            FROM audio_chunks
            WHERE acoustic_status='pending' AND vad_status IN ('speech', 'silent')
            ORDER BY recorded_at DESC, chunk_seq DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()

        processed = 0
        tagged = 0
        skipped = 0
        failed = 0
        touched_sources: set[str] = set()
        touched_windows: set[str] = set()

        for row in rows:
            chunk_id = row["chunk_id"]
            # Never touch `updated_at` for orthogonal acoustic tagging — `_is_group_settled`
            # uses `updated_at` as the ASR trailing-silence flush clock.
            with self.store.write():
                claimed = self.db.execute(
                    "UPDATE audio_chunks SET acoustic_status='processing' WHERE chunk_id=? AND acoustic_status='pending'",
                    (chunk_id,),
                ).rowcount
            if claimed != 1:
                continue

            fpath = self.store.directory / row["relative_path"]
            if not fpath.is_file():
                with self.store.write():
                    self.db.execute(
                        "UPDATE audio_chunks SET acoustic_status='skipped' WHERE chunk_id=?",
                        (chunk_id,),
                    )
                processed += 1
                skipped += 1
                continue

            try:
                ac_res = speech_bridge.acoustic(str(fpath))
            except urllib.error.HTTPError as exc:
                detail = self._read_http_error_detail(exc)
                if 400 <= int(exc.code) < 500:
                    logging.warning("MacSpeech acoustic permanent HTTP %s for %s: %s", exc.code, chunk_id, detail)
                    with self.store.write():
                        self.db.execute(
                            "UPDATE audio_chunks SET acoustic_status='skipped' WHERE chunk_id=?",
                            (chunk_id,),
                        )
                    processed += 1
                    skipped += 1
                    continue
                logging.warning("MacSpeech acoustic transient HTTP %s for %s: %s", exc.code, chunk_id, detail)
                with self.store.write():
                    self.db.execute(
                        "UPDATE audio_chunks SET acoustic_status='pending' WHERE chunk_id=?",
                        (chunk_id,),
                    )
                failed += 1
                break
            except Exception as exc:
                logging.warning("MacSpeech acoustic transient failure for %s: %s", chunk_id, exc)
                with self.store.write():
                    self.db.execute(
                        "UPDATE audio_chunks SET acoustic_status='pending' WHERE chunk_id=?",
                        (chunk_id,),
                    )
                failed += 1
                break

            acoustic_obj = parse_acoustic_tags_json(ac_res)
            if acoustic_obj is not None:
                acoustic_json = json.dumps(acoustic_obj, ensure_ascii=False)
                with self.store.write():
                    self.db.execute(
                        "UPDATE audio_chunks SET acoustic_tags=?, acoustic_status='done' WHERE chunk_id=?",
                        (acoustic_json, chunk_id),
                    )
                tagged += 1
                touched_sources.add(str(row["source_id"]))
                # Re-read latest window_id in case ASR claimed/committed this chunk during GPU AST.
                cur_win = self.db.execute("SELECT window_id FROM audio_chunks WHERE chunk_id=?", (chunk_id,)).fetchone()
                if cur_win and cur_win["window_id"]:
                    touched_windows.add(str(cur_win["window_id"]))
            else:
                with self.store.write():
                    self.db.execute(
                        "UPDATE audio_chunks SET acoustic_status='skipped' WHERE chunk_id=?",
                        (chunk_id,),
                    )
                skipped += 1
            processed += 1

        for wid in touched_windows:
            try:
                self._refresh_window_acoustic_metadata(wid)
            except Exception as exc:
                logging.warning("Failed refreshing window acoustic metadata for %s: %s", wid, exc)

        for sid in touched_sources:
            try:
                self._refresh_source_acoustic_metadata(sid)
            except Exception as exc:
                logging.warning("Failed refreshing source acoustic metadata for %s: %s", sid, exc)

        return {"processed": processed, "tagged": tagged, "skipped": skipped, "failed": failed}

    def _build_source_acoustic_payload(
        self,
        source_id: str,
        fallback_window_acoustic: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        src_acoustic_rows = self.db.execute(
            """
            SELECT chunk_id, recorded_at, duration_sec, vad_status, acoustic_tags
            FROM audio_chunks
            WHERE source_id=? AND acoustic_tags IS NOT NULL
            ORDER BY recorded_at ASC, chunk_seq ASC, chunk_id ASC
            """,
            (source_id,),
        ).fetchall()
        src_acoustics: list[dict[str, Any]] = []
        acoustic_windows: list[dict[str, Any]] = []
        for ar in src_acoustic_rows:
            parsed_a = parse_acoustic_tags_json(ar["acoustic_tags"])
            if not parsed_a:
                continue
            src_acoustics.append(parsed_a)
            hints = [str(h) for h in (parsed_a.get("scene_hints") or []) if str(h)]
            top_non_speech = [
                {
                    "label": t.get("label"),
                    "window_ratio": t.get("window_ratio"),
                    "consecutive_windows": t.get("consecutive_windows"),
                }
                for t in (parsed_a.get("tags") or [])
                if isinstance(t, dict) and t.get("label") not in (None, "", "speech")
            ][:4]
            if hints or top_non_speech or parsed_a.get("bgm_dominant") or parsed_a.get("media_likely"):
                rec_a = float(ar["recorded_at"])
                dur_a = float(ar["duration_sec"] or 0.0)
                acoustic_windows.append(
                    {
                        "chunk_id": ar["chunk_id"],
                        "start": round(rec_a, 2),
                        "end": round(rec_a + dur_a, 2),
                        "vad_status": ar["vad_status"],
                        "speech_ratio": parsed_a.get("speech_ratio", 0.0),
                        "music_ratio": parsed_a.get("music_ratio", 0.0),
                        "bgm_dominant": bool(parsed_a.get("bgm_dominant")),
                        "media_likely": bool(parsed_a.get("media_likely")),
                        "scene_hints": hints[:4],
                        "tags": top_non_speech,
                    }
                )
        source_acoustic = aggregate_acoustic_tags(src_acoustics) if src_acoustics else fallback_window_acoustic
        return source_acoustic, acoustic_windows[-60:]

    def _refresh_window_acoustic_metadata(self, window_id: str) -> None:
        tw = self.db.execute(
            "SELECT chunk_ids, acoustic_tags FROM transcription_windows WHERE window_id=?",
            (window_id,),
        ).fetchone()
        if not tw:
            return
        try:
            cids = json.loads(tw["chunk_ids"] or "[]")
        except Exception:
            return
        if not cids:
            return
        placeholders = ",".join("?" for _ in cids)
        rows = self.db.execute(
            f"SELECT acoustic_tags FROM audio_chunks WHERE chunk_id IN ({placeholders}) AND acoustic_tags IS NOT NULL",
            tuple(cids),
        ).fetchall()
        agg = aggregate_acoustic_tags([parse_acoustic_tags_json(r["acoustic_tags"]) for r in rows])
        if not agg:
            return
        agg_json = json.dumps(agg, ensure_ascii=False)
        if agg_json == tw["acoustic_tags"]:
            return
        with self.store.write():
            self.db.execute(
                "UPDATE transcription_windows SET acoustic_tags=? WHERE window_id=?",
                (agg_json, window_id),
            )

    def _refresh_source_acoustic_metadata(self, source_id: str) -> None:
        """Enriches an existing source's payload with newly finished async acoustic tags
        without bumping revision or spawning duplicate transcript analysis jobs."""
        with _get_commit_lock(self.store.directory):
            with self.store.write():
                row = self.db.execute("SELECT payload, deleted FROM sources WHERE id=?", (source_id,)).fetchone()
                if not row or int(row["deleted"] or 0):
                    return
                payload = json.loads(row["payload"])
                source_acoustic, acoustic_windows = self._build_source_acoustic_payload(source_id)
                changed = False
                if source_acoustic and payload.get("acoustic_tags") != source_acoustic:
                    payload["acoustic_tags"] = source_acoustic
                    changed = True
                if acoustic_windows and payload.get("acoustic_windows") != acoustic_windows:
                    payload["acoustic_windows"] = acoustic_windows
                    changed = True
                if not changed:
                    return
                self.db.execute(
                    "UPDATE sources SET payload=?, updated=MAX(updated+0.000001, ?) WHERE id=?",
                    (canonical(payload), time.time(), source_id),
                )
                self.store.advance()

    def _is_group_settled(
        self,
        *,
        source_id: str,
        group: list[sqlite3.Row],
        session_rows: list[sqlite3.Row],
        acc_dur: float,
        max_win_sec: float,
        flush_age_sec: float,
        now: float,
        flush_immediately: bool,
    ) -> bool:
        if flush_immediately or self._needs_single_chunk_isolation(group[0]) or len(group) < len(session_rows):
            return True
        if acc_dur >= max_win_sec * 0.85:
            return True
        last_row = group[-1]
        # Settle against immutable `created_at` (arrival time) so orthogonal acoustic tagging,
        # preemption requeues, or restart recovery can never reset the trailing-silence flush clock.
        if now - float(last_row["created_at"]) >= flush_age_sec:
            return True
        next_chunk = self.db.execute(
            """
            SELECT vad_status FROM audio_chunks
            WHERE source_id=? AND (recorded_at > ? OR (recorded_at = ? AND chunk_id > ?))
            ORDER BY recorded_at ASC, chunk_id ASC LIMIT 1
            """,
            (source_id, float(last_row["recorded_at"]), float(last_row["recorded_at"]), str(last_row["chunk_id"])),
        ).fetchone()
        return next_chunk is not None and next_chunk["vad_status"] == "silent"

    def _assemble_session_window(
        self,
        *,
        source_id: str,
        session_rows: list[sqlite3.Row],
        max_win_sec: float,
        flush_age_sec: float,
        now: float,
        flush_immediately: bool,
    ) -> list[sqlite3.Row] | None:
        group: list[sqlite3.Row] = []
        acc_dur = 0.0
        for r in session_rows:
            if group:
                # Isolate previously failed/retried chunks into single-chunk windows so one corrupt
                # chunk never fails healthy neighbors and retries stay on fast short-KV windows.
                if self._needs_single_chunk_isolation(group[0]) or self._needs_single_chunk_isolation(r):
                    break
                prev = group[-1]
                gap = float(r["recorded_at"]) - (float(prev["recorded_at"]) + float(prev["duration_sec"]))
                if gap > 20.0 or (acc_dur + float(r["duration_sec"]) > max_win_sec):
                    break
            group.append(r)
            acc_dur += float(r["duration_sec"])
        if not group:
            return None
        if self._is_group_settled(
            source_id=source_id,
            group=group,
            session_rows=session_rows,
            acc_dur=acc_dur,
            max_win_sec=max_win_sec,
            flush_age_sec=flush_age_sec,
            now=now,
            flush_immediately=flush_immediately,
        ):
            return group
        return None

    @staticmethod
    def _split_into_sessions(rows: list[sqlite3.Row], gap_sec: float = BACKFILL_SESSION_GAP_SEC) -> list[list[sqlite3.Row]]:
        """Splits chronologically ordered chunks into natural conversation sessions on gaps > gap_sec."""
        sessions: list[list[sqlite3.Row]] = []
        for r in rows:
            if not sessions:
                sessions.append([r])
                continue
            prev = sessions[-1][-1]
            gap = float(r["recorded_at"]) - (float(prev["recorded_at"]) + float(prev["duration_sec"]))
            if gap > gap_sec:
                sessions.append([r])
            else:
                sessions[-1].append(r)
        return sessions

    def _select_next_window(
        self,
        *,
        settings: dict[str, Any],
        lane: str = "any",
        flush_immediately: bool = False,
    ) -> tuple[str, list[sqlite3.Row], str] | None:
        now = time.time()
        ready_rows = self.db.execute(
            """
            SELECT * FROM audio_chunks
            WHERE vad_status='speech' AND transcription_status='pending' AND retry_at<=?
            ORDER BY source_id ASC, recorded_at ASC, chunk_seq ASC, chunk_id ASC
            """,
            (now,),
        ).fetchall()
        if not ready_rows:
            return None

        max_win_sec = float(settings.get("window_max_seconds", DEFAULT_SPEECH_SETTINGS["window_max_seconds"]))
        live_max_win_sec = min(max_win_sec, LIVE_LANE_WINDOW_MAX_SEC)
        flush_age_sec = float(settings.get("window_flush_silence_seconds", 12))
        live_cutoff = now - LIVE_LANE_HORIZON_SEC

        live_by_source: dict[str, list[sqlite3.Row]] = {}
        backfill_by_source: dict[str, list[sqlite3.Row]] = {}
        for r in ready_rows:
            chunk_end = float(r["recorded_at"]) + float(r["duration_sec"])
            if chunk_end >= live_cutoff:
                live_by_source.setdefault(r["source_id"], []).append(r)
            else:
                backfill_by_source.setdefault(r["source_id"], []).append(r)

        # Lane 1: Live Lane — recent speech (<= 10 min) jumps ahead in chronological ASC order,
        # capped at fast 60s short-KV windows so live proactivity stays under ~10s latency.
        if lane in ("any", "live") and live_by_source:
            ordered_live = sorted(
                live_by_source.keys(),
                key=lambda sid: float(live_by_source[sid][-1]["recorded_at"]),
                reverse=True,
            )
            for sid in ordered_live:
                group = self._assemble_session_window(
                    source_id=sid,
                    session_rows=live_by_source[sid],
                    max_win_sec=live_max_win_sec,
                    flush_age_sec=flush_age_sec,
                    now=now,
                    flush_immediately=flush_immediately,
                )
                if group:
                    return sid, group, "live"

        # Lane 2: Backfill Lane — historical sessions (> 10 min old) ordered newest-session-first,
        # chronological ASC within each natural conversation session (>15 min gap boundary).
        if lane in ("any", "backfill") and backfill_by_source:
            ordered_backfill = sorted(
                backfill_by_source.keys(),
                key=lambda sid: float(backfill_by_source[sid][-1]["recorded_at"]),
                reverse=True,
            )
            for sid in ordered_backfill:
                sessions = self._split_into_sessions(backfill_by_source[sid], gap_sec=BACKFILL_SESSION_GAP_SEC)
                for session_rows in reversed(sessions):
                    group = self._assemble_session_window(
                        source_id=sid,
                        session_rows=session_rows,
                        max_win_sec=max_win_sec,
                        flush_age_sec=flush_age_sec,
                        now=now,
                        flush_immediately=flush_immediately,
                    )
                    if group:
                        return sid, group, "backfill"

        return None

    def has_ready_live_window(self, *, settings: dict[str, Any] | None = None) -> bool:
        """Returns True if the Live Lane has a settled speech window ready for immediate ANE inference."""
        cfg = settings if settings is not None else self.read_settings()
        if not cfg.get("enabled", True) or cfg.get("paused", False):
            return False
        return self._select_next_window(settings=cfg, lane="live", flush_immediately=False) is not None

    def process_next_transcription_window(
        self,
        speech_bridge: MacSpeechBridgeClient,
        *,
        lane: str = "any",
        flush_immediately: bool = False,
        on_source_committed=None,
    ) -> dict[str, Any] | None:
        """Selects, atomically claims, transcribes, and commits the next settled ASR window."""
        settings = self.read_settings()
        if not settings.get("enabled", True) or settings.get("paused", False):
            return None

        for _ in range(4):
            selected = self._select_next_window(
                settings=settings,
                lane=lane,
                flush_immediately=flush_immediately,
            )
            if not selected:
                return None
            chosen_source, chosen_chunks, effective_lane = selected
            try:
                return self._transcribe_window_group(
                    speech_bridge=speech_bridge,
                    source_id=chosen_source,
                    chunks=chosen_chunks,
                    settings=settings,
                    lane=effective_lane,
                    on_source_committed=on_source_committed,
                )
            except _WindowClaimConflict:
                continue
        return None

    def process_next_batch(
        self,
        speech_bridge: MacSpeechBridgeClient,
        *,
        flush_immediately: bool = False,
        on_source_committed=None,
    ) -> dict[str, Any] | None:
        """Backward-compatible synchronous helper: runs VAD (with inline acoustic if supported) + 1 ASR window."""
        settings = self.read_settings()
        if not settings.get("enabled", True) or settings.get("paused", False):
            return None
        self.process_pending_vad_batch(speech_bridge, limit=12, analyze_acoustic=True)
        return self.process_next_transcription_window(
            speech_bridge,
            lane="any",
            flush_immediately=flush_immediately,
            on_source_committed=on_source_committed,
        )

    def _transcribe_window_group(
        self,
        *,
        speech_bridge: MacSpeechBridgeClient,
        source_id: str,
        chunks: list[sqlite3.Row],
        settings: dict[str, Any],
        lane: str = "backfill",
        on_source_committed=None,
    ) -> dict[str, Any]:
        window_id = str(uuid.uuid4())
        chunk_ids = [r["chunk_id"] for r in chunks]
        audio_paths = [str(self.store.directory / r["relative_path"]) for r in chunks]
        start_at = float(chunks[0]["recorded_at"])
        end_at = float(chunks[-1]["recorded_at"]) + float(chunks[-1]["duration_sec"])
        tz_offset = chunks[0]["timezone_offset"]
        library_id = chunks[0]["library_id"]
        session_id = chunks[0]["session_id"]
        device_id = chunks[0]["device_id"]
        now = time.time()

        with self.store.write():
            placeholders = ",".join("?" for _ in chunk_ids)
            claimed = self.db.execute(
                f"UPDATE audio_chunks SET transcription_status='processing', window_id=?, updated_at=? "
                f"WHERE chunk_id IN ({placeholders}) AND transcription_status='pending'",
                (window_id, now, *chunk_ids),
            ).rowcount
            if claimed != len(chunk_ids):
                raise _WindowClaimConflict()
            self.db.execute(
                """
                INSERT INTO transcription_windows(
                    window_id, source_id, library_id, session_id, chunk_ids, start_at, end_at,
                    timezone_offset, status, created_at
                ) VALUES(?,?,?,?,?,?,?,?,'running',?)
                """,
                (window_id, source_id, library_id, session_id, json.dumps(chunk_ids), start_at, end_at, tz_offset, now),
            )

        hotwords = self.voiceprints.build_hotwords(settings.get("custom_hotwords") or [])
        t0 = time.perf_counter()

        def _mark_window_failure(detail: str, *, retryable: bool, http_status: int | None = None) -> dict[str, Any]:
            prev_err = str(chunks[0]["error"] or "")
            attempts = 1
            if prev_err.startswith("[retry ") and "]" in prev_err:
                try:
                    attempts = int(prev_err[7:prev_err.index("]")]) + 1
                except ValueError:
                    attempts = 1
            # When a multi-chunk window fails (even on HTTP 422 decode error), split into single-chunk
            # retries so one corrupt chunk never poisons healthy neighbors and heavy windows
            # automatically downshift to fast 60s short-KV windows.
            split_multi = len(chunks) > 1
            effective_retryable = retryable or split_multi
            next_status = "pending" if effective_retryable else "failed"
            if split_multi and not retryable:
                retry_at = 0.0
                err_msg = f"[isolate] {detail}"[:400]
            elif effective_retryable:
                delay = min(900, 5 * 2 ** min(attempts - 1, 8))
                retry_at = time.time() + delay
                prefix = f"[retry {attempts}][isolate]" if split_multi else f"[retry {attempts}]"
                err_msg = f"{prefix} {detail}"[:400]
            else:
                retry_at = 0.0
                err_msg = detail[:400]
            logging.warning(
                "MacSpeech window %s (%d chunk(s), lane=%s) failed (status=%s, http=%s, next=%s): %s",
                window_id[:8], len(chunks), lane,
                "split" if split_multi else ("retry" if effective_retryable else "permanent"),
                http_status, next_status, err_msg,
            )
            with self.store.write():
                self.db.execute(
                    "UPDATE transcription_windows SET status='failed', error=?, finished_at=? WHERE window_id=?",
                    (err_msg, time.time(), window_id),
                )
                placeholders = ",".join("?" for _ in chunk_ids)
                self.db.execute(
                    f"UPDATE audio_chunks SET transcription_status=?, error=?, retry_at=?, updated_at=? WHERE chunk_id IN ({placeholders})",
                    (next_status, err_msg, retry_at, time.time(), *chunk_ids),
                )
            return {"window_id": window_id, "source_id": source_id, "lane": lane, "status": next_status, "error": err_msg}

        try:
            resp = speech_bridge.transcribe_window(
                audio_paths,
                hotwords=hotwords,
                language_hint=settings.get("language_hint"),
                extract_speaker_embeddings=True,
                lane=lane,
            )
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            detail, payload = self._read_http_error_info(exc)
            if code == 503 and isinstance(payload, dict) and payload.get("preempted") is True:
                logging.info(
                    "MacSpeech window %s (%d chunk(s), lane=%s) preempted by interactive request; requeuing cleanly",
                    window_id[:8], len(chunks), lane,
                )
                now_ts = time.time()
                with self.store.write():
                    self.db.execute(
                        "UPDATE transcription_windows SET status='preempted', error=NULL, finished_at=? WHERE window_id=?",
                        (now_ts, window_id),
                    )
                    placeholders = ",".join("?" for _ in chunk_ids)
                    # Preserve `updated_at` so a preempted <51s window re-enters ASR immediately without another 12s settle wait.
                    self.db.execute(
                        f"UPDATE audio_chunks SET transcription_status='pending', retry_at=0, error=NULL, window_id=NULL WHERE chunk_id IN ({placeholders})",
                        tuple(chunk_ids),
                    )
                return {
                    "window_id": window_id,
                    "source_id": source_id,
                    "lane": lane,
                    "status": "preempted",
                    "preempted": True,
                }
            return _mark_window_failure(f"Speech engine HTTP {code}: {detail}", retryable=(code >= 500), http_status=code)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            return _mark_window_failure(str(exc), retryable=True)
        except Exception as exc:
            return _mark_window_failure(str(exc), retryable=False)

        elapsed = time.perf_counter() - t0
        segments = resp.get("segments") or []
        speaker_embeddings = resp.get("speaker_embeddings") or []

        # Map each concatenated window offset back to exact wall-clock timestamps & owning chunk_id
        chunk_offsets: list[tuple[float, float, float, str]] = []
        cursor = 0.0
        for r in chunks:
            d = float(r["duration_sec"])
            chunk_offsets.append((cursor, cursor + d, float(r["recorded_at"]), str(r["chunk_id"])))
            cursor += d

        def _window_sec_to_wall_and_chunk(sec: float) -> tuple[float, str]:
            clamped = max(0.0, min(cursor, sec))
            for idx, (c_start, c_end, wall_start, cid) in enumerate(chunk_offsets):
                is_last = idx == len(chunk_offsets) - 1
                if clamped < c_end or is_last:
                    chunk_dur = max(0.0, c_end - c_start)
                    offset_in_chunk = min(max(0.0, clamped - c_start), max(0.0, chunk_dur - 0.005))
                    return wall_start + offset_in_chunk, cid
            return start_at + clamped, str(chunks[-1]["chunk_id"])

        # Resolve speakers via VoiceprintStore (enrolled profiles + session continuity)
        # Ensure every speaker tag present in segments has an entry even if clip < 1.2s
        emb_tags = {str(e["speaker_tag"]) for e in speaker_embeddings}
        for seg in segments:
            tag = str(seg.get("speaker_tag") or "S01")
            if tag not in emb_tags:
                speaker_embeddings.append({"speaker_tag": tag, "embedding": None, "clean_seconds": 0.0, "snr_db": 0.0})
                emb_tags.add(tag)

        # Serialize speaker resolution + source commit per database so concurrent Live & Backfill
        # ASR workers finishing on the same source_id never lose spans or split speaker clusters.
        window_source_device = str(chunks[0]["source_kind"] or "watch") if chunks else "watch"
        with _get_commit_lock(self.store.directory):
            retroactive_rescues: list[Any] = []
            resolved_speakers = self.voiceprints.resolve_window_speakers(
                source_id=source_id,
                window_id=window_id,
                speaker_embeddings=speaker_embeddings,
                threshold=float(settings.get("speaker_lock_threshold", 0.56)),
                margin=float(settings.get("speaker_lock_margin", 0.08)),
                retroactive_out=retroactive_rescues,
            )

            # Build authoritative transcript spans
            new_spans: list[dict[str, Any]] = []
            tag_span_ids: dict[str, list[str]] = {}
            for seg in segments:
                text_body = str(seg.get("text") or "").strip()
                if not text_body:
                    continue
                tag = str(seg.get("speaker_tag") or "S01")
                spk_info = resolved_speakers.get(tag) or {
                    "label": "说话人 1",
                    "is_owner": False,
                    "cluster_key": f"{window_id}:{tag}",
                    "profile_id": None,
                }
                span_id = str(uuid.uuid4())
                s_wall, owner_chunk_id = _window_sec_to_wall_and_chunk(float(seg.get("start_sec") or 0.0))
                e_wall_raw, _ = _window_sec_to_wall_and_chunk(float(seg.get("end_sec") or 0.0))
                e_wall = max(s_wall + 0.1, e_wall_raw)
                label = spk_info["label"]
                span_obj: dict[str, Any] = {
                    "id": span_id,
                    "chunk_id": owner_chunk_id,
                    "recorded_at": round(s_wall, 3),
                    "end_at": round(e_wall, 3),
                    "text": f"[{label}] {text_body}",
                    "speaker": label,
                    "is_owner": bool(spk_info["is_owner"]),
                    "cluster_key": spk_info["cluster_key"],
                }
                if spk_info.get("profile_id"):
                    span_obj["voice_profile_id"] = spk_info["profile_id"]
                if tz_offset is not None:
                    span_obj["timezone_offset"] = int(tz_offset)
                new_spans.append(span_obj)
                tag_span_ids.setdefault(tag, []).append(span_id)

            # Re-read latest chunk-level acoustic tags (the decoupled GPU acoustic worker may have
            # already tagged these chunks while MOSS was running!).
            placeholders = ",".join("?" for _ in chunk_ids)
            latest_ac_rows = self.db.execute(
                f"SELECT acoustic_tags FROM audio_chunks WHERE chunk_id IN ({placeholders}) AND acoustic_tags IS NOT NULL",
                tuple(chunk_ids),
            ).fetchall()
            window_acoustic = aggregate_acoustic_tags(
                [parse_acoustic_tags_json(r["acoustic_tags"]) for r in latest_ac_rows]
            )

            # Commit spans into ContextStore.sources + record clusters + mark chunks done atomically
            try:
                sync_result = self._commit_window_to_source(
                    source_id=source_id,
                    library_id=library_id,
                    session_id=session_id,
                    device_id=device_id,
                    window_id=window_id,
                    window_start=start_at,
                    window_end=end_at,
                    new_spans=new_spans,
                    resolved_speakers=resolved_speakers,
                    tag_span_ids=tag_span_ids,
                    chunk_ids=chunk_ids,
                    raw_text=str(resp.get("raw_text") or ""),
                    duration_sec=float(resp.get("duration_sec") or 0.0),
                    elapsed_sec=elapsed,
                    window_acoustic=window_acoustic,
                    source_device=window_source_device,
                    auto_adapt_enabled=bool(settings.get("auto_adapt_voiceprints", True)),
                    auto_claim_enabled=bool(settings.get("auto_claim_guests", True)),
                    lock_threshold=float(settings.get("speaker_lock_threshold", 0.56)),
                    lock_margin=float(settings.get("speaker_lock_margin", 0.08)),
                    retroactive_rescues=retroactive_rescues,
                )
            except Exception as exc:
                logging.error("Failed committing transcribed window %s for %s: %s", window_id, source_id, exc)
                return _mark_window_failure(str(exc), retryable=True)

        if on_source_committed and new_spans:
            try:
                on_source_committed(source_id, sync_result)
            except Exception:
                pass

        return {
            "window_id": window_id,
            "source_id": source_id,
            "lane": lane,
            "status": "done",
            "span_count": len(new_spans),
            "duration_sec": round(float(resp.get("duration_sec") or 0.0), 2),
            "elapsed_sec": round(elapsed, 2),
            "revision": sync_result.get("source_revision"),
        }

    def _ensure_source_stub(
        self,
        *,
        source_id: str,
        library_id: str,
        session_id: str,
        device_id: str,
        recorded_at: float,
        end_at: float,
        timezone_offset: int | None,
    ) -> None:
        row = self.db.execute("SELECT id FROM sources WHERE id=?", (source_id,)).fetchone()
        if row:
            return
        payload = {
            "library_id": library_id,
            "session_id": session_id,
            "device_id": device_id,
            "generation": 1,
            "version": 1,
            "deleted": False,
            "recorded_at": recorded_at,
            "end_at": end_at,
            "spans": [],
            "pending_transcription_ranges": [{"start": recorded_at, "end": end_at}],
            "transcribed_on_mac": True,
        }
        if timezone_offset is not None:
            payload["timezone_offset"] = int(timezone_offset)
        canonical_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        h = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
        self.db.execute(
            """
            INSERT INTO sources(id, owner, generation, version, revision, hash, deleted, text, payload, updated)
            VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (source_id, device_id, 1, 1, "1:1", h, 0, "", canonical_payload, time.time()),
        )

    def _commit_window_to_source(
        self,
        *,
        source_id: str,
        library_id: str,
        session_id: str,
        device_id: str,
        window_id: str,
        window_start: float,
        window_end: float,
        new_spans: list[dict[str, Any]],
        resolved_speakers: dict[str, dict[str, Any]],
        tag_span_ids: dict[str, list[str]],
        chunk_ids: list[str],
        raw_text: str,
        duration_sec: float,
        elapsed_sec: float,
        window_acoustic: dict[str, Any] | None = None,
        source_device: str = "watch",
        auto_adapt_enabled: bool = True,
        auto_claim_enabled: bool = True,
        lock_threshold: float = 0.56,
        lock_margin: float = 0.08,
        retroactive_rescues: list[Any] | None = None,
    ) -> dict[str, Any]:
        with _get_commit_lock(self.store.directory):
            chunk_id_set = set(chunk_ids)

            def _belongs_to_this_window(sp: dict[str, Any]) -> bool:
                sp_chunk = sp.get("chunk_id")
                if sp_chunk:
                    return sp_chunk in chunk_id_set
                rec_at = float(sp.get("recorded_at") or 0.0)
                return (window_start - 0.001) <= rec_at < (window_end - 0.001)

            sync_res: dict[str, Any] | None = None
            for attempt in range(3):
                # Load latest existing source payload and merge new spans in chronological order
                row = self.db.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
                if row:
                    payload = json.loads(row["payload"])
                    generation = int(row["generation"])
                    version = int(row["version"]) + 1
                    existing_spans = list(payload.get("spans") or [])
                    effective_device_id = str(row["owner"] or device_id)
                else:
                    generation = 1
                    version = 1
                    existing_spans = []
                    effective_device_id = device_id
                    payload = {
                        "library_id": library_id,
                        "session_id": session_id,
                        "device_id": effective_device_id,
                        "recorded_at": window_start,
                        "end_at": window_end,
                    }

                kept_spans = [sp for sp in existing_spans if not _belongs_to_this_window(sp)]
                merged_spans = sorted(kept_spans + new_spans, key=lambda s: float(s.get("recorded_at") or 0.0))

                # Recompute pending ranges from remaining non-done chunks in this source
                rem_rows = self.db.execute(
                    """
                    SELECT recorded_at, duration_sec FROM audio_chunks
                    WHERE source_id=? AND transcription_status IN ('pending', 'processing')
                      AND chunk_id NOT IN ({})
                    ORDER BY recorded_at ASC
                    """.format(",".join("?" for _ in chunk_ids)),
                    (source_id, *chunk_ids),
                ).fetchall()
                pending_ranges = [
                    {"start": float(r["recorded_at"]), "end": float(r["recorded_at"]) + float(r["duration_sec"])}
                    for r in rem_rows
                ]

                payload["library_id"] = library_id
                payload["session_id"] = session_id
                payload["device_id"] = effective_device_id
                payload["generation"] = generation
                payload["version"] = version
                payload["deleted"] = False
                payload["transcribed_on_mac"] = True
                payload["recorded_at"] = min(
                    [float(payload.get("recorded_at") or window_start), window_start]
                    + [float(s["recorded_at"]) for s in merged_spans]
                )
                payload["end_at"] = max(
                    [float(payload.get("end_at") or window_end), window_end]
                    + [float(s.get("end_at") or s["recorded_at"]) for s in merged_spans]
                )
                payload["spans"] = merged_spans
                payload["text_sha256"] = hashlib.sha256(
                    "\n".join(str(s["text"]) for s in merged_spans).encode("utf-8")
                ).hexdigest()
                payload["pending_transcription_ranges"] = pending_ranges

                source_acoustic, acoustic_windows = self._build_source_acoustic_payload(
                    source_id, fallback_window_acoustic=window_acoustic
                )
                if source_acoustic:
                    payload["acoustic_tags"] = source_acoustic
                if acoustic_windows:
                    payload["acoustic_windows"] = acoustic_windows

                try:
                    sync_res = self.store.sync_source(payload)
                    break
                except Conflict:
                    if attempt >= 2:
                        raise

            assert sync_res is not None
            now = time.time()
            vp = self.voiceprints
            window_acoustic_json = json.dumps(window_acoustic, ensure_ascii=False) if window_acoustic else None
            prior_rescued = 0
            profile_drifted = False
            refreshed_sources = 0
            with self.store.write():
                profile_drifted = vp.record_window_clusters(source_id, window_id, resolved_speakers, tag_span_ids)
                if retroactive_rescues:
                    prior_rescued, _, _ = vp.apply_track_rescues_in_txn(retroactive_rescues, now=now)
                if prior_rescued > 0 or profile_drifted:
                    refreshed_sources = self.store.refresh_mac_source_speakers({source_id})
                vp.maybe_auto_adapt_from_window(
                    source_id,
                    resolved_speakers,
                    tag_span_ids,
                    source_device=source_device,
                    threshold=lock_threshold,
                    margin=lock_margin,
                    enabled=auto_adapt_enabled,
                )
                self.db.execute(
                    """
                    UPDATE transcription_windows
                    SET status='done', raw_text=?, duration_sec=?, elapsed_sec=?, acoustic_tags=?, finished_at=?
                    WHERE window_id=?
                    """,
                    (raw_text, duration_sec, elapsed_sec, window_acoustic_json, now, window_id),
                )
                placeholders = ",".join("?" for _ in chunk_ids)
                self.db.execute(
                    f"UPDATE audio_chunks SET transcription_status='done', retry_at=0, error=NULL, updated_at=? WHERE chunk_id IN ({placeholders})",
                    (now, *chunk_ids),
                )
                if (prior_rescued > 0 or profile_drifted) and refreshed_sources == 0:
                    self.store.advance()
            if prior_rescued > 0 or profile_drifted:
                fresh = self.db.execute("SELECT revision FROM sources WHERE id=?", (source_id,)).fetchone()
                if fresh and fresh["revision"]:
                    sync_res = dict(sync_res, source_revision=fresh["revision"], revision=self.store.revision)
            if auto_claim_enabled:
                try:
                    ac_res = vp.auto_claim_recurring_voices(
                        threshold=lock_threshold,
                        margin=lock_margin,
                        auto_adapt_enabled=auto_adapt_enabled,
                        auto_claim_enabled=True,
                    )
                    if source_id in (ac_res.get("touched_sources") or ()):
                        fresh = self.db.execute("SELECT revision FROM sources WHERE id=?", (source_id,)).fetchone()
                        if fresh and fresh["revision"]:
                            sync_res = dict(sync_res, source_revision=fresh["revision"], revision=self.store.revision)
                except Exception as exc:
                    logging.debug("Auto-claim recurring voices skipped after window %s: %s", window_id[:8], exc)
            return sync_res

    # ------------------------------------------------------------------
    # Audio Playback & HTTP Range Support (Mac UI + iPhone Streaming)
    # ------------------------------------------------------------------

    def list_source_audio_chunks(self, source_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            """
            SELECT chunk_id, chunk_seq, recorded_at, duration_sec, codec, byte_size, relative_path,
                   vad_status, transcription_status, acoustic_tags
            FROM audio_chunks
            WHERE source_id=?
            ORDER BY recorded_at ASC, chunk_seq ASC, chunk_id ASC
            """,
            (source_id.lower(),),
        ).fetchall()
        out = []
        for r in rows:
            abs_path = self.store.directory / r["relative_path"]
            out.append(
                {
                    "chunk_id": r["chunk_id"],
                    "chunk_seq": int(r["chunk_seq"]),
                    "recorded_at": float(r["recorded_at"]),
                    "duration_sec": float(r["duration_sec"]),
                    "end_at": float(r["recorded_at"]) + float(r["duration_sec"]),
                    "codec": r["codec"],
                    "byte_size": int(r["byte_size"]),
                    "exists": abs_path.is_file(),
                    "path": str(abs_path),
                    "vad_status": r["vad_status"],
                    "transcription_status": r["transcription_status"],
                    "acoustic_tags": parse_acoustic_tags_json(r["acoustic_tags"]),
                }
            )
        return out

    def resolve_audio_file(
        self,
        *,
        chunk_id: str | None = None,
        source_id: str | None = None,
        at_timestamp: float | None = None,
    ) -> tuple[Path, str, float]:
        """Resolves an audio file on disk for playback / HTTP Range streaming.
        Returns `(abs_path, content_type, chunk_recorded_at)`.
        """
        row = None
        if chunk_id:
            row = self.db.execute(
                "SELECT relative_path, codec, recorded_at FROM audio_chunks WHERE chunk_id=?",
                (chunk_id,),
            ).fetchone()
        elif source_id:
            if at_timestamp is not None:
                row = self.db.execute(
                    """
                    SELECT relative_path, codec, recorded_at FROM audio_chunks
                    WHERE source_id=? AND recorded_at <= ?
                    ORDER BY recorded_at DESC LIMIT 1
                    """,
                    (source_id.lower(), float(at_timestamp)),
                ).fetchone()
            if row is None:
                row = self.db.execute(
                    "SELECT relative_path, codec, recorded_at FROM audio_chunks WHERE source_id=? ORDER BY recorded_at ASC, chunk_seq ASC, chunk_id ASC LIMIT 1",
                    (source_id.lower(),),
                ).fetchone()
        if not row:
            raise FileNotFoundError("Audio chunk not found")
        path = (self.store.directory / row["relative_path"]).resolve()
        if not str(path).startswith(str(self.audio_root.resolve())) or not path.is_file():
            raise FileNotFoundError("Audio file missing on disk")
        ctype = "audio/wav" if path.suffix.lower() == ".wav" else "audio/mp4"
        return path, ctype, float(row["recorded_at"])

    # ------------------------------------------------------------------
    # Enrollment & Dictation Helpers
    # ------------------------------------------------------------------

    def enroll_profile_sample_from_audio(
        self,
        speech_bridge: MacSpeechBridgeClient,
        *,
        profile_id: str,
        audio_bytes: bytes,
        filename: str = "sample.m4a",
        source_device: str = "mac",
        source_kind: str = "enrollment",
    ) -> dict[str, Any]:
        if not audio_bytes or len(audio_bytes) > 7_500_000:
            raise ValueError("Voiceprint sample must be 1 byte .. 7.5 MB")
        ext = Path(filename).suffix.lstrip(".").lower() or "m4a"
        with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as tf:
            tf.write(audio_bytes)
            tmp_path = Path(tf.name)
        try:
            emb_res = speech_bridge.embed(str(tmp_path), apply_vad=True, min_seconds=1.6)
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass

        added = self.voiceprints.add_sample(
            profile_id,
            emb_res["embedding"],
            source_kind=source_kind,
            source_device=source_device,
            clean_seconds=float(emb_res.get("clean_seconds") or 0.0),
            snr_db=float(emb_res.get("snr_db") or 0.0),
            clip_bytes=audio_bytes,
            clip_ext=ext,
        )
        settings = self.read_settings()
        rematch = self.voiceprints.rematch_history(
            profile_ids=[profile_id],
            threshold=float(settings.get("speaker_lock_threshold", 0.56)),
            margin=float(settings.get("speaker_lock_margin", 0.08)),
        )
        return {
            "sample": added,
            "quality": {
                "clean_seconds": emb_res.get("clean_seconds"),
                "snr_db": emb_res.get("snr_db"),
                "rms_db": emb_res.get("rms_db"),
                "bucket_frames": emb_res.get("bucket_frames"),
                "latency_ms": emb_res.get("latency_ms"),
            },
            "rematch": rematch,
            "profile": self.voiceprints.get_profile(profile_id),
        }

    def dictate_audio(
        self,
        speech_bridge: MacSpeechBridgeClient,
        *,
        audio_bytes: bytes,
        filename: str = "dictate.m4a",
    ) -> dict[str, Any]:
        if not audio_bytes or len(audio_bytes) > 7_500_000:
            raise ValueError("Dictation audio must be 1 byte .. 7.5 MB")
        ext = Path(filename).suffix.lstrip(".").lower() or "m4a"
        with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as tf:
            tf.write(audio_bytes)
            tmp_path = Path(tf.name)
        try:
            settings = self.read_settings()
            hotwords = self.voiceprints.build_hotwords(settings.get("custom_hotwords") or [])
            return speech_bridge.dictate(str(tmp_path), hotwords=hotwords)
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # Audio Storage Retention (Never deletes voiceprint clips or pending chunks)
    # ------------------------------------------------------------------

    def prune_expired_audio(self) -> dict[str, int]:
        settings = self.read_settings()
        retention_days = int(settings.get("audio_retention_days", 30))
        max_bytes = int(float(settings.get("audio_max_gb", 10.0)) * 1024 * 1024 * 1024)

        deleted_count = 0
        freed_bytes = 0

        # 1. Age-based pruning (only transcribed/silent chunks; 0 means keep forever)
        if retention_days > 0:
            cutoff = time.time() - retention_days * 86400
            old_rows = self.db.execute(
                """
                SELECT chunk_id, relative_path, byte_size FROM audio_chunks
                WHERE transcription_status IN ('done', 'silent') AND recorded_at < ?
                ORDER BY recorded_at ASC
                """,
                (cutoff,),
            ).fetchall()
            for r in old_rows:
                p = self.store.directory / r["relative_path"]
                if p.is_file():
                    try:
                        p.unlink()
                        freed_bytes += int(r["byte_size"] or 0)
                        deleted_count += 1
                    except OSError:
                        pass

        # 2. Quota-based pruning (oldest done/silent files first)
        all_done = self.db.execute(
            """
            SELECT chunk_id, relative_path, byte_size FROM audio_chunks
            WHERE transcription_status IN ('done', 'silent')
            ORDER BY recorded_at ASC
            """
        ).fetchall()
        existing_files = []
        total_size = 0
        for r in all_done:
            p = self.store.directory / r["relative_path"]
            if p.is_file():
                sz = p.stat().st_size
                total_size += sz
                existing_files.append((p, sz))
        idx = 0
        while total_size > max_bytes and idx < len(existing_files):
            p, sz = existing_files[idx]
            idx += 1
            try:
                p.unlink()
                total_size -= sz
                freed_bytes += sz
                deleted_count += 1
            except OSError:
                pass
        return {"deleted_files": deleted_count, "freed_bytes": freed_bytes}
