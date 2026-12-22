"""Unit & integration tests for the DeepSeek Harness runtime and proactive bridge."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import AsyncMock, Mock, patch
import uuid

from aiohttp.test_utils import TestClient, TestServer

REPOSITORY = Path(__file__).resolve().parents[2]
for extra in (
    REPOSITORY / "Apps/MacApp/Runtime",
    REPOSITORY / "Apps/MacApp/Context",
    REPOSITORY / "Apps/MacApp/Access",
):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import momo_agent
from context_store import ContextStore, digest


def make_source_payload(title: str, texts: list[str], *, session_id: str | None = None) -> dict:
    lib = "11111111-1111-4111-8111-111111111111"
    dev = "22222222-2222-4222-8222-222222222222"
    sess = session_id or str(uuid.uuid4())
    spans = [
        {"id": str(uuid.uuid4()), "text": txt, "recorded_at": 1761897600.0 + idx * 10.0}
        for idx, txt in enumerate(texts)
    ]
    joined = "\n".join(s["text"] for s in spans)
    return {
        "library_id": lib,
        "session_id": sess,
        "device_id": dev,
        "generation": 1,
        "version": 1,
        "deleted": False,
        "title": title,
        "text_sha256": digest(joined),
        "spans": spans,
    }
from conversation_store import ProductStore
from momo_memory import MoMoMemory
from rtc_transport import permitted_route
from runtime_engine import engine_config_path, read_engine_config, write_engine_config
from superagent_gateway import BridgeStore, SuperAgentGateway
from superagent_runtime import prepare_dsh_instance, resolve_superagent_llm


class RecordingTriageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "Agent"
        conn = momo_agent.initialize(self.data, 19835)
        self.gateway = SuperAgentGateway(self.data, conn, python_executable=Path(sys.executable),
                                         base_env={}, manage_dsh=True)
        self.addCleanup(self.gateway.bridge.close)
        self.addCleanup(self.gateway.store.db.close)
        self.triage = self.gateway.recording_triage
        self.store = ContextStore(self.data / "context")
        self.addCleanup(self.store.close)

    def ingest(self, text):
        payload = make_source_payload("录音", [text])
        sid = self.store.sync_source(payload)["source_id"]
        self.assertEqual(len(self.gateway.ingest_context_sources(sid, force_flush=True)), 1)
        self.assertEqual(self.gateway.ingest_context_sources(sid, force_flush=True), [])
        return sid

    async def test_late_commits_screen_once_and_do_not_block_chat(self):
        payload = make_source_payload("录音", [])
        now = time.time()
        for i in range(5):
            payload["spans"].append(dict(id=str(uuid.uuid4()), recorded_at=now - 1200 + i * 60, text=f"闲聊第{i}段"))
            payload.update(version=i + 1, text_sha256=digest("\n".join(s["text"] for s in payload["spans"])))
            sid = self.store.sync_source(payload)["source_id"]
            self.assertEqual(self.gateway.ingest_context_sources(sid, now=now + i * 60), [])
        self.assertEqual(len(self.gateway.flush_pending_transcripts(now=now + 300)), 1)
        self.assertEqual(self.triage.status()["pending"], 1)
        self.gateway.bridge.enqueue_trigger(trigger_id="chat", kind="chat", thread_id="c", message_id="msg",
                                            text="直接提问", addressed=True, observed=False)
        self.assertEqual(self.gateway.bridge.list_triggers(0)[0][0]["text"], "直接提问")
        with patch("recording_triage._screen", return_value=Mock(text="PASS", usage={"total_tokens": 432})) as model:
            await self.triage.step()
            self.assertIsNone(await self.triage.step())
            model.assert_called_once()
            for i in range(5):
                self.assertIn(f"闲聊第{i}段", model.call_args.args[1])
            self.assertNotIn("直接提问", model.call_args.args[1])
        self.assertEqual(len(self.gateway.bridge.list_triggers(0)[0]), 1)
        self.assertEqual(self.triage.status()["tokens"], 432)

    async def test_incremental_updates_do_not_repeat_upgrade_while_full_scan_is_deferred(self):
        payload = make_source_payload("录音", [])
        start = time.time() - 1800
        with self.gateway.bridge.db:
            self.gateway.bridge.db.execute("DELETE FROM meta WHERE key='recording_observations_v2'")
        with patch("recording_triage._screen", return_value=Mock(text="PASS", usage=None)) as model:
            for i in range(15):
                now = start + 60 * i
                payload["spans"].append(dict(id=str(uuid.uuid4()), recorded_at=now - 1200, text=f"段落 {i}。"))
                payload.update(version=i + 1, text_sha256=digest("\n".join(s["text"] for s in payload["spans"])))
                sid = self.store.sync_source(payload)["source_id"]
                self.gateway.ingest_context_sources(sid, now=now)
                self.gateway.flush_pending_transcripts(now=now + 60)
                await self.triage.step()
        self.assertEqual(model.call_count, 3)
        self.assertIn("段落 14。", model.call_args.args[1])
        self.assertNotIn("段落 0。", model.call_args.args[1])

    def append_window(self, payload, at, *texts):
        for i, text in enumerate(texts):
            payload["spans"].append(dict(id=str(uuid.uuid4()), recorded_at=at+i, text=text))
        payload.update(version=payload["version"] + 1, text_sha256=digest("\n".join(s["text"] for s in payload["spans"])))
        sid = self.store.sync_source(payload)["source_id"]
        self.assertEqual(len(self.gateway.ingest_context_sources(sid, force_flush=True)), 1)

    async def test_implicit_decision_recovers_original_proposal_after_restart_and_backlog(self):
        from recording_triage import RecordingTriage
        payload = make_source_payload("讨论", [])
        start = time.time() - 1900
        proposal = "合肥门店先试三天，周四小林给采购结果，等您决定。"
        self.append_window(payload, start, "早上好。", "[同事] " + proposal, "开窗吧。")
        for i in range(1, 6):
            self.append_window(payload, start + i * 300, *[f"路边有棵树 {k}" for k in range(6)])
        self.append_window(payload, start + 1800, "行，就这么定了。")
        with patch("recording_triage._screen", return_value=Mock(text="PASS", usage=None)) as model:
            await self.triage.step()
            self.assertIn("[他人:同事] " + proposal, model.call_args.args[1])
        self.assertEqual(self.gateway.bridge.list_triggers(0)[0], [])
        restored = RecordingTriage(self.data, self.gateway.bridge, asyncio.Event())
        with patch("recording_triage._screen", return_value=Mock(text="PASS", usage=None)):
            for _ in range(5):
                await restored.step()
        with patch("recording_triage._screen", return_value=Mock(text="CONTEXT", usage=None)) as model:
            await restored.step()
            self.assertNotIn(proposal, model.call_args.args[1])
        event, = self.gateway.bridge.list_triggers(0)[0]
        self.assertIn("行，就这么定了。", event["text"])
        self.assertIn("[他人:同事] " + proposal, event["text"])
        self.assertIn("早上好。", event["text"])
        self.assertFalse(event["human"])
        self.assertEqual(restored.status()["handoffs"], 1)

    async def test_context_does_not_cross_sources_or_silence_and_invalid_verdict_cannot_drop_speech(self):
        payload = make_source_payload("讨论", [])
        start = time.time() - 2000
        self.append_window(payload, start, "展板得有人去取。")
        with patch("recording_triage._screen", return_value=Mock(text="PASS", usage=None)):
            await self.triage.step()
        self.append_window(make_source_payload("讨论", []), start + 10, "那就我吧。")
        self.append_window(payload, start + 1800, "行。")
        with patch("recording_triage._screen", return_value=Mock(text="PASS 999", usage=None)) as model:
            for _ in range(2):
                await self.triage.step()
                self.assertNotIn("展板", model.call_args.args[1])
        self.assertEqual(self.triage.status()["handoffs"], 2)
        for event in self.gateway.bridge.list_triggers(0)[0]:
            self.assertNotIn("展板", event["text"])

    async def test_ambiguous_response_recovers_middle_and_correction_but_not_future_speech(self):
        payload = make_source_payload("讨论", [])
        start = time.time() - 900
        middle = "完整条件：" + "交付细节" * 100 + "每次都要验收。"
        self.append_window(payload, start, "合肥试点由小林负责。", *[f"背景 {i}" for i in range(20)],
                           middle, *[f"讨论 {i}" for i in range(20)], "更正，周五交报告。")
        self.append_window(payload, start + 300, "好。", "嗯。", "对。", "谢谢。")
        self.append_window(payload, start + 500, "按刚才的办。")
        self.append_window(payload, start + 600, "未来才发生的事。")
        with patch("recording_triage._screen", side_effect=[
            Mock(text="PASS", usage=None), Mock(text="PASS", usage=None), Mock(text="", usage=None),
        ]) as model:
            for _ in range(3):
                await self.triage.step()
            self.assertNotIn(middle, model.call_args.args[1])
        event, = self.gateway.bridge.list_triggers(0)[0]
        text = event["text"]
        self.assertLess(text.index("合肥试点由小林负责。"), text.index(middle))
        self.assertLess(text.index(middle), text.index("更正，周五交报告。"))
        self.assertNotIn("未来才发生的事", text)
        self.assertEqual(text.count("谢谢。"), 1)

    async def test_complete_adjacent_utterance_and_no_history_fetch_for_clear_verdicts(self):
        payload = make_source_payload("讨论", [])
        start = time.time() - 600
        question = "采购的要求是" + "追加细节" * 100 + "可以吗？"
        self.append_window(payload, start, "更早的发言。", question)
        self.append_window(payload, start + 300, "周五签约。")
        with patch("recording_triage._prior_evidence") as lookup, patch(
            "recording_triage._screen", side_effect=[Mock(text=r, usage=None) for r in ("PASS", "KEEP")]
        ) as model:
            await self.triage.step()
            await self.triage.step()
            self.assertIn(question, model.call_args.args[1])
            self.assertNotIn("更早的发言。", model.call_args.args[1])
            lookup.assert_not_called()

    async def test_long_history_is_paged_instead_of_copied_into_every_handoff(self):
        from recording_triage import READ_HISTORY
        payload = make_source_payload("讨论", [])
        start = time.time() - 900
        self.append_window(payload, start - 1800, "另一个会议的内容。")
        self.append_window(payload, start, "本轮提议是延期两周。",
                           *[f"背景 {i}：" + "细节" * 80 for i in range(80)], "改为延期一周，行吗？")
        self.append_window(payload, start + 300, "那就这样。")
        self.append_window(payload, start + 400, "之后同步的内容。")
        with patch("recording_triage._screen", side_effect=[Mock(text=r, usage=None) for r in ("PASS", "PASS", "CONTEXT")]):
            await self.triage.step()
            await self.triage.step()
            await self.triage.step()
        event, = self.gateway.bridge.list_triggers(0)[0]
        self.assertIn(READ_HISTORY, event["text"])
        self.assertNotIn("背景 30", event["text"])
        pages, cursor = self.gateway._transcript_thread_messages(event["source_id"], message_id=event["id"])
        self.assertIn("那就这样。", pages[-1]["text"])
        self.assertTrue(cursor)
        while cursor:
            older, cursor = self.gateway._transcript_thread_messages(event["source_id"], message_id=event["id"], cursor=cursor)
            pages = older + pages
        recovered = "\n".join(page["text"] for page in pages)
        self.assertNotIn("另一个会议的内容", recovered)
        self.assertNotIn("之后同步的内容", recovered)
        self.assertLess(recovered.index("本轮提议是延期两周。"), recovered.index("背景 30"))
        self.assertLess(recovered.index("背景 30"), recovered.index("改为延期一周，行吗？"))

    async def test_later_reference_survives_coalescing_without_becoming_new_speech(self):
        from superagent_gateway import _split_transcript_trigger_text
        payload = make_source_payload("讨论", [])
        start = time.time() - 700
        self.append_window(payload, start, "还有一个风险。")
        self.append_window(payload, start + 300, "周五取回展板。", "一", "二", "三", "四")
        self.append_window(payload, start + 600, "那我去。")
        with patch("recording_triage._screen", side_effect=[Mock(text=r, usage=None) for r in ("KEEP", "PASS", "CONTEXT")]):
            for _ in range(3):
                await self.triage.step()
        self.assertEqual(self.gateway.bridge.coalesce_unpolled_transcripts(), 1)
        event, = self.gateway.bridge.list_triggers(0)[0]
        _, body, _, prior = _split_transcript_trigger_text(event["text"])
        self.assertIn("那我去。", "\n".join(body))
        self.assertNotIn("展板", "\n".join(body))
        self.assertEqual("\n".join(prior).count("周五取回展板。"), 1)

    async def test_long_recording_fits_configured_window_in_one_call(self):
        self.ingest("闲聊" * 2600 + "明早给客户方案")
        with patch("recording_triage.load_config", return_value={"model": {"context_length": 128000}}), patch(
            "recording_triage._screen", return_value=Mock(text="KEEP", usage=None)
        ) as model:
            await self.triage.step()
            model.assert_called_once()
            self.assertIn("明早给客户方案", model.call_args.args[1])

    async def test_long_recording_restart_preserves_tail_and_permissions(self):
        from recording_triage import RecordingTriage
        speech = "闲聊" * 2600 + "明早给客户方案"
        self.ingest(speech)
        parts = []

        def screen(data, prompt):
            part = json.loads(prompt)["recording"]
            parts.append(part)
            return Mock(text="KEEP" if "明早给客户方案" in part else "PASS", usage=None)

        with patch("recording_triage.load_config", return_value={"model": {"context_length": 8192}}), patch(
            "recording_triage._screen", side_effect=screen
        ):
            await self.triage.step()
            self.assertNotIn("明早给客户方案", parts[0])
            restored = RecordingTriage(self.data, self.gateway.bridge, asyncio.Event())
            while restored.status()["pending"]:
                await restored.step()
            self.assertIn(speech, "".join(parts))
            self.assertEqual(restored.status()["estimated_calls"], len(parts))
            self.assertEqual(restored.status()["handoffs"], 1)
        event, = self.gateway.bridge.list_triggers(0)[0]
        self.assertIn("明早给客户方案", event["text"])
        self.assertNotIn("addressed", event)
        self.assertFalse(event["human"])

    async def test_limit_stops_ambient_calls_but_not_direct_wake_or_open_ticket(self):
        from life_pulse import write_pulse_config
        write_pulse_config(self.data, {"recording_token_limit": 100_000})
        with self.triage.db:
            self.triage.db.execute("INSERT INTO recording_usage VALUES(?,99999,0,'pass')", (time.time(),))
        sid = self.ingest("闲聊")
        with patch("recording_triage._screen") as model:
            self.assertEqual(await self.triage.step(), 60)
            self.assertTrue(self.triage.status()["paused"])
            self.ingest("MoMo，帮我记一下明天要开会。")
            self.gateway._cached_tickets = [{"threads": ["momo:thread"], "state": "open"}]
            self.gateway._queue_recording(wake=False, trigger_id="update", kind="transcripts", thread_id="thread",
                                          message_id="update", text="改到周五", addressed=False, observed=True)
            self.assertEqual(len(self.gateway.bridge.list_triggers(0)[0]), 2)
            with self.triage.db:
                self.triage.db.execute("UPDATE recording_usage SET at=at-86401")
            with self.store.db:
                self.store.db.execute("UPDATE sources SET deleted=1 WHERE id=?", (sid,))
            await self.triage.step()
            self.assertEqual(self.triage.status()["pending"], 0)
            self.assertEqual(self.triage.status()["tokens"], 0)
            write_pulse_config(self.data, {"recording_token_limit": 0})
            self.ingest("新内容")
            self.assertIsNone(await self.triage.step())
            model.assert_not_called()

    async def test_default_keeps_delivering_after_many_handoffs_and_high_usage(self):
        from life_pulse import write_pulse_config
        self.assertIsNone(self.triage.status()["limit"])
        with patch("recording_triage._screen", return_value=Mock(text="KEEP", usage={"total_tokens": 20000})) as model:
            for i in range(20):
                self.ingest(f"新的改期安排 {i}")
                self.assertEqual(await self.triage.step(), 0)
        self.assertEqual(model.call_count, 20)
        self.assertEqual(len(self.gateway.bridge.list_triggers(0)[0]), 20)
        self.assertEqual(self.triage.status()["tokens"], 400000)
        self.assertEqual(self.triage.status()["handoffs"], 20)
        self.assertFalse(self.triage.status()["paused"])
        write_pulse_config(self.data, {"recording_token_limit": 123456})
        self.assertEqual(self.triage.status()["limit"], 123456)
        self.assertTrue(self.triage.status()["paused"])
        write_pulse_config(self.data, {"recording_token_limit": None})
        self.assertFalse(self.triage.status()["paused"])
        for invalid in (-1, True, "500", 1.1):
            with self.assertRaises(ValueError):
                write_pulse_config(self.data, {"recording_token_limit": invalid})

    def test_provider_usage_counts_cache_once(self):
        from types import SimpleNamespace
        from backends.direct_http.oneshot import _usage
        self.assertEqual(_usage(SimpleNamespace(usage=SimpleNamespace(total_tokens=123, cache_read_input_tokens=30))),
                         {"total_tokens": 123})
        self.assertEqual(_usage(SimpleNamespace(usage=SimpleNamespace(input_tokens=10, output_tokens=5,
                         cache_read_input_tokens=20, cache_creation_input_tokens=30))), {"total_tokens": 65})
        self.assertIsNone(_usage(SimpleNamespace(usage=None)))

    async def test_failure_retries_without_blocking_other_recordings_or_losing_the_original(self):
        self.ingest("先到的承诺")
        self.ingest("改期")
        with patch("recording_triage._screen", side_effect=[TimeoutError, Mock(text="?", usage=None)]):
            self.assertEqual(await self.triage.step(), 0)
            self.assertEqual(self.gateway.bridge.list_triggers(0)[0], [])
            self.assertEqual(await self.triage.step(), 0)
        event, = self.gateway.bridge.list_triggers(0)[0]
        self.assertIn("改期", event["text"])
        now = time.time()
        with patch("recording_triage._screen", side_effect=TimeoutError) as model:
            self.assertGreater(await self.triage.step(), 0)
            model.assert_not_called()
            for seconds in (61, 362):
                with patch("recording_triage.time.time", return_value=now + seconds):
                    await self.triage.step()
        self.assertEqual(self.triage.status()["failures"], 3)
        self.assertEqual(self.triage.status()["pending"], 1)
        with patch("recording_triage._screen", return_value=Mock(text="KEEP", usage=None)), \
             patch("recording_triage.time.time", return_value=now + 1863):
            await self.triage.step()
        self.assertEqual(self.triage.status()["pending"], 0)
        self.assertIn("先到的承诺", self.gateway.bridge.list_triggers(0)[0][-1]["text"])

    async def test_truncated_screen_backs_off_instead_of_failing_open(self):
        self.ingest("会议继续讨论方案细节")
        self.ingest("另一段讨论预算")
        with patch("recording_triage._prior_evidence") as lookup, patch(
            "recording_triage._screen",
            side_effect=[
                Mock(text="", finish_reason="length", usage={"total_tokens": 1024}),
                Mock(text="<think>正在反复思考这段录音是否重要但还没想完", finish_reason="", usage=None),
            ],
        ):
            self.assertEqual(await self.triage.step(), 0)
            self.assertGreater(await self.triage.step(), 0)
            lookup.assert_not_called()
        self.assertEqual(self.gateway.bridge.list_triggers(0)[0], [])
        status = self.triage.status()
        self.assertEqual(status["handoffs"], 0)
        self.assertEqual(status["failures"], 2)
        self.assertEqual(status["pending"], 2)
        self.assertGreater(status["tokens"], 1024)
        self.assertEqual(status["estimated_calls"], 1)

    async def test_triage_run_wakes_immediately_for_now_while_defer_buffered_and_handles_422_and_multipart_defer(self):
        from recording_triage import DEFER_FLUSH_CHARS, READ_HISTORY, _merge_deferred_events

        # 1. _merge_deferred_events preserves old + new metadata notes cleanly.
        m1 = {"trigger_id": "t1", "text": "[MoMo 同步录音转写 | source_id=s1 | 标题=会议]\n第一句\n[日期参考：2026-12-21]"}
        m2 = {"trigger_id": "t2", "text": "[MoMo 同步录音转写 | source_id=s1 | 标题=会议]\n第二句\n[近期相关工单：tk-1]"}
        merged = _merge_deferred_events(m1, m2)
        self.assertIn("第一句", merged["text"])
        self.assertIn("第二句", merged["text"])
        self.assertIn("[日期参考：2026-12-21]", merged["text"])
        self.assertIn("[近期相关工单：tk-1]", merged["text"])

        # 2. run() does NOT blind-sleep 30s when a DEFER item is buffered and an urgent NOW arrives.
        self.ingest("先聊聊长期想法")
        with patch("recording_triage._screen", return_value=Mock(text="DEFER", usage=None)):
            await self.triage.step()
        self.assertEqual(self.triage.status()["deferred_buffered"], 1)

        loop = asyncio.get_running_loop()
        woke = asyncio.Event()
        def fast_screen(_data, _prompt):
            loop.call_soon_threadsafe(woke.set)
            return Mock(text="NOW", usage=None)

        with patch("recording_triage._screen", side_effect=fast_screen):
            task = asyncio.create_task(self.triage.run(lambda: False))
            try:
                await asyncio.sleep(0.05)  # enter deferred timer wait
                self.ingest("紧急通知：会议提前到十分钟后！")
                await asyncio.wait_for(woke.wait(), timeout=2.0)
                for _ in range(40):
                    if self.triage.status()["pending"] == 0:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(self.triage.status()["pending"], 0)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        # 3. Deterministic 422 content rejection drops poisoned item without retrying or blocking.
        self.ingest("触发内容安全审核的敏感片段")
        with patch(
            "recording_triage._screen",
            side_effect=RuntimeError("Error code: 422 - {'error': {'type': 'unprocessable_entity_error', 'message': 'input new_sensitive (1026)'}}"),
        ):
            self.assertEqual(await self.triage.step(), 0)
        self.assertEqual(self.triage.status()["pending"], 0)
        self.assertEqual(self.triage.status()["failures"], 0)

        # 4. Backpressure overflow does NOT bypass active inferred ticket; stays bounded <= DEFER_FLUSH_CHARS.
        bp_payload = make_source_payload("长会背压", [])
        bp_sid = f"{bp_payload['library_id']}/{bp_payload['session_id']}"
        self.gateway._cached_tickets = [
            {"id": "tk-bp", "state": "running", "strength": "inferred", "threads": [f"momo:transcript:{bp_sid}:s0"]}
        ]
        base_ts = time.time() - 4000
        self.append_window(bp_payload, base_ts, "背景讨论" * 350)
        self.append_window(bp_payload, base_ts + 1200, "第二段很长的补充内容" * 200)
        before_trigs = len(self.gateway.bridge.list_triggers(0)[0])
        with patch("recording_triage._screen", return_value=Mock(text="DEFER", usage=None)):
            await self.triage.step()
            await self.triage.step()
        self.assertEqual(len(self.gateway.bridge.list_triggers(0)[0]), before_trigs)
        buf_row = self.triage.db.execute("SELECT payload FROM recording_deferred WHERE source_id=?", (bp_sid,)).fetchone()
        self.assertIsNotNone(buf_row)
        self.assertLessEqual(len(json.loads(buf_row["payload"])["text"]), DEFER_FLUSH_CHARS)

        # 5. Multi-part long recording with DEFER on chunk 0 still screens chunk 1 and promotes NOW.
        self.gateway._cached_tickets = []
        long_speech = ("平淡讨论" * 1800) + "\n紧接着线上告警，马上回滚！"
        self.ingest(long_speech)
        seen_parts: list[str] = []

        def screen_parts(_data, prompt):
            part = json.loads(prompt)["recording"]
            seen_parts.append(part)
            return Mock(text="NOW" if "线上告警" in part else "DEFER", usage=None)

        before_now = len(self.gateway.bridge.list_triggers(0)[0])
        with patch("recording_triage.load_config", return_value={"model": {"context_length": 8192}}), patch(
            "recording_triage._screen", side_effect=screen_parts
        ):
            while self.triage.status()["pending"]:
                await self.triage.step()
        self.assertGreaterEqual(len(seen_parts), 2)
        new_triggers = self.gateway.bridge.list_triggers(0)[0][before_now:]
        self.assertGreater(len(new_triggers), 0)
        self.assertTrue(any("线上告警" in ev["text"] for ev in new_triggers))
        _ = READ_HISTORY

    async def test_fast_slow_defer_coalesces_piggybacks_and_applies_same_source_backpressure(self):
        from recording_triage import DEFER_SILENCE_FLUSH_SECONDS

        payload = make_source_payload("产品讨论", [])
        start = time.time() - 600
        self.append_window(payload, start, "大家先聊聊 Q3 的几个备选方向。")
        self.append_window(payload, start + 60, "方向 A 偏向稳定性，方向 B 偏向速度。")

        # 1. DEFER chunks buffer & coalesce into recording_deferred without waking Master immediately.
        with patch("recording_triage._screen", return_value=Mock(text="DEFER", usage={"total_tokens": 200})):
            await self.triage.step()
            await self.triage.step()
        self.assertEqual(self.gateway.bridge.list_triggers(0)[0], [])
        self.assertEqual(self.triage.status()["deferred"], 2)
        self.assertEqual(self.triage.status()["deferred_buffered"], 1)

        # 2. Silence >= DEFER_SILENCE_FLUSH_SECONDS flushes ONE merged card.
        flushed = self.triage.flush_deferred(now=time.time() + DEFER_SILENCE_FLUSH_SECONDS + 1.0)
        self.assertEqual(flushed, 1)
        triggers = self.gateway.bridge.list_triggers(0)[0]
        self.assertEqual(len(triggers), 1)
        self.assertIn("方向 A 偏向稳定性", triggers[0]["text"])
        self.assertIn("Q3 的几个备选方向", triggers[0]["text"])

        # 3. NOW breaks through immediately and piggybacks another deferred recording onto the warm Master wake.
        sid_other = self.ingest("长远规划的零散想法")
        sid_urgent = self.ingest("等下三点会改到四点了，赶紧改日历")
        with patch(
            "recording_triage._screen",
            side_effect=[Mock(text="DEFER", usage=None), Mock(text="NOW", usage=None)],
        ):
            await self.triage.step()
            self.assertEqual(self.triage.status()["deferred_buffered"], 1)
            await self.triage.step()
        self.assertEqual(self.triage.status()["deferred_buffered"], 0)
        texts = "\n".join(ev["text"] for ev in self.gateway.bridge.list_triggers(0)[0])
        self.assertIn("三点会改到四点", texts)
        self.assertIn("长远规划的零散想法", texts)
        self.assertTrue(sid_other and sid_urgent)

        # 4. Same-source backpressure: an active inferred ticket on source_id defers KEEP, while NOW still passes.
        bp_payload = make_source_payload("同场评审", [])
        self.append_window(bp_payload, start + 120, "补充一条背景说明。")
        bp_sid = f"{bp_payload['library_id']}/{bp_payload['session_id']}"
        self.gateway._cached_tickets = [
            {
                "id": "tk-active",
                "state": "running",
                "strength": "inferred",
                "threads": [f"momo:transcript:{bp_sid}:s0"],
            }
        ]
        # New session segment (different thread, same source_id) triggers triage while tk-active is open.
        self.append_window(bp_payload, start + 2200, "这里有个非紧急的顺带补充。")
        with patch("recording_triage._screen", return_value=Mock(text="KEEP", usage=None)):
            await self.triage.step()  # earlier segment
            await self.triage.step()  # second segment under active inferred ticket -> backpressured
        self.assertGreaterEqual(self.triage.status()["deferred_buffered"], 1)

        self.append_window(bp_payload, start + 3500, "等等，线上刚刚报警了，立刻回滚！")
        before_count = len(self.gateway.bridge.list_triggers(0)[0])
        with patch("recording_triage._screen", return_value=Mock(text="NOW", usage=None)):
            await self.triage.step()
        after_triggers = self.gateway.bridge.list_triggers(0)[0]
        self.assertEqual(len(after_triggers), before_count + 1)
        self.assertIn("线上刚刚报警了", after_triggers[-1]["text"])


class RuntimeEngineConfigTests(unittest.TestCase):
    def test_upgrades_stock_prompt_parts_without_overwriting_custom_parts(self) -> None:
        from superagent_runtime import _upgrade_prompt_defaults
        old = {"scope": "old", "skills": {"removed": "legacy"}, "overrides": {
            "admission": {"text": "owner only"}, "handoff": {"text": "send"}, "work": {"text": "old"}}}
        current = {"scope": "custom", "skills": {"extra": "mine"}, "overrides": {
            "admission": {"text": "owner only", "base": "hash"}, "handoff": {"text": "my handoff"}}}
        new = {"scope": "new", "skills": {"new": "new"}, "overrides": {
            "admission": {"text": "read the record"}, "work": {"text": "new"}}}
        self.assertEqual(_upgrade_prompt_defaults(old, current, new), {
            "scope": "custom", "skills": {"extra": "mine", "new": "new"},
            "overrides": {"admission": {"text": "read the record"}, "handoff": {"text": "my handoff"}},
        })

    def test_connectors_skill_migration_keeps_custom_text_and_one_callable_name(self):
        from superagent_runtime import MOMO_PROMPT_CONFIG, _upgrade_prompt_defaults
        old = {"skills": {"connectors-setup": "old"}}
        new = {"skills": {"connectors": "new"}}
        self.assertEqual(_upgrade_prompt_defaults(old, old, new)["skills"], new["skills"])
        edited = {"skills": {"connectors-setup": "edited"}}
        self.assertEqual(_upgrade_prompt_defaults(old, edited, new)["skills"], {"connectors": "edited"})
        self.assertEqual(_upgrade_prompt_defaults(old, {"skills": {}}, new)["skills"], {})
        self.assertIn("connectors", MOMO_PROMPT_CONFIG["skills"])
        self.assertNotIn("connectors-setup", json.dumps(MOMO_PROMPT_CONFIG))

    def test_defaults_to_superagent_without_creating_files_and_persists_privately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19810)
            self.assertFalse(engine_config_path(data).exists())
            self.assertEqual(read_engine_config(data), {"engine": "superagent", "proactive_mode": "auto"})

            engine_config_path(data).write_text('{"engine":"hermes","proactive_mode":"observe"}')
            self.assertEqual(read_engine_config(data), {"engine": "superagent", "proactive_mode": "observe"})
            with patch.object(momo_agent, "_prepare_base_python"), patch("superagent_runtime.prepare_superagent") as prepare:
                momo_agent.prepare(data)
                self.assertEqual(prepare.call_args.args[0], data)
            with self.assertRaises(ValueError):
                write_engine_config(data, engine="hermes")
            updated = write_engine_config(data, proactive_mode="off")
            self.assertEqual(updated, {"engine": "superagent", "proactive_mode": "off"})
            self.assertEqual(engine_config_path(data).stat().st_mode & 0o777, 0o600)

            with self.assertRaises(ValueError):
                write_engine_config(data, engine="invalid")
            with self.assertRaises(ValueError):
                write_engine_config(data, proactive_mode="invalid")

    def test_seeding_keeps_adjusted_sources_and_refreshes_the_gateway_address(self):
        from superagent_runtime import DEFAULT_PROACTIVE_RULES, seed_superagent_orchestrator
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            (work.parent / "state").mkdir()
            settings = {
                "sources": [
                    {"id": "momo", "revision": 3, "value": {"enabled": True, "config": {
                        "bridgeUrl": "http://127.0.0.1:1234", "transcripts": "none", "lifeSignals": "all",
                        "chat": True, "pollIntervalMs": 900, "waitMs": 1000, "readPageSize": 12}}},
                    {"id": "github", "revision": 2, "value": {"enabled": True, "config": {"repository": "org/project"}}},
                ],
                "blocks": {
                    "policy": {"revision": 1, "value": {"rules": DEFAULT_PROACTIVE_RULES, "sources": {"momo": {
                        "allowed": [{"id": "owner"}], "bots": [{"id": "recorder"}], "admission": {}}}}},
                    "eval": {"revision": 1, "value": {"mode": "observe", "timeoutSeconds": 180}},
                    "executor": {"revision": 1, "value": {"directory": str(work)}},
                },
            }
            writes = []

            def request(port, method, path, payload=None, **kwargs):
                if method == "PUT":
                    writes.append((path, payload))
                    return {}
                return {
                    "/orchestrator/api/settings": settings,
                    "/orchestrator/api/prompts": {"current": {"revision": 4}},
                    "/orchestrator/api/state": {"health": {"runtime": {"state": "ready"}}},
                }[path]

            with patch("superagent_runtime.dsh_api_request", side_effect=request):
                seed_superagent_orchestrator(dsh_port=1235, gateway_port=5678, work_dir=work, proactive_mode="observe")
            self.assertEqual(writes, [("/orchestrator/api/settings/source:momo", {"revision": 3, "value": {
                "enabled": True, "config": {**settings["sources"][0]["value"]["config"],
                                            "bridgeUrl": "http://127.0.0.1:5678"}}})])

    def test_restarting_a_legacy_profile_keeps_user_plugins_and_their_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            momo_agent.initialize(data, 19831)
            (data / "profile/config.yaml").write_text(json.dumps(
                {"model": {"provider": "custom", "default": "local", "base_url": "http://127.0.0.1:19832/v1"}}
            ))
            installed = data / "runtime/superagent/node_modules"
            (installed / "my-bundle").mkdir(parents=True)
            profile = data / "superagent/dsh-home/profiles/momo"
            profile.mkdir(parents=True)
            (profile / "node_modules").symlink_to(installed)
            user_patch = "- id: my-bundle\n  disabled: true\n"
            (profile / "cordis.patch.yml").write_text(user_patch)
            (profile / "package.json").write_text(json.dumps({
                "dependencies": {"my-bundle": "1.0.0"}, "dsh": {"profile": {"bundles": ["my-bundle"]}},
            }))
            for port in (19833, 19834):
                instance = prepare_dsh_instance(data, python_executable=Path(sys.executable), dsh_port=port)
                self.assertIn("my-bundle", json.loads((profile / "package.json").read_text())["dsh"]["profile"]["bundles"])
                self.assertEqual((profile / "cordis.patch.yml").read_text(), user_patch)
                self.assertFalse((profile / "node_modules").is_symlink())
                self.assertTrue((profile / "node_modules/my-bundle").is_dir())
                runtime_patch = json.loads((instance["state_dir"] / "momo-runtime.patch.yml").read_text())
                self.assertEqual(next(e for e in runtime_patch if e["id"] == "webserver")["config"]["port"], port)

    def test_webrtc_route_allowlist_permits_proactive_endpoints(self) -> None:
        self.assertEqual(permitted_route("GET", "/momo/v1/proactive"), ("/momo/v1/proactive", False, False))
        self.assertEqual(permitted_route("POST", "/momo/v1/proactive"), ("/momo/v1/proactive", False, False))
        self.assertEqual(permitted_route("POST", "/momo/v1/proactive/ingest"), ("/momo/v1/proactive/ingest", False, False))
        self.assertEqual(permitted_route("GET", "/momo/v1/conversation/works"), ("/momo/v1/conversation/works", False, False))
        self.assertEqual(permitted_route("GET", "/momo/v1/conversation/works?limit=15"), ("/momo/v1/conversation/works?limit=15", False, False))
        self.assertEqual(
            permitted_route("GET", "/momo/v1/conversation/work/superagent%3At-101"),
            ("/momo/v1/conversation/work/superagent%3At-101", False, False),
        )
        self.assertEqual(
            permitted_route("GET", "/momo/v1/conversation/work/superagent:t-101"),
            ("/momo/v1/conversation/work/superagent:t-101", False, False),
        )
        self.assertIsNone(permitted_route("GET", "/momo/v1/conversation/work/..%2Fsecret"))
        self.assertIsNone(permitted_route("GET", "/momo/v1/proactive/ingest"))
        self.assertIsNone(permitted_route("GET", "/momo/internal/superagent/triggers"))


class ResolveSuperAgentLLMTests(unittest.TestCase):
    def _init_profile(self, tmp: str, model_cfg: dict, dotenv_text: str = "OPENAI_API_KEY=test-api-key\n") -> Path:
        data = Path(tmp) / "Agent"
        momo_agent.initialize(data, 19840)
        (data / "profile/config.yaml").write_text(json.dumps({"model": model_cfg}), encoding="utf-8")
        (data / "profile/.env").write_text(dotenv_text, encoding="utf-8")
        return data

    def test_google_gemini_custom_api_routes_to_native_google_generative_ai(self) -> None:
        cases = [
            ("https://generativelanguage.googleapis.com/v1beta/openai", "https://generativelanguage.googleapis.com/v1beta"),
            ("https://generativelanguage.googleapis.com/v1beta/openai/", "https://generativelanguage.googleapis.com/v1beta"),
            ("https://generativelanguage.googleapis.com/v1/openai", "https://generativelanguage.googleapis.com/v1"),
            ("https://generativelanguage.googleapis.com/v1beta/", "https://generativelanguage.googleapis.com/v1beta"),
            ("https://generativelanguage.googleapis.com", "https://generativelanguage.googleapis.com/v1beta"),
        ]
        for configured_url, expected_dsh_url in cases:
            with self.subTest(base_url=configured_url), tempfile.TemporaryDirectory() as tmp:
                data = self._init_profile(
                    tmp,
                    {"provider": "custom", "default": "gemini-4-hydrogen", "base_url": configured_url},
                )
                llm = resolve_superagent_llm(data)
                self.assertEqual(llm["dsh_provider"], "google")
                self.assertEqual(llm["model_id"], "gemini-4-hydrogen")
                # Keep the configured OpenAI-compat URL for Python OpenAI SDK background callers.
                self.assertEqual(llm["base_url"], configured_url)
                self.assertEqual(llm["env"], {"MOMO_LLM_API_KEY": "test-api-key"})
                self.assertEqual(
                    llm["providers_config"],
                    {
                        "google": {
                            "api": "google-generative-ai",
                            "baseURL": expected_dsh_url,
                            "apiKeyEnv": "MOMO_LLM_API_KEY",
                            "defaultMaxTokens": 65536,
                            "models": [
                                {
                                    "id": "gemini-4-hydrogen",
                                    "input": ["text", "image"],
                                    "reasoningEfforts": False,
                                }
                            ],
                        }
                    },
                )

        # Verify GEMINI_API_KEY fallback in profile .env and momo-runtime.patch.yml materialization.
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {
                    "provider": "custom",
                    "default": "gemini-4-hydrogen",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                },
                dotenv_text="GEMINI_API_KEY=gemini-dotenv-key\n",
            )
            instance = prepare_dsh_instance(data, python_executable=Path(sys.executable), dsh_port=19841)
            self.assertEqual(instance["dsh_provider"], "google")
            self.assertEqual(instance["llm_env"], {"MOMO_LLM_API_KEY": "gemini-dotenv-key"})
            patch_entries = json.loads((instance["state_dir"] / "momo-runtime.patch.yml").read_text(encoding="utf-8"))
            default_model = next(e for e in patch_entries if e["id"] == "agent-default-model")["config"]
            pi_ai_cfg = next(e for e in patch_entries if e["id"] == "llm-pi-ai")["config"]
            self.assertEqual(default_model, {"provider": "google", "model": "gemini-4-hydrogen"})
            self.assertEqual(pi_ai_cfg["providers"]["google"]["api"], "google-generative-ai")
            self.assertEqual(pi_ai_cfg["providers"]["google"]["baseURL"], "https://generativelanguage.googleapis.com/v1beta")

    def test_third_party_openai_compatible_endpoints_disable_store_compat(self) -> None:
        endpoints = [
            ("https://api.deepseek.com/v1", "deepseek-chat", 128_000),
            ("https://openrouter.ai/api/v1", "google/gemini-2.5-pro", 1_048_576),
            ("http://127.0.0.1:11434/v1", "qwen3:32b", None),
        ]
        for base_url, model_id, expected_ctx in endpoints:
            with self.subTest(base_url=base_url), tempfile.TemporaryDirectory() as tmp:
                data = self._init_profile(
                    tmp,
                    {"provider": "custom", "default": model_id, "base_url": base_url},
                )
                llm = resolve_superagent_llm(data)
                self.assertEqual(llm["dsh_provider"], "momo-custom")
                self.assertEqual(llm["base_url"], base_url)
                self.assertEqual(llm["wire_api"], "openai-completions")
                provider_cfg = llm["providers_config"]["momo-custom"]
                self.assertEqual(provider_cfg["api"], "openai-completions")
                self.assertEqual(provider_cfg["baseURL"], base_url)
                self.assertEqual(provider_cfg["compat"], {"supportsStore": False})
                self.assertEqual(provider_cfg["streamIdleTimeoutMs"], 120_000)
                expected_model = {"id": model_id, "input": ["text", "image"]}
                if expected_ctx is not None:
                    expected_model["contextWindow"] = expected_ctx
                self.assertEqual(provider_cfg["models"], [expected_model])

    def test_catalog_backed_model_adaptation_and_legacy_128k_upgrade(self) -> None:
        from backends.direct_http.oneshot import run_direct_http_oneshot
        from backends.protocols import OneshotRequest
        from model_catalog import resolve_custom_model_profile

        # 1. Direct MiniMax `/v1` auto-upgrades to native `anthropic-messages` (`/anthropic`) with 1M context and 65,536 maxTokens cap.
        with tempfile.TemporaryDirectory() as tmp:
            from provider_notice import provider_scope

            data = self._init_profile(
                tmp,
                {
                    "provider": "custom",
                    "default": "MiniMax-M3.1-Flash",
                    "base_url": "https://api.minimaxi.com/v1",
                    "context_length": 128000,
                },
            )
            llm = resolve_superagent_llm(data)
            self.assertEqual(llm["dsh_provider"], "momo-custom")
            self.assertEqual(llm["wire_api"], "anthropic-messages")
            self.assertEqual(llm["base_url"], "https://api.minimaxi.com/anthropic")
            self.assertEqual(llm["context_window"], 1_000_000)
            provider_cfg = llm["providers_config"]["momo-custom"]
            self.assertEqual(provider_cfg["api"], "anthropic-messages")
            self.assertEqual(provider_cfg["baseURL"], "https://api.minimaxi.com/anthropic")
            self.assertEqual(provider_cfg["models"][0]["contextWindow"], 1_000_000)
            self.assertNotIn("supportsStore", provider_cfg.get("compat", {}))
            self.assertEqual(provider_cfg["defaultMaxTokens"], 65_536)

            # Provider scope hashes `/v1`, `/anthropic`, and `/anthropic/v1` identically (no split-brain holds).
            scope_cfg = provider_scope(data)
            scope_v1 = provider_scope(data, "custom", base_url="https://api.minimaxi.com/v1")
            scope_ant = provider_scope(data, "custom", base_url="https://api.minimaxi.com/anthropic")
            scope_ant_v1 = provider_scope(data, "custom", base_url="https://api.minimaxi.com/anthropic/v1")
            self.assertEqual(scope_cfg, scope_v1)
            self.assertEqual(scope_v1, scope_ant)
            self.assertEqual(scope_ant, scope_ant_v1)

            # Overseas `api.minimax.io/v1` also upgrades to `https://api.minimax.io/anthropic`.
            io_profile = resolve_custom_model_profile(
                "MiniMax-M3.1-Flash",
                base_url="https://api.minimax.io/v1",
                model_cfg={"default": "MiniMax-M3.1-Flash"},
            )
            self.assertEqual(io_profile.wire_api, "anthropic-messages")
            self.assertEqual(io_profile.dsh_base_url, "https://api.minimax.io/anthropic")
            self.assertEqual(io_profile.default_max_tokens, 65_536)

        # 1b. Explicit `api: "openai-completions"` opt-out stays on OpenAI Chat Completions and honors maxTokens cap.
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {
                    "provider": "custom",
                    "default": "MiniMax-M3.1-Flash",
                    "base_url": "https://api.minimaxi.com/v1",
                    "api": "openai-completions",
                    "context_length": 128000,
                },
            )
            llm = resolve_superagent_llm(data)
            self.assertEqual(llm["wire_api"], "openai-completions")
            self.assertEqual(llm["base_url"], "https://api.minimaxi.com/v1")
            provider_cfg = llm["providers_config"]["momo-custom"]
            self.assertEqual(provider_cfg["compat"], {"supportsStore": False})
            self.assertEqual(provider_cfg["defaultMaxTokens"], 65_536)

            # OpenAI Chat Completions oneshot always forwards max_tokens (even >= 4096) and captures finish_reason.
            fake_openai_resp = Mock(
                choices=[Mock(message=Mock(content="DONE"), finish_reason="length")],
                usage=Mock(prompt_tokens=100, completion_tokens=4096, total_tokens=4196, prompt_tokens_details=None),
            )
            fake_openai_client = Mock()
            fake_openai_client.__enter__ = Mock(return_value=fake_openai_client)
            fake_openai_client.__exit__ = Mock(return_value=False)
            fake_openai_client.chat.completions.create.return_value = fake_openai_resp
            with patch("openai.OpenAI", return_value=fake_openai_client):
                res = run_direct_http_oneshot(data, OneshotRequest(prompt="summarize", max_tokens=4096, usage_source="summary"))
            self.assertEqual(res.text, "DONE")
            self.assertEqual(res.finish_reason, "length")
            self.assertEqual(fake_openai_client.chat.completions.create.call_args.kwargs["max_tokens"], 4096)

        # 2. Explicit `context_length_explicit: True` honors 128000 without upgrading.
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {
                    "provider": "custom",
                    "default": "MiniMax-M3.1-Flash",
                    "base_url": "https://api.minimaxi.com/v1",
                    "context_length": 128000,
                    "context_length_explicit": True,
                },
            )
            llm = resolve_superagent_llm(data)
            self.assertEqual(llm["providers_config"]["momo-custom"]["models"][0]["contextWindow"], 128_000)

        # 3. Custom `/anthropic` endpoints detect `anthropic-messages`, strip trailing `/v1`, skip thinking blocks, and capture stop_reason.
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {
                    "provider": "custom",
                    "default": "MiniMax-M3.1-Flash",
                    "base_url": "https://api.minimaxi.com/anthropic/v1",
                    "context_length": 128000,
                },
            )
            llm = resolve_superagent_llm(data)
            self.assertEqual(llm["dsh_provider"], "momo-custom")
            self.assertEqual(llm["wire_api"], "anthropic-messages")
            self.assertEqual(llm["base_url"], "https://api.minimaxi.com/anthropic")
            provider_cfg = llm["providers_config"]["momo-custom"]
            self.assertEqual(provider_cfg["api"], "anthropic-messages")
            self.assertEqual(provider_cfg["baseURL"], "https://api.minimaxi.com/anthropic")
            self.assertEqual(provider_cfg["models"][0]["contextWindow"], 1_000_000)
            self.assertNotIn("supportsStore", provider_cfg.get("compat", {}))

            fake_resp = Mock(
                content=[Mock(type="thinking", thinking="internal chain"), Mock(type="text", text="OK")],
                stop_reason="end_turn",
                usage=Mock(input_tokens=10, output_tokens=2, cache_read_input_tokens=80, cache_creation_input_tokens=0),
            )
            fake_client = Mock()
            fake_client.__enter__ = Mock(return_value=fake_client)
            fake_client.__exit__ = Mock(return_value=False)
            fake_client.messages.create.return_value = fake_resp
            with patch("anthropic_transport.build_anthropic_client", return_value=fake_client) as mock_client, \
                 patch("anthropic_transport.build_anthropic_kwargs", return_value={"model": "MiniMax-M3.1-Flash", "messages": [], "max_tokens": 256}):
                res = run_direct_http_oneshot(data, OneshotRequest(prompt="ping", max_tokens=256, usage_source="triage"))
            self.assertEqual(res.text, "OK")
            self.assertEqual(res.finish_reason, "end_turn")
            mock_client.assert_called_once()
            self.assertEqual(mock_client.call_args.args[1], "https://api.minimaxi.com/anthropic")
            self.assertEqual(mock_client.call_args.kwargs["timeout"], 90.0)

        # 4. Bundled pi-ai catalog lookup inherits offered compat fields and strips withheld DSH fields.
        with tempfile.TemporaryDirectory() as tmp:
            cat_dir = Path(tmp) / "providers_data"
            cat_dir.mkdir()
            (cat_dir / "zai-coding-cn.json").write_text(json.dumps({
                "openai-completions": {
                    "chat:glm-5.3": {
                        "id": "glm-5.3",
                        "api": "openai-completions",
                        "baseUrl": "https://open.bigmodel.cn/api/coding/paas/v4",
                        "contextWindow": 1_000_000,
                        "maxTokens": 131_072,
                        "type": "chat",
                        "compat": {
                            "supportsStore": False,
                            "maxTokensField": "max_tokens",
                            "thinkingFormat": "zai",
                            "supportsStrictMode": True,
                            "zaiToolStream": True,
                            "sendSessionAffinityHeaders": True,
                        },
                    }
                }
            }), encoding="utf-8")
            resolved = resolve_custom_model_profile(
                "glm-5.3",
                base_url="https://open.bigmodel.cn/api/coding/paas/v4",
                model_cfg={"provider": "custom", "default": "glm-5.3", "context_length": 128000},
                catalog_dirs=[cat_dir],
            )
            self.assertEqual(resolved.context_window, 1_000_000)
            self.assertEqual(resolved.default_max_tokens, 65_536)
            self.assertEqual(resolved.compat, {
                "supportsStore": False,
                "maxTokensField": "max_tokens",
                "thinkingFormat": "zai",
                "supportsStrictMode": True,
            })
            # Same model behind a generic relay inherits contextWindow/maxTokens, NOT vendor-specific compat.
            relayed = resolve_custom_model_profile(
                "z-ai/glm-5.3",
                base_url="https://my-relay.example/v1",
                model_cfg={"provider": "custom", "default": "z-ai/glm-5.3"},
                catalog_dirs=[cat_dir],
            )
            self.assertEqual(relayed.context_window, 1_000_000)
            self.assertEqual(relayed.compat, {"supportsStore": False})

    def test_superagent_runtime_loads_standalone_via_spec_from_file_location(self) -> None:
        # Mirrors Scripts/bundle-mac-runtime.py loading superagent_runtime.py in an isolated
        # interpreter without Apps/MacApp/Runtime pre-added to sys.path.
        probe = (
            "import importlib.util, pathlib, sys; "
            "repo = pathlib.Path(sys.argv[1]); "
            "bundle_spec = importlib.util.spec_from_file_location('bundle_mac_runtime', repo / 'Scripts/bundle-mac-runtime.py'); "
            "bundle_mod = importlib.util.module_from_spec(bundle_spec); "
            "bundle_spec.loader.exec_module(bundle_mod); "
            "sa = bundle_mod.load_module('bundle_superagent_runtime', repo / 'Apps/MacApp/Runtime/superagent_runtime.py'); "
            "assert callable(sa.resolve_superagent_llm); "
            "assert sa.model_context_window({'default': 'MiniMax-M3.1-Flash', 'context_length': 128000}) == 1_000_000"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", probe, str(REPOSITORY)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Standalone load failed:\nstdout={proc.stdout}\nstderr={proc.stderr}")

    def test_official_openai_custom_api_keeps_openai_responses_without_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {"provider": "custom", "default": "gpt-5.4", "base_url": "https://api.openai.com/v1"},
            )
            llm = resolve_superagent_llm(data)
            self.assertEqual(llm["dsh_provider"], "momo-custom")
            provider_cfg = llm["providers_config"]["momo-custom"]
            self.assertEqual(provider_cfg["api"], "openai-responses")
            self.assertEqual(provider_cfg["baseURL"], "https://api.openai.com/v1")
            self.assertNotIn("compat", provider_cfg)

    def test_momo_custom_forwards_validated_context_length_and_preserves_builtin_catalogs(self) -> None:
        # 1. Valid integer and digit-string context_length forward to momo-custom models[0].contextWindow & runtime patch.
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {
                    "provider": "custom",
                    "default": "deepseek-chat",
                    "base_url": "https://api.deepseek.com/v1",
                    "context_length": 128000,
                },
            )
            llm = resolve_superagent_llm(data)
            self.assertEqual(
                llm["providers_config"]["momo-custom"]["models"],
                [{"id": "deepseek-chat", "input": ["text", "image"], "contextWindow": 128000}],
            )
            instance = prepare_dsh_instance(data, python_executable=Path(sys.executable), dsh_port=19842)
            patch_entries = json.loads((instance["state_dir"] / "momo-runtime.patch.yml").read_text(encoding="utf-8"))
            pi_ai_cfg = next(e for e in patch_entries if e["id"] == "llm-pi-ai")["config"]
            self.assertEqual(pi_ai_cfg["providers"]["momo-custom"]["models"][0]["contextWindow"], 128000)
            compaction_cfg = next(e for e in patch_entries if e["id"] == "compaction-basic")["config"]
            self.assertEqual(
                compaction_cfg,
                {"summarizationProvider": "momo-custom", "summarizationModel": "deepseek-chat"},
            )

        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {
                    "provider": "custom",
                    "default": "gpt-5.4",
                    "base_url": "https://api.openai.com/v1",
                    "context_length": "200000",
                },
            )
            llm = resolve_superagent_llm(data)
            self.assertEqual(llm["providers_config"]["momo-custom"]["models"][0]["contextWindow"], 200000)

        # 2. Explicit deepseek provider defaults to 128000 when context_length is absent and honors valid overrides.
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(tmp, {"provider": "deepseek", "default": "deepseek-chat"})
            llm = resolve_superagent_llm(data)
            self.assertEqual(llm["dsh_provider"], "momo-custom")
            self.assertEqual(llm["providers_config"]["momo-custom"]["models"][0]["contextWindow"], 128000)

        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(tmp, {"provider": "deepseek", "default": "deepseek-chat", "context_length": 65536})
            llm = resolve_superagent_llm(data)
            self.assertEqual(llm["providers_config"]["momo-custom"]["models"][0]["contextWindow"], 65536)

        # 3. Malformed, boolean, non-positive, out-of-range, and non-finite context_length values are safely ignored.
        from superagent_runtime import _parse_custom_context_window

        for bad in (0, -1, 4095, 10_000_001, "128k", "1e5", True, False, 128000.5, "inf", "", "١٢٨٠٠٠"):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as tmp:
                data = self._init_profile(
                    tmp,
                    {
                        "provider": "custom",
                        "default": "qwen3:32b",
                        "base_url": "http://127.0.0.1:11434/v1",
                        "context_length": bad,
                    },
                )
                llm = resolve_superagent_llm(data)
                self.assertNotIn("contextWindow", llm["providers_config"]["momo-custom"]["models"][0])
        for non_finite in (float("inf"), float("-inf"), float("nan")):
            self.assertIsNone(_parse_custom_context_window(non_finite))

        # 4. Built-in catalog providers (google, openai-codex, anthropic) keep catalog contextWindow defaults untouched.
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {
                    "provider": "custom",
                    "default": "gemini-4-hydrogen",
                    "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "context_length": 128000,
                },
            )
            google_llm = resolve_superagent_llm(data)
            self.assertEqual(google_llm["dsh_provider"], "google")
            self.assertNotIn("contextWindow", google_llm["providers_config"]["google"]["models"][0])

        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {"provider": "openai-codex", "default": "gpt-5.4", "context_length": 128000},
                dotenv_text="",
            )
            with patch(
                "model_setup.resolve_credentials",
                return_value={"api_key": "codex-token", "base_url": "https://chatgpt.com/backend-api"},
            ):
                codex = resolve_superagent_llm(data)
            self.assertNotIn("contextWindow", codex["providers_config"]["openai-codex"]["models"][0])

        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(
                tmp,
                {"provider": "anthropic", "default": "claude-sonnet-4-6", "context_length": 128000},
                dotenv_text="",
            )
            with patch(
                "model_setup.resolve_credentials",
                return_value={"api_key": "sk-ant-oat01-token", "base_url": "https://api.anthropic.com"},
            ):
                claude = resolve_superagent_llm(data)
            self.assertNotIn("contextWindow", claude["providers_config"]["anthropic"]["models"][0])

    def test_codex_and_claude_providers_remain_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(tmp, {"provider": "openai-codex", "default": "gpt-5.4"}, dotenv_text="")
            with patch(
                "model_setup.resolve_credentials",
                return_value={"api_key": "codex-token", "base_url": "https://chatgpt.com/backend-api"},
            ):
                codex = resolve_superagent_llm(data)
            self.assertEqual(codex["dsh_provider"], "openai-codex")
            self.assertEqual(codex["providers_config"]["openai-codex"]["baseURL"], "https://chatgpt.com/backend-api")
            self.assertNotIn("compat", codex["providers_config"]["openai-codex"])

        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(tmp, {"provider": "anthropic", "default": "claude-sonnet-4-6"}, dotenv_text="")
            with patch(
                "model_setup.resolve_credentials",
                return_value={"api_key": "sk-ant-oat01-token", "base_url": "https://api.anthropic.com"},
            ):
                claude_oauth = resolve_superagent_llm(data)
            self.assertEqual(claude_oauth["dsh_provider"], "anthropic")
            self.assertEqual(claude_oauth["env"], {"ANTHROPIC_OAUTH_TOKEN": "sk-ant-oat01-token"})
            self.assertNotIn("apiKeyEnv", claude_oauth["providers_config"]["anthropic"])
            self.assertNotIn("compat", claude_oauth["providers_config"]["anthropic"])

        with tempfile.TemporaryDirectory() as tmp:
            data = self._init_profile(tmp, {"provider": "anthropic", "default": "claude-sonnet-4-6"}, dotenv_text="")
            with patch(
                "model_setup.resolve_credentials",
                return_value={"api_key": "sk-ant-api03-key", "base_url": "https://api.anthropic.com"},
            ):
                claude_key = resolve_superagent_llm(data)
            self.assertEqual(claude_key["dsh_provider"], "anthropic")
            self.assertEqual(claude_key["env"], {"MOMO_LLM_API_KEY": "sk-ant-api03-key"})
            self.assertEqual(claude_key["providers_config"]["anthropic"]["apiKeyEnv"], "MOMO_LLM_API_KEY")

    def test_provider_notice_maps_google_and_momo_custom_to_custom(self) -> None:
        from provider_notice import build_provider_notice, canonical_provider

        self.assertEqual(canonical_provider("google"), "custom")
        self.assertEqual(canonical_provider("momo-custom"), "custom")
        self.assertEqual(build_provider_notice("auth", provider="google")["title"], "自定义 API 密钥需要更新")
        self.assertEqual(build_provider_notice("auth", provider="momo-custom")["title"], "自定义 API 密钥需要更新")


class SharedContextAndMemoryCLITests(unittest.TestCase):
    def test_momo_cli_shares_recordings_and_momo_memories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19820)
            cstore = ContextStore(data / "context")
            try:
                synced = cstore.sync_source(
                    make_source_payload("架构讨论", ["下周一把 SuperAgent 主动特性合并进主线。"])
                )
            finally:
                cstore.close()

            cli = str(REPOSITORY / "Apps/MacApp/Runtime/momo_cli.py")
            search_out = json.loads(
                subprocess.check_output([sys.executable, cli, "--data-dir", str(data), "search", "SuperAgent"], text=True)
            )
            self.assertEqual(len(search_out["matches"]), 1)
            self.assertEqual(search_out["matches"][0]["source_id"], synced["source_id"])

            add_out = json.loads(
                subprocess.check_output(
                    [sys.executable, cli, "--data-dir", str(data), "remember", "--target", "user", "用户偏好三段式精简纪要"],
                    text=True,
                )
            )
            self.assertTrue(add_out.get("success"))

            # Verify the CLI and shared notebook see the same entry.
            notebook_items = MoMoMemory(data).list()["items"]
            self.assertEqual(len(notebook_items), 1)
            self.assertIn("三段式精简纪要", notebook_items[0]["text"])


class ChatResultTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.connection = momo_agent.initialize(self.data, 19830)
        self.open_gateway()

    def open_gateway(self):
        with patch("superagent_gateway._allocate_loopback_port", return_value=19840):
            self.gateway = SuperAgentGateway(self.data, self.connection, python_executable=Path(sys.executable),
                                             base_env=momo_agent.child_environment(self.data), manage_dsh=False)
        self.addCleanup(self.gateway.bridge.close)
        self.addCleanup(self.gateway.store.db.close)
        self.db = self.gateway.bridge.db

    async def submit(self, **extra):
        body = {"operation_id": str(uuid.uuid4()), "content": "核对", **extra}
        response = await self.gateway._handle_post_message(Mock(json=AsyncMock(return_value=body), headers={}))
        turn = json.loads(response.body)
        return self.db.execute("SELECT * FROM triggers WHERE run_id=?", (turn["run_id"],)).fetchone()

    def send(self, trigger, **extra):
        reply = {"ticket_id": "check", "id": trigger["id"], "text": "已核实。",
                 "channel": {"thread": trigger["thread_id"], "address": {"messageId": trigger["message_id"]}}}
        self.assertEqual(self.gateway._deliver_outbound({**reply, **extra}).status, 200)

    def status(self, trigger):
        return self.db.execute("SELECT status FROM chat_runs WHERE run_id=?", (trigger["run_id"],)).fetchone()[0]

    async def test_linked_corrections_keep_evidence_and_wait_for_worker_acceptance(self):
        from aiohttp import web
        parent = await self.submit(content="优化一下")
        self.send(parent, kind="acknowledgement")
        ticket = {"id": "check", "chatOriginTriggerId": parent["id"], "state": "open", "strength": "explicit",
                  "attention": {"id": "approval", "triggerId": parent["id"], "question": "是否允许发送？"}}
        self.gateway._apply_dsh_projections({}, [ticket], [])
        self.assertEqual(self.status(parent), "waiting_for_input")
        args = dict(content="用 6.3", target_run_id=parent["run_id"], execution_generation=1)
        for invalid in ({"work_id": "other"}, {"execution_generation": 2}):
            with self.assertRaises(web.HTTPConflict):
                await self.submit(**{**args, **invalid})
        model = await self.submit(**args)
        for wrong_ticket in ("other", None):
            response = self.gateway._deliver_outbound({
                "id": "wrong", "kind": "acknowledgement", "ticket_id": wrong_ticket, "text": "已接收",
                "channel": {"thread": model["thread_id"], "address": {"messageId": model["message_id"]}},
            })
            self.assertEqual(response.status, 410)
        operation = str(uuid.uuid4())
        correction = dict(operation_id=operation, content="用 Codex CLI 跑 6.3", target_run_id=model["run_id"])
        cli = await self.submit(**correction)
        await self.submit(**correction)
        events, _, _ = self.gateway.bridge.list_triggers(0)
        self.assertEqual([event["text"] for event in events], ["优化一下", "用 6.3", "用 Codex CLI 跑 6.3"])
        self.assertEqual([event.get("parent_id") for event in events], [None, parent["message_id"], model["message_id"]])
        self.assertEqual({event["thread_id"] for event in events}, {parent["thread_id"]})
        self.assertEqual(set(self.gateway.store.message_states().values()), {"pending"})
        ticket["acceptedSteerTriggerIds"] = [model["id"], cli["id"]]
        self.gateway._apply_dsh_projections({}, [ticket], [])
        self.assertEqual(set(self.gateway.store.message_states().values()), {"applied"})
        self.assertEqual([tuple(row) for row in self.db.execute(
            "SELECT ticket_id,status FROM chat_runs ORDER BY seq")], [("check", "waiting_for_input")] * 3)
        self.send(parent, id="result", result_outcome="completed")
        closed = {**ticket, "state": "ended", "attention": None, "ended": {"outcome": "completed"}, "resultDelivery": "sent"}
        self.gateway._apply_dsh_projections({}, [closed], [])
        await self.submit(**correction)
        self.assertEqual([self.status(t) for t in (parent, model, cli)], ["completed"] * 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 3)
        self.assertEqual(set(self.gateway.store.message_states().values()), {"applied"})

    async def test_unaccepted_turns_get_one_receipt_without_replaying_a_correction(self):
        parent = await self.submit()
        child = await self.submit(target_run_id=parent["run_id"])
        idle = {"state": "ready", "detail": "Nothing waiting"}
        decisions = [{"kind": "ignore", "triggerIds": [t["id"]]} for t in (parent, child)]
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            for _ in range(2):
                self.gateway._apply_dsh_projections({"health": {"assessment": idle, "relay": idle}}, [], decisions)
        self.assertEqual(self.gateway.store.message_states(), {child["message_id"]: "not_applied"})
        self.assertEqual([self.status(t) for t in (parent, child)], ["failed", "failed"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 2)
        self.assertEqual([tuple(r) for r in self.gateway.store.db.execute(
            "SELECT run_id,content FROM messages WHERE role='assistant' ORDER BY seq")], [
            (parent["run_id"], "这条请求未能确认受理，请重新发送。"),
            (child["run_id"], "这条补充消息未被原任务接收。"),
        ])
        self.assertEqual(self.gateway.bridge.list_triggers(0)[0], [])

    async def test_unpolled_request_expires_only_when_idle_and_cannot_dispatch_after_receipt(self):
        request = await self.submit()
        idle = {"state": "ready", "detail": "Nothing waiting"}
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            self.gateway._apply_dsh_projections({}, [], [])
            self.assertEqual(self.status(request), "queued")
            self.gateway._apply_dsh_projections({"health": {"assessment": idle, "relay": idle}}, [], [])
        self.assertEqual(self.status(request), "failed")
        self.assertEqual(self.gateway.bridge.list_triggers(0)[0], [])
        self.assertEqual(self.gateway.store.db.execute(
            "SELECT content FROM messages WHERE role='assistant' AND run_id=?", (request["run_id"],)
        ).fetchone()[0], "这条请求未能确认受理，请重新发送。")

    async def test_pending_answer_timeout_cannot_be_masked_by_an_ack_and_sent_parent_result(self):
        parent = await self.submit()
        query = await self.submit(target_run_id=parent["run_id"], content="审阅了吗？")
        self.send(query, id="ack", kind="acknowledgement")
        self.send(parent, result_outcome="completed")
        ticket = {"id": "check", "state": "ended", "ended": {"outcome": "completed"}, "resultDelivery": "sent",
                  "chatOriginTriggerId": parent["id"], "acceptedSteerTriggerIds": [query["id"]],
                  "pendingAnswerTriggerIds": [query["id"]]}
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            self.gateway._apply_dsh_projections({}, [ticket], [])
        self.assertEqual([self.status(t) for t in (parent, query)], ["completed", "failed"])
        self.assertEqual(self.gateway.store.db.execute(
            "SELECT content FROM messages WHERE role='assistant' AND run_id=? ORDER BY seq DESC", (query["run_id"],)
        ).fetchone()[0], "这条补充消息没有收到单独答复。")

    async def test_unlinked_routed_followup_settles_completed_when_worker_accepts_steer(self):
        parent = await self.submit(content="排查邮件")
        followup = await self.submit(content="补充：也查一下昨天的邮件")
        self.send(parent, id="ack-parent", kind="acknowledgement", text="我去查邮件。")
        self.send(followup, id="ack-followup", kind="acknowledgement", text="好，一起查昨天的邮件。")
        self.send(parent, id="result-parent", result_outcome="completed", text="都核查完了。")
        ticket = {
            "id": "check",
            "state": "ended",
            "ended": {"outcome": "completed"},
            "resultDelivery": "sent",
            "chatOriginTriggerId": parent["id"],
            "acceptedSteerTriggerIds": [followup["id"]],
        }
        decisions = [
            {"kind": "ignore", "triggerIds": [followup["id"]], "reason": [{"code": "routed", "values": {"ticket": "check"}}]},
        ]
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            self.gateway._apply_dsh_projections({}, [ticket], decisions)
        self.assertEqual([self.status(t) for t in (parent, followup)], ["completed", "completed"])
        assistant_texts = [
            row[0]
            for row in self.gateway.store.db.execute(
                "SELECT content FROM messages WHERE role='assistant' AND run_id=?",
                (followup["run_id"],),
            ).fetchall()
        ]
        self.assertNotIn("这条补充消息没有收到单独答复。", assistant_texts)

    async def test_covered_by_ignore_settles_only_when_sibling_has_verified_response(self):
        concrete = await self.submit(content="帮我看看这张截图")
        greeting = await self.submit(content="嗨？")
        self.send(concrete, id="ans-concrete", ticket_id=None, text="我在，截图我看完了。")
        idle = {"state": "ready", "detail": "Nothing waiting"}
        decisions = [
            {"kind": "ignore", "triggerIds": [concrete["id"]], "reason": [{"code": "said", "values": {"text": "Answered"}}]},
            {"kind": "ignore", "triggerIds": [greeting["id"]], "reason": [{"code": "coveredBy", "values": {"trigger": concrete["id"]}}]},
        ]
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            self.gateway._apply_dsh_projections({"health": {"assessment": idle, "relay": idle}}, [], decisions)
        self.assertEqual([self.status(t) for t in (concrete, greeting)], ["completed", "completed"])
        self.assertEqual(
            self.gateway.store.db.execute(
                "SELECT count(*) FROM messages WHERE role='assistant' AND run_id=?",
                (greeting["run_id"],),
            ).fetchone()[0],
            0,
        )

        # Unverified or failed sibling must NOT falsely complete an unanswered greeting.
        unreplied_sibling = await self.submit(content="另一条未回复消息")
        orphan_greeting = await self.submit(content="在吗？")
        bad_decisions = [
            {"kind": "ignore", "triggerIds": [unreplied_sibling["id"]], "reason": [{"code": "said", "values": {"text": "No reply"}}]},
            {"kind": "ignore", "triggerIds": [orphan_greeting["id"]], "reason": [{"code": "coveredBy", "values": {"trigger": unreplied_sibling["id"]}}]},
        ]
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            self.gateway._apply_dsh_projections({"health": {"assessment": idle, "relay": idle}}, [], bad_decisions)
        self.assertEqual([self.status(t) for t in (unreplied_sibling, orphan_greeting)], ["failed", "failed"])
        self.assertEqual(
            self.gateway.store.db.execute(
                "SELECT content FROM messages WHERE role='assistant' AND run_id=?",
                (orphan_greeting["run_id"],),
            ).fetchone()[0],
            "这条请求未能确认受理，请重新发送。",
        )

    async def test_progress_and_later_question_do_not_close_or_redirect_the_task(self):
        parent = await self.submit()
        self.send(parent, id="progress", intermediate=True, text="已完成初稿，等待审阅。")
        self.assertEqual(self.status(parent), "started")
        query = await self.submit(target_run_id=parent["run_id"], content="审阅了吗？")
        self.send(query, id="query-ack", kind="acknowledgement")
        ticket = {"id": "check", "chatOriginTriggerId": parent["id"], "state": "open", "strength": "explicit"}
        blocked = {**ticket, "stage": "person", "action": "blocked", "actions": {"retry": True}}
        self.gateway.dsh_ready = True
        with patch("superagent_gateway.dsh_api_request") as dispatch:
            await self.gateway._recover_interrupted_tickets({}, [blocked])
            dispatch.assert_not_called()
        self.gateway.dsh_ready = False
        self.gateway._apply_dsh_projections({}, [blocked], [])
        self.assertEqual(self.status(parent), "waiting_for_input")
        work = self.gateway._project_ticket_work(blocked, allow_ended=False)
        self.assertEqual((work["origin_run_id"], work["report_state"]), (parent["run_id"], "blocked"))
        for stage in ("idle", "person"):
            self.gateway._apply_dsh_projections({}, [{**ticket, "stage": stage, "action": "review"}], [])
            self.assertEqual(self.status(parent), "started")
        for channel, tid in (({"thread": parent["thread_id"]}, "check"),
                             ({"thread": query["thread_id"], "address": {"messageId": query["message_id"]}}, "other")):
            self.assertEqual(self.gateway._deliver_outbound({"id": "wrong", "ticket_id": tid,
                "channel": channel, "text": "错误投递"}).status, 410)
        ended = {**ticket, "state": "ended", "ended": {"outcome": "failed", "reason": "workerResultMissing"},
                 "pendingAnswerTriggerIds": [query["id"]]}
        for _ in range(2):
            self.gateway._apply_dsh_projections({}, [ended], [])
        self.assertEqual([self.status(t) for t in (parent, query)], ["failed", "started"])
        self.send(query, id="answer", text="尚未审阅。")
        self.send(query, id="answer", text="尚未审阅。")
        self.assertEqual([tuple(row) for row in self.gateway.store.db.execute(
            "SELECT run_id,content FROM messages WHERE role='assistant' ORDER BY seq")][-2:], [
            (parent["run_id"], "这次任务已停止，但没有可确认的结果。"), (query["run_id"], "尚未审阅。"),
        ])

    async def test_intermediate_answer_emits_push_and_idle_ticket_projects_external_wait(self):
        parent = await self.submit(content="看看可不可以让 codex 提个 PR")
        self.send(parent, id="pr-339-answer", intermediate=True, text="Codex 已提交 PR #339，两项检查通过，待审查。")
        # Intermediate milestone reply keeps the chat run active while still notifying the phone via APNs push.
        self.assertEqual(self.status(parent), "started")
        push_row = self.gateway.store.db.execute(
            "SELECT event_key, kind, preview FROM push_events WHERE event_key=?",
            ("terminal:superagent:pr-339-answer",),
        ).fetchone()
        self.assertIsNotNone(push_row)
        self.assertEqual(push_row["kind"], "final")
        self.assertIn("PR #339", push_row["preview"])

        # An open ticket whose worker is parked in `stage='idle'` (waiting on external PR review)
        # must project `wait_reason='external'` instead of looking like an actively running task.
        idle_ticket = {
            "id": "check",
            "title": "核查「今日」反馈学习，若有缺口用 Codex 修复并提 PR",
            "chatOriginTriggerId": parent["id"],
            "state": "open",
            "stage": "idle",
            "strength": "explicit",
            "createdAt": "2026-12-14T11:19:15.762Z",
            "updatedAt": "2026-12-14T11:35:16.630Z",
        }
        work = self.gateway._project_ticket_work(idle_ticket, allow_ended=False)
        self.assertIsNotNone(work)
        self.assertEqual(work["native_state"], "idle")
        self.assertEqual(work["wait_reason"], "external")

    def test_owner_correction_and_cli_guidance_is_versioned(self):
        from superagent_runtime import MOMO_PROMPT_CONFIG
        parts = MOMO_PROMPT_CONFIG["overrides"]
        for phrase in ("读到并接纳更正后", "不授权外发", "codex --version", "精确模型标识", "不静默换模型", "等待审阅人"):
            self.assertIn(phrase, parts["runtime/worker"]["text"])
        self.assertIn("等待审批或受阻", parts["runtime/dispatch"]["text"])
        for phrase in ("Active Sessions & Tickets Board", "orchestrator_session", "orchestrator_ticket_manage",
                       "rotate_main", "supersedes_ticket_ids"):
            self.assertIn(phrase, parts["runtime/orchestrator"]["text"])

    async def test_transient_recovery_grace_window_and_stale_attention_expiry(self):
        from provider_notice import classify_provider_issue
        overloaded = "LlmError: Codex error: Our servers are currently overloaded. Please try again later."
        self.assertEqual((classify_provider_issue(overloaded) or {}).get("kind"), "rate_limit")
        for recoverable in (
            overloaded,
            "LlmError: WebSocket closed 1006",
            "LlmError: WebSocket closed before response.completed (code=1006, reason=none)",
            "LlmError: pi-ai stream idle timeout after 300000ms",
        ):
            self.assertTrue(self.gateway._can_recover_ticket({"action": "failed", "summary": recoverable}), recoverable)
        for non_recoverable in (
            "Provided authentication token is expired. Please try signing in again.",
            "You have no credits remaining. Add credits to continue.",
            "401 Unauthorized: WebSocket closed 1006",
            "HTTP 403 Forbidden: socket hang up",
            "PrepareFailed: The prepare command failed: timeout after 60s",
            "[code=AUTH status=401] LlmError: WebSocket closed",
            "[code=QUOTA] LlmError: Rate limit",
        ):
            self.assertFalse(self.gateway._can_recover_ticket({"action": "failed", "summary": non_recoverable}), non_recoverable)

        # Failed ticket with pendingAnswerTriggerIds passes graceMs to settle-failure;
        # even during provider backoff hold, stale expiry and recover=False settlement still execute,
        # and expired ticket IDs are returned so stale snapshots cannot deliver expired attention questions.
        self.gateway.dsh_ready = True
        calls = []
        def fake_api(port, method, path, body=None, timeout=4.0):
            calls.append((method, path, body))
            return {"outcome": "unchanged"} if path.endswith("/settle-failure") else {"closed": True}

        fresh_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        stale_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 90_000))
        tickets = [
            {
                "id": "failed-with-answer", "state": "open", "action": "failed", "actions": {"retry": True},
                "updatedAt": fresh_iso, "assignments": 1, "pendingAnswerTriggerIds": ["momo:u1"],
                "summary": "Provided authentication token is expired.",
            },
            {
                "id": "transient-during-hold", "state": "open", "action": "failed", "actions": {"retry": True},
                "updatedAt": fresh_iso, "assignments": 1,
                "summary": "LlmError: WebSocket closed 1006",
            },
            {
                "id": "fresh-attention", "state": "open", "updatedAt": fresh_iso,
                "attention": {"id": "a1", "question": "确认吗？"},
            },
            {
                "id": "stale-attention", "state": "open", "updatedAt": stale_iso,
                "attention": {"id": "a2", "question": "两天前的老确认"},
            },
            {
                "id": "stale-blocked", "state": "open", "action": "blocked", "chatOriginTriggerId": "momo:u2",
                "updatedAt": stale_iso, "actions": {"retry": True},
            },
            {
                "id": "stale-idle", "state": "open", "stage": "idle", "undelivered": 0,
                "updatedAt": stale_iso,
            },
            {
                "id": "stale-pr-backed", "state": "open", "stage": "idle", "undelivered": 0,
                "openFollowsCount": 1, "updatedAt": stale_iso,
            },
        ]
        with patch("superagent_gateway.dsh_api_request", side_effect=fake_api), \
             patch.object(self.gateway, "_background_hold", return_value=True):
            expired_ids = await self.gateway._recover_interrupted_tickets({}, tickets)
        self.gateway.dsh_ready = False

        self.assertEqual(expired_ids, {"stale-attention", "stale-blocked", "stale-idle"})
        self.assertIn(("POST", "/orchestrator/api/tickets/failed-with-answer/settle-failure", {
            "updatedAt": fresh_iso, "assignments": 1, "recover": False, "graceMs": 45_000,
        }), calls)
        # During provider hold, even a transient failure settles with recover=False (no LLM retry spend).
        self.assertIn(("POST", "/orchestrator/api/tickets/transient-during-hold/settle-failure", {
            "updatedAt": fresh_iso, "assignments": 1, "recover": False,
        }), calls)
        self.assertIn(("POST", "/orchestrator/api/tickets/stale-attention/close", {
            "outcome": "dropped", "reason": "staleAttentionExpired", "expectedUpdatedAt": stale_iso,
        }), calls)
        self.assertIn(("POST", "/orchestrator/api/tickets/stale-blocked/close", {
            "outcome": "dropped", "reason": "staleAttentionExpired", "expectedUpdatedAt": stale_iso,
        }), calls)
        self.assertIn(("POST", "/orchestrator/api/tickets/stale-idle/close", {
            "outcome": "dropped", "reason": "staleAttentionExpired", "expectedUpdatedAt": stale_iso,
        }), calls)
        self.assertFalse(any("fresh-attention" in path for _, path, _ in calls))
        self.assertFalse(any("stale-pr-backed" in path for _, path, _ in calls))

        # Stopped close with pending closing note stays started until delivery, then result_outcome='cancelled' marks run cancelled.
        stopped_run = await self.submit()
        route = {"kind": "accept", "triggerIds": [stopped_run["id"]], "ticketId": "closed-with-note"}
        self.gateway._apply_dsh_projections({}, [{
            "id": "closed-with-note", "state": "ended", "strength": "explicit",
            "ended": {"outcome": "stopped", "reason": "User cancelled"}, "resultDelivery": "pending",
        }], [route])
        self.assertEqual(self.status(stopped_run), "started")
        self.send(stopped_run, id="closing-note-1", ticket_id="closed-with-note",
                  text="好的，我把这张任务停掉啦。", result_outcome="cancelled")
        self.assertEqual(self.status(stopped_run), "cancelled")

        # Stale-expired / superseded dropped tickets transition explicit chat_run to cancelled rather than falsely completed.
        expired_run = await self.submit()
        self.gateway._apply_dsh_projections({}, [{
            "id": "expired-ticket", "state": "ended", "strength": "explicit",
            "ended": {"outcome": "dropped", "reason": "staleAttentionExpired"},
        }], [{"kind": "accept", "triggerIds": [expired_run["id"]], "ticketId": "expired-ticket"}])
        self.assertEqual(self.status(expired_run), "cancelled")

        # Cancelling an already-polled linked steer stops its parent ticket even without an accept decision of its own,
        # and _settle_steer self-heals store.db even if bridge.db was already settled on a prior partial attempt.
        parent = await self.submit()
        steer = await self.submit(target_run_id=parent["run_id"])
        self.gateway.bridge.list_triggers(0)  # marks both polled
        with self.gateway.bridge.db:
            self.gateway.bridge.db.execute("UPDATE chat_runs SET ticket_id='parent-ticket' WHERE run_id=?", (parent["run_id"],))
            self.gateway.bridge.db.execute(
                "UPDATE chat_runs SET status='cancelled', cancel_requested=1, delivery_state='not_applied' WHERE run_id=?",
                (steer["run_id"],),
            )
        # Simulate bridge.db settled while store.db is still pending -> _settle_steer replays idempotently.
        steer_row = self.gateway.bridge.db.execute("SELECT * FROM chat_runs WHERE run_id=?", (steer["run_id"],)).fetchone()
        self.gateway._settle_steer(steer_row, "not_applied")
        self.assertEqual(self.gateway.store.message_states().get(steer["message_id"]), "not_applied")

        stop_calls = []
        def fake_stop(port, method, path, body=None, timeout=4.0):
            stop_calls.append((method, path))
            return {"stopped": True}
        self.gateway.dsh_ready = True
        with patch("superagent_gateway.dsh_api_request", side_effect=fake_stop):
            cancelled_tickets = await self.gateway._reconcile_cancelled_tickets(
                [{"id": "parent-ticket", "state": "open"}], [],
            )
        self.gateway.dsh_ready = False
        self.assertEqual(cancelled_tickets, {"parent-ticket"})
        self.assertIn(("POST", "/orchestrator/api/tickets/parent-ticket/stop"), stop_calls)

        # Direct projection paths (/works, /proactive) must never deliver a >24h stale attention question.
        stale_turn = await self.submit()
        fresh_turn = await self.submit()
        self.gateway._apply_dsh_projections({}, [
            {
                "id": "stale-direct-attention", "state": "open", "strength": "explicit",
                "chatOriginTriggerId": stale_turn["id"], "updatedAt": stale_iso,
                "attention": {"id": "att-stale-direct", "question": "两天前的陈旧确认，绝不能再推送"},
            },
            {
                "id": "fresh-direct-attention", "state": "open", "strength": "explicit",
                "chatOriginTriggerId": fresh_turn["id"], "updatedAt": fresh_iso,
                "attention": {"id": "att-fresh-direct", "question": "刚刚发起的新确认，应正常推送"},
            },
        ], [
            {"kind": "accept", "triggerIds": [stale_turn["id"]], "ticketId": "stale-direct-attention"},
            {"kind": "accept", "triggerIds": [fresh_turn["id"]], "ticketId": "fresh-direct-attention"},
        ])
        stale_msgs = self.gateway.store.db.execute(
            "SELECT content FROM messages WHERE run_id=? AND role='assistant'", (stale_turn["run_id"],),
        ).fetchall()
        fresh_msgs = self.gateway.store.db.execute(
            "SELECT content FROM messages WHERE run_id=? AND role='assistant'", (fresh_turn["run_id"],),
        ).fetchall()
        self.assertEqual(stale_msgs, [])
        self.assertEqual(len(fresh_msgs), 1)
        self.assertIn("刚刚发起的新确认", fresh_msgs[0]["content"])

        # Direct outbound replay of a >24h stale attention message must also return 410 without publishing or pushing.
        stale_outbound_resp = self.gateway._deliver_outbound({
            "id": "outbox-stale-attention-replay",
            "kind": "reply",
            "ticket_id": "stale-direct-attention",
            "attention_id": "att-stale-direct",
            "text": "两天前的陈旧确认，绝不能再推送",
            "channel": {"thread": stale_turn["thread_id"], "address": {"messageId": stale_turn["message_id"]}},
        })
        self.assertEqual(stale_outbound_resp.status, 410)
        self.assertEqual(self.gateway.store.db.execute(
            "SELECT content FROM messages WHERE run_id=? AND role='assistant'", (stale_turn["run_id"],),
        ).fetchall(), [])

        # A late/reordered failed receipt from a superseded retry attempt must never overwrite an already completed turn.
        completed_turn = await self.submit()
        self.send(completed_turn, id="retry-verified-result", ticket_id="retry-ticket",
                  text="重试成功，已交付结果。", result_outcome="completed")
        self.assertEqual(self.status(completed_turn), "completed")
        late_fail_resp = self.gateway._deliver_outbound({
            "id": "stale-attempt1-failure",
            "kind": "reply",
            "ticket_id": "retry-ticket",
            "text": "第一次尝试失败了。",
            "result_outcome": "failed",
            "channel": {"thread": completed_turn["thread_id"], "address": {"messageId": completed_turn["message_id"]}},
        })
        self.assertEqual(late_fail_resp.status, 410)
        self.assertEqual(self.status(completed_turn), "completed")
        completed_msgs = [
            row["content"] for row in self.gateway.store.db.execute(
                "SELECT content FROM messages WHERE run_id=? AND role='assistant' ORDER BY seq",
                (completed_turn["run_id"],),
            ).fetchall()
        ]
        self.assertEqual(completed_msgs, ["重试成功，已交付结果。"])

    async def test_steer_settles_only_its_resolved_ticket_on_first_projection(self):
        ticket = {"id": "check", "state": "ended", "strength": "explicit",
                  "ended": {"outcome": "completed"}, "resultDelivery": "sent"}
        for owner, expected in (("other", "started"), ("check", "completed")):
            parent = await self.submit()
            steer = await self.submit(target_run_id=parent["run_id"])
            self.send(steer, ticket_id=owner)
            route = {"kind": "ignore", "triggerIds": [parent["id"]],
                     "reason": [{"code": "routed", "values": {"ticket": "check"}}]}
            self.gateway._apply_dsh_projections({}, [ticket], [route])
            self.assertEqual(self.status(parent), expected)
            self.assertEqual(self.status(steer), "completed")

    async def test_sent_parent_result_does_not_settle_unread_steer_or_attachment(self):
        parent = await self.submit()
        steer = await self.submit(target_run_id=parent["run_id"])
        attached = await self.submit()
        for child in (steer, attached):
            self.send(child, kind="acknowledgement", id="ack-" + child["id"])
        self.send(parent)
        ticket = {"id": "check", "state": "ended", "strength": "explicit",
                  "ended": {"outcome": "completed"}, "resultDelivery": "sent"}
        self.gateway._apply_dsh_projections({}, [ticket], [])
        self.assertEqual([self.status(t) for t in (parent, steer, attached)], ["completed", "started", "started"])
        self.send(steer)
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            self.gateway._apply_dsh_projections({}, [ticket], [])
        self.assertEqual([self.status(t) for t in (steer, attached)], ["completed", "failed"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 3)

    async def test_legacy_failed_answer_beats_fallback_and_survives_delayed_relay(self):
        for late in (False, True):
            turn = await self.submit()
            self.send(turn, kind="acknowledgement", id="ack-" + turn["id"])
            ticket = {"id": "check", "state": "ended", "strength": "explicit", "ended": {"outcome": "failed"},
                      "pendingAnswerTriggerIds": [turn["id"]], "summary": "/private/internal"}
            self.gateway._apply_dsh_projections({}, [ticket], [])
            self.assertEqual(self.status(turn), "started")
            if late:
                with patch("superagent_gateway.time.time", return_value=time.time() + 121):
                    self.gateway._apply_dsh_projections({}, [ticket], [])
                self.assertEqual(self.status(turn), "failed")
            for _ in range(2):
                self.send(turn, result_outcome="failed", text="核实了两项。")
            messages = [r[0] for r in self.gateway.store.db.execute(
                "SELECT content FROM messages WHERE run_id=? AND role='assistant' ORDER BY seq", (turn["run_id"],))]
            self.assertEqual(messages[-1], "核实了两项。")
            self.assertEqual(len(messages), 3 if late else 2)
            self.assertEqual(self.status(turn), "failed")

    async def test_pre_upgrade_failure_answer_already_in_outbox_survives_restart(self):
        turn = await self.submit()
        self.send(turn, kind="acknowledgement", id="ack")
        self.gateway.bridge.close()
        self.gateway.store.db.close()
        self.open_gateway()
        ticket = {"id": "check", "state": "ended", "strength": "explicit",
                  "ended": {"outcome": "failed", "by": "executor"}}
        self.gateway._apply_dsh_projections({}, [ticket], [])
        self.assertEqual(self.status(turn), "started")
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            self.gateway._apply_dsh_projections({}, [ticket], [])
        self.assertEqual(self.status(turn), "failed")
        self.assertEqual(self.gateway._deliver_outbound({
            "ticket_id": "check", "id": "unrelated", "text": "旧转述",
            "channel": {"thread": turn["thread_id"], "address": {"messageId": turn["message_id"]}},
        }).status, 410)
        # Before the upgrade, the answer had only its deterministic reply ID and no outcome field.
        text = "已核实两项。"
        key = json.dumps(["reply", turn["id"], text], ensure_ascii=False, separators=(",", ":"))
        self.send(turn, id=hashlib.sha256(key.encode()).hexdigest()[:32], text=text)
        self.assertEqual(self.status(turn), "failed")
        self.assertEqual(self.gateway.store.db.execute("SELECT content FROM messages ORDER BY seq DESC LIMIT 1").fetchone()[0], text)

    async def test_pre_upgrade_answer_keeps_observed_failure_after_reassignment(self):
        turn = await self.submit()
        self.send(turn, kind="acknowledgement", id="ack")
        failed = {"id": "check", "state": "ended", "strength": "explicit",
                  "ended": {"outcome": "failed", "by": "executor"}}
        with patch("superagent_gateway.time.time", return_value=time.time() + 121):
            self.gateway._apply_dsh_projections({}, [failed], [])
        self.assertEqual(self.status(turn), "failed")
        self.gateway.bridge.close()
        self.gateway.store.db.close()
        self.open_gateway()
        running = {"id": "check", "state": "open", "strength": "explicit", "action": "running"}
        self.gateway._apply_dsh_projections({}, [running], [])
        text = "这次只核实了两项。"
        key = json.dumps(["reply", turn["id"], text], ensure_ascii=False, separators=(",", ":"))
        reply_id = hashlib.sha256(key.encode()).hexdigest()[:32]
        self.gateway._cached_tickets.append({**running, "id": "other"})
        self.assertEqual(self.gateway._deliver_outbound({
            "ticket_id": "other", "id": reply_id, "text": text,
            "channel": {"thread": turn["thread_id"], "address": {"messageId": turn["message_id"]}},
        }).status, 410)
        for _ in range(2):
            self.send(turn, id=reply_id, text=text)
        self.assertEqual(self.status(turn), "failed")
        self.assertEqual(self.gateway.store.db.execute(
            "SELECT count(*) FROM messages WHERE content=?", (text,)).fetchone()[0], 1)

    async def test_multi_owner_fanout_waits_without_retry_until_handback(self):
        turn = await self.submit()
        with self.db:
            self.db.execute("UPDATE triggers SET polled_at=?", (time.time() - 300,))
            self.db.execute("UPDATE chat_runs SET updated_at=updated_at-300")
        idle = {"state": "ready", "detail": "Nothing waiting"}
        disposition = {"fanout": ["context", "one", "two"], "handbacks": []}

        def fetch(port, method, path, **kwargs):
            if path.endswith("/state"):
                return {"health": {"assessment": idle, "relay": idle}}
            if "/decisions?" in path:
                return {"items": list(decisions)}
            if "/threads/" in path:
                return {"context": ["context"], "timeline": [{"id": turn["id"], "disposition": disposition}]}
            if path.endswith("/tickets/two"):
                return {"id": "two", "state": "open"}
            return {"items": []}

        with patch("superagent_gateway.dsh_api_request", side_effect=fetch):
            for decisions in ([], [{"kind": "unavailable", "triggerIds": [turn["id"]]}]):
                self.gateway._apply_dsh_projections(*self.gateway._fetch_dsh_snapshots())
                self.assertEqual(tuple(self.db.execute(
                    "SELECT ticket_id, execution_generation FROM chat_runs").fetchone()), (None, 1))
                self.assertIn(self.status(turn), ("queued", "started"))
            self.gateway.bridge.close()
            self.gateway.store.db.close()
            self.open_gateway()
            with patch("superagent_gateway.time.time", return_value=time.time() + 301):
                self.gateway._apply_dsh_projections({"health": {"assessment": idle, "relay": idle}}, [], decisions)
            self.assertEqual(self.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 1)
            disposition["handbacks"].append({"ticketId": "one"})
            self.gateway._apply_dsh_projections(*self.gateway._fetch_dsh_snapshots())
        self.assertEqual(tuple(self.db.execute(
            "SELECT ticket_id, execution_generation, wait_reason FROM chat_runs").fetchone()), ("two", 1, None))
        self.assertEqual(self.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 1)

    async def test_batched_unavailable_routes_only_matching_trigger_and_recovers_other_fanout(self):
        first, second = await self.submit(), await self.submit()
        with self.db:
            self.db.execute("UPDATE triggers SET polled_at=?", (time.time() - 300,))
        idle = {"state": "ready", "detail": "Nothing waiting"}
        decision = {"kind": "unavailable", "triggerIds": [first["id"], second["id"]],
                    "reason": [{"code": "routed", "triggerId": first["id"], "values": {"ticket": "one"}}]}
        routes = self.gateway._decisions_by_trigger([{"kind": "unavailable", "triggerIds": [first["id"]]}, decision])
        self.assertEqual(routes[first["id"]]["ticketId"], "one")
        self.assertNotIn("ticketId", routes[second["id"]])

        def fetch(port, method, path, **kwargs):
            if path.endswith("/state"):
                return {"health": {"assessment": idle, "relay": idle}}
            if "/decisions?" in path:
                return {"items": [decision]}
            if "/threads/" in path:
                return {"decisions": [decision], "timeline": [{"id": second["id"], "disposition": {"fanout": ["two"]}}]}
            if path.endswith("/tickets/one"):
                with urllib.error.HTTPError(path, 404, "gone", {}, None) as error:
                    raise RuntimeError("retired") from error
            if path.endswith("/tickets/two"):
                return {"id": "two", "state": "open"}
            return {"items": []}
        with patch("superagent_gateway.dsh_api_request", side_effect=fetch):
            self.gateway._apply_dsh_projections(*self.gateway._fetch_dsh_snapshots())
        self.assertEqual([tuple(r) for r in self.db.execute(
            "SELECT ticket_id, execution_generation FROM chat_runs ORDER BY seq")], [("one", 1), ("two", 1)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 2)

    async def test_delayed_result_keeps_original_outcome_after_resume(self):
        first, second = await self.submit(), await self.submit()
        running = {"id": "check", "state": "open", "action": "running"}
        self.gateway._apply_dsh_projections({}, [running], [])
        self.send(first, result_outcome="failed")
        self.gateway._apply_dsh_projections({}, [running], [])
        self.assertEqual(self.status(first), "failed")
        self.gateway._apply_dsh_projections({}, [{"id": "check", "ended": {"outcome": "failed"}}], [])
        self.send(second, result_outcome="completed")
        self.assertEqual(self.status(second), "completed")


class SuperAgentGatewayBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_snapshot_pages_runs_without_advancing_the_event_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            conn = momo_agent.initialize(data, 19830)
            gateway = SuperAgentGateway(data, conn, python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            session = gateway.store.identity['root']
            old_operation = str(uuid.uuid4())
            gateway.store.accept(old_operation, 'old supplement', 'owner', target='run-0', generation=1, work_id=session)
            with gateway.store.db:
                gateway.store.db.execute("UPDATE inputs SET delivery_state='not_applied' WHERE operation_id=?", (old_operation,))
            with gateway.bridge.db:
                gateway.bridge.db.executemany('''INSERT INTO chat_runs(run_id,session_id,work_id,title,status,created_at,updated_at,operation_id)
                    VALUES(?,?,?,?,?,?,?,?)''', (
                    (f'run-{n}', session, f'work-{n}', '研究资料和计划回顾' * 7, 'started' if n == 0 else 'completed', n, n,
                     old_operation if n == 1 else None) for n in range(7000)
                ))
                plan = gateway.bridge.db.execute("EXPLAIN QUERY PLAN SELECT * FROM chat_runs WHERE status IN ('queued','started','waiting_for_input') ORDER BY seq DESC")
                self.assertIn('USING INDEX chat_runs_active_seq', ' '.join(row[3] for row in plan))

            archive = base64.b64encode(b'x' * (3 * 1024**2)).decode()
            attachment = {'kind': 'file', 'id': 'archive', 'name': 'report.zip', 'data': archive}
            image = {'kind': 'image', 'id': 'image', 'name': 'chart.png', 'data': base64.b64encode(b'x' * 1024**2).decode()}
            ids = [gateway.store.append_assistant(str(n), 'delivery', n, attachments=attachments)
                   for n, attachments in enumerate(([attachment], [attachment, image]))]
            path = '/momo/v1/conversation'
            auth = {'Authorization': f'Bearer {gateway.api_key}'}
            anchor = gateway.store.events.cursor
            async with TestClient(TestServer(gateway.create_app())) as client:
                async def get(suffix):
                    response = await client.get(path + suffix, headers=auth)
                    self.assertEqual(response.status, 200)
                    raw = await response.read()
                    self.assertLessEqual(len(raw), 8 * 1024**2)
                    return json.loads(raw)

                initial = await get('/snapshot')
                self.assertEqual(initial['cursor'], anchor)
                self.assertEqual(gateway.store.events.cursor, anchor, 'Reading a snapshot must not publish historic runs')
                self.assertEqual(initial['runs'][0]['run_id'], 'run-0', 'Legacy cold clients still see older active work')
                self.assertEqual(initial['runs'][-1]['run_id'], 'run-6999')
                message_page = initial['messages']
                self.assertTrue(message_page['has_more'])
                self.assertEqual([r['id'] for r in message_page['data']], ids[-1:])
                self.assertEqual(message_page['data'][0]['attachments'][0]['data'], archive)
                continuation = initial['runs_before']
                recovered = {r['run_id'] for r in initial['runs']}
                # Mutations in between independent HTTP pages must replay after the first response's anchor.
                appended = gateway.store.append_assistant('raced', 'written during pagination', 3)
                states = dict(initial['message_states'])
                while continuation is not None:
                    suffix = f'/snapshot?runs_before={continuation}'
                    self.assertIsNotNone(permitted_route('GET', path + suffix))
                    page = await get(suffix)
                    self.assertEqual(page['messages']['data'], [])
                    self.assertTrue(page['runs'])
                    recovered.update(r['run_id'] for r in page['runs'])
                    states.update(page['message_states'])
                    next_cursor = page.get('runs_before')
                    if next_cursor is not None:
                        self.assertLess(next_cursor, continuation)
                    continuation = next_cursor
                self.assertEqual(recovered, {f'run-{n}' for n in range(7000)})
                self.assertEqual(states, {'user-' + old_operation: 'not_applied'})
                self.assertEqual([e['message']['id'] for e in gateway.store.events.after(anchor)], [appended])
                older = await get(f"/messages?before={message_page['next_cursor']}")
                self.assertEqual([r['id'] for r in older['data']], ['user-' + old_operation, ids[0]])
                self.assertEqual(older['data'][0]['delivery_state'], 'not_applied')
                self.assertEqual(older['data'][1]['attachments'][0]['data'], archive)
                self.assertFalse(older['has_more'])
                self.assertIsNone(permitted_route('GET', path + '/snapshot?runs_before=1&runs_before=2'))
                # A legacy single message past the soft page limit is still readable
                # losslessly when its actual UTF-8 representation fits the transport.
                text = '归' * (2200 * 1024)
                gateway.store.append_legacy('legacy:large-text', 'assistant', text, 4, None, session)
                legacy = await get('/snapshot')
                [message] = legacy['messages']['data']
                self.assertEqual(len(message['content']), len(text))
                self.assertEqual(message['content'], text)
                self.assertTrue(legacy['messages']['has_more'])

    async def test_long_recording_reference_preserves_exact_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            conn = momo_agent.initialize(data, 19830)
            gateway = SuperAgentGateway(data, conn, python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            payload = make_source_payload("Synthetic", [f"span {i}" for i in range(502)])
            context = ContextStore(data / "context")
            try:
                context.sync_source(payload)
            finally:
                context.close()
            selected = [span["id"] for span in payload["spans"][1:-1]]
            reference = {"library_id": payload["library_id"], "sessions": [{
                "session_id": payload["session_id"], "version": 1, "generation": 1, "span_ids": selected,
            }]}
            attachment = {"id": str(uuid.uuid4()), "name": "录音 · 17:21–18:59", "kind": "document",
                          "media_type": "application/vnd.momo.recording-reference", "byte_count": 0,
                          "recording": reference}
            operation = str(uuid.uuid4())
            request = {"operation_id": operation, "content": "请总结这段录音", "attachments": [attachment]}
            path = "/momo/v1/conversation/messages"
            headers = {"Authorization": f"Bearer {gateway.api_key}"}
            attachments_dir = data / "workspace/attachments"
            attachments_dir.mkdir()
            snapshot = attachments_dir / f"recording-{operation}.jsonl"
            snapshot.write_text("legacy transcript")
            other_file = attachments_dir / "recording-notes.jsonl"
            other_file.write_text("unrelated file")
            async with TestClient(TestServer(gateway.create_app())) as client:
                self.assertFalse(snapshot.exists())
                discovery = await (await client.get("/momo/v1/conversation", headers=headers)).json()
                self.assertTrue(discovery["capabilities"]["recording_references"])
                response = await client.post(path, headers=headers, json=request)
                self.assertEqual(response.status, 200, await response.text())
                cli = [sys.executable, "-B", str(REPOSITORY / "Apps/MacApp/Runtime/momo_cli.py"),
                       "--data-dir", str(data), "recording-reference", operation]
                rows, offset = [], 0
                while offset is not None:
                    page = json.loads(subprocess.check_output([*cli, "--offset", str(offset), "--limit", "100"], text=True))
                    rows.extend(page["spans"])
                    offset = page["next_offset"]
                self.assertEqual([row["id"] for row in rows], selected)
                self.assertEqual([row["text"] for row in rows], [f"span {i}" for i in range(1, 501)])
                self.assertEqual(rows[0]["citation_url"],
                                 f'momoagent://source/{payload["session_id"]}/{selected[0]}?version=1&generation=1')
                events, _, _ = gateway.bridge.list_triggers(0)
                self.assertIn(f"recording-reference {operation}", events[0]["text"])
                self.assertNotIn("span 1", events[0]["text"])
                message = gateway.store.db.execute("SELECT content FROM messages WHERE operation_id=?", (operation,)).fetchone()
                self.assertEqual(message["content"], request["content"])
                retry = await client.post(path, headers=headers, json=request)
                self.assertEqual((await retry.json())["run_id"], (await response.json())["run_id"])
                self.assertEqual((await client.post(path, headers=headers, json={
                    "operation_id": operation, "content": request["content"],
                })).status, 409)
                reference["sessions"][0]["version"] = 2
                stale = str(uuid.uuid4())
                self.assertEqual((await client.post(path, headers=headers, json={
                    **request, "operation_id": stale,
                })).status, 409)
                self.assertIsNone(gateway.store.db.execute("SELECT 1 FROM inputs WHERE operation_id=?", (stale,)).fetchone())
                self.assertEqual((await client.post(path, headers=headers, json={
                    "operation_id": str(uuid.uuid4()), "content": request["content"],
                })).status, 200)
                reference["sessions"][0]["version"] = 1
                context = ContextStore(data / "context")
                try:
                    context.sync_source(dict(payload, version=2, deleted=True, spans=[], text_sha256=digest("")))
                finally:
                    context.close()
                revoked = subprocess.run([*cli, "--offset", "100"], capture_output=True, text=True)
                self.assertEqual(revoked.returncode, 1)
                self.assertEqual(json.loads(revoked.stderr), {"error": "recording_reference_changed"})
                self.assertEqual(revoked.stdout, "")
                accepted_retry = await client.post(path, headers=headers, json=request)
                self.assertEqual((await accepted_retry.json())["run_id"], (await response.json())["run_id"])
                self.assertEqual(list(attachments_dir.iterdir()), [other_file])

    async def test_recording_reference_survives_live_append_while_rejecting_rewrite_and_generation_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            conn = momo_agent.initialize(data, 19830)
            gateway = SuperAgentGateway(data, conn, python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            payload = make_source_payload("LiveSession", [f"span {i}" for i in range(120)])
            context = ContextStore(data / "context")
            try:
                context.sync_source(payload)
            finally:
                context.close()

            # User quotes the first 120 spans at version=1, generation=1.
            selected = [span["id"] for span in payload["spans"]]
            reference = {"library_id": payload["library_id"], "sessions": [{
                "session_id": payload["session_id"], "version": 1, "generation": 1, "span_ids": selected,
            }]}
            attachment = {"id": str(uuid.uuid4()), "name": "录音 · 20:55–22:03", "kind": "document",
                          "media_type": "application/vnd.momo.recording-reference", "byte_count": 0,
                          "recording": reference}
            path = "/momo/v1/conversation/messages"
            headers = {"Authorization": f"Bearer {gateway.api_key}"}

            # Before user hits Send, Mac finishes transcribing the next 60s window and appends new spans (v1 -> v2).
            base_end = payload["spans"][-1]["recorded_at"]
            appended_v2 = list(payload["spans"]) + [
                {"id": str(uuid.uuid4()), "recorded_at": base_end + 5 * (i + 1), "text": f"live tail {i}"}
                for i in range(10)
            ]
            payload_v2 = dict(payload, version=2, spans=appended_v2,
                              text_sha256=digest("\n".join(s["text"] for s in appended_v2)))
            context = ContextStore(data / "context")
            try:
                context.sync_source(payload_v2)
            finally:
                context.close()

            async with TestClient(TestServer(gateway.create_app())) as client:
                operation = str(uuid.uuid4())
                request = {"operation_id": operation, "content": "请总结这段录音", "attachments": [attachment]}
                response = await client.post(path, headers=headers, json=request)
                self.assertEqual(response.status, 200, await response.text())

                # While the agent is paginating, another live chunk finishes (v2 -> v3).
                appended_v3 = list(appended_v2) + [
                    {"id": str(uuid.uuid4()), "recorded_at": base_end + 100 + 5 * i, "text": f"newer tail {i}"}
                    for i in range(5)
                ]
                payload_v3 = dict(payload, version=3, spans=appended_v3,
                                  text_sha256=digest("\n".join(s["text"] for s in appended_v3)))
                context = ContextStore(data / "context")
                try:
                    context.sync_source(payload_v3)
                finally:
                    context.close()

                cli = [sys.executable, "-B", str(REPOSITORY / "Apps/MacApp/Runtime/momo_cli.py"),
                       "--data-dir", str(data), "recording-reference", operation]
                page = json.loads(subprocess.check_output([*cli, "--offset", "100", "--limit", "100"], text=True))
                self.assertEqual([row["id"] for row in page["spans"]], selected[100:])
                self.assertEqual(
                    page["spans"][0]["citation_url"],
                    f'momoagent://source/{payload["session_id"]}/{selected[100]}?version=3&generation=1',
                )

                # Quoting a future version not yet on Mac (v99 > v3) must still be rejected with 409.
                future_ref = {"library_id": payload["library_id"], "sessions": [{
                    "session_id": payload["session_id"], "version": 99, "generation": 1, "span_ids": selected,
                }]}
                future_resp = await client.post(path, headers=headers, json={
                    "operation_id": str(uuid.uuid4()), "content": "future",
                    "attachments": [{**attachment, "recording": future_ref}],
                })
                self.assertEqual(future_resp.status, 409)

                # Re-transcribing a quoted window (replacing a selected span's UUID) must still be rejected with 409.
                rewritten_spans = [
                    {**s, "id": str(uuid.uuid4())} if idx == 5 else s
                    for idx, s in enumerate(appended_v3)
                ]
                payload_v4 = dict(payload, version=4, spans=rewritten_spans,
                                  text_sha256=digest("\n".join(s["text"] for s in rewritten_spans)))
                context = ContextStore(data / "context")
                try:
                    context.sync_source(payload_v4)
                finally:
                    context.close()
                rewritten_resp = await client.post(path, headers=headers, json={
                    "operation_id": str(uuid.uuid4()), "content": "rewritten",
                    "attachments": [attachment],
                })
                self.assertEqual(rewritten_resp.status, 409)

                # Generation change (replaced recording) must still be rejected even if span IDs matched.
                payload_g2 = dict(payload, generation=2, version=1, spans=appended_v3,
                                  text_sha256=digest("\n".join(s["text"] for s in appended_v3)))
                context = ContextStore(data / "context")
                try:
                    context.sync_source(payload_g2)
                finally:
                    context.close()
                gen_resp = await client.post(path, headers=headers, json={
                    "operation_id": str(uuid.uuid4()), "content": "new-gen",
                    "attachments": [attachment],
                })
                self.assertEqual(gen_resp.status, 409)

    async def test_chat_mode_is_authenticated_and_captured_when_each_chat_is_admitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            conn = momo_agent.initialize(data, 19830)
            gateway = SuperAgentGateway(data, conn, python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            path = "/momo/v1/conversation/mode"
            for method in ("GET", "POST"):
                self.assertIsNotNone(permitted_route(method, path))
            async with TestClient(TestServer(gateway.create_app())) as client:
                headers = {"Authorization": f"Bearer {gateway.api_key}"}
                self.assertEqual((await client.post(path, json={"mode": "creator"})).status, 401)
                self.assertEqual(await (await client.get(path, headers=headers)).json(), {"mode": "standard"})
                self.assertEqual((await client.post(path, headers=headers, json={"mode": "other"})).status, 400)
                async def submit():
                    return await client.post("/momo/v1/conversation/messages", headers=headers,
                                             json={"content": "test", "operation_id": str(uuid.uuid4())})
                for mode in ("creator", "standard"):
                    self.assertEqual(await (await client.post(path, headers=headers, json={"mode": mode})).json(), {"mode": mode})
                    self.assertEqual((await submit()).status, 200)
                events, _, _ = gateway.bridge.list_triggers(0)
                self.assertEqual([event["chat_mode"] for event in events], ["creator", "standard"])
                await client.post(path, headers=headers, json={"mode": "creator"})
            reopened = BridgeStore(data / "superagent/bridge.sqlite")
            try:
                self.assertEqual(reopened.chat_mode(), "creator")
            finally:
                reopened.close()

    async def test_failed_initial_and_retry_outbox_write_roll_back_run_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                path = "/momo/v1/conversation/messages"
                body = {"operation_id": str(uuid.uuid4()), "content": "retry safely"}
                await client.post("/momo/v1/conversation/mode", headers=auth, json={"mode": "creator"})
                db = gateway.bridge.db
                fail_insert = """CREATE TRIGGER reject_outbox AFTER INSERT ON triggers
                    BEGIN SELECT RAISE(ABORT, 'injected outbox write failure'); END"""
                db.execute(fail_insert)
                self.assertEqual((await client.post(path, headers=auth, json=body)).status, 500)
                self.assertIsNone(db.execute("SELECT * FROM chat_runs WHERE operation_id=?", (body["operation_id"],)).fetchone())
                trigger_id = f"momo:user-{body['operation_id']}"
                self.assertIsNone(db.execute("SELECT * FROM triggers WHERE id=?", (trigger_id,)).fetchone())
                db.execute("DROP TRIGGER reject_outbox")
                turn = await (await client.post(path, headers=auth, json=body)).json()
                repeat = await (await client.post(path, headers=auth, json=body)).json()
                self.assertEqual(turn["run_id"], repeat["run_id"])

                def current():
                    return db.execute("SELECT * FROM chat_runs WHERE run_id=?", (turn["run_id"],)).fetchone()

                old = current()
                trigger = db.execute("SELECT * FROM triggers WHERE id=?", (trigger_id,)).fetchone()
                gateway._trigger_wakeup.clear()
                db.execute(fail_insert)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "injected outbox write failure"):
                    gateway._requeue_chat_run_retry(old, trigger, time.time())
                self.assertFalse(gateway._trigger_wakeup.is_set())
                self.assertEqual(dict(current()), dict(old))
                db.execute("DROP TRIGGER reject_outbox")
                await client.post("/momo/v1/conversation/mode", headers=auth, json={"mode": "standard"})
                gateway._requeue_chat_run_retry(old, trigger, time.time())
                gateway._requeue_chat_run_retry(old, trigger, time.time())
                self.assertEqual(current()["execution_generation"], 2)
                self.assertTrue(gateway._trigger_wakeup.is_set())
                events, _, _ = gateway.bridge.list_triggers(0)
                self.assertEqual([(e["id"], e["chat_mode"]) for e in events], [(turn["message_id"] + "-r1", "creator")])
                stale = await client.post(f"/momo/v1/conversation/work/{turn['work_id']}/cancel", headers=auth, json={
                    "target_run_id": turn["run_id"], "operation_id": str(uuid.uuid4()), "execution_generation": 1,
                })
                self.assertEqual(stale.status, 409)
                outbound = {"id": "stale-result", "text": "旧回复", "channel": {
                    "thread": "chat:" + turn["work_id"], "address": {"messageId": turn["message_id"]},
                }}
                self.assertEqual(gateway._deliver_outbound(outbound).status, 410)
                self.assertEqual(current()["status"], "queued")

    async def test_cancelled_run_is_not_polled_or_completed_by_a_late_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                path = "/momo/v1/conversation/messages"
                body = {"operation_id": str(uuid.uuid4()), "content": "cancel before poll"}
                turn = await (await client.post(path, headers=auth, json=body)).json()
                cancel = await client.post(f"/momo/v1/conversation/work/{turn['work_id']}/cancel", headers=auth, json={
                    "target_run_id": turn["run_id"], "operation_id": str(uuid.uuid4()), "execution_generation": 1,
                })
                self.assertEqual(cancel.status, 200, await cancel.text())
                bridge = {"X-MoMo-Bridge": gateway.bridge_secret}
                polled = await (await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge)).json()
                self.assertEqual(polled["events"], [])
                self.assertGreater(int(polled["next_cursor"]), 0)
                late = await client.post("/momo/internal/superagent/outbound", headers=bridge, json={
                    "id": "late-result", "text": "迟到结果", "channel": {
                        "thread": "chat:" + turn["work_id"], "address": {"messageId": turn["message_id"]},
                    },
                })
                self.assertEqual(late.status, 410)
                run = gateway.bridge.db.execute("SELECT * FROM chat_runs WHERE run_id=?", (turn["run_id"],)).fetchone()
                self.assertEqual((run["status"], run["cancel_requested"]), ("cancelled", 1))
                self.assertIsNone(gateway.store.db.execute("SELECT 1 FROM messages WHERE role='assistant'").fetchone())
                self.assertIsNone(gateway.bridge.db.execute("SELECT 1 FROM outbound_receipts WHERE id='late-result'").fetchone())
                next_turn = await (await client.post(path, headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "new turn",
                })).json()
                next_poll = await (await client.get(
                    f"/momo/internal/superagent/triggers?after={polled['next_cursor']}", headers=bridge,
                )).json()
                self.assertEqual([event["id"] for event in next_poll["events"]], [next_turn["message_id"]])

    async def test_polled_then_cancelled_run_fences_pim_and_stops_late_bound_ticket(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                bridge = {"X-MoMo-Bridge": gateway.bridge_secret}
                turn = await (await client.post("/momo/v1/conversation/messages", headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "cancel after poll",
                })).json()
                await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge)
                result = await client.post(f"/momo/v1/conversation/work/{turn['work_id']}/cancel", headers=auth, json={
                    "target_run_id": turn["run_id"], "operation_id": str(uuid.uuid4()), "execution_generation": 1,
                })
                self.assertEqual(result.status, 200)
                decision = {"kind": "accept", "ticketId": "late-ticket", "triggerIds": ["momo:" + turn["message_id"]]}
                ticket = {"id": "late-ticket", "state": "open", "decision": decision, "assignments": [{"id": "assignment"}]}
                gateway.dsh_ready = True
                with patch.object(gateway, "_computer_ticket", return_value=ticket), patch.object(gateway.pim, "call") as pim:
                    blocked = await client.post("/momo/internal/superagent/pim", headers=bridge, json={
                        "ticket_id": ticket["id"], "assignment_id": "assignment", "op": "create_reminder", "args": {},
                    })
                    self.assertEqual(blocked.status, 409)
                    pim.assert_not_called()
                with patch.object(gateway, "_stop_dsh_ticket", side_effect=[False, True]) as stop:
                    self.assertEqual(await gateway._reconcile_cancelled_tickets([ticket], [decision]), {ticket["id"]})
                    self.assertEqual(await gateway._reconcile_cancelled_tickets([ticket], [decision]), {ticket["id"]})
                    self.assertEqual(await gateway._reconcile_cancelled_tickets([ticket], [decision]), set())
                    self.assertEqual(stop.await_count, 2)

    async def test_linked_cancellation_retries_stop_after_transient_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                turn = await (await client.post("/momo/v1/conversation/messages", headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "cancel linked",
                })).json()
                ticket = {"id": "linked-ticket", "state": "open"}
                ack = gateway._deliver_outbound({"id": "linked-ack", "kind": "acknowledgement", "ticket_id": ticket["id"],
                    "text": "已接收", "channel": {"thread": "chat:" + turn["work_id"], "address": {"messageId": turn["message_id"]}},
                })
                self.assertEqual(ack.status, 200)
                with patch.object(gateway, "_stop_dsh_ticket", side_effect=[False, True]) as stop:
                    response = await client.post(f"/momo/v1/conversation/work/{turn['work_id']}/cancel", headers=auth, json={
                        "target_run_id": turn["run_id"], "operation_id": str(uuid.uuid4()), "execution_generation": 1,
                    })
                    self.assertEqual(response.status, 200)
                    self.assertEqual(await gateway._reconcile_cancelled_tickets([ticket], []), {ticket["id"]})
                    self.assertEqual(await gateway._reconcile_cancelled_tickets([ticket], []), set())
                    self.assertEqual(stop.await_count, 2)

    async def test_two_dispatched_chat_tasks_can_reply_in_reverse_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                bridge = {"X-MoMo-Bridge": gateway.bridge_secret}
                messages_url = "/momo/v1/conversation/messages"

                async def submit(text):
                    operation = str(uuid.uuid4())
                    response = await client.post(messages_url, headers=auth, json={"operation_id": operation, "content": text})
                    return await response.json()

                async def deliver(turn, ticket, kind, text):
                    response = await client.post("/momo/internal/superagent/outbound", headers=bridge, json={
                        "id": f"{ticket}-{kind}", "ticket_id": ticket, "kind": kind, "text": text,
                        "channel": {"source": "momo", "thread": "chat:" + turn["work_id"],
                                    "address": {"stream": "chat", "messageId": turn["message_id"]}},
                    })
                    self.assertEqual(response.status, 200)

                first = await submit("核对会议记录")
                await deliver(first, "meeting", "acknowledgement", "我去核对会议记录。")
                second = await submit("再查一下今天的安排")
                await deliver(second, "schedule", "acknowledgement", "我来看看今天的安排。")
                await deliver(second, "schedule", "reply", "下午三点有评审。")
                state = await (await client.get("/momo/v1/conversation/runs", headers=auth)).json()
                self.assertEqual({r["run_id"]: r["status"] for r in state["data"]},
                                 {first["run_id"]: "running", second["run_id"]: "completed"})
                await deliver(first, "meeting", "reply", "会议记录核对好了。")
                history = await (await client.get(messages_url, headers=auth)).json()
                self.assertEqual([(m["run_id"], m["content"]) for m in history["data"] if m["role"] == "assistant"], [
                    (first["run_id"], "我去核对会议记录。"), (second["run_id"], "我来看看今天的安排。"),
                    (second["run_id"], "下午三点有评审。"), (first["run_id"], "会议记录核对好了。"),
                ])

    async def test_blocker_question_accepts_an_answer_in_chat_and_stays_open_until_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                path = "/momo/v1/conversation/messages"
                turn = await (await client.post(path, headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "复查群里的进展",
                })).json()
                gateway.bridge_secret = "fixture"
                question_receipt = hashlib.sha256(b'["attention-reply","question"]').hexdigest()[:32]
                out = {"id": question_receipt, "kind": "reply", "ticket_id": "ticket", "attention_id": "question",
                       "text": "可以沿用原身份只读吗？", "channel": {"source": "momo", "thread": "chat:" + turn["work_id"]}}
                async def deliver(message):
                    response = await client.post("/momo/internal/superagent/outbound", json=message,
                                                 headers={"x-momo-bridge": gateway.bridge_secret})
                    self.assertEqual(response.status, 200)
                await deliver(out)
                await deliver(out)
                def state():
                    return gateway.bridge.db.execute("SELECT status FROM chat_runs WHERE run_id=?", (turn["run_id"],)).fetchone()[0]
                self.assertEqual(state(), "waiting_for_input")
                # Simulate an older gateway's on-disk state when upgrading with a question pending.
                with gateway.bridge.db:
                    gateway.bridge.db.execute("UPDATE chat_runs SET status='completed' WHERE run_id=?", (turn["run_id"],))
                pending = [{"id": "ticket", "state": "open", "action": "answer", "attention": {"id": "question"}}]
                gateway._apply_dsh_projections({}, pending, [])
                self.assertEqual(state(), "waiting_for_input")
                reply = await client.post(path, headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "可以，只读", "intent": "steer",
                    "target_run_id": turn["run_id"], "execution_generation": 1, "work_id": turn["work_id"],
                })
                self.assertEqual(reply.status, 200, await reply.text())
                result = {**out, "id": "result", "attention_id": None, "text": "已复查。"}
                # The thread now contains both the request and the approval. Require the original address.
                self.assertEqual(gateway._deliver_outbound(result).status, 410)
                await deliver({**result, "channel": {**out["channel"], "address": {"messageId": turn["message_id"]}}})
                self.assertEqual(state(), "completed")
                gateway._apply_dsh_projections({}, pending, [])
                self.assertEqual(state(), "completed")
                history = await (await client.get(path, headers=auth)).json()
                self.assertEqual([m["content"] for m in history["data"]], ["复查群里的进展", "可以沿用原身份只读吗？", "可以，只读", "已复查。"])

    async def test_success_waits_for_outbox_and_retries_only_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                turn = await (await client.post("/momo/v1/conversation/messages", headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "Synthetic check",
                })).json()
                run_id = turn["run_id"]
                trigger = gateway.bridge.db.execute("SELECT * FROM triggers WHERE run_id=?", (run_id,)).fetchone()
                channel = {"thread": trigger["thread_id"], "address": {"messageId": trigger["message_id"]}}
                decisions = [{"kind": "accept", "triggerId": trigger["id"], "ticketId": "check"}]
                ticket = {"id": "check", "state": "ended", "strength": "explicit",
                          "ended": {"outcome": "completed"}, "resultDelivery": "pending"}
                reply = {"id": "fixture-ready", "ticket_id": "check", "text": "已核对。", "channel": channel}
                gateway._apply_dsh_projections({}, [ticket], decisions)
                # After downtime the accepted ticket may be older than the recent-ended window.
                with patch("superagent_gateway.dsh_api_request", side_effect=[{}, {"items": []}, {"items": []}, {"items": []}, ticket]) as api:
                    _, fetched, _ = gateway._fetch_dsh_snapshots()
                    self.assertEqual(fetched, [ticket])
                    self.assertEqual(api.call_args.args[2], "/orchestrator/api/tickets/check")
                with patch.object(gateway.push, "emit", side_effect=OSError("injected push interruption")), self.assertRaises(OSError):
                    gateway._deliver_outbound(reply)
                gateway._apply_dsh_projections({}, [ticket], decisions)
                query = "SELECT status, execution_generation FROM chat_runs WHERE run_id=?"
                self.assertEqual(tuple(gateway.bridge.db.execute(query, (run_id,)).fetchone()), ("started", 1))
                for _ in range(2):
                    self.assertEqual(gateway._deliver_outbound(reply).status, 200)
                gateway._apply_dsh_projections({}, [ticket], decisions)  # Stale pending snapshot cannot reopen it.
                self.assertEqual(tuple(gateway.bridge.db.execute(query, (run_id,)).fetchone()), ("completed", 1))
                self.assertEqual(gateway.bridge.db.execute("SELECT COUNT(*) FROM triggers").fetchone()[0], 1)
                self.assertEqual(gateway.store.db.execute("SELECT COUNT(*) FROM messages WHERE run_id=? AND role='assistant'", (run_id,)).fetchone()[0], 1)
                self.assertEqual(gateway.store.db.execute("SELECT COUNT(*) FROM push_events WHERE event_key='terminal:superagent:fixture-ready'").fetchone()[0], 1)

    async def test_result_delivery_recovers_unlinked_failure_after_both_pages_roll_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19830)

            def open_gateway():
                return SuperAgentGateway(data, conn, python_executable=Path(sys.executable),
                                         base_env=momo_agent.child_environment(data), manage_dsh=False)

            gateway = open_gateway()
            async with TestClient(TestServer(gateway.create_app())) as client:
                turn = await (await client.post("/momo/v1/conversation/messages",
                    headers={"Authorization": f"Bearer {gateway.api_key}"},
                    json={"operation_id": str(uuid.uuid4()), "content": "检查日历"})).json()
                run_id = turn["run_id"]
                trigger = gateway.bridge.db.execute("SELECT * FROM triggers WHERE run_id=?", (run_id,)).fetchone()
                with gateway.bridge.db:
                    gateway.bridge.db.execute("UPDATE triggers SET polled_at=?", (time.time() - 300,))
                    gateway.bridge.db.execute("UPDATE chat_runs SET status='started', updated_at=updated_at-300")

            gateway = open_gateway()
            async with TestClient(TestServer(gateway.create_app())):
                idle = {"state": "ready", "detail": "Nothing waiting"}
                ticket = {"id": "check", "state": "ended", "strength": "explicit", "summary": "/private/internal",
                          "ended": {"outcome": "failed"}, "resultDelivery": "pending"}
                def fetch(port, method, path, **kwargs):
                    self.assertEqual(method, "GET")
                    if path.endswith("/state"):
                        return {"health": {"assessment": idle, "relay": idle}}
                    if "/decisions?" in path:
                        return {"items": [], "next_offset": 40}
                    if "/threads/" in path:
                        self.assertIn("momo%3Achat%3A" + turn["work_id"], path)
                        return {"decisions": [
                            {"kind": "accept", "triggerIds": ["other"], "ticketId": "unrelated"},
                            {"kind": "accept", "triggerIds": [trigger["id"]], "ticketId": "check"},
                        ]}
                    if path.endswith("/tickets/check"):
                        return ticket
                    return {"items": []}

                with patch("superagent_gateway.dsh_api_request", side_effect=fetch):
                    gateway._apply_dsh_projections(*gateway._fetch_dsh_snapshots())
                query = "SELECT status, ticket_id, execution_generation FROM chat_runs WHERE run_id=?"
                self.assertEqual(tuple(gateway.bridge.db.execute(query, (run_id,)).fetchone()), ("started", "check", 1))
                self.assertEqual([m[0] for m in gateway.store.db.execute(
                    "SELECT content FROM messages WHERE role='assistant' AND run_id=?", (run_id,))], [])
                reply = {"id": "failure-outbox", "ticket_id": "check", "text": "日历服务未响应，未修改。",
                         "channel": {"thread": trigger["thread_id"], "address": {"messageId": trigger["message_id"]}}}
                for _ in range(2):
                    self.assertEqual(gateway._deliver_outbound(reply).status, 200)
                gateway._apply_dsh_projections({}, [ticket], [])
                self.assertEqual(tuple(gateway.bridge.db.execute(query, (run_id,)).fetchone()), ("failed", "check", 1))
                self.assertEqual(gateway.bridge.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 1)
                self.assertEqual([m[0] for m in gateway.store.db.execute(
                    "SELECT content FROM messages WHERE role='assistant' AND run_id=?", (run_id,))], [reply["text"]])

    async def test_result_delivery_direct_steer_and_parent_share_one_terminal_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                async def submit(**extra):
                    return await (await client.post("/momo/v1/conversation/messages",
                        headers={"Authorization": f"Bearer {gateway.api_key}"},
                        json={"operation_id": str(uuid.uuid4()), "content": "核对", **extra})).json()
                parent = await submit()
                child = await submit(target_run_id=parent["run_id"], intent="steer", work_id=parent["work_id"])
                with gateway.bridge.db:
                    gateway.bridge.db.execute("UPDATE triggers SET polled_at=?", (time.time() - 300,))
                    gateway.bridge.db.execute("UPDATE chat_runs SET status='started', updated_at=updated_at-300")
                    gateway.bridge.db.execute("UPDATE chat_runs SET ticket_id='check' WHERE run_id=?", (parent["run_id"],))
                ticket = {"id": "check", "state": "ended", "strength": "explicit",
                          "ended": {"outcome": "failed", "reason": "workerResultMissing"}}

                def fetch(port, method, path, **kwargs):
                    if "/threads/" in path:
                        return {"context": ["read-only"], "timeline": [
                            {"id": "momo:" + child["message_id"], "disposition": {"fanout": ["read-only", "check"]}},
                        ]}
                    if path.endswith("/tickets/check"):
                        return ticket
                    return {"items": []}

                with patch("superagent_gateway.dsh_api_request", side_effect=fetch):
                    snapshots = gateway._fetch_dsh_snapshots()
                for _ in range(2):
                    gateway._apply_dsh_projections(*snapshots)
                self.assertEqual([tuple(r) for r in gateway.bridge.db.execute(
                    "SELECT status, execution_generation FROM chat_runs")], [("failed", 1), ("failed", 1)])
                self.assertEqual([r[0] for r in gateway.store.db.execute(
                    "SELECT run_id FROM messages WHERE role='assistant'")], [parent["run_id"]])

    async def test_result_delivery_dropped_or_missing_settles_once_despite_retired_ticket(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                runs = {}
                for name in ("retired", "dropped", "legacy"):
                    turn = await (await client.post("/momo/v1/conversation/messages",
                        headers={"Authorization": f"Bearer {gateway.api_key}"},
                        json={"operation_id": str(uuid.uuid4()), "content": name})).json()
                    runs[name] = turn
                    with gateway.bridge.db:
                        gateway.bridge.db.execute("UPDATE chat_runs SET status='started', ticket_id=? WHERE run_id=?",
                                                  (name, turn["run_id"]))

                def fetch(port, method, path, **kwargs):
                    if path.endswith("/retired"):
                        with urllib.error.HTTPError(path, 404, "gone", {}, None) as error:
                            raise RuntimeError("retired") from error
                    if "/tickets/" in path:
                        item = {"id": path.split("/")[-1], "state": "ended", "strength": "explicit",
                                "ended": {"outcome": "completed"}}
                        if item["id"] == "dropped":
                            item["resultDelivery"] = "dropped"
                        return item
                    return {"items": []}

                with patch("superagent_gateway.dsh_api_request", side_effect=fetch):
                    snapshots = gateway._fetch_dsh_snapshots()
                gateway._apply_dsh_projections(*snapshots)
                with gateway.bridge.db:
                    gateway.bridge.db.execute("UPDATE chat_runs SET updated_at=updated_at-121")
                for _ in range(2):
                    gateway._apply_dsh_projections(*snapshots)
                for name in ("dropped", "legacy"):
                    turn = runs[name]
                    self.assertEqual(gateway._deliver_outbound({"id": "late-" + name, "ticket_id": name,
                        "text": "延迟的重复转述", "channel": {"thread": "chat:" + turn["work_id"],
                        "address": {"messageId": turn["message_id"]}}}).status, 410)
                self.assertEqual(gateway.bridge.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 3)
                self.assertEqual([m[0] for m in gateway.store.db.execute(
                    "SELECT content FROM messages WHERE role='assistant' ORDER BY seq")],
                    ["任务已完成，但结果未送达。", "任务已结束，但没有收到可确认的结果。"])
                # A transient 404 is not terminal. Persistent loss must not cause a new assignment.
                with patch("superagent_gateway.time.time", return_value=time.time() + 121):
                    gateway._apply_dsh_projections(*snapshots)
                retired = runs["retired"]["run_id"]
                self.assertEqual(tuple(gateway.bridge.db.execute(
                    "SELECT status, execution_generation FROM chat_runs WHERE run_id=?", (retired,)).fetchone()), ("failed", 1))
                self.assertEqual(gateway.store.db.execute(
                    "SELECT content FROM messages WHERE role='assistant' AND run_id=?", (retired,)).fetchone()[0],
                    "未能找回这次任务的结果。")

    async def test_chat_failure_receipt_is_routed_once_without_replaying_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            path = "/momo/v1/conversation/messages"
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                tickets, decisions, expected = [], [], {}
                cases = (
                    ("disconnect", "failed", "explicit", "Connection error /private/internal.log", "这次交办的任务没能完成。"),
                    ("overload", "failed", "explicit", "HTTP 529 overloaded", "这次交办的任务没能完成。当时服务繁忙。"),
                    ("no-result", "failed", "explicit", "workerResultMissing", "这次任务已停止，但没有可确认的结果。"),
                    ("stopped", "stopped", "explicit", "", None),
                    ("dropped", "dropped", "explicit", "", None),
                    ("proactive", "failed", "inferred", "", None),
                    ("replied", "failed", "explicit", "", None),
                )
                for name, outcome, strength, reason, receipt in cases:
                    turn = await (await client.post(path, headers=auth, json={
                        "operation_id": str(uuid.uuid4()), "content": name,
                    })).json()
                    run_id = turn["run_id"]
                    trigger = gateway.bridge.db.execute("SELECT * FROM triggers WHERE run_id=?", (run_id,)).fetchone()
                    channel = {"thread": trigger["thread_id"], "address": {"messageId": trigger["message_id"]}}
                    if name in ("disconnect", "replied"):
                        is_ack = name == "disconnect"
                        self.assertEqual(gateway._deliver_outbound({
                            "id": f"fixture-{name}", "kind": "acknowledgement" if is_ack else "reply",
                            "ticket_id": name, "text": "收到。" if is_ack else "已有结果。", "channel": channel,
                        }).status, 200)
                    tickets.append({"id": name, "state": "ended", "strength": strength, "summary": reason,
                                    "ended": {"outcome": outcome, "reason": reason}})
                    decisions.append({"kind": "accept", "triggerId": trigger["id"], "ticketId": name})
                    if receipt:
                        expected[run_id] = receipt

                # A recoverable failure still awaiting settlement is not a terminal failure.
                gateway._apply_dsh_projections({}, [{"id": "disconnect", "state": "open", "action": "failed"}], [])
                self.assertEqual(gateway.store.db.execute(
                    "SELECT count(*) FROM messages WHERE role='assistant' AND run_id IS NOT NULL",
                ).fetchone()[0], 2)
                for _ in range(2):
                    gateway._apply_dsh_projections({}, tickets, decisions)
                history = await (await client.get(path, headers=auth)).json()
                self.assertEqual([(m["run_id"], m["content"]) for m in history["data"]
                                  if m["role"] == "assistant" and m["run_id"] and m["content"] not in ("收到。", "已有结果。")],
                                 list(expected.items()))
                for run_id in expected:
                    self.assertEqual(gateway.bridge.db.execute(
                        "SELECT status, execution_generation FROM chat_runs WHERE run_id=?", (run_id,),
                    ).fetchone()[:], ("failed", 1))
                    self.assertFalse(gateway._has_non_ack_reply(run_id))
                self.assertEqual(gateway.bridge.db.execute("SELECT count(*) FROM triggers").fetchone()[0], len(cases))
                self.assertEqual(gateway.store.db.execute(
                    "SELECT count(*) FROM push_events WHERE event_key GLOB 'terminal:chat-failure:*'",
                ).fetchone()[0], len(expected))

    async def test_chat_failure_receipt_recovers_after_restart_without_duplicate_message(self):
        for failed_step in ("append", "push"):
            with self.subTest(failed_step=failed_step), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp) / "Agent"
                conn = momo_agent.initialize(data, 19830)

                def new_gateway():
                    return SuperAgentGateway(data, conn, python_executable=Path(sys.executable),
                                             base_env=momo_agent.child_environment(data), manage_dsh=False)

                gateway = new_gateway()
                path = "/momo/v1/conversation/messages"
                async with TestClient(TestServer(gateway.create_app())) as client:
                    auth = {"Authorization": f"Bearer {gateway.api_key}"}
                    turn = await (await client.post(path, headers=auth, json={
                        "operation_id": str(uuid.uuid4()), "content": "Synthetic task",
                    })).json()
                    run_id = turn["run_id"]
                    trigger_id = gateway.bridge.db.execute("SELECT trigger_id FROM chat_runs WHERE run_id=?", (run_id,)).fetchone()[0]
                    owner, method = (gateway.store, "append_assistant") if failed_step == "append" else (gateway.push, "emit")
                    with patch.object(owner, method, side_effect=OSError("simulated interruption")), self.assertLogs(level="ERROR"):
                        gateway._apply_dsh_projections({}, [{"id": "offline", "state": "failed", "strength": "explicit"}],
                                                       [{"triggerId": trigger_id, "ticketId": "offline"}])
                    self.assertEqual(gateway.bridge.db.execute(
                        "SELECT status FROM chat_runs WHERE run_id=?", (run_id,),
                    ).fetchone()[0], "failed")
                    saved = gateway.store.db.execute("SELECT id FROM messages WHERE source_key=?", (f"chat-failure:{run_id}",)).fetchone()
                    self.assertEqual(saved is not None, failed_step == "push")

                # The restarted gateway hasn't received any worker snapshots and cannot replay the task.
                restarted = new_gateway()
                async with TestClient(TestServer(restarted.create_app())) as client:
                    restarted._apply_dsh_projections({}, [], [])
                    history = await (await client.get(path, headers={"Authorization": f"Bearer {restarted.api_key}"})).json()
                    replies = [m for m in history["data"] if m["role"] == "assistant" and m["run_id"]]
                    self.assertEqual([(m["run_id"], m["content"]) for m in replies], [(run_id, "这次交办的任务没能完成。")])
                    if saved:
                        self.assertEqual(replies[0]["id"], saved[0])
                    self.assertEqual(restarted.store.db.execute(
                        "SELECT count(*) FROM push_events WHERE event_key=?", (f"terminal:chat-failure:{run_id}",),
                    ).fetchone()[0], 1)
                    self.assertEqual(restarted.bridge.db.execute("SELECT count(*) FROM triggers").fetchone()[0], 1)

    async def test_routed_followup_waits_for_its_own_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19830), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                turn = await (await client.post("/momo/v1/conversation/messages", headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "我在哪里授权",
                })).json()
                run_id = turn["run_id"]
                trigger = gateway.bridge.db.execute("SELECT * FROM triggers WHERE run_id=?", (run_id,)).fetchone()
                decision = {"kind": "ignore", "triggerIds": [trigger["id"]], "reason": [{"code": "routed", "values": {"ticket": "lark"}}]}
                idle = {"state": "ready", "detail": "Nothing waiting"}
                state = {"health": {"assessment": idle, "relay": idle}}
                def status():
                    return gateway.bridge.db.execute("SELECT status FROM chat_runs WHERE run_id=?", (run_id,)).fetchone()[0]
                gateway.bridge.db.execute("UPDATE chat_runs SET updated_at=updated_at-15 WHERE run_id=?", (run_id,))
                gateway._apply_dsh_projections(state, [], [decision])
                self.assertNotIn(status(), ("completed", "failed"))
                gateway.bridge.db.execute("UPDATE chat_runs SET updated_at=updated_at-120 WHERE run_id=?", (run_id,))
                gateway._apply_dsh_projections(state, [], [decision])
                self.assertEqual(status(), "failed")
                answer = {"id": "followup-answer", "kind": "reply", "text": "现在还没有授权链接。",
                          "channel": {"thread": trigger["thread_id"], "address": {"messageId": trigger["message_id"]}}}
                for _ in range(2):
                    response = await client.post("/momo/internal/superagent/outbound", headers={"X-MoMo-Bridge": gateway.bridge_secret}, json=answer)
                    self.assertEqual(response.status, 200)
                self.assertEqual(status(), "completed")
                messages = gateway.store.db.execute("SELECT content FROM messages WHERE run_id=? AND role='assistant'", (run_id,)).fetchall()
                self.assertEqual([m[0] for m in messages], [answer["text"]])

    async def test_attached_followup_ack_stays_started_until_verified_reply_and_idle_work_settles(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gateway = SuperAgentGateway(data, momo_agent.initialize(data, 19831), python_executable=Path(sys.executable),
                                        base_env=momo_agent.child_environment(data), manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                bridge = {"X-MoMo-Bridge": gateway.bridge_secret}
                turn = await (await client.post("/momo/v1/conversation/messages", headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "Alex 回复了吗？",
                })).json()
                run_id = turn["run_id"]
                trigger = gateway.bridge.db.execute("SELECT * FROM triggers WHERE run_id=?", (run_id,)).fetchone()
                channel = {"thread": trigger["thread_id"], "address": {"messageId": trigger["message_id"]}}
                idle_health = {"state": "ready", "detail": "Nothing waiting"}
                state = {"health": {"assessment": idle_health, "relay": idle_health}}

                def run_row():
                    return gateway.bridge.db.execute("SELECT status, ticket_id FROM chat_runs WHERE run_id=?", (run_id,)).fetchone()

                # Attached follow-up receives kind=acknowledgement + ticket_id: MUST stay started, NOT completed!
                ack = {"id": "attach-ack-1", "kind": "acknowledgement", "ticket_id": "ticket-review",
                       "text": "我去查一下 Alex 有没有回复。", "channel": channel}
                resp = await client.post("/momo/internal/superagent/outbound", headers=bridge, json=ack)
                self.assertEqual(resp.status, 200)
                self.assertEqual(run_row()["status"], "started")
                self.assertEqual(run_row()["ticket_id"], "ticket-review")

                # Even when decision is kind=ignore (routed) and ticket is idle without a real reply yet,
                # an acknowledgement-only run MUST NOT settle to completed!
                decision = {"kind": "ignore", "triggerIds": [trigger["id"]], "reason": [{"code": "routed", "values": {"ticket": "ticket-review"}}]}
                open_idle_ticket = [{"id": "ticket-review", "state": "open", "stage": "idle", "strength": "explicit"}]
                gateway._apply_dsh_projections(state, open_idle_ticket, [decision])
                self.assertEqual(run_row()["status"], "started")
                self.assertFalse(gateway._has_non_ack_reply(run_id))

                # Once the worker's verified reply arrives, the follow-up completes cleanly.
                final_reply = {"id": "attach-final-1", "kind": "reply", "ticket_id": "ticket-review",
                               "text": "Alex 已回复确认周一 1-2 点，日历已同步。", "channel": channel}
                resp2 = await client.post("/momo/internal/superagent/outbound", headers=bridge, json=final_reply)
                self.assertEqual(resp2.status, 200)
                self.assertEqual(run_row()["status"], "completed")
                self.assertTrue(gateway._has_non_ack_reply(run_id))

                # Also verify steered parent run settles when ticket goes idle after steer reply.
                orig = await (await client.post("/momo/v1/conversation/messages", headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "帮我改设计评审时间",
                })).json()
                orig_run = orig["run_id"]
                gateway.bridge.db.execute(
                    "UPDATE chat_runs SET status='waiting_for_input', ticket_id='ticket-2' WHERE run_id=?",
                    (orig_run,),
                )
                steer = await (await client.post("/momo/v1/conversation/messages", headers=auth, json={
                    "operation_id": str(uuid.uuid4()), "content": "1 点可以，发吧",
                    "intent": "steer", "target_run_id": orig_run, "work_id": orig["work_id"],
                })).json()
                steer_trig = gateway.bridge.db.execute("SELECT * FROM triggers WHERE run_id=?", (steer["run_id"],)).fetchone()
                steer_reply = {
                    "id": "steer-answer-1", "kind": "reply", "ticket_id": "ticket-2",
                    "text": "已发邮件提议 1-2 点，等他确认后再改日历。",
                    "channel": {"thread": steer_trig["thread_id"], "address": {"messageId": steer_trig["message_id"]}},
                }
                self.assertEqual((await client.post("/momo/internal/superagent/outbound", headers=bridge, json=steer_reply)).status, 200)
                gateway._apply_dsh_projections(state, [{"id": "ticket-2", "state": "open", "stage": "idle", "strength": "explicit"}], [])
                orig_status = gateway.bridge.db.execute("SELECT status FROM chat_runs WHERE run_id=?", (orig_run,)).fetchone()[0]
                self.assertEqual(orig_status, "completed")

    async def test_gateway_preserves_shared_conversation_and_runs_explicit_plus_proactive_flows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19830)
            cfg = json.loads((data / "profile/config.yaml").read_text(encoding="utf-8"))
            cfg["model"] = {"provider": "custom", "default": "deepseek-chat", "base_url": "https://api.deepseek.com/v1"}
            momo_agent.atomic_private(data / "profile/config.yaml", json.dumps(cfg) + "\n")

            # Seed an existing message while engine is Hermes, then switch to SuperAgent.
            hermes_store = ProductStore(data / "runtime/conversation.sqlite", conn)
            hermes_msg_id = hermes_store.append_assistant("hermes:seed:1", "这是 Hermes 阶段的历史消息。", 1700000000.0)
            conv_id = hermes_store.identity["id"]
            hermes_store.db.close()

            write_engine_config(data, engine="superagent", proactive_mode="auto")
            gateway = SuperAgentGateway(
                data,
                conn,
                python_executable=Path(sys.executable),
                base_env=momo_agent.child_environment(data),
                manage_dsh=False,
            )
            server = TestServer(gateway.create_app())
            client = TestClient(server)
            await client.start_server()
            try:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                bridge_headers = {"X-MoMo-Bridge": gateway.bridge_secret}

                # 1. Auth checks
                unauth = await client.get("/v1/capabilities")
                self.assertEqual(unauth.status, 401)
                bad_bridge = await client.get("/momo/internal/superagent/triggers")
                self.assertEqual(bad_bridge.status, 403)

                caps = await (await client.get("/v1/capabilities", headers=auth)).json()
                self.assertEqual(caps["engine"], "superagent")
                self.assertTrue(caps["features"]["runs_idempotency"]["durable"])

                # 2. Shared conversation identity & history across engine switch
                meta = await (await client.get("/momo/v1/conversation", headers=auth)).json()
                self.assertIsNone(meta["read_through"])
                gateway.push.read("phone-test", 7)
                phone_meta = await (await client.get("/momo/v1/conversation", headers={**auth, "X-MoMo-Device": "phone-test"})).json()
                self.assertEqual(phone_meta["read_through"], 7)
                self.assertEqual(meta["conversation_id"], conv_id)
                msgs = await (await client.get("/momo/v1/conversation/messages", headers=auth)).json()
                self.assertEqual(msgs["data"][0]["id"], hermes_msg_id)

                # 3. Explicit user chat -> trigger long-poll -> queued -> started -> ack -> reply -> completed
                op_id = str(uuid.uuid4())
                post_resp = await client.post(
                    "/momo/v1/conversation/messages",
                    headers=auth,
                    json={"operation_id": op_id, "content": "帮我查一下今天的安排"},
                )
                self.assertEqual(post_resp.status, 200)
                receipt = await post_resp.json()
                run_id = receipt["run_id"]
                self.assertEqual(receipt["status"], "queued")

                polled = await (await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge_headers)).json()
                self.assertEqual(len(polled["events"]), 1)
                self.assertIsInstance(polled["next_cursor"], str)
                trig = polled["events"][0]
                self.assertEqual(trig["stream"], "chat")
                self.assertEqual(trig["addressed"], "direct")
                self.assertEqual(trig["id"], f"user-{op_id}")

                chat_ctx = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id={trig['thread_id']}&message_id={trig['id']}",
                        headers=bridge_headers,
                    )
                ).json()
                # Assistant message has bot=True; user message omits 'bot' per strict ContextMessageSchema!
                self.assertTrue(chat_ctx["messages"][0]["bot"])
                self.assertNotIn("bot", chat_ctx["messages"][1])
                self.assertEqual(chat_ctx["messages"][1]["id"], trig["id"])

                runs_mid = await (await client.get("/momo/v1/conversation/runs", headers=auth)).json()
                self.assertEqual(runs_mid["data"][0]["status"], "running")
                legacy_run = await (await client.get(f"/v1/runs/{run_id}", headers=auth)).json()
                self.assertEqual(legacy_run["status"], "started")

                health = {"health": {"models": {"state": "error", "detail": "insufficient_quota"}}}
                gateway._inspect_dsh_provider_health(health, [], [])
                quota = gateway.current_provider_notice()
                self.assertEqual(quota["kind"], "quota")
                ack_payload = {
                    "id": "ack-1",
                    "kind": "acknowledgement",
                    "channel": {
                        "source": "momo",
                        "thread": trig["thread_id"],
                        "address": {"stream": "chat", "threadId": trig["thread_id"], "messageId": trig["id"]},
                    },
                    "ticket_id": "t-101",
                    "text": "正在查询今日日程。",
                }
                outbound = "/momo/internal/superagent/outbound"
                cursor = gateway.store.events.cursor
                ack_resp = await client.post(outbound, headers=bridge_headers, json=ack_payload)
                self.assertEqual(ack_resp.status, 200)
                self.assertEqual(gateway.current_provider_notice()["id"], quota["id"])
                ack_id = (await ack_resp.json())["message_id"]
                before_result = await (await client.get("/momo/v1/conversation/snapshot", headers=auth)).json()
                ack = before_result["messages"]["data"][-1]
                self.assertEqual((ack["id"], ack["role"], ack["content"], ack["run_id"]),
                                 (ack_id, "assistant", ack_payload["text"], run_id))
                self.assertEqual(before_result["runs"][0]["status"], "running")
                events = gateway.store.events.after(cursor)
                self.assertEqual([e["message"]["id"] for e in events if e["kind"] == "message.created"], [ack_id])
                self.assertEqual([e["run_event"]["event"] for e in events if e["kind"] == "run.event"], ["message.committed"])
                dup_ack = await (await client.post(outbound, headers=bridge_headers, json=ack_payload)).json()
                self.assertEqual(dup_ack, {"status": "sent", "duplicate": True, "message_id": ack_id})

                # A reconnect of the same submission must replay the ack before the result exists.
                stream = await client.post(
                    "/momo/v1/conversation/messages", headers={**auth, "Accept": "text/event-stream"},
                    json={"operation_id": op_id, "content": "帮我查一下今天的安排"},
                )
                async def next_event():
                    async with asyncio.timeout(2):
                        frame = await stream.content.readuntil(b"\n\n")
                    return json.loads(frame.split(b"\ndata: ", 1)[1])

                self.assertEqual((await next_event())["event"], "run.accepted")
                replayed = await next_event()
                self.assertEqual((replayed["message"]["id"], replayed["input"]["id"]), (ack_id, trig["id"]))
                reply_payload = {
                    "id": "reply-1",
                    "kind": "reply",
                    "channel": {
                        "source": "momo",
                        "thread": trig["thread_id"],
                        "address": {"stream": "chat", "threadId": trig["thread_id"], "messageId": trig["id"]},
                    },
                    "ticket_id": "t-101",
                    "text": "你今天下午 3 点有一场产品评审。",
                }
                reply_resp = await client.post("/momo/internal/superagent/outbound", headers=bridge_headers, json=reply_payload)
                self.assertEqual(reply_resp.status, 200)
                result_event = await next_event()
                self.assertEqual(result_event["message"]["content"], reply_payload["text"])
                self.assertEqual((await next_event())["event"], "run.completed")
                stream.close()
                self.assertIsNone(gateway.current_provider_notice())
                gateway._inspect_dsh_provider_health(health, [], [])
                self.assertIsNone(gateway.current_provider_notice())
                # Duplicate retry is idempotent (no duplicate chat bubble!)
                dup_resp = await (await client.post("/momo/internal/superagent/outbound", headers=bridge_headers, json=reply_payload)).json()
                self.assertTrue(dup_resp["duplicate"])

                runs_done = await (await client.get("/momo/v1/conversation/runs", headers=auth)).json()
                self.assertEqual(runs_done["data"][0]["status"], "completed")
                after_result = await (await client.get("/momo/v1/conversation/messages", headers=auth)).json()
                self.assertEqual([m["content"] for m in after_result["data"] if m["run_id"] == run_id and m["role"] == "assistant"],
                                 [ack_payload["text"], reply_payload["text"]])
                late_ack = await client.post(outbound, headers=bridge_headers, json={**ack_payload, "id": "delayed-ack"})
                self.assertEqual(late_ack.status, 200)
                self.assertEqual((await (await client.get(f"/v1/runs/{run_id}", headers=auth)).json())["status"], "completed")

                # 4. Proactive unaddressed voice transcript -> context window -> proactive deliverable!
                cstore = ContextStore(data / "context")
                try:
                    synced_proactive = cstore.sync_source(
                        make_source_payload("晚间备忘", ["备忘一下：明早九点前把发布检查表整理出来。"])
                    )
                finally:
                    cstore.close()

                ingested = await (await client.post("/momo/v1/proactive/ingest", headers=auth, json={})).json()
                self.assertEqual(ingested["count"], 0)
                self.assertTrue(gateway._transcript_scan_deferred)
                from provider_notice import clear_verified_provider
                clear_verified_provider(data, gateway._background_provider())
                self.assertEqual(len(gateway.flush_pending_transcripts(force=True)), 1)
                self.assertEqual(gateway.flush_pending_transcripts(force=True), [])

                polled2 = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={polled['next_cursor']}", headers=bridge_headers)
                ).json()
                self.assertEqual(len(polled2["events"]), 1)
                pt = polled2["events"][0]
                self.assertEqual(pt["stream"], "transcripts")
                self.assertNotIn("addressed", pt)
                self.assertEqual(pt["title"], "晚间备忘")
                self.assertEqual(pt["source_id"], synced_proactive["source_id"])

                ctx_win = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id={pt['thread_id']}&message_id={pt['id']}&source_id={synced_proactive['source_id']}",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(len(ctx_win["messages"]), 1)
                self.assertEqual(ctx_win["messages"][0]["id"], pt["id"])
                self.assertNotIn("bot", ctx_win["messages"][0])
                self.assertIn("发布检查表", ctx_win["messages"][0]["text"])
                self.assertEqual(ctx_win["body"]["source_id"], synced_proactive["source_id"])

                silent_ack = await client.post(outbound, headers=bridge_headers, json={
                    **ack_payload, "id": "proactive-ack", "ticket_id": "t-proactive-9",
                    "channel": {"source": "momo", "thread": pt["thread_id"]},
                })
                self.assertEqual(silent_ack.status, 200)
                proactive_out = await client.post(
                    "/momo/internal/superagent/outbound",
                    headers=bridge_headers,
                    json={
                        "id": "proactive-reply-9",
                        "kind": "reply",
                        "channel": {"source": "momo", "id": pt["thread_id"], "thread": pt["thread_id"]},
                        "ticket_id": "t-proactive-9",
                        "text": "已根据你的晚间录音备忘整理好明早九点前的发布检查表：\n1. 核对版本号\n2. 跑通回归测试",
                    },
                )
                self.assertEqual(proactive_out.status, 200)

                final_msgs = await (await client.get("/momo/v1/conversation/messages", headers=auth)).json()
                # Seed, user message, dispatch acknowledgement, explicit result, proactive result.
                self.assertEqual(len(final_msgs["data"]), 5)
                self.assertIn("发布检查表", final_msgs["data"][-1]["content"])

                # 5. Projection reconciliation handles dsh's items-based ticket/decision views and ended outcomes.
                op_cancel = str(uuid.uuid4())
                cancel_receipt = await (
                    await client.post(
                        "/momo/v1/conversation/messages",
                        headers=auth,
                        json={"operation_id": op_cancel, "content": "先起草一份长报告"},
                    )
                ).json()
                cancel_run_id = cancel_receipt["run_id"]
                gateway._apply_dsh_projections(
                    {"health": {"runtime": {"state": "ready"}}},
                    [
                        {"id": "t-stop-1", "state": "ended", "ended": {"outcome": "stopped"}},
                        {"id": "t-open-proactive", "title": "核对 12 席位年付报价", "state": "open", "stage": "working", "strength": "inferred", "actions": {"stop": True}},
                        {"id": "t-queued-chat", "title": "检索上周架构纪要", "state": "open", "stage": "working", "action": "queued", "strength": "explicit", "actions": {"stop": True}},
                    ],
                    [{"id": "d-stop-1", "kind": "accept", "ticketId": "t-stop-1", "triggerIds": [f"momo:user-{op_cancel}"]}],
                )
                runs_after_stop = await (await client.get("/momo/v1/conversation/runs", headers=auth)).json()
                stopped_entry = next(r for r in runs_after_stop["data"] if r["run_id"] == cancel_run_id)
                self.assertEqual(stopped_entry["status"], "cancelled")
                bg_items = {w["id"]: w for w in runs_after_stop["background_work"]}
                self.assertNotIn("superagent:t-stop-1", bg_items)
                self.assertEqual(bg_items["superagent:t-open-proactive"]["state"], "running")
                self.assertEqual(bg_items["superagent:t-open-proactive"]["native_state"], "proactive:working")
                self.assertEqual(bg_items["superagent:t-queued-chat"]["state"], "queued")
                cancel_bg = await (
                    await client.post(
                        "/momo/v1/conversation/work/superagent:t-open-proactive/cancel",
                        headers=auth,
                        json={"operation_id": str(uuid.uuid4()), "execution_generation": 1},
                    )
                ).json()
                self.assertEqual(cancel_bg["state"], "cancelled")
                runs_after_bg_cancel = await (await client.get("/momo/v1/conversation/runs", headers=auth)).json()
                self.assertEqual([w["id"] for w in runs_after_bg_cancel["background_work"]], ["superagent:t-queued-chat"])

                # Each committed batch wakes its own source, even while other audio awaits ASR.
                p1 = make_source_payload("计费模块核对", ["咱们看一下 billing.py 里的年付折扣系数"])
                p1["pending_transcription_ranges"] = [{"start": 1761897610, "end": 1761897640}]
                other = make_source_payload("另一段录音", ["尚未收到这段录音的完成通知"])
                cstore = ContextStore(data / "context")
                try:
                    synced_stream = cstore.sync_source(p1)
                    cstore.sync_source(other)
                finally:
                    cstore.close()
                notify = {"origin": "source_sync", "source_id": synced_stream["source_id"]}
                async def notify_commit():
                    response = await client.post("/momo/v1/proactive/ingest", headers=auth, json=notify)
                    self.assertEqual((await response.json())["count"], 0)
                    # A late upload is acknowledged immediately but still waits for its window.
                    return len(gateway.flush_pending_transcripts(now=time.time() + 301))
                self.assertEqual(await notify_commit(), 1)
                self.assertEqual(await notify_commit(), 0)
                polled3_a = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={polled2['next_cursor']}", headers=bridge_headers)
                ).json()

                # An older audio window can finish after a newer one. A shared timestamp is also valid.
                earlier = {"id": str(uuid.uuid4()), "recorded_at": 1761897590, "text": "定下来统一改成 0.80"}
                same_time = {**p1["spans"][0], "id": str(uuid.uuid4()), "text": "同时核对报价单"}
                p2 = {**p1, "version": 2, "spans": [earlier, *p1["spans"], same_time]}
                p2["text_sha256"] = digest("\n".join(span["text"] for span in p2["spans"]))
                cstore = ContextStore(data / "context")
                try:
                    cstore.sync_source(p2)
                finally:
                    cstore.close()
                self.assertEqual(await notify_commit(), 1)
                self.assertEqual(await notify_commit(), 0)
                polled3 = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={polled3_a['next_cursor']}", headers=bridge_headers)
                ).json()
                events = [event for event in (*polled3_a["events"], *polled3["events"]) if event.get("source_id")]
                self.assertEqual([event["source_id"] for event in events], [synced_stream["source_id"]] * 2)
                self.assertIn("billing.py", events[0]["text"])
                self.assertIn("0.80", events[1]["text"])
                self.assertIn("同时核对报价单", events[1]["text"])
                self.assertNotIn("billing.py", events[1]["text"].split("[本次新增转写]")[-1])
                # Clear the unrelated source separately before subsequent unscoped manual ingests.
                notify["source_id"] = other["library_id"] + "/" + other["session_id"]
                self.assertEqual(await notify_commit(), 1)

                # 7. Long recordings (>300 spans) preserve trigger text in thread context without 120-span truncation.
                long_sess = str(uuid.uuid4())
                long_texts = [f"前段闲聊第 {i} 句：嗯" for i in range(260)]
                long_texts.append("刚才定下来把 pricing_config.json 里的试用额度统一改成 200。")
                cstore = ContextStore(data / "context")
                try:
                    p_long = make_source_payload("超长评审录音", long_texts, session_id=long_sess)
                    p_long["ended_at"] = 1761905000.0
                    synced_long = cstore.sync_source(p_long)
                finally:
                    cstore.close()

                await client.post("/momo/v1/proactive/ingest", headers=auth, json={})
                polled_long = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={polled3['next_cursor']}", headers=bridge_headers)
                ).json()
                long_trig = next(e for e in polled_long["events"] if e.get("source_id") == synced_long["source_id"])
                long_ctx = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id={long_trig['thread_id']}&message_id={long_trig['id']}&source_id={synced_long['source_id']}",
                        headers=bridge_headers,
                    )
                ).json()
                matched_msg = next((m for m in long_ctx["messages"] if m["id"] == long_trig["id"]), None)
                self.assertIsNotNone(matched_msg)
                self.assertIn("pricing_config.json", matched_msg["text"])
                self.assertIn("200", matched_msg["text"])

                # 8. Unpolled transcript micro-triggers coalesce cleanly while preserving monotonic seq.
                sid_backlog = "lib/backlog-rec"
                for idx in range(5):
                    gateway.bridge.enqueue_trigger(
                        trigger_id=f"momo:transcript:{sid_backlog}:rev{idx}",
                        kind="transcripts",
                        thread_id=f"transcript:{sid_backlog}",
                        message_id=f"transcript:{sid_backlog}:rev{idx}",
                        source_id=sid_backlog,
                        title="积压录音",
                        addressed=False,
                        observed=True,
                        text=f"[MoMo 同步录音转写 | source_id={sid_backlog} | 标题=积压录音]\n[20:0{idx}:00] 第 {idx} 段讨论内容",
                    )
                merged_count = gateway.bridge.coalesce_unpolled_transcripts(max_chars=2400)
                self.assertEqual(merged_count, 4)
                polled_backlog = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={polled_long['next_cursor']}", headers=bridge_headers)
                ).json()
                backlog_events = [e for e in polled_backlog["events"] if e.get("source_id") == sid_backlog]
                self.assertEqual(len(backlog_events), 1)
                for idx in range(5):
                    self.assertIn(f"第 {idx} 段讨论内容", backlog_events[0]["text"])

                # 9. Non-append revision updates (diarization / summary / speaker re-segmentation with no newer recorded_at)
                #    advance watermarks silently and emit ZERO duplicate historical triggers; cross-day triggers include explicit dates.
                self.assertIn("录音时间=", pt["text"])
                self.assertIn("当前时间=", pt["text"])
                self.assertIn("[日期参考：本段录音记录于", pt["text"])
                self.assertEqual(pt["at"], "2025-10-31T08:00:00Z")
                self.assertEqual(pt["thread_id"], f"transcript:{synced_proactive['source_id']}:s0")

                cstore = ContextStore(data / "context")
                try:
                    diarized_payload = make_source_payload(
                        "晚间备忘（已说话人分离）",
                        ["备忘一下：", "明早九点前把发布检查表整理出来。"],
                    )
                    # Keep session_id identical and span timestamps <= original 1761897600.0 so this is a pure diarization re-segmentation!
                    src_uuid = synced_proactive["source_id"].split("/", 1)[1]
                    diarized_payload["session_id"] = src_uuid
                    diarized_payload["version"] = 2
                    diarized_payload["ended_at"] = 1761897600.0
                    diarized_payload["spans"][0]["recorded_at"] = 1761897595.0
                    diarized_payload["spans"][0]["speaker"] = "Speaker 1"
                    diarized_payload["spans"][1]["recorded_at"] = 1761897600.0
                    diarized_payload["spans"][1]["speaker"] = "Speaker 1"
                    cstore.sync_source(diarized_payload)
                finally:
                    cstore.close()

                re_ingested = await (await client.post("/momo/v1/proactive/ingest", headers=auth, json={})).json()
                self.assertEqual(re_ingested["count"], 0)

                # Ended ticket on the same 5-minute window forces next window suffix (:r2) instead of zombie-reopening ended ticket.
                gateway._cached_tickets = [
                    {
                        "id": "t-ended-old",
                        "title": "旧录音核查",
                        "state": "ended",
                        "ended": {"outcome": "dropped", "at": "2026-11-01T10:05:00Z", "reason": "历史沟通事项已过时"},
                        "threads": [f"momo:{pt['thread_id']}"],
                        "strength": "inferred",
                        "createdAt": "2026-11-01T10:00:00Z",
                        "updatedAt": "2026-11-01T10:05:00Z",
                        "summary": "核查后续记录发现该事项已在昨日完成，静默跳过。",
                    },
                    {
                        "id": "t-live-worker",
                        "title": "整理 Q4 架构评审纪要",
                        "state": "open",
                        "stage": "working",
                        "strength": "inferred",
                        "threads": [f"momo:{pt['thread_id']}:r2"],
                        "createdAt": "2026-11-03T04:10:00Z",
                        "updatedAt": "2026-11-03T04:12:00Z",
                        "mandate": {"strength": "inferred", "scope": "核查录音中的 Q4 架构改动清单并生成评审纪要草稿"},
                        "decision": {
                            "outcome": "accept",
                            "rules": [{"id": "r1", "name": "明确备忘与交付物起草", "matched": True}],
                            "triggerIds": [f"momo:{pt['id']}"],
                        },
                        "actions": {"stop": True},
                    },
                ]

                cstore = ContextStore(data / "context")
                try:
                    appended_payload = dict(diarized_payload)
                    appended_payload["version"] = 3
                    appended_payload["spans"] = [
                        *diarized_payload["spans"],
                        {"id": str(uuid.uuid4()), "text": "再补一句：把灰度回滚脚本也记上。", "recorded_at": 1761897620.0},
                    ]
                    appended_payload["text_sha256"] = digest("\n".join(s["text"] for s in appended_payload["spans"]))
                    cstore.sync_source(appended_payload)
                finally:
                    cstore.close()

                appended_ingested = await (await client.post("/momo/v1/proactive/ingest", headers=auth, json={})).json()
                self.assertEqual(appended_ingested["count"], 1)
                polled_appended = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={polled_backlog['next_cursor']}", headers=bridge_headers)
                ).json()
                self.assertTrue(polled_appended["events"][0]["thread_id"].endswith(":r2"))

                # 10. Task overview (/works) & live task detail (/work/{id}) decompress zstd worker logs cleanly.
                from compression import zstd

                worker_dir = data / "superagent/dsh-home/sessions/2026-11-03/worker-t-live-worker"
                worker_dir.mkdir(parents=True, exist_ok=True)
                sample_events = [
                    {"type": "session", "version": 4, "id": "worker-t-live-worker", "cwd": str(data / "superagent/work/q4-review")},
                    {"type": "turn/start", "seq": 1, "time": 1793611800000, "data": {"turn": 1}},
                    {"type": "step/start", "seq": 2, "time": 1793611801000, "data": {"turn": 1, "step": 1}},
                    {
                        "type": "tool/call",
                        "seq": 3,
                        "time": 1793611802000,
                        "data": {
                            "turn": 1,
                            "step": 1,
                            "callId": "call-todo",
                            "name": "todo_write",
                            "arguments": json.dumps(
                                {
                                    "todos": [
                                        {"id": "1", "content": "读取完整录音与后续聊天记录", "status": "completed"},
                                        {"id": "2", "content": "输出 Q4 架构评审纪要草稿", "status": "in_progress"},
                                    ]
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                    {
                        "type": "tool/call",
                        "seq": 4,
                        "time": 1793611803000,
                        "data": {
                            "turn": 1,
                            "step": 1,
                            "callId": "call-bash-1",
                            "name": "bash",
                            "arguments": json.dumps(
                                {
                                    "description": "核查源录音完整原文与近期记录",
                                    "command": '"$DSH_SUPERAGENT_MOMO_CLI" recordings --limit 10',
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                    {
                        "type": "tool/result",
                        "seq": 5,
                        "time": 1793611804000,
                        "data": {"message": {"toolCallId": "call-bash-1", "isError": False}},
                    },
                    {
                        "type": "tool/call",
                        "seq": 6,
                        "time": 1793611805000,
                        "data": {
                            "turn": 1,
                            "step": 2,
                            "callId": "call-sub-1",
                            "name": "subagent",
                            "arguments": json.dumps(
                                {"role": "代码核查子代理", "prompt": "核对网关路由与单测覆盖情况"},
                                ensure_ascii=False,
                            ),
                        },
                    },
                ]
                jsonl_bytes = ("\n".join(json.dumps(ev, ensure_ascii=False) for ev in sample_events) + "\n").encode("utf-8")
                (worker_dir / "session.v4.jsonl.zstd").write_bytes(zstd.compress(jsonl_bytes))

                works_overview = await (await client.get("/momo/v1/conversation/works?limit=10", headers=auth)).json()
                self.assertEqual([w["id"] for w in works_overview["active"]], ["superagent:t-live-worker"])
                self.assertEqual(works_overview["recent"], [])
                self.assertEqual([w["id"] for w in works_overview["skipped"]], ["superagent:t-ended-old"])
                self.assertEqual(works_overview["skipped"][0]["state"], "dropped")

                detail_resp = await client.get("/momo/v1/conversation/work/superagent%3At-live-worker", headers=auth)
                self.assertEqual(detail_resp.status, 200)
                detail = await detail_resp.json()
                self.assertEqual(detail["title"], "整理 Q4 架构评审纪要")
                self.assertEqual(detail["origin_kind"], "proactive_transcript")
                self.assertEqual(detail["origin_label"], "录音主动派发")
                self.assertEqual(detail["scope"], "核查录音中的 Q4 架构改动清单并生成评审纪要草稿")
                self.assertEqual(detail["matched_rules"], ["明确备忘与交付物起草"])
                self.assertIsNotNone(detail["source_recorded_at"])
                self.assertEqual(detail["turn_count"], 1)
                self.assertEqual(len(detail["todos"]), 2)
                self.assertEqual(len(detail["activities"]), 2)
                self.assertEqual(detail["activities"][0]["title"], "核查源录音完整原文与近期记录")
                self.assertEqual(detail["activities"][0]["status"], "completed")
                self.assertIn("momo-cli recordings", detail["activities"][0]["detail"])
                self.assertEqual(detail["activities"][1]["kind"], "subagent")
                self.assertEqual(detail["activities"][1]["status"], "running")

                # 11. Real dsh TicketList (int counts + dict threads) & explicit-routed TicketDetail schema.
                raw_uuid_sid = f"dev-uuid/{uuid.uuid4()}"
                gateway.bridge.enqueue_trigger(
                    trigger_id=f"momo:transcript:{raw_uuid_sid}:0:1:abc",
                    kind="transcripts",
                    thread_id=f"transcript:{raw_uuid_sid}",
                    message_id=f"transcript:{raw_uuid_sid}:0:1:abc",
                    source_id=raw_uuid_sid,
                    title=raw_uuid_sid,
                    addressed=False,
                    observed=True,
                    text=f"[MoMo 同步录音转写 | source_id={raw_uuid_sid}]\n[2026-10-30 16:40:04] 按主分支官网整理设计参数",
                )
                gateway._cached_tickets = [
                    {
                        "id": "t-real-dsh-explicit",
                        "title": "按当前主分支官网提取设计参数",
                        "state": "ended",
                        "stage": "ended",
                        "strength": "explicit",
                        "ended": {"at": "2026-11-03T04:27:01.996Z", "by": "executor", "outcome": "dropped"},
                        "assignments": 59,
                        "inputs": 155,
                        "undelivered": 0,
                        "threads": [
                            {
                                "key": f"momo:transcript:{raw_uuid_sid}",
                                "source": "momo",
                                "title": raw_uuid_sid,
                                "facts": {},
                            }
                        ],
                        "mandate": {
                            "strength": "explicit",
                            "basis": {
                                "source": "momo",
                                "scope": {
                                    "stream": "transcripts",
                                    "messageId": f"transcript:{raw_uuid_sid}:0:1:abc",
                                    "threadId": f"transcript:{raw_uuid_sid}",
                                    "sourceId": raw_uuid_sid,
                                    "title": raw_uuid_sid,
                                },
                            },
                        },
                        "decision": {
                            "kind": "accept",
                            "outcome": "accept",
                            "reason": [{"code": "explicitRouted"}],
                            "triggerIds": [f"momo:transcript:{raw_uuid_sid}:0:1:abc"],
                            "thread": f"momo:transcript:{raw_uuid_sid}",
                            "rules": [],
                        },
                        "createdAt": "2026-11-02T09:36:37.244Z",
                        "updatedAt": "2026-11-03T04:27:01.996Z",
                    }
                ]
                real_works_resp = await client.get("/momo/v1/conversation/works?limit=10", headers=auth)
                self.assertEqual(real_works_resp.status, 200)
                real_works = await real_works_resp.json()
                self.assertEqual(real_works["recent"], [])
                self.assertEqual(len(real_works["skipped"]), 1)
                self.assertEqual(real_works["skipped"][0]["id"], "superagent:t-real-dsh-explicit")
                self.assertEqual(real_works["skipped"][0]["origin_kind"], "proactive_transcript")
                self.assertEqual(real_works["skipped"][0]["origin_label"], "录音主动派发")
                self.assertIsNotNone(real_works["skipped"][0]["source_recorded_at"])

                real_detail_resp = await client.get(
                    "/momo/v1/conversation/work/superagent%3At-real-dsh-explicit", headers=auth
                )
                self.assertEqual(real_detail_resp.status, 200)
                real_detail = await real_detail_resp.json()
                self.assertEqual(real_detail["scope"], "编排器显式路由派发")
                self.assertEqual(real_detail["origin_label"], "录音主动派发")
                self.assertIsNone(real_detail["source_title"])  # Raw UUID fallback suppressed when title == source_id
                self.assertIn("按主分支官网整理设计参数", real_detail["trigger_preview"])
                self.assertEqual(
                    gateway._thread_keys(gateway._cached_tickets[0]["threads"]),
                    [f"momo:transcript:{raw_uuid_sid}"],
                )

                # 12. Natural 15-min session-gap segmentation (replaces 5-min hard bucket) + anti-duplicate context + .html/.md deliverables.
                from conversation_store import collect_deliverable_attachments
                from superagent_runtime import DEFAULT_PROACTIVE_RULES, LEGACY_PROACTIVE_RULE_IDS, MOMO_PROMPT_CONFIG

                self.assertIn(["focused_local_change", "grounded_artifact_and_audit"], LEGACY_PROACTIVE_RULE_IDS)
                self.assertIn(["research_and_synthesis", "focused_local_change"], LEGACY_PROACTIVE_RULE_IDS)
                self.assertIn(["recording_followup"], LEGACY_PROACTIVE_RULE_IDS)
                self.assertEqual(
                    [rule["id"] for rule in DEFAULT_PROACTIVE_RULES],
                    ["recording_followup", "situational_stewardship"],
                )
                self.assertTrue(all(rule["exploratory"] for rule in DEFAULT_PROACTIVE_RULES))
                steward_rule = next(r for r in DEFAULT_PROACTIVE_RULES if r["id"] == "situational_stewardship")
                self.assertIn("1v1 飞书私聊", steward_rule["instruction"])
                self.assertIn("[待回复]", steward_rule["instruction"])
                self.assertIn("momo-choices", steward_rule["instruction"])
                self.assertIn("1v1 飞书私聊", MOMO_PROMPT_CONFIG["scope"])

                cursor_before_seg = (
                    await (await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge_headers)).json()
                )
                # Poll to latest cursor first
                all_trigs = gateway.bridge.db.execute("SELECT coalesce(max(seq), 0) FROM triggers").fetchone()[0]

                startup_sess = str(uuid.uuid4())
                base_ts = 1762000000.0
                cstore = ContextStore(data / "context")
                try:
                    # Continuous 22-minute startup discussion crossing multiple 5-min boundaries (0m, 6m, 13m, 21m) -> ALL stay on :s0!
                    seg_p1 = make_source_payload("AI 创业讨论", ["我们在讨论面向律所的合同审阅 Agent 切入点"], session_id=startup_sess)
                    seg_p1["spans"][0]["recorded_at"] = base_ts
                    seg_p1["ended_at"] = base_ts
                    synced_seg = cstore.sync_source(seg_p1)
                finally:
                    cstore.close()

                await client.post("/momo/v1/proactive/ingest", headers=auth, json={})
                seg_poll_1 = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={all_trigs}", headers=bridge_headers)
                ).json()
                self.assertEqual(len(seg_poll_1["events"]), 1)
                self.assertEqual(seg_poll_1["events"][0]["thread_id"], f"transcript:{synced_seg['source_id']}:s0")

                # Simulate an open exploratory ticket on :s0, then append spans at +6m, +13m, +21m (each gap < 15m, total > 20m!)
                gateway._cached_tickets = [
                    {
                        "id": "tkt_startup123456",
                        "name": "legal-agent-plan-tkt_startup1",
                        "title": "律所合同审阅 Agent 创业方案推演",
                        "state": "open",
                        "stage": "working",
                        "strength": "inferred",
                        "threads": [f"momo:transcript:{synced_seg['source_id']}:s0"],
                        "createdAt": "2026-11-03T09:00:00Z",
                        "updatedAt": "2026-11-03T09:05:00Z",
                    }
                ]
                cstore = ContextStore(data / "context")
                try:
                    seg_p2 = make_source_payload(
                        "AI 创业讨论",
                        [
                            "我们在讨论面向律所的合同审阅 Agent 切入点",
                            "定价可以按席位订阅加审阅量阶梯计费",
                            "渠道先打精品商事律所合伙人转介绍",
                            "MVP 首月只做 NDA 与采购合同双语批注",
                        ],
                        session_id=startup_sess,
                    )
                    seg_p2["version"] = 2
                    seg_p2["spans"][0]["recorded_at"] = base_ts
                    seg_p2["spans"][1]["recorded_at"] = base_ts + 360.0   # +6 min
                    seg_p2["spans"][2]["recorded_at"] = base_ts + 780.0   # +13 min
                    seg_p2["spans"][3]["recorded_at"] = base_ts + 1260.0  # +21 min (all adjacent gaps <= 8m < 15m!)
                    seg_p2["ended_at"] = base_ts + 1260.0
                    cstore.sync_source(seg_p2)
                finally:
                    cstore.close()

                await client.post("/momo/v1/proactive/ingest", headers=auth, json={})
                seg_poll_2 = await (
                    await client.get(
                        f"/momo/internal/superagent/triggers?after={seg_poll_1['next_cursor']}",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(len(seg_poll_2["events"]), 1)
                # Stays on exact same :s0 thread so live open ticket receives streamed follow-up via Subscription!
                self.assertEqual(seg_poll_2["events"][0]["thread_id"], f"transcript:{synced_seg['source_id']}:s0")
                self.assertIn("[近期相关工单：tkt_startup123456", seg_poll_2["events"][0]["text"])

                # Now append two distinct offline chunks separated by a 40-minute silence (+61m and +105m) -> splits into :s1 and :s2!
                cstore = ContextStore(data / "context")
                try:
                    seg_p3 = dict(seg_p2)
                    seg_p3["version"] = 3
                    seg_p3["spans"] = [
                        *seg_p2["spans"],
                        {"id": str(uuid.uuid4()), "text": "下午复盘一下刚才那套律所方案的技术栈", "recorded_at": base_ts + 3660.0},
                        {"id": str(uuid.uuid4()), "text": "晚上顺便聊个独立话题：下周团队周会改模板", "recorded_at": base_ts + 6300.0},
                    ]
                    seg_p3["ended_at"] = base_ts + 6300.0
                    seg_p3["text_sha256"] = digest("\n".join(s["text"] for s in seg_p3["spans"]))
                    cstore.sync_source(seg_p3)
                finally:
                    cstore.close()

                split_ingest = await (await client.post("/momo/v1/proactive/ingest", headers=auth, json={})).json()
                self.assertEqual(split_ingest["count"], 2)
                # Coalescing unpolled triggers MUST NOT merge :s1 and :s2 together!
                self.assertEqual(gateway.bridge.coalesce_unpolled_transcripts(max_chars=2400), 0)
                seg_poll_3 = await (
                    await client.get(
                        f"/momo/internal/superagent/triggers?after={seg_poll_2['next_cursor']}",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(
                    [e["thread_id"] for e in seg_poll_3["events"]],
                    [f"transcript:{synced_seg['source_id']}:s1", f"transcript:{synced_seg['source_id']}:s2"],
                )

                # Context endpoint parses :s1 thread_id cleanly and exposes recent_tickets in body!
                seg_ctx = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id={seg_poll_3['events'][0]['thread_id']}&message_id={seg_poll_3['events'][0]['id']}",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(seg_ctx["body"]["source_id"], synced_seg["source_id"])
                self.assertEqual(seg_ctx["body"]["recent_tickets"][0]["id"], "tkt_startup123456")

                # Deliverable attachments (.html + .md) in workspace/<ticket_name>/ attach automatically to assistant message & work detail!
                deliverable_dir = data / "workspace/legal-agent-plan-tkt_startup1"
                deliverable_dir.mkdir(parents=True, exist_ok=True)
                html_path = deliverable_dir / "startup-roadmap.html"
                md_path = deliverable_dir / "market-research.md"
                html_path.write_text("<!doctype html><html><body><h1>合同审阅 Agent 方案对比</h1></body></html>", encoding="utf-8")
                md_path.write_text("# 市场与竞品调研\n\n| 方案 | 切入速度 |\n| --- | --- |\n| NDA 双语批注 | 快 |\n", encoding="utf-8")

                # Outside-sandbox path (/etc/hosts) must NEVER be collected!
                outside_attempt = collect_deliverable_attachments(
                    f"参考 /etc/hosts 与 {html_path}",
                    allowed_roots=[data / "workspace"],
                    extra_dirs=[deliverable_dir],
                    source_key="sec-check",
                )
                self.assertIsNotNone(outside_attempt)
                self.assertEqual([a["name"] for a in outside_attempt], ["startup-roadmap.html"])

                deliver_resp = await client.post(
                    "/momo/internal/superagent/outbound",
                    headers=bridge_headers,
                    json={
                        "id": "out-startup-deliverable",
                        "kind": "reply",
                        "channel": {"source": "momo", "id": seg_poll_1["events"][0]["thread_id"], "thread": seg_poll_1["events"][0]["thread_id"]},
                        "ticket_id": "tkt_startup123456",
                        "text": "已结合刚才关于律所合同审阅 Agent 的讨论，整理了市场切入对比看板与调研纪要。",
                    },
                )
                self.assertEqual(deliver_resp.status, 200)
                msgs_with_att = await (await client.get("/momo/v1/conversation/messages", headers=auth)).json()
                latest_assistant = msgs_with_att["data"][-1]
                self.assertEqual(latest_assistant["role"], "assistant")
                self.assertEqual(
                    [a["name"] for a in latest_assistant["attachments"]],
                    ["startup-roadmap.html", "market-research.md"],
                )
                self.assertEqual(latest_assistant["attachments"][0]["media_type"], "text/html")
                self.assertIn("<h1>合同审阅 Agent 方案对比</h1>", latest_assistant["attachments"][0]["text"])
                self.assertEqual(latest_assistant["attachments"][1]["media_type"], "text/markdown")

                dream_png = b"\x89PNG\r\n\x1a\n" + (b"d" * (1_800_000 - 8))
                poster_png = b"\x89PNG\r\n\x1a\n" + (b"p" * (5 * 1024 * 1024 - 8))
                (deliverable_dir / "dream.png").write_bytes(dream_png)
                (deliverable_dir / "poster.png").write_bytes(poster_png)
                (deliverable_dir / "clip.mp4").write_bytes(b"x" * (50 * 1024 * 1024 + 1))
                (deliverable_dir / "notes.pdf").write_bytes(b"%PDF-1.7")
                async with client.post(
                    "/momo/internal/superagent/outbound",
                    headers=bridge_headers,
                    json={
                        "id": "out-startup-binary-deliverable",
                        "kind": "reply",
                        "channel": {"source": "momo", "id": seg_poll_1["events"][0]["thread_id"]},
                        "ticket_id": "tkt_startup123456",
                        "text": "附件：[下载](notes.pdf)\n附件：[下载](dream.png)\n附件：[下载](poster.png)\n附件：[下载](clip.mp4)",
                    },
                ) as reply:
                    self.assertEqual(reply.status, 200)
                messages = await (await client.get("/momo/v1/conversation/messages", headers=auth)).json()
                delivery = messages['data'][-1]
                self.assertIn('单文件超过 50 MiB', delivery['content'])
                self.assertIn('clip.mp4', delivery['content'])
                self.assertNotIn('附件：[下载]', delivery['content'])
                self.assertEqual([item['name'] for item in delivery['attachments']], ['notes.pdf', 'dream.png', 'poster.png'])
                self.assertIn('data', delivery['attachments'][1])
                poster_att = delivery['attachments'][2]
                self.assertNotIn('data', poster_att)
                poster_sha = poster_att['asset_sha256']
                async with client.get(f"/momo/v1/conversation/attachments/{poster_sha}", headers=auth) as raw_resp:
                    self.assertEqual(raw_resp.status, 200)
                    self.assertEqual(raw_resp.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(await raw_resp.read(), poster_png)
                async with client.get("/momo/v1/conversation/attachments/not-a-digest", headers=auth) as bad_resp:
                    self.assertEqual(bad_resp.status, 400)
                async with client.get(f"/momo/v1/conversation/attachments/{'0' * 64}", headers=auth) as miss_resp:
                    self.assertEqual(miss_resp.status, 404)
                from rtc_transport import permitted_route
                self.assertIsNotNone(permitted_route("GET", f"/momo/v1/conversation/attachments/{poster_sha}"))
                self.assertIsNotNone(permitted_route("POST", "/momo/v1/conversation/attachments"))
                self.assertIsNone(permitted_route("POST", "/momo/v1/conversation/attachments?foo=1"))
                self.assertIsNone(permitted_route("GET", "/momo/v1/conversation/attachments/../etc/passwd"))

                # Independent binary upload endpoint: advertises capability, stores lossless original up to 50 MiB,
                # enforces 100 MiB per-message total, and materializes original bytes on disk for the Agent.
                conv_meta = await (await client.get("/momo/v1/conversation", headers=auth)).json()
                self.assertTrue(conv_meta["capabilities"]["binary_attachment_upload"])
                raw_screenshot = b"\x89PNG\r\n\x1a\n" + (b"S" * (6 * 1024 * 1024 - 8))
                expected_sha = hashlib.sha256(raw_screenshot).hexdigest()
                async with client.post(
                    "/momo/v1/conversation/attachments",
                    headers={**auth, "Content-Type": "image/png", "Idempotency-Key": "66666666-6666-6666-6666-666666666666", "X-MoMo-Filename": "retina.png"},
                    data=raw_screenshot,
                ) as up_resp:
                    self.assertEqual(up_resp.status, 200)
                    up_body = await up_resp.json()
                    self.assertEqual(up_body["asset_sha256"], expected_sha)
                    self.assertEqual(up_body["byte_count"], len(raw_screenshot))
                    self.assertEqual(up_body["media_type"], "image/png")
                async with client.post(
                    "/momo/v1/conversation/attachments",
                    headers={**auth, "Content-Type": "image/png"},
                    data=b"",
                ) as empty_resp:
                    self.assertEqual(empty_resp.status, 400)
                async with client.post(
                    "/momo/v1/conversation/attachments",
                    headers={**auth, "Content-Type": "image/png"},
                    data=b"Z" * (50 * 1024 * 1024 + 1),
                ) as huge_up_resp:
                    self.assertEqual(huge_up_resp.status, 413)
                async with client.get(f"/momo/v1/conversation/attachments/{expected_sha}", headers=auth) as dl_resp:
                    self.assertEqual(dl_resp.status, 200)
                    self.assertEqual(await dl_resp.read(), raw_screenshot)

                import base64 as _b64
                thumb_b64 = _b64.b64encode(b"\xff\xd8\xff\xe0thumb").decode("ascii")
                msg_op = "77777777-7777-7777-7777-777777777777"
                att_id = "88888888-8888-8888-8888-888888888888"
                async with client.post(
                    "/momo/v1/conversation/messages",
                    headers={**auth, "Idempotency-Key": msg_op},
                    json={
                        "operation_id": msg_op,
                        "content": "帮我看下这张高清截图",
                        "intent": "new",
                        "attachments": [
                            {
                                "id": att_id,
                                "name": "retina.png",
                                "kind": "image",
                                "media_type": "image/png",
                                "byte_count": len(raw_screenshot),
                                "asset_sha256": expected_sha,
                                "preview": thumb_b64,
                            }
                        ],
                    },
                ) as msg_resp:
                    self.assertEqual(msg_resp.status, 200)
                saved_original = gateway.data / "workspace/attachments" / f"{att_id[:8]}_retina.png"
                self.assertTrue(saved_original.is_file())
                self.assertEqual(saved_original.read_bytes(), raw_screenshot)

                # Uploaded asset references enforce 100 MiB total per message (e.g. 3 x 40 MiB rejected).
                forty_mib_sha = hashlib.sha256(b"forty").hexdigest()
                forty_path = gateway.attachment_assets / forty_mib_sha
                with forty_path.open("wb") as fh:
                    fh.truncate(40 * 1024 * 1024)
                try:
                    two_ok = gateway._validate_attachments([
                        {"id": "99999999-9999-9999-9999-999999999991", "name": "1.webp", "kind": "image",
                         "media_type": "image/webp", "byte_count": 40 * 1024 * 1024, "asset_sha256": forty_mib_sha},
                        {"id": "99999999-9999-9999-9999-999999999992", "name": "2.heic", "kind": "image",
                         "media_type": "image/heic", "byte_count": 40 * 1024 * 1024, "asset_sha256": forty_mib_sha},
                    ])
                    self.assertEqual(len(two_ok), 2)
                    with self.assertRaises(ValueError):
                        gateway._validate_attachments([
                            {"id": "99999999-9999-9999-9999-999999999993", "name": "1.webp", "kind": "image",
                             "media_type": "image/webp", "byte_count": 40 * 1024 * 1024, "asset_sha256": forty_mib_sha},
                            {"id": "99999999-9999-9999-9999-999999999994", "name": "2.webp", "kind": "image",
                             "media_type": "image/webp", "byte_count": 40 * 1024 * 1024, "asset_sha256": forty_mib_sha},
                            {"id": "99999999-9999-9999-9999-999999999995", "name": "3.webp", "kind": "image",
                             "media_type": "image/webp", "byte_count": 40 * 1024 * 1024, "asset_sha256": forty_mib_sha},
                        ])
                finally:
                    forty_path.unlink(missing_ok=True)

                # Per-message attachment count limit allows up to 9 items and rejects 10.
                tiny_sha = hashlib.sha256(b"tiny-png").hexdigest()
                tiny_path = gateway.attachment_assets / tiny_sha
                tiny_path.write_bytes(b"tiny-png")
                try:
                    nine_items = [
                        {
                            "id": f"88888888-8888-8888-8888-88888888880{idx}",
                            "name": f"img-{idx}.png",
                            "kind": "image",
                            "media_type": "image/png",
                            "byte_count": 8,
                            "asset_sha256": tiny_sha,
                        }
                        for idx in range(1, 10)
                    ]
                    self.assertEqual(len(gateway._validate_attachments(nine_items)), 9)
                    ten_items = nine_items + [
                        {
                            "id": "88888888-8888-8888-8888-888888888810",
                            "name": "img-10.png",
                            "kind": "image",
                            "media_type": "image/png",
                            "byte_count": 8,
                            "asset_sha256": tiny_sha,
                        }
                    ]
                    with self.assertRaises(ValueError):
                        gateway._validate_attachments(ten_items)
                finally:
                    tiny_path.unlink(missing_ok=True)

                # Legacy inline user-uploaded image validation still allows up to 4 MiB single and 5 MiB total.
                ok_img = _b64.b64encode(b"i" * (2 * 1024 * 1024)).decode("ascii")
                validated = gateway._validate_attachments([
                    {"id": "11111111-1111-1111-1111-111111111111", "name": "photo.png", "kind": "image",
                     "media_type": "image/png", "byte_count": 2 * 1024 * 1024, "data": ok_img}
                ])
                self.assertEqual(len(validated), 1)
                too_large_img = _b64.b64encode(b"j" * (4 * 1024 * 1024 + 1)).decode("ascii")
                with self.assertRaises(ValueError):
                    gateway._validate_attachments([
                        {"id": "22222222-2222-2222-2222-222222222222", "name": "huge.png", "kind": "image",
                         "media_type": "image/png", "byte_count": 4 * 1024 * 1024 + 1, "data": too_large_img}
                    ])
                three_mib = _b64.b64encode(b"k" * (3 * 1024 * 1024)).decode("ascii")
                with self.assertRaises(ValueError):
                    gateway._validate_attachments([
                        {"id": "33333333-3333-3333-3333-333333333333", "name": "a.png", "kind": "image",
                         "media_type": "image/png", "byte_count": 3 * 1024 * 1024, "data": three_mib},
                        {"id": "44444444-4444-4444-4444-444444444444", "name": "b.png", "kind": "image",
                         "media_type": "image/png", "byte_count": 3 * 1024 * 1024, "data": three_mib},
                    ])

                (deliverable_dir / "notes.pdf").write_bytes(b'%PDF-1.7 replaced')
                startup_detail = await (
                    await client.get("/momo/v1/conversation/work/superagent%3Atkt_startup123456", headers=auth)
                ).json()
                self.assertEqual(startup_detail["attachments"], delivery['attachments'])
                self.assertIn('clip.mp4', startup_detail['summary'])
            finally:
                await client.close()

    # The independent daily reading worker can outlive this test's temporary store.
    @patch.object(SuperAgentGateway, "_morning_briefings", new_callable=AsyncMock)
    async def test_source_upload_drives_ingest_and_retries_a_lost_receipt(self, _briefings):
        from context_server import ContextService
        import threading
        from aiohttp import ClientSession

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19835)
            gateway = SuperAgentGateway(data, conn, python_executable=Path(sys.executable), base_env={}, manage_dsh=False)
            async with TestClient(TestServer(gateway.create_app())) as client, ClientSession() as phone:
                context = ContextService(data, {**conn, "data_url": "http://127.0.0.1:0",
                                                "base_url": str(client.make_url("/")).rstrip("/")})
                server = threading.Thread(target=context.server.serve_forever, daemon=True)
                server.start()
                url = f"http://127.0.0.1:{context.server.server_port}/v1/sources"
                headers = {"Authorization": "Bearer " + context.key}
                payload = make_source_payload("同步测试", ["短句"])
                try:
                    with patch.object(context, "request", side_effect=TimeoutError):
                        async with phone.post(url, json=payload, headers=headers) as response:
                            self.assertEqual(response.status, 503)
                    for _ in range(2):
                        async with phone.post(url, json=payload, headers=headers) as response:
                            self.assertEqual(response.status, 200)
                    self.assertEqual(gateway.bridge.list_triggers(0)[0], [])
                    self.assertEqual(len(gateway.flush_pending_transcripts(now=time.time() + 301)), 1)
                    events = gateway.bridge.list_triggers(0)[0]
                    self.assertEqual(len(events), 1)
                    self.assertIn("短句", events[0]["text"])

                    # Writing a source without a commit notification must not start an idle scan.
                    source = ContextStore(data / "context")
                    try:
                        source.sync_source(make_source_payload("恢复测试", ["服务退出时已提交的内容"]))
                    finally:
                        source.close()
                    with patch.object(gateway, "ingest_context_sources", wraps=gateway.ingest_context_sources) as ingest:
                        await asyncio.sleep(1.7)
                        ingest.assert_not_called()
                finally:
                    await asyncio.to_thread(context.server.shutdown)
                    context.server.server_close()
                    server.join()

            restarted = SuperAgentGateway(data, conn, python_executable=Path(sys.executable), base_env={}, manage_dsh=False)
            async with TestClient(TestServer(restarted.create_app())):
                events = restarted.bridge.list_triggers(0)[0]
                self.assertEqual(len(events), 2)
                self.assertIn("服务退出时已提交的内容", events[-1]["text"])

    async def test_upgrade_reassesses_only_current_recording_day_once(self) -> None:
        import time
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19835)
            gateway = SuperAgentGateway(data, conn, python_executable=Path(sys.executable), base_env={}, manage_dsh=False)
            store = ContextStore(data / "context")
            try:
                for at, text in [(time.time() - 86400, "旧问题"), (time.time(), "方案的两个报价互相矛盾")]:
                    payload = make_source_payload("讨论", [f"[同事] {text}"])
                    payload["spans"][0]["recorded_at"] = at
                    store.sync_source(payload)
                gateway._ensure_proactive_baseline()
                self.assertEqual(gateway.ingest_context_sources(), [])
                with gateway.bridge.db:
                    gateway.bridge.db.execute("DELETE FROM meta WHERE key='recording_observations_v2'")
                self.assertEqual(len(gateway.ingest_context_sources()), 1)
                event = gateway.bridge.list_triggers(0)[0][0]
                self.assertIn("[他人:同事] 方案的两个报价互相矛盾", event["text"])
                self.assertEqual(event["actor_id"], "recorder")
                self.assertEqual(gateway.ingest_context_sources(), [])
            finally:
                store.close()
                gateway.bridge.close()
                gateway.store.db.close()

    async def test_recording_observations_keep_attribution_and_reach_assessment(self) -> None:
        from superagent_runtime import (
            DEFAULT_PROACTIVE_RULES,
            MOMO_PROMPT_CONFIG,
            classify_transcript_span,
        )

        for rule in DEFAULT_PROACTIVE_RULES:
            self.assertLessEqual(len(rule["instruction"]), 2000)
        self.assertIn("绝不仅限用户本人亲口发言或显式承诺", DEFAULT_PROACTIVE_RULES[0]["instruction"])
        self.assertIn("绝不退回“仅限本人发言/承诺”", MOMO_PROMPT_CONFIG["scope"])
        self.assertIn("orchestrator_eval_read", MOMO_PROMPT_CONFIG["overrides"]["runtime/admission"]["text"])
        self.assertIn("任务的题材、发起人和交付形式不限", MOMO_PROMPT_CONFIG["overrides"]["runtime/admission"]["text"])
        self.assertIn("[未确认说话人:...]", MOMO_PROMPT_CONFIG["overrides"]["runtime/admission"]["text"])
        self.assertIn("speaker_role", MOMO_PROMPT_CONFIG["overrides"]["runtime/work"]["text"])

        self.assertEqual(classify_transcript_span({"text": "[我] 我去整理一下文档"}), ("我", True, "我去整理一下文档"))
        self.assertEqual(
            classify_transcript_span({"text": "[Yunhao] 我来跟进", "is_owner": True}),
            ("Yunhao", True, "我来跟进"),
        )
        self.assertEqual(
            classify_transcript_span({"text": "[盛立] 我去把竞品调研做一下"}),
            ("盛立", False, "我去把竞品调研做一下"),
        )
        self.assertEqual(
            classify_transcript_span({"text": "[说话人 3] 我这边做了一个小型实验"}),
            ("说话人 3", None, "我这边做了一个小型实验"),
        )
        self.assertEqual(
            classify_transcript_span({"text": "[说话人 1] 刚才那个评测口径我们再对一下", "is_owner": False}),
            ("说话人 1", None, "刚才那个评测口径我们再对一下"),
        )

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19835)
            api_key = (data / "api-key").read_text(encoding="utf-8").strip()
            gateway = SuperAgentGateway(
                data,
                conn,
                python_executable=Path(sys.executable),
                base_env={},
                manage_dsh=False,
            )
            client = TestClient(TestServer(gateway.create_app()))
            await client.start_server()
            try:
                auth = {"Authorization": f"Bearer {api_key}"}
                bridge_headers = {"X-MoMo-Bridge": gateway.bridge_secret}

                # 1. Other-speaker content is an observation for assessment, including when the owner only says "嗯".
                cstore = ContextStore(data / "context")
                try:
                    other_only_payload = make_source_payload(
                        "多人讨论（仅他人发言）",
                        [
                            "[盛立] 到北京吃饭，跟我去买汉堡去。",
                            "[说话人 3] 我这边做了一个小型的实验，我去把线上报告拉出来看一下。",
                            "[我] 嗯。",
                        ],
                    )
                    other_only_payload["ended_at"] = 1761897630.0
                    synced_other = cstore.sync_source(other_only_payload)

                    # Additive is_owner metadata at the same revision enriches payload without raising a Conflict.
                    enriched_same_rev = dict(other_only_payload)
                    enriched_same_rev["spans"] = [
                        {**other_only_payload["spans"][0], "is_owner": False},
                        {**other_only_payload["spans"][1], "is_owner": False},
                        {**other_only_payload["spans"][2], "is_owner": True},
                    ]
                    same_receipt = cstore.sync_source(enriched_same_rev)
                    self.assertEqual(same_receipt["source_revision"], synced_other["source_revision"])
                finally:
                    cstore.close()

                ingested_other = await (await client.post("/momo/v1/proactive/ingest", headers=auth, json={})).json()
                self.assertEqual(ingested_other["count"], 1)
                first = await (await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge_headers)).json()
                event = first["events"][0]
                self.assertEqual(event["actor_id"], "recorder")
                self.assertFalse(event["human"])
                self.assertNotIn("addressed", event)
                self.assertIn("[他人:盛立]", event["text"])

                # 2. A subsequent passage keeps the original speakers in context.
                cstore = ContextStore(data / "context")
                try:
                    owner_followup_payload = dict(other_only_payload)
                    owner_followup_payload["version"] = 2
                    owner_followup_payload["spans"] = [
                        *other_only_payload["spans"],
                        {
                            "id": str(uuid.uuid4()),
                            "text": "[我] 那我今晚去把我们这边的 API 鉴权方案和灰度清单整理一版出来。",
                            "recorded_at": 1761897645.0,
                            "is_owner": True,
                        },
                    ]
                    owner_followup_payload["ended_at"] = 1761897645.0
                    owner_followup_payload["text_sha256"] = digest(
                        "\n".join(s["text"] for s in owner_followup_payload["spans"])
                    )
                    cstore.sync_source(owner_followup_payload)
                finally:
                    cstore.close()

                ingested_owner = await (await client.post("/momo/v1/proactive/ingest", headers=auth, json={})).json()
                self.assertEqual(ingested_owner["count"], 1)
                poll_1 = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={first['next_cursor']}", headers=bridge_headers)
                ).json()
                self.assertEqual(len(poll_1["events"]), 1)
                ev1 = poll_1["events"][0]
                self.assertEqual(ev1["actor_id"], "recorder")
                self.assertIn("[我（用户本人）] 那我今晚去把我们这边的 API 鉴权方案和灰度清单整理一版出来。", ev1["text"])
                self.assertIn("[近期前文参考]", ev1["text"])
                self.assertIn("[未确认说话人:说话人 3]", ev1["text"])

                ctx_1 = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id={ev1['thread_id']}&message_id={ev1['id']}",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(ctx_1["messages"][0]["from"], "owner")
                self.assertIn("[他人:盛立]", ctx_1["messages"][0]["text"])
                self.assertIn("[我（用户本人）]", ctx_1["messages"][0]["text"])

                # 3. Recorder observations also reach ongoing work.
                gateway._cached_tickets = [
                    {
                        "id": "tkt_live_auth",
                        "title": "API 鉴权方案整理",
                        "state": "open",
                        "stage": "working",
                        "threads": [f"momo:{ev1['thread_id']}"],
                    }
                ]
                cstore = ContextStore(data / "context")
                try:
                    colleague_reply_payload = dict(owner_followup_payload)
                    colleague_reply_payload["version"] = 3
                    colleague_reply_payload["spans"] = [
                        *owner_followup_payload["spans"],
                        {
                            "id": str(uuid.uuid4()),
                            "text": "[盛立] 我去把测试环境的密钥轮换脚本顺便跑一下。",
                            "recorded_at": 1761897665.0,
                            "is_owner": False,
                        },
                    ]
                    colleague_reply_payload["ended_at"] = 1761897665.0
                    colleague_reply_payload["text_sha256"] = digest(
                        "\n".join(s["text"] for s in colleague_reply_payload["spans"])
                    )
                    cstore.sync_source(colleague_reply_payload)
                finally:
                    cstore.close()

                ingested_live_other = await (
                    await client.post("/momo/v1/proactive/ingest", headers=auth, json={})
                ).json()
                self.assertEqual(ingested_live_other["count"], 1)
                poll_2 = await (
                    await client.get(
                        f"/momo/internal/superagent/triggers?after={poll_1['next_cursor']}",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(poll_2["events"][0]["actor_id"], "recorder")
                self.assertIn("[他人:盛立]", poll_2["events"][0]["text"])
                cleaned_excerpt = gateway._clean_trigger_excerpt(poll_2["events"][0]["text"])
                self.assertNotIn("[说话人归属提醒：", cleaned_excerpt or "")

                # 4. Attribution edits update the readable recording without dispatching it twice.
                cstore = ContextStore(data / "context")
                try:
                    upgrade_v1 = make_source_payload(
                        "声纹升级测试",
                        ["[说话人 1] 我去把下周客户演示的产品路线图整理一版。"],
                    )
                    upgrade_v1["ended_at"] = 1761898000.0
                    cstore.sync_source(upgrade_v1)
                finally:
                    cstore.close()

                self.assertEqual(
                    (await (await client.post("/momo/v1/proactive/ingest", headers=auth, json={})).json())["count"],
                    1,
                )

                cstore = ContextStore(data / "context")
                try:
                    upgrade_v2 = dict(upgrade_v1)
                    upgrade_v2["version"] = 2
                    upgrade_v2["spans"] = [
                        {
                            **upgrade_v1["spans"][0],
                            "text": "[我] 我去把下周客户演示的产品路线图整理一版。",
                            "is_owner": True,
                        }
                    ]
                    upgrade_v2["text_sha256"] = digest(upgrade_v2["spans"][0]["text"])
                    cstore.sync_source(upgrade_v2)
                finally:
                    cstore.close()

                self.assertEqual(
                    (await (await client.post("/momo/v1/proactive/ingest", headers=auth, json={})).json())["count"],
                    0,
                )

                # 5. momo_cli recording & search expose explicit speaker_role ('owner' vs 'other').
                cli_script = REPOSITORY / "Apps/MacApp/Runtime/momo_cli.py"
                rec_out = json.loads(
                    subprocess.check_output(
                        [sys.executable, str(cli_script), "--data-dir", str(data), "recording", synced_other["source_id"]],
                        text=True,
                    )
                )
                roles = [ (s.get("speaker"), s.get("speaker_role")) for s in rec_out["spans"] ]
                self.assertEqual(
                    roles,
                    [("盛立", "other"), ("说话人 3", "unattributed"), ("我", "owner"), ("我", "owner"), ("盛立", "other")],
                )
                search_out = json.loads(
                    subprocess.check_output(
                        [sys.executable, str(cli_script), "--data-dir", str(data), "search", "实验"],
                        text=True,
                    )
                )
                self.assertEqual(search_out["matches"][0]["speaker"], "说话人 3")
                self.assertEqual(search_out["matches"][0]["speaker_role"], "unattributed")
            finally:
                await client.close()

    async def test_orchestrator_terminal_turn_error_fails_fast_without_stale_misattribution(self) -> None:
        from datetime import datetime, timezone
        import time

        def iso_at(ts: float) -> str:
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19836)
            cfg = json.loads((data / "profile/config.yaml").read_text(encoding="utf-8"))
            cfg["model"] = {"provider": "custom", "default": "gemini-bad", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai"}
            momo_agent.atomic_private(data / "profile/config.yaml", json.dumps(cfg) + "\n")
            gateway = SuperAgentGateway(
                data,
                conn,
                python_executable=Path(sys.executable),
                base_env=momo_agent.child_environment(data),
                manage_dsh=False,
            )
            gateway.dsh_provider = "google"
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                bridge = {"X-MoMo-Bridge": gateway.bridge_secret}
                idle = {"state": "ready", "detail": "Nothing waiting"}
                base_health = {"runtime": {"state": "ready"}, "assessment": idle, "relay": idle}

                def run_row(run_id: str):
                    return gateway.bridge.db.execute("SELECT * FROM chat_runs WHERE run_id=?", (run_id,)).fetchone()

                def trig_row(run_id: str):
                    return gateway.bridge.db.execute("SELECT * FROM triggers WHERE run_id=? ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()

                # 1. Non-retryable 400 INVALID_ARGUMENT fails fast on first projection (no 120s wait, no -r1 retry).
                turn1 = await (await client.post(
                    "/momo/v1/conversation/messages",
                    headers=auth,
                    json={"operation_id": str(uuid.uuid4()), "content": "你是什么模型"},
                )).json()
                run1 = turn1["run_id"]
                polled1 = await (await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge)).json()
                self.assertEqual(len(polled1["events"]), 1)
                t1 = trig_row(run1)
                self.assertIsNotNone(t1["polled_at"])
                err1_ts = float(t1["polled_at"]) + 0.5
                state1 = {
                    "masterId": "orchestrator-test",
                    "paused": False,
                    "health": base_health,
                    "orchestratorError": {
                        "sessionId": "orchestrator-test",
                        "turn": 1,
                        "seq": 5,
                        "at": iso_at(err1_ts),
                        "code": "INVALID_REQUEST",
                        "message": '400 INVALID_ARGUMENT: {"api_key": "json-secret-xyz"} Invalid value at contents https://generativelanguage.googleapis.com/v1beta?key=AIzaSySecret123456789012345',
                        "provider": "google",
                        "triggerIds": [t1["id"]],
                    },
                }
                gateway._apply_dsh_projections(state1, [], [])
                r1 = run_row(run1)
                self.assertEqual(r1["status"], "failed")
                self.assertEqual(r1["execution_generation"], 1)
                self.assertEqual(r1["trigger_id"], t1["id"])
                self.assertIn("400 INVALID_ARGUMENT", r1["error"])
                self.assertNotIn("json-secret-xyz", r1["error"])
                self.assertNotIn("AIzaSySecret", r1["error"])
                self.assertNotIn("https://", r1["error"])

                # 2. Stale Turn 1 error must NOT fail a later Run 2 (neither when queued nor after polled).
                turn2 = await (await client.post(
                    "/momo/v1/conversation/messages",
                    headers=auth,
                    json={"operation_id": str(uuid.uuid4()), "content": "第二次提问"},
                )).json()
                run2 = turn2["run_id"]
                # Even while queued (unpolled) with a timestamp-only error, it must stay queued.
                gateway._apply_dsh_projections(state1, [], [])
                self.assertEqual(run_row(run2)["status"], "queued")

                polled2 = await (await client.get(f"/momo/internal/superagent/triggers?after={polled1['next_cursor']}", headers=bridge)).json()
                self.assertEqual(len(polled2["events"]), 1)
                t2 = trig_row(run2)
                # Ensure polled_at is strictly after Turn 1 error.
                with gateway.bridge.db:
                    gateway.bridge.db.execute("UPDATE triggers SET polled_at=? WHERE id=?", (err1_ts + 5.0, t2["id"]))
                    gateway.bridge.db.execute("UPDATE chat_runs SET created_at=?, updated_at=? WHERE run_id=?", (err1_ts + 4.5, err1_ts + 5.0, run2))
                gateway._apply_dsh_projections(state1, [], [])
                self.assertEqual(run_row(run2)["status"], "started")

                # An unrelated trigger error (e.g. transcript turn failed) with newer timestamp also must NOT fail Run 2.
                unrelated_state = {
                    **state1,
                    "orchestratorError": {
                        "sessionId": "orchestrator-test",
                        "turn": 2,
                        "seq": 9,
                        "at": iso_at(err1_ts + 6.0),
                        "code": "INVALID_REQUEST",
                        "status": 400,
                        "message": "400 bad transcript",
                        "provider": "google",
                        "triggerIds": ["momo:transcript:other"],
                    },
                }
                gateway._apply_dsh_projections(unrelated_state, [], [])
                self.assertEqual(run_row(run2)["status"], "started")

                # Explicit empty triggerIds (e.g. failed worker_report turn) must NOT fall back to timestamp matching.
                worker_report_err_state = {
                    **state1,
                    "orchestratorError": {
                        "sessionId": "orchestrator-test",
                        "turn": 2,
                        "seq": 10,
                        "at": iso_at(err1_ts + 6.5),
                        "code": "INVALID_REQUEST",
                        "status": 400,
                        "message": "400 worker report turn failed",
                        "provider": "google",
                        "triggerIds": [],
                    },
                }
                gateway._apply_dsh_projections(worker_report_err_state, [], [])
                self.assertEqual(run_row(run2)["status"], "started")

                # 3. 401 AUTH terminal error on Run 2 records provider notice and fails fast without retry.
                auth_state = {
                    **state1,
                    "orchestratorError": {
                        "sessionId": "orchestrator-test",
                        "turn": 3,
                        "seq": 12,
                        "at": iso_at(err1_ts + 7.0),
                        "code": "AUTH",
                        "status": 401,
                        "message": "401 Unauthorized: invalid api key",
                        "provider": "google",
                        "triggerIds": [t2["id"]],
                    },
                }
                gateway._apply_dsh_projections(auth_state, [], [])
                r2 = run_row(run2)
                self.assertEqual(r2["status"], "failed")
                self.assertEqual(r2["execution_generation"], 1)
                notice = gateway.current_provider_notice()
                self.assertIsNotNone(notice)
                self.assertEqual(notice["kind"], "auth")
                self.assertEqual(r2["error"], notice["short_error"])

                # 4. 404 model-not-found (without triggerIds fallback) respects orch_idle and fails fast.
                turn3 = await (await client.post(
                    "/momo/v1/conversation/messages",
                    headers=auth,
                    json={"operation_id": str(uuid.uuid4()), "content": "第三次提问"},
                )).json()
                run3 = turn3["run_id"]
                polled3 = await (await client.get(f"/momo/internal/superagent/triggers?after={polled2['next_cursor']}", headers=bridge)).json()
                t3 = trig_row(run3)
                err3_ts = float(t3["polled_at"]) + 0.5
                busy_state = {
                    "masterId": "orchestrator-test",
                    "paused": False,
                    "health": {**base_health, "assessment": {"state": "ready", "detail": "1 waiting"}},
                    "orchestratorError": {
                        "sessionId": "orchestrator-test",
                        "turn": 4,
                        "seq": 16,
                        "at": iso_at(err3_ts),
                        "code": "UNKNOWN_MODEL",
                        "status": 404,
                        "message": "404 model not found: gemini-bad",
                        "provider": "google",
                    },
                }
                # While assessment still has waiting work and no triggerIds match, hold off.
                gateway._apply_dsh_projections(busy_state, [], [])
                self.assertEqual(run_row(run3)["status"], "started")
                # Once orch_idle is true, fallback timestamp match fails fast without retry.
                gateway._apply_dsh_projections({**busy_state, "health": base_health}, [], [])
                r3 = run_row(run3)
                self.assertEqual(r3["status"], "failed")
                self.assertEqual(r3["execution_generation"], 1)
                self.assertIn("模型不可用或不存在", r3["error"])

                # 5. Transient 503 SERVER terminal error retries once promptly (-r1) and fails fast on 2nd failure.
                turn4 = await (await client.post(
                    "/momo/v1/conversation/messages",
                    headers=auth,
                    json={"operation_id": str(uuid.uuid4()), "content": "第四次提问"},
                )).json()
                run4 = turn4["run_id"]
                polled4 = await (await client.get(f"/momo/internal/superagent/triggers?after={polled3['next_cursor']}", headers=bridge)).json()
                t4 = trig_row(run4)
                err4_ts = float(t4["polled_at"]) + 0.5
                transient_state = {
                    "masterId": "orchestrator-test",
                    "paused": False,
                    "health": base_health,
                    "orchestratorError": {
                        "sessionId": "orchestrator-test",
                        "turn": 5,
                        "seq": 20,
                        "at": iso_at(err4_ts),
                        "code": "SERVER",
                        "status": 503,
                        "message": "503 Service Unavailable",
                        "provider": "google",
                        "triggerIds": [t4["id"]],
                    },
                }
                gateway._apply_dsh_projections(transient_state, [], [])
                r4_retry = run_row(run4)
                self.assertEqual(r4_retry["status"], "queued")
                self.assertEqual(r4_retry["execution_generation"], 2)
                self.assertEqual(r4_retry["trigger_id"], f"{t4['id']}-r1")
                # Same Turn 5 error must NOT fail the retried trigger.
                gateway._apply_dsh_projections(transient_state, [], [])
                self.assertEqual(run_row(run4)["status"], "queued")
                polled4_r1 = await (await client.get(f"/momo/internal/superagent/triggers?after={polled4['next_cursor']}", headers=bridge)).json()
                self.assertEqual(len(polled4_r1["events"]), 1)
                t4_r1 = trig_row(run4)
                transient_state_2 = {
                    **transient_state,
                    "orchestratorError": {
                        "sessionId": "orchestrator-test",
                        "turn": 6,
                        "seq": 24,
                        "at": iso_at(float(t4_r1["polled_at"]) + 0.5),
                        "code": "SERVER",
                        "status": 503,
                        "message": "503 Service Unavailable",
                        "provider": "google",
                        "triggerIds": [t4_r1["id"]],
                    },
                }
                gateway._apply_dsh_projections(transient_state_2, [], [])
                r4_final = run_row(run4)
                self.assertEqual(r4_final["status"], "failed")
                self.assertEqual(r4_final["execution_generation"], 2)
                self.assertIn("503", r4_final["error"])

                # 6. Sibling: ignore decision without reply + matching terminal error also fails fast.
                turn5 = await (await client.post(
                    "/momo/v1/conversation/messages",
                    headers=auth,
                    json={"operation_id": str(uuid.uuid4()), "content": "第五次提问"},
                )).json()
                run5 = turn5["run_id"]
                await client.get(f"/momo/internal/superagent/triggers?after={polled4_r1['next_cursor']}", headers=bridge)
                t5 = trig_row(run5)
                ignore_dec = {"id": "dec-ign-5", "kind": "ignore", "triggerIds": [t5["id"]]}
                ignore_err_state = {
                    "masterId": "orchestrator-test",
                    "paused": False,
                    "health": base_health,
                    "orchestratorError": {
                        "sessionId": "orchestrator-test",
                        "turn": 7,
                        "seq": 28,
                        "at": iso_at(float(t5["polled_at"]) + 0.5),
                        "code": "INVALID_REQUEST",
                        "status": 400,
                        "message": "400 Bad Request",
                        "provider": "google",
                        "triggerIds": [t5["id"]],
                    },
                }
                gateway._apply_dsh_projections(ignore_err_state, [], [ignore_dec])
                self.assertEqual(run_row(run5)["status"], "failed")
                self.assertIn("400 Bad Request", run_row(run5)["error"])

                # 7. Active SSE stream gets the durable unaccepted-request receipt, then run.failed.
                sse_op = str(uuid.uuid4())
                sse_resp = await client.post(
                    "/momo/v1/conversation/messages",
                    headers={**auth, "Accept": "text/event-stream"},
                    json={"operation_id": sse_op, "content": "流式等待测试"},
                )
                self.assertEqual(sse_resp.status, 200)
                first_frame = await asyncio.wait_for(sse_resp.content.readuntil(b"\n\n"), timeout=2.0)
                accepted_ev = json.loads(first_frame.split(b"\ndata: ", 1)[1])
                self.assertEqual(accepted_ev["event"], "run.accepted")
                run6 = accepted_ev["run_id"]
                polled6 = await (await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge)).json()
                t6 = trig_row(run6)
                gateway._apply_dsh_projections(
                    {
                        "masterId": "orchestrator-test",
                        "paused": False,
                        "health": base_health,
                        "orchestratorError": {
                            "sessionId": "orchestrator-test",
                            "turn": 8,
                            "seq": 31,
                            "at": iso_at(float(t6["polled_at"]) + 0.5),
                            "code": "INVALID_REQUEST",
                            "status": 429,
                            "message": "429 insufficient_quota: You exceeded your current quota",
                            "provider": "google",
                            "triggerIds": [t6["id"]],
                        },
                    },
                    [],
                    [],
                )
                receipt_frame = await asyncio.wait_for(sse_resp.content.readuntil(b"\n\n"), timeout=2.0)
                receipt_ev = json.loads(receipt_frame.split(b"\ndata: ", 1)[1])
                self.assertEqual((receipt_ev["event"], receipt_ev["run_id"]), ("message.committed", run6))
                self.assertEqual(receipt_ev["message"]["content"], gateway.current_provider_notice()["short_error"])
                self.assertIn("当前额度已用完", receipt_ev["message"]["content"])
                self.assertNotIn("insufficient_quota", receipt_ev["message"]["content"])
                fail_frame = await asyncio.wait_for(sse_resp.content.readuntil(b"\n\n"), timeout=2.0)
                fail_ev = json.loads(fail_frame.split(b"\ndata: ", 1)[1])
                sse_resp.close()
                self.assertEqual(fail_ev["event"], "run.failed")
                self.assertEqual(run_row(run6)["status"], "failed")
                self.assertEqual(run_row(run6)["execution_generation"], 1)  # 429 quota is non-retryable
                self.assertEqual(gateway.current_provider_notice()["kind"], "quota")

                # 8. Runs that already have a ticket or assistant reply are NOT failed by master orchestratorError,
                # and active budget retry waits on health.models still work without interference.
                turn7 = await (await client.post(
                    "/momo/v1/conversation/messages",
                    headers=auth,
                    json={"operation_id": str(uuid.uuid4()), "content": "已有工单的任务"},
                )).json()
                run7 = turn7["run_id"]
                await client.get(f"/momo/internal/superagent/triggers?after={polled6['next_cursor']}", headers=bridge)
                t7 = trig_row(run7)
                with gateway.bridge.db:
                    gateway.bridge.db.execute("UPDATE chat_runs SET ticket_id=? WHERE run_id=?", ("tkt-live-7", run7))
                gateway._apply_dsh_projections(
                    {
                        "masterId": "orchestrator-test",
                        "paused": False,
                        "health": {
                            **base_health,
                            "models": {"state": "error", "detail": "worker: custom is over its model budget; retried 2 times"},
                        },
                        "orchestratorError": {
                            "sessionId": "orchestrator-test",
                            "turn": 9,
                            "seq": 35,
                            "at": iso_at(float(t7["polled_at"]) + 0.5),
                            "code": "INVALID_REQUEST",
                            "status": 400,
                            "message": "400 master turn failed",
                            "provider": "google",
                            "triggerIds": [t7["id"]],
                        },
                    },
                    [{"id": "tkt-live-7", "state": "open", "action": "running"}],
                    [],
                )
                self.assertEqual(run_row(run7)["status"], "started")
                self.assertEqual(gateway.current_provider_notice()["kind"], "quota")

                # 9. Non-retryable DSH code takes precedence even when status is 500.
                self.assertTrue(
                    gateway._is_non_retryable_orchestrator_error(
                        {"code": "INVALID_CONFIG", "status": 500, "message": "500 bad config"},
                        None,
                    )
                )

                # 10. MODEL_SWITCH_COMPACTION_FAILED must fail fast (non-retryable) and must NOT be
                # misclassified as a context-window overflow just because its hint mentions "larger context window".
                switch_err = {
                    "code": "MODEL_SWITCH_COMPACTION_FAILED",
                    "status": None,
                    "provider": "momo-custom",
                    "message": (
                        'Cannot switch to momo-custom/deepseek-v4-flash: context compaction failed: '
                        'pi-ai provider "momo-custom" has no configured model "MiniMax-M3.1-Flash". '
                        'The previous request model is preserved; retry or select a model with a larger context window.'
                    ),
                }
                self.assertTrue(gateway._is_non_retryable_orchestrator_error(switch_err, None))
                formatted_turn = gateway._format_orchestrator_turn_error(switch_err, None)
                self.assertIn("切换模型后压缩历史上下文失败", formatted_turn)
                self.assertNotIn("超出模型长度限制", formatted_turn)
                formatted_unaccepted = gateway._format_unaccepted_chat_failure_reply(
                    {"intent": "chat"},
                    orch_error=switch_err,
                )
                self.assertIn("切换模型后压缩历史上下文失败", formatted_unaccepted)
                self.assertNotIn("超出模型长度限制", formatted_unaccepted)

                # Statusless token errors must name the active service and its recovery action.
                cases = (
                    ("openai-codex", "Codex 登录状态已过期"),
                    ("anthropic", "Claude 登录状态已过期"),
                    ("custom", "自定义 API 密钥不可用"),
                )
                for turn, (provider, expected) in enumerate(cases, start=10):
                    with self.subTest(provider=provider):
                        gateway.dsh_provider = provider
                        expired_run = await (await client.post(
                            "/momo/v1/conversation/messages", headers=auth,
                            json={"operation_id": str(uuid.uuid4()), "content": "检查登录"},
                        )).json()
                        await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge)
                        trigger = trig_row(expired_run["run_id"])
                        gateway._apply_dsh_projections({
                            "health": base_health,
                            "orchestratorError": {
                                "sessionId": "orchestrator-test", "turn": turn, "seq": turn * 4,
                                "at": iso_at(float(trigger["polled_at"]) + 0.5),
                                "code": "PI_AI_ERROR",
                                "message": "Provided authentication token is expired. Please try signing in again.",
                                "triggerIds": [trigger["id"]],
                            },
                        }, [], [])
                        failed = run_row(expired_run["run_id"])
                        self.assertEqual(failed["status"], "failed")
                        self.assertEqual(failed["execution_generation"], 1)
                        self.assertIn(expected, failed["error"])
                        self.assertIn("「设置 → 模型」", failed["error"])
                        receipt = gateway.store.db.execute(
                            "SELECT content FROM messages WHERE role='assistant' AND run_id=?",
                            (expired_run["run_id"],),
                        ).fetchone()
                        self.assertIsNotNone(receipt)
                        self.assertIn(expected, receipt[0])
                        self.assertNotIn("Provided authentication token", receipt[0])

    async def test_chat_failure_receipts_surface_provider_quota_auth_and_timeout_generically(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer
        from datetime import datetime, timezone
        import provider_notice as pn

        def iso_at(epoch: float) -> str:
            return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19835)
            gateway = SuperAgentGateway(
                data,
                conn,
                python_executable=Path(sys.executable),
                base_env=momo_agent.child_environment(data),
                manage_dsh=False,
            )
            gateway.dsh_provider = "custom"
            app = gateway.create_app()
            idle = {"state": "ready", "detail": "Nothing waiting"}
            base_health = {"assessment": idle, "relay": idle}

            async with TestClient(TestServer(app)) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                bridge = {"X-MoMo-Bridge": gateway.bridge_secret}
                cursor = 0

                def run_row(run_id: str):
                    return gateway.bridge.db.execute("SELECT * FROM chat_runs WHERE run_id=?", (run_id,)).fetchone()

                def trig_row(run_id: str):
                    return gateway.bridge.db.execute(
                        "SELECT * FROM triggers WHERE run_id=? ORDER BY seq DESC LIMIT 1", (run_id,)
                    ).fetchone()

                def assistant_reply(run_id: str) -> str | None:
                    r = gateway.store.db.execute(
                        "SELECT content FROM messages WHERE role='assistant' AND run_id=? ORDER BY seq DESC LIMIT 1",
                        (run_id,),
                    ).fetchone()
                    return r[0] if r else None

                async def submit_and_poll(content: str) -> tuple[str, sqlite3.Row]:
                    nonlocal cursor
                    turn = await (await client.post(
                        "/momo/v1/conversation/messages",
                        headers=auth,
                        json={"operation_id": str(uuid.uuid4()), "content": content},
                    )).json()
                    polled = await (await client.get(
                        f"/momo/internal/superagent/triggers?after={cursor}", headers=bridge
                    )).json()
                    cursor = int(polled["next_cursor"])
                    return turn["run_id"], trig_row(turn["run_id"])

                # 1. Chinese 429 Token Plan cap on orchestratorError fails fast (gen=1) with app-owned quota copy.
                run_quota, t_quota = await submit_and_poll("帮我看下今天的日程")
                gateway._apply_dsh_projections(
                    {
                        "masterId": "orch",
                        "paused": False,
                        "health": base_health,
                        "orchestratorError": {
                            "sessionId": "orch",
                            "turn": 1,
                            "seq": 3,
                            "at": iso_at(float(t_quota["polled_at"]) + 0.5),
                            "code": "RATE_LIMIT",
                            "status": 429,
                            "message": "已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056) /private/secret.key",
                            "provider": "custom",
                            "triggerIds": [t_quota["id"]],
                        },
                    },
                    [],
                    [],
                )
                self.assertEqual(run_row(run_quota)["status"], "failed")
                self.assertEqual(run_row(run_quota)["execution_generation"], 1)
                self.assertEqual(gateway.current_provider_notice()["kind"], "quota")
                quota_reply = assistant_reply(run_quota)
                self.assertIn("当前额度已用完", quota_reply)
                self.assertNotIn("未能确认受理", quota_reply)
                self.assertNotIn("/private/secret.key", quota_reply)

                # Clear notice before testing pure timeout path.
                pn.clear_provider_notice(data)

                # 2. Orchestrator TIMEOUT error retries once, then emits app-owned timeout copy without leaking raw text.
                run_to, t_to = await submit_and_poll("超时测试")
                gateway._apply_dsh_projections(
                    {
                        "masterId": "orch",
                        "paused": False,
                        "health": base_health,
                        "orchestratorError": {
                            "sessionId": "orch",
                            "turn": 2,
                            "seq": 6,
                            "at": iso_at(float(t_to["polled_at"]) + 0.5),
                            "code": "TIMEOUT",
                            "message": "Request timed out after 120s at https://api.internal.example/v1",
                            "provider": "custom",
                            "triggerIds": [t_to["id"]],
                        },
                    },
                    [],
                    [],
                )
                self.assertEqual(run_row(run_to)["status"], "queued")
                self.assertEqual(run_row(run_to)["execution_generation"], 2)
                polled_retry = await (await client.get(
                    f"/momo/internal/superagent/triggers?after={cursor}", headers=bridge
                )).json()
                cursor = int(polled_retry["next_cursor"])
                t_to_r1 = trig_row(run_to)
                gateway._apply_dsh_projections(
                    {
                        "masterId": "orch",
                        "paused": False,
                        "health": base_health,
                        "orchestratorError": {
                            "sessionId": "orch",
                            "turn": 3,
                            "seq": 9,
                            "at": iso_at(float(t_to_r1["polled_at"]) + 0.5),
                            "code": "TIMEOUT",
                            "message": "Request timed out after 120s at https://api.internal.example/v1",
                            "provider": "custom",
                            "triggerIds": [t_to_r1["id"]],
                        },
                    },
                    [],
                    [],
                )
                self.assertEqual(run_row(run_to)["status"], "failed")
                to_reply = assistant_reply(run_to)
                self.assertIn("请求超时", to_reply)
                self.assertNotIn("未能确认受理", to_reply)
                self.assertNotIn("api.internal.example", to_reply)

                # 3. Polled trigger timing out with no provider notice surfaces timeout copy after retry.
                run_idle_to, t_idle_to = await submit_and_poll("静默超时测试")
                polled_ts = float(t_idle_to["polled_at"])
                with patch("superagent_gateway.time.time", return_value=polled_ts + 125.0):
                    gateway._apply_dsh_projections({"health": base_health}, [], [])
                self.assertEqual(run_row(run_idle_to)["execution_generation"], 2)
                polled_idle_r1 = await (await client.get(
                    f"/momo/internal/superagent/triggers?after={cursor}", headers=bridge
                )).json()
                cursor = int(polled_idle_r1["next_cursor"])
                t_idle_r1 = trig_row(run_idle_to)
                with patch("superagent_gateway.time.time", return_value=float(t_idle_r1["polled_at"]) + 125.0):
                    gateway._apply_dsh_projections({"health": base_health}, [], [])
                self.assertEqual(run_row(run_idle_to)["status"], "failed")
                self.assertEqual(assistant_reply(run_idle_to), "等待回复超时，请重新发送。")

                # 4. dsh.log Chinese quota line surfaces quota notice without futile retry on unavailable/timeout.
                run_log_quota, t_log_quota = await submit_and_poll("日志额度测试")
                dsh_log = data / "superagent/dsh.log"
                dsh_log.parent.mkdir(parents=True, exist_ok=True)
                dsh_log.write_text(
                    "ERROR llm request failed: 已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。\n",
                    encoding="utf-8",
                )
                with patch("superagent_gateway.time.time", return_value=float(t_log_quota["polled_at"]) + 50.0):
                    gateway._apply_dsh_projections(
                        {"health": base_health},
                        [],
                        [{"id": "dec-u1", "kind": "unavailable", "triggerIds": [t_log_quota["id"]]}],
                    )
                self.assertEqual(run_row(run_log_quota)["status"], "failed")
                self.assertEqual(run_row(run_log_quota)["execution_generation"], 1)
                self.assertIn("当前额度已用完", assistant_reply(run_log_quota))

                # 5. Cross-provider notice isolation: Codex quota notice must not be attributed to Claude timeout.
                pn.clear_provider_notice(data)
                pn.record_provider_issue(data, "usage_limit_reached", provider="openai-codex", now=time.time())
                gateway.dsh_provider = "anthropic"
                run_other_prov, t_other_prov = await submit_and_poll("切换服务后的超时")
                with patch("superagent_gateway.time.time", return_value=float(t_other_prov["polled_at"]) + 125.0):
                    gateway._apply_dsh_projections({"health": base_health}, [], [])
                polled_other_r1 = await (await client.get(
                    f"/momo/internal/superagent/triggers?after={cursor}", headers=bridge
                )).json()
                cursor = int(polled_other_r1["next_cursor"])
                t_other_r1 = trig_row(run_other_prov)
                with patch("superagent_gateway.time.time", return_value=float(t_other_r1["polled_at"]) + 125.0):
                    gateway._apply_dsh_projections({"health": base_health}, [], [])
                self.assertEqual(run_row(run_other_prov)["status"], "failed")
                self.assertEqual(assistant_reply(run_other_prov), "等待回复超时，请重新发送。")

                # 6. Accepted ticket failing due to quota/auth/timeout carries app-owned reason without leaking paths.
                gateway.dsh_provider = "custom"
                for idx, (label_name, reason_text, expected_substr) in enumerate((
                    ("tkt-quota", "HTTP 429: 已达到 Token Plan 用量上限 /private/key", "当前额度已用完"),
                    ("tkt-auth", "401 Unauthorized: invalid_api_key /etc/secret", "密钥不可用"),
                    ("tkt-timeout", "LlmError: Request timed out after 300s /tmp/trace", "模型请求超时"),
                ), start=1):
                    r_tkt, tr_tkt = await submit_and_poll(f"任务 {label_name}")
                    gateway._apply_dsh_projections(
                        {"health": base_health},
                        [{
                            "id": label_name,
                            "state": "ended",
                            "strength": "explicit",
                            "summary": reason_text,
                            "ended": {"outcome": "failed", "reason": reason_text},
                        }],
                        [{"id": f"dec-tkt-{idx}", "kind": "accept", "triggerId": tr_tkt["id"], "ticketId": label_name}],
                    )
                    reply = assistant_reply(r_tkt)
                    self.assertTrue(reply.startswith("这次交办的任务没能完成。"), reply)
                    self.assertIn(expected_substr, reply)
                    self.assertNotIn("/private/key", reply)
                    self.assertNotIn("/etc/secret", reply)
                    self.assertNotIn("/tmp/trace", reply)

                # 7. Active same-scope quota notice also overrides generic "未能确认受理" on
                #    ignore-without-delivery (120s) and unpolled-idle (120s) timeouts.
                pn.clear_provider_notice(data)
                gateway.dsh_provider = "anthropic"
                pn.record_provider_issue(
                    data,
                    "Error code: 429 - {'type': 'error', 'error': {'type': 'rate_limit_error', "
                    "'message': '已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)', 'http_code': '429'}}",
                    provider="anthropic",
                    now=time.time(),
                )
                run_ign_quota, t_ign_quota = await submit_and_poll("忽略超时仍需报额度")
                with patch("superagent_gateway.time.time", return_value=float(t_ign_quota["polled_at"]) + 125.0):
                    gateway._apply_dsh_projections(
                        {"health": base_health},
                        [],
                        [{"id": "dec-ign-q", "kind": "ignore", "triggerIds": [t_ign_quota["id"]]}],
                    )
                self.assertEqual(run_row(run_ign_quota)["status"], "failed")
                ign_reply = assistant_reply(run_ign_quota)
                self.assertIn("当前额度已用完", ign_reply)
                self.assertNotIn("未能确认受理", ign_reply)

                unpolled_resp = await client.post(
                    "/momo/v1/conversation/messages",
                    headers=auth,
                    json={"operation_id": str(uuid.uuid4()), "content": "未领取超时仍需报额度"},
                )
                self.assertEqual(unpolled_resp.status, 200)
                run_unp_quota = (await unpolled_resp.json())["run_id"]
                with patch("superagent_gateway.time.time", return_value=time.time() + 125.0):
                    gateway._apply_dsh_projections({"health": base_health}, [], [])
                self.assertEqual(run_row(run_unp_quota)["status"], "failed")
                unp_reply = assistant_reply(run_unp_quota)
                self.assertIn("当前额度已用完", unp_reply)
                self.assertNotIn("未能确认受理", unp_reply)

                # 8. Gateway registers on_shutdown hook to wake/close active SSE streams before aiohttp cancels tasks.
                app = gateway.create_app()
                self.assertIn(gateway.on_shutdown, app.on_shutdown)

    async def test_live_transcript_windowed_coalescing_wake_fast_path_and_origin_scoping(self) -> None:
        import time
        from aiohttp.test_utils import TestClient, TestServer
        from superagent_runtime import MOMO_PROMPT_CONFIG

        self.assertIn("orchestrator_route", MOMO_PROMPT_CONFIG["overrides"]["runtime/orchestrator"]["text"])
        self.assertIn("不含 `chars`/`read`", MOMO_PROMPT_CONFIG["overrides"]["runtime/orchestrator"]["text"])
        self.assertIn("无 `batch`", MOMO_PROMPT_CONFIG["overrides"]["runtime/orchestrator"]["text"])
        self.assertIn("orchestrator_route", MOMO_PROMPT_CONFIG["overrides"]["runtime/admission"]["text"])
        self.assertIn("不含 `chars`/`read`", MOMO_PROMPT_CONFIG["overrides"]["runtime/admission"]["text"])
        self.assertIn("无 `batch`", MOMO_PROMPT_CONFIG["overrides"]["runtime/admission"]["text"])

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19836)
            gateway = SuperAgentGateway(
                data,
                conn,
                python_executable=Path(sys.executable),
                base_env={
                    "MOMO_TRANSCRIPT_SILENCE_SECONDS": "90",
                    "MOMO_TRANSCRIPT_MIN_SILENCE_CHARS": "120",
                    "MOMO_TRANSCRIPT_MAX_WINDOW_SECONDS": "300",
                    "MOMO_TRANSCRIPT_MAX_BUFFER_CHARS": "2000",
                    "MOMO_TRANSCRIPT_BUFFER_TICK_SECONDS": "0.05",
                },
                manage_dsh=False,
            )
            async def _noop_briefings() -> None:
                return None
            gateway._morning_briefings = _noop_briefings  # type: ignore[method-assign]
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                bridge_headers = {"X-MoMo-Bridge": gateway.bridge_secret}
                t0 = time.time()

                # 1. Live ambient chunks stay buffered (no watermark advance) until silence >= 90s with >= 120 chars.
                live_sess = str(uuid.uuid4())
                chunk1 = make_source_payload(
                    "实时会议",
                    ["我们在讨论 MoMo Agent 仓库的日志和性能指标，第一分钟先对齐一下背景和当前现象。"],
                    session_id=live_sess,
                )
                chunk1["spans"][0]["recorded_at"] = t0 - 5.0
                cstore = ContextStore(data / "context")
                try:
                    synced_live = cstore.sync_source(chunk1)
                finally:
                    cstore.close()
                sid = synced_live["source_id"]

                # Third-person mentions and false-positive phrasing must NOT trigger wake-word fast-path.
                for non_wake in (
                    "我们在讨论 MoMo Agent 仓库的日志",
                    "老板说 MoMo 帮我们省了很多时间",
                    "我在用 MoMo，挺好的",
                    "我们公司的 MoMo，要上线了",
                    "小默默真可爱",
                    "I told momo, please stop",
                    "我在手机上下载了陌陌",
                    "这只猫毛真软，摸摸它",
                    "刚才那个嘿MoMo帮我们省了不少时间",
                    "刚才说到嘿MoMo挺好用的",
                    "他在那儿喊喂默默真可爱",
                ):
                    self.assertFalse(gateway._has_explicit_momo_wake(non_wake), msg=non_wake)
                for explicit_wake in (
                    "嘿 MoMo，帮我记个待办",
                    "MoMo 帮我查一下明天行程",
                    "陌陌帮我记个待办",
                    "摸摸，提醒我明天十点开会",
                    "嘿 陌陌，帮我看看明天日程",
                    "MoMo, please check my calendar",
                    "刚才那个嘿MoMo帮我查一下",
                    "对了对了喂陌陌记一下明天交周报",
                    "然后嗨摸摸提醒我下午三点开会",
                ):
                    self.assertTrue(gateway._has_explicit_momo_wake(explicit_wake), msg=explicit_wake)

                # Non-finite / overflowing env overrides fall back safely without raising OverflowError.
                for bad_env in ("inf", "-inf", "nan", "1e999"):
                    gateway.base_env["MOMO_TRANSCRIPT_MAX_BUFFER_CHARS"] = bad_env
                    gateway.base_env["MOMO_TRANSCRIPT_SILENCE_SECONDS"] = bad_env
                    self.assertEqual(
                        gateway._read_env_int("MOMO_TRANSCRIPT_MAX_BUFFER_CHARS", 2000, minimum=1),
                        2000,
                        msg=bad_env,
                    )
                    self.assertEqual(
                        gateway._read_env_float("MOMO_TRANSCRIPT_SILENCE_SECONDS", 90.0, minimum=0.0),
                        90.0,
                        msg=bad_env,
                    )
                gateway.base_env["MOMO_TRANSCRIPT_MAX_BUFFER_CHARS"] = "2000"
                gateway.base_env["MOMO_TRANSCRIPT_SILENCE_SECONDS"] = "90"
                self.assertEqual(gateway.ingest_context_sources(sid, now=t0), [])
                self.assertIn(sid, gateway._pending_transcript_sources)
                self.assertIsNone(
                    gateway.bridge.db.execute("SELECT 1 FROM source_watermarks WHERE source_id=?", (sid,)).fetchone()
                )

                # Short snippet (< 120 chars) does NOT flush at 95s silence, but DOES flush at 300s max window.
                self.assertEqual(gateway.flush_pending_transcripts(now=t0 + 95.0), [])
                self.assertIn(sid, gateway._pending_transcript_sources)
                flushed_max_win = gateway.flush_pending_transcripts(now=t0 + 305.0)
                self.assertEqual(len(flushed_max_win), 1)
                self.assertNotIn(sid, gateway._pending_transcript_sources)

                # 2. Next live speech >= 120 chars flushes automatically via silence timer (even with no second ingest).
                t1 = t0 + 400.0
                chunk2 = dict(chunk1)
                chunk2["version"] = 2
                chunk2["spans"] = [
                    *chunk1["spans"],
                    {
                        "id": str(uuid.uuid4()),
                        "recorded_at": t1 - 2.0,
                        "text": (
                            "这一段我们完整地把需求边界、接口字段、上线节奏和压测验收标准都过一遍，确保大家对每个模块的交付范围和负责人没有歧义，"
                            "后续可以直接按这个口径推进开发与联调工作，同时把遗留的监控告警阈值、灰度回滚步骤和值班排期也一起补齐确认，避免上线后出现漏报或无人跟进的情况。"
                        ),
                    },
                ]
                chunk2["text_sha256"] = digest("\n".join(s["text"] for s in chunk2["spans"]))
                cstore = ContextStore(data / "context")
                try:
                    cstore.sync_source(chunk2)
                finally:
                    cstore.close()
                self.assertEqual(gateway.ingest_context_sources(sid, now=t1), [])
                self.assertEqual(gateway.flush_pending_transcripts(now=t1 + 60.0), [])
                flushed_silence = gateway.flush_pending_transcripts(now=t1 + 92.0)
                self.assertEqual(len(flushed_silence), 1)

                # 3. Real background flush loop flushes buffered speech without any second ingest call.
                gateway.base_env["MOMO_TRANSCRIPT_SILENCE_SECONDS"] = "0.08"
                gateway.base_env["MOMO_TRANSCRIPT_MIN_SILENCE_CHARS"] = "10"
                t_bg = time.time()
                chunk_bg = dict(chunk2)
                chunk_bg["version"] = 3
                chunk_bg["spans"] = [
                    *chunk2["spans"],
                    {"id": str(uuid.uuid4()), "recorded_at": t_bg - 1.0, "text": "后台定时器的静默刷盘测试，确保录音停下后自动出队。"},
                ]
                chunk_bg["text_sha256"] = digest("\n".join(s["text"] for s in chunk_bg["spans"]))
                cstore = ContextStore(data / "context")
                try:
                    cstore.sync_source(chunk_bg)
                finally:
                    cstore.close()
                self.assertEqual(gateway.ingest_context_sources(sid, now=t_bg), [])
                self.assertIn(sid, gateway._pending_transcript_sources)
                for _ in range(30):
                    if sid not in gateway._pending_transcript_sources:
                        break
                    await asyncio.sleep(0.05)
                self.assertNotIn(sid, gateway._pending_transcript_sources)
                gateway.base_env["MOMO_TRANSCRIPT_SILENCE_SECONDS"] = "90"
                gateway.base_env["MOMO_TRANSCRIPT_MIN_SILENCE_CHARS"] = "120"

                # 4. Buffer reaching >= 2000 chars flushes immediately without waiting for silence or 300s.
                t2 = t1 + 120.0
                chunk3 = dict(chunk_bg)
                chunk3["version"] = 4
                chunk3["spans"] = [
                    *chunk_bg["spans"],
                    {"id": str(uuid.uuid4()), "recorded_at": t2 - 1.0, "text": "连续讨论详情记录。" * 230},
                ]
                chunk3["text_sha256"] = digest("\n".join(s["text"] for s in chunk3["spans"]))
                cstore = ContextStore(data / "context")
                try:
                    cstore.sync_source(chunk3)
                finally:
                    cstore.close()
                self.assertEqual(len(gateway.ingest_context_sources(sid, now=t2)), 1)

                # 5. Explicit wake-word address flushes immediately on live stream.
                t3 = t2 + 20.0
                chunk4 = dict(chunk3)
                chunk4["version"] = 5
                chunk4["spans"] = [
                    *chunk3["spans"],
                    {"id": str(uuid.uuid4()), "recorded_at": t3 - 1.0, "text": "嘿 MoMo，帮我记个待办：明早发版本说明。"},
                ]
                chunk4["text_sha256"] = digest("\n".join(s["text"] for s in chunk4["spans"]))
                cstore = ContextStore(data / "context")
                try:
                    cstore.sync_source(chunk4)
                finally:
                    cstore.close()
                self.assertEqual(len(gateway.ingest_context_sources(sid, now=t3)), 1)

                # 6. origin="mac_audio_transcription" forwards source_id without scanning unrelated sources.
                other_hist = make_source_payload("无关历史录音", ["历史待同步内容不应被其他来源的 mac_audio_transcription 顺带扫描。"])
                cstore = ContextStore(data / "context")
                try:
                    synced_other = cstore.sync_source(other_hist)
                finally:
                    cstore.close()
                mac_resp = await (
                    await client.post(
                        "/momo/v1/proactive/ingest",
                        headers=auth,
                        json={"origin": "mac_audio_transcription", "source_id": sid},
                    )
                ).json()
                self.assertEqual(mac_resp["count"], 0)
                self.assertIsNone(
                    gateway.bridge.db.execute(
                        "SELECT 1 FROM source_watermarks WHERE source_id=?",
                        (synced_other["source_id"],),
                    ).fetchone()
                )

                # 7. handle_internal_triggers coalesces as few as 2 unpolled triggers on the same thread (min_group_size=2).
                pair_sid = "lib/pair-coalesce"
                for idx in range(2):
                    gateway.bridge.enqueue_trigger(
                        trigger_id=f"momo:transcript:{pair_sid}:r{idx}",
                        kind="transcripts",
                        thread_id=f"transcript:{pair_sid}:s0",
                        message_id=f"transcript:{pair_sid}:r{idx}",
                        source_id=pair_sid,
                        title="双条合并",
                        addressed=False,
                        observed=True,
                        text=f"[MoMo 同步录音转写 | source_id={pair_sid} | 标题=双条合并]\n[12:0{idx}:00] 第 {idx} 段短转写",
                    )
                polled = await (
                    await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge_headers)
                ).json()
                pair_events = [e for e in polled["events"] if e.get("source_id") == pair_sid]
                self.assertEqual(len(pair_events), 1)
                self.assertIn("第 0 段短转写", pair_events[0]["text"])
                self.assertIn("第 1 段短转写", pair_events[0]["text"])

                # 7b. Single-row buckets cut by max_chars skip redundant UPDATEs while multi-row buckets still coalesce cleanly.
                cut_sid = "lib/single-bucket-cut"
                cut_texts = [
                    f"[MoMo 同步录音转写 | source_id={cut_sid} | 标题=单条切桶]\n[12:10:00] " + ("甲" * 100),
                    f"[MoMo 同步录音转写 | source_id={cut_sid} | 标题=单条切桶]\n[12:11:00] " + ("乙" * 100),
                ]
                for idx, raw_text in enumerate(cut_texts):
                    gateway.bridge.enqueue_trigger(
                        trigger_id=f"momo:transcript:{cut_sid}:only{idx}",
                        kind="transcripts",
                        thread_id=f"transcript:{cut_sid}:s0",
                        message_id=f"transcript:{cut_sid}:only{idx}",
                        source_id=cut_sid,
                        title="单条切桶",
                        addressed=False,
                        observed=True,
                        text=raw_text,
                    )
                changes_before_noop = gateway.bridge.db.total_changes
                self.assertEqual(gateway.bridge.coalesce_unpolled_transcripts(max_chars=120), 0)
                self.assertEqual(gateway.bridge.db.total_changes, changes_before_noop)

                mix_sid = "lib/mixed-bucket-cut"
                mix_texts = [
                    f"[MoMo 同步录音转写 | source_id={mix_sid} | 标题=混合切桶]\n[12:20:00] " + ("丙" * 100),
                    f"[MoMo 同步录音转写 | source_id={mix_sid} | 标题=混合切桶]\n[12:21:00] 短片段一",
                    f"[MoMo 同步录音转写 | source_id={mix_sid} | 标题=混合切桶]\n[12:22:00] 短片段二",
                ]
                for idx, raw_text in enumerate(mix_texts):
                    gateway.bridge.enqueue_trigger(
                        trigger_id=f"momo:transcript:{mix_sid}:m{idx}",
                        kind="transcripts",
                        thread_id=f"transcript:{mix_sid}:s0",
                        message_id=f"transcript:{mix_sid}:m{idx}",
                        source_id=mix_sid,
                        title="混合切桶",
                        addressed=False,
                        observed=True,
                        text=raw_text,
                    )
                sql_updates: list[str] = []
                gateway.bridge.db.set_trace_callback(
                    lambda sql: sql_updates.append(sql) if sql.lstrip().upper().startswith("UPDATE TRIGGERS") else None
                )
                try:
                    self.assertEqual(gateway.bridge.coalesce_unpolled_transcripts(max_chars=120), 1)
                finally:
                    gateway.bridge.db.set_trace_callback(None)
                self.assertEqual(len(sql_updates), 1)
                mix_rows = gateway.bridge.db.execute(
                    "SELECT id, text FROM triggers WHERE source_id=? ORDER BY seq ASC", (mix_sid,)
                ).fetchall()
                self.assertEqual([r["id"] for r in mix_rows], [f"momo:transcript:{mix_sid}:m0", f"momo:transcript:{mix_sid}:m2"])
                self.assertEqual(mix_rows[0]["text"], mix_texts[0])
                self.assertIn("短片段一", mix_rows[1]["text"])
                self.assertIn("短片段二", mix_rows[1]["text"])

                # 8. Turning proactive_mode off clears pending transcript buffers so the flush loop does not spin.
                t4 = t3 + 25.0
                chunk5 = dict(chunk4)
                chunk5["version"] = 6
                chunk5["spans"] = [
                    *chunk4["spans"],
                    {"id": str(uuid.uuid4()), "recorded_at": t4 - 1.0, "text": "先放进待刷盘缓冲区的实时讨论片段。"},
                ]
                chunk5["text_sha256"] = digest("\n".join(s["text"] for s in chunk5["spans"]))
                cstore = ContextStore(data / "context")
                try:
                    cstore.sync_source(chunk5)
                finally:
                    cstore.close()
                self.assertEqual(gateway.ingest_context_sources(sid, now=t4), [])
                self.assertIn(sid, gateway._pending_transcript_sources)
                from runtime_engine import write_engine_config

                write_engine_config(data, proactive_mode="off")
                self.assertEqual(gateway.flush_pending_transcripts(force=True, now=t4 + 5.0), [])
                self.assertEqual(gateway._pending_transcript_sources, {})
                write_engine_config(data, proactive_mode="auto")

                # 9. Missing context.sqlite also clears pending transcript buffers on early return.
                gateway._pending_transcript_sources["ghost/source"] = {
                    "first_seen_at": t4,
                    "last_activity_at": t4,
                    "total_chars": 200,
                }
                sqlite_path = data / "context/context.sqlite"
                backup_path = data / "context/context.sqlite.bak"
                sqlite_path.rename(backup_path)
                try:
                    self.assertEqual(gateway.ingest_context_sources(), [])
                    self.assertEqual(gateway._pending_transcript_sources, {})
                finally:
                    backup_path.rename(sqlite_path)

            # 10. Graceful shutdown (on_cleanup) force-flushes pending transcript buffers before closing bridge DB.
            with tempfile.TemporaryDirectory() as stop_tmp:
                stop_data = Path(stop_tmp) / "Agent"
                stop_conn = momo_agent.initialize(stop_data, 19838)
                stop_gw = SuperAgentGateway(
                    stop_data,
                    stop_conn,
                    python_executable=Path(sys.executable),
                    base_env={"MOMO_TRANSCRIPT_SILENCE_SECONDS": "90", "MOMO_TRANSCRIPT_MAX_WINDOW_SECONDS": "300"},
                    manage_dsh=False,
                )
                stop_gw._morning_briefings = _noop_briefings  # type: ignore[method-assign]
                stop_now = time.time()
                stop_payload = make_source_payload("停机刷盘测试", ["优雅关闭前仍在缓冲区里的实时录音内容。"])
                stop_payload["spans"][0]["recorded_at"] = stop_now - 2.0
                cstore = ContextStore(stop_data / "context")
                try:
                    stop_sid = cstore.sync_source(stop_payload)["source_id"]
                finally:
                    cstore.close()
                async with TestClient(TestServer(stop_gw.create_app())):
                    # on_startup force-flushed the first span; append a new live span that stays buffered until on_cleanup.
                    stop_payload2 = dict(stop_payload)
                    stop_payload2["version"] = 2
                    stop_payload2["spans"] = [
                        *stop_payload["spans"],
                        {"id": str(uuid.uuid4()), "recorded_at": stop_now - 1.0, "text": "停机时由 on_cleanup 强制刷盘的新增转写。"},
                    ]
                    stop_payload2["text_sha256"] = digest("\n".join(s["text"] for s in stop_payload2["spans"]))
                    cstore = ContextStore(stop_data / "context")
                    try:
                        cstore.sync_source(stop_payload2)
                    finally:
                        cstore.close()
                    self.assertEqual(stop_gw.ingest_context_sources(stop_sid, now=stop_now), [])
                    self.assertIn(stop_sid, stop_gw._pending_transcript_sources)
                    before_stop_events = stop_gw.bridge.list_triggers(0)[0]
                    self.assertFalse(any("停机时由 on_cleanup 强制刷盘的新增转写" in e["text"] for e in before_stop_events))
                from superagent_gateway import BridgeStore

                reopened_bridge = BridgeStore(stop_data / "superagent/bridge.sqlite")
                try:
                    after_stop_events = reopened_bridge.list_triggers(0)[0]
                    self.assertTrue(any("停机时由 on_cleanup 强制刷盘的新增转写" in e["text"] for e in after_stop_events))
                finally:
                    reopened_bridge.close()

            # 10b. Shutdown flush errors in on_cleanup log a warning instead of failing silently or aborting cleanup.
            with tempfile.TemporaryDirectory() as err_tmp:
                err_data = Path(err_tmp) / "Agent"
                err_conn = momo_agent.initialize(err_data, 19840)
                err_gw = SuperAgentGateway(
                    err_data,
                    err_conn,
                    python_executable=Path(sys.executable),
                    base_env={},
                    manage_dsh=False,
                )
                with self.assertLogs("momo.superagent_gateway", level="WARNING") as captured_logs:
                    with patch.object(err_gw, "flush_pending_transcripts", side_effect=RuntimeError("simulated shutdown flush failure")):
                        await err_gw.on_cleanup(err_gw.create_app())
                self.assertTrue(any("Shutdown pending transcript flush failed" in ln for ln in captured_logs.output))

            # 11. Restart recovery: live spans buffered in memory before an ungraceful crash are recovered on startup (force_flush=True).
            with tempfile.TemporaryDirectory() as crash_tmp:
                crash_data = Path(crash_tmp) / "Agent"
                crash_conn = momo_agent.initialize(crash_data, 19839)
                crash_gw = SuperAgentGateway(
                    crash_data,
                    crash_conn,
                    python_executable=Path(sys.executable),
                    base_env={"MOMO_TRANSCRIPT_SILENCE_SECONDS": "90", "MOMO_TRANSCRIPT_MAX_WINDOW_SECONDS": "300"},
                    manage_dsh=False,
                )
                # Baseline already established on initial boot before the live recording arrived.
                crash_gw._ensure_proactive_baseline()
                crash_now = time.time()
                crash_payload = make_source_payload("崩溃恢复测试", ["崩溃前尚未刷盘的实时录音承诺：明天发版前跑完压测。"])
                crash_payload["spans"][0]["recorded_at"] = crash_now - 2.0
                cstore = ContextStore(crash_data / "context")
                try:
                    crash_sid = cstore.sync_source(crash_payload)["source_id"]
                finally:
                    cstore.close()
                try:
                    self.assertEqual(crash_gw.ingest_context_sources(crash_sid, now=crash_now), [])
                    self.assertIn(crash_sid, crash_gw._pending_transcript_sources)
                    self.assertEqual(crash_gw.bridge.list_triggers(0)[0], [])
                finally:
                    # Simulate sudden crash: close DBs directly without calling on_cleanup / flush_pending_transcripts.
                    crash_gw.bridge.close()
                    crash_gw.store.db.close()

                restarted_gw = SuperAgentGateway(
                    crash_data,
                    crash_conn,
                    python_executable=Path(sys.executable),
                    base_env={"MOMO_TRANSCRIPT_SILENCE_SECONDS": "90", "MOMO_TRANSCRIPT_MAX_WINDOW_SECONDS": "300"},
                    manage_dsh=False,
                )
                restarted_gw._morning_briefings = _noop_briefings  # type: ignore[method-assign]
                async with TestClient(TestServer(restarted_gw.create_app())):
                    recovered = restarted_gw.bridge.list_triggers(0)[0]
                    self.assertEqual(len(recovered), 1)
                    self.assertIn("明天发版前跑完压测", recovered[0]["text"])

    async def test_transcript_thread_context_tail_window_backward_cursor_and_include_body(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn = momo_agent.initialize(data, 19837)
            gateway = SuperAgentGateway(data, conn, python_executable=Path(sys.executable), base_env={}, manage_dsh=False)
            async def _noop_briefings() -> None:
                return None
            gateway._morning_briefings = _noop_briefings  # type: ignore[method-assign]
            async with TestClient(TestServer(gateway.create_app())) as client:
                auth = {"Authorization": f"Bearer {gateway.api_key}"}
                bridge_headers = {"X-MoMo-Bridge": gateway.bridge_secret}

                # Create a 30+ passage recording so target_idx >= 25 (triggers the old index-19 splice bug).
                sess_id = str(uuid.uuid4())
                long_spans = [
                    f"第 {i:03d} 句连续会议讨论，补充说明模块 {i} 的上下文细节与接口边界条件。"
                    for i in range(420)
                ]
                long_spans.append("最终确认：把灰度发布开关 default_rollout_pct 设为 25%。")
                payload = make_source_payload("超长连续录音", long_spans, session_id=sess_id)
                payload["ended_at"] = 1761910000.0
                cstore = ContextStore(data / "context")
                try:
                    synced = cstore.sync_source(payload)
                finally:
                    cstore.close()
                sid = synced["source_id"]

                # Check that the adjacent utterance is preserved without proactive_feedback.
                gateway._cached_tickets = [
                    {
                        "id": "tkt_ctx_check",
                        "title": "灰度开关确认",
                        "state": "open",
                        "threads": [f"momo:transcript:{sid}:s0"],
                    }
                ]
                await client.post("/momo/v1/proactive/ingest", headers=auth, json={})
                polled1 = await (
                    await client.get("/momo/internal/superagent/triggers?after=0", headers=bridge_headers)
                ).json()
                trig = next(e for e in polled1["events"] if e.get("source_id") == sid)

                # Verify include_body=0 skips heavy life_context / recent_tickets / proactive_feedback computation.
                with patch("life_context.build_life_context_pack") as mock_life:
                    ctx_light = await (
                        await client.get(
                            f"/momo/internal/superagent/context?thread_id={trig['thread_id']}&message_id={trig['id']}&source_id={sid}&include_body=0",
                            headers=bridge_headers,
                        )
                    ).json()
                    mock_life.assert_not_called()
                self.assertEqual(ctx_light["body"], {"source_id": sid})
                msgs = ctx_light["messages"]
                # Chronological tail window of 8 passages ending at target_idx (not passages[:19] + [target]).
                self.assertEqual(len(msgs), 8)
                self.assertEqual(msgs[-1]["id"], trig["id"])
                self.assertIn("default_rollout_pct", msgs[-1]["text"])
                # Must NOT concatenate the trigger envelope header into the passage text.
                self.assertNotIn("[MoMo 同步录音转写 |", msgs[-1]["text"])
                # Preceding passage indices must be consecutive (no jump from p18 to p25+).
                prior_nums = [int(m["id"].rsplit("-p", 1)[1]) for m in msgs[:-1]]
                self.assertEqual(prior_nums, list(range(prior_nums[0], prior_nums[0] + len(prior_nums))))
                self.assertGreater(prior_nums[0], 10)
                self.assertEqual(ctx_light["next"], f"before:{prior_nums[0]}")

                # Cursor-less first page (include_body=1 default) attaches recent_tickets / extras.
                ctx_first = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id={trig['thread_id']}&message_id={trig['id']}&source_id={sid}",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(ctx_first["body"]["recent_tickets"][0]["id"], "tkt_ctx_check")

                # Backward cursor pagination returns earlier passages in chronological order and skips recomputing heavy extras.
                with patch("life_context.build_life_context_pack") as mock_life_cursor:
                    ctx_prev = await (
                        await client.get(
                            f"/momo/internal/superagent/context?thread_id={trig['thread_id']}&message_id={trig['id']}&source_id={sid}&cursor={ctx_light['next']}&limit=6",
                            headers=bridge_headers,
                        )
                    ).json()
                    mock_life_cursor.assert_not_called()
                prev_nums = [int(m["id"].rsplit("-p", 1)[1]) for m in ctx_prev["messages"]]
                self.assertEqual(prev_nums, list(range(prior_nums[0] - 6, prior_nums[0])))
                self.assertEqual(ctx_prev["next"], f"before:{prior_nums[0] - 6}")
                self.assertEqual(len(ctx_prev["body"]["messages"]), 6)
                self.assertNotIn("recent_tickets", ctx_prev["body"])
                self.assertNotIn("proactive_feedback", ctx_prev["body"])
                self.assertNotIn("life_context", ctx_prev["body"])

                # Reordered trigger: even with 6 open tickets + prior context, new speech appears right after header (inside first 600 chars),
                # with [近期相关工单] and [近期前文参考] moved after the new body.
                gateway._cached_tickets = [
                    {
                        "id": f"tkt_ctx_check_{idx}",
                        "title": f"灰度发布开关与回滚清单核查工单第 {idx} 项说明",
                        "state": "open",
                        "threads": [f"momo:transcript:{sid}:s0"],
                    }
                    for idx in range(6)
                ]
                last_ts = float(payload["spans"][-1]["recorded_at"])
                payload2 = dict(payload)
                payload2["version"] = 2
                payload2["ended_at"] = last_ts + 15.0
                new_speech = "顺手记一下：观察半小时无报错再放量到 50%。"
                payload2["spans"] = [
                    *payload["spans"],
                    {"id": str(uuid.uuid4()), "recorded_at": last_ts + 15.0, "text": new_speech},
                ]
                payload2["text_sha256"] = digest("\n".join(s["text"] for s in payload2["spans"]))
                cstore = ContextStore(data / "context")
                try:
                    cstore.sync_source(payload2)
                finally:
                    cstore.close()
                await client.post("/momo/v1/proactive/ingest", headers=auth, json={})
                polled2 = await (
                    await client.get(f"/momo/internal/superagent/triggers?after={polled1['next_cursor']}", headers=bridge_headers)
                ).json()
                ev2 = polled2["events"][0]
                self.assertIn(new_speech, ev2["text"][:600])
                self.assertIn("[近期相关工单：", ev2["text"])
                self.assertIn("[近期前文参考]", ev2["text"])
                self.assertLess(ev2["text"].index(new_speech), ev2["text"].index("[近期相关工单："))
                self.assertLess(ev2["text"].index("[近期相关工单："), ev2["text"].index("[近期前文参考]"))
                prior_section = ev2["text"].split("[近期前文参考]\n", 1)[1]
                self.assertIn(long_spans[-1], prior_section)
                self.assertNotIn("近期互动反馈", ev2["text"])

                # Context lookup on a reordered trigger still anchors on the NEW speech (not the trailing [近期前文参考]).
                ctx_reordered = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id={ev2['thread_id']}&message_id={ev2['id']}&source_id={sid}&include_body=0",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(ctx_reordered["messages"][-1]["id"], ev2["id"])
                self.assertIn(new_speech, ctx_reordered["messages"][-1]["text"])

                # target_idx == 0 returns only the first passage with next=None (no before:0 cursor).
                first_span_text = long_spans[0]
                first_msg_id = f"transcript:{sid}:first-passage-probe"
                gateway.bridge.enqueue_trigger(
                    trigger_id=f"momo:{first_msg_id}",
                    kind="transcripts",
                    thread_id=f"transcript:{sid}:s0",
                    message_id=first_msg_id,
                    source_id=sid,
                    title="超长连续录音",
                    addressed=False,
                    observed=True,
                    text=f"[MoMo 同步录音转写 | source_id={sid} | 标题=超长连续录音]\n{first_span_text}",
                )
                ctx_zero = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id=transcript:{sid}:s0&message_id={first_msg_id}&source_id={sid}&include_body=0",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(len(ctx_zero["messages"]), 1)
                self.assertEqual(ctx_zero["messages"][0]["id"], first_msg_id)
                self.assertIn(first_span_text, ctx_zero["messages"][0]["text"])
                self.assertNotIn("next", ctx_zero)

                # Short stripped_probe (<8 chars like "好的。") must NOT mis-anchor to an earlier passage.
                short_sess = str(uuid.uuid4())
                short_spans = [f"第 {i:03d} 段背景同步记录，确保切分成多个独立段落内容。" for i in range(120)]
                short_spans[10] = "好的。"
                short_spans.append("结尾总结：明天上午十点统一回归测试并核对发布清单。")
                short_payload = make_source_payload("短探针防误锚测试", short_spans, session_id=short_sess)
                short_payload["ended_at"] = 1761920000.0
                cstore = ContextStore(data / "context")
                try:
                    short_sid = cstore.sync_source(short_payload)["source_id"]
                finally:
                    cstore.close()
                short_msg_id = f"transcript:{short_sid}:short-probe"
                gateway.bridge.enqueue_trigger(
                    trigger_id=f"momo:{short_msg_id}",
                    kind="transcripts",
                    thread_id=f"transcript:{short_sid}:s0",
                    message_id=short_msg_id,
                    source_id=short_sid,
                    title="短探针防误锚测试",
                    addressed=False,
                    observed=True,
                    # Timestamp/speaker does not match passage verbatim, and stripped_probe is "好的。" (len 3 < 8).
                    text=f"[MoMo 同步录音转写 | source_id={short_sid} | 标题=短探针防误锚测试]\n[2099-01-01 00:00:00] [未确认说话人:旧标签] 好的。",
                )
                ctx_short_probe = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id=transcript:{short_sid}:s0&message_id={short_msg_id}&source_id={short_sid}&include_body=0",
                        headers=bridge_headers,
                    )
                ).json()
                # Must stay anchored on the latest passage instead of jumping back to passage containing "好的。".
                self.assertIn("明天上午十点统一回归测试", ctx_short_probe["messages"][-1]["text"])

                # pulse:/signal: threads route to life_signals even when source_id is supplied (never hijacked into before: recording paging).
                pulse_tid = "pulse:2026-12-07"
                gateway.bridge.enqueue_trigger(
                    trigger_id="momo:pulse:2026-12-07:p1",
                    kind="life_signals",
                    thread_id=pulse_tid,
                    message_id="pulse:2026-12-07:p1",
                    source_id=sid,
                    title="生活态势",
                    addressed=False,
                    observed=True,
                    text="当前位置与日程脉搏摘要。",
                )
                ctx_pulse = await (
                    await client.get(
                        f"/momo/internal/superagent/context?thread_id={pulse_tid}&message_id=pulse:2026-12-07:p1&source_id={sid}&include_body=0",
                        headers=bridge_headers,
                    )
                ).json()
                self.assertEqual(ctx_pulse["body"], {"thread_id": pulse_tid})
                self.assertEqual([m["id"] for m in ctx_pulse["messages"]], ["pulse:2026-12-07:p1"])
                self.assertNotIn("next", ctx_pulse)

    def test_momo_prompts_expose_today_todo_maintenance_tools(self) -> None:
        from superagent_runtime import MOMO_PROMPT_CONFIG

        momo_skill = MOMO_PROMPT_CONFIG["skills"]["momo"]
        for tool_name in (
            "list_today_todos",
            "create_today_todo",
            "update_today_todo",
            "complete_today_todo",
            "dismiss_today_todo",
            "renew_today_todo",
            "refresh_today_todos",
            "today-todos",
        ):
            self.assertIn(tool_name, momo_skill)
        self.assertIn("list_today_todos", MOMO_PROMPT_CONFIG["scope"])
        self.assertIn("create_today_todo", MOMO_PROMPT_CONFIG["scope"])
        self.assertIn("list_today_todos", MOMO_PROMPT_CONFIG["overrides"]["runtime/worker"]["text"])
        self.assertIn("update_today_todo", MOMO_PROMPT_CONFIG["overrides"]["runtime/work"]["text"])
        self.assertIn("complete_today_todo", MOMO_PROMPT_CONFIG["overrides"]["runtime/work"]["text"])


class ActionDisclosurePromptContractTests(unittest.TestCase):
    def test_prompt_config_requires_clear_disclosure_for_visible_mutations_while_preserving_deposited(self) -> None:
        from superagent_runtime import MOMO_PROMPT_CONFIG

        comm = MOMO_PROMPT_CONFIG["communication"]
        scope = MOMO_PROMPT_CONFIG["scope"]
        delivery = MOMO_PROMPT_CONFIG["delivery"]
        worker_ov = MOMO_PROMPT_CONFIG["overrides"]["runtime/worker"]["text"]
        work_ov = MOMO_PROMPT_CONFIG["overrides"]["runtime/work"]["text"]
        orch_ov = MOMO_PROMPT_CONFIG["overrides"]["runtime/orchestrator"]["text"]
        replies_ov = MOMO_PROMPT_CONFIG["overrides"]["runtime/replies"]["text"]

        # General Action Disclosure applies across all user-visible mutations (not just reminders).
        self.assertIn("行动知会原则", comm)
        self.assertIn("对象完整标题/名称", comm)
        self.assertIn("备忘录", comm)
        self.assertIn("本地分支", comm)
        self.assertNotIn("已经帮你加进提醒事项咯", comm)

        # Silent [deposited] remains a first-class outcome ONLY when no user-visible state changed.
        self.assertIn("即使同轮也顺手更新了 `memories/` 活页，也严禁静默 `dropped` / `[deposited]`", scope)
        self.assertIn("仅当未对任何用户可见状态或外部对象做变更", scope)
        self.assertIn("[deposited]", scope)

        # Worker & Orchestrator handoff rules enforce concrete disclosure without path leaks.
        self.assertIn("严禁报 `dropped` / `[deposited]`", worker_ov)
        self.assertIn("具体动作 + 完整对象标题/名称", work_ov)
        self.assertIn("对象完整标题/名称", delivery)
        self.assertIn("绝不压缩成“把这件事加进了提醒”", orch_ov)
        self.assertIn("行动知会硬规则（通用，不限工具类型）", replies_ov)
        self.assertIn("绝对静默结案，不调用 `orchestrator_reply`", replies_ov)


class BenchmarkContributeSkillContractTests(unittest.TestCase):
    def test_prompt_config_registers_benchmark_contribute_skill_with_privacy_gate_and_confirmation(self) -> None:
        from superagent_runtime import MOMO_PROMPT_CONFIG

        skills = MOMO_PROMPT_CONFIG["skills"]
        self.assertIn("benchmark-contribute", skills)
        skill_text = skills["benchmark-contribute"]
        momo_skill = skills["momo"]
        orch_ov = MOMO_PROMPT_CONFIG["overrides"]["runtime/orchestrator"]["text"]

        # Skill targets the public benchmark repo and supports universal PALE Runtime 1.6.0 apps.
        self.assertIn("Miri-Labs/MoMo-Personal-Agent-Benchmark", skill_text)
        self.assertIn("scripts/contribute_case.py", skill_text)
        self.assertIn("pii_audit.py", skill_text)
        self.assertIn("--blocklist-file", skill_text)
        self.assertIn("--momo-memories-dir", skill_text)
        self.assertIn("--confirm-reviewed", skill_text)
        for app_name in ("notes", "tasks", "mail", "calendar", "messages", "contacts", "files"):
            self.assertIn(app_name, skill_text)

        # Mandatory pre-push human preview and confirmation gate via momo-choices.
        self.assertIn("momo-choices", skill_text)
        self.assertIn("严禁执行 `git push`、`gh repo fork` 或 `gh pr create`", skill_text)

        # Strictly user-initiated only: never proactively triggered or suggested on background feeds.
        self.assertIn("仅限用户主动触发", skill_text)
        self.assertIn("绝不主动触发", skill_text)
        self.assertIn("绝不主动触发或顺手建议", momo_skill)
        self.assertIn("仅限用户主动明确提出", orch_ov)
        self.assertIn("绝不主动发起或顺手建议提 PR", orch_ov)

        # Wired into both MoMo skill index and Orchestrator explicit dispatch routing.
        self.assertIn("benchmark-contribute", momo_skill)
        self.assertIn("benchmark-contribute", orch_ov)
        self.assertIn("momo-choices", orch_ov)


class CodexAuthAutoRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_auth_error_triggers_bounded_refresh_and_dsh_restart(self) -> None:
        import hashlib
        import os
        from unittest.mock import Mock, patch
        import momo_agent as runtime
        import provider_notice as pn
        import superagent_gateway as sg

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "agent"
            connection = runtime.initialize(data, 8793)
            gateway = sg.SuperAgentGateway(
                data,
                connection,
                python_executable=Path(sys.executable),
                base_env=dict(os.environ),
                manage_dsh=True,
            )
            self.addCleanup(gateway.store.db.close)
            self.addCleanup(gateway.bridge.close)

            gateway.dsh_provider = "openai-codex"
            gateway.dsh_ready = True
            gateway._dsh_codex_token_digest = hashlib.sha256(b"stale-plus-token").hexdigest()[:16]
            stop_mock = Mock()
            gateway._stop_dsh_process = stop_mock  # type: ignore[method-assign]

            # 1. Recording an expired Codex auth issue flags a refresh attempt.
            notice = gateway._record_provider_issue(
                "Provided authentication token is expired. Please try signing in again.",
                provider="openai-codex",
                status_code=401,
            )
            self.assertIsNotNone(notice)
            self.assertEqual(notice["kind"], "auth")
            self.assertTrue(gateway._codex_auth_refresh_needed)
            self.assertIsNotNone(pn.read_provider_notice(data))

            # 2. Failed refresh preserves the auth notice and 24h background hold, without restarting dsh.
            with patch.object(sg, "refresh_codex_runtime_token", side_effect=RuntimeError("revoked")):
                refreshed = await gateway._try_refresh_codex_dsh_credentials()
            self.assertFalse(refreshed)
            self.assertTrue(gateway.dsh_ready)
            stop_mock.assert_not_called()
            self.assertIsNotNone(pn.read_provider_notice(data))
            self.assertIsNotNone(pn.background_provider_hold(data, "openai-codex"))

            # 3. Cooldown prevents immediate retry storm.
            with patch.object(sg, "refresh_codex_runtime_token", return_value="fresh-pro-token") as refresh_fn:
                refreshed_during_cooldown = await gateway._try_refresh_codex_dsh_credentials()
            self.assertFalse(refreshed_during_cooldown)
            refresh_fn.assert_not_called()

            # 4. Unchanged token also preserves the auth notice and background hold, without restarting dsh.
            gateway._last_codex_refresh_attempt = None
            with patch.object(sg, "refresh_codex_runtime_token", return_value="stale-plus-token"):
                refreshed_same = await gateway._try_refresh_codex_dsh_credentials()
            self.assertFalse(refreshed_same)
            self.assertTrue(gateway.dsh_ready)
            stop_mock.assert_not_called()
            self.assertIsNotNone(pn.read_provider_notice(data))
            self.assertIsNotNone(pn.background_provider_hold(data, "openai-codex"))

            # 5. A fresh token clears both notice and 24h background hold, invalidates quota cache, and restarts dsh.
            gateway._last_codex_refresh_attempt = None
            with patch.object(sg, "refresh_codex_runtime_token", return_value="fresh-pro-token"), \
                    patch.object(gateway._quota_cache, "invalidate") as invalidate_quota:
                refreshed_ok = await gateway._try_refresh_codex_dsh_credentials()
            self.assertTrue(refreshed_ok)
            self.assertFalse(gateway.dsh_ready)
            stop_mock.assert_called_once()
            invalidate_quota.assert_called_once()
            self.assertIsNone(pn.read_provider_notice(data))
            self.assertIsNone(pn.background_provider_hold(data, "openai-codex"))


if __name__ == "__main__":
    unittest.main()
