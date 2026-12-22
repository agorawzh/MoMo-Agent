from contextlib import closing
from io import BytesIO
import json
import sqlite3
from tempfile import TemporaryDirectory
import unittest
import uuid
import wave
import time
from unittest.mock import Mock, patch

from callback import Handler, attach_observation, route_turn
from desktop_loop import Turn
from voice_decision import emergency_stop
from mac_bridge import navigate_window, observe_window, preobserve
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

    def prime(self):
        with closing(self.calls.db()) as db:
            db.execute("INSERT INTO calls(id,state,created,engine) VALUES(?,'active',?,'pipecat')", (self.call, time.time()))
        self.calls.env.update(MOMO_MAC_CONTEXT_KEY="fixture", MOMO_MAC_CONTEXT_PORT="1234")
        self.calls.mac.return_value = {"status": "ok", "jpeg": "fixture-image"}
        body = dict(proof=self.calls.window_proof(self.call), event="ready", revision=str(uuid.uuid4()))
        self.assertEqual(self.calls.prepare_frame(self.call, body), {"status": "ready"})
        return body

    def dive_engine(self):
        engine = Mock()
        engine.binding.side_effect = lambda call: dict(appID="ten", uid=11, agentUID=22, channel=call)
        engine.credentials.side_effect = lambda rtc: rtc
        engine.join.side_effect = lambda call, *_: call
        engine.history.return_value = []
        self.calls.engines["pipecat"] = engine
        self.calls.env.update(MOMO_PIPECAT_DIVE="1", MOMO_JEV_URL="fixture")
        return engine

    def test_convai_rejects_desktop_frames_even_with_a_valid_proof(self):
        self.calls.start(self.call, mode="convai")
        self.calls.mac.reset_mock()
        body = dict(proof=self.calls.window_proof(self.call), event="ready", revision=str(uuid.uuid4()))
        with self.assertRaises(CallError) as problem:
            self.calls.prepare_frame(self.call, body)
        self.assertEqual(problem.exception.status, 403)
        self.assertNotIn(self.call, self.calls.prepared)
        self.calls.mac.assert_not_called()

    def test_vad_refresh_reuses_pixels_but_invalidates_frame_bound_geometry(self):
        body = self.prime()
        self.calls.mac.return_value = dict(status="ok", jpeg="fixture-image", ax_geometry=True,
                                           system="sys", observation="ABCD1234")
        self.calls.prepared[self.call].update(image_uuid="image", observation="old")
        self.calls.prepare_frame(self.call, body)
        current = self.calls.prepared[self.call]
        self.assertEqual(current["image_uuid"], "image")
        self.assertTrue(current["ax_geometry"])
        current["ax_prefix"] = "geometry"
        self.calls.mac.return_value["observation"] = "1234ABCD"
        with patch.object(self.calls.warming, "acquire", return_value=False):
            self.calls.prepare_frame(self.call, body)
        self.assertNotIn("image_uuid", self.calls.prepared[self.call])
        self.assertNotIn("ax_prefix", self.calls.prepared[self.call])

    @patch("sessions.HTTP.open")
    def test_prepared_image_only_fills_a_new_authorized_receipt(self, opened):
        body = self.prime()
        digest = self.calls.prepared[self.call]["digest"]
        req = {"command": "start", "id": self.call, "revision": body["revision"]}
        opened.return_value.__enter__.return_value = BytesIO(json.dumps(
            {"status": "decide", "frame": "fresh", "known_jpeg": digest}).encode())
        result = Calls.mac(self.calls, "/desktop/computer", req)
        self.assertEqual(json.loads(opened.call_args.args[0].data)["known_jpeg"], digest)
        self.assertEqual(result, {"status": "decide", "frame": "fresh", "jpeg": "fixture-image"})
        self.assertNotIn(self.call, self.calls.prepared)
        self.assertNotIn("fixture-image", (self.calls.journal(self.call).directory / "gateway.jsonl").read_text())

    @patch("sessions.HTTP.open")
    def test_inflight_refresh_preserves_completed_observation_for_start(self, opened):
        body = self.prime()
        frame = self.calls.prepared[self.call]
        frame.update(image_uuid="warm", observation="ABCD1234")
        receipt = {"status": "decide", "frame": "fresh", "known_jpeg": frame["digest"], "prepared": True}
        opened.return_value.__enter__.return_value = BytesIO(json.dumps(receipt).encode())

        def start_during_refresh(*args):
            request = {"command": "start", "id": self.call, "revision": body["revision"]}
            result = Calls.mac(self.calls, "/desktop/computer", request)
            self.assertEqual(json.loads(opened.call_args.args[0].data)["observation"], "ABCD1234")
            self.assertEqual((result["frame"], result["image_uuid"]), ("fresh", "warm"))
            return {"status": "ok", "jpeg": "new"}

        self.calls.mac.side_effect = start_during_refresh
        self.assertEqual(self.calls.prepare_frame(self.call, dict(body, event="end")), {"status": "discarded"})
        self.assertNotIn(self.call, self.calls.prepared)

    @patch("sessions.HTTP.open")
    def test_late_speech_hint_cannot_cancel_an_authorized_handoff(self, opened):
        body = self.prime()
        digest = self.calls.prepared[self.call]["digest"]
        req = {"command": "start", "id": self.call, "revision": body["revision"]}

        def late_hint(*args, **kwargs):
            reply = self.calls.prepare_frame(self.call, dict(body, event="end"))
            self.assertEqual(reply["status"], "busy")
            return BytesIO(json.dumps({"status": "decide", "known_jpeg": digest}).encode())

        opened.side_effect = late_hint
        result = Calls.mac(self.calls, "/desktop/computer", req)
        self.assertEqual(result["jpeg"], "fixture-image")
        self.assertNotIn(self.call, self.calls.prepared)

    @patch("sessions.HTTP.open")
    def test_revoke_during_handoff_discards_image(self, opened):
        body = self.prime()
        digest = self.calls.prepared[self.call]["digest"]

        def revoke(*args, **kwargs):
            self.calls.prepare_frame(self.call, dict(body, event="clear"))
            return BytesIO(json.dumps({"status": "ok", "known_jpeg": digest}).encode())

        opened.side_effect = revoke
        result = Calls.mac(self.calls, "/desktop/observe", {"id": self.call, "revision": body["revision"]})
        self.assertEqual(result, {"status": "private"})

    @patch("sessions.HTTP.open")
    def test_new_revision_or_new_screen_cannot_use_previous_image(self, opened):
        body = self.prime()
        for revision in ("new-scope", body["revision"]):
            opened.return_value.__enter__.return_value = BytesIO(b'{"status":"ok","jpeg":"new"}')
            result = Calls.mac(self.calls, "/desktop/observe", {"id": self.call, "revision": revision})
            self.assertEqual(result["jpeg"], "new")
            self.assertEqual("known_jpeg" in json.loads(opened.call_args.args[0].data), revision == body["revision"])

    def test_cleared_inflight_observation_cannot_resurrect_a_frame(self):
        body = self.prime()
        def revoke(*args):
            self.calls.prepare_frame(self.call, dict(body, event="clear"))
            return {"status": "ok", "jpeg": "late"}
        self.calls.mac.side_effect = revoke
        self.assertEqual(self.calls.prepare_frame(self.call, dict(body, event="heard")), {"status": "discarded"})
        self.assertNotIn(self.call, self.calls.prepared)
        with self.assertRaises(CallError):
            self.calls.prepare_frame(self.call, dict(body, proof="wrong"))
        with self.assertRaises(CallError):
            other = str(uuid.uuid4())
            self.calls.prepare_frame(other, dict(body, proof=self.calls.window_proof(other)))

    @patch("mac_bridge.window_access")
    @patch("mac_bridge.window_request")
    def test_preobserve_needs_direct_share_and_rechecks_revision(self, request, access):
        access.return_value = ("shared", "scope")
        self.assertEqual(preobserve(None, self.call, {"revision": "scope"}), {"status": "private"})
        request.assert_not_called()
        def grant(data, call, context=None):
            if context is None:
                return "revoked", None
            context["live_steering"] = True
            return "shared", "scope"
        access.side_effect = grant
        request.return_value = {"status": "ok", "jpeg": "discard"}
        self.assertEqual(preobserve(None, self.call, {"revision": "scope"}), {"status": "private"})
        request.assert_called_once()

    def test_window_proof_is_scoped_and_only_advertised_after_mac_registration(self):
        import hashlib

        self.assertEqual(self.calls.window_credentials(self.call, "convai"), {})
        self.calls.mac.assert_not_called()
        self.assertEqual(self.calls.window_credentials(self.call, "pipecat"), {})
        self.calls.mac.return_value = {"status": "ready"}
        proof = self.calls.window_credentials(self.call, "pipecat")["windowProof"]
        self.calls.mac.assert_called_with("/desktop/open", {
            "id": self.call, "digest": hashlib.sha256(proof.encode()).hexdigest(),
        })
        self.assertEqual(proof, self.calls.window_credentials(self.call, "pipecat")["windowProof"])
        self.assertNotEqual(proof, self.calls.window_credentials(str(uuid.uuid4()), "pipecat")["windowProof"])
        self.calls.mac.side_effect = OSError("offline")
        self.assertEqual(self.calls.window_credentials(self.call, "pipecat"), {})

    def route(self, question, action, **options):
        messages = [{"role": "user", "content": question}]
        context = {"window_revision": "scope", "window_navigation": True}
        turn = Turn(str(uuid.uuid4()))
        with patch("review_tool.model", return_value={"content": json.dumps(dict(action=action, **options))}):
            return route_turn(self.calls, self.call, messages, context, turn, False)["text"]

    def test_stop_is_independent_of_model_and_history(self):
        for question in ("等一下，停", "先暂停操作", "嗯，先暂停操作。", "我自己来"):
            self.assertTrue(emergency_stop(question))
        for question in ("他说先停一下", "为什么停了", "别停", "继续操作"):
            self.assertFalse(emergency_stop(question))

    def test_spoken_window_request_reports_diagnosis_from_mac(self):
        self.calls.mac.return_value = {"status": "not_found"}
        reply = self.route("嗯，我需要找到项目路线图。", "find", target="项目路线图")
        path, body = self.calls.mac.call_args.args
        self.assertEqual((path, body["command"], body["target"]), ("/desktop/navigate", "find", "项目路线图"))
        self.assertIn("项目路线图", reply)
        log = self.calls.journal(self.call).directory / "gateway.jsonl"
        event = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual((event["event"], event["command"], event["status"]),
                         ("window_navigation", "find", "not_found"))
        self.assertNotIn("项目路线图", str(event))
        self.calls.mac.return_value = {"status": "read_only"}
        self.assertIn("只能查看", self.route("找项目路线图", "find", target="项目路线图"))

    def test_highlight_requires_mac_acknowledgement(self):
        self.calls.mac.return_value = {"status": "visible"}
        self.assertNotIn("框出来", self.route("框出路线图", "find", target="路线图"))
        self.calls.mac.return_value = {"status": "moved", "marked": True, "visual": "changed"}
        self.assertIn("框出来", self.route("框出路线图", "find", target="路线图"))
        self.calls.mac.return_value = {"status": "unverified", "marked": True}
        self.assertNotIn("框出来", self.route("框出路线图", "find", target="路线图"))

    def test_counted_scroll_routes_once_and_reports_only_verified_steps(self):
        self.calls.mac.return_value = {"status": "moved", "completed": 3}
        self.assertIn("滚动了3下", self.route("你往下滑3下", "down", count=3))
        self.calls.mac.assert_called_once()
        request = self.calls.mac.call_args.args[1]
        self.assertEqual((request["command"], request["count"]), ("down", 3))
        self.calls.mac.return_value = {"status": "unverified", "completed": 1}
        self.assertIn("滚动了1下", self.route("你往下滑3下", "down", count=3))
        self.calls.mac.reset_mock()
        self.assertIn("五下", self.route("往下滑10次", "down", count=10))
        self.calls.mac.assert_not_called()
        for invalid in [0, -1, True, 6, "3"]:
            with self.assertRaises(ValueError):
                navigate_window(None, self.call, {"command": "down", "count": invalid})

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

        self.assertEqual(navigate_window(None, self.call, {"command": "up", "revision": "old"}),
                         {"status": "window_changed"})
        request.assert_called_once()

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

    @patch("review_tool.model", return_value={"content": '{"action":"confirm"}'})
    def test_screen_check_uses_fresh_frame_even_after_greeting_or_previous_denial(self, model):
        for question in ["你能看到我的屏幕吗现在？", "我已经共享了呀。", "现在能看见我的桌面了吗？"]:
            messages = [{"role": "user", "content": "在吗？"},
                        {"role": "assistant", "content": "还没有收到共享的屏幕。"},
                        {"role": "user", "content": question}]
            self.calls.mac.return_value = {"scope": "display", "status": "ok", "jpeg": "YWJj"}
            context = {"window_access": "shared", "window_revision": "scope"}
            answer = route_turn(self.calls, self.call, messages, context, Turn("op"), False)["text"]
            self.assertIn("收到了", answer)
            self.calls.mac.assert_called_with("/desktop/observe", {"id": self.call, "revision": "scope"})
            self.assertNotIn("YWJj", self.calls.journal(self.call).directory.joinpath("gateway.jsonl").read_text())
            self.assertNotIn("window_revision", context)
        self.assertEqual(self.calls.mac.call_count, 3)

    @patch("review_tool.model", return_value={"content": '{"action":"confirm"}'})
    def test_screen_confirmation_distinguishes_permission_capture_and_refusal(self, model):
        messages = [{"role": "user", "content": "我已经共享了呀"}]
        for access in ["private", "unavailable", "revoked"]:
            context = {"window_access": access, "window_revision": None}
            answer = route_turn(self.calls, self.call, messages, context, Turn("op"), False)["text"]
            self.assertNotIn("能看到了", answer)
        model.return_value = {"content": '{"action":"chat"}'}
        for question in ["别看我的屏幕", "他说你能看到我的屏幕吗", "如果我已经共享了呢？"]:
            context = {"window_access": "shared", "window_revision": "scope"}
            self.assertIsNone(route_turn(self.calls, self.call, [{"role": "user", "content": question}], context, Turn("op"), False))
        self.calls.mac.assert_not_called()
        model.return_value = {"content": '{"action":"confirm"}'}
        for status in ["capture_failed", "locked", "unavailable", "ok"]:
            self.calls.mac.return_value = {"scope": "display", "status": status}
            answer = route_turn(self.calls, self.call, messages, {"window_revision": "scope"}, Turn("op"), False)["text"]
            self.assertNotIn("能看到了", answer)

    @patch("review_tool.model", return_value={"content": '{"action":"observe"}'})
    def test_screen_content_question_still_reaches_multimodal_answer(self, model):
        messages = [{"role": "user", "content": "你能看到我的屏幕上有什么吗？"}]
        self.calls.mac.return_value = {"scope": "display", "status": "ok", "jpeg": "YWJj"}
        context = {"window_revision": "scope"}
        self.assertIsNone(route_turn(self.calls, self.call, messages, context, Turn("op"), False))
        self.assertEqual(messages[-1]["content"][0]["type"], "image_url")
        self.assertEqual(context["desktop_share"], "shared")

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

    def test_explicit_dive_is_bound_once_and_owns_the_whole_call(self):
        engine = Mock()
        engine.binding.return_value = dict(appID="test", uid=11, agentUID=22, channel="experiment")
        engine.credentials.side_effect = lambda rtc: dict(rtc, token="short-lived")
        engine.join.side_effect = TimeoutError("lost join receipt")
        engine.discover.return_value = "test-instance"
        engine.heartbeat.return_value = [{"role": "user", "content": "fixture"}]
        engine.history.return_value = []
        self.calls.engines["pipecat"] = engine
        self.calls.env["MOMO_PIPECAT_DIVE"] = "1"
        with self.assertRaises(TimeoutError):
            self.calls.start(self.call, mode="dive")
        with self.assertRaises(CallError) as conflict:
            self.calls.start(self.call, invitation_id=str(uuid.uuid4()))
        self.assertEqual(conflict.exception.status, 409)
        restarted = Calls(self.calls.env, self.calls.path.parent, pipecat=engine)
        restarted.mac = self.calls.mac
        restarted.api = self.calls.api
        self.assertEqual(restarted.start(self.call)["channel"], "experiment")
        self.assertEqual(restarted.start(self.call)["agentUID"], 22)
        self.assertIsNone(restarted.authorize_callback(restarted.callback_key(self.call)))
        engine.join.assert_called_once()
        engine.binding.assert_called_once()
        # Check for a lost join receipt, then rediscover the same room after restart.
        self.assertEqual([entry.args for entry in engine.discover.call_args_list], [("experiment",)] * 2)
        with closing(restarted.db()) as db:
            row = db.execute("SELECT * FROM calls").fetchone()
            self.assertNotIn("short-lived", row["rtc"])
            restarted.collect(db, row, heartbeat=True)
        restarted.stop(self.call)
        restarted.stop(self.call)
        engine.heartbeat.assert_called_once_with("test-instance")
        engine.history.assert_called_once_with("test-instance")
        engine.leave.assert_called_once_with("test-instance")
        self.assertEqual(sum(c.args[0] == "/history" for c in restarted.mac.call_args_list), 1)
        self.calls.api.assert_not_called()

    def test_invitation_and_disabled_engine_default_to_convai(self):
        self.calls.start(self.call)
        self.calls.stop(self.call)
        engine = Mock()
        self.calls.engines["pipecat"] = engine
        ordinary = str(uuid.uuid4())
        self.calls.start(ordinary)
        self.calls.stop(ordinary)
        invitation = str(uuid.uuid4())
        self.calls.invite(dict(id=invitation, reason="核对", opening="会议结束了吗？", context="会议"))
        incoming = str(uuid.uuid4())
        self.calls.start(incoming, invitation_id=invitation)
        self.calls.start(incoming, invitation_id=invitation)
        joins = [c.args[1] for c in self.calls.api.call_args_list if c.args[0] == "/join"]
        self.assertEqual(len(joins), 3)
        self.assertEqual(joins[-1]["properties"]["llm"]["greeting_message"], "会议结束了吗？")
        engine.join.assert_not_called()

    def test_default_and_explicit_convai_ignore_old_implicit_dive_inputs(self):
        engine = self.dive_engine()
        self.calls.env["MOMO_TEN_DIVE_DEFAULT"] = "1"
        pilot = self.calls.path.parent / "pipecat-next"
        pilot.touch()

        for requested in (None, "convai"):
            call = str(uuid.uuid4())
            result = self.calls.start(call, mode=requested)
            self.assertEqual((result["mode"], result["diveAvailable"]), ("convai", True))
            self.assertTrue(pilot.exists())
            self.calls.stop(call)

        engine.join.assert_not_called()
        self.assertEqual(sum(c.args[0] == "/join" for c in self.calls.api.call_args_list), 2)

    def test_explicit_dive_requires_complete_configuration_and_incoming_cannot_choose_it(self):
        for missing in ("engine", "dive"):
            with self.subTest(missing=missing):
                if missing != "engine":
                    self.dive_engine()
                self.calls.env.update(
                    MOMO_PIPECAT_DIVE="0" if missing == "dive" else "1",
                    MOMO_JEV_URL="",
                )
                with self.assertRaises(CallError) as problem:
                    self.calls.start(str(uuid.uuid4()), mode="dive")
                self.assertEqual(problem.exception.status, 503)

        engine = self.dive_engine()
        self.calls.env.pop("MOMO_JEV_URL")
        self.assertTrue(self.calls.dive_available())
        invite = str(uuid.uuid4())
        self.calls.invite(dict(id=invite, reason="会议", opening="开会吗？", context="会议"))
        with self.assertRaises(CallError) as problem:
            self.calls.start(str(uuid.uuid4()), invitation_id=invite, mode="dive")
        self.assertEqual(problem.exception.status, 400)

        with self.assertRaises(CallError) as problem:
            self.calls.start(str(uuid.uuid4()), mode="automatic")
        self.assertEqual(problem.exception.status, 400)
        engine.join.assert_not_called()

    def test_explicit_dive_binds_the_call_and_omitted_retry_inherits_its_mode(self):
        engine = self.dive_engine()
        first = self.calls.start(self.call, mode="dive")
        self.assertEqual((first["mode"], first["diveAvailable"]), ("dive", True))
        retry = self.calls.start(self.call)
        self.assertEqual(retry["mode"], "dive")
        self.assertEqual(self.calls.start(self.call, mode="dive")["mode"], "dive")
        with self.assertRaises(CallError) as problem:
            self.calls.start(self.call, mode="convai")
        self.assertEqual(problem.exception.status, 409)
        self.assertEqual(engine.join.call_count, 1)

    def test_conversation_dive_conversation_has_one_speaker_and_no_shared_grant(self):
        engine = self.dive_engine()
        self.calls.mac.side_effect = lambda endpoint, _: (
            {"status": "ready"} if endpoint == "/desktop/open" else {"ready": True})
        ids = [str(uuid.uuid4()) for _ in range(3)]
        for ident, mode in zip(ids, ("convai", "dive", "convai")):
            response = self.calls.start(ident, mode=mode)
            self.assertEqual(response["mode"], mode)
            self.assertEqual("windowProof" in response, mode == "dive")
            self.assertEqual(bool(self.calls.authorize_callback(self.calls.callback_key(ident))), mode == "convai")
            self.calls.stop(ident)
            self.assertIsNone(self.calls.authorize_callback(self.calls.callback_key(ident)))
        joins = [c.args[1]["properties"]["llm"] for c in self.calls.api.call_args_list if c.args[0] == "/join"]
        self.assertEqual(len(joins), 2)
        self.assertTrue(all(item["greeting_message"] for item in joins))
        self.assertEqual([c.args[1]["id"] for c in self.calls.mac.call_args_list if c.args[0] == "/desktop/open"], [ids[1]])
        self.assertEqual([c.args[1]["id"] for c in self.calls.mac.call_args_list if c.args[0] == "/desktop/close"], [ids[1]])
        engine.leave.assert_called_once()

    def test_failed_dive_join_does_not_block_conversation_recovery(self):
        engine = self.dive_engine()
        engine.join.side_effect = OSError("TEN offline")
        engine.discover.return_value = None
        with self.assertRaises(OSError):
            self.calls.start(self.call, mode="dive")
        engine.leave.assert_called_once_with(self.call)
        with closing(self.calls.db()) as db:
            self.assertEqual(db.execute("SELECT state FROM calls WHERE id=?", (self.call,)).fetchone()[0], "stopped")
        self.assertEqual(self.calls.start(str(uuid.uuid4()), mode="convai")["mode"], "convai")

    def test_start_route_requires_explicit_mode_and_reports_desktop_close(self):
        engine = self.dive_engine()
        self.calls.mac.side_effect = lambda path, _: (
            {"status": "closed"} if path == "/desktop/close" else {"status": "ready"})
        handler = Mock()
        handler.server.calls = self.calls
        handler.server.config = {"phone_key": "fixture"}
        def send(action, ident, **options):
            body = json.dumps({"call_id": ident, **options}).encode()
            handler.path = "/v1/session/" + action
            handler.rfile = BytesIO(body)
            handler.headers = {"Authorization": "Bearer fixture", "Content-Length": str(len(body)),
                               "Idempotency-Key": ident}
            Handler.do_POST(handler)
            code, result = handler.reply.call_args.args
            self.assertEqual(code, 200)
            return result
        self.assertEqual(send("start", self.call)["mode"], "convai")
        self.assertTrue(send("stop", self.call)["stopped"])
        other = str(uuid.uuid4())
        self.assertEqual(send("start", other, mode="dive")["mode"], "dive")
        self.assertTrue(send("stop", other)["desktopClosed"])
        engine.join.assert_called_once()

    def test_mode_switch_requires_stopping_old_call_and_a_new_uuid(self):
        engine = self.dive_engine()
        old = str(uuid.uuid4())
        self.assertEqual(self.calls.start(old, mode="convai")["mode"], "convai")
        switched = str(uuid.uuid4())
        with self.assertRaises(CallError) as problem:
            self.calls.start(switched, mode="dive")
        self.assertEqual(problem.exception.status, 409)

        self.calls.stop(old)
        self.assertEqual(self.calls.start(switched, mode="dive")["mode"], "dive")
        self.assertEqual(engine.join.call_count, 1)
        with closing(self.calls.db()) as db:
            active = db.execute("SELECT id FROM calls WHERE state IN ('starting','active','stopping')").fetchall()
        self.assertEqual([row["id"] for row in active], [switched])

    def test_dive_availability_is_reported_without_implicitly_selecting_it(self):
        call = str(uuid.uuid4())
        result = self.calls.start(call)
        self.assertEqual((result["mode"], result["diveAvailable"]), ("convai", False))
        self.calls.stop(call)

        engine = self.dive_engine()
        call = str(uuid.uuid4())
        result = self.calls.start(call)
        self.assertEqual((result["mode"], result["diveAvailable"]), ("convai", True))
        self.assertNotIn("windowProof", result)
        engine.join.assert_not_called()

    def test_existing_calls_migrate_as_convai_and_retain_their_outbox(self):
        with TemporaryDirectory() as directory:
            with closing(sqlite3.connect(directory + "/calls.sqlite")) as db:
                db.execute("""CREATE TABLE calls(id TEXT PRIMARY KEY,agent TEXT,state TEXT,
                            created REAL,pending_history TEXT,history_hash TEXT)""")
                db.execute("INSERT INTO calls VALUES(?,'agent','active',1,'[]','hash')", (self.call,))
                db.commit()
            engine = Mock()
            calls = Calls(self.calls.env, directory, pipecat=engine)
            calls.mac = self.calls.mac
            calls.api = self.calls.api
            self.assertEqual(calls.start(self.call)["uid"], 1000)
            with closing(calls.db()) as db:
                self.assertEqual(db.execute("SELECT engine FROM calls").fetchone()[0], "convai")
                self.assertEqual(db.execute("SELECT payload FROM history_outbox").fetchone()[0], "[]")
            engine.join.assert_not_called()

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

    def test_configured_greeting_repeats_on_every_ordinary_call_and_can_be_disabled(self):
        greeting = "各位评委、各位同事，大家好呀！我是 MoMo，今天这场 Hackday 路演的另一位主讲人。"
        self.calls.env["MOMO_CONVAI_GREETING"] = greeting
        for mode in (None, "convai"):
            call = str(uuid.uuid4())
            self.calls.start(call, mode=mode)
            self.calls.start(call, mode=mode)
            self.calls.stop(call)
        self.calls.env["MOMO_CONVAI_GREETING"] = "  "
        self.calls.start(self.call)
        greetings = [entry.args[1]["properties"]["llm"]["greeting_message"]
                     for entry in self.calls.api.call_args_list if entry.args[0] == "/join"]
        self.assertEqual(greetings, [greeting, greeting, "我在。"])

    def test_join_requests_semantic_speech_start_and_end(self):
        self.calls.start(self.call)
        _, join = self.calls.api.call_args.args
        self.assertEqual(join["properties"]["llm"]["greeting_message"], "我在。")
        detection = join["properties"]["turn_detection"]["config"]
        self.assertEqual(detection["start_of_speech"], {"mode": "semantic"})
        self.assertEqual(detection["end_of_speech"], {
            "mode": "semantic",
            "semantic_config": {
                "silence_duration_ms": 480,
                "max_wait_ms": 3000,
                "pause_state_enabled": True,
            },
        })

    def test_invitation_opens_only_on_accept_and_scopes_evidence_to_that_call(self):
        self.calls.env["MOMO_CONVAI_GREETING"] = "普通通话开场"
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
