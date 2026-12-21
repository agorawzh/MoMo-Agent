"""Cross-turn speech continuity regressions for Dive."""

import asyncio
import json
import threading
import unittest
from importlib.util import find_spec

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat tests")

from test_dive_scenarios import DiveScenario


class ContinuityHarness:
    """Drive explicit speech turns while keeping Mac and model calls controllable."""

    def __init__(self, test):
        self.test = test
        self.s = DiveScenario(test)
        self.seq = 0
        self.turn = 0
        self.frame_id = 0
        self.plan_blocked = False
        self.plan_block_once = False
        self.plan_entered = threading.Event()
        self.plan_release = threading.Event()
        self.first_followup = "done 已核对"
        self.inference_gates = {}
        self.model_requests = []
        self.original_inference = self.s.tasks.tools.run_inference
        self.s.tasks.tools.run_inference = self.inference
        self.s.command_patch.target.commands.side_effect = self.plan
        self.s.calls.mac.side_effect = self.mac
        test.addCleanup(self.plan_release.set)

    async def start(self):
        await self.s.start()
        await self.send(dict(event="audio.start", sample_rate=16000, channels=1, samples=160,
                             unix_ms=1800000000000, timestamp=0))

    async def send(self, event):
        self.seq += 1
        await self.s.pipe.handle(dict(event, seq=self.seq))

    async def begin(self, turn, at):
        self.turn = turn
        await self.send(dict(event="speech.start", turn_id=turn, speech_epoch=turn))
        self.at = at

    async def snapshot(self, turn, text, *, window, final, at=None, end=None):
        start = self.at if at is None else at
        end = start + (1000 if final else 500) if end is None else end
        result = dict(turn_id=turn, speech_epoch=turn, window_id=window, asr_final=final,
                      alignment_valid=True, speech_start_ms=start, window_start_ms=start,
                      window_end_ms=end, sentence_text=text,
                      audio_timestamp_basis="audio_frame_timestamp",
                      trigger="final" if final else "partial")
        await self.send(dict(event="aligned_periodic_asr_result", result=result))

    async def eos(self, turn, timestamp):
        await self.send(dict(event="speech.end_confirmed", turn_id=turn, speech_epoch=turn,
                             timestamp=timestamp))

    def decision(self, text, value, jev=("START", .99)):
        self.s.decision(text, value, jev=jev)

    def block_plan(self):
        self.plan_block_once = True

    def release_plan(self):
        self.plan_release.set()

    def gate(self, text):
        entered, release = asyncio.Event(), asyncio.Event()
        self.inference_gates[text] = (entered, release)
        self.test.addCleanup(release.set)
        return entered, release

    async def inference(self, context, **options):
        try:
            payload = json.loads(context.get_messages()[-1]["content"])
            self.model_requests.append(payload)
            current = payload.get("current")
        except (KeyError, TypeError, ValueError):
            current = None
        gate = self.inference_gates.get(current)
        if gate and not gate[0].is_set():
            gate[0].set()
            await gate[1].wait()
        return await self.original_inference(context, **options)

    def plan(self, _http, _event, task, _timeout, **_kwargs):
        if self.plan_block_once and not self.plan_blocked:
            self.plan_blocked = True
            self.plan_entered.set()
            self.plan_release.wait(2)
        goal = task.get("goal", "")
        if "进入示例应用主面板" in goal:
            task["verified"] = True
            return "scroll 30,40 down 1"
        if "打开示例应用并" in goal:
            if self.first_followup.startswith("done "):
                task["verified"] = True
            return self.first_followup
        task["verified"] = True
        return "done 已核对"

    def frame(self, token, **fields):
        self.frame_id += 1
        name = f"{token}-{self.frame_id}"
        return dict(status="decide", frame=name, jpeg="jpeg", context="Frontmost app: Finder.\n",
                    system="Return one desktop action.", focus="other", browser=False,
                    ax=dict(table=name, frame_seq=1, frame=[1000, 1000], elements=[],
                            focused=0, truncated=False, fields_complete=True), **fields)

    def mac(self, path, body):
        if path != "/desktop/computer":
            return self.s.mac(path, body)
        base = self.s.mac(path, body)
        command = body.get("command")
        if command in ("start", "steer"):
            return self.frame("observe")
        if command == "step":
            text = body.get("text", "")
            if text.startswith("open "):
                return self.frame("after-open", step_id=body.get("step_id"), dispatched=True,
                                  line_outcomes=["dispatched"])
            if text.startswith(("scroll ", "click ")):
                return dict(status="finished", answer="done")
            if text.startswith("done "):
                return dict(status="finished", answer="done")
        return base

    async def wait_until(self, predicate, timeout=3):
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(.01)

    async def wait_command(self, command, count=1, timeout=3):
        await self.wait_until(
            lambda: len(self.s.mac.commands(command)) >= count, timeout)

    async def wait_step(self, text, count=1, timeout=3):
        await self.wait_until(
            lambda: sum(request.get("text") == text for request in self.s.mac.commands("step")) >= count,
            timeout)

    async def wait_step_prefix(self, prefix, count=1, timeout=3):
        await self.wait_until(
            lambda: sum(request.get("text", "").startswith(prefix)
                        for request in self.s.mac.commands("step")) >= count,
            timeout)

    async def settle(self, timeout=2, *, goal=True):
        tasks = [task for task in (self.s.intent.worker, self.s.intent.shadow)
                 if task and not task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        current = self.s.tasks.goal
        if goal and current and current.worker and not current.worker.done():
            await asyncio.wait({current.worker}, timeout=timeout)

    async def start_blocked_prefix(self, text, *, first_followup="done 已核对"):
        self.first_followup = first_followup
        self.block_plan()
        await self.begin(1, 0)
        await self.snapshot(1, text, window=1, final=False, end=500)
        await self.eos(1, 500)
        await self.wait_step("open 示例应用")
        if not await asyncio.to_thread(self.plan_entered.wait, 2):
            raise AssertionError("planner did not start after prerequisite step")

    def steps(self):
        return [request["text"] for request in self.s.mac.commands("step")
                if not request["text"].startswith(("done ", "wait "))]

    def task_ids(self):
        return [event.get("task_id") for event in self.s.journal.events
                if event.get("event") == "call_task"]

    def has_pending(self, current, pending):
        return any(payload.get("current") == current
                   and payload.get("memory", {}).get("pending_instruction") == pending
                   for payload in self.model_requests)


class ContinuityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = ContinuityHarness(self)
        await self.h.start()

    @staticmethod
    def register_contours(h):
        t1 = "打开示例应用并"
        t2 = "进入示例应用主面板。"
        h.decision(t1, dict(goal=t1, relation="new", stream="navigate", open_app="示例应用"))
        h.decision(t2, dict(goal="打开示例应用并进入示例应用主面板", relation="continue",
                            stream="navigate", open_app="示例应用"), jev=("APPEND", .99))
        return t1, t2

    async def blocked_append(self):
        h = self.h
        t1, t2 = self.register_contours(h)
        await h.start_blocked_prefix(t1)
        try:
            await h.begin(2, 814)
            await h.snapshot(1, t1, window=2, final=True, end=1200)  # final arrives after SOS
            await h.snapshot(2, t2, window=1, final=True, end=1814)
            await h.eos(2, 1814)
        finally:
            h.release_plan()
        await h.wait_step_prefix("scroll")
        await h.settle()
        return h, t1, t2

    async def test_a_late_final_after_next_sos_preserves_one_prerequisite_and_ordered_append(self):
        h, _, _ = await self.blocked_append()
        self.assertEqual(h.steps().count("open 示例应用"), 1)
        self.assertEqual(h.steps().count("scroll 30,40 down 1"), 1)
        self.assertEqual(len(set(h.task_ids())), 1)

    async def test_b_slow_qwen_after_next_sos_is_revalidated_and_keeps_the_append(self):
        h = self.h
        t2 = "进入示例应用主面板。"
        h.decision(t2, dict(goal="打开示例应用并进入示例应用主面板", relation="new",
                            stream="navigate", open_app="示例应用"))
        entered, release = h.gate(t2)
        await h.begin(1, 0)
        await h.snapshot(1, t2, window=1, final=True, end=1000)
        await h.eos(1, 1000)
        await asyncio.wait_for(entered.wait(), 2)
        await h.begin(2, 314)
        release.set()

        await h.wait_step("open 示例应用")
        await h.wait_step_prefix("scroll")
        await h.settle()
        self.assertEqual(h.steps(), ["open 示例应用", "scroll 30,40 down 1"])
        self.assertEqual(len(set(h.task_ids())), 1)

    async def test_stop_cancels_one_inflight_lease_check_without_dispatch(self):
        h = self.h
        text = "打开示例应用"
        h.decision(text, dict(goal=text, relation="new", stream="navigate", open_app="示例应用"))
        entered, release = h.gate(text)
        await h.begin(1, 0)
        await h.snapshot(1, text, window=1, final=True)
        await h.eos(1, 1000)
        await asyncio.wait_for(entered.wait(), 2)
        await h.begin(2, 1100)
        checking = asyncio.Event()
        original = h.s.dive.grant

        async def blocked(snapshot=None):
            if snapshot is not None:
                return await original(snapshot)
            checking.set()
            await asyncio.Event().wait()

        h.s.dive.grant = blocked
        release.set()
        await asyncio.wait_for(checking.wait(), 2)
        check = h.s.tasks.waiting_check
        h.s.tasks.on_decision(h.s.tasks.waiting)
        self.assertIs(h.s.tasks.waiting_check, check)
        await h.snapshot(2, "停一下", window=1, final=True)
        await h.eos(2, 2000)
        await h.wait_until(check.done)
        self.assertTrue(check.cancelled())
        self.assertFalse(h.s.mac.commands("start"))
        self.assertFalse(h.steps())

    async def test_c_successor_partial_reinterprets_with_pending_instruction_before_final(self):
        h = self.h
        t1 = "打开示例应用并"
        t2_partial = "进入示例应用"
        t2 = "进入示例应用主面板。"
        t3 = "如果这两次结果一致"
        h.decision(t1, dict(action="clarify", missing="target"), jev=("WAIT", .99))
        h.decision(t2_partial, dict(action="clarify", missing="target"), jev=("WAIT", .99))
        h.decision(t2, dict(goal="打开示例应用并进入示例应用主面板", relation="new",
                            stream="navigate", open_app="示例应用"))
        h.decision(t3, dict(action="ignore"), jev=("CHAT", .99))
        entered, release = h.gate(t2)
        await h.begin(1, 0)
        await h.snapshot(1, t1, window=1, final=False, end=500)
        await h.eos(1, 500)
        await h.wait_until(lambda: h.s.intent.latest is not None
                           and h.s.intent.latest.turn == 1)
        await h.settle()
        self.assertEqual(h.s.mac.commands("start"), [])
        self.assertEqual(h.steps(), [])

        await h.begin(2, 314)  # SOS before the first final
        await h.snapshot(2, t2_partial, window=1, final=False, end=814)
        await h.wait_until(lambda: h.s.intent.latest is not None
                           and h.s.intent.latest.turn == 2)
        await h.settle()
        await h.snapshot(1, t1, window=2, final=True, end=1200)
        await h.wait_until(lambda: h.has_pending(t2_partial, t1), timeout=2)
        self.assertTrue(h.has_pending(t2_partial, t1))
        await h.snapshot(2, t2, window=2, final=True, end=1314)
        await h.eos(2, 1314)
        await asyncio.wait_for(entered.wait(), 2)
        await h.begin(3, 1400)  # third is only a non-operation
        await h.snapshot(3, t3, window=1, final=True, end=2400)
        await h.eos(3, 2400)
        release.set()

        await h.wait_step("open 示例应用")
        await h.wait_step_prefix("scroll")
        await h.settle()
        self.assertEqual(h.steps(), ["open 示例应用", "scroll 30,40 down 1"])
        self.assertFalse(any(event.get("reason") == "conflict" for event in h.s.journal.events
                             if event.get("event") == "call_task"))
        self.assertEqual(len(set(h.task_ids())), 1)

    async def test_c_following_wait_chat_turns_do_not_conflict_with_first_navigation(self):
        h = self.h
        t1 = "打开示例应用并向下滚动"
        h.decision(t1, dict(goal=t1, relation="new", stream="navigate", open_app="示例应用"))
        h.decision("嗯然后", dict(action="clarify", missing="target"), jev=("WAIT", .99))
        h.decision("再说", dict(action="ignore"), jev=("CHAT", .99))
        await h.start_blocked_prefix(t1, first_followup="scroll 30,40 down 1")
        try:
            await h.begin(2, 900)
            await h.snapshot(1, t1, window=2, final=True, at=0, end=500)
            await h.snapshot(2, "嗯然后", window=1, final=True, end=1900)
            await h.eos(2, 1900)
            await h.wait_until(lambda: h.s.intent.latest is not None
                               and h.s.intent.latest.turn == 2)
            await h.settle(goal=False)
            await h.begin(3, 2000)
            await h.snapshot(3, "再说", window=1, final=True, end=3000)
            await h.eos(3, 3000)
            await h.wait_until(lambda: h.s.intent.latest is not None
                               and h.s.intent.latest.turn == 3)
            await h.settle(goal=False)
        finally:
            h.release_plan()
        expected = ["open 示例应用", "scroll 30,40 down 1"]
        await h.wait_until(lambda: h.steps() == expected
                           or h.s.mac.commands("interrupt")
                           or h.s.mac.commands("cancel"))
        await h.settle()
        self.assertEqual(h.steps(), expected)
        self.assertFalse(any(event.get("reason") == "conflict" for event in h.s.journal.events
                             if event.get("event") == "call_task"))
        self.assertEqual(len(set(h.task_ids())), 1)

    async def test_missing_confirmation_never_releases_an_unrequested_step(self):
        h = self.h
        text = "打开示例应用并"
        h.decision(text, dict(goal=text, relation="new", stream="navigate", open_app="示例应用"))
        h.decision("稍等一下", dict(action="clarify", missing="target"))
        h.decision("再说", dict(action="ignore"))
        await h.start_blocked_prefix(text, first_followup="scroll 30,40 down 1")
        try:
            for turn, words in [(2, "稍等一下"), (3, "再说")]:
                await h.begin(turn, turn * 1000)
                await h.snapshot(turn, words, window=1, final=True)
                await h.eos(turn, turn * 1000 + 900)
                await h.settle(goal=False)
        finally:
            h.release_plan()
        await h.s.tasks.close()
        self.assertEqual(h.steps(), ["open 示例应用"])

    async def test_d_stop_and_correction_override_pending_late_results(self):
        for text, decision, expected in (
            ("停一下", dict(action="pause"), "interrupt"),
            ("改成打开示例面板",
             dict(action="steer", goal="打开示例面板", relation="update", stream="navigate",
                  open_app="示例面板"), "steer"),
        ):
            with self.subTest(text=text):
                h = ContinuityHarness(self)
                await h.start()
                t1 = "打开示例应用并"
                h.decision(t1, dict(goal=t1, relation="new", stream="navigate", open_app="示例应用"))
                h.decision(text, decision, jev=("CANCEL" if text == "停一下" else "STEER", .99))
                await h.start_blocked_prefix(t1, first_followup="scroll 30,40 down 1")
                try:
                    await h.begin(2, 814)
                    await h.snapshot(2, text, window=1, final=True, end=1814)
                    await h.eos(2, 1814)
                finally:
                    h.release_plan()
                if expected == "interrupt":
                    await h.wait_command("interrupt")
                else:
                    await h.wait_until(lambda: h.s.mac.commands("steer")
                                       or len(h.s.mac.commands("start")) >= 2)
                await h.settle()
                self.assertNotIn("scroll 30,40 down 1", h.steps())

    async def test_e_same_task_id_and_single_ordered_effect_across_late_boundary(self):
        h, _, _ = await self.blocked_append()
        self.assertEqual(len(set(h.task_ids())), 1)
        self.assertEqual(h.steps(), ["open 示例应用", "scroll 30,40 down 1"])


if __name__ == "__main__":
    unittest.main()
