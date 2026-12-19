import unittest
from unittest.mock import patch

from realtime.dictation import start


BODY = "今天完成联调"


class DictationTests(unittest.TestCase):
    def draft(self, text=f"开始口述，{BODY}"):
        draft, reason = start(1, text)
        self.assertIsNotNone(draft)
        self.assertIn(reason, ("collecting_body", "body_ready", "missing_body"))
        return draft

    def test_end_question_and_reconfirm_keep_the_same_body_version(self):
        draft = self.draft()
        draft.revision = "grant-A"
        self.assertEqual(draft.consume(2, "就写到这里"), "body_ready")
        self.assertTrue(draft.sealed)
        self.assertEqual(draft.body, BODY)
        self.assertEqual(draft.body_revision, 1)

        draft.updated = 123.0
        with patch("realtime.dictation.time.monotonic", return_value=130.0):
            self.assertEqual(draft.consume(3, "现在几点了"), "outside_dictation")
            self.assertEqual(draft.updated, 123.0)
            self.assertEqual(draft.consume(4, "就写到这里"), "body_ready")

        self.assertEqual(draft.body, BODY)
        self.assertEqual(draft.revision, "grant-A")
        self.assertEqual(draft.body_revision, 1)
        self.assertTrue(draft.sealed)

    def test_questions_are_body_only_before_sealing(self):
        draft = self.draft()
        self.assertEqual(draft.consume(2, "几点出发能赶上日出？"), "collecting_body")
        self.assertEqual(draft.body, BODY + "几点出发能赶上日出？")
        self.assertFalse(draft.sealed)

        self.assertEqual(draft.consume(3, "就写到这里"), "body_ready")
        self.assertEqual(draft.consume(4, "现在几点了"), "outside_dictation")
        self.assertEqual(draft.body, BODY + "几点出发能赶上日出？")

    def test_quoted_single_sentence_finishes_with_original_punctuation(self):
        draft, reason = start(1, "在当前文档输入：“今天完成联调。”")
        self.assertEqual(reason, "body_ready")
        self.assertTrue(draft.sealed)
        self.assertEqual(draft.body, BODY + "。")
        self.assertEqual(draft.body_revision, 1)
        self.assertEqual(draft.consume(2, "现在几点了"), "outside_dictation")
        self.assertEqual(draft.body, BODY + "。")

    def test_only_standalone_end_finishes_and_preserves_body_punctuation(self):
        draft = self.draft(f"开始口述，{BODY}。")
        self.assertEqual(draft.consume(2, "明天再说，就写到这里"), "collecting_body")
        self.assertEqual(draft.consume(3, "他说就写到这里"), "collecting_body")
        self.assertEqual(draft.consume(4, "不要写到这里"), "collecting_body")
        self.assertFalse(draft.sealed)
        self.assertEqual(draft.body, BODY + "。明天再说，就写到这里他说就写到这里不要写到这里")

        self.assertEqual(draft.consume(5, "就写到这里。"), "body_ready")
        self.assertTrue(draft.sealed)
        self.assertEqual(draft.body, BODY + "。明天再说，就写到这里他说就写到这里不要写到这里")

        before = draft.body
        self.assertEqual(draft.consume(6, "明天再说，就写到这里"), "outside_dictation")
        self.assertEqual(draft.consume(7, "他说就写到这里"), "outside_dictation")
        self.assertEqual(draft.consume(8, "不要写到这里"), "outside_dictation")
        self.assertEqual(draft.body, before)

    def test_end_closes_an_ending_draft_with_existing_body(self):
        draft = self.draft()
        self.assertEqual(draft.consume(2, "你填写进去，再。"), "incomplete_tail")
        self.assertEqual(draft.consume(3, "就写到这里"), "body_ready")
        self.assertTrue(draft.sealed)
        self.assertEqual(draft.body, BODY)
        self.assertEqual(draft.body_revision, 1)

    def test_segmented_end_finishes_only_after_target_confirmation(self):
        draft = self.draft()
        self.assertEqual(draft.consume(2, "你填写进去，再。"), "incomplete_tail")
        self.assertFalse(draft.sealed)
        self.assertEqual(draft.consume(3, "现在这条"), "body_ready")
        self.assertTrue(draft.sealed)
        self.assertEqual(draft.body_revision, 1)
        self.assertEqual(draft.consume(4, "就写到这里"), "body_ready")
        self.assertEqual(draft.body_revision, 1)

    def test_empty_body_cannot_finish_after_segmented_target(self):
        draft, reason = start(1, "在当前文档输入")
        self.assertEqual(reason, "missing_body")
        self.assertEqual(draft.consume(2, "你填写进去，再。"), "incomplete_tail")
        self.assertEqual(draft.consume(3, "就写到这里"), "missing_body")
        self.assertEqual(draft.body, "")
        self.assertFalse(draft.sealed)

    def test_continue_and_edit_open_new_versions_without_changing_auth_revision(self):
        draft = self.draft(f"开始口述，{BODY}。")
        draft.revision = "grant-A"
        self.assertEqual(draft.consume(2, "就写到这里"), "body_ready")

        self.assertEqual(draft.consume(3, "继续口述"), "collecting_body")
        self.assertFalse(draft.sealed)
        self.assertEqual(draft.body_revision, 2)
        self.assertEqual(draft.consume(4, "补充一句。"), "collecting_body")
        self.assertEqual(draft.consume(5, "就写到这里"), "body_ready")
        self.assertEqual(draft.body_revision, 2)

        self.assertEqual(draft.consume(6, "最后一句改成明天完成。"), "collecting_body")
        self.assertFalse(draft.sealed)
        self.assertEqual(draft.body_revision, 3)
        self.assertEqual(draft.body, BODY + "。明天完成。")
        self.assertEqual(draft.consume(7, "就写到这里"), "body_ready")
        self.assertEqual(draft.body_revision, 3)
        self.assertEqual(draft.revision, "grant-A")

    def test_expiry_and_pause_do_not_mutate_the_body(self):
        draft = self.draft()
        draft.updated = 0.0
        with patch("realtime.dictation.time.monotonic", return_value=31.0):
            self.assertEqual(draft.consume(2, "补一句。"), "frozen")
        self.assertTrue(draft.frozen)
        self.assertEqual(draft.body, BODY)

        with patch("realtime.dictation.time.monotonic", return_value=32.0):
            self.assertEqual(draft.consume(3, "继续口述"), "collecting_body")
        self.assertFalse(draft.frozen)
        self.assertEqual(draft.body_revision, 1)
        self.assertEqual(draft.consume(4, "暂停口述"), "frozen")
        self.assertEqual(draft.body, BODY)

    def test_expired_sealed_confirmation_does_not_finish(self):
        draft = self.draft(f"开始口述，{BODY}。")
        self.assertEqual(draft.consume(2, "就写到这里"), "body_ready")
        draft.updated = 0.0
        with patch("realtime.dictation.time.monotonic", return_value=31.0):
            self.assertEqual(draft.consume(3, "打开日历"), "outside_dictation")
            self.assertEqual(draft.updated, 0.0)
            self.assertEqual(draft.consume(4, "就写到这里"), "frozen")
        self.assertTrue(draft.frozen)
        self.assertEqual(draft.body, BODY + "。")
        self.assertEqual(draft.body_revision, 1)

        with patch("realtime.dictation.time.monotonic", return_value=32.0):
            self.assertEqual(draft.consume(5, "继续口述"), "collecting_body")
            self.assertEqual(draft.consume(6, "就写到这里"), "body_ready")
        self.assertTrue(draft.sealed)
        self.assertFalse(draft.frozen)
        self.assertEqual(draft.body_revision, 2)

    def test_expired_or_paused_edit_requires_explicit_resume(self):
        for expire in (False, True):
            with self.subTest(expire=expire):
                draft = self.draft(f"开始口述，{BODY}。")
                self.assertEqual(draft.consume(2, "就写到这里"), "body_ready")
                if expire:
                    draft.updated = 0.0
                    with patch("realtime.dictation.time.monotonic", return_value=31.0):
                        self.assertEqual(draft.consume(3, "最后一句改成明天完成。"), "frozen")
                else:
                    self.assertEqual(draft.consume(3, "暂停口述"), "frozen")
                    self.assertEqual(draft.consume(4, "打开日历"), "outside_dictation")
                    self.assertEqual(draft.consume(5, "最后一句改成明天完成。"), "frozen")
                self.assertEqual(draft.body, BODY + "。")
                self.assertTrue(draft.sealed)

                resume_turn = 4 if expire else 6
                self.assertEqual(draft.consume(resume_turn, "继续口述"), "collecting_body")
                self.assertFalse(draft.sealed)
                self.assertFalse(draft.frozen)
                self.assertEqual(draft.body_revision, 2)
                self.assertEqual(draft.consume(resume_turn + 1, "最后一句改成明天完成。"), "collecting_body")
                self.assertEqual(draft.body, "明天完成。")


if __name__ == "__main__":
    unittest.main()
