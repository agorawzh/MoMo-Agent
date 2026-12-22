"""Freeze chat and transcript evidence for one paginated daily Dream."""
from contextlib import closing
import datetime as _dt
import json
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from momo_memory import memory_home
from context_store import Conflict, canonical, digest
from audio_pipeline import aggregate_acoustic_tags, format_acoustic_cue, query_acoustic_chunks
import memory_review as review
import transcript_ingestion as ingestion


PAGES_PER_RUN = 4
# Large recordings (>3 raw 32KB batches) are passed as lightweight time-window pointers
# instead of pre-sliced pages; the Dream agent inspects them on demand via read_recording / subagent.
AUTONOMOUS_DIGEST_PAGE_THRESHOLD = 3


def _build_recording_window_pointer(store, source_job, source_batches):
    """Lightweight factual pointer for a large recording; lets the agent explore via read_recording or subagent."""
    all_parts = [p for b in source_batches for p in (b.get("passages") or [])]
    if not all_parts:
        return None
    row = store.source(source_job["source_id"], source_job["source_revision"])
    times = [float(p["recorded_at"]) for p in all_parts if isinstance(p.get("recorded_at"), (int, float))]
    min_ts, max_ts = (min(times), max(times)) if times else (0.0, 0.0)
    tz = _dt.datetime.fromtimestamp(max_ts).astimezone().tzinfo or _dt.timezone.utc
    speakers: dict[str, dict] = {}
    for p in all_parts:
        spk = str(p.get("speaker") or "").strip() or ("我" if p.get("is_owner") else "未标注")
        role = str(p.get("speaker_role") or "unattributed")
        st = speakers.setdefault(spk, {"name": spk, "role": role, "spans": 0})
        st["spans"] += 1
        if role != "unattributed":
            st["role"] = role
    return {
        "mode": "recording_window_pointer",
        "source_id": source_job["source_id"],
        "source_revision": source_job["source_revision"],
        "generated_at": row["updated"],
        "raw_page_count": len(source_batches),
        "unread_span_count": len(all_parts),
        "unread_text_chars": sum(len(str(p.get("text") or "")) for p in all_parts),
        "time_window": {
            "start_local": _dt.datetime.fromtimestamp(min_ts, tz).strftime("%Y-%m-%d %H:%M"),
            "end_local": _dt.datetime.fromtimestamp(max_ts, tz).strftime("%Y-%m-%d %H:%M"),
        },
        "speakers": sorted(speakers.values(), key=lambda s: (0 if s["role"] != "unattributed" else 1, -s["spans"]))[:14],
        "guidance": (
            f"Large recording ({len(source_batches)} raw pages, {len(all_parts)} spans) in this window. "
            "Use `read_recording(source_id, source_revision, offset, limit)`, `search_recordings`, or spawn a read-only `subagent` to inspect substantive segments."
        ),
    }


def _health_and_activity_summary(store, now):
    from morning_briefing import compute_health_rhythm_digest
    rhythm = compute_health_rhythm_digest(store, now)
    rows = store.db.execute("SELECT payload FROM health_snapshots ORDER BY device_id LIMIT 4").fetchall()
    sleep_items = []
    workout_items = []
    for row in rows:
        try:
            doc = json.loads(row["payload"])
        except Exception:
            continue
        if doc.get("state") != "enabled":
            continue
        tz = _dt.timezone.utc
        try:
            tz = ZoneInfo(doc.get("timezone") or "UTC")
        except ZoneInfoNotFoundError:
            pass
        for s in sorted(doc.get("sleep_sessions") or [], key=lambda x: float(x["end"]), reverse=True):
            end_ts = float(s["end"])
            if end_ts <= now + 60 and (now - end_ts) <= 48 * 3600 and len(sleep_items) < 4:
                sleep_items.append({
                    "start_local": _dt.datetime.fromtimestamp(float(s["start"]), tz).isoformat(timespec="minutes"),
                    "end_local": _dt.datetime.fromtimestamp(end_ts, tz).isoformat(timespec="minutes"),
                    "asleep_hours": round(float(s["asleep_seconds"]) / 3600.0, 2),
                    "deep_hours": round(float(s["deep_seconds"]) / 3600.0, 2),
                    "core_hours": round(float(s["core_seconds"]) / 3600.0, 2),
                    "rem_hours": round(float(s["rem_seconds"]) / 3600.0, 2),
                    "source_name": s["source_name"],
                })
        for w in sorted(doc.get("workouts") or [], key=lambda x: float(x["end"]), reverse=True):
            end_ts = float(w["end"])
            if end_ts <= now + 60 and (now - end_ts) <= 48 * 3600 and len(workout_items) < 10:
                workout_items.append({
                    "activity_type": w["activity_type"],
                    "start_local": _dt.datetime.fromtimestamp(float(w["start"]), tz).isoformat(timespec="minutes"),
                    "end_local": _dt.datetime.fromtimestamp(end_ts, tz).isoformat(timespec="minutes"),
                    "duration_minutes": round(float(w["duration_seconds"]) / 60.0, 1),
                    "active_energy_kcal": w.get("active_energy_kcal"),
                    "distance_meters": w.get("distance_meters"),
                    "source_name": w["source_name"],
                })
    if not sleep_items and not workout_items:
        return None
    out = {
        "sleep_sessions": sleep_items,
        "workouts": workout_items,
        "guidance": (
            "Sleep stages, HRV/RHR recovery baselines, steps, activity rings, and workouts in the review window "
            "for daily journal & rhythm synthesis. Do NOT infer medical diagnoses, and NEVER store ephemeral device battery percentages or transient telemetry in MEMORY.md or USER.md."
        ),
    }
    if rhythm:
        out["recovery_baselines"] = rhythm.get("recovery_baselines") or {}
        out["recent_daily_steps"] = rhythm.get("recent_daily_steps") or []
        out["recent_activity_rings"] = rhythm.get("recent_activity_rings") or []
    return out


def _acoustic_timeline_summary(store, now):
    """Build a compact 36h timeline of sustained acoustic atmosphere (covering BOTH speech and silent chunks)."""
    chunks = query_acoustic_chunks(store.db, since_ts=now - 36 * 3600, until_ts=now + 60, limit=300)
    if not chunks:
        return None
    agg = aggregate_acoustic_tags([c["acoustic"] for c in chunks])
    if not agg:
        return None

    tz = _dt.datetime.fromtimestamp(now).astimezone().tzinfo or _dt.timezone.utc
    blocks = []
    for item in chunks:
        ac = item["acoustic"]
        cue = format_acoustic_cue(ac, max_hints=3)
        if not cue and not ac.get("bgm_dominant"):
            continue
        start_ts = float(item["recorded_at"])
        end_ts = float(item["end_at"])
        if blocks and blocks[-1]["cue"] == cue and (start_ts - blocks[-1]["_end_ts"]) <= 180.0:
            blocks[-1]["_end_ts"] = max(blocks[-1]["_end_ts"], end_ts)
            blocks[-1]["chunks"] += 1
            if item.get("vad_status") == "silent":
                blocks[-1]["silent_chunks"] += 1
            if ac.get("bgm_dominant"):
                blocks[-1]["bgm_dominant"] = True
        else:
            blocks.append({
                "_start_ts": start_ts,
                "_end_ts": end_ts,
                "cue": cue or "背景音乐/外放占比高",
                "chunks": 1,
                "silent_chunks": 1 if item.get("vad_status") == "silent" else 0,
                "bgm_dominant": bool(ac.get("bgm_dominant")),
            })

    timeline = []
    for blk in blocks[-24:]:
        s_dt = _dt.datetime.fromtimestamp(blk["_start_ts"], tz)
        e_dt = _dt.datetime.fromtimestamp(blk["_end_ts"], tz)
        timeline.append({
            "window_local": f"{s_dt.strftime('%m-%d %H:%M')}–{e_dt.strftime('%H:%M')}",
            "cue": blk["cue"],
            "chunks": blk["chunks"],
            "silent_chunks": blk["silent_chunks"],
            "bgm_dominant": blk["bgm_dominant"],
        })

    return {
        "engine": agg["engine"],
        "chunk_count": agg["chunk_count"],
        "silent_chunk_count": sum(1 for c in chunks if c.get("vad_status") == "silent"),
        "bgm_dominant_chunks": sum(1 for c in chunks if c["acoustic"].get("bgm_dominant")),
        "top_scene_hints": agg.get("scene_hints") or [],
        "timeline": timeline,
        "guidance": (
            "Structured multi-window acoustic context (AudioSet AST / Apple SoundAnalysis) spanning both speech and silent chunks. "
            "Use bgm_dominant=true to filter background music/TV/short-video audio from real user life events, and sustained scene cues "
            "(typing, cooking, cat meow/purr, rain, commute) to corroborate daily rhythm in journal synthesis. Do NOT write raw acoustic ratios into MEMORY.md or USER.md."
        ),
    }


def _reconcile_pending_source_jobs_in_transaction(store):
    """Supersede unadmitted pending jobs whose source was deleted or revised,
    and ensure the current live revision has a pending job when non-excluded."""
    pending = store.db.execute(
        "SELECT * FROM jobs WHERE state='pending' AND first_attempt IS NULL ORDER BY rowid"
    ).fetchall()
    if not pending:
        return []
    repaired = False
    for source_job in pending:
        source_id = source_job["source_id"]
        src = store.db.execute(
            "SELECT revision, deleted, text FROM sources WHERE id=?",
            (source_id,),
        ).fetchone()
        if not src or src["deleted"]:
            store.db.execute("UPDATE jobs SET state='superseded' WHERE id=?", (source_job["id"],))
            repaired = True
            continue
        if src["revision"] != source_job["source_revision"]:
            store.db.execute("UPDATE jobs SET state='superseded' WHERE id=?", (source_job["id"],))
            repaired = True
            excluded = store.db.execute(
                "SELECT 1 FROM memory_exclusions WHERE source_id=?", (source_id,)
            ).fetchone()
            already_tracked = store.db.execute(
                """SELECT 1 FROM jobs WHERE source_id=? AND source_revision=?
                   AND state IN ('pending','running','done','needs_review') LIMIT 1""",
                (source_id, src["revision"]),
            ).fetchone()
            if src["text"].strip() and not excluded and not already_tracked:
                fresh_id = str(uuid.uuid5(uuid.NAMESPACE_URL, source_id + ":" + src["revision"]))
                store.db.execute(
                    "INSERT OR IGNORE INTO jobs(id,source_id,source_revision,state) VALUES(?,?,?,'pending')",
                    (fresh_id, source_id, src["revision"]),
                )
    if not repaired:
        return pending
    return store.db.execute(
        "SELECT * FROM jobs WHERE state='pending' AND first_attempt IS NULL ORDER BY rowid"
    ).fetchall()


def enqueue(store, data, now, manual=False):
    with store.write():
        active = store.db.execute("""
            SELECT * FROM memory_reviews WHERE kind='dream' AND state IN ('pending','running','waiting_provider')
            AND (first_attempt IS NOT NULL OR json_extract(input,'$.daily')=1)
            ORDER BY rowid LIMIT 1
        """).fetchone()
        if active:
            if manual and active["first_attempt"] is None:
                store.db.execute("UPDATE memory_reviews SET input=json_set(input,'$.manual_requested_at',?) WHERE id=?",
                                 (now, active["id"]))
            return active, False

        # Old, unadmitted chat and Dream jobs are represented by their original
        # evidence below. Admitted runs are reconciled before dispatch gets here.
        store.db.execute("""UPDATE memory_reviews SET state='superseded' WHERE state='pending'
                            AND first_attempt IS NULL AND json_extract(input,'$.daily') IS NULL""")
        cursor = review.state(store, "chat_cursor", [0, 0])
        through = 0
        db_path = Path(data) / "runtime/conversation.sqlite"
        if db_path.is_file():
            with closing(review.readonly(db_path)) as db:
                through = db.execute("SELECT COALESCE(MAX(seq),0) FROM messages").fetchone()[0]
        # The old chat job never advanced its cursor on failure. Include those
        # messages in the new combined review before any subsequent messages.
        chat = review.chat_batch(store, data, cursor, through)
        jobs = _reconcile_pending_source_jobs_in_transaction(store)
        stamp = review.signature(memory_home(Path(data)), cursor, store.revision)
        last = review.state(store, "dream", {})
        if not manual and not chat and not jobs:
            if last.get("signature") == stamp:
                return None, False
            if not last and cursor == [0, 0]:
                has_source = store.db.execute("""SELECT 1 FROM sources WHERE deleted=0
                    UNION ALL SELECT 1 FROM phone_source_snapshots WHERE json_array_length(payload,'$.records')>0
                    LIMIT 1""").fetchone()
                if not has_source:
                    return None, False

        last_dream_at = float(last.get("at") or 0.0)
        window_start = last_dream_at if (last_dream_at > 0 and last_dream_at < now) else max(0.0, float(now) - review.DREAM_INTERVAL)
        payload = {"daily": True, "signature": stamp, "source_revision": store.revision,
                   "chat_cursor": cursor, "chat_through": through if chat else None,
                   "recording_queue": digest(canonical([j["id"] for j in jobs])),
                   "window_start": window_start, "window_end": float(now)}
        if manual:
            payload["manual_requested_at"] = now
        job = review.enqueue(store, "dream", payload)
        if job["state"] != "pending":
            return None, False

        page = 0
        health_summary = _health_and_activity_summary(store, now)
        acoustic_summary = _acoustic_timeline_summary(store, now)

        def append(job_id, batch):
            nonlocal page, health_summary, acoustic_summary
            page += 1
            if health_summary is not None:
                batch = {**batch, "health_and_activity_summary": health_summary}
                health_summary = None
            if acoustic_summary is not None:
                batch = {**batch, "acoustic_timeline_summary": acoustic_summary}
                acoustic_summary = None
            store.db.execute("INSERT INTO daily_review_pages(review_id,page,job_id,evidence) VALUES(?,?,?,?)",
                             (job["id"], page, job_id, canonical(batch)))

        # Prune orphaned pages left behind by old finished/superseded reviews.
        store.db.execute("""DELETE FROM daily_review_pages WHERE review_id NOT IN (
            SELECT COALESCE(json_extract(input,'$.snapshot_id'), id) FROM memory_reviews
            WHERE state IN ('pending','running','waiting_provider')
        )""")

        while chat:
            append(None, chat)
            if not chat["remaining"]:
                break
            chat = review.chat_batch(store, data, chat["cursor"], through)
        for source_job in jobs:
            job_id = source_job["id"]
            source_batches = list(ingestion.batches(store, source_job))
            non_empty = [b for b in source_batches if b["passages"]]
            if not non_empty:
                if source_batches:
                    store.db.execute("UPDATE jobs SET input=? WHERE id=?", (canonical(source_batches[0]), job_id))
                    ingestion.finish_in_transaction(store, source_job, None)
                continue
            if len(non_empty) > AUTONOMOUS_DIGEST_PAGE_THRESHOLD:
                pointer_page = _build_recording_window_pointer(store, source_job, non_empty)
                if pointer_page is not None:
                    append(job_id, pointer_page)
                    continue
            for batch in source_batches:
                if batch["passages"]:
                    append(job_id, batch)
                else:
                    store.db.execute("UPDATE jobs SET input=? WHERE id=?", (canonical(batch), job_id))
                    ingestion.finish_in_transaction(store, source_job, None)
                job_id = ingestion.next_page_job_id(job_id)
        if page == 0 and (health_summary is not None or acoustic_summary is not None):
            append(None, {})
        return job, True


def skip_superseded_in_transaction(store, job):
    """Remove unread pages whose frozen recording is gone or has been revised."""
    payload = json.loads(job["input"])
    snapshot = payload.get("snapshot_id", job["id"])
    revision = store.revision
    if payload.get("pages_checked_revision") == revision:
        return job
    if "snapshot_last_page" not in payload:
        payload["snapshot_last_page"] = store.db.execute(
            "SELECT COALESCE(MAX(page),0) FROM daily_review_pages WHERE review_id=?", (snapshot,)).fetchone()[0]
    skipped = store.db.execute("""
        DELETE FROM daily_review_pages WHERE review_id=? AND seen=0 AND job_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM sources
            WHERE id=json_extract(daily_review_pages.evidence,'$.source_id') AND deleted=0
            AND revision=json_extract(daily_review_pages.evidence,'$.source_revision'))
    """, (snapshot,)).rowcount
    payload["pages_checked_revision"] = revision
    payload["pages_skipped"] = payload.get("pages_skipped", 0) + skipped
    return store.db.execute("UPDATE memory_reviews SET input=? WHERE id=? RETURNING *",
                            (canonical(payload), job["id"])).fetchone()


def read_page(store, review_id, page, completed_page=None):
    if type(page) is not int or page < 1:
        raise ValueError("page must be a positive integer")
    with store.write():
        active = store.db.execute("""SELECT checkpoint_page, input FROM memory_reviews WHERE id=?
            AND state IN ('pending','running') AND first_attempt IS NOT NULL""", (review_id,)).fetchone()
        if not active:
            raise Conflict("Daily review is not active")
        payload = json.loads(active["input"])
        snapshot = payload.get("snapshot_id", review_id)
        pages = store.db.execute("""SELECT page,seen FROM daily_review_pages
            WHERE review_id=? ORDER BY page LIMIT ?""", (snapshot, PAGES_PER_RUN)).fetchall()
        # Pruning on retry may leave only the already-checkpointed prefix.
        if page == 1 and completed_page is None and (not pages or pages[-1]["page"] <= active["checkpoint_page"]):
            return {"total_pages": payload.get("snapshot_last_page", 0), "next_page": None, "has_more_batches": False}
        numbers = [row["page"] for row in pages]
        if page not in numbers:
            raise ValueError("Page outside the current Dream batch")
        index = numbers.index(page)
        if index and not pages[index - 1]["seen"]:
            raise ValueError("Read the preceding evidence page first")
        if completed_page is not None:
            if (type(completed_page) is not int or not index or completed_page != numbers[index - 1]
                    or (index >= 2 and numbers[index - 2] > active["checkpoint_page"])):
                raise ValueError("Only the preceding, processed page can be checkpointed, in order")
            review.check_last_write(memory_home(store.directory.parent), "momo-review-" + review_id)
            store.db.execute("UPDATE memory_reviews SET checkpoint_page=MAX(checkpoint_page,?) WHERE id=?",
                             (completed_page, review_id))
        row = store.db.execute("SELECT * FROM daily_review_pages WHERE review_id=? AND page=?", (snapshot, page)).fetchone()
        batch = json.loads(row["evidence"])
        if row["job_id"]:
            current = store.db.execute("SELECT revision,deleted FROM sources WHERE id=?", (batch["source_id"],)).fetchone()
            if not current or current["deleted"] or current["revision"] != batch["source_revision"]:
                batch = {"superseded": True}
        store.db.execute("UPDATE daily_review_pages SET seen=1 WHERE review_id=? AND page=?", (snapshot, page))
        last = store.db.execute("SELECT MAX(page) FROM daily_review_pages WHERE review_id=?", (snapshot,)).fetchone()[0]
        return {"page": page, "total_pages": payload.get("snapshot_last_page", last), "batch_end": numbers[-1],
                "has_more_batches": numbers[-1] < last,
                "next_page": numbers[index + 1] if index + 1 < len(numbers) else None, "evidence": batch}


def previous_writes(store, job):
    count, targets = 0, set()
    home = memory_home(store.directory.parent)
    while job is not None:
        parent = json.loads(job["input"]).get("retry_of")
        if not parent and job["attempt"]:
            # Pending retries from older versions carried only a deterministic ID.
            parents = store.db.execute("SELECT id FROM memory_reviews WHERE state='retrying' AND attempt=?",
                                       (job["attempt"] - 1,))
            parent = next((r["id"] for r in parents
                           if str(uuid.uuid5(uuid.NAMESPACE_URL, r["id"] + ":retry")) == job["id"]), None)
        if not parent:
            break
        for receipt in review.changed_write_receipts(home, "momo-review-" + parent):
            count += 1
            targets.update(receipt[key] for key in ("path", "from_path", "target", "source_id")
                           if isinstance(receipt.get(key), str))
        job = store.db.execute("SELECT * FROM memory_reviews WHERE id=?", (parent,)).fetchone()
    return count, sorted(targets)


def prompt(store, job):
    payload = json.loads(job["input"])
    snapshot = payload.get("snapshot_id", job["id"])
    # Keep admission replay anchored to the attempt's original resume position.
    page = store.db.execute("SELECT MIN(page) FROM daily_review_pages WHERE review_id=? AND page>?",
                            (snapshot, payload.get("resume_after", 0))).fetchone()[0]
    evidence = read_page(store, job["id"], page or 1)
    if not evidence["has_more_batches"]:
        import time as _time
        from chat_feedback import build_dream_feedback_digest
        from life_pulse import compute_proactive_engagement_feedback
        from morning_briefing import compute_health_rhythm_digest, recent_recordings_digest
        now_ts = _time.time()
        win_start = float(payload.get("window_start") or (now_ts - review.DREAM_INTERVAL))
        win_end = float(payload.get("window_end") or now_ts)
        synth_rhythm = compute_health_rhythm_digest(store, now_ts)
        synth_recs = recent_recordings_digest(store, now_ts, window_hours=30.0, max_items=6)
        synth_acoustics = _acoustic_timeline_summary(store, now_ts)
        synth_proactive_fb = compute_proactive_engagement_feedback(store.directory.parent, now_ts=now_ts)
        # Single-writer governance: Dream consumes chat_feedback strictly as read-only context;
        # FeedbackConsolidator owns distilled_at cursors, side-table rules, and managed Markdown blocks.
        synth_chat_fb = build_dream_feedback_digest(store.directory.parent, now_ts=max(now_ts, win_end))
        evidence["final_synthesis_context"] = {
            "review_window": {
                "since": win_start,
                "until": win_end,
                "since_local": _time.strftime("%Y-%m-%d %H:%M", _time.localtime(win_start)),
                "until_local": _time.strftime("%Y-%m-%d %H:%M", _time.localtime(win_end)),
            },
            "people": review.people_context(store, store.directory.parent, days=14, now=now_ts),
            **({"health_rhythm": synth_rhythm} if synth_rhythm else {}),
            **({"recent_recordings_30h": synth_recs} if synth_recs else {}),
            **({"acoustic_timeline_summary": synth_acoustics} if synth_acoustics else {}),
            **({"proactive_feedback": synth_proactive_fb} if synth_proactive_fb else {}),
            **({"chat_feedback": synth_chat_fb} if synth_chat_fb else {}),
        }
    instruction = ("逐页处理本批证据。当 `next_page` 不为 `null` 时，确认本页写入后调用 read_daily_evidence(review_id, page=next_page, completed_page=当前页码)；"
                   "当 `next_page` 为 `null` 时不再调用 read_daily_evidence，直接返回最终 JSON 回执。")
    scope = review.DREAM_INSTRUCTION if not evidence["has_more_batches"] else (
        "本批为中间证据页：跳过纯背景音乐/短视频噪音，按需更新涉及的 `journal/`、`people/` 与 `projects/`；全局盘点留给末批。"
    )
    if job["attempt"] or payload.get("retry_of"):
        instruction += "这是中断后的续跑。先核对之前已落盘的写入与目标笔记；保留已完成的修改。"
        _, targets = previous_writes(store, job)
        if targets:
            instruction += " 上次已有变更的目标：" + canonical(targets)
    return (review.prompt(job, scope) + "\n" + instruction + "\nreview_id=" + job["id"]
            + "\nDAILY_EVIDENCE=" + canonical(evidence))


def finish_in_transaction(store, job, receipt):
    payload = json.loads(job["input"])
    snapshot = payload.get("snapshot_id", job["id"])
    count, seen = store.db.execute("SELECT COUNT(*), COALESCE(SUM(seen),0) FROM daily_review_pages WHERE review_id=?",
                                   (snapshot,)).fetchone()
    if count and not seen:
        raise Conflict("Daily review has not received any evidence pages")
    receipt["pages_reviewed"], receipt["pages_remaining"] = seen, count - seen
    receipt["pages_skipped"] = payload.pop("pages_skipped", 0)
    prior_count, _ = previous_writes(store, job)
    if prior_count:
        receipt["recovered_writes"] = prior_count
        receipt["native_writes"] = prior_count + receipt.get("native_writes", 0)
        receipt["outcome"] = "updated"
        receipt["reason"] = f"此前中断时已保存 {prior_count} 项变更。" + receipt.get("reason", "")

    cursor = None
    for row in store.db.execute("SELECT * FROM daily_review_pages WHERE review_id=? AND seen=1 ORDER BY page", (snapshot,)):
        batch = json.loads(row["evidence"])
        if not row["job_id"]:
            if "cursor" in batch:
                cursor = batch["cursor"]
            continue
        source_job = store.db.execute("SELECT * FROM jobs WHERE id=? AND state='pending'", (row["job_id"],)).fetchone()
        source = store.db.execute("SELECT revision,deleted FROM sources WHERE id=?", (batch["source_id"],)).fetchone()
        if source_job and source and not source["deleted"] and source["revision"] == batch["source_revision"]:
            if batch.get("mode") in ("recording_window_pointer", "autonomous_source_digest"):
                ack_payload = {
                    "source_id": batch["source_id"],
                    "source_revision": batch["source_revision"],
                    "mode": "recording_window_pointer",
                    "passages": [
                        {"id": p["id"], "hash": p["hash"]}
                        for b in ingestion.batches(store, source_job)
                        for p in (b.get("passages") or [])
                    ],
                    "remaining_parts": 0,
                }
                store.db.execute("UPDATE jobs SET input=? WHERE id=?", (canonical(ack_payload), source_job["id"]))
            else:
                store.db.execute("UPDATE jobs SET input=? WHERE id=?", (row["evidence"], source_job["id"]))
            ingestion.finish_in_transaction(store, source_job, {"daily_review_id": job["id"], "page": row["page"]})
    if cursor is not None:
        review.set_state(store, "chat_cursor", cursor)
    store.db.execute("DELETE FROM daily_review_pages WHERE review_id=? AND seen=1", (snapshot,))
    if count > seen:
        # Claim the remaining frozen pages in the same commit as the acknowledged
        # source hashes, chat cursor and parent receipt. A restart can resume here.
        continuation = str(uuid.uuid5(uuid.NAMESPACE_URL, job["id"] + ":continue"))
        payload["snapshot_id"] = snapshot
        payload.pop("resume_after", None)
        payload.pop("retry_after", None)
        payload.pop("retry_of", None)
        payload["continuation_of"] = job["id"]
        if cursor is not None:
            payload["chat_cursor"] = cursor
        store.db.execute("INSERT INTO memory_reviews(id,kind,input) VALUES(?,'dream',?)",
                         (continuation, canonical(payload)))
    return cursor
