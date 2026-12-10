"""Weekly Wrapped story synthesis, multi-dimensional facts extraction, media hydration, and anti-repetition archive."""
from __future__ import annotations

import base64
import collections
from contextlib import closing
import datetime as dt
import io
import json
import logging
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid

from audio_playback_clip import playback_clip
from mac_audio_pipeline import aggregate_acoustic_tags, parse_acoustic_tags_json
from momo_memory import memory_home
from transcript_speakers import classify_transcript_span

log = logging.getLogger("momo.weekly_wrapped")

WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
MAX_HTML_BYTES = 480_000
DEFAULT_CONFIG = {
    "enabled": True,
    "weekday": 6,  # 0=Monday .. 6=Sunday (default Sunday evening wrap-up)
    "hour": 20,
    "minute": 30,
}

_SENSITIVE_KEYWORDS = (
    "密码",
    "验证码",
    "身份证",
    "银行卡",
    "手机号",
    "token",
    "secret",
    "api_key",
    "apikey",
)
_STICKER_SKIP_KEYWORDS = (
    "手机号",
    "密码",
    "验证码",
    "体温",
    "看病",
    "医院",
    "女儿鼠子",
)
_LIFE_STICKER_KEYWORDS = (
    "吉他",
    "拨弦",
    "攀岩",
    "抱石",
    "猫",
    "狗",
    "咖啡",
    "茶",
    "丸子",
    "美食",
    "晚餐",
    "散步",
    "跑步",
    "运动",
    "音乐",
    "电影",
    "旅行",
    "算法工程师",
    "黎曼",
    "吐槽",
    "重构",
)

_MOMO_PATHS_CACHE: dict[str, str] | None = None


def load_momo_svg_paths() -> dict[str, str]:
    """Load official flat MoMo silhouette paths bundled alongside this module."""
    global _MOMO_PATHS_CACHE
    if _MOMO_PATHS_CACHE is not None:
        return dict(_MOMO_PATHS_CACHE)
    bundled = Path(__file__).with_name("momo_avatar_paths.json")
    if bundled.is_file():
        data = json.loads(bundled.read_text(encoding="utf-8"))
        if all(k in data for k in ("EAR_L", "EAR_R", "HEAD")):
            _MOMO_PATHS_CACHE = {k: str(data[k]) for k in ("EAR_L", "EAR_R", "HEAD")}
            return dict(_MOMO_PATHS_CACHE)
    repo_svg = Path(__file__).resolve().parents[3] / "docs/design/brand/avatar-front.svg"
    if repo_svg.is_file():
        svg = repo_svg.read_text(encoding="utf-8")
        paths = re.findall(r'd="([^"]+)"', svg)
        if len(paths) >= 3:
            _MOMO_PATHS_CACHE = {
                "EAR_L": paths[0],
                "EAR_R": paths[1],
                "HEAD": paths[2].split(" M-32.95 -2.53")[0],
            }
            return dict(_MOMO_PATHS_CACHE)
    raise FileNotFoundError("momo_avatar_paths.json not found")


def weekly_dir(data: Path) -> Path:
    return data / "memories" / "weekly"


def read_weekly_config(data: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = weekly_dir(data) / "config.json"
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                if "enabled" in loaded:
                    cfg["enabled"] = bool(loaded["enabled"])
                if "weekday" in loaded:
                    cfg["weekday"] = max(0, min(6, int(loaded["weekday"])))
                if "hour" in loaded:
                    cfg["hour"] = max(0, min(23, int(loaded["hour"])))
                if "minute" in loaded:
                    cfg["minute"] = max(0, min(59, int(loaded["minute"])))
        except Exception:
            pass
    return cfg


def write_weekly_config(data: Path, updates: dict) -> dict:
    cfg = read_weekly_config(data)
    if "enabled" in updates and updates["enabled"] is not None:
        cfg["enabled"] = bool(updates["enabled"])
    if "weekday" in updates and updates["weekday"] is not None:
        cfg["weekday"] = max(0, min(6, int(updates["weekday"])))
    if "hour" in updates and updates["hour"] is not None:
        cfg["hour"] = max(0, min(23, int(updates["hour"])))
    if "minute" in updates and updates["minute"] is not None:
        cfg["minute"] = max(0, min(59, int(updates["minute"])))
    target_dir = weekly_dir(data)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / "config.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return cfg


def iso_week_edition_id(end_date: dt.date) -> str:
    iso_year, iso_week, _ = end_date.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def due_weekly_window(data: Path, now_dt: dt.datetime | None = None) -> tuple[str, str, str] | None:
    """Return (edition_id, start_day, end_day) when an automatic weekly wrapped is due.

    Default cadence: Sunday 20:30 local time (wrapping Mon..Sun of that ISO week), with a
    48-hour catch-up window in case the Mac was asleep at the exact trigger time.
    """
    cfg = read_weekly_config(data)
    if not cfg["enabled"]:
        return None
    now = now_dt or dt.datetime.now().astimezone()
    target_weekday = int(cfg["weekday"])
    target_hour = int(cfg["hour"])
    target_minute = int(cfg["minute"])

    # Find the most recent scheduled trigger <= now.
    days_since = (now.weekday() - target_weekday) % 7
    candidate_date = now.date() - dt.timedelta(days=days_since)
    trigger_dt = dt.datetime(
        candidate_date.year,
        candidate_date.month,
        candidate_date.day,
        target_hour,
        target_minute,
        tzinfo=now.tzinfo,
    )
    if trigger_dt > now:
        trigger_dt -= dt.timedelta(days=7)

    # Only fire within 48 hours of the scheduled trigger so long-offline Macs don't spam stale weeks.
    elapsed = (now - trigger_dt).total_seconds()
    if elapsed < 0 or elapsed > 48 * 3600:
        return None

    # If scheduled on Sunday evening, wrap the ending Mon..Sun week; if scheduled Mon morning, wrap the just-ended Mon..Sun week.
    if target_weekday == 6:
        end_date = trigger_dt.date()
    elif target_weekday == 0 and target_hour < 12:
        end_date = trigger_dt.date() - dt.timedelta(days=1)
    else:
        end_date = trigger_dt.date()
    start_date = end_date - dt.timedelta(days=6)
    edition_id = iso_week_edition_id(end_date)
    return edition_id, start_date.isoformat(), end_date.isoformat()


def default_manual_window(now_dt: dt.datetime | None = None) -> tuple[str, str, str]:
    """Return a clean 7-day rolling window ending yesterday (or today if late afternoon/evening)."""
    now = now_dt or dt.datetime.now().astimezone()
    end_date = now.date() if now.hour >= 18 else (now.date() - dt.timedelta(days=1))
    start_date = end_date - dt.timedelta(days=6)
    return iso_week_edition_id(end_date), start_date.isoformat(), end_date.isoformat()


def _ro_connect(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _table_exists(con: sqlite3.Connection, table: str) -> bool:
    row = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row is not None


def _sanitize_place(raw: str | None) -> str:
    """Keep broad district/area only (strip residential building/street specifics)."""
    s = (raw or "").strip()
    if not s:
        return ""
    parts = [p.strip() for p in re.split(r"[·•\-]", s) if p.strip()]
    if not parts:
        return ""
    first = parts[0].replace("区", "").strip()
    return first[:10]


def _scrub_sticker_summary(raw: str | None) -> str:
    s = (raw or "").strip()
    # Scrub specific residential compound or office park suffixes into clean casual words.
    s = re.sub(r"在?[\u4e00-\u9fff]{2,4}区?[\u4e00-\u9fff]{2,6}(?:园|小区|公寓|家园|花园)的?", "在家", s)
    return s[:80]


def _basic_window_metrics(db: sqlite3.Connection, start_ts: float, end_ts: float, local_tz: dt.tzinfo) -> dict:
    rec_h = 0.0
    sp_h = 0.0
    days: set[str] = set()
    if _table_exists(db, "audio_chunks"):
        chunk_rows = db.execute(
            "SELECT recorded_at, duration_sec, speech_seconds FROM audio_chunks WHERE recorded_at BETWEEN ? AND ?",
            (start_ts, end_ts),
        ).fetchall()
        rec_h = sum(float(r["duration_sec"] or 0.0) for r in chunk_rows) / 3600.0
        sp_h = sum(float(r["speech_seconds"] or 0.0) for r in chunk_rows) / 3600.0
        days = {dt.datetime.fromtimestamp(r["recorded_at"], local_tz).strftime("%Y-%m-%d") for r in chunk_rows}

    overrides: dict[tuple[str, str], dict] = {}
    if _table_exists(db, "span_speaker_overrides"):
        for ov in db.execute("SELECT source_id, span_id, speaker, is_owner FROM span_speaker_overrides").fetchall():
            overrides[(ov["source_id"], ov["span_id"])] = dict(ov)

    total_chars = 0
    owner_chars = 0
    late_chars = 0
    speaker_chars: dict[str, int] = collections.Counter()
    if _table_exists(db, "sources"):
        src_rows = db.execute(
            """SELECT id, payload FROM sources
               WHERE deleted = 0 AND COALESCE(CAST(json_extract(payload, '$.recorded_at') AS REAL), updated) BETWEEN ? AND ?""",
            (start_ts - 86400, end_ts + 86400),
        ).fetchall()
        for row in src_rows:
            try:
                payload = json.loads(row["payload"])
            except Exception:
                continue
            for sp in payload.get("spans") or []:
                rec_at = sp.get("recorded_at")
                if not isinstance(rec_at, (int, float)) or not (start_ts <= rec_at <= end_ts):
                    continue
                ov = overrides.get((row["id"], sp.get("id")))
                if ov:
                    sp = dict(sp)
                    sp["speaker"] = ov["speaker"]
                    sp["is_owner"] = bool(ov["is_owner"])
                name, is_owner, text = classify_transcript_span(sp)
                if not text:
                    continue
                n = len(text)
                total_chars += n
                h = dt.datetime.fromtimestamp(rec_at, local_tz).hour
                if h >= 22 or h < 4:
                    late_chars += n
                if is_owner is True:
                    owner_chars += n
                elif is_owner is False and name and name not in ("未标注", "他人"):
                    speaker_chars[name] += n

    return {
        "recorded_hours": round(rec_h, 1),
        "speech_hours": round(sp_h, 1),
        "recording_days": len(days),
        "total_chars": total_chars,
        "owner_chars": owner_chars,
        "late_night_ratio": round(late_chars / max(1, total_chars), 3),
        "speaker_chars": dict(speaker_chars),
    }


def extract_weekly_facts(
    data: Path,
    start_day: str,
    end_day: str,
    *,
    local_tz: dt.tzinfo | None = None,
) -> tuple[dict, dict[str, dict], dict[str, dict]]:
    """Extract read-only 7-day multi-dimensional facts + WoW contrasts + cuttable audio clip & sticker maps."""
    tz = local_tz or dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
    start_date = dt.date.fromisoformat(start_day)
    end_date = dt.date.fromisoformat(end_day)
    start_dt = dt.datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0, tzinfo=tz)
    end_dt = dt.datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59, tzinfo=tz)
    start_ts, end_ts = start_dt.timestamp(), end_dt.timestamp()

    prev_metrics = {
        "recorded_hours": 0.0,
        "speech_hours": 0.0,
        "recording_days": 0,
        "total_chars": 0,
        "owner_chars": 0,
        "late_night_ratio": 0.0,
        "speaker_chars": {},
    }

    daily_audio: dict[str, dict] = {}
    acoustic_docs: list[dict] = []
    chunk_by_session: dict[str, list[dict]] = collections.defaultdict(list)
    streak = 0
    speaker_stats: dict[str, dict] = {}
    daily_chars: dict[str, int] = collections.Counter()
    hourly_chars = [0] * 24
    total_chars = 0
    owner_chars = 0
    candidate_quotes: list[dict] = []
    health = {"steps_by_day": [], "total_steps": 0, "hrv_avg_ms": None, "rhr_avg_bpm": None}

    ctx_con = _ro_connect(data / "context/context.sqlite")
    if ctx_con is not None:
        with closing(ctx_con) as db:
            prev_metrics = _basic_window_metrics(
                db,
                (start_dt - dt.timedelta(days=7)).timestamp(),
                (end_dt - dt.timedelta(days=7)).timestamp(),
                tz,
            )

            # 1. Audio chunks & streak
            if _table_exists(db, "audio_chunks"):
                chunk_rows = db.execute(
                    """SELECT chunk_id, session_id, source_id, recorded_at, duration_sec, speech_seconds,
                              relative_path, vad_status, acoustic_tags
                       FROM audio_chunks
                       WHERE recorded_at >= ? AND recorded_at <= ?
                       ORDER BY recorded_at ASC""",
                    (start_ts, end_ts),
                ).fetchall()
                for r in chunk_rows:
                    day_s = dt.datetime.fromtimestamp(r["recorded_at"], tz).strftime("%Y-%m-%d")
                    d = daily_audio.setdefault(day_s, {"date": day_s, "recorded_hours": 0.0, "speech_hours": 0.0, "chunks": 0})
                    d["recorded_hours"] += float(r["duration_sec"] or 0.0) / 3600.0
                    d["speech_hours"] += float(r["speech_seconds"] or 0.0) / 3600.0
                    d["chunks"] += 1
                    ac = parse_acoustic_tags_json(r["acoustic_tags"])
                    if ac:
                        acoustic_docs.append(ac)
                    if r["relative_path"]:
                        chunk_by_session[str(r["session_id"] or "")].append(dict(r))

                for d in daily_audio.values():
                    d["recorded_hours"] = round(d["recorded_hours"], 2)
                    d["speech_hours"] = round(d["speech_hours"], 2)

                all_days = {
                    r[0]
                    for r in db.execute(
                        "SELECT DISTINCT date(recorded_at, 'unixepoch', 'localtime') FROM audio_chunks WHERE recorded_at <= ?",
                        (end_ts,),
                    ).fetchall()
                    if r[0]
                }
                cursor = end_date
                while cursor.isoformat() in all_days:
                    streak += 1
                    cursor -= dt.timedelta(days=1)

            # 2. Sources / Transcripts / Speakers / Candidate owner quotes
            overrides: dict[tuple[str, str], dict] = {}
            if _table_exists(db, "span_speaker_overrides"):
                for ov in db.execute("SELECT source_id, span_id, speaker, is_owner FROM span_speaker_overrides").fetchall():
                    overrides[(ov["source_id"], ov["span_id"])] = dict(ov)

            if _table_exists(db, "sources"):
                src_rows = db.execute(
                    """SELECT id, revision, updated, payload FROM sources
                       WHERE deleted = 0 AND COALESCE(CAST(json_extract(payload, '$.recorded_at') AS REAL), updated) BETWEEN ? AND ?""",
                    (start_ts - 86400, end_ts + 86400),
                ).fetchall()
                for row in src_rows:
                    try:
                        payload = json.loads(row["payload"])
                    except Exception:
                        continue
                    session_id = str(payload.get("session_id") or "")
                    version = int(payload.get("version") or 1)
                    generation = int(payload.get("generation") or 0)
                    for sp in payload.get("spans") or []:
                        rec_at = sp.get("recorded_at")
                        if not isinstance(rec_at, (int, float)) or not (start_ts <= rec_at <= end_ts):
                            continue
                        ov = overrides.get((row["id"], sp.get("id")))
                        if ov:
                            sp = dict(sp)
                            sp["speaker"] = ov["speaker"]
                            sp["is_owner"] = bool(ov["is_owner"])
                        name, is_owner, text = classify_transcript_span(sp)
                        if not text:
                            continue
                        end_at = float(sp.get("end_at") or (rec_at + max(1.5, len(text) * 0.22)))
                        dur = max(0.5, min(120.0, end_at - rec_at))
                        n_chars = len(text)
                        total_chars += n_chars
                        local_t = dt.datetime.fromtimestamp(rec_at, tz)
                        daily_chars[local_t.strftime("%Y-%m-%d")] += n_chars
                        hourly_chars[local_t.hour] += n_chars

                        if is_owner is True:
                            owner_chars += n_chars
                            lowered = text.lower()
                            if 16 <= n_chars <= 56 and not any(bad in lowered for bad in _SENSITIVE_KEYWORDS):
                                citation = f"momoagent://source/{session_id}/{sp['id']}?version={version}&generation={generation}"
                                candidate_quotes.append(
                                    {
                                        "text": text,
                                        "time_local": local_t.strftime("%m-%d %H:%M"),
                                        "hour": local_t.hour,
                                        "recorded_at": rec_at,
                                        "end_at": end_at,
                                        "session_id": session_id,
                                        "span_id": sp.get("id"),
                                        "citation_url": citation,
                                    }
                                )
                        elif is_owner is False and name and name not in ("未标注", "他人"):
                            st = speaker_stats.setdefault(
                                name, {"name": name, "chars": 0, "spans": 0, "est_minutes": 0.0, "days": set()}
                            )
                            st["chars"] += n_chars
                            st["spans"] += 1
                            st["est_minutes"] += dur / 60.0
                            st["days"].add(local_t.strftime("%Y-%m-%d"))

            # 3. HealthKit snapshots
            if _table_exists(db, "health_snapshots"):
                hrv_vals: list[float] = []
                rhr_vals: list[float] = []
                seen_step_days: dict[str, int] = {}
                for row in db.execute("SELECT payload FROM health_snapshots").fetchall():
                    try:
                        doc = json.loads(row["payload"])
                    except Exception:
                        continue
                    if doc.get("state") != "enabled":
                        continue
                    for obs in doc.get("observations") or []:
                        m = obs.get("metric")
                        st_ts = float(obs.get("start") or 0)
                        if not (start_ts <= st_ts <= end_ts):
                            continue
                        if m == "steps":
                            d_s = dt.datetime.fromtimestamp(st_ts, tz).strftime("%Y-%m-%d")
                            seen_step_days[d_s] = max(seen_step_days.get(d_s, 0), int(round(float(obs["value"]))))
                        elif m == "hrv_sdnn":
                            hrv_vals.append(float(obs["value"]))
                        elif m == "resting_heart_rate":
                            rhr_vals.append(float(obs["value"]))
                if seen_step_days:
                    health["steps_by_day"] = [{"date": k, "steps": v} for k, v in sorted(seen_step_days.items())]
                    health["total_steps"] = sum(seen_step_days.values())
                if hrv_vals:
                    health["hrv_avg_ms"] = round(sum(hrv_vals) / len(hrv_vals), 1)
                if rhr_vals:
                    health["rhr_avg_bpm"] = round(sum(rhr_vals) / len(rhr_vals), 1)

    acoustic_agg = aggregate_acoustic_tags(acoustic_docs) if acoustic_docs else {}

    top_speakers = []
    prev_sp = prev_metrics["speaker_chars"]
    for st in sorted(speaker_stats.values(), key=lambda x: -x["chars"])[:6]:
        p_chars = prev_sp.get(st["name"], 0)
        top_speakers.append(
            {
                "name": st["name"],
                "chars": st["chars"],
                "est_minutes": round(st["est_minutes"], 1),
                "active_days": len(st["days"]),
                "prev_week_chars": p_chars,
                "wow_ratio": round(st["chars"] / p_chars, 2) if p_chars > 300 else None,
            }
        )

    # Filter & spread cuttable owner quotes across days
    seen_texts: set[str] = set()
    filtered_quotes = []
    for q in candidate_quotes:
        t = q["text"]
        if t in seen_texts or len(t) < 18 or t.count("嗯") >= 3 or t.count("啊") >= 3:
            continue
        seen_texts.add(t)
        filtered_quotes.append(q)
    filtered_quotes.sort(
        key=lambda q: (
            0 if any(p in q["text"] for p in ("？", "！")) else (1 if "，" in q["text"] else 2),
            abs(len(q["text"]) - 28),
        )
    )
    verified_quotes: list[dict] = []
    clip_map: dict[str, dict] = {}
    audio_root = data / "context"
    per_day_q: dict[str, int] = collections.Counter()
    for q in filtered_quotes:
        if len(verified_quotes) >= 12:
            break
        d_key = q["time_local"][:5]
        if per_day_q[d_key] >= 3:
            continue
        matched = None
        for ch in chunk_by_session.get(q["session_id"]) or []:
            ch_s = float(ch["recorded_at"])
            ch_e = ch_s + float(ch["duration_sec"] or 60.0)
            if ch_s <= q["recorded_at"] <= ch_e:
                matched = ch
                break
        if not matched:
            continue
        rel = Path(matched["relative_path"])
        fpath = audio_root / rel if not rel.is_absolute() else rel
        if not fpath.is_file():
            continue
        offset_s = max(0.0, q["recorded_at"] - float(matched["recorded_at"]) - 0.3)
        span_dur = min(7.0, max(3.5, q["end_at"] - q["recorded_at"] + 0.8))
        ch_dur = float(matched["duration_sec"] or 60.0)
        end_s = min(ch_dur, offset_s + span_dur)
        if end_s - offset_s < 2.2:
            continue
        cid = f"clip_{len(verified_quotes) + 1}"
        verified_quotes.append(
            {
                "clip_id": cid,
                "text": q["text"],
                "time_local": q["time_local"],
                "hour": q["hour"],
                "citation_url": q["citation_url"],
                "clip_seconds": round(end_s - offset_s, 1),
            }
        )
        clip_map[cid] = {
            "audio_file": str(fpath),
            "start_us": int(offset_s * 1_000_000),
            "end_us": int(end_s * 1_000_000),
            "clip_seconds": round(end_s - offset_s, 1),
            "text": q["text"],
            "citation_url": q["citation_url"],
        }
        per_day_q[d_key] += 1

    # 4. Daily journals
    journals = []
    mem_roots = [data / "memories"]
    alt_mem = memory_home(data) / "memories"
    if alt_mem.resolve() != mem_roots[0].resolve():
        mem_roots.append(alt_mem)
    cur = start_date
    while cur <= end_date:
        ds = cur.isoformat()
        jp = None
        for root in mem_roots:
            for cand in (root / "journal" / ds[:7] / f"{ds}.md", root / "journal" / f"{ds}.md"):
                if cand.is_file():
                    jp = cand
                    break
            if jp is not None:
                break
        if jp is not None:
            txt = jp.read_text(encoding="utf-8", errors="replace").strip()
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
            headline = lines[0].lstrip("# ").strip() if lines else ds
            journals.append(
                {
                    "date": ds,
                    "weekday": WEEKDAY_ZH[cur.weekday()],
                    "headline": headline,
                    "excerpt": txt[:420],
                }
            )
        cur += dt.timedelta(days=1)

    # 5. Life illustration stickers
    place_counts: dict[str, int] = collections.Counter()
    candidate_stickers: list[dict] = []
    sticker_map: dict[str, dict] = {}
    sticker_total = 0
    ill_con = _ro_connect(data / "life-illustrations/state.sqlite")
    if ill_con is not None:
        with closing(ill_con) as ill_db:
            if _table_exists(ill_db, "slots"):
                ill_rows = ill_db.execute(
                    """SELECT logical_day, place, summary, thumbnail_sha256
                       FROM slots
                       WHERE state = 'ready' AND logical_day BETWEEN ? AND ?
                       ORDER BY window_start ASC""",
                    (start_day, end_day),
                ).fetchall()
                sticker_total = len(ill_rows)
                by_day_ill: dict[str, list] = collections.defaultdict(list)
                for r in ill_rows:
                    p_clean = _sanitize_place(r["place"])
                    if p_clean:
                        place_counts[p_clean] += 1
                    summ = (r["summary"] or "").strip()
                    sha = r["thumbnail_sha256"]
                    if not sha or not summ:
                        continue
                    if any(bad in summ for bad in _STICKER_SKIP_KEYWORDS):
                        continue
                    asset_path = data / "life-illustrations/assets" / f"{sha}.png"
                    if not asset_path.is_file():
                        continue
                    by_day_ill[r["logical_day"]].append(r)

                for day_list in by_day_ill.values():
                    day_list.sort(key=lambda r: (0 if any(k in (r["summary"] or "") for k in _LIFE_STICKER_KEYWORDS) else 1))

                for round_idx in (0, 1):
                    for d in sorted(by_day_ill.keys()):
                        if len(candidate_stickers) >= 12:
                            break
                        if round_idx < len(by_day_ill[d]):
                            r = by_day_ill[d][round_idx]
                            summ = _scrub_sticker_summary(r["summary"])
                            sid = f"stk_{len(candidate_stickers) + 1}"
                            candidate_stickers.append(
                                {
                                    "sticker_id": sid,
                                    "day": r["logical_day"],
                                    "area": _sanitize_place(r["place"]),
                                    "summary": summ,
                                }
                            )
                            sticker_map[sid] = {
                                "path": str(data / "life-illustrations/assets" / f"{r['thumbnail_sha256']}.png"),
                                "day": r["logical_day"],
                                "summary": summ,
                            }

    # 6. Todos & reading (interest_reading.sqlite)
    todos_summary = {
        "total_entries": 0,
        "completed_count": 0,
        "dismissed_count": 0,
        "sample_completed": [],
        "most_carried_over": [],
    }
    reading_topics: list[dict] = []
    ir_con = _ro_connect(data / "runtime/interest_reading.sqlite")
    if ir_con is not None:
        with closing(ir_con) as ir_db:
            if _table_exists(ir_db, "today_todos"):
                todo_rows = ir_db.execute(
                    """SELECT day, category, title, completed, dismissed, carried_from_day
                       FROM today_todos WHERE day BETWEEN ? AND ? ORDER BY day ASC""",
                    (start_day, end_day),
                ).fetchall()
                completed_titles: list[str] = []
                carried_counts: dict[str, int] = collections.Counter()
                done_cnt = 0
                dism_cnt = 0
                for r in todo_rows:
                    if r["completed"]:
                        done_cnt += 1
                        if r["title"] not in completed_titles:
                            completed_titles.append(r["title"])
                    if r["dismissed"]:
                        dism_cnt += 1
                    if r["carried_from_day"]:
                        carried_counts[r["title"]] += 1
                todos_summary = {
                    "total_entries": len(todo_rows),
                    "completed_count": done_cnt,
                    "dismissed_count": dism_cnt,
                    "sample_completed": completed_titles[:8],
                    "most_carried_over": [{"title": k, "days_carried": v} for k, v in carried_counts.most_common(3)],
                }
            if _table_exists(ir_db, "reading_history"):
                reading_rows = ir_db.execute(
                    "SELECT day, topic_slug, title FROM reading_history WHERE day BETWEEN ? AND ? ORDER BY day DESC",
                    (start_day, end_day),
                ).fetchall()
                reading_topics = [
                    {"day": r["day"], "topic": r["topic_slug"], "title": str(r["title"] or "")[:90]}
                    for r in reading_rows[:12]
                ]

    # 7. User <-> MoMo conversations
    momo_chats = {"user_message_count": 0, "samples": []}
    cv_con = _ro_connect(data / "runtime/conversation.sqlite")
    if cv_con is not None:
        with closing(cv_con) as cv_db:
            if _table_exists(cv_db, "messages"):
                chat_rows = cv_db.execute(
                    """SELECT date(created_at,'unixepoch','localtime') as d,
                              strftime('%H:%M', created_at, 'unixepoch', 'localtime') as hm,
                              content
                       FROM messages
                       WHERE role = 'user' AND created_at BETWEEN ? AND ?
                       ORDER BY created_at ASC""",
                    (start_ts, end_ts),
                ).fetchall()
                samples = []
                for r in chat_rows:
                    c = re.sub(r"\s+", " ", (r["content"] or "").strip())
                    if len(c) >= 6 and "http" not in c[:20] and not any(b in c.lower() for b in _SENSITIVE_KEYWORDS):
                        samples.append({"day": r["d"], "time": r["hm"], "text": c[:68]})
                momo_chats = {"user_message_count": len(chat_rows), "samples": samples[-10:]}

    # 8. Circadian, daily timeline, and dynamic story leads
    rec_hours_total = round(sum(d["recorded_hours"] for d in daily_audio.values()), 1)
    sp_hours_total = round(sum(d["speech_hours"] for d in daily_audio.values()), 1)
    late_chars = sum(hourly_chars[h] for h in (22, 23, 0, 1, 2, 3))
    daytime_chars = sum(hourly_chars[h] for h in range(9, 19))
    evening_chars = sum(hourly_chars[h] for h in range(19, 24)) + sum(hourly_chars[h] for h in range(0, 4))
    peak_hour = max(range(24), key=lambda h: hourly_chars[h]) if total_chars else None
    owner_share_pct = round(owner_chars * 100.0 / max(1, total_chars), 1) if total_chars else 0.0

    daily_list = []
    j_by_day = {j["date"]: j["headline"] for j in journals}
    cur = start_date
    while cur <= end_date:
        ds = cur.isoformat()
        da = daily_audio.get(ds, {"recorded_hours": 0.0, "speech_hours": 0.0})
        daily_list.append(
            {
                "date": ds,
                "weekday": WEEKDAY_ZH[cur.weekday()],
                "recorded_hours": da["recorded_hours"],
                "speech_hours": da["speech_hours"],
                "chars": daily_chars.get(ds, 0),
                "journal_headline": j_by_day.get(ds, ""),
            }
        )
        cur += dt.timedelta(days=1)

    story_leads = []
    if prev_metrics["recorded_hours"] >= 5 and rec_hours_total > 0:
        ratio = round(rec_hours_total / prev_metrics["recorded_hours"], 2)
        if ratio >= 1.4 or ratio <= 0.7:
            story_leads.append(f"录制时长环比变化：本周 {rec_hours_total}h vs 上周 {prev_metrics['recorded_hours']}h（{ratio}x）")
    full_days = [d["date"] for d in daily_list if d["recorded_hours"] >= 23.0]
    if full_days:
        story_leads.append(f"单日近乎 24h 全天候在场：{', '.join(full_days)}")
    if total_chars >= 2000:
        story_leads.append(
            f"倾听 vs 倾诉比例：总转录 {round(total_chars / 10000.0, 1)} 万字，其中本人说了 {owner_share_pct}%（其余 {round(100 - owner_share_pct, 1)}% 在听世界与身边人）"
        )
    if peak_hour is not None:
        late_pct = round(late_chars * 100.0 / max(1, total_chars), 1)
        prev_late = round(prev_metrics["late_night_ratio"] * 100.0, 1)
        story_leads.append(f"昼夜节律：最密集发声时段在 {peak_hour:02d}:00，深夜(22点后)占全周对话 {late_pct}%（上周 {prev_late}%）")
    if todos_summary["completed_count"] >= 5:
        story_leads.append(
            f"待办取舍：本周勾掉 {todos_summary['completed_count']} 项待办（共 {todos_summary['total_entries']} 条），同时划掉 {todos_summary['dismissed_count']} 条决定不做的事"
        )
    if reading_topics:
        sample_slugs = ", ".join(list(dict.fromkeys(r["topic"] for r in reading_topics if r["topic"]))[:4])
        story_leads.append(f"好奇心版图：阅读跨越 {len({r['topic'] for r in reading_topics if r['topic']})} 个主题（如 {sample_slugs}）")
    if sticker_total >= 4 and candidate_stickers:
        story_leads.append(f"手账贴纸：本周沉淀 {sticker_total} 张真实水彩贴纸，可直接嵌入精选贴纸讲故事")
    if momo_chats["user_message_count"] >= 6:
        late_chats = [c for c in momo_chats["samples"] if int(c["time"][:2]) >= 22 or int(c["time"][:2]) < 5]
        extra = f"（含 {len(late_chats)} 次深夜对话）" if late_chats else ""
        story_leads.append(f"人机搭档互动：这周主动找 MoMo 聊了 {momo_chats['user_message_count']} 次{extra}")

    facts = {
        "window": {
            "start": start_day,
            "end": end_day,
            "label": f"{start_day[5:].replace('-', '.')} – {end_day[5:].replace('-', '.')}",
            "edition_id": iso_week_edition_id(end_date),
        },
        "totals": {
            "recorded_hours": rec_hours_total,
            "speech_hours": sp_hours_total,
            "recording_days": len(daily_audio),
            "streak_days": streak,
            "total_chars": total_chars,
            "total_chars_wan": round(total_chars / 10000.0, 1),
            "owner_chars": owner_chars,
            "owner_chars_wan": round(owner_chars / 10000.0, 1),
            "owner_share_pct": owner_share_pct,
            "sticker_count": sticker_total,
        },
        "prev_week_baseline": {
            "recorded_hours": prev_metrics["recorded_hours"],
            "total_chars_wan": round(prev_metrics["total_chars"] / 10000.0, 1),
            "late_night_pct": round(prev_metrics["late_night_ratio"] * 100.0, 1),
        },
        "circadian": {
            "hourly_chars_24": hourly_chars,
            "peak_hour": peak_hour,
            "daytime_chars_wan": round(daytime_chars / 10000.0, 1),
            "evening_chars_wan": round(evening_chars / 10000.0, 1),
            "late_night_pct": round(late_chars * 100.0 / max(1, total_chars), 1) if total_chars else 0.0,
        },
        "story_leads": story_leads,
        "daily": daily_list,
        "top_speakers": top_speakers,
        "acoustics": {
            "scene_hints": acoustic_agg.get("scene_hints", []),
            "music_ratio": acoustic_agg.get("music_ratio"),
            "top_tags": [
                {"label": t["label"], "hit_windows": t["hit_windows"], "window_ratio": t["window_ratio"]}
                for t in (acoustic_agg.get("tags") or [])[:8]
            ],
        },
        "journals": journals,
        "todos": todos_summary,
        "reading_topics": reading_topics,
        "momo_chats": momo_chats,
        "health": health,
        "top_areas": [{"area": k, "slots": v} for k, v in place_counts.most_common(4)],
        "candidate_stickers": candidate_stickers,
        "candidate_quotes": verified_quotes,
    }
    return facts, clip_map, sticker_map


def has_sufficient_evidence(facts: dict) -> bool:
    totals = facts.get("totals") or {}
    if float(totals.get("recorded_hours") or 0) >= 1.0:
        return True
    if int(totals.get("total_chars") or 0) >= 1000:
        return True
    if len(facts.get("journals") or []) >= 2:
        return True
    if int(totals.get("sticker_count") or 0) >= 3:
        return True
    if int((facts.get("todos") or {}).get("total_entries") or 0) >= 3:
        return True
    if int((facts.get("momo_chats") or {}).get("user_message_count") or 0) >= 5:
        return True
    return False


# ── Anti-Repetition Archive ───────────────────────────────────────────────────


def load_recent_ledgers(data: Path, *, limit: int = 3, exclude_edition_id: str | None = None) -> list[dict]:
    root = weekly_dir(data)
    if not root.is_dir():
        return []
    entries: list[tuple[str, dict]] = []
    for p in sorted(root.glob("*.json"), reverse=True):
        if p.name in ("config.json", "index.json"):
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        eid = str(doc.get("edition_id") or p.stem)
        if exclude_edition_id and eid == exclude_edition_id:
            continue
        ledger = doc.get("ledger")
        if isinstance(ledger, dict) and ledger:
            entries.append((eid, ledger))
        if len(entries) >= limit:
            break
    return [item[1] for item in entries]


def edition_exists(data: Path, edition_id: str) -> bool:
    return (weekly_dir(data) / f"{edition_id}.json").is_file()


def list_archived_editions(data: Path, *, limit: int = 24) -> list[dict]:
    root = weekly_dir(data)
    if not root.is_dir():
        return []
    out: list[dict] = []
    for p in sorted(root.glob("*.json"), reverse=True):
        if p.name in ("config.json", "index.json"):
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        out.append(
            {
                "edition_id": doc.get("edition_id") or p.stem,
                "window": doc.get("window") or {},
                "chat_intro": doc.get("chat_intro") or "",
                "persona_title": (doc.get("ledger") or {}).get("persona_title") or "",
                "narrative_lens": (doc.get("ledger") or {}).get("narrative_lens") or "",
                "created_at": doc.get("created_at"),
                "byte_size": doc.get("byte_size"),
                "html_path": str(root / f"{doc.get('edition_id') or p.stem}.html"),
            }
        )
        if len(out) >= limit:
            break
    return out


def archive_edition(
    data: Path,
    *,
    edition_id: str,
    window: dict,
    chat_intro: str,
    ledger: dict,
    html: str,
    message_id: str | None = None,
    checks: dict | None = None,
    now_ts: float | None = None,
) -> tuple[Path, Path]:
    root = weekly_dir(data)
    root.mkdir(parents=True, exist_ok=True)
    html_path = root / f"{edition_id}.html"
    meta_path = root / f"{edition_id}.json"

    html_tmp = html_path.with_suffix(".html.tmp")
    html_tmp.write_text(html, encoding="utf-8")
    html_tmp.replace(html_path)

    meta = {
        "edition_id": edition_id,
        "window": window,
        "chat_intro": chat_intro,
        "ledger": ledger,
        "message_id": message_id,
        "byte_size": len(html.encode("utf-8")),
        "checks": checks or {},
        "created_at": now_ts or time.time(),
    }
    meta_tmp = meta_path.with_suffix(".json.tmp")
    meta_tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    meta_tmp.replace(meta_path)

    index_path = root / "index.json"
    idx_tmp = index_path.with_suffix(".json.tmp")
    idx_tmp.write_text(json.dumps(list_archived_editions(data, limit=52), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    idx_tmp.replace(index_path)
    return html_path, meta_path


# ── Design System Charter & Prompt Builder ────────────────────────────────────

DESIGN_KIT_SPEC = r"""=== MoMo 视觉设计系统母本（锁死字体、留白、高对比实色块、纯平面 MoMo 与外壳交互；中间页内容与版式由你按本周故事自由编排） ===

1. 必须保留的 <head> 与基础 CSS Token：
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
<meta name="momo-presentation" content="story" />

:root {
  --font-display: ui-rounded, "SF Pro Rounded", "Avenir Next", "Hiragino Sans GB", "PingFang SC", -apple-system, BlinkMacSystemFont, sans-serif;
  --font-body: ui-rounded, "SF Pro Rounded", "Avenir Next", "PingFang SC", "Hiragino Sans GB", -apple-system, BlinkMacSystemFont, sans-serif;
  --ease-out: cubic-bezier(0.22, 1, 0.36, 1);
  --ease-spring: cubic-bezier(0.34, 1.42, 0.64, 1);
}
html, body {
  width: 100%; height: 100%; overflow: hidden;
  font-family: var(--font-body); font-synthesis: none;
  text-rendering: optimizeLegibility; font-feature-settings: "kern" 1;
  background: #111110; color: #F4F4F4;
  -webkit-font-smoothing: antialiased; user-select: none; -webkit-tap-highlight-color: transparent;
}
.stage { width:100%; height:100%; display:flex; align-items:center; justify-content:center; gap:20px; padding:20px; background:#111110; }
.side-nav { width:40px; height:40px; border-radius:50%; border:1px solid rgba(255,255,255,0.12); background:transparent; color:rgba(255,255,255,0.72); font-size:20px; display:flex; align-items:center; justify-content:center; cursor:pointer; flex-shrink:0; }
.side-nav:disabled { opacity:0.16; cursor:default; }
.frame { position:relative; width:min(390px, 100%); height:min(744px, calc(100vh - 40px)); border-radius:34px; overflow:hidden; background:#171717; box-shadow:0 28px 80px rgba(0,0,0,0.55), 0 0 0 1px rgba(255,255,255,0.08); }
.progress { position:absolute; top:16px; left:22px; right:22px; z-index:30; display:grid; grid-template-columns:repeat(var(--slide-count, 6), 1fr); gap:5px; }
.seg { height:3px; border-radius:99px; background:rgba(255,255,255,0.22); overflow:hidden; cursor:pointer; }
.frame.ink-bar .seg { background:rgba(23,23,23,0.14); }
.seg-fill { height:100%; width:0%; border-radius:99px; background:#FFFFFF; transition:width 0.25s var(--ease-out); }
.frame.ink-bar .seg-fill { background:#1E1E1C; }
.seg.done .seg-fill, .seg.now .seg-fill { width:100%; }
.slides { position:relative; width:100%; height:100%; }
.slide { position:absolute; inset:0; padding:60px 30px 36px; display:flex; flex-direction:column; justify-content:space-between; opacity:0; pointer-events:none; transform:translateY(14px); transition:opacity 0.36s var(--ease-out), transform 0.42s var(--ease-out); }
.slide.active { opacity:1; pointer-events:auto; transform:translateY(0); z-index:10; }
.slide .in { opacity:0; transform:translateY(16px); transition:opacity 0.48s var(--ease-out), transform 0.54s var(--ease-out); }
.slide.active .in { opacity:1; transform:translateY(0); }
.slide.active .d1 { transition-delay:0.04s; } .slide.active .d2 { transition-delay:0.13s; } .slide.active .d3 { transition-delay:0.22s; } .slide.active .d4 { transition-delay:0.32s; }
.slide .pop { opacity:0; transform:scale(0.88) translateY(20px); transition:opacity 0.5s var(--ease-out), transform 0.64s var(--ease-spring); }
.slide.active .pop { opacity:1; transform:scale(1) translateY(0); transition-delay:0.18s; }

/* 字阶铁律：中文标题 max 600，巨型数字 700，正文 400；严禁伪粗体、严禁文艺衬线、严禁英文全大写眉标 */
.kicker { font-size:14px; font-weight:500; letter-spacing:0.01em; opacity:0.62; }
.hero-num { font-family:var(--font-display); font-size:88px; font-weight:700; line-height:0.94; letter-spacing:-0.045em; font-variant-numeric:tabular-nums; }
.hero-unit { font-family:var(--font-display); font-size:23px; font-weight:600; margin-left:7px; opacity:0.85; }
.hero-word { font-family:var(--font-display); font-size:38px; font-weight:600; line-height:1.25; letter-spacing:-0.025em; }
.punchline { font-size:16px; font-weight:400; line-height:1.68; opacity:0.78; max-width:290px; }
.momo-hero { width:168px; height:168px; margin:0 auto; flex-shrink:0; }
.cover-momo { position:absolute; right:-34px; bottom:-44px; width:268px; height:268px; pointer-events:none; }

/* 品牌高对比实色色块（浅底务必加 data-ink="1"；严禁发灰马卡龙粉彩） */
.bg-dark   { background:#171717; color:#F4F4F4; }
.bg-paper  { background:#FAF7F2; color:#1E1E1C; } /* data-ink="1" */
.bg-lime   { background:#DDF8B4; color:#152915; } /* data-ink="1" */
.bg-terra  { background:#D97757; color:#FFF9F5; }
.bg-sage   { background:#C2D4CE; color:#182320; } /* data-ink="1" */
.bg-indigo { background:#1B2136; color:#F5F2EA; }
.bg-butter { background:#F5E5A4; color:#241D0E; } /* data-ink="1" */
.bg-plum   { background:#2B2032; color:#F6F0F8; }

@keyframes breathe { 0%,100%{transform:translateY(0)} 50%{transform:translateY(-6px)} }
@keyframes nod { 0%,100%{transform:rotate(-2deg) translateY(0)} 50%{transform:rotate(2.4deg) translateY(-5px)} }
@keyframes blink { 0%,91%,100%{transform:scaleY(1)} 95.5%{transform:scaleY(0.08)} }
.momo-breathe { animation:breathe 3.8s ease-in-out infinite; }
.momo-nod { animation:nod 1.6s ease-in-out infinite; }
.eye-blink { transform-box:fill-box; transform-origin:center; animation:blink 4.4s infinite; }
.btn-main { width:100%; border:none; border-radius:999px; padding:15px 22px; background:#F4F4F4; color:#171717; font-family:var(--font-display); font-size:15.5px; font-weight:600; cursor:pointer; }
.btn-subtle { border:none; background:transparent; color:rgba(244,244,244,0.56); font-size:14px; font-weight:500; padding:8px 12px; cursor:pointer; }
.clip-pill { margin-top:22px; display:inline-flex; align-items:center; gap:9px; padding:10px 16px; border-radius:999px; border:1px solid currentColor; background:rgba(255,255,255,0.08); color:inherit; font-size:13.5px; font-weight:500; cursor:pointer; }
.share-card { background:#FAF7F2; color:#1C1B19; border-radius:28px; padding:26px 24px 20px; display:flex; flex-direction:column; justify-content:space-between; flex:1; max-height:548px; }
.sc-kicker { font-size:13px; font-weight:500; color:#76736C; }
.sc-title { font-family:var(--font-display); font-size:26px; font-weight:600; letter-spacing:-0.02em; margin-top:6px; }
.sc-motto { font-size:14px; color:#66635D; margin-top:6px; }
.sc-stats { display:grid; grid-template-columns:1fr 1fr; border-top:1px solid rgba(28,27,25,0.09); border-bottom:1px solid rgba(28,27,25,0.09); margin:16px 0 12px; }
.sc-cell { padding:14px 4px; } .sc-cell:nth-child(odd) { padding-right:12px; border-right:1px solid rgba(28,27,25,0.09); } .sc-cell:nth-child(even) { padding-left:18px; } .sc-cell:nth-child(1), .sc-cell:nth-child(2) { border-bottom:1px solid rgba(28,27,25,0.09); }
.sc-val-num { font-family:var(--font-display); font-size:27px; font-weight:700; letter-spacing:-0.03em; font-variant-numeric:tabular-nums; line-height:1.1; }
.sc-val-zh { font-family:var(--font-display); font-size:22px; font-weight:600; letter-spacing:-0.02em; line-height:1.24; }
.sc-unit { font-size:14.5px; font-weight:500; margin-left:3px; color:#5C5954; }
.sc-lbl { font-size:12.5px; color:#76736C; margin-top:4px; }
@media (max-width:520px) { .stage{padding:0;gap:0} .side-nav{display:none} .frame{width:100vw;height:100dvh;border-radius:0;box-shadow:none} .progress{top:max(16px, env(safe-area-inset-top));} .slide{padding-top:calc(52px + env(safe-area-inset-top));padding-bottom:max(28px, env(safe-area-inset-bottom));} }

2. 官方 MoMo 纯平面剪影工厂函数（严禁描边、严禁腮红、严禁嘴巴、严禁 <symbol>/<use>）：
const EAR_L = "{{MOMO_EAR_L}}";
const EAR_R = "{{MOMO_EAR_R}}";
const HEAD  = "{{MOMO_HEAD}}";
function momo({ mood = "blink", body = "#F4F4F4", eye = "#171717", accent = "#171717" } = {}) {
  let eyes = `<g class="eye-blink" fill="${eye}"><rect x="-41" y="-3" width="16.5" height="29" rx="8.25"/><rect x="24.5" y="-3" width="16.5" height="29" rx="8.25"/></g>`;
  let extra = "";
  if (mood === "happy") {
    eyes = `<g fill="none" stroke="${eye}" stroke-width="11" stroke-linecap="round"><path d="M-45 16 Q-33 -1 -21 16"/><path d="M21 16 Q33 -1 45 16"/></g>`;
  } else if (mood === "wink") {
    eyes = `<rect x="-41" y="-3" width="16.5" height="29" rx="8.25" fill="${eye}"/><path d="M21 15 Q33 1 45 15" fill="none" stroke="${eye}" stroke-width="10.5" stroke-linecap="round"/>`;
  } else if (mood === "sleepy") {
    eyes = `<g fill="none" stroke="${eye}" stroke-width="10" stroke-linecap="round"><path d="M-44 10 Q-33 20 -22 10"/><path d="M22 10 Q33 20 44 10"/></g>`;
  } else if (mood === "peek") {
    eyes = `<g class="eye-blink" fill="${eye}"><rect x="-46" y="-8" width="16.5" height="29" rx="8.25"/><rect x="19" y="-8" width="16.5" height="29" rx="8.25"/></g>`;
  } else if (mood === "glasses") {
    extra = `<g fill="none" stroke="${accent}" stroke-width="6.5"><circle cx="-33" cy="11" r="23"/><circle cx="33" cy="11" r="23"/><path d="M-10 11 L10 11"/></g>`;
  } else if (mood === "headphones") {
    extra = `<path d="M-104 4 C-104 -96 104 -96 104 4" fill="none" stroke="${accent}" stroke-width="14" stroke-linecap="round"/><rect x="-116" y="-14" width="22" height="50" rx="11" fill="${accent}"/><rect x="94" y="-14" width="22" height="50" rx="11" fill="${accent}"/>`;
  }
  return `<svg viewBox="-145 -150 290 275" width="100%" height="100%" aria-hidden="true">${extra}<path d="${EAR_L}" fill="${body}"/><path d="${EAR_R}" fill="${body}"/><path d="${HEAD}" fill="${body}"/>${eyes}</svg>`;
}

3. 首尾两页固定骨架（保持品牌辨识度，文案与四格指标必须完全贴合本周真实主线）：
- 第 1 页（封面 `.bg-dark`）：左上日期眉标 + 2 行有本周真实钩子的标题 + 左下白色胶囊按钮 `.btn-main` + 右下探头巨型白色 `.cover-momo`。
- 最后 1 页（终极分享卡 `.bg-dark`）：一张暖纸白 `.share-card`（`#FAF7F2`, `border-radius: 28px`, 顶部 `84px` 黑色 MoMo + 本周专属人设称号 + 1 句短评 + 细线 2×2 四格核心数据 + 底部 `MoMo Agent` 与日期），下方白色胶囊按钮「保存这张卡片」（Canvas 2x 绘制并优先调用 `window.webkit?.messageHandlers?.story?.postMessage({ type:"shareImage", filename, dataURL })`，无 bridge 降级 `<a download>`）+ 浅灰文字按钮「再看一遍」。

4. 中间 3–5 页自由积木库（每次只挑 3–5 种最契合本周故事的积木自由组合，**一屏只讲一件事，严禁做成仪表盘或嵌套卡片**）：
- 【积木 A · 巨型单数字屏 (`L1_stat`)】：左上眉标 + 1 个超大数字（`84–92px`）与单位 + 2 行精炼点评 + 下方大尺寸 MoMo。
- 【积木 B · 二元反差对比屏 (`L2_contrast`)】：用一条极细水平线把两个鲜明反差的数字/比例上下排开（如 `本周 vs 上周`、`说 vs 听`、`勾掉 vs 划掉`），数字 `58–68px` 清晰利落，下方短评 + 偏小 MoMo（`124px`）。
- 【积木 C · 24 小时昼夜节奏屏 (`L3_circadian`)】：左上眉标 + 一句结论大字 + 24 根极简竖向圆角胶囊条（峰值高亮，无坐标网格，底下仅标 `00` `06` `12` `18` `24`）+ 1 句点评 + 对应状态 MoMo。
- 【积木 D · 3 行极简清单/转折屏 (`L4_three_beats`)】：左上眉标 + 大标题 + 3 行极简横线分隔列表（每行 1 个极简左侧标签/日期 + 1 句 10–16 字短句），底部小 MoMo 留白压阵。
- 【积木 E · 真实手账贴纸屏 (`L5_sticker`)】：嵌入 1 张（大展示 `220×220px`）或 2 张（错落微倾 `-4deg / +4deg`，每张 `152×152px`）MoMo 当周真实水彩贴纸 `<img src="{{STICKER:stk_X}}" alt="" style="...filter:drop-shadow(0 12px 24px rgba(0,0,0,0.12));">`，配左上极简眉标 + 大标题 + 1–2 句短评（本页已有贴纸里的 MoMo，底部无需再画大号 SVG MoMo）。
- 【积木 F · 原音微剧场屏 (`L6_audio`)】：挑 1 句真实有情绪/有画面感的原话 + `<audio id="quoteAudio" src="{{AUDIO_CLIP:clip_X}}"></audio>` + 极简播放胶囊按钮 `.clip-pill`（真实播放/暂停与秒数反馈）+ 低调细字链接 `<a href="对应citation_url">回到当天转录</a>` + 倾听 MoMo。
- 【积木 G · 巨型关键词/人物海报屏 (`L7_word`)】：超大 `48–56px` 关键词或人名 + 1–2 句有温度的真实观察 + 底部大尺寸 MoMo。

5. 数据格式与隐私护栏：
- 万级数字最多保留 1 位小数（如 `44.0 万`，禁止出现 `43.9971 万`）。
- 100% 使用给定真实数据，绝不编造任何数字、原话、贴纸或人名；分享卡和正文严禁露出小区/门牌或隐私细节。
- 零外部 URL/CDN/字体链接；`<audio>` 和 `<img>` 只能用 `{{AUDIO_CLIP:...}}` 与 `{{STICKER:...}}` 占位符。"""


def build_weekly_wrapped_prompt(facts: dict, recent_ledgers: list[dict] | None = None) -> str:
    facts_json = json.dumps(facts, ensure_ascii=False, indent=2)
    ledgers = recent_ledgers or []
    if ledgers:
        ledger_block = (
            "### 四、近期已发周报账本（防重复铁律 — 本周必须明显拉开叙事与版式差异！）\n"
            "以下是最近几周已经发给用户的周报摘要：\n"
            + json.dumps(ledgers, ensure_ascii=False, indent=2)
            + "\n\n**强制换剧本约束**：\n"
            "1. 严禁把上一周已经当主角的维度（`featured_dimensions`）在本周重复当主角！请从本周数据中挑选**完全不同但同样抓人**的真实线索。\n"
            "2. 中间页选用的积木类型（`middle_layouts_used`）至少替换一半以上，配色顺序必须重新编排，禁止和上周走同一个节奏。\n"
            "3. 封面主标题句式、终章人设称号、终章 2×2 分享卡的四格指标，都要随本周的新主线重新设计。\n"
        )
    else:
        ledger_block = (
            "### 四、近期已发周报账本\n"
            "（这是首期记录，无历史账本。请紧扣本周最独特的真实线索——不要写成泛泛的录音时长流水账，直接抓住这一周最有戏剧性的反差与故事来编排 6–7 屏！）\n"
        )

    week_label = (facts.get("window") or {}).get("label") or ""
    return f"""你是 MoMo，用户的私人全天候 AI 管家。现在是一周结束的时刻，你刚刚 fork 出一个独立线程，要根据本周的真实生活数据，亲手写一份**画风 100% 忠于 MoMo 品牌极简美学、但内容剧本完全为这一周量身定制的沉浸式 Story HTML**。

### 一、设计哲学（先想清楚“本周讲什么”，再挑积木“怎么排”）
1. **画风锁死，剧本开放**：严格沿用下方设计系统（圆体字阶、左对齐海报排版、50%+ 大留白、高对比实色色块、纯平面无描边无腮红无嘴 MoMo），但**绝不要把周报写成固定的“时长 → 连续天数 → 声音 → 人物 → 金句”流水账**！
2. **一屏只讲一个抓人的发现**：总共 **6 屏**（封面 + 4 个风格各异的中间积木屏 + 终章分享卡），或者 **7 屏**（封面 + 5 个中间屏 + 终章）。宁可删掉平淡数据，也要把本周最真实的反差、生活细节和情绪讲透。
3. **善用真实素材**：
   - 如果本周有好玩的真实水彩贴纸（`candidate_stickers`），强烈建议用【积木 E】嵌入 1–2 张 `{{{{STICKER:stk_X}}}}`，让周记长出这一周独有的画面记忆；
   - 如果本周有真实原音（`candidate_quotes`），可按需选用【积木 F】嵌入 1 条 `{{{{AUDIO_CLIP:clip_X}}}}`；
   - 点击左/右半屏切换、键盘方向键、触摸滑动、`data-stop="1"` 防止按钮误翻页、动态 `.progress` 进度条与 `.ink-bar` 浅深底色切换必须全部可用且零 JS 报错。

### 二、MoMo 视觉设计系统与版式积木库
{DESIGN_KIT_SPEC}

### 三、本周真实数据（只读冻结事实包）
{facts_json}

{ledger_block}

### 五、输出格式（严格使用以下三段分隔符，不要额外包裹 markdown 代码块）
===CHAT_INTRO===
（1–2 句 MoMo 发在聊天里的轻松开场白，带本周专属钩子，55 字以内）
===LEDGER_JSON===
{{
  "week_label": "{week_label}",
  "narrative_lens": "一句话概括本周叙事主线",
  "slide_count": 6,
  "middle_layouts_used": ["L2_contrast", "L3_circadian", "L5_sticker", "L6_audio"],
  "featured_dimensions": ["维度1", "维度2", "维度3", "维度4"],
  "palette_sequence": ["#171717", "...", "#171717"],
  "persona_title": "本周人设称号",
  "share_card_metrics": ["指标1", "指标2", "指标3", "指标4"]
}}
===HTML===
<!DOCTYPE html>
...完整单文件 HTML...
</html>
"""


def parse_weekly_llm_output(raw: str) -> tuple[str, dict, str]:
    chat_intro = ""
    ledger: dict = {}
    raw_html = raw.strip()

    if "===HTML===" in raw_html:
        before_html, raw_html = raw_html.split("===HTML===", 1)
    else:
        before_html = ""

    if "===LEDGER_JSON===" in before_html:
        before_ledger, ledger_str = before_html.split("===LEDGER_JSON===", 1)
        chat_intro = before_ledger.replace("===CHAT_INTRO===", "").strip()
        ledger_str = re.sub(r"^```json?\s*", "", ledger_str.strip(), flags=re.IGNORECASE)
        ledger_str = re.sub(r"\s*```$", "", ledger_str.strip())
        try:
            parsed = json.loads(ledger_str)
            if isinstance(parsed, dict):
                ledger = parsed
        except Exception:
            ledger = {}
    else:
        chat_intro = before_html.replace("===CHAT_INTRO===", "").strip()

    raw_html = raw_html.strip()
    raw_html = re.sub(r"^```html?\s*", "", raw_html, flags=re.IGNORECASE)
    raw_html = re.sub(r"\s*```$", "", raw_html)
    return chat_intro, ledger, raw_html


def _encode_sticker_data_uri(path: str, *, size: int = 320, quality: int = 84) -> tuple[str, int]:
    try:
        from PIL import Image

        im = Image.open(path).convert("RGBA")
        im.thumbnail((size, size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        try:
            im.save(buf, format="WEBP", quality=quality, method=6)
            raw = buf.getvalue()
            return f"data:image/webp;base64,{base64.b64encode(raw).decode('ascii')}", len(raw)
        except Exception:
            buf = io.BytesIO()
            im.save(buf, format="PNG", optimize=True)
            raw = buf.getvalue()
            return f"data:image/png;base64,{base64.b64encode(raw).decode('ascii')}", len(raw)
    except Exception:
        raw = Path(path).read_bytes()
        return f"data:image/png;base64,{base64.b64encode(raw).decode('ascii')}", len(raw)


def _ensure_story_meta(html: str) -> str:
    if re.search(r'<meta[^>]+name=["\']momo-presentation["\'][^>]*content=["\']story["\']', html, re.IGNORECASE):
        return html
    if re.search(r'<meta[^>]+content=["\']story["\'][^>]*name=["\']momo-presentation["\']', html, re.IGNORECASE):
        return html
    tag = '<meta name="momo-presentation" content="story" />'
    m = re.search(r"<head[^>]*>", html, re.IGNORECASE)
    if m:
        return html[: m.end()] + "\n" + tag + html[m.end() :]
    return tag + "\n" + html


def _validate_js_scripts(html: str) -> tuple[bool, str]:
    scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html, re.IGNORECASE)
    if not scripts:
        return False, "missing_script"
    node_bin = shutil.which("node")
    if node_bin:
        for sc in scripts:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(sc)
                tpath = tf.name
            try:
                res = subprocess.run([node_bin, "--check", tpath], capture_output=True, text=True, timeout=10)
                if res.returncode != 0:
                    return False, (res.stderr or "js_syntax_error").strip()[:300]
            finally:
                Path(tpath).unlink(missing_ok=True)
    return True, ""


def hydrate_and_validate_html(
    raw_html: str,
    clip_map: dict[str, dict],
    sticker_map: dict[str, dict],
    *,
    momo_paths: dict[str, str] | None = None,
    max_bytes: int = MAX_HTML_BYTES,
) -> tuple[str, dict]:
    """Hydrate MoMo SVG paths, selected real AAC audio clips, and selected real stickers, then validate strictly."""
    paths = momo_paths or load_momo_svg_paths()
    base_html = _ensure_story_meta(raw_html.strip())

    for k, v in paths.items():
        base_html = base_html.replace(f"{{{{MOMO_{k}}}}}", v)

    # Hydrate real AAC audio clips
    clip_tokens = sorted(set(re.findall(r"\{\{AUDIO_CLIP:([a-zA-Z0-9_-]+)\}\}", base_html)))
    hydrated_clips: list[dict] = []
    for cid in clip_tokens:
        meta = clip_map.get(cid)
        if not meta:
            continue
        try:
            mp4 = playback_clip(meta["audio_file"], meta["start_us"], meta["end_us"])
        except Exception as exc:
            log.warning("Failed to cut weekly wrapped audio clip %s: %s", cid, exc)
            continue
        b64 = base64.b64encode(mp4).decode("ascii")
        base_html = base_html.replace(f"{{{{AUDIO_CLIP:{cid}}}}}", f"data:audio/mp4;base64,{b64}")
        hydrated_clips.append({"clip_id": cid, "mp4_bytes": len(mp4), "seconds": meta.get("clip_seconds")})

    # Hydrate stickers (retry with smaller dimensions if total HTML exceeds max_bytes)
    stk_tokens = sorted(set(re.findall(r"\{\{STICKER:([a-zA-Z0-9_-]+)\}\}", base_html)))
    final_html = base_html
    hydrated_stickers: list[dict] = []
    for size, quality in ((320, 84), (240, 74)):
        candidate = base_html
        cur_stickers: list[dict] = []
        for sid in stk_tokens:
            meta = sticker_map.get(sid)
            if not meta or not Path(meta["path"]).is_file():
                continue
            data_uri, wbytes = _encode_sticker_data_uri(meta["path"], size=size, quality=quality)
            candidate = candidate.replace(f"{{{{STICKER:{sid}}}}}", data_uri)
            cur_stickers.append({"sticker_id": sid, "bytes": wbytes, "day": meta.get("day")})
        final_html = candidate
        hydrated_stickers = cur_stickers
        if len(final_html.encode("utf-8")) <= max_bytes:
            break

    html_bytes = len(final_html.encode("utf-8"))
    js_ok, js_err = _validate_js_scripts(final_html)
    has_html_envelope = "<html" in final_html.lower() and "</html>" in final_html.lower()
    no_external = not bool(re.search(r'(?:src|href)\s*=\s*["\']https?://', final_html, re.IGNORECASE))
    no_unresolved = not bool(re.search(r"\{\{(?:MOMO_|AUDIO_CLIP:|STICKER:)", final_html))
    slide_count = len(re.findall(r'<section\b[^>]*class=["\'][^"\']*\bslide\b', final_html, re.IGNORECASE))

    checks = {
        "valid": bool(
            has_html_envelope
            and html_bytes <= max_bytes
            and no_external
            and no_unresolved
            and js_ok
            and slide_count >= 4
        ),
        "byte_size": html_bytes,
        "under_limit": html_bytes <= max_bytes,
        "has_html_envelope": has_html_envelope,
        "has_story_meta": 'content="story"' in final_html or "content='story'" in final_html,
        "no_external_urls": no_external,
        "no_unresolved_placeholders": no_unresolved,
        "uses_symbol": "<symbol" in final_html.lower(),
        "slide_count": slide_count,
        "hydrated_clips": hydrated_clips,
        "hydrated_stickers": hydrated_stickers,
        "js_syntax_ok": js_ok,
    }
    if js_err:
        checks["js_error"] = js_err
    return final_html, checks


def build_chat_attachment(edition_id: str, window: dict, html: str, *, source_key: str) -> dict:
    """Build an AgentAttachment-compatible dictionary for ProductStore.append_assistant."""
    start = str(window.get("start") or edition_id)
    end = str(window.get("end") or "")
    name = f"MoMo-周记-{start}_{end}.html" if end else f"MoMo-周记-{edition_id}.html"
    raw = html.encode("utf-8")
    att_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"momo-weekly-wrapped:{source_key}:{edition_id}:{len(raw)}"))
    return {
        "id": att_id,
        "name": name,
        "kind": "document",
        "media_type": "text/html",
        "byte_count": len(raw),
        "text": html,
    }
