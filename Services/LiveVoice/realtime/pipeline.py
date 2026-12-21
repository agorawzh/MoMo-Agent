"""One Pipecat worker per TEN call. Only committed external turns trigger replies."""
import asyncio
import base64
from datetime import datetime
import json
import logging
import re
import struct
import time
import uuid

import aiohttp
from pipecat.frames.frames import (
    LLMContextFrame, TranscriptionFrame, UserStartedSpeakingFrame, UserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMUserAggregator, LLMUserAggregatorParams
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies
from pipecat.workers.runner import WorkerRunner

from .events import AudioClock, SpeechTurn


class FinalConsumerError(RuntimeError):
    """The Pipecat consumer cannot safely accept further turns."""


class ExternalTurns(LLMUserAggregator):
    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and frame.finalized:
            # A separately queued SystemFrame could overtake its transcription.
            await super().process_frame(UserStoppedSpeakingFrame(), direction)


class Reply(FrameProcessor):
    def __init__(self, call):
        super().__init__()
        self.call = call

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame):
            self.call.start_answer(frame.context)
        else:
            await self.push_frame(frame, direction)


async def synthesize(http, config, text):
    req = dict(user={"uid": "momo-voice"}, req_params=dict(
        text=text, speaker=config["tts_voice"],
        audio_params=dict(format="pcm", sample_rate=16000, speech_rate=0)))
    headers = {"X-Api-Key": config["tts_key"], "X-Api-Resource-Id": config["tts_resource"],
               "X-Api-Request-Id": str(uuid.uuid4())}
    async with http.post("https://openspeech.bytedance.com/api/v3/tts/unidirectional",
                         json=req, headers=headers) as response:
        response.raise_for_status()
        async for line in response.content:
            if not line.strip():
                continue
            event = json.loads(line)
            if str(event["code"]) == "20000000":
                return
            if str(event["code"]) != "0":
                raise ValueError("TTS failed")
            if event.get("data"):
                yield base64.b64decode(event["data"], validate=True)
    raise ValueError("incomplete TTS stream")


async def packets(chunks):
    pending = bytearray()
    async for chunk in chunks:
        pending.extend(chunk)
        while len(pending) >= 640:
            yield bytes(pending[:640])
            del pending[:640]
    if len(pending) % 2:
        raise ValueError("partial PCM16 sample")
    if pending:
        yield bytes(pending)


class VoicePipeline:
    def __init__(self, http, ws, config, user, context, *, tasks=None):
        self.http = http
        self.ws = ws
        self.config = config
        self.user = str(user)
        self.context = context
        self.tasks = tasks
        self.stopping = False
        self.clock = self.turn = self.answer = None
        self.epoch = self.last_seq = self.ack = 0
        self.acked = asyncio.Event()
        self.entries = []
        self.joined = asyncio.Event()
        self.flushed = asyncio.Event()
        self.committed_epoch = None
        self.audio_start = None
        self.speech_end = None
        self.final_timeout = None
        self.consumption_timeout = 1.5
        self.runner_task = None
        self.late_turns = {}
        self.operations_only = bool(tasks and tasks.dive)
        processors = [tasks] if tasks else []
        observers = []
        if self.operations_only:
            from .desktop_tools import DesktopTools
            tasks.tools = DesktopTools(tasks)
            tasks.dive.predict = tasks.tools.predict
            observers.append(tasks.tools.observer)
            # TEN owns timing. Aggregate committed user text downstream of
            # Qwen so context updates cannot start a second generation.
            processors.extend([tasks.tools, ExternalTurns(tasks.dive.context, params=LLMUserAggregatorParams(
                user_turn_strategies=ExternalUserTurnStrategies(enable_interruptions=False)))])
        else:
            processors.extend([
                ExternalTurns(LLMContext(), params=LLMUserAggregatorParams(
                    user_turn_strategies=ExternalUserTurnStrategies())),
                Reply(self),
            ])
        self.worker = PipelineWorker(Pipeline(processors), observers=observers, idle_timeout_secs=None, enable_rtvi=False)
        self.audio_counts = dict(answers=0, tts_requests=0, playout_starts=0, pcm_packets=0)

    async def sentences(self, messages):
        if self.tasks:
            result = await self.tasks.reply()
            if result is not None:
                if result:
                    yield result
                return
        prompt = ("你是私人助手 MoMo。用自然简短的中文口语回答，承接上文。"
                  "当前时间：" + datetime.now().astimezone().isoformat(timespec="minutes")
                  + "。禁止承诺执行、模拟操作进度或声称操作成功。")
        context = await self.context(messages[-1]["content"])
        prompt += "个人上下文：" + json.dumps(context, ensure_ascii=False)
        prompt += ("本轮没有新的操作回执。" if self.tasks and self.tasks.execute
                   else "本通电话只能聊天，电脑控制未启用。")
        prompt += "遇到操作请求，明确告诉用户本轮尚未执行。"
        req = dict(model="Qwen4-35B-A3B-FP8", messages=[dict(role="system", content=prompt), *messages[-16:]],
                   reasoning_effort="none", temperature=0.3, max_tokens=300, stream=True)
        async with self.http.post("http://127.0.0.1:17864/v1/chat/completions", json=req) as response:
            response.raise_for_status()
            text = ""
            async for line in response.content:
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    break
                choices = json.loads(data).get("choices")
                if choices:
                    text += choices[0]["delta"].get("content") or ""
                if len(text) >= 6 and re.search("[。？！!?]", text):
                    yield text.strip()
                    text = ""
            if text.strip():
                yield text.strip()

    def start_answer(self, context):
        if self.operations_only or self.committed_epoch != self.epoch:
            return
        self.committed_epoch = None
        self.answer = asyncio.create_task(self.respond(context, self.epoch))

    async def respond(self, context, epoch):
        if self.operations_only:
            return
        self.audio_counts["answers"] += 1
        try:
            seq = 0
            self.ack = 0
            await asyncio.wait_for(self.flushed.wait(), 3)
            if epoch != self.epoch:
                return
            async for text in self.sentences(context.get_messages()):
                if self.epoch != epoch:
                    return
                if seq == 0:
                    self.audio_counts["playout_starts"] += 1
                    await self.ws.send_json(dict(event="playout.start", epoch=epoch, response_id=uuid.uuid4().hex,
                                                 encoding="pcm_s16le", sample_rate=16000, channels=1))
                first = seq
                self.audio_counts["tts_requests"] += 1
                async for chunk in packets(synthesize(self.http, self.config, text)):
                    if self.epoch != epoch:
                        return
                    if seq == first:
                        start = self.offset()
                    await self.ws.send_bytes(struct.pack("!IIH", epoch, seq, len(chunk) // 2) + chunk)
                    self.audio_counts["pcm_packets"] += 1
                    seq += 1
                    await asyncio.sleep(len(chunk) / 32000)
                if seq == first:
                    raise ValueError("empty speech")
                while self.ack < seq:
                    self.acked.clear()
                    await asyncio.wait_for(self.acked.wait(), 3)
                if self.epoch != epoch:
                    return
                self.record("assistant", text, start, self.offset())
                context.add_message({"role": "assistant", "content": text})
        except (OSError, ValueError, KeyError, aiohttp.ClientError, asyncio.TimeoutError) as error:
            logging.warning("Voice reply failed: %s", type(error).__name__)

    def offset(self):
        return round((time.monotonic() - self.audio_start) * 1000)

    def record(self, role, text, start, end):
        self.entries.append(dict(id=str(len(self.entries)), role=role, content=text,
                                 start_ms=start, end_ms=max(start + 1, end), confirmed=True))

    def history(self):
        if not self.entries:
            return []
        return self.clock.history(self.entries, max(item["end_ms"] for item in self.entries))

    async def interrupt(self):
        self.epoch += 1
        self.flushed.clear()
        self.committed_epoch = None
        if self.answer:
            self.answer.cancel()
            await asyncio.gather(self.answer, return_exceptions=True)
            self.answer = None
        await self.ws.send_json(dict(event="playout.flush", epoch=self.epoch))

    def missing_final(self):
        if self.final_timeout:
            self.final_timeout.cancel()
            self.final_timeout = None
        self.tasks.invalidate_final("missing_final")
        self.tasks.journal.event("dive_incomplete", turn=self.turn.turn_id, reason="missing_final")

    async def consume_final(self, frame):
        ack = asyncio.get_running_loop().create_future()
        self.tasks.consuming = (frame, ack)
        try:
            await self.worker.queue_frame(frame)
            waiters = {ack}
            if self.runner_task:
                waiters.add(self.runner_task)
            done, _ = await asyncio.wait(waiters, timeout=self.consumption_timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if ack in done:
                return
            ack.cancel()
            exited = self.worker.has_finished() or self.tasks.closed or self.runner_task in done
            reason = "consumer_exited" if exited else "consumer_timeout"
            self.tasks.invalidate_final(reason)
            self.tasks.journal.event("dive_incomplete", turn=frame.result["turn_id"],
                                     speech_epoch=frame.result["speech_epoch"], reason=reason)
            if exited or self.worker.started_at is None:
                raise FinalConsumerError(reason)
        finally:
            self.tasks.consuming = None
            ack.cancel()

    async def handle(self, event):
        if event["seq"] <= self.last_seq:
            return
        if self.last_seq and event["seq"] != self.last_seq + 1:
            raise ValueError("TEN sequence gap")
        self.last_seq = event["seq"]
        kind = event["event"]
        if kind == "on_user_joined":
            self.joined.set()
        if kind == "playout.flushed" and event["epoch"] == self.epoch:
            self.flushed.set()
        if kind == "audio.start":
            if (event["sample_rate"], event["channels"], event["samples"]) != (16000, 1, 160):
                raise ValueError("unexpected RTC format")
            self.clock = AudioClock(event["unix_ms"], event["timestamp"])
            self.audio_start = time.monotonic()
        if kind == "playout.sent" and event["epoch"] == self.epoch:
            if self.ack != event["packet"]:
                raise ValueError("playout gap")
            self.ack += 1
            self.acked.set()
        if kind == "speech.start" or (self.operations_only and kind == "speech.resumed"):
            if self.operations_only and self.turn:
                if event["turn_id"] < self.turn.turn_id:
                    return
                if event["turn_id"] == self.turn.turn_id:
                    if event["speech_epoch"] <= max(self.turn.segments) or not self.turn.accept(event):
                        return
                    if self.final_timeout:
                        self.final_timeout.cancel()
                        self.final_timeout = None
                    self.tasks.begin(event["turn_id"], event["speech_epoch"])
                    return
                prefix = None
                if not self.turn.committed and (self.final_timeout or not self.turn.ended):
                    if self.final_timeout and self.turn.ended:
                        prefix = self.tasks.split_request(self.final_timeout.when())
                    if prefix:
                        self.final_timeout.cancel()
                        self.final_timeout = None
                    else:
                        self.missing_final()
                if self.turn.ended and not self.turn.committed:
                    self.late_turns[self.turn.turn_id] = (self.turn, self.speech_end, event["turn_id"], prefix)
                    if len(self.late_turns) > 4:
                        self.late_turns.pop(next(iter(self.late_turns)))
            if self.tasks:
                self.tasks.begin(event["turn_id"], event["speech_epoch"])
            if not self.operations_only:
                await self.interrupt()
            self.turn = SpeechTurn(event["turn_id"])
            self.turn.accept(event)
            await self.worker.queue_frame(UserStartedSpeakingFrame())
            return
        if not self.turn or not self.clock:
            return
        if kind == "aligned_periodic_asr_result":
            snapshot = self.clock.snapshot(event["result"])
            if self.operations_only and snapshot["turn_id"] in self.late_turns:
                # Never dispatch a late transcript. An adjacent confirmed fragment
                # can still supply context for the new turn's own decision.
                late, end, successor, prefix = self.late_turns[snapshot["turn_id"]]
                if snapshot["asr_final"] and late.accept(snapshot) and late.committed:
                    prior = late.committed_snapshot()
                    self.record("user", prior["sentence_text"], prior["speech_epoch_start_ms"], end)
                    if prefix and self.turn.turn_id == successor:
                        self.tasks.attach_prefix(prior, prefix)
                    del self.late_turns[late.turn_id]
                return
            if not self.turn.accept(snapshot):
                if self.turn.conflict and self.tasks:
                    self.tasks.stop("conflict")
                return
            if not snapshot["asr_final"]:
                snapshot["semantic_eos"] = self.turn.ended
                await self.worker.queue_frame(self.clock.frame(snapshot, self.user))
                return
            if self.tasks:
                self.tasks.check_final(snapshot)
                if (self.operations_only and not self.turn.committed and len(self.turn.segments) == 1
                        and not self.tasks.sealed and snapshot["alignment_valid"]):
                    # ASR can finish before semantic EOS. Give it the same
                    # limited execution rights as any other interim window.
                    provisional = dict(snapshot, asr_final=False, before_eos=True)
                    await self.worker.queue_frame(self.clock.frame(provisional, self.user))
        elif kind == "speech.end_confirmed":
            if not self.turn.accept(event):
                return
            if self.operations_only:
                self.tasks.journal.event("speech_eos", turn=event["turn_id"], speech_epoch=event["speech_epoch"])
            self.speech_end = event["timestamp"] - self.clock.first_frame_ms
            if self.operations_only and not self.turn.committed and not self.final_timeout:
                self.final_timeout = asyncio.get_running_loop().call_later(1.5, self.missing_final)
        else:
            return
        if self.turn.committed:
            if self.final_timeout:
                self.final_timeout.cancel()
                self.final_timeout = None
            final = self.turn.committed_snapshot() if self.operations_only else self.turn.segments[max(self.turn.segments)]
            if final["sentence_text"].strip():
                self.record("user", final["sentence_text"], final["speech_epoch_start_ms"], self.speech_end)
                frame = self.clock.frame(final, self.user)
                if not self.operations_only:
                    self.committed_epoch = self.epoch
                    await self.worker.queue_frame(frame)
                elif not self.tasks.sealed:
                    await self.consume_final(frame)
            elif not self.operations_only:
                await self.worker.queue_frame(UserStoppedSpeakingFrame())

    async def wait_for_phone(self):
        try:
            await asyncio.wait_for(self.joined.wait(), 35)
        except asyncio.TimeoutError:
            await self.ws.close()

    async def run(self):
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(self.worker)
        task = self.runner_task = asyncio.create_task(runner.run())
        joining = asyncio.create_task(self.wait_for_phone())
        try:
            async for message in self.ws:
                if message.type != aiohttp.WSMsgType.TEXT or task.done():
                    break
                event = message.json()
                if event["event"] == "on_user_left":
                    break
                await self.handle(event)
        finally:
            joining.cancel()
            if self.final_timeout:
                self.final_timeout.cancel()
            self.late_turns.clear()
            if self.tasks:
                await self.tasks.close()
                self.tasks.journal.event("pipecat_audio", operations_only=self.operations_only,
                                         **self.audio_counts)
            await asyncio.gather(joining, return_exceptions=True)
            if self.answer:
                self.answer.cancel()
                await asyncio.gather(self.answer, return_exceptions=True)
            await self.worker.cancel()
            await task
