"""Tests for user-defined Scheduled Tasks: next_run_at state machine, DSH & AGY real-agent dispatch, CLI loopback HTTP, AGY MCP, and RTC allowlist."""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
for extra in (
    ROOT / "Apps/MacApp/Runtime",
    ROOT / "Apps/MacApp/Context",
    ROOT / "Apps/MacApp/Access",
):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from aiohttp.test_utils import TestClient, TestServer
from backends.agy.gateway import AgyGateway
from backends.agy.mcp_bridge import handle_mcp_jsonrpc
from backends.agy.triage import AgyWorkerRunner, WorkerResult, WorkerTrace
from conversation_store import ProductStore
import momo_agent
import momo_cli
import rtc_transport
import scheduled_tasks
from superagent_gateway import SuperAgentGateway


class ScheduledTasksTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "Agent"
        self.conn = momo_agent.initialize(self.data, 19869)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_store_next_run_state_machine_and_grace_roll_forward(self) -> None:
        tz = ZoneInfo("Asia/Shanghai")
        store = scheduled_tasks.ScheduledTaskStore(self.data, tz=tz)
        created_ts = dt.datetime(2026, 12, 17, 21, 0, tzinfo=tz).timestamp()

        task = store.create_task(
            title="晚间承诺与思考复盘",
            prompt="结合今天录音，整理我答应别人的事和值得继续思考的问题。",
            schedule_kind="daily",
            time_hhmm="22:00",
            now_ts=created_ts,
        )
        self.assertEqual(task["schedule_label"], "每天 22:00")
        self.assertEqual(task["time"], "22:00")
        self.assertTrue(task["enabled"])
        expected_first = dt.datetime(2026, 12, 17, 22, 0, tzinfo=tz).timestamp()
        self.assertAlmostEqual(task["next_run_at"], expected_first, places=1)

        # Not due at 21:59
        self.assertEqual(
            store.claim_due_tasks(now_ts=dt.datetime(2026, 12, 17, 21, 59, tzinfo=tz).timestamp()),
            [],
        )

        # Due at 22:05 (within 2h grace) -> fires once, advances next_run_at to tomorrow 22:00
        due_ts = dt.datetime(2026, 12, 17, 22, 5, tzinfo=tz).timestamp()
        claimed = store.claim_due_tasks(now_ts=due_ts)
        self.assertEqual(len(claimed), 1)
        claimed_task, slot_key, work_id = claimed[0]
        self.assertEqual(slot_key, "2026-12-17T22:00")
        self.assertTrue(work_id.startswith(f"sched-{task['id']}-"))
        self.assertEqual(claimed_task["last_run_status"], "running")
        expected_tomorrow = dt.datetime(2026, 12, 18, 22, 0, tzinfo=tz).timestamp()
        self.assertAlmostEqual(claimed_task["next_run_at"], expected_tomorrow, places=1)

        # Immediately re-polling is strictly idempotent
        self.assertEqual(store.claim_due_tasks(now_ts=due_ts + 1), [])

        # Mac sleeps 3 days past 2026-12-18 22:00 (> 2h grace) -> silently rolls forward without burst
        after_sleep = dt.datetime(2026, 12, 21, 10, 0, tzinfo=tz).timestamp()
        self.assertEqual(store.claim_due_tasks(now_ts=after_sleep), [])
        rolled = store.get_task(task["id"])
        assert rolled is not None
        expected_roll = dt.datetime(2026, 12, 21, 22, 0, tzinfo=tz).timestamp()
        self.assertAlmostEqual(rolled["next_run_at"], expected_roll, places=1)

        # Rescheduling earlier into 2h window at 22:15 MUST NOT misfire retroactively
        resched_ts = dt.datetime(2026, 12, 21, 22, 15, tzinfo=tz).timestamp()
        updated = store.update_task(task["id"], {"time": "21:30"}, now_ts=resched_ts)
        expected_next_day = dt.datetime(2026, 12, 22, 21, 30, tzinfo=tz).timestamp()
        self.assertAlmostEqual(updated["next_run_at"], expected_next_day, places=1)
        self.assertEqual(store.claim_due_tasks(now_ts=resched_ts + 30), [])

        # Pausing before 22:00 and re-enabling at 22:20 MUST NOT retroactively fire 22:00
        paused = store.create_task(
            title="暂停防误触",
            prompt="复盘今日",
            schedule_kind="daily",
            time_hhmm="22:00",
            enabled=False,
            now_ts=created_ts,
        )
        self.assertIsNone(paused["next_run_at"])
        re_enabled_ts = dt.datetime(2026, 12, 17, 22, 20, tzinfo=tz).timestamp()
        resumed = store.toggle_task(paused["id"], True, now_ts=re_enabled_ts)
        self.assertAlmostEqual(resumed["next_run_at"], expected_tomorrow, places=1)
        self.assertEqual(store.claim_due_tasks(now_ts=re_enabled_ts + 30), [])

        # record_outcome persists final status & summary
        store.record_outcome(task["id"], status="completed", summary="已整理 2 条承诺", now_ts=resched_ts + 60)
        settled = store.get_task(task["id"])
        assert settled is not None
        self.assertEqual(settled["last_run_status"], "completed")
        self.assertEqual(settled["last_run_summary"], "已整理 2 条承诺")
        self.assertAlmostEqual(settled["last_run_at"], resched_ts + 60, places=1)

        # Validation & TaskNotFoundError
        with self.assertRaises(ValueError):
            store.create_task(title="bad", prompt="p", time_hhmm="")
        with self.assertRaises(ValueError):
            store.create_task(title="", prompt="p", time_hhmm="22:00")
        with self.assertRaises(ValueError):
            store.create_task(title="bad", prompt="p", schedule_kind="once", once_date=None)
        with self.assertRaises(ValueError):
            store.update_task(task["id"], {"time": "99:99"})
        with self.assertRaises(scheduled_tasks.TaskNotFoundError):
            store.toggle_task("st_missing", True)
        with self.assertRaises(scheduled_tasks.TaskNotFoundError):
            store.update_task("st_missing", {"title": "x"})
        with self.assertRaises(scheduled_tasks.TaskNotFoundError):
            store.delete_task("st_missing")
        with self.assertRaises(scheduled_tasks.TaskNotFoundError):
            store.claim_manual_run("st_missing")

        store.delete_task(paused["id"])
        self.assertIsNone(store.get_task(paused["id"]))

    def test_once_schedule_auto_disables_on_claim(self) -> None:
        tz = ZoneInfo("Asia/Shanghai")
        store = scheduled_tasks.ScheduledTaskStore(self.data, tz=tz)
        created_ts = dt.datetime(2026, 12, 17, 10, 0, tzinfo=tz).timestamp()
        task = store.create_task(
            title="会后一次性复盘",
            prompt="整理今天下午的评审会议要点。",
            schedule_kind="once",
            once_date="2026-12-17",
            time_hhmm="18:00",
            now_ts=created_ts,
        )
        run_ts = dt.datetime(2026, 12, 17, 18, 1, tzinfo=tz).timestamp()
        claimed = store.claim_due_tasks(now_ts=run_ts)
        self.assertEqual(len(claimed), 1)
        after_claim = store.get_task(task["id"])
        assert after_claim is not None
        self.assertFalse(after_claim["enabled"])
        self.assertIsNone(after_claim["next_run_at"])
        self.assertEqual(after_claim["last_run_status"], "running")

        store.record_outcome(task["id"], status="completed", summary="已整理完毕", now_ts=run_ts + 5)
        after = store.get_task(task["id"])
        assert after is not None
        self.assertFalse(after["enabled"])
        self.assertEqual(after["last_run_status"], "completed")

    def test_rtc_transport_allowlist_for_scheduled_tasks(self) -> None:
        self.assertIsNotNone(rtc_transport.permitted_route("GET", "/momo/v1/scheduled-tasks"))
        self.assertIsNotNone(rtc_transport.permitted_route("POST", "/momo/v1/scheduled-tasks/st_abc123456789/toggle"))
        self.assertIsNotNone(rtc_transport.permitted_route("POST", "/momo/v1/scheduled-tasks/st_abc123456789/delete"))
        self.assertIsNotNone(rtc_transport.permitted_route("POST", "/momo/v1/scheduled-tasks/st_abc123456789/run"))
        # Zero-form remote clients must not create/update directly over remote transport
        self.assertIsNone(rtc_transport.permitted_route("POST", "/momo/v1/scheduled-tasks"))
        self.assertIsNone(rtc_transport.permitted_route("POST", "/momo/v1/scheduled-tasks/st_abc123456789/update"))
        # Disallowed methods, queries, or path traversal
        self.assertIsNone(rtc_transport.permitted_route("DELETE", "/momo/v1/scheduled-tasks/st_abc/delete"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/scheduled-tasks?extra=1"))
        self.assertIsNone(rtc_transport.permitted_route("POST", "/momo/v1/scheduled-tasks/../evil/delete"))
        self.assertIsNone(rtc_transport.permitted_route("POST", "/momo/v1/scheduled-tasks/st_abc/unknown"))

    async def test_superagent_gateway_dsh_dispatch_settlement_cli_and_mcp(self) -> None:
        gw = SuperAgentGateway(
            self.data,
            self.conn,
            python_executable=sys.executable,
            base_env=dict(os.environ),
            manage_dsh=False,
        )
        try:
            app = gw.create_app()
            app.on_startup.clear()
            app.on_cleanup.clear()
            async with TestClient(TestServer(app)) as client:
                headers = {"Authorization": f"Bearer {gw.api_key}"}

                # Point connection.json at live TestServer port so momo-cli exercises the real loopback HTTP seam
                conn_path = self.data / "connection.json"
                conn_data = json.loads(conn_path.read_text(encoding="utf-8"))
                conn_data["base_url"] = f"http://127.0.0.1:{client.server.port}"
                conn_path.write_text(json.dumps(conn_data), encoding="utf-8")

                # Invalid payload validation returns 400; missing task returns 404
                r_bad_time = await client.post(
                    "/momo/v1/scheduled-tasks",
                    headers=headers,
                    json={"title": "x", "prompt": "y", "time": ""},
                )
                self.assertEqual(r_bad_time.status, 400)
                r_missing = await client.post(
                    "/momo/v1/scheduled-tasks/st_nonexistent/toggle",
                    headers=headers,
                    json={"enabled": True},
                )
                self.assertEqual(r_missing.status, 404)

                # Exercise full momo-cli lifecycle through Gateway HTTP (single write seam)
                created = await asyncio.to_thread(
                    momo_cli._cmd_scheduled_tasks,
                    self.data,
                    argparse.Namespace(
                        action="create",
                        title="晚间承诺与思考复盘",
                        prompt="结合今天的录音和记忆，整理我答应别人的事和值得继续思考的问题。",
                        schedule_kind="daily",
                        time="22:00",
                        weekdays=None,
                        once_date=None,
                        enabled="true",
                    ),
                )
                self.assertTrue(created["ok"])
                task_id = created["task"]["id"]

                listed = await asyncio.to_thread(
                    momo_cli._cmd_scheduled_tasks,
                    self.data,
                    argparse.Namespace(action="list"),
                )
                self.assertEqual(len(listed["tasks"]), 1)
                self.assertEqual(listed["tasks"][0]["id"], task_id)

                updated = await asyncio.to_thread(
                    momo_cli._cmd_scheduled_tasks,
                    self.data,
                    argparse.Namespace(
                        action="update",
                        task_id=task_id,
                        title=None,
                        prompt=None,
                        schedule_kind=None,
                        time="22:30",
                        weekdays=None,
                        once_date=None,
                        enabled=None,
                    ),
                )
                self.assertEqual(updated["task"]["schedule_label"], "每天 22:30")

                # Trigger manual run -> DSH bridge trigger enqueued as explicit human-addressed scheduled_task
                r_run = await client.post(f"/momo/v1/scheduled-tasks/{task_id}/run", headers=headers, json={})
                self.assertEqual(r_run.status, 202)
                run_obj = (await r_run.json())["run"]
                work_id = run_obj["run_id"]

                trig_row = gw.bridge.db.execute(
                    "SELECT * FROM triggers WHERE id=?", (f"momo:sched:{work_id}",)
                ).fetchone()
                self.assertIsNotNone(trig_row)
                self.assertEqual(trig_row["kind"], "scheduled_task")
                self.assertEqual(trig_row["addressed"], 1)
                self.assertEqual(trig_row["human"], 1)
                self.assertEqual(trig_row["observed"], 0)
                self.assertTrue(str(trig_row["thread_id"]).startswith(f"scheduled:{task_id}:"))
                self.assertIn("整理我答应别人的事", trig_row["text"])

                # Ticket origin tagging recognizes scheduled_task thread as "定时任务"
                origin_kind, origin_label, *_ = gw._ticket_origin_and_source(
                    {"id": work_id, "threads": [f"momo:{trig_row['thread_id']}"]},
                    linked_run=None,
                )
                self.assertEqual(origin_kind, "scheduled")
                self.assertEqual(origin_label, "定时任务")

                # Outbound delivery on scheduled channel appends chat message AND settles task outcome
                reply_text = "今天答应小王明天中午前发评测报告，另外表盘极简交互值得继续打磨。"
                deliver_resp = gw._deliver_outbound(
                    {
                        "id": f"dsh-out-{work_id}",
                        "kind": "reply",
                        "text": reply_text,
                        "ticket_id": work_id,
                        "channel": {"id": str(trig_row["thread_id"])},
                    }
                )
                self.assertEqual(deliver_resp.status, 200)
                msgs = gw.store.db.execute(
                    "SELECT * FROM messages WHERE role='assistant' ORDER BY seq DESC LIMIT 1"
                ).fetchall()
                self.assertEqual(len(msgs), 1)
                self.assertIn("明天中午前发评测报告", ProductStore._format_message(msgs[0])["content"])

                settled_task = gw.scheduled_tasks.get_task(task_id)
                assert settled_task is not None
                self.assertEqual(settled_task["last_run_status"], "completed")
                self.assertIn("明天中午前发评测报告", settled_task["last_run_summary"])

                # AGY MCP bridge: RO allows list & rejects write (-32003); RW allows mutations and reports not-found cleanly
                ro_list = await handle_mcp_jsonrpc(
                    gw,
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "momo_list_scheduled_tasks", "arguments": {}}},
                    read_only=True,
                )
                self.assertFalse(ro_list["result"]["isError"])
                self.assertEqual(len(json.loads(ro_list["result"]["content"][0]["text"])["tasks"]), 1)

                ro_write = await handle_mcp_jsonrpc(
                    gw,
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "momo_manage_scheduled_task", "arguments": {"op": "delete", "task_id": task_id}},
                    },
                    read_only=True,
                )
                self.assertEqual(ro_write["error"]["code"], -32003)

                rw_missing = await handle_mcp_jsonrpc(
                    gw,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "momo_manage_scheduled_task", "arguments": {"op": "toggle", "task_id": "st_missing"}},
                    },
                    read_only=False,
                )
                self.assertTrue(rw_missing["result"]["isError"])

                rw_toggle = await handle_mcp_jsonrpc(
                    gw,
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "momo_manage_scheduled_task", "arguments": {"op": "toggle", "task_id": task_id, "enabled": False}},
                    },
                    read_only=False,
                )
                self.assertFalse(rw_toggle["result"]["isError"])
                self.assertFalse(json.loads(rw_toggle["result"]["content"][0]["text"])["task"]["enabled"])

                # Delete via momo-cli HTTP seam
                deleted = await asyncio.to_thread(
                    momo_cli._cmd_scheduled_tasks,
                    self.data,
                    argparse.Namespace(action="delete", task_id=task_id),
                )
                self.assertTrue(deleted["ok"])
                self.assertEqual(gw.scheduled_tasks.list_tasks(), [])
        finally:
            gw.store.db.close()
            gw.bridge.db.close()

    async def test_agy_gateway_dispatches_real_worker_and_settles_outcomes(self) -> None:
        with patch("superagent_gateway._allocate_loopback_port", return_value=19897):
            gw = AgyGateway(
                self.data,
                self.conn,
                python_executable=Path(sys.executable),
                base_env=dict(os.environ),
                manage_acp=False,
            )
        self.addCleanup(gw._close_acp_resources)
        self.addCleanup(gw.bridge.db.close)
        self.addCleanup(gw.store.db.close)

        app = gw.create_app()
        app.on_startup.clear()
        app.on_cleanup.clear()
        async with TestClient(TestServer(app)) as client:
            headers = {"Authorization": f"Bearer {gw.api_key}"}
            r_create = await client.post(
                "/momo/v1/scheduled-tasks",
                headers=headers,
                json={
                    "title": "每晚来信",
                    "prompt": "结合今天的录音和记忆给我写一封信，并保存到记忆目录。",
                    "schedule_kind": "daily",
                    "time": "23:00",
                },
            )
            self.assertEqual(r_create.status, 201)
            task_id = (await r_create.json())["task"]["id"]

            seen_scopes: list[str] = []

            def _fake_run_task(self_runner, *, ticket_id, title, scope, **_kwargs):
                seen_scopes.append(scope)
                return WorkerResult(
                    ticket_id=ticket_id,
                    status="completed",
                    summary="已写入晚间来信并整理两条承诺",
                    reply_text="亲爱的你，今天值得记住的两件事是……",
                    worktree_path=gw.dsh_work_dir / ticket_id,
                    trace=WorkerTrace(ticket_id=ticket_id, worktree_path=str(gw.dsh_work_dir / ticket_id), turn_count=1),
                )

            with patch.object(AgyWorkerRunner, "run_task", new=_fake_run_task):
                r_run = await client.post(f"/momo/v1/scheduled-tasks/{task_id}/run", headers=headers, json={})
                self.assertEqual(r_run.status, 202)
                work_id = (await r_run.json())["run"]["run_id"]
                if gw._worker_tasks:
                    await asyncio.gather(*list(gw._worker_tasks))

            self.assertEqual(len(seen_scopes), 1)
            self.assertIn("结合今天的录音和记忆给我写一封信", seen_scopes[0])

            # Check native ConversationWork projection in /momo/v1/conversation/works and /work/{id}
            r_works = await client.get("/momo/v1/conversation/works", headers=headers)
            self.assertEqual(r_works.status, 200)
            works_body = await r_works.json()
            projected_id = f"superagent:{work_id}"
            matched = [w for w in works_body["recent"] if w["id"] == projected_id]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["origin_label"], "定时任务")

            r_detail = await client.get(f"/momo/v1/conversation/work/{projected_id}", headers=headers)
            self.assertEqual(r_detail.status, 200)
            detail_body = await r_detail.json()
            self.assertEqual(detail_body["origin_label"], "定时任务")
            self.assertEqual(detail_body["status"], "completed")

            # Check chat delivery and task outcome
            msgs = gw.store.db.execute("SELECT * FROM messages WHERE role='assistant' ORDER BY seq DESC LIMIT 1").fetchall()
            self.assertEqual(len(msgs), 1)
            self.assertIn("亲爱的你", ProductStore._format_message(msgs[0])["content"])
            settled = gw.scheduled_tasks.get_task(task_id)
            assert settled is not None
            self.assertEqual(settled["last_run_status"], "completed")

            # Cancelled worker settles task status cleanly as "cancelled" (not "failed")
            def _cancelled_run_task(self_runner, *, ticket_id, title, **_kwargs):
                return WorkerResult(
                    ticket_id=ticket_id,
                    status="cancelled",
                    summary="已停止",
                    reply_text="",
                    worktree_path=gw.dsh_work_dir / ticket_id,
                )

            with patch.object(AgyWorkerRunner, "run_task", new=_cancelled_run_task):
                r_run2 = await client.post(f"/momo/v1/scheduled-tasks/{task_id}/run", headers=headers, json={})
                self.assertEqual(r_run2.status, 202)
                if gw._worker_tasks:
                    await asyncio.gather(*list(gw._worker_tasks))

            cancelled_task = gw.scheduled_tasks.get_task(task_id)
            assert cancelled_task is not None
            self.assertEqual(cancelled_task["last_run_status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
