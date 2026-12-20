"""Offline adversarial tests for the parallel JEV/Qwen intent scheduler."""
import asyncio
from importlib.util import find_spec
import json
import unittest
from unittest.mock import AsyncMock, Mock

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat tests")

from realtime.dive import Dive
from realtime.intent import IntentShadow
from realtime.tasks import CallTasks, Goal, Proposal, Receipt


class Journal:
    def __init__(self):
        self.events = []

    def event(self, name, **fields):
        self.events.append(dict(fields, event=name))

    def of(self, name):
        return [event for event in self.events if event.get("event") == name]


class JevParallelTests(unittest.IsolatedAsyncioTestCase):
    def make(self, *, on_update=None, mode="parallel"):
        self.journal = Journal()
        shadow = IntentShadow(None, "mock://jev", self.journal, jev_mode=mode,
                              on_update=on_update)
        shadow.begin(1, 1)
        self.addAsyncCleanup(shadow.close)
        return shadow

    def feed(self, shadow, text, window, *, final=False, turn=1, epoch=None):
        shadow.observe(dict(turn_id=turn, speech_epoch=epoch or turn, window_id=window,
                            sentence_text=text, asr_final=final, alignment_valid=True))

    @staticmethod
    async def wait_for(predicate, timeout=2):
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(.005)

    async def settle(self, shadow):
        if shadow.worker is not None:
            await shadow.worker
        if shadow.shadow is not None:
            await shadow.shadow

    async def test_parallel_jev_runs_while_qwen_is_slow(self):
        shadow = self.make()
        qwen_started, release = asyncio.Event(), asyncio.Event()
        jev_seen, jev_release = asyncio.Event(), asyncio.Event()
        qwen_calls, jev_calls = [], []

        async def qwen(snapshot):
            qwen_calls.append(snapshot.window)
            qwen_started.set()
            await release.wait()
            return {"action": "computer", "goal": snapshot.text, "relation": "new"}

        async def jev(snapshot):
            jev_calls.append(snapshot.window)
            jev_seen.set()
            if len(jev_calls) == 1:
                await jev_release.wait()
            return "WAIT", .95

        shadow.interpret = qwen
        shadow.decide = jev
        self.feed(shadow, "打开日历", 1)
        await asyncio.wait_for(qwen_started.wait(), 1)
        await asyncio.wait_for(jev_seen.wait(), 1)
        self.feed(shadow, "打开日历并查看日程", 2)
        jev_release.set()
        await self.wait_for(lambda: len(jev_calls) == 2)
        self.assertEqual(qwen_calls, [1])
        release.set()
        await self.settle(shadow)
        self.assertEqual(qwen_calls[:2], [1, 2])
        self.assertEqual(jev_calls[:2], [1, 2])
        self.assertTrue(shadow.latest is not None)
        self.assertEqual(shadow.latest.plan["goal"], "打开日历并查看日程")

    async def test_slow_jev_keeps_only_one_inflight_and_marks_old_stale(self):
        shadow = self.make()
        first_started, release = asyncio.Event(), asyncio.Event()
        calls = []
        active = 0
        max_active = 0

        async def qwen(snapshot):
            return {"action": "computer", "goal": snapshot.text, "relation": "new"}

        async def jev(snapshot):
            nonlocal active, max_active
            calls.append(snapshot.window)
            active += 1
            max_active = max(max_active, active)
            try:
                if len(calls) == 1:
                    first_started.set()
                    await release.wait()
                return "WAIT", .9
            finally:
                active -= 1

        shadow.interpret = qwen
        shadow.decide = jev
        self.feed(shadow, "打开 B 站", 1)
        await asyncio.wait_for(first_started.wait(), 1)
        self.feed(shadow, "打开 B 站搜索显卡", 2)
        self.feed(shadow, "打开 B 站搜索固态硬盘", 3)
        release.set()
        await self.settle(shadow)
        self.assertLessEqual(max_active, 1)
        self.assertEqual(calls[:2], [1, 3])
        events = self.journal.of("jev_shadow")
        self.assertTrue(any(event.get("window") == 1 and event.get("stale") for event in events))
        self.assertTrue(any(event.get("window") == 3 and not event.get("stale") for event in events))
        self.assertFalse(any(event.get("window") == 2 for event in events))

    async def test_same_text_final_does_not_duplicate_an_inflight_jev(self):
        shadow = self.make()
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def qwen(snapshot):
            return {"action": "computer", "goal": snapshot.text, "relation": "new"}

        async def jev(snapshot):
            calls.append((snapshot.window, snapshot.final))
            started.set()
            await release.wait()
            return "WAIT", .9

        shadow.interpret = qwen
        shadow.decide = jev
        self.feed(shadow, "打开日历", 1)
        await asyncio.wait_for(started.wait(), 1)
        self.feed(shadow, "打开日历", 1, final=True)
        release.set()
        await self.settle(shadow)
        self.assertEqual(calls, [(1, False)])
        events = self.journal.of("jev_shadow")
        self.assertTrue(events)
        self.assertTrue(events[0]["stale"])

    async def test_old_turn_jev_cannot_promote_same_text_final_in_new_turn(self):
        shadow = self.make()
        started, release = asyncio.Event(), asyncio.Event()

        async def qwen(snapshot):
            return {"action": "computer", "goal": snapshot.text, "relation": "new"}

        async def jev(snapshot):
            if snapshot.turn == 1:
                started.set()
                await release.wait()
            return "START", .99

        shadow.interpret = qwen
        shadow.decide = jev
        self.feed(shadow, "打开日历", 1, turn=1)
        await asyncio.wait_for(started.wait(), 1)
        shadow.begin(2, 2)
        self.feed(shadow, "打开日历", 1, final=True, turn=2, epoch=2)
        release.set()
        await self.settle(shadow)
        old = [event for event in self.journal.of("jev_shadow") if event.get("turn") == 1]
        self.assertTrue(old)
        self.assertTrue(all(event.get("stale") for event in old))
        self.assertFalse(any(event.get("turn") == 1 and event.get("final") for event in self.journal.of("jev_shadow")))
        self.assertEqual(shadow.latest.turn, 2)

    async def test_jev_timeout_or_malformed_does_not_change_qwen_result(self):
        plans = []

        async def qwen(snapshot):
            plans.append(snapshot.text)
            return {"action": "computer", "goal": "打开设置", "relation": "new"}

        for error in (asyncio.TimeoutError(), ValueError("bad JEV")):
            with self.subTest(error=type(error).__name__):
                shadow = self.make()
                shadow.interpret = qwen
                shadow.decide = AsyncMock(side_effect=error)
                self.feed(shadow, "打开设置", 1, final=True)
                await self.settle(shadow)
                self.assertEqual(plans[-1], "打开设置")
                self.assertEqual(shadow.latest.plan["goal"], "打开设置")
                self.assertTrue(self.journal.of("jev_shadow"))
                self.assertEqual(self.journal.of("jev_shadow")[-1]["choice"], "unavailable")

    async def test_queued_partial_is_upgraded_before_submission(self):
        shadow = self.make()
        started, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def decide(sample):
            seen.append((sample.window, sample.final))
            started.set()
            await release.wait()
            return "WAIT", .99

        shadow.interpret = AsyncMock(return_value={"action": "chat"})
        shadow.revalidate = AsyncMock(return_value=True)
        shadow.decide = decide
        self.feed(shadow, "第一段", 1)
        await asyncio.wait_for(started.wait(), 1)
        self.feed(shadow, "第二段", 2)
        self.feed(shadow, "第二段", 3, final=True)
        release.set()
        await self.settle(shadow)
        self.assertEqual(seen, [(1, False), (3, True)])

    async def test_context_is_machine_only_and_changed_revision_invalidates_result(self):
        for include in (True, False):
            shadow = self.make()
            shadow.include_context = include
            dive = Dive(Mock(), None, "test")
            dive.interpret = AsyncMock(return_value={"action": "chat"})
            tasks = CallTasks(shadow, lambda _: Proposal("desktop"), dive=dive)
            tasks.scope = (1, 1)
            tasks.goal = Goal("desktop", tasks.scope, "private request", 30,
                              plan=dict(action="computer", text="private task", revision="private grant"))
            tasks.goal.worker = asyncio.get_running_loop().create_future()
            tasks.settle(tasks.goal, Receipt("interrupted", "private answer", "outcome_unknown",
                                            "execution", None, "private step"))
            started, release = asyncio.Event(), asyncio.Event()
            async def response():
                started.set()
                await release.wait()
                return {"answers": {"intent": {"type": "choice", "choice": "CANCEL", "confidence": .99}}}
            shadow.http = Mock()
            ctx = shadow.http.post.return_value
            ctx.__aenter__ = AsyncMock(return_value=Mock(json=response))
            ctx.__aexit__ = AsyncMock(return_value=False)
            self.feed(shadow, "查看状态", 1)
            await asyncio.wait_for(started.wait(), 1)
            state = shadow.http.post.call_args.kwargs["json"]["state"]
            self.assertNotIn("private", str(state))
            self.assertNotIn(tasks.goal.id, str(state))
            if include:
                self.assertEqual(state["task"]["status"], "interrupted")
                self.assertTrue(state["last_result"]["uncertain"])
                self.assertEqual(state["last_result"]["stage"], "execution")
            else:
                self.assertNotIn("task", state)
                self.assertNotIn("last_result", state)
            tasks.goal.revision += 1
            release.set()
            await self.settle(shadow)
            row = self.journal.of("jev_shadow")[-1]
            self.assertEqual(row["stale_reason"], "task")
            self.assertNotIn("private", str(row))
            self.assertEqual(tasks.goal.state, "interrupted")
            self.assertTrue(tasks.uncertain)
            await tasks.close()

    async def test_cancel_is_advisory_only_and_journal_omits_private_text(self):
        calls = []

        async def qwen(snapshot):
            return {"action": "chat", "goal": "回答", "relation": "new"}

        async def jev(snapshot):
            return "CANCEL", .99

        def on_update(snapshot, choice):
            calls.append(choice)
            return False

        shadow = self.make(on_update=on_update)
        shadow.interpret = qwen
        shadow.decide = jev
        self.feed(shadow, "这是一个私密取消请求", 1, final=True)
        await self.settle(shadow)
        self.assertEqual(shadow.latest.dispatched, False)
        self.assertNotIn("私密取消", json.dumps(self.journal.events, ensure_ascii=False))
        event = self.journal.of("jev_shadow")[-1]
        for key in ("turn", "speech_epoch", "window", "revision", "final", "choice", "stale", "milliseconds"):
            self.assertIn(key, event)
        self.assertEqual(event["choice"], "CANCEL")
        self.assertTrue(calls)
        self.assertTrue(all(choice is None or choice == "CHAT" for choice in calls))
        self.assertIn("CHAT", calls)

    async def test_off_disables_jev_and_legacy_keeps_one_worker(self):
        async def qwen(snapshot):
            return {"action": "computer", "goal": snapshot.text, "relation": "new"}

        calls = []

        async def jev(snapshot):
            calls.append(snapshot.text)
            return "WAIT", .9

        off = self.make(mode="off")
        off.interpret = qwen
        off.decide = jev
        self.feed(off, "打开日历", 1, final=True)
        await self.settle(off)
        self.assertFalse(self.journal.of("jev_shadow"))
        self.assertEqual(calls, [])

        legacy = self.make(mode="legacy")
        legacy.interpret = qwen
        legacy.decide = jev
        self.feed(legacy, "打开设置", 1, final=True)
        await self.settle(legacy)
        self.assertTrue(self.journal.of("jev_shadow"))
        self.assertEqual(self.journal.of("jev_shadow")[-1]["mode"], "legacy")

    async def test_close_cancels_parallel_jev_without_affecting_qwen(self):
        shadow = self.make()
        started, release = asyncio.Event(), asyncio.Event()
        qwen_done = asyncio.Event()

        async def qwen(snapshot):
            qwen_done.set()
            return {"action": "computer", "goal": "打开设置", "relation": "new"}

        async def jev(snapshot):
            started.set()
            await release.wait()
            return "WAIT", .9

        shadow.interpret = qwen
        shadow.decide = jev
        self.feed(shadow, "打开设置", 1, final=True)
        await asyncio.wait_for(started.wait(), 1)
        await shadow.close()
        self.assertTrue(qwen_done.is_set())
        self.assertTrue(shadow.closed)


if __name__ == "__main__":
    unittest.main()
