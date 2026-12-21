"""Map TEN ASR utterances onto the semantic turns consumed by Pipecat."""
from collections import deque
from dataclasses import dataclass, field


@dataclass
class Segment:
    turn: int
    start: int
    end: int | None = None
    parts: dict = field(default_factory=dict)
    sealed: bool = False


class VolcTurns:
    def __init__(self, emit):
        self.emit = emit
        self.origin = None
        self.clock = self.elapsed = self.window = 0
        self.contiguous_since = 0
        # Same history horizon as VoicePipeline.late_turns.
        self.segments = deque(maxlen=5)
        self.pending = {}

    def audio(self, timestamp, duration):
        if self.origin is None or timestamp != self.clock:
            # Volc uses elapsed PCM, SOS/EOS use the RTC clock. After a gap
            # exclude windows crossing it and re-anchor subsequent utterances.
            self.origin = timestamp - self.elapsed
            self.contiguous_since = timestamp
        self.elapsed += duration
        self.clock = timestamp + duration

    def start(self, turn, timestamp):
        segment = Segment(turn, max(timestamp, self.origin or 0))
        self.segments.append(segment)
        self.boundary(segment, "speech.start", segment.start)
        pending, self.pending = self.pending, {}
        for item in pending.values():
            self.result(item)

    def end(self, timestamp):
        segment = self.segments[-1]
        segment.end = timestamp
        self.boundary(segment, "speech.end_confirmed", timestamp)

    def boundary(self, segment, event, timestamp):
        self.emit(event, turn_id=segment.turn, speech_epoch=segment.turn, timestamp=timestamp)

    def result(self, item):
        if self.origin is None or not isinstance(item.get("text"), str) or not item["text"].strip():
            return
        key = item.get("id")
        if (not isinstance(key, str) or not key or type(item.get("final")) is not bool
                or type(item.get("start_ms")) is not int or item["start_ms"] < 0
                or type(item.get("duration_ms")) is not int or item["duration_ms"] <= 0):
            return
        left = self.origin + item["start_ms"]
        right = left + item["duration_ms"]
        # ten_ai_base rotates id *after* sending the definite result. Revisions
        # keep their original owner even when timestamp estimates move.
        segment = next((s for s in reversed(self.segments) if key in s.parts), None)
        if segment is None:
            current = self.segments[-1] if self.segments else None
            if current is None or (current.end is not None and
                                   (left >= current.end or (current.sealed and right > current.end))):
                # A result may precede its SOS. Keep only recent ids, then
                # require actual overlap when the next semantic window opens.
                if len(self.pending) >= 32 and key not in self.pending:
                    self.pending.pop(next(iter(self.pending)))
                self.pending[key] = item
                return
            if right <= current.start:
                return
            if len(self.segments) > 1:
                previous = self.segments[-2]
                # A fresh id can span the cut after the prior id was finalized.
                # Never attach speech entirely before that cut to the new turn.
                if right <= previous.end:
                    return
                if left < previous.end and not previous.parts:
                    # No prior id to disambiguate this overlap. Do not authorize
                    # a new command from an unmatched tail of the previous turn.
                    self.emit("asr.ambiguous_window", turn_id=current.turn)
                    return
            segment = current
        if segment.sealed or segment.parts.get(key, {}).get("final"):
            return
        segment.parts[key] = item
        if segment is self.segments[-1] and not (segment.end is not None and item["final"]):
            self.snapshot(segment, False)

    def finish(self, turn):
        if type(turn) not in (int, str) or not str(turn).isdecimal():
            self.emit("asr.invalid_event", name="asr_finalize_end")
            return
        segment = next((s for s in reversed(self.segments) if str(s.turn) == str(turn)), None)
        if not segment or segment.end is None or segment.sealed or not segment.parts:
            return
        if all(p["final"] for p in segment.parts.values()):
            segment.sealed = True
            self.snapshot(segment, True)

    def snapshot(self, segment, final):
        parts = sorted(segment.parts.values(), key=lambda p: p["start_ms"])
        self.window += 1
        # TEN removes finalize padding from start_ms, but not from duration_ms.
        end = self.origin + max(p["start_ms"] + p["duration_ms"] for p in parts)
        limit = segment.end if segment.end is not None else self.clock
        valid = (self.contiguous_since <= segment.start < limit <= self.clock and
                 all(self.origin + p["start_ms"] < limit and
                     self.origin + p["start_ms"] + p["duration_ms"] > segment.start for p in parts))
        self.emit("aligned_periodic_asr_result", result=dict(
            turn_id=segment.turn, speech_epoch=segment.turn, window_id=self.window,
            audio_timestamp_basis="audio_frame_timestamp", speech_start_ms=segment.start,
            window_start_ms=segment.start, window_end_ms=max(segment.start, min(limit, self.clock, end)),
            sentence_text="".join(p["text"] for p in parts).strip(), alignment_valid=valid,
            asr_final=final, trigger="volc_second_pass" if final else "volc_stream"))
