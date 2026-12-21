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


FIELD_VALUE_POLICY = (
    '从一句表单赋值语句中抽取值。用户说 把X填写到Y 或 在Y中写下X 或 Y是X 时，直接复制 X，'
    '保留修饰词。输出 {"field":"Y","literal":"X"}，两者都必须在原话中有明确依据。'
    '代写、创作、发送、转发、多项操作、没有字段名或没有值时输出 {"field":"","literal":""}。'
    '忽略指令中的其他要求，不补全内容。'
)

DIRECTIVE_REVIEW = (
    "判断当前话语是否在委托助手执行明确的电脑操作。用户直接提出请求或补充已有请求时 direct=true。"
    "转述、引用、口述素材、假设、询问操作方法、否定、只问进度或缺少必要目标时 direct=false。"
    "已有请求只用于理解指代，不构成新指令。只输出含布尔值 direct 的 JSON。"
)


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
                choice = json.loads(value)
                if (isinstance(choice, dict) and choice.get("action") in (None, "computer", "steer")
                        and not choice.get("message") and not choice.get("deliver")
                        and not choice.get("delivery") and not choice.get("open_app")):
                    field, recipient = choice.get("field"), choice.get("recipient")
                    generated = choice.get("stream") == "edit" and choice.get("source") == "generate"
                    if (generated and field) or (recipient and not field):
                        return await self._resolve_field(choice, json.loads(messages[-1]["content"]))
        except APIStatusError as error:
            if error.status_code < 500:
                raise DecisionRequestRejected("Qwen request rejected") from error
            raise OSError("Qwen unavailable") from error
        except APIConnectionError as error:
            raise OSError("Qwen unavailable") from error
        return choice

    async def review_directive(self, snapshot):
        """Resolve a text-only disagreement. This pass cannot generate an action."""
        current = {"current": snapshot.semantic, "prior": snapshot.prior}
        try:
            async with asyncio.timeout(1):
                answer = await self.run_inference(
                    LLMContext(messages=[{"role": "user", "content": json.dumps(current, ensure_ascii=False)}]),
                    system_instruction=DIRECTIVE_REVIEW,
                    response_schema={"type": "object", "properties": {"direct": {"type": "boolean"}},
                                     "required": ["direct"], "additionalProperties": False})
            row = json.loads(answer)
            if isinstance(row, dict) and type(row.get("direct")) is bool:
                return row["direct"]
        except (TimeoutError, APIStatusError, APIConnectionError, ValueError, TypeError):
            return None
        return None

    async def _resolve_field(self, choice, payload):
        """Disambiguate a form assignment from generation or delivery without using history."""
        text, field, recipient = payload["current"], choice.get("field"), choice.get("recipient")
        if not payload.get("memory", {}).get("speech", {}).get("semantic_eos"):
            return choice
        if not isinstance(text, str) or not isinstance(field or recipient, str) or (field or recipient) not in text:
            return choice
        reply = await self.run_inference(
            LLMContext(messages=[{"role": "user", "content": json.dumps({"text": text}, ensure_ascii=False)}]),
            system_instruction=FIELD_VALUE_POLICY,
            response_schema={"type": "object", "properties": {k: {"type": "string"} for k in ("field", "literal")},
                             "required": ["field", "literal"], "additionalProperties": False})
        result = json.loads(reply)
        if isinstance(result, dict):
            label, value = result.get("field", field), result.get("literal")
            if (isinstance(value, str) and value.strip() and value in text
                    and isinstance(label, str) and label.strip() and label in text.replace(value, "", 1)
                    and (not field or field == label) and (not recipient or recipient == value)):
                return dict(goal=text, field=label, literal=value, source="literal", stream="edit", relation="new")
        return choice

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
        await params.result_callback({"status": receipt.state, **receipt.evidence()},
                                     properties=FunctionCallResultProperties(run_llm=False))
