import json
import threading
import unittest
import uuid
from unittest.mock import Mock, patch

import callback
import voice_decision
from desktop_loop import BrowseTurns, ContactCandidate


class VoiceDecisionTests(unittest.TestCase):
    def setUp(self):
        self.call = str(uuid.uuid4())
        self.calls = Mock()
        self.calls.db.return_value.execute.return_value.fetchone.return_value = None
        self.turns = BrowseTurns()
        self.model = self.enterContext(patch("review_tool.model"))

    def route(self, question, decision, offered=False, revision="scope", **grants):
        self.turn, _ = self.turns.enter(self.call, str(uuid.uuid4()))
        self.model.return_value = {"content": json.dumps(decision)}
        context = {"window_access": "shared", "window_revision": revision,
                   "computer_control": True, "sources": [{"text": "个人资料"}], **grants}
        messages = [{"role": "user", "content": question}]
        return callback.route_turn(self.calls, self.call, messages, context, self.turn, offered)

    def test_completed_application_and_clarification_survive_truncated_transcript(self):
        self.calls.mac.return_value = {"status": "finished", "answer": "Outlook 已打开"}
        result = self.route("打开 Outlook", {"action": "computer", "goal": "打开 Outlook"})
        self.assertEqual(list(result["chunks"]), ["Outlook 已打开"])
        self.assertIn("什么", self.route("给小陈发邮件", {"action": "clarify", "missing": "content"})["text"])
        result = self.route("就说周五见", {"action": "computer", "goal": "用 Outlook 给小陈发邮件说周五见"})
        payload = json.loads(self.model.call_args.args[1][-1]["content"])
        self.assertEqual([t["status"] for t in payload["tasks"]], ["finished", "clarify"])
        self.assertEqual(payload["tasks"][0]["answer"], "Outlook 已打开")
        self.assertIn("个人资料", str(payload["memory"]))
        self.assertNotIn("window_revision", payload["memory"])
        self.calls.mac.assert_called_once()
        list(result["chunks"])
        self.assertIn("本轮原话：就说周五见", self.calls.mac.call_args.args[1]["text"])
        self.turns.close(self.call)
        self.route("你好", {"action": "chat"})
        self.assertEqual(self.turn.history, [])

    def test_live_task_outlasts_reply_reader_and_accepts_native_steering(self):
        self.calls.browsing = self.turns
        deciding, release = threading.Event(), threading.Event()
        requests = []

        def mac(path, request):
            requests.append(request)
            if request["command"] == "start":
                return {"status": "decide", "frame": "old"}
            return {"status": "finished", "answer": "完成"}

        def late(*args):
            deciding.set()
            release.wait(4)
            return "type stale"

        self.calls.mac.side_effect = mac
        with patch("computer_agent.commands", side_effect=late):
            result = self.route("查新闻", {"action": "computer", "goal": "查新闻"}, live_steering=True)
            original = self.turn
            self.assertTrue(deciding.wait(2))
            self.assertIn("操作", next(result["chunks"]))
            result["chunks"].close()
            self.assertIsNone(self.route("你好", {"action": "chat"}, live_steering=True))
            self.turns.finish_routing(self.call, self.turn)
            self.assertFalse(original.cancelled.is_set())
            self.assertIn("操作", self.route("怎么样", {"action": "progress"}, live_steering=True)["text"])
            self.turns.finish_routing(self.call, self.turn)
            updated = self.route("换个主题", {"action": "steer", "goal": "换个主题"}, live_steering=True)
            release.set()
            self.assertEqual(list(updated["chunks"]), ["完成"])
            self.assertTrue(original.cancelled.is_set())
            self.assertEqual([r["command"] for r in requests], ["start", "steer"])
            self.assertEqual(requests[0]["goal"], requests[1]["goal"])
            self.assertIsNone(self.turns.active(self.call))

    def test_checkpoint_requires_current_grant_and_unqualified_resume(self):
        self.calls.browsing = self.turns
        self.calls.mac.return_value = {"status": "finished", "answer": "完成"}
        for question, revision in [("继续", None), ("继续，发给小李", "scope")]:
            result = self.route(question, {"action": "resume"}, revision=revision,
                                live_steering=True, interrupted_goal="原目标")
            self.assertIn("没有可继续", result["text"])
        self.calls.mac.assert_not_called()
        result = self.route("继续", {"action": "resume"}, live_steering=True, interrupted_goal="原目标")
        self.assertEqual(list(result["chunks"]), ["完成"])
        self.assertEqual(self.calls.mac.call_args.args[1]["command"], "resume")
        self.assertEqual(self.calls.mac.call_args.args[1]["text"], "原目标")

    def test_resume_cannot_change_goal_or_cross_grants(self):
        previous, _ = self.turns.enter(self.call, "previous")
        previous.goal, previous.revision = "只存草稿", "scope"
        previous.computer, previous.status = True, "working"
        for question, revision in [("继续，直接发送", "scope"), ("继续", "different")]:
            response = self.route(question, {"action": "resume"}, revision=revision)
            self.assertIn("没有可继续", response["text"])
        result = self.route("继续", {"action": "resume", "goal": "发送"})
        self.calls.mac.return_value = {"status": "failed"}
        list(result["chunks"])
        self.calls.mac.assert_called_once()
        request = self.calls.mac.call_args.args[1]
        self.assertEqual((request["command"], request["text"]), ("resume", "只存草稿"))

    def test_misheard_or_invented_address_never_reaches_the_mac(self):
        for question in ("给小明@升网点cn发送一封测试邮件", "确认小明@生网点CN是邮件地址", "给小明发邮件"):
            result = self.route(question, {"action": "computer", "goal": "在 Outlook 给 user@example.invalid 发邮件"})
            self.assertIn("邮箱", result["text"])
        self.calls.mac.assert_not_called()
        result = self.route("给 user@example.invalid 发邮件说周五见",
                            {"action": "computer", "goal": "在 Outlook 给 user@example.invalid 发邮件说周五见"})
        self.assertIn("chunks", result)

    def test_message_pronoun_requires_verified_chat_then_fresh_grant_and_explicit_continue(self):
        decision = {"action": "computer", "goal": "发送周五见", "recipient": "@previous",
                    "message": "周五见", "deliver": True}
        question = "给他发消息说周五见"
        self.assertIn("发给谁", self.route(question, decision)["text"])
        self.turn.status = "finished"
        self.turn.verified_chat = {"title": "林舟 (LinZhou)", "app": "企业微信"}
        blocked = self.route(question, decision, revision=None)
        self.assertIn("Dive", blocked["text"])
        self.calls.mac.assert_not_called()
        self.assertIn("Dive", self.route("继续发送", {}, revision=None)["text"])
        self.model.reset_mock()
        resumed = self.route("继续发送", {}, revision="new")
        self.assertIn("chunks", resumed)
        self.assertEqual(self.turn.delivery["recipient"], "林舟 (LinZhou)")
        self.assertTrue(self.turn.delivery["current_only"])
        self.assertEqual(self.turn.revision, "new")
        self.model.assert_not_called()
        self.assertIsNone(self.turn.pending_send)
        self.assertFalse(voice_decision.continue_send("不要继续发送"))
        self.assertFalse(voice_decision.continue_send("继续发送给别人"))

    def test_current_chat_reply_keeps_body_for_one_question_only(self):
        reply = self.route("给他发送一条测试消息，消息的文本是，明天见。",
                           {"action": "clarify", "missing": "recipient", "pending_body": "untrusted"})
        self.assertIn("发给谁", reply["text"])
        self.model.reset_mock()
        reply = self.route("OK, 你现在打开的聊天框。", {})
        self.assertIn("chunks", reply)
        self.assertEqual(self.turn.delivery, {"recipient": "@current", "current_only": True,
                                             "deliver": True, "message": "明天见。"})
        self.model.assert_not_called()

    @patch("computer_agent.stream", return_value=[])
    def test_only_verified_same_share_text_can_be_forwarded(self, stream):
        self.calls.browsing = self.turns
        prior, _ = self.turns.enter(self.call, "copied")
        prior.text_source = ("copied", "scope", "复制这里的故事")
        self.calls.mac.return_value = {"status": "ok", "value": "测试第一行\n第二行", "can_paste": True}
        result = self.route("把这个故事发送给小林。", {}, live_steering=True,
                            text_result={"id": "copied", "kind": "copied"})
        self.assertIn("chunks", result)
        self.assertEqual(self.turn.delivery, dict(message="测试第一行\n第二行", deliver=True,
                                                recipient="小林", paste_result="copied"))
        self.assertIsNone(self.turn.text_source)
        self.assertNotIn("第一行", self.turn.goal)
        self.assertIn("text", self.route("把这个故事发送给小林。", {}, live_steering=True,
                                         text_result={"id": "copied"}))
        stream.assert_called_once()
        self.calls.mac.assert_called_once()

    def test_text_result_cannot_cross_grants_or_change_topic(self):
        prior, _ = self.turns.enter(self.call, "first")
        prior.text_source = ("copied", "scope", "复制新闻")
        for speech, revision in [("把这个故事发送给小林。", "scope"), ("给小林发送刚才的新闻。", "new")]:
            result = self.route(speech, {}, revision=revision, live_steering=True, text_result={"id": "copied"})
            self.assertIn("text", result)
        self.calls.mac.assert_not_called()

    def test_new_share_cannot_use_old_recipient_reply(self):
        self.route("给他发消息说周五见", {"action": "clarify", "missing": "recipient"})
        self.assertIsNone(self.route("当前聊天框", {"action": "chat"}, revision="new"))
        self.assertFalse(self.turn.delivery)

    def test_private_clarification_explains_grant_and_does_not_queue_an_unknown_recipient(self):
        result = self.route("发给当前聊天框的人", {"action": "clarify", "missing": "recipient"}, revision=None)
        self.assertIn("跨应用操作", result["text"])
        self.assertIsNone(self.turn.pending_send)
        self.calls.mac.assert_not_called()

    def test_progress_is_read_only_and_corrections_still_interrupt(self):
        turn, _ = self.turns.enter(self.call, "active")
        turn.goal, turn.status = "打开 Outlook", "working"
        self.assertTrue(voice_decision.progress_check("你操作了吗？"))
        self.assertIn("还在操作", self.turns.progress(self.call))
        self.assertFalse(turn.cancelled.is_set())
        self.assertFalse(voice_decision.progress_check("你操作了吗？先停一下。"))
        self.assertFalse(voice_decision.progress_check("改成发给小李"))

    def test_contact_correction_only_reuses_the_immediately_pending_goal_and_grant(self):
        previous, _ = self.turns.enter(self.call, "first")
        pending = ContactCandidate("scope", "发消息给林舟", {"recipient": "林舟", "message": "收到",
                                                       "deliver": True}, (100, 250), b"fixture", float("inf"))
        previous.pending_contact = pending
        reply = self.route("啊是目标联系人。这一行是目标联系人。", {})
        self.assertIn("chunks", reply)
        self.assertEqual(self.turn.delivery, pending.delivery)
        self.assertEqual(self.turn.goal, pending.goal)
        self.assertIsNone(previous.pending_contact)
        self.model.assert_not_called()
        self.assertFalse(voice_decision.confirms_contact("这行不是目标联系人。"))
        self.assertFalse(voice_decision.confirms_contact("这一行是目标联系人吗？"))
        self.turn.pending_contact = pending
        self.assertIn("过期", self.route("这一行就是目标联系人。", {}, revision="new")["text"])
        self.calls.mac.assert_not_called()

    def test_computer_grant_uses_one_opendive_entry_for_all_desktop_goals(self):
        for question, decision in (
            ("用 Safari 搜索新闻", {"action": "computer", "goal": "用 Safari 搜索新闻"}),
            ("打开 Outlook", {"action": "computer", "goal": "打开 Outlook"}),
            ("往下翻三次", {"action": "down", "count": 3}),
            ("圈出路线图", {"action": "find", "target": "路线图"}),
            ("浏览文档查找部署要求", {"action": "browse", "goal": "浏览文档查找部署要求"}),
        ):
            with self.subTest(question=question):
                self.calls.mac.reset_mock()
                self.calls.mac.return_value = {"status": "stopped"}
                result = self.route(question, decision, continuous_browse=True, window_navigation=True)
                list(result["chunks"])
                self.calls.mac.assert_called_once()
                path, body = self.calls.mac.call_args.args
                self.assertEqual((path, body["command"], body["text"]), ("/desktop/computer", "start", question))

    def test_limited_browse_grant_cannot_start_an_opendive_computer_task(self):
        self.calls.mac.return_value = {"status": "private"}
        result = self.route("查看部署要求", {"action": "browse", "goal": "查看部署要求"},
                            continuous_browse=True, computer_control=False)
        list(result["chunks"])
        self.assertEqual({c.args[0] for c in self.calls.mac.call_args_list}, {"/desktop/browse"})
        self.calls.mac.reset_mock()
        result = self.route("用浏览器搜索新闻", {"action": "computer", "goal": "用浏览器搜索新闻"},
                            continuous_browse=True, computer_control=False)
        self.assertIn("允许跨应用操作", result["text"])
        self.calls.mac.assert_not_called()

    def test_visual_grounding_is_bounded_and_scoped(self):
        self.calls.mac.return_value = {"status": "ok", "scope": "display", "jpeg": "fixture"}
        self.model.side_effect = [{"content": '{"action":"inspect"}'},
                                  {"content": '{"action":"clarify","missing":"target"}'}]
        result = self.route("打开左边那个", {})
        self.assertIn("哪一个", result["text"])
        self.calls.mac.assert_called_once_with("/desktop/observe", {"id": self.call, "revision": "scope"})
        self.assertEqual(self.model.call_count, 2)
        self.assertIn("image_url", str(self.model.call_args.args[1]))
        self.assertNotIn("fixture", str(self.turn))
        self.assertNotIn("fixture", str(self.calls.journal.return_value.mock_calls))

    def test_invalid_or_late_decision_cannot_request_confirmation(self):
        for choice in [None, {}, {"action": "computer"}, {"action": "down", "count": True},
                       {"action": "send"}, {"action": "clarify", "missing": "请在手机上确认"}]:
            result = self.route("发给他", choice)
            self.assertIn("没能判断", result["text"])
        def late(*args, **kwargs):
            self.turns.enter(self.call, "interrupt")
            return {"content": '{"action":"computer","goal":"过期任务"}'}
        self.model.side_effect = late
        self.assertEqual(self.route("发给他", {}), {"text": ""})
        self.calls.mac.assert_not_called()

    def conversation(self, question, action, offered=True):
        self.model.return_value = {"content": json.dumps({"action": action})}
        turn, _ = self.turns.enter(self.call, str(uuid.uuid4()))
        return callback.route_conversation(self.calls, self.call, [{"role": "user", "content": question}], turn, offered)

    @patch("review_tool.record_choice")
    def test_conversation_review_requires_authorization_and_selection_requires_scope(self, record):
        for offered in (True, False):
            self.assertIsNone(self.conversation("能看到上次会议纪要吗？", "review", offered))
            self.assertNotIn("选 review", self.model.call_args.args[1][0]["content"])
        self.conversation("核对会议承诺，查完给我回电", "review", False)
        self.conversation("第二场", "select")
        record.assert_not_called()
        self.conversation("核对会议承诺，查完给我回电", "review")
        self.assertIn("选 review", self.model.call_args.args[1][0]["content"])
        record.assert_called_once()
        self.assertIsNone(record.call_args.args[-1])
        with patch("review_tool.last_scope", return_value="parent"):
            self.conversation("第二场", "select")
            self.assertEqual(record.call_args.args[-1], "parent")
        self.calls.mac.assert_not_called()

    def test_conversation_rejects_desktop_actions_and_only_cancels_meeting_review(self):
        self.conversation("打开浏览器", "computer")
        self.calls.mac.assert_not_called()
        self.calls.mac.return_value = {"message": "已取消核对"}
        self.assertEqual(self.conversation("取消刚才的核对", "cancel_review"), {"text": "已取消核对"})
        self.calls.mac.assert_called_once_with("/tasks/cancel-meeting-review", {"id": self.call})

    @patch("review_tool.record_choice")
    def test_meeting_requires_offered_tool_and_explicit_callback_or_scope(self, record):
        request = {"action": "review", "hint": "刚才"}
        self.assertIsNone(self.route("我刚才答应了什么？", request, offered=True))
        self.route("核对会议承诺再回电", request)
        self.route("核对第二场", {"action": "select"}, offered=True)
        record.assert_not_called()
        self.route("核对会议承诺再回电", request, offered=True)
        record.assert_called_once()
        self.assertIsNone(record.call_args.args[-1])
        with patch("review_tool.last_scope", return_value="parent"):
            self.route("核对第二场", {"action": "select", "hint": "第二场"}, offered=True)
            self.assertEqual(record.call_args.args[-2:], ("第二场", "parent"))
