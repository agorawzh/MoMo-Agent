import json
import unittest
import uuid
from unittest.mock import Mock, patch
from io import BytesIO

import callback
import computer_agent
import desktop_loop
import mac_bridge


class ComputerAgentTests(unittest.TestCase):
    def setUp(self):
        self.call = str(uuid.uuid4())
        self.turn = desktop_loop.Turn(str(uuid.uuid4()), revision=str(uuid.uuid4()), goal="打开计算器", computer=True)
        self.calls = Mock()

    def route_mail(self, granted):
        calls = self.calls
        calls.authorize_callback.return_value = self.call
        calls.event_for_call.return_value = {"title": "来电测试"}
        calls.browsing = desktop_loop.BrowseTurns()
        calls.db.return_value.execute.return_value.fetchone.return_value = None
        calls.mac.side_effect = [
            {"sources": [], "window_revision": "scope", "computer_control": granted},
            {"status": "review"}, {"status": "stopped", "answer": "已取消任务。"},
        ]
        handler = Mock()
        handler.server.calls = calls
        handler.path = "/v1/chat/completions"
        content = json.dumps({"stream": True, "turn_id": 7, "messages": [
            {"role": "user", "content": "帮我打开我的 Outlook。"},
            {"role": "assistant", "content": "好，我来操作。"},
            {"role": "user", "content": "我需要你给测试联系人发送一封邮件，说周五见。"},
        ]}).encode()
        handler.headers = {"Content-Length": str(len(content)), "Authorization": "Bearer fixture"}
        handler.rfile = BytesIO(content)
        handler.wfile = BytesIO()
        handler.voice_delta.side_effect = lambda **kw: callback.Handler.voice_delta(handler, **kw)
        goal = "使用 Outlook 给测试联系人发邮件，说周五见"
        with patch("review_tool.model", return_value={"content": json.dumps({"action": "computer", "goal": goal})}) as model:
            callback.Handler.do_POST(handler)
            model.assert_called_once()
            payload = json.loads(model.call_args.args[1][-1]["content"])
            self.assertIn("Outlook", payload["history"][0]["content"])
            self.assertEqual(payload["memory"]["incoming_call_event"]["title"], "来电测试")
            self.assertEqual(payload["tools"]["computer"], granted)
        return "".join(json.loads(line[6:])["choices"][0]["delta"].get("content", "")
                       for line in handler.wfile.getvalue().splitlines() if line.startswith(b"data: {"))

    @patch("computer_agent.time.sleep")
    def test_outlook_follow_up_only_prompts_after_mac_receipt(self, sleep):
        spoken = self.route_mail(True)
        self.assertEqual(spoken.count("请在手机上确认"), 1)
        self.assertIn("已取消", spoken)
        requests = [entry.args for entry in self.calls.mac.call_args_list]
        self.assertEqual([path for path, _ in requests], ["/context", "/desktop/computer", "/desktop/computer"])
        self.assertEqual(requests[1][1]["command"], "start")
        self.assertEqual(requests[1][1]["text"], "任务：使用 Outlook 给测试联系人发邮件，说周五见\n本轮原话：我需要你给测试联系人发送一封邮件，说周五见。")
        self.assertEqual(requests[2][1]["command"], "poll")

    def test_expired_grant_cannot_announce_confirmation(self):
        spoken = self.route_mail(False)
        self.assertIn("允许跨应用操作", spoken)
        self.assertNotIn("请在手机上确认", spoken)
        self.calls.mac.assert_called_once()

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
        self.calls.mac.side_effect = [{"status": "review"}, {"status": "review"},
                                      {"status": "decide", "frame": "f1"}, {"status": "decide", "frame": "f2"},
                                      {"status": "finished", "answer": "已核实"}]
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual(spoken, ["请在手机上确认一下任务。", "好，我来操作。", "已核实"])
        payloads = [c.args[1] for c in self.calls.mac.call_args_list]
        self.assertEqual([p["command"] for p in payloads], ["start", "poll", "poll", "step", "step"])
        self.assertEqual(payloads[0]["text"], "打开计算器")
        self.assertEqual([p["frame"] for p in payloads[3:]], ["f1", "f2"])
        self.assertNotIn("click", str(self.calls.journal.return_value.mock_calls))

    @patch("computer_agent.time.sleep")
    @patch("computer_agent.commands")
    def test_corrected_task_is_shown_before_decision_and_decline_stops_it(self, decide, sleep):
        self.turn.goal = "只保存草稿"
        self.calls.mac.side_effect = [{"status": "review"}, {"status": "stopped", "answer": "已取消这个任务。"}]
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual(spoken, ["请在手机上确认一下任务。", "已取消这个任务。"])
        self.assertEqual(self.calls.mac.call_args_list[0].args[1]["text"], "只保存草稿")
        decide.assert_not_called()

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

    @patch("computer_agent.model")
    def test_search_advances_only_on_safari_receipts_and_verifies_loading(self, model):
        task = {"search_query": "今天的新闻"}
        event = dict(jpeg="fixture", context="Task: 搜索\nFrontmost app: Finder.", system="OpenDive")
        for command in ("open Safari", "press cmd+t", "wait 450", "press cmd+l", "type 今天的新闻",
                        "press return", "wait 3000", "wait 2500"):
            self.assertEqual(computer_agent.commands(None, event, task, 2), command)
            event["context"] = "✓ " + command + "\nFrontmost app: Safari浏览器.\nEarlier commands may already have taken effect."
        self.assertTrue(computer_agent.commands(None, event, task, 2).startswith("done "))
        model.assert_not_called()
        for receipt in ("✓ press cmd+l\nFrontmost app: Mail.", "✗ press cmd+l\nFrontmost app: Safari."):
            with self.assertRaises(ValueError):
                computer_agent.commands(None, dict(event, context=receipt), task, 2)
        event["context"] = "Before finishing, look carefully at this new screenshot"
        model.return_value = {"content": '{"state":"loading"}'}
        self.assertIn("加载", computer_agent.commands(None, event, task, 2))
        model.return_value = {"content": '{"state":"results"}'}
        self.assertIn("已显示", computer_agent.commands(None, event, task, 2))

    @patch("computer_agent.model")
    def test_malformed_calls_retry_same_frame_once_before_any_execution(self, model):
        tool = {"function": {"name": "computer", "arguments": {"commands": "press cmd+n"}}}
        model.side_effect = [{"tool_calls": [tool, tool]}, {"tool_calls": [tool]}]
        event = dict(jpeg="fixture", context="screen", system="OpenDive")
        self.assertEqual(computer_agent.commands(None, event, {}, 5), "press cmd+n")
        self.assertEqual(model.call_count, 2)
        self.assertFalse(model.call_args.kwargs["parallel_tool_calls"])

    @patch("computer_agent.commands", side_effect=ValueError("bad tool response"))
    def test_failed_model_turn_interrupts_only_current_task(self, decide):
        self.calls.mac.return_value = {"status": "decide", "frame": "fixture"}
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertIn("没能核实", spoken[-1])
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list], ["start", "interrupt"])

    @patch("computer_agent.commands")
    def test_superseded_model_reply_cannot_execute(self, decide):
        def interrupt(*args):
            desktop_loop.cancel(self.calls, self.call, self.turn)
            return "type stale"
        decide.side_effect = interrupt
        self.calls.mac.return_value = {"status": "decide", "frame": "f1"}
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list], ["start", "interrupt"])
