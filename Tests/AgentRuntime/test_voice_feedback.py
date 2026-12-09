import json
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
replay = runpy.run_path(str(ROOT / "Tests/Support/replay-voice-feedback.py"))


class VoiceFeedbackTests(unittest.TestCase):
    def test_quote_binding_and_one_retry(self):
        pair = replay["Pair"]("p1", "我去核对。", "以后先讲日期。", "meeting_callback")
        valid = dict(pair_id=pair.key, kind="preference", duration="ongoing",
                     policy="date_first", evidence="p1/user", reason="明确要求", scene=pair.scene,
                     candidate="会议核对回电先讲日期")
        replies = iter([json.dumps({**valid, "evidence": "p2/user"}), json.dumps(valid)])
        result = replay["judge"](pair, lambda _: next(replies))
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["quote"], pair.user)
        with self.assertRaises(ValueError):
            replay["judge"](pair, lambda _: json.dumps({**valid, "kind": "temporary"}))

    def test_archive_skips_unpaired_and_ambiguous_turns(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "conversation.sqlite"
            db = sqlite3.connect(db_path)
            with db:
                db.execute("CREATE TABLE messages(seq INTEGER PRIMARY KEY, role, content, created_at, source_session)")
                db.executemany("INSERT INTO messages VALUES(?,?,?,?,?)", [
                    (1, "assistant", "上句", 1, "voice:A"),
                    (2, "user", "另一通电话", 2, "voice:B"),
                    (3, "user", "本通反馈", 3, "voice:A"),
                    (4, "assistant", "次序不确定", 4, "voice:A"),
                    (5, "user", "时间相同", 4, "voice:A")])
            db.close()
            rows = list(replay["archive_rows"](db_path, ["A", "A"]))
            self.assertEqual([(p.user, meta["source"]) for p, meta in rows], [("本通反馈", "1/3")])

    def test_current_exception_cannot_replace_a_standing_preference(self):
        pair = replay["Pair"]("p", "我开始了。", "平时照旧，今天先讲收件人。", "meeting_callback")
        answer = dict(pair_id="p", evidence="p/user", kind="preference", duration="ongoing",
                      policy="person_first", candidate="先讲对象", reason="归因", scene=pair.scene)
        result = replay["judge"](pair, lambda _: json.dumps(answer))
        self.assertEqual((result["kind"], result["policy"]), ("temporary", None))

    def test_callback_reopens_temporary_memory_after_correction(self):
        outputs = []
        def complete(messages):
            context = json.loads(messages[-1]["content"])
            outputs.append(context["Mac记忆"])
            return json.dumps({"opening": "周五交给小陈初稿。"})
        rows = [dict(pair_id="a", policy="date_first", scene="meeting_callback",
                     candidate="先讲日期", quote="以后先讲日期"),
                dict(pair_id="b", policy="person_first", scene="meeting_callback",
                     candidate="先讲对象", quote="改成先讲对象")]
        lines, ok = replay["callback_replay"](rows, complete)
        self.assertTrue(ok)
        self.assertIn("先讲日期", outputs[0])
        self.assertNotIn("先讲日期", outputs[1])
        self.assertIn("答应小陈", lines[1])
        self.assertIn("不符", lines[1])
