"""Exercise the real Pipecat tool runner, replacing only HTTP and desktop side effects."""
import asyncio
import json
import time
import unittest
from importlib.util import find_spec
from unittest.mock import AsyncMock, Mock, patch

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Pipecat replay dependencies required")

import httpx
from pipecat.workers.runner import WorkerRunner
from realtime.dive import Dive
from realtime.intent import IntentShadow
from realtime.pipeline import VoicePipeline
from realtime.tasks import CallTasks, Goal, Receipt


class DesktopToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dive = Dive(Mock(), None, "fixture")
        self.intent = IntentShadow(None, "", Mock())
        self.execute = AsyncMock(return_value=Receipt("verified", ""))
        self.tasks = CallTasks(self.intent, self.dive.resolve, self.execute, budget=1, dive=self.dive)
        self.pipe = VoicePipeline(None, AsyncMock(), {}, 1, None, tasks=self.tasks)
        self.tools = self.tasks.tools
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(self.pipe.worker)
        self.running = asyncio.create_task(runner.run())
        async with asyncio.timeout(3):
            while self.pipe.worker.started_at is None:
                await asyncio.sleep(.005)

    async def asyncTearDown(self):
        await self.tasks.close()
        await self.pipe.worker.cancel()
        await asyncio.wait_for(self.running, 3)

    async def test_qwen_client_has_one_http_attempt_and_classifies_permanent_errors(self):
        for status, kind in [(401, ValueError), (429, ValueError), (503, OSError)]:
            async def respond(request, **kwargs):
                return httpx.Response(status, request=request, json={"error": {"message": "fixture"}})
            with patch.object(self.tools._client._client, "send", side_effect=respond) as send:
                with self.assertRaises(kind):
                    await self.tools.predict([{"role": "user", "content": "测试"}])
                self.assertEqual(send.await_count, 1)

    async def test_field_value_confirmation_uses_only_current_speech(self):
        choice = dict(goal="填写字段", field="标题", source="generate", stream="edit")
        for final, value, accepted in [(True, "春季报告", True), (False, "春季报告", False),
                                       (True, "虚构内容", False), (True, "", False)]:
            payload = dict(memory={"speech": {"semantic_eos": final}}, history=["old private text"],
                           current="把春季报告填到标题里")
            with patch.object(self.tools, "run_inference",
                              side_effect=[json.dumps(choice), json.dumps({"literal": value})]) as infer:
                result = await self.tools.predict([dict(role="user", content=json.dumps(payload))])
                self.assertEqual(result.get("literal"), value if accepted else None)
                self.assertEqual(infer.await_count, 2 if final else 1)
                if final:
                    self.assertNotIn("old private text", str(infer.call_args.args[0].get_messages()))

    async def test_recipient_assignment_is_not_a_delivery(self):
        payload = dict(memory={"speech": {"semantic_eos": True}}, history=["old private text"],
                       current="收件人是测试邮箱")
        messages = [dict(role="user", content=json.dumps(payload))]
        choice = dict(goal="填写收件人", recipient="测试邮箱")
        for label, value, allowed in [("收件人", "测试邮箱", True), ("签名", "测试邮箱", False),
                                      ("收件人", "别的邮箱", False)]:
            with patch.object(self.tools, "run_inference", side_effect=[
                    json.dumps(choice), json.dumps(dict(field=label, literal=value))]) as infer:
                result = await self.tools.predict(messages)
                self.assertEqual(result.get("field"), label if allowed else None)
                self.assertNotIn("old private text", str(infer.call_args.args[0].get_messages()))
                if allowed:
                    self.assertNotIn("recipient", result)
                    self.assertEqual(result["literal"], value)
        with patch.object(self.tools, "run_inference", return_value=json.dumps(dict(choice, deliver=True))) as infer:
            self.assertTrue((await self.tools.predict(messages))["deliver"])
            infer.assert_awaited_once()

    async def submit(self, seconds):
        goal = self.tasks.goal = Goal("desktop", (1, 1), "fixture", time.monotonic() + seconds,
                                      plan=dict(text="fixture", revision="grant", action="computer", delivery={}))
        goal.worker = asyncio.get_running_loop().create_future()
        await self.tools.submit(goal)
        return goal

    async def test_expired_revision_cannot_accept_late_result_and_next_tool_runs(self):
        cleanup = asyncio.Event()

        async def late(goal):
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                cleanup.set()
                return Receipt("verified", "")

        self.execute.side_effect = late
        first = await self.submit(.05)
        await asyncio.wait_for(first.worker, 2)
        self.assertTrue(cleanup.is_set())
        self.assertEqual(first.state, "expired")
        self.assertIn(("grant", "fixture"), self.tasks.uncertain)
        self.assertTrue(any(event.args[0] == "call_task" and event.kwargs.get("state") == "expired"
                            for event in self.tasks.journal.event.call_args_list))
        self.execute.side_effect = None
        second = await self.submit(.5)
        await asyncio.wait_for(second.worker, 2)
        self.assertEqual(second.state, "verified")

    async def test_cancel_by_id_retires_tool_and_keeps_worker_alive(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def block(goal):
            started.set()
            try:
                await asyncio.sleep(2)
            finally:
                stopped.set()

        self.execute.side_effect = block
        first = await self.submit(1)
        await asyncio.wait_for(started.wait(), 1)
        self.tasks.stop()
        await asyncio.wait_for(stopped.wait(), 1)
        self.assertEqual(first.state, "cancelled")
        self.assertFalse(self.pipe.worker.has_finished())
        self.execute.side_effect = None
        second = await self.submit(.5)
        await asyncio.wait_for(second.worker, 2)
        self.assertEqual(second.state, "verified")
