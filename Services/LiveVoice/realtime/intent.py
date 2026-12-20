"""Bounded JEV inference. No task or execution state lives here."""

import asyncio
from dataclasses import dataclass
import math
import time
import unicodedata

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


def semantic_text(text, *, committed):
    """Only the provisional Chinese sentence terminator is unstable.

    Do not alter quoted punctuation, decimal points, identifiers, or the
    archived transcript. An EOS is evidence about speech, not authorization.
    """
    return text if committed else text.rstrip("。").rstrip()


def has_content(text):
    return any(not ch.isspace() and not unicodedata.category(ch).startswith("P") for ch in text)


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
    body_revision: int | None = None
    jev_error: str | None = None
    model_error: str | None = None
    grant_error: str | None = None
    partial_started: bool = False
    dispatched: bool = False
    deadline: float | None = None
    disposition: str | None = None
    grant_revision: str | None = None
    revision: int = 0
    prior_revision: int | None = None
    history: tuple = ()
    before_eos: bool = False
    eos: bool = False

    @property
    def semantic(self):
        return semantic_text(self.text, committed=self.final)

    @property
    def boundary(self):
        return {"turn": self.turn, "speech_epoch": self.epoch, "window": self.window,
                "asr_final": self.final or self.before_eos, "semantic_eos": self.eos or self.final}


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
    """Coalesce partials. One older inference may drain across a speech boundary."""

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
        self.revalidate = None
        self.draining = None
        self.processing = None
        self.streaming = False
        self.shadow = None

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
        if self.streaming:
            self.journal.event("asr_window", turn=self.scope[0], speech_epoch=self.scope[1],
                               window=event["window_id"], asr_final=final or bool(event.get("before_eos")),
                               semantic_eos=final or bool(event.get("semantic_eos")), committed=final,
                               terminal_period=text.endswith("。"), chars=len(text))
            if not has_content(text):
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
            previous.before_eos = bool(event.get("before_eos"))
            previous.eos = final or bool(event.get("semantic_eos"))
            if final:
                self.journal.event("intent_final", turn=previous.turn, revision=self.revision)
            if self.on_update:
                self.on_update(previous, None)
            if final and self.interpret and previous.partial_started:
                # One promotion per snapshot. If inference is still running,
                # finish that pair before deciding which half needs another try.
                self.schedule(previous)
            elif previous.choice == "START" and (not self.interpret or previous.plan is not None):
                self.log(previous, self.revision, previous.choice, "cached", confidence=previous.confidence)
            return
        self.revision += 1
        snapshot = Snapshot(*self.scope, event["window_id"], text, prior, now, final, valid,
                            revision=self.revision, before_eos=bool(event.get("before_eos")),
                            eos=final or bool(event.get("semantic_eos")))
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
        self.schedule(snapshot)

    def schedule(self, snapshot):
        self.pending = snapshot
        if (self.interpret and self.worker and not self.worker.done() and self.processing
                and (self.processing.turn, self.processing.epoch) != self.scope
                and (not self.draining or self.draining.done())):
            self.draining, self.worker = self.worker, None
            self.processing = None
        if not self.worker or self.worker.done():
            self.processing = None
            self.worker = asyncio.create_task(self.run())

    async def decide(self, snapshot):
        questions = QUESTIONS
        if self.streaming:
            questions = {"intent": dict(QUESTIONS["intent"], instructions=(
                "判断已有请求与当前语音的关系。语音仍在继续时，前面已经完整而可独立执行的请求可以开始。"
                "只有目标或必要参数仍不清楚才等待，优先采纳改口和停止。"))}
        state = {"已有请求": snapshot.prior, "用户当前说": snapshot.command or snapshot.semantic}
        if self.streaming:
            state.update(snapshot.boundary)
        payload = {"state": state, "questions": questions}
        timeout = aiohttp.ClientTimeout(total=2 if self.interpret else 15, sock_connect=2)
        async with self.http.post(self.url, json=payload, timeout=timeout, allow_redirects=False) as response:
            response.raise_for_status()
            return parse_choice(await response.json())

    async def classify(self, snapshot):
        try:
            snapshot.choice, snapshot.confidence = await self.decide(snapshot)
            snapshot.jev_error = None
        except aiohttp.ClientResponseError as error:
            snapshot.jev_error = "jev_unavailable" if 500 <= error.status < 600 else "jev_invalid"
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, OSError):
            snapshot.jev_error = "jev_unavailable"
        except (aiohttp.ClientError, ValueError, KeyError, TypeError):
            snapshot.jev_error = "jev_invalid"

    async def observe_jev(self, snapshot):
        """One bounded diagnostic probe. No window can change a desktop decision."""
        started = time.monotonic()
        try:
            choice, confidence = await self.decide(snapshot)
        except (aiohttp.ClientError, OSError, KeyError, TypeError, ValueError, IndexError):
            choice, confidence = "unavailable", None
        self.journal.event("jev_shadow", turn=snapshot.turn, revision=snapshot.revision,
                           choice=choice, confidence=confidence,
                           milliseconds=round((time.monotonic() - started) * 1000))

    @staticmethod
    def relation(plan):
        action = (plan or {}).get("action")
        if action == "pause":
            return "CANCEL"
        if action in ("clarify", "wait", "collect", "content", "commit", "revise", "resume_content", "pause_content"):
            return "WAIT"
        if action not in ("computer", "steer", "up", "down", "find"):
            return "CHAT"
        if action == "steer":
            return "STEER"
        return "APPEND" if plan.get("relation") == "continue" else "START"

    async def promote(self, snapshot):
        if not await self.revalidate(snapshot) or self.latest is not snapshot:
            return "cached"
        if (not snapshot.dispatched and (snapshot.plan or {}).get("field")
                and not snapshot.model_error and not snapshot.local_reason):
            # A partial field suggestion cannot authorize a write. Even an
            # identical final must check the completed value and previous edit.
            snapshot.plan = await self.interpret(snapshot)
            snapshot.choice = self.relation(snapshot.plan)
            return "field_final"
        if (not snapshot.dispatched and snapshot.model_error == "qwen_unavailable"
                and not snapshot.local_reason and time.monotonic() < snapshot.deadline):
            snapshot.plan = await self.interpret(snapshot)
            snapshot.choice = self.relation(snapshot.plan)
            if self.latest is snapshot and not snapshot.model_error:
                await self.revalidate(snapshot)
            return "final_retry"
        return "cached"

    async def run(self):
        while self.pending and self.worker is asyncio.current_task():
            if not self.streaming and not self.pending.final:
                await asyncio.sleep(0.2)
                if self.worker is not asyncio.current_task():
                    return
            snapshot = self.pending
            if snapshot is None:
                return
            self.processing = snapshot
            self.pending = None
            revision = self.revision
            started = time.monotonic()
            if self.interpret and snapshot.final and snapshot.partial_started:
                source = await self.promote(snapshot)
                self.log(snapshot, revision, snapshot.choice or "WAIT", source, confidence=snapshot.confidence)
                continue
            snapshot.partial_started = not snapshot.final
            if self.interpret:
                if self.url and (self.shadow is None or self.shadow.done()):
                    self.shadow = asyncio.create_task(self.observe_jev(snapshot))
                snapshot.plan = await self.interpret(snapshot)
                snapshot.choice = choice = self.relation(snapshot.plan)
                source = "qwen"
            else:
                await self.classify(snapshot)
                choice = snapshot.choice or "WAIT"
                source = "unavailable" if snapshot.jev_error else "jev"
            model_ms = round((time.monotonic() - started) * 1000)
            if self.pending is snapshot:
                continue
            self.log(snapshot, revision, choice, source, confidence=snapshot.confidence,
                     model_ms=model_ms)

    def log(self, snapshot, revision, choice, source, **fields):
        stale = self.closed or self.latest is not snapshot
        effective = "WAIT" if stale else choice
        candidate = False
        if not stale and self.on_update:
            candidate = self.on_update(snapshot, effective)
            snapshot.dispatched |= candidate or snapshot.outcome == "revised"
        if self.interpret and snapshot.final:
            plan = snapshot.plan or {}
            reason = snapshot.local_reason or snapshot.outcome or effective.lower()
            if not snapshot.disposition:
                snapshot.disposition = "stale_revision" if stale else reason
            self.journal.event("dive_decision", turn=snapshot.turn, revision=revision,
                               speech_epoch=snapshot.epoch, action=plan.get("action"),
                               granted=bool(plan.get("_grant")) and not snapshot.grant_error,
                               reason=snapshot.disposition,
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
        self.revalidate = None
        self.pending = self.latest = None
        self.previous = ""
        workers = [task for task in (self.worker, self.draining, self.shadow) if task]
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
