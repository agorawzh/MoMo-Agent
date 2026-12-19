import unittest

import freefall


class ElementBindingTests(unittest.TestCase):
    @staticmethod
    def element(number, role, x, y, width, height, **extra):
        return dict(n=number, role=role, x=x, y=y, w=width, h=height, **extra)

    def event(self, elements, *, focused=0, table="frame-1", frame="frame-1",
              truncated=False, size=(1000, 1000)):
        ax = dict(
            table=table,
            frame_seq=0,
            frame=list(size),
            elements=elements,
            truncated=truncated,
            focused=focused,
        )
        return dict(frame=frame, ax=ax, focus="other")

    def test_explicit_click_and_type_validate_the_current_table(self):
        event = self.event([
            self.element(1, "AXButton", 100, 100, 120, 40, title="Save"),
            self.element(2, "AXTextArea", 100, 300, 600, 200),
        ], focused=2)

        self.assertEqual(freefall.bind_action("click 150,120", event, 1), 1)
        self.assertEqual(freefall.bind_action("type hello", event, 2), 2)

        with self.assertRaises(ValueError):
            freefall.bind_action("click 50,50", event, 1)
        with self.assertRaises(ValueError):
            freefall.bind_action("type hello", event, 1)
        with self.assertRaises(ValueError):
            freefall.bind_action("type hello", event, 99)

    def test_explicit_element_rejects_disabled_controls_and_other_actions(self):
        event = self.event([
            self.element(1, "AXButton", 100, 100, 120, 40, enabled=False),
            self.element(2, "AXTextArea", 100, 300, 600, 200),
        ], focused=2)

        for text in ("press return", "scroll 200,200 down", "focus 200,200"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                freefall.bind_action(text, event, 1)
        with self.assertRaises(ValueError):
            freefall.bind_action("click 150,120", event, 1)

    def test_plain_click_binds_only_one_enabled_supported_control(self):
        for role in ("AXButton", "AXCheckBox", "AXLink"):
            with self.subTest(role=role):
                event = self.event([
                    self.element(1, role, 100, 100, 120, 40, title="Target"),
                    self.element(2, "AXTextArea", 100, 300, 600, 200),
                ])
                self.assertEqual(freefall.bind_action("click 150,120", event), 1)

        overlapping = self.event([
            self.element(1, "AXButton", 100, 100, 120, 40),
            self.element(2, "AXLink", 120, 110, 120, 40),
        ])
        self.assertIsNone(freefall.bind_action("click 150,120", overlapping))

        disabled = self.event([self.element(1, "AXButton", 100, 100, 120, 40, enabled=False)])
        self.assertIsNone(freefall.bind_action("click 150,120", disabled))

    def test_plain_type_binds_only_the_focused_enabled_text_control(self):
        for role in ("AXTextField", "AXTextArea"):
            with self.subTest(role=role):
                event = self.event([
                    self.element(1, "AXButton", 100, 100, 120, 40),
                    self.element(2, role, 100, 300, 600, 200),
                ], focused=2)
                self.assertEqual(freefall.bind_action("type hello", event), 2)

        disabled = self.event([
            self.element(1, "AXTextField", 100, 300, 600, 40, enabled=False),
        ], focused=1)
        self.assertIsNone(freefall.bind_action("type hello", disabled))

        button = self.event([self.element(1, "AXButton", 100, 100, 120, 40)], focused=1)
        self.assertIsNone(freefall.bind_action("type hello", button))

    def test_plain_actions_do_not_bind_without_a_safe_match(self):
        event = self.event([
            self.element(1, "AXButton", 100, 100, 120, 40),
            self.element(2, "AXTextArea", 100, 300, 600, 200),
        ])
        for text in (
            "click 150,350",
            "scroll 500,500 down",
            "press cmd+f",
            "type first line\ntype second line",
        ):
            with self.subTest(text=text):
                self.assertIsNone(freefall.bind_action(text, event))

        self.assertIsNone(freefall.bind_action("click 150,120", dict(frame="frame-1")))
        truncated = self.event([self.element(1, "AXButton", 100, 100, 120, 40)], truncated=True)
        self.assertIsNone(freefall.bind_action("click 150,120", truncated))

    def test_stale_tables_reject_type_and_click(self):
        event = self.event([
            self.element(1, "AXButton", 100, 100, 120, 40),
            self.element(2, "AXTextArea", 100, 300, 600, 200),
        ], focused=2, table="old", frame="new")
        for text in ("click 150,120", "type hello"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                freefall.bind_action(text, event)
            with self.subTest(text=text, explicit=True), self.assertRaises(ValueError):
                freefall.bind_action(text, event, 1 if text.startswith("click") else 2)

    def test_unique_editor_requires_one_usable_text_area_without_overlays(self):
        event = self.event([
            self.element(1, "AXButton", 100, 100, 120, 40),
            self.element(2, "AXTextArea", 100, 300, 600, 200),
            self.element(3, "AXSearchField", 100, 550, 300, 40),
        ])
        self.assertEqual(freefall.unique_editor(event), 2)

        two_editors = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200),
            self.element(2, "AXTextArea", 100, 550, 600, 200),
        ])
        self.assertIsNone(freefall.unique_editor(two_editors))

        only_search = self.event([self.element(1, "AXSearchField", 100, 300, 600, 40)])
        self.assertIsNone(freefall.unique_editor(only_search))

        disabled = self.event([self.element(1, "AXTextArea", 100, 300, 600, 200, enabled=False)])
        self.assertIsNone(freefall.unique_editor(disabled))

        overlay = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200),
            self.element(2, "AXButton", 100, 100, 120, 40, layer="dialog"),
        ])
        self.assertIsNone(freefall.unique_editor(overlay))

        truncated = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200),
        ], truncated=True)
        self.assertIsNone(freefall.unique_editor(truncated))
        self.assertIsNone(freefall.unique_editor(dict(frame="frame-1")))


if __name__ == "__main__":
    unittest.main()
