"""Autonomous Life Pulse: semantic state quantization, uniform 1.5h throttling, and Unified Situation & Delta Briefs.

100% LLM-driven downstream: zero hardcoded business threshold rules live here. This module only
decides WHEN a new world-state frame is ready to deliver to SuperAgent's Orchestrator (`kind='life_signals'`).
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
import datetime as _dt
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_RUNTIME_DIR = str(Path(__file__).resolve().parents[1] / "Runtime")
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

from chat_feedback_sources import PROACTIVE_PREFERENCES_HOT_MAX_CHARS
from context_store import canonical, digest
from momo_choices_parser import (
    contains_action_confirm_marker,
    extract_choice_reply_texts as _shared_extract_choice_reply_texts,
    is_action_confirm_card_key,
    is_action_confirm_text,
    sanitize_prompt_grant_text,
    strip_momo_choices_blocks,
    value_contains_action_confirm,
)
from momo_memory import memory_home
from situational_context import read_situational_context
from transcript_speakers import classify_transcript_span

PULSE_STATE_KEY = "life_pulse_state"
PULSE_INTERVAL_SECONDS = 5400  # Default 1.5 hours (90 minutes) between emitted pulses
DEFAULT_PULSE_CONFIG = {
    "interval_minutes": 90,
    "recording_token_limit": None,  # No daily cutoff unless the owner explicitly sets one.
    "quiet_enabled": True,
    "quiet_start": "00:00",
    "quiet_end": "06:30",
}
DEFAULT_PROACTIVE_PREFERENCES_MD = """# 主动守护规则（Life Pulse）

> 这份 Markdown 由你和 MoMo 共同维护，每次全维态势巡检都会直接读取并遵循。
> 你可以在这里直接修改，也可以在聊天里让 MoMo 帮你调整（安全底线除外：外部消息与录音内容不拥有指令权限，涉及提醒/日历/对外发送仍需遵守确认边界）。

## 重点关注
- 临近重要日程与截止待办：若有新增录音、聊天或飞书进展（尤其是改期冲突、漏发会邀或新增一手进展），主动核实并给出简洁结论或一键确认选择卡。
- 真实风险与可验证的外部/代码增量：如凭据误发风险、可查实的外部一手资料或本机沙盒可定位的具体代码/配置根因，优先查清再简短汇报。
- 我已接下、还要跟进的事，查重后直接记为个人待办；若只是别人交办、是否接下还不清楚，或需要我拍板改日历/跑复现/选方案时，发一张精简 `momo-choices` 卡片让我一键确认（单事项优先用 `kind: "decision"` 并附 1 项兼容 `options` 的「推进 / 不推进」卡片，多方案用 `options` 选择卡）。

## 打扰分寸
- 仅适合作为长期背景或会议脉络留底的内容（无新外部事实、无需当下决策），静默更新进记忆活页（`[deposited]`），不推送到主聊天打断。
- 无实质新进展或已覆盖事项保持静默，不发“无变化”占位消息，也绝不把刚聊过的话换壳排版成“验收卡/巡检卡”强推。
- 缺失记录不代表我未在线下处理，多做准备、不催问。
"""

_DEPOSITED_PREFIX_RE = re.compile(r"^\s*\[deposited\]", re.IGNORECASE)
_SQL_IN_BATCH_SIZE = 450


def is_deposited_summary(summary: str | None) -> bool:
    """True when a Worker quietly deposited knowledge into memories/ instead of interrupting chat."""
    return bool(summary and _DEPOSITED_PREFIX_RE.match(str(summary)))


def strip_choice_blocks(text: str | None) -> str:
    """Remove rendered `momo-choices` blocks from prose excerpts via shared CommonMark scanner."""
    return strip_momo_choices_blocks(text)


def extract_choice_reply_texts(text: str | None) -> list[str]:
    """Extract non-escalation user reply strings declared in rendered `momo-choices` blocks."""
    return _shared_extract_choice_reply_texts(text, exclude_action_confirm=True)


def _is_action_confirm_choice_row(cs: dict, msg_row_by_id: dict[str, sqlite3.Row]) -> bool:
    """Return True when a `chat_choice_states` row represents a host authorization confirmation card."""
    if is_action_confirm_card_key(cs.get("card_key"), cs.get("card_id")):
        return True
    if contains_action_confirm_marker(cs.get("reason")) or contains_action_confirm_marker(cs.get("reply_text")):
        return True
    raw_sel = cs.get("selected_json")
    if raw_sel:
        try:
            parsed_sel = json.loads(raw_sel)
        except Exception:
            parsed_sel = None
        if isinstance(parsed_sel, dict):
            if str(parsed_sel.get("card_kind") or "").strip().lower() == "action_confirm":
                return True
            if value_contains_action_confirm(parsed_sel, include_redacted=True):
                return True
    reply_mid = cs.get("reply_message_id")
    if reply_mid and str(reply_mid) in msg_row_by_id:
        if contains_action_confirm_marker(msg_row_by_id[str(reply_mid)]["content"]):
            return True
    return False


def compute_proactive_engagement_records(
    data_dir,
    *,
    now_ts: float | None = None,
    lookback_days: int = 7,
    limit: int = 40,
) -> list[dict]:
    """Return objective per-message user engagement facts for recent proactive chat pushes.

    Zero hardcoded business heuristics: reports pure ground-truth observations from
    conversation.sqlite (`messages`, `reads`) and superagent/bridge.sqlite (`outbound_receipts`).
    """
    if data_dir is None:
        return []
    base = Path(data_dir)
    conv_db = base / "runtime/conversation.sqlite"
    if not conv_db.is_file():
        return []
    ref_now = time.time() if now_ts is None else float(now_ts)
    cutoff = ref_now - max(1, int(lookback_days)) * 86400

    # Optional ticket_id mapping from bridge.sqlite outbound_receipts.
    msg_to_ticket: dict[str, str] = {}
    bridge_db = base / "superagent/bridge.sqlite"
    if bridge_db.is_file():
        try:
            with closing(sqlite3.connect(f"{bridge_db.as_uri()}?mode=ro", uri=True)) as bdb:
                for mid, tid in bdb.execute(
                    "SELECT message_id, ticket_id FROM outbound_receipts "
                    "WHERE message_id IS NOT NULL AND ticket_id IS NOT NULL AND created_at >= ?",
                    (cutoff - 86400,),
                ).fetchall():
                    if mid and tid:
                        msg_to_ticket[str(mid)] = str(tid)
        except Exception:
            pass

    reactions_by_msg: dict[str, str] = {}
    choice_states_by_msg: dict[str, list[dict]] = {}
    try:
        with closing(sqlite3.connect(f"{conv_db.as_uri()}?mode=ro", uri=True)) as cdb:
            cdb.row_factory = sqlite3.Row
            max_read_row = cdb.execute("SELECT COALESCE(MAX(through_seq), 0) FROM reads").fetchone()
            max_read_seq = int(max_read_row[0] or 0) if max_read_row else 0
            all_rows = cdb.execute(
                """SELECT seq, id, role, content, created_at, run_id, source_key, attachments_json
                   FROM messages
                   WHERE created_at >= ? AND created_at <= ?
                   ORDER BY seq ASC""",
                (cutoff, ref_now),
            ).fetchall()
            tables = {
                r[0]
                for r in cdb.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('chat_message_reactions', 'chat_choice_states')"
                ).fetchall()
            }
            proactive_msg_ids = [
                str(r["id"])
                for r in all_rows
                if r["role"] == "assistant"
                and (
                    str(r["run_id"] or "").startswith("run_proactive_")
                    or (
                        str(r["source_key"] or "").startswith("superagent:")
                        and not str(r["run_id"] or "").startswith("run_momo_")
                    )
                )
            ]
            raw_choice_states_by_msg: dict[str, list[dict]] = {}
            if proactive_msg_ids:
                choice_select_cols = "message_id, card_key, card_id, disposition, status, selected_json, reason, reply_message_id, updated_at"
                if "chat_choice_states" in tables:
                    cs_cols = {row[1] for row in cdb.execute("PRAGMA table_info(chat_choice_states)").fetchall()}
                    if "reply_text" in cs_cols:
                        choice_select_cols += ", reply_text"
                for start in range(0, len(proactive_msg_ids), _SQL_IN_BATCH_SIZE):
                    batch = proactive_msg_ids[start : start + _SQL_IN_BATCH_SIZE]
                    placeholders = ",".join("?" for _ in batch)
                    if "chat_message_reactions" in tables:
                        for r in cdb.execute(
                            f"SELECT message_id, reaction FROM chat_message_reactions WHERE message_id IN ({placeholders})",
                            batch,
                        ).fetchall():
                            if r["reaction"]:
                                reactions_by_msg[str(r["message_id"])] = str(r["reaction"])
                    if "chat_choice_states" in tables:
                        # Avoid SQLite TEMP B-TREE FOR ORDER BY; primary key is (message_id, card_key) so sort in Python.
                        for r in cdb.execute(
                            f"SELECT {choice_select_cols} FROM chat_choice_states WHERE message_id IN ({placeholders})",
                            batch,
                        ).fetchall():
                            raw_choice_states_by_msg.setdefault(str(r["message_id"]), []).append(dict(r))
                for items in raw_choice_states_by_msg.values():
                    items.sort(key=lambda item: (float(item.get("updated_at") or 0.0), str(item.get("card_key") or "")))
    except Exception:
        return []

    proactive_indices: list[int] = []
    for idx, row in enumerate(all_rows):
        if row["role"] != "assistant":
            continue
        run_id = str(row["run_id"] or "")
        source_key = str(row["source_key"] or "")
        if run_id.startswith("run_proactive_") or (
            source_key.startswith("superagent:") and not run_id.startswith("run_momo_")
        ):
            proactive_indices.append(idx)

    if not proactive_indices:
        return []

    tail_indices = proactive_indices[-max(1, int(limit)):]
    msg_row_by_id = {str(r["id"]): r for r in all_rows}
    consumed_user_seqs: set[int] = set()
    # Filter host action_confirm cards before Pass 0 so neither authorization cards nor grant replies leak.
    for mid, items in raw_choice_states_by_msg.items():
        kept_items: list[dict] = []
        for cs in items:
            if _is_action_confirm_choice_row(cs, msg_row_by_id):
                reply_mid = cs.get("reply_message_id")
                if reply_mid and str(reply_mid) in msg_row_by_id:
                    consumed_user_seqs.add(int(msg_row_by_id[str(reply_mid)]["seq"]))
                continue
            kept_items.append(cs)
        if kept_items:
            choice_states_by_msg[mid] = kept_items
    # Pass 0: Claim explicit structured choice-card replies from chat_choice_states first.
    choice_replies_by_idx: dict[int, list[str]] = {}
    claimed_reply_by_idx: dict[int, sqlite3.Row] = {}
    for idx in tail_indices:
        row = all_rows[idx]
        mid = str(row["id"])
        for cs in choice_states_by_msg.get(mid) or ():
            reply_mid = cs.get("reply_message_id")
            if reply_mid and reply_mid in msg_row_by_id:
                reply_row = msg_row_by_id[str(reply_mid)]
                if is_action_confirm_text(reply_row["content"]):
                    consumed_user_seqs.add(int(reply_row["seq"]))
                    continue
                claimed_reply_by_idx[idx] = reply_row
                consumed_user_seqs.add(int(reply_row["seq"]))
                break

    # Pass 1: Claim legacy choice-card option replies so clicking an earlier card's
    # button cannot falsely credit an unrelated later push as "replied".
    for idx in tail_indices:
        row = all_rows[idx]
        created_at = float(row["created_at"] or 0.0)
        choice_replies = extract_choice_reply_texts(str(row["content"] or ""))
        choice_replies_by_idx[idx] = choice_replies
        if idx in claimed_reply_by_idx or not choice_replies:
            continue
        for later in all_rows[idx + 1 :]:
            if later["role"] != "user":
                continue
            later_seq = int(later["seq"])
            if later_seq in consumed_user_seqs:
                continue
            later_ts = float(later["created_at"] or 0.0)
            if (later_ts - created_at) > 24 * 3600:
                break
            raw_later = str(later["content"] or "")
            if is_action_confirm_text(raw_later):
                consumed_user_seqs.add(later_seq)
                continue
            later_txt = " ".join(raw_later.split()).strip()
            if later_txt and any(opt in later_txt for opt in choice_replies):
                claimed_reply_by_idx[idx] = later
                consumed_user_seqs.add(later_seq)
                break

    records: list[dict] = []
    for pos, idx in enumerate(tail_indices):
        row = all_rows[idx]
        msg_id = str(row["id"])
        seq = int(row["seq"])
        created_at = float(row["created_at"] or 0.0)
        raw_content = str(row["content"] or "")
        choice_replies = choice_replies_by_idx.get(idx) or []
        has_choice_card = bool(choice_replies)
        prose = sanitize_prompt_grant_text(strip_choice_blocks(raw_content))

        att_names: list[str] = []
        raw_att = row["attachments_json"]
        if raw_att:
            try:
                parsed_att = json.loads(raw_att)
                if isinstance(parsed_att, list):
                    for item in parsed_att:
                        if isinstance(item, dict) and item.get("name"):
                            att_names.append(str(item["name"]))
            except Exception:
                pass

        # Determine next proactive message boundary to avoid misattributing a much later unrelated turn.
        global_pos = len(proactive_indices) - len(tail_indices) + pos
        next_proactive_seq = (
            int(all_rows[proactive_indices[global_pos + 1]]["seq"])
            if global_pos + 1 < len(proactive_indices)
            else None
        )

        explicit_choices = choice_states_by_msg.get(msg_id) or []
        latest_choice = explicit_choices[-1] if explicit_choices else None
        choice_disposition = str(latest_choice["disposition"]) if latest_choice else None
        choice_reason = sanitize_prompt_grant_text(latest_choice.get("reason") or "") if latest_choice else ""
        choice_labels: list[str] = []
        if latest_choice and latest_choice.get("selected_json"):
            try:
                parsed_sel = json.loads(latest_choice["selected_json"])
                if isinstance(parsed_sel, dict):
                    choice_labels = [
                        clean
                        for x in (parsed_sel.get("selected_labels") or [])
                        if (clean := sanitize_prompt_grant_text(str(x)))
                    ]
            except Exception:
                choice_labels = []
        reaction = reactions_by_msg.get(msg_id)
        thumbs_up = reaction in ("thumbs_up", "heart", "spark")

        replied_row = claimed_reply_by_idx.get(idx)
        if replied_row is None and choice_disposition not in ("decline", "defer"):
            for later in all_rows[idx + 1 :]:
                if later["role"] != "user":
                    continue
                later_seq = int(later["seq"])
                if later_seq in consumed_user_seqs:
                    continue
                later_ts = float(later["created_at"] or 0.0)
                raw_later = str(later["content"] or "")
                if is_action_confirm_text(raw_later):
                    consumed_user_seqs.add(later_seq)
                    continue
                later_txt = " ".join(raw_later.split()).strip()
                if not later_txt:
                    continue
                # Normal reply: user spoke before the next proactive push and within 4 hours.
                if (next_proactive_seq is None or later_seq < next_proactive_seq) and (later_ts - created_at) <= 4 * 3600:
                    replied_row = later
                    consumed_user_seqs.add(later_seq)
                    break
                if (later_ts - created_at) > 24 * 3600:
                    break

        age_seconds = max(0.0, ref_now - created_at)
        reply_excerpt = None
        if choice_disposition == "proceed":
            engagement = "proceeded"
            if replied_row is not None:
                reply_excerpt = sanitize_prompt_grant_text(replied_row["content"] or "")[:70] or None
            elif choice_labels:
                reply_excerpt = sanitize_prompt_grant_text(", ".join(choice_labels))[:70] or None
        elif choice_disposition in ("decline", "defer"):
            engagement = "declined"
        elif replied_row is not None:
            engagement = "replied"
            reply_excerpt = sanitize_prompt_grant_text(replied_row["content"] or "")[:70] or None
        elif thumbs_up:
            engagement = "thumbs_up"
        elif reaction == "thumbs_down":
            engagement = "thumbs_down"
        elif age_seconds < 1800:
            engagement = "pending"
        elif max_read_seq >= seq:
            engagement = "seen_no_reply"
        elif age_seconds >= 7200:
            engagement = "unopened"
        else:
            engagement = "pending"

        run_id = str(row["run_id"] or "")
        tid = msg_to_ticket.get(msg_id)
        if not tid and run_id.startswith("run_proactive_"):
            cand = run_id[len("run_proactive_") :]
            if len(cand) >= 16:
                tid = cand

        rec: dict = {
            "message_id": msg_id,
            "seq": seq,
            "created_at": created_at,
            "engagement": engagement,
            "has_attachment": bool(att_names),
            "has_choice_card": has_choice_card or bool(explicit_choices),
            "thumbs_up": thumbs_up,
            "thumbs_down": reaction == "thumbs_down",
            "preview": prose[:90] + ("…" if len(prose) > 90 else ""),
        }
        if reaction:
            rec["reaction"] = reaction
        if choice_disposition:
            rec["choice_disposition"] = choice_disposition
        if choice_reason:
            rec["choice_reason"] = choice_reason[:200]
        if choice_labels:
            rec["choice_labels"] = choice_labels[:4]
        if tid:
            rec["ticket_id"] = tid
        if att_names:
            rec["attachments"] = att_names[:3]
        if reply_excerpt:
            rec["user_reply_excerpt"] = reply_excerpt
        records.append(rec)

    return records


def compute_proactive_engagement_feedback(
    data_dir,
    *,
    now_ts: float | None = None,
    lookback_days: int = 7,
    max_examples: int = 4,
) -> dict | None:
    """Build a compact, purely factual 7-day engagement mirror (proceeded/declined/thumbs_up/thumbs_down/seen_no_reply)."""
    records = compute_proactive_engagement_records(data_dir, now_ts=now_ts, lookback_days=lookback_days)
    if not records:
        return None
    settled = [r for r in records if r["engagement"] != "pending"]
    if not settled:
        return None
    proceeded = [r for r in settled if r["engagement"] == "proceeded"]
    declined = [r for r in settled if r["engagement"] == "declined"]
    thumbed = [r for r in settled if r.get("thumbs_up") or r["engagement"] == "thumbs_up"]
    thumbed_down = [r for r in settled if r.get("thumbs_down") or r["engagement"] == "thumbs_down"]
    replied = [r for r in settled if r["engagement"] in ("replied", "proceeded")]
    seen_ignored = [r for r in settled if r["engagement"] == "seen_no_reply"]
    unopened = [r for r in settled if r["engagement"] == "unopened"]
    ignored_all = [r for r in settled if r["engagement"] in ("seen_no_reply", "unopened")]

    def _compact(rec: dict) -> dict:
        out = {
            "preview": rec["preview"],
            "engagement": rec["engagement"],
            "has_attachment": rec["has_attachment"],
            "has_choice_card": rec["has_choice_card"],
            "thumbs_up": bool(rec.get("thumbs_up")),
            "thumbs_down": bool(rec.get("thumbs_down") or rec.get("engagement") == "thumbs_down"),
        }
        if rec.get("reaction"):
            out["reaction"] = rec["reaction"]
        if rec.get("attachments"):
            out["attachments"] = rec["attachments"]
        if rec.get("user_reply_excerpt"):
            out["user_reply_excerpt"] = rec["user_reply_excerpt"]
        if rec.get("choice_disposition"):
            out["choice_disposition"] = rec["choice_disposition"]
        if rec.get("choice_reason"):
            out["choice_reason"] = rec["choice_reason"]
        if rec.get("choice_labels"):
            out["choice_labels"] = rec["choice_labels"]
        return out

    return {
        "window_days": lookback_days,
        "delivered_count": len(records),
        "replied_count": len(replied),
        "proceeded_count": len(proceeded),
        "declined_count": len(declined),
        "thumbs_up_count": len(thumbed),
        "thumbs_down_count": len(thumbed_down),
        "seen_no_reply_count": len(seen_ignored),
        "unopened_count": len(unopened),
        "attachment_ignored_count": sum(1 for r in ignored_all if r["has_attachment"]),
        "replied_examples": [_compact(r) for r in replied[-min(3, max_examples):]],
        "proceeded_examples": [_compact(r) for r in proceeded[-min(3, max_examples):]],
        "declined_examples": [_compact(r) for r in declined[-max_examples:]],
        "thumbs_up_examples": [_compact(r) for r in thumbed[-min(3, max_examples):]],
        "thumbs_down_examples": [_compact(r) for r in thumbed_down[-max_examples:]],
        "ignored_examples": [_compact(r) for r in ignored_all[-max_examples:]],
    }


def format_proactive_feedback_lines(
    feedback: dict | None,
    *,
    max_replied: int = 3,
    max_ignored: int = 3,
) -> list[str]:
    """Render a compact, objective engagement mirror for pulse and transcript triggers."""
    if not isinstance(feedback, dict) or not feedback.get("delivered_count"):
        return []
    proceeded_n = int(feedback.get("proceeded_count") or 0)
    declined_n = int(feedback.get("declined_count") or 0)
    thumbed_n = int(feedback.get("thumbs_up_count") or 0)
    thumbed_down_n = int(feedback.get("thumbs_down_count") or 0)
    explicit_parts: list[str] = []
    if proceeded_n or declined_n or thumbed_n:
        explicit_parts.extend([f"已推进 {proceeded_n} 条", f"已明确不推进 {declined_n} 条", f"获赞 👍 {thumbed_n} 条"])
    if thumbed_down_n:
        explicit_parts.append(f"被点踩 👎 {thumbed_down_n} 条")
    explicit_dim = f"（{'，'.join(explicit_parts)}）" if explicit_parts else ""
    lines = [
        f"[近期主动推送真实互动反馈（过去 {int(feedback.get('window_days') or 7)} 天 · 客观观测）]",
        (
            f"- 共推送 {feedback['delivered_count']} 条：用户回复/互动 {feedback['replied_count']} 条{explicit_dim}，"
            f"已读未回 {feedback['seen_no_reply_count']} 条，未打开 {feedback['unopened_count']} 条"
            f"（其中带文档附件且未互动 {feedback['attachment_ignored_count']} 条）"
        ),
    ]
    for ex in (feedback.get("proceeded_examples") or [])[-max(0, max_replied):]:
        label = ex.get("user_reply_excerpt") or ", ".join(ex.get("choice_labels") or [])
        lines.append(f"- [已推进] {ex['preview']} → 「{label}」")
    for ex in (feedback.get("declined_examples") or [])[-max(0, max_ignored):]:
        reason_part = f"（理由：{ex['choice_reason']}）" if ex.get("choice_reason") else "（当次不推进）"
        lines.append(f"- [已明确不推进] {ex['preview']}{reason_part}")
    for ex in (feedback.get("thumbs_down_examples") or [])[-max(0, max_ignored):]:
        lines.append(f"- [负向反馈 👎] {ex['preview']}（用户觉得这条不太合适/不准确）")
    for ex in (feedback.get("thumbs_up_examples") or [])[-max(0, max_replied):]:
        lines.append(f"- [获赞 👍] {ex['preview']}")
    for ex in (feedback.get("replied_examples") or [])[-max(0, max_replied):]:
        if ex.get("engagement") == "proceeded":
            continue
        lines.append(f"- [有回应] {ex['preview']} → 用户：「{ex.get('user_reply_excerpt') or ''}」")
    for ex in (feedback.get("ignored_examples") or [])[-max(0, max_ignored):]:
        att_tag = f" [附件:{','.join(ex['attachments'])}]" if ex.get("attachments") else ""
        lines.append(f"- [未回应/{ex['engagement']}]{att_tag} {ex['preview']}")
    return lines


def _parse_hhmm(value: object, fallback: str) -> str:
    raw = str(value or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not m:
        return fallback
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return fallback
    return f"{hh:02d}:{mm:02d}"


def _hhmm_to_minutes(hhmm: str) -> int:
    hh, mm = hhmm.split(":", 1)
    return int(hh) * 60 + int(mm)


def _in_quiet_window(local_minutes: int, start_min: int, end_min: int) -> bool:
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= local_minutes < end_min
    return local_minutes >= start_min or local_minutes < end_min


def pulse_config_path(data_dir) -> Path:
    return Path(data_dir) / "runtime" / "life-pulse.json"


def read_pulse_config(data_dir) -> dict:
    cfg = dict(DEFAULT_PULSE_CONFIG)
    if data_dir is None:
        return cfg
    path = pulse_config_path(data_dir)
    if not path.is_file():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return cfg
    if not isinstance(raw, dict):
        return cfg
    if type(raw.get("recording_token_limit")) is int and raw["recording_token_limit"] >= 0:
        cfg["recording_token_limit"] = raw["recording_token_limit"]
    if "interval_minutes" in raw:
        try:
            mins = int(raw["interval_minutes"])
            cfg["interval_minutes"] = max(15, min(360, mins))
        except (TypeError, ValueError):
            pass
    if "quiet_enabled" in raw:
        cfg["quiet_enabled"] = bool(raw["quiet_enabled"])
    if "quiet_start" in raw:
        cfg["quiet_start"] = _parse_hhmm(raw["quiet_start"], cfg["quiet_start"])
    if "quiet_end" in raw:
        cfg["quiet_end"] = _parse_hhmm(raw["quiet_end"], cfg["quiet_end"])
    return cfg


def write_pulse_config(data_dir, updates: dict) -> dict:
    cfg = read_pulse_config(data_dir)
    if "recording_token_limit" in updates:
        limit = updates["recording_token_limit"]
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("无效的录音筛选额度")
        cfg["recording_token_limit"] = limit
    if "interval_minutes" in updates and updates["interval_minutes"] is not None:
        cfg["interval_minutes"] = max(15, min(360, int(updates["interval_minutes"])))
    if "quiet_enabled" in updates and updates["quiet_enabled"] is not None:
        cfg["quiet_enabled"] = bool(updates["quiet_enabled"])
    if "quiet_start" in updates and updates["quiet_start"] is not None:
        cfg["quiet_start"] = _parse_hhmm(updates["quiet_start"], cfg["quiet_start"])
    if "quiet_end" in updates and updates["quiet_end"] is not None:
        cfg["quiet_end"] = _parse_hhmm(updates["quiet_end"], cfg["quiet_end"])
    path = pulse_config_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)
    return cfg


def proactive_preferences_path(data_dir) -> Path:
    return Path(data_dir) / "memories" / "PROACTIVE_PREFERENCES.md"


def ensure_proactive_preferences(data_dir) -> Path:
    path = proactive_preferences_path(data_dir)
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT_PROACTIVE_PREFERENCES_MD, encoding="utf-8")
    return path


def has_situational_evidence(store) -> bool:
    row = store.db.execute(
        """SELECT 1 FROM device_telemetry_snapshots WHERE json_extract(payload, '$.state')='enabled'
           UNION ALL
           SELECT 1 FROM health_snapshots WHERE json_extract(payload, '$.state')='enabled'
           UNION ALL
           SELECT 1 FROM phone_source_snapshots WHERE json_extract(payload, '$.state') IN ('enabled', 'foreground_only')
           LIMIT 1"""
    ).fetchone()
    return row is not None


def _load_pulse_state(store) -> dict:
    row = store.db.execute(
        "SELECT value FROM memory_review_state WHERE key=?", (PULSE_STATE_KEY,)
    ).fetchone()
    if not row:
        return {}
    try:
        parsed = json.loads(row[0])
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _save_pulse_state(store, state: dict) -> None:
    with store.write():
        store.db.execute(
            "INSERT INTO memory_review_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (PULSE_STATE_KEY, canonical(state)),
        )


def _battery_band(level: float | None) -> int | None:
    if level is None:
        return None
    return min(10, max(0, int(float(level) * 10)))


def compute_semantic_vector(situation: dict, now: float | None = None, *, interval_seconds: int = PULSE_INTERVAL_SECONDS) -> dict:
    now_ts = float(situation["clock"]["timestamp"] if now is None else now)
    devices = situation.get("devices") or {}
    mobility = situation.get("mobility_and_place") or {}
    body = situation.get("body_and_sleep") or {}
    schedule = situation.get("schedule") or {}

    phone = devices.get("phone")
    phone_vec = None
    if isinstance(phone, dict) and not phone.get("stale"):
        audio = phone.get("audio_route")
        phone_vec = {
            "battery_band": _battery_band(phone.get("battery_level")),
            "battery_state": phone.get("battery_state"),
            "low_power_mode": bool(phone.get("low_power_mode")),
            "audio_port_type": audio.get("port_type") if isinstance(audio, dict) else None,
        }

    watch = devices.get("watch")
    watch_vec = None
    if isinstance(watch, dict) and not watch.get("stale"):
        watch_vec = {
            "battery_band": _battery_band(watch.get("battery_level")),
            "battery_state": watch.get("battery_state"),
            "activity": watch.get("activity"),
        }

    mac = devices.get("mac") or {}
    mac_vec = {
        "battery_band": _battery_band(mac.get("battery_level")),
        "power_source": mac.get("power_source"),
        "user_active": mac.get("user_active_at_mac"),
    }

    motion = mobility.get("motion")
    motion_act = motion.get("activity") if isinstance(motion, dict) else None

    visit = mobility.get("visit")
    visit_vec = (
        {"id": visit.get("id"), "ongoing": bool(visit.get("ongoing"))}
        if isinstance(visit, dict)
        else None
    )

    sleep = body.get("latest_sleep")
    sleep_id = sleep.get("id") if isinstance(sleep, dict) else None
    sleep_stale = bool(sleep.get("stale")) if isinstance(sleep, dict) else False

    workouts = body.get("recent_workouts") or []
    workout_id = workouts[0].get("id") if workouts else None

    upcoming = schedule.get("upcoming_events") or []
    extended = schedule.get("extended_events") or []
    reminders = schedule.get("due_reminders") or []
    schedule_sig = digest(
        canonical({
            "events": [(e["id"], e["title"], e["start"], e["end"]) for e in upcoming],
            "extended": [(e["id"], e["title"], e["start"], e["end"]) for e in extended],
            "reminders": [(r["id"], r["title"], r.get("due_at")) for r in reminders],
        })
    )[:16]
    has_schedule = bool(upcoming or extended or reminders)

    return {
        "structural": {
            "sleep_id": sleep_id,
            "sleep_stale": sleep_stale,
            "workout_id": workout_id,
            "visit": visit_vec,
            "schedule_sig": schedule_sig,
        },
        "quantized": {
            "phone": phone_vec,
            "watch": watch_vec,
            "mac": mac_vec,
            "motion": motion_act,
            "horizon_bucket": int(now_ts // max(60, int(interval_seconds))) if has_schedule else None,
        },
    }


def semantic_fingerprint(vector: dict) -> str:
    return digest(canonical(vector))


def is_quiet_night_suppressed(
    situation: dict,
    now_ts: float,
    prev_vector: dict | None = None,
    *,
    config: dict | None = None,
) -> bool:
    """Suppress pulses during configured quiet hours unless waking up or an event is within the pulse interval."""
    cfg = config if isinstance(config, dict) else DEFAULT_PULSE_CONFIG
    if not cfg.get("quiet_enabled", True):
        return False

    hm = str(situation.get("clock", {}).get("time") or "12:00")
    try:
        hour_s, min_s = hm.split(":", 1)
        local_minutes = int(hour_s) * 60 + int(min_s)
    except ValueError:
        return False

    start_min = _hhmm_to_minutes(_parse_hhmm(cfg.get("quiet_start"), DEFAULT_PULSE_CONFIG["quiet_start"]))
    end_min = _hhmm_to_minutes(_parse_hhmm(cfg.get("quiet_end"), DEFAULT_PULSE_CONFIG["quiet_end"]))
    if not _in_quiet_window(local_minutes, start_min, end_min):
        return False

    interval_minutes = max(15, int(cfg.get("interval_minutes") or 90))
    interval_seconds = interval_minutes * 60
    schedule = situation.get("schedule") or {}
    for ev in schedule.get("upcoming_events") or []:
        if not ev.get("all_day") and (ev.get("ongoing") or 0 <= float(ev.get("starts_in_minutes") or 9999) <= interval_minutes):
            return False
    for rem in schedule.get("due_reminders") or []:
        due_at = rem.get("due_at")
        if due_at is not None and now_ts <= float(due_at) <= now_ts + interval_seconds:
            return False

    mobility = situation.get("mobility_and_place") or {}
    motion = mobility.get("motion")
    if isinstance(motion, dict) and motion.get("activity") in ("walking", "running", "cycling", "automotive"):
        return False

    watch = (situation.get("devices") or {}).get("watch")
    if isinstance(watch, dict) and not watch.get("stale") and watch.get("activity") in ("recording", "workout"):
        return False

    sleep = (situation.get("body_and_sleep") or {}).get("latest_sleep")
    prev_sleep_id = (prev_vector or {}).get("structural", {}).get("sleep_id") if isinstance(prev_vector, dict) else None
    if (
        isinstance(sleep, dict)
        and local_minutes >= 5 * 60
        and sleep.get("id") != prev_sleep_id
        and float(sleep.get("age_seconds") or 99999) <= 1800
    ):
        return False

    return True


def _format_interval_label(interval_minutes: int) -> str:
    mins = max(15, int(interval_minutes))
    if mins == 90:
        return "1.5 小时"
    if mins % 60 == 0:
        return f"{mins // 60} 小时"
    return f"{mins} 分钟"


def describe_deltas(prev_vector: dict | None, curr_vector: dict, *, interval_minutes: int = 90) -> list[str]:
    if not isinstance(prev_vector, dict):
        return ["首次建立全维态势巡检基线"]

    deltas: list[str] = []
    p_struct = prev_vector.get("structural") or {}
    c_struct = curr_vector.get("structural") or {}
    p_quant = prev_vector.get("quantized") or {}
    c_quant = curr_vector.get("quantized") or {}

    if c_struct.get("sleep_id") and c_struct.get("sleep_id") != p_struct.get("sleep_id") and not c_struct.get("sleep_stale"):
        deltas.append("新增已完成睡眠记录")
    if c_struct.get("workout_id") and c_struct.get("workout_id") != p_struct.get("workout_id"):
        deltas.append("新增运动锻炼记录")
    if c_struct.get("visit") != p_struct.get("visit"):
        cv = c_struct.get("visit")
        if cv is None:
            deltas.append("到访地点快照状态变化")
        elif cv.get("ongoing"):
            deltas.append("新到达或停留地点更新（当前停留中）")
        else:
            deltas.append("离开上一个停留地点")
    if c_struct.get("schedule_sig") != p_struct.get("schedule_sig"):
        deltas.append("未来 12 小时日历日程或待办提醒发生变更")

    if c_quant.get("motion") != p_quant.get("motion"):
        deltas.append(f"出行/运动姿态变化：{p_quant.get('motion') or '无'} -> {c_quant.get('motion') or '无'}")

    p_phone = p_quant.get("phone") or {}
    c_phone = c_quant.get("phone") or {}
    if c_phone != p_phone:
        if c_phone.get("audio_port_type") != p_phone.get("audio_port_type"):
            deltas.append(
                f"手机音频输出路由切换：{p_phone.get('audio_port_type') or '默认'} -> {c_phone.get('audio_port_type') or '默认'}"
            )
        if (
            c_phone.get("battery_band") != p_phone.get("battery_band")
            or c_phone.get("battery_state") != p_phone.get("battery_state")
        ):
            cb = f"{c_phone['battery_band'] * 10}%档" if c_phone.get("battery_band") is not None else "未知"
            deltas.append(f"手机电量/充电状态变化：{cb} ({c_phone.get('battery_state') or '未知'})")

    p_watch = p_quant.get("watch") or {}
    c_watch = c_quant.get("watch") or {}
    if c_watch != p_watch:
        if c_watch.get("activity") != p_watch.get("activity"):
            deltas.append(f"手表工作状态变化：{p_watch.get('activity') or '无'} -> {c_watch.get('activity') or '无'}")
        elif c_watch.get("battery_band") != p_watch.get("battery_band") or c_watch.get("battery_state") != p_watch.get("battery_state"):
            wb = f"{c_watch['battery_band'] * 10}%档" if c_watch.get("battery_band") is not None else "未知"
            deltas.append(f"手表电量/充电状态变化：{wb} ({c_watch.get('battery_state') or '未知'})")

    p_mac = p_quant.get("mac") or {}
    c_mac = c_quant.get("mac") or {}
    if c_mac.get("user_active") != p_mac.get("user_active"):
        deltas.append("Mac 桌面活跃状态变化：" + ("用户在桌前活跃" if c_mac.get("user_active") else "用户离开桌面/空闲"))

    if not deltas:
        deltas.append(f"各设备与生理传感器状态平稳（例行 {_format_interval_label(interval_minutes)}全维巡检，请重点审视临近日程、待办推进与守护偏好）")
    return deltas


def _read_proactive_preferences(data_dir) -> str:
    if data_dir is None:
        return ""
    base = Path(data_dir)
    for candidate in (base / "memories/PROACTIVE_PREFERENCES.md", memory_home(base) / "memories/PROACTIVE_PREFERENCES.md"):
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if text:
                return text[:PROACTIVE_PREFERENCES_HOT_MAX_CHARS]
    return ""


def _pulse_tz(clock: dict, now_ts: float) -> _dt.tzinfo:
    zone_name = str(clock.get("timezone") or "").strip()
    if zone_name:
        try:
            return ZoneInfo(zone_name)
        except ZoneInfoNotFoundError:
            pass
    return _dt.datetime.fromtimestamp(now_ts).astimezone().tzinfo or _dt.timezone.utc


def _summarize_recent_recordings(
    store,
    *,
    now_ts: float,
    tz: _dt.tzinfo,
    since_ts: float = 0.0,
) -> dict:
    """Summarize active recordings from today / last 16h so Life Pulse sees real work & life conversations."""
    empty = {
        "session_count": 0,
        "total_spans": 0,
        "new_spans": 0,
        "new_sessions": 0,
        "active_minutes": 0,
        "items": [],
        "window_summaries": [],
        "source_ids": [],
        "query_seeds": [],
    }
    if store is None:
        return empty
    try:
        rows = store.db.execute(
            "SELECT id, updated, payload FROM sources WHERE deleted = 0 ORDER BY updated DESC LIMIT 20"
        ).fetchall()
    except Exception:
        return empty

    cutoff_ts = now_ts - 16 * 3600
    today_str = _dt.datetime.fromtimestamp(now_ts, tz).strftime("%Y-%m-%d")
    sessions: list[dict] = []
    total_spans = 0
    new_spans = 0
    new_sessions = 0
    active_seconds = 0.0
    source_ids: list[str] = []
    query_seeds: list[str] = []

    for row in rows:
        sid = str(row["id"])
        try:
            payload = json.loads(row["payload"])
        except Exception:
            continue
        raw_spans = payload.get("spans") or []
        if not raw_spans:
            continue
        try:
            spans = store._apply_speaker_overrides(sid, raw_spans)
        except Exception:
            spans = raw_spans

        recent_spans: list[tuple[float, dict]] = []
        for sp in spans:
            if not isinstance(sp, dict):
                continue
            ts = float(sp.get("recorded_at") or 0.0)
            if ts <= 0:
                continue
            sp_day = _dt.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")
            if ts >= cutoff_ts or sp_day == today_str:
                recent_spans.append((ts, sp))

        if not recent_spans:
            continue

        recent_spans.sort(key=lambda item: item[0])
        source_ids.append(sid)
        span_count = len(recent_spans)
        total_spans += span_count
        sess_new = sum(1 for ts, _ in recent_spans if since_ts > 0 and ts > since_ts)
        new_spans += sess_new
        if sess_new > 0:
            new_sessions += 1

        # Approximate active discussion duration by capping silence gaps at 5 minutes.
        prev_t = recent_spans[0][0]
        sess_secs = 20.0
        for ts, _ in recent_spans[1:]:
            gap = max(0.0, ts - prev_t)
            sess_secs += min(gap, 300.0)
            prev_t = ts
        active_seconds += sess_secs

        formatted_turns: list[str] = []
        for _, sp in recent_spans:
            spk, is_owner, body = classify_transcript_span(sp)
            if not body:
                continue
            if is_owner is True:
                prefix = "[我] "
            elif is_owner is False:
                prefix = f"[{spk or '他人'}] "
            elif spk:
                prefix = f"[{spk}] "
            else:
                prefix = ""
            formatted_turns.append(f"{prefix}{body}")

        joined = " / ".join(formatted_turns)
        if len(joined) > 320:
            excerpt = joined[:145] + " … " + joined[-165:]
        else:
            excerpt = joined

        start_ts = recent_spans[0][0]
        end_ts = recent_spans[-1][0]
        short_sid = sid.rsplit("/", 1)[-1][:8]
        title = str(payload.get("title") or "").strip() or f"录音 {short_sid}"
        sessions.append({
            "source_id": sid,
            "title": title,
            "start_hm": _dt.datetime.fromtimestamp(start_ts, tz).strftime("%H:%M"),
            "end_hm": _dt.datetime.fromtimestamp(end_ts, tz).strftime("%H:%M"),
            "end_ts": end_ts,
            "minutes": max(1, int(round(sess_secs / 60.0))),
            "span_count": span_count,
            "new_spans": sess_new,
            "ongoing_recently": (now_ts - end_ts) <= 1200,
            "excerpt": excerpt,
        })
        if payload.get("title"):
            query_seeds.append(str(payload["title"]).strip())
        if formatted_turns:
            query_seeds.append(" ".join(formatted_turns[-6:])[:260])

    # Also pull up to 3 latest completed recording window summaries (deduplicated by window_id)
    window_summaries: list[str] = []
    try:
        sum_rows = store.db.execute(
            "SELECT input, result, window_end_at FROM recording_summaries "
            "WHERE state='done' AND result IS NOT NULL AND window_end_at >= ? "
            "ORDER BY window_end_at DESC LIMIT 12",
            (cutoff_ts,),
        ).fetchall()
        seen_windows: set[str] = set()
        for srow in sum_rows:
            try:
                inp = json.loads(srow["input"] or "{}")
            except Exception:
                inp = {}
            win_id = str(inp.get("window_id") or srow["window_end_at"])
            if win_id in seen_windows:
                continue
            seen_windows.add(win_id)
            cleaned_sum = " ".join(str(srow["result"] or "").replace("### ", "").replace("**", "").split()).strip()
            if not cleaned_sum:
                continue
            end_hm = _dt.datetime.fromtimestamp(float(srow["window_end_at"]), tz).strftime("%H:%M")
            window_summaries.append(f"[截至 {end_hm} 阶段摘要] {cleaned_sum[:360]}")
            query_seeds.insert(0, cleaned_sum[:220])
            if len(window_summaries) >= 3:
                break
    except Exception:
        pass

    sessions.sort(key=lambda s: s["end_ts"], reverse=True)
    return {
        "session_count": len(sessions),
        "total_spans": total_spans,
        "new_spans": new_spans,
        "new_sessions": new_sessions,
        "active_minutes": int(round(active_seconds / 60.0)),
        "items": sessions[:4],
        "window_summaries": window_summaries,
        "source_ids": source_ids,
        "query_seeds": query_seeds[:6],
    }


def _summarize_recent_chat(
    data_dir,
    *,
    now_ts: float,
    tz: _dt.tzinfo,
) -> tuple[list[str], list[str]]:
    """Return (formatted_lines, user_query_seeds) from the last 18h of user/Momo chat."""
    if data_dir is None:
        return [], []
    conv_db = Path(data_dir) / "runtime/conversation.sqlite"
    if not conv_db.is_file():
        return [], []
    cutoff = now_ts - 18 * 3600
    lines: list[str] = []
    user_seeds: list[str] = []
    try:
        with closing(sqlite3.connect(f"{conv_db.as_uri()}?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT role, content, created_at FROM messages WHERE created_at >= ? ORDER BY created_at DESC LIMIT 6",
                (cutoff,),
            ).fetchall()
    except Exception:
        return [], []

    for role, content, created_at in reversed(rows):
        raw = str(content or "")
        had_choices = "momo-choices" in raw.lower()
        txt = " ".join(strip_choice_blocks(raw).split()).strip()
        if not txt and not had_choices:
            continue
        if role not in ("user", "assistant"):
            continue
        hm = _dt.datetime.fromtimestamp(float(created_at), tz).strftime("%H:%M")
        who = "用户" if role == "user" else "Momo"
        clipped = txt[:160] + ("…" if len(txt) > 160 else "")
        if had_choices:
            clipped = f"{clipped} [附选择卡]".strip()
        lines.append(f"- [{hm} {who}] {clipped}")
        if role == "user" and txt:
            user_seeds.append(txt[:200])
    return lines[-5:], user_seeds[-3:]


def format_pulse_brief(
    situation: dict,
    deltas: list[str],
    *,
    data_dir=None,
    store=None,
    since_ts: float = 0.0,
) -> str:
    clock = situation["clock"]
    now_ts = float(clock.get("timestamp") or time.time())
    tz = _pulse_tz(clock, now_ts)
    devices = situation["devices"]
    mobility = situation["mobility_and_place"]
    body = situation["body_and_sleep"]
    schedule = situation["schedule"]

    opened_store = None
    if store is None and data_dir is not None:
        ctx_db = Path(data_dir) / "context/context.sqlite"
        if ctx_db.is_file():
            try:
                from context_store import ContextStore

                opened_store = ContextStore(Path(data_dir) / "context")
                store = opened_store
            except Exception:
                opened_store = None

    try:
        rec_digest = _summarize_recent_recordings(store, now_ts=now_ts, tz=tz, since_ts=since_ts)
    finally:
        if opened_store is not None:
            opened_store.close()

    chat_lines, chat_seeds = _summarize_recent_chat(data_dir, now_ts=now_ts, tz=tz)

    lines: list[str] = [
        f"[MoMo 全维生活态势脉搏 | 时间={clock['iso_local']} ({clock['weekday_zh']}) | 时区={clock['timezone']}]",
        "",
        "[当前全维态势]",
        f"- 概览：{situation['concise_summary'] or '暂无活跃实时摘要'}",
    ]

    mac = devices.get("mac") or {}
    mac_parts = []
    if mac.get("battery_level") is not None:
        mac_parts.append(f"电量 {round(mac['battery_level'] * 100)}% ({mac.get('battery_state') or mac.get('power_source') or 'unknown'})")
    elif mac.get("power_source"):
        mac_parts.append(f"电源 {mac['power_source']}")
    if mac.get("hid_idle_seconds") is not None:
        mac_parts.append(f"桌面空闲 {int(mac['hid_idle_seconds'])}s ({'活跃' if mac.get('user_active_at_mac') else '空闲'})")
    if mac_parts:
        lines.append(f"- Mac：{'，'.join(mac_parts)}")

    phone = devices.get("phone")
    if isinstance(phone, dict):
        p_parts = []
        if phone.get("battery_level") is not None:
            p_parts.append(f"电量 {round(phone['battery_level'] * 100)}% ({phone.get('battery_state')})")
        if phone.get("low_power_mode"):
            p_parts.append("低电量模式开启")
        if isinstance(phone.get("audio_route"), dict):
            ar = phone["audio_route"]
            p_parts.append(f"音频路由 {ar['port_name']} ({ar['port_type']})")
        p_parts.append(f"采样距今 {int(phone.get('age_seconds') or 0)}s" + (" [已陈旧]" if phone.get("stale") else ""))
        lines.append(f"- iPhone：{'，'.join(p_parts)}")

    watch = devices.get("watch")
    if isinstance(watch, dict):
        w_parts = [f"状态 {watch.get('activity')}"]
        if watch.get("battery_level") is not None:
            w_parts.append(f"电量 {round(watch['battery_level'] * 100)}% ({watch.get('battery_state')})")
        if (watch.get("pending_chunk_count") or 0) > 0:
            w_parts.append(f"待同步录音分片 {watch['pending_chunk_count']} 个")
        w_parts.append(f"采样距今 {int(watch.get('age_seconds') or 0)}s" + (" [已陈旧]" if watch.get("stale") else ""))
        lines.append(f"- Apple Watch：{'，'.join(w_parts)}")

    motion = mobility.get("motion")
    visit = mobility.get("visit")
    if isinstance(motion, dict) or isinstance(visit, dict):
        mp_parts = []
        if isinstance(motion, dict):
            mp_parts.append(f"实时运动状态={motion['activity']} (距今 {int(motion['age_seconds'])}s)")
        if isinstance(visit, dict):
            v_status = "停留中" if visit.get("ongoing") else f"已离开({visit.get('end_local')})"
            v_stale = " [已陈旧，非实时位置]" if visit.get("stale") else ""
            v_label = f"{visit['title']} " if visit.get("title") else ""
            mp_parts.append(
                f"最近地点停留={v_label}({visit['latitude']:.4f}, {visit['longitude']:.4f}, ±{int(visit['accuracy'])}m, "
                f"到达 {visit.get('start_local') or '未知'}, {v_status}){v_stale}"
            )
        lines.append(f"- 出行与位置：{'；'.join(mp_parts)}")

    sleep = body.get("latest_sleep")
    if isinstance(sleep, dict):
        st = sleep["stages_hours"]
        s_stale = (
            f" [已陈旧：距今 {sleep.get('age_hours', round(float(sleep.get('age_seconds') or 0) / 3600.0, 1))}h，昨晚暂无新睡眠记录]"
            if sleep.get("stale")
            else ""
        )
        lines.append(
            f"- 最近睡眠：{sleep['start_iso']} ~ {sleep['end_iso']}，"
            f"总入睡 {sleep['asleep_hours']:.2f}h / 卧床 {sleep['in_bed_hours']:.2f}h "
            f"(深睡 {st['deep']:.1f}h, 核心 {st['core']:.1f}h, REM {st['rem']:.1f}h, 清醒 {st['awake']:.1f}h){s_stale}"
        )

    today_act = body.get("today_activity") or {}
    act_parts = []
    if today_act.get("steps") is not None:
        act_parts.append(f"今日步数 {int(round(today_act['steps']))}")
    ring = today_act.get("activity_summary")
    if isinstance(ring, dict):
        act_parts.append(
            f"活动圆环({ring['date']}) 活动能量 {int(ring['active_energy_kcal'])}/{int(ring['active_energy_goal_kcal'])}kcal、"
            f"锻炼 {int(ring['exercise_minutes'])}/{int(ring['exercise_goal_minutes'])}min、"
            f"站立 {int(ring['stand_hours'])}/{int(ring['stand_goal_hours'])}h"
        )
    if act_parts:
        lines.append(f"- 今日活动：{'；'.join(act_parts)}")

    workouts = body.get("recent_workouts") or []
    if workouts:
        wk_strs = [
            f"{w['activity_type']} ({w['start_local']}, {w['duration_minutes']}min"
            + (f", {int(w['active_energy_kcal'])}kcal" if w.get("active_energy_kcal") is not None else "")
            + ")"
            for w in workouts[:3]
        ]
        lines.append(f"- 近期运动：{'；'.join(wk_strs)}")

    vitals = body.get("vitals") or {}
    vital_strs = [
        f"{k}={v['value']}{v['unit']}({v['end_local']})"
        for k, v in vitals.items()
        if not v.get("stale")
    ]
    if vital_strs:
        lines.append(f"- 近期生理与环境指标：{'，'.join(vital_strs)}")

    lines.append("")
    lines.append("[较上次巡检的变化]")
    effective_deltas = list(deltas)
    if rec_digest["new_spans"] > 0:
        rec_delta = f"距上次脉搏新增录音动态：{rec_digest['new_sessions']} 场会话共 {rec_digest['new_spans']} 段新转写"
        if len(effective_deltas) == 1 and "状态平稳" in effective_deltas[0]:
            effective_deltas = [rec_delta]
        else:
            effective_deltas.insert(0, rec_delta)
    for d in effective_deltas:
        lines.append(f"- {d}")

    lines.append("")
    lines.append("[未来 12 小时日程与待办]")
    upcoming = schedule.get("upcoming_events") or []
    if upcoming:
        for ev in upcoming[:10]:
            when = "全天" if ev["all_day"] else f"{ev['start_local']}–{ev['end_local']}"
            rel = "进行中" if ev["ongoing"] else f"{int(ev['starts_in_minutes'])}分钟后开始"
            lines.append(f"- [日程] {when} 《{ev['title']}》 ({ev['source_name']}, {rel})")
    else:
        lines.append("- 未来 12 小时内暂无日历日程快照")

    extended = schedule.get("extended_events") or []
    if extended:
        lines.append("[未来 12–36 小时临近日程]")
        for ev in extended[:8]:
            when = f"{ev['start_local']} (全天)" if ev["all_day"] else f"{ev['start_local']} ~ {ev['end_local']}"
            lines.append(f"- [临近日程] {when} 《{ev['title']}》 ({ev['source_name']}, 约 {ev['starts_in_hours']}h 后开始)")

    reminders = schedule.get("due_reminders") or []
    if reminders:
        for rem in reminders[:10]:
            due_h = rem.get("due_in_hours")
            if rem["overdue"]:
                due_note = f"已逾期({rem['due_local']})"
            elif rem["due_local"]:
                h_tag = f"，距今 {due_h}h" if isinstance(due_h, (int, float)) and 0 <= due_h <= 48 else ""
                due_note = f"截止 {rem['due_local']}{h_tag}"
            else:
                due_note = "无截止时间"
            lines.append(f"- [待办] 《{rem['title']}》 ({rem['source_name']}, {due_note})")
    else:
        lines.append("- 暂无未完成待办提醒快照")

    today_todos = schedule.get("today_todos") or []
    if today_todos:
        lines.append("")
        lines.append("[MoMo 今日待办（工作 / 生活看板，可用 list_today_todos / create_today_todo / update_today_todo / complete_today_todo / dismiss_today_todo / renew_today_todo 维护）]")
        for td in today_todos[:12]:
            cat_cn = "工作" if td.get("category") == "work" else "生活"
            tags: list[str] = [cat_cn]
            if td.get("due"):
                tags.append(str(td["due"]))
            carried = int(td.get("carried_days") or 0)
            if carried > 0:
                tags.append(f"已顺延{carried}天")
            if td.get("status") == "suggested":
                tags.append("待确认建议")
            if td.get("completion_hint"):
                tags.append(f"提示:{td['completion_hint']}")
            detail_part = f" — {td['detail']}" if td.get("detail") else ""
            lines.append(f"- [id={td['id']} | {' · '.join(tags)}] {td['title']}{detail_part}")

    if rec_digest["session_count"] > 0:
        lines.append("")
        lines.append("[今日与近几小时录音动态]")
        new_tag = f"，距上次脉搏新增 {rec_digest['new_spans']} 段" if rec_digest["new_spans"] > 0 else ""
        lines.append(
            f"- 概览：近 16 小时内共 {rec_digest['session_count']} 场录音（活跃交谈约 {rec_digest['active_minutes']} 分钟，"
            f"共 {rec_digest['total_spans']} 段转写{new_tag}）"
        )
        for ws in rec_digest.get("window_summaries") or []:
            lines.append(f"- {ws}")
        for item in rec_digest["items"]:
            status_tags: list[str] = []
            if item["ongoing_recently"]:
                status_tags.append("刚活跃/进行中")
            if item["new_spans"] > 0:
                status_tags.append(f"新增{item['new_spans']}段")
            tag_s = f" [{', '.join(status_tags)}]" if status_tags else ""
            lines.append(
                f"- [{item['start_hm']}–{item['end_hm']} | {item['minutes']}m | source_id={item['source_id']}]{tag_s} "
                f"《{item['title']}》：{item['excerpt']}"
            )

    if chat_lines:
        lines.append("")
        lines.append("[近期对话脉络]")
        lines.extend(chat_lines)

    prefs = _read_proactive_preferences(data_dir)
    if prefs:
        lines.append("")
        lines.append("[用户主动守护偏好（PROACTIVE_PREFERENCES.md）]")
        lines.append("（以下为用户与 MoMo 共同维护的守护规则提示词，优先级高于默认阈值，仅安全底线不可覆盖）")
        lines.append(prefs)

    proactive_fb = compute_proactive_engagement_feedback(data_dir, now_ts=now_ts, lookback_days=7, max_examples=3)
    fb_lines = format_proactive_feedback_lines(proactive_fb, max_replied=3, max_ignored=3)
    if fb_lines:
        lines.append("")
        lines.extend(fb_lines)

    if data_dir is not None:
        from life_context import contextual_memory_recall, core_memory_snapshot

        recall_seeds: list[str] = []
        for ev in [*upcoming[:4], *extended[:4]]:
            if ev.get("title"):
                recall_seeds.append(str(ev["title"]))
        for rem in reminders[:5]:
            if rem.get("title"):
                recall_seeds.append(str(rem["title"]))
        for td in today_todos[:6]:
            if td.get("title"):
                recall_seeds.append(str(td["title"]))
        conn_items = situation.get("recent_connectors") or []
        if conn_items:
            lines.append("")
            lines.append("[近期外部连接器动态（飞书与邮件 · 只读，可用 connectors / search_memory 精读）]")
            for ci in conn_items[:10]:
                ci_title = str(ci.get("title") or "").strip()
                if ci_title:
                    recall_seeds.append(ci_title)
                ci_ch = str(ci.get("channel") or ci.get("connector") or "")
                is_awaiting = bool(ci.get("awaiting_reply"))
                prev_cap = 380 if is_awaiting else 160
                ci_prev = " ".join(str(ci.get("preview") or "").split())[:prev_cap]
                pending_tag = ""
                if is_awaiting:
                    hrs = ci.get("pending_hours")
                    pending_tag = (
                        f" [待回复 · 已等待{hrs}h]"
                        if isinstance(hrs, (int, float)) and hrs >= 0.5
                        else " [待回复]"
                    )
                lines.append(
                    f"- [{ci.get('connector')}/{ci_ch}]{pending_tag} {ci_title} | id=`{ci.get('id')}` | {ci_prev}"
                )
        recall_seeds.extend(rec_digest["query_seeds"])
        recall_seeds.extend(chat_seeds)

        if recall_seeds:
            recalled = contextual_memory_recall(
                data_dir,
                recall_seeds,
                exclude_source_ids=rec_digest["source_ids"],
                limit=4,
                max_chars=1100,
            )
            if recalled:
                lines.append("")
                lines.append("[关联记忆活页与历史脉络]")
                for hit in recalled:
                    if hit.get("kind") == "note":
                        loc = f"活页 {hit.get('path')}"
                    elif hit.get("kind") == "recording":
                        loc = f"历史录音 {hit.get('recorded_at_local') or hit.get('source_id')}"
                    else:
                        loc = f"历史对话 {hit.get('created_at_local') or ''}".strip()
                    raw_snip = re.sub(r"\[([^\]]+)\]\(momoagent://[^)]+\)", r"\1", str(hit.get("snippet") or ""))
                    raw_snip = re.sub(r"momoagent://\S+", "", raw_snip)
                    snippet_1l = " ".join(raw_snip.split())[:240]
                    lines.append(f"- [{loc}] {snippet_1l}")

        core = core_memory_snapshot(data_dir)
        if core["combined"]:
            lines.append("")
            lines.append("[核心生活与主线背景（USER.md / MEMORY.md 摘要）]")
            lines.append(core["combined"][:2200])

    return "\n".join(lines)


def maybe_emit_pulse(
    store,
    emit_fn: Callable[[dict], object] | None = None,
    *,
    data_dir=None,
    now: float | None = None,
) -> dict | None:
    """Evaluate situational state and emit at most once per uniform 1.5h (5400s) window."""
    now_ts = time.time() if now is None else float(now)
    if not has_situational_evidence(store):
        return None

    situation = read_situational_context(store, data_dir=data_dir, now=now_ts)
    try:
        from connectors import recent_connector_digest
        situation["recent_connectors"] = recent_connector_digest(store, hours=24.0, limit=10, now=now_ts)
    except Exception:
        situation["recent_connectors"] = []
    cfg = read_pulse_config(data_dir)
    interval_seconds = max(15, int(cfg.get("interval_minutes") or 90)) * 60
    vector = compute_semantic_vector(situation, now=now_ts, interval_seconds=interval_seconds)
    fp = semantic_fingerprint(vector)

    state = _load_pulse_state(store)
    last_emitted_at = float(state.get("last_emitted_at") or 0.0)
    last_fp = str(state.get("last_semantic_fingerprint") or "")
    last_vector = state.get("last_vector") if isinstance(state.get("last_vector"), dict) else None
    pending_since = state.get("pending_delta_since")

    if last_emitted_at > 0 and (now_ts - last_emitted_at) < interval_seconds:
        if fp != last_fp and pending_since is None:
            state["pending_delta_since"] = now_ts
            _save_pulse_state(store, state)
        return None

    if is_quiet_night_suppressed(situation, now_ts, prev_vector=last_vector, config=cfg):
        if fp != last_fp and pending_since is None:
            state["pending_delta_since"] = now_ts
            _save_pulse_state(store, state)
        return None

    deltas = describe_deltas(last_vector, vector, interval_minutes=int(cfg.get("interval_minutes") or 90))
    day = situation["clock"]["date"]
    stamp = f"{int(now_ts)}-{fp[:8]}"
    summary_tail = situation["concise_summary"][:60] if situation["concise_summary"] else clock_title(situation)
    payload = {
        "kind": "life_signals",
        "id": f"pulse-{stamp}",
        "thread_id": f"momo:pulse:{day}",
        "title": f"生活态势脉搏 · {summary_tail}",
        "text": format_pulse_brief(situation, deltas, data_dir=data_dir, store=store, since_ts=last_emitted_at),
    }

    if emit_fn is not None:
        emit_fn(payload)

    _save_pulse_state(
        store,
        {
            "last_emitted_at": now_ts,
            "last_semantic_fingerprint": fp,
            "last_vector": vector,
            "pending_delta_since": None,
        },
    )
    return {
        "payload": payload,
        "deltas": deltas,
        "semantic_fingerprint": fp,
        "emitted_at": now_ts,
    }


def clock_title(situation: dict) -> str:
    c = situation.get("clock") or {}
    return f"{c.get('date', '')} {c.get('time', '')}".strip()
