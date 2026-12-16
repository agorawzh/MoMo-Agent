from unittest import TestCase
from unittest.mock import Mock, patch
import uuid

import desktop_loop
import mac_bridge


class BrowseTests(TestCase):
    def setUp(self):
        self.call = str(uuid.uuid4())
        self.turn = desktop_loop.Turn(str(uuid.uuid4()), revision="scope", goal="查部署要求")
        self.calls = Mock()
        self.steps = []

        def respond(path, body):
            self.assertEqual(path, "/desktop/browse")
            self.assertEqual(body["revision"], "scope")
            self.steps.append(body["command"])
            if body["command"] == "finish":
                return {"status": "finished"}
            return {"status": "ok", "frame": str(uuid.uuid4()), "jpeg": "fixture", "effect": "moved"}

        self.calls.mac.side_effect = respond

    def run_loop(self):
        return list(desktop_loop.run(self.calls, None, self.call, self.turn, {}))

    @patch("desktop_loop.decide")
    def test_second_frame_can_correct_a_premature_conclusion(self, decide):
        decide.side_effect = [{"action": "down"}, {"action": "done", "answer": "待核对"},
                              {"action": "find", "target": "内存"}, {"action": "done", "answer": "36"},
                              {"action": "done", "answer": "36 GB"}]
        self.assertEqual(self.run_loop()[-1], "36 GB")
        self.assertEqual(self.steps, ["start", "down", "verify", "find", "verify", "finish"])

    @patch("desktop_loop.decide")
    def test_late_response_cannot_move_after_pause(self, decide):
        def late(*args):
            self.turn.cancelled.set()
            return {"action": "down"}
        decide.side_effect = late
        self.run_loop()
        self.assertEqual(self.steps, ["start", "cancel"])

    @patch("desktop_loop.decide", return_value={"action": "down"})
    def test_limit_and_disconnect(self, decide):
        self.assertIn("上限", self.run_loop()[-1])
        self.assertEqual(self.steps.count("down"), 5)
        self.assertEqual(self.steps[-1], "cancel")

    def test_abandoned_stream_cancels_before_first_move(self):
        stream = desktop_loop.run(self.calls, None, self.call, self.turn, {})
        next(stream)
        stream.close()
        self.assertEqual(self.steps, ["start", "cancel"])

    def test_replay_and_supersession(self):
        turns = desktop_loop.BrowseTurns()
        first, _ = turns.enter(self.call, "one")
        self.assertEqual(turns.enter(self.call, "one"), (None, None))
        self.assertFalse(first.cancelled.is_set())
        second, previous = turns.enter(self.call, "two")
        self.assertIs(previous, first)
        self.assertTrue(first.cancelled.is_set())
        turns.close(self.call)
        self.assertTrue(second.cancelled.is_set())

    @patch("mac_bridge.window_status", return_value="scope")
    @patch("mac_bridge.window_request")
    def test_revision_and_command_boundary(self, request, status):
        body = {"goal": self.turn.operation, "command": "start", "revision": "old"}
        self.assertEqual(mac_bridge.browse_step(None, self.call, body)["status"], "private")
        for command in ("click", "shell", "press", "url", "type"):
            with self.assertRaises(ValueError):
                mac_bridge.browse_step(None, self.call, dict(body, revision="scope", command=command))
        request.assert_not_called()

    @patch("desktop_loop.model", return_value={"content": '{"action":"click","target":"send"}'})
    def test_reject_unavailable_model_action(self, model):
        self.assertIn("没能核实", self.run_loop()[-1])
        self.assertEqual(self.steps, ["start", "cancel"])
