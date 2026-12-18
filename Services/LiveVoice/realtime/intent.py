"""Observe incremental desktop intent without granting or dispatching actions."""

import asyncio
from dataclasses import dataclass
import math
import re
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
    stable: bool = False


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

    def __init__(self, http, url, journal):
        self.http = http
        self.url = url
        self.journal = journal
        self.latest = self.pending = self.worker = None
        self.previous = ""
        self.scope = None
        self.revision = 0
        self.closed = False

    def begin(self, turn, epoch):
        if self.scope == (turn, epoch):
            return
        self.scope = (turn, epoch)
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
        if previous and text == previous.text:
            # Same partial promoted to final: retain the in-flight decision.
            previous.stable = previous.stable or time.monotonic() - previous.received >= 0.2
            previous.window = event["window_id"]
            previous.final = final
            if final:
                self.journal.event("intent_final", turn=previous.turn, revision=self.revision)
            return
        self.revision += 1
        snapshot = Snapshot(*self.scope, event["window_id"], text, prior, time.monotonic(), final)
        self.latest = snapshot
        self.pending = None
        if not text or stop or len(text) > 512 or event.get("alignment_valid") is False:
            self.log(snapshot, self.revision, "CANCEL" if stop else "WAIT", "local")
            return
        self.pending = snapshot
        if not self.worker or self.worker.done():
            self.worker = asyncio.create_task(self.run())

    async def decide(self, snapshot):
        payload = {"state": {"已有请求": snapshot.prior, "用户当前说": snapshot.text}, "questions": QUESTIONS}
        timeout = aiohttp.ClientTimeout(total=15, sock_connect=2)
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
            try:
                choice, confidence = await self.decide(snapshot)
                source = "jev"
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, OSError):
                choice, confidence, source = "WAIT", None, "unavailable"
            self.log(snapshot, revision, choice, source, confidence=confidence,
                     model_ms=round((time.monotonic() - started) * 1000))

    def log(self, snapshot, revision, choice, source, **fields):
        stale = self.closed or self.latest is not snapshot
        # Only record whether navigation would be a candidate. The probe has no executor.
        candidate = (not stale and source == "jev" and choice == "START" and (snapshot.final or snapshot.stable)
                     and re.fullmatch(r"(?:请|帮我|麻烦|你|一下|给我){0,5}打开(?:一下)?(?:b站|哔哩哔哩)[。！!]*",
                                      re.sub(r"\s+", "", snapshot.text.lower())) is not None)
        effective = "WAIT" if stale or (source == "jev" and choice == "CANCEL" and not snapshot.prior) else choice
        self.journal.event("intent_shadow", turn=snapshot.turn, speech_epoch=snapshot.epoch,
                           window=snapshot.window, revision=revision, final=snapshot.final,
                           choice=choice, effective=effective, source=source, stale=stale,
                           navigation_candidate=candidate,
                           elapsed_ms=round((time.monotonic() - snapshot.received) * 1000), **fields)

    async def close(self):
        self.closed = True
        self.pending = self.latest = None
        self.previous = ""
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
