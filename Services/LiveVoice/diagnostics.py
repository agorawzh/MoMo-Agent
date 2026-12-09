"""Private per-call timelines and optional copies of the PCM sent to ConvAI."""

import json
import os
import sys
import threading
import time
import uuid
import wave
from contextlib import contextmanager
from pathlib import Path

_append_lock = threading.Lock()


class CallJournal:
    def __init__(self, state, call_id):
        self.call_id = str(uuid.UUID(call_id))
        self.directory = Path(state) / "diagnostics" / self.call_id

    def event(self, name, **fields):
        row = {"ts_ms": time.time_ns() // 1_000_000, "call_id": self.call_id, "event": name, **fields}
        line = (json.dumps(row, ensure_ascii=False) + "\n").encode()
        try:
            with _append_lock:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                with open(self.directory / "gateway.jsonl", "ab", opener=_private_open) as log:
                    log.write(line)
        except OSError as error:
            print(f"voice diagnostics write failed: errno={error.errno}", file=sys.stderr)

    @contextmanager
    def segment(self, text, sample_rate, retain_audio):
        segment = SpeechSegment(self, text, sample_rate, retain_audio)
        try:
            yield segment
        finally:
            segment.finish()


def _private_open(path, flags):
    return os.open(path, flags, 0o600)


class SpeechSegment:
    def __init__(self, journal, text, sample_rate, retain_audio):
        self.journal = journal
        self.id = f"tts-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
        self.bytes = 0
        self.provider_complete = False
        self.wav = None
        self.raw = None
        self.filename = self.id + ".wav" if retain_audio else None
        journal.event("tts_request", segment=self.id, text=text, sample_rate_hz=sample_rate, wav=self.filename)
        self.sample_rate = sample_rate

    def write(self, pcm):
        if not self.bytes:
            self.journal.event("tts_first_pcm", segment=self.id)
            if self.filename:
                try:
                    self.raw = open(self.journal.directory / self.filename, "xb", opener=_private_open)
                    self.wav = wave.open(self.raw, "wb")
                    self.wav.setparams((1, 2, self.sample_rate, 0, "NONE", ""))
                except (OSError, wave.Error) as error:
                    self.journal.event("wav_open_error", segment=self.id, error=type(error).__name__)
        self.bytes += len(pcm)
        if self.wav is not None:
            try:
                self.wav.writeframesraw(pcm)
            except (OSError, wave.Error) as error:
                self.journal.event("wav_write_error", segment=self.id, error=type(error).__name__)
                self.close_wav()

    def close_wav(self):
        try:
            if self.wav is not None:
                self.wav.close()
        except (OSError, wave.Error) as error:
            self.journal.event("wav_close_error", segment=self.id, error=type(error).__name__)
        finally:
            self.wav = None
            if self.raw is not None:
                try:
                    self.raw.close()
                except OSError as error:
                    self.journal.event("wav_close_error", segment=self.id, error=type(error).__name__)
                self.raw = None

    def finish(self):
        self.close_wav()
        self.journal.event("tts_end", segment=self.id, pcm_bytes=self.bytes, provider_complete=self.provider_complete)
