"""A draft records already interpreted content, never a mode for routing commands."""
import unittest
from types import SimpleNamespace

from realtime.dictation import Draft, explicit_next, quoted


def speech(turn, text, *, final=True, grant="A"):
    return SimpleNamespace(turn=turn, epoch=turn, window=turn*10, text=text, final=final, grant_revision=grant)


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.draft = Draft("文档", "A")

    def test_no_implicit_body_or_unvalidated_value(self):
        for action in ("computer", "chat", "ignore", "clarify", "generate"):
            self.draft.apply(speech(1, "打开浏览器"), action)
        for literal in ("", "编造", "今天"):
            self.draft.apply(speech(2, "今天，今天"), "content", literal)
        self.assertFalse(self.draft.parts)

    def test_committed_source_keeps_punctuation_and_version(self):
        self.draft.apply(speech(1, "正文：明天几点出发？"), "content", "明天几点出发？")
        self.draft.apply(speech(2, "晚上 8.30。"), "content")
        self.assertEqual(self.draft.body, "明天几点出发？晚上 8.30。")
        self.assertEqual([(f.turn,f.epoch,f.window) for f in self.draft.parts], [(1,1,10),(2,2,20)])
        self.assertEqual(self.draft.apply(speech(3, "就写到这里"), "commit"), "body_ready")
        version = self.draft.body_revision
        self.draft.apply(speech(4, "今天几点？"), "content")
        self.assertEqual(self.draft.apply(speech(5, "就写到这里。"), "commit"), "body_ready")
        self.assertEqual(self.draft.body_revision, version)
        self.assertEqual(self.draft.body, "明天几点出发？晚上 8.30。")

    def test_quoted_end_is_data_and_only_standalone_confirmation_can_seal(self):
        for k, text in enumerate(("他说就写到这里。", "不要写到这里", "明天再说，就写到这里"),1):
            self.draft.apply(speech(k, text), "content")
            self.assertNotEqual(self.draft.apply(speech(k+10, text), "commit"), "body_ready")
        self.assertFalse(self.draft.sealed)
        self.assertEqual(self.draft.body, "他说就写到这里。不要写到这里明天再说，就写到这里")

    def test_next_requires_recording_and_quote_is_exact(self):
        self.assertTrue(explicit_next("把下一句话逐字写进文档"))
        self.assertFalse(explicit_next("他说逐字记录下一句"))
        self.assertFalse(explicit_next("下一句是什么意思"))
        self.assertEqual(quoted("在当前文档输入：“打开浏览器。”")[2], "打开浏览器。")
        self.assertIsNone(quoted("他说输入“打开浏览器”"))

    def test_empty_body_never_writes_and_ambiguous_tail_requires_target(self):
        self.assertEqual(self.draft.apply(speech(1, "就写到这里"), "commit"), "missing_body")
        self.draft.apply(speech(2, "草稿"), "content")
        self.assertEqual(self.draft.apply(speech(3, "你填写进去，再。"), "wait"), "incomplete_tail")
        self.assertEqual(self.draft.apply(speech(4, "那里"), "content"), "ambiguous_target")
        self.assertEqual(self.draft.apply(speech(5, "现在这条"), "commit"), "body_ready")
        self.assertEqual(self.draft.body, "草稿")

    def test_final_only_and_no_duplicate_or_stale_grant(self):
        for item in (speech(2, "文字", final=False), speech(2, "文字", grant="B")):
            self.assertEqual(self.draft.apply(item,"content"), "stale_content")
        self.assertEqual(self.draft.apply(speech(2,"。"),"content"), "empty_fragment")
        self.draft.apply(speech(2, "原文"), "content")
        self.assertEqual(self.draft.apply(speech(2, "重复"), "content"), "duplicate_fragment")
        self.assertEqual(self.draft.body, "原文")

    def test_revise_only_from_exact_source_and_invalidate_seal(self):
        self.draft.apply(speech(1, "前句。后句。"), "content")
        self.draft.apply(speech(2, "确认写入"), "commit")
        version = self.draft.body_revision
        self.draft.apply(speech(3, "最后一句改为明天。"), "revise", "今天。")
        self.assertTrue(self.draft.sealed)
        self.draft.apply(speech(4, "最后一句改为明天。"), "revise", "明天。")
        self.assertFalse(self.draft.sealed)
        self.assertGreater(self.draft.body_revision, version)
        self.assertEqual(self.draft.body, "前句。明天。")

    def test_pause_and_expiry_require_resume_before_editing(self):
        for pause in (True,False):
            draft = Draft("文档", "A")
            draft.apply(speech(1,"第一句。"),"content")
            if pause:
                draft.apply(speech(2,"先暂停记录"),"pause_content")
            else:
                draft.updated -= 31
            self.assertEqual(draft.apply(speech(3,"确认写入"),"commit"), "frozen")
            self.assertEqual(draft.apply(speech(4,"改成第二句。"),"revise","第二句。"), "frozen")
            self.assertEqual(draft.body, "第一句。")
            draft.apply(speech(5,"恢复记录"),"resume_content")
            self.assertEqual(draft.apply(speech(6,"确认写入"),"commit"), "body_ready")

    def test_size_limit_does_not_append_or_commit(self):
        self.draft.apply(speech(1, "正文"), "content")
        self.assertEqual(self.draft.apply(speech(2, "文"*1800), "content"), "body_too_long")
        self.assertEqual(self.draft.body,"正文")
        self.assertTrue(self.draft.frozen)

    def test_next_captures_once_until_confirmed(self):
        draft = Draft("文档", "A", "next")
        draft.apply(speech(1, "打开 Safari。"), "content")
        draft.apply(speech(2, "打开日历"), "content")
        self.assertEqual(draft.body, "打开 Safari。")

    def test_repeats_on_different_turns_are_not_deduplicated(self):
        for turn in (1,2):
            self.draft.apply(speech(turn, "对。"), "content")
        self.assertEqual(self.draft.body, "对。对。")
