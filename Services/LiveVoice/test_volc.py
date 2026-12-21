"""TEN event contract, independent of the native extension loader."""
from pathlib import Path
import runpy
import unittest

# Loading the TEN package would register a native addon.
VolcTurns = runpy.run_path(str(Path(__file__).parent / "ten/momo_bridge/volc.py"))["VolcTurns"]


class VolcTest(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.turns = VolcTurns(lambda event, **fields: self.events.append(dict(event=event, **fields)))
        self.turns.audio(9000, 10)

    def send(self, text, final=False, key="a", start=120, duration=360):
        self.turns.result(dict(text=text, id=key, start_ms=start, duration_ms=duration, final=final))

    def snapshots(self):
        return [e["result"] for e in self.events if "result" in e]

    def test_correction_and_padding_after_eos(self):
        self.turns.start(1, 9200)
        self.turns.audio(9010, 500)
        self.send("上")
        self.assertFalse(self.snapshots()[0]["asr_final"])
        self.turns.end(9490)
        self.send("下", True, duration=900)
        self.send("下", True, duration=900)
        self.turns.finish(1)
        self.turns.finish(1)
        first, final = self.snapshots()
        self.assertEqual(final["window_end_ms"], 9490)
        self.assertTrue(final["asr_final"])
        self.assertTrue(final["alignment_valid"])
        self.assertEqual(final["sentence_text"], "下")
        self.assertLess(first["window_id"], final["window_id"])

    def test_multiple_utterances_before_end_keep_repetitions(self):
        self.turns.audio(self.turns.clock, 10010 - self.turns.clock)
        self.send("重复")
        self.send("重复", True)
        self.assertFalse(self.events)
        self.turns.start(1, 9150)
        self.send("重复", True, key="b", start=520)
        self.assertFalse(any(s["asr_final"] for s in self.snapshots()))
        self.turns.end(9980)
        self.turns.finish(1)
        self.assertEqual([s["sentence_text"] for s in self.snapshots() if s["asr_final"]], ["重复重复"])

    def test_empty_boundary_does_not_consume_next_final(self):
        self.turns.start(1, 9020)
        self.turns.audio(9010, 500)
        self.send("")
        self.turns.end(9400)
        self.turns.finish(1)
        self.assertFalse(self.snapshots())
        self.turns.start(2, 9320)
        self.turns.audio(9510, 480)
        self.turns.end(9900)
        self.send("短句", True, start=500)
        self.turns.finish(2)
        self.assertEqual([e["event"] for e in self.events[-3:]],
                         ["speech.start", "speech.end_confirmed", "aligned_periodic_asr_result"])
        self.assertEqual(self.snapshots()[0]["turn_id"], 2)

    def test_late_result_keeps_its_turn_despite_timestamp_revision(self):
        self.turns.start(1, 9100)
        self.turns.audio(9010, 500)
        self.send("旧")
        self.turns.end(9450)
        self.turns.start(2, 9390)
        self.assertEqual(self.events[-1]["event"], "speech.start")
        self.turns.audio(self.turns.clock, 10010 - self.turns.clock)
        self.send("旧句", True, start=480)
        self.send("新句", True, key="b", start=520)
        self.turns.end(9990)
        self.turns.finish(1)
        self.turns.finish(2)
        self.assertEqual([(s["turn_id"], s["sentence_text"]) for s in self.snapshots() if s["asr_final"]],
                         [(1, "旧句"), (2, "新句")])

    def test_stale_unseen_result_cannot_open_new_turn(self):
        self.turns.start(1, 9100)
        self.turns.end(9450)
        self.turns.start(2, 9390)
        self.turns.audio(self.turns.clock, 10010 - self.turns.clock)
        self.send("旧句", True, duration=300)
        self.assertFalse(self.snapshots())

    def test_new_id_can_overlap_previous_cut_after_definite(self):
        self.turns.audio(9010, 1000)
        self.turns.start(1, 9100)
        self.send("先", True, duration=300)
        self.turns.end(9450)
        self.turns.finish("1")
        self.send("后", True, key="b", start=440, duration=400)
        self.turns.start(2, 9390)
        self.turns.end(9990)
        self.turns.finish(None)
        self.turns.finish("wrong-id")
        self.assertFalse(self.snapshots()[-1]["asr_final"])
        self.turns.finish("2")
        self.assertEqual([s["sentence_text"] for s in self.snapshots() if s["asr_final"]], ["先", "后"])

    def test_ordered_tail_arrives_after_eos_before_finalize_ack(self):
        self.turns.audio(9010, 1000)
        self.turns.start(1, 9100)
        self.send("乙", True, start=480)
        self.turns.end(9960)
        self.send("甲", True, key="b")
        self.assertFalse(any(s["asr_final"] for s in self.snapshots()))
        self.turns.finish(1)
        self.assertEqual(self.snapshots()[-1]["sentence_text"], "甲乙")

    def test_new_id_spans_cut_while_previous_ack_is_pending(self):
        self.turns.audio(9010, 1000)
        self.turns.start(1, 9100)
        self.send("旧", True, duration=300)
        self.turns.end(9450)
        self.turns.start(2, 9390)
        self.send("新", True, key="b", start=440)
        self.turns.end(9990)
        self.turns.finish(1)
        self.turns.finish(2)
        self.assertEqual([s["sentence_text"] for s in self.snapshots() if s["asr_final"]], ["旧", "新"])

    def test_clock_gap_and_malformed_frames(self):
        self.turns.start(1, 9100)
        self.turns.audio(9500, 500)
        self.turns.result({})
        self.turns.result({"text": "坏包"})
        self.send("不可信", True)
        self.turns.end(9950)
        self.turns.finish(1)
        self.assertFalse(self.snapshots()[-1]["alignment_valid"])
