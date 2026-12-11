import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'Apps/MacApp/Context'), str(ROOT/'Apps/MacApp/Runtime')]
from context_store import ContextStore, Conflict, digest
from context_server import ContextService
import memory_review as review


class MemoryReviewTests(unittest.TestCase):
    def test_transcript_guidance_reaches_all_dream_inputs(self):
        import daily_review
        import transcript_ingestion

        daily_job, _ = review.enqueue_manual_dream(self.store, self.data, now=100)
        self.store.db.execute("UPDATE memory_reviews SET first_attempt=100 WHERE id=?", (daily_job["id"],))
        prompts = {
            "daily and manual": daily_review.prompt(self.store, daily_job),
            "deep review": review.prompt({"kind": "dream", "input": "{}"}),
            "chat review": review.prompt({"kind": "chat", "input": "{}"}),
            "transcript batch": transcript_ingestion.prompt({"source_id": "fixture", "source_revision": "1"}),
        }
        for route, prompt in prompts.items():
            with self.subTest(route=route):
                self.assertIn(review.TRANSCRIPT_GUIDANCE, prompt)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        for name in ['hermes/memories', 'runtime']: (self.data/name).mkdir(parents=True)
        (self.data/'runtime/engine.json').write_text('{"engine":"hermes","proactive_mode":"auto"}\n')
        self.store = ContextStore(self.data/'context'); self.addCleanup(self.store.close)
        self.chat = sqlite3.connect(self.data/'runtime/conversation.sqlite'); self.addCleanup(self.chat.close)
        self.chat.executescript('CREATE TABLE messages(seq INTEGER PRIMARY KEY,role TEXT,content TEXT,created_at REAL,operation_id TEXT); CREATE TABLE inputs(operation_id TEXT,intent TEXT,delivery_state TEXT);')
        self.native = sqlite3.connect(self.data/'hermes/state.db'); self.addCleanup(self.native.close)
        self.native.executescript('CREATE TABLE messages(session_id TEXT,role TEXT,tool_name TEXT,content TEXT); CREATE TABLE session_admissions(target_session_id TEXT,status TEXT);')

    def message(self, seq, text, at=100, role='user', operation=None):
        self.chat.execute('INSERT INTO messages VALUES(?,?,?,?,?)',(seq,role,text,at,operation)); self.chat.commit()

    def write(self, session, success=True):
        self.native.execute('INSERT INTO messages VALUES(?,?,?,?)',(session,'tool','memory',json.dumps({'success':success})));self.native.commit()

    def source(self, text='有价值的讨论'):
        source = dict(library_id=str(uuid.uuid4()),session_id=str(uuid.uuid4()),device_id=str(uuid.uuid4()),generation=0,version=1,deleted=False,recorded_at=100,spans=[dict(id=str(uuid.uuid4()),text=text,recorded_at=100)],text_sha256=digest(text))
        return self.store.sync_source(source)

    def test_short_work_sessions_still_trigger_chat_after_quiet_period(self):
        self.message(1,'请记住，我喜欢先结论后说明。',at=100)
        self.assertFalse(review.chat_idle(self.data,699));self.assertTrue(review.chat_idle(self.data,700))
        job=review.next_review(self.store,self.data,160)
        self.assertEqual('dream', job['kind'])
        evidence = self.store.db.execute("SELECT evidence FROM daily_review_pages WHERE review_id=?", (job['id'],)).fetchone()
        self.assertEqual([2, 0], json.loads(evidence[0])['cursor'])
        self.native.execute("INSERT INTO session_admissions VALUES('momo-work-live','queued')");self.native.commit()
        self.assertTrue(review.chat_idle(self.data,800), 'A retired engine cannot hold active admission')

    def test_long_unicode_chat_drains_exactly_and_restart_retains_cursor(self):
        text='偏好与背景' * 14000;self.message(1,text)
        recovered=[]
        while batch:=review.chat_batch(self.store,self.data):
            self.assertLessEqual(len(json.dumps(batch['messages'],ensure_ascii=False,separators=(',',':')).encode()),review.MAX_BYTES)
            recovered.extend(p['text'] for p in batch['messages'])
            job=review.enqueue(self.store,'chat',batch)
            review.finish(self.store,job,{'outcome':'no_change'},self.data/'hermes')
        self.assertEqual(text,''.join(recovered))
        other=ContextStore(self.data/'context')
        try:self.assertIsNone(review.chat_batch(other,self.data))
        finally:other.close()

    def test_rejected_steer_never_enters_memory_evidence(self):
        self.message(1,'not applied',operation='steer')
        self.chat.execute("INSERT INTO inputs VALUES('steer','steer','not_applied')");self.chat.commit()
        self.message(2,'real user preference')
        self.assertEqual([2],[p['seq'] for p in review.chat_batch(self.store,self.data)['messages']])

    def test_completion_claim_requires_native_write_and_explicit_noop_receipt(self):
        payload=json.dumps({'memory_review':{'outcome':'updated','reason':'已保存'}})
        with self.assertRaises(Conflict):review.outcome(self.data/'hermes','session',payload)
        self.write('other')
        with self.assertRaises(Conflict):review.outcome(self.data/'hermes','session',payload)
        self.write('session')
        self.assertEqual(1,review.outcome(self.data/'hermes','session',payload)['native_writes'])
        with self.assertRaises(Conflict):review.outcome(self.data/'hermes','session','已完成。')
        noop=json.dumps({'memory_review':{'outcome':'no_change','reason':'本批为噪声'}})
        self.assertEqual('no_change',review.outcome(self.data/'hermes','noise',noop)['outcome'])
        self.write('noise',False)
        with self.assertRaises(Conflict):review.outcome(self.data/'hermes','noise',noop)
        self.write('noise',True)
        self.assertEqual('updated',review.outcome(self.data/'hermes','noise',payload)['outcome'])

    def test_dream_is_change_driven_cooldown_and_restart_safe(self):
        self.assertIsNone(review.next_review(self.store,self.data,100))
        review.set_state(self.store,'chat_cursor',[2,0])
        job=review.next_review(self.store,self.data,100)
        self.assertEqual('dream',job['kind'])
        with patch.object(review.time,'time',return_value=100):review.finish(self.store,job,{'outcome':'no_change'},self.data/'hermes')
        self.assertIsNone(review.next_review(self.store,self.data,100+review.DREAM_INTERVAL))
        (self.data/'hermes/memories/USER.md').write_text('新增偏好')
        self.assertIsNone(review.next_review(self.store,self.data,101))
        self.assertEqual('dream',review.next_review(self.store,self.data,100+review.DREAM_INTERVAL)['kind'])

    def test_dream_does_not_acknowledge_sources_arriving_during_its_run(self):
        review.set_state(self.store,'chat_cursor',[2,0])
        job=review.next_review(self.store,self.data,100)
        self.source('during Dream')
        with patch.object(review.time,'time',return_value=100):review.finish(self.store,job,{'outcome':'no_change'},self.data/'hermes')
        next_job=review.next_review(self.store,self.data,100+review.DREAM_INTERVAL)
        self.assertEqual('dream',next_job['kind']);self.assertNotEqual(job['id'],next_job['id'])

    def test_terminal_retry_is_bounded_and_dream_does_not_replay_exhausted_job(self):
        review.set_state(self.store,'chat_cursor',[2,0])
        job=review.next_review(self.store,self.data,100)
        now = 100
        for attempt, delay in enumerate((300, 900), start=1):
            with patch.object(review.time, "time", return_value=now):
                self.assertTrue(review.retry_completed(self.store,'memory_reviews',job,'provider failed'))
            now += delay
            self.assertIsNone(review.next_review(self.store, self.data, now - 1))
            job=review.next_review(self.store,self.data,now)
            self.assertEqual(attempt,job['attempt'])
        self.assertFalse(review.retry_completed(self.store,'memory_reviews',job,'invalid receipt'))
        self.store.db.execute("UPDATE memory_reviews SET state='needs_review' WHERE id=?",(job['id'],))
        self.assertIsNone(review.next_review(self.store,self.data,100))

    def test_daily_dream_does_not_reingest_its_own_notes_or_briefing(self):
        review.set_state(self.store, "chat_cursor", [1, 0])
        job = review.next_review(self.store, self.data, 1000)
        for i in range(10):
            (self.data / f"hermes/memories/project-{i}.md").write_text(f"# project {i}")
        (self.data / "hermes/memories/BRIEFING.md").write_text("# 2026-11-11 日报")
        with patch.object(review.time, "time", return_value=1000):
            review.finish(self.store, job, {"outcome": "updated", "native_writes": 11}, self.data / "hermes")
        self.assertIsNone(review.next_review(self.store, self.data, 1000 + 2 * review.DREAM_INTERVAL))
        self.message(2, "这条需要纠正", operation="real-turn")
        self.assertEqual([2], [m["seq"] for m in review.chat_batch(self.store, self.data)["messages"]])

    def test_daily_run_consolidates_all_pages_and_keeps_new_arrivals_for_tomorrow(self):
        import daily_review
        from superagent_gateway import SuperAgentGateway
        from unittest.mock import Mock
        self.source("示例记录" * 45000)
        for i in range(5):
            self.source(f"另一场录音 {i}")
        self.message(1, "chat evidence")
        review.set_state(self.store, "v2_migrated", True)
        admissions = []
        start = 100000
        def wake(now):
            service = ContextService.__new__(ContextService)
            service.data, service.directory, service.next_dispatch = self.data, self.data / "context", 0
            service.stopped = Mock()
            service.stopped.wait.side_effect = [False, True]
            service.advance_job = Mock(side_effect=AssertionError("separate transcript run"))
            def admit(_, row):
                admissions.append(row)
                self.store.db.execute("UPDATE memory_reviews SET state='running', first_attempt=? WHERE id=?", (now, row["id"]))
            service.advance_review = admit
            with patch("context_server.time.time", return_value=now):
                service.dispatch()

        wake(start)
        job = admissions[0]
        self.assertEqual("dream", job["kind"])
        gateway = SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data = self.data
        pages = []
        sources = set()
        while True:
            job = admissions[-1]
            _, _, call = gateway._build_memory_review_session("momo-review-" + job["id"])
            item = json.loads(daily_review.prompt(self.store, job).split("DAILY_EVIDENCE=")[-1])
            if not pages:
                self.assertEqual(item["evidence"]["messages"][0]["text"], "chat evidence")
                # Large recording condenses into 1 autonomous_source_digest page (+ 1 chat + 5 short recordings = 7 pages, 2 batches).
                self.assertEqual(item["total_pages"], 7)
                self.source("later arrival")
                self.message(2, "later chat")
            first = item["page"]
            while True:
                pages.append(item["page"])
                if "source_id" in item["evidence"]:
                    sources.add(item["evidence"]["source_id"])
                if item["next_page"] is None:
                    break
                item = json.loads(call("read_daily_evidence", {"review_id": job["id"], "page": item["next_page"],
                                                              "completed_page": item["page"]}))
            self.assertLessEqual(item["page"] - first + 1, daily_review.PAGES_PER_RUN)
            receipt = {"outcome": "no_change"}
            with patch.object(review.time, "time", return_value=start):
                review.finish(self.store, job, receipt, self.data / "hermes")
            if not receipt["pages_remaining"]:
                break
            wake(start)
        self.assertEqual(pages, list(range(1, item["total_pages"] + 1)))
        self.assertEqual(len(sources), 6)
        self.assertGreater(len(admissions), 1)
        completed_batches = len(admissions)
        self.assertEqual(review.state(self.store, "chat_cursor"), [2, 0])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM jobs WHERE state='pending'").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM daily_review_pages").fetchone()[0], 0)
        for minutes in (1, 60, 120, 720, 1439):
            wake(start + 60 * minutes)
        self.assertEqual(len(admissions), completed_batches)
        wake(start + 86400)
        self.assertEqual(len(admissions), completed_batches + 1)

    def test_daily_partial_review_preserves_unread_pages(self):
        import daily_review
        self.message(1, "checked")
        self.source("待处理的录音")
        job = review.next_review(self.store, self.data, 10000)
        self.store.db.execute("UPDATE memory_reviews SET state='running',first_attempt=10000 WHERE id=?", (job["id"],))
        daily_review.prompt(self.store, job)
        review.finish(self.store, job, {"outcome": "no_change"}, self.data/"hermes")
        self.assertEqual(review.state(self.store, "chat_cursor"), [2, 0])
        self.assertEqual(self.store.db.execute("SELECT state FROM jobs").fetchone()[0], "pending")
        next_job = review.next_review(self.store, self.data, 10001)
        self.assertEqual(job["id"], json.loads(next_job["input"])["continuation_of"])
        self.store.db.execute("UPDATE memory_reviews SET first_attempt=10001 WHERE id=?", (next_job["id"],))
        self.assertEqual(2, json.loads(daily_review.prompt(self.store, next_job).split("DAILY_EVIDENCE=")[-1])["page"])
        review.finish(self.store, next_job, {"outcome": "no_change"}, self.data/"hermes")
        self.assertEqual(self.store.db.execute("SELECT state FROM jobs").fetchone()[0], "done")

    def test_daily_retry_reuses_frozen_pages_and_skips_a_revised_source(self):
        import daily_review
        source = self.source("old recording")
        self.message(1, "first chat")
        job = review.next_review(self.store, self.data, 100)
        self.store.db.execute("UPDATE memory_reviews SET state='running', first_attempt=100 WHERE id=?", (job["id"],))
        daily_review.prompt(self.store, job)
        with patch.object(review.time, "time", return_value=100):
            self.assertTrue(review.retry_completed(self.store, "memory_reviews", job, "gateway restarted"))
        self.assertIsNone(review.next_review(self.store, self.data, 101))
        retry = review.next_review(self.store, self.data, 400)
        self.assertEqual(retry["attempt"], 1)
        self.store.db.execute("UPDATE memory_reviews SET state='running', first_attempt=400 WHERE id=?", (retry["id"],))
        daily_review.prompt(self.store, retry)
        payload = json.loads(self.store.source(source["source_id"])["payload"])
        payload["version"] += 1
        payload["spans"][0]["text"] = "revised recording"
        payload["text_sha256"] = digest("revised recording")
        self.store.sync_source(payload)
        self.assertEqual(daily_review.read_page(self.store, retry["id"], 2)["evidence"], {"superseded": True})
        review.finish(self.store, retry, {"outcome": "no_change"}, self.data/"hermes")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM jobs WHERE state='done'").fetchone()[0], 0)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM jobs WHERE state='pending'").fetchone()[0], 1)

    def start_daily_batch(self, job):
        from unittest.mock import Mock
        service = ContextService.__new__(ContextService)
        service.data = self.data
        run = {"run_id": str(uuid.uuid4()), "session_id": "momo-review-" + job["id"], "status": "started"}
        service.request = Mock(side_effect=[
            {"features": {"runs_idempotency": {"durable": True, "supported": True, "retention_seconds": 3600}}},
            run, run,
        ])
        service.advance_review(self.store, job)
        prompt = service.request.call_args_list[1].args[1]["input"]
        row = self.store.db.execute("SELECT * FROM memory_reviews WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual("running", row["state"])
        return row, prompt, json.loads(prompt.split("DAILY_EVIDENCE=")[-1])

    def revise_recording(self, source, *, deleted=False):
        payload = json.loads(self.store.source(source["source_id"])["payload"])
        payload["version"] += 1
        payload["deleted"] = deleted
        if deleted:
            payload.update(spans=[], text_sha256=digest(""))
        return self.store.sync_source(payload)

    def test_skip_replaced_and_deleted_pages_before_admission_and_retry_with_gaps(self):
        import daily_review
        self.message(1, "chat")
        recordings = [self.source(f"recording {i}") for i in range(6)]
        job = review.next_review(self.store, self.data, 100)
        for i in (0, 2, 4):
            self.revise_recording(recordings[i], deleted=(i == 2))
        job, prompt, page = self.start_daily_batch(job)
        self.assertIn(review.DREAM_INSTRUCTION, prompt)
        self.assertEqual((1, 3, 7), (page["page"], page["next_page"], page["batch_end"]))
        with self.assertRaises(ValueError):
            daily_review.read_page(self.store, job["id"], 5)
        daily_review.read_page(self.store, job["id"], 3)
        with self.assertRaises(ValueError):
            daily_review.read_page(self.store, job["id"], 5, completed_page=3)
        daily_review.read_page(self.store, job["id"], 3, completed_page=1)
        self.assertTrue(review.retry_completed(self.store, "memory_reviews", job, "interrupted"))
        # Page 3 was delivered without a checkpoint and becomes stale before the retry.
        self.revise_recording(recordings[1])
        retry = self.store.db.execute("SELECT * FROM memory_reviews WHERE state='pending'").fetchone()
        retry, _, page = self.start_daily_batch(retry)
        self.assertEqual((5, 7), (page["page"], page["next_page"]))
        daily_review.read_page(self.store, retry["id"], 7, completed_page=5)
        receipt = {"outcome": "no_change"}
        review.finish(self.store, retry, receipt, self.data / "hermes")
        self.assertEqual((3, 4, 0), (receipt["pages_reviewed"], receipt["pages_skipped"], receipt["pages_remaining"]))
        self.assertEqual([2, 0], review.state(self.store, "chat_cursor"))
        self.assertEqual(3, self.store.db.execute("SELECT count(*) FROM jobs WHERE state='pending'").fetchone()[0])
        self.assertEqual(2, self.store.db.execute("SELECT count(*) FROM jobs WHERE state='done'").fetchone()[0])

    def test_refresh_mac_source_speakers_supersedes_old_job_and_enqueues_current_revision(self):
        import daily_review
        span_id = str(uuid.uuid4())
        text = "Mac speaker relabel test transcript"
        src = self.store.sync_source(dict(
            library_id=str(uuid.uuid4()),
            session_id=str(uuid.uuid4()),
            device_id=str(uuid.uuid4()),
            generation=1,
            version=1,
            deleted=False,
            recorded_at=100,
            transcribed_on_mac=True,
            spans=[dict(id=span_id, text=text, recorded_at=100, speaker="说话人 A")],
            text_sha256=digest(text),
        ))
        old_rev = src["source_revision"]
        # Apply a speaker override and materialize via refresh_mac_source_speakers (which bumps version/revision).
        with self.store.write():
            self.store.db.execute(
                """INSERT INTO span_speaker_overrides(source_id, span_id, speaker, is_owner, reason, updated_at)
                   VALUES(?,?,?,?,?,?)""",
                (src["source_id"], span_id, "Alice", 0, "user bind", 200.0),
            )
        bumped = self.store.refresh_mac_source_speakers([src["source_id"]])
        self.assertEqual(1, bumped)
        current_rev = self.store.source(src["source_id"])["revision"]
        self.assertNotEqual(old_rev, current_rev)
        old_job = self.store.db.execute(
            "SELECT state FROM jobs WHERE source_id=? AND source_revision=?", (src["source_id"], old_rev)
        ).fetchone()
        new_job = self.store.db.execute(
            "SELECT state FROM jobs WHERE source_id=? AND source_revision=?", (src["source_id"], current_rev)
        ).fetchone()
        self.assertEqual("superseded", old_job["state"])
        self.assertEqual("pending", new_job["state"])
        # daily_review.enqueue must succeed without raising Conflict.
        job, created = daily_review.enqueue(self.store, self.data, 300)
        self.assertTrue(created)
        self.assertIsNotNone(job)
        page = self.store.db.execute(
            "SELECT evidence FROM daily_review_pages WHERE review_id=?", (job["id"],)
        ).fetchone()
        self.assertEqual(current_rev, json.loads(page["evidence"])["source_revision"])

    def test_daily_review_enqueue_heals_stale_and_deleted_pending_jobs_without_conflict(self):
        import daily_review
        live = self.source("updated source content")
        deleted_src = self.source("deleted source content")
        # Simulate pre-fix database drift: sources.revision bumped or deleted while unadmitted pending jobs remain stale.
        stale_rev = live["source_revision"]
        bumped_rev = "0:9:" + digest("updated source content") + ":0"
        with self.store.write():
            self.store.db.execute("UPDATE sources SET version=9, revision=? WHERE id=?", (bumped_rev, live["source_id"]))
            self.store.db.execute("UPDATE sources SET deleted=1 WHERE id=?", (deleted_src["source_id"],))
        job, created = daily_review.enqueue(self.store, self.data, 300)
        self.assertTrue(created)
        self.assertIsNotNone(job)
        stale_row = self.store.db.execute(
            "SELECT state FROM jobs WHERE source_id=? AND source_revision=?", (live["source_id"], stale_rev)
        ).fetchone()
        del_row = self.store.db.execute(
            "SELECT state FROM jobs WHERE source_id=?", (deleted_src["source_id"],)
        ).fetchone()
        healed_row = self.store.db.execute(
            "SELECT state FROM jobs WHERE source_id=? AND source_revision=?", (live["source_id"], bumped_rev)
        ).fetchone()
        self.assertEqual("superseded", stale_row["state"])
        self.assertEqual("superseded", del_row["state"])
        self.assertEqual("pending", healed_row["state"])
        pages = self.store.db.execute(
            "SELECT evidence FROM daily_review_pages WHERE review_id=?", (job["id"],)
        ).fetchall()
        self.assertEqual(1, len(pages))
        self.assertEqual(bumped_rev, json.loads(pages[0]["evidence"])["source_revision"])

    def test_skip_receipt_count_belongs_to_one_batch_and_all_stale_tail_still_runs_final(self):
        import daily_review
        recordings = [self.source(f"recording {i}") for i in range(7)]
        job = review.next_review(self.store, self.data, 100)
        self.revise_recording(recordings[2])
        job, prompt, page = self.start_daily_batch(job)
        self.assertNotIn(review.DREAM_INSTRUCTION, prompt)
        self.assertEqual(5, page["batch_end"])
        while page["next_page"]:
            page = daily_review.read_page(self.store, job["id"], page["next_page"], completed_page=page["page"])
        receipt = {"outcome": "no_change"}
        review.finish(self.store, job, receipt, self.data / "hermes")
        self.assertEqual((4, 1, 2), (receipt["pages_reviewed"], receipt["pages_skipped"], receipt["pages_remaining"]))
        self.revise_recording(recordings[5])
        self.revise_recording(recordings[6], deleted=True)
        following = review.next_review(self.store, self.data, 101)
        following, prompt, page = self.start_daily_batch(following)
        self.assertEqual(7, page["total_pages"])
        self.assertIsNone(page["next_page"])
        self.assertFalse(page["has_more_batches"])
        self.assertNotIn("evidence", page)
        self.assertIn(review.DREAM_INSTRUCTION, prompt)
        receipt = {"outcome": "no_change"}
        review.finish(self.store, following, receipt, self.data / "hermes")
        self.assertEqual((0, 2, 0), (receipt["pages_reviewed"], receipt["pages_skipped"], receipt["pages_remaining"]))
        self.assertIsNotNone(review.state(self.store, "dream"))

    def test_retry_preserves_acknowledged_chat_when_all_unconfirmed_pages_become_stale(self):
        import daily_review
        self.message(1, "confirmed chat")
        source = self.source()
        job = review.next_review(self.store, self.data, 100)
        job, _, _ = self.start_daily_batch(job)
        daily_review.read_page(self.store, job["id"], 2, completed_page=1)
        self.assertTrue(review.retry_completed(self.store, "memory_reviews", job, "interrupted"))
        self.revise_recording(source)
        retry = self.store.db.execute("SELECT * FROM memory_reviews WHERE state='pending'").fetchone()
        retry, prompt, page = self.start_daily_batch(retry)
        self.assertNotIn("evidence", page)
        self.assertIn(review.DREAM_INSTRUCTION, prompt)
        receipt = {"outcome": "no_change"}
        review.finish(self.store, retry, receipt, self.data / "hermes")
        self.assertEqual((1, 1), (receipt["pages_reviewed"], receipt["pages_skipped"]))
        self.assertEqual([2, 0], review.state(self.store, "chat_cursor"))

    def test_upgraded_383_page_retry_restarts_at_checkpoint_and_drains_one_snapshot(self):
        import daily_review
        from superagent_gateway import SuperAgentGateway

        self.message(1, "fixture")
        now = 10000
        original = review.next_review(self.store, self.data, now)
        retry_id = str(uuid.uuid5(uuid.NAMESPACE_URL, original["id"] + ":retry"))
        home = self.data / "hermes"
        gateway = SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data = self.data

        def tools_for(row):
            return gateway._build_memory_review_session("momo-review-" + row["id"])[2]

        def admit(row):
            self.store.db.execute("UPDATE memory_reviews SET state='running',first_attempt=? WHERE id=?", (now, row["id"]))
            prompt = daily_review.prompt(self.store, row)
            return prompt, json.loads(prompt.split("DAILY_EVIDENCE=")[-1])

        def append(call):
            return json.loads(call("notebook", {"action": "write", "path": "projects/recovery.md",
                                                "mode": "append", "content": "Persist before the stream stalls."}))

        self.assertTrue(append(tools_for(original))["changed"])
        # Reproduce the old retry layout, including an existing write and no retry_of or retry_after.
        with self.store.write():
            self.store.db.execute("UPDATE memory_reviews SET state='retrying',first_attempt=? WHERE id=?", (now, original["id"]))
            self.store.db.execute("INSERT INTO memory_reviews(id,kind,input,attempt) VALUES(?,'dream',?,1)",
                                  (retry_id, original["input"]))
            self.store.db.execute("DELETE FROM daily_review_pages")
            self.store.db.executemany("INSERT INTO daily_review_pages(review_id,page,evidence) VALUES(?,?,?)", (
                (retry_id, n, json.dumps({"cursor": [n+1, 0], "messages": [{"text": "x" * 31000}]}))
                for n in range(1, 384)))

        retry = review.next_review(self.store, self.data, now)
        self.assertEqual(retry_id, retry["id"])
        prompt, item = admit(retry)
        self.assertIn("projects/recovery.md", prompt)
        self.assertEqual((1, 383), (item["page"], item["total_pages"]))
        call = tools_for(retry)
        self.assertFalse(append(call)["changed"])
        # A failed write cannot advance the durable checkpoint even if a page was fetched.
        call("notebook", {"action": "write", "path": "projects/empty.md", "content": ""})
        with self.assertRaises(review.InvalidReviewReceipt):
            daily_review.read_page(self.store, retry_id, 2, completed_page=1)
        self.assertFalse(append(call)["changed"])
        self.assertEqual(2, daily_review.read_page(self.store, retry_id, 2, completed_page=1)["page"])
        self.assertTrue(json.loads(call("notebook", {"action": "write", "path": "projects/second.md",
                                                     "content": "# Second"}))["changed"])
        with patch.object(review.time, "time", return_value=now):
            self.assertTrue(review.retry_completed(self.store, "memory_reviews", retry, "stream stalled"))
        with self.assertRaises(Conflict):
            daily_review.read_page(self.store, retry_id, 3)
        self.assertIsNone(review.next_review(self.store, self.data, now + 899))
        now += 900
        job = review.next_review(self.store, self.data, now)
        prompt, item = admit(job)
        self.assertEqual(2, item["page"])
        self.assertIn("projects/second.md", prompt)
        self.assertIn("projects/recovery.md", prompt)
        with self.assertRaises(ValueError):
            daily_review.read_page(self.store, job["id"], 5)
        seen = [1]
        batch_count = 0
        while True:
            batch_count += 1
            while True:
                seen.append(item["page"])
                if item["next_page"] is None:
                    break
                item = daily_review.read_page(self.store, job["id"], item["next_page"], completed_page=item["page"])
            receipt = {"outcome": "no_change", "native_writes": 0}
            with patch.object(review.time, "time", return_value=now):
                review.finish(self.store, job, receipt, home)
                review.finish(self.store, job, receipt, home)
            if batch_count == 1:
                self.assertEqual(("updated", 2, 2), (receipt["outcome"], receipt["native_writes"], receipt["recovered_writes"]))
            if not receipt["pages_remaining"]:
                break
            self.assertIsNone(review.state(self.store, "dream"))
            job = review.next_review(self.store, self.data, now)
            _, item = admit(job)
        self.assertEqual(list(range(1, 384)), seen)
        self.assertEqual(96, batch_count)
        self.assertEqual([384, 0], review.state(self.store, "chat_cursor"))
        self.assertIsNone(review.next_review(self.store, self.data, now + review.DREAM_INTERVAL))
        saved = (home / "memories/projects/recovery.md").read_text()
        self.assertEqual(1, saved.count("Persist before the stream stalls."))

    def test_stale_running_review_waits_for_a_terminal_failure_before_retry(self):
        self.message(1, "fixture")
        job = review.next_review(self.store, self.data, 1)
        self.store.db.execute("UPDATE memory_reviews SET state='running',first_attempt=1,run_id='r' WHERE id=?", (job["id"],))
        job = self.store.db.execute("SELECT * FROM memory_reviews WHERE id=?", (job["id"],)).fetchone()
        service = ContextService.__new__(ContextService)
        service.data = self.data
        snapshot = {"session_id": "momo-review-" + job["id"], "run_id": "r", "status": "started", "updated_at": 1}
        service.request = lambda *_: snapshot
        with patch.object(review.time, "time", return_value=10000):
            service.advance_review(self.store, job)
            self.assertEqual(["running"], [r[0] for r in self.store.db.execute("SELECT state FROM memory_reviews")])
            snapshot.update(status="failed", error="stream stalled")
            service.advance_review(self.store, job)
        self.assertIsNotNone(review.next_review(self.store, self.data, 10300))

    @staticmethod
    def _mock_openai_client(create_mock):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        client = MagicMock()
        client.__enter__.return_value = client
        client.__exit__.return_value = False
        client.chat.completions.create = create_mock
        return client

    @staticmethod
    def _mock_openai_reply(content=None, tool_calls=None):
        from types import SimpleNamespace

        tc_objs = [
            SimpleNamespace(
                id=tc["id"],
                function=SimpleNamespace(name=tc["function"]["name"], arguments=tc["function"]["arguments"]),
            )
            for tc in (tool_calls or [])
        ]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tc_objs))])

    @staticmethod
    def _mock_custom_llm():
        return {"dsh_provider": "custom", "model_id": "mock", "base_url": "http://127.0.0.1:9", "env": {"MOMO_LLM_API_KEY": "k"}}

    def test_repeated_noop_writes_do_not_keep_dream_alive(self):
        from superagent_gateway import RepeatedToolRead, SuperAgentGateway
        from unittest.mock import Mock
        gateway = SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data = self.data
        write = {"id": "repeat", "function": {"name": "notebook", "arguments": json.dumps({
            "action": "write", "path": "projects/repeated.md", "content": "# Repeated"})}}
        model = Mock(return_value=self._mock_openai_reply(tool_calls=[write]))
        with patch("superagent_gateway.resolve_superagent_llm", return_value=self._mock_custom_llm()), \
             patch("openai.OpenAI", return_value=self._mock_openai_client(model)):
            with self.assertRaises(RepeatedToolRead):
                gateway._call_configured_llm_memory_review("momo-review-repeat", "review")
            self.assertEqual(4, model.call_count)
        self.assertEqual(1, review.successful_writes(self.data / "hermes", "momo-review-repeat"))

    def test_daily_write_needs_a_separate_completion_receipt(self):
        import daily_review
        from superagent_gateway import SuperAgentGateway
        from unittest.mock import Mock
        self.message(1, "fixture")
        job = review.next_review(self.store, self.data, 1)
        self.store.db.execute("UPDATE memory_reviews SET first_attempt=1 WHERE id=?", (job["id"],))
        prompt = daily_review.prompt(self.store, job)
        gateway = SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data = self.data
        session = "momo-review-" + job["id"]
        write = {"id": "write", "function": {"name": "notebook", "arguments": json.dumps({
            "action": "write", "path": "projects/unfinished.md", "content": "# Started"})}}
        replies = [
            self._mock_openai_reply(tool_calls=[write]),
            self._mock_openai_reply(content=""),
            self._mock_openai_reply(content=""),
        ]
        model = Mock(side_effect=replies)
        with patch("superagent_gateway.resolve_superagent_llm", return_value=self._mock_custom_llm()), \
             patch("openai.OpenAI", return_value=self._mock_openai_client(model)):
            with self.assertRaises(review.InvalidReviewReceipt):
                gateway._call_configured_llm_memory_review(session, prompt)
        self.assertEqual(1, review.successful_writes(self.data / "hermes", session))
        self.assertIsNone(review.state(self.store, "chat_cursor"))

    def test_openai_tool_loop_preserves_gemini_extra_content_thought_signature(self):
        from types import SimpleNamespace
        from superagent_gateway import SuperAgentGateway
        gateway = SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data = self.data
        signed_call = SimpleNamespace(
            id="call_gem_1",
            function=SimpleNamespace(
                name="notebook",
                arguments=json.dumps({"action": "list"}),
            ),
            extra_content={"google": {"thought_signature": "VGhvdWdodFNpZw=="}},
        )
        seen_messages = []
        replies = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[signed_call]))]),
            self._mock_openai_reply(content=json.dumps({"memory_review": {"outcome": "no_change", "reason": "nothing new"}})),
        ]
        def fake_create(**kwargs):
            seen_messages.append(json.loads(json.dumps(kwargs["messages"])))
            return replies[len(seen_messages) - 1]
        with patch("superagent_gateway.resolve_superagent_llm", return_value=self._mock_custom_llm()), \
             patch("openai.OpenAI", return_value=self._mock_openai_client(fake_create)):
            gateway._call_configured_llm_memory_review("momo-review-sig", "review")
        self.assertEqual(len(seen_messages), 2)
        replayed_assistant = next(m for m in seen_messages[1] if m["role"] == "assistant")
        self.assertEqual(
            replayed_assistant["tool_calls"][0]["extra_content"],
            {"google": {"thought_signature": "VGhvdWdodFNpZw=="}},
        )

    def test_batch_rollback_retains_original_evidence_and_cursor(self):
        import daily_review
        self.message(1, "fixture")
        self.source("unread")
        job = review.next_review(self.store, self.data, 100)
        self.store.db.execute("UPDATE memory_reviews SET first_attempt=100 WHERE id=?", (job["id"],))
        daily_review.prompt(self.store, job)
        self.store.db.execute("""CREATE TEMP TRIGGER interrupt BEFORE INSERT ON memory_reviews
            BEGIN SELECT RAISE(ABORT,'simulated interruption'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            review.finish(self.store, job, {"outcome": "no_change"}, self.data / "hermes")
        self.assertIsNone(review.state(self.store, "chat_cursor"))
        self.assertEqual(2, self.store.db.execute("SELECT COUNT(*) FROM daily_review_pages").fetchone()[0])
        self.store.db.execute("DROP TRIGGER interrupt")
        review.finish(self.store, job, {"outcome": "no_change"}, self.data / "hermes")
        self.assertEqual([2, 0], review.state(self.store, "chat_cursor"))
        self.assertIsNotNone(review.next_review(self.store, self.data, 101))

    def test_repeated_recording_page_stops_but_twenty_distinct_pages_complete(self):
        from superagent_gateway import RepeatedToolRead, SuperAgentGateway
        from unittest.mock import Mock
        gateway = SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data = self.data
        session = "momo-review-pagination"
        source_id = self.source("示例转录" * 100)["source_id"]

        def page(i, offset):
            fn = {"name": "read_recording", "arguments": json.dumps({"source_id": source_id, "limit": 5, "offset": offset})}
            return self._mock_openai_reply(tool_calls=[{"id": str(i), "function": fn}])

        receipt = json.dumps({"memory_review": {"outcome": "no_change", "reason": "已核对各页"}})
        finish = self._mock_openai_reply(content=receipt)
        with patch("superagent_gateway.resolve_superagent_llm", return_value=self._mock_custom_llm()):
            model = Mock(side_effect=[page(i, 0) for i in range(14)])
            with patch("openai.OpenAI", return_value=self._mock_openai_client(model)):
                with self.assertRaises(RepeatedToolRead):
                    gateway._call_configured_llm_memory_review(session, "review")
                self.assertEqual(model.call_count, 3)
            progress = Mock()
            model = Mock(side_effect=[page(i, i*5) for i in range(20)] + [finish])
            with patch("openai.OpenAI", return_value=self._mock_openai_client(model)):
                output = gateway._call_configured_llm_memory_review(session, "review", heartbeat=progress)
                self.assertEqual(review.outcome(self.data / "hermes", session, output)["outcome"], "no_change")
                self.assertEqual(model.call_count, 21)
                self.assertEqual(progress.call_count, 41)
        self.assertFalse(ContextService.review_timed_out({"first_attempt": 10, "replay_before": 400}, {"updated_at": 3999}, 4000))

    def test_unverified_update_can_finish_its_write_in_the_same_run(self):
        from superagent_gateway import SuperAgentGateway
        from unittest.mock import Mock
        gateway = SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data = self.data
        session = "momo-review-correct-update"
        updated = json.dumps({"memory_review": {"outcome": "updated", "reason": "已整理笔记"}})
        write = {"id": "write", "function": {"name": "notebook", "arguments": json.dumps({
            "action": "write", "path": "projects/receipt.md", "content": "# 已核对",
        })}}
        def completion(*, messages, **kwargs):
            if messages[-1]["role"] == "tool":
                self.assertTrue(json.loads(messages[-1]["content"])["success"])
                return self._mock_openai_reply(content=updated)
            if len(messages) == 2:
                return self._mock_openai_reply(content=updated)
            self.assertEqual(messages[-2]["content"], updated)
            self.assertIn("without a successful native write", messages[-1]["content"])
            return self._mock_openai_reply(tool_calls=[write])
        with patch("superagent_gateway.resolve_superagent_llm", return_value=self._mock_custom_llm()):
            model = Mock(side_effect=completion)
            with patch("openai.OpenAI", return_value=self._mock_openai_client(model)):
                output = gateway._call_configured_llm_memory_review(session, "review")
                self.assertEqual(model.call_count, 3)
                self.assertEqual(review.outcome(self.data/"hermes", session, output)["native_writes"], 1)
            model = Mock(return_value=self._mock_openai_reply(content=updated))
            with patch("openai.OpenAI", return_value=self._mock_openai_client(model)):
                with self.assertRaises(review.InvalidReviewReceipt):
                    gateway._call_configured_llm_memory_review("momo-review-no-write", "review")
                self.assertEqual(model.call_count, 2)
        job, _ = review.enqueue_manual_dream(self.store, self.data)
        with self.assertRaises(Conflict):
            review.handle_failed_run(self.store, "memory_reviews", job, {"error": review.InvalidReviewReceipt.code})
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM memory_reviews").fetchone()[0], 1)

    def test_stalled_or_unverified_batch_keeps_evidence_and_creates_no_retry(self):
        self.source()
        service = ContextService.__new__(ContextService)
        service.data = self.data
        for table, advance, prefix, status in (
            ("jobs", service.advance_job, "momo-transcript-", "failed"),
            ("memory_reviews", service.advance_review, "momo-review-", "completed"),
        ):
            if table == "memory_reviews":
                review.enqueue_manual_dream(self.store, self.data)
            self.store.db.execute(f"UPDATE {table} SET state='running', run_id='r'")
            job = self.store.db.execute(f"SELECT * FROM {table}").fetchone()
            service.request = lambda *_: {
                "run_id": "r", "session_id": prefix + job["id"], "status": status, "error": review.STALLED_REVIEW,
                "output": json.dumps({"memory_review": {"outcome": "updated", "reason": "已写入"}}),
            }
            advance(self.store, job)
            self.assertEqual(["needs_review"], [r[0] for r in self.store.db.execute(f"SELECT state FROM {table}")])
        self.assertIsNone(review.state(self.store, "dream"))

    def test_held_daily_and_transcript_poll_once_then_resume_from_checkpoint(self):
        import daily_review
        from provider_notice import clear_verified_provider, record_provider_issue
        from unittest.mock import Mock
        (self.data / "hermes/config.yaml").write_text('{"model":{"provider":"openai-codex"}}')
        self.message(1, "page one")
        self.source("page two")
        daily, _ = review.enqueue_manual_dream(self.store, self.data)
        daily, _, first = self.start_daily_batch(daily)
        daily_review.read_page(self.store, daily["id"], first["next_page"], completed_page=first["page"])
        transcript = self.store.db.execute("SELECT * FROM jobs LIMIT 1").fetchone()
        self.store.db.execute("UPDATE jobs SET state='running',run_id='transcript' WHERE id=?", (transcript["id"],))
        service = ContextService.__new__(ContextService)
        service.data, service.directory = self.data, self.data / "context"
        service.next_dispatch = service.next_connector_sync = service.next_pulse_dispatch = float("inf")
        service.stopped = Mock()
        service.stopped.wait.side_effect = [False] * 5 + [True]
        sessions = {daily["run_id"]: "momo-review-" + daily["id"], "transcript": "momo-transcript-" + transcript["id"]}
        def receipt(path):
            rid = path.rsplit("/", 1)[1]
            return {"status": "failed", "session_id": sessions[rid], "run_id": rid, "provider_issue": "quota", "updated_at": 42}
        service.request = Mock(side_effect=receipt)
        record_provider_issue(self.data, "usage_limit_reached", provider="codex")
        service.dispatch()
        self.assertEqual(service.request.call_count, 2)
        status = review.status(self.store, provider_blocked=True)
        self.assertEqual((status["running"], status["pending"]), (False, 0))
        for table in ("jobs", "memory_reviews"):
            self.assertEqual(self.store.db.execute(f"SELECT state FROM {table} LIMIT 1").fetchone()[0], "waiting_provider")
        clear_verified_provider(self.data, "codex")
        parked = self.store.db.execute("SELECT * FROM memory_reviews WHERE id=?", (daily["id"],)).fetchone()
        service.advance_review(self.store, parked)
        service.advance_review(self.store, parked)
        child = self.store.db.execute("SELECT * FROM memory_reviews WHERE state='pending'").fetchone()
        self.assertEqual(child["attempt"], daily["attempt"])
        self.assertEqual(self.store.db.execute("SELECT seen FROM daily_review_pages WHERE review_id=? AND page=?",
                                              (daily["id"], first["next_page"])).fetchone()[0], 0)
        _, _, resumed = self.start_daily_batch(child)
        self.assertEqual(resumed["page"], first["next_page"])

    def test_quota_gate_and_manual_dream_during_cooldown(self):
        from provider_notice import record_provider_issue, clear_provider_notice
        from unittest.mock import Mock
        now = 30000
        (self.data/"hermes/config.yaml").write_text('{"model":{"provider":"openai-codex"}}')
        self.source()
        record_provider_issue(self.data, "insufficient_quota", provider="openai-codex", now=now)
        service = ContextService.__new__(ContextService)
        service.data = self.data
        service.directory = self.data/"context"
        service.next_dispatch = 0
        service.stopped, service.advance_review, service.advance_job = Mock(), Mock(), Mock()
        with patch("context_server.time.time", return_value=now):
            service.stopped.wait.side_effect = [False, True]
            service.dispatch()
            service.advance_review.assert_not_called()
            service.advance_job.assert_not_called()
            auto = review.next_review(self.store, self.data, now)
            manual, created = review.enqueue_manual_dream(self.store, self.data, now)
            self.assertFalse(created)
            self.assertEqual(manual["id"], auto["id"])
            service.stopped.wait.side_effect = [False, True]
            service.dispatch()
            service.advance_review.assert_not_called()
        clear_provider_notice(self.data)
        self.assertTrue(service.background_provider_paused(now))
        self.assertFalse(service.background_provider_paused(now + 86400))
        self.store.db.execute("UPDATE memory_reviews SET state='needs_review', first_attempt=?", (now,))
        self.source("新增")
        self.assertIsNone(review.next_review(self.store, self.data, now + 1800))
        self.assertIsNotNone(review.next_review(self.store, self.data, now + review.DREAM_INTERVAL))

    def test_due_dream_runs_despite_continuous_transcript_backlog(self):
        self.source()
        review.set_state(self.store,'chat_cursor',[2,0])
        review.set_state(self.store,'v2_migrated',True)
        service=ContextService.__new__(ContextService)
        service.data=self.data;service.directory=self.data/'context';service.next_dispatch=0
        from unittest.mock import Mock
        service.stopped=Mock();service.stopped.wait.side_effect=[False,True]
        service.advance_review=Mock();service.advance_job=Mock()
        service.dispatch()
        self.assertEqual('dream',service.advance_review.call_args.args[1]['kind'])
        service.advance_job.assert_not_called()

    def test_legacy_replay_only_once_and_never_resurrects_deleted_memories(self):
        self.source();self.store.db.execute("UPDATE jobs SET state='done'")
        review.recover_empty_legacy(self.store,self.data/'hermes')
        self.assertEqual(1,self.store.db.execute("SELECT count(*) FROM jobs WHERE state='legacy_reviewed'").fetchone()[0])
        self.assertEqual(1,self.store.db.execute("SELECT count(*) FROM jobs WHERE state='pending'").fetchone()[0])
        review.recover_empty_legacy(self.store,self.data/'hermes')
        self.assertEqual(2,self.store.db.execute('SELECT count(*) FROM jobs').fetchone()[0])
        review.set_state(self.store,'v2_migrated',False);self.write('previously-written-and-deleted')
        self.store.db.execute("UPDATE jobs SET state='done'")
        review.recover_empty_legacy(self.store,self.data/'hermes')
        self.assertEqual(0,self.store.db.execute("SELECT count(*) FROM jobs WHERE state='pending'").fetchone()[0])

    def test_lost_admission_uses_same_key_and_completed_run_does_not_fake_success(self):
        self.message(1,'个人偏好')
        job=review.next_review(self.store,self.data,1000)
        service=ContextService.__new__(ContextService);service.data=self.data
        calls=[]
        def request(path,body=None,operation=None):
            calls.append((path,operation))
            if path=='/v1/capabilities':return {'features':{'runs_idempotency':{'durable':True,'supported':True,'retention_seconds':3600}}}
            if path=='/v1/runs':
                if sum(p=='/v1/runs' for p,_ in calls)==1:raise TimeoutError('lost acknowledgement')
                return {'run_id':'same-run'}
            return {'run_id':'same-run','session_id':'momo-review-'+job['id'],'status':'completed','output':'我已经记住了。'}
        service.request=request
        service.advance_review(self.store,job)
        row=self.store.db.execute('SELECT * FROM memory_reviews WHERE id=?',(job['id'],)).fetchone()
        self.assertIsNotNone(row['first_attempt']);self.assertEqual('pending',row['state'])
        service.advance_review(self.store,row)
        self.assertEqual([job['id'],job['id']],[op for p,op in calls if p=='/v1/runs'])
        self.assertEqual(['needs_review'], [r[0] for r in self.store.db.execute('SELECT state FROM memory_reviews')])
        self.assertIsNone(review.state(self.store,'chat_cursor'))

    def test_superagent_engine_dispatches_reviews_and_respects_bridge_chat_activity(self):
        (self.data/'runtime/engine.json').write_text('{"engine":"superagent","proactive_mode":"auto"}\n')
        self.message(1,'记住我每天早上八点开始新的一天。',at=100)
        bridge=sqlite3.connect(self.data/'runtime/superagent_bridge.sqlite');self.addCleanup(bridge.close)
        bridge.executescript("CREATE TABLE chat_runs(run_id TEXT PRIMARY KEY,status TEXT); INSERT INTO chat_runs VALUES('r1','started');")
        self.assertFalse(review.chat_idle(self.data,800))
        bridge.execute("UPDATE chat_runs SET status='completed'");bridge.commit()
        self.assertTrue(review.chat_idle(self.data,800))

        review.set_state(self.store,'v2_migrated',True)
        service=ContextService.__new__(ContextService)
        service.data=self.data;service.directory=self.data/'context';service.next_dispatch=0
        from unittest.mock import Mock
        service.stopped=Mock();service.stopped.wait.side_effect=[False,True]
        service.advance_review=Mock();service.advance_job=Mock()
        service.dispatch()
        self.assertEqual('dream',service.advance_review.call_args.args[1]['kind'])

    def test_superagent_memory_review_session_writes_hermes_memory_and_verifies_receipt(self):
        from superagent_gateway import SuperAgentGateway
        gateway=SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data=self.data
        session='momo-review-sa-1'
        system_prompt,tool_specs,execute_tool=gateway._build_memory_review_session(session)
        self.assertIn('empty',system_prompt)
        self.assertEqual(
            {
                'memory', 'notebook', 'relabel_speakers', 'list_recordings', 'read_recording',
                'search_recordings', 'phone_context', 'session_search', 'read_daily_evidence',
                'search_memory', 'read_memory_evidence', 'list_connector_activity', 'list_people_roster',
            },
            {t['name'] for t in tool_specs},
        )

        payload=json.dumps({'memory_review':{'outcome':'updated','reason':'保存了每日起点偏好'}})
        with self.assertRaises(Conflict):
            review.outcome(self.data/'hermes',session,payload)

        bad_res=json.loads(execute_tool('memory',{'target':'user','action':'patch','old_text':'不存在','content':'新内容'}))
        self.assertFalse(bad_res['success'])
        with self.assertRaises(Conflict):
            review.outcome(self.data/'hermes',session,json.dumps({'memory_review':{'outcome':'no_change','reason':'失败后未重试'}}))

        ok_res=json.loads(execute_tool('memory',{'target':'user','action':'add','content':'偏好每天 08:00 作为日程与转录分日起点。'}))
        self.assertTrue(ok_res['success'])
        verified=review.outcome(self.data/'hermes',session,payload)
        self.assertEqual('updated',verified['outcome'])
        self.assertEqual(1,verified['native_writes'])
        self.assertIn('08:00',(self.data/'hermes/memories/USER.md').read_text(encoding='utf-8'))

    def test_dream_relabels_speakers_and_writes_markdown_notebook(self):
        from superagent_gateway import SuperAgentGateway
        gateway=SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data=self.data
        lib_id=str(uuid.uuid4()); sess_id=str(uuid.uuid4()); dev_id=str(uuid.uuid4())
        sp1=str(uuid.uuid4()); sp2=str(uuid.uuid4())
        t1='[我] 小林，接口清单你下午能发我吗？'
        t2='[说话人 1] 没问题，我四点前整理好发你。'
        full_text=t1+'\n'+t2
        receipt=self.store.sync_source({
            'library_id':lib_id,'session_id':sess_id,'device_id':dev_id,
            'generation':0,'version':1,'deleted':False,'recorded_at':1700000000,
            'spans':[
                {'id':sp1,'text':t1,'recorded_at':1700000000,'is_owner':True},
                {'id':sp2,'text':t2,'recorded_at':1700000010,'is_owner':False},
            ],
            'text_sha256':digest(full_text),
        })
        src_id=receipt['source_id']
        session='momo-review-dream-speaker-1'
        _, _, execute_tool=gateway._build_memory_review_session(session)

        relabel_res=json.loads(execute_tool('relabel_speakers',{
            'source_id':src_id,
            'from_speaker':'说话人 1',
            'target_speaker':'小林',
            'is_owner':False,
            'scope':'cluster',
            'reason':'对话中用户直接称呼对方为小林，对方回应四点前发接口清单',
        }))
        self.assertTrue(relabel_res['success'])
        self.assertFalse(relabel_res['changed'])
        self.assertEqual([], self.store.pending_speaker_relabels())
        from speaker_proposals import decide
        self.store.db.execute('UPDATE speaker_proposals SET delivered=1 WHERE id=?', (relabel_res['proposal_id'],))
        self.assertEqual(1, decide(self.store, relabel_res['proposal_id'], True, 'owner-confirmation')['updated_span_count'])

        read_res=json.loads(execute_tool('read_recording',{'source_id':src_id}))
        spans={s['id']:s for s in read_res['spans']}
        self.assertEqual('小林',spans[sp2]['speaker'])
        self.assertEqual('other',spans[sp2]['speaker_role'])
        self.assertIn('[小林]',spans[sp2]['text'])

        pending=self.store.pending_speaker_relabels()
        self.assertEqual(1,len(pending))
        self.assertEqual('小林',pending[0]['new_speaker'])
        self.store.ack_speaker_relabels([pending[0]['id']])
        self.assertEqual([],self.store.pending_speaker_relabels())

        nb_res=json.loads(execute_tool('notebook',{
            'action':'write',
            'category':'person',
            'slug':'小林',
            'title':'小林',
            'content':'# 小林\n\n- 协作推进接口清单，约定下午四点前同步。',
        }))
        self.assertTrue(nb_res['success'])
        verified=review.outcome(self.data/'hermes',session,json.dumps({'memory_review':{'outcome':'updated','reason':'修正说话人小林并更新人物活页'}}))
        self.assertEqual('updated',verified['outcome'])
        self.assertEqual(1,verified['native_writes'])

    def test_prose_wrapped_receipt_and_wedged_run_timeout_recovery(self):
        from superagent_gateway import SuperAgentGateway
        from momo_memory import MoMoMemory
        mem=MoMoMemory(self.data)
        self.assertTrue((self.data/'memories').is_symlink())

        gateway=SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data=self.data
        session='momo-review-prose-1'
        _, _, execute_tool=gateway._build_memory_review_session(session)
        execute_tool('notebook',{
            'action':'write',
            'category':'project',
            'slug':'overview',
            'title':'在研项目总览',
            'content':'# 在研项目总览\n\n- 项目一：用研平台',
        })
        self.assertTrue((self.data/'hermes/memories/projects/overview.md').is_file())
        execute_tool('notebook',{
            'action':'write',
            'category':'briefing',
            'content':'# 晨间简报 · 2026-11-10\n\n## 今日脉络\n重点推进 Dream 稳定运行，总览见 `projects/overview.md`。\n\n## 卡片：理清日记法边界\n- 纹样：片段关联\n- 语境：承接昨日讨论\n\n请帮我梳理日记法边界。',
        })
        self.assertEqual(0, self.chat.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                         "Writing a Dream draft must not deliver it before morning")

        synthesized=gateway._finalize_memory_review_output(session,'')
        verified=review.outcome(self.data/'hermes',session,synthesized)
        self.assertEqual('updated',verified['outcome'])

        prose_wrapped='我已完成整理：\n```json\n{"memory_review": {"outcome": "updated", "reason": "已更新晨间简报"}}\n```\n祝工作顺利！'
        self.assertEqual('updated',review.outcome(self.data/'hermes',session,prose_wrapped)['outcome'])

        src_id=self.source('卡住的转录批次')['source_id']
        import transcript_ingestion as ti, time as _time
        job=ti.next_job(self.store,_time.time()+1000,True)
        self.store.db.execute("UPDATE jobs SET state='running', run_id='run_orphaned_1', first_attempt=100, replay_before=160 WHERE id=?",(job['id'],))
        self.store.db.commit()
        service=ContextService.__new__(ContextService);service.data=self.data
        service.request=lambda path,*_: {'run_id':'run_orphaned_1','session_id':'momo-transcript-'+job['id'],'status':'started'}
        row=self.store.db.execute('SELECT * FROM jobs WHERE id=?',(job['id'],)).fetchone()
        with patch('context_server.time.time',return_value=600):
            service.advance_job(self.store,row)
        recovered=self.store.db.execute('SELECT * FROM jobs WHERE id=?',(job['id'],)).fetchone()
        self.assertEqual('retrying',recovered['state'])
        pending=self.store.db.execute("SELECT * FROM jobs WHERE source_id=? AND state='pending'",(src_id,)).fetchone()
        self.assertIsNotNone(pending)
        self.assertIsNone(pending['run_id'])
        self.assertEqual(1,pending['attempt'])

    def test_chat_speaker_correction_tools_and_retrospective_passage_invalidation(self):
        import asyncio, transcript_ingestion as ti
        from superagent_gateway import SuperAgentGateway
        gateway=SuperAgentGateway.__new__(SuperAgentGateway)
        gateway.data=self.data
        gateway.dsh_ready=False
        gateway.bridge_secret='secret-123'

        lib_id=str(uuid.uuid4()); sess_id=str(uuid.uuid4()); dev_id=str(uuid.uuid4())
        sp1=str(uuid.uuid4()); sp2=str(uuid.uuid4()); sp3=str(uuid.uuid4())
        t1='[佳辰] 大家好，今天先对齐一下本周排期。'
        t2='[佳辰] 双月 OKR 分三个目标：O1 稳住访谈核心能力，O3 客户合同 SLA 99.5%。'
        t3='[说话人 2] 收到，那我跟进 benchmark 部分。'
        full_text='\n'.join([t1,t2,t3])
        receipt=self.store.sync_source({
            'library_id':lib_id,'session_id':sess_id,'device_id':dev_id,
            'generation':0,'version':1,'deleted':False,'recorded_at':1700000100,
            'spans':[
                {'id':sp1,'text':t1,'recorded_at':1700000100,'speaker':'佳辰','is_owner':False},
                {'id':sp2,'text':t2,'recorded_at':1700000120,'speaker':'佳辰','is_owner':False},
                {'id':sp3,'text':t3,'recorded_at':1700000140,'speaker':'说话人 2','is_owner':False},
            ],
            'text_sha256':digest(full_text),
        })
        src_id=receipt['source_id']
        row_before=self.store.db.execute('SELECT * FROM sources WHERE id=?',(src_id,)).fetchone()
        hashes_before=[p['hash'] for p in ti.parts(row_before,self.store)]

        class FakeReq:
            headers={'X-MoMo-Bridge':'secret-123'}
            def __init__(self,body): self._b=json.dumps(body).encode('utf-8')
            async def read(self): return self._b

        async def call_pim(op,args):
            resp=await gateway.handle_internal_pim(FakeReq({'op':op,'args':args}))
            return json.loads(resp.text)

        found=asyncio.run(call_pim('search_recordings',{'query':'双月 OKR'}))
        self.assertTrue(found['ok'])
        self.assertEqual(1,len(found['matches']))
        self.assertEqual(sp2,found['matches'][0]['span_id'])
        self.assertEqual('佳辰',found['matches'][0]['speaker'])

        # Relabel ONLY sp2 (scope='selection' default, even if LLM also supplies from_speaker='佳辰') without touching sp1!
        rel=asyncio.run(call_pim('relabel_recording_speakers',{
            'source_id':src_id,
            'from_speaker':'佳辰',
            'span_ids':[sp2],
            'target_speaker':'shengli',
            'is_owner':False,
            'reason':'用户指正双月 OKR 是 shengli 说的',
        }))
        self.assertTrue(rel['ok'])
        self.assertFalse(rel['changed'])
        from speaker_proposals import decide
        self.store.db.execute('UPDATE speaker_proposals SET delivered=1 WHERE id=?', (rel['proposal_id'],))
        self.assertEqual(1, decide(self.store, rel['proposal_id'], True, 'owner-confirmation')['updated_span_count'])

        read_back=asyncio.run(call_pim('read_recording',{'source_id':src_id}))
        by_id={s['id']:s for s in read_back['spans']}
        self.assertEqual('佳辰',by_id[sp1]['speaker'])
        self.assertEqual('shengli',by_id[sp2]['speaker'])

        # Passage hash must change when speaker override changes so retrospective ingestion sees it
        hashes_after=[p['hash'] for p in ti.parts(row_before,self.store)]
        self.assertNotEqual(hashes_before,hashes_after)

        # Project category + core memory + remove notebook via PIM bridge
        wr=asyncio.run(call_pim('write_memory_notebook',{
            'category':'project','slug':'okr-2026','title':'双月 OKR','content':'# 双月 OKR\n\n- shengli 介绍双月 OKR（SLA 99.5%）。'
        }))
        self.assertTrue(wr['ok'])
        rd=asyncio.run(call_pim('read_memory_notebook',{'category':'project','slug':'okr-2026'}))
        self.assertIn('shengli 介绍双月 OKR',rd['content'])
        cm=asyncio.run(call_pim('update_core_memory',{'action':'add','target':'memory','content':'双月 OKR 由 shengli 负责主讲。'}))
        self.assertTrue(cm['ok'])
        rm=asyncio.run(call_pim('remove_memory_notebook',{'category':'project','slug':'okr-2026'}))
        self.assertTrue(rm['ok'])
        # Model-initiated removal must NOT tombstone the slug permanently, and H2-only notes auto-gain an H1 title
        wr2=asyncio.run(call_pim('write_memory_notebook',{
            'category':'project','slug':'okr-2026','content':'## 2026-11-06 · 双月 OKR 收敛版\n\n- 已合并冗余分支。'
        }))
        self.assertTrue(wr2['ok'])
        rd2=asyncio.run(call_pim('read_memory_notebook',{'category':'project','slug':'okr-2026'}))
        self.assertTrue(rd2['content'].startswith('# 双月 OKR 收敛版\n'))





class MorningChatBriefingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from conversation_store import ProductStore
        from superagent_gateway import SuperAgentGateway
        from datetime import datetime
        from unittest.mock import Mock
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / "memories"
        self.vault.mkdir()
        self.gateway = SuperAgentGateway.__new__(SuperAgentGateway)
        self.gateway.data = self.root
        self.gateway.store = ProductStore(self.root / "conversation.sqlite", {"assistant_id": "test"})
        self.addCleanup(self.gateway.store.db.close)
        self.gateway.push = Mock()
        self.gateway.push.briefing_alerts_enabled.return_value = False
        self.gateway._call_configured_llm_oneshot = Mock(return_value="先确认讨论剩下的决定。")
        clock_patch = patch("superagent_gateway.datetime", wraps=datetime)
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.clock.now.return_value = datetime(2026, 11, 13, 8, 0)

    def messages(self):
        return [r[0] for r in self.gateway.store.db.execute("SELECT content FROM messages WHERE role='assistant' ORDER BY seq")]

    async def test_morning_gate_once_per_day_and_wake_catchup(self):
        from datetime import datetime
        (self.vault / "BRIEFING.md").write_text("# 晨间简报 · 2026-11-13\n已有的进展。\n## 卡片：参考\n隐藏此段")
        self.clock.now.return_value = datetime(2026, 11, 13, 7, 59)
        await self.gateway._deliver_morning_briefing()
        self.assertEqual([], self.messages())
        self.clock.now.return_value = datetime(2026, 11, 13, 8, 0)
        await self.gateway._deliver_morning_briefing()
        await self.gateway._deliver_morning_briefing()
        self.assertEqual(["# 晨间简报 · 2026-11-13\n已有的进展。"], self.messages())
        with self.gateway.store.db:
            self.gateway.store.db.execute("INSERT INTO messages(id,role,content,created_at) VALUES('old','user','旧对话',0)")
        self.clock.now.return_value = datetime(2026, 11, 15, 14, 0)
        await self.gateway._deliver_morning_briefing()
        self.assertEqual(2, len(self.messages()))
        self.assertIn("2026-11-15", self.messages()[1])
        self.assertNotIn("已有的进展", self.messages()[1])

    async def test_fresh_summary_from_notes_respects_chat_only(self):
        from unittest.mock import Mock
        self.gateway.push = Mock()
        self.gateway.push.briefing_alerts_enabled.return_value = False
        (self.vault / "projects").mkdir()
        (self.vault / "projects/overview.md").write_text("关于用研平台的两项决定")
        await self.gateway._deliver_morning_briefing()
        prompt = self.gateway._call_configured_llm_oneshot.call_args.args[0]
        self.assertIn("关于用研平台的两项决定", prompt)
        self.assertEqual(["# 晨间简报 · 2026-11-13\n\n先确认讨论剩下的决定。"], self.messages())
        self.gateway.push.emit.assert_not_called()

    async def test_recent_evidence_model_failure_and_prior_version_delivery(self):
        from datetime import datetime
        import time
        from unittest.mock import Mock
        db = self.gateway.store.db
        with db:
            db.execute("INSERT INTO messages(id,role,content,created_at) VALUES('u','user','两份材料怎么区分？',?)", (time.time(),))
        self.gateway._call_configured_llm_oneshot = Mock(side_effect=TimeoutError())
        await self.gateway._deliver_morning_briefing()
        self.assertIn("两份材料怎么区分", self.messages()[0])
        self.clock.now.return_value = datetime(2026, 11, 14, 11, 0)
        self.gateway.store.append_assistant("dream-briefing:old-hash", "# 晨间简报 · 2026-11-14\n已送达", time.time())
        await self.gateway._deliver_morning_briefing()
        self.assertEqual(2, len(self.messages()))
        self.assertEqual(1, self.gateway._call_configured_llm_oneshot.call_count)

    def test_core_memory_limits_compaction_watermark_learnings_and_cold_archive(self):
        from momo_memory import (
            DEFAULT_MEMORY_CHAR_LIMIT,
            DEFAULT_USER_CHAR_LIMIT,
            MoMoMemory,
        )
        import life_context

        self.assertEqual(DEFAULT_MEMORY_CHAR_LIMIT, 10_000)
        self.assertEqual(DEFAULT_USER_CHAR_LIMIT, 4_000)

        mem = MoMoMemory(self.gateway.data)
        with mem.store() as store:
            self.assertEqual(store.memory_char_limit, 10_000)
            self.assertEqual(store.user_char_limit, 4_000)
            self.assertEqual(store.compaction_needed(), [])
            # Fill MEMORY.md to >80% (8,200 chars) and verify compaction watermark alert triggers.
            store.add("memory", "核心记忆条目 " + ("甲" * 4090))
            store.add("memory", "第二条索引 " + ("乙" * 4100))
            alerts = store.compaction_needed()
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["file"], "MEMORY.md")
            self.assertEqual(alerts[0]["target_chars"], 6500)

        sys_prompt, _, _ = self.gateway._build_memory_review_session("momo-review-compact")
        self.assertIn("CORE MEMORY COMPACTION REQUIRED", sys_prompt)
        self.assertIn("MEMORY.md", sys_prompt)
        self.assertIn("6,500", sys_prompt)

        # Verify LEARNINGS.md and COLD archive/ resolve cleanly and archive/ is excluded from default recall.
        res_learn = mem.write_notebook("note", "# 学习日志\n\n- 场景：周报，count: 2\n", path="LEARNINGS.md", mode="replace")
        self.assertEqual(res_learn["path"], "LEARNINGS.md")
        res_arc = mem.write_notebook("note", "# 旧项目归档\n\n独一无二的冷归档关键词XYZ999\n", path="archive/old-proj.md", mode="replace")
        self.assertEqual(res_arc["path"], "archive/old-proj.md")
        res_warm = mem.write_notebook("note", "# 活跃专题\n\n独一无二的冷归档关键词XYZ999 活跃版本\n", path="topics/active.md", mode="replace")
        self.assertEqual(res_warm["path"], "topics/active.md")

        recalled = life_context.contextual_memory_recall(self.gateway.data, texts=["独一无二的冷归档关键词XYZ999"], limit=6)
        recalled_paths = [r.get("path") for r in recalled if r.get("kind") == "note"]
        self.assertIn("topics/active.md", recalled_paths)
        self.assertNotIn("archive/old-proj.md", recalled_paths)

    def test_autonomous_time_window_dream_tools_radars_hygiene_and_auto_link(self):
        import datetime as _dt
        import time as _time
        from context_store import ContextStore, digest
        from connectors import list_connector_activity_in_window
        import daily_review
        from momo_memory import MoMoMemory

        now_ts = _dt.datetime(2026, 12, 7, 16, 0, 0).timestamp()
        ctx_dir = self.gateway.data / "context"
        store = ContextStore(ctx_dir)
        self.addCleanup(store.close)

        # 1. Seed three recordings with out-of-order UUIDs and distinct timestamps & speakers.
        def _add_rec(lib_id: str, rec_at: float, spans: list[tuple[str, str]]):
            span_objs = [
                {"id": str(uuid.uuid4()), "text": f"[{spk}] {txt}", "recorded_at": rec_at + i * 10}
                for i, (spk, txt) in enumerate(spans)
            ]
            joined = "\n".join(s["text"] for s in span_objs)
            return store.sync_source({
                "library_id": lib_id,
                "session_id": str(uuid.uuid4()),
                "device_id": str(uuid.uuid4()),
                "generation": 1,
                "version": 1,
                "deleted": False,
                "recorded_at": rec_at,
                "spans": span_objs,
                "text_sha256": digest(joined),
            })

        _add_rec("00000000-0000-0000-0000-000000000001", now_ts - 20 * 86400, [("我", "上个月旧录音")])
        rec_mid = _add_rec("ffffffff-ffff-ffff-ffff-ffffffffffff", now_ts - 3 * 86400, [("盛立", "讨论新版评估流程"), ("我", "好的")])
        rec_new = _add_rec("55555555-5555-5555-5555-555555555555", now_ts - 3600, [("子然", "今天确认界面细节"), ("明樟", "下午对一下排期")])

        # list_sources_in_window must order newest-first (NOT by UUID id) and report speakers.
        win_all = store.list_sources_in_window(limit=10)
        self.assertEqual([it["id"] for it in win_all["items"][:2]], [rec_new["source_id"], rec_mid["source_id"]])
        spk_names = [s["name"] for s in win_all["items"][0]["speakers"]]
        self.assertIn("子然", spk_names)
        self.assertIn("明樟", spk_names)

        win_7d = store.list_sources_in_window(since="2026-12-01", until="2026-12-07", limit=10)
        self.assertEqual(len(win_7d["items"]), 2)

        # 2. Seed confirmed voiceprints (unlinked) and connector messages (Feishu).
        from connectors import ensure_connector_tables
        ensure_connector_tables(store.db)
        with store.write():
            for vid, name, is_owner in (
                ("vp-owner", "我", 1),
                ("vp-sl", "盛立", 0),
                ("vp-zr", "子然", 0),
                ("vp-hy", "haoyu", 0),
                ("vp-mz", "明樟", 0),
            ):
                store.db.execute(
                    """INSERT INTO voice_profiles(id, name, is_owner, aliases, memory_file, created_at, updated_at)
                       VALUES(?, ?, ?, '[]', NULL, ?, ?)""",
                    (vid, name, is_owner, now_ts - 5 * 86400, now_ts - 5 * 86400),
                )
            conn_rows = [
                ("盛立", "飞书私聊 (盛立)", 1, "发你一份方案评审稿"),
                ("周子然", "项目设计群", 1, "图标切图已更新"),
                ("明樟", "技术研发群", 2, "新版本链路已压测通过"),
                ("路人甲", "偶发群", 2, "仅出现一次不建档"),
                ("旧同事", "历史群", 25, "很久以前的旧消息"),
            ]
            for d_ago in (2, 5, 8):
                for seq_i in range(6):
                    conn_rows.append(("Estrella Ma", "产品周会群", d_ago, f"访谈讨论第 {d_ago}-{seq_i} 条"))
            for idx, (sender, title, days_ago, body) in enumerate(conn_rows):
                ts = now_ts - days_ago * 86400
                store.db.execute(
                    """INSERT INTO connector_items(id, connector, item_type, thread_id, title, sender, channel, content, occurred_at, updated_at, metadata)
                       VALUES(?, 'feishu', 'message', ?, ?, ?, 'chat', ?, ?, ?, ?)""",
                    (
                        f"feishu:msg:{idx}",
                        f"thread:{title}",
                        title,
                        sender,
                        body,
                        ts,
                        ts,
                        json.dumps({"sender_name": sender, "chat_name": title}, ensure_ascii=False),
                    ),
                )

        # list_connector_activity_in_window filters by time window and sender substring.
        conn_sl = list_connector_activity_in_window(store, since="2026-12-01", until="2026-12-07", sender="盛立", now=now_ts)
        self.assertEqual(conn_sl["total_threads"], 1)
        self.assertEqual(conn_sl["threads"][0]["message_count"], 1)
        self.assertEqual(conn_sl["threads"][0]["title"], "飞书私聊 (盛立)")
        conn_recent = list_connector_activity_in_window(store, since="2026-12-01", until="2026-12-07", now=now_ts)
        self.assertNotIn("历史群", [t["title"] for t in conn_recent["threads"]])

        # 3. Verify pure factual people_context returns confirmed voiceprints, existing notes,
        # true 1v1 direct_dms, focused group co-occurrence, owner-name exclusion, and ±10 min voice co-occurrence.
        # Add an owner-name feishu doc + a same-day recording with morning family (8h earlier) and afternoon office peers.
        with store.write():
            store.db.execute(
                """INSERT INTO connector_items(id, connector, item_type, thread_id, title, sender, channel, content, occurred_at, updated_at, metadata)
                   VALUES('feishu:owner:dm', 'feishu', 'message', 'thread:飞书私聊 (盛立)', '飞书私聊 (盛立)', '我（测试本人）', 'chat', '收到', ?, ?, '{}')""",
                (now_ts - 3600, now_ts - 3600),
            )
            store.db.execute(
                """INSERT INTO connector_items(id, connector, item_type, thread_id, title, sender, channel, content, occurred_at, updated_at, metadata)
                   VALUES('feishu:owner:doc', 'feishu', 'feishu_doc', 'doc:1', '周报', '测试本人', '云文档', '正文', ?, ?, '{}')""",
                (now_ts - 3500, now_ts - 3500),
            )
        cooccur_spans = [
            {"id": str(uuid.uuid4()), "text": "[鼠子] 早上好", "speaker": "鼠子", "is_owner": False, "recorded_at": now_ts - 28800},
            {"id": str(uuid.uuid4()), "text": "[妈妈] 吃早饭", "speaker": "妈妈", "is_owner": False, "recorded_at": now_ts - 28740},
            {"id": str(uuid.uuid4()), "text": "[盛立] 下午对一下架构", "speaker": "盛立", "is_owner": False, "recorded_at": now_ts - 3600},
            {"id": str(uuid.uuid4()), "text": "[明樟] 好的", "speaker": "明樟", "is_owner": False, "recorded_at": now_ts - 3540},
        ]
        store.sync_source({
            "library_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "lib:cooccur")),
            "session_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "sess:cooccur")),
            "device_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "dev:watch")),
            "generation": 1,
            "version": 1,
            "deleted": False,
            "recorded_at": now_ts - 30000,
            "title": "full-day-cooccur",
            "text_sha256": digest("\n".join(s["text"] for s in cooccur_spans)),
            "spans": cooccur_spans,
        })
        mem = MoMoMemory(self.gateway.data)
        mem.write_notebook("person", "# 明樟 · 技术负责人\n\n旧版记录。\n", path="people/明樟.md", mode="replace")
        roster = review.people_context(store, self.gateway.data, days=14, now=now_ts)
        self.assertIn("盛立", [vp["name"] for vp in roster["voice_profiles"]])
        self.assertIn("people/明樟.md", [n["path"] for n in roster["people_notes"]])
        self.assertIn("子然", [s["name"] for s in roster["recent_speakers"]])
        self.assertIn("Estrella Ma", [s["name"] for s in roster["recent_senders"]])
        self.assertNotIn("测试本人", [s["name"] for s in roster["recent_senders"]])
        self.assertIn("盛立", [d["name"] for d in roster["direct_dms"]])
        co_pairs = {tuple(p["pair"]) for p in roster["co_occurring_peers"]}
        self.assertIn(("妈妈", "鼠子"), co_pairs)
        self.assertIn(("明樟", "盛立"), co_pairs)
        # Same-day morning home vs afternoon office (7 hours apart) must NOT falsely co-occur.
        self.assertNotIn(("盛立", "鼠子"), co_pairs)
        self.assertNotIn(("明樟", "鼠子"), co_pairs)

        # 4. Verify unified _run_memory_tool_op auto-links voiceprints + syncs aliases on write & move and Dream session exposes window tools.
        sys_prompt, tool_specs, run_tool = self.gateway._build_memory_review_session("momo-review-autonomous")
        tool_names = {s["name"] for s in tool_specs}
        self.assertIn("list_connector_activity", tool_names)
        self.assertIn("list_people_roster", tool_names)
        self.assertIn("Primary Consolidation Window:", sys_prompt)
        roster_res = json.loads(run_tool("list_people_roster", {"days": 14}))
        self.assertIn("voice_profiles", roster_res)
        self.assertIn("direct_dms", roster_res)
        self.assertIn("co_occurring_peers", roster_res)
        conn_res = json.loads(run_tool("list_connector_activity", {"since": "2026-12-01", "sender": "盛立"}))
        self.assertEqual(conn_res["total_threads"], 1)

        write_res = json.loads(run_tool("notebook", {
            "action": "write",
            "path": "people/郑皓予.md",
            "content": "# 郑皓予（haoyu）\n\n核心协作同事。\n",
            "mode": "replace",
        }))
        self.assertTrue(write_res["success"])
        self.assertIn("haoyu", write_res.get("linked_voiceprints", []))
        vp_hy = store.db.execute("SELECT memory_file, aliases FROM voice_profiles WHERE id='vp-hy'").fetchone()
        self.assertEqual(vp_hy["memory_file"], "people/郑皓予.md")
        self.assertIn("郑皓予", json.loads(vp_hy["aliases"] or "[]"))
        move_res = json.loads(run_tool("notebook", {
            "action": "move",
            "path": "people/郑皓予.md",
            "to_path": "people/核心团队/郑皓予.md",
        }))
        self.assertTrue(move_res["success"])
        self.assertEqual(
            store.db.execute("SELECT memory_file FROM voice_profiles WHERE id='vp-hy'").fetchone()["memory_file"],
            "people/核心团队/郑皓予.md",
        )

        # 5. Verify single-batch Dream prompt gets final_synthesis_context with review_window + people snapshot.
        job, created = daily_review.enqueue(store, self.gateway.data, now_ts, manual=True)
        self.assertTrue(created)
        with store.write():
            store.db.execute("UPDATE memory_reviews SET state='running', first_attempt=? WHERE id=?", (now_ts, job["id"]))
        prompt_text = daily_review.prompt(store, job)
        ev = json.loads(prompt_text.split("DAILY_EVIDENCE=")[-1])
        self.assertFalse(ev["has_more_batches"])
        self.assertIn("final_synthesis_context", ev)
        self.assertIn("review_window", ev["final_synthesis_context"])
        self.assertIn("people", ev["final_synthesis_context"])

    async def test_dsh_memory_session_bridge_enforces_readonly_subagents_and_routes_through_dsh(self):
        from aiohttp.test_utils import make_mocked_request
        from context_store import ContextStore
        from superagent_gateway import BridgeStore

        self.gateway.bridge_secret = "bridge-test-secret"
        self.gateway.dsh_ready = True
        self.gateway.dsh_port = 19999
        self.gateway._active_memory_sessions = {"momo-review-dsh-1"}
        self.gateway._memory_review_heartbeats = {}
        self.gateway.bridge = BridgeStore(self.root / "bridge.sqlite")
        self.addCleanup(self.gateway.bridge.db.close)
        store = ContextStore(self.gateway.data / "context")
        self.addCleanup(store.close)

        async def post_pim(body: dict):
            req = make_mocked_request(
                "POST",
                "/momo/internal/superagent/pim",
                headers={"x-momo-bridge": "bridge-test-secret"},
                payload=None,
            )
            async def _read():
                return json.dumps(body).encode("utf-8")
            req.read = _read
            return await self.gateway.handle_internal_pim(req)

        # Read-only recursive subagent can list people/recordings, CANNOT write notebooks or reminders.
        r_ok = await post_pim({"memory_session_id": "momo-review-dsh-1", "read_only": True, "op": "list_people_roster", "args": {"days": 14}})
        self.assertEqual(r_ok.status, 200)
        r_deny_write = await post_pim({"memory_session_id": "momo-review-dsh-1", "read_only": True, "op": "write_memory_notebook", "args": {"path": "people/test.md", "content": "# T"}})
        self.assertEqual(r_deny_write.status, 409)
        # Coordinator can write memory notebooks (recording durable write receipt), CANNOT mutate Apple Reminders.
        from momo_memory import memory_home
        r_write = await post_pim({"memory_session_id": "momo-review-dsh-1", "read_only": False, "op": "write_memory_notebook", "args": {"path": "people/盛立.md", "content": "# 盛立\n\n测试。"}})
        self.assertEqual(r_write.status, 200)
        self.assertEqual(review.successful_writes(memory_home(self.gateway.data), "momo-review-dsh-1"), 1)
        r_deny_pim = await post_pim({"memory_session_id": "momo-review-dsh-1", "read_only": False, "op": "create_reminder", "args": {"title": "evil"}})
        self.assertEqual(r_deny_pim.status, 409)
        # Inactive memory session is refused when dsh_ready=True.
        r_inactive = await post_pim({"memory_session_id": "momo-review-stale", "read_only": True, "op": "list_people_roster", "args": {}})
        self.assertEqual(r_inactive.status, 409)

        # Live Dream routes through DSH POST /orchestrator/api/memory-review when dsh_ready=True.
        with patch("superagent_gateway.dsh_api_request", return_value={"ok": True, "output": '{"memory_review":{"outcome":"updated","reason":"DSH consolidated"}}'}) as mock_dsh:
            out = self.gateway._call_dsh_memory_review("momo-review-dsh-1", "MOMO_MEMORY_REVIEW test")
            self.assertIn("DSH consolidated", out)
            self.assertEqual(mock_dsh.call_args.args[1], "POST")
            self.assertEqual(mock_dsh.call_args.args[2], "/orchestrator/api/memory-review")

    def test_large_recording_collapses_into_autonomous_digest_and_anonymous_renumber_is_stable(self):
        import datetime as _dt
        from context_store import ContextStore, digest
        import daily_review
        import transcript_ingestion as ti

        now_ts = _dt.datetime(2026, 12, 7, 18, 0, 0).timestamp()
        ctx_dir = self.gateway.data / "context"
        store = ContextStore(ctx_dir)
        self.addCleanup(store.close)

        # Build a large all-day recording (> AUTONOMOUS_DIGEST_PAGE_THRESHOLD raw 32KB batches = 450 spans across 5 hours).
        lib_id = str(uuid.uuid4())
        sess_id = str(uuid.uuid4())
        dev_id = str(uuid.uuid4())
        spans = []
        base_ts = now_ts - 5 * 3600
        for i in range(450):
            spk = "盛立" if i % 5 == 0 else ("我" if i % 5 == 1 else "说话人 12")
            spans.append({
                "id": str(uuid.uuid4()),
                "text": f"[{spk}] 第 {i} 段讨论记录：关于新版自动整理与人物关系维护的关键细节推进。",
                "recorded_at": base_ts + i * 38,
            })
        joined = "\n".join(s["text"] for s in spans)
        res = store.sync_source({
            "library_id": lib_id,
            "session_id": sess_id,
            "device_id": dev_id,
            "generation": 1,
            "version": 1,
            "deleted": False,
            "recorded_at": base_ts,
            "spans": spans,
            "text_sha256": digest(joined),
        })
        src_id = res["source_id"]
        src_job = store.db.execute("SELECT * FROM jobs WHERE source_id=? AND state='pending'", (src_id,)).fetchone()
        raw_batch_count = len(list(ti.batches(store, src_job)))
        self.assertGreater(raw_batch_count, daily_review.AUTONOMOUS_DIGEST_PAGE_THRESHOLD)

        # Enqueue Dream: MUST collapse all raw pages into 1 lightweight recording_window_pointer page!
        job, created = daily_review.enqueue(store, self.gateway.data, now_ts, manual=True)
        self.assertTrue(created)
        pages = store.db.execute(
            "SELECT page, evidence FROM daily_review_pages WHERE review_id=? ORDER BY page", (job["id"],)
        ).fetchall()
        self.assertEqual(len(pages), 1)
        ptr_ev = json.loads(pages[0]["evidence"])
        self.assertEqual(ptr_ev["mode"], "recording_window_pointer")
        self.assertEqual(ptr_ev["raw_page_count"], raw_batch_count)
        self.assertEqual(ptr_ev["unread_span_count"], 450)
        self.assertIn("盛立", [s["name"] for s in ptr_ev["speakers"]])

        # Prompt runs in ONE single batch (has_more_batches=False) with full final_synthesis_context!
        with store.write():
            store.db.execute("UPDATE memory_reviews SET state='running', first_attempt=? WHERE id=?", (now_ts, job["id"]))
        prompt_text = daily_review.prompt(store, job)
        ev = json.loads(prompt_text.split("DAILY_EVIDENCE=")[-1])
        self.assertFalse(ev["has_more_batches"])
        self.assertIn("final_synthesis_context", ev)
        self.assertIn("当 `next_page` 为 `null` 时", prompt_text)

        # Finish Dream -> source job is marked done with ALL 450 compact span hashes acknowledged.
        review.finish(store, job, {"outcome": "no_change", "reason": "verified"}, self.gateway.data)
        done_job = store.db.execute("SELECT state, input FROM jobs WHERE id=?", (src_job["id"],)).fetchone()
        self.assertEqual(done_job["state"], "done")
        ack = json.loads(done_job["input"])
        self.assertEqual(len(ack["passages"]), 450)
        self.assertEqual(ack["remaining_parts"], 0)

        # Re-clustering anonymous speaker `说话人 12` -> `说话人 99` MUST NOT re-queue already-reviewed spans;
        # confirming ONE span `[说话人 12]` -> `[子然]` MUST re-queue ONLY that span!
        renumbered = []
        target_sid = None
        for sp in spans:
            if "[说话人 12]" in sp["text"]:
                if target_sid is None:
                    target_sid = sp["id"]
                    renumbered.append({**sp, "text": sp["text"].replace("[说话人 12]", "[子然]")})
                else:
                    renumbered.append({**sp, "text": sp["text"].replace("[说话人 12]", "[说话人 99]")})
            else:
                renumbered.append(sp)
        joined2 = "\n".join(s["text"] for s in renumbered)
        store.sync_source({
            "library_id": lib_id,
            "session_id": sess_id,
            "device_id": dev_id,
            "generation": 1,
            "version": 2,
            "deleted": False,
            "recorded_at": base_ts,
            "spans": renumbered,
            "text_sha256": digest(joined2),
        })
        new_job = store.db.execute("SELECT * FROM jobs WHERE source_id=? AND state='pending'", (src_id,)).fetchone()
        new_parts = [p for b in ti.batches(store, new_job) for p in b["passages"]]
        self.assertEqual(len(new_parts), 1)
        self.assertEqual(new_parts[0]["span_id"], target_sid)


if __name__ == "__main__":
    unittest.main()
