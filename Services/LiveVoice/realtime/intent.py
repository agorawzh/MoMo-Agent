"""Bounded JEV inference. No task or execution state lives here."""

import asyncio
from dataclasses import dataclass
import math
import time

import aiohttp
from voice_decision import emergency_stop


QUESTIONS = {
    "intent": {
        "type": "choice",
        "instructions": "判断用户此刻对电脑操作的意图。若同时包含多个请求，以最后的变更为准。",
        "criteria": {
            "WAIT": "还没说完，缺少操作或目标",
            "CHAT": "聊天、转述、否定、假设或询问方法",
            "START": "要求开始新操作",
            "APPEND": "给已有操作追加条件",
            "STEER": "改口替换原目标或条件",
            "CANCEL": "停止或撤销正在做的操作",
        },
    },
}


@dataclass
class Snapshot:
    turn: int
    epoch: int
    window: int
    text: str
    prior: str
    received: float
    final: bool
    valid: bool
    choice: str | None = None
    confidence: float | None = None
    plan: dict | None = None
    local_reason: str | None = None
    outcome: str | None = None
    command: str | None = None


def parse_choice(response):
    answer = response["answers"]["intent"]
    choice = answer["choice"]
    confidence = answer["confidence"]
    if answer["type"] != "choice" or choice not in QUESTIONS["intent"]["criteria"]:
        raise ValueError("invalid intent")
    if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("invalid confidence")
    return choice, confidence


class IntentShadow:
    """One running request and one replaceable pending snapshot per call."""

    def __init__(self, http, url, journal, *, on_update=None):
        self.http = http
        self.url = url
        self.journal = journal
        self.latest = self.pending = self.worker = None
        self.previous = ""
        self.scope = None
        self.revision = 0
        self.closed = False
        self.on_update = on_update
        self.interpret = None

    def begin(self, turn, epoch, *, prior=None):
        if self.scope == (turn, epoch):
            return
        self.scope = (turn, epoch)
        if prior is not None or self.interpret:
            self.previous = prior or ""
        self.latest = self.pending = None

    def observe(self, event):
        if self.closed or self.scope != (event["turn_id"], event["speech_epoch"]):
            return
        text = event["sentence_text"].strip()
        final = event["asr_final"]
        previous = self.latest
        if previous and (previous.final or event["window_id"] < previous.window):
            return
        if previous and event["window_id"] == previous.window and not final:
            return
        stop = emergency_stop(text)
        prior = previous.prior if previous else self.previous
        if final:
            self.previous = "" if stop else text[-160:]
        now = time.monotonic()
        valid = bool(text) and not stop and len(text) <= 512 and event.get("alignment_valid") is not False
        if valid and previous and not previous.local_reason and text == previous.text and previous.valid:
            # Same partial promoted to final: retain the in-flight decision.
            previous.window = event["window_id"]
            previous.final = final
            if final:
                self.journal.event("intent_final", turn=previous.turn, revision=self.revision)
            if self.on_update:
                self.on_update(previous, None)
            if previous.choice == "START" or (final and previous.choice and self.interpret):
                self.log(previous, self.revision, previous.choice, "cached", confidence=previous.confidence)
            return
        self.revision += 1
        snapshot = Snapshot(*self.scope, event["window_id"], text, prior, now, final, valid)
        self.latest = snapshot
        self.pending = None
        if self.on_update:
            self.on_update(snapshot, None)
        if snapshot.local_reason and not stop:
            self.log(snapshot, self.revision, "WAIT", "local")
            return
        if not valid:
            self.log(snapshot, self.revision, "CANCEL" if stop else "WAIT", "local")
            return
        self.pending = snapshot
        if not self.worker or self.worker.done():
            self.worker = asyncio.create_task(self.run())

    async def decide(self, snapshot):
        payload = {"state": {"已有请求": snapshot.prior, "用户当前说": snapshot.command or snapshot.text}, "questions": QUESTIONS}
        timeout = aiohttp.ClientTimeout(total=2 if self.interpret else 15, sock_connect=2)
        async with self.http.post(self.url, json=payload, timeout=timeout, allow_redirects=False) as response:
            response.raise_for_status()
            return parse_choice(await response.json())

    async def run(self):
        while self.pending:
            if not self.pending.final:
                await asyncio.sleep(0.2)
            snapshot = self.pending
            if snapshot is None:
                return
            self.pending = None
            revision = self.revision
            started = time.monotonic()
            plan = asyncio.create_task(self.interpret(snapshot)) if self.interpret else None
            try:
                try:
                    choice, confidence = await self.decide(snapshot)
                    source = "jev"
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, OSError):
                    choice, confidence, source = "WAIT", None, "unavailable"
                model_ms = round((time.monotonic() - started) * 1000)
                if plan and choice != "CANCEL" and snapshot is self.latest:
                    snapshot.plan = await plan
            finally:
                if plan:
                    plan.cancel()
                    await asyncio.gather(plan, return_exceptions=True)
            self.log(snapshot, revision, choice, source, confidence=confidence,
                     model_ms=model_ms)

    def log(self, snapshot, revision, choice, source, **fields):
        stale = self.closed or self.latest is not snapshot
        if not stale and source == "jev":
            snapshot.choice = choice
            snapshot.confidence = fields["confidence"]
        effective = "WAIT" if stale else choice
        candidate = False
        if not stale and self.on_update:
            candidate = self.on_update(snapshot, effective)
        if self.interpret and snapshot.final:
            plan = snapshot.plan or {}
            self.journal.event("dive_decision", turn=snapshot.turn, revision=revision,
                               action=plan.get("action"), granted=bool(plan.get("_grant")),
                               reason="stale_revision" if stale else snapshot.local_reason or snapshot.outcome or effective.lower(),
                               source_kind=source, choice=effective, admitted=candidate or snapshot.outcome == "revised")
        self.journal.event("intent_shadow", turn=snapshot.turn, speech_epoch=snapshot.epoch,
                           window=snapshot.window, revision=revision, final=snapshot.final,
                           choice=choice, effective=effective, source=source, stale=stale,
                           action_candidate=candidate,
                           elapsed_ms=round((time.monotonic() - snapshot.received) * 1000), **fields)

    async def close(self):
        self.closed = True
        self.on_update = None
        self.interpret = None
        self.pending = self.latest = None
        self.previous = ""
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
