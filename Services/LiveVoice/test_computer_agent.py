import json
import unittest
import uuid
from unittest.mock import Mock, patch

import computer_agent
import desktop_loop
import mac_bridge


class ComputerAgentTests(unittest.TestCase):
    def setUp(self):
        self.call = str(uuid.uuid4())
        self.turn = desktop_loop.Turn(str(uuid.uuid4()), revision=str(uuid.uuid4()), goal="打开计算器", computer=True)
        self.calls = Mock()

    @patch("mac_bridge.window_request")
    @patch("mac_bridge.window_access")
    def test_browse_grant_cannot_execute_computer_steps(self, access, request):
        access.return_value = ("shared", self.turn.revision)
        body = dict(goal=self.turn.operation, revision=self.turn.revision, command="start", text="任务")
        self.assertEqual(mac_bridge.computer_step(None, self.call, body), {"status": "private"})
        request.assert_not_called()

    @patch("computer_agent.model")
    def test_only_computer_tool_calls_and_no_shell_syntax(self, model):
        event = dict(jpeg="fixture", context="screen", system="OpenDive")
        model.return_value = {"content": "open Calculator"}
        with self.assertRaises(ValueError):
            computer_agent.commands(None, event, {}, 2)
        model.return_value = {"tool_calls": [{"function": {"name": "computer",
                               "arguments": json.dumps({"commands": 'open -a "Calculator"'})}}]}
        self.assertEqual(computer_agent.commands(None, event, {}, 2), "open Calculator")
        for commands in [["open Calculator"], '["open Calculator"]']:
            model.return_value["tool_calls"][0]["function"]["arguments"] = json.dumps({"commands": commands})
            self.assertEqual(computer_agent.commands(None, event, {}, 2), "open Calculator")

    @patch("computer_agent.time.sleep")
    @patch("computer_agent.commands", return_value="click 510,510")
    def test_wait_for_phone_without_replaying(self, decide, sleep):
        self.calls.mac.side_effect = [{"status": "decide", "frame": "f1"}, {"status": "review"},
                                      {"status": "review"}, {"status": "finished", "answer": "已核实"}]
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual(spoken, ["好，我来操作。", "请在手机上确认这一步。", "已核实"])
        payloads = [c.args[1] for c in self.calls.mac.call_args_list]
        self.assertEqual([p["command"] for p in payloads], ["start", "step", "poll", "poll"])
        self.assertEqual(payloads[1]["frame"], "f1")
        self.assertNotIn("click", str(self.calls.journal.return_value.mock_calls))

    @patch("computer_agent.model")
    def test_verification_cannot_replay_actions(self, model):
        event = dict(jpeg="fixture", context="Before finishing, look carefully at this new screenshot", system="test")
        model.return_value = {"content": json.dumps({"verified": True, "answer": "已打开\nopen Calculator"})}
        answer = computer_agent.commands(None, event, {}, 2)
        self.assertEqual(answer, "done 已打开 open Calculator")
        self.assertNotIn("tools", model.call_args.kwargs)
        model.return_value = {"content": '{"verified":false}'}
        self.assertIn("没有足够依据", computer_agent.commands(None, event, {}, 2))

    def test_disconnected_stream_cancels_task(self):
        self.calls.mac.return_value = {"status": "working"}
        stream = computer_agent.run(self.calls, None, self.call, self.turn, {}, "start")
        next(stream)
        stream.close()
        path, body = self.calls.mac.call_args.args
        self.assertEqual((path, body["command"]), ("/desktop/computer", "cancel"))

    @patch("computer_agent.commands")
    def test_superseded_model_reply_cannot_execute(self, decide):
        def interrupt(*args):
            desktop_loop.cancel(self.calls, self.call, self.turn)
            return "type stale"
        decide.side_effect = interrupt
        self.calls.mac.return_value = {"status": "decide", "frame": "f1"}
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list], ["start", "interrupt"])
