"""Use the production desktop loop with controlled observations and no OS inputs."""
from concurrent.futures import Future
import json
import unittest
from unittest.mock import Mock, patch
import uuid

import computer_agent
import desktop_loop


VERIFY = "Before finishing, look carefully at this new screenshot"


class ReceiptTests(unittest.TestCase):
    def drive(self, commands, *, effect=None, count=1, score=None, mode=None, reply=None, until="", frozen=False):
        turn = desktop_loop.Turn(str(uuid.uuid4()), live=True, operations_only=True,
                                 goal="fixture", revision="grant", effect=effect,
                                 effect_limit=count, until=until)
        turn.ready.set()
        if mode:
            verdict = Future()
            verdict.set_result(score)
            turn.check_effect = Mock(return_value=verdict)
            turn.verify_early = mode == "verify"
        self.calls = Mock()
        self.plan = Mock()
        self.steps = []
        self.actions = []
        self.turn = turn

        def exchange(path, body):
            if body["command"] == "interrupt":
                return {"status": "cancelled"}
            context = "view"
            if body["command"] == "step":
                self.steps.append(body)
                if body["text"].startswith("done "):
                    if len(self.steps) >= 2 and self.steps[-2]["text"].startswith("done "):
                        return dict(status="finished")
                    context = VERIFY
                else:
                    self.actions.append(body)
                    if reply:
                        response = reply(body, len(self.actions))
                        if response:
                            return response
            n = len(self.steps)
            self.assertLess(n, 8)
            return dict(status="decide", frame=str(n), context=context,
                        previous_frame=str(n - 1), focus="other", jpeg="img0" if frozen else f"img{n}",
                        changed_rect=[0, 0, 600, 300], system="test")

        def model(http, req, **opts):
            if "tools" not in opts:
                return {"content": '{"verified":true,"answer":"ok"}'}
            i = self.plan.call_count
            self.plan()
            text = commands[min(i, len(commands)-1)]
            return {"tool_calls": [{"function": {"name": "computer", "arguments": {"commands": text}}}]}

        self.calls.mac.side_effect = exchange
        with patch.object(computer_agent, "model", side_effect=model):
            list(computer_agent.run(self.calls, None, "call", turn, {}, "start"))

    def test_model_repetition_and_command_aliases_cannot_multiply_a_request(self):
        for first, next_step in [("scroll 500,500 down 4", "press pagedown"),
                                 ("press pageup", "scroll 144,188 up 8"),
                                 ("click 240,310", "tap 240,310"),
                                 ("type Delta", "text Delta"),
                                 ("press return", "key enter"),
                                 ("open Example", "open Example"),
                                 ("open Example Studio", 'open "Example Studio"'),
                                 ("open Example Studio", "open -a ‘Example Studio’"),
                                 ("url https://example.org", "goto https://example.org/"),
                                 ("navigate https://example.org/", "url https://EXAMPLE.org"),
                                 ("drag 50,50 200,300", "drag 50,50 200,300")]:
            with self.subTest(first=first):
                self.drive([first, next_step])
                self.assertEqual([x["text"] for x in self.actions], [first])
                self.assertEqual(self.turn.stop_reason, "repeat")

    def test_whole_batch_is_checked_before_the_first_line(self):
        self.drive(["type private-content\ntext private-content"])
        self.assertFalse(self.actions)
        self.assertFalse(self.turn.early_actions)

    def test_open_replan_requires_proof_and_is_bounded(self):
        def reject(body, n):
            return dict(status="decide", frame=f"fresh{n}", jpeg="new", context="view",
                        system="test", rejected_before_execution=True, reason="app_not_found",
                        dispatched=False, stage="preflight", retryable=True, step_id=body["step_id"])
        self.drive(['open "Example Studio"', "open Studio", "open Third"], reply=reject)
        self.assertEqual([x["text"] for x in self.actions], ["open Example Studio", "open Studio"])
        self.assertEqual(self.actions[1]["frame"], "fresh1")
        for command, changes in [("open Studio", {"step_id": None}), ("type private", {}),
                                 ("open Studio", {"dispatched": True}), ("open Studio", {"stage": "execution"})]:
            self.drive([command], reply=lambda body, n: dict(reject(body, n), **changes))
            self.assertEqual(len(self.actions), 1)
            self.assertEqual(self.turn.stop_reason, "outcome_unknown")

    def test_already_active_alias_continues_without_a_second_launch(self):
        def reject(body, n):
            if n == 1:
                return dict(status="decide", frame="active", jpeg="new", context="view",
                            system="test", rejected_before_execution=True, reason="app_already_active",
                            dispatched=False, stage="preflight", retryable=True, step_id=body["step_id"])
        self.drive(['open "Example Studio"', "press cmd+t", "done ok"], reply=reject)
        self.assertEqual([x["text"] for x in self.actions], ["open Example Studio", "press cmd+t"])
        self.assertTrue(self.turn.verified)

    def test_delayed_app_rejection_checks_the_original_step(self):
        turn = desktop_loop.Turn("op", live=True, operations_only=True, goal="open")
        step = computer_agent.action_receipts.reserve(turn, dict(text="open Studio"), {})
        reply = dict(status="decide", step_id=step, rejected_before_execution=True, dispatched=False,
                     reason="app_not_found", retryable=True, stage="preflight", line_outcomes=[])
        computer_agent.settle_step(turn, step, dict(command="poll"), reply, Mock(), late=True)
        self.assertTrue(turn.retryable)
        self.assertFalse(turn.early_actions)

    def test_explicit_count_consumes_actions_then_read_only_verification(self):
        for effect, cmd in [("click", "click 1,2"), ("scroll", "scroll 400,311 down 4"),
                            ("type", "type hello"), ("press", "press cmd+t")]:
            with self.subTest(effect=effect):
                self.drive([cmd], effect=effect, count=2)
                self.assertTrue(self.turn.verified)
                self.assertEqual(len(self.actions), 2)
                self.assertEqual(len({a["step_id"] for a in self.actions}), 2)
                self.assertTrue(all("step_id" not in s for s in self.steps[-2:]))

    @staticmethod
    def focused(body, n):
        if n == 1:
            return dict(status="decide", frame="1", previous_frame="0", jpeg="img1", context="screen",
                        system="test", focus="text_field", element_method="ax_focus", focus_matched=True,
                        dispatched=True, step_id=body["step_id"], line_outcomes=["dispatched"])

    def test_focus_keeps_the_reservation_but_does_not_finish_the_goal(self):
        commands = ["click 150,200", "type query", "press return", "done results"]
        self.drive(commands, effect="click", reply=self.focused)
        self.assertEqual([x["text"] for x in self.actions], commands[:-1])
        self.assertTrue(self.turn.verified)
        events = self.calls.journal.return_value.event.call_args_list
        self.assertEqual(sum(bool(e.kwargs.get("auxiliary_focus")) for e in events), 1)
        self.assertNotIn("query", str(events))

    def test_focus_does_not_authorize_another_click_or_repeat(self):
        for effect, command in [(None, "tap 150,200"), ("click", "click 150,200"), ("click", "click 400,250")]:
            self.drive(["click 150,200", command], effect=effect, reply=self.focused)
            self.assertEqual(len(self.actions), 1)
        self.drive(["click 150,200", "done ok"], effect="click", reply=self.focused)
        self.assertEqual(len(self.actions), 1)
        self.assertTrue(self.turn.verified)

    def test_unconfirmed_focus_and_non_focus_click_still_consume_limit(self):
        for changes in (dict(element_method="ax_press"), dict(element_method="pointer"),
                        dict(focus_matched=False), dict(focus_matched=None), dict(focus="secure"), dict(step_id=None)):
            self.drive(["click 150,200", "type forbidden"], effect="click",
                       reply=lambda body, n: dict(self.focused(body, n), **changes))
            self.assertEqual(len(self.actions), 1)
            self.assertEqual(self.plan.call_count, 1)

    def test_legacy_focus_without_identity_proof_cannot_relax_limit(self):
        def legacy(body, n):
            frame = self.focused(body, n)
            frame.pop("focus_matched")
            return frame
        self.drive(["click 150,200", "type forbidden"], effect="click", reply=legacy)
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.plan.call_count, 1)

    def test_focus_does_not_erase_counted_clicks(self):
        self.drive(["click 150,200", "click 150,200", "click 150,200"],
                   effect="click", count=2, reply=self.focused)
        self.assertEqual(len(self.actions), 2)
        self.assertEqual(self.plan.call_count, 2)

    def test_same_image_after_generic_scroll_cannot_be_verified(self):
        def no_movement(body, n):
            return dict(status="decide", frame="changed-token", jpeg="img0", context="view",
                        system="test", dispatched=True, step_id=body["step_id"])
        self.drive(["scroll 20,30 down 4"], effect="scroll", reply=no_movement, frozen=True)
        self.assertEqual(len(self.actions), 1)
        self.assertFalse(self.turn.verified)
        self.assertEqual(self.turn.status, "unverified")

    def test_progress_scroll_and_distinct_actions_are_allowed(self):
        self.drive(["scroll 20,30 down 3", "scroll 20,30 down 3", "click 15,30",
                    "type Delta", "press return", "done result"], until="直到出现目标")
        self.assertEqual(len(self.actions), 5)
        self.assertTrue(self.turn.verified)

    def test_poll_or_unknown_must_not_free_input_reservation(self):
        for result in [dict(status="decide", frame="2", line_outcomes=["dispatched", "unknown"]),
                       dict(status="decide", frame="2", rejected_before_execution=True,
                            dispatched=False, reason="frame_changed", stage="preflight", retryable=True,
                            line_outcomes=["dispatched"]),
                       dict(status="decide", frame="2", step_id="wrong"),
                       dict(status="decide", frame="2", rejected_before_execution=True)]:
            with self.subTest(result=result):
                self.drive(["press cmd+a\ntype private-content"], reply=lambda body, n: result)
                self.assertEqual(len(self.actions), 1)
                self.assertTrue(self.turn.early_actions)
                self.assertEqual(self.turn.stop_reason, "outcome_unknown")
                self.assertNotIn("private-content", str(self.calls.journal.return_value.event.call_args_list))

    def test_proven_rejection_allows_replanning_on_the_new_observation(self):
        def reject(body, n):
            if n == 1:
                return dict(status="decide", frame="fresh", jpeg="image", context="view",
                            system="test", rejected_before_execution=True, reason="frame_changed",
                            dispatched=False, stage="preflight", retryable=True, step_id=body["step_id"])
        self.drive(["click 10,10"], effect="click", reply=reject)
        self.assertEqual([x["frame"] for x in self.actions], ["0", "fresh"])
        self.assertTrue(self.turn.verified)

    def test_early_verdict_cannot_shorten_an_explicit_count(self):
        self.drive(["click 10,20"], effect="click", count=2, mode="verify", score=.99)
        self.assertEqual(len(self.actions), 2)
        self.assertTrue(self.turn.verified)

    def test_high_probability_only_requests_native_verification(self):
        self.drive(["click 30,90", "type should-never-run"], mode="verify", score=.98)
        self.assertEqual(len(self.actions), 1)
        self.assertEqual(self.plan.call_count, 2)
        self.assertEqual([x["text"].split()[0] for x in self.steps], ["click", "done", "done"])
        self.assertTrue(self.turn.verified)

    def test_shadow_cannot_change_actions_low_or_missing_score_cannot_authorize_replay(self):
        self.drive(["click 1,2", "type data", "done ok"], mode="shadow", score=1.0)
        self.assertEqual(len(self.actions), 2)
        for p in (.1, None):
            self.drive(["click 1,2"], mode="verify", score=p)
            self.assertEqual(len(self.actions), 1)
            self.assertFalse(self.turn.verified)

    @patch("computer_agent.model")
    def test_bad_json_retries_inference_only(self, model):
        model.side_effect = [dict(tool_calls=[dict(function=dict(name="computer", arguments="{"))]),
                             dict(content=json.dumps(dict(commands="click 10,20")))]
        event = dict(jpeg="fixture", context="view", system="test")
        self.assertEqual(computer_agent.commands(None, event, {}, 4), "click 10,20")
        self.assertEqual(model.call_args.kwargs["response_format"]["type"], "json_schema")
        self.assertNotIn("tools", model.call_args.kwargs)
        event["context"] = VERIFY
        model.side_effect = [dict(content="{"), dict(content="{}")]
        task = {}
        self.assertTrue(computer_agent.commands(None, event, task, 4).startswith("done "))
        self.assertFalse(task["verified"])
