"""Black-box admission regressions for uncertain and cross-utterance requests."""

import asyncio
import json
import threading
import unittest
from unittest.mock import patch

from test_dive_scenarios import DiveScenario


class DiveAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scenario = DiveScenario(self)
        await self.scenario.start()

    @staticmethod
    def edit_frame(frame):
        field = dict(n=1, role="AXTextField", title="主题", x=20, y=20, w=300, h=36)
        return dict(status="decide", frame=frame, jpeg="jpeg", context="Frontmost app: Mail.\n",
                    focus="text_field", has_selection=False,
                    ax=dict(table=frame, frame_seq=1, frame=[1000, 1000], elements=[field],
                            focused=1, truncated=False, fields_complete=True))

    @staticmethod
    def unknown_step(body):
        return dict(status="failed", reason="outcome_unknown", stage="execution",
                    dispatched=True, step_id=body["step_id"], line_outcomes=["unknown"])

    async def wait_model_text(self, text, timeout=3):
        try:
            async with asyncio.timeout(timeout):
                while text not in self.scenario.model_calls:
                    await asyncio.sleep(.01)
        except TimeoutError as error:
            raise AssertionError(f"second model call did not start for {text!r}") from error

    async def test_named_write_then_omitted_field_cannot_retype(self):
        s = self.scenario
        first = "主题填写草稿"
        second = "草稿"
        s.decision(first, dict(goal="填写邮件主题", relation="new", stream="edit",
                               source="literal", field="主题", literal="草稿"))
        s.decision(second, dict(goal="填写邮件主题", relation="new", stream="edit",
                                source="literal", literal="草稿"))
        s.mac.edit_markers.add(first)
        s.mac.edit_markers.add("填写邮件主题")
        s.override_desktop_command("填写邮件主题", "type 草稿")
        s.mac.edit_frame = self.edit_frame
        source = s.calls.mac.side_effect

        def exchange(path, body):
            response = source(path, body)
            if path == "/desktop/computer" and body.get("command") == "step":
                return self.unknown_step(body)
            return response

        s.calls.mac.side_effect = exchange
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            await s.say(first)
            await s.wait_tasks("interrupted", 1)
            await s.say(second)
            await s.wait_final_processed(2)
            await asyncio.sleep(.1)

        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertEqual(sum(request["text"] == "type 草稿" for request in s.mac.commands("step")), 1)

    async def test_unbound_write_then_named_field_cannot_retype(self):
        s = self.scenario
        first = "草稿"
        second = "主题填写草稿"
        s.decision(first, dict(goal="填写邮件主题", relation="new", stream="edit",
                               source="literal", literal="草稿"))
        s.decision(second, dict(goal="填写邮件主题", relation="new", stream="edit",
                                source="literal", field="主题", literal="草稿"))
        s.mac.edit_markers.add(first)
        s.mac.edit_markers.add(second)
        s.override_desktop_command("填写邮件主题", "type 草稿")
        s.mac.edit_frame = self.edit_frame
        source = s.calls.mac.side_effect

        def exchange(path, body):
            response = source(path, body)
            if path == "/desktop/computer" and body.get("command") == "step":
                return self.unknown_step(body)
            return response

        s.calls.mac.side_effect = exchange
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            await s.say(first)
            await s.wait_tasks("interrupted", 1)
            await s.say(second)
            await s.wait_final_processed(2)
            await asyncio.sleep(.1)

        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertEqual(sum(request["text"] == "type 草稿" for request in s.mac.commands("step")), 1)

    async def start_field_until_step_is_in_flight(self, text):
        s = self.scenario
        s.decision(text, dict(goal="填写邮件主题", relation="new", stream="edit",
                              source="literal", field="主题", literal="草稿"))
        s.mac.edit_markers.add(text)
        s.mac.edit_frame = self.edit_frame
        release = threading.Event()
        source = s.calls.mac.side_effect

        def exchange(path, body):
            response = source(path, body)
            if path == "/desktop/computer" and body.get("command") == "step":
                release.wait(3)
            return response

        s.calls.mac.side_effect = exchange
        with patch("computer_agent.model", return_value={"content": json.dumps({"target": True, "text": ""})}):
            await s.say(text)
            await s.mac.wait_command("step", 1)
        return release

    async def test_independent_open_waits_for_field_completion_and_runs_once(self):
        s = self.scenario
        release = await self.start_field_until_step_is_in_flight("主题填写草稿")
        s.decision("打开日历", dict(goal="打开日历", relation="new", stream="navigate", open_app="日历"))
        try:
            await s.say("打开日历")
            await self.wait_model_text("打开日历")
        finally:
            release.set()
        await s.mac.wait_command("start", 2)
        starts = s.mac.commands("start")
        self.assertEqual(len(starts), 2)
        self.assertIn("打开日历", starts[1]["text"])
        self.assertEqual([request["text"] for request in s.mac.commands("step")].count("type 草稿"), 1)

    async def test_stop_retires_a_waiting_instruction(self):
        s = self.scenario
        release = await self.start_field_until_step_is_in_flight("主题填写草稿")
        s.decision("打开日历", dict(goal="打开日历", relation="new", stream="navigate", open_app="日历"))
        try:
            await s.say("打开日历")
            await s.journal.wait_count(lambda r: r["event"] == "dive_wait_for_edit", 1)
            await s.say("停一下")
            await s.wait_tasks("cancelled", 1)
        finally:
            release.set()
        await s.mac.wait_command("interrupt", 1)
        self.assertEqual(len(s.mac.commands("start")), 1)

    async def test_literal_can_contain_a_control_word_or_at_sign(self):
        s = self.scenario
        s.mac.edit_markers.add("主题")
        s.mac.edit_frame = self.edit_frame
        with patch("computer_agent.model", return_value={"content": '{"target":true,"text":""}'}):
            for i, value in enumerate(("语音播报", "发布@全员"), 1):
                text = "邮件主题写成" + value
                s.decision(text, dict(goal=text, field="主题", literal=value, deliver=False,
                                      relation="new", stream="edit", source="literal"))
                await s.say(text)
                await s.mac.wait_command("step", i)
                await s.tasks.goal.worker
        self.assertEqual([r["text"] for r in s.mac.commands("step")], ["type 语音播报", "type 发布@全员"])

    async def test_document_identity_checked_at_the_actual_write(self):
        s = self.scenario
        s.mac.edit_markers.add("主题")
        s.mac.edit_frame = self.edit_frame
        source = s.calls.mac.side_effect
        target = None

        def exchange(path, body):
            response = source(path, body)
            if body.get("command") == "start":
                response.update(edit_target=target)
            if body.get("command") == "step":
                return self.unknown_step(body)
            return response

        s.calls.mac.side_effect = exchange
        s.override_desktop_command("主题", "type 草稿")
        with patch("computer_agent.model", return_value={"content": '{"target":true,"text":""}'}):
            for i, (target, expected) in enumerate([
                ("a" * 32, 1), ("a" * 32, 1), (None, 1), ("b" * 32, 2), ("b" * 32, 2)
            ], 1):
                text = "主题填写草稿"
                s.decision(text, dict(goal=text, relation="new", stream="edit", source="literal",
                                      literal="草稿", **({"field": "主题"} if i % 2 else {})))
                await s.say(text)
                await s.wait_final_processed(i)
                if s.tasks.goal:
                    await asyncio.wait_for(asyncio.shield(s.tasks.goal.worker), 2)
                self.assertEqual([r["text"] for r in s.mac.commands("step")], ["type 草稿"] * expected)
        self.assertNotIn("a" * 32, str(s.journal.events))

    async def test_negated_partial_does_not_seal_a_later_correction(self):
        s = self.scenario
        s.decision("不用打开浏览器了，改成打开日历",
                   dict(goal="打开日历", relation="new", stream="navigate", open_app="日历"))
        await s.say("不用打开浏览器了", final=False, end=False)
        await s.finish("不用打开浏览器了，改成打开日历")
        await s.mac.wait_command("start", 1)
        self.assertEqual([r["text"] for r in s.mac.commands("start")], ["打开日历"])

    async def test_revocation_during_pending_independent_open_does_not_start_it(self):
        s = self.scenario
        release = await self.start_field_until_step_is_in_flight("主题填写草稿")
        s.decision("打开日历", dict(goal="打开日历", relation="new", stream="navigate", open_app="日历"))
        try:
            await s.say("打开日历")
            await self.wait_model_text("打开日历")
            source = s.calls.mac.side_effect

            def revoked(path, body):
                if path == "/desktop/status":
                    return dict(direct=True, revision="grant-B", stream_actions=True)
                if path == "/desktop/computer" and body.get("text") == "打开日历" and body.get("command") == "start":
                    return {"status": "private"}
                return source(path, body)

            s.calls.mac.side_effect = revoked
        finally:
            release.set()
        await asyncio.sleep(.2)
        self.assertEqual(len(s.mac.commands("start")), 1)
        self.assertNotIn("打开日历", [request["text"] for request in s.mac.commands("start")])

    async def test_complete_correction_executes_only_second_half_and_pure_negation_blocks(self):
        s = self.scenario
        s.decision("不用打开浏览器了", dict(goal="打开浏览器", relation="new", stream="navigate"))
        s.decision("不用打开浏览器了，改成打开日历",
                   dict(goal="打开日历", relation="update", stream="navigate", open_app="日历"),
                   jev=("STEER", .99))
        await s.say("不用打开浏览器了")
        await asyncio.sleep(.1)
        self.assertFalse(s.mac.commands("start"))
        await s.say("不用打开浏览器了，改成打开日历")
        await s.mac.wait_command("start", 1)
        starts = s.mac.commands("start")
        self.assertEqual(len(starts), 1)
        self.assertIn("打开日历", starts[0]["text"])
        self.assertNotIn("浏览器", starts[0]["text"])


if __name__ == "__main__":
    unittest.main()
