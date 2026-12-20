import base64
import json
import time
import unittest
import uuid
from unittest.mock import Mock, patch
from io import BytesIO
from urllib.error import HTTPError

import callback
import computer_agent
import desktop_loop
import desktop_targets
import mac_bridge
from PIL import Image


class ComputerAgentTests(unittest.TestCase):
    def test_structured_observation_overrides_legacy_prompt_phrases(self):
        api = computer_agent
        self.assertFalse(api.is_verifying(dict(verifying=False, context="Before finishing")))
        self.assertTrue(api.is_verifying(dict(verifying=True, context="新截图")))
        output = {"content": '{"commands":"replace 关键词"}'}
        self.assertEqual(api.schema_commands(output, "Frontmost app: Vivaldi.", browser=True),
                         "press cmd+a\ntype 关键词")
        with self.assertRaises(ValueError):
            api.schema_commands(output, "Frontmost app: Safari.", browser=False)

    def test_translated_field_requires_ax_and_visual_confirmation(self):
        turn = desktop_loop.Turn("op", field_name="主题", literal="春季计划")
        event = self.editor("f", "text_area", has_selection=False)
        event["ax"]["elements"][-1]["title"] = "Subject"
        with patch("computer_agent.model", side_effect=[
            {"content": '{"n":14}'}, self.editor_reply("")]):
            self.assertEqual(computer_agent.field_step(None, event, turn, 3), "type 春季计划")
        for n in (1, 14, 42):
            with patch("computer_agent.model", side_effect=[
                {"content": json.dumps({"n": n})}, {"content": '{"target":false,"text":""}'}]):
                with self.assertRaises(computer_agent.TaskBlocked):
                    computer_agent.field_step(None, event, turn, 3)

    def test_only_explicit_whole_selection_allows_field_replacement(self):
        turn = desktop_loop.Turn("op", field_name="标题", literal="春季计划", goal="把标题选中的全部文字改为春季计划")
        event = self.editor("f", "text_area", has_selection=True)
        event["ax"]["elements"][-1]["title"] = "标题"
        with patch("computer_agent.model", return_value=self.editor_reply("旧标题")):
            for explicit, full in [(False, True), (True, False), (True, None)]:
                turn.replace_selected = explicit
                with self.assertRaises(computer_agent.TaskBlocked):
                    computer_agent.field_step(None, dict(event, fully_selected=full), turn, 2)
            self.assertEqual(computer_agent.field_step(None, dict(event, fully_selected=True), turn, 2),
                             "type 春季计划")

    def test_schema_open_normalizes_only_balanced_app_quotes(self):
        def parse(line):
            return computer_agent.schema_commands(dict(content=json.dumps({"commands": line})), "")
        for command in ['open "Example Studio"', "open -a 'Example Studio'", "open “Example Studio”",
                        "OPEN ‘Example Studio’", "open Example Studio"]:
            self.assertEqual(parse(command), "open Example Studio")
        for command in ['open ""', 'open "Example Studio', 'open Studio”', 'open ”Studio', 'open -a']:
            with self.assertRaises(ValueError):
                parse(command)
        for command in ['type "Example Studio"', "open Editor's Desk"]:
            self.assertEqual(parse(command), command)

    def test_uncertain_control_never_speaks_machine_codes(self):
        self.calls.mac.side_effect = [dict(status="failed", element_method="uncertain"), dict(status="cancelled")]
        heard = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertNotIn("outcome_unknown", str(heard))
        self.assertIn("确认", heard[-1])
        self.assertEqual(self.turn.stop_reason, "outcome_unknown")

    @patch("computer_agent.model")
    def test_dynamic_page_is_verified_before_another_toggle(self, model):
        self.turn.live = True
        self.turn.ready.set()
        frames = [dict(status="decide", frame=f"f{i}", jpeg=f"image{i}", system="test",
                       context="screen", focus="other") for i in range(4)]
        frames[2].update(rejected_before_execution=True, comparison_frame="f1", dispatched=False,
                         reason="frame_changed", stage="preflight", retryable=True)
        frames[3].update(context="Before finishing, look carefully at this new screenshot", comparison_frame="f2")
        self.calls.mac.side_effect = frames + [dict(status="finished")]
        def click(point):
            return {"tool_calls": [{"function": {"name": "computer", "arguments": {"commands": "click " + point}}}]}
        model.side_effect = [click("101,200"), click("501,321")] + [
            {"content": '{"verified":true,"answer":"已播放"}'}] * 2
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        steps = [c.args[1]["text"] for c in self.calls.mac.call_args_list if c.args[1]["command"] == "step"]
        self.assertEqual(steps, ["click 101,200", "click 501,321", "done 已播放", "done 已播放"])
        for call in model.call_args_list[-2:]:
            self.assertNotIn("tools", call.kwargs)
            self.assertEqual(sum(p["type"] == "image_url" for p in call.args[1][1]["content"]), 2)
        self.assertTrue(self.turn.verified)

    def test_done_summary_cannot_become_a_second_mac_command(self):
        for text in ("done\n已打开新标签页", "done\npress return", "done 已完成\nclick 20,40"):
            response = {"tool_calls": [{"function": {"name": "computer", "arguments": {"commands": text}}}]}
            result = computer_agent.parse_commands(response)
            self.assertEqual(result.splitlines(), [" ".join(text.split())])

    def test_run_never_replays_input_when_rejection_evidence_conflicts(self):
        allowed = dict(stage="preflight", reason="focus_changed", retryable=True, dispatched=False)
        for proof, count in [
            # A legacy rejection bit without dispatch evidence cannot release input.
            ({}, 1), (allowed, 2), (dict(allowed, reason="authorization", retryable=False), 1),
            (dict(allowed, reason="outcome_unknown", stage="execution", dispatched=True), 1),
            (dict(allowed, retryable=False), 1), (dict(allowed, dispatched=True), 1),
        ]:
            with self.subTest(proof=proof):
                calls = Mock()
                turn = desktop_loop.Turn("op", live=True, goal="编辑", operations_only=True)
                turn.ready.set()
                calls.mac.side_effect = [self.editor("a", "text_area"),
                    self.editor("b", "text_area", rejected_before_execution=True, **proof), dict(status="failed")]
                with patch("computer_agent.commands", return_value="type 测试"):
                    list(computer_agent.run(calls, None, self.call, turn, {}, "start"))
                self.assertEqual(sum(c.args[1].get("text") == "type 测试" for c in calls.mac.call_args_list), count)

    def test_mac_failure_preserves_reason_without_leaking_answer_or_replaying(self):
        self.turn.live = True
        self.turn.ready.set()
        self.calls.mac.side_effect = [self.editor("a"), dict(status="failed", reason="foreground_changed",
            stage="preflight", dispatched=False, answer="private document title")]
        with patch("computer_agent.commands", return_value="click 21,12"):
            list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual(self.turn.stop_reason, "foreground_changed")
        self.assertEqual(self.calls.mac.call_count, 2)
        events = self.calls.journal.return_value.event.call_args_list
        self.assertIn("foreground_changed", str(events))
        self.assertNotIn("private document title", str(events))

    def test_only_explicit_preflight_rejection_allows_replanning(self):
        event = dict(status="decide", reason="target_changed", stage="preflight", dispatched=False,
                     retryable=True, rejected_before_execution=True)
        self.assertTrue(computer_agent.desktop_receipt(event)["retryable"])
        for update in [dict(dispatched=True), dict(dispatched=None), dict(status="failed"),
                       dict(rejected_before_execution=False), dict(stage="execution")]:
            self.assertFalse(computer_agent.desktop_receipt({**event, **update})["retryable"])
        self.assertEqual(computer_agent.desktop_receipt(dict(reason="private text")), {})

    @staticmethod
    def editor(frame, focus="other", *, number=14, **extra):
        controls = [dict(n=n, role="AXButton", x=20*n, y=10, w=14, h=10) for n in range(1, 14)]
        controls.append(dict(n=number, role="AXTextArea", x=400, y=200, w=500, h=600))
        return dict(status="decide", frame=frame, context="document", jpeg="img", focus=focus,
                    ax=dict(table=frame, frame_seq=0, frame=[1000, 1000], elements=controls,
                            focused=number if focus == "text_area" else 0), **extra)

    def test_named_edit_refuses_ambiguous_and_changed_fields_or_existing_text(self):
        def field(title, n):
            return dict(n=n, role="AXTextField", title=title, x=10, y=n*60, w=180, h=30)
        turn = desktop_loop.Turn("op", live=True, operations_only=True, field_name="Project",
                                 content_source="literal", literal="Cedar", goal="Set Project")
        table = dict(table="a", frame_seq=0, frame=[1000, 1000], focused=1,
                     elements=[field("Owner", 1), field("Project", 2)])
        event = dict(status="decide", frame="a", focus="text_field", ax=table, has_selection=False,
                     jpeg="image", context="screen")
        self.assertEqual(computer_agent.field_step(None, event, turn, 3), "focus #2")
        table.update(focused=2)
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.field_step(None, event, turn, 3)
        event.update(focus_matched=True)
        table["elements"].append(field("Project", 3))
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.field_step(None, event, turn, 3)
        table["elements"].pop()
        with patch("computer_agent.model", return_value=self.editor_reply("Existing")):
            with self.assertRaises(computer_agent.TaskBlocked):
                computer_agent.field_step(None, event, turn, 3)
        with patch("computer_agent.model", return_value=self.editor_reply("Cedar")):
            self.assertTrue(computer_agent.field_step(None, event, turn, 3).startswith("done "))
        self.assertFalse(turn.verified)

    def test_quoted_value_in_a_form_is_data_only_and_requires_current_binding(self):
        turn = desktop_loop.Turn("op", live=True, operations_only=True, dictation="打开 Safari。",
                                 content_source="quoted", goal="在搜索框中输入")
        event = self.editor("field", "search", has_selection=False)
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.dictation_step(None, event, turn, 2)
        event["ax"]["elements"][-1]["role"] = "AXSearchField"
        event["ax"]["focused"] = 14
        with patch("computer_agent.model", return_value=self.editor_reply("")):
            self.assertEqual(computer_agent.dictation_step(None, event, turn, 2), "type 打开 Safari。")
        self.assertFalse(turn.wrote_body)  # Planning an insert is not a Mac receipt.

    def test_named_field_rebinds_once_then_inserts_only_after_confirmed_focus(self):
        def view(token, n, focused=False, **kw):
            field = dict(n=n, role="AXTextField", title="Project", x=80, y=80, w=200, h=32)
            elements = [field]
            if n == 2:
                elements.append(dict(n=4, role="AXButton", x=170, y=80, w=110, h=32))
            return dict(status="decide", frame=token, context="form", focus="text_field",
                        jpeg="image", has_selection=False, ax=dict(table=token, frame_seq=1,
                        frame=[1000, 1000], focused=n if focused else 0, elements=elements), **kw)

        for recover in (False, True):
            turn = desktop_loop.Turn("op", live=True, operations_only=True, field_name="Project",
                                     literal="Cedar", goal="Set Project")
            turn.ready.set()
            steps = []
            def exchange(path, body):
                if body["command"] == "start":
                    return view("a", 1)
                if body["command"] == "interrupt":
                    return dict(status="cancelled")
                steps.append(body)
                if len(steps) == 1 or not recover:
                    return view(str(len(steps)), 2, rejected_before_execution=True, dispatched=False,
                                reason="binding_changed", stage="preflight", retryable=True, step_id=body["step_id"])
                if len(steps) < 4:
                    self.assertFalse(turn.wrote_body)
                    return view(str(len(steps)), 3, True, dispatched=True, step_id=body["step_id"],
                                focus_matched=True, line_outcomes=["dispatched"],
                                element_method="ax_focus" if len(steps) == 2 else "ax_insert")
                self.assertTrue(turn.wrote_body)
                if len(steps) == 4:
                    return dict(status="decide", frame="verify", context="Before finishing", jpeg="v")
                return dict(status="finished")

            self.calls.mac.side_effect = exchange
            with patch("computer_agent.model", side_effect=[self.editor_reply(""), self.editor_reply("Cedar")]):
                list(computer_agent.run(self.calls, None, self.call, turn, {}, "start"))
            self.assertEqual([(s["text"], s.get("element")) for s in steps[:2]],
                             [("click 180,96", 1), ("click 125,96", 2)])
            self.assertEqual([s["element"] for s in steps if s["text"].startswith("type ")], [3] if recover else [])
            self.assertEqual(turn.verified, recover)

    def test_focus_then_rebind_new_frame_before_exactly_one_edit(self):
        turn = desktop_loop.Turn("op", live=True, operations_only=True, dictation="测试", goal="已选文档")
        turn.ready.set()
        self.calls.mac.side_effect = [
            self.editor("a"), self.editor("b", "text_area", number=18, element_method="ax_focus", focus_matched=True),
            self.editor("c", "text_area", element_method="ax_insert"),
            dict(status="decide", frame="d", context="Before finishing", jpeg="img", focus="text_area"),
            dict(status="finished")]
        replies = [dict(content=json.dumps(dict(target=True, text=t))) for t in ("", "测试")]
        with patch("computer_agent.model", side_effect=replies):
            list(computer_agent.run(self.calls, None, self.call, turn, {}, "start"))
        actions = [c.args[1] for c in self.calls.mac.call_args_list if c.args[1]["command"] == "step"]
        self.assertEqual([(a["frame"], a["text"], a.get("element")) for a in actions if not a["text"].startswith("done ")],
                         [("a", "click 650,500", 14), ("b", "type 测试", 18)])
        self.assertTrue(turn.verified)
        events = self.calls.journal.return_value.event.call_args_list
        self.assertEqual([e.kwargs["method"] for e in events if e.args[0] == "element_result"], ["ax_focus", "ax_insert"])
        self.assertNotIn("测试", str(events))

    def test_focus_mismatch_selection_and_stale_receipts_never_retry_or_type(self):
        for second in [self.editor("b"), self.editor("b", "search"), self.editor("b", "secure"),
                       self.editor("b", "text_area", focus_matched=False),
                       self.editor("b", "text_area", has_selection=True, focus_matched=True),
                       self.editor("b", "text_area", rejected_before_execution=True),
                       dict(status="private"), dict(status="failed", element_method="uncertain")]:
            with self.subTest(second=second.get("focus")):
                turn = desktop_loop.Turn("op", live=True, operations_only=True, dictation="测试", goal="已选文档")
                turn.ready.set()
                calls = Mock()
                calls.mac.side_effect = [self.editor("a"), second, dict(status="cancelled")]
                with patch("computer_agent.model") as model:
                    list(computer_agent.run(calls, None, self.call, turn, {}, "start"))
                model.assert_not_called()
                steps = [c.args[1]["text"] for c in calls.mac.call_args_list if c.args[1]["command"] == "step"]
                self.assertEqual(steps, ["click 650,500"])
                self.assertFalse(turn.verified)

    def test_coordinate_button_and_plain_type_use_the_same_final_binding_gate(self):
        self.turn.live = True
        self.turn.ready.set()
        self.calls.mac.side_effect = [self.editor("a"), self.editor("b", "text_area"), dict(status="finished")]
        with patch("computer_agent.commands", side_effect=["click 21,12", "type 文字"]):
            list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual([(c.args[1]["text"], c.args[1].get("element")) for c in self.calls.mac.call_args_list[1:]],
                         [("click 21,12", 1), ("type 文字", 14)])

    def dictation_turn(self, body="今天完成联调"):
        turn = desktop_loop.Turn("op", live=True, operations_only=True, dictation=body, goal="已选文档")
        turn.ready.set()
        return turn

    @staticmethod
    def editor_reply(text):
        return dict(content=json.dumps(dict(target=True, text=text)))

    def test_lost_type_receipt_recovers_by_poll_and_verifies_once(self):
        turn = self.dictation_turn()
        replies = iter([self.editor("a", "text_area"),
                        dict(status="decide", frame="c", context="Before finishing", jpeg="img", focus="text_area"),
                        dict(status="finished")])

        def exchange(path, request):
            if request["command"] == "step" and request["text"].startswith("type "):
                raise OSError("lost type reply")
            if request["command"] == "poll":
                return self.editor("b", "text_area", element_method="ax_insert", dispatched=True,
                                   step_id=turn.step_id, line_outcomes=["dispatched"])
            return next(replies)

        self.calls.mac.side_effect = exchange
        with patch("computer_agent.model", side_effect=[self.editor_reply(""), self.editor_reply("今天完成联调")]):
            list(computer_agent.run(self.calls, None, self.call, turn, {}, "start"))
        requests = [c.args[1] for c in self.calls.mac.call_args_list]
        self.assertEqual([r["command"] for r in requests], ["start", "step", "poll", "step", "step"])
        self.assertEqual(sum(r.get("text", "").startswith("type ") for r in requests), 1)
        self.assertEqual(requests[1]["goal"], turn.operation)
        self.assertEqual(requests[2]["goal"], requests[1]["goal"])
        self.assertTrue(turn.verified)
        methods = [c.kwargs["method"] for c in self.calls.journal.return_value.event.call_args_list
                   if c.args[0] == "element_result"]
        self.assertEqual(methods, ["ax_insert"])

    def test_deadline_after_type_cancels_without_success_or_replay(self):
        turn = self.dictation_turn()
        clock = Mock()
        clock.monotonic.return_value = 1

        def exchange(path, request):
            if len(self.calls.mac.call_args_list) == 1:
                return self.editor("a", "text_area")
            if request.get("text", "").startswith("type "):
                clock.monotonic.return_value = 100
                return dict(status="working")
            return dict(status="cancelled")

        self.calls.mac.side_effect = exchange
        with patch("computer_agent.time", clock), patch("computer_agent.model", return_value=self.editor_reply("")):
            list(computer_agent.run(self.calls, None, self.call, turn, {}, "start", deadline=91))
        requests = [c.args[1] for c in self.calls.mac.call_args_list]
        self.assertEqual([r["command"] for r in requests], ["start", "step", "cancel"])
        self.assertEqual(sum(r.get("text", "").startswith("type ") for r in requests), 1)
        self.assertEqual(turn.status, "interrupted")
        self.assertFalse(turn.verified)

    def test_readback_mismatch_never_reports_success_or_types_again(self):
        turn = self.dictation_turn()
        self.calls.mac.side_effect = [
            self.editor("a", "text_area"),
            self.editor("b", "text_area", element_method="ax_insert"),
            dict(status="decide", frame="c", context="Before finishing", jpeg="img", focus="text_area"),
            dict(status="finished", answer="已写入。"),
        ]
        with patch("computer_agent.model", side_effect=[
            self.editor_reply(""),
            self.editor_reply("今天完成联调但还有额外内容"),
        ]):
            list(computer_agent.run(self.calls, None, self.call, turn, {}, "start"))
        requests = [c.args[1] for c in self.calls.mac.call_args_list]
        self.assertEqual(sum(r.get("text", "").startswith("type ") for r in requests), 1)
        self.assertEqual(turn.status, "unverified")
        self.assertFalse(turn.verified)

    def test_recovery_poll_failure_marks_unknown_without_type_retry(self):
        turn = self.dictation_turn()
        self.calls.mac.side_effect = [
            self.editor("a", "text_area"),
            OSError("lost type reply"),
            OSError("poll unavailable"),
            dict(status="cancelled"),
        ]
        with patch("computer_agent.model", return_value=self.editor_reply("")):
            spoken = list(computer_agent.run(self.calls, None, self.call, turn, {}, "start"))
        requests = [c.args[1] for c in self.calls.mac.call_args_list]
        self.assertEqual([r["command"] for r in requests], ["start", "step", "poll", "interrupt"])
        self.assertEqual(sum(r.get("text", "").startswith("type ") for r in requests), 1)
        self.assertEqual(requests[1]["goal"], turn.operation)
        self.assertEqual(requests[2]["goal"], requests[1]["goal"])
        self.assertEqual(turn.status, "interrupted")
        self.assertFalse(turn.verified)
        self.assertIn("没确认操作结果", spoken[-1])

    def setUp(self):
        self.call = str(uuid.uuid4())
        self.turn = desktop_loop.Turn(str(uuid.uuid4()), revision=str(uuid.uuid4()), goal="打开计算器", computer=True)
        self.calls = Mock()

    @patch("computer_agent.model")
    def test_live_frame_pairs_follow_receipts_and_recover_missing_previous_uuid(self, model):
        self.turn.live = True
        self.turn.ready.set()
        frames = [dict(status="decide", frame=f"f{i}", jpeg=f"image{i}", system="test",
                       context="screen", focus="search", previous_frame=f"f{i-1}") for i in range(4)]
        frames[2]["previous_frame"] = "another-task"
        frames[3]["jpeg"] = frames[2]["jpeg"]
        self.calls.mac.side_effect = frames + [dict(status="finished", answer="完成")]
        def command(line):
            return {"tool_calls": [{"function": {"name": "computer", "arguments": {"commands": line}}}]}
        miss = HTTPError("http://fixture", 400, "Bad Request", {}, BytesIO(b"Cache miss for image at index 0"))
        model.side_effect = [command("click 100,200"), miss, command("type 示例"), command("wait 100"), command("done 完成")]
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        contents = [call.args[1][1]["content"] for call in model.call_args_list]
        images = [[part for part in content if part["type"] == "image_url"] for content in contents]
        self.assertEqual([len(group) for group in images], [1, 2, 2, 1, 1])
        self.assertEqual(images[0][0]["uuid"], images[1][0]["uuid"])
        self.assertEqual(images[1][0]["image_url"]["url"], "")
        self.assertEqual([p["image_url"]["url"].split(",")[-1] for p in images[2]], ["image0", "image1"])
        self.assertIn("Focused control: search", contents[2][-1]["text"])
        self.assertEqual([call.args[1]["frame"] for call in self.calls.mac.call_args_list[1:]],
                         ["f0", "f1", "f2", "f3"])

    def test_pawn_uses_verified_squares_and_never_repeats_uncertain_drag(self):
        points = {f"{file}2": f"{100+i*100},700" for i, file in enumerate("abcdefgh")}
        points.update(a3="100,600", a4="100,500")
        pieces = {"a2": "白兵", "a3": "", "a4": ""}
        targets = {"pieces": pieces, "board": {"turn": "white"}, "points": points}
        task = {"goal": "把第一排第一个小兵往前走两个。"}
        self.assertEqual(desktop_targets.pawn_command(targets, task), "drag 100,700 100,500")
        self.assertEqual(desktop_targets.pawn_command(targets, task), "wait 500")
        with self.assertRaises(computer_agent.TaskBlocked):
            desktop_targets.pawn_command(targets, task)
        pieces.update(a2="", a4="白兵")
        self.assertTrue(desktop_targets.pawn_command(targets, task).startswith("done "))
        self.assertTrue(task["verified"])
        with self.assertRaises(computer_agent.TaskBlocked):
            desktop_targets.pawn_command(targets, {"goal": "把第一排小兵往前移一步。"})

    @patch("computer_agent.model")
    def test_delivery_uses_freefall_field_then_types_only_after_focus(self, model):
        search = dict(view="search", draft="", matches=0, bbox_2d=[500, 700, 820, 900])
        model.return_value = {"content": json.dumps(search)}
        task = dict(goal="发送测试消息", recipient="小林", message="明天见", deliver=True)
        field = dict(n=2, role="AXTextField", x=90, y=40, w=250, h=30)
        event = dict(system="test", jpeg="fixture", frame="abc", focus="text_area",
                     ax=dict(table="abc", frame_seq=0, frame=[1000, 1000], elements=[field], focused=0),
                     context="Frontmost app: 企业微信.", targets={"composer": {"point": "680,900"}})
        self.assertEqual(computer_agent.commands(None, event, task, 3), "click 215,55")
        self.assertEqual(event["delivery_element"], 2)
        event.update(focus="text_field")
        event["ax"]["focused"] = 2
        self.assertEqual(computer_agent.commands(None, event, task, 3), "press cmd+a")
        self.assertEqual(computer_agent.commands(None, event, task, 3), "type 小林")

    @patch("computer_agent.model")
    def test_copied_message_requires_exact_editor_digest_before_submit(self, model):
        body = "第一行\n第二行"
        chat = dict(view="chat", title="小林", matches=1, single_chat=True, draft="", sent=False)
        model.return_value = {"content": json.dumps(chat)}
        task = dict(goal="转发故事", recipient="小林", message=body, deliver=True, paste_result="copy")
        composer = dict(point="650,880", empty="true", focused="true")
        event = dict(system="test", jpeg="x", focus="text_area", targets={"composer": composer},
                     context="Frontmost app: 企业微信.")
        self.assertEqual(computer_agent.commands(None, event, task, 3), "press cmd+v")
        self.assertEqual(computer_agent.grounded_command("press cmd+v", task["screen"], task), "press cmd+v")
        task["composed"] = True
        composer.update(empty="false", digest="different")
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.commands(None, event, task, 3)
        composer["digest"] = computer_agent.hashlib.sha256(body.encode()).hexdigest()
        self.assertEqual(computer_agent.commands(None, event, task, 3), "press return")

    @patch("computer_agent.model")
    def test_current_composer_one_submission_then_verify(self, model):
        self.turn.goal = "发送到当前打开的单聊"
        self.turn.delivery = dict(recipient="@current", current_only=True, message="明天见", deliver=True)
        chat = dict(view="chat", title="林舟", single_chat=True, matches=1, draft="", sent=False)
        replies = [chat, chat, dict(chat, draft="明天见"), dict(chat, sent=True),
                   dict(verified=True, single_chat=True, chat_title="林舟", answer="已发送")]
        model.side_effect = [{"content": json.dumps(r)} for r in replies]
        frames = []
        for i in range(5):
            composer = {"point": "605,920", "focused": str(i > 0).lower(), "empty": str(i != 2).lower()}
            context = "Frontmost app: 企业微信."
            if i == 4:
                context += "\nBefore finishing, look carefully at this new screenshot"
            frames.append(dict(status="decide", frame=f"f{i}", system="test", jpeg="image",
                               context=context, targets={"composer": composer}, focus="text_area" if i else "other"))
            frames[-1]["ax"] = dict(table=f"f{i}", frame_seq=0, frame=[1000, 1000], focused=4 if i else 0,
                                    elements=[dict(n=4, role="AXTextArea", x=390, y=870, w=420, h=100)])
        self.calls.mac.side_effect = frames + [dict(status="finished", answer="已发送")]
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        steps = [c.args[1]["text"] for c in self.calls.mac.call_args_list if c.args[1]["command"] == "step"]
        self.assertEqual(steps[:3], ["click 605,920", "type 明天见", "press return"])
        self.assertEqual([c.args[1].get("element") for c in self.calls.mac.call_args_list[1:4]], [4, 4, None])
        self.assertEqual(steps.count("press return"), 1)
        self.assertEqual(self.turn.status, "finished")

    @patch("computer_agent.model")
    def test_native_empty_composer_corrects_vision_but_preserves_real_drafts(self, model):
        chat = dict(view="chat", title="林舟", single_chat=True, matches=1, draft="输入消息", sent=False)
        model.return_value = {"content": json.dumps(chat)}
        composer = {"point": "630,900", "empty": "true", "focused": "false"}
        event = dict(jpeg="image", system="test", context="Frontmost app: 企业微信.",
                     targets={"composer": composer}, focus="other")
        task = dict(goal="发给当前单聊", recipient="@current", current_only=True, message="明天见", deliver=True)
        self.assertEqual(computer_agent.commands(None, event, task, 3), "click 630,900")
        composer["focused"] = "true"
        event["focus"] = "text_area"
        self.assertEqual(computer_agent.commands(None, event, task, 3), "type 明天见")
        composer["empty"] = "false"
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.commands(None, event, task, 3)

    def test_clear_only_focused_composer_then_read_back(self):
        editor = dict(point="620,910", empty="false", focused="false")
        event = dict(targets={"composer": editor}, focus="other")
        task = {"goal": "把输入框的内容删掉。"}
        self.assertEqual(computer_agent.commands(None, event, task, 3), "click 620,910")
        event["focus"] = "text_area"
        editor["focused"] = "true"
        self.assertEqual(computer_agent.commands(None, event, task, 3), "press cmd+a\npress delete")
        editor["empty"] = "true"
        self.assertTrue(computer_agent.commands(None, event, task, 3).startswith("done "))

    def test_contact_search_rechecks_focus_before_typing(self):
        event = dict(context="Frontmost app: 企业微信.", focus="text_area")
        goal = "在企业微信中搜索联系人小陈"
        self.assertEqual(desktop_targets.correct_contact_focus("type 小陈", goal, event, []), "press cmd+f")
        with self.assertRaises(computer_agent.TaskBlocked):
            desktop_targets.correct_contact_focus("type 小陈", goal, event, ["press cmd+f"])
        event["focus"] = "search"
        self.assertEqual(desktop_targets.correct_contact_focus("type 小陈", goal, event, ["press cmd+f"]), "type 小陈")

    @patch("computer_agent.model")
    def test_warm_and_first_decision_share_the_tool_prefix_and_retry_evicted_image(self, model):
        event = dict(system="OpenDive", jpeg="fixture", context="screen", image_uuid="image-1")
        miss = HTTPError("http://fixture", 400, "Bad Request", {}, BytesIO(b"Cache miss for image at index 0"))
        model.side_effect = [{}, miss, {"tool_calls": [{"function": {
            "name": "computer", "arguments": '{"commands":"click 100,200"}'}}]}]
        computer_agent.warm_image(None, event["system"], event["jpeg"], event["image_uuid"])
        decision = computer_agent.commands(None, event, {"goal": "选择按钮"}, 10)
        self.assertEqual(decision, "click 100,200")
        warm, first, retry = model.call_args_list
        self.assertEqual(warm.kwargs["max_tokens"], 1)
        self.assertEqual(warm.kwargs["tools"], first.kwargs["tools"])
        self.assertEqual(warm.args[1][0], first.args[1][0])
        images = [call.args[1][1]["content"][0] for call in (warm, first, retry)]
        self.assertEqual(images[0]["uuid"], images[1]["uuid"])
        self.assertEqual(images[1]["image_url"]["url"], "")
        self.assertEqual(images[2]["image_url"], images[0]["image_url"])
        self.assertNotIn("uuid", images[2])
        self.assertNotIn("image_uuid", event)

    def route_mail(self, granted, initial_errors=()):
        calls = self.calls
        calls.authorize_callback.return_value = self.call
        calls.event_for_call.return_value = {"title": "来电测试"}
        calls.browsing = desktop_loop.BrowseTurns()
        calls.db.return_value.execute.return_value.fetchone.return_value = None
        calls.mac.side_effect = [
            *initial_errors,
            {"sources": [], "window_revision": "scope", "computer_control": granted},
            {"status": "review"}, {"status": "stopped", "answer": "已取消任务。"},
        ]
        handler = Mock()
        handler.server.calls = calls
        handler.path = "/v1/chat/completions"
        content = json.dumps({"stream": True, "turn_id": 7, "messages": [
            {"role": "user", "content": "帮我打开我的 Outlook。"},
            {"role": "assistant", "content": "好，我来操作。"},
            {"role": "user", "content": "我需要你给测试联系人发送一封邮件，说周五见。"},
        ]}).encode()
        handler.headers = {"Content-Length": str(len(content)), "Authorization": "Bearer fixture"}
        handler.rfile = BytesIO(content)
        handler.wfile = BytesIO()
        handler.voice_delta.side_effect = lambda **kw: callback.Handler.voice_delta(handler, **kw)
        goal = "使用 Outlook 给测试联系人发邮件，说周五见"
        with patch("review_tool.model", return_value={"content": json.dumps({"action": "computer", "goal": goal})}) as model:
            callback.Handler.do_POST(handler)
            model.assert_called_once()
            payload = json.loads(model.call_args.args[1][-1]["content"])
            self.assertIn("Outlook", payload["history"][0]["content"])
            self.assertEqual(payload["memory"]["incoming_call_event"]["title"], "来电测试")
            self.assertEqual(payload["tools"]["computer"], granted)
        return "".join(json.loads(line[6:])["choices"][0]["delta"].get("content", "")
                       for line in handler.wfile.getvalue().splitlines() if line.startswith(b"data: {"))

    @patch("computer_agent.time.sleep")
    def test_outlook_follow_up_only_prompts_after_mac_receipt(self, sleep):
        spoken = self.route_mail(True)
        self.assertEqual(spoken.count("请在手机上确认"), 1)
        self.assertIn("已取消", spoken)
        requests = [entry.args for entry in self.calls.mac.call_args_list]
        self.assertEqual([path for path, _ in requests], ["/context", "/desktop/computer", "/desktop/computer"])
        self.assertEqual(requests[1][1]["command"], "start")
        self.assertEqual(requests[1][1]["text"], "任务：使用 Outlook 给测试联系人发邮件，说周五见\n本轮原话：我需要你给测试联系人发送一封邮件，说周五见。")
        self.assertEqual(requests[2][1]["command"], "poll")

    def test_expired_grant_cannot_announce_confirmation(self):
        spoken = self.route_mail(False)
        self.assertIn("允许跨应用操作", spoken)
        self.assertNotIn("请在手机上确认", spoken)
        self.calls.mac.assert_called_once()

    def test_screen_sharing_skips_memory_until_share_ends(self):
        handler = Mock(path="/context")
        handler.server.authorization = b"Bearer fixture"
        handler.server.archive.context.return_value = {"sources": [], "user_profile": "fixture"}

        def request(question):
            raw = json.dumps({"id": self.call, "queries": [question], "window_status": True}).encode()
            handler.headers = {"Authorization": "Bearer fixture", "Content-Length": str(len(raw))}
            handler.rfile = BytesIO(raw)
            mac_bridge.Handler.do_POST(handler)
            self.assertEqual(handler.send.call_args.args[0], 200)
            return handler.send.call_args.args[1]

        def sharing(data, call, scope):
            scope.update(computer_control=True, live_steering=True)
            return "shared", "revision"

        with patch("mac_bridge.window_access", side_effect=sharing):
            for question in ("打开浏览器", "我喜欢什么？"):
                reply = request(question)
                self.assertEqual(reply["window_revision"], "revision")
                self.assertTrue(reply["computer_control"])
                self.assertEqual(reply["sources"], [])
        with patch("mac_bridge.window_access", return_value=("shared", "read-only")):
            self.assertNotIn("user_profile", request("我喜欢什么？"))
        handler.server.archive.context.assert_not_called()
        with patch("mac_bridge.window_access", return_value=("private", None)):
            self.assertEqual(request("我喜欢什么？")["user_profile"], "fixture")
        handler.server.archive.context.assert_called_once_with(self.call, ["我喜欢什么？"])

    def test_context_timeout_retries_only_the_read(self):
        spoken = self.route_mail(False, [TimeoutError()])
        self.assertIn("允许跨应用操作", spoken)
        first, second = self.calls.mac.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(first.args[0], "/context")

    def test_prompt_echo_and_progress_do_not_supersede_recovering_task(self):
        self.calls.browsing = desktop_loop.BrowseTurns()
        turn, _ = self.calls.browsing.enter(self.call, "original")
        turn.status = "reconnecting"
        turn.goal = "打开 Outlook"
        turn.review_spoken_at = time.monotonic()
        self.calls.authorize_callback.return_value = self.call
        for text, expected in [("请在手机上。", ""), ("请在手机上。 打开了吗？", "重新连接")]:
            handler = Mock()
            handler.server.calls = self.calls
            handler.path = "/v1/chat/completions"
            content = json.dumps({"stream": True, "messages": [{"role": "user", "content": text}]}).encode()
            handler.headers = {"Content-Length": str(len(content)), "Authorization": "Bearer fixture"}
            handler.rfile = BytesIO(content)
            callback.Handler.do_POST(handler)
            self.assertIn(expected, handler.voice_delta.call_args.kwargs["text"])
            self.assertFalse(turn.cancelled.is_set())
        self.calls.mac.assert_not_called()

    @patch("computer_agent.time.sleep")
    @patch("computer_agent.commands", return_value="open Microsoft Outlook")
    def test_lost_poll_and_step_receipts_resume_same_task_once(self, decide, sleep):
        self.calls.mac.side_effect = [{"status": "review"}, TimeoutError(), {"status": "review"},
                                      {"status": "decide", "frame": "frame1"}, ConnectionResetError(),
                                      {"status": "finished", "answer": "已打开"}]
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual(spoken, [computer_agent.REVIEW_PROMPT, "好，我来操作。", "已打开"])
        requests = [c.args[1] for c in self.calls.mac.call_args_list]
        self.assertEqual([r["command"] for r in requests], ["start", "poll", "poll", "poll", "step", "poll"])
        self.assertEqual({r["goal"] for r in requests}, {self.turn.operation})
        self.assertNotIn("text", requests[-1])
        decide.assert_called_once()

    @patch("computer_agent.commands", return_value="press return")
    def test_uncertain_step_cannot_reuse_old_frame(self, decide):
        frame = {"status": "decide", "frame": "frame1"}
        self.calls.mac.side_effect = [frame, TimeoutError(), frame, {"status": "cancelled"}]
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list],
                         ["start", "step", "poll", "interrupt"])
        decide.assert_called_once()

    def test_outage_is_bounded_and_does_not_replay_start(self):
        self.calls.mac.side_effect = TimeoutError()
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertIn("连接中断", spoken[-1])
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list],
                         ["start", "poll", "interrupt"])

    @patch("mac_bridge.window_request")
    @patch("mac_bridge.window_access")
    def test_browse_grant_cannot_execute_computer_steps(self, access, request):
        access.return_value = ("shared", self.turn.revision)
        body = dict(goal=self.turn.operation, revision=self.turn.revision, command="start", text="任务")
        self.assertEqual(mac_bridge.computer_step(None, self.call, body), {"status": "private"})
        request.assert_not_called()

    @patch("computer_agent.model")
    def test_only_computer_tool_calls_and_no_shell_syntax(self, model):
        event = dict(jpeg="fixture", context="screen", system="OpenDive")
        model.return_value = {"content": "open Calculator"}
        with self.assertRaises(ValueError):
            computer_agent.commands(None, event, {}, 2)
        model.return_value = {"tool_calls": [{"function": {"name": "computer",
                               "arguments": json.dumps({"commands": 'open -a "Calculator"'})}}]}
        self.assertEqual(computer_agent.commands(None, event, {}, 2), "open Calculator")
        for commands in [["open Calculator"], '["open Calculator"]']:
            model.return_value["tool_calls"][0]["function"]["arguments"] = json.dumps({"commands": commands})
            self.assertEqual(computer_agent.commands(None, event, {}, 2), "open Calculator")

    @patch("computer_agent.time.sleep")
    @patch("computer_agent.commands", return_value="click 510,510")
    def test_wait_for_phone_without_replaying(self, decide, sleep):
        self.calls.mac.side_effect = [{"status": "review"}, {"status": "review"},
                                      {"status": "decide", "frame": "f1"}, {"status": "decide", "frame": "f2"},
                                      {"status": "finished", "answer": "已核实"}]
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual(spoken, ["请在手机上确认一下任务。", "好，我来操作。", "已核实"])
        payloads = [c.args[1] for c in self.calls.mac.call_args_list]
        self.assertEqual([p["command"] for p in payloads], ["start", "poll", "poll", "step", "step"])
        self.assertEqual(payloads[0]["text"], "打开计算器")
        self.assertEqual([p["frame"] for p in payloads[3:]], ["f1", "f2"])
        self.assertNotIn("click", str(self.calls.journal.return_value.mock_calls))

    @patch("computer_agent.commands", return_value="open Calculator")
    def test_direct_share_executes_first_frame_without_task_review(self, decide):
        self.calls.mac.side_effect = [{"status": "decide", "frame": "f1"},
                                      {"status": "finished", "answer": "已打开计算器"}]
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual(spoken, ["好，我来操作。", "已打开计算器"])
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list], ["start", "step"])
        self.assertEqual(self.calls.mac.call_args.args[1]["frame"], "f1")
        decide.assert_called_once()

    def test_browser_replacement_overwrites_without_submitting_or_running_extra_lines(self):
        def parse(text, app):
            tool = {"function": {"name": "computer", "arguments": {"commands": text}}}
            return computer_agent.parse_commands({"tool_calls": [tool]}, "Frontmost app: " + app + ".")
        self.assertEqual(parse("replace Meta 最新新闻", "Google Chrome"), "press cmd+a\ntype Meta 最新新闻")
        for text, app in [("replace Meta", "Notes"), ("replace Meta\npress return", "Safari"),
                          ("replace Meta\\npress return", "Google Chrome")]:
            with self.assertRaises(ValueError):
                parse(text, app)

    @patch("computer_agent.model")
    def test_rejected_scroll_is_redecided_and_only_consumes_one_step(self, model):
        self.turn.scroll_count, self.turn.scroll_direction = 1, "down"
        def command(point):
            return {"tool_calls": [{"function": {"name": "computer",
                    "arguments": {"commands": f"scroll {point} down 4"}}}]}
        model.side_effect = [command("170,290"), command("520,610"), {"content": '{"verified":true,"answer":"已移动"}'}]
        frames = [dict(status="decide", jpeg=f"image{i}", frame=f"frame{i}", context="page", system="test")
                  for i in range(4)]
        frames[1]["rejected_before_execution"] = True
        frames[3]["context"] = "Before finishing, look carefully at this new screenshot"
        self.calls.mac.side_effect = frames + [dict(status="finished", answer="已移动")]
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        steps = [c.args[1] for c in self.calls.mac.call_args_list if c.args[1]["command"] == "step"]
        self.assertEqual([(s["frame"], s["text"]) for s in steps[:2]],
                         [("frame0", "scroll 170,290 down 4"), ("frame1", "scroll 520,610 down 4")])
        self.assertTrue(all(s["text"].startswith("done ") for s in steps[2:]))

    @patch("computer_agent.model")
    def test_spoken_correction_is_bound_to_the_same_row_and_cannot_select_a_document(self, model):
        def photo(color):
            buf = BytesIO()
            Image.new("RGB", (800, 600), color).save(buf, "JPEG")
            return base64.b64encode(buf.getvalue()).decode()
        model.return_value = {"content": '{"section":"","kind":"contact","name":"林舟"}'}
        self.turn.delivery = dict(recipient="林舟", message="测试", deliver=True)
        def verify(color="white"):
            computer_agent.verify_contact_row(None, photo(color), "click 200,320", "林舟", 3, self.turn)
        with self.assertRaisesRegex(computer_agent.TaskBlocked, "分组"):
            verify()
        self.turn.confirmed_contact = self.turn.pending_contact
        verify()
        with self.assertRaisesRegex(computer_agent.TaskBlocked, "变化"):
            verify("black")
        model.return_value = {"content": '{"section":"文档","kind":"contact","name":"林舟"}'}
        with self.assertRaisesRegex(computer_agent.TaskBlocked, "单人联系人"):
            verify()

    @patch("computer_agent.commands", return_value="click 180,157")
    def test_repeated_click_stops_before_third_attempt(self, decide):
        self.calls.mac.side_effect = [{"status": "decide", "frame": str(i)} for i in range(3)] + [
            {"status": "cancelled"}]
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertIn("重复", spoken[-1])
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list],
                         ["start", "step", "step", "interrupt"])

    @patch("computer_agent.model")
    def test_contact_click_uses_current_box_and_blocks_ambiguous_results(self, model):
        task = dict(recipient="林舟", message="周五见", deliver=True)
        screen = dict(view="results", matches=1, bbox_2d=[115, 200, 251, 250])
        self.assertEqual(computer_agent.grounded_command("click 180,157", screen, task), "click 183,225")
        for invalid in [dict(matches=2), dict(view="missing"), dict(view="chat", title="其他人"),
                        dict(view="chat", title="林舟", draft="其他草稿", sent=False),
                        dict(view="chat", title="林舟", draft="", sent=True)]:
            model.return_value = {"content": json.dumps(dict(screen, **invalid))}
            with self.assertRaises(computer_agent.TaskBlocked):
                computer_agent.message_screen(None, {}, task, 1)
        for box in ([], [10, 10, 0, 0], [0, 0, 1001, 1001]):
            with self.assertRaises(computer_agent.TaskBlocked):
                computer_agent.grounded_command("click 180,157", dict(screen, bbox_2d=box), task)

    def test_contact_search_fallback_only_fires_once_and_keeps_exact_name(self):
        screen = dict(view="search", bbox_2d=[])
        task = dict(recipient="林舟", search_shortcut=True)
        self.assertEqual(computer_agent.grounded_command("click 128,99", screen, task), "press cmd+f")
        focused = dict(screen, bbox_2d=[100, 80, 220, 120])
        self.assertEqual(computer_agent.grounded_command("click 120,95\ntype 林舟", focused, task), "click 160,100")
        self.assertEqual(computer_agent.grounded_command("hotkey Command+F", screen, task), "press cmd+f")
        self.assertEqual(computer_agent.grounded_command('type "林舟"', screen, task), "type 林舟")
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.grounded_command('type "林洲"', screen, task)
        for change in (dict(search_shortcut=False), dict(search_attempted=True)):
            with self.assertRaises(computer_agent.TaskBlocked):
                computer_agent.grounded_command("click 128,99", screen, dict(task, **change))

    def test_account_suffix_may_be_displayed_but_never_substitutes_for_a_name(self):
        self.assertTrue(computer_agent.matches_contact("林舟 (LinZhou)", "林舟"))
        self.assertTrue(computer_agent.matches_contact("林舟（LinZhou）", "林舟 (LinZhou)"))
        for title in ("林洲 (LinZhou)", "林舟 (8)", "林舟（群聊）", "林舟工作群", "林舟 (Another)"):
            self.assertFalse(computer_agent.matches_contact(title, "林舟 (LinZhou)"))
        self.assertFalse(computer_agent.matches_contact("林舟 (8)", "林舟"))
        self.assertFalse(computer_agent.matches_contact("林洲 (LinZhou)", "林舟"))

    @patch("computer_agent.model")
    def test_current_chat_requires_single_recipient_and_stays_bound(self, model):
        task = dict(recipient="@current", current_only=True, message="周五见", deliver=True)
        chat = dict(view="chat", title="林舟 (LinZhou)", matches=1, draft="", sent=False, single_chat=True)
        model.return_value = {"content": json.dumps(chat)}
        computer_agent.message_screen(None, {}, task, 2, "企业微信")
        self.assertEqual(task["recipient"], chat["title"])
        for change in (dict(single_chat=False), dict(view="search"), dict(title="林舟 (Another)"),
                       dict(title="林洲 (LinZhou)")):
            model.return_value = {"content": json.dumps(dict(chat, **change))}
            with self.assertRaises(computer_agent.TaskBlocked):
                computer_agent.message_screen(None, {}, task, 2, "企业微信")
        with self.assertRaises(computer_agent.TaskBlocked):
            computer_agent.message_screen(None, {}, task, 2, "微信")

    @patch("computer_agent.model")
    def test_contact_row_verifier_reads_the_actual_click_without_name_hint(self, model):
        image = BytesIO()
        Image.new("RGB", (900, 600), "white").save(image, format="JPEG")
        jpeg = base64.b64encode(image.getvalue()).decode()
        contact = dict(section="联系人", kind="contact", name="林舟")
        for change in (dict(section="文档"), dict(kind="document"), dict(name="林洲"), dict(section="")):
            model.return_value = {"content": json.dumps(dict(contact, **change))}
            with self.assertRaises(computer_agent.TaskBlocked):
                computer_agent.verify_contact_row(None, jpeg, "click 320,450", "林舟", 4)
        model.return_value = {"content": json.dumps(contact)}
        computer_agent.verify_contact_row(None, jpeg, "click 320,450", "林舟", 4)
        messages = model.call_args.args[1]
        self.assertNotIn("林舟", str(messages))
        marked = messages[1]["content"][0]["image_url"]["url"].split(",", 1)[1]
        self.assertNotEqual(marked, jpeg)

    @patch("computer_agent.model")
    def test_selection_never_reopens_search_or_types_into_a_document(self, model):
        task = dict(recipient="林舟", message="周五见", deliver=True, selected=True)
        event = dict(jpeg="fixture", context="Frontmost app: 企业微信.", system="OpenDive")
        model.return_value = {"content": '{"view":"search","matches":0,"bbox_2d":[10,20,40,50]}'}
        self.assertEqual(computer_agent.commands(None, event, task, 5), "wait 650")
        model.return_value = {"content": '{"view":"other","matches":0}'}
        with self.assertRaisesRegex(computer_agent.TaskBlocked, "目标单聊"):
            computer_agent.commands(None, event, task, 5)
        self.assertTrue(all("tools" not in call.kwargs for call in model.call_args_list))

    @patch("computer_agent.model")
    def test_scroll_count_limits_motion_before_two_frame_verification(self, model):
        self.turn.scroll_direction = "down"
        self.turn.scroll_count = 3
        model.side_effect = [
            {"tool_calls": [{"function": {"name": "computer", "arguments": {"commands": "scroll 500,500 down 5"}}}]}
        ] * 3 + [{"content": '{"verified":true,"answer":"页面已下移。"}'}]
        frames = [dict(status="decide", jpeg=f"image{i}", frame=f"frame{i}", context="page", system="test")
                  for i in range(5)]
        frames[-1]["context"] = "Before finishing, look carefully at this new screenshot"
        self.calls.mac.side_effect = frames + [dict(status="finished", answer="页面已下移。")]
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        steps = [c.args[1]["text"] for c in self.calls.mac.call_args_list if c.args[1]["command"] == "step"]
        self.assertEqual(steps[:3], ["scroll 500,500 down 5"] * 3)
        self.assertTrue(all(step.startswith("done ") for step in steps[3:]))
        self.assertEqual(model.call_count, 4)
        self.assertIn("image0", str(model.call_args.args[1]))
        self.assertIn("image4", str(model.call_args.args[1]))

    @patch("computer_agent.model")
    def test_navigation_relocation_requires_unique_navigation_evidence(self, model):
        event = {"jpeg": "fixture"}
        model.return_value = {"content": '{"navigation":false,"bbox_2d":[20,80,60,120]}'}
        self.assertIsNone(computer_agent.locate_navigation(None, event, "切换视图", 2))
        model.return_value = {"content": '{"navigation":true,"bbox_2d":[20,80,60,120]}'}
        self.assertEqual(computer_agent.locate_navigation(None, event, "切换视图", 2), "click 40,100")

    @patch("computer_agent.model")
    def test_draft_is_not_authority_to_send_and_submitted_task_only_verifies(self, model):
        task = dict(recipient="林舟", message="周五见", deliver=False, composed=True)
        screen = dict(view="chat", title="林舟", matches=1, draft="周五见", sent=False)
        for command in ["press return", "click 930,940", "type 周五见\npress return"]:
            with self.assertRaises(computer_agent.TaskBlocked):
                computer_agent.grounded_command(command, screen, task)
        task["deliver"] = True
        self.assertEqual(computer_agent.grounded_command("press return", screen, task), "press return")
        model.return_value = {"content": json.dumps(screen)}
        event = dict(context="✓ press return", jpeg="fixture", system="OpenDive")
        self.assertTrue(computer_agent.commands(None, event, task, 3).startswith("done "))
        model.assert_called_once()
        self.assertNotIn("tools", model.call_args.kwargs)

    @patch("computer_agent.time.sleep")
    @patch("computer_agent.commands")
    def test_corrected_task_is_shown_before_decision_and_decline_stops_it(self, decide, sleep):
        self.turn.goal = "只保存草稿"
        self.calls.mac.side_effect = [{"status": "review"}, {"status": "stopped", "answer": "已取消这个任务。"}]
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual(spoken, ["请在手机上确认一下任务。", "已取消这个任务。"])
        self.assertEqual(self.calls.mac.call_args_list[0].args[1]["text"], "只保存草稿")
        decide.assert_not_called()

    @patch("computer_agent.model")
    def test_verification_cannot_replay_actions(self, model):
        event = dict(jpeg="fixture", context="Before finishing, look carefully at this new screenshot", system="test")
        model.return_value = {"content": json.dumps({"verified": True, "answer": "已打开\nopen Calculator"})}
        answer = computer_agent.commands(None, event, {}, 2)
        self.assertEqual(answer, "done 已打开 open Calculator")
        self.assertNotIn("tools", model.call_args.kwargs)
        model.return_value = {"content": '{"verified":false}'}
        self.assertIn("没有足够依据", computer_agent.commands(None, event, {}, 2))

    def test_disconnected_stream_cancels_task(self):
        self.calls.mac.return_value = {"status": "working"}
        stream = computer_agent.run(self.calls, None, self.call, self.turn, {}, "start")
        next(stream)
        stream.close()
        path, body = self.calls.mac.call_args.args
        self.assertEqual((path, body["command"]), ("/desktop/computer", "cancel"))

    @patch("computer_agent.model")
    def test_browser_task_uses_latest_frame_and_read_only_verification(self, model):
        task = {"goal": "在 Safari 搜索今天的新闻"}
        event = {"jpeg": "frame1", "context": "Frontmost app: Safari浏览器.", "system": "OpenDive"}
        model.return_value = {"tool_calls": [{"function": {"name": "computer",
                              "arguments": json.dumps({"commands": "wait 800"})}}]}
        self.assertEqual(computer_agent.commands(None, event, task, 2), "wait 800")
        self.assertFalse(model.call_args.kwargs["parallel_tool_calls"])
        self.assertIn("frame1", str(model.call_args.args[1]))
        event.update(jpeg="frame2", context="Before finishing, look carefully at this new screenshot")
        model.return_value = {"content": '{"verified":false,"state":"loading"}'}
        self.assertIn("加载", computer_agent.commands(None, event, task, 2))
        self.assertNotIn("tools", model.call_args.kwargs)
        self.assertIn("frame2", str(model.call_args.args[1]))
        model.return_value = {"content": '{"verified":true,"answer":"已显示新闻结果。"}'}
        self.assertEqual(computer_agent.commands(None, event, task, 2), "done 已显示新闻结果。")

    @patch("computer_agent.model")
    def test_broken_response_envelope_can_retry_before_any_dispatch(self, model):
        broken = json.JSONDecodeError("invalid envelope", "", 0)
        tool = {"function": {"name": "computer", "arguments": {"commands": "press cmd+t"}}}
        model.side_effect = [broken, {"tool_calls": [tool]}]
        event = dict(jpeg="fixture", context="screen", system="OpenDive")
        self.assertEqual(computer_agent.commands(None, event, {}, 5), "press cmd+t")
        self.assertEqual(model.call_count, 2)

    @patch("computer_agent.model")
    def test_malformed_calls_retry_same_frame_once_before_any_execution(self, model):
        tool = {"function": {"name": "computer", "arguments": {"commands": "press cmd+n"}}}
        model.side_effect = [{"tool_calls": [tool, tool]}, {"tool_calls": [tool]}]
        event = dict(jpeg="fixture", context="screen", system="OpenDive")
        self.assertEqual(computer_agent.commands(None, event, {}, 5), "press cmd+n")
        self.assertEqual(model.call_count, 2)
        self.assertFalse(model.call_args.kwargs["parallel_tool_calls"])

    @patch("computer_agent.commands", side_effect=ValueError("bad tool response"))
    def test_failed_model_turn_interrupts_only_current_task(self, decide):
        self.calls.mac.return_value = {"status": "decide", "frame": "fixture"}
        spoken = list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertIn("没能核实", spoken[-1])
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list], ["start", "interrupt"])

    @patch("computer_agent.commands")
    def test_superseded_model_reply_cannot_execute(self, decide):
        def interrupt(*args):
            desktop_loop.cancel(self.calls, self.call, self.turn)
            return "type stale"
        decide.side_effect = interrupt
        self.calls.mac.return_value = {"status": "decide", "frame": "f1"}
        list(computer_agent.run(self.calls, None, self.call, self.turn, {}, "start"))
        self.assertEqual([c.args[1]["command"] for c in self.calls.mac.call_args_list], ["start", "interrupt"])
