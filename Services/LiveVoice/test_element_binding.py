import unittest

import freefall


_MISSING = object()


class ElementBindingTests(unittest.TestCase):
    def test_large_table_handles_unrelated_and_overlapping_overlays(self):
        field = self.element(150, "AXTextField", 200, 100, 300, 36, title="Title")
        menu = self.element(1, "AXMenuItem", 600, 0, 100, 28, layer="menu")
        event = self.event([field, menu], focused=150, focus_kind="text_field")
        self.assertEqual(freefall.named_field(event, "Title"), 150)
        self.assertEqual(freefall.bind_action("type abc", event), 150)
        menu.update(x=220, y=101)
        self.assertIsNone(freefall.named_field(event, "Title"))
        menu.update(x=600, layer="dialog")
        self.assertIsNone(freefall.named_field(event, "Title"))
        field["n"] = 151
        with self.assertRaises(ValueError):
            freefall.current_table(event)

    @staticmethod
    def element(number, role, x, y, width, height, **extra):
        return dict(n=number, role=role, x=x, y=y, w=width, h=height, **extra)

    def event(self, elements, *, focused=0, focus_kind="other", table="frame-1", frame="frame-1",
              truncated=False, fields_complete=_MISSING, size=(1000, 1000)):
        ax = dict(
            table=table,
            frame_seq=0,
            frame=list(size),
            elements=elements,
            truncated=truncated,
            focused=focused,
        )
        if fields_complete is not _MISSING:
            ax["fields_complete"] = fields_complete
        return dict(frame=frame, ax=ax, focus=focus_kind)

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

    def test_truncated_unique_editor_requires_strict_completion_and_no_layer(self):
        elements = [
            self.element(1, "AXButton", 100, 100, 120, 40),
            self.element(2, "AXTextArea", 100, 300, 600, 200),
        ]
        complete = self.event(elements, truncated=True, fields_complete=True)
        self.assertEqual(freefall.unique_editor(complete), 2)

        for value in (False, None, 0, 1, "true", [], {}):
            with self.subTest(fields_complete=value):
                event = self.event(elements, truncated=True, fields_complete=value)
                self.assertIsNone(freefall.unique_editor(event))

        missing = self.event(elements, truncated=True)
        self.assertIsNone(freefall.unique_editor(missing))
        layered = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200),
            self.element(2, "AXButton", 100, 100, 120, 40, layer="dialog"),
        ], truncated=True, fields_complete=True)
        self.assertIsNone(freefall.unique_editor(layered))

    def test_truncated_unique_editor_still_rejects_ambiguous_or_disabled_targets(self):
        two_editors = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200),
            self.element(2, "AXTextArea", 100, 550, 600, 200),
        ], truncated=True, fields_complete=True)
        self.assertIsNone(freefall.unique_editor(two_editors))

        disabled = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200, enabled=False),
        ], truncated=True, fields_complete=True)
        self.assertIsNone(freefall.unique_editor(disabled))

        untruncated = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200),
        ])
        self.assertEqual(freefall.unique_editor(untruncated), 1)

    def test_truncated_search_field_requires_strict_completion_and_no_layer(self):
        elements = [
            self.element(1, "AXButton", 100, 100, 120, 40),
            self.element(2, "AXSearchField", 100, 300, 600, 40),
        ]
        complete = self.event(elements, truncated=True, fields_complete=True)
        self.assertEqual(freefall.search_field(complete), 2)

        for value in (False, None, 0, 1, 2.0, "true", [], {}):
            with self.subTest(fields_complete=value):
                event = self.event(elements, truncated=True, fields_complete=value)
                self.assertIsNone(freefall.search_field(event))

        missing = self.event(elements, truncated=True)
        self.assertIsNone(freefall.search_field(missing))
        layered = self.event([
            self.element(1, "AXSearchField", 100, 300, 600, 40),
            self.element(2, "AXButton", 100, 100, 120, 40, layer="popover"),
        ], truncated=True, fields_complete=True)
        self.assertIsNone(freefall.search_field(layered))

        multiple = self.event([
            self.element(1, "AXSearchField", 100, 300, 600, 40),
            self.element(2, "AXSearchField", 100, 500, 600, 40),
        ], truncated=True, fields_complete=True)
        self.assertIsNone(freefall.search_field(multiple))

        disabled = self.event([
            self.element(1, "AXSearchField", 100, 300, 600, 40, enabled=False),
        ], truncated=True, fields_complete=True)
        self.assertIsNone(freefall.search_field(disabled))

        untruncated = self.event([
            self.element(1, "AXSearchField", 100, 300, 600, 40),
        ])
        self.assertEqual(freefall.search_field(untruncated), 1)

    def test_truncated_type_allows_only_the_current_focused_nonsecure_text_control(self):
        for role in ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"):
            with self.subTest(role=role):
                event = self.event([
                    self.element(1, role, 100, 300, 600, 40),
                ], focused=1, focus_kind=role.lower(), truncated=True)
                self.assertEqual(freefall.bind_action("type hello", event), 1)
                self.assertEqual(freefall.bind_action("type hello", event, 1), 1)

        secure = self.event([
            self.element(1, "AXTextField", 100, 300, 600, 40),
        ], focused=1, focus_kind="secure", truncated=True)
        self.assertIsNone(freefall.bind_action("type hello", secure))

        disabled = self.event([
            self.element(1, "AXTextField", 100, 300, 600, 40, enabled=False),
        ], focused=1, focus_kind="text_field", truncated=True)
        self.assertIsNone(freefall.bind_action("type hello", disabled))

        button = self.event([
            self.element(1, "AXButton", 100, 100, 120, 40),
        ], focused=1, truncated=True)
        self.assertIsNone(freefall.bind_action("type hello", button))

    def test_truncated_table_never_infers_a_coordinate_button(self):
        truncated = self.event([
            self.element(1, "AXButton", 100, 100, 120, 40, title="展开"),
        ], truncated=True, fields_complete=True)
        self.assertIsNone(freefall.bind_action("click 150,120", truncated))

    def test_stale_or_malformed_completion_metadata_is_conservative(self):
        stale = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200),
            self.element(2, "AXSearchField", 100, 550, 600, 40),
        ], table="old", frame="new", truncated=True, fields_complete=True)
        for operation in (freefall.unique_editor, freefall.search_field):
            with self.subTest(operation=operation.__name__), self.assertRaises(ValueError):
                operation(stale)
        with self.assertRaises(ValueError):
            freefall.bind_action("type hello", stale)

        malformed = self.event([
            self.element(1, "AXTextArea", 100, 300, 600, 200),
            self.element(2, "AXSearchField", 100, 550, 600, 40),
        ], truncated=True, fields_complete={"complete": True})
        self.assertIsNone(freefall.unique_editor(malformed))
        self.assertIsNone(freefall.search_field(malformed))


if __name__ == "__main__":
    unittest.main()
