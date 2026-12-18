"""Read-only contract replay. All decisions, clocks and Mac receipts come from fixtures."""

import argparse
import json
from pathlib import Path

from .events import AudioClock, SpeechTurn, number


class Replay:
    """Simulate one task and speech turn. No live transport or input drivers."""

    def __init__(self, header):
        self.call = header["call_id"]
        self.generation = number(header["generation"])
        self.clock = AudioClock(header["origin_unix_ms"], header["first_frame_ms"])
        self.turn = SpeechTurn(header["turn_id"])
        self.seen = set()
        self.now = 0
        self.closed = False
        self.disconnected = set()
        self.cancelled = None
        self.deadline = None
        self.last_contact = None
        self.stalled = 0
        self.revision = 0
        self.window = None
        self.planned_text = None
        self.pending = []
        self.sent = []
        self.verified = set()
        self.state = "idle"
        self.frame = None

    def _expire(self):
        if self.deadline is not None and self.now >= self.deadline:
            self.cancelled = "deadline"
        elif self.last_contact is not None and self.now - self.last_contact > 15000:
            self.cancelled = "lost_contact"
        elif self.stalled >= 60:
            self.cancelled = "no_progress"

    def _dispatch(self):
        if self.cancelled or self.disconnected or self.closed or not self.pending:
            return
        if self.sent and self.sent[-1] not in self.verified:
            return
        step = self.pending[0]
        if self.frame is None or self.planned_text != self.frame.text:
            return
        if step["action"] != "open_bilibili" and not self.turn.committed:
            return
        if self.deadline is None:
            self.deadline = self.now + 90000
        self.sent.append(step["id"])
        self.pending.pop(0)
        self.last_contact = self.now
        self.state = "dispatched"

    def _decision(self, decision):
        # The fake model emits the latest complete list of remaining steps.
        if (self.frame is None or decision["based_on_window"] != self.window
                or decision["base_plan_revision"] != self.revision
                or decision["speech_epoch"] != self.frame.result["speech_epoch"]
                or decision["based_on_seq"] != self.frame.result["seq"]):
            return "stale_decision"
        steps = decision["steps"]
        if len({step["id"] for step in steps}) != len(steps):
            raise ValueError("duplicate step")
        for step in steps:
            if step["action"] not in ("open_bilibili", "search", "sort_results"):
                raise ValueError("unsupported replay action")
        self.pending = [step for step in steps if step["id"] not in self.sent]
        self.planned_text = self.frame.text
        self.revision += 1
        return "plan"

    def _receipt(self, event):
        if not self.sent or event["step_id"] != self.sent[-1] or event["step_id"] in self.verified:
            return "stale_receipt"
        self.last_contact = None
        if event.get("state") == "blocked":
            self.cancelled = "blocked"
        elif event.get("state") == "loading":
            self.state = "loading"
        elif event["status"] == "finished" and event.get("verified") is True:
            self.verified.add(event["step_id"])
            self.state = "verified"
        else:
            self.state = "unverified"
        return self.state

    def _apply(self, event):
        kind = event["event"]
        if (self.closed or event.get("call_id", self.call) != self.call
                or event.get("generation", self.generation) != self.generation):
            return "stale_session"
        seq = number(event["seq"])
        if seq in self.seen:
            return "duplicate"
        self.seen.add(seq)
        if kind in ("session.closed", "rtc.agent_offline", "rtc.join_timeout"):
            self.closed = True
            return "closed"
        if kind in ("cancel", "share.revoked"):
            self.cancelled = "cancelled"
        if not self.cancelled:
            self._expire()
        if self.cancelled:
            return self.cancelled
        if kind in ("bridge.down", "rtc.reconnecting"):
            self.disconnected.add(kind)
            return "frozen"
        if kind in ("bridge.restored", "rtc.restored"):
            if event.get("continuity_verified") is not True:
                self.closed = True
                return "closed"
            self.disconnected.discard("bridge.down" if kind == "bridge.restored" else "rtc.reconnecting")
            return "restored"
        if kind in ("tick", "share.heartbeat"):
            return "tick"
        if kind in ("mac.poll", "mac.batch"):
            if self.last_contact is None or event["step_id"] != self.sent[-1]:
                return "stale_receipt"
            self.last_contact = self.now
            if kind == "mac.batch":
                self.stalled = 0 if event["progress"] is True else self.stalled + 1
                self._expire()
            return kind
        if kind == "mac.receipt":
            return self._receipt(event)
        if self.disconnected:
            return "frozen"
        if kind == "model.decision":
            return self._decision(event)
        if kind == "aligned_periodic_asr_result":
            event = dict(self.clock.snapshot(event["result"]), v=1, call_id=self.call,
                         generation=self.generation, seq=seq)
        if not self.turn.accept(event):
            if self.turn.conflict:
                self.cancelled = "conflicting_final"
            return "ignored"
        if event["event"] == "asr.snapshot":
            if event["speech_epoch"] < max(self.turn.segments):
                return "prior_segment_final"
            self.frame = self.clock.frame(event, "fixture-user")
            self.window = self.frame.result["window_id"]
            if self.frame.text != self.planned_text:
                self.pending.clear()
        elif kind in ("speech.start", "speech.resumed"):
            self.pending.clear()
            self.frame = None
            self.window = None
        return event["event"]

    def advance(self, event):
        if number(event["at_ms"]) < self.now:
            raise ValueError("replay clock moved backwards")
        self.now = event["at_ms"]
        outcome = self._apply(event)
        if self.closed or self.cancelled:
            self.pending.clear()
        elif outcome not in ("stale_session", "duplicate", "ignored", "stale_decision", "stale_receipt"):
            self._dispatch()
        return dict(ms=self.now, event=event["event"], outcome=outcome, revision=self.revision,
                    window=self.window, committed=self.turn.committed, dispatched=self.sent.copy(),
                    candidate=[step["id"] for step in self.pending], verified=sorted(self.verified),
                    status="closed" if self.closed else self.cancelled or self.state,
                    remaining_ms=None if self.deadline is None else max(0, self.deadline - self.now),
                    stalled=self.stalled)


def replay(path):
    data = json.loads(path.read_text())
    session = Replay(data["session"])
    for event in data["events"]:
        yield session.advance(event)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    for row in replay(parser.parse_args().fixture):
        print(json.dumps(row, ensure_ascii=False))
