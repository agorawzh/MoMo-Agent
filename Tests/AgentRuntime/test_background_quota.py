"""Exercise admission and recovery with a local gateway, SQLite and a fake model."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[2]
for directory in ("Runtime", "Context", "Access"):
    sys.path.insert(0, str(ROOT / "Apps/MacApp" / directory))
from context_store import ContextStore, digest
import recording_summary as summary
from provider_notice import background_provider_hold, clear_provider_notice, record_provider_issue
from superagent_gateway import BridgeStore, SuperAgentGateway


class SummaryQuotaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.store = ContextStore(self.data / "context")
        self.addCleanup(self.store.close)
        self.library = str(uuid.uuid4())

    def enqueue(self, text, window=1, auto=True):
        return summary.enqueue(self.store, {"library_id": self.library, "window_id": f"{window}-0",
                               "revision": digest(text), "text": text}, auto_background=auto)

    def test_reset_and_provider_switch(self):
        t = 1_800_000_000
        end = t + 7 * 86400
        record_provider_issue(self.data, {"code":"usage_limit_reached","resets_at":end}, provider="codex", now=t)
        record_provider_issue(self.data, "HTTP 429", provider="codex", now=t+10)
        record_provider_issue(self.data, "model_unavailable", provider="claude", now=t)
        clear_provider_notice(self.data)
        self.assertEqual(background_provider_hold(self.data, "openai-codex", t+6*86400)["until"], end)
        self.assertIsNone(background_provider_hold(self.data, "custom", t+10))
        self.assertEqual(background_provider_hold(self.data, "anthropic", t+10)["kind"], "unavailable")
        self.assertIsNone(background_provider_hold(self.data, "openai-codex", end))
        record_provider_issue(self.data, "HTTP 429", provider="codex", now=end)
        self.assertEqual(background_provider_hold(self.data, "codex", end)["until"], end+60)

    def test_quota_does_not_consume_normal_retries_and_recovery_reuses_key(self):
        receipt = self.enqueue("会议", auto=False)
        calls = []
        phase = "failed"
        def request(path, body=None, key=None):
            if path == "/v1/capabilities":
                return {"features":{"runs_idempotency":{"supported":True,"durable":True,"retention_seconds":86400}}}
            if body:
                calls.append((key, body.get("resume_failed_at")))
                return {"run_id":"r1"}
            return {"status":phase,"session_id":"momo-summary-"+calls[0][0],"run_id":"r1",
                    "updated_at":42.5,"provider_issue":"quota" if phase=="failed" else None,"output":"会议结论"}
        summary.advance(self.store, summary.next_job(self.store), request)
        self.assertEqual(summary.next_job(self.store)["state"], "waiting_provider")
        self.assertEqual(summary.read(self.store, receipt["id"])["error"], "quota")
        with closing(ContextStore(self.data / "context")) as reopened:
            self.assertIsNone(summary.next_job(reopened, provider_blocked=True))
            phase = "completed"
            summary.advance(reopened,summary.next_job(reopened),request)
            self.assertEqual(summary.read(reopened, receipt["id"])["state"],"done")
        self.assertEqual(calls,[(calls[0][0],None),(calls[0][0],42.5)])

    def test_new_revision_wins_even_when_old_result_returns(self):
        first = self.enqueue("初稿")
        old = summary.next_job(self.store)
        self.store.db.execute("UPDATE recording_summaries SET state='running',run_id='old' WHERE id=?", (first["id"],))
        old = summary.next_job(self.store)
        latest = self.enqueue("定稿")
        def request(path):
            return dict(run_id="old",status="completed",session_id="momo-summary-"+summary.operation(old),output="旧")
        summary.advance(self.store,old,request)
        self.assertEqual(summary.read(self.store,first["id"])["state"],"superseded")
        self.assertEqual(summary.next_job(self.store)["id"],latest["id"])

    def test_persistent_budgets_count_each_part_and_reduce_and_replay_only_once(self):
        self.enqueue("长录音")
        job = summary.next_job(self.store)
        now = time.time()
        with patch.object(summary, "AUTO_CALLS_PER_DAY", 2), patch.object(summary, "MAX_JOB_CALLS", 3):
            def reserve(ts, text="输入"):
                row = self.store.db.execute("SELECT * FROM recording_summaries WHERE id=?", (job["id"],)).fetchone()
                with self.store.write():
                    return summary.reserve_admission(self.store, row, text, ts)
            self.assertTrue(reserve(now))
            self.assertTrue(reserve(now))
            self.store.db.execute("UPDATE recording_summaries SET part=1")
            self.assertTrue(reserve(now))
            self.store.db.execute("UPDATE recording_summaries SET stage=1,part=0")
            self.assertFalse(reserve(now))
            self.assertIsNone(summary.next_job(self.store,now=now+10))
            self.assertTrue(reserve(now+86401))
            self.store.db.execute("UPDATE recording_summaries SET attempt=1")
            self.assertFalse(reserve(now+86402))
            self.assertEqual(summary.read(self.store,job["id"])["error"],"summary_budget_exhausted")

    def test_rolling_character_limit_and_explicit_open(self):
        self.enqueue("第一场", window=1)
        job = summary.next_job(self.store)
        now = time.time()
        with patch.object(summary, "AUTO_INPUT_CHARS_PER_DAY", 10):
            with self.store.write():
                self.assertTrue(summary.reserve_admission(self.store, job, "a"*8, now))
            self.store.db.execute("UPDATE recording_summaries SET state='done' WHERE id=?", (job["id"],))
            self.enqueue("第二场", window=2)
            second = summary.next_job(self.store)
            with self.store.write():
                self.assertFalse(summary.reserve_admission(self.store, second, "b"*6, now))
            self.assertIsNone(summary.next_job(self.store, now=now+1))
            self.enqueue("第二场", window=2, auto=False)
            manual = summary.next_job(self.store, now=now+2)
            with self.store.write():
                self.assertTrue(summary.reserve_admission(self.store, manual, "b"*6, now+2))
            self.assertFalse(manual["auto_background"])

    def test_upgrade_recovers_only_latest_confirmed_quota_failure(self):
        old = self.enqueue("旧")
        latest = self.enqueue("新")
        generic = self.enqueue("失败", window=2)
        bridge = BridgeStore(self.data/"superagent/bridge.sqlite")
        self.addCleanup(bridge.close)
        for item,msg in ((old,"额度已用完"),(latest,"额度已用完"),(generic,"execution_failed")):
            key = item["id"]
            self.store.db.execute("UPDATE recording_summaries SET state='needs_review', run_id=? WHERE id=?",(key,key))
            bridge.db.execute("INSERT INTO api_runs VALUES(?,?,?,?,?,?,?,?,?)",(key,key,key,"","failed",None,msg,1,2))
        bridge.db.commit()
        summary.recover_provider_failures(self.store,self.data)
        summary.recover_provider_failures(self.store,self.data)
        self.assertEqual(summary.next_job(self.store)["id"],latest["id"])
        self.assertEqual(summary.read(self.store,generic["id"])["state"],"needs_review")


class GatewayQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_automatic_schedulers_share_the_active_provider_circuit(self):
        with tempfile.TemporaryDirectory() as temp:
            gateway = SuperAgentGateway.__new__(SuperAgentGateway)
            gateway.data = Path(temp)
            gateway.dsh_provider = "codex"
            record_provider_issue(gateway.data, "usage_limit_reached", provider="codex")
            self.assertIsNone(await gateway._deliver_morning_briefing())
            self.assertIsNone(gateway._schedule_today_todos("2026-12-10"))
            self.assertIsNone(gateway._schedule_interest_reading("2026-12-10"))
            self.assertIsNone(gateway._maybe_schedule_weekly_wrapped())

    async def test_hold_serves_receipts_and_only_matching_recovery_restarts(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            gateway = SuperAgentGateway.__new__(SuperAgentGateway)
            gateway.data = data
            gateway.dsh_provider = "codex"
            gateway.api_key = "fixture"
            gateway.bridge = BridgeStore(data/"superagent/bridge.sqlite")
            self.addCleanup(gateway.bridge.close)
            gateway._execute_direct_api_run = AsyncMock()
            async def post(key, **extra):
                req = Mock(headers={"Authorization":"Bearer fixture","Idempotency-Key":key})
                req.json = AsyncMock(return_value={"input":"evidence","session_id":"momo-summary-"+key,**extra})
                res = await gateway.handle_post_run(req)
                return res.status,json.loads(res.body)
            _,first = await post("1")
            await asyncio.sleep(0)
            rid = first["run_id"]
            with gateway.bridge.db:
                gateway.bridge.db.execute("UPDATE api_runs SET status='failed',error_text='Codex 当前额度已用完',updated_at=10 WHERE run_id=?", (rid,))
            record_provider_issue(data,"usage_limit_reached",provider="codex")
            self.assertEqual((await post("2"))[0],429)
            self.assertEqual((await post("1"))[1]["status"],"failed")
            self.assertEqual((await post("1",resume_failed_at=10))[0],429)
            gateway.dsh_provider = "anthropic"
            self.assertEqual((await post("1",resume_failed_at=9))[1]["status"],"failed")
            self.assertEqual((await post("1",resume_failed_at=10))[1]["run_id"],rid)
            await post("1",resume_failed_at=10)
            await asyncio.sleep(0)
            self.assertEqual(gateway._execute_direct_api_run.await_count,2)
            self.assertEqual(gateway.bridge.db.execute("SELECT count(*) FROM api_runs").fetchone()[0],1)
