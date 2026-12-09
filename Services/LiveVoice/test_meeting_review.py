import tempfile
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import review_tool
from meeting_review import MeetingReviews
from sessions import Calls


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "runtime").mkdir()
        self.save = Mock()
        self.jobs = MeetingReviews(
            self.root, "https://example.test", "fixture", self.save
        )
        self.call = str(uuid.uuid4())
        self.operation = str(uuid.uuid4())
        self.body = {
            "id": self.call,
            "operation": self.operation,
            "question": "核对刚才会议里的承诺，查完打给我",
            "hint": "刚才",
        }
        self.scope = {
            "source": "fixture",
            "generation": 1,
            "label": "上午十点",
            "preview": "讨论交付",
        }
        self.evidence = [
            {
                "n": 1,
                "time": "10:00",
                "text": "我周五交初稿",
                "owner": True,
                "speaker": "我",
                "citation": "momoagent://source/test/span",
            }
        ]

    def test_default_chat_does_not_request_review(self):
        self.assertFalse(review_tool.is_selection("我还有一个问题。"))
        self.assertFalse(review_tool.is_selection("第二段说的是什么？"))
        self.assertTrue(review_tool.is_selection("就核对第二段。"))
        for text in (
            "我刚才答应了什么？",
            "他说让我核对会议，查完打给我。",
            "别给我打电话核对会议",
        ):
            self.assertFalse(review_tool.asks_for_review(text))
        self.assertTrue(review_tool.asks_for_review(self.body["question"]))

    def test_tool_is_scoped_and_retry_reuses_admission(self):
        calls = Calls(
            {
                "AGORA_APP_ID": "fixture",
                "AGORA_CUSTOMER_ID": "test",
                "AGORA_CUSTOMER_SECRET": "test",
                "MOMO_LLM_API_KEY": "secret",
            },
            self.root,
        )
        with closing(calls.db()) as db:
            db.execute(
                "INSERT INTO calls(id,state,created) VALUES(?,'active',?)",
                (self.call, time.time()),
            )
        key = self.call + "." + calls.tool_key(self.call)
        self.assertEqual(calls.tool_call(key), self.call)
        self.assertIsNone(calls.authorize_callback(key))
        self.assertIsNone(calls.tool_call(calls.callback_key(self.call)))
        choice = review_tool.record_choice(
            calls, self.call, self.operation, self.body["question"], "刚才", None
        )
        calls.mac = Mock(
            return_value={
                "status": "accepted",
                "run_id": self.operation,
                "message": "接到了",
            }
        )
        args = {"tool_call_id": choice["id"], "meeting_hint": "刚才"}
        self.assertEqual(
            review_tool.execute(calls, self.call, args),
            review_tool.execute(calls, self.call, args),
        )
        self.assertEqual(calls.mac.call_count, 1)
        with self.assertRaises(ValueError):
            review_tool.execute(calls, self.call, dict(args, meeting_hint="其他会议"))

    def test_durable_task_and_invitation(self):
        with patch("meeting_review.read_options", return_value=[self.scope]):
            receipt = self.jobs.admit(self.body)
            self.assertEqual(receipt["status"], "accepted")
            fresh = MeetingReviews(
                self.root, "https://example.test", "fixture", self.save
            )
            self.assertEqual(fresh.admit(self.body), receipt)
        fresh.post = Mock(
            side_effect=[
                {"items": [{"text": "周五给初稿", "refs": [1]}]},
                OSError(),
                {"id": self.operation},
            ]
        )
        with patch(
            "meeting_review.read_evidence", return_value=(self.evidence, False, False)
        ):
            self.assertTrue(fresh.step())
            self.assertTrue(fresh.step())
            with closing(fresh.db()) as db:
                db.execute("UPDATE reviews SET retry_at=0")
            self.assertTrue(fresh.step())
            self.assertFalse(fresh.step())
            self.assertIn("周五", fresh.context(self.operation)["context"])
        self.assertIn(self.evidence[0]["citation"], self.save.call_args.args[1])
        invites = [
            c.args[1]
            for c in fresh.post.call_args_list
            if c.args[0] == "/v1/invitations"
        ]
        self.assertEqual(invites[0], invites[1])
        with patch("meeting_review.read_evidence", return_value=([], False, False)):
            self.assertNotIn("周五", fresh.context(self.operation)["context"])

    def test_ambiguous_scope_waits_for_choice(self):
        with patch(
            "meeting_review.read_options",
            return_value=[self.scope, dict(self.scope, label="下午三点")],
        ):
            result = self.jobs.admit(self.body)
        self.assertEqual(result["status"], "needs_scope")
        self.assertFalse(self.jobs.step())
        selected = self.jobs.admit(
            dict(
                self.body,
                question="第二段",
                hint="第二段",
                operation=str(uuid.uuid4()),
                parent=self.operation,
            )
        )
        self.assertEqual(selected["meeting"], "下午三点")

    def test_waits_for_pending_transcription(self):
        with patch("meeting_review.read_options", return_value=[self.scope]):
            self.jobs.admit(self.body)
        with patch(
            "meeting_review.read_evidence", return_value=(self.evidence, True, False)
        ):
            self.jobs.post = Mock()
            self.jobs.step()
            self.jobs.post.assert_not_called()

    def test_cancel_queued_review_prevents_delivery(self):
        with patch("meeting_review.read_options", return_value=[self.scope]):
            self.jobs.admit(self.body)
        self.assertTrue(review_tool.asks_to_cancel("请取消刚才的会议核对。"))
        self.assertFalse(review_tool.asks_to_cancel("他说要取消会议核对。"))
        self.assertIn("已取消", self.jobs.cancel(self.call)["message"])
        self.assertFalse(self.jobs.step())
        self.assertEqual(self.jobs.admit(self.body)["status"], "cancelled")

    def test_receipt_cannot_announce_work_when_mac_has_not_accepted(self):
        self.assertIn("无法确认", review_tool.spoken_receipt(Mock(), None, "unknown"))
        result = {"status": "accepted", "message": "接到了，我去核对。"}
        with patch(
            "review_tool.model", return_value={"content": "已经查完了。"}
        ) as model:
            self.assertEqual(
                review_tool.spoken_receipt(Mock(), result, "call_a"), result["message"]
            )
            self.assertEqual(model.call_args.args[1][-1]["role"], "tool")
            self.assertEqual(model.call_args.args[1][-1]["tool_call_id"], "call_a")
