"""No network, private desktop, live AX or external model is required."""
import base64
from io import BytesIO
import json
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
import uuid

from PIL import Image

import computer_agent as agent
from desktop_loop import Turn
import mac_bridge
from sessions import Calls
import vision_cache


def frame(token="ABCDEF01", n=1):
    elements = [dict(n=i+1, role="AXButton", title="private label", id="private id",
                     help="private help", value="private value", x=i*10, y=40, w=35, h=20)
                for i in range(n)]
    return dict(status="ok", frame=token, focus="other", ax=dict(
        table=token, frame_seq=1, frame=[1000, 1000], focused=1, elements=elements))


def image():
    out = BytesIO()
    Image.new("RGB", (1440, 900), "white").save(out, "JPEG")
    return base64.b64encode(out.getvalue()).decode()


def ok():
    return {"tool_calls": [{"function": {"name": "computer", "arguments": {"commands": "done test"}}}]}


class VisualTests(unittest.TestCase):
    @patch("computer_agent.model")
    def test_schema_prefix_and_retry_still_use_single_command_parser(self, model):
        requests = []
        def capture(http, messages, **options):
            requests.append((messages[0]["content"], options))
            return {"content": '{"commands":"click 12,34"}'}
        model.side_effect = capture
        agent.warm_image(None, "sys", "image", "ref", schema=True)
        event = dict(jpeg="image", image_uuid="ref", system="sys", context="screen", _command_schema=True)
        self.assertEqual(agent.commands(None, event, dict(goal="test"), 5), "click 12,34")
        self.assertEqual(requests[0][0], requests[1][0])
        self.assertEqual(requests[0][1]["response_format"], requests[1][1]["response_format"])
        self.assertNotIn("tools", requests[1][1])
        for invalid in ('{"commands":"type one\\npress return"}', '{"commands":["type x"]}',
                        '{"commands":"press return","extra":"x"}', 'null'):
            with self.assertRaises(ValueError):
                agent.schema_commands({"content": invalid}, "")
        model.reset_mock()
        model.side_effect = [dict(content="{}"), ok()]
        self.assertEqual(agent.commands(None, event, dict(goal="test"), 5), "done test")
        self.assertEqual(model.call_count, 2)
        self.assertIn("tools", model.call_args.kwargs)

    @patch("computer_agent.model")
    def test_live_pair_requires_dive_and_a_changed_linked_frame(self, model):
        for dive, enabled, changed, linked in [(False, True, True, True), (True, False, True, True),
                                                (True, True, False, True), (True, True, True, False),
                                                (True, True, True, True)]:
            with self.subTest(dive=dive, enabled=enabled, changed=changed, linked=linked):
                calls = Mock(visual_pair_prefix=enabled)
                turn = Turn(str(uuid.uuid4()), revision=str(uuid.uuid4()), goal="查看下一页",
                            computer=True, live=True, operations_only=dive)
                turn.ready.set()
                first = dict(status="decide", frame="a", jpeg="old", system="test",
                             context="screen", focus="other")
                second = dict(first, frame="b", jpeg="new" if changed else "old",
                              previous_frame="a" if linked else "another",
                              dispatched=True, line_outcomes=["dispatched"])
                calls.mac.side_effect = [first, second, dict(status="finished", answer="ok")]
                click = ok()
                click["tool_calls"][0]["function"]["arguments"]["commands"] = "click 100,200"
                model.reset_mock()
                model.side_effect = [click, ok()]
                list(agent.run(calls, None, str(uuid.uuid4()), turn, {}, "start"))
                before, after = [c.args[1][-1]["content"] for c in model.call_args_list]
                paired = changed and linked
                self.assertEqual(sum(p["type"] == "image_url" for p in after), 1 + paired)
                optimized = dive and enabled and paired
                self.assertEqual("仅以第二张图判断" in after[-1]["text"], optimized)
                if paired:
                    self.assertEqual(after[0]["type"] == "image_url", optimized)
                    self.assertEqual(after[0 if optimized else 1]["uuid"], before[0]["uuid"])
                self.assertEqual(calls.mac.call_count, 3)

    def test_geometry_is_frame_bound_and_has_no_strings_from_controls(self):
        event = frame()
        prefix = vision_cache.ax_prefix(event)
        self.assertTrue(prefix)
        self.assertNotIn("private", prefix)
        self.assertNotIn("ABCDEF01", prefix)
        self.assertEqual(vision_cache.ax_prefix(frame("new-token")), prefix)
        for variant in (dict(event, frame="stale"), dict(event, focus="secure"),
                        dict(event, ax={"frame": []}), dict(event, ax=None)):
            self.assertFalse(vision_cache.ax_prefix(variant))
        self.assertNotEqual(vision_cache.ax_prefix(dict(event, has_selection=True)), prefix)
        event["ax"]["elements"][0]["layer"] = "menu"
        self.assertFalse(vision_cache.ax_prefix(event))

    def test_token_gate_requires_an_additional_complete_block(self):
        http = Mock()
        text = "控件" * 400
        for count, expected in [(700, False), (950, False), (960, True), (True, False)]:
            http.open.return_value = BytesIO(json.dumps({"count": count}).encode())
            self.assertEqual(vision_cache.adds_block(http, text, 3305, 2112), expected)
        http.open.side_effect = TimeoutError
        self.assertFalse(vision_cache.adds_block(http, text, 3305, 2112))
        self.assertFalse(vision_cache.adds_block(http, text, 3305, 0))

    def test_metrics_use_only_numeric_usage_and_do_not_log_content(self):
        http, journal = Mock(), Mock()
        response = {"choices": [{"message": ok()}], "usage": {"prompt_tokens": 3000,
            "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 2112, "value": "private"}}}
        http.open.return_value = BytesIO(json.dumps(response).encode())
        usage = agent.warm_image(http, "private", "private", "private", journal=journal)
        self.assertEqual(usage, dict(prompt_tokens=3000, cached_tokens=2112, completion_tokens=1))
        self.assertNotIn("usage_out", json.loads(http.open.call_args.args[0].data))
        self.assertNotIn("private", str(journal.event.call_args))
        self.assertEqual(journal.event.call_args.kwargs["phase"], "warm")
        http.open.return_value = BytesIO(json.dumps({"choices": [{"message": ok()}]}).encode())
        self.assertEqual(agent.warm_image(http, "private", "private", "private", journal=journal), {})
        self.assertNotIn("cached_tokens", journal.event.call_args.kwargs)

    @patch("computer_agent.model")
    def test_pair_reuses_previous_image_position_and_falls_back_in_order(self, model):
        miss = HTTPError("http://fixture", 400, "bad", {}, BytesIO(b"Cache miss for image at index 0"))
        model.side_effect = [miss, ok()]
        event = dict(jpeg="new", system="same", context="view", _pair_prefix=True,
                     previous=dict(jpeg="old", image_uuid="warm-id"))
        agent.commands(None, event, {"goal": "goal"}, 4)
        first, fallback = [call.args[1][1]["content"] for call in model.call_args_list]
        self.assertEqual(first[0]["uuid"], "warm-id")
        self.assertIn("图 2 是当前画面", first[1]["text"])
        self.assertIn("仅以第二张图判断", first[3]["text"])
        self.assertNotIn("仅以第二张图判断", fallback[-1]["text"])
        self.assertTrue(first[2]["image_url"]["url"].endswith(",new"))
        self.assertIn("操作前", fallback[0]["text"])
        self.assertEqual([p["image_url"]["url"].split(",")[1] for p in fallback if p["type"] == "image_url"],
                         ["old", "new"])
        self.assertNotIn("uuid", fallback[1])
        self.assertEqual(model.call_count, 2)

    @patch("computer_agent.model")
    def test_format_retry_reverts_to_full_live_table(self, model):
        event = dict(frame(), jpeg="jpeg", image_uuid="warm", system="test", context="view")
        event["_ax_prefix"] = vision_cache.ax_prefix(event)
        contents = []
        def capture(http, request, **options):
            contents.append(request[1]["content"][-1]["text"])
            return {} if len(contents) == 1 else ok()
        model.side_effect = capture
        self.assertEqual(agent.commands(None, event, {"goal": "test"}, 3), "done test")
        first, retry = contents
        self.assertTrue(first.startswith(event["_ax_prefix"]))
        self.assertNotIn(event["_ax_prefix"], retry)
        self.assertTrue(retry.endswith(agent.control_suffix(event)))

    @patch("computer_agent.model")
    def test_warm_never_contains_dynamic_goal_or_label(self, model):
        model.return_value = ok()
        event = dict(frame(), jpeg="jpeg", image_uuid="warm", system="test", context="view")
        prefix = event["_ax_prefix"] = vision_cache.ax_prefix(event)
        agent.warm_image(None, "test", "jpeg", "warm", ax_prefix=prefix)
        agent.commands(None, event, {"goal": "dynamic goal"}, 2)
        warm, formal = [call.args[1][1]["content"][-1]["text"] for call in model.call_args_list]
        self.assertTrue(warm.startswith(prefix) and formal.startswith(prefix))
        self.assertNotIn("private", warm)
        self.assertNotIn("dynamic goal", warm)
        self.assertIn("private label", formal)
        self.assertIn("dynamic goal", formal)
        self.assertNotIn("private value", formal)

    @patch("mac_bridge.window_access")
    @patch("mac_bridge.window_request")
    def test_geometry_needs_authorization_and_a_current_token(self, request, access):
        def granted(data, call, scope):
            scope["live_steering"] = True
            return "shared", "r"
        access.side_effect = granted
        with patch("mac_bridge.window_status", return_value="changed"):
            self.assertEqual(mac_bridge.preobserve(None, "c", {"revision":"r", "ax_for":"ABCDEF01"}),
                             {"status":"private"})
            request.assert_called_once_with(None, "c", "preobserve_ax", revision="r", observation="ABCDEF01")
            self.assertEqual(mac_bridge.preobserve(None, "c", {"revision":"r", "ax_for":"bad"}),
                             {"status":"stale"})
            self.assertEqual(request.call_count, 1)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.call = str(uuid.uuid4())
        self.calls = Calls(dict(AGORA_APP_ID="a"*32, AGORA_CUSTOMER_ID="a", AGORA_CUSTOMER_SECRET="b"), temp.name)
        self.assertFalse(self.calls.visual_pair_prefix)
        self.assertEqual(self.calls.ax_block, 0)
        self.calls.ax_block = 2112
        self.calls._mac_request = Mock(return_value=frame(n=64))
        self.calls.image_calibration = ("sys", (1440, 900), 3305)
        self.entry = dict(ticket=object(), revision="r", jpeg=image(), system="sys",
                          observation="ABCDEF01", ax_geometry=True, digest="match", at=time.monotonic())
        self.calls.prepared[self.call] = self.entry

    def warm(self):
        self.assertTrue(self.calls.warming.acquire(False))
        with patch("vision_cache.adds_block", return_value=True), patch("sessions.warm_image", return_value={}):
            self.calls._warm_frame(self.call, self.entry, "sys")

    def claim(self, **changes):
        result = dict(frame("formal", 64), prepared=True, system="sys", known_jpeg="match", status="decide")
        result.update(changes)
        self.calls._mac_request.return_value = result
        return self.calls.mac("/desktop/computer", dict(command="start", id=self.call, revision="r"))

    def test_same_structure_new_binding_only_from_current_frame(self):
        self.warm()
        result = self.claim()
        self.assertTrue(result["_ax_prefix"])
        self.assertEqual(result["image_uuid"], self.entry["image_uuid"])
        self.assertEqual(result["ax"]["table"], "formal")
        self.assertNotIn("private", result["_ax_prefix"])

    def test_expired_token_or_timeout_cannot_publish_a_reference(self):
        self.calls._mac_request.return_value = frame("stale")
        with patch("vision_cache.adds_block") as gate, patch("sessions.warm_image") as warm:
            for failure in (None, TimeoutError()):
                self.calls._mac_request.side_effect = failure
                self.assertTrue(self.calls.warming.acquire(False))
                self.calls._warm_frame(self.call, self.entry, "sys")
                self.assertNotIn("image_uuid", self.entry)
            gate.assert_not_called()
            warm.assert_not_called()

    def test_no_geometry_support_or_missing_calibration_uses_legacy_warm(self):
        for enabled in (False, True):
            self.entry["ax_geometry"] = enabled
            self.calls.image_calibration = None
            self.warm()
            self.assertTrue(self.entry.pop("image_uuid"))
            self.assertNotIn("ax_prefix", self.entry)
            self.calls._mac_request.assert_not_called()

    def test_stale_focus_geometry_or_prompt_falls_back_to_pixels(self):
        self.warm()
        for changes in [dict(prepared=False), dict(system="different"), dict(focus="text_area"),
                        dict(ax=frame("formal", 63)["ax"]), dict(has_selection=True)]:
            self.calls.prepared[self.call] = self.entry
            result = self.claim(**changes)
            self.assertEqual(result["jpeg"], self.entry["jpeg"])
            self.assertNotIn("image_uuid", result)
            self.assertNotIn("_ax_prefix", result)

    def test_slow_lookup_cannot_block_or_repopulate_a_claimed_frame(self):
        waiting, release = threading.Event(), threading.Event()
        def exchange(path, body, **kwargs):
            if "ax_for" in body:
                waiting.set()
                release.wait(3)
                return frame(n=64)
            return dict(status="decide", known_jpeg="match")
        self.calls._mac_request.side_effect = exchange
        worker = threading.Thread(target=self.warm)
        worker.start()
        try:
            self.assertTrue(waiting.wait(1))
            self.assertNotIn("image_uuid", self.claim())
            self.assertTrue(worker.is_alive())
        finally:
            release.set()
            worker.join(3)
        self.assertNotIn(self.call, self.calls.prepared)
        self.assertNotIn("image_uuid", self.entry)
