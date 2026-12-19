import unittest
from unittest.mock import Mock, patch

import computer_agent
import desktop_loop
import freefall


class FreefallTests(unittest.TestCase):
    def setUp(self):
        self.items = [
            dict(n=1, role="AXSearchField", placeholder="搜索", x=100, y=90, w=200, h=40),
            dict(n=2, role="AXRow", title="李毅", x=100, y=260, w=100, h=20),
            dict(n=3, role="AXRow", title="吕毅", x=100, y=210, w=100, h=20),
        ]
        self.table = dict(table="token", frame_seq=0, frame=[1000, 1000], elements=self.items)
        self.event = dict(frame="token", ax=self.table, focus="other", context="Frontmost app: 企业微信.")
        self.choose = Mock(return_value=None)

    def test_at_number_is_a_checked_control_not_a_coordinate_or_literal(self):
        for verb in ("click", "press", "focus"):
            self.assertEqual(freefall.resolve(f"{verb} @1", self.event, self.choose), ("click 200,110", 1))
        with self.assertRaises(ValueError):
            freefall.resolve("click @64", self.event, self.choose)
        self.assertEqual(freefall.resolve("type @16", self.event, self.choose), ("type @16", None))
        self.assertEqual(freefall.resolve("click 16,27", self.event, self.choose), ("click 16,27", None))
        self.assertEqual(freefall.resolve("click @537,188", self.event, self.choose), ("click 537,188", None))
        self.assertEqual(freefall.resolve('click @1 "搜索"', self.event, self.choose), ("click 200,110", 1))
        with self.assertRaises(freefall.IncompleteTarget):
            freefall.resolve('click @1 "其他"', self.event, self.choose)

    def test_chinese_exact_names_and_ordinals_in_reading_order(self):
        for target, expected in [("搜索框", 1), ("吕毅", 3), ("第二个联系人", 2), ("最后一个联系人", 2)]:
            _, number = freefall.resolve(f'click @"{target}"', self.event, self.choose)
            self.assertEqual(number, expected)
        self.choose.assert_not_called()
        self.items.append(dict(self.items[2], n=4))
        with self.assertRaises(ValueError):
            freefall.resolve('click @"吕毅"', self.event, self.choose)
        self.choose.assert_not_called()

    def test_incomplete_table_never_decides_ordinals_or_unique_fields(self):
        self.table["truncated"] = True
        for line in ('click @"第二个联系人"', 'focus @"搜索框"'):
            with self.assertRaises(ValueError):
                freefall.resolve(line, self.event, self.choose)
        locate = Mock(return_value="click 112,195")
        self.assertEqual(freefall.resolve('click @"最后一个联系人"', self.event, self.choose, locate),
                         ("click 112,195", None))
        self.table["fields_complete"] = True
        self.assertEqual(freefall.resolve('focus @"搜索框"', self.event, self.choose), ("click 200,110", 1))
        self.choose.assert_not_called()

    def test_truncated_view_preserves_explicit_identity_but_never_infers_a_button(self):
        self.table.update(truncated=True, fields_complete=False)
        self.items.append(dict(n=4, role="AXButton", title="展开", x=450, y=450, w=100, h=100))
        line, number = freefall.resolve("press #4", self.event, self.choose)
        self.assertIsNone(freefall.bind_action(line, self.event))
        self.assertEqual(freefall.bind_action(line, self.event, number), 4)
        with self.assertRaises(ValueError):
            freefall.bind_action("click 900,900", self.event, number)

    def test_secure_disabled_mismatched_and_stale_references(self):
        self.items[0].update(value="private text")
        self.items[1].update(role="AXSecureTextField")
        self.items[2].update(enabled=False)
        self.assertNotIn("private text", str(freefall.current_table(self.event).lines()))
        for line in ("press #2", "click #3", "click #4", "focus #1\npress return"):
            with self.assertRaises(ValueError):
                freefall.resolve(line, self.event, self.choose)
        self.table["table"] = "expired"
        with self.assertRaises(ValueError):
            freefall.resolve("press #1", self.event, self.choose)

    def test_type_requires_same_focused_field(self):
        resolve = lambda: freefall.resolve('type #1 "输入示例"', self.event, self.choose)
        self.assertEqual(resolve(), ("click 200,110", 1))
        self.table["focused"] = 1
        self.assertEqual(resolve(), ("type 输入示例", 1))
        with self.assertRaises(ValueError):
            freefall.resolve('type #1 "hello\\npress return"', self.event, self.choose)
        self.choose.return_value = 1
        self.assertEqual(freefall.resolve('focus @"检索入口"', self.event, self.choose), ("click 200,110", 1))

    def test_unnamed_wecom_field_requires_unique_sidebar_and_composer(self):
        self.items[0] = dict(n=1, role="AXTextField", x=91, y=41, w=253, h=32)
        self.assertIsNone(freefall.search_field(self.event))
        self.event["targets"] = {"composer": {"point": "680,910"}}
        self.assertEqual(freefall.search_field(self.event), 1)
        self.items.append(dict(self.items[0], n=5))
        self.assertIsNone(freefall.search_field(self.event))

    def test_only_matching_frame_can_issue_bound_action(self):
        turn = desktop_loop.Turn("op", goal="在企业微信中搜索联系人小陈", revision="scope", live=True)
        turn.ready.set()
        calls = Mock()
        calls.mac.side_effect = [dict(self.event, status="decide", jpeg="a"), dict(status="finished")]
        list(computer_agent.run(calls, None, "call", turn, {}, "start"))
        step = calls.mac.call_args_list[1].args[1]
        self.assertEqual((step["text"], step["frame"], step["element"]), ("click 200,110", "token", 1))

    @patch("computer_agent.commands", return_value="click 100,200")
    def test_repeated_click_requires_progress(self, decide):
        for rect, expected in [([], 2), ([10, 20, 3, 4], 2), ([0, 0, 600, 400], 3)]:
            turn = desktop_loop.Turn("op", goal="翻页", revision="scope", live=True)
            turn.ready.set()
            calls = Mock()
            calls.mac.side_effect = [dict(status="decide", frame=str(i), previous_frame=str(i-1),
                                          changed_rect=rect, context="screen", jpeg=str(i), focus="other")
                                     for i in range(3)] + [dict(status="finished")]
            list(computer_agent.run(calls, None, "call", turn, {}, "start"))
            self.assertEqual(sum(c.args[1]["command"] == "step" for c in calls.mac.call_args_list), expected)
