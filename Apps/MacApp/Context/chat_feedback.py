"""Pluggable chat feedback bus, periodic preference consolidator, and public facade.

Provider/Backend agnostic (works identically on DSH/SuperAgent and Antigravity ACP).
Privacy invariant: logging never records message content, option text, reasons, or rule text.

Architecture (3 focused modules):
- `chat_feedback_sources.py`: pluggable `FeedbackSignalSource` collectors + `FeedbackAggregator`
- `chat_feedback_store.py`: managed Markdown I/O, tombstone sync, archival, and Phase 3 CRUD API
- `chat_feedback.py` (this module): `FeedbackConsolidator`, Dream digest builder, and full public re-exports
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any
import uuid

from chat_feedback_sources import (
    ALLOWED_CATEGORIES,
    ALLOWED_TARGET_FILES,
    CHOICE_PROCEED_PROMOTE_MIN_DAYS,
    CHOICE_PROCEED_PROMOTE_MIN_HITS,
    COLD_ARCHIVE_DAYS,
    CONSOLIDATE_DAILY_MAX_RUNS,
    CONSOLIDATE_FAILURE_BACKOFFS,
    CONSOLIDATE_POISON_THRESHOLD,
    DECLINE_PATTERN_MIN_DAYS,
    DECLINE_PATTERN_MIN_HITS,
    DEFAULT_SIGNAL_REGISTRY,
    EXPLICIT_REASON_MIN_CHARS,
    HALF_LIFE_DAYS,
    IDLE_CONSOLIDATE_MAX_AGE_SECONDS,
    IDLE_CONSOLIDATE_MIN_EVENTS,
    LEARNING_REACTIONS,
    LEARNINGS_HOT_MAX_CHARS,
    LOOKBACK_DAYS_DEFAULT,
    NEGATIVE_LEARNING_REACTIONS,
    POSITIVE_LEARNING_REACTIONS,
    PROACTIVE_PREFERENCES_HOT_MAX_CHARS,
    REACTION_PROMOTE_MIN_DAYS,
    REACTION_PROMOTE_MIN_HITS,
    RULE_PRIORITY,
    SIGNAL_PRIORITY,
    SOCIAL_ONLY_REACTIONS,
    SUPPORTED_MESSAGE_REACTIONS,
    THUMBS_UP_PROMOTE_MIN_DAYS,
    THUMBS_UP_PROMOTE_MIN_HITS,
    AggregatedBucket,
    AggregationReport,
    ChatFeedbackSource,
    FeedbackAggregator,
    FeedbackSignal,
    FeedbackSignalRegistry,
    FeedbackSignalSource,
    ReadingTodoFeedbackSource,
    SpeakerProposalFeedbackSource,
    _CONFIRM_PREFIX_LITERAL,
    _HOST_GRANT_TOKEN_RE,
    _NON_WORD_NORM_RE,
    _RAW_GRANT_TAG_RE,
    _THUMB_DOMAIN_RULES,
    _bucket_source_priority,
    _contains_action_confirm_marker,
    _derive_thumb_topic,
    _derive_topic_from_title,
    _ensure_runtime_path,
    _local_day_key,
    _merge_evidence,
    _open_conversation_db,
    _parse_evidence_map,
    _redact_grant_tokens,
    _safe_int,
    _serialize_evidence_map,
    _signal_evidence_id,
    _table_exists,
    _time_decay,
)
from chat_feedback_store import (
    ARCHIVE_BLOCK_END,
    ARCHIVE_BLOCK_START,
    MANAGED_BLOCK_END,
    MANAGED_BLOCK_START,
    PreferencePersistenceError,
    _ANY_RULE_MARKER_RE,
    _COLD_ARCHIVE_HEADING,
    _HOT_STOP_HEADINGS,
    _MANAGED_HEADING_BY_FILE,
    _RULE_MARKER_RE,
    _SOURCE_TAG_SUFFIX_RE,
    _archive_demoted_rules,
    _dual_store_locks,
    _enforce_hot_section_budget,
    _ensure_managed_block,
    _find_managed_block_bounds,
    _format_managed_bullet,
    _format_proposal_row,
    _format_rule_row,
    _immediate_tx,
    _load_revoked_and_active,
    _load_revoked_tombstones,
    _matches_revoked_rule,
    _read_target_markdown,
    _remove_rule_from_markdown,
    _rule_text_fingerprint,
    _strip_managed_bullet_text,
    _upsert_rule_in_markdown,
    _upsert_rule_in_markdown_detailed,
    archive_stale_rules,
    decide_preference_proposal,
    edit_learned_preference,
    extract_hot_learnings,
    extract_marked_block,
    find_managed_block_bounds,
    list_learned_preferences,
    mark_feedback_distilled,
    preserve_managed_feedback_blocks,
    replace_or_insert_marked_block,
    revoke_learned_preference,
    rule_signature,
    run_idle_maintenance,
    sync_user_markdown_deletions,
)

log = logging.getLogger("momo.chat_feedback")

_FENCED_JSON_ONLY_RE = re.compile(r"^```(?:json)?[ \t]*\r?\n([\s\S]*?)\r?\n```$", re.IGNORECASE)

CONSOLIDATION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["operations"],
    "properties": {
        "operations": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["op", "bucket_key"],
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": [
                            "add_proposal",
                            "add_observing",
                            "strengthen_rule",
                            "weaken_rule",
                            "supersede_rule",
                        ],
                    },
                    "bucket_key": {"type": "string"},
                    "topic": {"type": "string"},
                    "rule_id": {"type": "string"},
                    "old_rule_id": {"type": "string"},
                    "rule_text": {"type": "string"},
                    "target_file": {
                        "type": "string",
                        "enum": ["PROACTIVE_PREFERENCES.md", "LEARNINGS.md", "USER.md"],
                    },
                    "category": {"type": "string", "enum": ["decision", "thumb", "observing"]},
                    "source_tag": {"type": "string"},
                    "evidence_quote": {"type": "string"},
                    "explicit_reason": {"type": "boolean"},
                    "hit_delta": {"type": "integer"},
                    "distinct_days": {"type": "integer"},
                    "reason": {"type": "string"},
                },
            },
        },
        "notes": {"type": "string"},
    },
}


# ── Dream Read-Only Digest & JSON Output Parsers ──────────────────────────────


def build_dream_feedback_digest(
    data_dir: str | Path,
    now_ts: float | None = None,
    *,
    registry: FeedbackSignalRegistry | None = None,
    lookback_days: int = LOOKBACK_DAYS_DEFAULT,
) -> dict[str, Any] | None:
    """Build a pure read-only, bounded feedback digest for Dream final_synthesis_context."""
    base = Path(data_dir)
    if not (base / "runtime" / "conversation.sqlite").is_file():
        return None
    ts = float(time.time() if now_ts is None else now_ts)
    since_ts = ts - max(1, int(lookback_days)) * 86400.0

    conn = _open_conversation_db(base, readonly=True)
    if conn is None:
        return None
    with closing(conn):
        if not _table_exists(conn, "chat_feedback_events"):
            return None
        revoked_sigs, _revoked_fps, revoked_rows, active_rows = _load_revoked_and_active(conn)

    reg = registry or DEFAULT_SIGNAL_REGISTRY
    signals = reg.collect_all(base, since_ts=since_ts, now_ts=ts)
    report = FeedbackAggregator().aggregate(
        signals,
        now_ts=ts,
        since_ts=since_ts,
        revoked_signatures=revoked_sigs,
    )
    if (
        report.total_signals == 0
        and not active_rows
        and not revoked_rows
    ):
        return None
    return report.to_digest(revoked_rules=revoked_rows, active_rules=active_rows)


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Strictly parse a standalone top-level JSON object (or single fenced JSON block); reject prose embeds."""
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("Empty consolidation output")
    fenced = _FENCED_JSON_ONLY_RE.fullmatch(text)
    if fenced is not None:
        candidate = fenced.group(1).strip()
        if "```" in candidate:
            raise ValueError("Multiple code fences are not accepted in consolidation output")
        text = candidate
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("Consolidation output must be a standalone top-level JSON object") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Consolidation output must be a JSON object")
    return parsed


def _validate_consolidation_payload(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise ValueError("Consolidation output must be a JSON object")
    ops = data.get("operations")
    if not isinstance(ops, list):
        raise ValueError("Consolidation output missing operations list")
    valid_ops = {"add_proposal", "add_observing", "strengthen_rule", "weaken_rule", "supersede_rule"}
    cleaned: list[dict[str, Any]] = []
    for item in ops[:16]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "").strip()
        if op not in valid_ops:
            continue
        cleaned.append(item)
    return cleaned


def _resolve_rule_direction(row: sqlite3.Row) -> str:
    """Resolve the polarity (`positive` | `negative`) of an active rule for evidence-refresh matching."""
    keys = set(row.keys())
    stored = str((row["bucket_direction"] if "bucket_direction" in keys else "") or "").strip().lower()
    if stored in ("positive", "negative"):
        return stored
    category = str(row["category"] or "").strip().lower()
    if category == "thumb":
        return "positive"
    prio = _safe_int(row["source_priority"] if "source_priority" in keys else None, RULE_PRIORITY["implicit"])
    if prio == RULE_PRIORITY["explicit_reason"]:
        return "negative"
    return "positive"


# ── Dual-Mode Consolidator ────────────────────────────────────────────────────


class FeedbackConsolidator:
    """Backend-agnostic periodic preference consolidator with host-enforced guardrails."""

    def __init__(
        self,
        *,
        registry: FeedbackSignalRegistry | None = None,
        aggregator: FeedbackAggregator | None = None,
    ) -> None:
        self.registry = registry or DEFAULT_SIGNAL_REGISTRY
        self.aggregator = aggregator or FeedbackAggregator()

    def should_run(self, data_dir: str | Path, *, now_ts: float | None = None) -> bool:
        base = Path(data_dir)
        ts = float(time.time() if now_ts is None else now_ts)
        if not (base / "runtime" / "conversation.sqlite").is_file():
            return False

        import memory_review

        if not memory_review.chat_idle(base, ts):
            return False

        _ensure_runtime_path()
        from provider_notice import background_provider_hold

        if background_provider_hold(base, None, ts):
            return False

        conn = _open_conversation_db(base, readonly=True)
        if conn is None:
            return False
        with closing(conn):
            if not _table_exists(conn, "chat_feedback_events"):
                return False
            undistilled_raw = conn.execute(
                "SELECT COUNT(*) FROM chat_feedback_events WHERE distilled_at IS NULL"
            ).fetchone()[0]
            if not undistilled_raw:
                return False

            if _table_exists(conn, "feedback_distill_runs"):
                day_runs = conn.execute(
                    """SELECT COUNT(*) FROM feedback_distill_runs
                       WHERE created_at >= ?
                         AND (status IN ('done', 'failed', 'poisoned')
                              OR COALESCE(json_extract(summary_json, '$.llm_invoked'), 0) = 1)""",
                    (ts - 86400.0,),
                ).fetchone()[0]
                if int(day_runs or 0) >= CONSOLIDATE_DAILY_MAX_RUNS:
                    return False

                recent_runs = conn.execute(
                    "SELECT status, through_seq, created_at FROM feedback_distill_runs ORDER BY created_at DESC LIMIT 10"
                ).fetchall()
                consecutive_failures = 0
                for run_row in recent_runs:
                    if str(run_row["status"] or "") == "failed":
                        consecutive_failures += 1
                    else:
                        break
                if consecutive_failures > 0:
                    last_fail_at = float(recent_runs[0]["created_at"] or 0.0)
                    backoff_idx = min(consecutive_failures - 1, len(CONSOLIDATE_FAILURE_BACKOFFS) - 1)
                    if (ts - last_fail_at) < CONSOLIDATE_FAILURE_BACKOFFS[backoff_idx]:
                        return False
                last_at = float(recent_runs[0]["created_at"] or 0.0) if recent_runs else 0.0
            else:
                last_at = 0.0

        since_ts = ts - LOOKBACK_DAYS_DEFAULT * 86400.0
        chat_signals = ChatFeedbackSource().collect(base, since_ts=since_ts, now_ts=ts)
        effective_undistilled = sum(1 for s in chat_signals if s.undistilled)
        if effective_undistilled >= IDLE_CONSOLIDATE_MIN_EVENTS:
            return True
        if effective_undistilled >= 1 and (ts - last_at) >= IDLE_CONSOLIDATE_MAX_AGE_SECONDS:
            return True
        return False

    @staticmethod
    def _refresh_active_rule_evidence_timestamps(
        conn: sqlite3.Connection,
        report: AggregationReport,
    ) -> int:
        """Refresh `last_evidenced_at` ONLY from fresh same-direction signals matching an active rule's topic."""
        buckets_by_topic_dir: dict[tuple[str, str], list[AggregatedBucket]] = defaultdict(list)
        for b in report.all_buckets_by_key().values():
            if b.topic and b.undistilled_hits > 0 and b.direction in ("positive", "negative"):
                buckets_by_topic_dir[(b.topic, b.direction)].append(b)
        if not buckets_by_topic_dir:
            return 0
        refreshed = 0
        with _immediate_tx(conn) as commit:
            rows = conn.execute(
                "SELECT id, category, source_priority, bucket_topic, bucket_direction, last_evidenced_at "
                "FROM feedback_learned_rules WHERE status='active' AND bucket_topic != ''"
            ).fetchall()
            for row in rows:
                rule_dir = _resolve_rule_direction(row)
                matched = buckets_by_topic_dir.get((str(row["bucket_topic"]), rule_dir))
                if not matched:
                    continue
                newest = max(b.latest_ts for b in matched)
                if newest > float(row["last_evidenced_at"] or 0.0):
                    cur = conn.execute(
                        "UPDATE feedback_learned_rules SET last_evidenced_at=? WHERE id=? AND status='active'",
                        (newest, row["id"]),
                    )
                    if cur.rowcount == 1:
                        refreshed += 1
            commit()
        return refreshed

    def consolidate(
        self,
        data_dir: str | Path,
        *,
        now_ts: float | None = None,
        force: bool = False,
        oneshot_runner: Any = None,
        stop: threading.Event | None = None,
    ) -> dict[str, Any]:
        base = Path(data_dir)
        ts = float(time.time() if now_ts is None else now_ts)
        if not (base / "runtime" / "conversation.sqlite").is_file():
            return {"status": "no_change", "reason": "no_conversation_db"}
        if stop is not None and stop.is_set():
            return {"status": "cancelled", "reason": "stopped"}

        _ensure_runtime_path()
        if oneshot_runner is None:
            from provider_notice import background_provider_hold

            if background_provider_hold(base, None, ts):
                return {"status": "skipped", "reason": "provider_hold"}

        sync_user_markdown_deletions(base, now_ts=ts)
        archived_count = archive_stale_rules(base, now_ts=ts)

        conn = _open_conversation_db(base, readonly=False)
        assert conn is not None
        with closing(conn):
            revoked_sigs, revoked_fps, revoked_rows, active_rows = _load_revoked_and_active(conn)
            max_undistilled_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS mseq, COUNT(*) AS cnt FROM chat_feedback_events WHERE distilled_at IS NULL"
            ).fetchone()
            max_undistilled_seq = int(max_undistilled_row["mseq"] or 0)
            raw_undistilled_cnt = int(max_undistilled_row["cnt"] or 0)

        since_ts = ts - LOOKBACK_DAYS_DEFAULT * 86400.0
        signals = self.registry.collect_all(base, since_ts=since_ts, now_ts=ts)
        report = self.aggregator.aggregate(
            signals,
            now_ts=ts,
            since_ts=since_ts,
            revoked_signatures=revoked_sigs,
        )

        # Refresh active rule evidence timestamps deterministically from fresh same-polarity supporting signals.
        ev_conn = _open_conversation_db(base, readonly=False)
        if ev_conn is not None:
            with closing(ev_conn):
                self._refresh_active_rule_evidence_timestamps(ev_conn, report)

        if report.undistilled_effective_count == 0 and not force:
            if raw_undistilled_cnt > 0 and max_undistilled_seq > 0:
                mark_feedback_distilled(
                    base,
                    through_seq=max_undistilled_seq,
                    status="no_change",
                    summary={"cancelled_only": raw_undistilled_cnt, "archived": archived_count, "llm_invoked": False},
                    now_ts=ts,
                )
            return {
                "status": "no_change",
                "archived": archived_count,
                "proposals_added": 0,
                "rules_updated": 0,
            }

        if stop is not None and stop.is_set():
            return {"status": "cancelled", "reason": "stopped"}

        digest = report.to_digest(revoked_rules=revoked_rows, active_rules=active_rows)
        runner = oneshot_runner
        if runner is None:
            from backends.registry import AutoBackend

            runner = AutoBackend.from_config(base).oneshot_runner(base)

        from backends.protocols import OneshotRequest

        system_prompt = (
            "你是 MoMo Agent 的个人偏好离线整理器。根据结构化用户反馈统计，产出极简、克制、非冗余的偏好维护操作 JSON。\n"
            "严格遵守以下硬规则：\n"
            "1. 仅输出一个完整顶层合法 JSON 对象（不要在 JSON 外夹杂自然语言解释），顶层字段为 `operations`（数组）。\n"
            "2. 每条操作必须填写 `bucket_key`，且必须精确引用摘要中对应桶的 `key` 字段。\n"
            "3. 单次无理由赞成（`observing_items`）只能产出 `add_observing`，绝不产出 `add_proposal`。\n"
            "4. 单次无理由不推进（`instance_declines`）绝不产出规则；仅当 `repeated_decline_topics`（跨多日 ≥3 次）或带明确 `explicit_reasons` 时才可提炼柔和降频/门槛规则。\n"
            "5. 绝不复活 `revoked_rules` 中的任何规则；绝不削弱或覆盖 `user_edited=true` 或更高优先级的规则。\n"
            "6. 优先 `strengthen_rule` / `supersede_rule` 合并重写已有规则，避免无限追加；每条 `rule_text` 控制在 15–60 字清晰自然中文。"
        )
        user_prompt = (
            "以下是近期已去重、经时间衰减与跨日门控统计后的反馈摘要（JSON）：\n"
            + json.dumps(digest, ensure_ascii=False, separators=(",", ":"))
            + "\n\n请严格按 JSON Schema 返回 `{\"operations\": [...]}`。若无需变更，返回 `{\"operations\": []}`。"
        )
        req = OneshotRequest(
            prompt=user_prompt,
            system_prompt=system_prompt,
            instructions=system_prompt,
            max_tokens=2048,
            timeout_seconds=90.0,
            json_schema=CONSOLIDATION_JSON_SCHEMA,
            stop=stop,
            usage_source="chat_feedback",
        )
        try:
            resp = runner.complete(req)
            parsed = resp.structured if isinstance(resp.structured, dict) else _extract_json_object(resp.text)
            operations = _validate_consolidation_payload(parsed)
        except Exception as exc:
            if stop is not None and stop.is_set():
                return {"status": "cancelled", "reason": "stopped"}
            log.warning("FeedbackConsolidator oneshot failed: %s", type(exc).__name__)
            fail_conn = _open_conversation_db(base, readonly=False)
            same_batch_fails = 1
            if fail_conn is not None:
                with closing(fail_conn):
                    recent = fail_conn.execute(
                        "SELECT status, through_seq FROM feedback_distill_runs ORDER BY created_at DESC LIMIT 10"
                    ).fetchall()
                    prior_same = 0
                    for r in recent:
                        if str(r["status"] or "") == "failed" and int(r["through_seq"] or 0) == max_undistilled_seq:
                            prior_same += 1
                        else:
                            break
                    same_batch_fails = prior_same + 1

            if same_batch_fails >= CONSOLIDATE_POISON_THRESHOLD and max_undistilled_seq > 0:
                mark_feedback_distilled(
                    base,
                    through_seq=max_undistilled_seq,
                    run_id=f"idle-poison-{uuid.uuid4().hex[:10]}",
                    status="poisoned",
                    summary={
                        "error_type": type(exc).__name__,
                        "consecutive_failures": same_batch_fails,
                        "llm_invoked": True,
                    },
                    now_ts=ts,
                )
                return {
                    "status": "poisoned",
                    "error_type": type(exc).__name__,
                    "through_seq": max_undistilled_seq,
                    "consecutive_failures": same_batch_fails,
                }

            run_id = f"idle-fail-{uuid.uuid4().hex[:10]}"
            fail_conn2 = _open_conversation_db(base, readonly=False)
            if fail_conn2 is not None:
                with closing(fail_conn2), fail_conn2:
                    fail_conn2.execute(
                        """INSERT OR REPLACE INTO feedback_distill_runs(id, through_seq, event_count, status, summary_json, created_at)
                           VALUES(?,?,?,?,?,?)""",
                        (
                            run_id,
                            max_undistilled_seq,
                            0,
                            "failed",
                            json.dumps(
                                {
                                    "error_type": type(exc).__name__,
                                    "consecutive_failures": same_batch_fails,
                                    "llm_invoked": True,
                                },
                                separators=(",", ":"),
                            ),
                            ts,
                        ),
                    )
            return {
                "status": "failed",
                "error_type": type(exc).__name__,
                "consecutive_failures": same_batch_fails,
            }

        if stop is not None and stop.is_set():
            return {"status": "cancelled", "reason": "stopped"}

        # Never carry pre-LLM `revoked_sigs`/`revoked_fps` across `runner.complete(req)`:
        # each operation in `_apply_operations()` re-queries fresh tombstones inside `BEGIN IMMEDIATE`.
        applied = self._apply_operations(
            base,
            operations=operations,
            report=report,
            revoked_sigs=None,
            revoked_fps=None,
            now_ts=ts,
        )
        through_seq = max(max_undistilled_seq, report.through_seq)
        summary = {**applied, "archived": archived_count, "llm_invoked": True}
        if through_seq > 0:
            mark_feedback_distilled(
                base,
                through_seq=through_seq,
                run_id=f"idle-{uuid.uuid4().hex[:10]}",
                status="done" if (applied["proposals_added"] or applied["rules_updated"] or applied["observing_added"]) else "no_change",
                summary=summary,
                now_ts=ts,
            )
        return {"status": "done", **summary}

    @staticmethod
    def _fresh_revoked_tombstones(
        conn: sqlite3.Connection,
        extra_sigs: set[str] | None = None,
        extra_fps: set[str] | None = None,
    ) -> tuple[set[str], set[str]]:
        """Query fresh tombstones inside an open SQLite transaction, unioned with optional caller overrides."""
        fresh_sigs, fresh_fps, _ = _load_revoked_tombstones(conn)
        if extra_sigs:
            fresh_sigs |= extra_sigs
        if extra_fps:
            fresh_fps |= extra_fps
        return fresh_sigs, fresh_fps

    def _apply_operations(
        self,
        data_dir: Path,
        *,
        operations: list[dict[str, Any]],
        report: AggregationReport,
        revoked_sigs: set[str] | None = None,
        revoked_fps: set[str] | None = None,
        now_ts: float,
    ) -> dict[str, int]:
        buckets_by_key = report.all_buckets_by_key()
        caller_sigs = set(revoked_sigs) if revoked_sigs else set()
        caller_fps = set(revoked_fps) if revoked_fps else set()
        stats = {
            "proposals_added": 0,
            "observing_added": 0,
            "rules_updated": 0,
            "skipped_guardrail": 0,
        }
        conn = _open_conversation_db(data_dir, readonly=False)
        assert conn is not None
        with closing(conn):
            for item in operations:
                try:
                    self._apply_single_operation(
                        conn,
                        data_dir,
                        item=item,
                        buckets_by_key=buckets_by_key,
                        revoked_sigs=caller_sigs,
                        revoked_fps=caller_fps,
                        now_ts=now_ts,
                        stats=stats,
                    )
                except Exception as exc:
                    log.warning("FeedbackConsolidator skipped malformed op: %s", type(exc).__name__)
                    stats["skipped_guardrail"] += 1
        return stats

    def _apply_single_operation(
        self,
        conn: sqlite3.Connection,
        data_dir: Path,
        *,
        item: dict[str, Any],
        buckets_by_key: dict[str, AggregatedBucket],
        revoked_sigs: set[str],
        revoked_fps: set[str],
        now_ts: float,
        stats: dict[str, int],
    ) -> None:
        op = str(item.get("op") or "").strip()
        bucket_key = str(item.get("bucket_key") or "").strip()
        bucket = buckets_by_key.get(bucket_key)
        if bucket is None:
            stats["skipped_guardrail"] += 1
            return

        claimed_topic = str(item.get("topic") or "").strip()
        if claimed_topic and claimed_topic != bucket.topic:
            stats["skipped_guardrail"] += 1
            return

        op_priority = _bucket_source_priority(bucket)
        handlers = {
            "add_proposal": self._apply_add_proposal,
            "add_observing": self._apply_add_observing,
            "strengthen_rule": self._apply_strengthen_rule,
            "weaken_rule": self._apply_weaken_rule,
            "supersede_rule": self._apply_supersede_rule,
        }
        handler = handlers.get(op)
        if handler is None:
            stats["skipped_guardrail"] += 1
            return
        handler(
            conn,
            data_dir,
            item=item,
            bucket=bucket,
            op_priority=op_priority,
            revoked_sigs=revoked_sigs,
            revoked_fps=revoked_fps,
            now_ts=now_ts,
            stats=stats,
        )

    def _apply_add_proposal(
        self,
        conn: sqlite3.Connection,
        data_dir: Path,
        *,
        item: dict[str, Any],
        bucket: AggregatedBucket,
        op_priority: int,
        revoked_sigs: set[str],
        revoked_fps: set[str],
        now_ts: float,
        stats: dict[str, int],
    ) -> None:
        rule_text = _redact_grant_tokens(str(item.get("rule_text") or "").strip())[:360]
        target_file = str(item.get("target_file") or "LEARNINGS.md").strip()
        category = str(item.get("category") or "").strip().lower()
        if not category:
            category = "decision" if bucket.category == "decision" else "thumb"
        source_tag = str(item.get("source_tag") or "来自近期反馈").strip()[:48]
        evidence_quote = _redact_grant_tokens(str(item.get("evidence_quote") or "").strip())[:300]
        if not rule_text or target_file not in ALLOWED_TARGET_FILES or category not in ("decision", "thumb"):
            stats["skipped_guardrail"] += 1
            return
        if bucket.category == "thumb" and category != "thumb":
            stats["skipped_guardrail"] += 1
            return
        if bucket.category == "decision" and category != "decision":
            stats["skipped_guardrail"] += 1
            return
        sig = rule_signature(target_file, rule_text)
        if bucket.instance_decline:
            stats["skipped_guardrail"] += 1
            return
        if not bucket.promotion_eligible:
            if bucket.observing_only:
                obs_id = self._upsert_observing_rule(
                    conn,
                    sig=sig,
                    rule_text=rule_text,
                    target_file=target_file,
                    source_tag=source_tag,
                    evidence_quote=evidence_quote,
                    evidence_map=bucket.evidence_map,
                    source_priority=op_priority,
                    bucket_topic=bucket.topic,
                    bucket_direction=bucket.direction,
                    revoked_sigs=revoked_sigs,
                    revoked_fps=revoked_fps,
                    now_ts=now_ts,
                )
                if obs_id:
                    stats["observing_added"] += 1
                else:
                    stats["skipped_guardrail"] += 1
            else:
                stats["skipped_guardrail"] += 1
            return

        is_explicit_direct = (
            bucket.category == "decision"
            and bucket.disposition == "decline"
            and bucket.has_explicit_reason
        )
        if is_explicit_direct:
            rule_id = self._upsert_active_rule(
                conn,
                data_dir,
                sig=sig,
                rule_text=rule_text,
                target_file=target_file,
                category="decision",
                source_tag=source_tag,
                evidence_quote=evidence_quote,
                evidence_map=bucket.evidence_map,
                source_priority=op_priority,
                bucket_topic=bucket.topic,
                bucket_direction=bucket.direction,
                revoked_sigs=revoked_sigs,
                revoked_fps=revoked_fps,
                now_ts=now_ts,
            )
            if rule_id:
                stats["rules_updated"] += 1
            else:
                stats["skipped_guardrail"] += 1
        else:
            outcome = self._insert_pending_proposal_status(
                conn,
                sig=sig,
                rule_text=rule_text,
                target_file=target_file,
                category=category,
                source_tag=source_tag,
                evidence_quote=evidence_quote,
                evidence_map=bucket.evidence_map,
                source_priority=op_priority,
                bucket_topic=bucket.topic,
                bucket_direction=bucket.direction,
                revoked_sigs=revoked_sigs,
                revoked_fps=revoked_fps,
                now_ts=now_ts,
            )
            if outcome == "inserted":
                stats["proposals_added"] += 1
            elif outcome == "revoked":
                stats["skipped_guardrail"] += 1

    def _apply_add_observing(
        self,
        conn: sqlite3.Connection,
        data_dir: Path,
        *,
        item: dict[str, Any],
        bucket: AggregatedBucket,
        op_priority: int,
        revoked_sigs: set[str],
        revoked_fps: set[str],
        now_ts: float,
        stats: dict[str, int],
    ) -> None:
        del data_dir
        if bucket.instance_decline:
            stats["skipped_guardrail"] += 1
            return
        rule_text = _redact_grant_tokens(str(item.get("rule_text") or "").strip())[:360]
        target_file = str(item.get("target_file") or "LEARNINGS.md").strip()
        source_tag = str(item.get("source_tag") or "观察中").strip()[:48]
        evidence_quote = _redact_grant_tokens(str(item.get("evidence_quote") or "").strip())[:300]
        if not rule_text or target_file not in ALLOWED_TARGET_FILES:
            stats["skipped_guardrail"] += 1
            return
        sig = rule_signature(target_file, rule_text)
        obs_id = self._upsert_observing_rule(
            conn,
            sig=sig,
            rule_text=rule_text,
            target_file=target_file,
            source_tag=source_tag,
            evidence_quote=evidence_quote,
            evidence_map=bucket.evidence_map,
            source_priority=op_priority,
            bucket_topic=bucket.topic,
            bucket_direction=bucket.direction,
            revoked_sigs=revoked_sigs,
            revoked_fps=revoked_fps,
            now_ts=now_ts,
        )
        if obs_id:
            stats["observing_added"] += 1
        else:
            stats["skipped_guardrail"] += 1

    def _apply_strengthen_rule(
        self,
        conn: sqlite3.Connection,
        data_dir: Path,
        *,
        item: dict[str, Any],
        bucket: AggregatedBucket,
        op_priority: int,
        revoked_sigs: set[str],
        revoked_fps: set[str],
        now_ts: float,
        stats: dict[str, int],
    ) -> None:
        if not bucket.promotion_eligible:
            stats["skipped_guardrail"] += 1
            return
        rid = str(item.get("rule_id") or "").strip()

        # Strict acyclic lock order: `.notebooks.lock` -> `USER.md.lock` -> SQLite `BEGIN IMMEDIATE`.
        with _dual_store_locks(Path(data_dir), include_user_md=True), _immediate_tx(conn) as commit:
            fresh_sigs, fresh_fps = self._fresh_revoked_tombstones(conn, revoked_sigs, revoked_fps)
            row = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()
            if (
                row is None
                or row["status"] == "revoked"
                or _matches_revoked_rule(row["target_file"], row["rule_text"], fresh_sigs, fresh_fps)
            ):
                stats["skipped_guardrail"] += 1
                return
            existing_dir = _resolve_rule_direction(row)
            if (
                bucket.direction in ("positive", "negative")
                and existing_dir in ("positive", "negative")
                and bucket.direction != existing_dir
            ):
                stats["skipped_guardrail"] += 1
                return
            existing_map = _parse_evidence_map(row["evidence_seqs_json"])
            merged_map, new_hits, new_days, added_count = _merge_evidence(
                existing_map,
                bucket.evidence_map,
                existing_hits=_safe_int(row["hit_count"], 1, min_val=1),
                existing_days=_safe_int(row["distinct_days"], 1, min_val=1),
            )
            existing_prio = _safe_int(row["source_priority"], RULE_PRIORITY["implicit"])
            new_prio = max(existing_prio, op_priority)
            new_topic = str(row["bucket_topic"] or bucket.topic)
            row_keys = set(row.keys())
            new_direction = str((row["bucket_direction"] if "bucket_direction" in row_keys else "") or bucket.direction)
            new_quote = _redact_grant_tokens(str(item.get("evidence_quote") or row["evidence_quote"]).strip())[:300]
            new_tag = (
                row["source_tag"]
                if int(row["user_edited"]) == 1
                else str(item.get("source_tag") or row["source_tag"]).strip()[:48]
            )
            new_evidenced_at = max(float(row["last_evidenced_at"] or 0.0), bucket.latest_ts)
            expected_status = str(row["status"])
            updated_active = False
            added_proposal = False
            if added_count > 0 or not existing_map:
                demoted_ids: list[str] = []
                if expected_status == "active":
                    # Verified active & non-revoked inside `BEGIN IMMEDIATE`; persist Markdown BEFORE committing SQLite.
                    ok, demoted_ids, _md_err = _upsert_rule_in_markdown_detailed(
                        data_dir,
                        target_file=row["target_file"],
                        rule_id=rid,
                        rule_text=row["rule_text"],
                        source_tag=new_tag,
                    )
                    if not ok:
                        stats["skipped_guardrail"] += 1
                        return
                params = (
                    new_hits,
                    new_days,
                    new_evidenced_at,
                    new_quote,
                    new_tag,
                    new_prio,
                    _serialize_evidence_map(merged_map),
                    new_topic,
                    new_direction,
                    now_ts,
                    rid,
                )
                if expected_status == "active":
                    cur = conn.execute(
                        """UPDATE feedback_learned_rules
                           SET hit_count=?, distinct_days=?, last_evidenced_at=?,
                               evidence_quote=?, source_tag=?, source_priority=?,
                               evidence_seqs_json=?, bucket_topic=?, bucket_direction=?, updated_at=?
                           WHERE id=? AND status='active'""",
                        params,
                    )
                else:
                    cur = conn.execute(
                        """UPDATE feedback_learned_rules
                           SET hit_count=?, distinct_days=?, last_evidenced_at=?,
                               evidence_quote=?, source_tag=?, source_priority=?,
                               evidence_seqs_json=?, bucket_topic=?, bucket_direction=?, updated_at=?
                           WHERE id=? AND status=?""",
                        (*params, expected_status),
                    )
                if cur.rowcount != 1:
                    return
                if demoted_ids:
                    _archive_demoted_rules(conn, demoted_ids, now_ts=now_ts, commit=False)
                updated_active = expected_status == "active"
            if (
                expected_status == "observing"
                and new_days >= REACTION_PROMOTE_MIN_DAYS
                and new_hits >= REACTION_PROMOTE_MIN_HITS
            ):
                outcome = self._insert_pending_proposal_in_tx(
                    conn,
                    sig=row["signature"],
                    rule_text=row["rule_text"],
                    target_file=row["target_file"],
                    category="thumb" if row["category"] == "observing" else row["category"],
                    source_tag=new_tag,
                    evidence_quote=new_quote,
                    evidence_map=merged_map,
                    source_priority=new_prio,
                    bucket_topic=new_topic,
                    bucket_direction=new_direction,
                    revoked_sigs=fresh_sigs,
                    revoked_fps=fresh_fps,
                    now_ts=now_ts,
                )
                added_proposal = outcome == "inserted"
            commit()
            if updated_active:
                stats["rules_updated"] += 1
            if added_proposal:
                stats["proposals_added"] += 1

    def _apply_weaken_rule(
        self,
        conn: sqlite3.Connection,
        data_dir: Path,
        *,
        item: dict[str, Any],
        bucket: AggregatedBucket,
        op_priority: int,
        revoked_sigs: set[str],
        revoked_fps: set[str],
        now_ts: float,
        stats: dict[str, int],
    ) -> None:
        del revoked_sigs, revoked_fps
        if not bucket.promotion_eligible or bucket.instance_decline:
            stats["skipped_guardrail"] += 1
            return
        rid = str(item.get("rule_id") or "").strip()

        # Strict acyclic lock order: `.notebooks.lock` -> `USER.md.lock` -> SQLite `BEGIN IMMEDIATE`.
        with _dual_store_locks(Path(data_dir), include_user_md=True), _immediate_tx(conn) as commit:
            row = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (rid,)).fetchone()
            existing_prio = _safe_int(row["source_priority"], RULE_PRIORITY["implicit"]) if row is not None else 0
            if (
                row is None
                or row["status"] != "active"
                or int(row["user_edited"]) == 1
                or op_priority < existing_prio
            ):
                stats["skipped_guardrail"] += 1
                return
            # Verified active inside `BEGIN IMMEDIATE`; confirm Markdown removal BEFORE committing SQLite.
            rm_ok, _removed, rm_err = _remove_rule_from_markdown(
                data_dir,
                target_file=row["target_file"],
                rule_id=rid,
                rule_text=row["rule_text"],
            )
            if not rm_ok:
                log.warning("Skipping weaken_rule for %s: Markdown removal failed (%s)", rid, rm_err)
                stats["skipped_guardrail"] += 1
                return
            cur = conn.execute(
                "UPDATE feedback_learned_rules SET status='archived', updated_at=? WHERE id=? AND status='active'",
                (now_ts, rid),
            )
            if cur.rowcount == 1:
                commit()
                stats["rules_updated"] += 1

    def _apply_supersede_rule(
        self,
        conn: sqlite3.Connection,
        data_dir: Path,
        *,
        item: dict[str, Any],
        bucket: AggregatedBucket,
        op_priority: int,
        revoked_sigs: set[str],
        revoked_fps: set[str],
        now_ts: float,
        stats: dict[str, int],
    ) -> None:
        if not bucket.promotion_eligible:
            stats["skipped_guardrail"] += 1
            return
        old_rid = str(item.get("old_rule_id") or item.get("rule_id") or "").strip()
        new_text = _redact_grant_tokens(str(item.get("rule_text") or "").strip())[:360]

        # Strict acyclic lock order: `.notebooks.lock` -> `USER.md.lock` -> SQLite `BEGIN IMMEDIATE`.
        with _dual_store_locks(Path(data_dir), include_user_md=True), _immediate_tx(conn) as commit:
            fresh_sigs, fresh_fps = self._fresh_revoked_tombstones(conn, revoked_sigs, revoked_fps)
            old_row = conn.execute("SELECT * FROM feedback_learned_rules WHERE id=?", (old_rid,)).fetchone()
            existing_prio = _safe_int(old_row["source_priority"], RULE_PRIORITY["implicit"]) if old_row is not None else 0
            if (
                old_row is None
                or old_row["status"] == "revoked"
                or not new_text
                or int(old_row["user_edited"]) == 1
                or op_priority < existing_prio
                or _matches_revoked_rule(old_row["target_file"], old_row["rule_text"], fresh_sigs, fresh_fps)
            ):
                stats["skipped_guardrail"] += 1
                return
            target_file = str(item.get("target_file") or old_row["target_file"]).strip()
            if target_file not in ALLOWED_TARGET_FILES:
                stats["skipped_guardrail"] += 1
                return
            new_sig = rule_signature(target_file, new_text)
            if _matches_revoked_rule(target_file, new_text, fresh_sigs, fresh_fps):
                stats["skipped_guardrail"] += 1
                return
            conflict = conn.execute(
                "SELECT id FROM feedback_learned_rules WHERE signature=? AND id != ?",
                (new_sig, old_rid),
            ).fetchone()
            if conflict is not None:
                stats["skipped_guardrail"] += 1
                return
            existing_map = _parse_evidence_map(old_row["evidence_seqs_json"])
            merged_map, new_hits, new_days, _ = _merge_evidence(
                existing_map,
                bucket.evidence_map,
                existing_hits=_safe_int(old_row["hit_count"], 1, min_val=1),
                existing_days=_safe_int(old_row["distinct_days"], 1, min_val=1),
            )
            new_prio = max(existing_prio, op_priority)
            new_tag = str(item.get("source_tag") or old_row["source_tag"]).strip()[:48]
            new_quote = _redact_grant_tokens(str(item.get("evidence_quote") or old_row["evidence_quote"]).strip())[:300]
            expected_status = str(old_row["status"])
            demoted_ids: list[str] = []
            if expected_status == "active":
                # All status & tombstone checks passed inside `BEGIN IMMEDIATE`; write Markdown BEFORE committing SQLite.
                ok, demoted_ids, _md_err = _upsert_rule_in_markdown_detailed(
                    data_dir,
                    target_file=target_file,
                    rule_id=old_rid,
                    rule_text=new_text,
                    source_tag=new_tag,
                )
                if not ok:
                    stats["skipped_guardrail"] += 1
                    return
                if old_row["target_file"] != target_file:
                    rm_ok, _removed, rm_err = _remove_rule_from_markdown(
                        data_dir,
                        target_file=old_row["target_file"],
                        rule_id=old_rid,
                        rule_text=old_row["rule_text"],
                    )
                    if not rm_ok:
                        log.warning(
                            "Supersede rule %s failed removing old copy from %s (%s); reverting new copy",
                            old_rid,
                            old_row["target_file"],
                            rm_err,
                        )
                        _remove_rule_from_markdown(data_dir, target_file=target_file, rule_id=old_rid, rule_text=new_text)
                        stats["skipped_guardrail"] += 1
                        return
            cur = conn.execute(
                """UPDATE feedback_learned_rules
                   SET signature=?, rule_text=?, target_file=?, source_tag=?,
                       evidence_quote=?, hit_count=?, distinct_days=?,
                       source_priority=?, evidence_seqs_json=?, bucket_topic=?,
                       bucket_direction=?, last_evidenced_at=?, updated_at=?
                   WHERE id=? AND status=?""",
                (
                    new_sig,
                    new_text,
                    target_file,
                    new_tag,
                    new_quote,
                    new_hits,
                    new_days,
                    new_prio,
                    _serialize_evidence_map(merged_map),
                    bucket.topic,
                    bucket.direction,
                    max(float(old_row["last_evidenced_at"] or 0.0), bucket.latest_ts),
                    now_ts,
                    old_rid,
                    expected_status,
                ),
            )
            if cur.rowcount == 1:
                if demoted_ids:
                    _archive_demoted_rules(conn, demoted_ids, now_ts=now_ts, commit=False)
                commit()
                stats["rules_updated"] += 1

    @staticmethod
    def _insert_pending_proposal_in_tx(
        conn: sqlite3.Connection,
        *,
        sig: str,
        rule_text: str,
        target_file: str,
        category: str,
        source_tag: str,
        evidence_quote: str,
        evidence_map: dict[str, str] | None = None,
        source_priority: int = RULE_PRIORITY["repeated_thumb"],
        bucket_topic: str = "",
        bucket_direction: str = "",
        revoked_sigs: set[str] | None = None,
        revoked_fps: set[str] | None = None,
        now_ts: float,
    ) -> str:
        fresh_sigs, fresh_fps = FeedbackConsolidator._fresh_revoked_tombstones(conn, revoked_sigs, revoked_fps)
        if _matches_revoked_rule(target_file, rule_text, fresh_sigs, fresh_fps):
            return "revoked"
        existing_prop = conn.execute(
            "SELECT 1 FROM feedback_preference_proposals WHERE signature=? AND status='pending' LIMIT 1",
            (sig,),
        ).fetchone()
        if existing_prop is not None:
            return "duplicate"
        existing_rule = conn.execute(
            "SELECT 1 FROM feedback_learned_rules WHERE signature=? AND status='active' LIMIT 1",
            (sig,),
        ).fetchone()
        if existing_rule is not None:
            return "duplicate"
        prop_id = f"prop_{uuid.uuid4().hex[:12]}"
        conn.execute(
            """INSERT INTO feedback_preference_proposals(
                   id, rule_text, target_file, category, source_tag,
                   evidence_quote, signature, status, source_priority, bucket_topic,
                   bucket_direction, evidence_seqs_json, created_at, decided_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)""",
            (
                prop_id,
                rule_text,
                target_file,
                category,
                source_tag,
                evidence_quote,
                sig,
                "pending",
                int(source_priority),
                str(bucket_topic or ""),
                str(bucket_direction or ""),
                _serialize_evidence_map(evidence_map or {}),
                now_ts,
            ),
        )
        return "inserted"

    @classmethod
    def _insert_pending_proposal_status(
        cls,
        conn: sqlite3.Connection,
        *,
        sig: str,
        rule_text: str,
        target_file: str,
        category: str,
        source_tag: str,
        evidence_quote: str,
        evidence_map: dict[str, str] | None = None,
        source_priority: int = RULE_PRIORITY["repeated_thumb"],
        bucket_topic: str = "",
        bucket_direction: str = "",
        revoked_sigs: set[str] | None = None,
        revoked_fps: set[str] | None = None,
        now_ts: float,
    ) -> str:
        with _immediate_tx(conn) as commit:
            outcome = cls._insert_pending_proposal_in_tx(
                conn,
                sig=sig,
                rule_text=rule_text,
                target_file=target_file,
                category=category,
                source_tag=source_tag,
                evidence_quote=evidence_quote,
                evidence_map=evidence_map,
                source_priority=source_priority,
                bucket_topic=bucket_topic,
                bucket_direction=bucket_direction,
                revoked_sigs=revoked_sigs,
                revoked_fps=revoked_fps,
                now_ts=now_ts,
            )
            if outcome == "inserted":
                commit()
            return outcome

    @classmethod
    def _insert_pending_proposal(
        cls,
        conn: sqlite3.Connection,
        *,
        sig: str,
        rule_text: str,
        target_file: str,
        category: str,
        source_tag: str,
        evidence_quote: str,
        evidence_map: dict[str, str] | None = None,
        source_priority: int = RULE_PRIORITY["repeated_thumb"],
        bucket_topic: str = "",
        bucket_direction: str = "",
        revoked_sigs: set[str] | None = None,
        revoked_fps: set[str] | None = None,
        now_ts: float,
    ) -> bool:
        return (
            cls._insert_pending_proposal_status(
                conn,
                sig=sig,
                rule_text=rule_text,
                target_file=target_file,
                category=category,
                source_tag=source_tag,
                evidence_quote=evidence_quote,
                evidence_map=evidence_map,
                source_priority=source_priority,
                bucket_topic=bucket_topic,
                bucket_direction=bucket_direction,
                revoked_sigs=revoked_sigs,
                revoked_fps=revoked_fps,
                now_ts=now_ts,
            )
            == "inserted"
        )

    @staticmethod
    def _upsert_observing_rule(
        conn: sqlite3.Connection,
        *,
        sig: str,
        rule_text: str,
        target_file: str,
        source_tag: str,
        evidence_quote: str,
        evidence_map: dict[str, str] | None = None,
        source_priority: int = RULE_PRIORITY["repeated_thumb"],
        bucket_topic: str = "",
        bucket_direction: str = "",
        revoked_sigs: set[str] | None = None,
        revoked_fps: set[str] | None = None,
        now_ts: float,
    ) -> str:
        incoming_map = dict(evidence_map or {})
        with _immediate_tx(conn) as commit:
            fresh_sigs, fresh_fps = FeedbackConsolidator._fresh_revoked_tombstones(conn, revoked_sigs, revoked_fps)
            if _matches_revoked_rule(target_file, rule_text, fresh_sigs, fresh_fps):
                return ""
            existing = conn.execute(
                "SELECT * FROM feedback_learned_rules WHERE signature=?",
                (sig,),
            ).fetchone()
            if existing is not None:
                # Never mutate active, revoked, or archived rows from an observing-level signal.
                if str(existing["status"] or "") != "observing":
                    return ""
                existing_map = _parse_evidence_map(existing["evidence_seqs_json"])
                merged_map, new_hits, new_days, _ = _merge_evidence(
                    existing_map,
                    incoming_map,
                    existing_hits=_safe_int(existing["hit_count"], 1, min_val=1),
                    existing_days=_safe_int(existing["distinct_days"], 1, min_val=1),
                )
                new_prio = max(_safe_int(existing["source_priority"], RULE_PRIORITY["implicit"]), int(source_priority))
                existing_keys = set(existing.keys())
                existing_dir = str((existing["bucket_direction"] if "bucket_direction" in existing_keys else "") or "")
                cur = conn.execute(
                    """UPDATE feedback_learned_rules
                       SET hit_count=?, distinct_days=?, last_evidenced_at=?,
                           source_priority=?, evidence_seqs_json=?, bucket_topic=?,
                           bucket_direction=?, updated_at=?
                       WHERE id=? AND status='observing'""",
                    (
                        new_hits,
                        new_days,
                        now_ts,
                        new_prio,
                        _serialize_evidence_map(merged_map),
                        str(existing["bucket_topic"] or bucket_topic),
                        str(existing_dir or bucket_direction),
                        now_ts,
                        existing["id"],
                    ),
                )
                if cur.rowcount != 1:
                    return ""
                commit()
                return str(existing["id"])
            rule_id = f"rule_{uuid.uuid4().hex[:12]}"
            init_hits = max(1, len(incoming_map))
            init_days = max(1, len({d for d in incoming_map.values() if d and d != "unknown"})) if incoming_map else 1
            conn.execute(
                """INSERT INTO feedback_learned_rules(
                       id, signature, rule_text, target_file, category, status,
                       source_tag, evidence_quote, hit_count, distinct_days,
                       last_evidenced_at, user_edited, source_priority, evidence_seqs_json,
                       bucket_topic, bucket_direction, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rule_id,
                    sig,
                    rule_text,
                    target_file,
                    "observing",
                    "observing",
                    source_tag,
                    evidence_quote,
                    init_hits,
                    init_days,
                    now_ts,
                    0,
                    int(source_priority),
                    _serialize_evidence_map(incoming_map),
                    str(bucket_topic or ""),
                    str(bucket_direction or ""),
                    now_ts,
                    now_ts,
                ),
            )
            commit()
            return rule_id

    @staticmethod
    def _upsert_active_rule(
        conn: sqlite3.Connection,
        data_dir: Path,
        *,
        sig: str,
        rule_text: str,
        target_file: str,
        category: str,
        source_tag: str,
        evidence_quote: str,
        evidence_map: dict[str, str] | None = None,
        source_priority: int = RULE_PRIORITY["explicit_reason"],
        bucket_topic: str = "",
        bucket_direction: str = "",
        revoked_sigs: set[str] | None = None,
        revoked_fps: set[str] | None = None,
        now_ts: float,
    ) -> str:
        incoming_map = dict(evidence_map or {})

        # Strict acyclic lock order: `.notebooks.lock` -> `USER.md.lock` -> SQLite `BEGIN IMMEDIATE`.
        with _dual_store_locks(Path(data_dir), include_user_md=True), _immediate_tx(conn) as commit:
            fresh_sigs, fresh_fps = FeedbackConsolidator._fresh_revoked_tombstones(conn, revoked_sigs, revoked_fps)
            if _matches_revoked_rule(target_file, rule_text, fresh_sigs, fresh_fps):
                return ""
            existing = conn.execute(
                "SELECT * FROM feedback_learned_rules WHERE signature=?",
                (sig,),
            ).fetchone()
            if existing is not None:
                rid = str(existing["id"])
                existing_prio = _safe_int(existing["source_priority"], RULE_PRIORITY["implicit"])
                if (
                    existing["status"] == "revoked"
                    or int(existing["user_edited"]) == 1
                    or int(source_priority) < existing_prio
                    or _matches_revoked_rule(existing["target_file"], existing["rule_text"], fresh_sigs, fresh_fps)
                ):
                    return ""
                # Verified non-revoked inside `BEGIN IMMEDIATE`; write Markdown BEFORE committing SQLite.
                ok, demoted_ids, _md_err = _upsert_rule_in_markdown_detailed(
                    data_dir,
                    target_file=target_file,
                    rule_id=rid,
                    rule_text=rule_text,
                    source_tag=source_tag,
                )
                if not ok:
                    return ""
                existing_map = _parse_evidence_map(existing["evidence_seqs_json"])
                merged_map, new_hits, new_days, _ = _merge_evidence(
                    existing_map,
                    incoming_map,
                    existing_hits=_safe_int(existing["hit_count"], 1, min_val=1),
                    existing_days=_safe_int(existing["distinct_days"], 1, min_val=1),
                )
                existing_keys = set(existing.keys())
                existing_dir = str((existing["bucket_direction"] if "bucket_direction" in existing_keys else "") or "")
                cur = conn.execute(
                    """UPDATE feedback_learned_rules
                       SET rule_text=?, target_file=?, category=?, status='active',
                           source_tag=?, evidence_quote=?,
                           hit_count=?, distinct_days=?, source_priority=?,
                           evidence_seqs_json=?, bucket_topic=?, bucket_direction=?,
                           last_evidenced_at=?, updated_at=?
                       WHERE id=? AND status != 'revoked'""",
                    (
                        rule_text,
                        target_file,
                        category,
                        source_tag,
                        evidence_quote,
                        new_hits,
                        new_days,
                        max(existing_prio, int(source_priority)),
                        _serialize_evidence_map(merged_map),
                        str(bucket_topic or existing["bucket_topic"] or ""),
                        str(bucket_direction or existing_dir),
                        now_ts,
                        now_ts,
                        rid,
                    ),
                )
                if cur.rowcount != 1:
                    return ""
                if demoted_ids:
                    _archive_demoted_rules(conn, demoted_ids, now_ts=now_ts, commit=False)
                commit()
                return rid

            rid = f"rule_{uuid.uuid4().hex[:12]}"
            ok, demoted_ids, _md_err = _upsert_rule_in_markdown_detailed(
                data_dir,
                target_file=target_file,
                rule_id=rid,
                rule_text=rule_text,
                source_tag=source_tag,
            )
            if not ok:
                return ""
            init_hits = max(1, len(incoming_map))
            init_days = max(1, len({d for d in incoming_map.values() if d and d != "unknown"})) if incoming_map else 1
            conn.execute(
                """INSERT INTO feedback_learned_rules(
                       id, signature, rule_text, target_file, category, status,
                       source_tag, evidence_quote, hit_count, distinct_days,
                       last_evidenced_at, user_edited, source_priority, evidence_seqs_json,
                       bucket_topic, bucket_direction, created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rid,
                    sig,
                    rule_text,
                    target_file,
                    category,
                    "active",
                    source_tag,
                    evidence_quote,
                    init_hits,
                    init_days,
                    now_ts,
                    0,
                    int(source_priority),
                    _serialize_evidence_map(incoming_map),
                    str(bucket_topic or ""),
                    str(bucket_direction or ""),
                    now_ts,
                    now_ts,
                ),
            )
            if demoted_ids:
                _archive_demoted_rules(conn, demoted_ids, now_ts=now_ts, commit=False)
            commit()
            return rid


def run_idle_consolidation(
    data_dir: str | Path,
    *,
    now_ts: float | None = None,
    force: bool = False,
    oneshot_runner: Any = None,
    stop: threading.Event | None = None,
    registry: FeedbackSignalRegistry | None = None,
) -> dict[str, Any]:
    """Entry point wired into ContextService idle dispatch."""
    consolidator = FeedbackConsolidator(registry=registry)
    if not force and not consolidator.should_run(data_dir, now_ts=now_ts):
        return {"status": "skipped", "reason": "threshold_not_met"}
    return consolidator.consolidate(
        data_dir,
        now_ts=now_ts,
        force=force,
        oneshot_runner=oneshot_runner,
        stop=stop,
    )
