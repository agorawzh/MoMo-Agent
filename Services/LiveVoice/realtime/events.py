"""TEN audio timestamps, Pipecat transcription frames and Mac history boundaries."""

from dataclasses import dataclass
from datetime import datetime, timezone

from pipecat.frames.frames import InterimTranscriptionFrame, TranscriptionFrame


def number(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative integer")
    return value


@dataclass(frozen=True)
class AudioClock:
    origin_unix_ms: int
    first_frame_ms: int

    def __post_init__(self):
        if number(self.origin_unix_ms) < 1_000_000_000_000:
            raise ValueError("missing Unix millisecond anchor")
        number(self.first_frame_ms)

    def snapshot(self, result):
        """Convert TEN's rolling audio_frame_timestamp window to segment offsets."""
        if result["audio_timestamp_basis"] != "audio_frame_timestamp":
            raise ValueError("unexpected TEN clock")
        # TEN includes pre-roll in both the speech onset and the rolling window.
        # An utterance already in progress at RTC join can start before frame 0.
        start = result["speech_start_ms"]
        left = result["window_start_ms"]
        end = number(result["window_end_ms"])
        if type(start) is not int or type(left) is not int or end < max(left, start):
            raise ValueError("invalid TEN window")
        if start < self.first_frame_ms and end <= self.first_frame_ms:
            raise ValueError("TEN window precedes RTC audio")
        start = max(start, self.first_frame_ms)
        if type(result["asr_final"]) is not bool or type(result["alignment_valid"]) is not bool:
            raise ValueError("invalid transcription flags")
        if not isinstance(result["sentence_text"], str):
            raise ValueError("invalid transcript")
        return dict(
            event="asr.snapshot", audio_clock="rtc_user_pcm_ms",
            turn_id=number(result["turn_id"]), speech_epoch=number(result["speech_epoch"]),
            window_id=number(result["window_id"]), speech_epoch_start_ms=start - self.first_frame_ms,
            window_start_ms=max(0, left - start), window_end_ms=end - start,
            sentence_text=result["sentence_text"], asr_final=result["asr_final"],
            alignment_valid=result["alignment_valid"], trigger=result["trigger"],
        )

    def frame(self, event, user):
        end = self.origin_unix_ms + event["speech_epoch_start_ms"] + event["window_end_ms"]
        timestamp = datetime.fromtimestamp(end / 1000, timezone.utc).isoformat(timespec="milliseconds")
        fields = dict(text=event["sentence_text"], user_id=user, timestamp=timestamp, result=event)
        if event["asr_final"]:
            return TranscriptionFrame(**fields, finalized=True)
        return InterimTranscriptionFrame(**fields)

    def history(self, segments, duration_ms):
        """Seal one complete batch, using only confirmed speech or acknowledged playout."""
        number(duration_ms)
        unique = {}
        for item in segments:
            key = item["id"]
            if not isinstance(key, str) or not key:
                raise ValueError("missing segment id")
            if key in unique and unique[key] != item:
                raise ValueError("conflicting segment")
            unique[key] = item

        entries = {}
        for item in sorted(unique.values(), key=lambda part: number(part["start_ms"])):
            role = item["role"]
            start, end = item["start_ms"], number(item["end_ms"])
            if role not in ("user", "assistant") or not start < end <= duration_ms:
                raise ValueError("invalid speech interval")
            if item.get("confirmed") is not True:
                continue
            content = item["content"].strip()
            if not content:
                continue
            key = role, start
            if key in entries:
                entries[key]["content"] += content
                entries[key]["speech_end_ms"] = max(entries[key]["speech_end_ms"], self.origin_unix_ms + end)
            else:
                entries[key] = dict(role=role, content=content, speech_start_ms=self.origin_unix_ms + start,
                                    speech_end_ms=self.origin_unix_ms + end)
        return list(entries.values())


class SpeechTurn:
    """Only confirmed EOS and the final snapshot for every segment commit the turn."""

    def __init__(self, turn_id):
        self.turn_id = turn_id
        self.segments = {}
        self.ended = False
        self.committed = False
        self.conflict = False

    def committed_snapshot(self):
        """Keep every confirmed epoch, including intentional repetitions."""
        if not self.committed or self.conflict:
            raise ValueError("incomplete speech")
        parts = [self.segments[key] for key in sorted(self.segments)]
        if len(parts) == 1:
            return parts[0]
        first = parts[0]["speech_epoch_start_ms"]
        last = parts[-1]
        end = last["speech_epoch_start_ms"] + last["window_end_ms"]
        return dict(last, speech_epoch_start_ms=first, window_start_ms=0, window_end_ms=end - first,
                    sentence_text="".join(part["sentence_text"] for part in parts),
                    alignment_valid=all(part["alignment_valid"] for part in parts))

    def accept(self, event):
        if number(event["turn_id"]) != self.turn_id:
            return False
        epoch = number(event["speech_epoch"])
        kind = event["event"]
        previous = self.segments.get(epoch)
        if previous and previous["asr_final"] and kind == "asr.snapshot":
            if event["asr_final"] and event["sentence_text"] != previous["sentence_text"]:
                self.conflict = True
            return False
        if self.committed or self.conflict:
            return False
        if kind == "asr.snapshot":
            if self.segments and epoch < max(self.segments) and (
                epoch not in self.segments or not event["asr_final"]
            ):
                return False
            if previous and (event["window_id"] < previous["window_id"] or
                             event["window_id"] == previous["window_id"] and not event["asr_final"]):
                return False
            if self.segments and epoch > max(self.segments):
                self.ended = False
            self.segments[epoch] = event
        elif kind in ("speech.start", "speech.resumed", "speech.end_confirmed", "speech.end_candidate"):
            if self.segments and epoch < max(self.segments):
                return False
            self.segments.setdefault(epoch, None)
            self.ended = kind == "speech.end_confirmed"
        else:
            raise ValueError("unknown speech event")
        self.committed = self.ended and all(s and s["asr_final"] for s in self.segments.values())
        return True
