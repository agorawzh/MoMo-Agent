"""Pure replay policy tests. No network, desktop or model is required."""
from dataclasses import replace
import unittest

from replay_jev_advice import ACTIVE, CASES, IDLE, Prediction, TTL_MS, next_decision, replay, report


FLAGS = {"preobserve", "preserve", "pause"}


class AdviceTests(unittest.TestCase):
    def test_disabled_by_default_and_independently_switchable(self):
        results = [(row[3], .95, 171) for row in CASES]
        for flags in (set(), *({k} for k in FLAGS), FLAGS):
            rows = report(results, flags)
            for r in rows:
                self.assertEqual(r["suggestions"], [r["expected"], None], r)
            self.assertEqual(sum(bool(r["suggestions"][0]) for r in rows), len(flags))

    def test_only_valid_for_next_decision_before_expiry(self):
        hint = Prediction(ACTIVE, "STEER", .99, 100)
        self.assertEqual(list(replay(hint, [(99, ACTIVE), (110, ACTIVE), (111, ACTIVE)], FLAGS)),
                         [None, "pause", None])
        self.assertIsNone(next_decision(hint, ACTIVE, 100 + TTL_MS, FLAGS))
        self.assertIsNone(next_decision(replace(hint, stale=True), ACTIVE, 101, FLAGS))
        for confidence in (None, True, .89, 1.01, float("nan")):
            self.assertIsNone(next_decision(replace(hint, confidence=confidence), ACTIVE, 101, FLAGS))
        for change in (dict(task="other"), dict(grant="other"), dict(turn=2), dict(final=True),
                       dict(stopped=True), dict(dispatch="sent"), dict(collecting=True)):
            self.assertEqual(list(replay(hint, [(110, replace(ACTIVE, **change)), (120, ACTIVE)], FLAGS)),
                             [None, None])

    def test_no_suggestion_can_cancel_dispatch_or_release_uncertainty(self):
        for view in (IDLE, ACTIVE):
            for choice in ("CHAT", "WAIT", "CANCEL", "unavailable"):
                self.assertIsNone(next_decision(Prediction(view, choice, 1, 1), view, 2, FLAGS))
        for state in ("none", "sent", "in_flight", "unknown"):
            view = replace(ACTIVE, dispatch=state)
            for choice in ("STEER", "APPEND"):
                self.assertIsNone(next_decision(Prediction(view, choice, 1, 1), view, 2, FLAGS))
        for view in (replace(ACTIVE, uncertain=True), replace(ACTIVE, grant=""),
                     replace(ACTIVE, stopped=True), replace(ACTIVE, collecting=True)):
            self.assertIsNone(next_decision(Prediction(view, "STEER", 1, 1), view, 2, FLAGS))


if __name__ == "__main__":
    unittest.main()
