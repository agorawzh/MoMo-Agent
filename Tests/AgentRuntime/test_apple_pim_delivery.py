from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "Apps/MacApp/Runtime"))
import apple_pim  # noqa: E402


class ApplePIMDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        self.sock = self.data / "control.sock"
        (self.data / "api-key").write_text("test-key", encoding="utf-8")
        self.enterContext(mock.patch("apple_pim.socket_path", return_value=str(self.sock)))
        self.osascript = self.enterContext(mock.patch("apple_pim.subprocess.run"))
        self.pim = apple_pim.ApplePIM(self.data)

    def _jxa_output(self, body: str) -> None:
        self.osascript.return_value = subprocess.CompletedProcess([], 0, stdout=body, stderr="")

    def _assert_unknown(self, receipt: dict, kind: str) -> None:
        self.assertIs(receipt["ok"], False)
        self.assertEqual(receipt["state"], "outcome_unknown")
        self.assertEqual(receipt["resource"], {"kind": kind, "fields": {}})
        self.assertTrue(receipt["actionID"])
        self.assertIn("不要直接重试", receipt["error"])

    async def test_native_applies_once_then_drops_response(self) -> None:
        applied: list[dict] = []

        async def apply_and_disconnect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                applied.append(json.loads(await reader.readline()))
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_unix_server(apply_and_disconnect, path=str(self.sock))
        async with server:
            with mock.patch("desktop_control.socket_path", return_value=str(self.sock)):
                receipt = await self.pim.call("update_note", {"note_id": "fake-note", "append": True, "body": "test"})

        self._assert_unknown(receipt, "note")
        self.assertEqual(applied, [{
            "op": "pim", "actor": "agent", "pim_op": "update_note", "key": "test-key",
            "args": {"note_id": "fake-note", "append": True, "body": "test"},
        }])
        self.osascript.assert_not_called()

    async def test_native_transport_failures_only_allow_read_fallback(self) -> None:
        self.sock.touch()
        self._jxa_output('{"ok":true,"lists":[{"id":"fallback-list"}]}')
        for error in (
            TimeoutError(), ConnectionResetError(), BrokenPipeError(), ConnectionRefusedError(),
            json.JSONDecodeError("truncated", "{", 1),
        ):
            with self.subTest(error=type(error).__name__):
                self.osascript.reset_mock()
                with mock.patch("apple_pim.native_request", side_effect=error) as native:
                    receipt = await self.pim.call("create_reminder", {"title": "test"})
                    self._assert_unknown(receipt, "reminder")
                    self.osascript.assert_not_called()
                    result = await self.pim.call("list_reminder_lists")
                self.assertEqual(native.await_count, 2)
                self.assertEqual(result, {"ok": True, "lists": [{"id": "fallback-list"}]})
                self.osascript.assert_called_once()

    async def test_native_unusable_responses_are_not_success_or_fallback(self) -> None:
        self.sock.touch()
        for response in (
            None, [], {}, {"ok": True}, {"ok": True, "actionID": "fake-action", "state": "succeeded"},
            {"error": "桌面响应不可用。"}, {"error": "备忘录操作失败"},
        ):
            with self.subTest(response=response):
                with mock.patch("apple_pim.native_request", return_value=response):
                    self._assert_unknown(await self.pim.call("delete_note", {"note_id": "fake-note"}), "note")
        self.osascript.assert_not_called()
        self._jxa_output('{"ok":true,"folders":[]}')
        with mock.patch("apple_pim.native_request", return_value=[]):
            self.assertEqual(await self.pim.call("list_note_folders"), {"ok": True, "folders": []})
        self.osascript.assert_called_once()

    async def test_authoritative_native_responses_are_preserved(self) -> None:
        self.sock.touch()
        for response in (
            {"ok": True, "actionID": "fake-action", "state": "succeeded",
             "resource": {"kind": "note", "id": "fake-note", "fields": {}}},
            {"ok": False, "actionID": "fake-action", "state": "needs_permission", "error": "denied",
             "resource": {"kind": "note", "fields": {}}},
            {"ok": False, "actionID": "fake-action", "state": "failed", "error": "save failed",
             "resource": {"kind": "note", "fields": {}}},
        ):
            with self.subTest(state=response["state"]):
                with mock.patch("apple_pim.native_request", return_value=response):
                    self.assertEqual(await self.pim.call("create_note", {"title": "test"}), response)
        read_response = {"ok": True, "item": {"id": "fake-note"}}
        with mock.patch("apple_pim.native_request", return_value=read_response):
            self.assertEqual(await self.pim.call("read_note", {"note_id": "fake-note"}), read_response)
        with mock.patch("apple_pim.native_request", return_value={"error": "not found"}):
            with self.assertRaisesRegex(RuntimeError, "not found"):
                await self.pim.call("read_note", {"note_id": "fake-note"})
        self.osascript.assert_not_called()

    async def test_no_native_dispatch_allows_single_jxa_mutation(self) -> None:
        self._jxa_output('{"ok":true,"state":"succeeded","item":{"id":"fake-note","title":"test"}}')
        with mock.patch("apple_pim.native_request") as native:
            receipt = await self.pim.call("create_note", {"title": "test"})
        native.assert_not_awaited()
        self.osascript.assert_called_once()
        self.assertEqual(receipt["state"], "succeeded")
        self.assertEqual(receipt["resource"]["id"], "fake-note")

    async def test_dispatched_jxa_with_unusable_response_stays_unknown(self) -> None:
        for output in ("", "{", "[]", "{}", '{"ok":true}', None):
            with self.subTest(output=output):
                self.osascript.reset_mock(side_effect=True)
                if output is None:
                    self.osascript.side_effect = subprocess.TimeoutExpired("osascript", 20)
                else:
                    self._jxa_output(output)
                self._assert_unknown(await self.pim.call("create_note", {"title": "test"}), "note")
                self.osascript.assert_called_once()
