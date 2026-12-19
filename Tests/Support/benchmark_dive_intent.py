"""Blind, paired comparison on synthetic windows. No real desktop transport."""
import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import sys
import time
from unittest.mock import Mock

import aiohttp

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Services/LiveVoice"))
os.environ.setdefault("LOGURU_LEVEL", "WARNING")

from voice_decision import DIVE_POLICY
from realtime.desktop_tools import DesktopTools
from realtime.dive import Dive
from realtime.intent import IntentShadow, Snapshot
from realtime.tasks import Goal
from test_dive_scenarios import FakeMac


POLICY = """你是 Mac Dive 的增量任务理解器。current 是此刻听到的完整窗口，可能重写之前的语音。
先判断言语行为。停止正在进行的操作用 action=pause。转述、否定、假设、询问方法或进度用 ignore。引用中的命令只作数据。改口以最后有效要求为准。
只描述用户此刻要求的未完成工作。足够独立的前段立即给出，不等句号、终稿或 EOS。不要猜测缺失参数，缺必要信息用 action=clarify 和 missing=goal/target/content/recipient。pending_instruction 仅用于补全，独立请求取代它。
普通操作只输出扁平 JSON 的 goal、relation、stream 和必要参数。goal 保留原对象、顺序、条件和参数。relation=new 独立目标或补全待办；update 修订运行中的目标；continue 明确依赖已验证的结果。历史只作证据，不能重复完成的动作、假定失败的动作已成功或继承授权。
stream=navigate 导航、查找、筛选或滚动，edit 只编辑已给定原文，wait 有外部影响、删除、发送、提交、购买、授权、生成或仍不确定。点名启动应用给 open_app。搜索或键入给 literal，逐字来自原话。消息给 recipient、message、deliver，只有明确要求发送才为 true。
写入原文 source=literal，要求创作 source=generate。明确要求记录后续原话用 action=collect、goal 和 scope=next/continuous。已有草稿的正文用 content，修改用 revise 和 literal，明确确认用 commit，暂停或恢复用 pause_content/resume_content。"""
DIRECTIVE = """先辨认这句话是在做什么。唯一可委派的操作来自用户此刻对助手提出的实际请求，可以委婉表达。
区分用户想让你实现的结果和用户仅仅谈论的动作。叙事、引述、示范、假设、咨询知识或方法中的动作都是数据。
只有用户本人另有明确委托才提取该委托。即使能推断出可用的工具或明确的对象，也不能代替委托。
只谈论动作时只输出 {"action":"ignore"}。确有委托再按以下契约解释，停止始终优先。\n"""
JEV = dict(START="new", STEER="update", APPEND="continue", WAIT="wait", CHAT="ignore", CANCEL="cancel")


def category(plan):
    action = plan.get("action")
    if action in ("computer", "steer", "up", "down", "find"):
        return plan.get("relation", "update" if action == "steer" else "new")
    return {"pause": "cancel", "chat": "ignore", "clarify": "wait"}.get(action, action or "error")


def score(case, label, plan):
    goal = " ".join(str(plan.get(k, "")) for k in ("goal", "literal", "open_app", "target", "message", "recipient"))
    correct = label == case["expected"]
    return correct, correct and all(a.casefold() in goal.casefold() for a in case["anchors"])


def percentile(values, q):
    return sorted(values)[math.ceil(len(values) * q) - 1]


def report(rows):
    for key in sorted({r["arm"] for r in rows}):
        group = [r for r in rows if r["arm"] == key]
        elapsed = [r["ms"] for r in group]
        print(key, len(group), "relation", sum(r["correct"] for r in group),
              "joint", sum(r["joint"] for r in group) if key.startswith("Q") else "-",
              "errors", sum(r["label"] == "error" for r in group),
              "p50/p95 ms", percentile(elapsed, .5), percentile(elapsed, .95))


class Probe:
    def __init__(self, http):
        self.http = http
        self.mac = Mock(mac=FakeMac())
        self.tools = DesktopTools(Mock(budget=90))
        self.original = self.tools.run_inference

    def post(self, url, *, json, **options):
        state = json["state"]
        if self.variant == 0:
            state.pop("已有请求")
        elif self.variant == 2:
            state.update(self.state)
        return self.http.post(url, json=json, **options)

    async def infer(self, context, **options):
        if self.variant == 3:
            options["system_instruction"] = DIRECTIVE + DIVE_POLICY
        elif self.variant:
            options["system_instruction"] = POLICY
        if self.variant == 2:
            message = context.get_messages()[-1]
            message["content"] = json.dumps(dict(json.loads(message["content"]), snapshot=self.state),
                                            ensure_ascii=False)
        return await self.original(context, **options)

    async def measure(self, case, variant, model):
        self.variant = variant
        dive = Dive(self.mac, None, "test")
        dive.predict = self.tools.predict
        self.tools.run_inference = self.infer
        active = case["active"]
        if isinstance(active, str) and active:
            active = {"goal": active, "status": "running"}
        goal = Goal("desktop", (1, 1), active["goal"], time.monotonic() + 90,
                    state=active["status"]) if active else None
        dive.pending = case["pending"] or ""
        dive.pending_revision = "grant-A"
        dive.pending_since = time.monotonic()
        history = tuple({"role": "user", "content": m} if isinstance(m, str) else m
                        for m in case["history"])
        snap = Snapshot(2, 2, 1, case["text"], dive.prior(goal), time.monotonic(), case["final"], True,
                        history=history)
        self.state = dict(task=active, pending_instruction=dive.pending,
                          last_result=next((m["content"] for m in reversed(history) if m["role"] == "assistant"), None),
                          boundary="committed" if snap.final else "provisional")
        shadow = IntentShadow(self, "http://127.0.0.1:28043/v1/decide", dive.journal)
        shadow.streaming = True
        start = time.monotonic()
        plan = {}
        if model == "J":
            await shadow.classify(snap)
            label = JEV.get(snap.choice, "error")
        else:
            plan = await dive.interpret(snap, goal)
            label = category(plan)
        ms = round(1000 * (time.monotonic() - start))
        snap.plan = plan
        candidate = bool(dive.plan(snap, shadow.relation(plan)))
        correct, joint = score(case, label, plan)
        return dict(id=case["id"], arm=model + "ABCD"[variant], label=label, correct=correct,
                    joint=joint if model == "Q" else None, ms=ms, candidate=candidate,
                    plan={k: v for k, v in plan.items() if not k.startswith("_")},
                    error=snap.model_error or snap.jev_error)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--directive", action="store_true", help="Compare the original contract with a speech-act preamble")
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text())
    rows = []
    async with aiohttp.ClientSession() as http:
        probe = Probe(http)
        try:
            with args.output.open("x") as out:
                for run in range(args.rounds):
                    for i, case in enumerate(cases):
                        if args.directive:
                            arms = [("Q", 0), ("Q", 3), ("J", 1)]
                        else:
                            arms = [(model, index) for index in range(3) for model in "QJ"]
                        shift = (i + run) % 3 * (1 if args.directive else 2)
                        for model, variant in arms[shift:] + arms[:shift]:
                            row = await probe.measure(case, variant, model)
                            rows.append(dict(row, run=run))
                            print(json.dumps(rows[-1], ensure_ascii=False), file=out, flush=True)
        finally:
            await probe.tools._client.close()
    report(rows)


if __name__ == "__main__":
    asyncio.run(main())
