import asyncio
from collections import deque
import json
import os
import re
import socket
import struct
import time

import aiohttp

from ten_runtime import AsyncExtension, AudioFrame, AudioFrameDataFmt, CmdResult, Data, StatusCode
from .volc import VolcTurns


class Bridge(AsyncExtension):
    async def on_init(self, env):
        sock = socket.socket(fileno=int(os.environ["MOMO_SOCKET"]))
        self.reader, self.writer = await asyncio.open_connection(sock=sock)
        self.turn = self.seq = self.samples = self.epoch = self.packet = 0
        self.sent_samples = 0
        self.playing = False
        self.user = int(os.environ["MOMO_UID"])
        self.peer = os.getenv("MOMO_TEST_PEER") == "1"
        self.speaking = False
        self.recent = deque(maxlen=650)
        self.checks = set()
        self.volc = None
        self.startup = None
        self.finish_timer = None
        if not self.peer:
            provider, _ = await env.get_property_string("provider")
            if provider == "volcengine":
                self.volc = VolcTurns(self.emit)
                self.startup = []
            else:
                self.asr_url, _ = await env.get_property_string("asr_url")
                self.aligner_url, _ = await env.get_property_string("aligner_url")

    def emit(self, event, **fields):
        if self.startup is not None:
            self.startup.append((event, fields))
            return
        self.seq += 1
        self.writer.write(json.dumps(dict(event=event, seq=self.seq, **fields)).encode() + b"\n")

    async def on_start(self, env):
        self.output = asyncio.create_task(self.receive(env))
        if not self.volc:
            self.emit("ready")

    async def on_stop(self, env):
        if self.finish_timer:
            self.finish_timer.cancel()
        self.output.cancel()
        for check in self.checks:
            check.cancel()
        await asyncio.gather(self.output, *self.checks, return_exceptions=True)
        self.writer.close()

    async def on_cmd(self, env, cmd):
        self.emit(cmd.get_name())
        await env.return_result(CmdResult.create(StatusCode.OK, cmd))

    async def on_audio_frame(self, env, frame):
        uid, _ = frame.get_property_int("stream_id")
        if uid != self.user:
            return
        if not self.samples:
            self.emit("audio.start", timestamp=frame.get_timestamp(), unix_ms=time.time_ns() // 1000000,
                      sample_rate=frame.get_sample_rate(), channels=frame.get_number_of_channels(),
                      samples=frame.get_samples_per_channel())
        self.samples += frame.get_samples_per_channel()
        if self.volc:
            self.volc.audio(frame.get_timestamp(), frame.get_samples_per_channel() * 1000 // frame.get_sample_rate())
        elif not self.peer:
            self.recent.append((frame.get_timestamp(), bytes(frame.get_buf())))
        if self.peer and self.samples % 1600 == 0:
            data = memoryview(frame.get_buf()).cast("h")
            self.emit("peer.level", samples=self.samples, peak=max(map(abs, data), default=0))

    async def on_data(self, env, data):
        name = data.get_name()
        payload, _ = data.get_property_to_json("")
        item = json.loads(payload)
        if not isinstance(item, dict):
            self.emit("asr.invalid_event", name=name)
            return
        if self.volc and name == "asr_result":
            # The extension forwards the service's empty init response before RTC joins.
            if self.startup is not None:
                pending, self.startup = self.startup, None
                self.emit("ready", asr_provider="volcengine")
                for event, fields in pending:
                    self.emit(event, **fields)
            self.volc.result(item)
            return
        if self.volc and name == "asr_finalize_end":
            self.volc.finish(item.get("finalize_id"))
            return
        if self.volc and name == "error":
            self.startup = None
            self.emit("asr.error", code=item.get("code"))
            self.writer.close()
            return
        if name == "aligned_periodic_asr_result":
            fields = ("speech_epoch", "turn_id", "window_id", "audio_timestamp_basis", "speech_start_ms",
                      "window_start_ms", "window_end_ms", "sentence_text", "asr_final", "alignment_valid", "trigger")
            result = {k: item.get(k) for k in fields}
            start = item.get("effective_start_ms") or item["speech_start_ms"]
            end = item["window_end_ms"]
            # A rolling prefix can duplicate a short phrase. Verify against the
            # complete audio without stripping intentional repetitions from text.
            if (item["asr_final"] and 0 < end - start <= 5000 and self.recent
                    and self.recent[0][0] <= start and re.search(r"(.{2,8})\1", item["sentence_text"])):
                pcm = b"".join(b for ts, b in self.recent if start <= ts < end)
                task = asyncio.create_task(self.verify(result, pcm))
                self.checks.add(task)
                task.add_done_callback(self.checks.discard)
            else:
                self.emit(name, result=result)
            return
        if name not in ("sos", "eos"):
            return
        if item.get("type") != "semantic":
            self.emit("boundary.candidate", name=name)
            return
        if name == "sos":
            if self.speaking:
                return
            self.turn += 1
            self.speaking = True
            self.playing = False
        elif not self.speaking:
            return
        else:
            self.speaking = False
        if self.volc:
            if self.speaking:
                if self.finish_timer:
                    self.finish_timer.cancel()
                    self.volc.finish(self.turn - 1)
                self.volc.start(self.turn, item["timestamp"])
            else:
                self.volc.end(item["timestamp"])
                flush = Data.create("asr_finalize")
                flush.set_property_from_json("", json.dumps(dict(finalize_id=str(self.turn))))
                # The extension may have sent every definite result before EOS
                # and send no further ack. Budget from EOS, including the flush.
                self.finish_timer = asyncio.get_running_loop().call_later(1.2, self.volc.finish, self.turn)
                if await env.send_data(flush):
                    self.finish_timer.cancel()
                    self.emit("asr.error", code="finalize_failed")
                    self.writer.close()
            return
        item.update(speech_epoch=self.turn, turn_id=self.turn)
        self.emit("speech.start" if self.speaking else "speech.end_confirmed",
                  speech_epoch=self.turn, turn_id=self.turn, timestamp=item["timestamp"])
        boundary = Data.create(name)
        boundary.set_property_from_json("", json.dumps(item))
        await env.send_data(boundary)

    async def verify(self, result, pcm):
        from aligned_periodic_asr.agora_qwen_asr2 import run_asr_aligner_raw
        try:
            async with aiohttp.ClientSession() as http:
                raw = await asyncio.wait_for(run_asr_aligner_raw(
                    http, pcm, "", 0, 128, asr_final=True, asr_url=self.asr_url,
                    aligner_url=self.aligner_url), timeout=1.0)
                if raw.text.strip():
                    result["sentence_text"] = raw.text
                    result["trigger"] = "verified_short"
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError):
            result["alignment_valid"] = False
        self.emit("aligned_periodic_asr_result", result=result)

    async def receive(self, env):
        try:
            while True:
                size, = struct.unpack("!I", await self.reader.readexactly(4))
                raw = await self.reader.readexactly(size)
                if raw.startswith(b"{"):
                    msg = json.loads(raw)
                    if msg["epoch"] < self.epoch or (not self.peer and msg["epoch"] != self.turn):
                        continue
                    self.epoch = msg["epoch"]
                    self.playing = msg["event"] == "playout.start" and not self.speaking
                    self.packet = 0
                    if not self.playing:
                        self.emit("playout.flushed", epoch=self.epoch)
                    continue
                epoch, seq, count = struct.unpack_from("!IIH", raw)
                if epoch != self.epoch or not self.playing:
                    continue
                if seq != self.packet or not 0 < count <= 320 or size != 10 + 2 * count:
                    raise ValueError("invalid audio packet")
                self.packet += 1
                frame = AudioFrame.create("pcm_frame")
                frame.alloc_buf(count * 2)
                buf = frame.lock_buf()
                try:
                    buf[:] = raw[10:]
                finally:
                    frame.unlock_buf(buf)
                frame.set_sample_rate(16000)
                frame.set_number_of_channels(1)
                frame.set_bytes_per_sample(2)
                frame.set_samples_per_channel(count)
                frame.set_data_fmt(AudioFrameDataFmt.INTERLEAVE)
                frame.set_timestamp(self.sent_samples // 16)
                self.sent_samples += count
                frame.set_property_int("stream_id", 100)
                error = await env.send_audio_frame(frame)
                if error:
                    raise RuntimeError("RTC publish failed")
                self.emit("playout.sent", epoch=epoch, packet=seq, samples=count)
        finally:
            self.writer.close()
