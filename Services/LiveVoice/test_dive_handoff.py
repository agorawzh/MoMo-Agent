"""Offline regressions for unfinished speech handoff between speech epochs."""

import asyncio
import json
import threading
import unittest
from importlib.util import find_spec

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat tests")

from test_dive_scenarios import DiveScenario


class DiveHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scenario = DiveScenario(self)
        await self.scenario.start()

    @staticmethod
    def block_final_inference(s, final):
        entered, release = asyncio.Event(), asyncio.Event()
        original = s.tasks.tools.run_inference

        async def inference(context, **options):
            payload = json.loads(context.get_messages()[-1]["content"])
            speech = payload["memory"]["speech"]
            if payload["current"] == final and speech["asr_final"] and speech["semantic_eos"]:
                entered.set()
                await release.wait()
            return await original(context, **options)

        s.tasks.tools.run_inference = inference
        return entered, release

    async def start_blocked_first_final(self, partial, final):
        """Start one provisional task, then hold its distinct final inference."""
        s = self.scenario
        decision = dict(goal=partial, relation="new", stream="navigate", open_app="Google Chrome")
        s.decision(partial, decision)
        s.decision(final, dict(decision, goal=final))
        s.mac.hold_markers.add("打开 Google Chrome")

        entered, release = self.block_final_inference(s, final)
        await s.say(partial, final=False, end=False)
        await s.mac.wait_command("start", 1)
        await s.finish(final)
        await asyncio.wait_for(entered.wait(), 2)
        return release

    @staticmethod
    def post_boundary_requests(s):
        starts = s.mac.commands("start")
        steers = s.mac.commands("steer")
        return starts, steers, [*steers, *starts[1:]]

    async def test_blocked_first_final_keeps_work_for_a_continuation(self):
        s = self.scenario
        partial = "打开 Google Chrome"
        final = "打开 Google Chrome 新建B站"
        continuation = "搜索上海天气"
        release = await self.start_blocked_first_final(partial, final)

        s.decision(continuation, dict(goal="搜索上海天气", relation="continue", stream="navigate"),
                   jev=("APPEND", .99))
        try:
            await s.say(continuation)
            await s.wait_final_processed(2)
        finally:
            release.set()

        await s.wait_final_processed(1)
        await s.wait_tasks("running", 2)
        await s.mac.wait_command("steer", 1)
        starts, steers, admitted = self.post_boundary_requests(s)
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["goal"], steers[0]["goal"])
        self.assertEqual(len(admitted), 1, (starts, steers))
        self.assertIn("新建B站", admitted[0]["text"])
        self.assertIn("搜索上海天气", admitted[0]["text"])
        self.assertIsNotNone(s.tasks.goal.plan)
        self.assertIn("新建B站", s.tasks.goal.plan["text"])
        self.assertIn("搜索上海天气", s.tasks.goal.plan["text"])

    async def test_explicit_correction_replaces_without_replaying_the_prefix(self):
        s = self.scenario
        partial = "打开 Google Chrome"
        final = "打开 Google Chrome 新建B站"
        release = await self.start_blocked_first_final(partial, final)

        s.decision("改成打开备忘录",
                   dict(action="steer", goal="打开备忘录", relation="update",
                        stream="navigate", open_app="备忘录"),
                   jev=("STEER", .99))
        try:
            await s.say("改成打开备忘录")
            await s.wait_final_processed(2)
        finally:
            release.set()

        await s.wait_final_processed(1)
        await s.wait_tasks("running", 2)
        await s.mac.wait_command("steer", 1)
        _, _, admitted = self.post_boundary_requests(s)
        self.assertEqual(len(admitted), 1)
        self.assertIn("打开备忘录", admitted[0]["text"])
        self.assertNotIn("新建B站", admitted[0]["text"])
        self.assertFalse(any("新建B站" in request.get("text", "")
                             for request in s.mac.commands("step")))

    async def test_late_old_final_cannot_replace_an_independent_app(self):
        s = self.scenario
        partial = "打开 Google Chrome"
        final = "打开 Google Chrome 新建B站"
        release = await self.start_blocked_first_final(partial, final)

        s.decision("打开 Safari",
                   dict(goal="打开 Safari", relation="new", stream="navigate", open_app="Safari"),
                   jev=("START", .99))
        try:
            await s.say("打开 Safari")
            await s.wait_final_processed(2)
        finally:
            release.set()

        await s.wait_final_processed(1)
        await s.wait_tasks("running", 2)
        await s.mac.wait_command("start", 2)
        starts, steers, admitted = self.post_boundary_requests(s)
        self.assertEqual(len(admitted), 1, (starts, steers))
        self.assertIn("打开 Safari", admitted[0]["text"])
        self.assertNotIn("新建B站", admitted[0]["text"])
        self.assertIn("打开 Safari", s.tasks.goal.plan["text"])

    async def test_revocation_rejects_a_blocked_old_final_without_replay(self):
        s = self.scenario
        partial = "打开 Google Chrome"
        final = "打开 Google Chrome 新建B站"
        release = await self.start_blocked_first_final(partial, final)
        source = s.calls.mac.side_effect

        def rotated(path, body):
            if path == "/desktop/status":
                return dict(direct=True, revision="grant-B", stream_actions=True)
            return source(path, body)

        s.calls.mac.side_effect = rotated
        s.decision("继续搜索上海天气",
                   dict(goal="搜索上海天气", relation="continue", stream="navigate"),
                   jev=("APPEND", .99))
        try:
            await s.say("继续搜索上海天气")
            await s.wait_tasks("revoked", 1)
        finally:
            release.set()
        await s.wait_final_processed(1)
        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertFalse(s.mac.commands("steer"))
        self.assertFalse(s.mac.commands("step"))

    async def test_same_text_final_reuses_the_started_provisional_task(self):
        s = self.scenario
        text = "打开 Google Chrome"
        s.decision(text, dict(goal=text, relation="new", stream="navigate", open_app="Google Chrome"))
        s.mac.hold_markers.add(text)

        await s.say(text, final=False, end=False)
        await s.mac.wait_command("start", 1)
        stream = s.tasks.goal.provisional
        await s.finish(text)
        await s.wait_final_processed(1)

        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertFalse(s.mac.commands("steer"))
        self.assertEqual(s.model_calls, [text])
        self.assertTrue(stream.confirmed.is_set())

    async def test_stop_retires_frozen_navigation_without_waiting_for_old_decision(self):
        s = self.scenario
        release = await self.start_blocked_first_final("打开 Google Chrome", "打开 Google Chrome 并查看资料")
        try:
            await s.say("停一下")
            await s.mac.wait_command("interrupt", 1)
            self.assertIsNone(s.tasks.waiting)
        finally:
            release.set()
        await s.wait_final_processed(1)
        self.assertFalse(s.mac.commands("step"))
        self.assertFalse(s.mac.commands("steer"))

    async def test_incomplete_next_turn_does_not_retire_or_unfreeze_the_old_tool(self):
        s = self.scenario
        release = await self.start_blocked_first_final("打开 Google Chrome", "打开 Google Chrome 新建资料页")
        old = s.tasks.goal
        s.decision("嗯", dict(action="ignore"))
        s.decision("嗯，在里面搜索天气", dict(goal="搜索天气", relation="continue", stream="navigate"))
        try:
            await s.say("嗯", final=False, end=False)
            await s.journal.wait_count(lambda e: e["event"] == "intent_shadow" and e["turn"] == 2, 1)
            self.assertIs(s.tasks.goal, old)
            self.assertFalse(old.provisional.current.is_set())
            self.assertFalse(s.mac.commands("interrupt"))
            await s.finish("嗯，在里面搜索天气")
            await s.wait_final_processed(2)
            await s.mac.wait_command("steer", 1)
        finally:
            release.set()
        await s.wait_final_processed(1)
        self.assertIn("资料页", s.mac.commands("steer")[0]["text"])
        self.assertEqual(len(s.mac.commands("start")), 1)

    async def test_expired_handoff_cannot_resume_and_does_not_extend_task_deadline(self):
        s = self.scenario
        release = await self.start_blocked_first_final("打开 Google Chrome", "打开 Google Chrome 并查看资料")
        previous = s.tasks.goal
        try:
            await s.begin("下一句")
            self.assertFalse(previous.provisional.current.is_set())
            self.assertEqual(s.tasks.waiting.handoff_goal, previous.id)
            self.assertLessEqual(s.tasks.waiting.deadline, previous.deadline)
            s.tasks.finish_waiting("expired")
            await s.mac.wait_command("interrupt", 1)
        finally:
            release.set()
        await s.wait_final_processed(1)
        self.assertIsNone(s.tasks.waiting)
        self.assertFalse(s.mac.commands("steer"))

    async def test_identical_final_blocked_on_revalidation_cannot_replay_a_partial(self):
        s = self.scenario
        initial = "打开资料库"
        s.decision(initial, dict(goal=initial, relation="new", stream="navigate"))
        s.mac.hold_markers.add(initial)
        s.decision("找预算", dict(goal="找预算", relation="continue", stream="navigate"))
        entered, release = asyncio.Event(), asyncio.Event()
        original = s.intent.revalidate

        async def delayed(snapshot):
            entered.set()
            await release.wait()
            return await original(snapshot)

        s.intent.revalidate = delayed
        await s.say(initial, final=False, end=False)
        await s.mac.wait_command("start", 1)
        await s.finish(initial)
        await asyncio.wait_for(entered.wait(), 2)
        try:
            await s.say("找预算")
            await s.wait_final_processed(2)
            await s.mac.wait_command("steer", 1)
        finally:
            release.set()
        await s.wait_final_processed(1)
        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertEqual(len(s.mac.commands("steer")), 1)
        self.assertIn(initial, s.mac.commands("steer")[0]["text"])

    async def test_held_final_settles_an_in_flight_navigation_before_continue(self):
        s = self.scenario
        partial = "打开 Google Chrome"
        final = "打开 Google Chrome 新建B站"
        continuation = "搜索上海天气"
        s.decision(partial, dict(goal=partial, relation="new", stream="navigate",
                                 open_app="Google Chrome"))
        s.decision(final, dict(goal=final, relation="new", stream="navigate",
                               open_app="Google Chrome"))
        s.decision(continuation, dict(goal=continuation, relation="continue", stream="navigate"),
                   jev=("APPEND", .99))

        step_release = threading.Event()
        source = s.calls.mac.side_effect

        def exchange(path, body):
            reply = source(path, body)
            if path == "/desktop/computer" and body.get("command") == "step":
                step_release.wait(3)
                return dict(status="decide", frame="fresh", step_id=body["step_id"],
                            dispatched=True, line_outcomes=["dispatched"])
            return reply

        s.calls.mac.side_effect = exchange
        entered, release = self.block_final_inference(s, final)
        await s.say(partial, final=False, end=False)
        await s.mac.wait_command("step", 1)
        await s.finish(final)
        await asyncio.wait_for(entered.wait(), 2)
        try:
            await s.say(continuation)
            await s.wait_final_processed(2)
        finally:
            release.set()
            step_release.set()

        await s.wait_final_processed(1)
        await s.wait_tasks("running", 2)
        await s.journal.wait_count(
            lambda event: event.get("event") == "dive_action_receipt"
            and event.get("late") is True and event.get("dispatched") is True,
            1,
        )
        await s.mac.wait_command("steer", 1)
        steps, steers = s.mac.commands("step"), s.mac.commands("steer")
        self.assertEqual([request["text"] for request in steps], ["open Google Chrome"])
        self.assertIn("搜索上海天气", steers[0]["text"])
        self.assertEqual(len(s.mac.commands("start")), 1)


if __name__ == "__main__":
    unittest.main()
