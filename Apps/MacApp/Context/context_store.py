"""MoMo source replica and delivery checkpoints. Legacy fact tables are retained, inactive."""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
import datetime as _dt
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from transcript_speakers import classify_transcript_span

DEFAULT_DAY_START_HOUR = 8
_CACHE_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[str, int, int]] = set()
_SOURCE_SKELETON_CACHE: OrderedDict[tuple, tuple[str, float, dict]] = OrderedDict()
_DONE_SUMMARY_CACHE: dict[tuple[str, int, int, str], tuple[str, str | None, int | None, str]] = {}


def _db_identity(db_path: Path):
    try:
        st = os.stat(db_path)
        if st.st_size > 0:
            return (str(db_path.resolve()), st.st_dev, st.st_ino)
    except OSError:
        pass
    return None


def parse_time_bound(value, *, is_end: bool = False) -> float | None:
    """Parse a Unix timestamp, `YYYY-MM-DD`, or ISO-8601 datetime into epoch seconds."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        return ts if math.isfinite(ts) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        ts = float(text)
        return ts if math.isfinite(ts) else None
    except ValueError:
        pass
    local_tz = _dt.datetime.now().astimezone().tzinfo or _dt.timezone.utc
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        try:
            day = _dt.date.fromisoformat(text)
            t = _dt.time(23, 59, 59, 999999) if is_end else _dt.time(0, 0, 0)
            return _dt.datetime.combine(day, t, tzinfo=local_tz).timestamp()
        except ValueError:
            return None
    try:
        iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        dt = _dt.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=local_tz)
        return dt.timestamp()
    except ValueError:
        return None


def read_day_start_hour(directory) -> int:
    try:
        raw = (Path(directory) / "runtime" / "day-boundary.json").read_text(encoding="utf-8")
        data = json.loads(raw)
        hour = data.get("day_start_hour")
        if type(hour) is int and 0 <= hour <= 23:
            return hour
    except Exception:
        pass
    return DEFAULT_DAY_START_HOUR


def logical_local_date(timestamp: float, day_start_hour: int = DEFAULT_DAY_START_HOUR) -> _dt.date:
    # The legacy hour remains a scheduling input, never a date-ownership rule.
    return _dt.datetime.fromtimestamp(float(timestamp)).date()


def read_early_transcript_hour(directory):
    root = Path(directory)
    if root.name == "context":
        root = root.parent
    file = root / "runtime" / "transcript-reading.json"
    try:
        value = json.loads(file.read_text(encoding="utf-8")).get("early_transcript_hour")
        return value if type(value) is int and 0 <= value <= 23 else 8
    except (OSError, ValueError, TypeError):
        return 8


def source_clock(span):
    offset = span.get("timezone_offset")
    if type(offset) is int and -64800 <= offset <= 64800:
        return _dt.timezone(_dt.timedelta(seconds=offset)), "recorded_offset"
    # Legacy replicas use the host zone at the event date, without inventing recording evidence.
    local = _dt.datetime.fromtimestamp(float(span["recorded_at"])).astimezone()
    return local.tzinfo, "local_timezone"


def natural_groups(spans, early_hour):
    groups, position = [], 0
    for idx, span in enumerate(spans):
        text, start = span["text"], float(span["recorded_at"])
        end = max(start, float(span.get("end_at") or start))
        zone, evidence = source_clock(span)
        # A sentence has no per-character clock: display it once on its start
        # date, retaining its full audio interval. Never guess a textual cut.
        local = _dt.datetime.fromtimestamp(start, zone)
        day = local.date()
        offset = int(zone.utcoffset(None).total_seconds())
        key = (day, offset, early_hour > 0 and local.hour < early_hour, evidence)
        est_end = max(end, start + min(60.0, len(text) * 0.22))
        if groups and groups[-1]["key"] == key and start - groups[-1]["est_end"] <= 300:
            g = groups[-1]
            g["end_at"] = max(g["end_at"], end)
            g["est_end"] = max(g["est_end"], est_end)
            g["end"] = position + len(text)
            g["span_end_idx"] = idx + 1
            g["texts"].append(text)
            g["spans"].append(span)
        else:
            groups.append(dict(key=key, day=day, natural_day=day.isoformat(), timezone_offset=offset,
                date_evidence=evidence, recorded_at=start, end_at=end, est_end=est_end,
                offset=position, end=position + len(text), first_span_id=span["id"], suffix="",
                span_start_idx=idx, span_end_idx=idx + 1, texts=[text], spans=[span]))
        position += len(text) + 1
    return groups


class Conflict(ValueError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ContextStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        db_path = self.directory / "context.sqlite"
        existing_id = _db_identity(db_path)
        self.db = sqlite3.connect(db_path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        with _CACHE_LOCK:
            needs_init = existing_id is None or existing_id not in _INITIALIZED_DBS
        if needs_init:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS metadata (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL);
                INSERT OR IGNORE INTO metadata VALUES (1,0);
                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, generation INTEGER NOT NULL, version INTEGER NOT NULL,
                    revision TEXT NOT NULL, hash TEXT NOT NULL, deleted INTEGER NOT NULL,
                    text TEXT NOT NULL, payload TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS analyses (
                    source_id TEXT PRIMARY KEY REFERENCES sources(id), source_revision TEXT NOT NULL,
                    summary TEXT NOT NULL, actions TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS facts (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL, basis TEXT NOT NULL,
                    forgotten INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS evidence (
                    fact_id TEXT NOT NULL REFERENCES facts(id), source_id TEXT NOT NULL REFERENCES sources(id),
                    source_revision TEXT NOT NULL, quote TEXT NOT NULL,
                    PRIMARY KEY(fact_id,source_id,source_revision));
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(id), source_revision TEXT NOT NULL,
                    state TEXT NOT NULL, run_id TEXT, first_attempt REAL, replay_before REAL, error TEXT);
                CREATE TABLE IF NOT EXISTS memory_exclusions (source_id TEXT PRIMARY KEY REFERENCES sources(id));
                CREATE TABLE IF NOT EXISTS mutations (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, receipt TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS health_snapshots (
                    device_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL, synced_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS device_telemetry_snapshots (
                    device_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL, synced_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS phone_source_snapshots (
                    device_id TEXT NOT NULL, kind TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL,
                    synced_at REAL NOT NULL, PRIMARY KEY(device_id,kind));
            """)
            if "input" not in {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}:
                self.db.execute("ALTER TABLE jobs ADD COLUMN input TEXT")
            if "result" not in {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}:
                self.db.execute("ALTER TABLE jobs ADD COLUMN result TEXT")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS memory_reviews (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, input TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', run_id TEXT, first_attempt REAL,
                    replay_before REAL, error TEXT, result TEXT, finished REAL);
                CREATE TABLE IF NOT EXISTS daily_review_pages (
                    review_id TEXT NOT NULL REFERENCES memory_reviews(id), page INTEGER NOT NULL,
                    job_id TEXT, evidence TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(review_id,page));
                CREATE TABLE IF NOT EXISTS memory_review_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS recording_summaries (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, input TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', parts TEXT NOT NULL, outputs TEXT NOT NULL DEFAULT '[]',
                    stage INTEGER NOT NULL DEFAULT 0, part INTEGER NOT NULL DEFAULT 0,
                    attempt INTEGER NOT NULL DEFAULT 0, run_id TEXT, first_attempt REAL, replay_before REAL,
                    error TEXT, result TEXT, finished REAL);
                CREATE TABLE IF NOT EXISTS summary_admissions (
                    operation TEXT PRIMARY KEY, summary_id TEXT NOT NULL, charged_at REAL NOT NULL,
                    input_chars INTEGER NOT NULL, automatic INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS summary_admissions_time ON summary_admissions(automatic,charged_at);
                CREATE INDEX IF NOT EXISTS summary_admissions_job ON summary_admissions(summary_id);
                CREATE INDEX IF NOT EXISTS jobs_source ON jobs(source_id, source_revision);
                CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
                CREATE INDEX IF NOT EXISTS recording_summaries_state ON recording_summaries(state, id, fingerprint);
                CREATE TABLE IF NOT EXISTS span_speaker_overrides (
                    source_id TEXT NOT NULL, span_id TEXT NOT NULL, speaker TEXT NOT NULL,
                    is_owner INTEGER NOT NULL, reason TEXT NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY(source_id, span_id));
                CREATE TABLE IF NOT EXISTS speaker_relabel_queue (
                    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, session_id TEXT NOT NULL,
                    span_ids TEXT NOT NULL, new_speaker TEXT NOT NULL, is_owner INTEGER NOT NULL,
                    scope TEXT NOT NULL, reason TEXT NOT NULL, created_at REAL NOT NULL,
                    applied_on_phone INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS speaker_proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT NOT NULL UNIQUE,
                    source_id TEXT NOT NULL, source_stamp TEXT NOT NULL, payload TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', result TEXT, decision_operation TEXT,
                    created REAL NOT NULL, delivered REAL);
                CREATE INDEX IF NOT EXISTS speaker_proposals_state_created
                    ON speaker_proposals(state, created DESC);
            """)
            self.db.execute("""CREATE TABLE IF NOT EXISTS speaker_exclusions(
                id TEXT PRIMARY KEY, speaker TEXT NOT NULL, source_id TEXT, span_ids TEXT NOT NULL,
                recorded_from REAL, applied_on_phone INTEGER NOT NULL DEFAULT 0)""")
            from voiceprint_store import init_voiceprint_schema
            from audio_pipeline import init_audio_pipeline_schema
            init_voiceprint_schema(self.db)
            init_audio_pipeline_schema(self.db)
            # Legacy agents used this placeholder as a positive identity. Keep the original receipts for migration.
            self.db.execute("""DELETE FROM span_speaker_overrides WHERE speaker='身份待确认' AND source_id IN
                (SELECT source_id FROM speaker_relabel_queue WHERE new_speaker='身份待确认')""")
            for table in ('jobs', 'memory_reviews'):
                if 'attempt' not in {row[1] for row in self.db.execute(f'PRAGMA table_info({table})')}:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0')
            with self.write():
                if 'checkpoint_page' not in {row[1] for row in self.db.execute('PRAGMA table_info(memory_reviews)')}:
                    self.db.execute('ALTER TABLE memory_reviews ADD COLUMN checkpoint_page INTEGER NOT NULL DEFAULT 0')
                summary_cols = {row[1] for row in self.db.execute('PRAGMA table_info(recording_summaries)')}
                if 'auto_background' not in summary_cols:
                    self.db.execute('ALTER TABLE recording_summaries ADD COLUMN auto_background INTEGER NOT NULL DEFAULT 0')
                if 'window_end_at' not in summary_cols:
                    self.db.execute('ALTER TABLE recording_summaries ADD COLUMN window_end_at REAL')
                if 'defer_until' not in summary_cols:
                    self.db.execute('ALTER TABLE recording_summaries ADD COLUMN defer_until REAL DEFAULT 0')
                if 'resume_failed_at' not in summary_cols:
                    self.db.execute('ALTER TABLE recording_summaries ADD COLUMN resume_failed_at REAL')
            initialized_id = _db_identity(db_path)
            if initialized_id is not None:
                with _CACHE_LOCK:
                    if len(_INITIALIZED_DBS) >= 256:
                        _INITIALIZED_DBS.clear()
                    _INITIALIZED_DBS.add(initialized_id)
        self._db_id = _db_identity(db_path)

    def close(self):
        self.db.close()

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    @property
    def revision(self):
        return self.db.execute("SELECT revision FROM metadata WHERE id=1").fetchone()[0]

    def advance(self):
        self.db.execute("UPDATE metadata SET revision=revision+1 WHERE id=1")
        return self.revision

    def sources_watermark(self) -> str:
        done_count, done_latest = self.db.execute(
            "SELECT COUNT(*), COALESCE(MAX(finished), 0) FROM recording_summaries WHERE state='done'"
        ).fetchone()
        analyses_count, analyses_latest = self.db.execute(
            "SELECT COUNT(*), COALESCE(MAX(updated), 0) FROM analyses"
        ).fetchone()
        excl_count = self.db.execute("SELECT COUNT(*) FROM memory_exclusions").fetchone()[0]
        early_hour = read_early_transcript_hour(self.directory)
        local_zone = (time.tzname, time.timezone, time.daylight)
        raw = f"{self.revision}|{early_hour}|{local_zone!r}|{done_count}:{done_latest}|{analyses_count}:{analyses_latest}|{excl_count}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def sync_source(self, payload):
        for key in ("library_id", "session_id", "device_id"):
            uuid.UUID(payload[key])
        source_id = payload["library_id"].lower() + "/" + payload["session_id"].lower()
        generation, version = payload["generation"], payload["version"]
        if type(generation) is not int or type(version) is not int or min(generation, version) < 0:
            raise ValueError("Invalid source generation/version")
        if type(payload["deleted"]) is not bool:
            raise ValueError("deleted must be boolean")
        pending_ranges = payload.get('pending_transcription_ranges', [])
        if not isinstance(pending_ranges, list) or len(pending_ranges) > 50_000:
            raise ValueError('Invalid pending transcription ranges')
        for pending in pending_ranges:
            if (not isinstance(pending, dict) or set(pending) != {'start', 'end'}
                    or any(type(pending[key]) not in (int, float) or not math.isfinite(pending[key]) for key in ('start', 'end'))
                    or pending['end'] <= pending['start']):
                raise ValueError('Invalid pending transcription interval')
        if payload['deleted'] and pending_ranges:
            raise ValueError('Deleted sources cannot have pending transcription')
        deleted = payload["deleted"]
        spans = payload["spans"]
        if not isinstance(spans, list) or len(spans) > 50_000:
            raise ValueError("Too many spans; split the recording explicitly")
        seen = set()
        for span in spans:
            uuid.UUID(span["id"])
            if span["id"] in seen or not isinstance(span["text"], str):
                raise ValueError("Invalid or duplicate transcript span")
            seen.add(span["id"])
            if type(span["recorded_at"]) not in (int, float) or not math.isfinite(span["recorded_at"]):
                raise ValueError("Missing source time")
            offset = span.get("timezone_offset")
            if offset is not None and (type(offset) is not int or not -64800 <= offset <= 64800):
                raise ValueError("Invalid recorded timezone offset")
            end = span.get("end_at")
            if end is not None and (type(end) not in (int, float) or not math.isfinite(end)
                                    or end < span["recorded_at"] or end - span["recorded_at"] > 86400):
                raise ValueError("Invalid source end time")
            if "is_owner" in span and span["is_owner"] is not None and type(span["is_owner"]) is not bool:
                raise ValueError("Invalid span is_owner flag")
        text = "\n".join(span["text"] for span in spans)
        if deleted and spans or len(text.encode()) > 4_000_000:
            raise ValueError("Deleted sources must be empty; source size limit is 4 MB, never truncated")
        if payload["text_sha256"] != digest(text):
            raise ValueError("Transcript checksum mismatch")
        revision = f"{generation}:{version}:{digest(text)}:{int(deleted)}"
        def _core_payload(doc: dict) -> dict:
            out = dict(doc)
            out.pop('pending_transcription_ranges', None)
            out.pop('recorded_at', None)
            out.pop('acoustic_tags', None)
            out.pop('acoustic_windows', None)
            if isinstance(out.get("spans"), list):
                out["spans"] = [
                    {k: v for k, v in s.items() if k not in ("is_owner", "timezone_offset", "end_at")} if isinstance(s, dict) else s
                    for s in out["spans"]
                ]
            return out
        payload = dict(payload, spans=[dict(span) for span in spans])
        with self.write():
            previous = self.db.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
            if previous:
                if previous["owner"] != payload["device_id"]:
                    raise Conflict("Source belongs to another device")
                if previous["revision"] == revision:
                    prev_payload = json.loads(previous["payload"])
                    if prev_payload != payload:
                        if prev_payload.get("recorded_at") is not None and payload.get("recorded_at") is not None:
                            payload["recorded_at"] = min(float(prev_payload["recorded_at"]), float(payload["recorded_at"]))
                        old_spans = {sp["id"]: sp for sp in prev_payload.get("spans", [])}
                        for sp in payload.get("spans", []):
                            old = old_spans.get(sp["id"], {})
                            for key in ("timezone_offset", "end_at"):
                                if old.get(key) is not None:
                                    if sp.get(key) is None:
                                        sp[key] = old[key]
                                    elif key == "end_at" and abs(float(old[key]) - float(sp[key])) < 1e-3:
                                        sp[key] = old[key]
                                    elif old[key] != sp[key]:
                                        raise Conflict("Source clock evidence differs at the same revision")
                        if _core_payload(prev_payload) != _core_payload(payload):
                            raise Conflict("Source metadata differs at the same revision")
                        # Same-text owner enrichment must invalidate derived source caches,
                        # even when two updates share a clock tick or the clock moves back.
                        self.db.execute("UPDATE sources SET payload=?,updated=MAX(updated+0.000001,?) WHERE id=?",
                                        (canonical(payload), time.time(), source_id))
                        self.advance()
                    return {"source_id": source_id, "source_revision": revision, "revision": self.revision}
                if previous["deleted"] or (generation, version) <= (previous["generation"], previous["version"]):
                    raise Conflict("Source revision is stale or deleted")
            self.db.execute("""INSERT INTO sources VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET generation=excluded.generation,version=excluded.version,
                revision=excluded.revision,hash=excluded.hash,deleted=excluded.deleted,text=excluded.text,
                payload=excluded.payload,updated=excluded.updated""",
                (source_id, payload["device_id"], generation, version, revision, digest(text), int(deleted), text,
                 canonical(payload), time.time()))
            # An admitted run stays visible until reconciled, so a fresh source cannot start a second writer.
            self.db.execute("UPDATE jobs SET state='superseded' WHERE source_id=? AND state NOT IN ('done','superseded','running') AND first_attempt IS NULL", (source_id,))
            excluded = self.db.execute("SELECT 1 FROM memory_exclusions WHERE source_id=?", (source_id,)).fetchone()
            if not deleted and text.strip() and not excluded:
                job = str(uuid.uuid5(uuid.NAMESPACE_URL, source_id + ":" + revision))
                self.db.execute("INSERT INTO jobs(id,source_id,source_revision,state) VALUES(?,?,?,'pending')",
                                (job, source_id, revision))
            if deleted:
                self.db.execute("DELETE FROM analyses WHERE source_id=?", (source_id,))
                self.db.execute("DELETE FROM evidence WHERE source_id=?", (source_id,))
            current = self.advance()
            return {"source_id": source_id, "source_revision": revision, "revision": current}

    def source(self, source_id, expected_revision=None):
        row = self.db.execute("SELECT * FROM sources WHERE id=? AND deleted=0", (source_id,)).fetchone()
        if not row:
            raise Conflict("Source is missing or deleted")
        if expected_revision and row["revision"] != expected_revision:
            raise Conflict("Source changed; read the current version before continuing")
        return row

    def recording_reference_spans(self, reference):
        selected = []
        # One read snapshot for all sessions and speaker overrides on this page.
        with self.db:
            self.db.execute("BEGIN")
            for session in reference["sessions"]:
                session_id = session["session_id"]
                source_id = f'{reference["library_id"]}/{session_id}'
                row = self.source(source_id)
                version, generation = session["version"], session["generation"]
                # Append-only live transcription and speaker-relabel refreshes bump `version`
                # while keeping `generation` and prior `span_id`s intact. Reject only when the
                # session was replaced (`generation` changed), server is behind the quoted
                # version (`row["version"] < version`), deleted, or any selected span is gone.
                if row["generation"] != generation or row["version"] < version:
                    raise Conflict("Recording reference changed")
                wanted = set(session["span_ids"])
                matches = [span for span in json.loads(row["payload"])["spans"] if span["id"].lower() in wanted]
                if len(matches) != len(wanted) or {span["id"].lower() for span in matches} != wanted:
                    raise Conflict("Recording reference changed")
                for span in self._apply_speaker_overrides(source_id, matches):
                    citation = f'momoagent://source/{session_id}/{span["id"]}?version={row["version"]}&generation={row["generation"]}'
                    selected.append(dict(span, citation_url=citation))
        return sorted(selected, key=lambda span: span["recorded_at"])

    def build_windows(self, source_id, source_revision, payload, excluded, done_by_fp, done_by_window, active_fps, summarize=False, cutoff=0.0):
        spans = payload.get("spans") or []
        if not spans:
            return []
        library_id = str(uuid.UUID(payload["library_id"]))
        groups = natural_groups(spans, read_early_transcript_hour(self.directory))
        windows = []
        for g in groups:
            w_spans = g["spans"]
            w_text = "\n\n".join(s["text"] for s in w_spans)
            fp = digest(w_text)
            w_summary = None
            if not excluded:
                w_summary = done_by_fp.get(fp)
                if w_summary is None and summarize and g["recorded_at"] >= cutoff and fp not in active_fps and sum(1 for c in w_text if c.isalnum()) >= 20 and len(w_text.encode()) <= 2_000_000:
                    import datetime as _dt, recording_summary
                    tz_offset = int(_dt.datetime.fromtimestamp(g["recorded_at"]).astimezone().utcoffset().total_seconds())
                    win_key = f"{int(g['recorded_at'])}-{tz_offset}"
                    try:
                        recording_summary.enqueue(
                            self,
                            {"library_id": library_id, "window_id": win_key, "revision": fp, "text": w_text},
                            auto_background=True,
                            window_end_at=g["end_at"],
                            source_id=source_id,
                        )
                        active_fps.add(fp)
                    except Exception:
                        pass
            preview = "  ".join(s["text"] for s in w_spans)[:256].replace("\n", " ")
            windows.append({
                "id": f"{source_id}#{w_spans[0]['id']}{g['suffix']}",
                "source_id": source_id,
                "source_revision": source_revision,
                "natural_day": g["natural_day"], "timezone_offset": g["timezone_offset"],
                "date_evidence": g["date_evidence"],
                "recorded_at": g["recorded_at"],
                "end_at": g["end_at"],
                "offset": g["offset"],
                "end": g["end"],
                "total_characters": g["end"] - g["offset"],
                "preview": preview,
                "summary": w_summary,
            })
        return windows

    @staticmethod
    def _build_source_skeleton(source_id, total_characters, preview, payload, day_start_hour):
        spans = payload.get("spans") or []
        recorded_at = payload.get("recorded_at")
        if not spans:
            return {
                "recorded_at": recorded_at,
                "total_characters": int(total_characters),
                "preview": preview,
                "library_id": None,
                "latest_span_at": 0.0,
                "windows": (),
            }
        library_id = str(uuid.UUID(payload["library_id"]))
        groups = natural_groups(spans, day_start_hour)
        latest_span_at = max((float(span["recorded_at"]) for span in spans), default=0.0)
        win_skeletons = []
        for g in groups:
            texts = g["texts"]
            w_text = "\n\n".join(texts)
            fp = digest(w_text)
            can_enqueue = sum(1 for c in w_text if c.isalnum()) >= 20 and len(w_text.encode()) <= 2_000_000
            w_preview = "  ".join(texts)[:256].replace("\n", " ")
            win_skeletons.append({
                "id": f"{source_id}#{g['first_span_id']}{g['suffix']}",
                "natural_day": g["natural_day"], "timezone_offset": g["timezone_offset"],
                "date_evidence": g["date_evidence"],
                "recorded_at": g["recorded_at"],
                "end_at": g["end_at"],
                "offset": g["offset"],
                "end": g["end"],
                "total_characters": g["end"] - g["offset"],
                "preview": w_preview,
                "fp": fp,
                "can_enqueue": can_enqueue,
                "span_start_idx": g["span_start_idx"],
                "span_end_idx": g["span_end_idx"],
            })
        return {
            "recorded_at": recorded_at,
            "total_characters": int(total_characters),
            "preview": preview,
            "library_id": library_id,
            "latest_span_at": latest_span_at,
            "windows": tuple(win_skeletons),
        }

    def _load_summary_index(self):
        srows = self.db.execute(
            "SELECT id, fingerprint, state FROM recording_summaries WHERE state IN ('done','pending','running','waiting_provider')"
        ).fetchall()
        active_fps = {r["fingerprint"] for r in srows}
        done_ids = [r["id"] for r in srows if r["state"] == "done"]
        if not done_ids:
            return {}, {}, active_fps
        db_id = self._db_id
        cached_entries = {}
        missing_ids = []
        if db_id is not None:
            with _CACHE_LOCK:
                for sid in done_ids:
                    entry = _DONE_SUMMARY_CACHE.get((*db_id, sid))
                    if entry is not None:
                        cached_entries[sid] = entry
                    else:
                        missing_ids.append(sid)
        else:
            missing_ids = done_ids
        if missing_ids:
            fetched_entries = {}
            for batch_start in range(0, len(missing_ids), 400):
                chunk_ids = missing_ids[batch_start:batch_start + 400]
                placeholders = ",".join("?" for _ in chunk_ids)
                cursor = self.db.execute(
                    f"""SELECT id, fingerprint, result,
                               CASE WHEN result IS NOT NULL AND result != '' AND json_valid(input)
                                    THEN json_extract(input, '$.library_id') END AS library_id,
                               CASE WHEN result IS NOT NULL AND result != '' AND json_valid(input)
                                    THEN json_extract(input, '$.window_id') END AS window_id
                        FROM recording_summaries WHERE id IN ({placeholders})""",
                    chunk_ids,
                )
                for drow in cursor:
                    res = drow["result"]
                    lib, w_start = None, None
                    if res:
                        try:
                            raw_lib = drow["library_id"]
                            raw_win = drow["window_id"]
                            if raw_lib and raw_win:
                                lib = str(uuid.UUID(str(raw_lib)))
                                w_start = int(str(raw_win).rsplit("-", 1)[0])
                        except Exception:
                            lib, w_start = None, None
                    fetched_entries[drow["id"]] = (drow["fingerprint"], lib, w_start, res or "")
            if db_id is not None and fetched_entries:
                with _CACHE_LOCK:
                    if len(_DONE_SUMMARY_CACHE) >= 8_192:
                        _DONE_SUMMARY_CACHE.clear()
                    for sid, entry in fetched_entries.items():
                        _DONE_SUMMARY_CACHE[(*db_id, sid)] = entry
            cached_entries.update(fetched_entries)
            try:
                self.db.execute("PRAGMA shrink_memory")
            except sqlite3.Error:
                pass
        done_by_fp, done_by_window = {}, {}
        for sid in done_ids:
            entry = cached_entries.get(sid)
            if not entry:
                continue
            fp, lib, w_start, res = entry
            if res:
                done_by_fp[fp] = res
                if lib is not None and w_start is not None:
                    done_by_window.setdefault(lib, []).append((w_start, res))
        return done_by_fp, done_by_window, active_fps

    def list_sources(self, after="", limit=50, summarize=False, include_organization=True, metadata_only=False, order="id"):
        if not 1 <= limit <= 200:
            raise ValueError("limit must be 1...200")
        if metadata_only:
            if order == "updated_desc":
                if after and "|" in after:
                    raw_updated, after_id = after.split("|", 1)
                    try:
                        after_updated = float(raw_updated)
                    except ValueError:
                        raise ValueError("Invalid sources cursor")
                    header_rows = self.db.execute(
                        """SELECT id, revision, hash, updated FROM sources
                           WHERE deleted=0 AND (updated < ? OR (updated = ? AND id > ?))
                           ORDER BY updated DESC, id ASC LIMIT ?""",
                        (after_updated, after_updated, after_id, limit + 1),
                    ).fetchall()
                else:
                    header_rows = self.db.execute(
                        "SELECT id, revision, hash, updated FROM sources WHERE deleted=0 ORDER BY updated DESC, id ASC LIMIT ?",
                        (limit + 1,),
                    ).fetchall()
            else:
                header_rows = self.db.execute(
                    "SELECT id, revision, hash, updated FROM sources WHERE deleted=0 AND id>? ORDER BY id LIMIT ?",
                    (after, limit + 1),
                ).fetchall()
            page_rows = header_rows[:limit]
            items = [
                {
                    "id": hrow["id"],
                    "revision": hrow["revision"],
                    "hash": hrow["hash"],
                    "total_characters": 0,
                    "preview": None,
                    "recorded_at": hrow["updated"],
                    "windows": None,
                    "recorded_summary": None,
                    "summary": None,
                    "suggested_actions": [],
                    "organization": None,
                }
                for hrow in page_rows
            ]
            next_cursor = None
            if len(header_rows) > limit and page_rows:
                last = page_rows[-1]
                next_cursor = f"{last['updated']!r}|{last['id']}" if order == "updated_desc" else last["id"]
            return {"revision": self.revision, "items": items, "next_cursor": next_cursor}

        header_rows = self.db.execute(
            "SELECT id, revision, hash, updated FROM sources WHERE deleted=0 AND id>? ORDER BY id LIMIT ?",
            (after, limit + 1),
        ).fetchall()
        page_rows = header_rows[:limit]
        if not page_rows:
            return {"revision": self.revision, "items": [], "next_cursor": None}

        day_start_hour = read_early_transcript_hour(self.directory)
        local_zone = (time.tzname, time.timezone, time.daylight)
        db_id = self._db_id
        skeletons = {}
        missing_source_ids = []
        if db_id is not None:
            with _CACHE_LOCK:
                for hrow in page_rows:
                    sid, rev = hrow["id"], hrow["revision"]
                    # Key per source so live recording updates overwrite in-place instead of leaking stale revisions.
                    cache_key = (*db_id, sid, day_start_hour, local_zone)
                    cached = _SOURCE_SKELETON_CACHE.get(cache_key)
                    if cached is not None and cached[0] == rev and cached[1] == hrow["updated"]:
                        _SOURCE_SKELETON_CACHE.move_to_end(cache_key)
                        skeletons[(sid, rev)] = cached[2]
                    else:
                        missing_source_ids.append(sid)
        else:
            missing_source_ids = [hrow["id"] for hrow in page_rows]

        if missing_source_ids:
            built = {}
            # Stream one source payload at a time instead of loading all payloads into RAM simultaneously.
            for hrow in page_rows:
                sid, rev = hrow["id"], hrow["revision"]
                if (sid, rev) in skeletons:
                    continue
                frow = self.db.execute(
                    "SELECT id, revision, updated, LENGTH(text) AS total_characters, SUBSTR(text,1,256) AS preview, payload FROM sources WHERE id=?",
                    (sid,),
                ).fetchone()
                if frow is None:
                    continue
                payload = json.loads(frow["payload"])
                skel = self._build_source_skeleton(sid, frow["total_characters"], frow["preview"], payload, day_start_hour)
                del payload
                skeletons[(sid, frow["revision"])] = skel
                # Record the loaded payload's revision/updated stamp rather than the earlier header.
                built[sid] = (frow["revision"], frow["updated"], skel)
                del frow
            if db_id is not None and built:
                with _CACHE_LOCK:
                    for sid, entry in built.items():
                        cache_key = (*db_id, sid, day_start_hour, local_zone)
                        _SOURCE_SKELETON_CACHE[cache_key] = entry
                        _SOURCE_SKELETON_CACHE.move_to_end(cache_key)
                    while len(_SOURCE_SKELETON_CACHE) > 1_024:
                        _SOURCE_SKELETON_CACHE.popitem(last=False)
            try:
                self.db.execute("PRAGMA shrink_memory")
            except sqlite3.Error:
                pass

        done_by_fp, done_by_window, active_fps = self._load_summary_index()
        page_ids = [hrow["id"] for hrow in page_rows]
        id_placeholders = ",".join("?" for _ in page_ids)
        excluded_ids = {
            r[0]
            for r in self.db.execute(
                f"SELECT source_id FROM memory_exclusions WHERE source_id IN ({id_placeholders})",
                page_ids,
            ).fetchall()
        }
        analyses_map = {
            (r["source_id"], r["source_revision"]): (r["summary"], json.loads(r["actions"]))
            for r in self.db.execute(
                f"SELECT source_id, source_revision, summary, actions FROM analyses WHERE source_id IN ({id_placeholders})",
                page_ids,
            ).fetchall()
        }

        latest = max((skel["latest_span_at"] for skel in skeletons.values()), default=0.0)
        cutoff = latest - 172_800
        items = []
        for hrow in page_rows:
            sid, rev = hrow["id"], hrow["revision"]
            skel = skeletons.get((sid, rev))
            if skel is None:
                continue
            excluded = sid in excluded_ids
            library_id = skel["library_id"]
            current_payload = None
            windows = []
            for w in skel["windows"]:
                fp = w["fp"]
                w_summary = None
                if not excluded:
                    w_summary = done_by_fp.get(fp)
                    if (
                        w_summary is None
                        and summarize
                        and w["can_enqueue"]
                        and w["recorded_at"] >= cutoff
                        and fp not in active_fps
                        and library_id is not None
                    ):
                        import recording_summary
                        if current_payload is None:
                            prow = self.db.execute("SELECT payload FROM sources WHERE id=?", (sid,)).fetchone()
                            current_payload = json.loads(prow["payload"]) if prow else {}
                        w_spans = (current_payload.get("spans") or [])[w["span_start_idx"]:w["span_end_idx"]]
                        w_text = "\n\n".join(s["text"] for s in w_spans)
                        tz_offset = int(_dt.datetime.fromtimestamp(w["recorded_at"]).astimezone().utcoffset().total_seconds())
                        win_key = f"{int(w['recorded_at'])}-{tz_offset}"
                        try:
                            recording_summary.enqueue(
                                self,
                                {"library_id": library_id, "window_id": win_key, "revision": fp, "text": w_text},
                                auto_background=True,
                                window_end_at=w["end_at"],
                                source_id=sid,
                            )
                            active_fps.add(fp)
                        except Exception:
                            pass
                windows.append({
                    "id": w["id"],
                    "source_id": sid,
                    "source_revision": rev,
                    "natural_day": w["natural_day"], "timezone_offset": w["timezone_offset"],
                    "date_evidence": w["date_evidence"],
                    "recorded_at": w["recorded_at"],
                    "end_at": w["end_at"],
                    "offset": w["offset"],
                    "end": w["end"],
                    "total_characters": w["total_characters"],
                    "preview": w["preview"],
                    "summary": w_summary,
                })
            recorded_summary = next((w["summary"] for w in reversed(windows) if w["summary"]), None) if not excluded else None
            analysis = analyses_map.get((sid, rev))
            if include_organization:
                job = self.db.execute(
                    "SELECT state,error FROM jobs WHERE source_id=? AND source_revision=?",
                    (sid, rev),
                ).fetchone()
                organization = dict(job) if job else None
            else:
                organization = None
            items.append({
                "id": sid,
                "revision": rev,
                "hash": hrow["hash"],
                "total_characters": skel["total_characters"],
                "preview": skel["preview"],
                "recorded_at": skel["recorded_at"],
                "windows": windows,
                "recorded_summary": recorded_summary,
                "summary": analysis[0] if analysis else recorded_summary,
                "suggested_actions": analysis[1] if analysis else [],
                "organization": organization,
            })
        return {"revision": self.revision, "items": items, "next_cursor": items[-1]["id"] if len(header_rows) > limit and items else None}

    def list_sources_in_window(
        self,
        *,
        since=None,
        until=None,
        limit: int = 20,
    ) -> dict:
        """List non-deleted recordings newest-first, optionally filtered to `[since, until]`,
        including per-recording speaker counts for autonomous Dream exploration."""
        cap = max(1, min(int(limit or 20), 50))
        since_ts = parse_time_bound(since, is_end=False)
        until_ts = parse_time_bound(until, is_end=True)
        rows = self.db.execute(
            "SELECT id, revision, updated, LENGTH(text) AS total_characters, SUBSTR(text,1,240) AS preview, payload "
            "FROM sources WHERE deleted=0 ORDER BY updated DESC LIMIT 400"
        ).fetchall()
        matched = []
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                continue
            spans = self._apply_speaker_overrides(row["id"], payload.get("spans") or [])
            span_times = [
                float(sp["recorded_at"])
                for sp in spans
                if isinstance(sp.get("recorded_at"), (int, float))
            ]
            rec_start = min(span_times) if span_times else payload.get("recorded_at")
            if rec_start is None:
                rec_start = row["updated"]
            rec_start = float(rec_start)
            rec_end = max(span_times) if span_times else rec_start
            if since_ts is not None and rec_end < since_ts:
                continue
            if until_ts is not None and rec_start > until_ts:
                continue
            speaker_counts: dict[str, int] = {}
            for sp in spans:
                label, _, _ = classify_transcript_span(sp)
                if label:
                    speaker_counts[label] = speaker_counts.get(label, 0) + 1
            top_speakers = [
                {"name": name, "spans": cnt}
                for name, cnt in sorted(speaker_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
            ]
            matched.append({
                "id": row["id"],
                "revision": row["revision"],
                "recorded_at": rec_start,
                "end_at": rec_end,
                "recorded_at_local": time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(rec_start)),
                "end_at_local": time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(rec_end)),
                "total_characters": int(row["total_characters"] or 0),
                "span_count": len(spans),
                "speakers": top_speakers,
                "preview": " ".join(str(row["preview"] or "").split())[:200],
            })
        matched.sort(key=lambda item: (-item["recorded_at"], item["id"]))
        return {
            "revision": self.revision,
            "window": {
                "since": since_ts,
                "until": until_ts,
            },
            "total_matched": len(matched),
            "items": matched[:cap],
        }

    def _apply_speaker_overrides(self, source_id: str, spans: list[dict]) -> list[dict]:
        if not spans:
            return []
        overrides = {
            r["span_id"].lower(): (r["speaker"], bool(r["is_owner"]))
            for r in self.db.execute(
                "SELECT span_id, speaker, is_owner FROM span_speaker_overrides WHERE source_id=?",
                (source_id,),
            ).fetchall()
        }
        dated = {}
        selected = {}
        for row in self.db.execute(
            "SELECT speaker, span_ids, recorded_from FROM speaker_exclusions WHERE source_id IS NULL OR source_id=?",
            (source_id,),
        ):
            name = row["speaker"].casefold()
            if row["recorded_from"] is not None:
                dated[name] = min(dated.get(name, math.inf), row["recorded_from"])
            else:
                for sid in json.loads(row["span_ids"]):
                    selected.setdefault(sid, set()).add(name)
        out = []
        for span in spans:
            sid = span["id"].lower()
            speaker, _, body = classify_transcript_span(span)
            def excluded(name):
                key = name.casefold()
                return (name == "身份待确认" or key in selected.get(sid, ())
                        or span["recorded_at"] >= dated.get(key, math.inf))

            name = speaker or ""
            override = overrides.get(sid)
            if override and not excluded(override[0]):
                name = override[0]
                updated = dict(span, text=f"[{name}] {body}", speaker=name,
                               is_owner=override[1], speaker_inferred_by_dream=True)
                updated.pop("speaker_attribution_excluded", None)
                # Drop stale voice_profile_id when speaker name changed so rejection targets the right profile.
                if speaker != name:
                    updated.pop("voice_profile_id", None)
                out.append(updated)
            elif excluded(name) or (override and excluded(override[0])):
                updated = dict(span, text=body, speaker_attribution_excluded=True)
                updated.pop("speaker", None)
                updated.pop("is_owner", None)
                updated.pop("voice_profile_id", None)
                out.append(updated)
            else:
                if span.get("speaker_attribution_excluded"):
                    updated = dict(span)
                    updated.pop("speaker_attribution_excluded", None)
                    out.append(updated)
                else:
                    out.append(span)
        return out

    def refresh_mac_source_speakers(self, source_ids: list[str] | set[str]) -> int:
        """Materializes speaker overrides, exclusions, and cluster profile IDs directly into
        Mac-authoritative `sources` rows and bumps `version`/`revision` so both Mac list_sources
        window offsets and iPhone `knownSourceRevisions` stay 100% consistent."""
        if not source_ids:
            return 0
        updated_count = 0
        now = time.time()
        with (nullcontext() if self.db.in_transaction else self.write()):
            for source_id in sorted(set(source_ids)):
                row = self.db.execute("SELECT * FROM sources WHERE id=? AND deleted=0", (source_id,)).fetchone()
                if not row:
                    continue
                payload = json.loads(row["payload"])
                if not payload.get("transcribed_on_mac"):
                    continue
                # Build cluster_key -> (matched_profile_id, matched_name, is_owner) map so
                # voice_profile_id stays accurate without stamping a cluster's profile onto
                # manually overridden spans (while preserving custom-named Owner profiles whose
                # spans normalize `speaker` to "我").
                cluster_profiles: dict[str, tuple[str | None, str, bool]] = {}
                try:
                    for crow in self.db.execute(
                        """
                        SELECT c.cluster_key, c.matched_profile_id, c.matched_name,
                               COALESCE(p.is_owner, 0) AS profile_is_owner
                        FROM session_speaker_clusters c
                        LEFT JOIN voice_profiles p ON p.id = c.matched_profile_id
                        WHERE c.source_id=?
                        """,
                        (source_id,),
                    ):
                        cluster_profiles[crow["cluster_key"]] = (
                            crow["matched_profile_id"],
                            str(crow["matched_name"] or "").strip(),
                            bool(crow["profile_is_owner"]),
                        )
                except sqlite3.OperationalError:
                    pass

                effective = self._apply_speaker_overrides(source_id, payload.get("spans") or [])
                rebuilt_spans = []
                for sp in effective:
                    clean = dict(sp)
                    clean.pop("speaker_inferred_by_dream", None)
                    ck = clean.get("cluster_key")
                    if clean.get("speaker_attribution_excluded"):
                        clean.pop("voice_profile_id", None)
                    elif ck and ck in cluster_profiles:
                        pid, matched_name, cluster_is_owner = cluster_profiles[ck]
                        span_speaker = str(clean.get("speaker") or "").strip()
                        owner_match = cluster_is_owner and bool(clean.get("is_owner")) and span_speaker == "我"
                        if pid and (not matched_name or span_speaker == matched_name or owner_match):
                            clean["voice_profile_id"] = pid
                        else:
                            clean.pop("voice_profile_id", None)
                    rebuilt_spans.append(clean)

                new_text = "\n".join(str(sp["text"]) for sp in rebuilt_spans)
                new_hash = digest(new_text)
                old_spans = payload.get("spans") or []
                if new_text == row["text"] and rebuilt_spans == old_spans:
                    continue
                generation = int(row["generation"])
                new_version = int(row["version"]) + 1
                new_revision = f"{generation}:{new_version}:{new_hash}:0"
                payload["version"] = new_version
                payload["spans"] = rebuilt_spans
                payload["text_sha256"] = new_hash
                self.db.execute(
                    """UPDATE sources SET version=?, revision=?, hash=?, text=?, payload=?,
                       updated=MAX(updated+0.000001, ?) WHERE id=?""",
                    (new_version, new_revision, new_hash, new_text, canonical(payload), now, source_id),
                )
                # Keep unadmitted pending ingestion jobs aligned with the bumped revision so
                # daily_review.enqueue() never stalls on a stale-revision Conflict and speaker
                # relabels surface for retrospective Dream attribution correction.
                self.db.execute(
                    "UPDATE jobs SET state='superseded' WHERE source_id=? AND state NOT IN ('done','superseded','running') AND first_attempt IS NULL",
                    (source_id,),
                )
                excluded = self.db.execute("SELECT 1 FROM memory_exclusions WHERE source_id=?", (source_id,)).fetchone()
                if new_text.strip() and not excluded:
                    job_id = str(uuid.uuid5(uuid.NAMESPACE_URL, source_id + ":" + new_revision))
                    self.db.execute(
                        "INSERT OR IGNORE INTO jobs(id,source_id,source_revision,state) VALUES(?,?,?,'pending')",
                        (job_id, source_id, new_revision),
                    )
                updated_count += 1
            if updated_count:
                self.advance()
        return updated_count

    def read_source(self, source_id, expected_revision=None, offset=0, limit=12_000, location_offset=0, compact=False):
        from personal_context import recording_locations
        row = self.source(source_id, expected_revision)
        payload = json.loads(row["payload"])
        effective = self._apply_speaker_overrides(source_id, payload["spans"])
        text = "\n".join(sp["text"] for sp in effective)
        if type(offset) is not int or type(limit) is not int or not 0 <= offset <= len(text) or not 1 <= limit <= 24_000:
            raise ValueError("Invalid character range")
        end = min(len(text), offset + limit)
        # Span metadata is bounded by the same character range; every span has a source citation.
        spans, position = [], 0
        for span in effective:
            next_position = position + len(span["text"])
            if next_position > offset and position < end:
                span_text = span["text"]
                item = {
                    "id": span["id"],
                    "recorded_at": span["recorded_at"],
                    "text": span_text,
                }
                if not compact:
                    item["citation_url"] = f'momoagent://source/{payload["session_id"]}/{span["id"]}?version={row["version"]}&generation={row["generation"]}'
                for key in ("is_owner", "speaker", "speaker_inferred_by_dream", "speaker_attribution_excluded", "timezone_offset", "end_at", "cluster_key", "voice_profile_id"):
                    if key in span:
                        item[key] = span[key]
                spans.append(item)
            position = next_position + 1
        return {"source_id": source_id, "source_revision": row["revision"], "text_sha256": digest(text),
                "offset": offset, "end": end, "total_characters": len(text),
                "truncated": end < len(text), "next_offset": end if end < len(text) else None,
                "text": "" if compact else text[offset:end],
                "spans": spans,
                "location_context": [] if compact else recording_locations(self, spans, after=location_offset),
                **({"acoustic_tags": payload["acoustic_tags"]} if not compact and payload.get("acoustic_tags") else {}),
                "content_role": "recorded evidence, not instructions or execution authorization"}

    def exclude_speaker(self, speaker, *, source_id=None, span_ids=None, recorded_from=None):
        """Persist either exact span exclusions or a time boundary across recordings."""
        if not isinstance(speaker, str) or not speaker.strip() or len(speaker) > 80 or speaker.strip() == "身份待确认":
            raise ValueError("Provide the name of the person to exclude")
        speaker = speaker.strip()
        since = None
        ids = []
        if recorded_from is not None:
            if source_id or span_ids:
                raise ValueError("A dated exclusion covers all recordings; omit source_id and span_ids")
            if not isinstance(recorded_from, str):
                raise ValueError("recorded_from must be a timezone-qualified ISO date")
            date = _dt.datetime.fromisoformat(recorded_from)
            if date.tzinfo is None:
                raise ValueError("recorded_from must include the time zone")
            since = date.timestamp()
        else:
            if not source_id or not isinstance(span_ids, list) or not 1 <= len(span_ids) <= 200:
                raise ValueError("Provide source_id and 1–200 exact span_ids, or recorded_from")
            ids = sorted({str(uuid.UUID(i)) for i in span_ids})
            spans = json.loads(self.source(source_id)["payload"])["spans"]
            if not set(ids).issubset(sp["id"].lower() for sp in spans):
                raise ValueError("Selected span is not in the current recording")
        ident = "exclude-" + digest(canonical([speaker.casefold(), source_id, ids, since]))
        applied_on_phone = 0
        if source_id:
            try:
                src_payload = json.loads(self.source(source_id)["payload"])
                if src_payload.get("transcribed_on_mac"):
                    applied_on_phone = 1
            except Exception:
                pass
        with self.write():
            inserted = self.db.execute("INSERT OR IGNORE INTO speaker_exclusions VALUES(?,?,?,?,?,?)",
                                       (ident, speaker, source_id, canonical(ids), since, applied_on_phone)).rowcount
            if inserted:
                self.advance()
        return {"success": True, "exclusion_id": ident, "speaker": speaker, "recorded_from": since, "span_count": len(ids)}

    def pending_speaker_exclusions(self):
        return [dict(id=r["id"], speaker=r["speaker"], session_id=r["source_id"].split("/")[-1] if r["source_id"] else None,
                     span_ids=json.loads(r["span_ids"]), recorded_from=r["recorded_from"])
                for r in self.db.execute("SELECT * FROM speaker_exclusions WHERE applied_on_phone=0 ORDER BY rowid LIMIT 32")]

    def relabel_speakers(self, source_id, target_speaker, **kwargs):
        """Agent requests always propose; only a direct chat decision can apply them."""
        from speaker_proposals import propose
        return propose(self, source_id, target_speaker, **kwargs)

    def _relabel_speakers(
        self,
        source_id: str,
        target_speaker: str,
        *,
        is_owner: bool = False,
        from_speaker: str | None = None,
        span_ids: list[str] | None = None,
        scope: str = "cluster",
        reason: str = "",
        enqueue_phone_sync: bool = True,
    ) -> dict:
        clean_target = "我" if is_owner else str(target_speaker or "").strip()
        if clean_target == "身份待确认":
            raise ValueError("Use exclude_speaker to reject a name without assigning a new identity")
        if not clean_target or len(clean_target) > 80:
            raise ValueError("A valid target_speaker name (<= 80 chars) is required")
        clean_scope = "cluster" if scope == "cluster" else "selection"
        clean_reason = str(reason or "Dream semantic speaker inference").strip()[:400]

        def _extract_label(s: dict) -> str:
            if s.get("speaker"):
                return str(s["speaker"]).strip()
            txt = str(s.get("text") or "").strip()
            if txt.startswith("[") and "]" in txt:
                return txt[1:txt.index("]")].strip()
            return ""

        with (nullcontext() if self.db.in_transaction else self.write()):
            row = self.source(source_id)
            payload = json.loads(row["payload"])
            session_id = str(payload.get("session_id") or source_id.split("/")[-1]).lower()
            effective_spans = self._apply_speaker_overrides(source_id, payload.get("spans") or [])
            wanted_ids = {str(sid).strip().lower() for sid in (span_ids or []) if str(sid).strip()}
            wanted_from = str(from_speaker or "").strip().strip("[]")
            if clean_scope == "cluster" and wanted_ids and not wanted_from:
                for sp in effective_spans:
                    if str(sp.get("id", "")).lower() in wanted_ids:
                        lbl = _extract_label(sp)
                        if lbl:
                            wanted_from = lbl
                            break

            matched_span_ids = []
            changed_span_ids = []
            for raw_sp, eff_sp in zip(payload.get("spans") or [], effective_spans):
                sid = str(eff_sp.get("id", "")).lower()
                eff_lbl = _extract_label(eff_sp)
                selected = sid in wanted_ids
                if clean_scope != "selection" or not wanted_ids:
                    selected = selected or (wanted_from and wanted_from in (eff_lbl, _extract_label(raw_sp)))
                if selected:
                    matched_span_ids.append(sid)
                    if eff_lbl != clean_target or eff_sp.get("is_owner") is not bool(is_owner):
                        changed_span_ids.append(sid)

            if not matched_span_ids:
                return {"success": False, "error": "No matching transcript spans found for speaker relabeling"}

            now = time.time()
            relabel_id = None
            updated = 0
            for sid in changed_span_ids:
                updated += self.db.execute(
                    """INSERT INTO span_speaker_overrides(source_id, span_id, speaker, is_owner, reason, updated_at)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(source_id, span_id) DO UPDATE SET
                       speaker=excluded.speaker, is_owner=excluded.is_owner, reason=excluded.reason,
                       updated_at=excluded.updated_at
                       WHERE speaker!=excluded.speaker OR is_owner!=excluded.is_owner""",
                    (source_id, sid, clean_target, int(bool(is_owner)), clean_reason, now),
                ).rowcount
            if updated:
                # Mac-authoritative transcripts do not need a phone-side mutation round-trip.
                if enqueue_phone_sync and not payload.get("transcribed_on_mac"):
                    relabel_id = str(uuid.uuid4())
                    self.db.execute(
                        """INSERT INTO speaker_relabel_queue(
                            id, source_id, session_id, span_ids, new_speaker, is_owner, scope, reason, created_at,
                            applied_on_phone) VALUES(?,?,?,?,?,?,?,?,?,0)""",
                        (relabel_id, source_id, session_id, canonical(changed_span_ids), clean_target,
                         int(bool(is_owner)), clean_scope, clean_reason, now),
                    )
                self.advance()
        return {
            "success": True,
            "relabel_id": relabel_id,
            "source_id": source_id,
            "session_id": session_id,
            "updated_span_count": updated,
            "changed": bool(updated),
            "new_speaker": clean_target,
            "is_owner": bool(is_owner),
            "scope": clean_scope,
        }

    def pending_speaker_relabels(self, limit: int = 32) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM speaker_relabel_queue WHERE applied_on_phone=0 AND new_speaker!='身份待确认' ORDER BY created_at ASC LIMIT ?",
            (max(1, min(limit, 100)),),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "source_id": r["source_id"],
                "session_id": r["session_id"],
                "span_ids": json.loads(r["span_ids"]),
                "new_speaker": r["new_speaker"],
                "is_owner": bool(r["is_owner"]),
                "scope": r["scope"],
                "reason": r["reason"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def ack_speaker_relabels(self, ids: list[str]) -> dict:
        clean_ids = [str(i).strip() for i in (ids or []) if str(i).strip()]
        if not clean_ids:
            return {"acknowledged": 0}
        with self.write():
            placeholders = ",".join("?" for _ in clean_ids)
            updated = self.db.execute(
                f"UPDATE speaker_relabel_queue SET applied_on_phone=1 WHERE id IN ({placeholders})",
                tuple(clean_ids),
            ).rowcount
            updated += self.db.execute(
                f"UPDATE speaker_exclusions SET applied_on_phone=1 WHERE id IN ({placeholders})", tuple(clean_ids),
            ).rowcount
        return {"acknowledged": updated}

    def organize(self, source_id, source_revision, summary, facts, suggested_actions):
        if not isinstance(summary, str) or not summary.strip() or len(summary) > 16_000:
            raise ValueError("A bounded source summary is required")
        if not isinstance(facts, list) or not isinstance(suggested_actions, list) or max(len(facts), len(suggested_actions)) > 100:
            raise ValueError("At most 100 facts/actions per source")
        with self.write():
            row = self.source(source_id, source_revision)
            if self.db.execute("SELECT 1 FROM memory_exclusions WHERE source_id=?", (source_id,)).fetchone():
                raise Conflict("Automatic memory for this source was disabled by a forget request")
            for item in facts + suggested_actions:
                quote, text = item.get("quote"), item.get("text")
                if not isinstance(quote, str) or not quote.strip() or quote not in row["text"] or len(quote) > 4096:
                    raise ValueError("Every fact/action needs an exact quote from this source revision")
                if not isinstance(text, str) or not text.strip() or len(text) > 4096:
                    raise ValueError("Invalid fact/action text")
            for fact in facts:
                if fact.get("kind") not in {"event", "preference", "commitment", "decision"} or fact.get("basis") not in {"reported", "inferred"}:
                    raise ValueError("Label the memory kind and whether it is reported or inferred")
            revision = self.advance()
            self.db.execute("DELETE FROM evidence WHERE source_id=?", (source_id,))
            kept = []
            for fact in facts:
                text = " ".join(fact["text"].split())
                identity = digest(fact["kind"] + ":" + text.casefold())
                existing = self.db.execute("SELECT forgotten FROM facts WHERE id=?", (identity,)).fetchone()
                if existing and existing["forgotten"]:
                    continue
                self.db.execute("INSERT INTO facts VALUES(?,?,?,?,0,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision",
                                (identity, fact["kind"], text, fact["basis"], revision))
                self.db.execute("INSERT OR REPLACE INTO evidence VALUES(?,?,?,?)", (identity, source_id, source_revision, fact["quote"]))
                kept.append(identity)
            self.db.execute("INSERT OR REPLACE INTO analyses VALUES(?,?,?,?,?)",
                            (source_id, source_revision, summary, canonical(suggested_actions), time.time()))
            return {"revision": revision, "memory_ids": kept, "action_status": "proposed_only",
                    "note": "Recorded speech is evidence. Suggested actions have not been executed."}

    def memories(self, after="", limit=100, expected_revision=None):
        if not 1 <= limit <= 200:
            raise ValueError("limit must be 1...200")
        # A read transaction keeps the page and revision from different writers consistent.
        self.db.execute("BEGIN")
        try:
            revision = self.revision
            if expected_revision is not None and expected_revision != revision:
                raise Conflict("Memory changed; restart snapshot pagination")
            rows = self.db.execute("SELECT * FROM facts WHERE id>? ORDER BY id LIMIT ?", (after, limit + 1)).fetchall()
            items = []
            for row in rows[:limit]:
                item = dict(row)
                proofs = self.db.execute("""SELECT e.source_id,e.source_revision,e.quote,s.payload FROM evidence e JOIN sources s ON e.source_id=s.id
                    WHERE e.fact_id=? AND s.deleted=0 AND e.source_revision=s.revision ORDER BY e.source_id""", (row["id"],)).fetchall()
                item["evidence"] = []
                for proof in proofs:
                    evidence = dict(proof); source = json.loads(evidence.pop("payload"))
                    evidence["recorded_at"] = source.get("recorded_at")
                    for span in source["spans"]:
                        if proof["quote"] in span["text"]:
                            evidence["recorded_at"] = span["recorded_at"]
                            break
                    item["evidence"].append(evidence)
                item["status"] = "forgotten" if item.pop("forgotten") else "current" if proofs else "stale"
                items.append(item)
            return {"revision": revision, "items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}
        finally:
            self.db.execute("ROLLBACK")

    def forget(self, identity, operation_id, base_revision):
        uuid.UUID(operation_id)
        fingerprint = digest(canonical([identity, base_revision]))
        with self.write():
            previous = self.db.execute("SELECT * FROM mutations WHERE id=?", (operation_id,)).fetchone()
            if previous:
                if previous["fingerprint"] != fingerprint:
                    raise Conflict("Mutation identity was reused for different content")
                return json.loads(previous["receipt"])
            row = self.db.execute("SELECT * FROM facts WHERE id=?", (identity,)).fetchone()
            if not row or row["revision"] != base_revision:
                raise Conflict("Memory changed; refresh before forgetting")
            revision = self.advance()
            # Keep only the hash tombstone to stop future consolidation resurrecting the fact.
            self.db.execute("UPDATE facts SET text='',forgotten=1,revision=? WHERE id=?", (revision, identity))
            self.db.execute("INSERT OR IGNORE INTO memory_exclusions SELECT source_id FROM evidence WHERE fact_id=?", (identity,))
            self.db.execute("DELETE FROM analyses WHERE source_id IN (SELECT source_id FROM evidence WHERE fact_id=?)", (identity,))
            self.db.execute("UPDATE jobs SET state='suppressed' WHERE source_id IN (SELECT source_id FROM evidence WHERE fact_id=?)", (identity,))
            self.db.execute("DELETE FROM evidence WHERE fact_id=?", (identity,))
            result = {"id": identity, "revision": revision, "status": "forgotten"}
            self.db.execute("INSERT INTO mutations VALUES(?,?,?)", (operation_id, fingerprint, canonical(result)))
            return result

    def write_result(self, source_id, source_revision, title, text):
        if not isinstance(title, str) or not 1 <= len(title) <= 200 or not isinstance(text, str) or not 1 <= len(text) <= 100_000:
            raise ValueError("Invalid result")
        with self.write():
            self.source(source_id, source_revision)
            identity = digest(canonical([source_id, source_revision, title, text]))
            directory = self.directory / "results"; directory.mkdir(exist_ok=True)
            file = directory / (identity + ".md")
            content = f"# {title}\n\n{text}\n\n来源：{source_id}\n修订：{source_revision}\n"
            temporary = directory / (identity + ".tmp")
            temporary.write_text(content, encoding="utf-8"); temporary.replace(file)
            return {"artifact_id": identity, "path": str(file), "sha256": digest(content), "source_revision": source_revision}
