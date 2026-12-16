from contextlib import closing
from io import BytesIO
import json
from tempfile import TemporaryDirectory
import unittest
import uuid
import wave
import time
from unittest.mock import Mock, patch

from callback import Handler, attach_observation, navigate, navigation_command, observe_if_requested, screen_reply
from mac_bridge import navigate_window, observe_window
from sessions import Calls, CallError


class VoiceCallTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.calls = Calls(
            {
                "AGORA_APP_ID": "a" * 32,
                "AGORA_APP_CERTIFICATE": "b" * 32,
                "AGORA_CUSTOMER_ID": "fixture",
                "AGORA_CUSTOMER_SECRET": "fixture",
                "AGORA_USER_UID": "1000",
                "AGORA_AGENT_UID": "2000",
                "MOMO_LLM_API_KEY": "fixture-master",
                "MOMO_LLM_URL": "https://example.test/llm",
                "MOMO_TTS_URL": "https://example.test/tts",
                "BYTEDANCE_TTS_RESOURCE_ID": "tts",
                "BYTEDANCE_TTS_VOICE_TYPE": "voice",
            },
            directory.name,
        )
        self.calls.mac = Mock(return_value={"ready": True})
        self.calls.api = Mock(return_value={"agent_id": "test-agent"})
        self.call = str(uuid.uuid4())

    def test_window_proof_is_scoped_and_only_advertised_after_mac_registration(self):
        import hashlib

        self.assertEqual(self.calls.window_credentials(self.call), {})
        self.calls.mac.return_value = {"status": "ready"}
        proof = self.calls.window_credentials(self.call)["windowProof"]
        self.calls.mac.assert_called_with("/desktop/open", {
            "id": self.call, "digest": hashlib.sha256(proof.encode()).hexdigest(),
        })
        self.assertEqual(proof, self.calls.window_credentials(self.call)["windowProof"])
        self.assertNotEqual(proof, self.calls.window_credentials(str(uuid.uuid4()))["windowProof"])
        self.calls.mac.side_effect = OSError("offline")
        self.assertEqual(self.calls.window_credentials(self.call), {})

    def test_navigation_requires_a_direct_instruction_and_only_uses_the_last_turn(self):
        for question, expected in [
            ("MoMo，帮我往下翻一点。", ("down", "")), ("再往上滑一下", ("up", "")),
            ("回到上一段", ("up", "")), ("等一下，停", ("pause", "")), ("先暂停操作", ("pause", "")),
            ("找到「声网路线图」那一段", ("find", "声网路线图")), ("定位到 Roadmap", ("find", "Roadmap")),
            ("你把这个桌面往上滑一点。", ("up", "")),
            ("嗯，我需要找到项目路线图。", ("find", "项目路线图")),
            ("麻烦你帮我把当前的网页向下翻一小段", ("down", "")),
            ("我希望你在这个窗口里找到 Release Notes", ("find", "Release Notes")),
            ("帮我把 Mac 上的页面上翻一点", ("up", "")),
            ("嗯，先暂停操作。", ("pause", "")),
            ("请帮我圈出路线图", ("find", "路线图")),
            ("把这个网页标出 Roadmap", ("find", "Roadmap")),
        ]:
            self.assertEqual(navigation_command(question), expected)
        for question in ["不要往下翻", "他说往下翻一点", "如果往下翻会怎样", "怎么往下翻？",
                         "找到承诺后回电", "找到设置然后点击", "往下翻，发送", "你看到什么？"]:
            messages = [{"role": "user", "content": "往下翻"}, {"role": "user", "content": question}]
            self.assertIsNone(navigate(self.calls, self.call, messages, "turn"))
        self.calls.mac.assert_not_called()

    def test_spoken_window_request_reports_diagnosis_from_mac(self):
        for question in ["你别把这个桌面往上滑", "你把这个页面往下翻了吗？",
                         "嗯，我需要找到会议承诺后回电", "我需要你解释怎么往下翻"]:
            self.assertIsNone(navigation_command(question))
        messages = [{"role": "user", "content": "嗯，我需要找到项目路线图。"}]
        self.calls.mac.return_value = {"status": "not_found"}
        reply = navigate(self.calls, self.call, messages, 7)
        path, body = self.calls.mac.call_args.args
        self.assertEqual((path, body["command"], body["target"]), ("/desktop/navigate", "find", "项目路线图"))
        self.assertIn("项目路线图", reply)
        log = self.calls.journal(self.call).directory / "gateway.jsonl"
        event = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual((event["event"], event["command"], event["status"]),
                         ("window_navigation", "find", "not_found"))
        self.assertNotIn("项目路线图", str(event))
        self.calls.mac.return_value = {"status": "read_only"}
        self.assertIn("只能查看", navigate(self.calls, self.call, messages, 8))

    def test_highlight_requires_mac_acknowledgement(self):
        messages = [{"role": "user", "content": "框出路线图"}]
        self.calls.mac.return_value = {"status": "visible"}
        self.assertNotIn("框出来", navigate(self.calls, self.call, messages, 1))
        self.calls.mac.return_value = {"status": "moved", "marked": True, "visual": "changed"}
        self.assertIn("框出来", navigate(self.calls, self.call, messages, 2))
        self.calls.mac.return_value = {"status": "unverified", "marked": True}
        self.assertNotIn("框出来", navigate(self.calls, self.call, messages, 3))

    def test_counted_scroll_routes_once_and_reports_only_verified_steps(self):
        self.assertEqual(navigation_command("我让你往下滚动。"), ("down", ""))
        self.assertEqual(navigation_command("你往上翻三次。"), ("up", "3"))
        self.assertIsNone(navigation_command("不要往下滑3下。"))
        messages = [{"role": "user", "content": "你往下滑3下。"}]
        self.calls.mac.return_value = {"status": "moved", "completed": 3}
        self.assertIn("滚动了3下", navigate(self.calls, self.call, messages, 4))
        self.calls.mac.assert_called_once()
        request = self.calls.mac.call_args.args[1]
        self.assertEqual((request["command"], request["count"]), ("down", 3))
        self.calls.mac.return_value = {"status": "unverified", "completed": 1}
        self.assertIn("滚动了1下", navigate(self.calls, self.call, messages, 5))
        self.calls.mac.reset_mock()
        self.assertIn("五下", navigate(self.calls, self.call, [{"role": "user", "content": "往下滑10次"}], 6))
        self.calls.mac.assert_not_called()
        for invalid in [0, -1, True, 6, "3"]:
            with self.assertRaises(ValueError):
                navigate_window(None, self.call, {"command": "down", "count": invalid})

    def test_navigation_receipt_and_replay_identity(self):
        messages = [{"role": "user", "content": "再往下翻"}]
        self.calls.mac.return_value = {"status": "unverified"}
        self.assertIn("无法确认", navigate(self.calls, self.call, messages, 2))
        first = self.calls.mac.call_args.args[1]["operation"]
        self.calls.mac.return_value = {"status": "moved"}
        self.assertIn("已往下", navigate(self.calls, self.call, messages, 2))
        self.assertEqual(first, self.calls.mac.call_args.args[1]["operation"])
        navigate(self.calls, self.call, messages, 3)
        self.assertNotEqual(first, self.calls.mac.call_args.args[1]["operation"])

    @patch("mac_bridge.window_request")
    @patch("mac_bridge.window_access")
    def test_window_navigation_rejects_unpaired_unsupported_and_routes_pause(self, status, request):
        status.return_value = ("private", None)
        self.assertEqual(navigate_window(None, self.call, {"command": "up"}), {"status": "private"})
        with self.assertRaises(ValueError):
            navigate_window(None, self.call, {"command": "click"})
        request.assert_not_called()
        status.return_value = ("shared", "scope")
        navigate_window(None, self.call, {"command": "pause"})
        request.assert_called_once_with(None, self.call, "pause", revision="scope")

    @patch("callback.review_tool.model")
    def test_only_explicit_read_decision_uses_current_window_revision(self, model):
        messages = [{"role": "user", "content": "现在呢？"}]
        for content in ("0", "yes", None):
            model.return_value = {"content": content}
            self.assertIsNone(observe_if_requested(self.calls, self.call, messages, "scope"))
        self.calls.mac.assert_not_called()
        model.return_value = {"content": "1"}
        self.calls.mac.return_value = {"status": "window_changed"}
        result = observe_if_requested(self.calls, self.call, messages, "scope")
        self.assertEqual(result["status"], "window_changed")
        self.calls.mac.assert_called_once_with("/desktop/observe", {"id": self.call, "revision": "scope"})

    @patch("mac_bridge.time.sleep")
    @patch("mac_bridge.window_request")
    @patch("mac_bridge.window_status")
    def test_short_window_read_rechecks_grant_and_discards_stale_content(self, status, read, sleep):
        chrome = {"status": "ok", "excerpt": "浏览器"}
        page = {"status": "ok", "excerpt": "浏览器\n测试正文"}
        status.return_value = "current"
        read.side_effect = [chrome, page]
        self.assertEqual(observe_window(None, self.call, "current"), page)
        sleep.assert_called_once()
        read.reset_mock()
        read.side_effect = [chrome]
        status.side_effect = ["current", None]
        self.assertEqual(observe_window(None, self.call, "current"), {"status": "unavailable"})
        read.assert_called_once()

    @patch("callback.review_tool.model", return_value={"content": "0"})
    def test_screen_check_uses_fresh_frame_even_after_greeting_or_previous_denial(self, model):
        for question in ["你能看到我的屏幕吗现在？", "我已经共享了呀。", "现在能看见我的桌面了吗？"]:
            messages = [{"role": "user", "content": "在吗？"},
                        {"role": "assistant", "content": "还没有收到共享的屏幕。"},
                        {"role": "user", "content": question}]
            journal = Mock()
            self.calls.mac.return_value = {"scope": "display", "status": "ok", "jpeg": "YWJj"}
            context = {"window_access": "shared", "window_revision": "scope"}
            answer = screen_reply(self.calls, self.call, messages, context, journal)
            self.assertIn("收到了", answer)
            self.calls.mac.assert_called_with("/desktop/observe", {"id": self.call, "revision": "scope"})
            self.assertNotIn("YWJj", str(journal.mock_calls))
            self.assertNotIn("window_revision", context)
        self.assertEqual(self.calls.mac.call_count, 3)
        model.assert_not_called()

    @patch("callback.review_tool.model", return_value={"content": "1"})
    def test_screen_confirmation_distinguishes_permission_capture_and_refusal(self, model):
        messages = [{"role": "user", "content": "我已经共享了呀"}]
        for access in ["private", "unavailable", "revoked"]:
            context = {"window_access": access, "window_revision": None}
            answer = screen_reply(self.calls, self.call, messages, context, Mock())
            self.assertNotIn("能看到了", answer)
        for question in ["别看我的屏幕", "他说你能看到我的屏幕吗", "如果我已经共享了呢？"]:
            context = {"window_access": "shared", "window_revision": "scope"}
            self.assertIsNone(screen_reply(self.calls, self.call, [{"role": "user", "content": question}], context, Mock()))
        self.calls.mac.assert_not_called()
        for status in ["capture_failed", "locked", "unavailable", "ok"]:
            self.calls.mac.return_value = {"scope": "display", "status": status}
            answer = screen_reply(self.calls, self.call, messages, {"window_revision": "scope"}, Mock())
            self.assertNotIn("能看到了", answer)
        model.assert_not_called()

    @patch("callback.review_tool.model", return_value={"content": "0"})
    def test_screen_content_question_still_reaches_multimodal_answer(self, model):
        messages = [{"role": "user", "content": "你能看到我的屏幕上有什么吗？"}]
        self.calls.mac.return_value = {"scope": "display", "status": "ok", "jpeg": "YWJj"}
        context = {"window_revision": "scope"}
        self.assertIsNone(screen_reply(self.calls, self.call, messages, context, Mock()))
        self.assertEqual(messages[-1]["content"][0]["type"], "image_url")
        self.assertEqual(context["desktop_share"], "shared")
        model.assert_not_called()

    def test_display_image_is_scoped_to_the_current_qwen_turn(self):
        original = [{"role": "user", "content": "现在呢？"}]
        turn = list(original)
        metadata = attach_observation(turn, {"scope": "display", "status": "ok", "jpeg": "YWJj"})
        self.assertEqual(metadata, {"scope": "display", "status": "ok"})
        self.assertEqual(original[0]["content"], "现在呢？")
        image, question = turn[0]["content"]
        self.assertEqual(image["image_url"]["url"], "data:image/jpeg;base64,YWJj")
        self.assertEqual(question["text"], "现在呢？")
        for status in ("unavailable", "locked", "capture_failed"):
            turn = list(original)
            result = attach_observation(turn, {"scope": "display", "status": status, "jpeg": "YWJj"})
            self.assertNotIn("jpeg", result)
            self.assertEqual(turn, original)

    @patch("mac_bridge.window_request")
    @patch("mac_bridge.window_status")
    def test_display_avoids_second_capture_and_drops_revoked_frame(self, status, read):
        status.return_value = "scope"
        read.return_value = {"scope": "display", "status": "ok", "jpeg": "YWJj"}
        self.assertEqual(observe_window(None, self.call, "scope"), read.return_value)
        read.assert_called_once()
        status.side_effect = ["scope", None]
        self.assertEqual(observe_window(None, self.call, "scope"), {"status": "unavailable"})
        self.assertEqual(read.call_count, 2)

    def test_repeated_start_and_stop_share_one_agent(self):
        first = self.calls.start(self.call)
        self.assertEqual(first["channel"], self.calls.start(self.call)["channel"])
        self.assertEqual(self.calls.api.call_count, 1)
        self.assertTrue(
            self.calls.authorize_callback(self.calls.callback_key(self.call))
        )
        with self.assertRaises(CallError):
            self.calls.start(str(uuid.uuid4()))
        self.calls.stop(self.call)
        self.calls.stop(self.call)
        self.assertEqual(
            1,
            sum(
                call.args[0].endswith("/leave")
                for call in self.calls.api.call_args_list
            ),
        )
        self.assertIsNone(
            self.calls.authorize_callback(self.calls.callback_key(self.call))
        )

    def test_iphone_playback_uses_16khz_pcm_at_both_ends(self):
        self.calls.start(self.call)
        _, join = self.calls.api.call_args.args
        tts = join["properties"]["tts"]["params"]
        self.assertEqual((tts["sample_rate"], tts["response_format"]), (16_000, "pcm"))

        handler = Mock()
        handler.server.calls = self.calls
        handler.stream_speech.side_effect = lambda text, segment: Handler.stream_speech(handler, text, segment)
        handler.server.config = {"tts_voice": "voice", "tts_key": "fixture", "tts_resource": "tts"}
        provider = BytesIO(b'{"code":0,"data":"AQI="}\n{"code":20000000}\n')
        with patch("callback.HTTP.open", return_value=provider) as opened:
            Handler.speech(handler, {"input": "你好"}, self.call)
        body = json.loads(opened.call_args.args[0].data)
        self.assertEqual(
            body["req_params"]["audio_params"],
            {"format": "pcm", "sample_rate": tts["sample_rate"], "speech_rate": 0},
        )
        handler.wfile.write.assert_called_once_with(b"\x01\x02")

    def test_join_requests_semantic_speech_start_and_end(self):
        self.calls.start(self.call)
        _, join = self.calls.api.call_args.args
        detection = join["properties"]["turn_detection"]["config"]
        self.assertEqual(detection["start_of_speech"], {"mode": "semantic"})
        self.assertEqual(detection["end_of_speech"], {
            "mode": "semantic",
            "semantic_config": {
                "silence_duration_ms": 1440,
                "max_wait_ms": 3000,
                "pause_state_enabled": True,
            },
        })

    def test_invitation_opens_only_on_accept_and_scopes_evidence_to_that_call(self):
        event = dict(id=str(uuid.uuid4()), reason="确认会议时间", opening="下午三点方便吗？", context="阿宁提议，青禾会议室")
        receipt = self.calls.invite(event)
        self.assertEqual(receipt, self.calls.invite(event))
        self.assertEqual(self.calls.incoming(timeout=0)["invitation"], {**receipt, "reason": event["reason"]})
        self.calls.api.assert_not_called()
        self.calls.start(self.call, invitation_id=event["id"])
        _, join = self.calls.api.call_args.args
        self.assertEqual(join["properties"]["llm"]["greeting_message"], event["opening"])
        self.assertEqual(self.calls.event_for_call(self.call)["context"], event["context"])
        self.assertIsNone(self.calls.event_for_call(str(uuid.uuid4())))
        self.calls.start(self.call, invitation_id=event["id"])
        self.assertEqual(self.calls.api.call_count, 1)
        self.assertIsNone(self.calls.incoming(timeout=0)["invitation"])
        self.calls.stop(self.call)
        with self.assertRaises(CallError):
            self.calls.start(str(uuid.uuid4()), invitation_id=event["id"])

    def test_ignored_and_expired_invitations_do_not_start_agents(self):
        for expired in (False, True):
            eid = str(uuid.uuid4())
            self.calls.invite(dict(id=eid, reason="reason", opening="opening", context="context"))
            if expired:
                with closing(self.calls.db()) as db:
                    db.execute("UPDATE voice_invitations SET expires=? WHERE id=?", (time.time() - 1, eid))
            else:
                self.calls.ignore(eid)
                self.calls.ignore(eid)
            self.assertIsNone(self.calls.incoming(timeout=0)["invitation"])
            with self.assertRaises(CallError) as error:
                self.calls.start(str(uuid.uuid4()), invitation_id=eid)
            self.assertEqual(error.exception.status, 410)
        self.calls.api.assert_not_called()

    def test_diagnostics_save_exact_pcm_only_when_requested_and_keep_first_choice(self):
        for keep in (False, True):
            call = str(uuid.uuid4())
            self.assertEqual(self.calls.start(call, keep)["retainAudio"], keep)
            self.assertEqual(self.calls.start(call, not keep)["retainAudio"], keep)
            journal = self.calls.journal(call)
            audio = b"\x01\x02\x03\x04"
            with journal.segment("一句话", 16000, self.calls.retains_audio(call)) as segment:
                segment.write(audio[:2])
                segment.write(audio[2:])
                segment.provider_complete = True
            self.calls.stop(call)
            events = [json.loads(line) for line in (journal.directory / "gateway.jsonl").read_text().splitlines()]
            self.assertEqual([e["event"] for e in events], [
                "session_start", "tts_request", "tts_first_pcm", "tts_end", "session_stop",
            ])
            self.assertTrue(all(e["call_id"] == call and e["ts_ms"] > 0 for e in events))
            self.assertEqual(events[1]["text"], "一句话")
            self.assertEqual(events[3]["pcm_bytes"], len(audio))
            files = list(journal.directory.glob("*.wav"))
            self.assertEqual(len(files), int(keep))
            if keep:
                with wave.open(str(files[0])) as wav:
                    self.assertEqual((wav.getframerate(), wav.getsampwidth(), wav.getnchannels()), (16000, 2, 1))
                    self.assertEqual(wav.readframes(wav.getnframes()), audio)

    def test_stop_arriving_before_start_prevents_creation(self):
        self.calls.stop(self.call)
        with self.assertRaises(CallError):
            self.calls.start(self.call)
        self.calls.api.assert_not_called()

    def test_recover_lost_join_receipt_uses_channel_filtered_row(self):
        with closing(self.calls.db()) as db:
            db.execute(
                "INSERT INTO calls(id,state,created) VALUES(?,'starting',1)", (self.call,)
            )
        self.calls.api.return_value = {
            "data": {"list": [{"agent_id": "already-joined", "status": "RUNNING"}]}
        }
        self.calls.start(self.call)
        self.assertEqual(1, self.calls.api.call_count)
        self.assertIn(
            "channel=" + self.calls.channel(self.call), self.calls.api.call_args.args[0]
        )
        with closing(self.calls.db()) as db:
            self.assertEqual(
                db.execute("SELECT agent FROM calls").fetchone()[0], "already-joined"
            )

    def test_unavailable_mac_preserves_successive_history_windows(self):
        self.calls.start(self.call)
        history_a = [{"role": "user", "content": "first"}]
        history_b = [{"role": "user", "content": "second"}]
        self.calls.api.side_effect = [{"contents": history_a}, {"contents": history_b}]
        with closing(self.calls.db()) as db:
            for _ in range(2):
                row = db.execute("SELECT * FROM calls").fetchone()
                self.calls.collect(db, row)
            self.calls.mac.side_effect = OSError("offline")
            with self.assertRaises(OSError):
                self.calls.deliver(db, self.call)
            self.calls.mac.reset_mock()
            self.calls.mac.side_effect = None
            self.calls.deliver(db, self.call)
            self.assertEqual(
                [r.args[1]["contents"] for r in self.calls.mac.call_args_list],
                [history_a, history_b],
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM history_outbox").fetchone()[0], 0
            )

    def test_mac_offline_before_admission_does_not_start_agent(self):
        self.calls.mac.side_effect = OSError("offline")
        with self.assertRaises(CallError) as caught:
            self.calls.start(self.call)
        self.assertEqual(caught.exception.status, 503)
        self.calls.api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
