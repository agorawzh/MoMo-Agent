#!/usr/bin/env python3
"""Unit tests for Apps/MacApp/Runtime/momo_cli.py and Scripts/momo."""
from __future__ import annotations

import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

REPOSITORY = Path(__file__).resolve().parents[2]
for extra in (
    str(REPOSITORY / "Apps/MacApp/Runtime"),
    str(REPOSITORY / "Apps/MacApp/Context"),
):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import momo_agent  # noqa: E402
import momo_cli  # noqa: E402
from context_store import ContextStore  # noqa: E402
from device_telemetry import sync_device_telemetry  # noqa: E402
import interest_reading  # noqa: E402
from momo_memory import MoMoMemory  # noqa: E402
import recording_summary  # noqa: E402
from voiceprint_store import VoiceprintStore  # noqa: E402


class _MockLocalAPI:
    """In-process loopback HTTP server standing in for ContextServer and SuperAgentGateway."""

    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.routes: dict[tuple[str, str], tuple[int, dict]] = {}
        self.requests: list[tuple[str, str, dict | None]] = []
        self.dynamic_handlers: dict[tuple[str, str], object] = {}
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: A002
                pass

            def _handle(self):
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {parent.expected_token}":
                    raw = json.dumps({"error": {"code": "unauthorized", "message": "Unauthorized"}}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                length = int(self.headers.get("Content-Length") or "0")
                body_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else None
                parent.requests.append((self.command, self.path, body_obj))

                key = (self.command, self.path)
                if key in parent.dynamic_handlers:
                    status, payload = parent.dynamic_handlers[key](body_obj)
                elif key in parent.routes:
                    status, payload = parent.routes[key]
                else:
                    status, payload = 404, {"error": {"code": "not_found", "message": f"No route for {self.command} {self.path}"}}

                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = _handle
            do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _run_cli_json(argv: list[str]) -> tuple[int, dict]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = momo_cli.main(argv)
    raw = stdout.getvalue().strip() if rc == 0 else stderr.getvalue().strip()
    try:
        return rc, json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"Non-JSON CLI output (rc={rc}): stdout={stdout.getvalue()!r} stderr={stderr.getvalue()!r}") from exc


class MoMoCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "Agent"
        self.connection = momo_agent.initialize(self.data, 19910)
        self.token = (self.data / "api-key").read_text(encoding="utf-8").strip()

    def _wire_mock_servers(self) -> tuple[_MockLocalAPI, _MockLocalAPI]:
        gateway = _MockLocalAPI(self.token)
        context_srv = _MockLocalAPI(self.token)
        gateway.start()
        context_srv.start()
        self.addCleanup(gateway.close)
        self.addCleanup(context_srv.close)
        conn_path = self.data / "connection.json"
        conn = json.loads(conn_path.read_text(encoding="utf-8"))
        conn["base_url"] = gateway.base_url
        conn["data_url"] = context_srv.base_url
        conn_path.write_text(json.dumps(conn), encoding="utf-8")
        return gateway, context_srv

    def test_parser_defaults_compact_version_and_bool_validation(self) -> None:
        with patch.dict(os.environ, {"MOMO_DATA_DIR": str(self.data)}, clear=False):
            self.assertEqual(momo_cli._default_data_dir(), self.data)
            self.assertNotEqual(momo_cli._default_data_dir(beta=True), self.data)

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as cm:
                momo_cli.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("MoMo Agent CLI", stdout.getvalue())

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = momo_cli.main(["--data-dir", str(self.data), "--compact", "pim", "--list-ops"])
        self.assertEqual(rc, 0)
        lines = stdout.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        parsed = json.loads(lines[0])
        self.assertIn("list_calendars", parsed["read_ops"])
        self.assertIn("create_reminder", parsed["write_ops"])

        rc_bad, err_bad = _run_cli_json(["--data-dir", str(self.data), "pulse-config", "--quiet-enabled", "maybe"])
        self.assertEqual(rc_bad, 1)
        self.assertIn("Expected boolean", err_bad["error"])

    def test_local_api_request_bypasses_system_proxy_and_surfaces_json_errors(self) -> None:
        gateway, context_srv = self._wire_mock_servers()
        context_srv.routes[("GET", "/v1/connectors")] = (200, {"connectors": {"feishu": {"connected": True}}})
        gateway.routes[("POST", "/momo/v1/briefing/regenerate")] = (
            429,
            {"error": {"code": "rate_limited", "message": "模型额度冷却中"}},
        )

        # Even with hostile proxy env vars set, loopback requests must bypass proxies cleanly.
        with patch.dict(
            os.environ,
            {"http_proxy": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1", "ALL_PROXY": "socks5://127.0.0.1:1"},
            clear=False,
        ):
            live = momo_cli._context_server_request(self.data, "/v1/connectors", None)
            self.assertEqual(live, {"connectors": {"feishu": {"connected": True}}})

            rc, err = _run_cli_json(["--data-dir", str(self.data), "briefing", "--regenerate"])
            self.assertEqual(rc, 1)
            self.assertEqual(err["error"], "模型额度冷却中")
            self.assertNotIn(self.token, json.dumps(err))

    def test_search_memory_supports_connector_kind_and_connectors_activity(self) -> None:
        from connectors import _upsert_connector_item, ensure_connector_tables

        store = ContextStore(self.data / "context")
        try:
            ensure_connector_tables(store.db)
            now = time.time()
            _upsert_connector_item(
                store,
                item_id="feishu:msg:1",
                connector="feishu",
                item_type="message",
                channel="产品讨论群",
                title="Q4 CLI 升级计划",
                sender="Alice",
                content="请确认 momo cli 新增 quota 和 diagnostics 子命令。",
                occurred_at=now - 60,
                thread_id="oc_cli_test",
            )
        finally:
            store.close()

        rc, out = _run_cli_json(
            ["--data-dir", str(self.data), "search-memory", "diagnostics", "--kind", "connector", "--limit", "5"]
        )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(out["matches"]), 1)
        self.assertEqual(out["matches"][0]["kind"], "connector")

        rc_act, act_out = _run_cli_json(
            ["--data-dir", str(self.data), "connectors", "--action", "activity", "--connector", "feishu", "--sender", "Alice"]
        )
        self.assertEqual(rc_act, 0)
        self.assertGreaterEqual(len(act_out.get("threads") or []), 1)
        self.assertIn("current_local_time", act_out)

    def test_recordings_time_window_and_summaries_list_read_retry(self) -> None:
        from context_store import digest

        now = time.time()
        store = ContextStore(self.data / "context")
        try:
            lib_id = str(uuid.uuid4())
            dev_id = str(uuid.uuid4())
            sess_id = str(uuid.uuid4())
            span_text = "我们下周发布 CLI 优化版本。"
            synced = store.sync_source(
                {
                    "library_id": lib_id,
                    "session_id": sess_id,
                    "device_id": dev_id,
                    "generation": 1,
                    "version": 1,
                    "deleted": False,
                    "title": "上午同步会",
                    "text_sha256": digest(span_text),
                    "spans": [
                        {
                            "id": str(uuid.uuid4()),
                            "recorded_at": now - 120,
                            "end_at": now - 60,
                            "text": span_text,
                            "speaker": "我",
                            "is_owner": True,
                        }
                    ],
                }
            )
            rev_hash = "a" * 64
            enqueued = recording_summary.enqueue(
                store,
                {
                    "library_id": lib_id,
                    "revision": rev_hash,
                    "window_id": "0-60",
                    "text": span_text,
                },
                window_end_at=now - 60,
                source_id=synced["source_id"],
            )
            summary_id = enqueued["id"]
            with store.write():
                store.db.execute(
                    "UPDATE recording_summaries SET state='failed', error='transient_timeout', attempt=1 WHERE id=?",
                    (summary_id,),
                )
        finally:
            store.close()

        rc_rec, rec_out = _run_cli_json(
            ["--data-dir", str(self.data), "recordings", "--since", time.strftime("%Y-%m-%d", time.localtime(now - 86400)), "--limit", "10"]
        )
        self.assertEqual(rc_rec, 0)
        self.assertIn("current_local_time", rec_out)
        self.assertTrue(any(it.get("id") == synced["source_id"] for it in rec_out.get("items") or []))

        rc_list, list_out = _run_cli_json(["--data-dir", str(self.data), "summaries", "list", "--state", "failed"])
        self.assertEqual(rc_list, 0)
        self.assertEqual(list_out["count"], 1)
        self.assertEqual(list_out["items"][0]["id"], summary_id)

        rc_read, read_out = _run_cli_json(["--data-dir", str(self.data), "summaries", "read", summary_id])
        self.assertEqual(rc_read, 0)
        self.assertEqual(read_out["id"], summary_id)
        self.assertEqual(read_out["state"], "failed")

        rc_retry, retry_out = _run_cli_json(["--data-dir", str(self.data), "summaries", "retry", summary_id])
        self.assertEqual(rc_retry, 0)
        self.assertTrue(retry_out["ok"])
        self.assertEqual(retry_out["summary"]["state"], "pending")

        # Retrying a non-failed summary fails cleanly.
        rc_retry2, err_retry2 = _run_cli_json(["--data-dir", str(self.data), "summaries", "retry", summary_id])
        self.assertEqual(rc_retry2, 1)
        self.assertIn("Only failed summaries", err_retry2["error"])

    def test_remember_patch_remove_and_notebook_core_read_and_content_file(self) -> None:
        rc_add, add_out = _run_cli_json(["--data-dir", str(self.data), "remember", "--target", "user", "喜欢手冲浅烘咖啡"])
        self.assertEqual(rc_add, 0)
        self.assertTrue(add_out["success"])

        rc_read_core, core_out = _run_cli_json(["--data-dir", str(self.data), "notebook", "read", "--path", "USER.md"])
        self.assertEqual(rc_read_core, 0)
        self.assertEqual(core_out["path"], "USER.md")
        self.assertIn("手冲浅烘咖啡", core_out["content"])

        rc_patch, patch_out = _run_cli_json(
            [
                "--data-dir",
                str(self.data),
                "remember",
                "--target",
                "user",
                "--action",
                "patch",
                "--old-text",
                "喜欢手冲浅烘咖啡",
                "--new-text",
                "喜欢埃塞俄比亚手冲浅烘咖啡",
            ]
        )
        self.assertEqual(rc_patch, 0)
        self.assertTrue(patch_out["success"])

        rc_rm, rm_out = _run_cli_json(
            [
                "--data-dir",
                str(self.data),
                "remember",
                "--target",
                "user",
                "--action",
                "remove",
                "--old-text",
                "埃塞俄比亚手冲浅烘咖啡",
            ]
        )
        self.assertEqual(rc_rm, 0)
        self.assertTrue(rm_out["success"])

        note_file = Path(self.tmp.name) / "draft.md"
        note_file.write_text("# CLI Draft\n\nSupports reading content from file.\n", encoding="utf-8")
        rc_w, w_out = _run_cli_json(
            [
                "--data-dir",
                str(self.data),
                "notebook",
                "write",
                "--path",
                "projects/cli-upgrade.md",
                "--content-file",
                str(note_file),
            ]
        )
        self.assertEqual(rc_w, 0)
        self.assertTrue(w_out["success"])

        rc_m, m_out = _run_cli_json(
            [
                "--data-dir",
                str(self.data),
                "notebook",
                "move",
                "--path",
                "projects/cli-upgrade.md",
                "--to-category",
                "projects",
                "--to-slug",
                "cli-v2",
            ]
        )
        self.assertEqual(rc_m, 0)
        self.assertTrue(m_out["success"])
        self.assertIn("cli-v2", m_out["path"])

    def test_today_todos_confirm_delegate_and_live_invalidation(self) -> None:
        gateway, _ = self._wire_mock_servers()
        gateway.routes[("POST", "/momo/v1/conversation/invalidate")] = (200, {"ok": True})

        today = interest_reading.logical_today_day(self.data)
        store = interest_reading.InterestReadingStore(self.data)
        saved = store.save_auto_todos(today, [{"category": "work", "title": "核对发版说明", "source": "录音"}], now=time.time())
        todo_id = saved[0]["id"]

        rc_conf, conf_out = _run_cli_json(["--data-dir", str(self.data), "today-todos", "confirm", "--day", today, "--todo-id", todo_id])
        self.assertEqual(rc_conf, 0)
        self.assertTrue(conf_out["ok"])
        self.assertEqual(conf_out["item"]["status"], "confirmed")

        rc_del, del_out = _run_cli_json(["--data-dir", str(self.data), "today-todos", "delegate", "--day", today, "--todo-id", todo_id])
        self.assertEqual(rc_del, 0)
        self.assertTrue(del_out["ok"])
        self.assertEqual(del_out["item"]["status"], "confirmed")
        # Verify delegation feedback was recorded in todo_feedback.
        with contextlib.closing(store._connect()) as conn:
            fb_rows = conn.execute(
                "SELECT action FROM todo_feedback WHERE item_id=?", (todo_id,)
            ).fetchall()
        self.assertIn("delegated", [r["action"] for r in fb_rows])

        invalidations = [req for req in gateway.requests if req[1] == "/momo/v1/conversation/invalidate"]
        self.assertGreaterEqual(len(invalidations), 2)
        self.assertEqual(invalidations[0][2], {"resource": "today"})

    def test_briefing_editions_and_reading_commands(self) -> None:
        today = interest_reading.logical_today_day(self.data)
        store = interest_reading.InterestReadingStore(self.data)
        store.save_edition(
            today,
            [
                {
                    "id": "art-1",
                    "title": "Local-First Personal Agents",
                    "url": "https://example.com/agents",
                    "source": "Example",
                    "hook": "Why local context matters.",
                    "topic_slug": "agents",
                }
            ],
            status="ready",
        )

        # Offline fallback works when gateway is not running.
        rc_ed, ed_out = _run_cli_json(["--data-dir", str(self.data), "briefing", "--edition", "--day", today])
        self.assertEqual(rc_ed, 0)
        self.assertEqual(ed_out["day"], today)
        self.assertEqual(ed_out["source"], "offline")

        rc_eds, eds_out = _run_cli_json(["--data-dir", str(self.data), "briefing", "--editions", "--limit", "5"])
        self.assertEqual(rc_eds, 0)
        self.assertIn("editions", eds_out)

        rc_r, r_out = _run_cli_json(["--data-dir", str(self.data), "reading", "list", "--day", today])
        self.assertEqual(rc_r, 0)
        self.assertEqual(len(r_out["items"]), 1)

        rc_fb, fb_out = _run_cli_json(
            [
                "--data-dir",
                str(self.data),
                "reading",
                "feedback",
                "--day",
                today,
                "--feedback",
                "saved",
                "--item-id",
                "art-1",
                "--title",
                "Local-First Personal Agents",
                "--url",
                "https://example.com/agents",
            ]
        )
        self.assertEqual(rc_fb, 0)
        self.assertTrue(fb_out.get("ok") or fb_out.get("recorded"))

        # Live gateway path for reading refresh
        gateway, _ = self._wire_mock_servers()
        gateway.routes[("POST", "/momo/v1/briefing/reading/refresh")] = (200, {"ok": True, "status": "generating", "generating": True})
        rc_ref, ref_out = _run_cli_json(["--data-dir", str(self.data), "reading", "refresh", "--day", today])
        self.assertEqual(rc_ref, 0)
        self.assertTrue(ref_out["generating"])

    def test_status_quota_proactive_works_chat_diagnostics_people_and_telemetry(self) -> None:
        gateway, context_srv = self._wire_mock_servers()

        # Populate voiceprints + telemetry + conversation db
        store = ContextStore(self.data / "context")
        try:
            vp = VoiceprintStore(store, self.data)
            vp.create_or_update_profile(name="林川", is_owner=False, aliases=["川哥"])
            sync_device_telemetry(
                store,
                {
                    "device_id": str(uuid.uuid4()),
                    "revision": 1,
                    "state": "enabled",
                    "observed_at": time.time(),
                    "timezone": "Asia/Shanghai",
                    "phone": {
                        "battery_level": 0.82,
                        "battery_state": "unplugged",
                        "low_power_mode": False,
                        "thermal_state": 0,
                        "free_storage_bytes": 10_000_000_000,
                    },
                },
            )
        finally:
            store.close()

        from conversation_store import ProductStore

        conv_path = self.data / "runtime/conversation.sqlite"
        conv_path.parent.mkdir(parents=True, exist_ok=True)
        product_store = ProductStore(conv_path, self.connection)
        try:
            product_store.append_assistant("cli-test-msg", "测试 token [#0123456789ab] 脱敏", time.time(), run_id="r1")
        finally:
            product_store.db.close()

        # Mock live routes
        context_srv.routes[("GET", "/v1/status")] = (
            200,
            {"application": "MoMoAgent", "revision": 7, "memory_pending": 0, "memory_review": {"state": "idle"}},
        )
        gateway.routes[("GET", "/momo/v1/conversation")] = (
            200,
            {"conversation_id": "conv-1", "latest_seq": 42, "proactive_mode": "auto"},
        )
        gateway.routes[("GET", "/momo/v1/conversation/mode")] = (200, {"mode": "standard"})
        gateway.routes[("POST", "/momo/v1/conversation/mode")] = (200, {"mode": "creator"})
        gateway.routes[("GET", "/momo/v1/proactive")] = (
            200,
            {"engine": "superagent", "proactive_mode": "auto", "dsh_ready": True, "tickets": [], "decisions": []},
        )
        gateway.routes[("POST", "/momo/v1/proactive")] = (
            200,
            {"engine": "superagent", "proactive_mode": "observe", "dsh_ready": True},
        )
        gateway.routes[("GET", "/momo/v1/model/quota?refresh=1")] = (
            200,
            {"provider": "openai-codex", "plan": "Plus", "status": "ok", "buckets": []},
        )
        gateway.routes[("GET", "/momo/v1/conversation/works?limit=15")] = (
            200,
            {"active": [{"id": "work-1", "title": "分析 [#abcdef012345]"}], "recent": [], "skipped": []},
        )
        gateway.routes[("GET", "/momo/v1/conversation/work/work-1")] = (
            200,
            {"id": "work-1", "execution_generation": 3, "title": "分析 [#abcdef012345]"},
        )
        gateway.routes[("POST", "/momo/v1/conversation/work/work-1/cancel")] = (
            200,
            {"id": "work-1", "cancel_requested": True, "state": "cancelled"},
        )
        gateway.routes[("POST", "/momo/v1/diagnostics/export")] = (
            200,
            {"ok": True, "path": str(self.data / "diag.zip"), "size_bytes": 1234},
        )

        # Dynamic chat send + snapshot poll
        created_run_id = "run-cli-test-1"
        poll_count = {"n": 0}

        def _post_msg(_body):
            return 200, {"run_id": created_run_id, "work_id": "w-chat-1", "status": "queued", "message_id": "user-1"}

        def _get_snap(_body):
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return 200, {"runs": [{"run_id": created_run_id, "status": "running"}], "messages": {"data": []}}
            return 200, {
                "runs": [{"run_id": created_run_id, "status": "completed"}],
                "messages": {
                    "data": [
                        {
                            "id": "asst-1",
                            "role": "assistant",
                            "run_id": created_run_id,
                            "content": "一切正常！[#fedcba987654]",
                        }
                    ]
                },
            }

        gateway.dynamic_handlers[("POST", "/momo/v1/conversation/messages")] = _post_msg
        gateway.dynamic_handlers[("GET", "/momo/v1/conversation/snapshot")] = _get_snap

        # 1. status
        rc_st, st_out = _run_cli_json(["--data-dir", str(self.data), "status"])
        self.assertEqual(rc_st, 0)
        self.assertTrue(st_out["services"]["context_server"]["running"])
        self.assertTrue(st_out["services"]["gateway"]["running"])
        self.assertEqual(st_out["chat_mode"], "standard")
        self.assertNotIn(self.token, json.dumps(st_out))

        # 2. quota
        rc_q, q_out = _run_cli_json(["--data-dir", str(self.data), "quota", "--refresh"])
        self.assertEqual(rc_q, 0)
        self.assertEqual(q_out["provider"], "openai-codex")
        self.assertEqual(q_out["source"], "gateway")

        # 3. proactive get & set
        rc_p, p_out = _run_cli_json(["--data-dir", str(self.data), "proactive"])
        self.assertEqual(rc_p, 0)
        self.assertTrue(p_out["live"])
        rc_p2, p2_out = _run_cli_json(["--data-dir", str(self.data), "proactive", "--mode", "observe"])
        self.assertEqual(rc_p2, 0)
        self.assertEqual(p2_out["proactive_mode"], "observe")

        # 4. works list, detail & cancel (auto-resolving execution_generation=3)
        rc_w, w_out = _run_cli_json(["--data-dir", str(self.data), "works"])
        self.assertEqual(rc_w, 0)
        self.assertIn("[#redacted]", w_out["active"][0]["title"])
        rc_wc, wc_out = _run_cli_json(["--data-dir", str(self.data), "works", "--cancel", "work-1"])
        self.assertEqual(rc_wc, 0)
        self.assertTrue(wc_out["cancel_requested"])
        cancel_reqs = [req for req in gateway.requests if req[1] == "/momo/v1/conversation/work/work-1/cancel"]
        self.assertEqual(cancel_reqs[-1][2]["execution_generation"], 3)

        # 5. chat mode & --wait with token redaction
        rc_cm, cm_out = _run_cli_json(["--data-dir", str(self.data), "chat", "--set-mode", "creator"])
        self.assertEqual(rc_cm, 0)
        self.assertEqual(cm_out["mode"], "creator")

        rc_chat, chat_out = _run_cli_json(["--data-dir", str(self.data), "chat", "汇报状态", "--wait", "--timeout", "10"])
        self.assertEqual(rc_chat, 0)
        self.assertTrue(chat_out["ok"])
        self.assertEqual(chat_out["reply_text"], "一切正常！[#redacted]")

        # 6. conversation search + token redaction
        rc_conv, conv_out = _run_cli_json(["--data-dir", str(self.data), "conversation", "--query", "脱敏"])
        self.assertEqual(rc_conv, 0)
        self.assertGreaterEqual(len(conv_out["messages"]), 1)
        self.assertNotIn("0123456789ab", json.dumps(conv_out))

        # 7. people + voiceprints
        rc_ppl, ppl_out = _run_cli_json(["--data-dir", str(self.data), "people"])
        self.assertEqual(rc_ppl, 0)
        self.assertTrue(any(p["name"] == "林川" for p in ppl_out["voiceprints"]))

        # 8. telemetry
        rc_tel, tel_out = _run_cli_json(["--data-dir", str(self.data), "telemetry"])
        self.assertEqual(rc_tel, 0)
        self.assertIn("mac", tel_out)

        # 9. diagnostics summary & export
        rc_ds, ds_out = _run_cli_json(["--data-dir", str(self.data), "diagnostics", "summary"])
        self.assertEqual(rc_ds, 0)
        self.assertIn("runtime", ds_out)
        rc_de, de_out = _run_cli_json(["--data-dir", str(self.data), "diagnostics", "export", "--note", "cli check"])
        self.assertEqual(rc_de, 0)
        self.assertTrue(de_out["ok"])

    def test_scripts_momo_launcher_resolves_symlinks(self) -> None:
        symlink = Path(self.tmp.name) / "momo"
        symlink.symlink_to(REPOSITORY / "Scripts/momo")
        env = dict(os.environ)
        env["MOMO_PYTHON"] = sys.executable
        proc = subprocess.run(
            [str(symlink), "--data-dir", str(self.data), "--compact", "pim", "--list-ops"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        parsed = json.loads(proc.stdout.strip())
        self.assertIn("list_calendars", parsed["read_ops"])


if __name__ == "__main__":
    unittest.main()
