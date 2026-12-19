"""Regression scenarios for scoped speech semantics across Dive turns."""

import asyncio
import json
import unittest

from realtime.intent import semantic_text
from test_dive_scenarios import DiveScenario


class SpeechSemanticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scenario = DiveScenario(self)
        await self.scenario.start()

    @staticmethod
    def starts(scenario):
        return [request["text"] for request in scenario.mac.commands("start")]

    @staticmethod
    def body(scenario):
        for name in ("content", "draft"):
            value = getattr(scenario.dive, name, None)
            body = getattr(value, "body", None)
            if isinstance(body, str):
                return body
        return ""

    async def wait_body(self, scenario, expected, timeout=3):
        try:
            async with asyncio.timeout(timeout):
                while self.body(scenario) != expected:
                    await asyncio.sleep(.01)
        except TimeoutError as error:
            raise AssertionError(
                f"body did not become {expected!r}: {self.body(scenario)!r}"
            ) from error

    async def wait_body_contains(self, scenario, expected, timeout=3):
        try:
            async with asyncio.timeout(timeout):
                while expected not in self.body(scenario):
                    await asyncio.sleep(.01)
        except TimeoutError as error:
            raise AssertionError(
                f"body did not contain {expected!r}: {self.body(scenario)!r}"
            ) from error

    async def test_clarification_completion_does_not_create_a_global_draft(self):
        s = self.scenario
        s.decision("在搜索框输入", dict(action="clarify", missing="content"))
        s.decision("版本 3.14", dict(goal="在搜索框输入版本 3.14", relation="new",
                                    stream="edit", literal="版本 3.14"))
        s.mac.edit_markers.add("在搜索框输入版本 3.14")
        s.mac.working_steps.add("type 版本 3.14")
        s.override_desktop_command("在搜索框输入版本 3.14", "type 版本 3.14")

        await s.say("在搜索框输入")
        await s.wait_final_processed(1)
        self.assertEqual(self.starts(s), [])
        self.assertIsNone(s.dive.draft)

        await s.say("版本 3.14")
        await s.mac.wait_command("step", 1)

        start = s.mac.commands("start")[0]
        self.assertIn("在搜索框输入", start["text"])
        self.assertIn("版本 3.14", start["text"])
        self.assertEqual(s.mac.commands("step")[0]["text"], "type 版本 3.14")
        self.assertIsNone(s.dive.draft)

    async def test_content_scope_does_not_swallow_later_navigation(self):
        s = self.scenario
        s.decision("在当前文档记录我接下来要说的话",
                   dict(action="collect", goal="记录到当前文档"))
        s.decision("今天是", dict(action="content"))
        s.decision("打开 Safari", dict(goal="打开 Safari", relation="new",
                                      stream="navigate", open_app="Safari"))
        s.mac.hold_markers.add("打开 Safari")

        await s.say("在当前文档记录我接下来要说的话")
        await s.wait_final_processed(1)
        self.assertEqual(self.starts(s), [])

        await s.say("今天是")
        await self.wait_body_contains(s, "今天是")
        self.assertEqual(self.starts(s), [])
        self.assertIn("今天是", self.body(s))

        await s.say("打开 Safari")
        await s.mac.wait_command("start", 1)

        self.assertEqual(self.starts(s), ["打开 Safari"])
        self.assertIn("今天是", self.body(s))
        self.assertNotIn("Safari", self.body(s))
        self.assertFalse(any("Safari" in request.get("text", "")
                             for request in s.mac.commands("step")))

    async def test_next_scope_treats_misclassified_navigation_as_content(self):
        s = self.scenario
        s.decision("逐字记录下一句", dict(action="collect", goal="在当前文档输入", scope="next"))
        s.decision("打开 Safari。", dict(goal="打开 Safari", relation="new",
                                       stream="navigate", open_app="Safari"))

        await s.say("逐字记录下一句")
        await s.wait_final_processed(1)
        self.assertEqual(self.starts(s), [])

        await s.say("打开 Safari。")
        await self.wait_body(s, "打开 Safari。")

        self.assertEqual(self.starts(s), [])
        self.assertEqual(s.mac.commands("step"), [])
        self.assertEqual(self.body(s), "打开 Safari。")

    async def test_same_semantic_final_with_period_is_not_replayed(self):
        s = self.scenario
        decision = dict(goal="打开日历", relation="new", stream="navigate")
        s.decision("打开日历", decision)
        s.decision("打开日历。", decision)
        s.mac.hold_markers.add("打开日历")

        await s.say("打开日历。", final=False, end=False)
        await s.mac.wait_command("start", 1)
        self.assertEqual(s.model_calls, ["打开日历"])
        await s.finish("打开日历。")
        await s.wait_final_processed(1)

        self.assertEqual(self.starts(s), ["打开日历"])
        self.assertEqual(s.mac.commands("steer"), [])

    async def test_parameter_update_may_complete_only_the_current_pending_request(self):
        s = self.scenario
        s.decision("在网页搜索框输入。", dict(action="clarify", missing="content"))
        s.decision("版本 3.14。", dict(goal="输入版本 3.14", relation="update", stream="edit",
                                      source="literal", literal="版本 3.14"))
        await s.say("在网页搜索框输入。")
        await s.wait_final_processed(1)
        await s.say("版本 3.14。")
        await s.mac.wait_command("start", 1)
        self.assertIn("版本 3.14", self.starts(s)[0])
        self.assertFalse(s.dive.pending)

    async def test_same_speech_adds_an_action_without_reopening_the_application(self):
        s = self.scenario
        s.decision("打开日历", dict(goal="打开日历", stream="navigate", open_app="日历", relation="new"))
        s.decision("打开日历，然后切到周视图。", dict(goal="切到周视图", stream="navigate", relation="continue"))
        original = s.calls.mac.side_effect

        def show_calendar(path, body):
            reply = original(path, body)
            if body.get("text") == "open 日历":
                return dict(status="decide", frame="calendar", jpeg="page", system="test",
                            focus="other", context="✓ open 日历")
            return reply

        s.calls.mac.side_effect = show_calendar
        await s.say("打开日历", final=False, end=False)
        await s.wait_tasks("verified", 1)
        await s.finish("打开日历，然后切到周视图。")
        await s.wait_tasks("verified", 2)
        self.assertEqual([item["text"] for item in s.mac.commands("step") if item["text"].startswith("open ")],
                         ["open 日历"])
        self.assertIn("切到周视图", self.starts(s)[-1])

    async def test_no_replay_when_early_click_has_no_receipt_during_correction(self):
        s = self.scenario
        s.decision("展开详情", dict(goal="展开详情", stream="navigate"))
        s.decision("展开详情然后查看条目", dict(goal="查看条目", relation="update", stream="navigate"))
        s.mac.edit_markers.add("展开详情")
        s.mac.working_steps.add("click 100,100")
        s.override_desktop_command("展开详情", "click 100,100")
        original = s.calls.mac.side_effect

        def screen(path, body):
            reply = original(path, body)
            if body.get("command") == "start":
                reply["ax"]["elements"] = [dict(n=1, role="AXButton", title="详情", x=50, y=50, w=100, h=100)]
                reply["ax"]["focused"] = 0
            return reply

        s.calls.mac.side_effect = screen
        await s.say("展开详情", final=False, end=False)
        await s.mac.wait_command("step", 1)
        await s.finish("展开详情然后查看条目")
        await s.wait_tasks("interrupted", 1)
        self.assertEqual(len(s.mac.commands("step")), 1)
        self.assertFalse(s.mac.commands("steer"))
        self.assertEqual(s.tasks.goal.receipt.reason, "outcome_unknown")

    async def test_early_asr_final_has_no_provisional_period_but_archive_keeps_it(self):
        s = self.scenario
        text = "搜索版本 3.14 和会议纪要.txt"
        seen = []
        inference = s.tasks.tools.run_inference

        async def observe(context, **options):
            payload = json.loads(context.get_messages()[-1]["content"])
            seen.append((payload["current"], payload["memory"]["speech"]))
            return await inference(context, **options)

        s.tasks.tools.run_inference = observe
        s.decision(text, dict(goal=text, stream="navigate", relation="new"))
        s.mac.hold_markers.add(text)
        await s.say(text+"。", final=True, end=False)
        await s.mac.wait_command("start", 1)
        self.assertEqual(seen[0][0], text)
        self.assertTrue(seen[0][1]["asr_final"])
        self.assertFalse(seen[0][1]["semantic_eos"])
        await s.end()
        await s.wait_final_processed(1)
        self.assertEqual(s.pipe.history()[0]["content"], text+"。")
        self.assertEqual(len(self.starts(s)), 1)
        self.assertFalse(s.mac.commands("steer"))
        self.assertNotIn("3.14", str(s.journal.events))
        self.assertEqual(semantic_text("输入“a.b。”。", committed=False), "输入“a.b。”")

    async def test_lone_punctuation_does_not_freeze_or_change_draft(self):
        s = self.scenario
        s.decision("请记录下文", dict(action="collect", goal="当前文档"))
        await s.say("请记录下文")
        await s.wait_final_processed(1)
        await s.say("。")
        self.assertFalse(s.dive.draft.frozen)
        self.assertFalse(s.dive.draft.parts)
        self.assertEqual(s.model_calls, ["请记录下文"])

    async def test_literal_must_be_a_source_span(self):
        s = self.scenario
        s.decision("输入版本 3.14", dict(goal="输入版本 3.15", source="literal",
                                      stream="edit", literal="版本 3.15"))
        await s.say("输入版本 3.14")
        await s.wait_final_processed(1)
        self.assertFalse(self.starts(s))

    async def test_generation_request_exits_collection_without_appending_the_requirement(self):
        s = self.scenario
        s.decision("记录接下来说的话", dict(action="collect", goal="写入当前文档"))
        s.decision("今天出发", dict(action="content"))
        s.decision("改成写一封感谢信", dict(goal="创作一封感谢信", source="generate", relation="new", stream="edit"))
        for index, text in enumerate(s.choices, 1):
            await s.say(text)
            await s.wait_final_processed(index)
        await s.mac.wait_command("start", 1)
        self.assertEqual(self.body(s), "今天出发")
        self.assertTrue(s.dive.draft.frozen)
        self.assertIn("创作一封感谢信", self.starts(s)[0])

    async def test_pending_half_sentence_keeps_both_sources_and_no_direct_execution(self):
        s = self.scenario
        s.decision("记录接下来的话", dict(action="collect", scope="next", goal="当前文档"))
        s.decision("今天是。", dict(action="wait"))
        s.decision("活动第一天。", dict(action="content", include_pending=True))
        for index, text in enumerate(s.choices, 1):
            await s.say(text)
            await s.wait_final_processed(index)
        self.assertEqual([p.turn for p in s.dive.draft.parts], [2, 3])
        self.assertEqual(self.body(s), "今天是。活动第一天。")
        self.assertFalse(self.starts(s))

    async def test_explicit_verbatim_content_cannot_become_an_app_launch(self):
        s = self.scenario
        s.decision("逐字记录以下内容", dict(action="collect", scope="continuous", goal="当前文档"))
        s.decision("打开日历", dict(goal="打开日历", relation="new", stream="navigate", open_app="日历"))
        await s.say("逐字记录以下内容")
        await s.wait_final_processed(1)
        await s.say("打开日历")
        await s.wait_final_processed(2)
        self.assertEqual(s.intent.latest.outcome, "ambiguous_target")
        self.assertFalse(self.starts(s))

    async def test_taking_a_new_quote_keeps_existing_draft_and_revoke_clears_rights(self):
        s = self.scenario
        s.decision("记录一段话", dict(action="collect", goal="文档甲"))
        s.decision("原文", dict(action="content"))
        s.decision("逐字记录下一句", dict(action="collect", scope="next", goal="文档乙"))
        for index, text in enumerate(s.choices, 1):
            await s.say(text)
            await s.wait_final_processed(index)
        self.assertEqual(s.dive.held_draft.body, "原文")
        self.assertTrue(s.dive.held_draft.frozen)
        s.tasks.stop("revoked")
        self.assertIsNone(s.dive.held_draft)
        self.assertIsNone(s.dive.draft)
        self.assertEqual(s.pipe.history()[1]["content"], "原文")

    async def test_next_scope_ends_after_one_content_turn(self):
        s = self.scenario
        s.decision("逐字记录下一句", dict(action="collect", goal="在当前文档输入", scope="next"))
        s.decision("打开 Safari。", dict(goal="打开 Safari", relation="new",
                                       stream="navigate", open_app="Safari"))
        s.decision("打开日历", dict(goal="打开日历", relation="new", stream="navigate"))
        s.mac.hold_markers.update(("打开 Safari", "打开日历"))

        await s.say("逐字记录下一句")
        await s.wait_final_processed(1)
        await s.say("打开 Safari。")
        await self.wait_body(s, "打开 Safari。")
        self.assertEqual(self.starts(s), [])

        await s.say("打开日历")
        await s.mac.wait_command("start", 1)

        self.assertEqual(self.starts(s), ["打开日历"])
        self.assertEqual(self.body(s), "打开 Safari。")


if __name__ == "__main__":
    unittest.main()
