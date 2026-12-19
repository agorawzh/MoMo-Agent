"""Pipecat owns Qwen requests and the lifetime of each serial desktop tool."""
import asyncio
import json
import time

import httpx
from openai import APIConnectionError, APIStatusError, AsyncOpenAI
from pipecat.frames.frames import FunctionCallFromLLM, FunctionCallResultProperties
from pipecat.observers.function_call_observer import FunctionCallObserver
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.openai.llm import OpenAILLMService

from voice_decision import DIVE_POLICY, DIVE_SCHEMA, DecisionRequestRejected
from .tasks import Receipt


class DesktopTools(OpenAILLMService):
    """A validated goal is a tool call. Arguments and AX handles stay out of observer logs."""

    def __init__(self, tasks):
        super().__init__(
            api_key="local", base_url="http://127.0.0.1:17864/v1", run_in_parallel=False,
            settings=self.Settings(model="Qwen4-35B-A3B-FP8", temperature=0, max_tokens=320,
                                   system_instruction=DIVE_POLICY,
                                   extra={"reasoning_effort": "none"}))
        self.owner = tasks
        self.observer = FunctionCallObserver(include_arguments=False, include_results=False)
        self.observer.add_event_handler("on_function_call_event", self._event)
        self.register_function("desktop_task", self._desktop, timeout_secs=tasks.budget,
                               cancel_on_interruption=False)

    def create_client(self, *, api_key, base_url, **kwargs):
        # One bounded retry at final promotion owns the retry budget.
        # The loopback model bridge must never inherit a machine-wide HTTP proxy.
        return AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0,
                           http_client=httpx.AsyncClient(trust_env=False))

    async def predict(self, messages):
        try:
            async with asyncio.timeout(5):
                context = LLMContext(messages=[m for m in messages if m["role"] != "system"])
                value = await self.run_inference(context, response_schema=DIVE_SCHEMA)
        except APIStatusError as error:
            if error.status_code < 500:
                raise DecisionRequestRejected("Qwen request rejected") from error
            raise OSError("Qwen unavailable") from error
        except APIConnectionError as error:
            raise OSError("Qwen unavailable") from error
        return json.loads(value)

    async def _event(self, observer, event):
        self.owner.journal.event("desktop_tool", goal=event.tool_call_id, state=event.kind.value)
        goal = self.owner.goal
        if goal and goal.id == event.tool_call_id and goal.state == "running":
            if event.kind.value in ("function_call_failed", "function_call_timed_out", "function_call_cancelled"):
                self.owner.settle(goal, Receipt("expired" if event.kind.value.endswith("timed_out") else
                                                "interrupted", "", event.kind.value))

    async def submit(self, goal):
        # No model-supplied IDs or raw inputs are accepted as grants.
        if self.owner.goal is goal and goal.state == "running":
            await self.run_function_calls([FunctionCallFromLLM(
                function_name="desktop_task", tool_call_id=goal.id, arguments={},
                context=self.owner.dive.context)])

    async def _desktop(self, params):
        goal = self.owner.goal
        if not goal or goal.id != params.tool_call_id or goal.state != "running" or self.owner.closed:
            await params.result_callback({"status": "superseded"}, properties=FunctionCallResultProperties(run_llm=False))
            return
        await params.result_callback({"status": "running"}, properties=FunctionCallResultProperties(
            is_final=False, run_llm=False))
        if self.owner.goal is not goal or goal.state != "running":
            receipt = Receipt("superseded", "")
        else:
            # The Pipecat timeout bounds a call. A revision or continuation
            # also inherits the original desktop operation's earlier deadline.
            remaining = goal.deadline - time.monotonic()
            receipt = Receipt("expired", "", "deadline")
            if remaining > 0:
                try:
                    async with asyncio.timeout(remaining):
                        result = await self.owner.execute(goal)
                    if time.monotonic() < goal.deadline:
                        receipt = result
                except TimeoutError:
                    pass
        self.owner.settle(goal, receipt)
        await params.result_callback({"status": receipt.state, "reason": receipt.reason},
                                     properties=FunctionCallResultProperties(run_llm=False))
