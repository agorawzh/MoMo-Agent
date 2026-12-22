"""Comprehensive unit & integration tests for chat feedback, dual-form choices,
pluggable feedback consolidation, multi-backend hot memory injection, and Phase 3 learned preferences."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[2]
for extra in (
    ROOT / "Apps/MacApp/Runtime",
    ROOT / "Apps/MacApp/Context",
    ROOT / "Apps/MacApp/Access",
    ROOT / "Apps/MacApp/Memory",
    ROOT / "Apps/MacApp/Shared",
    ROOT / "Tests/AgentRuntime",
):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import chat_feedback
from backends.agy.gateway import AgyGateway
from backends.protocols import OneshotResponse
from context_store import ContextStore

_LEGACY_CONFIRM_PREFIX = "我确认授权执行这一项："


def _make_legacy_action_confirm_card(title: str, command: str, grant_id: str) -> str:
    """Build a historical `action_confirm` momo-choices card for defense-in-depth isolation tests."""
    import hashlib

    card_id = "action-confirm-" + hashlib.sha256(grant_id.encode("utf-8")).hexdigest()[:12]
    spec = {
        "id": card_id,
        "kind": "action_confirm",
        "title": f"需要你确认：{title}",
        "options": [
            {
                "id": f"allow-{card_id}",
                "label": f"允许执行：{command}",
                "reply": f"{_LEGACY_CONFIRM_PREFIX}[#{grant_id}] {command}",
            },
            {
                "id": f"deny-{card_id}",
                "label": "暂不执行",
                "reply": f"暂不执行：{command}",
            },
        ],
    }
    return "```momo-choices\n" + json.dumps(spec, ensure_ascii=False) + "\n```"
from conversation_store import ProductStore, _CONVERSATION_SCHEMA_READY_KEYS
import daily_review
from interest_reading import InterestReadingStore
import life_context
from life_pulse import (
    compute_proactive_engagement_feedback,
    compute_proactive_engagement_records,
    format_proactive_feedback_lines,
)
import momo_agent
from momo_memory import MoMoMemory
from rtc_transport import permitted_route
from superagent_gateway import SuperAgentGateway


def _make_gateway(data_dir: Path) -> SuperAgentGateway:
    conn = momo_agent.initialize(data_dir, 19890)
    gw = SuperAgentGateway(
        data_dir,
        conn,
        python_executable=Path(sys.executable),
        base_env={},
        manage_dsh=False,
    )
    gw.dsh_ready = False
    return gw


def _seed_messages(store: ProductStore, *, now: float | None = None) -> tuple[str, str]:
    ts = float(time.time() if now is None else now)
    user_op = str(uuid.uuid4())
    user_id = f"user-{user_op}"
    with store.db:
        store.db.execute(
            "INSERT INTO messages(id, role, content, created_at, operation_id, run_id) VALUES(?,?,?,?,?,?)",
            (user_id, "user", "帮我看一下明天评审要不要同步进日历", ts - 10.0, user_op, "run_momo_" + user_op.replace("-", "")),
        )
    assistant_id = store.append_assistant(
        f"test-asst:{uuid.uuid4().hex}",
        (
            "明天 17:00 日历正好空着，我帮你同步进去？\n\n"
            "```momo-choices\n"
            '{"kind":"decision","topic":"calendar_sync","title":"同步明天 17:00 评审到 Apple 日历？",'
            '"reply":"把明天 17:00 客户 POC 评审加入 Apple 日历","submit_label":"推进","dismiss_label":"不推进"}\n'
            "```"
        ),
        ts,
        run_id="run_momo_" + user_op.replace("-", ""),
    )
    return user_id, assistant_id


class _MockOneshotRunner:
    def __init__(self, payload: dict | str) -> None:
        self.payload = payload
        self.requests: list = []

    def complete(self, request):
        self.requests.append(request)
        if isinstance(self.payload, dict):
            return OneshotResponse(
                text=json.dumps(self.payload, ensure_ascii=False),
                structured=self.payload,
                model="mock-oneshot",
            )
        return OneshotResponse(text=str(self.payload), structured=None, model="mock-oneshot")


class StorageIndexAndQueryPlanTests(unittest.TestCase):
    def test_schema_permissions_cache_and_explain_query_plan_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19891)
            db_path = data / "runtime" / "conversation.sqlite"
            store = ProductStore(db_path, conn_cfg)
            try:
                self.assertEqual(db_path.stat().st_mode & 0o777, 0o600)
                journal_mode = store.db.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(journal_mode).lower(), "wal")

                expected_tables = {
                    "chat_feedback_events",
                    "chat_message_reactions",
                    "chat_choice_states",
                    "feedback_distill_runs",
                    "feedback_revoked_rules",
                    "feedback_preference_proposals",
                    "feedback_learned_rules",
                }
                existing = {
                    r[0]
                    for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                self.assertTrue(expected_tables.issubset(existing))

                # Schema init cache should contain this DB identity.
                st = db_path.stat()
                self.assertIn((str(db_path.resolve()), st.st_dev, st.st_ino), _CONVERSATION_SCHEMA_READY_KEYS)

                # Populate realistic rows so SQLite optimizer picks real indexes.
                now = 1_800_000_000.0
                for idx in range(20):
                    _, aid = _seed_messages(store, now=now + idx)
                    store.record_message_feedback(f"op-set-{idx}", aid, "thumbs_up", now=now + idx + 0.1)
                    if idx % 3 == 0:
                        store.record_message_feedback(f"op-clr-{idx}", aid, None, now=now + idx + 0.2)
                    store.record_choice_decision(
                        f"op-ch-{idx}",
                        aid,
                        "card-0",
                        disposition="decline" if idx % 2 else "proceed",
                        card_topic="calendar_sync",
                        card_title="同步日历",
                        now=now + idx + 0.3,
                    )
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_preference_proposals
                           (id, rule_text, target_file, category, source_tag, evidence_quote, signature, status, created_at)
                           VALUES('p1','测试规则','LEARNINGS.md','thumb','来自赞成','摘录','sig_p1','pending',?)""",
                        (now,),
                    )
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules
                           (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                            hit_count, distinct_days, last_evidenced_at, user_edited, created_at, updated_at)
                           VALUES('r1','sig_r1','测试活跃规则','LEARNINGS.md','thumb','active','来自赞成','摘录',2,2,?,0,?,?)""",
                        (now, now, now),
                    )

                queries = [
                    (
                        "SELECT seq, operation_id FROM chat_feedback_events WHERE distilled_at IS NULL ORDER BY seq",
                        (),
                        "chat_feedback_events_undistilled",
                    ),
                    (
                        "SELECT seq, event_type FROM chat_feedback_events WHERE message_id = ? ORDER BY seq",
                        ("assistant-x",),
                        "chat_feedback_events_msg",
                    ),
                    (
                        "SELECT message_id, created_at FROM chat_feedback_events WHERE event_type='reaction_cleared' AND created_at > ?",
                        (now,),
                        "chat_feedback_events_cleared_created",
                    ),
                    (
                        "SELECT message_id, reaction, updated_at FROM chat_message_reactions WHERE updated_at > ?",
                        (now,),
                        "chat_message_reactions_updated",
                    ),
                    (
                        "SELECT * FROM chat_choice_states WHERE message_id IN (?, ?)",
                        ("assistant-a", "assistant-b"),
                        "sqlite_autoindex_chat_choice_states",
                    ),
                    (
                        "SELECT * FROM chat_choice_states WHERE updated_at > ?",
                        (now,),
                        "chat_choice_states_updated",
                    ),
                    (
                        "SELECT * FROM feedback_preference_proposals WHERE status='pending' ORDER BY created_at DESC",
                        (),
                        "feedback_proposals_status_created",
                    ),
                    (
                        "SELECT * FROM feedback_learned_rules WHERE status='active' ORDER BY updated_at DESC",
                        (),
                        "feedback_learned_rules_status_updated",
                    ),
                ]
                for sql, params, expected_index in queries:
                    with self.subTest(expected_index=expected_index):
                        plan_rows = store.db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                        plan_text = " | ".join(str(r["detail"]) for r in plan_rows)
                        self.assertIn(expected_index, plan_text, f"Expected index {expected_index} in plan: {plan_text}")
                        self.assertNotIn("SCAN chat_feedback_events\n", plan_text)
                        self.assertNotIn("SCAN chat_choice_states ", plan_text)
            finally:
                store.db.close()


class GatewayChatFeedbackIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "Agent"
        self.gw = _make_gateway(self.data)
        self.app = self.gw.create_app()
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.headers = {"Authorization": f"Bearer {self.gw.api_key}", "X-MoMo-Device": "iphone-test"}

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.gw.store.db.close()
        self.gw.bridge.db.close()
        self._tmp.cleanup()

    async def test_feedback_set_clear_idempotency_snapshot_page_and_ephemeral_sse(self) -> None:
        user_id, asst_id = _seed_messages(self.gw.store)
        cursor_before = self.gw.store.events.cursor

        # Subscribe to ephemeral domain events.
        ephemeral_events: list[tuple[str, dict]] = []
        orig_pub = self.gw.store.events.publish_ephemeral

        def _capture(kind, payload):
            ephemeral_events.append((kind, payload))
            return orig_pub(kind, payload)

        self.gw.store.events.publish_ephemeral = _capture

        # 404 on unknown message, 400 on user message.
        r404 = await self.client.post(
            "/momo/v1/conversation/feedback",
            headers={**self.headers, "Idempotency-Key": "op-missing"},
            json={"message_id": "assistant-does-not-exist", "reaction": "thumbs_up"},
        )
        self.assertEqual(r404.status, 404)

        r400 = await self.client.post(
            "/momo/v1/conversation/feedback",
            headers={**self.headers, "Idempotency-Key": "op-user-msg"},
            json={"message_id": user_id, "reaction": "thumbs_up"},
        )
        self.assertEqual(r400.status, 400)

        # Set thumbs_up using Idempotency-Key header fallback.
        r1 = await self.client.post(
            "/momo/v1/conversation/feedback",
            headers={**self.headers, "Idempotency-Key": "op-fb-1"},
            json={"message_id": asst_id, "reaction": "thumbs_up"},
        )
        self.assertEqual(r1.status, 200)
        body1 = await r1.json()
        self.assertTrue(body1["ok"])
        self.assertTrue(body1["changed"])
        self.assertFalse(body1["idempotent"])
        self.assertEqual(body1["reaction"], "thumbs_up")
        t_after_set = body1["updated_at"]

        # Persistent SSE cursor must NOT increment (R3 backward compatibility); ephemeral resource.changed fires!
        self.assertEqual(self.gw.store.events.cursor, cursor_before)
        self.assertIn(("resource.changed", {"resource": "chat_feedback"}), ephemeral_events)

        # Idempotent replay with same operation_id.
        r1_dup = await self.client.post(
            "/momo/v1/conversation/feedback",
            headers=self.headers,
            json={"operation_id": "op-fb-1", "message_id": asst_id, "reaction": "thumbs_up"},
        )
        self.assertEqual(r1_dup.status, 200)
        self.assertTrue((await r1_dup.json())["idempotent"])

        # Conflicting replay with same operation_id -> 409.
        r1_conflict = await self.client.post(
            "/momo/v1/conversation/feedback",
            headers=self.headers,
            json={"operation_id": "op-fb-1", "message_id": asst_id, "reaction": None},
        )
        self.assertEqual(r1_conflict.status, 409)

        # live_snapshot and ProductStore.page embed message_feedback cleanly (0 extra RTT).
        snap_resp = await self.client.get("/momo/v1/conversation/snapshot", headers=self.headers)
        self.assertEqual(snap_resp.status, 200)
        snap = await snap_resp.json()
        self.assertEqual(snap["message_feedback"].get(asst_id), "thumbs_up")
        self.assertEqual(snap["messages"]["message_feedback"].get(asst_id), "thumbs_up")

        page = self.gw.store.page(after=0, limit=50)
        self.assertEqual(page["message_feedback"].get(asst_id), "thumbs_up")

        # Clear thumbs_up and check incremental GET /feedback?after_ts=...
        r_clear = await self.client.post(
            "/momo/v1/conversation/feedback",
            headers=self.headers,
            json={"operation_id": "op-fb-clear", "message_id": asst_id, "reaction": None},
        )
        self.assertEqual(r_clear.status, 200)
        clear_body = await r_clear.json()
        self.assertTrue(clear_body["changed"])
        self.assertIsNone(clear_body["reaction"])

        inc_resp = await self.client.get(
            f"/momo/v1/conversation/feedback?after_ts={t_after_set}",
            headers=self.headers,
        )
        self.assertEqual(inc_resp.status, 200)
        inc = await inc_resp.json()
        self.assertNotIn(asst_id, inc["message_feedback"])
        self.assertIn(asst_id, inc["cleared_message_ids"])

    async def test_choice_proceed_atomic_reply_lock_decline_zero_reply_and_reason_update(self) -> None:
        _, asst_proceed = _seed_messages(self.gw.store)
        _, asst_decline = _seed_messages(self.gw.store)

        # 1. Proceed with send_reply=True atomically locks card AND enqueues user message with deterministic uuid5.
        op_proceed = "op-choice-proceed-1"
        expected_reply_op = str(uuid.uuid5(uuid.NAMESPACE_URL, f"choice-reply:{op_proceed}"))
        r_proc = await self.client.post(
            "/momo/v1/conversation/choices/respond",
            headers={**self.headers, "Idempotency-Key": op_proceed},
            json={
                "message_id": asst_proceed,
                "card_key": "card-0",
                "card_id": "prop_cal_1",
                "card_kind": "decision",
                "card_topic": "calendar_sync",
                "card_title": "同步明天评审到日历",
                "disposition": "proceed",
                "selected_option_ids": ["proceed"],
                "selected_labels": ["推进"],
                "reply_text": "把明天 17:00 客户 POC 评审加入 Apple 日历",
                "send_reply": True,
            },
        )
        self.assertEqual(r_proc.status, 200)
        body_proc = await r_proc.json()
        self.assertTrue(body_proc["ok"])
        self.assertFalse(body_proc["already_decided"])
        self.assertEqual(body_proc["choice_state"]["status"], "submitted")
        self.assertEqual(body_proc["choice_state"]["reply_message_id"], f"user-{expected_reply_op}")
        self.assertIsNotNone(body_proc["run"])
        self.assertEqual(body_proc["run"]["message_id"], f"user-{expected_reply_op}")

        # Same operation_id replay -> idempotent, zero duplicate inputs/chat_runs.
        r_proc_replay = await self.client.post(
            "/momo/v1/conversation/choices/respond",
            headers=self.headers,
            json={
                "operation_id": op_proceed,
                "message_id": asst_proceed,
                "card_key": "card-0",
                "disposition": "proceed",
                "reply_text": "把明天 17:00 客户 POC 评审加入 Apple 日历",
                "send_reply": True,
            },
        )
        self.assertEqual(r_proc_replay.status, 200)
        replay_body = await r_proc_replay.json()
        self.assertTrue(replay_body["idempotent"])
        self.assertEqual(replay_body["run"]["run_id"], body_proc["run"]["run_id"])
        self.assertEqual(self.gw.store.db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0], 1)
        self.assertEqual(self.gw.bridge.db.execute("SELECT COUNT(*) FROM chat_runs").fetchone()[0], 1)

        # Different operation_id on locked card -> returns already_decided=True, zero new reply.
        r_locked = await self.client.post(
            "/momo/v1/conversation/choices/respond",
            headers=self.headers,
            json={
                "operation_id": "op-choice-proceed-different",
                "message_id": asst_proceed,
                "card_key": "card-0",
                "disposition": "decline",
            },
        )
        self.assertEqual(r_locked.status, 200)
        locked_body = await r_locked.json()
        self.assertTrue(locked_body["already_decided"])
        self.assertEqual(locked_body["choice_state"]["status"], "submitted")
        self.assertIsNone(locked_body["run"])
        self.assertEqual(self.gw.store.db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0], 1)

        # 2. Decline: locks card, ZERO inputs / ZERO chat_runs created.
        r_dec = await self.client.post(
            "/momo/v1/conversation/choices/respond",
            headers=self.headers,
            json={
                "operation_id": "op-choice-dec-1",
                "message_id": asst_decline,
                "card_key": "card-0",
                "card_kind": "decision",
                "card_topic": "weekly_digest",
                "card_title": "自动生成周报草稿？",
                "disposition": "decline",
                "selected_labels": ["不推进"],
            },
        )
        self.assertEqual(r_dec.status, 200)
        dec_body = await r_dec.json()
        self.assertEqual(dec_body["choice_state"]["status"], "declined")
        self.assertIsNone(dec_body["run"])
        self.assertEqual(self.gw.store.db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0], 1)
        self.assertEqual(self.gw.bridge.db.execute("SELECT COUNT(*) FROM chat_runs").fetchone()[0], 1)

        # Post-decline update_reason=True updates reason and appends choice_reason_updated without creating inputs.
        r_reason = await self.client.post(
            "/momo/v1/conversation/choices/respond",
            headers=self.headers,
            json={
                "operation_id": "op-choice-reason-1",
                "message_id": asst_decline,
                "card_key": "card-0",
                "update_reason": True,
                "reason": "周报类我自己写，不用自动推送草稿",
            },
        )
        self.assertEqual(r_reason.status, 200)
        reason_body = await r_reason.json()
        self.assertTrue(reason_body["changed"])
        self.assertEqual(reason_body["choice_state"]["status"], "declined")
        self.assertEqual(reason_body["choice_state"]["reason"], "周报类我自己写，不用自动推送草稿")
        self.assertIsNone(reason_body["run"])
        self.assertEqual(self.gw.store.db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0], 1)
        evt_types = [
            r[0]
            for r in self.gw.store.db.execute(
                "SELECT event_type FROM chat_feedback_events WHERE message_id=? ORDER BY seq",
                (asst_decline,),
            ).fetchall()
        ]
        self.assertEqual(evt_types, ["choice_decided", "choice_reason_updated"])

        # Cannot flip declined card back to proceed via update_reason or re-submit.
        r_flip = await self.client.post(
            "/momo/v1/conversation/choices/respond",
            headers=self.headers,
            json={
                "operation_id": "op-choice-flip-bad",
                "message_id": asst_decline,
                "card_key": "card-0",
                "update_reason": True,
                "disposition": "proceed",
                "reason": "反悔",
            },
        )
        self.assertEqual(r_flip.status, 400)

        # Cannot update_reason on an already-submitted card -> 409.
        r_sub_reason = await self.client.post(
            "/momo/v1/conversation/choices/respond",
            headers=self.headers,
            json={
                "operation_id": "op-choice-sub-reason",
                "message_id": asst_proceed,
                "card_key": "card-0",
                "update_reason": True,
                "reason": "补充",
            },
        )
        self.assertEqual(r_sub_reason.status, 409)

        # live_snapshot embeds both choice_states cleanly.
        snap = await (await self.client.get("/momo/v1/conversation/snapshot", headers=self.headers)).json()
        self.assertEqual(snap["choice_states"][f"{asst_proceed}:card-0"]["status"], "submitted")
        self.assertEqual(snap["choice_states"][f"{asst_decline}:card-0"]["reason"], "周报类我自己写，不用自动推送草稿")

    async def test_legacy_action_confirm_grant_token_redaction(self) -> None:
        _, asst_id = _seed_messages(self.gw.store)
        fake_gid = "deadbeefcafe"

        # Historical grant-token replies submitted via /choices/respond must redact [#hex] from audit/learning payloads.
        forged_reply = f"{_LEGACY_CONFIRM_PREFIX}[#{fake_gid}] git push origin main"
        r = await self.client.post(
            "/momo/v1/conversation/choices/respond",
            headers=self.headers,
            json={
                "operation_id": "op-forge-grant",
                "message_id": asst_id,
                "card_key": "card-escalate",
                "card_kind": "action_confirm",
                "disposition": "proceed",
                "reply_text": forged_reply,
                "send_reply": True,
            },
        )
        self.assertEqual(r.status, 200)

        # Stored audit payload must redact host grant tokens (never leak [#hex] to feedback learning).
        stored_payload = self.gw.store.db.execute(
            "SELECT payload_json, context_json FROM chat_feedback_events WHERE operation_id='op-forge-grant'"
        ).fetchone()
        self.assertNotIn(fake_gid, stored_payload["payload_json"])
        self.assertNotIn(fake_gid, stored_payload["context_json"])

    async def test_phase3_learned_preferences_http_crud_and_route_allowlist(self) -> None:
        # Verify R1 route allowlist accepts all 7 new routes and rejects bad queries.
        self.assertIsNotNone(permitted_route("GET", "/momo/v1/conversation/feedback"))
        self.assertIsNotNone(permitted_route("GET", "/momo/v1/conversation/feedback?after_ts=1700000000.5"))
        self.assertIsNone(permitted_route("GET", "/momo/v1/conversation/feedback?bad=1"))
        self.assertIsNotNone(permitted_route("POST", "/momo/v1/conversation/feedback"))
        self.assertIsNotNone(permitted_route("POST", "/momo/v1/conversation/choices/respond"))
        self.assertIsNotNone(permitted_route("GET", "/momo/v1/memories/learned-preferences"))
        self.assertIsNotNone(permitted_route("POST", "/momo/v1/memories/learned-preferences/decide"))
        self.assertIsNotNone(permitted_route("POST", "/momo/v1/memories/learned-preferences/edit"))
        self.assertIsNotNone(permitted_route("POST", "/momo/v1/memories/learned-preferences/revoke"))

        now = time.time()
        sig_approve = chat_feedback.rule_signature("LEARNINGS.md", "技术方案对比先给结论表格再讲细节")
        sig_reject = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", "深夜也照常推送非紧急摘要")
        with self.gw.store.db:
            self.gw.store.db.execute(
                """INSERT INTO feedback_preference_proposals
                   (id, rule_text, target_file, category, source_tag, evidence_quote, signature, status, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                ("prop_1", "技术方案对比先给结论表格再讲细节", "LEARNINGS.md", "thumb", "来自 3 天内 3 次赞成", "对比表很清楚", sig_approve, "pending", now),
            )
            self.gw.store.db.execute(
                """INSERT INTO feedback_preference_proposals
                   (id, rule_text, target_file, category, source_tag, evidence_quote, signature, status, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                ("prop_2", "深夜也照常推送非紧急摘要", "PROACTIVE_PREFERENCES.md", "decision", "来自测试提案", "摘录", sig_reject, "pending", now - 1),
            )

        # List pending proposals.
        listed = await (await self.client.get("/momo/v1/memories/learned-preferences", headers=self.headers)).json()
        self.assertEqual(listed["counts"]["pending"], 2)
        self.assertEqual(listed["counts"]["active"], 0)

        # Approve prop_1 -> writes to LEARNINGS.md + active side table.
        r_app = await self.client.post(
            "/momo/v1/memories/learned-preferences/decide",
            headers=self.headers,
            json={"proposal_id": "prop_1", "action": "approve"},
        )
        self.assertEqual(r_app.status, 200)
        app_body = await r_app.json()
        self.assertTrue(app_body["changed"])
        rule_id = app_body["item"]["id"]
        learnings_text = (MoMoMemory(self.data).memories_dir / "LEARNINGS.md").read_text(encoding="utf-8")
        self.assertIn("技术方案对比先给结论表格再讲细节", learnings_text)
        self.assertIn(f"<!-- momo-fb:{rule_id} -->", learnings_text)

        # Reject prop_2 -> writes tombstone in feedback_revoked_rules.
        r_rej = await self.client.post(
            "/momo/v1/memories/learned-preferences/decide",
            headers=self.headers,
            json={"proposal_id": "prop_2", "action": "reject"},
        )
        self.assertEqual(r_rej.status, 200)
        revoked_row = self.gw.store.db.execute(
            "SELECT * FROM feedback_revoked_rules WHERE signature=?",
            (sig_reject,),
        ).fetchone()
        self.assertIsNotNone(revoked_row)

        # Edit active rule -> sets user_edited=True, source_tag='已编辑', syncs LEARNINGS.md.
        r_edit = await self.client.post(
            "/momo/v1/memories/learned-preferences/edit",
            headers=self.headers,
            json={"rule_id": rule_id, "rule_text": "架构对比统一先用 3 行表格给结论"},
        )
        self.assertEqual(r_edit.status, 200)
        edit_body = await r_edit.json()
        self.assertTrue(edit_body["item"]["user_edited"])
        self.assertEqual(edit_body["item"]["source_tag"], "已编辑")
        learnings_after_edit = (MoMoMemory(self.data).memories_dir / "LEARNINGS.md").read_text(encoding="utf-8")
        self.assertIn("架构对比统一先用 3 行表格给结论", learnings_after_edit)
        self.assertNotIn("技术方案对比先给结论表格再讲细节", learnings_after_edit)

        # Revoke (forget) -> removes from LEARNINGS.md + adds tombstone.
        r_rev = await self.client.post(
            "/momo/v1/memories/learned-preferences/revoke",
            headers=self.headers,
            json={"rule_id": rule_id, "restore": False},
        )
        self.assertEqual(r_rev.status, 200)
        self.assertEqual((await r_rev.json())["item"]["status"], "revoked")
        learnings_after_rev = (MoMoMemory(self.data).memories_dir / "LEARNINGS.md").read_text(encoding="utf-8")
        self.assertNotIn("架构对比统一先用 3 行表格给结论", learnings_after_rev)

        # Restore (undo) -> clears tombstone + restores into LEARNINGS.md + active.
        r_res = await self.client.post(
            "/momo/v1/memories/learned-preferences/revoke",
            headers=self.headers,
            json={"rule_id": rule_id, "restore": True},
        )
        self.assertEqual(r_res.status, 200)
        res_body = await r_res.json()
        self.assertTrue(res_body["restored"])
        self.assertEqual(res_body["item"]["status"], "active")
        learnings_after_res = (MoMoMemory(self.data).memories_dir / "LEARNINGS.md").read_text(encoding="utf-8")
        self.assertIn("架构对比统一先用 3 行表格给结论", learnings_after_res)

    async def test_live_sse_domain_invalidation_and_agy_gateway_route_parity(self) -> None:
        # R2-P1-1: SuperAgent /v1/capabilities must declare features.chat_feedback=True identically to AgyGateway
        # and /momo/v1/conversation capabilities so Android/iOS both enable chat feedback on the default backend.
        sa_caps_resp = await self.client.get("/v1/capabilities", headers=self.headers)
        self.assertEqual(sa_caps_resp.status, 200)
        sa_caps = await sa_caps_resp.json()
        self.assertIs(sa_caps["features"].get("chat_feedback"), True)
        sa_conv_resp = await self.client.get("/momo/v1/conversation", headers=self.headers)
        self.assertEqual(sa_conv_resp.status, 200)
        sa_conv = await sa_conv_resp.json()
        self.assertIs(sa_conv["capabilities"].get("chat_feedback"), True)

        _, asst_id = _seed_messages(self.gw.store)
        async with self.client.get(
            "/momo/v1/conversation/subscribe?after=0&domains=1",
            headers=self.headers,
        ) as sse_resp:
            self.assertEqual(sse_resp.status, 200)
            # Trigger feedback write concurrently while SSE stream is open.
            post_resp = await self.client.post(
                "/momo/v1/conversation/feedback",
                headers=self.headers,
                json={"operation_id": "op-sse-live", "message_id": asst_id, "reaction": "thumbs_up"},
            )
            self.assertEqual(post_resp.status, 200)
            seen_chat_feedback = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                chunk = await asyncio.wait_for(sse_resp.content.readline(), timeout=2.0)
                line = chunk.decode("utf-8", errors="ignore")
                if '"chat_feedback"' in line:
                    seen_chat_feedback = True
                    break
            self.assertTrue(seen_chat_feedback, "Expected ephemeral resource.changed chat_feedback on SSE stream")

        # Verify AgyGateway inherits all 7 new routes identically.
        with tempfile.TemporaryDirectory() as agy_tmp:
            agy_data = Path(agy_tmp) / "Agent"
            agy_conn = momo_agent.initialize(agy_data, 19897)
            agy_gw = AgyGateway(
                agy_data,
                agy_conn,
                python_executable=Path(sys.executable),
                base_env={},
                manage_acp=False,
            )
            agy_app = agy_gw.create_app()
            agy_server = TestServer(agy_app)
            agy_client = TestClient(agy_server)
            await agy_client.start_server()
            try:
                agy_headers = {"Authorization": f"Bearer {agy_gw.api_key}"}
                caps = await (await agy_client.get("/v1/capabilities", headers=agy_headers)).json()
                self.assertTrue(caps["features"].get("chat_feedback"))
                lp = await agy_client.get("/momo/v1/memories/learned-preferences", headers=agy_headers)
                self.assertEqual(lp.status, 200)
                fb = await agy_client.get("/momo/v1/conversation/feedback", headers=agy_headers)
                self.assertEqual(fb.status, 200)
            finally:
                await agy_client.close()
                agy_gw.store.db.close()
                agy_gw.bridge.db.close()


class AggregatorConsolidatorAndDreamTests(unittest.TestCase):
    def test_signal_registry_and_all_six_anti_drift_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19892)
            store = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            now = 1_800_500_000.0
            day1 = now - 3 * 86400
            day2 = now - 1 * 86400
            day3 = now - 3600
            try:
                # 1. Cancelled thumbs-up -> MUST be completely excluded (Guardrail 1).
                _, m_cancel = _seed_messages(store, now=day2)
                store.record_message_feedback("op-c-set", m_cancel, "thumbs_up", now=day2 + 1)
                store.record_message_feedback("op-c-clr", m_cancel, None, now=day2 + 2)

                # 2. Single reasonless thumbs-up on proactive -> observing only (Guardrail 2).
                m_single_pro = store.append_assistant("superagent:pro1", "提醒会议", day3, run_id="run_proactive_abc1234567890123")
                store.record_message_feedback("op-single-pro", m_single_pro, "thumbs_up", now=day3 + 1)

                # 3. Cross-day thumbs-up on chat (2 distinct days, 2 hits) -> promotion eligible!
                _, m_chat1 = _seed_messages(store, now=day1)
                _, m_chat2 = _seed_messages(store, now=day2)
                store.record_message_feedback("op-chat-1", m_chat1, "thumbs_up", now=day1 + 5)
                store.record_message_feedback("op-chat-2", m_chat2, "thumbs_up", now=day2 + 5)

                # 4. Single reasonless decline -> instance_decline, NEVER promoted (Guardrail 3).
                _, m_inst_dec = _seed_messages(store, now=day3)
                store.record_choice_decision(
                    "op-inst-dec",
                    m_inst_dec,
                    "card-0",
                    disposition="decline",
                    card_topic="one_off_meeting",
                    card_title="是否调整周三例会",
                    now=day3 + 2,
                )

                # 5. Repeated cross-day declines on same topic (3 hits across 3 days) -> gentle_throttle!
                for i, ts_i in enumerate((day1, day2, day3)):
                    _, mid_i = _seed_messages(store, now=ts_i)
                    store.record_choice_decision(
                        f"op-rep-dec-{i}",
                        mid_i,
                        "card-0",
                        disposition="decline",
                        card_topic="battery_alert",
                        card_title="手表电量偏低提醒",
                        now=ts_i + 10,
                    )

                # 6. Single decline WITH explicit reason -> immediately promotion eligible!
                _, m_reason = _seed_messages(store, now=day3)
                store.record_choice_decision(
                    "op-reason-dec",
                    m_reason,
                    "card-0",
                    disposition="decline",
                    card_topic="weekly_report",
                    card_title="起草本周周报",
                    reason="周报我自己整理，不要主动提醒起草周报",
                    now=day3 + 20,
                )

                # Seed ReadingTodoFeedbackSource & SpeakerProposalFeedbackSource to verify unified bus.
                ir_store = InterestReadingStore(data)
                with closing(ir_store._connect()) as iconn, iconn:
                    iconn.execute(
                        """INSERT INTO reading_feedback(day, item_id, title, url, canonical_url, topic_slug, action, created_at)
                           VALUES('2026-12-10','r1','AI Systems','https://example.com','https://example.com','ai-sys','saved',?)""",
                        (day2,),
                    )
                cstore = ContextStore(data / "context")
                try:
                    with cstore.write():
                        cstore.db.execute(
                            """INSERT INTO speaker_proposals(fingerprint, source_id, source_stamp, payload, state, created)
                               VALUES('fp1','src1','rev1',?,'applied',?)""",
                            (json.dumps({"to_speaker": "小明", "importance": "recurring"}), day2),
                        )
                finally:
                    cstore.close()
            finally:
                store.db.close()

            signals = chat_feedback.DEFAULT_SIGNAL_REGISTRY.collect_all(
                data, since_ts=now - 30 * 86400, now_ts=now
            )
            sources_seen = {s.source for s in signals}
            self.assertEqual(sources_seen, {"chat", "reading_todo", "speaker_proposal"})
            # Guardrail 1: cancelled message absent.
            self.assertNotIn(m_cancel, {s.message_id for s in signals})

            report = chat_feedback.FeedbackAggregator().aggregate(signals, now_ts=now, since_ts=now - 30 * 86400)
            # Single reasonless thumbs-up strictly in observing_items (semantic bucket, not generic style:proactive).
            self.assertTrue(
                any(b.topic.startswith("thumb:proactive:") and b.observing_only for b in report.observing_items)
            )
            self.assertFalse(any(b.topic.startswith("thumb:proactive:") for b in report.promotion_candidates))
            # Cross-day chat thumbs-up on same semantic bucket promoted (to pending proposal, never direct active).
            self.assertTrue(
                any(b.topic.startswith("thumb:chat:") and b.distinct_days == 2 for b in report.promotion_candidates)
            )
            # Single reasonless decline marked instance_decline.
            self.assertTrue(any(b.topic == "one_off_meeting" and b.instance_decline for b in report.instance_declines))
            self.assertFalse(any(b.topic == "one_off_meeting" for b in report.promotion_candidates))
            # 3x cross-day decline topic -> gentle_throttle.
            self.assertTrue(any(b.topic == "battery_alert" and b.gentle_throttle for b in report.repeated_decline_topics))
            # Explicit-reason decline -> promotion candidate with high priority tier.
            reason_bucket = next(b for b in report.promotion_candidates if b.topic == "weekly_report")
            self.assertEqual(reason_bucket.priority_tier, chat_feedback.SIGNAL_PRIORITY["choice_decline_reason"])

            # Verify 14-day half-life time decay: 14 days old has half the weight of fresh signal.
            fresh_sig = chat_feedback.FeedbackSignal(
                source="chat", signal_type="thumbs_up", disposition="positive", topic="decay_a",
                summary="a", reason="", context_excerpt="", created_at=now, day_key="2026-12-14", weight=1.0,
            )
            old_sig = chat_feedback.FeedbackSignal(
                source="chat", signal_type="thumbs_up", disposition="positive", topic="decay_b",
                summary="b", reason="", context_excerpt="", created_at=now - 14 * 86400, day_key="2026-11-30", weight=1.0,
            )
            decay_report = chat_feedback.FeedbackAggregator().aggregate([fresh_sig, old_sig], now_ts=now)
            by_topic = {b.topic: b for b in decay_report.observing_items}
            self.assertAlmostEqual(by_topic["decay_b"].decayed_score / by_topic["decay_a"].decayed_score, 0.5, places=2)

    def test_consolidator_mock_tombstone_anti_resurrection_user_edit_immunity_and_45d_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19893)
            store = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            now = 1_800_600_000.0
            try:
                # Seed 5 effective events across 2 days (meets >=5 idle trigger) + explicit reason.
                for i in range(4):
                    ts_i = now - (2 * 86400 if i < 2 else 900) + i
                    _, mid = _seed_messages(store, now=ts_i)
                    store.record_message_feedback(f"op-t-{i}", mid, "thumbs_up", now=ts_i + 1)
                _, mid_r = _seed_messages(store, now=now - 800)
                store.record_choice_decision(
                    "op-r-1",
                    mid_r,
                    "card-0",
                    disposition="decline",
                    card_topic="weekly_report",
                    card_title="生成周报",
                    reason="周报类不用自动推草稿",
                    now=now - 790,
                )
            finally:
                store.db.close()

            consolidator = chat_feedback.FeedbackConsolidator()
            # Not idle if now is too close to last message; idle after >=10min.
            self.assertFalse(consolidator.should_run(data, now_ts=now - 700))
            self.assertTrue(consolidator.should_run(data, now_ts=now))

            # Pre-seed a revoked rule tombstone and a user-edited rule to verify guardrails 4 & 5.
            revoked_text = "每次都输出三段总结"
            revoked_sig = chat_feedback.rule_signature("LEARNINGS.md", revoked_text)
            with closing(chat_feedback._open_conversation_db(data)) as cdb, cdb:
                cdb.execute(
                    "INSERT INTO feedback_revoked_rules(signature, rule_text, target_file, revoked_at) VALUES(?,?,?,?)",
                    (revoked_sig, revoked_text, "LEARNINGS.md", now - 3600),
                )
                cdb.execute(
                    """INSERT INTO feedback_learned_rules
                       (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                        hit_count, distinct_days, last_evidenced_at, user_edited, created_at, updated_at)
                       VALUES('rule_user_keep', ?, '用户手改的不可覆写规则', 'LEARNINGS.md', 'thumb', 'active',
                              '已编辑', '', 2, 2, ?, 1, ?, ?)""",
                    (chat_feedback.rule_signature("LEARNINGS.md", "用户手改的不可覆写规则"), now - 60 * 86400, now - 60 * 86400, now - 60 * 86400),
                )
                cdb.execute(
                    """INSERT INTO feedback_learned_rules
                       (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                        hit_count, distinct_days, last_evidenced_at, user_edited, created_at, updated_at)
                       VALUES('rule_old_stale', ?, '超过 45 天无佐证的旧推断规则', 'LEARNINGS.md', 'thumb', 'active',
                              '来自旧赞成', '', 2, 2, ?, 0, ?, ?)""",
                    (chat_feedback.rule_signature("LEARNINGS.md", "超过 45 天无佐证的旧推断规则"), now - 50 * 86400, now - 50 * 86400, now - 50 * 86400),
                )
            chat_feedback._upsert_rule_in_markdown(
                data, target_file="LEARNINGS.md", rule_id="rule_user_keep",
                rule_text="用户手改的不可覆写规则", source_tag="已编辑",
            )
            chat_feedback._upsert_rule_in_markdown(
                data, target_file="LEARNINGS.md", rule_id="rule_old_stale",
                rule_text="超过 45 天无佐证的旧推断规则", source_tag="来自旧赞成",
            )

            # Discover exact host bucket keys for mock LLM ops (P1-4 per-bucket guardrail).
            pre_signals = chat_feedback.DEFAULT_SIGNAL_REGISTRY.collect_all(
                data, since_ts=now - 30 * 86400, now_ts=now
            )
            pre_report = chat_feedback.FeedbackAggregator().aggregate(pre_signals, now_ts=now)
            thumb_bucket_key = next(b.key for b in pre_report.promotion_candidates if b.category == "thumb")
            reason_bucket_key = next(b.key for b in pre_report.promotion_candidates if b.topic == "weekly_report")

            mock_runner = _MockOneshotRunner(
                {
                    "operations": [
                        # Should be BLOCKED by tombstone (Guardrail 5).
                        {
                            "op": "add_proposal",
                            "bucket_key": thumb_bucket_key,
                            "rule_text": revoked_text,
                            "target_file": "LEARNINGS.md",
                            "category": "thumb",
                            "source_tag": "来自赞成",
                            "evidence_quote": "test",
                        },
                        # High-impact style proposal -> pending proposal for user Remember/Ignore.
                        {
                            "op": "add_proposal",
                            "bucket_key": thumb_bucket_key,
                            "rule_text": "复杂方案先给精简结论表再展开细节",
                            "target_file": "LEARNINGS.md",
                            "category": "thumb",
                            "source_tag": "来自 2 天内 4 次赞成",
                            "evidence_quote": "结论表清楚",
                        },
                        # Explicit-reason decline -> atomic direct write to PROACTIVE_PREFERENCES.md.
                        {
                            "op": "add_proposal",
                            "bucket_key": reason_bucket_key,
                            "rule_text": "周报类事项由用户自行整理，不主动推送周报草稿",
                            "target_file": "PROACTIVE_PREFERENCES.md",
                            "category": "decision",
                            "explicit_reason": True,
                            "source_tag": "来自不推进说明",
                            "evidence_quote": "周报类不用自动推草稿",
                        },
                        # Attempting to weaken user_edited rule -> BLOCKED (Guardrail 4).
                        {
                            "op": "weaken_rule",
                            "bucket_key": reason_bucket_key,
                            "rule_id": "rule_user_keep",
                            "reason": "auto weaken attempt",
                        },
                    ]
                }
            )

            res = consolidator.consolidate(data, now_ts=now, oneshot_runner=mock_runner)
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["proposals_added"], 1)
            self.assertEqual(res["rules_updated"], 1)
            self.assertEqual(res["skipped_guardrail"], 2)
            self.assertEqual(len(mock_runner.requests), 1)

            # Verify 45-day stale unedited rule moved to cold archive while user_edited rule remained active!
            learnings_md = (MoMoMemory(data).memories_dir / "LEARNINGS.md").read_text(encoding="utf-8")
            hot_learnings = chat_feedback.extract_hot_learnings(learnings_md)
            self.assertIn("用户手改的不可覆写规则", hot_learnings)
            self.assertNotIn("超过 45 天无佐证的旧推断规则", hot_learnings)
            self.assertIn("## 历史归档", learnings_md)
            self.assertIn("超过 45 天无佐证的旧推断规则", learnings_md)

            # Verify explicit-reason rule synced to PROACTIVE_PREFERENCES.md.
            prefs_md = (MoMoMemory(data).memories_dir / "PROACTIVE_PREFERENCES.md").read_text(encoding="utf-8")
            self.assertIn("周报类事项由用户自行整理，不主动推送周报草稿", prefs_md)

            # Verify pending proposal exists and revoked rule was NOT resurrected.
            listed = chat_feedback.list_learned_preferences(data, now_ts=now)
            self.assertEqual(len(listed["pending_proposals"]), 1)
            self.assertEqual(listed["pending_proposals"][0]["rule_text"], "复杂方案先给精简结论表再展开细节")

            # Verify user manually deleting managed rule from Markdown (while keeping block bounds intact) writes tombstone!
            updated_prefs = "\n".join(
                ln for ln in prefs_md.splitlines() if "周报类事项由用户自行整理" not in ln
            )
            (MoMoMemory(data).memories_dir / "PROACTIVE_PREFERENCES.md").write_text(
                updated_prefs + "\n", encoding="utf-8"
            )
            sync_res = chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 60)
            self.assertEqual(sync_res["revoked"], 1)
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                tomb = cdb.execute(
                    "SELECT 1 FROM feedback_revoked_rules WHERE signature=?",
                    (chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", "周报类事项由用户自行整理，不主动推送周报草稿"),),
                ).fetchone()
                self.assertIsNotNone(tomb)
                # Verify all events were marked distilled_at IS NOT NULL.
                undist = cdb.execute("SELECT COUNT(*) FROM chat_feedback_events WHERE distilled_at IS NULL").fetchone()[0]
                self.assertEqual(undist, 0)

    def test_dream_synergy_readonly_context_single_writer_and_block_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19894)
            store = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            now = time.time()
            try:
                _, aid = _seed_messages(store, now=now - 100)
                store.record_choice_decision(
                    "op-dream-1",
                    aid,
                    "card-0",
                    disposition="decline",
                    card_topic="calendar_sync",
                    card_title="同步测试日历",
                    reason="临时会议不用自动同步日历",
                    now=now - 50,
                )
            finally:
                store.db.close()

            # Pre-seed an active managed rule in PROACTIVE_PREFERENCES.md and conversation.sqlite.
            rule_text = "周报类事项不用自动提醒"
            sig = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", rule_text)
            with closing(chat_feedback._open_conversation_db(data)) as cdb, cdb:
                cdb.execute(
                    """INSERT INTO feedback_learned_rules
                       (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                        hit_count, distinct_days, last_evidenced_at, user_edited, source_priority, created_at, updated_at)
                       VALUES('rule_dream_keep', ?, ?, 'PROACTIVE_PREFERENCES.md', 'decision', 'active',
                              '来自不推进说明', '', 1, 1, ?, 0, 80, ?, ?)""",
                    (sig, rule_text, now - 10, now - 10, now - 10),
                )
            chat_feedback._upsert_rule_in_markdown(
                data,
                target_file="PROACTIVE_PREFERENCES.md",
                rule_id="rule_dream_keep",
                rule_text=rule_text,
                source_tag="来自不推进说明",
            )

            cstore = ContextStore(data / "context")
            try:
                job, created = daily_review.enqueue(cstore, data, now, manual=True)
                self.assertTrue(created)
                with cstore.write():
                    cstore.db.execute(
                        "UPDATE memory_reviews SET state='running', first_attempt=? WHERE id=?",
                        (now, job["id"]),
                    )
                running_job = cstore.db.execute("SELECT * FROM memory_reviews WHERE id=?", (job["id"],)).fetchone()
                prompt_text = daily_review.prompt(cstore, running_job)
                self.assertIn("chat_feedback", prompt_text)
                self.assertIn("临时会议不用自动同步日历", prompt_text)
                self.assertIn("托管区块保护", prompt_text)

                # Simulate Dream calling write_notebook(mode='replace') without the managed block -> host MUST restore it!
                mem = MoMoMemory(data)
                res = mem.write_notebook(
                    "note",
                    "# 主动守护规则\n\n## 重点关注\n- Dream 新整理的一条关注点\n",
                    path="PROACTIVE_PREFERENCES.md",
                    mode="replace",
                )
                self.assertTrue(res["success"])
                prefs_after = (mem.memories_dir / "PROACTIVE_PREFERENCES.md").read_text(encoding="utf-8")
                self.assertIn("Dream 新整理的一条关注点", prefs_after)
                self.assertIn(chat_feedback.MANAGED_BLOCK_START, prefs_after)
                self.assertIn(chat_feedback.MANAGED_BLOCK_END, prefs_after)
                self.assertIn("<!-- momo-fb:rule_dream_keep -->", prefs_after)
                self.assertIn(rule_text, prefs_after)

                # Sync deletions after Dream replace -> ZERO false tombstones and ZERO false user_edited!
                sync_res = chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 30)
                self.assertEqual(sync_res, {"revoked": 0, "edited": 0, "archived": 0})

                receipt = {"outcome": "updated", "reason": "ok", "native_writes": 1}
                with cstore.write():
                    daily_review.finish_in_transaction(cstore, running_job, receipt)
            finally:
                cstore.close()

            # Single-writer boundary: Dream MUST NOT advance distilled_at! FeedbackConsolidator owns the cursor.
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                undist = cdb.execute("SELECT COUNT(*) FROM chat_feedback_events WHERE distilled_at IS NULL").fetchone()[0]
                self.assertEqual(undist, 1)
                tomb_cnt = cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0]
                self.assertEqual(tomb_cnt, 0)

    def test_consolidator_host_downgrades_proposal_when_only_single_thumbs_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19898)
            store = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            now = time.time()
            try:
                _, aid = _seed_messages(store, now=now - 1000)
                store.record_message_feedback("op-one-thumb", aid, "thumbs_up", now=now - 900)
            finally:
                store.db.close()

            signals = chat_feedback.DEFAULT_SIGNAL_REGISTRY.collect_all(data, since_ts=now - 86400, now_ts=now)
            rep = chat_feedback.FeedbackAggregator().aggregate(signals, now_ts=now)
            obs_key = rep.observing_items[0].key

            mock_runner = _MockOneshotRunner(
                {
                    "operations": [
                        {
                            "op": "add_proposal",
                            "bucket_key": obs_key,
                            "rule_text": "永远只用一句话回答",
                            "target_file": "LEARNINGS.md",
                            "category": "thumb",
                            "source_tag": "单次赞成",
                            "evidence_quote": "good",
                        }
                    ]
                }
            )
            res = chat_feedback.FeedbackConsolidator().consolidate(
                data, now_ts=now, force=True, oneshot_runner=mock_runner
            )
            self.assertEqual(res["proposals_added"], 0)
            self.assertEqual(res["observing_added"], 1)
            listed = chat_feedback.list_learned_preferences(data, now_ts=now)
            self.assertEqual(listed["counts"]["pending"], 0)
            self.assertEqual(listed["counts"]["active"], 0)
            self.assertEqual(listed["counts"]["observing"], 1)


class MemoryHotInjectionAndProactive4DTests(unittest.TestCase):
    def test_agy_read_memory_snapshot_hot_injects_prefs_learnings_and_top40_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19895)
            mem = MoMoMemory(data)
            with mem.store() as ms:
                ms.add("user", "偏好直接先给结论")
                ms.add("memory", "正在推进 MoMo 反馈闭环")
            mem.write_notebook(
                "note",
                "# 主动守护规则\n\n- 重要日程变更发决策卡\n\n" + ("用户手写偏好说明。" * 350) + "\nTAIL_MARKER_3500\n",
                path="PROACTIVE_PREFERENCES.md",
                mode="replace",
            )
            mem.write_notebook(
                "note",
                "# MoMo 学习日志\n\n## 学到的偏好\n- 代码评审先列阻塞项\n\n## 历史归档\n- COLD_ARCHIVED_NEVER_INJECT\n",
                path="LEARNINGS.md",
                mode="replace",
            )
            mem.write_notebook("project", "# Feedback Loop\n\n核心项目进展", slug="feedback-loop", mode="replace")

            gw = AgyGateway.__new__(AgyGateway)
            gw.data = data
            snap, fp = gw._read_memory_snapshot()
            self.assertIn("## USER.md", snap)
            self.assertIn("## MEMORY.md", snap)
            self.assertIn("## PROACTIVE_PREFERENCES.md", snap)
            self.assertIn("重要日程变更发决策卡", snap)
            self.assertIn("TAIL_MARKER_3500", snap, "AGY must preserve origin/main's 5000-char PROACTIVE_PREFERENCES.md budget")
            self.assertIn("## LEARNINGS.md", snap)
            self.assertIn("代码评审先列阻塞项", snap)
            self.assertNotIn("COLD_ARCHIVED_NEVER_INJECT", snap)
            self.assertIn("projects/feedback-loop.md", snap)
            self.assertIn("PROACTIVE_PREFERENCES.md:", fp)
            self.assertIn("LEARNINGS.md:", fp)

            # Verify momo_memory combined path resolves LEARNINGS and contextual_memory_recall skips hot-injected files.
            kind, slug, rel, _ = mem.resolve_notebook_target(category="note", slug="LEARNINGS")
            self.assertEqual((kind, slug, rel), ("note", "LEARNINGS", "LEARNINGS.md"))

            recalled = life_context.contextual_memory_recall(
                data,
                texts=["代码评审先列阻塞项 重要日程变更发决策卡 Feedback Loop"],
                limit=6,
            )
            recalled_paths = {item.get("path") for item in recalled if item.get("kind") == "note"}
            self.assertNotIn("LEARNINGS.md", recalled_paths)
            self.assertNotIn("PROACTIVE_PREFERENCES.md", recalled_paths)

    def test_life_pulse_4d_proactive_engagement_consumes_choices_and_thumbs_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19896)
            store = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            now = 1_800_800_000.0
            try:
                m_proc = store.append_assistant(
                    "superagent:4d-proc",
                    "评审改期到 17:00，要同步日历吗？",
                    now - 10000,
                    run_id="run_proactive_proc11111111111111",
                )
                m_dec = store.append_assistant(
                    "superagent:4d-dec",
                    "要帮你整理这周周报草稿吗？",
                    now - 9000,
                    run_id="run_proactive_dec222222222222222",
                )
                m_thumb = store.append_assistant(
                    "superagent:4d-thumb",
                    "会前 3 点背景已核对完毕，核心结论如下。",
                    now - 8000,
                    run_id="run_proactive_thmb33333333333333",
                )
                m_seen = store.append_assistant(
                    "superagent:4d-seen",
                    "顺便推送一条普通资讯。",
                    now - 7000,
                    run_id="run_proactive_seen44444444444444",
                )
                store.record_choice_decision(
                    "op-4d-proc", m_proc, "card-0", disposition="proceed",
                    selected_labels=["同步到 17:00"], now=now - 9500,
                )
                store.record_choice_decision(
                    "op-4d-dec", m_dec, "card-0", disposition="decline",
                    reason="周报我自己写", now=now - 8500,
                )
                store.record_message_feedback("op-4d-thumb", m_thumb, "thumbs_up", now=now - 7500)
                max_seq = store.db.execute("SELECT MAX(seq) FROM messages").fetchone()[0]
                with store.db:
                    store.db.execute("INSERT INTO reads(device, through_seq) VALUES('iphone', ?)", (max_seq,))
            finally:
                store.db.close()

            records = compute_proactive_engagement_records(data, now_ts=now, lookback_days=7)
            by_id = {r["message_id"]: r for r in records}
            self.assertEqual(by_id[m_proc]["engagement"], "proceeded")
            self.assertEqual(by_id[m_dec]["engagement"], "declined")
            self.assertEqual(by_id[m_dec]["choice_reason"], "周报我自己写")
            self.assertEqual(by_id[m_thumb]["engagement"], "thumbs_up")
            self.assertTrue(by_id[m_thumb]["thumbs_up"])
            self.assertEqual(by_id[m_seen]["engagement"], "seen_no_reply")

            fb = compute_proactive_engagement_feedback(data, now_ts=now, lookback_days=7)
            self.assertIsNotNone(fb)
            self.assertEqual(fb["proceeded_count"], 1)
            self.assertEqual(fb["declined_count"], 1)
            self.assertEqual(fb["thumbs_up_count"], 1)
            self.assertEqual(fb["seen_no_reply_count"], 1)

            rendered = "\n".join(format_proactive_feedback_lines(fb))
            self.assertIn("已推进 1 条", rendered)
            self.assertIn("已明确不推进 1 条", rendered)
            self.assertIn("获赞 👍 1 条", rendered)
            self.assertIn("周报我自己写", rendered)


class ReviewHardeningRegressionTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end regression suite closing P0-1, P1-1..P1-7, P2-4..P2-8, P2-11..P2-13, P2-17."""

    async def test_p0_1_p1_1_p1_2_p2_5_p2_12_gateway_choice_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gw = _make_gateway(data)
            app = gw.create_app()
            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            headers = {"Authorization": f"Bearer {gw.api_key}", "X-MoMo-Device": "android-test"}
            try:
                # 1. P0-1 & P2-5: card_id omitted -> server outputs "" (never null); snapshot carries feedback_server_ts.
                _, mid_null_id = _seed_messages(gw.store, now=1_800_100_000.0)
                r_dec = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers=headers,
                    json={
                        "operation_id": "op-null-card-id",
                        "message_id": mid_null_id,
                        "card_key": "card-0",
                        "disposition": "decline",
                    },
                )
                self.assertEqual(r_dec.status, 200)
                body_dec = await r_dec.json()
                self.assertEqual(body_dec["choice_state"]["card_id"], "")
                self.assertIsInstance(body_dec["choice_state"]["card_id"], str)

                snap = await (await client.get("/momo/v1/conversation/snapshot", headers=headers)).json()
                self.assertEqual(snap["choice_states"][f"{mid_null_id}:card-0"]["card_id"], "")
                self.assertIsInstance(snap["feedback_server_ts"], (int, float))
                self.assertGreater(snap["feedback_server_ts"], 0)

                # 2. P2-12: Same operation_id replayed with mismatched disposition or event_type -> 409 Conflict!
                r_conflict_disp = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers=headers,
                    json={
                        "operation_id": "op-null-card-id",
                        "message_id": mid_null_id,
                        "card_key": "card-0",
                        "disposition": "proceed",
                        "reply_text": "尝试偷偷补发消息",
                        "send_reply": True,
                    },
                )
                self.assertEqual(r_conflict_disp.status, 409)
                r_conflict_type = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers=headers,
                    json={
                        "operation_id": "op-null-card-id",
                        "message_id": mid_null_id,
                        "card_key": "card-0",
                        "update_reason": True,
                        "reason": "复用旧 op 更新原因",
                    },
                )
                self.assertEqual(r_conflict_type.status, 409)
                self.assertEqual(gw.store.db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0], 0)

                # 3. P1-2: Simulate crash AFTER record_choice_decision commits submitted, BEFORE _admit_user_message runs.
                _, mid_crash = _seed_messages(gw.store, now=1_800_100_100.0)
                orig_op = "op-crash-orig-1"
                expected_reply_op = str(uuid.uuid5(uuid.NAMESPACE_URL, f"choice-reply:{orig_op}"))
                gw.store.record_choice_decision(
                    operation_id=orig_op,
                    message_id=mid_crash,
                    card_key="card-0",
                    disposition="proceed",
                    card_kind="decision",
                    card_topic="calendar_sync",
                    card_title="同步评审到日历",
                    selected_option_ids=["proceed"],
                    selected_labels=["推进"],
                    reply_message_id=f"user-{expected_reply_op}",
                    reply_op=expected_reply_op,
                    reply_text="把明天 17:00 评审同步进 Apple 日历",
                    send_reply=True,
                )
                # Verify pre-recovery state: choice is submitted, but inputs & chat_runs have 0 rows.
                self.assertEqual(gw.store.db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0], 0)
                self.assertEqual(gw.bridge.db.execute("SELECT COUNT(*) FROM chat_runs").fetchone()[0], 0)

                # Client retries with a NEW operation_id -> hits already_decided=True AND recovers reply delivery!
                r_recover = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers=headers,
                    json={
                        "operation_id": "op-crash-retry-new",
                        "message_id": mid_crash,
                        "card_key": "card-0",
                        "disposition": "proceed",
                        "reply_text": "把明天 17:00 评审同步进 Apple 日历",
                        "send_reply": True,
                    },
                )
                self.assertEqual(r_recover.status, 200)
                rec_body = await r_recover.json()
                self.assertTrue(rec_body["already_decided"])
                self.assertIsNotNone(rec_body["run"])
                self.assertEqual(rec_body["run"]["message_id"], f"user-{expected_reply_op}")
                self.assertEqual(gw.store.db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0], 1)
                self.assertEqual(gw.bridge.db.execute("SELECT COUNT(*) FROM chat_runs").fetchone()[0], 1)

                # Second retry after recovery -> already in inputs + chat_runs -> zero duplicate delivery!
                r_recover_again = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers=headers,
                    json={
                        "operation_id": "op-crash-retry-third",
                        "message_id": mid_crash,
                        "card_key": "card-0",
                        "disposition": "proceed",
                        "reply_text": "把明天 17:00 评审同步进 Apple 日历",
                        "send_reply": True,
                    },
                )
                self.assertEqual(r_recover_again.status, 200)
                again_body = await r_recover_again.json()
                self.assertTrue(again_body["already_decided"])
                self.assertIsNone(again_body["run"])
                self.assertEqual(gw.store.db.execute("SELECT COUNT(*) FROM inputs").fetchone()[0], 1)

                # 4. P1-1: Historical action_confirm card; server overrides forged client card_kind='choice'
                #    and ChatFeedbackSource emits ZERO learning signals!
                host_card_md = _make_legacy_action_confirm_card("git push", "git push origin main", "a1b2c3d4e5f6")
                self.assertIn('"kind": "action_confirm"', host_card_md)
                mid_host = gw.store.append_assistant("superagent:host-esc", f"请确认：\n\n{host_card_md}", 1_800_100_200.0)
                r_host = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers=headers,
                    json={
                        "operation_id": "op-host-esc-click",
                        "message_id": mid_host,
                        "card_key": "card-0",
                        "card_kind": "choice",  # Untrusted client claims ordinary 'choice'
                        "disposition": "proceed",
                        "selected_labels": ["允许执行：git push origin main"],
                        "reply_text": f"{_LEGACY_CONFIRM_PREFIX}[#a1b2c3d4e5f6] git push origin main",
                        "send_reply": True,
                    },
                )
                self.assertEqual(r_host.status, 200)
                host_body = await r_host.json()
                self.assertEqual(host_body["choice_state"]["card_kind"], "action_confirm")
                signals = chat_feedback.ChatFeedbackSource().collect(
                    data, since_ts=1_800_000_000.0, now_ts=1_800_200_000.0
                )
                self.assertFalse(any(s.message_id == mid_host for s in signals))
            finally:
                await client.close()
                gw.store.db.close()
                gw.bridge.db.close()

    def test_p1_3_p2_11_p2_17_backoff_poison_batch_strict_json_and_cancel(self) -> None:
        class _FailingRunner:
            def __init__(self, text_or_exc):
                self.text_or_exc = text_or_exc
                self.calls = 0

            def complete(self, request):
                self.calls += 1
                if isinstance(self.text_or_exc, Exception):
                    raise self.text_or_exc
                return OneshotResponse(text=str(self.text_or_exc), structured=None, provider="mock", model="mock")

        # P2-17: _extract_json_object rejects prose containing an embedded {...} example!
        with self.assertRaises(ValueError):
            chat_feedback._extract_json_object('说明：示例输出为 {"operations": []} 请参考。')
        self.assertEqual(
            chat_feedback._extract_json_object('```json\n{"operations": []}\n```'),
            {"operations": []},
        )
        self.assertEqual(chat_feedback._extract_json_object('{"operations": []}'), {"operations": []})

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19902)
            store = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            base_ts = 1_800_700_000.0
            try:
                for i in range(5):
                    _, mid = _seed_messages(store, now=base_ts - 2000 + i)
                    store.record_message_feedback(f"op-bk-{i}", mid, "thumbs_up", now=base_ts - 1900 + i)
            finally:
                store.db.close()

            consolidator = chat_feedback.FeedbackConsolidator()
            # P2-11: Pre-set stop event cancels cleanly without calling runner or writing failure.
            stop_ev = threading.Event()
            stop_ev.set()
            bad_runner = _FailingRunner(RuntimeError("upstream 500"))
            cancel_res = consolidator.consolidate(data, now_ts=base_ts, oneshot_runner=bad_runner, stop=stop_ev)
            self.assertEqual(cancel_res["status"], "cancelled")
            self.assertEqual(bad_runner.calls, 0)

            # Failure #1 -> 15m backoff (900s).
            r1 = consolidator.consolidate(data, now_ts=base_ts, oneshot_runner=bad_runner)
            self.assertEqual(r1["status"], "failed")
            self.assertFalse(consolidator.should_run(data, now_ts=base_ts + 300))
            self.assertTrue(consolidator.should_run(data, now_ts=base_ts + 901))

            # Failure #2 -> 1h backoff (3600s).
            r2 = consolidator.consolidate(data, now_ts=base_ts + 901, oneshot_runner=bad_runner)
            self.assertEqual(r2["status"], "failed")
            self.assertFalse(consolidator.should_run(data, now_ts=base_ts + 901 + 1800))
            self.assertTrue(consolidator.should_run(data, now_ts=base_ts + 901 + 3601))

            # Failure #3 on same event batch -> marked poisoned AND cursor advances!
            r3 = consolidator.consolidate(data, now_ts=base_ts + 901 + 3601, oneshot_runner=bad_runner)
            self.assertEqual(r3["status"], "poisoned")
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                undist = cdb.execute("SELECT COUNT(*) FROM chat_feedback_events WHERE distilled_at IS NULL").fetchone()[0]
                self.assertEqual(undist, 0)
            self.assertFalse(consolidator.should_run(data, now_ts=base_ts + 10000))

            # Daily cap check: 6 LLM runs in 24h blocks should_run even when new events arrive.
            store2 = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            try:
                for i in range(5):
                    _, mid = _seed_messages(store2, now=base_ts + 10100 + i)
                    store2.record_message_feedback(f"op-cap-{i}", mid, "thumbs_up", now=base_ts + 10105 + i)
            finally:
                store2.db.close()
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                for j in range(4):
                    cdb.execute(
                        "INSERT INTO feedback_distill_runs(id, through_seq, event_count, status, summary_json, created_at) VALUES(?,?,?,?,?,?)",
                        (f"idle-cap-{j}", 1, 1, "done", '{"llm_invoked":true}', base_ts + 10000 + j),
                    )
            self.assertFalse(consolidator.should_run(data, now_ts=base_ts + 12000))

    def test_p1_4_p2_6_p1_5_p1_6_p2_8_per_bucket_guardrails_priority_idempotent_counts_and_readonly_get(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19903)
            store = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            now = 1_800_900_000.0
            day1 = now - 2 * 86400
            day2 = now - 1 * 86400
            day3 = now - 1000
            try:
                # Two UNRELATED thumbs-up across 2 days (code vs schedule) -> MUST stay in separate observing buckets!
                m_code = store.append_assistant("superagent:code1", "```python\ndef f(): return 1\n```", day1)
                m_sched = store.append_assistant("superagent:sched1", "明天 17:00 客户会议已同步进 Apple 日历。", day2)
                store.record_message_feedback("op-th-code", m_code, "thumbs_up", now=day1 + 5)
                store.record_message_feedback("op-th-sched", m_sched, "thumbs_up", now=day2 + 5)

                # One single reasonless instance_decline (must NEVER promote even when another bucket has explicit reason!).
                _, m_inst = _seed_messages(store, now=day3 - 50)
                store.record_choice_decision(
                    "op-inst-1", m_inst, "card-0", disposition="decline",
                    card_topic="one_off_task", card_title="发测试报告", now=day3 - 40,
                )

                # Three reasonless declines across 3 days -> repeated_decline_topics -> MUST go to PENDING, NEVER direct active!
                for idx, ts_i in enumerate((day1, day2, day3)):
                    _, m_rep = _seed_messages(store, now=ts_i + 100)
                    store.record_choice_decision(
                        f"op-rep-3-{idx}", m_rep, "card-0", disposition="decline",
                        card_topic="battery_alert", card_title="低电量提醒", now=ts_i + 110,
                    )

                # One explicit-reason decline -> ONLY this bucket can write directly to active!
                _, m_exp = _seed_messages(store, now=day3 - 20)
                store.record_choice_decision(
                    "op-exp-1", m_exp, "card-0", disposition="decline",
                    card_topic="weekly_report", card_title="起草周报",
                    reason="周报由我自己写，不要主动提醒", now=day3 - 10,
                )
            finally:
                store.db.close()

            signals = chat_feedback.DEFAULT_SIGNAL_REGISTRY.collect_all(data, since_ts=now - 30 * 86400, now_ts=now)
            report = chat_feedback.FeedbackAggregator().aggregate(signals, now_ts=now)
            # Unrelated thumbs-up did NOT merge into a promotion candidate!
            self.assertFalse(any(b.category == "thumb" for b in report.promotion_candidates))
            thumb_obs = [b for b in report.observing_items if b.category == "thumb"]
            self.assertEqual(len(thumb_obs), 2)

            code_bucket = next(b for b in thumb_obs if "code" in b.topic)
            inst_bucket = next(b for b in report.instance_declines if b.topic == "one_off_task")
            rep_bucket = next(b for b in report.repeated_decline_topics if b.topic == "battery_alert")
            exp_bucket = next(b for b in report.promotion_candidates if b.topic == "weekly_report")

            # Seed hand-written user bullet in PROACTIVE_PREFERENCES.md to test P2-8 protection.
            mem = MoMoMemory(data)
            mem.write_notebook(
                "note",
                "# 主动守护规则\n\n## 重点关注\n- 周报由用户自行整理，不主动推送周报\n",
                path="PROACTIVE_PREFERENCES.md",
                mode="replace",
            )

            # Seed existing rule to test supersede_rule collision isolation + priority protection (P2-6 + P1-3).
            mock_runner = _MockOneshotRunner(
                {
                    "operations": [
                        # Missing bucket_key -> skipped!
                        {"op": "add_proposal", "rule_text": "无桶越权规则", "target_file": "LEARNINGS.md", "category": "thumb"},
                        # Single reasonless instance_decline trying explicit_reason=True -> BLOCKED!
                        {
                            "op": "add_proposal", "bucket_key": inst_bucket.key, "explicit_reason": True,
                            "rule_text": "永久禁用所有测试报告", "target_file": "PROACTIVE_PREFERENCES.md", "category": "decision",
                        },
                        # Repeated reasonless decline trying explicit_reason=True -> MUST go to PENDING (NOT active)!
                        {
                            "op": "add_proposal", "bucket_key": rep_bucket.key, "explicit_reason": True,
                            "rule_text": "降低手表低电量主动提醒频次", "target_file": "PROACTIVE_PREFERENCES.md", "category": "decision",
                        },
                        # Explicit-reason decline -> active!
                        {
                            "op": "add_proposal", "bucket_key": exp_bucket.key, "explicit_reason": True,
                            "rule_text": "周报由用户自行整理，不主动推送周报", "target_file": "PROACTIVE_PREFERENCES.md",
                            "category": "decision", "hit_delta": "bad-int", "distinct_days": 99,
                        },
                        # Observing thumb rule -> observing with host-computed counts!
                        {
                            "op": "add_observing", "bucket_key": code_bucket.key,
                            "rule_text": "代码回答附带简短可执行示例", "target_file": "LEARNINGS.md",
                        },
                    ]
                }
            )
            res = chat_feedback.FeedbackConsolidator().consolidate(
                data, now_ts=now, force=True, oneshot_runner=mock_runner
            )
            self.assertEqual(res["status"], "done")
            self.assertEqual(res["proposals_added"], 1)  # battery_alert -> pending
            self.assertEqual(res["rules_updated"], 1)    # weekly_report -> active
            self.assertEqual(res["observing_added"], 1)  # code_bucket -> observing
            self.assertEqual(res["skipped_guardrail"], 2)  # missing bucket_key + instance_decline

            # Verify host-computed hit_count & distinct_days ignored LLM's bogus 99 / "bad-int".
            listed = chat_feedback.list_learned_preferences(data, now_ts=now)
            active_rule = next(it for it in listed["items"] if it["status"] == "active")
            self.assertEqual(active_rule["hit_count"], 1)
            self.assertEqual(active_rule["distinct_days"], 1)
            self.assertEqual(listed["pending_proposals"][0]["rule_text"], "降低手表低电量主动提醒频次")

            # Re-running strengthen_rule on SAME evidence seqs does NOT inflate hit_count!
            mock_rerun = _MockOneshotRunner(
                {
                    "operations": [
                        {"op": "strengthen_rule", "bucket_key": exp_bucket.key, "rule_id": active_rule["id"], "hit_delta": 5},
                        # Lower-priority thumb bucket cannot weaken higher-priority explicit_reason active rule (P2-6)!
                        {"op": "weaken_rule", "bucket_key": code_bucket.key, "rule_id": active_rule["id"]},
                        # Supersede colliding with another rule's signature is isolated cleanly (P1-3)!
                        {
                            "op": "supersede_rule", "bucket_key": exp_bucket.key, "old_rule_id": active_rule["id"],
                            "rule_text": "代码回答附带简短可执行示例", "target_file": "LEARNINGS.md",
                        },
                    ]
                }
            )
            res2 = chat_feedback.FeedbackConsolidator().consolidate(
                data, now_ts=now + 10, force=True, oneshot_runner=mock_rerun
            )
            self.assertGreaterEqual(res2["skipped_guardrail"], 2)
            listed2 = chat_feedback.list_learned_preferences(data, now_ts=now + 10)
            active_after = next(it for it in listed2["items"] if it["id"] == active_rule["id"])
            self.assertEqual(active_after["hit_count"], 1)  # Zero inflation!
            self.assertEqual(active_after["status"], "active")

            # P2-8: Revoking the managed rule removes ONLY the managed line and preserves user's hand-written bullet!
            chat_feedback.revoke_learned_preference(data, active_rule["id"], now_ts=now + 20)
            prefs_md = (mem.memories_dir / "PROACTIVE_PREFERENCES.md").read_text(encoding="utf-8")
            self.assertIn("- 周报由用户自行整理，不主动推送周报", prefs_md)
            self.assertNotIn(f"<!-- momo-fb:{active_rule['id']} -->", prefs_md)

            # P1-6: list_learned_preferences is pure read-only (does NOT archive stale rules or mutate files)!
            chat_feedback.revoke_learned_preference(data, active_rule["id"], restore=True, now_ts=now + 30)
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                cdb.execute(
                    "UPDATE feedback_learned_rules SET last_evidenced_at=? WHERE id=?",
                    (now - 60 * 86400, active_rule["id"]),
                )
            prefs_mtime_before = (mem.memories_dir / "PROACTIVE_PREFERENCES.md").stat().st_mtime_ns
            ro_list = chat_feedback.list_learned_preferences(data, now_ts=now + 40)
            self.assertEqual(ro_list["counts"]["active"], 1)  # Still active; GET performed zero archival writes!
            self.assertEqual(
                (mem.memories_dir / "PROACTIVE_PREFERENCES.md").stat().st_mtime_ns,
                prefs_mtime_before,
            )

            # P1-5: Missing managed block or missing file NEVER causes false bulk tombstones!
            (mem.memories_dir / "PROACTIVE_PREFERENCES.md").unlink()
            self.assertEqual(
                chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 50),
                {"revoked": 0, "edited": 0, "archived": 0},
            )
            (mem.memories_dir / "PROACTIVE_PREFERENCES.md").write_text("# 主动守护规则\n\n无托管标记\n", encoding="utf-8")
            self.assertEqual(
                chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 55),
                {"revoked": 0, "edited": 0, "archived": 0},
            )

    def test_p1_7_p2_13_agy_resumed_session_preserves_prefs_learnings_and_caches_notebook_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19904)
            mem = MoMoMemory(data)
            with mem.store() as ms:
                ms.add("user", "U" * 3500)
                ms.add("memory", "M" * 3500)
            mem.write_notebook(
                "note",
                "# 主动守护规则\n\n- PREF_SENTINEL_NEVER_TRUNCATE\n",
                path="PROACTIVE_PREFERENCES.md",
                mode="replace",
            )
            mem.write_notebook(
                "note",
                "# MoMo 学习日志\n\n## 学到的偏好\n- LEARNING_SENTINEL_NEVER_TRUNCATE\n",
                path="LEARNINGS.md",
                mode="replace",
            )
            mem.write_notebook("project", "# Project Alpha\n\nnotes", slug="alpha", mode="replace")

            gw = AgyGateway.__new__(AgyGateway)
            gw.data = data
            gw._main_mem_fingerprint = ""
            gw._main_mem_index_fingerprint = ""
            gw._main_mem_section_fps = {}
            gw._notebook_index_cache = None

            # P2-13: list_notebook() is called once and cached across unchanged reads.
            list_calls = 0
            orig_list = MoMoMemory.list_notebook

            def _counting_list(self_mem, *args, **kwargs):
                nonlocal list_calls
                list_calls += 1
                return orig_list(self_mem, *args, **kwargs)

            with patch.object(MoMoMemory, "list_notebook", _counting_list):
                parts1 = gw._read_memory_snapshot_parts()
                parts2 = gw._read_memory_snapshot_parts()
            self.assertEqual(list_calls, 1)
            self.assertEqual(parts1["core_fp"], parts2["core_fp"])

            # Record baseline after initial turn.
            gw._main_mem_fingerprint = parts1["core_fp"]
            gw._main_mem_section_fps = dict(parts1["section_fps"])

            # Editing an ordinary notebook MUST NOT change core_fp or trigger resumed core reinjection!
            mem.write_notebook("project", "# Project Beta\n\nnew note", slug="beta", mode="replace")
            parts_note_edit = gw._read_memory_snapshot_parts()
            self.assertEqual(parts_note_edit["core_fp"], parts1["core_fp"])
            self.assertNotEqual(parts_note_edit["index_fp"], parts1["index_fp"])
            self.assertEqual(gw._build_resumed_memory_refresh(parts_note_edit), "")

            # Updating LEARNINGS.md on resumed session MUST include BOTH PROACTIVE_PREFERENCES & LEARNINGS untruncated
            # despite USER.md (3500 chars) + MEMORY.md (3500 chars) exceeding 3000 chars!
            mem.write_notebook(
                "note",
                "# MoMo 学习日志\n\n## 学到的偏好\n- LEARNING_SENTINEL_NEVER_TRUNCATE\n- NEW_LEARNED_RULE_V2\n",
                path="LEARNINGS.md",
                mode="replace",
            )
            parts_updated = gw._read_memory_snapshot_parts()
            refresh = gw._build_resumed_memory_refresh(parts_updated)
            self.assertIn("PREF_SENTINEL_NEVER_TRUNCATE", refresh)
            self.assertIn("LEARNING_SENTINEL_NEVER_TRUNCATE", refresh)
            self.assertIn("NEW_LEARNED_RULE_V2", refresh)

    def test_r2_p1_2_hot_budget_demotion_archives_without_tombstone_and_preserves_new_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19905)
            mem = MoMoMemory(data)
            mem.memories_dir.mkdir(parents=True, exist_ok=True)
            now = 1_801_000_000.0

            # 1. Seed LEARNINGS.md already exceeding the 1200-char hot budget with Dream prose + an active rule.
            dream_lines = "\n".join(
                f"- Dream 写入的纠偏条目第{i}条，内容较长用于占满热区预算。" for i in range(60)
            )
            old_rule_text = "旧的活跃偏好规则应该在超预算时平稳降级归档"
            old_rule_id = "rule_old_hot_01"
            (mem.memories_dir / "LEARNINGS.md").write_text(
                f"# MoMo 学习日志\n\n## 显式纠偏\n{dream_lines}\n\n"
                f"## 学到的偏好\n{chat_feedback.MANAGED_BLOCK_START}\n"
                f"- {old_rule_text}（来自近期反馈） <!-- momo-fb:{old_rule_id} -->\n"
                f"{chat_feedback.MANAGED_BLOCK_END}\n",
                encoding="utf-8",
            )
            new_rule_text = "回复技术问题时优先给出可执行命令"
            new_prop_sig = chat_feedback.rule_signature("LEARNINGS.md", new_rule_text)
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                cdb.execute(
                    """INSERT INTO feedback_learned_rules
                       (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                        hit_count, distinct_days, last_evidenced_at, user_edited, source_priority, created_at, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        old_rule_id,
                        chat_feedback.rule_signature("LEARNINGS.md", old_rule_text),
                        old_rule_text,
                        "LEARNINGS.md",
                        "thumb",
                        "active",
                        "来自近期反馈",
                        "",
                        2,
                        2,
                        now - 100,
                        0,
                        40,
                        now - 100,
                        now - 100,
                    ),
                )
                cdb.execute(
                    """INSERT INTO feedback_preference_proposals
                       (id, rule_text, target_file, category, source_tag, evidence_quote, signature, status, created_at)
                       VALUES('prop_hot_new', ?, 'LEARNINGS.md', 'thumb', '来自赞成', '命令很实用', ?, 'pending', ?)""",
                    (new_rule_text, new_prop_sig, now),
                )

            # Approve proposal -> triggers hot budget demotion of old_rule_id while keeping newly approved rule active!
            approved = chat_feedback.decide_preference_proposal(data, "prop_hot_new", "approve", now_ts=now + 10)
            self.assertTrue(approved["ok"])
            new_rule_id = approved["item"]["id"]
            self.assertEqual(approved["item"]["status"], "active")

            md_after = (mem.memories_dir / "LEARNINGS.md").read_text(encoding="utf-8")
            md_lines = md_after.splitlines()
            ms, me = chat_feedback._find_managed_block_bounds(
                md_lines, chat_feedback.MANAGED_BLOCK_START, chat_feedback.MANAGED_BLOCK_END
            )
            as_, ae = chat_feedback._find_managed_block_bounds(
                md_lines, chat_feedback.ARCHIVE_BLOCK_START, chat_feedback.ARCHIVE_BLOCK_END
            )
            self.assertIsNotNone(ms)
            self.assertIsNotNone(as_)
            hot_block = "\n".join(md_lines[ms + 1 : me])
            arch_block = "\n".join(md_lines[as_ + 1 : ae])
            self.assertIn(f"<!-- momo-fb:{new_rule_id} -->", hot_block)
            self.assertNotIn(f"<!-- momo-fb:{old_rule_id} -->", hot_block)
            self.assertIn(f"<!-- momo-fb:{old_rule_id} -->", arch_block)

            # Sync deletions -> ZERO tombstones, demoted rule stays archived, newly approved rule stays active!
            sync_res = chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 60)
            self.assertEqual(sync_res, {"revoked": 0, "edited": 0, "archived": 0})
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                tomb_cnt = cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0]
                old_status = cdb.execute("SELECT status FROM feedback_learned_rules WHERE id=?", (old_rule_id,)).fetchone()[0]
                new_status = cdb.execute("SELECT status FROM feedback_learned_rules WHERE id=?", (new_rule_id,)).fetchone()[0]
            self.assertEqual(tomb_cnt, 0)
            self.assertEqual(old_status, "archived")
            self.assertEqual(new_status, "active")

            # 2. Defense-in-depth: if an active rule's marker is already inside momo-fb-archive, sync migrates it to
            #    status='archived' and NEVER writes a tombstone!
            stale_arch_id = "rule_in_arch_active"
            stale_arch_text = "历史归档块中已存在但 DB 仍为 active 的规则"
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                cdb.execute(
                    """INSERT INTO feedback_learned_rules
                       (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                        hit_count, distinct_days, last_evidenced_at, user_edited, source_priority, created_at, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        stale_arch_id,
                        chat_feedback.rule_signature("LEARNINGS.md", stale_arch_text),
                        stale_arch_text,
                        "LEARNINGS.md",
                        "thumb",
                        "active",
                        "来自旧反馈",
                        "",
                        2,
                        2,
                        now - 50,
                        0,
                        40,
                        now - 50,
                        now - 50,
                    ),
                )
            md_with_arch_active = md_after.replace(
                chat_feedback.ARCHIVE_BLOCK_END,
                f"- {stale_arch_text}（来自旧反馈） <!-- momo-fb:{stale_arch_id} -->\n{chat_feedback.ARCHIVE_BLOCK_END}",
            )
            (mem.memories_dir / "LEARNINGS.md").write_text(md_with_arch_active, encoding="utf-8")
            sync_arch = chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 90)
            self.assertEqual(sync_arch, {"revoked": 0, "edited": 0, "archived": 1})
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0], 0)
                self.assertEqual(
                    cdb.execute("SELECT status FROM feedback_learned_rules WHERE id=?", (stale_arch_id,)).fetchone()[0],
                    "archived",
                )

            # 3. PROACTIVE_PREFERENCES.md over 5000 chars (allow_archive=False): evicted old rule syncs to archived, 0 tombstones!
            pref_prose = "\n".join(
                f"- 主动守护自定义长段落第{i}条，用于占满主动偏好文件的热区预算限制。" for i in range(160)
            )
            old_pref_id = "rule_old_pref_01"
            old_pref_text = "旧的主动偏好规则在超 5000 字预算时应同步归档而非写墓碑"
            (mem.memories_dir / "PROACTIVE_PREFERENCES.md").write_text(
                f"# 主动守护规则\n\n## 重点关注\n{pref_prose}\n\n"
                f"## 近期学到的互动偏好\n{chat_feedback.MANAGED_BLOCK_START}\n"
                f"- {old_pref_text}（来自近期反馈） <!-- momo-fb:{old_pref_id} -->\n"
                f"{chat_feedback.MANAGED_BLOCK_END}\n",
                encoding="utf-8",
            )
            new_pref_text = "重要日程变更优先给出简洁决策卡"
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                cdb.execute(
                    """INSERT INTO feedback_learned_rules
                       (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                        hit_count, distinct_days, last_evidenced_at, user_edited, source_priority, created_at, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        old_pref_id,
                        chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", old_pref_text),
                        old_pref_text,
                        "PROACTIVE_PREFERENCES.md",
                        "decision",
                        "active",
                        "来自近期反馈",
                        "",
                        2,
                        2,
                        now - 80,
                        0,
                        60,
                        now - 80,
                        now - 80,
                    ),
                )
                cdb.execute(
                    """INSERT INTO feedback_preference_proposals
                       (id, rule_text, target_file, category, source_tag, evidence_quote, signature, status, created_at)
                       VALUES('prop_pref_new', ?, 'PROACTIVE_PREFERENCES.md', 'decision', '来自确认', '很好', ?, 'pending', ?)""",
                    (new_pref_text, chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", new_pref_text), now + 100),
                )
            pref_app = chat_feedback.decide_preference_proposal(data, "prop_pref_new", "approve", now_ts=now + 110)
            new_pref_id = pref_app["item"]["id"]
            self.assertEqual(pref_app["item"]["status"], "active")
            sync_pref = chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 120)
            self.assertEqual(sync_pref, {"revoked": 0, "edited": 0, "archived": 0})
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0], 0)
                self.assertEqual(
                    cdb.execute("SELECT status FROM feedback_learned_rules WHERE id=?", (old_pref_id,)).fetchone()[0],
                    "archived",
                )
                self.assertEqual(
                    cdb.execute("SELECT status FROM feedback_learned_rules WHERE id=?", (new_pref_id,)).fetchone()[0],
                    "active",
                )

    def test_r2_m1_weaken_rule_blocks_instance_decline_and_allows_promotable_decline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            conn_cfg = momo_agent.initialize(data, 19906)
            store = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            now = 1_801_100_000.0
            try:
                # Single reasonless decline -> instance_decline=True, promotion_eligible=False, op_priority=60!
                _, m_inst = _seed_messages(store, now=now - 900)
                store.record_choice_decision(
                    "op-m1-inst",
                    m_inst,
                    "card-0",
                    disposition="decline",
                    card_topic="one_off_summary",
                    card_title="生成本次会议摘要",
                    now=now - 850,
                )
            finally:
                store.db.close()

            # Pre-seed an active lower-priority (40) unedited rule so priority check ALONE would have allowed weaken!
            rule_id = "rule_m1_target"
            rule_text = "技术对比回答先给三行结论表"
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                cdb.execute(
                    """INSERT INTO feedback_learned_rules
                       (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                        hit_count, distinct_days, last_evidenced_at, user_edited, source_priority, created_at, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        rule_id,
                        chat_feedback.rule_signature("LEARNINGS.md", rule_text),
                        rule_text,
                        "LEARNINGS.md",
                        "thumb",
                        "active",
                        "来自赞成",
                        "",
                        2,
                        2,
                        now - 3600,
                        0,
                        chat_feedback.RULE_PRIORITY["repeated_thumb"],
                        now - 3600,
                        now - 3600,
                    ),
                )
            chat_feedback._upsert_rule_in_markdown(
                data,
                target_file="LEARNINGS.md",
                rule_id=rule_id,
                rule_text=rule_text,
                source_tag="来自赞成",
            )

            sigs = chat_feedback.DEFAULT_SIGNAL_REGISTRY.collect_all(data, since_ts=now - 86400, now_ts=now)
            rep = chat_feedback.FeedbackAggregator().aggregate(sigs, now_ts=now)
            inst_bucket = next(b for b in rep.instance_declines if b.topic == "one_off_summary")
            self.assertTrue(inst_bucket.instance_decline)
            self.assertFalse(inst_bucket.promotion_eligible)

            # Attempting weaken_rule from single reasonless instance_decline MUST be blocked by m-1 guardrail!
            runner_block = _MockOneshotRunner(
                {"operations": [{"op": "weaken_rule", "bucket_key": inst_bucket.key, "rule_id": rule_id}]}
            )
            res_block = chat_feedback.FeedbackConsolidator().consolidate(
                data, now_ts=now, force=True, oneshot_runner=runner_block
            )
            self.assertEqual(res_block["skipped_guardrail"], 1)
            self.assertEqual(res_block["rules_updated"], 0)
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(
                    cdb.execute("SELECT status FROM feedback_learned_rules WHERE id=?", (rule_id,)).fetchone()[0],
                    "active",
                )
            self.assertIn(rule_text, (MoMoMemory(data).memories_dir / "LEARNINGS.md").read_text(encoding="utf-8"))

            # Now record an explicit-reason decline (promotion_eligible=True, instance_decline=False) -> weaken allowed!
            store2 = ProductStore(data / "runtime" / "conversation.sqlite", conn_cfg)
            try:
                _, m_exp = _seed_messages(store2, now=now + 100)
                store2.record_choice_decision(
                    "op-m1-exp",
                    m_exp,
                    "card-0",
                    disposition="decline",
                    card_topic="style_table",
                    card_title="先给三行结论表",
                    reason="不要总是先贴结论表，直接按段落展开即可",
                    now=now + 120,
                )
            finally:
                store2.db.close()
            sigs2 = chat_feedback.DEFAULT_SIGNAL_REGISTRY.collect_all(data, since_ts=now - 86400, now_ts=now + 1000)
            rep2 = chat_feedback.FeedbackAggregator().aggregate(sigs2, now_ts=now + 1000)
            exp_bucket = next(b for b in rep2.promotion_candidates if b.topic == "style_table")
            runner_allow = _MockOneshotRunner(
                {"operations": [{"op": "weaken_rule", "bucket_key": exp_bucket.key, "rule_id": rule_id}]}
            )
            res_allow = chat_feedback.FeedbackConsolidator().consolidate(
                data, now_ts=now + 1000, force=True, oneshot_runner=runner_allow
            )
            self.assertEqual(res_allow["rules_updated"], 1)
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(
                    cdb.execute("SELECT status FROM feedback_learned_rules WHERE id=?", (rule_id,)).fetchone()[0],
                    "archived",
                )
            self.assertNotIn(rule_text, (MoMoMemory(data).memories_dir / "LEARNINGS.md").read_text(encoding="utf-8"))

    def test_r2_m2_user_md_sync_prevents_false_tombstone_on_core_memory_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19907)
            mem = MoMoMemory(data)
            now = 1_801_200_000.0

            rules = [
                ("rule_u1", "工作日早上 8 点前不安排非紧急提醒"),
                ("rule_u2", "技术文档汇报优先使用中文术语"),
                ("rule_u3", "出差日程默认预留机场通勤缓冲"),
            ]
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                for rid, text in rules:
                    cdb.execute(
                        """INSERT INTO feedback_learned_rules
                           (id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                            hit_count, distinct_days, last_evidenced_at, user_edited, source_priority, created_at, updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            rid,
                            chat_feedback.rule_signature("USER.md", text),
                            text,
                            "USER.md",
                            "decision",
                            "active",
                            "来自反馈",
                            "",
                            2,
                            2,
                            now,
                            0,
                            80,
                            now,
                            now,
                        ),
                    )
            for rid, text in rules:
                chat_feedback._upsert_rule_in_markdown(
                    data, target_file="USER.md", rule_id=rid, rule_text=text, source_tag="来自反馈"
                )

            user_md_path = mem.memories_dir / "USER.md"

            # 1. Dream update_core_memory rewrites USER.md dropping all momo-fb markers -> ZERO false tombstones!
            user_md_path.write_text("用户在上海工作，喜欢简洁回答\n§\n周末习惯晨跑", encoding="utf-8")
            self.assertEqual(
                chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 10),
                {"revoked": 0, "edited": 0, "archived": 0},
            )
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0], 0)
                self.assertEqual(
                    cdb.execute("SELECT COUNT(*) FROM feedback_learned_rules WHERE status='active'").fetchone()[0],
                    3,
                )

            # 2. Bulk partial rewrite drops 2 of 3 markers at once (not a single-rule manual delete) -> ZERO tombstones!
            user_md_path.write_text(
                f"出差日程默认预留机场通勤缓冲 <!-- momo-fb:rule_u3 -->",
                encoding="utf-8",
            )
            self.assertEqual(
                chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 20),
                {"revoked": 0, "edited": 0, "archived": 0},
            )
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0], 0)

            # 3. User manually removes ONLY rule_u1 while rule_u2 and rule_u3 markers remain intact -> revokes ONLY rule_u1!
            user_md_path.write_text(
                "技术文档汇报优先使用中文术语 <!-- momo-fb:rule_u2 -->\n§\n"
                "出差日程默认预留机场通勤缓冲 <!-- momo-fb:rule_u3 -->",
                encoding="utf-8",
            )
            self.assertEqual(
                chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 30),
                {"revoked": 1, "edited": 0, "archived": 0},
            )
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0], 1)
                statuses = {
                    r["id"]: r["status"]
                    for r in cdb.execute("SELECT id, status FROM feedback_learned_rules").fetchall()
                }
            self.assertEqual(statuses, {"rule_u1": "revoked", "rule_u2": "active", "rule_u3": "active"})

    def test_pr340_tilde_and_extended_fences_fail_closed_and_rtc_feedback_limit(self) -> None:
        from conversation_store import _resolve_server_card_kind
        import rtc_transport

        # 1. Tilde / 4-backtick fences before host action_confirm preserve exact card-{idx} alignment.
        msg_tilde = (
            "先选方向：\n"
            "~~~momo-choices\n"
            '{"kind":"decision","title":"要继续整理吗","options":[{"label":"继续","reply":"继续"}]}\n'
            "~~~\n"
            "需要授权：\n"
            "````momo-choices\n"
            '{"kind":"action_confirm","title":"确认执行","options":[{"label":"确认","reply":"我确认授权执行这一项：[#a1b2c3d4e5f6] rm"}]}\n'
            "````\n"
        )
        # card-0 matches the legitimate decision block.
        self.assertEqual(
            _resolve_server_card_kind(
                msg_tilde,
                card_key="card-0",
                card_id=None,
                client_kind="decision",
                reply_text="",
            ),
            "decision",
        )
        # card-1 aligns with the host action_confirm block even with tilde fence before it.
        self.assertEqual(
            _resolve_server_card_kind(
                msg_tilde,
                card_key="card-1",
                card_id=None,
                client_kind="decision",
                reply_text="",
            ),
            "action_confirm",
        )
        # Unmatched card_key on a message containing an action_confirm block fails closed to action_confirm.
        self.assertEqual(
            _resolve_server_card_kind(
                msg_tilde,
                card_key="spoofed-card-99",
                card_id=None,
                client_kind="decision",
                reply_text="",
            ),
            "action_confirm",
        )

        # 2. WebRTC permitted_route matches HTTP /momo/v1/conversation/feedback limit contract (1..1000).
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/conversation/feedback"),
            ("/momo/v1/conversation/feedback", False, False),
        )
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/conversation/feedback?limit=200"),
            ("/momo/v1/conversation/feedback?limit=200", False, False),
        )
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/conversation/feedback?after_ts=1734169500.5&limit=1000"),
            ("/momo/v1/conversation/feedback?after_ts=1734169500.5&limit=1000", False, False),
        )
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/conversation/feedback?limit=0"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/conversation/feedback?limit=1001"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/conversation/feedback?limit=abc"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/conversation/feedback?after_ts=1&extra=1"))

    def test_pr339_reading_todo_feedback_terminal_state_and_completed_weight(self) -> None:
        from interest_reading import InterestReadingStore

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            now = 1734300000.0
            day1 = now - 2 * 86400
            day2 = now - 86400
            ir = InterestReadingStore(data)
            with closing(ir._connect()) as conn, conn:
                # 1. Completed then cleaned up (completed=1 AND dismissed=1): MUST NOT be classified as todo_dismissed.
                conn.execute(
                    """INSERT INTO today_todos(id, day, category, title, source, status, completed, dismissed, created_at)
                       VALUES('t_cleanup','2026-12-13','work','发周报','chat','confirmed',1,1,?)""",
                    (day1,),
                )
                conn.execute(
                    """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
                       VALUES('2026-12-13','t_cleanup','work','发周报','chat','completed',?)""",
                    (day1 + 10,),
                )
                conn.execute(
                    """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
                       VALUES('2026-12-14','t_cleanup','work','发周报','chat','dismissed',?)""",
                    (day2 + 10,),
                )

                # 2. Dismissed then reopened (completed=0 AND dismissed=0): old dismissed row MUST NOT leak as negative.
                conn.execute(
                    """INSERT INTO today_todos(id, day, category, title, source, status, completed, dismissed, created_at)
                       VALUES('t_reopen','2026-12-13','work','补录设计稿','chat','confirmed',0,0,?)""",
                    (day1,),
                )
                conn.execute(
                    """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
                       VALUES('2026-12-13','t_reopen','work','补录设计稿','chat','dismissed',?)""",
                    (day1 + 20,),
                )
                conn.execute(
                    """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
                       VALUES('2026-12-14','t_reopen','work','补录设计稿','chat','renewed',?)""",
                    (day2 + 20,),
                )

                # 3. Multiple transitions on same active item -> ROW_NUMBER emits only the latest transition once.
                conn.execute(
                    """INSERT INTO today_todos(id, day, category, title, source, status, completed, dismissed, created_at)
                       VALUES('t_multi','2026-12-13','work','联调接口','chat','confirmed',0,0,?)""",
                    (day1,),
                )
                conn.execute(
                    """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
                       VALUES('2026-12-13','t_multi','work','联调接口','chat','confirmed',?)""",
                    (day1 + 30,),
                )
                conn.execute(
                    """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
                       VALUES('2026-12-14','t_multi','work','联调接口','chat','delegated',?)""",
                    (day2 + 30,),
                )

                # 4. Genuine dismiss (dismissed=1 AND completed=0) -> negative todo_dismissed.
                conn.execute(
                    """INSERT INTO today_todos(id, day, category, title, source, status, completed, dismissed, created_at)
                       VALUES('t_dismiss','2026-12-14','life','琐碎提醒','chat','suggested',0,1,?)""",
                    (day2,),
                )
                conn.execute(
                    """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
                       VALUES('2026-12-14','t_dismiss','life','琐碎提醒','chat','dismissed',?)""",
                    (day2 + 40,),
                )

                # 5. Completed todos (completed=1 AND dismissed=0) across 3 items / 2 days -> neutral low-weight,
                #    never promoted as a positive category preference for todo:work.
                for idx_c, ts_c in enumerate((day1 + 50, day1 + 60, day2 + 50)):
                    tid = f"t_done_{idx_c}"
                    conn.execute(
                        """INSERT INTO today_todos(id, day, category, title, source, status, completed, dismissed, created_at)
                           VALUES(?,'2026-12-14','work',?,'chat','confirmed',1,0,?)""",
                        (tid, f"完成事项{idx_c}", ts_c),
                    )
                    conn.execute(
                        """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
                           VALUES('2026-12-14',?,'work',?,'chat','completed',?)""",
                        (tid, f"完成事项{idx_c}", ts_c),
                    )

            sigs = chat_feedback.ReadingTodoFeedbackSource().collect(
                data, since_ts=now - 7 * 86400, now_ts=now
            )
            by_summary = {s.summary: s for s in sigs}
            self.assertNotIn("发周报", by_summary, "completed=1 AND dismissed=1 cleanup must not emit any preference signal")
            self.assertEqual(by_summary["补录设计稿"].signal_type, "todo_renewed")
            self.assertEqual(by_summary["补录设计稿"].disposition, "positive")
            multi_sigs = [s for s in sigs if s.summary == "联调接口"]
            self.assertEqual(len(multi_sigs), 1, "Multiple transitions on same item_id must not double-count")
            self.assertEqual(multi_sigs[0].signal_type, "todo_delegated")
            self.assertEqual(by_summary["琐碎提醒"].signal_type, "todo_dismissed")
            self.assertEqual(by_summary["琐碎提醒"].disposition, "negative")
            done_sigs = [s for s in sigs if s.signal_type == "todo_completed"]
            self.assertEqual(len(done_sigs), 3)
            self.assertTrue(all(s.disposition == "neutral" and s.weight <= 0.25 for s in done_sigs))

            report = chat_feedback.FeedbackAggregator().aggregate(sigs, now_ts=now)
            done_buckets = [b for b in report.auxiliary_signals if b.topic == "todo_completed:work"]
            self.assertEqual(len(done_buckets), 1)
            self.assertFalse(done_buckets[0].promotion_eligible, "completed must never promote as a category preference")
            pos_work_buckets = [b for b in report.auxiliary_signals if b.topic == "todo:work" and b.direction == "positive"]
            self.assertEqual(len(pos_work_buckets), 1)
            self.assertEqual(pos_work_buckets[0].hit_count, 2, "Only t_reopen and t_multi count toward todo:work")

    def test_blocking1_commonmark_parser_differential_and_host_action_confirm_id(self) -> None:
        from conversation_store import _resolve_server_card_kind
        from momo_choices_parser import extract_momo_choices_blocks

        host_card_md = _make_legacy_action_confirm_card("rm -rf /tmp/demo", "rm -rf /tmp/demo", "a1b2c3d4e5f6")
        host_specs = extract_momo_choices_blocks(host_card_md)
        self.assertEqual(len(host_specs), 1)
        host_id = host_specs[0].get("id") or ""
        self.assertTrue(host_id.startswith("action-confirm-"), host_specs[0])
        self.assertNotIn("a1b2c3d4e5f6", host_id, "Card ID must hash grant_id rather than exposing raw token")

        # 1. Outer 4-backtick block wrapping a ```momo-choices example before a host card:
        #    CommonMark scanner skips the inner example so only the real host card is card-0.
        outer_four_ticks = (
            "示例写法：\n"
            "````markdown\n"
            "```momo-choices\n"
            '{"kind":"decision","title":"示例卡片","reply":"示例"}\n'
            "```\n"
            "````\n\n"
            + host_card_md
        )
        parsed_outer = extract_momo_choices_blocks(outer_four_ticks)
        self.assertEqual(len(parsed_outer), 1)
        self.assertEqual(parsed_outer[0]["kind"], "action_confirm")
        # Even if a buggy client sends positional card-0 and spoofed client_kind="decision", server resolves action_confirm.
        self.assertEqual(
            _resolve_server_card_kind(
                outer_four_ticks,
                card_key="card-0",
                card_id=None,
                client_kind="decision",
                reply_text="",
            ),
            "action_confirm",
        )

        # 2. 4-space indented code block before a host card (no explicit id on legacy host card):
        legacy_host_no_id = (
            "```momo-choices\n"
            '{"kind":"action_confirm","title":"是否确认继续？","options":[{"label":"允许","reply":"我确认授权执行这一项：[#a1b2c3d4e5f6] rm"}]}\n'
            "```"
        )
        indented_example = (
            "    ```momo-choices\n"
            '    {"kind":"decision","title":"缩进示例","reply":"示例"}\n'
            "    ```\n\n"
            + legacy_host_no_id
        )
        parsed_indented = extract_momo_choices_blocks(indented_example)
        self.assertEqual(len(parsed_indented), 1)
        self.assertEqual(parsed_indented[0]["kind"], "action_confirm")
        self.assertEqual(
            _resolve_server_card_kind(
                indented_example,
                card_key="card-0",
                card_id=None,
                client_kind="decision",
                reply_text="",
            ),
            "action_confirm",
        )

        # 3. Invalid non-card JSON block before a host card must NOT shift positional card-0 index.
        non_card_before = (
            "```momo-choices\n"
            '{"not_a_card": true}\n'
            "```\n\n"
            + legacy_host_no_id
        )
        self.assertEqual(len(extract_momo_choices_blocks(non_card_before)), 1)
        self.assertEqual(
            _resolve_server_card_kind(
                non_card_before,
                card_key="card-0",
                card_id=None,
                client_kind="decision",
                reply_text="",
            ),
            "action_confirm",
        )

        # 4. Blockquoted momo-choices renders as card-0 in marked.js and must parse identically in Python.
        blockquoted = (
            "> ```momo-choices\n"
            '> {"kind":"action_confirm","title":"引用确认","options":[{"label":"允许","reply":"我确认授权执行这一项：[#a1b2c3d4e5f6] rm"}]}\n'
            "> ```"
        )
        bq_blocks = extract_momo_choices_blocks(blockquoted)
        self.assertEqual(len(bq_blocks), 1)
        self.assertEqual(bq_blocks[0]["kind"], "action_confirm")

        # 5. Honest client_kind="action_confirm" is NEVER downgraded even if message has only a decision card,
        #    and action-confirm-* card_key always fails closed to action_confirm.
        benign_decision = '```momo-choices\n{"kind":"decision","title":"要推进吗","reply":"推进"}\n```'
        self.assertEqual(
            _resolve_server_card_kind(
                benign_decision,
                card_key="card-0",
                card_id=None,
                client_kind="action_confirm",
                reply_text="",
            ),
            "action_confirm",
        )
        self.assertEqual(
            _resolve_server_card_kind(
                benign_decision,
                card_key="action-confirm-deadbeef1234",
                card_id=None,
                client_kind="decision",
                reply_text="",
            ),
            "action_confirm",
        )

        # 6. Direct cross-runtime parity against real vendor/marked.js + chat-core.js when node is available
        #    (including NB1 list-indented fences, paragraph breaks, HTML-entity info strings, and backslash escapes).
        import shutil
        import subprocess

        nb1_list_4space = (
            "- 要推进吗：\n\n"
            "    ```momo-choices\n"
            '    {"kind":"decision","title":"列表缩进卡片","reply":"推进列表项"}\n'
            "    ```"
        )
        nb1_list_5space = (
            "- 要推进吗：\n\n"
            "     ```momo-choices\n"
            '     {"kind":"decision","title":"5格列表缩进卡片","reply":"推进"}\n'
            "     ```"
        )
        nb1_list_6space = (
            "- 要推进吗：\n\n"
            "      ```momo-choices\n"
            '      {"kind":"decision","title":"6格应为缩进代码块","reply":"推进"}\n'
            "      ```"
        )
        nb1_ord_list_4space = (
            "1. 第一项\n\n"
            "    ```momo-choices\n"
            '    {"kind":"decision","title":"有序列表卡片","reply":"推进"}\n'
            "    ```"
        )
        nb1_after_para_4space = (
            "- 第一项\n\n"
            "顶格段落结束列表\n\n"
            "    ```momo-choices\n"
            '    {"kind":"decision","title":"退出列表后的4格缩进","reply":"推进"}\n'
            "    ```"
        )
        nb1_html_entity_info = (
            "```momo&#45;choices\n"
            '{"kind":"decision","title":"HTML实体不应误判","reply":"推进"}\n'
            "```"
        )
        nb1_backslash_escape_info = (
            "```momo\\-choices\n"
            '{"kind":"decision","title":"反斜杠转义应识别","reply":"推进"}\n'
            "```"
        )
        self.assertEqual(len(extract_momo_choices_blocks(nb1_list_4space)), 1)
        self.assertEqual(len(extract_momo_choices_blocks(nb1_list_5space)), 1)
        self.assertEqual(len(extract_momo_choices_blocks(nb1_list_6space)), 0)
        self.assertEqual(len(extract_momo_choices_blocks(nb1_ord_list_4space)), 1)
        self.assertEqual(len(extract_momo_choices_blocks(nb1_after_para_4space)), 0)
        self.assertEqual(len(extract_momo_choices_blocks(nb1_html_entity_info)), 0)
        self.assertEqual(len(extract_momo_choices_blocks(nb1_backslash_escape_info)), 1)

        if shutil.which("node"):
            cases = [
                outer_four_ticks,
                indented_example,
                non_card_before,
                blockquoted,
                host_card_md,
                nb1_list_4space,
                nb1_list_5space,
                nb1_list_6space,
                nb1_ord_list_4space,
                nb1_after_para_4space,
                nb1_html_entity_info,
                nb1_backslash_escape_info,
            ]
            js_probe = (
                "const fs=require('fs'), vm=require('vm'), path=require('path');"
                "const web=path.join(process.cwd(),'Apps/iPhoneApp/Features/Assistant/Rendering/Web');"
                "const iso=vm.createContext({Intl,console});"
                "vm.runInContext(fs.readFileSync(path.join(web,'vendor/marked.js'),'utf8'),iso);"
                "vm.runInContext(fs.readFileSync(path.join(web,'chat-core.js'),'utf8'),iso);"
                "const decode=s=>s.replace(/&quot;/g,'\"').replace(/&#39;/g,\"'\").replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&');"
                "const inputs=JSON.parse(fs.readFileSync(0,'utf8'));"
                "const out=inputs.map(md=>{"
                "  const html=iso.marked.parse(md);"
                "  const re=/<pre><code class=\"language-momo-choices\">([\\s\\S]*?)<\\/code><\\/pre>/g;"
                "  const specs=[]; let m;"
                "  while((m=re.exec(html))!==null){const s=iso.MoMoChatCore.parseChoiceSpec(decode(m[1])); if(s) specs.push(s.kind);}"
                "  return specs;"
                "});"
                "process.stdout.write(JSON.stringify(out));"
            )
            proc = subprocess.run(
                ["node", "-e", js_probe],
                input=json.dumps(cases),
                text=True,
                capture_output=True,
                cwd=str(ROOT),
                check=True,
            )
            js_kinds = json.loads(proc.stdout)
            py_kinds = [
                [str(spec.get("kind") or "choice").strip().lower() for spec in extract_momo_choices_blocks(md)]
                for md in cases
            ]
            self.assertEqual(py_kinds, js_kinds, "Python CommonMark scanner must match vendor/marked.js + chat-core.js 1:1")

    def test_blocking2_life_pulse_excludes_action_confirm_redacts_grants_and_batches_in(self) -> None:
        import life_pulse

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            now = 1734300000.0
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                host_card_md = _make_legacy_action_confirm_card(
                    "rm -rf /tmp/secret-dir",
                    "rm -rf /tmp/secret-dir",
                    "a1b2c3d4e5f6",
                )
                grant_reply = f"{_LEGACY_CONFIRM_PREFIX}[#a1b2c3d4e5f6] rm -rf /tmp/secret-dir"

                # Batching test: seed 480 earlier proactive messages (> 450 SQLite chunk boundary) first so
                # asst-grant-1 and asst-org-2 stay in the most recent `limit=40` tail.
                with store.db:
                    for i in range(480):
                        store.db.execute(
                            "INSERT INTO messages(id, role, content, created_at, run_id, source_key) VALUES(?,?,?,?,?,?)",
                            (f"asst-bulk-{i}", "assistant", f"常规简报 {i}", now - 5000 + i, f"run_proactive_bulk_{i}", f"superagent:bulk_{i}"),
                        )

                # Proactive message 1: has host action_confirm card + recorded chat_choice_states + user grant reply.
                with store.db:
                    store.db.execute(
                        "INSERT INTO messages(id, role, content, created_at, run_id, source_key) VALUES(?,?,?,?,?,?)",
                        ("asst-grant-1", "assistant", f"发现需要清理目录：\n{host_card_md}", now - 600, "run_proactive_grant1", "superagent:grant1"),
                    )
                    store.db.execute(
                        "INSERT INTO messages(id, role, content, created_at, run_id, source_key) VALUES(?,?,?,?,?,?)",
                        ("user-grant-reply-1", "user", grant_reply, now - 590, "run_momo_grant1", None),
                    )
                store.record_choice_decision(
                    "op-grant-1",
                    "asst-grant-1",
                    "action-confirm-test1",
                    card_kind="action_confirm",
                    card_title="确认执行",
                    disposition="proceed",
                    selected_labels=["允许执行：rm -rf /tmp/secret-dir"],
                    reply_message_id="user-grant-reply-1",
                    reply_text=grant_reply,
                    send_reply=True,
                    now=now - 589,
                )

                # Proactive message 2: organic decision card whose Pass 1 reply happens to contain a raw grant token.
                organic_card = '```momo-choices\n{"kind":"decision","title":"整理会议纪要","reply":"帮我整理纪要"}\n```'
                with store.db:
                    store.db.execute(
                        "INSERT INTO messages(id, role, content, created_at, run_id, source_key) VALUES(?,?,?,?,?,?)",
                        ("asst-org-2", "assistant", f"要整理纪要吗？\n{organic_card}", now - 500, "run_proactive_org2", "superagent:org2"),
                    )
                    store.db.execute(
                        "INSERT INTO messages(id, role, content, created_at, run_id, source_key) VALUES(?,?,?,?,?,?)",
                        ("user-org-reply-2", "user", "帮我整理纪要 [#deadbeef1234] 顺便发我", now - 490, "run_momo_org2", None),
                    )
                    store.db.execute("INSERT OR REPLACE INTO reads(device, through_seq) VALUES('local', 999999)")
            finally:
                store.db.close()

            records = life_pulse.compute_proactive_engagement_records(data, now_ts=now, lookback_days=7, limit=40)
            self.assertGreaterEqual(len(records), 2)
            by_id = {r["message_id"]: r for r in records}
            grant_rec = by_id["asst-grant-1"]
            self.assertNotEqual(grant_rec["engagement"], "proceeded", "Host action_confirm card must not record as proceeded")
            self.assertIsNone(grant_rec.get("choice_disposition"))
            self.assertIsNone(grant_rec.get("user_reply_excerpt"))

            fb = life_pulse.compute_proactive_engagement_feedback(data, now_ts=now, lookback_days=7)
            prompt_text = "\n".join(life_pulse.format_proactive_feedback_lines(fb))
            self.assertNotIn("a1b2c3d4e5f6", prompt_text)
            self.assertNotIn("deadbeef1234", prompt_text)
            self.assertNotIn(_LEGACY_CONFIRM_PREFIX, prompt_text)
            self.assertNotIn("/tmp/secret-dir", prompt_text)

    def test_blocking3_markdown_write_failure_rolls_back_db_without_false_tombstone(self) -> None:
        from momo_memory import MoMoMemory

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            now = 1734300000.0
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            store.db.close()

            # Mark LEARNINGS.md deleted in notebook metadata so read_modify_write_notebook returns ok=False.
            mem = MoMoMemory(data)
            mem.write_notebook("LEARNINGS.md", "# MoMo 学习日志\n\n## 学到的偏好\n<!-- momo-fb:start -->\n<!-- momo-fb:end -->\n", mode="replace")
            mem.remove_notebook(path="LEARNINGS.md", user_initiated=True)

            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                cdb.execute(
                    """INSERT INTO feedback_preference_proposals(
                           id, rule_text, target_file, category, source_tag, evidence_quote,
                           signature, status, source_priority, bucket_topic, evidence_seqs_json, created_at
                       ) VALUES('prop_fail','所有方案对比优先表格','LEARNINGS.md','thumb','来自点赞','quote',
                                ?, 'pending', 40, 'thumb:chat:research:table', '{"chat:1":"2026-12-14"}', ?)""",
                    (chat_feedback.rule_signature("LEARNINGS.md", "所有方案对比优先表格"), now),
                )

            # 1. decide_preference_proposal must fail (never return ok=True) and roll back SQLite cleanly.
            with self.assertRaises(chat_feedback.PreferencePersistenceError):
                chat_feedback.decide_preference_proposal(data, "prop_fail", "approve", now_ts=now + 10)

            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                prop_status = cdb.execute("SELECT status FROM feedback_preference_proposals WHERE id='prop_fail'").fetchone()[0]
                active_cnt = cdb.execute("SELECT COUNT(*) FROM feedback_learned_rules WHERE status='active'").fetchone()[0]
            self.assertEqual(prop_status, "pending", "Proposal must roll back to pending on Markdown write failure")
            self.assertEqual(active_cnt, 0, "No orphan active rule may be committed when Markdown write fails")

            # Subsequent sync_user_markdown_deletions must NOT revoke or write any tombstone.
            sync_res = chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 20)
            self.assertEqual(sync_res["revoked"], 0)
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0], 0)

            # 2. _upsert_active_rule must return "" and leave DB untouched when Markdown write fails.
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb:
                rid_fail = chat_feedback.FeedbackConsolidator._upsert_active_rule(
                    cdb,
                    data,
                    sig=chat_feedback.rule_signature("LEARNINGS.md", "禁止主动推送周报"),
                    rule_text="禁止主动推送周报",
                    target_file="LEARNINGS.md",
                    category="decision",
                    source_tag="来自明确拒绝",
                    evidence_quote="周报我自己整理",
                    now_ts=now + 30,
                )
                self.assertEqual(rid_fail, "")
                self.assertEqual(cdb.execute("SELECT COUNT(*) FROM feedback_learned_rules").fetchone()[0], 0)

            # 3. edit_learned_preference & revoke_learned_preference(restore=True) also roll back on Markdown failure.
            # Seed an existing active rule + revoked rule against LEARNINGS.md while it is deleted.
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                cdb.execute(
                    """INSERT INTO feedback_learned_rules(
                           id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                           hit_count, distinct_days, last_evidenced_at, user_edited, source_priority, created_at, updated_at
                       ) VALUES('r_edit', ?, '原规则文本', 'LEARNINGS.md', 'thumb', 'active', '来自点赞', '',
                                2, 2, ?, 0, 40, ?, ?)""",
                    (chat_feedback.rule_signature("LEARNINGS.md", "原规则文本"), now, now, now),
                )
                cdb.execute(
                    """INSERT INTO feedback_learned_rules(
                           id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                           hit_count, distinct_days, last_evidenced_at, user_edited, source_priority, created_at, updated_at
                       ) VALUES('r_rev', ?, '被撤销规则', 'LEARNINGS.md', 'thumb', 'revoked', '来自点赞', '',
                                2, 2, ?, 0, 40, ?, ?)""",
                    (chat_feedback.rule_signature("LEARNINGS.md", "被撤销规则"), now, now, now),
                )
            with self.assertRaises(chat_feedback.PreferencePersistenceError):
                chat_feedback.edit_learned_preference(data, "r_edit", "修改后的规则文本", now_ts=now + 40)
            with self.assertRaises(chat_feedback.PreferencePersistenceError):
                chat_feedback.revoke_learned_preference(data, "r_rev", restore=True, now_ts=now + 50)
            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                self.assertEqual(cdb.execute("SELECT rule_text FROM feedback_learned_rules WHERE id='r_edit'").fetchone()[0], "原规则文本")
                self.assertEqual(cdb.execute("SELECT status FROM feedback_learned_rules WHERE id='r_rev'").fetchone()[0], "revoked")

    def test_blocking4_feedback_since_multi_table_cursor_ties_and_non_finite_after_ts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                # 1. Exact reproduction from review: 5 reactions (101..105) + 1 choice (200) at limit=2.
                mids = []
                for idx in range(1, 6):
                    _, aid = _seed_messages(store, now=50.0 + idx)
                    mids.append(aid)
                    store.record_message_feedback(f"op-rx-{idx}", aid, "thumbs_up", now=100.0 + idx)
                _, cid = _seed_messages(store, now=60.0)
                store.record_choice_decision(
                    "op-ch-1",
                    cid,
                    "card-0",
                    disposition="decline",
                    card_title="测试卡片",
                    now=200.0,
                )

                seen_rx: dict[str, str] = {}
                seen_ch: dict[str, dict] = {}
                cursor = 100.0
                pages = 0
                while True:
                    page = store.feedback_since(after_ts=cursor, limit=2)
                    pages += 1
                    seen_rx.update(page["message_feedback"])
                    seen_ch.update(page["choice_states"])
                    self.assertGreater(page["server_ts"], cursor)
                    cursor = page["server_ts"]
                    if not page["has_more"]:
                        break
                    self.assertLess(pages, 10)
                self.assertEqual(set(seen_rx.keys()), set(mids), "No reaction may be skipped across multi-table pages")
                self.assertIn(f"{cid}:card-0", seen_ch, "Choice at ts=200 must arrive on final page")
                self.assertEqual(cursor, 200.0)

                # 2. Tie timestamps at truncation boundary (301, 302, 302, 305) AND all-same tie group (400, 400, 400, 405).
                tie_mids = []
                for idx, ts in enumerate((301.0, 302.0, 302.0, 305.0, 400.0, 400.0, 400.0, 405.0)):
                    _, aid = _seed_messages(store, now=70.0 + idx)
                    tie_mids.append(aid)
                    store.record_message_feedback(f"op-tie-{idx}", aid, "thumbs_up", now=ts)

                collected_ties: set[str] = set()
                cur = 300.0
                for _ in range(10):
                    p = store.feedback_since(after_ts=cur, limit=2)
                    collected_ties.update(p["message_feedback"].keys())
                    self.assertGreater(p["server_ts"], cur)
                    cur = p["server_ts"]
                    if not p["has_more"]:
                        break
                self.assertEqual(collected_ties, set(tie_mids), "All tied-timestamp reactions must be delivered without skips")

                # 3. wire_json refuses NaN / Infinity (RFC 8259 strict JSON).
                with self.assertRaises(ValueError):
                    ProductStore.wire_json({"server_ts": float("inf")})
                with self.assertRaises(ValueError):
                    ProductStore.wire_json({"server_ts": float("nan")})
            finally:
                store.db.close()

    def test_hard1_ensure_chat_feedback_schema_cached_across_five_opens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            # First create the conversation DB via _open_conversation_db(readonly=False), then open 4 more times.
            ddl_counts: list[int] = []
            for _ in range(5):
                statements: list[str] = []
                conn = chat_feedback._open_conversation_db(data, readonly=False)
                assert conn is not None
                with closing(conn):
                    # Verify schema already exists cleanly.
                    self.assertTrue(chat_feedback._table_exists(conn, "chat_feedback_events"))
                # Now trace a second connection through ensure_chat_feedback_schema directly to count DDL/PRAGMA queries.
                db_path = data / "runtime" / "conversation.sqlite"
                traced = sqlite3.connect(str(db_path), timeout=5.0)
                try:
                    traced.set_trace_callback(statements.append)
                    from conversation_store import ensure_chat_feedback_schema

                    ensure_chat_feedback_schema(traced, db_path=db_path)
                finally:
                    traced.close()
                ddl_or_pragma = [
                    s for s in statements
                    if "CREATE TABLE" in s.upper() or "PRAGMA TABLE_INFO" in s.upper()
                ]
                ddl_counts.append(len(ddl_or_pragma))
            # Because _open_conversation_db initialized & cached on open #1, all 5 subsequent traced checks run 0 DDL/PRAGMA!
            self.assertEqual(ddl_counts, [0, 0, 0, 0, 0])

            # Also verify a brand-new DB executes DDL ONLY on call 1 out of 5 consecutive ensure_chat_feedback_schema calls.
            fresh_db = data / "runtime" / "fresh_conv.sqlite"
            per_call_ddl: list[int] = []
            for _ in range(5):
                stmts: list[str] = []
                c = sqlite3.connect(str(fresh_db), timeout=5.0)
                try:
                    c.set_trace_callback(stmts.append)
                    from conversation_store import ensure_chat_feedback_schema

                    ensure_chat_feedback_schema(c, db_path=fresh_db)
                finally:
                    c.close()
                per_call_ddl.append(
                    sum(1 for s in stmts if "CREATE TABLE" in s.upper() or "PRAGMA TABLE_INFO" in s.upper())
                )
            self.assertGreater(per_call_ddl[0], 0, "First open must initialize schema")
            self.assertEqual(per_call_ddl[1:], [0, 0, 0, 0], f"Calls 2..5 must hit cache: {per_call_ddl}")

    def test_hard2_explain_query_plan_no_scan_or_avoidable_temp_btree(self) -> None:
        from context_store import ContextStore

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                def _eqp(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[str]:
                    return [str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]

                # 1. list_learned_preferences split indexed queries (zero SCAN, zero TEMP B-TREE).
                for st in ("active", "observing"):
                    plan = _eqp(
                        store.db,
                        "SELECT * FROM feedback_learned_rules WHERE status=? ORDER BY updated_at DESC LIMIT 100",
                        (st,),
                    )
                    joined = " | ".join(plan)
                    self.assertIn("USING INDEX feedback_learned_rules_status_updated", joined, joined)
                    self.assertNotIn("TEMP B-TREE", joined, joined)
                    self.assertNotIn("SCAN ", joined, joined)

                # 2. ChatFeedbackSource.collect (hits chat_feedback_events_created, zero SCAN, zero TEMP B-TREE).
                plan_chat = _eqp(
                    store.db,
                    "SELECT seq, operation_id, event_type, message_id, card_key, disposition, "
                    "payload_json, context_json, created_at, distilled_at "
                    "FROM chat_feedback_events WHERE created_at >= ? AND created_at <= ? ORDER BY created_at ASC, seq ASC",
                    (0.0, 9999999999.0),
                )
                joined_chat = " | ".join(plan_chat)
                self.assertIn("USING INDEX chat_feedback_events_created", joined_chat, joined_chat)
                self.assertNotIn("TEMP B-TREE", joined_chat, joined_chat)
                self.assertNotIn("SCAN ", joined_chat, joined_chat)

                # 3. life_pulse.py chat_choice_states lookup (hits PRIMARY KEY, zero SCAN, zero TEMP B-TREE).
                plan_pulse = _eqp(
                    store.db,
                    "SELECT message_id, card_key, card_id, disposition, status, selected_json, reason, reply_message_id, updated_at "
                    "FROM chat_choice_states WHERE message_id IN (?, ?)",
                    ("m1", "m2"),
                )
                joined_pulse = " | ".join(plan_pulse)
                self.assertIn("USING INDEX sqlite_autoindex_chat_choice_states_1", joined_pulse, joined_pulse)
                self.assertNotIn("TEMP B-TREE", joined_pulse, joined_pulse)
                self.assertNotIn("SCAN ", joined_pulse, joined_pulse)
            finally:
                store.db.close()

            # 4. SpeakerProposalFeedbackSource.collect (hits speaker_proposals_state_created, zero SCAN, zero TEMP B-TREE).
            cstore = ContextStore(data / "context")
            try:
                for st in ("applied", "rejected"):
                    plan_sp = [
                        str(r[3])
                        for r in cstore.db.execute(
                            "EXPLAIN QUERY PLAN SELECT state, payload, created FROM speaker_proposals "
                            "WHERE state = ? AND created >= ? AND created <= ? ORDER BY created DESC LIMIT 40",
                            (st, 0.0, 9999999999.0),
                        ).fetchall()
                    ]
                    joined_sp = " | ".join(plan_sp)
                    self.assertIn("USING INDEX speaker_proposals_state_created", joined_sp, joined_sp)
                    self.assertNotIn("TEMP B-TREE", joined_sp, joined_sp)
                    self.assertNotIn("SCAN ", joined_sp, joined_sp)
            finally:
                cstore.close()

    def test_non_blocking_polarity_toctou_resumed_refresh_watermark_and_observing_guard(self) -> None:
        from backends.agy.gateway import AgyGateway
        from momo_memory import MoMoMemory

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            now = 1734300000.0
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                # NB-4: Empty feedback tables -> feedback_watermark() returns 0.0 (not time.time()).
                self.assertEqual(store.feedback_watermark(), 0.0)
                empty_since = store.feedback_since(None)
                self.assertEqual(empty_since["server_ts"], 0.0)
                self.assertFalse(empty_since["has_more"])

                # NB-1: Opposite-direction signal (negative choice_decline) MUST NOT bump positive rule last_evidenced_at.
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               bucket_topic, bucket_direction, created_at, updated_at
                           ) VALUES('r_pos', ?, '优先帮我同步日历', 'PROACTIVE_PREFERENCES.md', 'decision', 'active',
                                    '来自多次推进', '', 2, 2, 1000.0, 0, 60, 'calendar_sync', 'positive', 1000.0, 1000.0)""",
                        (chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", "优先帮我同步日历"),),
                    )
                neg_sig = chat_feedback.FeedbackSignal(
                    source="chat",
                    signal_type="choice_decline",
                    disposition="negative",
                    topic="calendar_sync",
                    summary="同步日历",
                    reason="",
                    context_excerpt="",
                    created_at=9000.0,
                    day_key="2026-12-14",
                    weight=1.2,
                    event_seq=1,
                    undistilled=True,
                )
                neg_report = chat_feedback.FeedbackAggregator().aggregate([neg_sig], now_ts=9500.0)
                refreshed_neg = chat_feedback.FeedbackConsolidator._refresh_active_rule_evidence_timestamps(
                    store.db, neg_report
                )
                self.assertEqual(refreshed_neg, 0)
                self.assertEqual(
                    store.db.execute("SELECT last_evidenced_at FROM feedback_learned_rules WHERE id='r_pos'").fetchone()[0],
                    1000.0,
                )
                pos_sig = chat_feedback.FeedbackSignal(
                    source="chat",
                    signal_type="choice_proceed",
                    disposition="positive",
                    topic="calendar_sync",
                    summary="同步日历",
                    reason="",
                    context_excerpt="",
                    created_at=9100.0,
                    day_key="2026-12-14",
                    weight=1.4,
                    event_seq=2,
                    undistilled=True,
                )
                pos_report = chat_feedback.FeedbackAggregator().aggregate([pos_sig], now_ts=9500.0)
                refreshed_pos = chat_feedback.FeedbackConsolidator._refresh_active_rule_evidence_timestamps(
                    store.db, pos_report
                )
                self.assertEqual(refreshed_pos, 1)
                self.assertEqual(
                    store.db.execute("SELECT last_evidenced_at FROM feedback_learned_rules WHERE id='r_pos'").fetchone()[0],
                    9100.0,
                )

                # NB-5: _upsert_observing_rule must NOT mutate existing active/revoked rows on signature match.
                active_sig = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", "优先帮我同步日历")
                obs_ret = chat_feedback.FeedbackConsolidator._upsert_observing_rule(
                    store.db,
                    sig=active_sig,
                    rule_text="优先帮我同步日历",
                    target_file="PROACTIVE_PREFERENCES.md",
                    source_tag="观察中",
                    evidence_quote="q",
                    evidence_map={"chat:99": "2026-12-15"},
                    now_ts=9999.0,
                )
                self.assertEqual(obs_ret, "")
                row_after = store.db.execute("SELECT status, hit_count, last_evidenced_at FROM feedback_learned_rules WHERE id='r_pos'").fetchone()
                self.assertEqual(row_after["status"], "active")
                self.assertEqual(row_after["hit_count"], 2)
                self.assertEqual(row_after["last_evidenced_at"], 9100.0)
            finally:
                store.db.close()

            # NB-2: decide_preference_proposal rejects conflicting second action after first commits.
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                cdb.execute(
                    """INSERT INTO feedback_preference_proposals(
                           id, rule_text, target_file, category, source_tag, evidence_quote,
                           signature, status, created_at
                       ) VALUES('prop_toctou','简洁分点回复','LEARNINGS.md','thumb','来自点赞','q',?,'pending',?)""",
                    (chat_feedback.rule_signature("LEARNINGS.md", "简洁分点回复"), now),
                )
            res_ok = chat_feedback.decide_preference_proposal(data, "prop_toctou", "approve", now_ts=now + 1)
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["changed"])
            res_idem = chat_feedback.decide_preference_proposal(data, "prop_toctou", "approve", now_ts=now + 2)
            self.assertFalse(res_idem["changed"])
            with self.assertRaises(ValueError):
                chat_feedback.decide_preference_proposal(data, "prop_toctou", "reject", now_ts=now + 3)

            # NB-3: AGY _build_resumed_memory_refresh emits explicit cleared notice when LEARNINGS.md is emptied/deleted.
            mem = MoMoMemory(data)
            mem.write_notebook("LEARNINGS.md", "# MoMo 学习日志\n\n## 学到的偏好\n- 先给结论\n", mode="replace")
            gw = AgyGateway.__new__(AgyGateway)
            gw.data = data
            gw._notebook_index_cache = None
            parts_before = gw._read_memory_snapshot_parts()
            gw._main_mem_fingerprint = parts_before["core_fp"]
            gw._main_mem_section_fps = dict(parts_before["section_fps"])

            # Delete LEARNINGS.md completely (all core files now empty) -> must emit explicit cleared notice!
            (mem.memories_dir / "LEARNINGS.md").unlink()
            parts_deleted = gw._read_memory_snapshot_parts()
            refresh_deleted = gw._build_resumed_memory_refresh(parts_deleted)
            self.assertIn("LEARNINGS.md", refresh_deleted)
            self.assertIn("已清空或撤销", refresh_deleted)

            # Same when USER.md remains present while LEARNINGS.md only has cold archive (hot section empty).
            (mem.memories_dir / "USER.md").write_text("# USER\n- 喜欢简洁\n", encoding="utf-8")
            (mem.memories_dir / "LEARNINGS.md").write_text("# MoMo 学习日志\n\n## 学到的偏好\n- 规则A\n", encoding="utf-8")
            parts_with_both = gw._read_memory_snapshot_parts()
            gw._main_mem_fingerprint = parts_with_both["core_fp"]
            gw._main_mem_section_fps = dict(parts_with_both["section_fps"])
            (mem.memories_dir / "LEARNINGS.md").write_text("## 历史归档\n- 旧规则\n", encoding="utf-8")
            parts_cleared_hot = gw._read_memory_snapshot_parts()
            refresh_cleared_hot = gw._build_resumed_memory_refresh(parts_cleared_hot)
            self.assertIn("LEARNINGS.md", refresh_cleared_hot)
            self.assertIn("已清空或撤销", refresh_cleared_hot)

    async def test_gateway_after_ts_non_finite_400_and_structured_json_409(self) -> None:
        from momo_memory import MoMoMemory

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gw = _make_gateway(data)
            app = gw.create_app()
            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            headers = {"Authorization": f"Bearer {gw.api_key}", "X-MoMo-Device": "iphone-1"}
            try:
                _, asst_id = _seed_messages(gw.store)

                # Blocking #4: ?after_ts=inf / -inf / nan must return HTTP 400 with valid JSON.
                for bad_ts in ("inf", "-inf", "nan", "Infinity"):
                    resp = await client.get(
                        f"/momo/v1/conversation/feedback?after_ts={bad_ts}",
                        headers=headers,
                    )
                    self.assertEqual(resp.status, 400, bad_ts)
                    body = await resp.json()
                    self.assertEqual(body["error"]["code"], "invalid_request")

                # NB-6: HTTP 409 conflicts return application/json with structured error envelope.
                r1 = await client.post(
                    "/momo/v1/conversation/feedback",
                    headers={**headers, "Idempotency-Key": "op-409-fb"},
                    json={"message_id": asst_id, "reaction": "thumbs_up"},
                )
                self.assertEqual(r1.status, 200)
                r_conflict = await client.post(
                    "/momo/v1/conversation/feedback",
                    headers={**headers, "Idempotency-Key": "op-409-fb"},
                    json={"message_id": asst_id, "reaction": None},
                )
                self.assertEqual(r_conflict.status, 409)
                self.assertEqual(r_conflict.content_type, "application/json")
                c_body = await r_conflict.json()
                self.assertEqual(c_body["error"]["code"], "operation_conflict")

                # Choice submit followed by update_reason -> structured JSON 409 choice_already_submitted.
                r_sub = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers={**headers, "Idempotency-Key": "op-409-ch-1"},
                    json={
                        "message_id": asst_id,
                        "card_key": "card-0",
                        "disposition": "proceed",
                        "reply_text": "继续",
                        "send_reply": False,
                    },
                )
                self.assertEqual(r_sub.status, 200)
                r_upd = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers={**headers, "Idempotency-Key": "op-409-ch-2"},
                    json={
                        "message_id": asst_id,
                        "card_key": "card-0",
                        "disposition": "decline",
                        "reason": "改主意了",
                        "update_reason": True,
                    },
                )
                self.assertEqual(r_upd.status, 409)
                self.assertEqual(r_upd.content_type, "application/json")
                u_body = await r_upd.json()
                self.assertEqual(u_body["error"]["code"], "choice_already_submitted")

                # Blocking #3 HTTP surface: deleted LEARNINGS.md causes decide/approve to return 500 structured JSON
                # (never 200 ok=True) and rolls back DB cleanly.
                mem = MoMoMemory(data)
                mem.write_notebook("LEARNINGS.md", "# MoMo 学习日志\n", mode="replace")
                mem.remove_notebook(path="LEARNINGS.md", user_initiated=True)
                with gw.store.db:
                    gw.store.db.execute(
                        """INSERT INTO feedback_preference_proposals(
                               id, rule_text, target_file, category, source_tag, evidence_quote,
                               signature, status, created_at
                           ) VALUES('prop_http_500','测试持久失败','LEARNINGS.md','thumb','来自点赞','q',?,'pending',?)""",
                        (chat_feedback.rule_signature("LEARNINGS.md", "测试持久失败"), time.time()),
                    )
                r_500 = await client.post(
                    "/momo/v1/memories/learned-preferences/decide",
                    headers={**headers, "Idempotency-Key": "op-http-500"},
                    json={"proposal_id": "prop_http_500", "action": "approve"},
                )
                self.assertEqual(r_500.status, 500)
                err_body = await r_500.json()
                self.assertEqual(err_body["error"]["code"], "persistence_failed")
            finally:
                await client.close()
                gw.store.db.close()
                gw.bridge.db.close()

    async def test_five_momo_reactions_http_switching_polarity_and_smile_isolation(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer
        import life_pulse

        def _seed_pair(store: ProductStore, user_text: str, assistant_text: str, ts: float) -> str:
            uop = str(uuid.uuid4())
            uid = f"user-{uop}"
            rid = "run_momo_" + uop.replace("-", "")
            with store.db:
                store.db.execute(
                    "INSERT INTO messages(id, role, content, created_at, operation_id, run_id) VALUES(?,?,?,?,?,?)",
                    (uid, "user", user_text, ts - 5.0, uop, rid),
                )
            return store.append_assistant(f"test-asst:{uuid.uuid4().hex}", assistant_text, ts, run_id=rid)

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gw = _make_gateway(data)
            app = gw.create_app()
            client = TestClient(TestServer(app))
            await client.start_server()
            headers = {"Authorization": f"Bearer {gw.api_key}", "X-MoMo-Device": "mac-1"}
            try:
                _, asst_id = _seed_messages(gw.store)

                # 1. Invalid reaction enum -> structured JSON 400.
                for bad in ("fire", "laugh", "100", "thumbs-up"):
                    r_bad = await client.post(
                        "/momo/v1/conversation/feedback",
                        headers={**headers, "Idempotency-Key": f"op-bad-{bad}"},
                        json={"message_id": asst_id, "reaction": bad},
                    )
                    self.assertEqual(r_bad.status, 400, bad)
                    bad_body = await r_bad.json()
                    self.assertEqual(bad_body["error"]["code"], "invalid_request")

                # 2. All 5 reactions accepted; switching atomically replaces single active reaction.
                ordered = ("thumbs_up", "heart", "thumbs_down", "spark", "smile")
                prev_ts = 0.0
                for idx, reaction in enumerate(ordered):
                    r = await client.post(
                        "/momo/v1/conversation/feedback",
                        headers={**headers, "Idempotency-Key": f"op-rx-{idx}"},
                        json={"message_id": asst_id, "reaction": reaction},
                    )
                    self.assertEqual(r.status, 200, reaction)
                    body = await r.json()
                    self.assertTrue(body["ok"])
                    self.assertTrue(body["changed"])
                    self.assertEqual(body["reaction"], reaction)

                    # Reusing same operation_id with a different reaction -> 409 operation_conflict.
                    other = ordered[(idx + 1) % len(ordered)]
                    r_conf = await client.post(
                        "/momo/v1/conversation/feedback",
                        headers={**headers, "Idempotency-Key": f"op-rx-{idx}"},
                        json={"message_id": asst_id, "reaction": other},
                    )
                    self.assertEqual(r_conf.status, 409)

                    # Incremental sync sees the switched reaction (never stale prior reaction).
                    r_inc = await client.get(
                        f"/momo/v1/conversation/feedback?after_ts={prev_ts:.9f}",
                        headers=headers,
                    )
                    self.assertEqual(r_inc.status, 200)
                    inc_body = await r_inc.json()
                    self.assertEqual(inc_body["message_feedback"].get(asst_id), reaction)
                    self.assertNotIn(asst_id, inc_body["cleared_message_ids"])
                    prev_ts = max(prev_ts, float(inc_body["server_ts"]) - 0.001)

                # Exactly 1 row in chat_message_reactions for this message.
                cnt = gw.store.db.execute(
                    "SELECT COUNT(*) FROM chat_message_reactions WHERE message_id=?",
                    (asst_id,),
                ).fetchone()[0]
                self.assertEqual(cnt, 1)

                # Clicking active reaction clears it cleanly.
                r_clr = await client.post(
                    "/momo/v1/conversation/feedback",
                    headers={**headers, "Idempotency-Key": "op-rx-clear"},
                    json={"message_id": asst_id, "reaction": None},
                )
                self.assertEqual(r_clr.status, 200)
                self.assertIsNone((await r_clr.json())["reaction"])
                r_inc_clr = await client.get(
                    f"/momo/v1/conversation/feedback?after_ts={prev_ts:.9f}",
                    headers=headers,
                )
                inc_clr = await r_inc_clr.json()
                self.assertIn(asst_id, inc_clr["cleared_message_ids"])
                self.assertNotIn(asst_id, inc_clr["message_feedback"])
            finally:
                await client.close()
                gw.store.db.close()
                gw.bridge.db.close()

        # 3. Learning polarity, net-settlement across switches, smile exclusion, and life_pulse symmetry.
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                day1 = 1734100000.0
                day2 = day1 + 86400.0
                day3 = day2 + 86400.0
                now = day3 + 3600.0

                # Message A: switched thumbs_up -> heart on same message -> net-settled to ONLY 1 signal (heart, positive).
                m_a = _seed_pair(store, "整理日程", "日程已整理完毕。", day1 - 10)
                store.record_message_feedback("op-a-1", m_a, "thumbs_up", now=day1)
                store.record_message_feedback("op-a-2", m_a, "heart", now=day1 + 60)

                # Message B: spark on day 2 on same schedule topic -> positive bucket reaches 2 days / 2 hits.
                m_b = _seed_pair(store, "周会日程", "周会日程已安排。", day2 - 10)
                store.record_message_feedback("op-b-1", m_b, "spark", now=day2)

                # Message C: switched thumbs_up -> smile -> ZERO learning signals!
                m_c = _seed_pair(store, "讲个冷笑话", "哈哈好的。", day1 + 100)
                store.record_message_feedback("op-c-1", m_c, "thumbs_up", now=day1 + 120)
                store.record_message_feedback("op-c-2", m_c, "smile", now=day2 + 120)

                # Message D & E: thumbs_down on same schedule topic across 2 days -> separate negative bucket.
                m_d = _seed_pair(store, "会议日程", "帮你把日程改到明早。", day1 + 250)
                m_e = _seed_pair(store, "项目日程", "日程改期已更新。", day2 + 250)
                store.record_message_feedback("op-d-1", m_d, "thumbs_down", now=day1 + 300)
                store.record_message_feedback("op-e-1", m_e, "thumbs_down", now=day2 + 300)

                # Single thumbs_down on a distinct topic stays observing_only (never promotes directly).
                m_single_down = _seed_pair(store, "写一段 Python 代码", "```python\nprint(1)\n```", day3 - 10)
                store.record_message_feedback("op-sd-1", m_single_down, "thumbs_down", now=day3)

                sigs = chat_feedback.ChatFeedbackSource().collect(data, since_ts=day1 - 3600, now_ts=now)
                by_mid = {s.message_id: s for s in sigs}

                # Net settlement & smile exclusion checks:
                self.assertEqual(len(sigs), 5)
                self.assertNotIn(m_c, by_mid, "smile reaction must never enter learning signal pipeline")
                self.assertEqual(by_mid[m_a].signal_type, "heart")
                self.assertEqual(by_mid[m_a].disposition, "positive")
                self.assertEqual(by_mid[m_b].signal_type, "spark")
                self.assertEqual(by_mid[m_b].disposition, "positive")
                self.assertEqual(by_mid[m_d].signal_type, "thumbs_down")
                self.assertEqual(by_mid[m_d].disposition, "negative")
                self.assertEqual(by_mid[m_e].signal_type, "thumbs_down")
                self.assertEqual(by_mid[m_e].disposition, "negative")

                # Aggregator strict polarity bucketing:
                report = chat_feedback.FeedbackAggregator().aggregate(sigs, now_ts=now, since_ts=day1 - 3600)
                promo_by_key = {b.key: b for b in report.promotion_candidates}
                pos_key = "chat:thumb:positive:thumb:chat:schedule:concise"
                neg_key = "chat:thumb:negative:thumb:chat:schedule:concise"
                self.assertIn(pos_key, promo_by_key)
                self.assertIn(neg_key, promo_by_key)
                self.assertEqual(promo_by_key[pos_key].hit_count, 2)
                self.assertEqual(promo_by_key[pos_key].distinct_days, 2)
                self.assertEqual(promo_by_key[pos_key].direction, "positive")
                self.assertEqual(promo_by_key[neg_key].hit_count, 2)
                self.assertEqual(promo_by_key[neg_key].distinct_days, 2)
                self.assertEqual(promo_by_key[neg_key].direction, "negative")
                self.assertEqual(promo_by_key[neg_key].disposition, "thumbs_down")

                # Single thumbs_down must stay in observing_items, never promotion_candidates.
                obs_keys = {b.key for b in report.observing_items}
                self.assertIn("chat:thumb:negative:thumb:chat:code:code_block", obs_keys)
                self.assertNotIn("chat:thumb:negative:thumb:chat:code:code_block", promo_by_key)

                # Polarity guard: negative thumbs_down bucket cannot strengthen a positive rule or bump its timestamp.
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               bucket_topic, bucket_direction, created_at, updated_at
                           ) VALUES('r_sched_pos', ?, '日程汇报保持简洁', 'LEARNINGS.md', 'thumb', 'active',
                                    '来自多次赞成', '', 2, 2, 1000.0, 0, 40, 'thumb:chat:schedule:concise', 'positive', 1000.0, 1000.0)""",
                        (chat_feedback.rule_signature("LEARNINGS.md", "日程汇报保持简洁"),),
                    )
                neg_only_report = chat_feedback.FeedbackAggregator().aggregate([by_mid[m_d], by_mid[m_e]], now_ts=now)
                self.assertEqual(
                    chat_feedback.FeedbackConsolidator._refresh_active_rule_evidence_timestamps(store.db, neg_only_report),
                    0,
                )
                consolidator = chat_feedback.FeedbackConsolidator()
                stats = consolidator._apply_operations(
                    data,
                    operations=[{"op": "strengthen_rule", "bucket_key": neg_key, "rule_id": "r_sched_pos"}],
                    report=neg_only_report,
                    revoked_sigs=set(),
                    now_ts=now,
                )
                self.assertEqual(stats["rules_updated"], 0)
                self.assertEqual(stats["skipped_guardrail"], 1)

                # Life pulse engagement symmetry: heart/spark -> thumbs_up, thumbs_down -> thumbs_down, smile -> not thumbs_up.
                base_pro = now - 7200
                m_heart = store.append_assistant("proactive:heart", "晨报已整理好", base_pro, run_id="run_proactive_h1")
                m_down = store.append_assistant("proactive:down", "另一条推送", base_pro + 10, run_id="run_proactive_d1")
                m_smile = store.append_assistant("proactive:smile", "轻松一句", base_pro + 20, run_id="run_proactive_s1")
                store.record_message_feedback("op-lp-h", m_heart, "heart", now=base_pro + 30)
                store.record_message_feedback("op-lp-d", m_down, "thumbs_down", now=base_pro + 40)
                store.record_message_feedback("op-lp-s", m_smile, "smile", now=base_pro + 50)
                records = {r["message_id"]: r for r in life_pulse.compute_proactive_engagement_records(data, now_ts=now, lookback_days=7)}
                self.assertEqual(records[m_heart]["engagement"], "thumbs_up")
                self.assertTrue(records[m_heart]["thumbs_up"])
                self.assertEqual(records[m_down]["engagement"], "thumbs_down")
                self.assertFalse(records[m_down]["thumbs_up"])
                self.assertFalse(records[m_smile]["thumbs_up"])
                self.assertEqual(records[m_smile]["reaction"], "smile")
            finally:
                store.db.close()

        # 4. Pure smile-only DB must never trigger idle consolidation should_run().
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734400000.0
                for i in range(6):
                    mid = _seed_pair(store, f"你好 {i}", f"开心 {i}", now - 7200 + i)
                    store.record_message_feedback(f"op-smile-only-{i}", mid, "smile", now=now - 7100 + i)
                self.assertFalse(chat_feedback.FeedbackConsolidator().should_run(data, now_ts=now))
            finally:
                store.db.close()


class Round5ReviewClosureTests(unittest.IsolatedAsyncioTestCase):
    """Regression suite closing PR #340 Round-2 review findings B2, B4, B5, B6, NB3, and NB4."""

    async def test_b2_after_ts_nextafter_precision_and_initial_none_pagination_zero_drop(self) -> None:
        import math

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gw = _make_gateway(data)
            app = gw.create_app()
            client = TestClient(TestServer(app))
            await client.start_server()
            headers = {"Authorization": f"Bearer {gw.api_key}", "X-MoMo-Device": "ios-b2"}
            try:
                # 1. IEEE-754 float64 precision around 1.76e9: nextafter(t1, +inf) must NEVER be skipped
                #    and boundary row must NEVER be re-fetched under %.9f serialization.
                t1 = 1765825383.1234567
                t2 = math.nextafter(t1, math.inf)
                t_down = 1765825385.1234562
                self.assertGreater(t2, t1)

                m1 = gw.store.append_assistant("b2:m1", "消息1", t1 - 10)
                m2 = gw.store.append_assistant("b2:m2", "消息2", t1 - 9)
                m3 = gw.store.append_assistant("b2:m3", "消息3", t1 - 8)
                gw.store.record_message_feedback("op-b2-1", m1, "thumbs_up", now=t1)
                gw.store.record_message_feedback("op-b2-2", m2, "heart", now=t2)
                gw.store.record_message_feedback("op-b2-3", m3, "spark", now=t_down)

                # Using %.9f matches Swift/Kotlin wire format and preserves exact float64 round-trip.
                r1 = await client.get(f"/momo/v1/conversation/feedback?after_ts={t1:.9f}", headers=headers)
                self.assertEqual(r1.status, 200)
                b1 = await r1.json()
                self.assertNotIn(m1, b1["message_feedback"], "Boundary row at t1 must not re-fetch")
                self.assertEqual(b1["message_feedback"].get(m2), "heart", "nextafter(t1, +inf) row must never be skipped")
                self.assertEqual(b1["message_feedback"].get(m3), "spark")

                r2 = await client.get(f"/momo/v1/conversation/feedback?after_ts={t_down:.9f}", headers=headers)
                self.assertEqual(r2.status, 200)
                b2 = await r2.json()
                self.assertEqual(b2["message_feedback"], {}, "Downward-rounded %.6f boundary bug must not repeat row")
                self.assertFalse(b2["has_more"])

                # 2. Initial after_ts=None pagination with > limit rows across both reactions and choice_states
                #    delivers EVERY row chronologically with zero dropped rows and zero wasted trailing empty RTTs.
                m4 = gw.store.append_assistant("b2:m4", "消息4", t1 - 7)
                m5 = gw.store.append_assistant("b2:m5", "消息5", t1 - 6)
                gw.store.record_message_feedback("op-b2-4", m4, "thumbs_down", now=t_down + 1.0)
                gw.store.record_message_feedback("op-b2-5", m5, "smile", now=t_down + 2.0)
                gw.store.record_choice_decision(
                    "op-b2-ch1", m1, "card-0", disposition="decline", reason="先不用", now=t1 + 0.5
                )
                gw.store.record_choice_decision(
                    "op-b2-ch2", m4, "card-0", disposition="proceed", reply_text="继续", send_reply=False, now=t_down + 1.5
                )

                collected_rx: dict[str, str] = {}
                collected_ch: dict[str, dict] = {}
                cursor: float | None = None
                pages = 0
                while True:
                    url = "/momo/v1/conversation/feedback?limit=2" if cursor is None else f"/momo/v1/conversation/feedback?after_ts={cursor:.9f}&limit=2"
                    resp = await client.get(url, headers=headers)
                    self.assertEqual(resp.status, 200)
                    page = await resp.json()
                    pages += 1
                    self.assertLessEqual(pages, 10, "Pagination must terminate cleanly")
                    self.assertTrue(
                        page["message_feedback"] or page["choice_states"],
                        f"Page {pages} must never be a wasted empty trailing RTT",
                    )
                    for k, v in page["message_feedback"].items():
                        self.assertNotIn(k, collected_rx, f"Duplicate reaction {k} across pages")
                        collected_rx[k] = v
                    for k, v in page["choice_states"].items():
                        self.assertNotIn(k, collected_ch, f"Duplicate choice {k} across pages")
                        collected_ch[k] = v
                    if not page["has_more"]:
                        break
                    self.assertGreater(float(page["server_ts"]), float(cursor or -1.0))
                    cursor = float(page["server_ts"])

                self.assertEqual(
                    collected_rx,
                    {m1: "thumbs_up", m2: "heart", m3: "spark", m4: "thumbs_down", m5: "smile"},
                )
                self.assertEqual(set(collected_ch.keys()), {f"{m1}:card-0", f"{m4}:card-0"})
            finally:
                await client.close()
                gw.store.db.close()
                gw.bridge.db.close()

    def test_b4_life_pulse_counts_and_renders_thumbs_down_proactive_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734500000.0
                mid = store.append_assistant("proactive:bad-push", "半夜提醒你整理报销单", now - 3600, run_id="run_proactive_bad1")
                store.record_message_feedback("op-b4-down", mid, "thumbs_down", now=now - 3500)

                fb = compute_proactive_engagement_feedback(data, now_ts=now, lookback_days=7)
                self.assertIsNotNone(fb)
                assert fb is not None
                self.assertEqual(fb["delivered_count"], 1)
                self.assertEqual(fb["thumbs_down_count"], 1)
                self.assertEqual(len(fb["thumbs_down_examples"]), 1)
                self.assertTrue(fb["thumbs_down_examples"][0]["thumbs_down"])

                rendered = "\n".join(format_proactive_feedback_lines(fb))
                self.assertIn("被点踩 👎 1 条", rendered)
                self.assertIn("[负向反馈 👎]", rendered)
                self.assertIn("半夜提醒你整理报销单", rendered)
            finally:
                store.db.close()

    async def test_b5_rule_removal_paths_rollback_and_prevent_split_brain_on_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gw = _make_gateway(data)
            app = gw.create_app()
            client = TestClient(TestServer(app))
            await client.start_server()
            headers = {"Authorization": f"Bearer {gw.api_key}", "X-MoMo-Device": "mac-b5"}
            try:
                now = 1734600000.0
                sig = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", "深夜不推送周报")
                with gw.store.db:
                    gw.store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               bucket_topic, bucket_direction, created_at, updated_at
                           ) VALUES('r_b5', ?, '深夜不推送周报', 'PROACTIVE_PREFERENCES.md', 'decision', 'active',
                                    '来自不推进说明', '太晚了', 2, 2, ?, 0, 40, 'weekly', 'negative', ?, ?)""",
                        (sig, now - 60 * 86400, now - 60 * 86400, now - 60 * 86400),
                    )
                ok_seed, _ = chat_feedback._upsert_rule_in_markdown(
                    data,
                    target_file="PROACTIVE_PREFERENCES.md",
                    rule_id="r_b5",
                    rule_text="深夜不推送周报",
                    source_tag="来自不推进说明",
                )
                self.assertTrue(ok_seed)
                prefs_file = MoMoMemory(data).memories_dir / "PROACTIVE_PREFERENCES.md"
                self.assertIn("<!-- momo-fb:r_b5 -->", prefs_file.read_text(encoding="utf-8"))

                # 1. revoke_learned_preference(restore=False) on disk failure -> HTTP 500, DB stays active, 0 tombstones.
                with patch.object(
                    MoMoMemory,
                    "read_modify_write_notebook",
                    return_value={"success": False, "error": "disk full"},
                ):
                    r_fail = await client.post(
                        "/momo/v1/memories/learned-preferences/revoke",
                        headers={**headers, "Idempotency-Key": "op-b5-fail"},
                        json={"rule_id": "r_b5", "restore": False},
                    )
                    self.assertEqual(r_fail.status, 500)
                status_after = gw.store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_b5'").fetchone()[0]
                tombstones = gw.store.db.execute("SELECT COUNT(*) FROM feedback_revoked_rules WHERE signature=?", (sig,)).fetchone()[0]
                self.assertEqual(status_after, "active")
                self.assertEqual(tombstones, 0)
                self.assertIn("<!-- momo-fb:r_b5 -->", prefs_file.read_text(encoding="utf-8"))

                # 2. archive_stale_rules on OSError -> skips archiving, DB stays active, zero split-brain.
                with patch.object(MoMoMemory, "read_modify_write_notebook", side_effect=OSError("readonly fs")):
                    archived_n = chat_feedback.archive_stale_rules(data, now_ts=now)
                self.assertEqual(archived_n, 0)
                self.assertEqual(
                    gw.store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_b5'").fetchone()[0],
                    "active",
                )

                # 3. weaken_rule on disk failure -> skipped_guardrail incremented, DB stays active, zero split-brain.
                bucket = chat_feedback.AggregatedBucket(
                    key="chat:decision:positive:weekly",
                    source="chat",
                    category="decision",
                    topic="weekly",
                    disposition="proceed",
                    direction="positive",
                    priority_tier=60,
                    hit_count=2,
                    distinct_days=2,
                    decayed_score=2.0,
                    promotion_eligible=True,
                    observing_only=False,
                    instance_decline=False,
                    has_explicit_reason=False,
                    latest_ts=now,
                    evidence_map={"chat:1": "2026-12-15", "chat:2": "2026-12-16"},
                )
                report = chat_feedback.AggregationReport(
                    now_ts=now,
                    since_ts=now - 86400.0,
                    through_seq=2,
                    total_signals=2,
                    undistilled_effective_count=2,
                    promotion_candidates=[bucket],
                    observing_items=[],
                    instance_declines=[],
                    repeated_decline_topics=[],
                    auxiliary_signals=[],
                )
                with patch.object(
                    MoMoMemory,
                    "read_modify_write_notebook",
                    return_value={"success": False, "error": "lock timeout"},
                ):
                    stats = chat_feedback.FeedbackConsolidator()._apply_operations(
                        data,
                        operations=[{"op": "weaken_rule", "bucket_key": bucket.key, "rule_id": "r_b5"}],
                        report=report,
                        revoked_sigs=set(),
                        now_ts=now,
                    )
                self.assertEqual(stats["rules_updated"], 0)
                self.assertGreaterEqual(stats["skipped_guardrail"], 1)
                self.assertEqual(
                    gw.store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_b5'").fetchone()[0],
                    "active",
                )

                # 4. Idempotent removal when marker is already absent in Markdown -> ok=True, removed=False, revoke succeeds.
                prefs_file.write_text("# 主动守护规则\n\n<!-- momo-fb:start -->\n<!-- momo-fb:end -->\n", encoding="utf-8")
                rm_ok, rm_removed, rm_err = chat_feedback._remove_rule_from_markdown(
                    data, target_file="PROACTIVE_PREFERENCES.md", rule_id="r_b5", rule_text="深夜不推送周报"
                )
                self.assertTrue(rm_ok)
                self.assertFalse(rm_removed)
                self.assertEqual(rm_err, "")
                revoked_res = chat_feedback.revoke_learned_preference(data, "r_b5", restore=False, now_ts=now)
                self.assertTrue(revoked_res["ok"])
                self.assertEqual(revoked_res["item"]["status"], "revoked")
            finally:
                await client.close()
                gw.store.db.close()
                gw.bridge.db.close()

    def test_nb3_notebook_lock_acquired_before_sqlite_begin_immediate(self) -> None:
        import fcntl
        import os

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19896)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734700000.0
                sig = chat_feedback.rule_signature("LEARNINGS.md", "先给结论")
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               created_at, updated_at
                           ) VALUES('r_nb3', ?, '先给结论', 'LEARNINGS.md', 'thumb', 'active',
                                    '来自赞成', '', 2, 2, ?, 0, 40, ?, ?)""",
                        (sig, now, now, now),
                    )
                chat_feedback._upsert_rule_in_markdown(
                    data, target_file="LEARNINGS.md", rule_id="r_nb3", rule_text="先给结论", source_tag="来自赞成"
                )

                lock_path = MoMoMemory(data).memories_dir / ".notebooks.lock"
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                held_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(held_fd, fcntl.LOCK_EX)
                worker_done = threading.Event()
                worker_err: list[BaseException] = []

                def _run_edit() -> None:
                    try:
                        chat_feedback.edit_learned_preference(data, "r_nb3", "先给结论再展开", now_ts=now + 1)
                    except BaseException as exc:  # pragma: no cover
                        worker_err.append(exc)
                    finally:
                        worker_done.set()

                t = threading.Thread(target=_run_edit, daemon=True)
                t.start()
                time.sleep(0.08)
                self.assertFalse(worker_done.is_set(), "Worker must wait on .notebooks.lock")
                try:
                    # Foreground conversation.sqlite write MUST succeed immediately with timeout=0.05
                    # because edit_learned_preference has NOT entered BEGIN IMMEDIATE yet!
                    fg = sqlite3.connect(data / "runtime" / "conversation.sqlite", timeout=0.05)
                    try:
                        fg.isolation_level = None
                        fg.execute("BEGIN IMMEDIATE")
                        fg.execute("ROLLBACK")
                    finally:
                        fg.close()
                finally:
                    os.close(held_fd)
                self.assertTrue(worker_done.wait(timeout=3.0))
                self.assertEqual(worker_err, [])
                self.assertEqual(
                    store.db.execute("SELECT rule_text FROM feedback_learned_rules WHERE id='r_nb3'").fetchone()[0],
                    "先给结论再展开",
                )
            finally:
                store.db.close()

    async def test_b6_resource_invalidation_decouples_chat_feedback_from_memories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gw = _make_gateway(data)
            app = gw.create_app()
            client = TestClient(TestServer(app))
            await client.start_server()
            headers = {"Authorization": f"Bearer {gw.api_key}", "X-MoMo-Device": "ios-b6"}
            published: list[tuple[str, dict]] = []
            orig_pub = gw.store.events.publish_ephemeral

            def _capture(kind: str, payload: dict) -> None:
                published.append((kind, dict(payload)))
                orig_pub(kind, payload)

            gw.store.events.publish_ephemeral = _capture  # type: ignore[method-assign]
            try:
                _, asst_id = _seed_messages(gw.store)
                published.clear()
                r_fb = await client.post(
                    "/momo/v1/conversation/feedback",
                    headers={**headers, "Idempotency-Key": "op-b6-fb"},
                    json={"message_id": asst_id, "reaction": "thumbs_up"},
                )
                self.assertEqual(r_fb.status, 200)
                self.assertEqual([p["resource"] for k, p in published if k == "resource.changed"], ["chat_feedback"])

                published.clear()
                r_ch = await client.post(
                    "/momo/v1/conversation/choices/respond",
                    headers={**headers, "Idempotency-Key": "op-b6-ch"},
                    json={
                        "message_id": asst_id,
                        "card_key": "card-0",
                        "disposition": "decline",
                        "reason": "暂不需要",
                    },
                )
                self.assertEqual(r_ch.status, 200)
                self.assertEqual([p["resource"] for k, p in published if k == "resource.changed"], ["chat_feedback"])

                now = time.time()
                sig = chat_feedback.rule_signature("LEARNINGS.md", "偏好结论前置")
                with gw.store.db:
                    gw.store.db.execute(
                        """INSERT INTO feedback_preference_proposals(
                               id, rule_text, target_file, category, source_tag, evidence_quote, signature, status, created_at
                           ) VALUES('prop_b6', '偏好结论前置', 'LEARNINGS.md', 'thumb', '来自赞成', '好', ?, 'pending', ?)""",
                        (sig, now),
                    )
                published.clear()
                r_dec = await client.post(
                    "/momo/v1/memories/learned-preferences/decide",
                    headers={**headers, "Idempotency-Key": "op-b6-dec"},
                    json={"proposal_id": "prop_b6", "action": "approve"},
                )
                self.assertEqual(r_dec.status, 200)
                self.assertEqual([p["resource"] for k, p in published if k == "resource.changed"], ["memories"])

                rid = (await r_dec.json())["item"]["id"]
                published.clear()
                r_edit = await client.post(
                    "/momo/v1/memories/learned-preferences/edit",
                    headers={**headers, "Idempotency-Key": "op-b6-edit"},
                    json={"rule_id": rid, "rule_text": "偏好先给结论"},
                )
                self.assertEqual(r_edit.status, 200)
                self.assertEqual([p["resource"] for k, p in published if k == "resource.changed"], ["memories"])

                published.clear()
                r_rev = await client.post(
                    "/momo/v1/memories/learned-preferences/revoke",
                    headers={**headers, "Idempotency-Key": "op-b6-rev"},
                    json={"rule_id": rid, "restore": False},
                )
                self.assertEqual(r_rev.status, 200)
                self.assertEqual([p["resource"] for k, p in published if k == "resource.changed"], ["memories"])
            finally:
                await client.close()
                gw.store.db.close()
                gw.bridge.db.close()

    def test_nb4_chat_feedback_source_collect_uses_indexed_pk_lookup_never_scans_reactions_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "runtime").mkdir(parents=True, exist_ok=True)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734800000.0
                m1 = store.append_assistant("nb4:m1", "旧回复", now - 90 * 86400)
                m2 = store.append_assistant("nb4:m2", "新回复", now - 3600)
                store.record_message_feedback("op-nb4-old", m1, "thumbs_up", now=now - 90 * 86400)
                store.record_message_feedback("op-nb4-new", m2, "heart", now=now - 1800)

                # Verify EXPLAIN QUERY PLAN for scoped IN lookup uses PK index (never SCAN chat_message_reactions).
                plan_rows = store.db.execute(
                    "EXPLAIN QUERY PLAN SELECT message_id, reaction FROM chat_message_reactions WHERE message_id IN (?)",
                    (m2,),
                ).fetchall()
                plan_text = " | ".join(str(r[3]) for r in plan_rows).upper()
                self.assertNotIn("SCAN CHAT_MESSAGE_REACTIONS", plan_text)
                self.assertIn("INDEX", plan_text)

                # Verify real collect() executes scoped IN query when reaction exists, and ZERO reactions queries
                # when no reaction events fall inside the lookback window.
                traced_sql: list[str] = []
                real_open = chat_feedback.chat_feedback_sources._open_conversation_db if hasattr(chat_feedback, "chat_feedback_sources") else None
                import chat_feedback_sources

                orig_open = chat_feedback_sources._open_conversation_db

                def _traced_open(*args, **kwargs):
                    conn = orig_open(*args, **kwargs)
                    if conn is not None:
                        conn.set_trace_callback(traced_sql.append)
                    return conn

                with patch.object(chat_feedback_sources, "_open_conversation_db", side_effect=_traced_open):
                    sigs = chat_feedback.ChatFeedbackSource().collect(data, since_ts=now - 30 * 86400, now_ts=now)
                    self.assertEqual([s.message_id for s in sigs], [m2])
                    rx_queries = [q for q in traced_sql if "chat_message_reactions" in q and "sqlite_master" not in q]
                    self.assertEqual(len(rx_queries), 1, rx_queries)
                    self.assertIn("WHERE message_id IN", rx_queries[0])

                    traced_sql.clear()
                    sigs_empty = chat_feedback.ChatFeedbackSource().collect(data, since_ts=now - 60, now_ts=now)
                    self.assertEqual(sigs_empty, [])
                    rx_queries_empty = [q for q in traced_sql if "chat_message_reactions" in q and "sqlite_master" not in q]
                    self.assertEqual(rx_queries_empty, [], "Zero chat_message_reactions queries when window has no reactions")
            finally:
                store.db.close()

    def test_p1_1_proactive_preferences_3000_chars_approves_three_rules_all_active_and_injected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19897)
            mem = MoMoMemory(data)
            # Hand-written ~3,000-char PROACTIVE_PREFERENCES.md well under unified 5,000-char read/write budget.
            handwritten_body = "# 主动守护规则\n\n" + ("用户手写的主动提醒偏好说明段落。" * 190)
            self.assertGreaterEqual(len(handwritten_body), 3000)
            self.assertLess(len(handwritten_body), 3600)
            mem.write_notebook("note", handwritten_body, path="PROACTIVE_PREFERENCES.md", mode="replace")

            now = 1734900000.0
            rules = [
                ("prop_p1_1", "重要会议前十五分钟主动推送简短背景卡"),
                ("prop_p1_2", "晚间十点后仅保留紧急日程变更提醒"),
                ("prop_p1_3", "周报与复盘卡片默认附带可一键跳过的选项"),
            ]
            with closing(chat_feedback._open_conversation_db(data, readonly=False)) as cdb, cdb:
                for idx, (pid, rtext) in enumerate(rules):
                    cdb.execute(
                        """INSERT INTO feedback_preference_proposals
                           (id, rule_text, target_file, category, source_tag, evidence_quote, signature, status, created_at)
                           VALUES(?, ?, 'PROACTIVE_PREFERENCES.md', 'decision', '来自确认', '不错', ?, 'pending', ?)""",
                        (pid, rtext, chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", rtext), now + idx),
                    )

            approved_ids: list[str] = []
            for idx, (pid, _rtext) in enumerate(rules):
                res = chat_feedback.decide_preference_proposal(data, pid, "approve", now_ts=now + 10 + idx)
                self.assertTrue(res["ok"])
                self.assertEqual(res["item"]["status"], "active")
                approved_ids.append(res["item"]["id"])

            with closing(chat_feedback._open_conversation_db(data, readonly=True)) as cdb:
                for rid in approved_ids:
                    status = cdb.execute("SELECT status FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()[0]
                    self.assertEqual(status, "active", f"Rule {rid} must remain active under 5000-char budget")
                self.assertEqual(cdb.execute("SELECT COUNT(*) FROM feedback_revoked_rules").fetchone()[0], 0)

            gw = AgyGateway.__new__(AgyGateway)
            gw.data = data
            parts = gw._read_memory_snapshot_parts()
            pref_section = parts["core_sections"]["PROACTIVE_PREFERENCES.md"]
            for _pid, rtext in rules:
                self.assertIn(rtext, pref_section)

    async def test_p2_1_revoke_succeeds_after_user_deleted_notebook_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            gw = _make_gateway(data)
            app = gw.create_app()
            client = TestClient(TestServer(app))
            await client.start_server()
            headers = {"Authorization": f"Bearer {gw.api_key}", "X-MoMo-Device": "ios-p2-1"}
            try:
                now = 1734910000.0
                rule_text = "方案对比优先输出三列表格"
                sig = chat_feedback.rule_signature("LEARNINGS.md", rule_text)
                with gw.store.db:
                    gw.store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               created_at, updated_at
                           ) VALUES('r_p2_1', ?, ?, 'LEARNINGS.md', 'thumb', 'active',
                                    '来自赞成', '很直观', 2, 2, ?, 0, 40, ?, ?)""",
                        (sig, rule_text, now, now, now),
                    )
                ok_seed, _ = chat_feedback._upsert_rule_in_markdown(
                    data,
                    target_file="LEARNINGS.md",
                    rule_id="r_p2_1",
                    rule_text=rule_text,
                    source_tag="来自赞成",
                )
                self.assertTrue(ok_seed)

                mem = MoMoMemory(data)
                rm_res = mem.remove_notebook(path="LEARNINGS.md", user_initiated=True)
                self.assertTrue(rm_res["success"])
                self.assertFalse((mem.memories_dir / "LEARNINGS.md").exists())

                # Direct revoke AND HTTP endpoint must both succeed (idempotent removal, never HTTP 500).
                resp = await client.post(
                    "/momo/v1/memories/learned-preferences/revoke",
                    headers={**headers, "Idempotency-Key": "op-p2-1-revoke"},
                    json={"rule_id": "r_p2_1", "restore": False},
                )
                self.assertEqual(resp.status, 200)
                body = await resp.json()
                self.assertTrue(body["ok"])
                self.assertTrue(body["changed"])
                self.assertEqual(body["item"]["status"], "revoked")

                # DB status is revoked with tombstone recorded, and user-deleted LEARNINGS.md stays deleted.
                self.assertEqual(
                    gw.store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_p2_1'").fetchone()[0],
                    "revoked",
                )
                self.assertEqual(
                    gw.store.db.execute("SELECT COUNT(*) FROM feedback_revoked_rules WHERE signature=?", (sig,)).fetchone()[0],
                    1,
                )
                self.assertFalse((mem.memories_dir / "LEARNINGS.md").exists())
            finally:
                await client.close()
                gw.store.db.close()
                gw.bridge.db.close()

    def test_p3_1_consolidator_and_archive_stale_guard_against_concurrent_revoke(self) -> None:
        import fcntl
        import os

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19898)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734920000.0
                sig = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", "低优先级资讯改每日汇总")
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               bucket_topic, bucket_direction, created_at, updated_at
                           ) VALUES('r_p3_1', ?, '低优先级资讯改每日汇总', 'PROACTIVE_PREFERENCES.md', 'decision', 'active',
                                    '来自近期反馈', '', 2, 2, ?, 0, 40, 'digest', 'negative', ?, ?)""",
                        (sig, now - 60 * 86400, now - 60 * 86400, now - 60 * 86400),
                    )
                ok_seed, _ = chat_feedback._upsert_rule_in_markdown(
                    data,
                    target_file="PROACTIVE_PREFERENCES.md",
                    rule_id="r_p3_1",
                    rule_text="低优先级资讯改每日汇总",
                    source_tag="来自近期反馈",
                )
                self.assertTrue(ok_seed)

                # Hold .notebooks.lock while archive_stale_rules starts -> it must wait on lock A before touching DB/Markdown.
                lock_path = MoMoMemory(data).memories_dir / ".notebooks.lock"
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                held_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(held_fd, fcntl.LOCK_EX)
                done_evt = threading.Event()
                result_box: list[int] = []

                def _run_archive() -> None:
                    try:
                        result_box.append(chat_feedback.archive_stale_rules(data, now_ts=now))
                    finally:
                        done_evt.set()

                t = threading.Thread(target=_run_archive, daemon=True)
                t.start()
                time.sleep(0.08)
                self.assertFalse(done_evt.is_set(), "archive_stale_rules must acquire .notebooks.lock first")
                # While we hold lock A, revoke the rule in SQLite (simulating user revoke winning the lock),
                # then release lock A; archive_stale_rules must see status='revoked' and leave it untouched.
                with store.db:
                    store.db.execute(
                        "UPDATE feedback_learned_rules SET status='revoked', updated_at=? WHERE id='r_p3_1'",
                        (now,),
                    )
                os.close(held_fd)
                self.assertTrue(done_evt.wait(timeout=3.0))
                self.assertEqual(result_box, [0])
                self.assertEqual(
                    store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_p3_1'").fetchone()[0],
                    "revoked",
                )
            finally:
                store.db.close()

    def test_r6_b2_proactive_preferences_5000_budget_life_pulse_and_dream_parity(self) -> None:
        import life_pulse
        import memory_review

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19899)
            mem = MoMoMemory(data)
            prefs_path = mem.memories_dir / "PROACTIVE_PREFERENCES.md"
            # Seed >3,300 chars of existing content so a rule appended at the end sits well past 1,800 and 3,000 chars.
            prefix = "# 主动守护规则（Life Pulse）\n\n" + ("保留既有主动守护偏好描述文本。" * 230) + "\n"
            prefs_path.write_text(prefix, encoding="utf-8")
            tail_rule = "晚间九点后非紧急提醒汇总到次日晨报，不单独打扰"
            ok, demoted, err = chat_feedback._upsert_rule_in_markdown_detailed(
                data,
                target_file="PROACTIVE_PREFERENCES.md",
                rule_id="r_b2_5k",
                rule_text=tail_rule,
                source_tag="来自多次反馈",
            )
            self.assertTrue(ok, err)
            self.assertEqual(demoted, [])
            disk_text = prefs_path.read_text(encoding="utf-8")
            self.assertGreater(len(disk_text), 3300)
            self.assertLessEqual(len(disk_text), chat_feedback.PROACTIVE_PREFERENCES_HOT_MAX_CHARS)

            # Life Pulse must see the full 5,000-char budget without truncating at 3,000.
            lp_text = life_pulse._read_proactive_preferences(data)
            self.assertGreater(len(lp_text), 3300)
            self.assertIn(tail_rule, lp_text)

            # Dream instruction must state 5000 (not 1800) for PROACTIVE_PREFERENCES.md.
            self.assertIn("`PROACTIVE_PREFERENCES.md` 控在 5000 字内", memory_review.DREAM_INSTRUCTION)
            self.assertNotIn("`PROACTIVE_PREFERENCES.md` 控在 1800 字内", memory_review.DREAM_INSTRUCTION)

    def test_r6_b3a_sync_user_markdown_deletions_locked_and_cas_preserves_archived_rules(self) -> None:
        import fcntl
        import os

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19900)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734930000.0
                mem = MoMoMemory(data)
                prefs_path = mem.memories_dir / "PROACTIVE_PREFERENCES.md"
                # Fill PROACTIVE_PREFERENCES.md near the 5,000-char ceiling so adding a new rule evicts r_old.
                base_padding = "# 主动守护规则（Life Pulse）\n\n" + ("这是既有主动守护规则说明内容。" * 320) + "\n"
                prefs_path.write_text(base_padding, encoding="utf-8")

                old_text = "旧的周报推送频率偏好规则需要保留在测试里观察驱逐行为"
                old_sig = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", old_text)
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               created_at, updated_at
                           ) VALUES('r_b3a_old', ?, ?, 'PROACTIVE_PREFERENCES.md', 'decision', 'active',
                                    '来自反馈', '', 2, 2, ?, 0, 60, ?, ?)""",
                        (old_sig, old_text, now - 10, now - 10, now - 10),
                    )
                ok_old, demoted_old, err_old = chat_feedback._upsert_rule_in_markdown_detailed(
                    data,
                    target_file="PROACTIVE_PREFERENCES.md",
                    rule_id="r_b3a_old",
                    rule_text=old_text,
                    source_tag="来自反馈",
                )
                self.assertTrue(ok_old, err_old)
                self.assertEqual(demoted_old, [])

                new_text = "新增的高优先级晚间免打扰偏好规则，触发热区预算驱逐旧规则并保持归档不误杀。" * 3
                new_sig = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", new_text)
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_preference_proposals(
                               id, rule_text, target_file, category, source_tag, evidence_quote,
                               signature, status, created_at
                           ) VALUES('prop_b3a_new', ?, 'PROACTIVE_PREFERENCES.md', 'decision',
                                    '来自多次反馈', '', ?, 'pending', ?)""",
                        (new_text, new_sig, now),
                    )

                # Hold .notebooks.lock while sync_user_markdown_deletions starts; it must wait on lock.
                lock_path = mem.memories_dir / ".notebooks.lock"
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                held_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(held_fd, fcntl.LOCK_EX)
                sync_done = threading.Event()
                sync_res: list[dict[str, int]] = []

                def _run_sync() -> None:
                    try:
                        sync_res.append(chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 2))
                    finally:
                        sync_done.set()

                t = threading.Thread(target=_run_sync, daemon=True)
                t.start()
                time.sleep(0.08)
                self.assertFalse(sync_done.is_set(), "sync_user_markdown_deletions must wait on .notebooks.lock")
                os.close(held_fd)
                self.assertTrue(sync_done.wait(timeout=3.0))
                self.assertEqual(sync_res[0]["revoked"], 0)

                # Now approve the new proposal -> evicts r_b3a_old from PROACTIVE_PREFERENCES.md & marks it archived.
                decided = chat_feedback.decide_preference_proposal(data, "prop_b3a_new", "approve", now_ts=now + 5)
                self.assertTrue(decided["ok"])
                self.assertEqual(
                    store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_b3a_old'").fetchone()[0],
                    "archived",
                )

                # Follow-up sync_user_markdown_deletions MUST NOT overwrite archived -> revoked or add false tombstones.
                post_sync = chat_feedback.sync_user_markdown_deletions(data, now_ts=now + 6)
                self.assertEqual(post_sync["revoked"], 0)
                self.assertEqual(
                    store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_b3a_old'").fetchone()[0],
                    "archived",
                )
                self.assertEqual(
                    store.db.execute("SELECT COUNT(*) FROM feedback_revoked_rules WHERE signature=?", (old_sig,)).fetchone()[0],
                    0,
                )

                # Defense-in-depth CAS check: even if a row transitions to 'archived' before CAS revoke helper runs,
                # rowcount == 0 prevents any tombstone write.
                import chat_feedback_store

                with store.db:
                    row_old = store.db.execute("SELECT * FROM feedback_learned_rules WHERE id='r_b3a_old'").fetchone()
                    self.assertFalse(
                        chat_feedback_store._revoke_active_rule_with_tombstone_in_tx(
                            store.db,
                            row=row_old,
                            target_file="PROACTIVE_PREFERENCES.md",
                            now_ts=now + 7,
                        )
                    )
                self.assertEqual(
                    store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_b3a_old'").fetchone()[0],
                    "archived",
                )
                self.assertEqual(
                    store.db.execute("SELECT COUNT(*) FROM feedback_revoked_rules WHERE signature=?", (old_sig,)).fetchone()[0],
                    0,
                )
            finally:
                store.db.close()

    def test_r6_b3b_consolidator_rereads_fresh_tombstones_after_inflight_reject_and_revoke(self) -> None:
        from backends.protocols import OneshotResponse

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19901)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734940000.0
                # Seed an explicit-reason decline event (maps to direct _upsert_active_rule write)
                # AND a pending proposal with the same rule text.
                rejected_rule = "不用自动帮我整理每周例会纪要，我自己会写"
                rejected_sig = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", rejected_rule)
                mid = store.append_assistant(
                    "chat:b3b",
                    '需要帮你整理周会纪要吗？\n```momo-choices\n{"id":"weekly-notes","options":["立即整理","先不用"]}\n```',
                    now - 100,
                )
                store.record_choice_decision(
                    "op-b3b-decline",
                    mid,
                    "weekly-notes",
                    disposition="decline",
                    card_topic="weekly-notes",
                    card_title="整理每周例会纪要",
                    reason="不用自动帮我整理每周例会纪要，我自己会写",
                    now=now - 50,
                )
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_preference_proposals(
                               id, rule_text, target_file, category, source_tag, evidence_quote,
                               signature, status, created_at
                           ) VALUES('prop_b3b_reject', ?, 'PROACTIVE_PREFERENCES.md', 'decision',
                                    '来自近期反馈', '', ?, 'pending', ?)""",
                        (rejected_rule, rejected_sig, now - 40),
                    )

                # Also seed an active rule in LEARNINGS.md that will be revoked while LLM is in flight.
                revoked_active_text = "回答技术问题前先列三点摘要"
                revoked_active_sig = chat_feedback.rule_signature("LEARNINGS.md", revoked_active_text)
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               bucket_topic, bucket_direction, created_at, updated_at
                           ) VALUES('r_b3b_active', ?, ?, 'LEARNINGS.md', 'decision', 'active',
                                    '来自反馈', '', 2, 2, ?, 0, 40, 'weekly-notes', 'negative', ?, ?)""",
                        (revoked_active_sig, revoked_active_text, now - 200, now - 200, now - 200),
                    )
                ok_seed, _ = chat_feedback._upsert_rule_in_markdown(
                    data,
                    target_file="LEARNINGS.md",
                    rule_id="r_b3b_active",
                    rule_text=revoked_active_text,
                    source_tag="来自反馈",
                )
                self.assertTrue(ok_seed)

                # Mock runner: DURING runner.complete(), simulate user rejecting prop_b3b_reject
                # AND revoking r_b3b_active, then return ops trying to activate/strengthen/supersede both!
                class _RacingRunner:
                    def complete(self, req):
                        chat_feedback.decide_preference_proposal(data, "prop_b3b_reject", "reject", now_ts=now + 1)
                        chat_feedback.revoke_learned_preference(data, "r_b3b_active", restore=False, now_ts=now + 2)
                        # Extract the exact bucket key from digest JSON inside req.prompt.
                        import json as _json

                        digest = _json.loads(req.prompt.splitlines()[1])
                        bkey = digest["promotion_candidates"][0]["key"]
                        return OneshotResponse(
                            text="",
                            structured={
                                "operations": [
                                    {
                                        "op": "add_proposal",
                                        "bucket_key": bkey,
                                        "rule_text": rejected_rule,
                                        "target_file": "PROACTIVE_PREFERENCES.md",
                                        "category": "decision",
                                        "source_tag": "来自明确原因",
                                        "evidence_quote": "我自己会写",
                                    },
                                    {
                                        "op": "add_observing",
                                        "bucket_key": bkey,
                                        "rule_text": rejected_rule,
                                        "target_file": "LEARNINGS.md",
                                    },
                                    {
                                        "op": "strengthen_rule",
                                        "bucket_key": bkey,
                                        "rule_id": "r_b3b_active",
                                    },
                                    {
                                        "op": "supersede_rule",
                                        "bucket_key": bkey,
                                        "old_rule_id": "r_b3b_active",
                                        "rule_text": "替代后的技术摘要规则",
                                        "target_file": "LEARNINGS.md",
                                    },
                                ]
                            },
                        )

                result = chat_feedback.FeedbackConsolidator().consolidate(
                    data,
                    now_ts=now,
                    force=True,
                    oneshot_runner=_RacingRunner(),
                )
                self.assertEqual(result["rules_updated"], 0)
                self.assertEqual(result["proposals_added"], 0)
                self.assertEqual(result["observing_added"], 0)
                self.assertGreaterEqual(result["skipped_guardrail"], 4)

                # Rejected rule must NOT be resurrected in DB or written to PROACTIVE_PREFERENCES.md / LEARNINGS.md.
                self.assertEqual(
                    store.db.execute(
                        "SELECT COUNT(*) FROM feedback_learned_rules WHERE signature=? AND status='active'",
                        (rejected_sig,),
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    store.db.execute(
                        "SELECT COUNT(*) FROM feedback_revoked_rules WHERE signature=?",
                        (rejected_sig,),
                    ).fetchone()[0],
                    1,
                )
                mem = MoMoMemory(data)
                prefs_file = mem.memories_dir / "PROACTIVE_PREFERENCES.md"
                if prefs_file.is_file():
                    self.assertNotIn(rejected_rule, prefs_file.read_text(encoding="utf-8"))
                learnings_file = mem.memories_dir / "LEARNINGS.md"
                if learnings_file.is_file():
                    learnings_txt = learnings_file.read_text(encoding="utf-8")
                    self.assertNotIn(rejected_rule, learnings_txt)
                    self.assertNotIn("替代后的技术摘要规则", learnings_txt)
                    self.assertNotIn("r_b3b_active", learnings_txt)
                self.assertEqual(
                    store.db.execute("SELECT status FROM feedback_learned_rules WHERE id='r_b3b_active'").fetchone()[0],
                    "revoked",
                )
            finally:
                store.db.close()

    def test_r6_nb1_consolidator_and_archive_never_touch_markdown_when_rule_revoked_before_tx(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19902)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734950000.0
                mem = MoMoMemory(data)
                sig_a = chat_feedback.rule_signature("LEARNINGS.md", "方案先给风险清单")
                sig_b = chat_feedback.rule_signature("PROACTIVE_PREFERENCES.md", "低优推送延迟到晚间")
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               bucket_topic, bucket_direction, created_at, updated_at
                           ) VALUES('r_nb1_a', ?, '方案先给风险清单', 'LEARNINGS.md', 'thumb', 'revoked',
                                    '来自赞成', '', 2, 2, ?, 0, 40, 'risk-list', 'positive', ?, ?)""",
                        (sig_a, now - 10, now - 10, now - 10),
                    )
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               bucket_topic, bucket_direction, created_at, updated_at
                           ) VALUES('r_nb1_b', ?, '低优推送延迟到晚间', 'PROACTIVE_PREFERENCES.md', 'decision', 'active',
                                    '来自反馈', '', 2, 2, ?, 0, 40, 'evening-digest', 'negative', ?, ?)""",
                        (sig_b, now - 60 * 86400, now - 60 * 86400, now - 60 * 86400),
                    )
                chat_feedback._upsert_rule_in_markdown(
                    data, target_file="LEARNINGS.md", rule_id="r_nb1_keep", rule_text="保留原内容", source_tag="来自反馈"
                )
                chat_feedback._upsert_rule_in_markdown(
                    data,
                    target_file="PROACTIVE_PREFERENCES.md",
                    rule_id="r_nb1_b",
                    rule_text="低优推送延迟到晚间",
                    source_tag="来自反馈",
                )
                learnings_before = (mem.memories_dir / "LEARNINGS.md").read_text(encoding="utf-8")
                prefs_before = (mem.memories_dir / "PROACTIVE_PREFERENCES.md").read_text(encoding="utf-8")

                bucket = chat_feedback.AggregatedBucket(
                    key="chat:thumb:positive:risk-list",
                    source="chat",
                    category="thumb",
                    topic="risk-list",
                    disposition="positive",
                    direction="positive",
                    priority_tier=40,
                    hit_count=2,
                    distinct_days=2,
                    decayed_score=2.0,
                    promotion_eligible=True,
                    observing_only=False,
                    instance_decline=False,
                    has_explicit_reason=False,
                    latest_ts=now,
                    evidence_map={"ev1": "2026-12-16", "ev2": "2026-12-17"},
                )
                report = chat_feedback.AggregationReport(
                    now_ts=now,
                    since_ts=now - 86400.0,
                    through_seq=2,
                    total_signals=2,
                    undistilled_effective_count=2,
                    promotion_candidates=[bucket],
                    observing_items=[],
                    instance_declines=[],
                    repeated_decline_topics=[],
                    auxiliary_signals=[],
                )

                # 1. _apply_strengthen_rule / _apply_weaken_rule / _apply_supersede_rule on already-revoked rule
                # must NOT touch disk Markdown at all.
                with patch.object(MoMoMemory, "read_modify_write_notebook", wraps=mem.read_modify_write_notebook) as spy:
                    stats = chat_feedback.FeedbackConsolidator()._apply_operations(
                        data,
                        operations=[
                            {"op": "strengthen_rule", "bucket_key": bucket.key, "rule_id": "r_nb1_a"},
                            {"op": "weaken_rule", "bucket_key": bucket.key, "rule_id": "r_nb1_a"},
                            {
                                "op": "supersede_rule",
                                "bucket_key": bucket.key,
                                "old_rule_id": "r_nb1_a",
                                "rule_text": "绝不应写入磁盘的替换规则",
                                "target_file": "LEARNINGS.md",
                            },
                        ],
                        report=report,
                        now_ts=now,
                    )
                    self.assertEqual(spy.call_count, 0)
                self.assertEqual(stats["rules_updated"], 0)
                self.assertEqual(stats["skipped_guardrail"], 3)
                self.assertEqual((mem.memories_dir / "LEARNINGS.md").read_text(encoding="utf-8"), learnings_before)

                # 2. archive_stale_rules: if rule becomes revoked right before per-row BEGIN IMMEDIATE,
                # it must NOT touch disk Markdown!
                import chat_feedback_store

                real_immediate = chat_feedback_store._immediate_tx
                revoked_once = {"done": False}

                def _revoke_before_tx(conn):
                    if not revoked_once["done"]:
                        revoked_once["done"] = True
                        with store.db:
                            store.db.execute(
                                "UPDATE feedback_learned_rules SET status='revoked', updated_at=? WHERE id='r_nb1_b'",
                                (now,),
                            )
                    return real_immediate(conn)

                with (
                    patch.object(chat_feedback_store, "_immediate_tx", side_effect=_revoke_before_tx),
                    patch.object(MoMoMemory, "read_modify_write_notebook", wraps=mem.read_modify_write_notebook) as spy2,
                ):
                    archived_cnt = chat_feedback.archive_stale_rules(data, now_ts=now)
                    self.assertEqual(spy2.call_count, 0)
                self.assertEqual(archived_cnt, 0)
                self.assertEqual((mem.memories_dir / "PROACTIVE_PREFERENCES.md").read_text(encoding="utf-8"), prefs_before)
            finally:
                store.db.close()

    def test_r6_nb2_user_md_lock_acquired_before_sqlite_begin_immediate(self) -> None:
        import fcntl
        import os

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "Agent"
            momo_agent.initialize(data, 19903)
            store = ProductStore(data / "runtime" / "conversation.sqlite", {"assistant_id": "asst-1", "instance_id": "inst-1"})
            try:
                now = 1734960000.0
                sig = chat_feedback.rule_signature("USER.md", "偏好简洁中文汇报")
                with store.db:
                    store.db.execute(
                        """INSERT INTO feedback_learned_rules(
                               id, signature, rule_text, target_file, category, status, source_tag, evidence_quote,
                               hit_count, distinct_days, last_evidenced_at, user_edited, source_priority,
                               created_at, updated_at
                           ) VALUES('r_nb2_user', ?, '偏好简洁中文汇报', 'USER.md', 'thumb', 'active',
                                    '来自赞成', '', 2, 2, ?, 0, 40, ?, ?)""",
                        (sig, now, now, now),
                    )
                ok_seed, _, err_seed = chat_feedback._upsert_rule_in_markdown_detailed(
                    data,
                    target_file="USER.md",
                    rule_id="r_nb2_user",
                    rule_text="偏好简洁中文汇报",
                    source_tag="来自赞成",
                )
                self.assertTrue(ok_seed, err_seed)

                # Hold ONLY USER.md.lock externally: edit_learned_preference must wait on USER.md.lock
                # BEFORE entering SQLite BEGIN IMMEDIATE (so foreground SQLite write succeeds immediately).
                user_lock_path = MoMoMemory(data).memories_dir / "USER.md.lock"
                user_lock_path.parent.mkdir(parents=True, exist_ok=True)
                held_fd = os.open(user_lock_path, os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(held_fd, fcntl.LOCK_EX)
                worker_done = threading.Event()
                worker_err: list[BaseException] = []

                def _run_edit() -> None:
                    try:
                        chat_feedback.edit_learned_preference(data, "r_nb2_user", "偏好极简结论先行汇报", now_ts=now + 1)
                    except BaseException as exc:  # pragma: no cover
                        worker_err.append(exc)
                    finally:
                        worker_done.set()

                t = threading.Thread(target=_run_edit, daemon=True)
                t.start()
                time.sleep(0.08)
                self.assertFalse(worker_done.is_set(), "Worker must wait on USER.md.lock before BEGIN IMMEDIATE")
                try:
                    fg = sqlite3.connect(data / "runtime" / "conversation.sqlite", timeout=0.05)
                    try:
                        fg.isolation_level = None
                        fg.execute("BEGIN IMMEDIATE")
                        fg.execute("ROLLBACK")
                    finally:
                        fg.close()
                finally:
                    os.close(held_fd)
                self.assertTrue(worker_done.wait(timeout=3.0))
                self.assertEqual(worker_err, [])
                self.assertEqual(
                    store.db.execute("SELECT rule_text FROM feedback_learned_rules WHERE id='r_nb2_user'").fetchone()[0],
                    "偏好极简结论先行汇报",
                )
                user_md = (MoMoMemory(data).memories_dir / "USER.md").read_text(encoding="utf-8")
                self.assertIn("偏好极简结论先行汇报", user_md)
            finally:
                store.db.close()

    def test_r6_nb3_ordered_sublist_inline_fence_parity_with_marked_js(self) -> None:
        import json as _json
        import subprocess
        import momo_choices_parser

        marked_path = ROOT / "Apps/iPhoneApp/Features/Assistant/Rendering/Web/vendor/marked.js"
        cases = [
            (
                "ordered_sublist_4sp_inline",
                '10. outer\n    - ```momo-choices\n      {"options":["立即执行"]}\n      ```',
                1,
            ),
            (
                "ordered_sublist_7sp_boundary_valid",
                '10. outer\n       - ```momo-choices\n         {"options":["立即执行"]}\n         ```',
                1,
            ),
            (
                "ordered_sublist_8sp_indented_code_invalid",
                '10. outer\n        - ```momo-choices\n          {"options":["立即执行"]}\n          ```',
                0,
            ),
            (
                "ordered_sublist_inside_blockquote",
                '> 10. outer\n>     - ```momo-choices\n>       {"options":["立即执行"]}\n>       ```',
                1,
            ),
            (
                "ordered_sublist_nested_blockquote",
                '10. outer\n    > ```momo-choices\n    > {"options":["立即执行"]}\n    > ```',
                1,
            ),
            (
                "ordered_sublist_3sp_after_marker_valid",
                '10. outer\n    -   ```momo-choices\n        {"options":["立即执行"]}\n        ```',
                1,
            ),
            (
                "ordered_sublist_5sp_after_marker_invalid",
                '10. outer\n    -     ```momo-choices\n          {"options":["立即执行"]}\n          ```',
                0,
            ),
            (
                "ordered_sublist_tab_indent_valid",
                '10. outer\n\t- ```momo-choices\n\t  {"options":["立即执行"]}\n\t  ```',
                1,
            ),
        ]
        node_script = (
            "const fs = require('fs'); const vm = require('vm');"
            "const src = fs.readFileSync(process.argv[1], 'utf8');"
            "const mod = { exports: {} };"
            "vm.runInNewContext(src, { module: mod, exports: mod.exports, window: {}, globalThis: {} });"
            "const marked = mod.exports.marked || mod.exports;"
            "const inputs = JSON.parse(fs.readFileSync(0, 'utf8'));"
            "process.stdout.write(JSON.stringify(inputs.map(s => (marked.parse(s).match(/language-momo-choices/g) || []).length)));"
        )
        proc = subprocess.run(
            ["node", "-e", node_script, str(marked_path)],
            input=_json.dumps([md for _name, md, _exp in cases]),
            text=True,
            capture_output=True,
            check=True,
        )
        marked_counts = _json.loads(proc.stdout)
        for (name, md, expected), marked_cnt in zip(cases, marked_counts):
            py_cnt = len(momo_choices_parser.extract_momo_choices_blocks(md))
            self.assertEqual(marked_cnt, expected, f"marked.js expectation drift on {name}")
            self.assertEqual(py_cnt, marked_cnt, f"Python/marked.js mismatch on {name}: py={py_cnt} marked={marked_cnt}")


if __name__ == "__main__":
    unittest.main()
