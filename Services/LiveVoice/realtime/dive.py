"""Direct desktop adapter for Pipecat. No personal retrieval or assistant tools."""

import asyncio
from http.client import IncompleteRead
import re

import computer_agent
import desktop_loop
import voice_decision

from .tasks import Proposal, Receipt

ERRORS = (OSError, IncompleteRead, ValueError, KeyError, TypeError, IndexError)


def named_app(text):
    # Preserve an explicit first clause as ASR adds the rest of the instruction.
    if re.search(r"别|不要|取消|算了|改成|换成|停下|能否|[?？吗]", text):
        return None
    clause = re.split(r"[，,。]|然后|接下来", text.strip(), maxsplit=1)[0]
    match = re.fullmatch(r"(?:请|帮我|麻烦|你|给我){0,5}打开(?:一下)?\s*([\w -]{2,48})[！!]*", clause)
    return match[1].strip() if match else None


class Dive:
    def __init__(self, calls, http, call):
        self.calls, self.http, self.call = calls, http, call
        self.journal = calls.journal(call)
        self.history = []

    @staticmethod
    def resolve(text):
        # The name is evidence for stability only. The bridge must independently
        # confirm the exact installed bundle and a direct grant.
        app = named_app(text)
        return Proposal("desktop", evidence=app)

    @staticmethod
    def veto(text):
        # Explicit refusal takes precedence even if both inference results say START.
        return bool(re.match(r"^(?:请|你|先|还是|那|嗯|，|\s)*(?:别(?:动|弄|开|做|发|再|继续)|不要|不用|取消|算了|停止操作)", text))

    async def interpret(self, snapshot, goal):
        app = named_app(snapshot.text)
        running = goal is not None and goal.state == "running"
        tools = dict(computer=True, steer=running, navigation=False, browse=False, resume=False, review=False)
        messages = [*self.history, {"role": "user", "content": snapshot.text}]
        tasks = []
        if goal and goal.state in ("running", "verified"):
            tasks.append({"goal": goal.summary(), "status": goal.state})
        context = {"running_goal": goal.summary()} if running else {}

        async def grant():
            try:
                return await asyncio.to_thread(self.calls.mac, "/desktop/status", dict(id=self.call, app=app))
            except ERRORS:
                return {}

        try:
            decision, status = await asyncio.gather(
                asyncio.to_thread(voice_decision.decide, self.http, messages, context, tasks, tools), grant())
            # Never allow model fields to manufacture a grant or an app name.
            decision.pop("_grant", None)
            decision.pop("_app", None)
            revision = status.get("revision")
            if status.get("direct") is True and isinstance(revision, str) and revision:
                decision["_grant"] = revision
                if (app and status.get("app") == app and decision["action"] == "computer"
                        and app.casefold() in decision["goal"].casefold()):
                    decision["_app"] = app
            return decision
        except ERRORS as error:
            self.journal.event("dive_decision_error", reason=type(error).__name__)
            return {}

    def plan(self, snapshot, choice):
        decision = snapshot.plan or {}
        action = decision.get("action")
        if choice not in ("START", "APPEND", "STEER") or not decision.get("_grant"):
            return None
        if action not in ("computer", "browse", "steer", "up", "down", "find"):
            return None
        preview = None
        if not snapshot.final:
            preview = decision.get("_app")
            if not preview or action != "computer" or choice != "START":
                return None
        delivery = decision.get("delivery", {})
        if action in ("up", "down", "find"):
            # These decisions have no validated goal field.
            decision = {**decision, "goal": snapshot.text}
        if action in ("up", "down") and not 1 <= decision.get("count", 1) <= 5:
            return None
        if delivery.get("deliver") and not re.search(r"发给|发送|发一?条|发消息", snapshot.text):
            return None
        target = decision.get("goal") or snapshot.text
        target = target.removeprefix("任务：").strip()
        if not target:
            return None
        if preview:
            target = "打开" + preview
        elif target != snapshot.text:
            target = f"任务：{target}\n本轮原话：{snapshot.text}"
        if len(target.encode()) > 4096:
            return None
        return dict(text=target, revision=decision["_grant"],
                    app=preview, delivery=delivery, action=action, count=decision.get("count", 1))

    def reply(self, snapshot, goal):
        # Empty string consumes the turn silently; None allows a spoken chat response.
        if not snapshot:
            return ""
        plan = snapshot.plan or {}
        text = snapshot.text
        self.history = [*self.history[-9:], {"role": "user", "content": text}]
        if voice_decision.progress_check(text) or plan.get("action") == "progress":
            if not goal:
                return "本次通话还没有电脑任务。"
            if goal.state == "running":
                return "还在操作，结果尚未核实。"
            if goal.receipt and goal.state == "verified":
                return goal.receipt.message or "操作已核实完成。"
            return "操作已停止，结果尚未核实。"
        if plan.get("action") == "clarify":
            return voice_decision.QUESTIONS.get(plan.get("missing"), "你希望我具体做什么？")
        if plan.get("action") == "confirm":
            return "可以看到当前共享的屏幕。" if plan.get("_grant") else "目前没有可用的整屏操作授权。"
        if plan.get("action") in ("chat", "observe") and snapshot.choice != "CANCEL":
            return None
        return ""

    async def observation(self, snapshot):
        decision = snapshot.plan or {}
        if decision.get("action") != "observe":
            return None
        revision = decision.get("_grant")
        if revision:
            try:
                image = await asyncio.to_thread(self.calls.mac, "/desktop/observe",
                                                dict(id=self.call, revision=revision))
                if image.get("status") == "ok" and image.get("scope") == "display" and image.get("jpeg"):
                    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image["jpeg"]}}
            except ERRORS as error:
                self.journal.event("dive_observation_error", reason=type(error).__name__)
        return False

    def drive(self, turn, mode, goal, plan):
        # Drain the legacy generator locally. Its acknowledgements and terminal
        # text are not speech events; only the structured receipt crosses back.
        for _ in computer_agent.run(self.calls, self.http, self.call, turn, {}, mode,
                                    deadline=goal.deadline, preview_app=plan["app"]):
            pass

    async def execute(self, goal):
        mode = "start"
        while True:
            plan = goal.plan
            turn = desktop_loop.Turn(goal.id, computer=True, live=True, goal=plan["text"],
                                     revision=plan["revision"], delivery=plan["delivery"].copy())
            if plan["action"] in ("up", "down"):
                turn.scroll_direction = plan["action"]
                turn.scroll_count = plan["count"]
            turn.ready.set()
            worker = asyncio.create_task(asyncio.to_thread(self.drive, turn, mode, goal, plan))

            def invalidate():
                turn.cancelled.set()
                # A Mac exchange must settle before steer. An obsolete visual
                # inference can finish in its thread without blocking the next one.
                if turn.deciding.is_set():
                    worker.cancel()

            goal.invalidate = invalidate
            self.journal.event("dive_dispatch", goal=goal.id, revision=goal.revision,
                               mode=mode, preview=bool(plan["app"]))
            try:
                await worker
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or goal.plan is plan:
                    turn.cancelled.set()
                    await asyncio.to_thread(desktop_loop.cancel, self.calls, self.call, turn)
                    raise
            finally:
                goal.invalidate = None
            if goal.plan is not plan and turn.cancelled.is_set():
                if turn.delivery.get("submitted") or goal.plan["revision"] != turn.revision:
                    await asyncio.to_thread(desktop_loop.cancel, self.calls, self.call, turn)
                    return Receipt("unverified", "")
                mode = "steer"
                continue
            status = turn.status
            if status == "finished":
                status = "verified" if turn.verified else "unverified"
            return Receipt(status, turn.answer if turn.verified else "")
