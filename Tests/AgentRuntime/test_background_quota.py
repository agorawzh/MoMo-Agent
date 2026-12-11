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

    def test_stream_errors_keep_codes_and_reset_units_without_leaking_payload(self):
        import provider_notice as pn
        from types import SimpleNamespace
        now = 1_800_000_000
        for factor in (1, 1000, 1_000_000, 1_000_000_000):
            reset = (now + 3600) * factor
            error = {"code": "usage_limit_reached", "resets_at": reset}
            for event in ({"type": "error", "error": error},
                          SimpleNamespace(type="response.failed", response=SimpleNamespace(error=error)),
                          SimpleNamespace(type="error", error=SimpleNamespace(model_dump_json=lambda: json.dumps(error))),
                          {"type": "error", "error": {"code": error["code"]}, "resets_at": reset}):
                with self.assertRaises(RuntimeError) as raised:
                    pn.check_stream_failure(event)
                self.assertNotIn("usage_limit", str(raised.exception))
                self.assertEqual(pn.background_issue_kind(raised.exception), "quota")
                self.assertEqual(pn._provider_deadline(raised.exception, now), now + 3600)
        pn.record_background_hold(self.data, {"code": "usage_limit_reached", "resets_at": now + 20 * 86400},
                                  provider="codex", now=now)
        self.assertEqual(pn.background_provider_hold(self.data, "codex", now)["until"], now + 86400)

    def test_invalid_holds_disk_errors_and_monotonic_backoff(self):
        import provider_notice as pn
        path = pn._holds_path(self.data)
        path.parent.mkdir(exist_ok=True)
        for malformed in ({"kind": "quota"}, {"kind": [], "until": 101}, {"kind": "quota", "until": "101"}):
            path.write_text(json.dumps({"anthropic": malformed}))
            self.assertIsNone(pn.background_provider_hold(self.data, "claude", 100))
        pn.record_background_hold(self.data, "model_unavailable", provider="codex", now=100)
        pn.record_provider_issue(self.data, "HTTP 429", provider="codex", now=101)
        self.assertEqual(pn.background_provider_hold(self.data, "codex", 102)["until"], 400)
        with patch.object(pn, "_write_private_json", side_effect=PermissionError()):
            self.assertEqual(pn.record_provider_issue(self.data, "HTTP 401", provider="claude")["kind"], "auth")

    def test_verified_probe_does_not_clear_a_newer_failure_or_revive_legacy_banner(self):
        import provider_notice as pn
        pn.record_provider_issue(self.data, "usage_limit_reached", provider="codex", now=90)
        pn.record_provider_issue(self.data, "model_unavailable", provider="codex", now=110)
        self.assertIsNone(pn.clear_verified_provider(self.data, "codex", probe_started=100))
        self.assertIsNotNone(pn.background_provider_hold(self.data, "codex", now=111))
        pn.clear_verified_provider(self.data, "codex", probe_started=120)
        self.assertIsNone(pn.background_provider_hold(self.data, "codex", now=121))

    def test_verifying_new_endpoint_preserves_legacy_hold_on_previous_endpoint(self):
        import provider_notice as pn
        profile = self.data / "profile"
        profile.mkdir()
        (profile / "config.yaml").write_text('{"model":{"provider":"deepseek"}}')
        path = pn._holds_path(self.data)
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"custom": {"kind": "quota", "until": time.time() + 3600}}))
        pn.clear_verified_provider(self.data, "custom", base_url="https://qwen.test/v1")
        self.assertIsNotNone(pn.background_provider_hold(self.data, "deepseek"))
        self.assertIsNone(pn.background_provider_hold(self.data, pn.provider_scope(self.data, "custom", base_url="https://qwen.test/v1")))
        self.assertNotIn("custom", json.loads(path.read_text()))

    def test_revived_summary_reconciles_the_original_receipt(self):
        first = self.enqueue("first")
        self.store.db.execute("UPDATE recording_summaries SET state='running',run_id='known',first_attempt=10 WHERE id=?", (first["id"],))
        self.enqueue("changed")
        self.enqueue("first", auto=False)
        job = summary.next_job(self.store)
        self.assertTrue(json.loads(job["input"])["user_requested"])
        req = Mock(return_value={"run_id": "known", "session_id": "momo-summary-" + summary.operation(job),
                                 "status": "completed", "output": "original receipt"})
        summary.advance(self.store, job, req)
        req.assert_called_once_with("/v1/runs/known")
        self.assertEqual(summary.read(self.store, first["id"])["state"], "done")

    def test_first_oversized_escaped_part_then_daily_budget_and_readonly_lookup(self):
        text = '"' * 32_000
        job_id = self.enqueue(text)["id"]
        job = summary.next_job(self.store)
        prompt = summary.prompt(job)
        self.assertGreater(len(prompt), summary.AUTO_INPUT_CHARS_PER_DAY)
        with self.store.write():
            self.assertTrue(summary.reserve_admission(self.store, job, prompt, time.time()))
        self.enqueue("next", window=2)
        self.store.db.execute("UPDATE recording_summaries SET state='done',result='fixture' WHERE id=?", (job_id,))
        second = summary.next_job(self.store)
        with self.store.write():
            self.assertFalse(summary.reserve_admission(self.store, second, "next", time.time()))
        before = self.store.db.total_changes
        result = summary.completed_summaries(self.store, self.library, {digest("phone-revision"): digest(text), digest("missing"): digest("missing")})
        self.assertEqual(result, {digest(text): {"id": job_id, "text": "fixture"}})
        self.assertEqual(self.store.db.total_changes, before)
        hold = {"kind": "quota", "until": time.time() + 86400}
        receipt = summary.read(self.store, second["id"], hold=hold)
        self.assertEqual((receipt["state"], receipt["error"], receipt["retry_at"]), ("pending", "quota", hold["until"]))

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
            bridge.db.execute("INSERT INTO api_runs(run_id,idempotency_key,session_id,input_text,status,output_text,error_text,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",(key,key,key,"","failed",None,msg,1,2))
        bridge.db.commit()
        summary.recover_provider_failures(self.store,self.data)
        summary.recover_provider_failures(self.store,self.data)
        self.assertEqual(summary.next_job(self.store)["id"],latest["id"])
        self.assertEqual(summary.read(self.store,generic["id"])["state"],"needs_review")


class GatewayQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_named_custom_endpoint_switch_and_verified_recovery(self):
        import provider_notice as pn
        from context_server import ContextService
        from superagent_runtime import resolve_superagent_llm

        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            profile = data / "profile"
            profile.mkdir()
            gw = SuperAgentGateway.__new__(SuperAgentGateway)
            gw.data, gw.api_key = data, "fixture"
            gw.bridge = BridgeStore(data / "superagent/bridge.sqlite")
            self.addCleanup(gw.bridge.close)
            gw._execute_direct_api_run = AsyncMock()
            ctx = ContextService.__new__(ContextService)
            ctx.data = data
            store = ContextStore(data / "context")
            self.addCleanup(store.close)
            summary.enqueue(store, {"library_id": str(uuid.uuid4()), "window_id": "1-0",
                                    "revision": digest("text"), "text": "text"})

            def configure(name, url=None):
                model = {"provider": name, "default": "fixture"}
                if url:
                    model["base_url"] = url
                (profile / "config.yaml").write_text(json.dumps({"model": model}))
                llm = resolve_superagent_llm(data)
                gw.dsh_provider = llm["dsh_provider"]
                self.assertEqual(gw.dsh_provider, "momo-custom")
                return pn.provider_scope(data, gw.dsh_provider, base_url=llm["base_url"])

            async def post():
                req = Mock(headers={"Authorization": "Bearer fixture", "Idempotency-Key": str(uuid.uuid4())})
                req.json = AsyncMock(return_value={"input": "example", "session_id": "momo-summary-test"})
                return (await gw.handle_post_run(req)).status

            a = configure("deepseek")
            gw._record_provider_issue("usage_limit_reached")
            self.assertEqual(a, pn.provider_scope(data, "custom", base_url="https://API.DEEPSEEK.COM:443/v1/"))
            for _ in range(3):
                self.assertIsNone(summary.next_job(store, provider_blocked=ctx.background_provider_paused(time.time())))
                self.assertEqual(await post(), 429)
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM summary_admissions").fetchone()[0], 0)
            gw._execute_direct_api_run.assert_not_awaited()
            b = configure("custom", "https://model.test/qwen")
            self.assertIsNotNone(summary.next_job(store, provider_blocked=ctx.background_provider_paused(time.time())))
            self.assertEqual(await post(), 202)
            self.assertNotEqual(b, pn.provider_scope(data, "custom", base_url="https://model.test/other"))
            pn.record_provider_issue(data, "HTTP 401", provider=b)
            configure("deepseek")
            self.assertEqual(await post(), 429)
            banner = pn.read_provider_notice(data)
            pn.clear_verified_provider(data, "custom", base_url="https://api.deepseek.com/v1")
            self.assertEqual(await post(), 202)
            self.assertEqual(pn.read_provider_notice(data)["id"], banner["id"])
            self.assertIsNotNone(pn.background_provider_hold(data, b))
            self.assertNotIn("model.test", pn._holds_path(data).read_text())

    async def test_automatic_schedulers_share_the_active_provider_circuit(self):
        with tempfile.TemporaryDirectory() as temp:
            gateway = SuperAgentGateway.__new__(SuperAgentGateway)
            gateway.data = Path(temp)
            gateway.dsh_provider = "codex"
            record_provider_issue(gateway.data, "usage_limit_reached", provider="codex")
            gateway.api_key = "fixture"
            for handler in (gateway.handle_regenerate_briefing, gateway.handle_refresh_today_todos,
                            gateway.handle_refresh_interest_reading, gateway.handle_generate_weekly_wrapped):
                denied = await handler(Mock(headers={}))
                self.assertEqual(denied.status, 401)
                response = await handler(Mock(headers={"Authorization": "Bearer fixture"}))
                self.assertEqual(response.status, 429)
                self.assertEqual(json.loads(response.body)["error"], {"code": "provider_wait", "kind": "quota"})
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
