"""Pipecat direct mode. Use real decision validation, task scheduling and desktop loop."""
import asyncio
from importlib.util import find_spec
import json
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import mac_bridge

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat tests")

from pipecat.workers.runner import WorkerRunner
from realtime.dive import Dive, named_app
from realtime.intent import IntentShadow
from realtime.pipeline import VoicePipeline
from realtime.tasks import CallTasks


class DiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = Mock()
        self.calls.mac.side_effect = self.mac
        self.requests = []
        self.direct = True
        self.revision = "grant-A"
        self.dive = Dive(self.calls, None, "call")
        self.intent = IntentShadow(None, "", Mock())
        self.tasks = CallTasks(self.intent, self.dive.resolve, self.dive.execute, dive=self.dive)
        self.addAsyncCleanup(self.tasks.close)
        self.intent.decide = AsyncMock(return_value=("START", .98))
        self.model = self.enterContext(patch("voice_decision.review_tool.model"))
        self.ws = AsyncMock()
        self.context = AsyncMock(side_effect=AssertionError("Dive must not request personal context"))
        self.pipe = VoicePipeline(None, self.ws, {}, 100, self.context, tasks=self.tasks)

    def mac(self, path, body):
        if path == "/desktop/status":
            return dict(direct=self.direct, revision=self.revision, app="Safari")
        if path == "/desktop/observe":
            return dict(status="ok", scope="display", jpeg="image")
        self.assertEqual(path, "/desktop/computer")
        self.requests.append(body)
        if body["command"] == "interrupt":
            return dict(status="cancelled")
        if not self.direct or self.revision != body["revision"]:
            return dict(status="private")
        if body["command"] == "poll":
            threading.Event().wait(.015)
        return dict(status="working")

    def feed(self, text, turn=1, window=1, final=True):
        self.tasks.begin(turn, turn)
        self.intent.observe(dict(turn_id=turn, speech_epoch=turn, window_id=window, sentence_text=text,
                                 alignment_valid=True, asr_final=final))

    async def say(self, text, choice, action, turn, **fields):
        self.intent.decide.return_value = choice, .99
        self.model.return_value = {"content": json.dumps(dict(action=action, **fields))}
        self.feed(text, turn)
        if self.intent.worker:
            await self.intent.worker

    def commands(self):
        return [r["command"] for r in self.requests if r["command"] != "poll"]

    async def wait_for(self, commands):
        async with asyncio.timeout(2):
            while len(self.commands()) < len(commands):
                await asyncio.sleep(.01)
        self.assertEqual(self.commands(), commands)

    async def test_full_goal_updates_use_one_mac_goal_and_one_budget(self):
        await self.say("打开日历", "START", "computer", 1, goal="打开日历")
        await self.wait_for(["start"])
        goal = self.tasks.goal
        deadline = goal.deadline
        await self.say("再切到周视图", "APPEND", "steer", 2, goal="日历中切到周视图")
        await self.wait_for(["start", "steer"])
        await self.say("改成月视图", "STEER", "steer", 3, goal="日历中切到月视图")
        await self.wait_for(["start", "steer", "steer"])
        await self.say("现在几点了", "CHAT", "chat", 4)
        self.assertIs(self.tasks.goal, goal)
        self.assertEqual(goal.deadline, deadline)
        self.assertEqual(goal.revision, 3)
        self.assertEqual(goal.summary(), "日历中切到月视图")
        await self.say("停一下", "WAIT", "chat", 5)
        await self.wait_for(["start", "steer", "steer", "interrupt"])
        self.assertEqual({r["goal"] for r in self.requests}, {goal.id})
        self.assertEqual([r["text"] for r in self.requests if r["command"] == "steer"],
                         ["任务：日历中切到周视图\n本轮原话：再切到周视图", "任务：日历中切到月视图\n本轮原话：改成月视图"])
        self.assertEqual(goal.state, "cancelled")

    async def test_verified_completion_and_progress_are_both_silent(self):
        def exchange(path, body):
            if path == "/desktop/status":
                return self.mac(path, body)
            return (dict(status="decide", frame="f", context="frame", jpeg="x")
                    if body["command"] == "start" else dict(status="finished", answer="已核实目标窗口。"))

        def verify(http, event, task, timeout):
            self.assertEqual(task["memory"], {})
            task["verified"] = True
            return "done 已核实目标窗口。"

        self.calls.mac.side_effect = exchange
        self.model.return_value = dict(content='{"action":"computer","goal":"打开日历"}')
        self.feed("打开日历")
        with patch("computer_agent.commands", side_effect=verify), patch("realtime.pipeline.synthesize") as tts:
            await self.intent.worker
            await self.tasks.goal.worker
            await self.pipe.respond(Mock(), self.pipe.epoch)
            self.assertEqual(self.tasks.goal.state, "verified")
            self.ws.send_json.assert_not_called()
            self.ws.send_bytes.assert_not_called()
            tts.assert_not_called()
            self.context.assert_not_called()
        await self.say("完成了吗", "CHAT", "progress", 2)

    async def test_claimed_model_grant_cannot_override_mac_or_route_to_personal_tools(self):
        self.direct = False
        await self.say("打开日历", "START", "computer", 1, goal="打开日历", _grant="fake", _app="日历")
        await self.say("回顾会议", "START", "review", 2)
        self.assertFalse(self.requests)
        self.assertIsNone(self.tasks.goal)
        self.assertTrue(all(c.args[0] == "/desktop/status" for c in self.calls.mac.call_args_list))

    async def test_authorization_change_cannot_redirect_a_running_goal(self):
        await self.say("打开日历", "START", "computer", 1, goal="打开日历")
        await self.wait_for(["start"])
        self.revision = "grant-B"
        await self.say("换个视图", "STEER", "steer", 2, goal="日历切换视图")
        self.assertNotIn("steer", self.commands())
        self.assertTrue(all(req["revision"] == "grant-A" for req in self.requests))

    async def test_partial_app_activation_is_the_only_speculative_command(self):
        original = self.mac

        def frames(path, body):
            if path == "/desktop/computer" and body["command"] == "start":
                self.requests.append(body)
                return dict(status="decide", frame="f1")
            return original(path, body)

        self.calls.mac.side_effect = frames
        self.model.return_value = dict(content='{"action":"computer","goal":"打开 Safari"}')
        self.feed("打开 Safari", final=False)
        self.tasks.since -= .25
        self.feed("打开 Safari", window=2, final=False)
        await self.intent.worker
        await self.wait_for(["start", "step"])
        self.assertEqual(self.requests[1]["text"], "open Safari")
        self.feed("打开 Safari", window=2)
        await self.intent.worker
        await self.wait_for(["start", "step", "steer"])
        self.assertEqual(self.model.call_count, 1)

    async def test_steer_does_not_wait_for_or_dispatch_obsolete_visual_decision(self):
        started = threading.Event()
        release = threading.Event()
        original = self.mac

        def exchange(path, body):
            if path == "/desktop/computer" and body["command"] == "start":
                self.requests.append(body)
                return dict(status="decide", frame="old")
            return original(path, body)

        def slow(*args, **kwargs):
            started.set()
            release.wait(4)
            return "open Calendar"

        self.calls.mac.side_effect = exchange
        with patch("computer_agent.commands", side_effect=slow):
            try:
                await self.say("打开日历", "START", "computer", 1, goal="打开日历")
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                await self.say("换成备忘录", "STEER", "steer", 2, goal="打开备忘录")
                await self.wait_for(["start", "steer"])
                self.assertFalse(release.is_set())
            finally:
                release.set()
        await self.say("停止", "CANCEL", "pause", 3)
        await self.wait_for(["start", "steer", "interrupt"])

    async def test_verified_previous_step_can_be_followed_by_a_distinct_new_operation(self):
        await self.say("打开日历", "START", "computer", 1, goal="打开日历")
        await self.wait_for(["start"])
        old = self.tasks.goal
        old.invalidate()
        await old.worker
        old.state = "verified"
        await self.say("切到月视图", "APPEND", "computer", 2, goal="在日历切到月视图")
        await self.wait_for(["start", "start"])
        self.assertNotEqual(old.id, self.tasks.goal.id)
        self.assertEqual(old.task_id, self.tasks.goal.task_id)
        self.assertEqual(old.deadline, self.tasks.goal.deadline)

    async def test_repeat_guard_requires_new_page_evidence_before_follow_up(self):
        def exchange(path, body):
            if path != "/desktop/computer" or body["command"] == "interrupt":
                return self.mac(path, body)
            self.requests.append(body)
            return dict(status="decide", frame=str(len(self.requests)), jpeg="page", context="browser")

        self.calls.mac.side_effect = exchange
        with patch("computer_agent.commands", return_value="click 10,20"):
            await self.say("打开视频网站", "START", "computer", 1, goal="打开视频网站")
            old = self.tasks.goal
            await old.worker
        self.assertEqual(old.receipt.reason, "repeat")
        self.assertEqual(self.commands(), ["start", "step", "step", "interrupt"])
        self.assertEqual(old.stalled_batches, 2)
        with patch("computer_agent.model", return_value=dict(content='{"ready":true}')), \
             patch("computer_agent.commands", return_value="open Browser"):
            await self.say("在这个页面找纪录片", "APPEND", "computer", 2, goal="在当前页面找纪录片")
            await self.tasks.goal.worker
        self.assertNotEqual(old.id, self.tasks.goal.id)
        self.assertEqual(old.task_id, self.tasks.goal.task_id)
        self.assertEqual(old.deadline, self.tasks.goal.deadline)
        self.assertEqual(self.commands(), ["start", "step", "step", "interrupt", "start", "interrupt"])
        self.assertEqual(sum(c.args[0] == "/desktop/observe" for c in self.calls.mac.call_args_list), 1)

    async def test_unknown_or_expired_operation_cannot_restart_on_append(self):
        await self.say("打开日历", "START", "computer", 1, goal="打开日历")
        await self.wait_for(["start"])
        old = self.tasks.goal
        old.invalidate()
        await old.worker
        old.state = "interrupted"
        await self.say("切到周视图", "APPEND", "computer", 2, goal="日历中切到周视图")
        old.state = "verified"
        old.deadline = 0
        await self.say("改成月视图", "APPEND", "computer", 3, goal="日历中切到月视图")
        self.assertIs(self.tasks.goal, old)
        self.assertEqual(self.commands(), ["start"])

    async def test_no_early_typing_or_external_submission(self):
        self.model.return_value = dict(content='{"action":"computer","goal":"输入文字并提交"}')
        self.feed("输入文字并提交", final=False)
        self.tasks.since -= .25
        self.feed("输入文字并提交", window=2, final=False)
        await self.intent.worker
        self.assertFalse(self.requests)

    async def test_continued_partial_only_admits_named_app(self):
        self.model.return_value = dict(content='{"action":"computer","goal":"打开 Safari 然后搜索日历"}')
        self.feed("打开 Safari", final=False)
        self.tasks.since -= .3
        self.feed("打开 Safari，然后搜索日历", window=2, final=False)
        await self.intent.worker
        await self.wait_for(["start"])
        self.assertEqual(self.requests[0]["text"], "打开Safari")
        self.assertEqual(self.tasks.goal.plan["app"], "Safari")

    async def test_explicit_negation_cannot_be_overridden_by_two_wrong_predictions(self):
        await self.say("不要打开日历", "START", "computer", 1, goal="打开日历")
        self.assertFalse(self.requests)
        self.assertIsNone(self.tasks.goal)

    async def test_parallel_understanding_and_suppression_of_stale_text(self):
        started = threading.Event()
        release = threading.Event()

        def interpret(*args, **kwargs):
            started.set()
            release.wait(2)
            return dict(content='{"action":"computer","goal":"打开日历"}')

        async def classify(snapshot):
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            self.feed("不要打开了", window=2)
            release.set()
            return "START", .99

        self.intent.decide.side_effect = classify
        self.model.side_effect = interpret
        self.feed("打开日历", final=False)
        await self.intent.worker
        self.assertTrue(release.is_set())
        self.assertFalse(self.requests)

    async def test_clarification_and_user_questions_do_not_read_screen_or_reply(self):
        await self.say("帮我打开", "WAIT", "clarify", 1, missing="target")
        await self.say("屏幕上有什么", "CHAT", "observe", 2)
        self.assertTrue(all(c.args[0] == "/desktop/status" for c in self.calls.mac.call_args_list))
        self.assertFalse(self.requests)
        self.context.assert_not_called()

    async def test_dictation_survives_wait_question_and_partial_confirmation(self):
        await self.say("在当前这条里输入……", "WAIT", "clarify", 1, missing="content")
        await self.say("啊，以下这段文本，周末去海边。", "WAIT", "chat", 2)
        await self.say("几点出发能赶上日出？", "CHAT", "chat", 3)
        await self.say("你填写进去，再。", "WAIT", "chat", 4)
        await self.say("在刚才那个不确定的位置", "APPEND", "computer", 5, goal="猜一个")
        body = "周末去海边。几点出发能赶上日出？"
        self.assertEqual(self.dive.draft.body, body)
        self.assertFalse(self.requests)
        self.model.assert_not_called()

        def exchange(path, request):
            if path == "/desktop/status":
                return self.mac(path, request)
            self.requests.append(request)
            step = len(self.requests)
            if step == 4:
                return dict(status="finished")
            context = "Before finishing, look carefully at this new screenshot" if step == 3 else "editor"
            return dict(status="decide", frame=str(step), context=context, jpeg="img", focus="text_area")

        self.calls.mac.side_effect = exchange
        readback = [dict(content=json.dumps(dict(target=True, text=t))) for t in ("", body)]
        with patch("computer_agent.model", side_effect=readback), patch("computer_agent.commands") as commands:
            await self.say("写入当前这条", "START", "computer", 6, goal="模型改写的文字")
            await self.tasks.goal.worker
            commands.assert_not_called()
        self.assertEqual(self.tasks.goal.state, "verified")
        self.assertEqual([r["text"] for r in self.requests if r.get("text", "").startswith("type ")],
                         ["type " + body])
        self.assertNotIn(body, self.requests[0]["text"])
        self.assertIsNone(self.dive.draft)
        self.feed("写入当前这条", 6)
        self.assertEqual(len(self.requests), 4)

    async def test_quoted_instruction_is_data_and_cancel_discards_draft(self):
        self.feed("在当前文档输入", 1)
        self.feed("以下是正文，今天晴。", 2)
        self.feed("打开浏览器", 3)
        self.feed("他说停一下。", 4)
        self.feed("最后一句改成明天见。", 5)
        self.assertEqual(self.dive.draft.body, "今天晴。打开浏览器明天见。")
        self.feed("算了，不写了", 6)
        self.assertIsNone(self.dive.draft)
        self.assertFalse(self.requests)

    async def test_expiry_and_changed_grant_cannot_write(self):
        self.feed("开始口述", 1)
        self.feed("正文第一句。", 2)
        await self.dive.grant_check
        self.dive.draft.updated -= 31
        self.feed("就写到这里", 3)
        self.assertTrue(self.dive.draft.frozen)
        self.feed("继续口述", 4)
        self.revision = "grant-B"
        await self.say("就写到这里", "START", "computer", 5, goal="写入")
        self.assertFalse(self.requests)

    async def test_no_typing_without_editor_or_when_command_would_split(self):
        import computer_agent
        import desktop_loop
        turn = desktop_loop.Turn("op", dictation="文字")
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.dictation_step(None, {"focus": "secure"}, turn, 1)
        turn.dictation = "文字\npress return"
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.dictation_step(None, {"focus": "text_area"}, turn, 1)

    async def test_wait_can_supply_target_in_next_turn(self):
        await self.say("帮我打开", "WAIT", "clarify", 1, missing="target")
        await self.say("日历", "APPEND", "computer", 2, goal="打开日历")
        await self.wait_for(["start"])
        self.assertEqual(self.intent.latest.prior, "帮我打开")
        self.assertEqual(self.dive.pending, "")

    async def test_wait_cannot_be_completed_under_a_new_grant(self):
        await self.say("帮我打开", "WAIT", "clarify", 1, missing="target")
        self.revision = "grant-B"
        await self.say("日历", "APPEND", "computer", 2, goal="打开日历")
        self.assertFalse(self.requests)
        self.assertEqual(self.dive.pending, "")

    async def test_late_final_is_archived_without_reopening_input(self):
        self.feed("开始口述", 1)
        await self.pipe.handle(dict(event="audio.start", seq=1, sample_rate=16000, channels=1,
                                    samples=160, unix_ms=1800000000000, timestamp=0))
        await self.pipe.handle(dict(event="speech.start", seq=2, turn_id=2, speech_epoch=2))
        await self.pipe.handle(dict(event="speech.end_confirmed", seq=3, timestamp=1500,
                                    turn_id=2, speech_epoch=2))
        await self.pipe.handle(dict(event="speech.start", seq=4, turn_id=3, speech_epoch=3))
        result = dict(turn_id=2, speech_epoch=2, window_id=1, asr_final=True, alignment_valid=True,
                      speech_start_ms=1000, window_start_ms=1000, window_end_ms=1500,
                      sentence_text="就写到这里", audio_timestamp_basis="audio_frame_timestamp", trigger="final")
        await self.pipe.handle(dict(event="aligned_periodic_asr_result", seq=5, result=result))
        self.assertTrue(self.dive.draft.frozen)
        self.assertEqual(self.pipe.history()[0]["content"], "就写到这里")
        self.assertFalse(self.requests)
        self.assertIsNone(self.pipe.final_timeout)

    async def test_operations_pipeline_runs_without_reply_or_playout_ack(self):
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(self.pipe.worker)
        running = asyncio.create_task(runner.run())
        self.model.return_value = dict(content='{"action":"computer","goal":"打开日历"}')
        try:
            with patch("realtime.pipeline.synthesize") as tts, patch.object(self.pipe, "start_answer") as answer:
                await self.pipe.handle(dict(event="audio.start", seq=1, sample_rate=16000, channels=1,
                                            samples=160, unix_ms=1800000000000, timestamp=0))
                await self.pipe.handle(dict(event="speech.start", seq=2, turn_id=1, speech_epoch=1))
                result = dict(turn_id=1, speech_epoch=1, window_id=1, asr_final=True, alignment_valid=True,
                              speech_start_ms=0, window_start_ms=0, window_end_ms=500, sentence_text="打开日历",
                              audio_timestamp_basis="audio_frame_timestamp", trigger="final")
                await self.pipe.handle(dict(event="aligned_periodic_asr_result", seq=3, result=result))
                await self.pipe.handle(dict(event="speech.end_confirmed", seq=4, turn_id=1, speech_epoch=1,
                                            timestamp=500))
                await self.wait_for(["start"])
                self.assertEqual([m["role"] for m in self.pipe.history()], ["user"])
                answer.assert_not_called()
                self.context.assert_not_called()
                tts.assert_not_called()
                self.ws.send_json.assert_not_called()
                self.ws.send_bytes.assert_not_called()
        finally:
            await self.pipe.worker.cancel()
            await asyncio.wait_for(running, 4)
        self.assertTrue(self.tasks.closed)
        self.assertEqual(self.commands(), ["start", "interrupt"])

    def test_localized_name_requires_exact_unambiguous_installation(self):
        self.assertEqual(named_app("然后，呃，你再打开日历，然后切到周视图"), "日历")
        self.assertIsNone(named_app("他说打开日历"))
        self.assertIsNone(named_app("能否帮我打开日历？"))
        with patch("mac_bridge.sys.platform", "darwin"), patch("mac_bridge.subprocess.run") as query, \
             patch.object(mac_bridge.Path, "is_dir", lambda path: path.name == "Calendar.app"):
            query.return_value.stdout = "/System/Applications/Calendar.app\n"
            self.assertEqual(mac_bridge.installed_app("日历"), "Calendar")
            query.return_value.stdout += "/Applications/Other.app\n"
            self.assertIsNone(mac_bridge.installed_app("日历"))
            self.assertIsNone(mac_bridge.installed_app("../Calendar"))

    @patch("mac_bridge.window_access")
    def test_exact_installed_app_only_under_direct_grant(self, access):
        def grant(data, call, scope):
            scope.update(live_steering=True)
            return "shared", "rev"

        access.side_effect = grant
        with patch("mac_bridge.Path.is_dir", return_value=True):
            self.assertEqual(mac_bridge.desktop_status(None, "call", "Safari")["app"], "Safari")
            self.assertNotIn("app", mac_bridge.desktop_status(None, "call", "../Safari"))
        access.side_effect = None
        access.return_value = "private", None
        self.assertEqual(mac_bridge.desktop_status(None, "call", "Safari"), {"direct": False})
