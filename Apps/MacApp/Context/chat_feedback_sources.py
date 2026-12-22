"""Pluggable feedback signal sources and zero-token deterministic anti-drift aggregator.

Split from `chat_feedback.py` to keep signal ingestion & deterministic guardrails cleanly
separated from Markdown/SQLite persistence (`chat_feedback_store.py`) and LLM consolidation
(`chat_feedback.py`).
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
import datetime as _dt
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import sys
import threading
from typing import Any, Protocol, runtime_checkable

_RUNTIME_DIR = str(Path(__file__).resolve().parents[1] / "Runtime")
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

from momo_choices_parser import (
    CONFIRM_PREFIX_LITERAL as _CONFIRM_PREFIX_LITERAL,
    HOST_GRANT_TOKEN_RE as _HOST_GRANT_TOKEN_RE,
    LEARNING_REACTIONS,
    NEGATIVE_LEARNING_REACTIONS,
    POSITIVE_LEARNING_REACTIONS,
    RAW_GRANT_TAG_RE as _RAW_GRANT_TAG_RE,
    SOCIAL_ONLY_REACTIONS,
    SUPPORTED_MESSAGE_REACTIONS,
    contains_action_confirm_marker as _contains_action_confirm_marker,
    is_action_confirm_card_key as _is_action_confirm_card_key,
    redact_grant_tokens as _redact_grant_tokens,
)

log = logging.getLogger("momo.chat_feedback")

# ── Constants & Hard Guardrail Budgets ─────────────────────────────────────────

HALF_LIFE_DAYS = 14.0
COLD_ARCHIVE_DAYS = 45.0
LOOKBACK_DAYS_DEFAULT = 30
IDLE_CONSOLIDATE_MIN_EVENTS = 5
IDLE_CONSOLIDATE_MAX_AGE_SECONDS = 24 * 3600
CONSOLIDATE_FAILURE_BACKOFFS = (900.0, 3600.0, 21600.0)  # 15m -> 1h -> 6h
CONSOLIDATE_DAILY_MAX_RUNS = 6
CONSOLIDATE_POISON_THRESHOLD = 3

REACTION_PROMOTE_MIN_DAYS = 2
REACTION_PROMOTE_MIN_HITS = 2
# Backwards-compatible aliases (external callers/tests).
THUMBS_UP_PROMOTE_MIN_DAYS = REACTION_PROMOTE_MIN_DAYS
THUMBS_UP_PROMOTE_MIN_HITS = REACTION_PROMOTE_MIN_HITS
CHOICE_PROCEED_PROMOTE_MIN_DAYS = 2
CHOICE_PROCEED_PROMOTE_MIN_HITS = 2
DECLINE_PATTERN_MIN_DAYS = 2
DECLINE_PATTERN_MIN_HITS = 3
EXPLICIT_REASON_MIN_CHARS = 4

LEARNINGS_HOT_MAX_CHARS = 1200
PROACTIVE_PREFERENCES_HOT_MAX_CHARS = 5000

ALLOWED_TARGET_FILES = frozenset({"PROACTIVE_PREFERENCES.md", "LEARNINGS.md", "USER.md"})
ALLOWED_CATEGORIES = frozenset({"decision", "thumb", "observing"})

_REACTION_DEFAULT_SUMMARIES = {
    "thumbs_up": "赞成助手回复",
    "heart": "喜欢助手回复",
    "spark": "助手回复有启发",
    "thumbs_down": "助手回复不太对",
}

# Signal priority pyramid: higher priority may override lower priority; never vice versa.
SIGNAL_PRIORITY = {
    "user_explicit": 100,
    "choice_decline_reason": 80,
    "choice_repeated": 60,
    "reaction_repeated": 40,
    "thumbs_up_repeated": 40,
    "implicit_engagement": 20,
}

# Rule source_priority hierarchy persisted on feedback_learned_rules.
RULE_PRIORITY = {
    "user_edited": 100,
    "explicit_reason": 80,
    "repeated_decision": 60,
    "repeated_reaction": 40,
    "repeated_thumb": 40,
    "implicit": 20,
}

_NON_WORD_NORM_RE = re.compile(r"[\s`*_~#>\-\[\]()（）【】「」『』\"'‘’“”。，、；：！？.,;:!?]+")

_THUMB_DOMAIN_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("code", ("代码", "函数", "报错", "异常", "编译", "单测", "提交", "分支", "pr", "bug", "sql", "api", "diff", "swift", "python", "kotlin")),
    ("schedule", ("日程", "日历", "会议", "例会", "改期", "排期", "会邀", "参会", "17:00", "10:00", "明天", "会前")),
    ("todo", ("待办", "提醒", "清单", "任务", "截止", "跟进", "闹钟", "备忘")),
    ("summary", ("总结", "汇总", "纪要", "周报", "复盘", "要点", "结论", "梳理", "脉络", "晨报")),
    ("recording", ("录音", "转录", "转写", "说话人", "声纹", "原音")),
    ("writing", ("起草", "邮件", "回复", "文案", "润色", "草稿", "飞书", "私聊")),
    ("research", ("调研", "对比", "方案", "架构", "分析", "评审", "评估", "排障", "根因")),
    ("travel", ("航班", "机票", "高铁", "酒店", "行程", "出行", "路线", "打车")),
    ("health", ("睡眠", "运动", "心率", "电量", "作息", "体检", "步数")),
)


# ── Shared Helpers ─────────────────────────────────────────────────────────────


def _ensure_runtime_path() -> None:
    runtime_dir = str(Path(__file__).resolve().parents[1] / "Runtime")
    if runtime_dir not in sys.path:
        sys.path.insert(0, runtime_dir)


def _safe_int(value: Any, default: int = 0, *, min_val: int | None = None, max_val: int | None = None) -> int:
    if isinstance(value, bool) or value is None:
        result = int(default)
    else:
        try:
            result = int(float(value))
        except (ValueError, TypeError, OverflowError):
            result = int(default)
    if min_val is not None:
        result = max(min_val, result)
    if max_val is not None:
        result = min(max_val, result)
    return result


def _parse_evidence_map(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if isinstance(parsed, dict):
        return {str(k): str(v) for k, v in parsed.items() if str(k).strip() and str(v).strip()}
    if isinstance(parsed, list):
        return {str(x): "unknown" for x in parsed if str(x).strip()}
    return {}


def _serialize_evidence_map(evidence_map: dict[str, str]) -> str:
    ordered = dict(sorted(evidence_map.items()))
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def _merge_evidence(
    existing_map: dict[str, str],
    incoming_map: dict[str, str],
    *,
    existing_hits: int = 0,
    existing_days: int = 0,
) -> tuple[dict[str, str], int, int, int]:
    """Deterministically merge evidence ID->day maps so hit_count and distinct_days never inflate on reruns."""
    added_count = sum(1 for k in incoming_map if k not in existing_map)
    merged = {**existing_map, **incoming_map}
    if existing_map:
        hits = len(merged)
        days = len({d for d in merged.values() if d and d != "unknown"}) or 1
    else:
        hits = (existing_hits + added_count) if existing_hits > 0 else len(merged)
        inferred_days = len({d for d in merged.values() if d and d != "unknown"})
        days = max(existing_days, inferred_days) if existing_days > 0 else max(1, inferred_days)
    return merged, max(1, hits), max(1, days), added_count


def _derive_thumb_topic(
    origin: str,
    *,
    card_topic: str = "",
    response_shape: str = "",
    assistant_excerpt: str = "",
    user_excerpt: str = "",
) -> str:
    """Assign a semantically discriminating topic bucket to thumbs-up signals so unrelated likes never collide."""
    clean_origin = _NON_WORD_NORM_RE.sub("_", str(origin or "chat").strip()).strip("_").lower() or "chat"
    clean_card = _NON_WORD_NORM_RE.sub("_", str(card_topic or "").strip()).strip("_").lower()
    if clean_card:
        return f"thumb:{clean_origin}:topic:{clean_card[:40]}"

    combined = f"{assistant_excerpt} {user_excerpt}".lower()
    domain = "general"
    for candidate_domain, keywords in _THUMB_DOMAIN_RULES:
        if any(kw in combined for kw in keywords):
            domain = candidate_domain
            break

    shape = str(response_shape or "").strip().lower()
    if shape not in ("code_block", "table", "checklist", "structured", "detailed", "concise"):
        if "```" in assistant_excerpt:
            shape = "code_block"
        elif "|" in assistant_excerpt and "---" in assistant_excerpt:
            shape = "table"
        elif re.search(r"(?:^|\s)(?:[-*+•]|\d+[.)])\s+", assistant_excerpt):
            shape = "checklist"
        elif len(assistant_excerpt.strip()) >= 220:
            shape = "detailed"
        else:
            shape = "concise"
    return f"thumb:{clean_origin}:{domain}:{shape}"


def _local_day_key(ts: float) -> str:
    try:
        return _dt.datetime.fromtimestamp(float(ts)).astimezone().strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return _dt.datetime.fromtimestamp(0, tz=_dt.timezone.utc).strftime("%Y-%m-%d")


def _open_conversation_db(data_dir: Path, *, readonly: bool = False) -> sqlite3.Connection | None:
    db_path = Path(data_dir) / "runtime" / "conversation.sqlite"
    if readonly and not db_path.is_file():
        return None
    if readonly:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    _ensure_runtime_path()
    from conversation_store import ensure_chat_feedback_schema

    ensure_chat_feedback_schema(conn, db_path=db_path)
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _time_decay(age_seconds: float, *, half_life_days: float = HALF_LIFE_DAYS) -> float:
    days = max(0.0, float(age_seconds)) / 86400.0
    return math.pow(0.5, days / max(0.1, float(half_life_days)))


def _derive_topic_from_title(title: str, origin_kind: str) -> str:
    clean = _NON_WORD_NORM_RE.sub("_", str(title or "").strip()).strip("_").lower()
    if clean:
        return f"{origin_kind}:{clean[:32]}"
    return f"{origin_kind}:general"


# ── 1. Unified Signal Bus (Protocol + Registry + 3 Built-in Sources) ───────────


@dataclass(frozen=True)
class FeedbackSignal:
    """Normalized user feedback signal emitted by any pluggable FeedbackSignalSource."""

    source: str
    signal_type: str
    disposition: str
    topic: str
    summary: str
    reason: str
    context_excerpt: str
    created_at: float
    day_key: str
    weight: float
    event_seq: int = 0
    message_id: str = ""
    card_key: str = ""
    card_kind: str = ""
    origin_kind: str = "chat"
    priority_tier: int = SIGNAL_PRIORITY["implicit_engagement"]
    undistilled: bool = False


@runtime_checkable
class FeedbackSignalSource(Protocol):
    """Pluggable signal collector feeding FeedbackAggregator and FeedbackConsolidator."""

    name: str

    def collect(
        self,
        data_dir: Path,
        *,
        since_ts: float,
        now_ts: float,
    ) -> list[FeedbackSignal]: ...


class ChatFeedbackSource:
    """Reads net-settled thumbs-up reactions and choice card decisions from conversation.sqlite."""

    name = "chat"

    def collect(
        self,
        data_dir: Path,
        *,
        since_ts: float,
        now_ts: float,
    ) -> list[FeedbackSignal]:
        conn = _open_conversation_db(Path(data_dir), readonly=True)
        if conn is None:
            return []
        try:
            with closing(conn):
                if not _table_exists(conn, "chat_feedback_events"):
                    return []
                # Align ORDER BY with chat_feedback_events_created(created_at, seq) to avoid TEMP B-TREE,
                # then sort by seq in Python for exact net-settlement ordering.
                rows = conn.execute(
                    """SELECT seq, operation_id, event_type, message_id, card_key, disposition,
                              payload_json, context_json, created_at, distilled_at
                       FROM chat_feedback_events
                       WHERE created_at >= ? AND created_at <= ?
                       ORDER BY created_at ASC, seq ASC""",
                    (float(since_ts), float(now_ts) + 60.0),
                ).fetchall()
                # Scope chat_message_reactions lookup strictly to reaction message IDs inside the
                # 30-day window (PK indexed lookup, zero unbounded scan of historical reactions — NB4).
                reaction_mids = list(
                    dict.fromkeys(
                        str(r["message_id"])
                        for r in rows
                        if r["event_type"] in ("reaction_set", "reaction_cleared") and r["message_id"]
                    )
                )
                active_reactions: dict[str, str] = {}
                if reaction_mids and _table_exists(conn, "chat_message_reactions"):
                    for start in range(0, len(reaction_mids), 450):
                        batch = reaction_mids[start : start + 450]
                        placeholders = ",".join("?" for _ in batch)
                        for r in conn.execute(
                            f"SELECT message_id, reaction FROM chat_message_reactions WHERE message_id IN ({placeholders})",
                            batch,
                        ).fetchall():
                            active_reactions[str(r["message_id"])] = str(r["reaction"])
        except Exception as exc:
            log.warning("ChatFeedbackSource failed reading events: %s", type(exc).__name__)
            return []

        rows.sort(key=lambda r: int(r["seq"]))

        # Net-settlement pass 1: group reactions by message_id so cleared thumbs-up are completely removed.
        latest_reaction_event: dict[str, sqlite3.Row] = {}
        # Group choice decisions by (message_id, card_key), folding later choice_reason_updated events.
        choice_events: dict[tuple[str, str], dict[str, Any]] = {}

        for row in rows:
            etype = row["event_type"]
            mid = str(row["message_id"])
            if etype in ("reaction_set", "reaction_cleared"):
                latest_reaction_event[mid] = row
            elif etype == "choice_decided":
                ckey = str(row["card_key"] or "")
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (ValueError, TypeError):
                    payload = {}
                try:
                    ctx = json.loads(row["context_json"] or "{}")
                except (ValueError, TypeError):
                    ctx = {}
                choice_events[(mid, ckey)] = {
                    "row": row,
                    "payload": payload if isinstance(payload, dict) else {},
                    "ctx": ctx if isinstance(ctx, dict) else {},
                    "reason": str((payload or {}).get("reason") or "").strip(),
                    "max_seq": int(row["seq"]),
                    "undistilled": row["distilled_at"] is None,
                    "created_at": float(row["created_at"]),
                }
            elif etype == "choice_reason_updated":
                ckey = str(row["card_key"] or "")
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (ValueError, TypeError):
                    payload = {}
                try:
                    ctx = json.loads(row["context_json"] or "{}")
                except (ValueError, TypeError):
                    ctx = {}
                entry = choice_events.get((mid, ckey))
                new_reason = str((payload or {}).get("reason") or "").strip()
                if entry is None:
                    choice_events[(mid, ckey)] = {
                        "row": row,
                        "payload": payload if isinstance(payload, dict) else {},
                        "ctx": ctx if isinstance(ctx, dict) else {},
                        "reason": new_reason,
                        "max_seq": int(row["seq"]),
                        "undistilled": row["distilled_at"] is None,
                        "created_at": float(row["created_at"]),
                    }
                else:
                    entry["reason"] = new_reason
                    entry["max_seq"] = max(entry["max_seq"], int(row["seq"]))
                    if row["distilled_at"] is None:
                        entry["undistilled"] = True

        signals: list[FeedbackSignal] = []

        # Collect non-action_confirm card topics per message_id so thumbs-up on card messages inherit semantic topic.
        card_topic_by_mid: dict[str, str] = {}
        for (mid, ckey), entry in choice_events.items():
            payload = entry["payload"]
            if (
                str(payload.get("card_kind") or "").strip().lower() == "action_confirm"
                or _is_action_confirm_card_key(ckey, payload.get("card_id"))
            ):
                continue
            ct = str(payload.get("card_topic") or "").strip()
            if ct and mid not in card_topic_by_mid:
                card_topic_by_mid[mid] = ct

        # Emit net-settled learning reaction signals (strictly excluding cleared and social-only `smile` reactions).
        for mid, row in latest_reaction_event.items():
            if row["event_type"] != "reaction_set":
                continue
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (ValueError, TypeError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            event_reaction = str(row["disposition"] or payload.get("reaction") or "").strip()
            if event_reaction not in LEARNING_REACTIONS:
                continue
            if active_reactions.get(mid) != event_reaction:
                continue
            try:
                ctx = json.loads(row["context_json"] or "{}")
            except (ValueError, TypeError):
                ctx = {}
            if not isinstance(ctx, dict):
                ctx = {}
            origin = str(ctx.get("origin_kind") or "chat")
            assistant_ex = _redact_grant_tokens(str(ctx.get("assistant_excerpt") or ""))[:240]
            user_ex = _redact_grant_tokens(str(ctx.get("user_prompt_excerpt") or ""))[:160]
            note = _redact_grant_tokens(str(payload.get("note") or "").strip())[:240]
            created = float(row["created_at"])
            context_excerpt = f"用户: {user_ex} | 回复: {assistant_ex}" if user_ex else assistant_ex
            thumb_card_topic = str(ctx.get("card_topic") or card_topic_by_mid.get(mid) or "").strip()
            thumb_topic = _derive_thumb_topic(
                origin,
                card_topic=thumb_card_topic,
                response_shape=str(ctx.get("response_shape") or ""),
                assistant_excerpt=assistant_ex,
                user_excerpt=user_ex,
            )
            reaction_disposition = "negative" if event_reaction in NEGATIVE_LEARNING_REACTIONS else "positive"
            signals.append(
                FeedbackSignal(
                    source=self.name,
                    signal_type=event_reaction,
                    disposition=reaction_disposition,
                    topic=thumb_topic,
                    summary=assistant_ex[:120] or _REACTION_DEFAULT_SUMMARIES.get(event_reaction, "赞成助手回复"),
                    reason=note,
                    context_excerpt=context_excerpt[:400],
                    created_at=created,
                    day_key=_local_day_key(created),
                    weight=1.0,
                    event_seq=int(row["seq"]),
                    message_id=mid,
                    origin_kind=origin,
                    priority_tier=SIGNAL_PRIORITY["reaction_repeated"],
                    undistilled=row["distilled_at"] is None,
                )
            )

        # Emit structured choice card decisions (skip host escalation action_confirm grants).
        for (mid, ckey), entry in choice_events.items():
            row = entry["row"]
            payload = entry["payload"]
            ctx = entry["ctx"]
            card_kind = str(payload.get("card_kind") or "choice").strip().lower()
            if card_kind == "action_confirm" or _is_action_confirm_card_key(ckey, payload.get("card_id")):
                continue
            # Defense-in-depth: never learn from host escalation grant cards even if legacy rows had card_kind='choice'.
            if any(
                _contains_action_confirm_marker(val)
                for val in (
                    payload.get("reply_text"),
                    payload.get("card_title"),
                    *(payload.get("selected_labels") or ()),
                    *(payload.get("unselected_labels") or ()),
                )
            ):
                continue
            raw_disp = str(row["disposition"] or "").strip().lower()
            if raw_disp == "proceed":
                sig_type = "choice_proceed"
                disp = "positive"
                priority = SIGNAL_PRIORITY["choice_repeated"]
                base_weight = 1.4
            elif raw_disp in ("decline", "defer"):
                sig_type = "choice_decline" if raw_disp == "decline" else "choice_defer"
                disp = "negative"
                has_explicit_reason = len(entry["reason"]) >= EXPLICIT_REASON_MIN_CHARS
                priority = (
                    SIGNAL_PRIORITY["choice_decline_reason"]
                    if has_explicit_reason
                    else SIGNAL_PRIORITY["choice_repeated"]
                )
                base_weight = 2.0 if has_explicit_reason else 1.2
            else:
                continue
            topic = str(payload.get("card_topic") or "").strip() or _derive_topic_from_title(
                str(payload.get("card_title") or ""),
                str(ctx.get("origin_kind") or "chat"),
            )
            labels = [str(x).strip() for x in (payload.get("selected_labels") or []) if str(x).strip()]
            title = _redact_grant_tokens(str(payload.get("card_title") or "").strip())
            summary = " · ".join(p for p in (title, ", ".join(labels)) if p)[:180] or sig_type
            assistant_ex = _redact_grant_tokens(str(ctx.get("assistant_excerpt") or ""))[:240]
            created = entry["created_at"]
            signals.append(
                FeedbackSignal(
                    source=self.name,
                    signal_type=sig_type,
                    disposition=disp,
                    topic=topic,
                    summary=summary,
                    reason=_redact_grant_tokens(entry["reason"])[:300],
                    context_excerpt=assistant_ex,
                    created_at=created,
                    day_key=_local_day_key(created),
                    weight=base_weight,
                    event_seq=entry["max_seq"],
                    message_id=mid,
                    card_key=ckey,
                    card_kind=card_kind,
                    origin_kind=str(ctx.get("origin_kind") or "chat"),
                    priority_tier=priority,
                    undistilled=entry["undistilled"],
                )
            )

        signals.sort(key=lambda s: (s.created_at, s.event_seq))
        return signals


class ReadingTodoFeedbackSource:
    """Reads explicit Today reading_feedback and authoritative terminal-state todo_feedback.

    Aligned with `interest_reading.py:build_todo_feedback_prompt_block` (PR #339):
    - Joins `today_todos` and picks at most one latest effective transition per `item_id`
      via `ROW_NUMBER() OVER (PARTITION BY f.item_id ORDER BY f.created_at DESC, f.id DESC)`.
    - Cleaning up a completed todo (`completed=1 AND dismissed=1`) or reopening a todo
      (`completed=0 AND dismissed=0`) is NEVER misclassified as a negative `todo_dismissed`.
    - `completed` is primarily for deduplication rather than category preference, so it is
      emitted as low-weight neutral context (`disposition='neutral'`, `weight=0.2`) and
      never inflates positive `todo:<category>` preference buckets.
    """

    name = "reading_todo"

    def collect(
        self,
        data_dir: Path,
        *,
        since_ts: float,
        now_ts: float,
    ) -> list[FeedbackSignal]:
        db_path = Path(data_dir) / "runtime" / "interest_reading.sqlite"
        if not db_path.is_file():
            return []
        signals: list[FeedbackSignal] = []
        try:
            with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                if _table_exists(conn, "reading_feedback"):
                    for row in conn.execute(
                        """SELECT title, topic_slug, action, created_at
                           FROM reading_feedback
                           WHERE created_at >= ? AND created_at <= ?
                           ORDER BY created_at DESC LIMIT 60""",
                        (float(since_ts), float(now_ts) + 60.0),
                    ).fetchall():
                        action = str(row["action"] or "").strip().lower()
                        if action not in ("saved", "dismissed", "opened"):
                            continue
                        created = float(row["created_at"] or 0.0)
                        topic = f"reading:{str(row['topic_slug'] or 'general').strip()[:40]}"
                        disp = "negative" if action == "dismissed" else "positive"
                        weight = 0.9 if action in ("saved", "dismissed") else 0.4
                        signals.append(
                            FeedbackSignal(
                                source=self.name,
                                signal_type=f"reading_{action}",
                                disposition=disp,
                                topic=topic,
                                summary=str(row["title"] or "")[:120],
                                reason="",
                                context_excerpt=f"今日阅读({action}): {str(row['title'] or '')[:120]}",
                                created_at=created,
                                day_key=_local_day_key(created),
                                weight=weight,
                                origin_kind="today_reading",
                                priority_tier=SIGNAL_PRIORITY["implicit_engagement"],
                            )
                        )
                if _table_exists(conn, "todo_feedback") and _table_exists(conn, "today_todos"):
                    rows = conn.execute(
                        """WITH effective AS (
                               SELECT f.id, f.item_id, f.category, f.title, f.source, f.action, f.created_at,
                                      ROW_NUMBER() OVER (
                                          PARTITION BY f.item_id ORDER BY f.created_at DESC, f.id DESC
                                      ) AS item_rank
                               FROM todo_feedback f
                               JOIN today_todos t ON t.id = f.item_id
                               WHERE f.created_at >= ? AND f.created_at <= ?
                                 AND ((t.completed = 1 AND t.dismissed = 0 AND f.action = 'completed')
                                   OR (t.dismissed = 1 AND t.completed = 0 AND f.action = 'dismissed')
                                   OR (t.completed = 0 AND t.dismissed = 0
                                       AND f.action IN ('confirmed', 'delegated', 'manual_added', 'renewed')))
                           )
                           SELECT item_id, category, title, source, action, created_at
                           FROM effective
                           WHERE item_rank = 1
                           ORDER BY created_at DESC
                           LIMIT 60""",
                        (float(since_ts), float(now_ts) + 60.0),
                    ).fetchall()
                    for row in rows:
                        action = str(row["action"] or "").strip().lower()
                        if action not in ("confirmed", "delegated", "completed", "dismissed", "manual_added", "renewed"):
                            continue
                        created = float(row["created_at"] or 0.0)
                        cat = str(row["category"] or "work").strip().lower()
                        if action == "dismissed":
                            disp = "negative"
                            topic = f"todo:{cat}"
                            weight = 0.9
                        elif action == "completed":
                            # PR #339: completion serves deduplication and must not over-weight category preference.
                            disp = "neutral"
                            topic = f"todo_completed:{cat}"
                            weight = 0.2
                        else:
                            disp = "positive"
                            topic = f"todo:{cat}"
                            weight = 0.8 if action == "delegated" else 0.5
                        signals.append(
                            FeedbackSignal(
                                source=self.name,
                                signal_type=f"todo_{action}",
                                disposition=disp,
                                topic=topic,
                                summary=str(row["title"] or "")[:120],
                                reason="",
                                context_excerpt=f"今日待办({cat}/{action}): {str(row['title'] or '')[:120]}",
                                created_at=created,
                                day_key=_local_day_key(created),
                                weight=weight,
                                origin_kind="today_todo",
                                priority_tier=SIGNAL_PRIORITY["implicit_engagement"],
                            )
                        )
        except Exception as exc:
            log.warning("ReadingTodoFeedbackSource failed reading feedback: %s", type(exc).__name__)
        return signals


class SpeakerProposalFeedbackSource:
    """Reads explicit speaker proposal accept/reject decisions from context/context.sqlite."""

    name = "speaker_proposal"

    def collect(
        self,
        data_dir: Path,
        *,
        since_ts: float,
        now_ts: float,
    ) -> list[FeedbackSignal]:
        db_path = Path(data_dir) / "context" / "context.sqlite"
        if not db_path.is_file():
            return []
        signals: list[FeedbackSignal] = []
        try:
            with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                if not _table_exists(conn, "speaker_proposals"):
                    return []
                # Split `state IN ('applied', 'rejected')` into two equality queries so each hits
                # `speaker_proposals_state_created(state, created DESC)` with zero SCAN / TEMP B-TREE.
                rows: list[sqlite3.Row] = []
                hi = float(now_ts) + 60.0
                lo = float(since_ts)
                for target_state in ("applied", "rejected"):
                    rows.extend(
                        conn.execute(
                            """SELECT state, payload, created
                               FROM speaker_proposals
                               WHERE state = ? AND created >= ? AND created <= ?
                               ORDER BY created DESC LIMIT 40""",
                            (target_state, lo, hi),
                        ).fetchall()
                    )
                rows.sort(key=lambda r: float(r["created"] or 0.0), reverse=True)
                for row in rows[:40]:
                    state = str(row["state"])
                    created = float(row["created"] or 0.0)
                    try:
                        payload = json.loads(row["payload"] or "{}")
                    except (ValueError, TypeError):
                        payload = {}
                    to_speaker = str(payload.get("to_speaker") or "").strip()
                    importance = str(payload.get("importance") or "recurring").strip()
                    signals.append(
                        FeedbackSignal(
                            source=self.name,
                            signal_type=f"speaker_{state}",
                            disposition="positive" if state == "applied" else "negative",
                            topic=f"speaker_proposal:{importance}",
                            summary=f"声纹标注提案({state}): {to_speaker}"[:120],
                            reason="",
                            context_excerpt=f"speaker_proposal:{state} ({importance})",
                            created_at=created,
                            day_key=_local_day_key(created),
                            weight=1.0,
                            origin_kind="speaker_proposal",
                            priority_tier=SIGNAL_PRIORITY["implicit_engagement"],
                        )
                    )
        except Exception as exc:
            log.warning("SpeakerProposalFeedbackSource failed reading proposals: %s", type(exc).__name__)
        return signals


class FeedbackSignalRegistry:
    """HuggingFace-style explicit registry of FeedbackSignalSource collectors."""

    def __init__(self, sources: tuple[FeedbackSignalSource, ...] = ()) -> None:
        self._lock = threading.RLock()
        self._sources: dict[str, FeedbackSignalSource] = {}
        for src in sources:
            self.register(src)

    def register(self, source: FeedbackSignalSource) -> None:
        key = str(getattr(source, "name", "") or "").strip()
        if not key:
            raise ValueError("FeedbackSignalSource must declare a non-empty name")
        with self._lock:
            self._sources[key] = source

    def unregister(self, name: str) -> None:
        with self._lock:
            self._sources.pop(str(name or "").strip(), None)

    def sources(self) -> tuple[FeedbackSignalSource, ...]:
        with self._lock:
            return tuple(self._sources.values())

    def collect_all(
        self,
        data_dir: Path,
        *,
        since_ts: float,
        now_ts: float,
    ) -> list[FeedbackSignal]:
        collected: list[FeedbackSignal] = []
        for src in self.sources():
            try:
                collected.extend(src.collect(Path(data_dir), since_ts=since_ts, now_ts=now_ts))
            except Exception as exc:
                log.warning("FeedbackSignalSource %s failed: %s", src.name, type(exc).__name__)
        collected.sort(key=lambda s: (s.created_at, s.event_seq))
        return collected


DEFAULT_SIGNAL_REGISTRY = FeedbackSignalRegistry(
    (
        ChatFeedbackSource(),
        ReadingTodoFeedbackSource(),
        SpeakerProposalFeedbackSource(),
    )
)


# ── 2. Zero-Token Deterministic Aggregator & 6 Hard Guardrails ─────────────────


@dataclass
class AggregatedBucket:
    """Deterministic time-decayed aggregation of signals sharing one direction and topic."""

    key: str
    source: str
    category: str  # "decision" | "thumb" | "auxiliary"
    direction: str  # "positive" | "negative" | "neutral"
    topic: str
    hit_count: int
    distinct_days: int
    decayed_score: float
    latest_ts: float
    priority_tier: int
    disposition: str = ""  # "proceed" | "decline" | "defer" | "thumbs_up" | "auxiliary"
    has_explicit_reason: bool = False
    explicit_reasons: list[str] = field(default_factory=list)
    samples: list[dict[str, Any]] = field(default_factory=list)
    evidence_map: dict[str, str] = field(default_factory=dict)
    evidence_seqs: list[int] = field(default_factory=list)
    promotion_eligible: bool = False
    observing_only: bool = False
    instance_decline: bool = False
    gentle_throttle: bool = False
    undistilled_hits: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "source": self.source,
            "category": self.category,
            "direction": self.direction,
            "disposition": self.disposition,
            "topic": self.topic,
            "hit_count": self.hit_count,
            "distinct_days": self.distinct_days,
            "decayed_score": round(self.decayed_score, 3),
            "latest_ts": round(self.latest_ts, 3),
            "priority_tier": self.priority_tier,
            "has_explicit_reason": self.has_explicit_reason,
            "explicit_reasons": list(self.explicit_reasons[:4]),
            "samples": list(self.samples[:4]),
            "evidence_seqs": list(self.evidence_seqs[-16:]),
            "promotion_eligible": self.promotion_eligible,
            "observing_only": self.observing_only,
            "instance_decline": self.instance_decline,
            "gentle_throttle": self.gentle_throttle,
            "undistilled_hits": self.undistilled_hits,
        }


@dataclass
class AggregationReport:
    """Deterministic zero-token aggregation output with guardrail classifications."""

    now_ts: float
    since_ts: float
    through_seq: int
    total_signals: int
    undistilled_effective_count: int
    promotion_candidates: list[AggregatedBucket]
    observing_items: list[AggregatedBucket]
    instance_declines: list[AggregatedBucket]
    repeated_decline_topics: list[AggregatedBucket]
    auxiliary_signals: list[AggregatedBucket]

    def all_buckets_by_key(self) -> dict[str, AggregatedBucket]:
        buckets: dict[str, AggregatedBucket] = {}
        for group in (
            self.promotion_candidates,
            self.observing_items,
            self.instance_declines,
            self.repeated_decline_topics,
            self.auxiliary_signals,
        ):
            for b in group:
                buckets[b.key] = b
        return buckets

    def to_digest(self, *, revoked_rules: list[dict[str, Any]] = (), active_rules: list[dict[str, Any]] = ()) -> dict[str, Any]:
        return {
            "through_seq": self.through_seq,
            "total_signals": self.total_signals,
            "undistilled_effective_count": self.undistilled_effective_count,
            "promotion_candidates": [b.to_dict() for b in self.promotion_candidates[:12]],
            "observing_items": [b.to_dict() for b in self.observing_items[:8]],
            "instance_declines": [b.to_dict() for b in self.instance_declines[:8]],
            "repeated_decline_topics": [b.to_dict() for b in self.repeated_decline_topics[:8]],
            "auxiliary_signals": [b.to_dict() for b in self.auxiliary_signals[:6]],
            "active_rules": [
                {
                    "id": r["id"],
                    "target_file": r["target_file"],
                    "rule_text": r["rule_text"],
                    "category": r["category"],
                    "hit_count": r["hit_count"],
                    "distinct_days": r["distinct_days"],
                    "user_edited": bool(r["user_edited"]),
                    "source_priority": _safe_int(r.get("source_priority"), RULE_PRIORITY["implicit"]),
                    "bucket_topic": str(r.get("bucket_topic") or ""),
                    "bucket_direction": str(r.get("bucket_direction") or ""),
                }
                for r in active_rules[:16]
            ],
            "revoked_rules": [
                {"target_file": r["target_file"], "rule_text": r["rule_text"]}
                for r in revoked_rules[:16]
            ],
            "guardrails": {
                "bucket_key_required": "Every operation MUST include the exact `bucket_key` from the digest buckets above.",
                "single_thumbs_up_policy": "Single reasonless thumbs-up stays in observing pool; NEVER promote directly.",
                "cross_day_promotion": "Require >=2 distinct calendar days and >=2-3 same-direction hits, OR explicit decline reason.",
                "instance_decline_policy": "Single reasonless decline is instance-scoped; only >=3 cross-day declines on same topic allow gentle frequency/threshold tuning (never permanent opt-out).",
                "priority_pyramid": "user_edited > explicit_reason > repeated_decision > repeated_thumb > implicit",
                "revoked_tombstone": "Never resurrect any rule listed in revoked_rules.",
                "hot_budget_chars": {"LEARNINGS.md": LEARNINGS_HOT_MAX_CHARS, "PROACTIVE_PREFERENCES.md": PROACTIVE_PREFERENCES_HOT_MAX_CHARS},
            },
        }


def _signal_evidence_id(sig: FeedbackSignal) -> str:
    if sig.event_seq > 0:
        return f"{sig.source}:{sig.event_seq}"
    raw = f"{sig.source}|{sig.signal_type}|{sig.topic}|{sig.day_key}|{round(sig.created_at, 3)}|{sig.summary[:80]}"
    return f"{sig.source}:h_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"


def _bucket_source_priority(bucket: AggregatedBucket) -> int:
    if bucket.category == "decision" and bucket.disposition == "decline" and bucket.has_explicit_reason:
        return RULE_PRIORITY["explicit_reason"]
    if bucket.category == "decision":
        return RULE_PRIORITY["repeated_decision"]
    if bucket.category == "thumb":
        return RULE_PRIORITY["repeated_reaction"]
    return RULE_PRIORITY["implicit"]


class FeedbackAggregator:
    """Zero-token deterministic aggregator enforcing the 6 anti-drift guardrails."""

    def __init__(self, *, half_life_days: float = HALF_LIFE_DAYS) -> None:
        self.half_life_days = float(half_life_days)

    def aggregate(
        self,
        signals: list[FeedbackSignal],
        *,
        now_ts: float,
        since_ts: float = 0.0,
        revoked_signatures: set[str] | frozenset[str] = frozenset(),
    ) -> AggregationReport:
        grouped: dict[tuple[str, str, str, str], list[FeedbackSignal]] = defaultdict(list)
        max_seq = 0
        undistilled_effective = 0
        for sig in signals:
            if sig.event_seq > max_seq:
                max_seq = sig.event_seq
            if sig.source == "chat" and sig.undistilled:
                undistilled_effective += 1
            if sig.source == "chat" and sig.signal_type in LEARNING_REACTIONS:
                category = "thumb"
            elif sig.source == "chat" and sig.signal_type.startswith("choice_"):
                category = "decision"
            else:
                category = "auxiliary"
            gkey = (sig.source, category, sig.disposition, sig.topic)
            grouped[gkey].append(sig)

        promotion_candidates: list[AggregatedBucket] = []
        observing_items: list[AggregatedBucket] = []
        instance_declines: list[AggregatedBucket] = []
        repeated_decline_topics: list[AggregatedBucket] = []
        auxiliary_signals: list[AggregatedBucket] = []

        for (source, category, direction, topic), items in grouped.items():
            items_sorted = sorted(items, key=lambda x: (x.created_at, x.event_seq))
            evidence_map: dict[str, str] = {}
            for x in items_sorted:
                evidence_map[_signal_evidence_id(x)] = x.day_key
            evidence_seqs = sorted({x.event_seq for x in items_sorted if x.event_seq > 0})
            distinct_days = len({x.day_key for x in items_sorted})
            hit_count = len(items_sorted)
            decayed = sum(
                x.weight * _time_decay(now_ts - x.created_at, half_life_days=self.half_life_days)
                for x in items_sorted
            )
            latest_ts = max(x.created_at for x in items_sorted)
            max_priority = max(x.priority_tier for x in items_sorted)
            explicit_reasons = list(
                dict.fromkeys(
                    x.reason.strip()
                    for x in items_sorted
                    if len(x.reason.strip()) >= EXPLICIT_REASON_MIN_CHARS
                )
            )
            undistilled_hits = sum(1 for x in items_sorted if x.undistilled)
            samples = [
                {
                    "day": x.day_key,
                    "signal_type": x.signal_type,
                    "summary": x.summary[:120],
                    **({"reason": x.reason[:180]} if x.reason else {}),
                    **({"context": x.context_excerpt[:180]} if x.context_excerpt else {}),
                }
                for x in items_sorted[-4:]
            ]

            if category == "auxiliary":
                bucket_disposition = "auxiliary"
                has_explicit = bool(explicit_reasons)
            elif category == "thumb":
                bucket_disposition = "thumbs_down" if direction == "negative" else "thumbs_up"
                has_explicit = bool(explicit_reasons)
            elif direction == "negative":
                has_decline_sig = any(x.signal_type == "choice_decline" for x in items_sorted)
                bucket_disposition = "decline" if has_decline_sig else "defer"
                has_explicit = any(
                    x.signal_type == "choice_decline" and len(x.reason.strip()) >= EXPLICIT_REASON_MIN_CHARS
                    for x in items_sorted
                )
            else:
                bucket_disposition = "proceed"
                has_explicit = bool(explicit_reasons)

            bucket = AggregatedBucket(
                key=f"{source}:{category}:{direction}:{topic}",
                source=source,
                category=category,
                direction=direction,
                topic=topic,
                hit_count=hit_count,
                distinct_days=distinct_days,
                decayed_score=decayed,
                latest_ts=latest_ts,
                priority_tier=max_priority,
                disposition=bucket_disposition,
                has_explicit_reason=has_explicit,
                explicit_reasons=explicit_reasons,
                samples=samples,
                evidence_map=evidence_map,
                evidence_seqs=evidence_seqs,
                undistilled_hits=undistilled_hits,
            )

            if category == "auxiliary":
                if direction == "neutral":
                    bucket.observing_only = True
                    auxiliary_signals.append(bucket)
                elif distinct_days >= 2 and hit_count >= 3:
                    bucket.promotion_eligible = True
                    auxiliary_signals.append(bucket)
                else:
                    bucket.observing_only = True
                    auxiliary_signals.append(bucket)
                continue

            if category == "thumb":
                # Guardrail 2: single reasonless thumbs-up stays in observing pool; NEVER direct promotion.
                if (distinct_days >= REACTION_PROMOTE_MIN_DAYS and hit_count >= REACTION_PROMOTE_MIN_HITS) or bool(explicit_reasons):
                    bucket.promotion_eligible = True
                    promotion_candidates.append(bucket)
                else:
                    bucket.observing_only = True
                    observing_items.append(bucket)
                continue

            # category == "decision"
            if direction == "negative":
                if explicit_reasons:
                    bucket.promotion_eligible = True
                    promotion_candidates.append(bucket)
                elif distinct_days >= DECLINE_PATTERN_MIN_DAYS and hit_count >= DECLINE_PATTERN_MIN_HITS:
                    bucket.promotion_eligible = True
                    bucket.gentle_throttle = True
                    repeated_decline_topics.append(bucket)
                    promotion_candidates.append(bucket)
                else:
                    # Guardrail 3: single (or <3 cross-day) reasonless decline is instance-scoped.
                    bucket.instance_decline = True
                    instance_declines.append(bucket)
            else:
                if distinct_days >= CHOICE_PROCEED_PROMOTE_MIN_DAYS and hit_count >= CHOICE_PROCEED_PROMOTE_MIN_HITS:
                    bucket.promotion_eligible = True
                    promotion_candidates.append(bucket)
                else:
                    bucket.observing_only = True
                    observing_items.append(bucket)

        sort_key = lambda b: (-b.priority_tier, -b.decayed_score, -b.latest_ts)
        promotion_candidates.sort(key=sort_key)
        observing_items.sort(key=sort_key)
        instance_declines.sort(key=sort_key)
        repeated_decline_topics.sort(key=sort_key)
        auxiliary_signals.sort(key=sort_key)

        return AggregationReport(
            now_ts=now_ts,
            since_ts=since_ts,
            through_seq=max_seq,
            total_signals=len(signals),
            undistilled_effective_count=undistilled_effective,
            promotion_candidates=promotion_candidates,
            observing_items=observing_items,
            instance_declines=instance_declines,
            repeated_decline_topics=repeated_decline_topics,
            auxiliary_signals=auxiliary_signals,
        )
