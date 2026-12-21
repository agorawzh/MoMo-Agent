"""Per-call task state. All transitions run on the Pipecat event loop."""
import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
import time
import uuid

from pipecat.frames.frames import CancelFrame, EndFrame, InterimTranscriptionFrame, TranscriptionFrame
from pipecat.processors.frame_processor import FrameProcessor
from action_receipts import write_key
from voice_decision import emergency_stop
from .intent import Snapshot, TaskContext, has_content


@dataclass(frozen=True)
class SpeechPrefix:
    snapshot: Snapshot
    grant: str
    expires: float


@dataclass(frozen=True)
class Proposal:
    key: str
    admissible: bool = True
    evidence: str | None = None


@dataclass(frozen=True)
class Receipt:
    state: str
    message: str
    reason: str = ""
    stage: str | None = None
    dispatched: bool | None = None
    step_id: str | None = None
    retryable: bool = False

    def evidence(self):
        """Machine fields safe for both the Pipecat callback and the next decision."""
        return dict(reason=self.reason, stage=self.stage, dispatched=self.dispatched,
                    step_id=self.step_id, retryable=self.retryable)


@dataclass
class Goal:
    key: str
    origin: tuple
    request: str
    deadline: float
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    interrupted_command: str = ""
    revision: int = 1
    state: str = "running"
    receipt: Receipt | None = None
    updates: dict = field(default_factory=dict)
    worker: asyncio.Future | None = None
    plan: dict | None = None
    invalidate: Callable | None = None
    write_targets: dict = field(default_factory=dict)

    @property
    def provisional(self):
        stream = self.plan and self.plan.get("stream")
        return stream if stream and not stream.confirmed.is_set() else None

    def revise(self, scope, text):
        prior = self.request if scope == self.origin else None
        if self.updates.get(scope, prior) == text:
            return False
        self.updates[scope] = text
        self.revision += 1
        return True

    def summary(self):
        # Only the task, not intervening chat, should ground a follow-up.
        if self.plan:
            return self.plan["text"].split("\n本轮原话：", 1)[0].removeprefix("任务：")[:160]
        latest = next(reversed(self.updates.values()), "")
        return (self.request[:80] + (" / " + latest[-76:] if latest else ""))[:160]


class CallTasks(FrameProcessor):
    """Speech interrupts playout. Only task events can retire an accepted goal."""

    def __init__(self, intent, resolve, execute=None, *, budget=90, dive=None):
        super().__init__()
        self.intent = intent
        self.journal = intent.journal
        self.intent.on_update = self.update
        self.resolve = resolve
        self.execute = execute
        self.dive = dive
        self.tools = None
        if dive:
            self.intent.streaming = True
            self.intent.on_decision = self.on_decision
            self.intent.interpret = self.interpret
            self.intent.revalidate = self.revalidate
            self.intent.read_context = self.jev_context
        self.budget = budget
        self.goal = self.scope = self.proposal = self.latest = None
        self.final_seen = False
        self.since = 0
        self.stable = False
        self.reported = self.sealed = self.closed = False
        self.related = False
        self.retiring = set()
        # Local to this call and grant. Pipecat call IDs change across turns.
        self.uncertain = set()
        self.last_revision = None
        self.last_outcome = ("", "", None)
        self.early_actions = {}
        self.waiting = None
        self.waiting_check = None
        self.waiting_timer = None
        self.consuming = None

    def jev_context(self):
        """Project machine facts only, synchronously on the Pipecat loop."""
        if self.closed or self.sealed or self.latest is None:
            return None
        goal = self.goal
        action = (goal.plan or {}).get("action") if goal else None
        outcome, stage, sent = self.last_outcome
        return TaskContext(
            identity=goal.id if goal else "", revision=goal.revision if goal else 0,
            status=goal.state if goal else "idle",
            action=action if action in ("computer", "steer", "up", "down", "find", "dictation") else "",
            pending=bool(self.waiting or self.dive.pending), collecting=bool(self.dive.collecting),
            uncertain=bool(self.uncertain or self.dive.unresolved_writes),
            outcome=outcome, stage=stage, dispatched=sent)

    def disposition(self, snapshot, state):
        snapshot.disposition = state
        self.journal.event("dive_final", turn=snapshot.turn, speech_epoch=snapshot.epoch,
                           revision=snapshot.revision, state=state)

    def finish_waiting(self, state):
        if not self.waiting:
            return
        snapshot, self.waiting = self.waiting, None
        check, self.waiting_check = self.waiting_check, None
        if check and check is not asyncio.current_task() and not check.done():
            check.cancel()
            self.retiring.add(check)
            check.add_done_callback(self.retiring.discard)
        self.waiting_timer.cancel()
        self.waiting_timer = None
        self.disposition(snapshot, state)
        if state in ("merged", "replaced"):
            return
        self.dive.context.set_messages([])
        # begin() may have copied this context before the new transcript
        # arrived. Invalidate its derivative predictions, not archived speech.
        self.intent.previous = ""
        prediction = self.intent.latest
        if prediction and prediction.prior_revision == snapshot.revision:
            prediction.prior = ""
            if not prediction.dispatched and not prediction.disposition:
                self.disposition(prediction, state)
            if self.intent.pending is prediction:
                self.intent.pending = None
            self.intent.latest = self.latest = self.proposal = None
            self.stable = False
        if (snapshot.handoff_goal and self.goal and self.goal.id == snapshot.handoff_goal
                and self.goal.state == "running" and not self.sealed):
            self.stop(state)

    def split_request(self, expires):
        """An EOS followed by SOS is not itself a timeout. Keep the grant, never a partial action."""
        previous = self.latest
        if (self.sealed or not self.dive or self.dive.draft or self.waiting or self.dive.pending
                or not previous or not previous.valid or previous.command or previous.local_reason
                or previous.grant_error or time.monotonic() >= expires):
            return None
        active = self.goal if self.goal and self.goal.state == "running" else None
        if active and (not active.provisional or not active.plan.get("navigation")):
            return None
        # A newer window may still be queued behind the preceding inference.
        grant = previous.grant_revision
        processing = self.intent.processing
        if not grant and processing and (processing.turn, processing.epoch) == self.scope:
            grant = processing.grant_revision
        if active:
            grant = grant or active.plan["revision"]
            if grant != active.plan["revision"]:
                return None
            active.provisional.current.clear()
            # Keep the admitted target frozen. Never mutate a snapshot still
            # being read by the intent worker or lend it a new grant.
            previous = replace(previous, handoff_goal=active.id, text=active.summary(),
                               deadline=min(previous.deadline, active.deadline))
            self.keep_waiting(previous)
        return SpeechPrefix(previous, grant, expires) if grant else None

    def attach_prefix(self, final, prefix):
        previous, grant = prefix.snapshot, prefix.grant
        text = final["sentence_text"].strip()
        current = self.latest
        if (self.closed or self.sealed or self.dive.draft or self.reported or self.final_seen
                or (current and (current.dispatched or current.disposition or current.command
                                 or current.final or current.local_reason or not current.valid or current.grant_error))
                or time.monotonic() >= prefix.expires or not final["alignment_valid"]
                or not has_content(text) or len(text) > 512):
            return
        if emergency_stop(text) or self.dive.veto(text):
            if self.waiting is previous:
                self.finish_waiting("cancelled")
            return
        if self.waiting is previous:
            previous.text = text
            previous.final = True
        elif not self.waiting and not previous.dispatched:
            self.dive.pending = text
            self.dive.pending_revision = grant
            self.dive.pending_since = previous.received
        else:
            return
        self.intent.attach_context(text)
        self.journal.event("dive_prefix", turn=previous.turn, successor=self.scope[0])

    def hold_final(self, navigation: Goal | None = None):
        """Keep a committed utterance through an overlapping speech boundary."""
        previous = self.latest
        if (self.sealed or not previous or not previous.final or not previous.valid
                or previous.disposition or previous.local_reason or previous.grant_error
                or (previous.dispatched and not navigation)):
            return
        if self.waiting:
            # A new speech boundary is not evidence of a contradictory instruction.
            # Keep the outstanding request until a semantic decision consumes it.
            return
        if navigation:
            # A provisional tool can already own reservations. Freeze it in
            # place so that only the existing receipt/steer path can proceed.
            stream = navigation.provisional
            if (not stream or stream.mode != "navigate" or stream.scope != (previous.turn, previous.epoch)
                    or previous.command or previous.model_error or self.dive.collecting
                    or (previous.grant_revision and previous.grant_revision != navigation.plan["revision"])):
                return
            stream.current.clear()
            previous.handoff_goal = navigation.id
            previous.deadline = min(previous.deadline, navigation.deadline)
        self.keep_waiting(previous)

    def keep_waiting(self, previous):
        self.waiting = previous
        self.disposition(previous, "waiting")
        remaining = min(previous.deadline, previous.received + 30) - time.monotonic()
        self.waiting_timer = asyncio.get_running_loop().call_later(max(0, remaining), self.finish_waiting, "expired")

    def on_decision(self, snapshot):
        """A completed navigation can outlive speech, but never a correction or a revoked lease."""
        pending = self.waiting
        if (not pending or not pending.final or pending.dispatched or pending.handoff_goal
                or pending.command or pending.model_error or pending.grant_error or not pending.plan
                or self.closed or self.sealed or self.dive.draft or self.retiring
                or (self.goal and self.goal.state == "running")):
            return
        if snapshot is not pending and snapshot is not self.latest:
            return
        current = self.latest
        if current and (current.choice not in ("WAIT", "CHAT") or not current.valid or not current.text
                        or current.local_reason or current.model_error or current.grant_error):
            return
        if (pending.choice not in ("START", "APPEND") or pending.plan.get("stream") != "navigate"
                or pending.plan.get("delivery") or pending.plan.get("field")
                or (self.waiting_check and not self.waiting_check.done())):
            return
        self.waiting_check = self.create_task(self.resume_navigation(pending, current))

    async def resume_navigation(self, pending, current):
        status = await self.dive.grant()
        if (self.closed or self.sealed or self.waiting is not pending or self.latest is not current
                or self.dive.draft or self.retiring or (self.goal and self.goal.state == "running")
                or time.monotonic() >= min(pending.deadline, pending.received + 30)):
            return
        if (not status or status["revision"] != pending.grant_revision
                or status["revision"] != pending.plan.get("_grant")):
            self.finish_waiting("revoked")
            return
        plan = self.dive.plan(pending, pending.choice)
        if (not plan or not plan.get("navigation") or plan.get("delivery") or plan.get("field")
                or self.operation_keys(plan, pending.text) & self.uncertain):
            return
        proposal = self.resolve(pending.text)
        if not proposal or not proposal.admissible:
            return
        self.finish_waiting("merged")
        if current:
            current.prior_revision = None
        self.intent.previous = ""
        self.dive.pending = ""
        self.dive.pending_revision = None
        plan["early_actions"] = {}
        self.submit_goal(proposal, pending, plan, False)
        pending.dispatched = True
        self.disposition(pending, "dispatch")

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, (CancelFrame, EndFrame)):
            await self.close()
        elif isinstance(frame, (InterimTranscriptionFrame, TranscriptionFrame)) and frame.result:
            if self.dive and frame.result["asr_final"]:
                # An old frame may be delivered after a timeout or a new turn.
                if self.consuming and self.consuming[0] is frame:
                    _, ack = self.consuming
                    if not ack.done() and self.scope == (frame.result["turn_id"], frame.result["speech_epoch"]):
                        self.intent.observe(frame.result)
                        ack.set_result(None)
                        if not self.sealed and not self.dive.collecting and self.latest and self.latest.valid:
                            await self.push_frame(frame, direction)
                return
            elif not self.final_seen or frame.result["asr_final"] or (
                    self.dive and frame.result.get("before_eos") and not self.sealed):
                self.intent.observe(frame.result)
        await self.push_frame(frame, direction)

    def begin(self, turn, epoch):
        if self.closed or self.scope == (turn, epoch):
            return
        if self.dive and self.scope and (turn, epoch) < self.scope:
            return
        if self.dive:
            provisional = self.goal if self.goal and self.goal.provisional else None
            if provisional and provisional.state == "running":
                self.hold_final(provisional)
                if not self.waiting or self.waiting.handoff_goal != provisional.id:
                    self.stop("unconfirmed")
                    provisional.plan["stream"] = None
            else:
                if provisional:
                    provisional.plan["stream"] = None
                self.hold_final()
            # A failed operation has no authority over another utterance.
            # An unverified result can only ground a separately checked navigation.
            previous = self.goal
            if previous and previous.plan:
                self.last_revision = previous.plan["revision"]
            if previous and previous.state not in ("running", "verified", "unverified") and not (
                    previous.state == "interrupted" and previous.receipt and previous.receipt.reason == "repeat"):
                self.goal = None
        self.scope = (turn, epoch)
        # Each speech epoch shares one receipt set across ASR revisions,
        # desktop steers and a completed prefix followed by a new tool call.
        self.early_actions = {}
        self.final_seen = False
        self.latest = self.proposal = None
        self.reported = self.sealed = self.related = False
        # The recognizer's window is per utterance. The goal and deadline are per call.
        active = self.goal and self.goal.state in ("running", "verified")
        prior = self.goal.summary() if active else None
        if self.dive:
            prior = self.dive.prior(self.goal)
            if self.waiting and not self.waiting.command:
                prior = self.waiting.text[:160]
        self.intent.begin(turn, epoch, prior=prior)

    def check_final(self, event):
        """An early final may precede semantic EOS. Invalidate pending input immediately."""
        if self.scope != (event["turn_id"], event["speech_epoch"]):
            return
        self.final_seen = True
        text = event["sentence_text"].strip()
        if emergency_stop(text) or (self.dive and self.dive.veto(text) and not self.dive.replacement(text)):
            self.stop()
        elif self.dive and text and not has_content(text) and event["alignment_valid"]:
            # A stand-alone punctuation window is not an edit, a cancel
            # or permission to finish a provisional desktop command.
            if self.goal and (self.goal.origin == self.scope or self.goal.provisional):
                self.stop("invalid_final")
            self.sealed = True
        elif not has_content(text) or not event["alignment_valid"]:
            self.finish_waiting("invalid_final")
            if self.dive and self.dive.draft:
                self.dive.draft.frozen = True
            if self.goal and (self.goal.origin == self.scope or self.goal.provisional):
                self.stop("invalid_final")
            self.sealed = True
        elif self.latest and self.latest.text != text:
            # Until the committed frame arrives even a delayed START for the
            # previous partial must not acquire execution rights.
            self.latest = None
            if self.goal and self.goal.provisional:
                self.goal.provisional.current.clear()

    def invalidate_final(self, reason):
        """Remove execution rights before allowing new audio or late frames."""
        self.finish_waiting(reason)
        if self.dive.draft:
            self.dive.draft.frozen = True
        if self.goal and (self.goal.origin == self.scope or self.goal.provisional):
            self.stop(reason)
        self.sealed = True
        self.latest = None
        self.intent.latest = self.intent.pending = None

    def record(self, goal):
        self.journal.event("call_task", goal=goal.id, task_id=goal.task_id, revision=goal.revision,
                           reason=goal.receipt.reason if goal.receipt else None,
                           step_id=goal.receipt.step_id if goal.receipt else None,
                           stage=goal.receipt.stage if goal.receipt else None,
                           dispatched=goal.receipt.dispatched if goal.receipt else None,
                           turn=goal.origin[0], speech_epoch=goal.origin[1], state=goal.state)

    async def wait_for_edit(self, snapshot, plan):
        """Drain a protected Pipecat tool without interrupting its in-flight write."""
        goal = self.goal
        if (not snapshot.final or not goal or goal.state != "running" or not goal.plan
                or not (goal.plan.get("field") or goal.plan["action"] == "dictation")
                or goal.origin == (snapshot.turn, snapshot.epoch)
                or plan.get("action") not in ("computer", "steer", "up", "down", "find")):
            return False
        if not goal.worker or goal.plan["revision"] != plan.get("_grant"):
            snapshot.grant_error = "grant_changed"
            return False
        self.journal.event("dive_wait_for_edit", turn=snapshot.turn)
        done, _ = await asyncio.wait({goal.worker}, timeout=max(0, snapshot.deadline - time.monotonic()))
        if not done:
            snapshot.local_reason = "expired"
        elif self.closed or self.sealed or self.latest is not snapshot or self.goal is not goal:
            snapshot.local_reason = "superseded"
        return True

    async def interpret(self, snapshot):
        plan = await self.dive.interpret(snapshot, self.goal)
        if (self.intent.needs_review(snapshot) and plan.get("_grant") and not snapshot.command
                and not self.dive.collecting and not snapshot.dispatched
                and plan.get("action") in ("computer", "steer", "up", "down", "find")):
            started = time.monotonic()
            direct = await self.tools.review_directive(snapshot)
            fresh = self.intent.needs_review(snapshot)
            self.journal.event("dive_directive_review", turn=snapshot.turn, revision=snapshot.revision,
                               final=snapshot.final, direct=direct, stale=not fresh,
                               milliseconds=round(1000 * (time.monotonic() - started)))
            if fresh and direct is False:
                # Do not turn a rejected quotation into pending instructions.
                return {"action": "wait"}
            # A review has no authority to mint or extend a desktop grant.
            if self.intent.latest is snapshot and not self.sealed:
                status = await self.dive.grant()
                if not status or status.get("revision") != plan["_grant"]:
                    snapshot.grant_error = "grant_changed"
                    return {}
        if await self.wait_for_edit(snapshot, plan) and not snapshot.local_reason:
            status = await self.dive.grant()
            if not status or status.get("revision") != plan.get("_grant"):
                snapshot.grant_error = "grant_changed"
        return plan

    async def revalidate(self, snapshot):
        """A terminal transcript may reuse understanding, never a stale grant."""
        if (self.closed or self.sealed or self.latest is not snapshot or snapshot.local_reason
                or snapshot.grant_error or snapshot.choice == "CANCEL"):
            return False
        await self.wait_for_edit(snapshot, snapshot.plan or {})
        if snapshot.local_reason or snapshot.grant_error:
            return False
        if time.monotonic() >= snapshot.deadline:
            snapshot.local_reason = "expired"
            return False
        status = await self.dive.grant()
        if not status:
            snapshot.grant_error = "grant_unavailable" if status is None else "grant_denied"
        elif (snapshot.plan or {}).get("_grant") != status["revision"]:
            snapshot.grant_error = "grant_changed"
        return (not snapshot.grant_error and not self.closed and not self.sealed
                and self.latest is snapshot and time.monotonic() < snapshot.deadline)

    def stop(self, reason="cancelled"):
        self.sealed = True
        if self.dive:
            self.finish_waiting(reason)
            if reason in ("cancelled", "closed", "revoked"):
                self.dive.clear()
                self.last_outcome = ("", "", None)
            elif self.dive.draft:
                self.dive.draft.frozen = True
        goal = self.goal
        if goal and goal.state == "running":
            if self.dive:
                self.remember_writes(goal)
            self.related = True
            goal.state = reason
            self.record(goal)
            if goal.invalidate:
                goal.invalidate()
            if self.tools:
                if not goal.worker.done():
                    goal.worker.set_result(None)
                retiring = self.create_task(self.tools.cancel_function_call(goal.id, reason=reason))
            else:
                goal.worker.cancel()
                retiring = goal.worker
            self.retiring.add(retiring)
            retiring.add_done_callback(self.retiring.discard)
        elif self.dive and goal and reason in ("cancelled", "revoked"):
            self.goal = None

    def update(self, snapshot, choice):
        """Apply recognition and semantic events synchronously, before scheduling I/O."""
        if self.closed or (snapshot.turn, snapshot.epoch) != self.scope:
            return False
        if choice is None:
            snapshot.outcome = None
            proposed = self.resolve(snapshot.text) if snapshot.valid else None
            if self.goal and self.goal.provisional and self.latest is not snapshot:
                # No further steps from an older interpretation during a correction.
                self.goal.provisional.current.clear()
            repeated = proposed and proposed == self.proposal
            if not repeated:
                self.since = time.monotonic()
            self.stable = bool(repeated and time.monotonic() - self.since >= .2)
            self.proposal = proposed
            self.latest = snapshot
            if self.dive and not self.sealed:
                if snapshot.deadline is None:
                    snapshot.history = tuple(self.dive.context.get_messages()[-10:])
                    snapshot.deadline = snapshot.received + self.budget
                    if self.waiting:
                        snapshot.prior_revision = self.waiting.revision
                if self.dive.veto(snapshot.text):
                    self.stop()
                    if not snapshot.final:
                        # The cancellation takes effect now. A later, complete
                        # correction in this same utterance still gets a hearing.
                        self.sealed = False
                        snapshot.local_reason = "negated"
                        return False
                    if not self.dive.replacement(snapshot.text):
                        return False
                    self.sealed = False
                    self.reported = False
                    snapshot.history = ()
                    snapshot.prior = ""
                    snapshot.prior_revision = None
                if not snapshot.valid and snapshot.final and self.dive.draft:
                    self.dive.draft.frozen = True
            goal = self.goal
            replaced = proposed and goal and proposed.key != goal.key
            if goal and (goal.origin == self.scope or goal.provisional) and (not snapshot.valid or replaced):
                self.stop("superseded")
            return False
        if self.latest is not snapshot:
            snapshot.outcome = "stale_revision"
            return False
        if snapshot.local_reason:
            if snapshot.final and self.goal and self.goal.provisional:
                self.stop("unconfirmed")
            return False
        if choice == "CANCEL" or (self.dive and (snapshot.plan or {}).get("action") == "pause"):
            self.stop()
            return False
        if self.sealed:
            return False
        goal, proposal = self.goal, self.proposal
        plan = None
        follow_up = False
        if self.dive:
            failure = snapshot.grant_error or snapshot.model_error
            if failure or time.monotonic() >= snapshot.deadline:
                snapshot.outcome = failure or "expired"
                if snapshot.grant_error in ("grant_changed", "grant_denied"):
                    self.stop("revoked")
                elif goal and goal.provisional and snapshot.final:
                    self.stop("unconfirmed")
                return False
            if snapshot.prior_revision is not None:
                prior = self.waiting
                if not prior or snapshot.prior_revision != prior.revision:
                    snapshot.outcome = "expired"
                    return False
                if not snapshot.final and prior.command:
                    snapshot.outcome = "awaiting_confirmation"
                    return False
                grant = (snapshot.plan or {}).get("_grant")
                if prior.handoff_goal:
                    if (not goal or goal.id != prior.handoff_goal or goal.state != "running"
                            or not goal.provisional or time.monotonic() >= prior.deadline):
                        self.finish_waiting("cannot_continue")
                        snapshot.outcome = "cannot_continue"
                        return False
                    # The previous final's own grant lookup may still be in
                    # flight. The new lookup must match the active tool lease.
                    if goal.plan["revision"] != grant:
                        self.stop("revoked")
                        snapshot.outcome = "grant_changed"
                        return False
                require_prior_grant = not prior.handoff_goal or prior.grant_revision is not None
                if prior.grant_error or (require_prior_grant and prior.grant_revision != grant):
                    self.stop("revoked")
                    snapshot.outcome = "grant_changed"
                    return False
                if prior.handoff_goal and choice in ("WAIT", "CHAT"):
                    # A non-command cannot authorize a changed or unfinished prefix.
                    # Resume only the same already-running navigation confirmed by ASR.
                    stream = goal.provisional
                    if (snapshot.final and prior.final and not prior.model_error
                            and prior.text.rstrip("。") == stream.transcript.rstrip("。")):
                        self.finish_waiting("merged")
                        snapshot.prior_revision = None
                        stream.confirm()
                        snapshot.outcome = "confirmed"
                    else:
                        snapshot.outcome = "awaiting_confirmation"
                    return False
            content = self.dive.content_action(snapshot, goal)
            if content:
                if snapshot.final and snapshot.prior_revision is not None:
                    self.finish_waiting("merged")
                    snapshot.prior_revision = None
                snapshot.outcome = content
                if content != "body_ready":
                    if snapshot.final and goal and goal.provisional:
                        self.stop("unconfirmed")
                    return False
                choice = "START"
            if choice == "CHAT" and goal and (goal.origin == self.scope or goal.provisional):
                self.stop("superseded")
                return False
            plan = self.dive.plan(snapshot, choice, early_actions=self.early_actions)
            if not plan:
                decision = snapshot.plan or {}
                if snapshot.outcome == "unconfirmed_field":
                    if snapshot.final and goal and goal.provisional:
                        self.stop("unconfirmed")
                    return False
                if choice in ("WAIT", "CHAT"):
                    snapshot.outcome = "incomplete" if choice == "WAIT" else "ignored"
                    if snapshot.final and choice == "CHAT":
                        self.dive.pending = ""
                        self.dive.pending_revision = None
                elif not decision.get("_grant"):
                    snapshot.outcome = "grant_missing"
                else:
                    snapshot.outcome = "intent_conflict"
                if (snapshot.final and not self.waiting and not self.dive.collecting and snapshot.valid and decision.get("_grant")
                        and (choice == "WAIT" or decision.get("action") == "clarify")):
                    self.dive.pending_revision = decision["_grant"]
                    self.dive.pending = " ".join(filter(None, (self.dive.pending, snapshot.text.rstrip("。"))))[-512:]
                    self.dive.pending_since = time.monotonic()
                if snapshot.final and goal and goal.provisional:
                    self.stop("unconfirmed")
                return False
            plan["early_actions"] = self.early_actions
            if self.operation_keys(plan, snapshot.text) & self.uncertain:
                snapshot.outcome = "outcome_unknown"
                if goal and goal.provisional:
                    if snapshot.final and goal.origin == self.scope and goal.state != "running":
                        # Retire the provisional window without granting another action.
                        goal.plan["stream"] = None
                    else:
                        self.stop("unconfirmed")
                return False
            if goal and goal.provisional:
                stream = goal.provisional
                if goal.plan["revision"] != plan["revision"]:
                    self.stop("revoked")
                    snapshot.outcome = "grant_changed"
                    return False
                target = plan["text"].split("\n本轮原话：", 1)[0].removeprefix("任务：")
                # ASR frequently adds sentence punctuation at finalization.
                # A paraphrased model goal for the same utterance must not
                # click again. Never normalize the literal input itself.
                same_speech = stream.transcript.rstrip(" ，。！？,.!?") == snapshot.text.rstrip(" ，。！？,.!?")
                same_target = goal.plan["text"].rstrip(" 。.") == target.rstrip(" 。.")
                if (not plan.get("field") and stream.scope == self.scope and (same_target or same_speech)
                        and (not stream.literal or stream.literal in snapshot.text)
                        and goal.plan["count"] == plan.get("count") and not plan["delivery"]
                        and goal.plan.get("until") == plan.get("until")
                        and (goal.plan["action"] == plan["action"]
                             or {goal.plan["action"], plan["action"]} == {"computer", "steer"})
                        and (snapshot.final or (stream.literal == plan["stream"].literal
                                                and stream.site == plan["stream"].site
                                                and stream.mode == plan["stream"].mode))):
                    if snapshot.final:
                        stream.confirm()
                    else:
                        stream.current.set()
                    snapshot.outcome = "confirmed" if snapshot.final else "unchanged"
                    return False
                if goal.state != "running":
                    # A completed prefix can only advance with a verified receipt.
                    if goal.state != "verified" or not self.dive.can_continue(goal, snapshot, plan):
                        snapshot.outcome = "cannot_continue"
                        return False
                    self.reported = False
                    follow_up = True
                    choice = "START"
            prerequisite = None
            if snapshot.prior_revision is not None:
                prior = self.waiting
                if prior.handoff_goal:
                    if not snapshot.final and (not plan.get("navigation") or plan.get("independent")):
                        snapshot.outcome = "awaiting_confirmation"
                        return False
                    if (choice == "APPEND" or (choice == "START" and plan.get("navigation")
                                               and not plan.get("independent"))):
                        if not plan.get("navigation") or plan["delivery"]:
                            snapshot.outcome = "ambiguous_follow_up"
                            if snapshot.final:
                                self.stop("unconfirmed")
                            return False
                        prerequisite = prior.text
                        choice = "APPEND"
                    self.finish_waiting("merged" if prerequisite else "replaced")
                    snapshot.prior_revision = None
                elif choice in ("APPEND", "STEER") and not snapshot.command:
                    if prior.command or plan["delivery"] or (goal and goal.state == "running"):
                        snapshot.outcome = "ambiguous_follow_up"
                        return False
                    self.finish_waiting("merged" if choice == "APPEND" else "replaced")
                    choice = "START"
                else:
                    self.finish_waiting("replaced")
            continued = (choice == "APPEND" and goal and goal.state == "verified"
                         and goal.plan.get("navigation") and plan.get("navigation")
                         and goal.plan["revision"] == plan["revision"])
            if not continued and (not goal or goal.state != "running") and choice in ("APPEND", "STEER"):
                choice = self.dive.resolve_follow_up(snapshot, plan, choice, self.last_revision,
                                                      not goal and self.last_outcome[1:] == ("preflight", False))
                if not choice:
                    return False
            if plan["action"] == "dictation":
                if goal and goal.state == "running":
                    snapshot.outcome = "busy"
                    return False
                follow_up = bool(goal and goal.state == "verified" and goal.plan["revision"] == plan["revision"])
                choice = "START"
            if goal and goal.state == "running":
                if goal.plan["revision"] != plan["revision"]:
                    self.stop("revoked")
                    return False
                if goal.plan["action"] == "dictation" or goal.plan.get("field"):
                    snapshot.outcome = "busy"
                    return False
                if plan.get("field") and goal.plan.get("navigation"):
                    # The field belongs to the current surface. Drain any
                    # navigation receipt before accepting a fresh field table.
                    choice = "APPEND"
                if ((prerequisite or goal.plan.get("navigation")) and plan.get("navigation") and goal.origin != self.scope
                        and (choice == "APPEND" or (choice == "START" and not plan["independent"]))):
                    # Keep the active Pipecat call alive so settle_revision can
                    # consume an in-flight receipt before OpenDive steers.
                    previous = prerequisite or (goal.plan.get("prerequisite", "")
                                                if goal.plan.get("segment") == self.scope else goal.summary())
                    plan.update(prerequisite=previous, segment=self.scope)
                    if previous and previous not in plan["text"]:
                        merged = ("先核对前置导航（只补缺失的导航，不重放已执行动作，不据此写入或提交）：" + previous
                                  + "\n当前目标：" + plan["text"])
                        if len(merged.encode()) > 4096:
                            snapshot.outcome = "goal_too_long"
                            self.stop("unconfirmed")
                            return False
                        plan["text"] = merged
                    choice = "APPEND"
                if (plan["action"] == "steer" or goal.origin == self.scope
                        or (goal.provisional and goal.provisional.scope == self.scope)):
                    choice = "STEER"
            elif choice in ("APPEND", "STEER"):
                if not self.dive.can_continue(goal, snapshot, plan):
                    snapshot.outcome = "cannot_continue"
                    return False
                follow_up = True
                if goal.state in ("interrupted", "unverified"):
                    plan["recover"] = goal.summary()
                    if goal.state == "unverified":
                        # A separate command on the visible surface gets its own
                        # deadline and identity, never the old plan or its rights.
                        plan["current_view_only"] = True
                        follow_up = False
                choice = "START"
            if follow_up and time.monotonic() >= goal.deadline:
                snapshot.outcome = "expired"
                return False
        if choice in ("WAIT", "CHAT"):
            return False
        same = goal and proposal and goal.key == proposal.key
        if self.dive and choice == "START" and goal and goal.origin != self.scope:
            same = False
        continuation = goal and (goal.state == "running" or (goal.origin == self.scope and not follow_up))
        if continuation and (choice in ("APPEND", "STEER") or same):
            self.related = True
            if choice == "STEER" and proposal and not same:
                self.stop("superseded")
                return False
            # A revision changes the pending request, not the identity of an
            # unchanged step. Only the latest text per utterance is retained.
            changed = goal.revise(self.scope, snapshot.text)
            if plan and goal.plan != plan and goal.state == "running":
                if not changed:
                    goal.revision += 1
                changed = True
                # A steer can enter through a new speech epoch while an earlier
                # desktop exchange is still returning. Retain its reservations.
                if self.dive:
                    plan["early_actions"] = goal.plan["early_actions"]
                goal.plan = plan
                if goal.invalidate:
                    goal.invalidate()
            if changed:
                snapshot.outcome = "revised"
                self.record(goal)
            return False
        if choice != "START" or not proposal or not proposal.admissible or self.reported:
            return False
        if not self.dive and not snapshot.final and not self.stable:
            return False
        self.reported = True
        if not self.execute:
            return True
        if goal and goal.state == "running":
            if self.dive and not snapshot.final:
                self.reported = False
                snapshot.outcome = "busy"
                return False
            self.stop("superseded")
            if not self.dive or not snapshot.final:
                return False
            self.sealed = False
        if self.retiring and not self.dive:
            return False
        self.related = True
        if self.dive:
            self.dive.pending = ""
            self.dive.pending_revision = None
            if plan["action"] == "dictation":
                self.dive.draft = None
            elif self.dive.draft:
                self.dive.draft.frozen = True
        self.submit_goal(proposal, snapshot, plan, follow_up)
        return True

    def submit_goal(self, proposal, snapshot, plan, follow_up):
        goal = self.goal
        deadline = goal.deadline if follow_up else snapshot.deadline or time.monotonic() + self.budget
        self.goal = Goal(proposal.key, (snapshot.turn, snapshot.epoch), snapshot.text, deadline, plan=plan)
        if follow_up:
            self.goal.task_id = goal.task_id
            self.goal.revision = goal.revision + 1
            if plan.get("recover"):
                self.goal.interrupted_command = goal.interrupted_command
        self.record(self.goal)
        snapshot.outcome = "dispatch"
        if self.dive:
            self.goal.worker = asyncio.get_running_loop().create_future()
            self.create_task(self.tools.submit(self.goal))
        else:
            self.goal.worker = asyncio.create_task(self.run_step(self.goal))

    async def run_step(self, goal):
        try:
            async with asyncio.timeout(max(0, goal.deadline - time.monotonic())):
                if self.retiring:
                    await asyncio.gather(*self.retiring, return_exceptions=True)
                receipt = await self.execute(goal)
        except TimeoutError:
            receipt = Receipt("expired", "任务已超时，结果尚未核实。")
        except (OSError, ValueError, KeyError, TypeError):
            receipt = Receipt("unverified", "暂时无法核实这次操作的结果。")
        self.settle(goal, receipt)

    @staticmethod
    def operation_keys(plan, speech):
        text = plan["text"].split("\n本轮原话：", 1)[0].removeprefix("任务：")
        value = plan.get("body") or plan.get("literal")
        keys = {(plan["revision"], "write", write_key(value))} if value else set()
        if not plan.get("body"):
            keys.update((plan["revision"], key) for phrase in (text, speech)
                        if (key := phrase.strip(" ，。！？,.!?").casefold()))
        return keys

    def remember_writes(self, goal):
        for writes in tuple(goal.write_targets.values()):
            for revision, digest, target in writes:
                self.dive.unresolved_writes.setdefault((revision, digest), set()).add(target)
                if target is None:
                    self.uncertain.add((revision, "write", digest))

    def settle(self, goal, receipt):
        if self.dive and not goal.worker.done():
            goal.worker.set_result(None)
        if not self.closed and self.goal is goal and goal.state == "running":
            goal.receipt = receipt
            goal.state = receipt.state
            if self.dive:
                # Never retain an answer, operation arguments or a step ID for JEV.
                self.last_outcome = (goal.state,
                                     receipt.stage if receipt.stage in ("preflight", "execution", "agent") else "",
                                     receipt.dispatched if type(receipt.dispatched) is bool else None)
                if (receipt.reason in ("outcome_unknown", "unknown", "contact_lost", "deadline",
                                       "function_call_timed_out", "function_call_failed")
                        or (receipt.state in ("unverified", "failed", "interrupted")
                            and (receipt.dispatched is not False or goal.plan.get("early_actions")))):
                    self.remember_writes(goal)
                    # Identifiable edits may be observed again. The actual
                    # write is checked at reservation against the new Mac target.
                    if (not goal.write_targets or goal.plan.get("delivery")
                            or not (goal.plan.get("literal") or goal.plan.get("body"))):
                        for speech in (goal.request, *goal.updates.values()):
                            self.uncertain.update(self.operation_keys(goal.plan, speech))
                self.dive.remember_result(goal)
            self.record(goal)
        else:
            self.journal.event("late_receipt", goal=goal.id, state=receipt.state)

    async def reply(self):
        """Bound the speech wait, never the lifetime of the underlying task."""
        if self.dive:
            return ""
        if not self.execute or self.closed:
            return None
        scope = self.scope
        if (self.proposal or self.goal) and self.intent.worker and not self.intent.worker.done():
            await asyncio.wait({self.intent.worker}, timeout=1)
        if scope != self.scope or self.closed:
            return None
        self.sealed = True
        goal = self.goal
        if not goal or not self.related:
            return None
        if goal.state == "running":
            await asyncio.wait({goal.worker}, timeout=2)
        if self.closed or scope != self.scope or goal is not self.goal:
            return None
        if goal.receipt:
            suffix = "这条回执只确认原步骤，追加或修改的要求尚未执行。" if scope != goal.origin else ""
            return goal.receipt.message + suffix
        if goal.state == "running":
            return "任务仍在处理中，还没有核实结果。"
        return "已停止后续操作，之前发出的动作可能已经生效。"

    async def close(self):
        if self.closed:
            return
        self.closed = True
        self.stop("closed")
        await self.intent.close()
        await asyncio.gather(*self.retiring, return_exceptions=True)
