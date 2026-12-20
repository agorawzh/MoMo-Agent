"""Replay Dive conversations through a real Pipecat worker with fake dependencies."""

import asyncio
from importlib.util import find_spec
import json
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat tests")

from pipecat.workers.runner import WorkerRunner
from realtime.dive import Dive
from realtime.intent import IntentShadow
from realtime.pipeline import VoicePipeline
from realtime.tasks import CallTasks


class RecordingJournal:
    def __init__(self):
        self.events = []
        self.lock = threading.Lock()

    def event(self, name, **fields):
        with self.lock:
            self.events.append(dict(fields, event=name))

    def count(self, predicate):
        with self.lock:
            return sum(predicate(event) for event in self.events)

    async def wait_count(self, predicate, count, timeout=3):
        try:
            async with asyncio.timeout(timeout):
                while self.count(predicate) < count:
                    await asyncio.sleep(.01)
        except TimeoutError as error:
            raise AssertionError(f"journal did not reach {count} matching events: {self.events}") from error


class FakeMac:
    """Record protocol calls and return deterministic desktop receipts."""

    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()
        self.fail_markers = set()
        self.hold_markers = set()
        self.edit_markers = set()
        self.working_steps = set()
        self.frames = 0

    def commands(self, command):
        with self.lock:
            return [dict(request) for request in self.requests
                    if request["command"] == command]

    async def wait_command(self, command, count, timeout=3):
        try:
            async with asyncio.timeout(timeout):
                while len(self.commands(command)) < count:
                    await asyncio.sleep(.01)
        except TimeoutError as error:
            raise AssertionError(
                f"Mac did not receive {count} {command} commands: {self.commands(command)}"
            ) from error

    @staticmethod
    def edit_frame(frame):
        field = dict(n=1, role="AXTextArea", title="Draft", x=20, y=20, w=300, h=160)
        return dict(status="decide", frame=frame, jpeg="jpeg", context="Frontmost app: TextEdit.\n",
                    focus="text_area", ax=dict(table=frame, frame_seq=1, frame=[1000, 1000],
                                                elements=[field], focused=1))

    def __call__(self, path, body):
        if path == "/desktop/status":
            return dict(direct=True, revision="grant-A", stream_actions=True)
        if path == "/desktop/observe":
            return dict(status="ok", scope="display", jpeg="frame")
        if path != "/desktop/computer":
            raise AssertionError(f"unexpected Mac path: {path}")

        request = dict(body)
        with self.lock:
            self.requests.append(request)
            self.frames += 1
            frame = f"frame-{self.frames}"

        command = request["command"]
        goal = request.get("text", "")
        if command == "interrupt":
            return dict(status="cancelled")
        if command == "poll":
            time.sleep(.015)
            return dict(status="working")
        if goal == "结果未知操作":
            return dict(status="failed", reason="outcome_unknown", stage="execution", dispatched=True)
        if any(marker in goal for marker in self.fail_markers):
            return dict(status="failed", answer="模拟失败")
        if command == "steer" or any(marker in goal for marker in self.hold_markers):
            return dict(status="working")
        if command == "start":
            if any(marker in goal for marker in self.edit_markers):
                return self.edit_frame(frame)
            return dict(status="decide", frame=frame, jpeg="jpeg",
                        system="Return one desktop action.", context="Frontmost app: Finder.\n")
        if command == "step":
            if request.get("text") in self.working_steps:
                return dict(status="working")
            return dict(status="finished", answer="已完成")
        return dict(status="working")


class DiveScenario:
    """Drive TEN-shaped speech events without opening a socket or touching a Mac."""

    def __init__(self, test):
        self.test = test
        self.journal = RecordingJournal()
        self.mac = FakeMac()
        self.calls = Mock()
        self.calls.mac.side_effect = self.mac
        self.calls.journal.return_value = self.journal

        self.choices = {}
        self.jev = {}
        self.model_calls = []
        self.desktop_overrides = []
        self.command_patch = patch("computer_agent.commands", side_effect=self.desktop_command)
        self.command_patch.start()
        test.addCleanup(self.command_patch.stop)

        self.dive = Dive(self.calls, None, "call")
        self.intent = IntentShadow(None, "mock://jev", self.journal)
        self.intent.decide = AsyncMock(side_effect=self.classify)
        self.tasks = CallTasks(self.intent, self.dive.resolve, self.dive.execute, dive=self.dive)
        test.addAsyncCleanup(self.tasks.close)
        self.context = AsyncMock(side_effect=AssertionError("Dive must not request personal context"))
        self.pipe = VoicePipeline(None, AsyncMock(), {}, 100, self.context, tasks=self.tasks)

        async def inference(context, **options):
            reply = await asyncio.to_thread(self.model, None, context.get_messages())
            return reply["content"]

        self.tasks.tools.run_inference = inference

        self.seq = 0
        self.turn_id = 0
        self.clock_ms = 0
        self.audio_started = False
        self.utterance_start = 0
        self.runner = None
        self.running = None

    async def start(self):
        self.runner = WorkerRunner(handle_sigint=False)
        await self.runner.add_workers(self.pipe.worker)
        self.running = asyncio.create_task(self.runner.run())
        async with asyncio.timeout(3):
            while self.pipe.worker.started_at is None:
                await asyncio.sleep(.005)

        async def cleanup():
            await self.pipe.worker.cancel()
            await asyncio.wait_for(self.running, 4)

        self.test.addAsyncCleanup(cleanup)

    def decision(self, text, value, *, jev=("START", .99)):
        self.choices[text] = value
        self.jev[text] = jev

    async def classify(self, snapshot):
        return self.jev.get(snapshot.text, ("START", .99))

    def model(self, http, messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        current = payload["current"]
        self.model_calls.append(current)
        if current not in self.choices:
            raise AssertionError(f"missing Qwen decision for {current!r}")
        return dict(content=json.dumps(self.choices[current], ensure_ascii=False))

    def desktop_command(self, http, event, task, timeout, **kwargs):
        for marker, command in self.desktop_overrides:
            if marker in task["goal"]:
                return command
        task["verified"] = True
        return "done 已完成"

    def override_desktop_command(self, marker, command):
        self.desktop_overrides.append((marker, command))

    async def begin(self, text):
        if not self.audio_started:
            self.seq += 1
            await self.pipe.handle(dict(event="audio.start", seq=self.seq, sample_rate=16000,
                                        channels=1, samples=160, unix_ms=1800000000000, timestamp=0))
            self.audio_started = True
        self.turn_id += 1
        self.utterance_start = self.clock_ms
        self.seq += 1
        await self.pipe.handle(dict(event="speech.start", seq=self.seq, turn_id=self.turn_id,
                                    speech_epoch=self.turn_id))

    async def snapshot(self, text, *, window, final):
        self.seq += 1
        end = self.utterance_start + (1000 if final else 500)
        result = dict(turn_id=self.turn_id, speech_epoch=self.turn_id, window_id=window,
                      asr_final=final, alignment_valid=True, speech_start_ms=self.utterance_start,
                      window_start_ms=self.utterance_start, window_end_ms=end, sentence_text=text,
                      audio_timestamp_basis="audio_frame_timestamp",
                      trigger="final" if final else "partial")
        await self.pipe.handle(dict(event="aligned_periodic_asr_result", seq=self.seq, result=result))

    async def end(self):
        self.seq += 1
        self.clock_ms = self.utterance_start + 1500
        await self.pipe.handle(dict(event="speech.end_confirmed", seq=self.seq, turn_id=self.turn_id,
                                    speech_epoch=self.turn_id, timestamp=self.clock_ms))

    async def say(self, text, *, window=1, final=True, end=True):
        await self.begin(text)
        await self.snapshot(text, window=window, final=final)
        if end:
            await self.end()

    async def finish(self, text, *, window=2):
        await self.snapshot(text, window=window, final=True)
        await self.end()

    async def wait_tasks(self, state, count):
        await self.journal.wait_count(
            lambda event: event.get("event") == "call_task" and event.get("state") == state,
            count,
        )

    async def wait_final_processed(self, turn):
        await self.journal.wait_count(
            lambda event: event.get("event") == "intent_shadow" and event.get("turn") == turn
            and event.get("final") is True,
            1,
        )


class DiveScenarioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scenario = DiveScenario(self)
        await self.scenario.start()

    async def test_clarification_then_completed_outlook_starts_after_failed_goal(self):
        s = self.scenario
        s.mac.fail_markers.add("B站")
        s.decision("打开B站", dict(action="computer", goal="打开B站"))
        s.decision("打开我的", dict(action="clarify", missing="target"), jev=("WAIT", .99))
        s.decision("Outlook", dict(action="computer", goal="打开 Outlook"), jev=("WAIT", .99))

        await s.say("打开B站")
        await s.wait_tasks("failed", 1)

        await s.say("打开我的")
        await asyncio.sleep(.1)
        self.assertEqual([request["text"] for request in s.mac.commands("start")], ["打开B站"])

        await s.say("Outlook")
        await s.mac.wait_command("start", 2)
        await s.wait_tasks("verified", 1)

        starts = s.mac.commands("start")
        self.assertEqual(len(starts), 2)
        self.assertNotEqual(starts[0]["goal"], starts[1]["goal"])
        self.assertIn("打开 Outlook", starts[1]["text"])
        self.assertNotIn("B站", starts[1]["text"])

    async def test_slow_jev_cannot_delay_native_tool(self):
        s = self.scenario
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(snapshot):
            started.set()
            await release.wait()
            return ("WAIT", .99)

        s.intent.decide.side_effect = slow
        s.decision("打开日历", dict(goal="打开日历", relation="new", stream="navigate"))
        try:
            await s.say("打开日历", final=False, end=False)
            await asyncio.wait_for(started.wait(), 1)
            await s.mac.wait_command("start", 1)
            await s.finish("打开日历")
            await s.wait_final_processed(1)
        finally:
            release.set()
        await s.intent.shadow
        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertFalse(s.mac.commands("steer"))

    async def test_independent_shadow_never_starts_or_cancels_a_pipecat_tool(self):
        s = self.scenario
        s.intent.jev_mode = "parallel"
        s.decision("只是举例", dict(action="ignore"), jev=("START", 1.0))
        await s.say("只是举例")
        await s.wait_final_processed(1)
        self.assertFalse(s.mac.commands("start"))
        s.mac.hold_markers.add("查看资料")
        s.decision("查看资料", dict(goal="查看资料", relation="new"), jev=("CANCEL", 1.0))
        await s.say("查看资料")
        await s.mac.wait_command("start", 1)
        s.decision("只是讨论", dict(action="ignore"), jev=("CANCEL", 1.0))
        await s.say("只是讨论")
        await s.wait_final_processed(3)
        await s.intent.shadow
        self.assertEqual(s.tasks.goal.state, "running")
        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertFalse(s.mac.commands("interrupt"))
        self.assertFalse(s.mac.commands("steer"))
        await s.say("停一下")
        await s.mac.wait_command("interrupt", 1)
        self.assertEqual(s.intent.decide.await_count, 3)

    async def test_orphaned_edit_cannot_be_promoted_to_a_new_write(self):
        s = self.scenario
        s.mac.fail_markers.add("草稿")
        s.decision("写草稿", dict(goal="写草稿", relation="new", stream="edit", literal="草稿"))
        s.decision("改成明天", dict(goal="写明天", relation="update", stream="edit", literal="明天"))
        await s.say("写草稿")
        await s.wait_tasks("failed", 1)
        await s.say("改成明天")
        await s.wait_final_processed(2)
        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertFalse(s.mac.commands("step"))

    async def test_unknown_outcome_blocks_repeat_not_unrelated_navigation(self):
        s = self.scenario
        s.decision("结果未知操作", dict(goal="结果未知操作", relation="new"))
        s.decision("结果未知操作。", dict(goal="执行同一个操作", relation="new"))
        s.decision("改成打开日历", dict(goal="打开日历", relation="update", stream="navigate"))
        await s.say("结果未知操作")
        await s.wait_tasks("interrupted", 1)
        await s.say("结果未知操作。")
        await s.wait_final_processed(2)
        self.assertEqual(len(s.mac.commands("start")), 1)
        await s.say("改成打开日历")
        await s.wait_tasks("verified", 1)
        self.assertEqual(len(s.mac.commands("start")), 2)
        self.assertIn("打开日历", s.mac.commands("start")[-1]["text"])

    async def test_shadow_probe_cannot_delay_or_authorize_the_desktop(self):
        s = self.scenario
        entered, release = asyncio.Event(), asyncio.Event()
        async def probe(goal, event):
            entered.set()
            await release.wait()
            return .99
        s.dive.step_done = probe
        s.decision("新建页面", {"goal": "新建页面", "relation": "new"})
        original = s.calls.mac.side_effect
        def exchange(path, body):
            result = original(path, body)
            if body.get("text") == "press cmd+t":
                return dict(status="decide", frame="after", jpeg="test", context="view",
                            dispatched=True, line_outcomes=["dispatched"], step_id=body["step_id"])
            return result
        s.calls.mac.side_effect = exchange
        def planner(http, event, task, timeout, **kwargs):
            if event["frame"] != "after":
                return "press cmd+t"
            task["verified"] = True
            return "done ok"
        s.command_patch.target.commands.side_effect = planner
        try:
            await s.say("新建页面")
            await asyncio.wait_for(entered.wait(), 2)
            await s.wait_tasks("verified", 1)
            self.assertEqual([x["text"] for x in s.mac.commands("step")], ["press cmd+t", "done ok"])
            self.assertTrue(s.tasks.goal.receipt.dispatched)
            self.assertEqual(s.tasks.goal.receipt.step_id, s.mac.commands("step")[0]["step_id"])
        finally:
            release.set()
        await s.journal.wait_count(lambda e: e["event"] == "dive_step_done", 1)

    async def test_unverified_cannot_replay_same_request_but_new_work_is_allowed(self):
        s = self.scenario
        original = s.calls.mac.side_effect
        def no_proof(path, body):
            reply = original(path, body)
            if body.get("command") == "start" and "详情" in body["text"]:
                return dict(status="finished")
            return reply
        s.calls.mac.side_effect = no_proof
        for text in ("展开详情", "展开详情。", "打开文档"):
            s.decision(text, dict(goal=text, relation="new"))
        await s.say("展开详情")
        await s.wait_tasks("unverified", 1)
        await s.say("展开详情。")
        await s.wait_final_processed(2)
        await s.say("打开文档")
        await s.wait_tasks("verified", 1)
        self.assertEqual([r["text"] for r in s.mac.commands("start")], ["展开详情", "打开文档"])

    async def test_verified_new_speech_may_repeat_the_exact_request(self):
        s = self.scenario
        s.decision("下一页", dict(goal="下一页", relation="new"))
        for index in (1, 2):
            await s.say("下一页")
            await s.wait_tasks("verified", index)
        self.assertEqual(len({r["goal"] for r in s.mac.commands("start")}), 2)

    def test_different_protected_edits_do_not_share_a_commit_key(self):
        plan = dict(revision="r", text="同一编辑区", body="第一段")
        self.assertTrue(CallTasks.operation_keys(plan, "写入").isdisjoint(
            CallTasks.operation_keys(dict(plan, body="第二段"), "写入")))
        self.assertEqual(CallTasks.operation_keys(plan, "写入"), CallTasks.operation_keys(plan, "确定"))

    async def test_non_text_paste_uses_only_mac_grant_reference(self):
        s = self.scenario
        source = s.calls.mac.side_effect
        def exchange(path, body):
            reply = source(path, body)
            if path == "/desktop/status":
                reply["clipboard_result"] = dict(id="mac-reference", kind="image")
            return reply
        s.calls.mac.side_effect = exchange
        s.decision("粘贴对象", dict(goal="粘贴对象", relation="new", stream="wait",
                                   _clipboard={"id": "from-model"}))
        s.override_desktop_command("粘贴对象", "press cmd+v")
        await s.say("粘贴对象")
        await s.mac.wait_command("step", 1)
        self.assertEqual(s.mac.commands("step")[0]["paste_result"], "mac-reference")
        self.assertNotIn("mac-reference", str(s.journal.events))

    async def run_revision(self, result, *, poll=False):
        s = self.scenario
        s.decision("查看列表", dict(goal="查看列表", relation="new"))
        s.decision("改成预览", dict(goal="预览", relation="update", stream="navigate"))
        s.override_desktop_command("查看列表", "click 30,40")
        release = threading.Event()
        source = s.calls.mac.side_effect

        def exchange(path, body):
            response = source(path, body)
            if body.get("command") == "step":
                release.wait(3)
                if poll:
                    return dict(status="working")
            elif body.get("command") != "poll":
                return response
            step_id = s.mac.commands("step")[0]["step_id"]
            return dict(dict(status="decide", step_id=step_id, frame="fresh",
                             dispatched=True, line_outcomes=["dispatched"]), **result)

        s.calls.mac.side_effect = exchange
        try:
            await s.say("查看列表")
            await s.mac.wait_command("step", 1)
            await s.say("改成预览")
            await s.wait_final_processed(2)
        finally:
            release.set()

    async def test_explicit_stop_never_waits_for_or_restarts_a_late_step(self):
        s = self.scenario
        s.decision("展开项目", dict(goal="展开项目", relation="new"))
        s.override_desktop_command("展开项目", "click 30,40")
        release = threading.Event()
        source = s.calls.mac.side_effect
        def exchange(path, body):
            response = source(path, body)
            if body.get("command") == "step":
                release.wait(3)
                return dict(status="decide", frame="fresh", step_id=body["step_id"],
                            dispatched=True, line_outcomes=["dispatched"])
            return response
        s.calls.mac.side_effect = exchange
        try:
            await s.say("展开项目")
            await s.mac.wait_command("step", 1)
            await s.say("停一下")
            await s.mac.wait_command("interrupt", 1, timeout=1)
        finally:
            release.set()
        await s.journal.wait_count(lambda e: e["event"] == "dive_action_receipt" and e["late"], 1)
        self.assertEqual(len(s.mac.commands("step")), 1)
        self.assertFalse(s.mac.commands("steer"))
        self.assertFalse(s.mac.commands("poll"))

    async def test_update_drains_exact_receipt_then_only_steers_latest_plan(self):
        await self.run_revision({})
        s = self.scenario
        await s.mac.wait_command("steer", 1)
        self.assertEqual(len(s.mac.commands("step")), 1)
        self.assertIn("预览", s.mac.commands("steer")[0]["text"])
        self.assertFalse(s.mac.commands("interrupt"))
        receipts = [e for e in s.journal.events if e["event"] == "dive_action_receipt"]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]["late"] and receipts[0]["dispatched"])

    async def test_working_step_polled_before_steer(self):
        await self.run_revision({}, poll=True)
        s = self.scenario
        await s.mac.wait_command("steer", 1)
        self.assertEqual([r["command"] for r in s.mac.requests[:4]], ["start", "step", "poll", "steer"])
        self.assertEqual(len(s.mac.commands("step")), 1)

    async def test_wrong_step_after_update_never_continues(self):
        await self.run_revision(dict(step_id="another-step"), poll=True)
        s = self.scenario
        await s.wait_tasks("interrupted", 1)
        self.assertEqual(s.tasks.goal.receipt.reason, "outcome_unknown")
        self.assertFalse(s.mac.commands("steer"))
        self.assertEqual(len(s.mac.commands("step")), 1)

    async def test_revision_releases_only_confirmed_preflight(self):
        await self.run_revision(dict(dispatched=False, stage="preflight", line_outcomes=[],
            rejected_before_execution=True, retryable=True, reason="frame_changed"))
        s = self.scenario
        await s.mac.wait_command("steer", 1)
        self.assertFalse(s.tasks.goal.plan["early_actions"])
        self.assertEqual(len(s.mac.commands("step")), 1)

    async def unverified_follow_up(self, ready, command):
        s = self.scenario
        s.decision("查阅资料", dict(goal="查阅资料", relation="new"))
        s.decision("下一页", dict(goal="翻到下一页", relation="continue", stream="navigate"))
        source = s.calls.mac.side_effect
        def exchange(path, body):
            reply = source(path, body)
            if body.get("command") == "start" and body.get("text") == "查阅资料":
                return dict(status="finished")
            return reply
        s.calls.mac.side_effect = exchange
        s.override_desktop_command("翻到下一页", command)
        await s.say("查阅资料")
        await s.wait_tasks("unverified", 1)
        first = s.tasks.goal
        with patch("computer_agent.model", return_value={"content": json.dumps({"ready": ready})}):
            await s.say("下一页")
            await s.wait_final_processed(2)
            self.assertNotEqual(first.id, s.tasks.goal.id)
            await asyncio.wait_for(asyncio.shield(s.tasks.goal.worker), 3)
        self.assertEqual(sum(c.args[0] == "/desktop/observe" for c in s.calls.mac.call_args_list), 1)
        self.assertEqual(first.state, "unverified")
        return s

    async def test_fresh_observation_allows_navigation_after_unverified(self):
        s = await self.unverified_follow_up(True, "press pagedown")
        steps = s.mac.commands("step")
        self.assertEqual([(r["text"], r["stream_action"]) for r in steps], [("press pagedown", "navigate")])
        self.assertNotIn("查阅资料", s.mac.commands("start")[-1]["text"])

    async def test_unconfirmed_screen_cannot_start_a_follow_up(self):
        s = await self.unverified_follow_up(False, "press pagedown")
        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertFalse(s.mac.commands("step"))
        self.assertEqual(s.tasks.goal.receipt.reason, "unconfirmed_page")

    async def test_current_view_follow_up_cannot_become_a_write(self):
        s = await self.unverified_follow_up(True, "type unexpected")
        self.assertFalse(s.mac.commands("step"))

    async def test_failed_goal_then_append_starts_independent_target(self):
        s = self.scenario
        s.mac.fail_markers.add("B站")
        s.decision("打开B站", dict(action="computer", goal="打开B站"))
        s.decision("打开 Outlook 邮箱", dict(action="computer", goal="打开 Outlook 邮箱"),
                   jev=("APPEND", .99))

        await s.say("打开B站")
        await s.wait_tasks("failed", 1)
        await s.say("打开 Outlook 邮箱")
        await s.mac.wait_command("start", 2)
        await s.wait_tasks("verified", 1)

        self.assertEqual([request["text"] for request in s.mac.commands("start")],
                         ["打开B站", "打开 Outlook 邮箱"])

    async def test_failed_goal_then_steer_starts_independent_target(self):
        s = self.scenario
        s.mac.fail_markers.add("B站")
        s.decision("打开B站", dict(action="computer", goal="打开B站"))
        s.decision("打开备忘录", dict(action="computer", goal="打开备忘录"), jev=("STEER", .99))

        await s.say("打开B站")
        await s.wait_tasks("failed", 1)
        await s.say("打开备忘录")
        await s.mac.wait_command("start", 2)
        await s.wait_tasks("verified", 1)

        self.assertEqual([request["text"] for request in s.mac.commands("start")],
                         ["打开B站", "打开备忘录"])

    async def test_append_and_steer_start_independent_goals_after_verified_task(self):
        s = self.scenario
        s.decision("打开 Outlook", dict(action="computer", goal="打开 Outlook"))
        s.decision("打开 Outlook 邮箱", dict(action="computer", goal="打开 Outlook 邮箱"),
                   jev=("APPEND", .99))
        s.decision("打开备忘录", dict(action="computer", goal="打开备忘录"), jev=("STEER", .99))

        await s.say("打开 Outlook")
        await s.wait_tasks("verified", 1)
        await s.say("打开 Outlook 邮箱")
        await s.mac.wait_command("start", 2)
        await s.wait_tasks("verified", 2)

        await s.say("打开备忘录")
        await s.mac.wait_command("start", 3)
        await s.wait_tasks("verified", 3)

        self.assertEqual([request["text"] for request in s.mac.commands("start")],
                         ["打开 Outlook", "打开 Outlook 邮箱", "打开备忘录"])

    async def test_chrome_new_tab_search_is_not_blocked_by_a_verified_old_goal(self):
        s = self.scenario
        s.decision("打开 Chrome", dict(action="computer", goal="打开 Chrome"))
        s.decision("在 Chrome 新开一个标签页搜索上海天气",
                   dict(action="computer", goal="在 Chrome 新开一个标签页搜索上海天气"),
                   jev=("APPEND", .99))

        await s.say("打开 Chrome")
        await s.wait_tasks("verified", 1)
        await s.say("在 Chrome 新开一个标签页搜索上海天气")
        await s.mac.wait_command("start", 2)
        await s.wait_tasks("verified", 2)

        self.assertEqual([request["text"] for request in s.mac.commands("start")],
                         ["打开 Chrome", "在 Chrome 新开一个标签页搜索上海天气"])

    async def test_multiple_spoken_corrections_steer_one_active_task(self):
        s = self.scenario
        s.mac.hold_markers.update(("上海天气", "北京天气", "广州天气"))
        s.decision("在 Chrome 搜索上海天气", dict(action="computer", goal="在 Chrome 搜索上海天气"))
        s.decision("改成北京天气", dict(action="steer", goal="在 Chrome 搜索北京天气"),
                   jev=("STEER", .99))
        s.decision("再改成广州天气", dict(action="steer", goal="在 Chrome 搜索广州天气"),
                   jev=("STEER", .99))

        await s.say("在 Chrome 搜索上海天气")
        await s.mac.wait_command("start", 1)
        await s.say("改成北京天气")
        await s.mac.wait_command("steer", 1)
        await s.say("再改成广州天气")
        await s.mac.wait_command("steer", 2)

        starts, steers = s.mac.commands("start"), s.mac.commands("steer")
        self.assertEqual([request["text"] for request in starts], ["在 Chrome 搜索上海天气"])
        self.assertEqual({request["goal"] for request in [*starts, *steers]}, {starts[0]["goal"]})
        self.assertIn("北京天气", steers[0]["text"])
        self.assertNotIn("上海天气", steers[0]["text"])
        self.assertIn("广州天气", steers[1]["text"])
        self.assertNotIn("北京天气", steers[1]["text"])

    async def test_partial_edit_step_is_not_repeated_when_final_arrives(self):
        s = self.scenario
        text = "在文档输入草稿"
        decision = dict(action="computer", goal=text, stream="edit", literal="草稿")
        s.decision(text, decision, jev=("WAIT", .99))
        s.mac.edit_markers.add(text)
        s.mac.working_steps.add("type 草稿")
        s.override_desktop_command(text, "type 草稿")

        await s.say(text, final=False, end=False)
        await s.mac.wait_command("step", 1)
        await s.finish(text)
        await s.wait_final_processed(1)

        self.assertEqual([request["text"] for request in s.mac.commands("start")], [text])
        self.assertEqual([request.get("stream_action") for request in s.mac.commands("step")], ["type"])
        self.assertEqual(s.mac.commands("steer"), [])


if __name__ == "__main__":
    unittest.main()
