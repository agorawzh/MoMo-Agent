"""P0 continuity regressions for shared navigation and protected edits."""
import asyncio
from importlib.util import find_spec
import json
import threading
import unittest
from unittest.mock import patch

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat tests")

from test_dive_scenarios import DiveScenario


class DiveP0Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scenario = DiveScenario(self)
        await self.scenario.start()

    @staticmethod
    def hold_step(s, release):
        source = s.calls.mac.side_effect

        def exchange(path, body):
            response = source(path, body)
            if path == "/desktop/computer" and body.get("command") == "step" and not release.is_set():
                release.wait(3)
                return dict(status="decide", frame="fresh", jpeg="jpeg", system="same",
                            context="view", focus="other",
                            ax=dict(table="fresh", frame_seq=0, frame=[1000, 1000], elements=[],
                                    truncated=False, fields_complete=True, focused=0),
                            step_id=body["step_id"], dispatched=True,
                            line_outcomes=["dispatched"])
            return response

        s.calls.mac.side_effect = exchange

    async def test_navigation_continue_settles_pending_step_before_steer(self):
        s = self.scenario
        s.decision("查看列表", dict(goal="查看列表", relation="new", stream="navigate"))
        s.decision("搜索目标", dict(goal="在查看列表搜索目标", relation="continue", stream="navigate"),
                   jev=("APPEND", .99))
        s.override_desktop_command("查看列表", "click 30,40")
        release = threading.Event()
        self.hold_step(s, release)
        try:
            await s.say("查看列表")
            await s.mac.wait_command("step", 1)
            await s.say("搜索目标")
            await s.wait_final_processed(2)
        finally:
            release.set()
        await s.journal.wait_count(
            lambda event: event.get("event") == "dive_action_receipt"
            and event.get("late") is True and bool(event.get("step_id")),
            1,
        )
        await s.mac.wait_command("steer", 1)
        starts, steps, steers = s.mac.commands("start"), s.mac.commands("step"), s.mac.commands("steer")
        self.assertEqual(len(starts), 1)
        self.assertEqual(len(steps), 1)
        self.assertEqual(len({request["goal"] for request in (*starts, *steers)}), 1)
        self.assertIn("搜索目标", steers[0]["text"])
        self.assertNotIn("搜索目标", steps[0]["text"])

    async def test_explicit_new_open_app_can_replace_a_pending_task(self):
        s = self.scenario
        s.decision("打开文档", dict(goal="打开文档", relation="new", stream="navigate"))
        s.decision("打开日历", dict(goal="打开日历", relation="new", stream="navigate",
                                    open_app="日历"))
        s.override_desktop_command("打开文档", "click 30,40")
        release = threading.Event()
        self.hold_step(s, release)
        try:
            await s.say("打开文档")
            await s.mac.wait_command("step", 1)
            await s.say("打开日历")
        finally:
            release.set()
        await s.mac.wait_command("start", 2, timeout=4)
        starts = s.mac.commands("start")
        self.assertEqual(len(starts), 2)
        self.assertIn("打开文档", starts[0]["text"])
        self.assertIn("打开日历", starts[1]["text"])
        self.assertEqual(sum(request.get("text") == "click 30,40"
                             for request in s.mac.commands("step")), 1)

    async def test_field_requires_current_spoken_evidence_and_final_grant(self):
        s = self.scenario
        text = "项目填写 Cedar"
        s.decision(text, dict(goal="填写项目", source="literal", stream="edit",
                              field="项目", literal="Cedar", relation="new"))
        await s.say(text, final=False, end=False)
        await s.journal.wait_count(lambda e: e["event"] == "intent_shadow" and not e["final"], 1)
        self.assertFalse(s.mac.commands("start"))
        old = s.calls.mac.side_effect
        def changed(path, body):
            if path == "/desktop/status":
                return dict(direct=True, revision="grant-B", stream_actions=True)
            return old(path, body)
        s.calls.mac.side_effect = changed
        await s.finish(text)
        await s.wait_final_processed(1)
        self.assertFalse(s.mac.commands("start"))
        for n, (field, literal) in enumerate([("项目", "missing"), ("other", "Cedar")], 2):
            words = f"{text} {n}"
            s.decision(words, dict(goal="填写项目", source="literal", stream="edit",
                                   field=field, literal=literal, relation="new"))
            await s.say(words)
            await s.wait_final_processed(n)
        self.assertFalse(s.mac.commands("start"))
        self.assertFalse(s.mac.commands("step"))

    async def test_new_navigation_without_switch_target_keeps_the_previous_prefix(self):
        s = self.scenario
        s.decision("打开文档", dict(goal="打开文档", relation="new", stream="navigate"))
        s.decision("继续查看结果", dict(goal="继续查看结果", relation="new", stream="navigate"))
        s.override_desktop_command("打开文档", "click 30,40")
        release = threading.Event()
        self.hold_step(s, release)
        try:
            await s.say("打开文档")
            await s.mac.wait_command("step", 1)
            await s.say("继续查看结果")
            await s.wait_final_processed(2)
        finally:
            release.set()
        await s.mac.wait_command("steer", 1)
        starts = s.mac.commands("start")
        self.assertEqual(len(starts), 1)
        steer = s.mac.commands("steer")[0]
        self.assertEqual(steer["goal"], starts[0]["goal"])
        self.assertIn("打开文档", steer["text"])
        self.assertIn("继续查看结果", steer["text"])
        self.assertEqual(sum(request.get("text") == "click 30,40"
                             for request in s.mac.commands("step")), 1)

    async def test_interrupted_field_update_requires_new_observation_and_no_replay(self):
        s = self.scenario
        s.mac.edit_markers.add("填写邮件")
        s.mac.edit_markers.add("主题补充")
        s.mac.working_steps.add("type 旧草稿")
        s.override_desktop_command("主题补充", "type 周报")
        s.override_desktop_command("填写邮件", "type 旧草稿")
        s.mac.edit_field_only = False

        def edit_frame(frame):
            if s.mac.edit_field_only:
                field = dict(n=1, role="AXTextField", title="主题", x=20, y=20, w=300, h=36)
                focus, focused = "text_field", 1
            else:
                field = dict(n=1, role="AXTextArea", title="正文", x=20, y=20, w=300, h=160)
                focus, focused = "text_area", 1
            return dict(status="decide", frame=frame, jpeg="jpeg",
                        context="Frontmost app: Mail.\n", focus=focus, has_selection=False,
                        ax=dict(table=frame, frame_seq=1, frame=[1000, 1000], elements=[field],
                                focused=focused, truncated=False, fields_complete=True))

        s.mac.edit_frame = edit_frame
        s.decision("填写邮件，正文旧草稿", dict(goal="填写邮件", relation="new", stream="edit",
                                               source="literal", literal="旧草稿"))
        s.decision("主题补充：周报", dict(goal="填写邮件主题补充", relation="update", stream="edit",
                                         source="literal", field="主题", literal="周报"),
                   jev=("STEER", .99))
        release = threading.Event()
        self.hold_step(s, release)
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            try:
                await s.say("填写邮件，正文旧草稿")
                await s.mac.wait_command("step", 1)
                await s.say("停一下")
                await s.mac.wait_command("interrupt", 1, timeout=2)
                s.mac.edit_field_only = True
                await s.say("主题补充：周报")
                await s.wait_final_processed(3)
            finally:
                release.set()
            async with asyncio.timeout(4):
                while not any("周报" in request.get("text", "")
                              for request in (*s.mac.commands("step"), *s.mac.commands("steer"))):
                    await asyncio.sleep(.01)
        steps = s.mac.commands("step")
        self.assertEqual(sum(request.get("text") == "type 旧草稿" for request in steps), 1)
        self.assertTrue(any(request.get("text") == "type 周报" for request in steps))
        self.assertGreaterEqual(len(s.mac.commands("start")), 2)

    async def test_field_update_without_matching_ax_field_does_not_write(self):
        s = self.scenario
        s.mac.edit_markers.add("填写邮件")
        s.mac.edit_markers.add("主题补充")
        s.mac.working_steps.add("type 旧草稿")
        s.override_desktop_command("填写邮件", "type 旧草稿")
        s.override_desktop_command("主题补充", "type 周报")

        def edit_frame(frame):
            field = dict(n=1, role="AXTextArea", title="正文", x=20, y=20, w=300, h=160)
            return dict(status="decide", frame=frame, jpeg="jpeg",
                        context="Frontmost app: Mail.\n", focus="text_area", has_selection=False,
                        ax=dict(table=frame, frame_seq=1, frame=[1000, 1000], elements=[field],
                                focused=1, truncated=False, fields_complete=True))

        s.mac.edit_frame = edit_frame
        s.decision("填写邮件，正文旧草稿", dict(goal="填写邮件", relation="new", stream="edit",
                                               source="literal", literal="旧草稿"))
        s.decision("主题补充：周报", dict(goal="填写邮件主题补充", relation="update", stream="edit",
                                         source="literal", field="主题", literal="周报"),
                   jev=("STEER", .99))
        release = threading.Event()
        self.hold_step(s, release)
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            try:
                await s.say("填写邮件，正文旧草稿")
                await s.mac.wait_command("step", 1)
                await s.say("停一下")
                await s.mac.wait_command("interrupt", 1, timeout=2)
                await s.say("主题补充：周报")
                await s.wait_final_processed(3)
            finally:
                release.set()
            await asyncio.sleep(.25)
        self.assertGreaterEqual(len(s.mac.commands("start")), 2)
        self.assertFalse(any(request.get("text") == "type 周报" for request in s.mac.commands("step")))


if __name__ == "__main__":
    unittest.main()
