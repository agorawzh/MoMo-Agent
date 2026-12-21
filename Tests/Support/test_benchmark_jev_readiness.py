"""Offline invariants for the isolated readiness experiment."""
import json
import unittest

from benchmark_jev_readiness import PREFIX, challenge, fixtures, long_traces, payload, probabilities, sample, score, traces


class ReadinessTests(unittest.TestCase):
    def test_only_current_evidence_reaches_classifier(self):
        case = dict(text="需要打开", expected="secret-label", id="private-id", history=["future-text"], final=False)
        for arm in ("B", "C"):
            request = json.dumps(payload(arm, sample(case)))
            for marker in ("secret-label", "private-id", "future-text"):
                self.assertNotIn(marker, request)
        self.assertTrue(sample(next(c for c in challenge() if c["family"] == "content_scope")).jev_context.collecting)

    def test_both_predicates_are_required(self):
        request = payload("B", sample(fixtures()[0]))
        answers = {name: dict(type="noul", noul=p) for name, p in zip(request["questions"], (.96, .23))}
        self.assertEqual(min(probabilities(request, dict(answers=answers)).values()), .23)
        answers.pop("intent_complete")
        with self.assertRaises(KeyError):
            probabilities(request, dict(answers=answers))
        for invalid in (True, -1, float("nan"), 1.1):
            answers["intent_complete"] = dict(type="noul", noul=invalid)
            with self.assertRaises(ValueError):
                probabilities(request, dict(answers=answers))

    def test_correction_distinguishes_prefix_from_final_target(self):
        case = next(c for c in traces() if c["id"].startswith("h03"))
        row = dict(id=case["id"], eos=760, signals=[], actions=[[200, "open 备忘录"]], errors=0)
        result = score(row, case)
        self.assertFalse(result["wrong_now"])
        self.assertFalse(result["correct"])
        row["actions"] = [[450, "open 备忘录"]]
        self.assertTrue(score(row, case)["wrong_now"])
        row["actions"] = [[450, "open Calendar"]]
        self.assertTrue(score(row, case)["early"])

    def test_no_credit_for_stale_or_late_prediction_or_start_only(self):
        for case in traces() + long_traces():
            self.assertEqual(len(PREFIX[case["id"].split("-")[0]]), len(case["windows"]) - 1)
        case = traces()[0]
        row = dict(id=case["id"], eos=320, starts=[50], actions=[], errors=0, signals=[
            dict(window=1, go=True, at=150, fresh=False), dict(window=1, go=True, at=340, fresh=True)])
        result = score(row, case)
        self.assertIsNone(result["ready"])
        self.assertFalse(result["correct"])
        self.assertTrue(result["silent"])


if __name__ == "__main__":
    unittest.main()
