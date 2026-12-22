"""Offline TEN / Pipecat contract checks. Install requirements-replay.txt."""

import json
import asyncio
from importlib.util import find_spec
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from unittest.mock import AsyncMock, Mock

from mac_bridge import Archive

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat replay")

from pipecat.frames.frames import InterimTranscriptionFrame, TranscriptionFrame
from realtime.events import AudioClock
from realtime.replay import Replay, replay
from realtime.pipeline import VoicePipeline, packets
from realtime.intent import IntentShadow, parse_choice
from realtime.navigation import propose_site
from realtime.tasks import CallTasks
from ten.server import graph


FIXTURE = Path(__file__).parent / "realtime/bilibili.json"


class IntentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.journal = Mock()
        self.shadow = IntentShadow(None, "http://127.0.0.1/decide", self.journal)
        self.tasks = CallTasks(self.shadow, propose_site)
        self.tasks.begin(1, 1)
        self.addAsyncCleanup(self.tasks.close)

    def feed(self, text, window, final=False, turn=1):
        self.shadow.observe(dict(turn_id=turn, speech_epoch=turn, window_id=window,
                                 sentence_text=text, asr_final=final))

    async def test_slow_decision_replaced_and_scope_bound(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(snapshot):
            started.set()
            await release.wait()
            return "START", 0.99

        self.shadow.decide = AsyncMock(side_effect=delayed)
        self.feed("打开B站", 1)
        await asyncio.wait_for(started.wait(), 1)
        self.feed("打开B站搜英伟达", 2)
        self.feed("改搜AMD", 3, True)
        release.set()
        await self.shadow.worker
        self.assertEqual(self.shadow.decide.await_count, 2)
        self.assertEqual(self.shadow.decide.await_args.args[0].text, "改搜AMD")
        first, second = self.journal.event.call_args_list
        self.assertEqual(first.kwargs["effective"], "WAIT")
        self.assertFalse(second.kwargs["action_candidate"])
        self.assertNotIn("AMD", str(self.journal.mock_calls))

    async def test_same_text_final_deduplicated_and_supplies_context(self):
        self.shadow.decide = AsyncMock(return_value=("START", 0.99))
        self.feed("打开B站", 1)
        self.feed("打开B站", 1, True)
        await self.shadow.worker
        self.shadow.decide.assert_awaited_once()
        self.assertTrue(self.journal.event.call_args.kwargs["action_candidate"])
        self.tasks.begin(2, 2)
        self.feed("作废", 2, True)
        self.feed("改搜AMD", 1, True, turn=2)
        await self.shadow.worker
        self.assertEqual(self.shadow.decide.await_args.args[0].prior, "打开B站")

    async def test_stable_site_survives_continuation_but_never_reuses_old_decision(self):
        self.shadow.decide = AsyncMock(return_value=("START", 0.99))
        self.feed("帮我打开 B 站", 2)
        self.tasks.since -= 0.25
        self.feed("帮我打开B站，我想看", 3)
        await self.shadow.worker
        self.assertEqual(self.shadow.decide.await_args.args[0].text, "帮我打开B站，我想看")
        self.assertTrue(self.journal.event.call_args.kwargs["action_candidate"])
        self.feed("帮我打开B站搜英伟达", 4, True)
        await self.shadow.worker
        self.assertFalse(self.journal.event.call_args.kwargs["action_candidate"])

    async def test_fast_start_confirmed_by_later_final_without_second_request(self):
        self.shadow.decide = AsyncMock(return_value=("START", 0.99))
        self.feed("打开B站", 1)
        await self.shadow.worker
        self.assertFalse(self.journal.event.call_args.kwargs["action_candidate"])
        self.feed("打开B站", 1, True)
        self.shadow.decide.assert_awaited_once()
        self.assertTrue(self.journal.event.call_args.kwargs["action_candidate"])
        self.assertEqual(self.journal.event.call_args.kwargs["source"], "cached")

    async def test_invalid_alignment_supersedes_same_text_in_flight(self):
        self.shadow.decide = AsyncMock(return_value=("START", 0.99))
        self.feed("打开B站", 1)
        self.shadow.observe(dict(turn_id=1, speech_epoch=1, window_id=1, sentence_text="打开B站",
                                 asr_final=True, alignment_valid=False))
        await self.shadow.worker
        self.shadow.decide.assert_not_awaited()
        self.assertEqual(self.journal.event.call_args.kwargs["effective"], "WAIT")

    async def test_unsafe_site_continuations_suppressed_even_on_model_start(self):
        self.shadow.decide = AsyncMock(return_value=("START", 0.99))
        for turn, text in enumerate(("他说打开B站", "不要打开B站", "打开B站吗？", "打开B站账号设置",
                                     "打开B站我想看，算了", "打开B站搜英伟达改成搜AMD",
                                     "打开B站我想看，不要打开了", "打开B站搜一下然后停"), 1):
            self.tasks.begin(turn, turn)
            self.feed(text, 1, True, turn=turn)
            await self.shadow.worker
            self.assertFalse(self.journal.event.call_args.kwargs["action_candidate"], text)

    async def test_stop_preempts_pending_and_invalid_response_fails_closed(self):
        self.shadow.decide = AsyncMock(side_effect=asyncio.TimeoutError)
        self.feed("打开B站", 1)
        self.feed("停一下", 2, True)
        await self.shadow.worker
        self.shadow.decide.assert_not_awaited()
        self.assertEqual(self.journal.event.call_args.kwargs["effective"], "CANCEL")
        self.tasks.begin(2, 2)
        self.feed("不要打开B站", 3, True, turn=2)
        await self.shadow.worker
        self.assertEqual(self.journal.event.call_args.kwargs["effective"], "WAIT")
        for choice, confidence in [("RUN", 0.9), ("START", float("nan")), ("CHAT", True)]:
            with self.assertRaises(ValueError):
                parse_choice(dict(answers=dict(intent=dict(type="choice", choice=choice, confidence=confidence))))


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    def test_ten_preroll_at_join_keeps_real_window_end_and_frame_timestamp(self):
        for first, onset in ((0, -600), (1000, 400)):
            clock = AudioClock(1800000000000, first)
            turn = dict(turn_id=1, speech_epoch=1, audio_timestamp_basis="audio_frame_timestamp",
                        speech_start_ms=onset, window_start_ms=first - 4180,
                        sentence_text="测试", alignment_valid=True)
            for index, final in enumerate((False, True)):
                result = clock.snapshot(dict(turn, window_id=index, window_end_ms=first + 820,
                                             asr_final=final, trigger="eos_reuse" if final else "periodic"))
                self.assertEqual((result["speech_epoch_start_ms"], result["window_start_ms"],
                                  result["window_end_ms"]), (0, 0, 820))
                frame = clock.frame(result, "user")
                self.assertIsInstance(frame, TranscriptionFrame if final else InterimTranscriptionFrame)
                self.assertEqual(frame.timestamp, "2027-01-15T08:00:00.820+00:00")
                self.assertEqual(frame.text, "测试")

    def test_ten_preroll_does_not_relax_other_clock_checks(self):
        clock = AudioClock(1800000000000, 1000)
        sample = dict(turn_id=1, speech_epoch=1, window_id=0, audio_timestamp_basis="audio_frame_timestamp",
                      speech_start_ms=400, window_start_ms=-3180, window_end_ms=1820,
                      sentence_text="测试", asr_final=False, alignment_valid=True, trigger="periodic")
        for invalid in (dict(speech_start_ms=False), dict(speech_start_ms=None), dict(speech_start_ms=-1.5),
                        dict(window_end_ms=999), dict(window_end_ms=1000), dict(window_end_ms=-1), dict(window_start_ms=1821),
                        dict(speech_start_ms=1821), dict(turn_id=-1), dict(audio_timestamp_basis="unix")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                clock.snapshot(dict(sample, **invalid))

    def test_committed_epochs_keep_real_repetitions_and_reject_conflicting_final(self):
        from realtime.events import SpeechTurn
        turn = SpeechTurn(1)
        for epoch in (1, 2):
            turn.accept(dict(event="speech.start", turn_id=1, speech_epoch=epoch))
            final = dict(event="asr.snapshot", turn_id=1, speech_epoch=epoch, asr_final=True,
                         window_id=epoch, alignment_valid=True, speech_epoch_start_ms=epoch * 1000,
                         window_start_ms=0, window_end_ms=700, sentence_text="很好")
            self.assertTrue(turn.accept(final))
            self.assertFalse(turn.accept(final))
        turn.accept(dict(event="speech.end_confirmed", turn_id=1, speech_epoch=2))
        merged = turn.committed_snapshot()
        self.assertEqual(merged["sentence_text"], "很好很好")
        self.assertEqual(merged["window_end_ms"], 1700)
        self.assertFalse(turn.accept(dict(final, sentence_text="改口")))
        with self.assertRaises(ValueError):
            turn.committed_snapshot()

    async def test_packetizer_handles_split_samples_without_padding(self):
        async def chunks():
            for size in (13, 3, 1266):
                yield bytes(size)

        self.assertEqual([len(p) async for p in packets(chunks())], [640, 640, 2])

    async def test_interrupt_revokes_playout_and_ignores_late_ack(self):
        from unittest.mock import AsyncMock
        ws = AsyncMock()
        call = VoicePipeline(None, ws, {}, 123, None)
        call.answer = asyncio.create_task(asyncio.sleep(10))
        old = call.answer
        await call.interrupt()
        self.assertTrue(old.cancelled())
        ws.send_json.assert_awaited_once_with(dict(event="playout.flush", epoch=1))
        await call.handle(dict(event="playout.flushed", seq=1, epoch=0))
        self.assertFalse(call.flushed.is_set())
        await call.handle(dict(event="playout.flushed", seq=2, epoch=1))
        self.assertTrue(call.flushed.is_set())
        await call.handle(dict(event="playout.sent", seq=3, epoch=0, packet=0))
        self.assertEqual(call.ack, 0)

    async def test_graph_excludes_previous_decision_path_and_forwards_semantic_boundaries(self):
        names = ("agora_rtc", "aligned_periodic_asr", "agora_semantic_interruption", "mmeos",
                 "agora_sos_eos", "streamid_adapter", "chunk_context", "llm", "tts")
        nodes = [dict(name=name, property={}) for name in names]
        nodes[1]["property"].update(dump=True, asr_url="asr", aligner_url="aligner")
        nodes[4]["property"].update(start_of_speech={}, end_of_speech={}, mmeos={})
        config = dict(ten=dict(predefined_graphs=[dict(name="voice_assistant_intent", graph=dict(nodes=nodes))]))
        rtc = dict(appID="test", channel="isolated", uid=123, agentUID=234, token="test")
        value = graph(config, rtc)["ten"]["predefined_graphs"][0]["graph"]
        props = {n["name"]: n.get("property") for n in value["nodes"]}
        self.assertEqual(set(props), {*names[:6], "momo_bridge"})
        self.assertEqual(props["agora_sos_eos"]["end_of_speech"]["mode"], "semantic")
        self.assertFalse(props["aligned_periodic_asr"]["dump"])
        self.assertEqual(props["agora_rtc"]["subscribe_remote_stream_ids"], [123])
        routes = {r["extension"]: r for r in value["connections"]}
        self.assertEqual({x["name"] for x in routes["agora_sos_eos"]["cmd"]}, {"mmeos_eval", "llm_sos"})

        volc = graph(config, rtc, provider="volcengine")["ten"]["predefined_graphs"][0]["graph"]
        nodes = {n["name"]: n.get("property") for n in volc["nodes"]}
        recognizer = "bytedance_llm_based_asr"
        self.assertNotIn("aligned_periodic_asr", nodes)
        self.assertEqual(nodes["momo_bridge"], {"provider": "volcengine"})
        self.assertTrue(nodes["mmeos"]["enable"])
        self.assertEqual(nodes[recognizer]["params"]["api_key"], "${env:MOMO_VOLC_API_KEY}")
        self.assertTrue(nodes[recognizer]["params"]["request"]["enable_nonstream"])
        routes = {r["extension"]: r for r in volc["connections"]}
        self.assertEqual(routes["momo_bridge"]["data"],
                         [dict(name="asr_finalize", dest=[dict(extension=recognizer)])])
        self.assertEqual({r["name"] for r in routes[recognizer]["data"]}, {"asr_result", "asr_finalize_end", "error"})
        peer = graph(config, rtc, peer=True, provider="volcengine")
        self.assertNotIn(recognizer, json.dumps(peer))
        with self.assertRaises(ValueError):
            graph(config, rtc, provider="unknown")


class ReplayTests(unittest.TestCase):
    def setUp(self):
        data = json.loads(FIXTURE.read_text())
        self.events = data["events"]
        self.session = Replay(data["session"])
        self.seq = 100

    def send(self, at, kind, **fields):
        self.seq += 1
        return self.session.advance(dict(at_ms=at, event=kind, seq=self.seq, **fields))

    def play(self, events):
        return [self.session.advance(event) for event in events]

    def test_reordered_correction_and_final_promotion(self):
        rows = list(replay(FIXTURE))
        self.assertEqual(rows[1]["dispatched"], [])
        self.assertEqual(rows[4]["dispatched"], ["A"])
        self.assertEqual(rows[6]["candidate"], ["B"])
        self.assertEqual(rows[9]["candidate"], ["C"])
        self.assertEqual([r["outcome"] for r in rows[10:13]], ["ignored", "ignored", "stale_decision"])
        self.assertFalse(rows[15]["committed"])
        self.assertEqual(rows[16]["dispatched"], ["A", "C"])
        self.assertEqual(rows[-1]["verified"], ["A", "C", "D"])
        self.assertEqual(rows[-1]["revision"], 4)

    def test_final_before_eos_and_duplicate_callbacks(self):
        self.play(self.events[:15])
        self.assertIsInstance(self.session.frame, InterimTranscriptionFrame)
        final = self.events[16]
        self.assertFalse(self.session.advance(final)["committed"])
        self.assertIsInstance(self.session.frame, TranscriptionFrame)
        self.assertTrue(self.session.frame.finalized)
        self.assertEqual(self.session.advance(final)["outcome"], "duplicate")
        row = self.send(3110, "speech.end_confirmed", speech_epoch=3, turn_id=7)
        self.assertTrue(row["committed"])
        self.assertEqual(row["dispatched"], ["A", "C"])

    def test_stale_session_cancel_and_late_final(self):
        self.play(self.events[:7])
        self.assertEqual(self.send(1810, "cancel", generation=0)["outcome"], "stale_session")
        self.send(1820, "cancel")
        row = self.play(self.events[7:])[-1]
        self.assertEqual((row["candidate"], row["dispatched"]), ([], ["A"]))
        self.assertEqual(row["status"], "cancelled")

    def test_final_rewrites_search_and_invalidates_the_pending_decision(self):
        self.play(self.events[:16])
        final = self.events[16]
        final["result"]["sentence_text"] = "帮我打开B站，算了，明天天气怎么样"
        row = self.session.advance(final)
        self.assertTrue(row["committed"])
        self.assertEqual((row["dispatched"], row["candidate"]), (["A"], []))
        decision = dict(self.events[14], at_ms=3101, seq=101, base_plan_revision=4)
        self.assertEqual(self.session.advance(decision)["outcome"], "stale_decision")
        conflict = dict(final, at_ms=3102, seq=102, result=dict(final["result"], sentence_text="重新搜"))
        self.assertEqual(self.session.advance(conflict)["status"], "conflicting_final")

    def test_failed_reconnect_and_join_timeout_close_the_session(self):
        for reason in ("rtc.join_timeout", "bridge.restored"):
            with self.subTest(reason=reason):
                session = Replay(json.loads(FIXTURE.read_text())["session"])
                session.advance(dict(at_ms=1, seq=1, event="bridge.down"))
                row = session.advance(dict(at_ms=35000, seq=2, event=reason, continuity_verified=False))
                self.assertEqual(row["status"], "closed")

    def test_recheck_loading_and_missing_verification_without_replaying_navigation(self):
        self.play(self.events[:7])
        self.send(2000, "mac.receipt", step_id="A", status="finished")
        self.assertEqual(self.session.state, "unverified")
        self.send(2010, "mac.receipt", step_id="A", status="finished", state="loading", verified=False)
        row = self.play(self.events[8:17])[-1]
        self.assertEqual(row["status"], "loading")
        self.assertEqual(row["dispatched"], ["A"])
        row = self.send(3300, "mac.receipt", step_id="A", status="finished", verified=True)
        self.assertEqual(row["dispatched"], ["A", "C"])

    def test_blocked_cannot_resume_on_late_success(self):
        self.play(self.events[:7])
        self.send(1850, "mac.receipt", step_id="A", status="finished", state="blocked")
        row = self.play(self.events[7:])[-1]
        self.assertEqual((row["status"], row["dispatched"]), ("blocked", ["A"]))

    def test_connection_freeze_and_terminal_offline(self):
        self.play(self.events[:7])
        self.send(1900, "bridge.down")
        self.send(1910, "rtc.reconnecting")
        self.send(1920, "bridge.restored", continuity_verified=True)
        self.assertTrue(self.session.disconnected)
        self.send(1930, "rtc.restored", continuity_verified=True)
        self.assertFalse(self.session.disconnected)
        self.send(1940, "rtc.agent_offline")
        row = self.play(self.events[7:])[-1]
        self.assertEqual((row["status"], row["dispatched"]), ("closed", ["A"]))

    def test_phone_heartbeat_does_not_extend_mac_contact(self):
        self.play(self.events[:5])
        for at in (6000, 11000, 16000, 21000):
            self.send(at, "mac.poll", step_id="A")
        self.assertEqual(self.send(36000, "share.heartbeat")["status"], "dispatched")
        self.assertEqual(self.send(36001, "tick")["status"], "lost_contact")

    def test_shared_deadline_and_stalled_batches_across_steps(self):
        self.play(self.events[:5])
        for i in range(59):
            self.send(1200 + i, "mac.batch", step_id="A", progress=False)
        self.play(self.events[5:17])
        for at in range(10000, 87000, 10000):
            self.send(at, "mac.poll", step_id="C")
        row = self.send(86150, "mac.batch", step_id="C", progress=True)
        self.assertEqual((row["remaining_ms"], row["stalled"]), (5000, 0))
        self.assertEqual(self.send(91150, "tick")["status"], "deadline")

    def test_sixty_stalled_batches_stop_parent_task(self):
        self.play(self.events[:5])
        for i in range(59):
            self.send(1200 + i, "mac.batch", step_id="A", progress=False)
        self.play(self.events[5:17])
        row = self.send(3200, "mac.batch", step_id="C", progress=False)
        self.assertEqual(row["status"], "no_progress")

    def test_history_round_trip_through_mac_store(self):
        runtime = Path(__file__).resolve().parents[2] / "Apps/MacApp/Runtime"
        clock = self.session.clock
        snap = clock.snapshot(self.events[5]["result"])
        offset = snap["speech_epoch_start_ms"]
        self.assertEqual((offset, snap["window_start_ms"], snap["window_end_ms"]), (12500, 0, 1800))
        segments = [
            dict(id="a", role="user", start_ms=offset, end_ms=14300, content="打开", confirmed=True),
            dict(id="b", role="user", start_ms=offset, end_ms=14300, content="B站", confirmed=True),
            dict(id="c", role="assistant", start_ms=14400, end_ms=15000, content="好", confirmed=True),
            dict(id="d", role="assistant", start_ms=15000, end_ms=15600, content="未播", confirmed=False),
            dict(id="e", role="user", start_ms=16000, end_ms=17800, content="继续", confirmed=True),
        ]
        entries = clock.history([*segments, segments[0]], 18000)
        self.assertEqual(entries[0]["speech_start_ms"], 1800000012500)
        self.assertEqual(entries[0]["speech_end_ms"], 1800000014300)
        with TemporaryDirectory() as directory, patch.object(sys, "path", [str(runtime), *sys.path]):
            from conversation_store import ProductStore
            archive = Archive.__new__(Archive)
            archive.conversation = Path(directory) / "conversation.sqlite"
            archive.refs = Path(directory) / "refs.sqlite"
            with closing(sqlite3.connect(archive.refs)) as db:
                db.execute("CREATE TABLE refs(call,question,urls)")
            with closing(ProductStore(archive.conversation, {"assistant_id": "test"}).db) as db:
                for _ in range(2):
                    archive.history(self.session.call, 1800000000, entries)
                rows = db.execute("SELECT content,created_at FROM messages ORDER BY seq")
                self.assertEqual([tuple(row) for row in rows], [
                    ("打开B站", 1800000012.5), ("好", 1800000014.4), ("继续", 1800000016.0),
                ])

    def test_missing_anchor_invalid_window_and_conflicting_ids(self):
        with self.assertRaises(ValueError):
            AudioClock(1800, 0)
        with self.assertRaises(ValueError):
            self.session.clock.snapshot(dict(self.events[1]["result"], window_end_ms=1))
        with self.assertRaises(ValueError):
            self.session.clock.history([{"id": "x"}, {"id": "x", "content": "changed"}], 1500)
