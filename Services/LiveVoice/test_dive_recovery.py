"""Behavior regressions for safe continuation after a no-dispatch preflight failure."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_dive_scenarios import DiveScenario


class DiveRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scenario = DiveScenario(self)
        await self.scenario.start()

    @staticmethod
    def edit_frame(role="AXTextField", title="主题", focus="text_field"):
        def frame(frame):
            field = dict(n=1, role=role, title=title, x=20, y=20, w=300, h=36)
            return dict(status="decide", frame=frame, jpeg="jpeg", context="Frontmost app: Mail.\n",
                        focus=focus, has_selection=False,
                        ax=dict(table=frame, frame_seq=1, frame=[1000, 1000], elements=[field],
                                focused=1, truncated=False, fields_complete=True))
        return frame

    async def test_no_dispatch_preflight_lets_a_complete_continuation_start_fresh(self):
        s = self.scenario
        first = "主题填写草稿"
        second = "在邮件列表搜索项目"
        s.decision(first, dict(goal="填写邮件主题", relation="new", stream="edit",
                               source="literal", field="主题", literal="草稿"))
        s.decision(second, dict(goal=first + "然后" + second, relation="continue", stream="navigate"),
                   jev=("APPEND", .99))
        s.mac.edit_markers.add(first)
        s.mac.edit_frame = self.edit_frame()
        source = s.calls.mac.side_effect

        def exchange(path, body):
            response = source(path, body)
            if body.get("text") == "type 草稿":
                return dict(status="decide", frame="binding-fresh", jpeg="jpeg",
                            context="view", focus="other",
                            ax=dict(table="binding-fresh", frame_seq=0, frame=[1000, 1000],
                                    elements=[], truncated=False, fields_complete=True, focused=0),
                            step_id=body["step_id"], rejected_before_execution=True,
                            reason="binding_changed", stage="preflight",
                            dispatched=False, retryable=True, line_outcomes=[])
            return response

        s.calls.mac.side_effect = exchange
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            await s.say(first)
            await s.wait_tasks("interrupted", 1)
            await s.say(second)
            await s.wait_final_processed(2)
            await s.mac.wait_command("start", 2)

        starts = s.mac.commands("start")
        steps = s.mac.commands("step")
        self.assertEqual(len(starts), 2)
        self.assertEqual(second, starts[1]["text"])
        self.assertNotEqual(starts[0]["goal"], starts[1]["goal"])
        self.assertEqual(sum(request["text"] == "type 草稿" for request in steps), 1)

    async def test_unknown_write_is_not_replayed(self):
        s = self.scenario
        text = "结果未知操作草稿"
        decision = dict(goal="结果未知操作", relation="new", stream="edit",
                        source="literal", literal="草稿")
        s.decision(text, decision)
        other = "换一种说法输入草稿"
        s.decision(other, dict(decision, goal="改为写入草稿"))
        s.mac.edit_markers.add("结果未知操作")
        s.override_desktop_command("结果未知操作", "type 草稿")
        source = s.calls.mac.side_effect

        def exchange(path, body):
            response = source(path, body)
            if path == "/desktop/computer" and body.get("command") == "step":
                return dict(status="failed", reason="outcome_unknown", stage="execution",
                            dispatched=True, step_id=body["step_id"], line_outcomes=["unknown"])
            return response

        s.calls.mac.side_effect = exchange
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            await s.say(text)
            await s.wait_tasks("interrupted", 1)
            await s.say(text)
            await s.wait_final_processed(2)
            await s.say(other)
            await s.wait_final_processed(3)
            self.assertEqual(s.intent.latest.outcome, "outcome_unknown")

        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertEqual([request["text"] for request in s.mac.commands("step")], ["type 草稿"])

    async def test_field_prompt_and_next_value_merge_in_one_grant(self):
        s = self.scenario
        prompt = "填写邮件主题"
        value = "周报"
        s.decision(prompt, dict(action="clarify", missing="content"))
        s.decision(value, dict(goal=prompt, relation="continue", stream="edit",
                               source="literal", field="主题", literal=value))
        s.mac.edit_markers.add(value)
        s.mac.edit_frame = self.edit_frame()
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            await s.say(prompt)
            await s.wait_final_processed(1)
            await s.say(value)
            await s.mac.wait_command("step", 1)

        self.assertEqual([request["text"] for request in s.mac.commands("step")], ["type 周报"])

    async def test_explicit_target_after_a_repeat_does_not_inherit_the_open_ban(self):
        s = self.scenario
        original = s.calls.mac.side_effect
        def mac(path, body):
            result = original(path, body)
            if body.get("text") == "click 20,30":
                # Legacy host has no dispatch proof. A repeat interrupts the
                # tool instead of requesting post-action verification.
                return dict(status="decide", frame="new", jpeg="page", context="view",
                            step_id=body["step_id"])
            return result
        s.calls.mac.side_effect = mac
        s.decision("展开资料", dict(goal="展开资料", stream="navigate"))
        s.override_desktop_command("展开资料", "click 20,30")
        await s.say("展开资料")
        await s.wait_tasks("interrupted", 1)
        self.assertEqual(s.tasks.goal.receipt.reason, "repeat")
        s.decision("打开日历", dict(goal="打开日历", open_app="日历", relation="continue", stream="navigate"))
        s.override_desktop_command("打开日历", "open 日历")
        await s.say("打开日历")
        await s.mac.wait_command("step", 2)
        self.assertEqual([r["text"] for r in s.mac.commands("step")], ["click 20,30", "open 日历"])

    async def test_field_merge_rejects_wrong_grant(self):
        s = self.scenario
        prompt = "填写另一封邮件主题"
        value = "主题季度计划"
        s.decision(prompt, dict(action="clarify", missing="content"))
        s.decision(value, dict(goal=prompt, relation="continue", stream="edit",
                               source="literal", field="主题", literal="季度计划"))
        s.mac.edit_markers.add(value)
        s.mac.edit_frame = self.edit_frame()
        await s.say(prompt)
        await s.wait_final_processed(1)
        source = s.calls.mac.side_effect

        def rotated(path, body):
            if path == "/desktop/status":
                return dict(direct=True, revision="grant-B", stream_actions=True)
            return source(path, body)

        s.calls.mac.side_effect = rotated
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            await s.say(value)
            await s.wait_final_processed(2)
            await asyncio.sleep(.1)
        self.assertFalse(s.mac.commands("start"))
        self.assertFalse(s.mac.commands("step"))

    async def test_field_without_spoken_field_evidence_does_not_start(self):
        s = self.scenario
        s.decision("值", dict(goal="填写邮件主题", relation="new", stream="edit",
                              source="literal", field="主题", literal="值"))
        await s.say("值")
        await s.wait_final_processed(1)
        await asyncio.sleep(.1)
        self.assertFalse(s.mac.commands("start"))
        self.assertFalse(s.mac.commands("step"))

    async def test_empty_edit_waits_for_the_value_without_writing_the_label(self):
        s = self.scenario
        prompt, value = "在项目名称中输入", "春季计划"
        s.decision(prompt, dict(goal=prompt, field="项目名称", stream="edit"))
        s.decision(value, dict(goal="填写项目名称", field="项目名称", stream="edit",
                               relation="continue", source="literal", literal=value))
        s.mac.edit_frame = self.edit_frame(title="项目名称")
        s.mac.edit_markers.add(prompt)
        await s.say(prompt)
        await s.wait_final_processed(1)
        self.assertFalse(s.mac.commands("start"))
        with patch("computer_agent.dictation_step", side_effect=AssertionError("not dictation")), \
             patch("computer_agent.model", return_value={"content": '{"target":true,"text":""}'}):
            await s.say(value)
            await s.mac.wait_command("step", 1)
        self.assertEqual([x["text"] for x in s.mac.commands("step")], ["type 春季计划"])

    async def test_partial_value_cannot_write_using_a_stale_pending_label(self):
        s = self.scenario
        s.decision("填写标题", dict(action="clarify", missing="content"))
        await s.say("填写标题")
        await s.wait_final_processed(1)
        s.dive.pending_since -= 31
        s.decision("月报", dict(goal="填写标题", field="标题", stream="edit", source="literal", literal="月报"))
        await s.say("月报")
        await s.wait_final_processed(2)
        self.assertEqual(s.intent.latest.outcome, "unconfirmed_field")
        self.assertFalse(s.mac.commands("start"))

    async def test_unrelated_chat_does_not_supply_a_label(self):
        s = self.scenario
        for i, (spoken, result) in enumerate([
            ("填写标题", dict(action="clarify", missing="content")),
            ("现在几点", dict(action="ignore")),
            ("周报", dict(goal="填写标题", field="标题", literal="周报", stream="edit", source="literal")),
        ], 1):
            s.decision(spoken, result)
            await s.say(spoken)
            await s.wait_final_processed(i)
        self.assertEqual(s.intent.latest.outcome, "unconfirmed_field")
        self.assertFalse(s.mac.commands("start"))

    def test_repetition_is_grounded_in_the_whole_spoken_number(self):
        for word, count, ok in [("六", 6, True), ("10", 10, True), ("12", 2, False), ("十二", 12, True),
                                ("二十一", 21, True), ("九十九", 99, True), ("一百二十", 20, False),
                                ("十六", 6, False), ("两", 2, True), ("-2", 2, False)]:
            snap = SimpleNamespace(text=f"往下翻{word}页", plan=dict(action="down", count=count,
                                   _grant="a"), prior="", final=True, command=None)
            self.assertEqual(self.scenario.dive.plan(snap, "START") is not None, ok, word)

    def test_model_flag_alone_cannot_authorize_overwriting_a_field(self):
        for text, value, allowed in [
            ("在标题里填入春季计划", "春季计划", False),
            ("标题中写入替换记录", "替换记录", False),
            ("标题不要替换成春季计划", "春季计划", False),
            ("把标题中全选的内容替换为春季计划", "春季计划", True),
        ]:
            snap = SimpleNamespace(text=text, plan=dict(action="computer", goal=text, field="标题",
                                   literal=value, stream="edit", source="literal", replace_selected=True,
                                   _grant="a"), prior="", final=True, command=None)
            self.assertIs(self.scenario.dive.plan(snap, "START")["replace_selected"], allowed)


if __name__ == "__main__":
    unittest.main()
