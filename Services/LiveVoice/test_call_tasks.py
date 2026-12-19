"""Exercise task ownership without registering any site or OS command."""
import asyncio
import unittest
from importlib.util import find_spec
from unittest.mock import AsyncMock, Mock

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat tests")

from pipecat.frames.frames import InterruptionFrame, TranscriptionFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.workers.runner import WorkerRunner
from realtime.intent import IntentShadow
from realtime.tasks import CallTasks, Proposal, Receipt


class CallTaskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.intent = IntentShadow(None, "", Mock())
        self.release = asyncio.Event()
        self.started = asyncio.Event()
        self.operations = []

        async def execute(goal):
            self.operations.append(goal.id)
            self.started.set()
            await self.release.wait()
            return Receipt("verified", "报告已生成。")

        def resolve(text):
            return {"生成报告": Proposal("report"), "播放音乐": Proposal("music")}.get(text)

        self.tasks = CallTasks(self.intent, resolve, execute)
        self.tasks.begin(1, 1)
        self.addAsyncCleanup(self.tasks.close)

    async def say(self, turn, text, choice):
        self.tasks.begin(turn, turn)
        self.intent.decide = AsyncMock(return_value=(choice, .99))
        self.intent.observe(dict(turn_id=turn, speech_epoch=turn, window_id=1, sentence_text=text,
                                 alignment_valid=True, asr_final=True))
        if self.intent.worker:
            await self.intent.worker

    async def start(self):
        await self.say(1, "生成报告", "START")
        await asyncio.wait_for(self.started.wait(), 1)
        return self.tasks.goal

    async def test_append_steer_and_chat_preserve_identity_deadline_and_completion(self):
        goal = await self.start()
        original = (goal.id, goal.deadline)
        await self.say(2, "加一张表", "APPEND")
        await self.say(3, "改用柱状图", "STEER")
        await self.say(4, "现在几点", "CHAT")
        self.assertIsNone(await self.tasks.reply())
        await self.say(5, "我还想", "WAIT")
        self.assertIn("改用柱状图", self.intent.latest.prior)
        self.assertNotIn("现在几点", self.intent.latest.prior)
        self.assertIs(self.tasks.goal, goal)
        self.assertEqual(original, (goal.id, goal.deadline))
        self.assertEqual(goal.updates, {(2, 2): "加一张表", (3, 3): "改用柱状图"})
        self.assertEqual(goal.revision, 3)
        self.assertEqual(self.operations, [goal.id])
        self.release.set()
        await goal.worker
        self.assertEqual(goal.state, "verified")
        self.assertEqual(goal.receipt.message, "报告已生成。")

    async def test_interrupting_playout_does_not_cancel_work_but_hangup_does(self):
        worker = PipelineWorker(Pipeline([self.tasks]), idle_timeout_secs=None, enable_rtvi=False)
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        running = asyncio.create_task(runner.run())
        classified = asyncio.Event()

        async def classify(snapshot):
            if snapshot.turn == 2:
                classified.set()
                return "WAIT", .99
            return "START", .99

        self.intent.decide = classify

        def transcript(turn, text):
            event = dict(turn_id=turn, speech_epoch=turn, window_id=1, sentence_text=text,
                         alignment_valid=True, asr_final=True)
            return TranscriptionFrame(text=text, user_id="user", timestamp="0", result=event, finalized=True)

        try:
            await worker.queue_frame(transcript(1, "生成报告"))
            await asyncio.wait_for(self.started.wait(), 2)
            goal = self.tasks.goal
            self.tasks.begin(2, 2)
            await worker.queue_frame(InterruptionFrame())
            await worker.queue_frame(transcript(2, "等我想想"))
            await asyncio.wait_for(classified.wait(), 2)
            self.assertFalse(goal.worker.done())
        finally:
            await worker.cancel()
            await asyncio.wait_for(running, 4)
        self.assertEqual(goal.state, "closed")
        self.assertTrue(goal.worker.cancelled())

    async def test_new_turn_stop_preempts_model(self):
        goal = await self.start()
        await self.say(2, "停一下", "WAIT")
        self.intent.decide.assert_not_awaited()
        self.assertIn("停止", await self.tasks.reply())
        self.assertEqual(goal.state, "cancelled")

    async def test_new_target_retires_old_goal_and_late_receipt_cannot_win(self):
        async def late(goal):
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                return Receipt("verified", "迟到的结果")

        self.tasks.execute = late
        old = await self.start()
        await self.say(2, "播放音乐", "STEER")
        await old.worker
        self.assertEqual(old.state, "superseded")
        self.assertIsNone(old.receipt)
        self.assertIs(self.tasks.goal, old)

    async def test_reply_interruption_does_not_own_goal(self):
        goal = await self.start()
        reply = asyncio.create_task(self.tasks.reply())
        await asyncio.sleep(0)
        reply.cancel()
        await asyncio.gather(reply, return_exceptions=True)
        self.assertFalse(goal.worker.done())
        self.release.set()
        self.assertEqual(await self.tasks.reply(), "报告已生成。")

    async def test_same_action_across_turns_never_restarts_running_goal(self):
        goal = await self.start()
        await self.say(2, "生成报告", "START")
        self.assertIs(goal, self.tasks.goal)
        self.assertEqual(self.operations, [goal.id])

    async def test_deadline_is_not_extended_by_an_update(self):
        self.tasks.budget = .1
        goal = await self.start()
        await self.say(2, "加上日期", "APPEND")
        await asyncio.wait_for(goal.worker, 1)
        self.assertEqual(goal.state, "expired")
        self.assertIn("超时", await self.tasks.reply())

    async def test_sealed_response_rejects_late_decision(self):
        async def late(snapshot):
            await self.release.wait()
            return "START", .99

        self.intent.decide = late
        self.intent.observe(dict(turn_id=1, speech_epoch=1, window_id=1, sentence_text="生成报告",
                                 alignment_valid=True, asr_final=True))
        self.assertIsNone(await self.tasks.reply())
        self.release.set()
        await self.intent.worker
        self.assertIsNone(self.tasks.goal)

    async def test_shadow_never_invokes_a_tool(self):
        self.tasks.execute = None
        await self.say(1, "生成报告", "START")
        self.assertTrue(self.tasks.reported)
        self.assertIsNone(self.tasks.goal)
        self.assertFalse(self.operations)

    async def test_final_stop_does_not_wait_for_semantic_eos(self):
        goal = await self.start()
        self.tasks.begin(2, 2)
        self.tasks.check_final(dict(turn_id=2, speech_epoch=2, sentence_text="停一下", alignment_valid=True))
        await asyncio.gather(goal.worker, return_exceptions=True)
        self.assertTrue(goal.worker.cancelled())

    async def test_corrected_final_rejects_prediction_before_eos(self):
        self.intent.decide = AsyncMock(return_value=("START", .99))
        for window in (1, 2):
            self.intent.observe(dict(turn_id=1, speech_epoch=1, window_id=window, sentence_text="生成报告",
                                     alignment_valid=True, asr_final=False))
            self.tasks.since -= .25
        self.tasks.check_final(dict(turn_id=1, speech_epoch=1, sentence_text="不要生成报告", alignment_valid=True))
        await self.intent.worker
        self.assertFalse(self.operations)
        self.assertIsNone(self.tasks.goal)
