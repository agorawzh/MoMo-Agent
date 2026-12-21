import asyncio
import json
import unittest
import uuid
from unittest.mock import patch

import computer_agent
import mac_bridge

try:
    import test_dive
except unittest.SkipTest:
    test_dive = None


PIPECAT_MISSING = "Install requirements-replay.txt to run Pipecat tests"


class StreamBridgeTests(unittest.TestCase):
    def setUp(self):
        self.request = dict(command="step", goal=str(uuid.uuid4()), frame=str(uuid.uuid4()),
                            revision="grant", stream_action="open", text="open 示例")
        self.direct = True
        self.supported = True
        self.clipboard = None
        def access(data, call, scope):
            scope.update(computer_control=True, live_steering=self.direct,
                         stream_actions=self.direct and self.supported)
            if self.direct and self.clipboard:
                scope["clipboard_result"] = self.clipboard
            return "shared", "grant"
        self.enterContext(patch("mac_bridge.window_access", side_effect=access))
        self.native = self.enterContext(patch("mac_bridge.window_request", return_value=dict(status="working")))
        self.enterContext(patch("mac_bridge.window_status", return_value="grant"))

    def test_only_direct_capable_host_can_receive_stream_steps(self):
        self.assertTrue(mac_bridge.desktop_status(None, "call")["stream_actions"])
        for direct, supported in [(False, True), (True, False)]:
            self.direct, self.supported = direct, supported
            self.assertNotIn("stream_actions", mac_bridge.desktop_status(None, "call"))
            self.assertEqual(mac_bridge.computer_step(None, "call", self.request)["status"], "stale")
        self.native.assert_not_called()

    def test_clipboard_metadata_is_bound_to_one_direct_paste(self):
        source = str(uuid.uuid4())
        paste = dict(self.request, text="press cmd+v", paste_result=source)
        paste.pop("stream_action")
        for kind in ("files", "image"):
            self.clipboard = dict(id=source, kind=kind, files=["private"], value="secret")
            self.assertEqual(mac_bridge.desktop_status(None, "call")["clipboard_result"],
                             {"id": source, "kind": kind})
            mac_bridge.computer_step(None, "call", paste)
            self.assertEqual(self.native.call_args.kwargs["paste_result"], source)
            self.native.reset_mock()
            for change in [dict(text="press cmd+v\\npress return"), dict(paste_result=str(uuid.uuid4())),
                           dict(stream_action="type"), dict(revision="old")]:
                self.assertNotEqual(mac_bridge.computer_step(None, "call", dict(paste, **change))["status"], "working")
            self.native.assert_not_called()
        self.clipboard = None
        self.assertEqual(mac_bridge.computer_step(None, "call", paste)["status"], "stale")
        self.native.assert_not_called()

    def test_frame_drops_clipboard_payload_and_rejects_mismatched_sources(self):
        source = dict(id=self.request["goal"], kind="image", path="sensitive", raw="bytes")
        reply = dict(status="decide", clipboard_result=source)
        clean = mac_bridge.frame_reply(None, "call", self.request, reply)
        self.assertEqual(clean["clipboard_result"], dict(id=self.request["goal"], kind="image"))
        for invalid in (dict(reply, status="failed"), dict(reply, clipboard_result=dict(source, id=str(uuid.uuid4())))):
            self.assertNotIn("clipboard_result", mac_bridge.frame_reply(None, "call", self.request, invalid))

    def test_step_identity_is_forwarded_separately_from_frame(self):
        step = str(uuid.uuid4())
        mac_bridge.computer_step(None, "call", dict(self.request, step_id=step))
        self.assertEqual(self.native.call_args.kwargs["step_id"], step)
        self.assertEqual(self.native.call_args.kwargs["frame"], self.request["frame"])
        self.assertNotEqual(step, self.request["frame"])

    def test_full_native_element_range_preserves_frame_checks(self):
        body = dict(self.request, stream_action="focus", text="click 80,20", element=150)
        self.assertEqual(mac_bridge.computer_step(None, "call", body)["status"], "working")
        self.assertEqual(self.native.call_args.kwargs["element"], 150)
        self.native.reset_mock()
        for invalid in [dict(element=151), dict(element=0), dict(element=True), dict(revision="stale")]:
            self.assertNotEqual(mac_bridge.computer_step(None, "call", dict(body, **invalid))["status"], "working")
        self.native.assert_not_called()

    def test_open_passes_through_to_opendive_only_under_a_matching_grant(self):
        for change in (dict(revision="old"), dict(text="open 示例\npress return"), dict(stream_action="submit")):
            self.assertNotEqual(mac_bridge.computer_step(None, "call", dict(self.request, **change))["status"], "working")
        self.native.assert_not_called()
        with patch("mac_bridge.subprocess.run", side_effect=AssertionError("unexpected Spotlight lookup")):
            for name in ("谷歌浏览器", "Chrome", "Outlook", "示例", "Example Studio"):
                request = dict(self.request, text="open " + name)
                self.assertEqual(mac_bridge.computer_step(None, "call", request)["status"], "working")
                self.assertEqual(self.native.call_args.kwargs["text"], request["text"])
                self.assertEqual(self.native.call_args.kwargs["stream_action"], "open")
        self.native.return_value = dict(status="requires_final")
        self.assertEqual(mac_bridge.computer_step(None, "call", self.request)["status"], "requires_final")

    def test_bridge_forwards_url_navigation_only_to_direct_stream_hosts(self):
        self.request.update(stream_action="navigate", text="url https://example.org")
        self.assertEqual(mac_bridge.computer_step(None, "call", self.request)["status"], "working")
        forwarded = self.native.call_args.kwargs
        self.assertEqual(forwarded["stream_action"], "navigate")
        self.assertEqual(forwarded["text"], "url https://example.org")
        self.assertEqual(forwarded["frame"], self.request["frame"])

        self.native.reset_mock()
        multiline = dict(self.request, text="url https://example.org\npress return")
        self.assertEqual(mac_bridge.computer_step(None, "call", multiline)["status"], "stale")
        self.native.assert_not_called()

        self.supported = False
        self.assertEqual(mac_bridge.computer_step(None, "call", self.request)["status"], "stale")
        self.native.assert_not_called()


@unittest.skipUnless(test_dive, PIPECAT_MISSING)
class StreamActionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = test_dive.DiveTests()
        self.fixture.addAsyncCleanup = self.addAsyncCleanup
        self.fixture.enterContext = self.enterContext
        self.fixture.setUp()

    async def asyncSetUp(self):
        await self.fixture.start_worker()

    async def stream(self, text, *, choice="START", action="computer", turn=1, window=1,
                     final=False, **fields):
        self.fixture.intent.decide.return_value = choice, .99
        self.fixture.model.return_value = {
            "content": json.dumps(dict(action=action, **fields), ensure_ascii=False),
        }
        self.fixture.feed(text, turn=turn, window=window, final=final)
        if self.fixture.intent.worker:
            await self.fixture.intent.worker
        await asyncio.sleep(0)

    def commands(self):
        return [request["command"] for request in self.fixture.requests if request["command"] != "poll"]

    async def test_first_partial_navigate_starts_before_final_or_eos(self):
        await self.stream("打开日历", goal="打开日历", stream="navigate")
        await self.fixture.wait_for(["start"])
        self.assertEqual(self.fixture.requests[0]["text"], "打开日历")

    async def test_same_partial_and_final_reuse_one_start(self):
        await self.stream("打开日历", goal="打开日历", stream="navigate")
        await self.fixture.wait_for(["start"])
        await self.stream("打开日历", window=2, final=True, goal="打开日历", stream="navigate")
        self.assertEqual(self.commands().count("start"), 1)

    async def test_punctuation_only_final_cannot_replay_a_completed_prefix(self):
        d = self.fixture
        self.desktop(dict(status="finished"))
        await self.stream("展开详情", goal="展开详情", stream="navigate")
        await d.tasks.goal.worker
        await self.stream("展开详情。", window=2, final=True, goal="显示详细信息", stream="navigate")
        self.assertEqual(self.commands(), ["start"])
        self.assertIsNone(d.tasks.goal.provisional)

    async def test_wait_or_chat_with_navigation_metadata_does_not_start_early(self):
        for choice in ("WAIT", "CHAT"):
            with self.subTest(choice=choice):
                await self.stream("打开日历", choice="START", action="clarify" if choice == "WAIT" else "ignore",
                                  missing="target", goal="打开日历", stream="navigate")
                self.assertNotIn("start", self.commands())
                await self.fixture.tasks.close()
                self.fixture.setUp()
                await self.fixture.start_worker()

    async def test_rejected_stream_grant_does_not_start(self):
        self.fixture.direct = False
        await self.stream("打开日历", goal="打开日历", stream="navigate")
        self.assertEqual(self.fixture.requests, [])

    async def test_explicit_cancel_interrupts_the_running_partial_action(self):
        await self.stream("打开日历", goal="打开日历", stream="navigate")
        await self.fixture.wait_for(["start"])
        await self.fixture.say("停止", "CANCEL", "pause", 2)
        await self.fixture.wait_for(["start", "interrupt"])

    async def test_partial_append_steers_the_same_running_goal(self):
        await self.stream("打开日历", goal="打开日历", stream="navigate")
        await self.fixture.wait_for(["start"])
        await self.stream("再切到周视图", choice="APPEND", window=2,
                          goal="在日历中切换到周视图", stream="navigate")
        await self.fixture.wait_for(["start", "steer"])
        self.assertEqual(self.commands().count("start"), 1)

    async def test_partial_correction_steers_to_the_replacement_goal(self):
        await self.stream("打开日历", goal="打开日历", stream="navigate")
        await self.fixture.wait_for(["start"])
        await self.stream("换成备忘录", choice="STEER", action="steer", window=2,
                          goal="打开备忘录", stream="navigate")
        await self.fixture.wait_for(["start", "steer"])
        self.assertEqual(self.commands().count("start"), 1)

    async def test_sensitive_delivery_never_starts_from_a_partial(self):
        await self.stream(
            "给小林发消息说今天完成联调",
            goal="给小林发送消息：今天完成联调",
            stream="navigate",
            delivery=dict(deliver=True, recipient="小林", message="今天完成联调"),
        )
        self.assertNotIn("start", self.commands())

    async def test_edit_stream_requires_literal_text(self):
        await self.stream(
            "在当前文档输入今天完成联调",
            goal="在当前文档写入已确认正文",
            stream="edit",
            literal="今天完成联调",
        )
        await self.fixture.wait_for(["start"])

        await self.fixture.tasks.close()
        self.fixture.setUp()
        await self.fixture.start_worker()
        await self.stream("把这句话写进去", goal="在当前文档写入已确认正文", stream="edit")
        self.assertNotIn("start", self.commands())

    async def test_unspoken_literal_is_not_an_edit(self):
        await self.stream("把这句话写进去", goal="在当前文档写入已确认正文", stream="edit", literal="今天完成联调")
        self.assertFalse(self.commands())

    async def test_plain_scroll_can_execute_without_stream_field(self):
        await self.stream("往下翻", action="down", goal="往下翻", count=1)
        await self.fixture.wait_for(["start"])

    def desktop(self, *frames):
        fixture = self.fixture
        queued = iter(frames)
        base = fixture.calls.mac.side_effect

        def exchange(path, request):
            if path == "/desktop/computer" and request["command"] in ("start", "step", "steer"):
                fixture.requests.append(request.copy())
                return next(queued, dict(status="working"))
            return base(path, request)

        fixture.calls.mac.side_effect = exchange

    @staticmethod
    def frame(token, role="AXButton", focus="other"):
        field = dict(n=1, role=role, title="展开", x=10, y=10, w=100, h=60)
        return dict(status="decide", frame=token, jpeg="test", context="view", focus=focus,
                    ax=dict(table=token, frame_seq=1, frame=[1000, 1000], elements=[field],
                            focused=1 if focus != "other" else 0))

    async def test_real_worker_sends_bound_step_before_final_and_eos(self):
        d = self.fixture
        await d.start_worker()
        self.desktop(self.frame("f"))
        d.model.return_value = dict(content=json.dumps(dict(action="computer", goal="展开详情", stream="navigate")))
        await d.pipe.handle(dict(event="audio.start", seq=1, sample_rate=16000, channels=1,
                                 samples=160, unix_ms=1800000000000, timestamp=0))
        await d.pipe.handle(dict(event="speech.start", seq=2, turn_id=1, speech_epoch=1))
        data = dict(turn_id=1, speech_epoch=1, window_id=1, asr_final=False, alignment_valid=True,
                    speech_start_ms=0, window_start_ms=0, window_end_ms=500, sentence_text="展开详情",
                    audio_timestamp_basis="audio_frame_timestamp", trigger="partial")
        with patch.object(computer_agent, "commands", return_value="click 60,40"):
            await d.pipe.handle(dict(event="aligned_periodic_asr_result", seq=3, result=data))
            await d.wait_for(["start", "step"])
            self.assertEqual((d.requests[1]["stream_action"], d.requests[1]["element"]), ("click", 1))
            self.assertEqual(d.pipe.entries, [])
            await d.pipe.handle(dict(event="aligned_periodic_asr_result", seq=4,
                                     result=dict(data, asr_final=True, window_id=2)))
            await d.pipe.handle(dict(event="speech.end_confirmed", seq=5, turn_id=1, speech_epoch=1, timestamp=500))
            await d.intent.worker
            self.assertEqual(self.commands(), ["start", "step"])
            self.assertEqual(d.model.call_count, 1)
            self.assertIsNone(d.tasks.goal.provisional)

    async def test_early_asr_final_does_not_have_to_wait_for_eos(self):
        d = self.fixture
        await d.start_worker()
        self.desktop(self.frame("f"))
        d.model.return_value = dict(content='{"action":"down","count":1}')
        await d.pipe.handle(dict(event="audio.start", seq=1, sample_rate=16000, channels=1,
                                 samples=160, unix_ms=1800000000000, timestamp=0))
        await d.pipe.handle(dict(event="speech.start", seq=2, turn_id=1, speech_epoch=1))
        data = dict(turn_id=1, speech_epoch=1, window_id=1, asr_final=True, alignment_valid=True,
                    speech_start_ms=0, window_start_ms=0, window_end_ms=500, sentence_text="往下翻",
                    audio_timestamp_basis="audio_frame_timestamp", trigger="final")
        with patch.object(computer_agent, "commands", return_value="scroll 450,400 down 3"):
            await d.pipe.handle(dict(event="aligned_periodic_asr_result", seq=3, result=data))
            await d.wait_for(["start", "step"])
            self.assertEqual(d.requests[1]["stream_action"], "scroll")
            self.assertFalse(d.pipe.turn.committed)

    async def test_search_types_source_then_returns_only_in_search(self):
        d = self.fixture
        self.desktop(self.frame("f1", "AXSearchField", "search"),
                     dict(self.frame("f2", "AXSearchField", "search"), element_method="ax_insert"))
        with patch.object(computer_agent, "commands", side_effect=["type 天气", "press return"]):
            await self.stream("搜索天气", goal="搜索天气", stream="navigate", literal="天气")
            await d.wait_for(["start", "step", "step"])
        self.assertEqual([req["stream_action"] for req in d.requests if req["command"] == "step"], ["type", "search"])

    async def test_verified_prefix_advances_directly_to_named_site_on_the_next_window(self):
        d = self.fixture
        self.desktop(self.frame("desktop"), dict(self.frame("app"), browser=True),
                     dict(status="finished"), dict(self.frame("new"), browser=True),
                     dict(status="working"))

        def verify(_http, _event, task, _timeout):
            task["verified"] = True
            return "done 应用已在前台"

        with patch.object(computer_agent, "commands", side_effect=verify) as visual:
            await self.stream("打开 Safari", goal="打开 Safari", stream="navigate", open_app="Safari")
            await asyncio.wait_for(d.tasks.goal.worker, 2)
            self.assertEqual(d.tasks.goal.state, "verified")
            await self.stream("打开 Safari，然后打开示例 站", window=2, goal="打开示例站",
                              stream="navigate", open_app="Safari", target="示例站", open_url="https://example.org")
            await d.wait_for(["start", "step", "step", "start", "step"])
            self.assertEqual(visual.call_count, 1)
        self.assertEqual([(r["text"], r["frame"]) for r in d.requests if r.get("stream_action") in ("open", "navigate")],
                         [("open Safari", "desktop"), ("url https://example.org", "new")])

    async def test_site_hint_needs_spoken_target_and_fresh_browser_evidence(self):
        from realtime.dive import named_site
        choice = dict(target="文档站", goal="打开文档站", open_url="https://docs.example.org")
        self.assertIsNone(named_site("打开浏览器", choice))
        self.assertIsNone(named_site("打开文档站", dict(choice, goal="打开浏览器")))
        self.assertIsNone(named_site("打开文档站", dict(choice, open_url="https://docs.example.org/?q=draft")))
        self.assertIsNone(named_site("打开文档站", dict(choice, open_app="文档站")))
        self.assertIsNone(named_site("打开 example.org", dict(choice, target="example.org", goal="打开 example.org",
                                                           open_url="https://example.org.other.net")))
        self.desktop(dict(self.frame("app"), browser=False), dict(status="working"))
        with patch.object(computer_agent, "commands", return_value="wait 100"):
            await self.stream("打开文档站", stream="navigate", **choice)
            await self.fixture.wait_for(["start", "step"])
        self.assertEqual(self.fixture.requests[1]["text"], "wait 100")

    async def test_exact_edit_reaches_mac_without_requiring_final(self):
        d = self.fixture
        self.desktop(self.frame("f", "AXTextArea", "text_area"))
        with patch.object(computer_agent, "commands", return_value="type 今天完成联调"):
            await self.stream("输入今天完成联调", goal="输入今天完成联调", stream="edit", literal="今天完成联调")
            await d.wait_for(["start", "step"])
            self.assertEqual(d.requests[1]["stream_action"], "type")

    async def test_truncated_view_uses_current_focus_for_streamed_input(self):
        d = self.fixture
        frame = self.frame("partial", "AXTextArea", "text_area")
        frame["ax"].update(truncated=True, fields_complete=False)
        self.desktop(frame)
        with patch.object(computer_agent, "commands", return_value="type 记录草稿"):
            await self.stream("输入记录草稿", goal="输入记录草稿", stream="edit", literal="记录草稿")
            await d.wait_for(["start", "step"])
        step = d.requests[1]
        self.assertEqual((step["frame"], step["element"], step["stream_action"]), ("partial", 1, "type"))

    async def test_stream_cannot_smuggle_submission_and_stop_wins(self):
        d = self.fixture
        self.desktop(self.frame("f", "AXTextArea", "text_area"))
        with patch.object(computer_agent, "commands", return_value="press return") as command:
            await self.stream("看看详情", goal="查看详情", stream="navigate")
            await d.wait_for(["start"])
            async with asyncio.timeout(1):
                while not command.called:
                    await asyncio.sleep(.01)
            await d.say("停一下", "CANCEL", "pause", 2)
            await d.wait_for(["start", "interrupt"])

    async def test_old_host_and_missing_policy_keep_final_path(self):
        base = self.fixture.mac
        self.fixture.calls.mac.side_effect = lambda path, body: (
            dict(direct=True, revision="grant-A") if path == "/desktop/status" else base(path, body))
        await self.stream("展开详情", goal="展开详情", stream="navigate")
        self.assertFalse(self.commands())
        await self.stream("展开详情", window=2, final=True, goal="展开详情", stream="navigate")
        await self.fixture.wait_for(["start"])

    async def test_new_utterance_can_correct_an_unconfirmed_prefix(self):
        d = self.fixture
        await self.stream("打开日历", goal="打开日历", stream="navigate")
        await d.wait_for(["start"])
        old = d.tasks.goal
        await self.stream("换成文稿", turn=2, choice="STEER", action="steer",
                          goal="打开文稿", stream="navigate")
        await d.wait_for(["start", "interrupt", "start"])
        self.assertNotEqual(d.tasks.goal.id, old.id)

    async def test_partial_grant_rotation_stops_instead_of_reissuing_at_final(self):
        d = self.fixture
        await self.stream("打开日历", goal="打开日历", stream="navigate")
        await d.wait_for(["start"])
        d.revision = "grant-B"
        await self.stream("打开日历", window=2, final=True, goal="打开日历", stream="navigate")
        await d.wait_for(["start", "interrupt"])

    async def test_native_refusal_discards_stale_command_on_confirmation(self):
        d = self.fixture
        self.desktop(self.frame("old"), dict(status="requires_final"), self.frame("new"))
        with patch.object(computer_agent, "commands", side_effect=["click 60,40", "wait 100"]):
            await self.stream("展开详情", goal="展开详情", stream="navigate")
            await d.wait_for(["start", "step"])
            await self.stream("展开详情", window=2, final=True, goal="展开详情", stream="navigate")
            await d.wait_for(["start", "step", "steer", "step"])
        steps = [r for r in d.requests if r["command"] == "step"]
        self.assertEqual([(s["frame"], s["text"]) for s in steps], [("old", "click 60,40"), ("new", "wait 100")])

    async def test_unknown_outcome_after_edit_only_polls_and_never_retypes(self):
        d = self.fixture
        base = d.calls.mac.side_effect
        def exchange(path, request):
            if path == "/desktop/status":
                return base(path, request)
            d.requests.append(request.copy())
            if request["command"] == "start":
                return self.frame("f1", "AXTextArea", "text_area")
            if request["command"] == "step":
                raise ConnectionResetError()
            if request["command"] == "poll":
                return self.frame("f2", "AXTextArea", "text_area")
            return dict(status="cancelled")
        d.calls.mac.side_effect = exchange
        with patch.object(computer_agent, "commands", return_value="type 今天完成联调"):
            await self.stream("输入今天完成联调", goal="输入今天完成联调", stream="edit", literal="今天完成联调")
            await d.tasks.goal.worker
        self.assertEqual([r["command"] for r in d.requests], ["start", "step", "poll", "interrupt"])


if __name__ == "__main__":
    unittest.main()
