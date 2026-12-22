"""Durable triggers and receipts for MoMo memory. No parallel facts store."""
from contextlib import closing
import json
from pathlib import Path
import re as _re
import sqlite3
import time
import uuid

from chat_feedback_sources import LEARNINGS_HOT_MAX_CHARS, PROACTIVE_PREFERENCES_HOT_MAX_CHARS
from context_store import Conflict, canonical, digest
from personal_context import INSTRUCTION as PERSONAL_CONTEXT

CHAT_IDLE_SECONDS = 10 * 60
DREAM_INTERVAL = 24 * 60 * 60
AUTOMATIC_INTERVAL = DREAM_INTERVAL
CURATION_POLICY_VERSION = "v13-people-dossier-and-cooccurrence"
MAX_BYTES = 32_000
MAX_PARTS = 48
RECEIPT = '''最后只返回 JSON：{"memory_review":{"outcome":"updated 或 no_change","reason":"本批保存、合并、清理、目录分层重整或纠正了什么（含记忆、Markdown 活页笔记重组/移动/删除或说话人修正），或为何无需改动"}}。
updated 需要 memory、notebook 或 relabel_speakers 的实际变更回执。若所有调用都是 changed=false，返回 no_change。工具失败时修正后重试；仍失败则说明失败，不得报告 no_change。'''
TRANSCRIPT_GUIDANCE = Path(__file__).with_name('dream-transcript-evidence.md').read_text(encoding='utf-8').strip()
POLICY = TRANSCRIPT_GUIDANCE + '\n\n' + PERSONAL_CONTEXT + '\n\n' + '''这是 MoMo Agent 的闲时记忆整理（Dream），目标是给“下一次对话”传递高信噪比、像私人幕僚手记一样好读的长期理解，所有持久产出均为自由生长的纯 Markdown（`.md`，不写 JSON）。

## 各类笔记职责分工（避免重复抄流水账）
- `USER.md`（通过 `memory` 工具）：用户本人的立体常驻画像——所在城市与生活/办公空间、家庭成员与同住关系、宠物、长期习惯与偏好。
- `MEMORY.md`（通过 `memory` 工具）：当前活跃主线与深层笔记索引（每条 `**【主题】**（YYYY-MM-DD）：简洁的 1–2 句要点`），完结或过期即移出；使用率 ≥80% 或出现 `CORE MEMORY COMPACTION REQUIRED` 时压回 65% 以下。
- `journal/YYYY-MM/YYYY-MM-DD.md`：按天记录当天发生了什么事、生活节律与关键对话。
- `projects/`：按项目沉淀方案演进、共识与待决卡点（≥2 篇关联子题时用多级目录归整，不为单篇文件套空目录）。
- `people/<姓名>.md`：**写给“下次见 TA 或聊起 TA”看的幕僚人物卡**，不是日记复读机：
  - **建档标准**：已建声纹的家人/熟人、近 14 天有持续 1v1 私聊或跨多日核心协作的人、以及明确提及的重要直系亲属（父母/配偶/手足）；偶遇路人与大群泛泛刷屏者不建档。
  - **体量与结构**：优先 `mode='replace'` 整体重写，单篇控制在 **250–600 字**，清晰呈现四块：
    1. `# <规范姓名> · <一句话身份/关系>`（括号或首行轻注已核实别名，如英文名/拼音/常用简称，写入时自动挂接并回写声纹别名）；
    2. **人物与相处要点**：角色职责、沟通风格、关注重点，或家人/伴侣的共同生活偏好与重要日期；
    3. **当前交集**：仅留**当下活跃**的 2–4 条主线，用 `[[projects/...]]` 或 `[[topics/...]]` 双链指向详情页，不照抄项目细则和过时流水账；
    4. **常一起出现**：结合同场录音与专注群共现，用 `[[people/<姓名>.md]]` 写出 2–5 位高频关联人及协作/家庭纽带（用自然语言描述关系，**不要把原始统计次数如“共现 18 次、私聊 206 条”写进正文**）。
  - **跨模态合并与隔离**：有独立硬证据（本人直接称呼、同群 `@` 核实、邮箱或明确职责吻合）时，主动合并中英文/拼音/简称重复档案并 `remove` 冗余旧页；同音异人（如内部同事与外部客户同名）或已离职人员严格保持隔离；离职或已结束合作的人改标为历史状态并精简篇幅。

## 写作质感与卫生原则
- **重写优于追加（Rewrite > Append）**：新进展直接融入对应段落，旧计划或被推翻的判断就地订正，清理空壳碎片页（`remove`）并同步引用路径，不在文末按日期无限堆叠小节。
- **幕僚手记温度**：每篇首行使用具体 `# 一级标题`，先说事实和人话，引用原音用 `[HH:MM 原音](momoagent://source/...)`；**禁止**在句尾机械附加防御性免责套话（如“不据此判断……”“不默认固定频率”“不等于正式立项”），**禁止**在正文保留“此前误归给某人现已撤回”的审计流水账，**禁止**露出裸 UUID、时间戳、revision 或内部批次字段。
- **声纹建议边界**：仅对改善当前真实任务（`importance='task'`）或跨日重要家人/熟人（`importance='recurring'`，附至少两天 `supporting_source_ids`）调用 `relabel_recording_speakers`/`relabel_speakers` 提交候选；`pending` 不修改标签，仅 `applied` 后视为已确认，不在聊天或晨报另列名单追问。用户明确更正最高优，已删除/排除的内容不复活。
'''


def readonly(path):
    db = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def state(store, key, default=None):
    row = store.db.execute("SELECT value FROM memory_review_state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_state(store, key, value):
    store.db.execute("INSERT INTO memory_review_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, canonical(value)))


def _writes_db_path(home):
    return Path(home) / "superagent_memory_writes.sqlite"


def record_superagent_memory_write(home, session, content):
    path = _writes_db_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as db:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS memory_writes(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at REAL NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_memory_writes_session ON memory_writes(session_id, id)")
            db.execute("INSERT INTO memory_writes(session_id, content, created_at) VALUES(?,?,?)",
                       (session, content if isinstance(content, str) else json.dumps(content, ensure_ascii=False), time.time()))


def _changed_receipts(rows):
    for row in rows:
        try:
            value = json.loads(row[0] or "null")
        except (ValueError, TypeError):
            continue
        # Pre-migration write receipts only recorded success.
        if isinstance(value, dict) and value.get("success") is True and value.get("changed", True) is True:
            yield value


def _last_write_content(home, session):
    sa_path = _writes_db_path(home)
    if sa_path.exists():
        with closing(readonly(sa_path)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_writes'").fetchone():
                row = db.execute("SELECT content FROM memory_writes WHERE session_id=? ORDER BY id DESC LIMIT 1", (session,)).fetchone()
                if row is not None:
                    return row[0]
    path = Path(home) / "state.db"
    if path.exists():
        with closing(readonly(path)) as db:
            row = db.execute("SELECT content FROM messages WHERE session_id=? AND role='tool' AND tool_name IN ('memory','notebook','relabel_speakers') ORDER BY rowid DESC LIMIT 1", (session,)).fetchone()
            if row is not None:
                return row[0]
    return None


def changed_write_receipts(home, session=None):
    for database, query in (
        (Path(home) / "state.db", "SELECT content FROM messages WHERE role='tool' AND tool_name IN ('memory','notebook','relabel_speakers')"),
        (_writes_db_path(home), "SELECT content FROM memory_writes WHERE 1=1"),
    ):
        if database.exists():
            with closing(readonly(database)) as db:
                if database == _writes_db_path(home) and not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_writes'"
                ).fetchone():
                    continue
                if session:
                    query += " AND session_id=?"
                yield from _changed_receipts(db.execute(query, (session,) if session else ()))


def successful_writes(home, session=None):
    return sum(1 for _ in changed_write_receipts(home, session))


def _extract_receipt(output):
    if not isinstance(output, str):
        raise ValueError("missing output")
    text = output.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    elif text.startswith("```") and text.endswith("```"):
        text = text[3:-3].strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict) and isinstance(obj.get("memory_review"), dict):
            return obj["memory_review"]
    except (ValueError, TypeError):
        pass
    decoder = json.JSONDecoder()
    found = None
    idx = 0
    while True:
        brace = text.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict) and isinstance(obj.get("memory_review"), dict):
                found = obj["memory_review"]
            idx = max(brace + 1, end)
        except ValueError:
            idx = brace + 1
    if found is not None:
        return found
    raise ValueError("no memory_review receipt found")


class InvalidReviewReceipt(Conflict):
    code = "review_invalid_receipt"


def check_last_write(home, session):
    last_content = _last_write_content(home, session)
    if last_content is not None:
        try:
            last_obj = json.loads(last_content)
            succeeded = isinstance(last_obj, dict) and last_obj.get('success') is True
        except (ValueError, TypeError, AttributeError):
            succeeded = False
        if not succeeded:
            raise InvalidReviewReceipt('Memory review ended with an unresolved native write failure')


def outcome(home, session, output):
    """A completed run is not proof that memory was written, or even reviewed."""
    try:
        receipt = _extract_receipt(output)
        kind, reason = receipt["outcome"], receipt["reason"]
        if kind not in {"updated", "no_change"} or not isinstance(reason, str) or not reason.strip():
            raise ValueError("invalid receipt")
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise InvalidReviewReceipt("Memory review has no valid completion receipt") from error
    writes = successful_writes(home, session)
    check_last_write(home, session)
    if kind == "updated" and not writes:
        raise InvalidReviewReceipt("Memory review claimed an update without a successful native write")
    return {"outcome": "updated" if writes else "no_change", "reason": reason[:500],
            "native_writes": writes, "completed_at": time.time()}


def chat_idle(data, now, idle_seconds=CHAT_IDLE_SECONDS):
    """Use the product conversation, not each short-lived native work session's counter."""
    conversation = Path(data) / "runtime/conversation.sqlite"
    if not conversation.exists():
        return True
    with closing(readonly(conversation)) as db:
        last = db.execute("SELECT MAX(created_at) FROM messages").fetchone()[0] or 0
        if now - last < idle_seconds:
            return False
    for rel in ("superagent/bridge.sqlite", "runtime/superagent_bridge.sqlite"):
        bridge = Path(data) / rel
        if bridge.exists():
            with closing(readonly(bridge)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_runs'").fetchone():
                    cols = {r[1] for r in db.execute("PRAGMA table_info(chat_runs)").fetchall()}
                    if "updated_at" in cols:
                        if db.execute(
                            "SELECT 1 FROM chat_runs WHERE status IN ('queued','started') AND ? - COALESCE(updated_at, created_at, 0) < 600 LIMIT 1",
                            (now,),
                        ).fetchone():
                            return False
                    else:
                        if db.execute("SELECT 1 FROM chat_runs WHERE status IN ('queued','started','waiting_for_input') LIMIT 1").fetchone():
                            return False
    return True


def eligible_chat_messages(db):
    """Shared SELECT for Dream evidence, including profiles predating source_key."""
    columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
    source_filter = "AND COALESCE(m.source_key, '') NOT LIKE 'dream-briefing:%'" if "source_key" in columns else ""
    return f"""SELECT m.seq, m.role, m.content, m.created_at FROM messages m
        LEFT JOIN inputs i ON i.operation_id=m.operation_id
        WHERE m.role IN ('user','assistant')
          AND COALESCE(m.operation_id, '') NOT LIKE 'dream-briefing:%' {source_filter}
          AND (i.intent IS NULL OR i.intent!='steer' OR i.delivery_state='applied')"""


def chat_batch(store, data, cursor=None, through=None):
    path = Path(data) / "runtime/conversation.sqlite"
    if not path.exists():
        return None
    cursor = cursor if cursor is not None else state(store, "chat_cursor", [0, 0])
    parts, end = [], list(cursor)
    with closing(readonly(path)) as db:
        rows = db.execute(f"""SELECT * FROM ({eligible_chat_messages(db)})
            WHERE seq BETWEEN ? AND ? ORDER BY seq""",
            (cursor[0], through if through is not None else 2**63 - 1))
        for row in rows:
            offset = cursor[1] if row["seq"] == cursor[0] else 0
            text = row["content"]
            if not text:
                end = [row["seq"] + 1, 0]
            while offset < len(text):
                chunk = text[offset:offset + 4096].encode()[:4096].decode("utf-8", errors="ignore")
                part = {"seq": row["seq"], "role": row["role"], "at": row["created_at"],
                        "offset": offset, "total_characters": len(text), "text": chunk}
                if len(parts) >= MAX_PARTS or len(canonical(parts + [part]).encode()) > MAX_BYTES:
                    return {"messages": parts, "cursor": end, "remaining": True}
                parts.append(part); offset += len(chunk)
                end = [row["seq"] + 1, 0] if offset == len(text) else [row["seq"], offset]
    return {"messages": parts, "cursor": end, "remaining": False} if parts else None


def _iter_vault_markdown_files(mem_dir: Path) -> list[Path]:
    if not mem_dir.is_dir():
        return []
    out: list[Path] = []
    for md_file in sorted(mem_dir.rglob("*.md")):
        if not md_file.is_file():
            continue
        try:
            parts = md_file.relative_to(mem_dir).parts
        except ValueError:
            continue
        if parts and not any(p.startswith(".") for p in parts):
            out.append(md_file)
    return out


_GENERIC_SPEAKER_RE = _re.compile(r"^(?:说话人|speaker|用户)\s*\d+$", _re.IGNORECASE)
_ANON_FEISHU_USER_RE = _re.compile(r"^用户\d+$")
_CJK_RE = _re.compile(r"^[\u4e00-\u9fff]+$")
_VOICE_COOCCURRENCE_WINDOW_SEC = 600.0
_FOCUSED_GROUP_MAX_OTHERS = 15


def _norm_person_key(name: str) -> str:
    return " ".join(str(name or "").strip().lower().split())


def _is_generic_person_label(name: str, owner_names: set[str] | None = None) -> bool:
    clean = str(name or "").strip()
    if not clean or clean in {"我", "本人", "owner", "me", "user"} or clean.startswith(("我（", "我(")):
        return True
    if owner_names and _norm_person_key(clean) in owner_names:
        return True
    return bool(_GENERIC_SPEAKER_RE.match(clean))


def _detect_owner_name_keys(store) -> set[str]:
    keys = {"我", "本人", "owner", "me", "user"}
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_profiles'").fetchone():
        for row in store.db.execute("SELECT name, aliases FROM voice_profiles WHERE is_owner=1").fetchall():
            if row["name"]:
                keys.add(_norm_person_key(row["name"]))
            try:
                for alias in json.loads(row["aliases"] or "[]"):
                    if str(alias or "").strip():
                        keys.add(_norm_person_key(alias))
            except Exception:
                pass
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='connector_items'").fetchone():
        for row in store.db.execute(
            "SELECT DISTINCT sender FROM connector_items WHERE sender LIKE '我（%' OR sender LIKE '我(%' LIMIT 8"
        ).fetchall():
            s = str(row["sender"] or "").strip()
            if s:
                keys.add(_norm_person_key(s))
                m = _re.search(r"[（(]([^）)]+)[）)]", s)
                if m and m.group(1).strip():
                    keys.add(_norm_person_key(m.group(1)))
    return keys


def people_context(store, data, *, days: int = 14, now: float | None = None) -> dict:
    """Pure factual people snapshot: voiceprints, existing `people/*.md`, active speakers, true 1v1 DMs, focused group co-occurrence, and alias clues."""
    from collections import Counter, defaultdict
    from momo_memory import memory_home
    from transcript_speakers import classify_transcript_span

    now_ts = time.time() if now is None else float(now)
    lookback = max(1, min(int(days or 14), 60))
    cutoff = now_ts - lookback * 86400.0
    mem_dir = memory_home(Path(data)) / "memories"
    owner_keys = _detect_owner_name_keys(store)

    notes = []
    if (mem_dir / "people").is_dir():
        for p in sorted((mem_dir / "people").rglob("*.md")):
            if not p.is_file():
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
                mtime = p.stat().st_mtime
            except OSError:
                continue
            head = next((ln.lstrip("#").strip() for ln in text.splitlines() if ln.strip()), p.stem)
            notes.append({
                "path": p.relative_to(mem_dir).as_posix(),
                "title": head[:80],
                "chars": len(text),
                "updated_day": time.strftime("%Y-%m-%d", time.localtime(mtime)),
            })

    voice_profiles = []
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_profiles'").fetchone():
        for row in store.db.execute(
            "SELECT name, aliases, memory_file, notes FROM voice_profiles WHERE is_owner=0 ORDER BY created_at ASC"
        ).fetchall():
            try:
                aliases = [str(a).strip() for a in json.loads(row["aliases"] or "[]") if str(a).strip()]
            except Exception:
                aliases = []
            voice_profiles.append({
                "name": str(row["name"] or "").strip(),
                "aliases": aliases,
                "memory_file": row["memory_file"],
                **({"notes": str(row["notes"]).strip()[:100]} if str(row["notes"] or "").strip() else {}),
            })

    speakers: dict[str, dict] = {}
    peer_co: Counter[tuple[str, str]] = Counter()
    for row in store.db.execute(
        "SELECT id, payload FROM sources WHERE deleted=0 AND updated>=? ORDER BY updated DESC LIMIT 120",
        (cutoff - 86400.0,),
    ).fetchall():
        try:
            spans = store._apply_speaker_overrides(row["id"], (json.loads(row["payload"] or "{}")).get("spans") or [])
        except Exception:
            continue
        timed_non_owner: list[tuple[float, str]] = []
        for sp in spans:
            ra = sp.get("recorded_at")
            if isinstance(ra, (int, float)) and float(ra) < cutoff:
                continue
            label, is_owner, _ = classify_transcript_span(sp)
            if is_owner is True or not label or _is_generic_person_label(label, owner_keys):
                continue
            st = speakers.setdefault(label, {"name": label, "spans": 0, "_days": set()})
            st["spans"] += 1
            if isinstance(ra, (int, float)):
                ts_val = float(ra)
                st["_days"].add(time.strftime("%Y-%m-%d", time.localtime(ts_val)))
                timed_non_owner.append((ts_val, label))
        # Temporal-proximity voice co-occurrence (<=10 min apart) prevents full-day recordings
        # from falsely linking home family members with office colleagues.
        if len(timed_non_owner) >= 2:
            timed_non_owner.sort(key=lambda x: x[0])
            source_pairs: set[tuple[str, str]] = set()
            last_seen_at: dict[str, float] = {}
            for ts_val, lbl in timed_non_owner:
                for other_lbl, other_ts in last_seen_at.items():
                    if other_lbl != lbl and (ts_val - other_ts) <= _VOICE_COOCCURRENCE_WINDOW_SEC:
                        a, b = sorted((lbl, other_lbl))
                        source_pairs.add((a, b))
                last_seen_at[lbl] = ts_val
            for pair in source_pairs:
                peer_co[pair] += 2
    recent_speakers = sorted(
        [{"name": s["name"], "spans": s["spans"], "days": len(s["_days"])} for s in speakers.values()],
        key=lambda x: (-x["spans"], x["name"]),
    )[:20]

    senders: dict[str, dict] = {}
    direct_dms: dict[str, dict] = {}
    focused_grp_msgs: Counter[str] = Counter()
    focused_grp_threads: defaultdict[str, set[str]] = defaultdict(set)
    focused_grp_days: defaultdict[str, set[str]] = defaultdict(set)
    alias_clues: list[dict] = []

    if store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='connector_items'").fetchone():
        thread_buckets: dict[str, dict] = {}
        for row in store.db.execute(
            "SELECT connector, item_type, thread_id, title, sender, channel, content, occurred_at, metadata "
            "FROM connector_items WHERE occurred_at>=? AND occurred_at<=? ORDER BY occurred_at DESC LIMIT 6000",
            (cutoff, now_ts + 300.0),
        ).fetchall():
            try:
                meta = json.loads(row["metadata"] or "{}")
            except Exception:
                meta = {}
            if str(meta.get("policy_action") or "").lower() in ("drop", "archive_only"):
                continue
            is_feishu_msg = row["connector"] == "feishu" and row["item_type"] in ("feishu_message", "message")
            if is_feishu_msg:
                sid = str(meta.get("sender_id") or row["sender"] or "").strip().lower()
                if sid.startswith("cli_") or str(meta.get("msg_type") or "").lower() in ("interactive", "system"):
                    continue
            name = str(row["sender"] or "").strip()
            is_self = bool(meta.get("is_self")) or (not name) or (_norm_person_key(name) in owner_keys) or name.startswith(("我（", "我("))
            day_str = time.strftime("%Y-%m-%d", time.localtime(float(row["occurred_at"])))

            if not is_self and not _is_generic_person_label(name, owner_keys):
                st = senders.setdefault(name, {"name": name, "messages": 0, "_days": set()})
                st["messages"] += 1
                st["_days"].add(day_str)

            if is_feishu_msg and row["thread_id"]:
                tid = str(row["thread_id"])
                tb = thread_buckets.get(tid)
                if tb is None:
                    tb = {
                        "channel": str(row["channel"] or ""),
                        "title": str(row["title"] or ""),
                        "chat_type": str(meta.get("chat_type") or "").lower(),
                        "my_msgs": 0,
                        "others": {},
                        "all_days": set(),
                        "last_day": "",
                    }
                    thread_buckets[tid] = tb
                tb["all_days"].add(day_str)
                if day_str > tb["last_day"]:
                    tb["last_day"] = day_str
                if is_self:
                    tb["my_msgs"] += 1
                elif name:
                    ost = tb["others"].setdefault(name, {"count": 0, "days": set(), "last_day": ""})
                    ost["count"] += 1
                    ost["days"].add(day_str)
                    if day_str > ost["last_day"]:
                        ost["last_day"] = day_str

        for tid, tb in thread_buckets.items():
            other_names = list(tb["others"].keys())
            ch_or_title = tb["channel"] or tb["title"]
            looks_like_dm = (
                tb["channel"].startswith("飞书私聊")
                or tb["title"].startswith("飞书私聊")
                or tb["chat_type"] in ("p2p", "dm", "direct")
            )
            if looks_like_dm and len(other_names) == 1:
                p = other_names[0]
                ost = tb["others"][p]
                total_dm = tb["my_msgs"] + ost["count"]
                is_anon_id = bool(_ANON_FEISHU_USER_RE.match(p))
                if (not _is_generic_person_label(p, owner_keys)) or (is_anon_id and total_dm >= 10):
                    dm = direct_dms.setdefault(
                        p, {"name": p, "total_msgs": 0, "my_msgs": 0, "their_msgs": 0, "_days": set(), "last_day": ""}
                    )
                    dm["total_msgs"] += total_dm
                    dm["my_msgs"] += tb["my_msgs"]
                    dm["their_msgs"] += ost["count"]
                    dm["_days"].update(tb["all_days"])
                    if tb["last_day"] > dm["last_day"]:
                        dm["last_day"] = tb["last_day"]
            elif other_names and len(other_names) <= _FOCUSED_GROUP_MAX_OTHERS:
                active_others = []
                for p, ost in tb["others"].items():
                    if _is_generic_person_label(p, owner_keys):
                        continue
                    focused_grp_msgs[p] += ost["count"]
                    focused_grp_threads[p].add(tid)
                    focused_grp_days[p].update(ost["days"])
                    if ost["count"] >= 2:
                        active_others.append(p)
                if len(active_others) >= 2:
                    active_sorted = sorted(active_others)
                    for i in range(len(active_sorted)):
                        for j in range(i + 1, len(active_sorted)):
                            peer_co[(active_sorted[i], active_sorted[j])] += 1

        # High-precision clue 1: for high-volume anonymous Feishu DM IDs ("用户\d+"), grab the message
        # immediately preceding their group replies when addressed with `@` or a title.
        for p, dm in sorted(direct_dms.items(), key=lambda kv: -kv[1]["total_msgs"]):
            if not _ANON_FEISHU_USER_RE.match(p) or dm["total_msgs"] < 10:
                continue
            scored_clues: list[tuple[int, float, str]] = []
            grp_tids = [
                r["thread_id"]
                for r in store.db.execute(
                    "SELECT DISTINCT thread_id FROM connector_items WHERE connector='feishu' AND sender=? AND channel LIKE '飞书群聊%' LIMIT 8",
                    (p,),
                ).fetchall()
            ]
            for gtid in grp_tids:
                msgs = store.db.execute(
                    "SELECT sender, content, occurred_at FROM connector_items WHERE thread_id=? ORDER BY occurred_at ASC",
                    (gtid,),
                ).fetchall()
                for idx in range(1, len(msgs)):
                    if msgs[idx]["sender"] != p:
                        continue
                    cur_ts = float(msgs[idx]["occurred_at"])
                    cur_txt = " ".join(str(msgs[idx]["content"] or "").split())
                    for j in range(idx - 1, max(-1, idx - 4), -1):
                        prev = msgs[j]
                        if prev["sender"] == p:
                            break
                        if (cur_ts - float(prev["occurred_at"])) > 172800.0:
                            break
                        prev_txt = " ".join(str(prev["content"] or "").split())
                        has_at = "@" in prev_txt and "@_all" not in prev_txt
                        has_title = "老师" in prev_txt
                        if has_at or has_title:
                            prio = (0 if (has_at and has_title) else (2 if has_at else 3)) + (idx - 1 - j)
                            scored_clues.append((prio, -cur_ts, f"前文 [{prev['sender']}]: {prev_txt[:110]} → [{p}] 回复: {cur_txt[:80]}"))
                            if has_at and has_title:
                                break
            if scored_clues:
                scored_clues.sort(key=lambda x: (x[0], x[1]))
                reply_clues = [txt for _, _, txt in scored_clues[:3]]
                alias_clues.append({"kind": "anonymous_feishu_dm", "raw_id": p, "dm_msgs": dm["total_msgs"], "reply_pairs": reply_clues})

        # High-precision clue 2: owner directly using an existing ASCII `people/<alias>.md` stem in Feishu.
        for note in notes:
            stem = Path(note["path"]).stem
            if not _re.match(r"^[a-zA-Z]{4,}$", stem):
                continue
            hits = [
                f"[{r['channel'] or r['title']}] {' '.join(str(r['content'] or '').split())[:110]}"
                for r in store.db.execute(
                    "SELECT channel, title, content FROM connector_items "
                    "WHERE connector='feishu' AND (sender LIKE '我（%' OR sender LIKE '我(%') AND lower(content) LIKE ? "
                    "ORDER BY CASE WHEN channel LIKE '飞书私聊%' THEN 0 ELSE 1 END, occurred_at DESC LIMIT 3",
                    (f"%{stem.lower()}%",),
                ).fetchall()
            ]
            if hits:
                alias_clues.append({"kind": "owner_alias_mentions", "existing_note": note["path"], "owner_messages": hits})

    recent_senders = sorted(
        [{"name": s["name"], "messages": s["messages"], "days": len(s["_days"])} for s in senders.values()],
        key=lambda x: (-x["messages"], x["name"]),
    )[:25]
    top_direct_dms = sorted(
        [
            {
                "name": dm["name"],
                "total_msgs": dm["total_msgs"],
                "my_msgs": dm["my_msgs"],
                "their_msgs": dm["their_msgs"],
                "days": len(dm["_days"]),
                "last_day": dm["last_day"],
            }
            for dm in direct_dms.values()
        ],
        key=lambda x: (-x["total_msgs"], x["name"]),
    )[:20]
    top_focused_groups = [
        {
            "name": name,
            "focused_group_msgs": cnt,
            "focused_groups": len(focused_grp_threads[name]),
            "days": len(focused_grp_days[name]),
        }
        for name, cnt in focused_grp_msgs.most_common(15)
    ]
    top_cooccurring = [{"pair": [a, b], "strength": w} for (a, b), w in peer_co.most_common(18)]

    return {
        "window_days": lookback,
        "voice_profiles": voice_profiles,
        "people_notes": notes,
        "recent_speakers": recent_speakers,
        "recent_senders": recent_senders,
        "direct_dms": top_direct_dms,
        "focused_group_collaborators": top_focused_groups,
        "co_occurring_peers": top_cooccurring,
        "alias_clues": alias_clues[:10],
    }


def auto_link_voiceprint_memory_file(
    store,
    notebook_path: str,
    *,
    title: str | None = None,
    content: str | None = None,
    from_path: str | None = None,
) -> list[str]:
    """Link matching unlinked (or moved) non-owner voice_profiles rows to a written `people/**/*.md` note and sync verified aliases."""
    rel = str(notebook_path or "").strip()
    if not rel.startswith("people/") or not rel.endswith(".md"):
        return []
    if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_profiles'").fetchone():
        return []
    raw_names: list[str] = []
    stem = Path(rel).stem.strip()
    if stem:
        raw_names.append(stem)
    heading = str(title or "").strip()
    if not heading and content:
        heading = next((ln.lstrip("#").strip() for ln in str(content).splitlines() if ln.strip().startswith("#")), "")
    if heading:
        head_primary = _re.split(r"[·•\-—–:：|（(]", heading, maxsplit=1)[0].strip()
        if head_primary:
            raw_names.append(head_primary)
        for inner in _re.findall(r"[（(]([^）)]{1,48})[）)]", heading):
            for part in _re.split(r"[/、,，|·\s]+", inner):
                clean_part = part.strip()
                if len(_norm_person_key(clean_part)) >= 2:
                    raw_names.append(clean_part)
    keys = {_norm_person_key(n) for n in raw_names if _norm_person_key(n)}
    old_rel = str(from_path or "").strip() or None
    linked: list[str] = []
    with store.write():
        for row in store.db.execute("SELECT id, name, aliases, memory_file FROM voice_profiles WHERE is_owner=0").fetchall():
            name = str(row["name"] or "").strip()
            try:
                aliases = [str(a).strip() for a in json.loads(row["aliases"] or "[]") if str(a).strip()]
            except Exception:
                aliases = []
            vp_keys = {_norm_person_key(x) for x in [name, *aliases] if str(x or "").strip()}
            matched = bool(vp_keys & keys) or (len(name) == 3 and _CJK_RE.match(name) and _norm_person_key(name[1:]) in keys)
            cur = str(row["memory_file"] or "").strip()
            should_link = (old_rel and cur == old_rel) or (matched and (not cur or cur == old_rel or cur == rel))
            if not should_link:
                continue
            new_aliases = list(aliases)
            seen_keys = {_norm_person_key(name)} | {_norm_person_key(a) for a in new_aliases}
            for cand in raw_names:
                ck = _norm_person_key(cand)
                if ck and ck not in seen_keys and not _is_generic_person_label(cand) and len(cand) <= 32:
                    new_aliases.append(cand)
                    seen_keys.add(ck)
            aliases_changed = new_aliases != aliases
            if cur != rel or aliases_changed:
                store.db.execute(
                    "UPDATE voice_profiles SET memory_file=?, aliases=?, updated_at=? WHERE id=?",
                    (rel, json.dumps(new_aliases, ensure_ascii=False), time.time(), row["id"]),
                )
                linked.append(name)
    return linked


def signature(home, chat_cursor, source_revision):
    mem_dir = Path(home) / "memories"
    files = _iter_vault_markdown_files(mem_dir)
    return digest(canonical([CURATION_POLICY_VERSION, chat_cursor, source_revision,
                            [f"{p.relative_to(mem_dir).as_posix()}\n{p.read_text(encoding='utf-8', errors='ignore')}" for p in files]]))


def enqueue(store, kind, payload):
    identity = str(uuid.uuid5(uuid.NAMESPACE_URL, "momo-memory-v2:" + kind + ":" + canonical(payload)))
    store.db.execute("INSERT OR IGNORE INTO memory_reviews(id,kind,input) VALUES(?,?,?)",
                     (identity, kind, canonical(payload)))
    return store.db.execute("SELECT * FROM memory_reviews WHERE id=?", (identity,)).fetchone()


def enqueue_manual_dream(store, data, now=None):
    import daily_review
    return daily_review.enqueue(store, data, time.time() if now is None else now, manual=True)


def next_review(store, data, now):
    import daily_review
    # Frozen work is already admitted. The daily interval applies to fresh
    # snapshots, while retries keep their own bounded backoff across restarts.
    pending = store.db.execute("""SELECT * FROM memory_reviews WHERE state='pending' AND first_attempt IS NULL
        AND json_extract(input,'$.daily')=1 AND (attempt>0 OR json_extract(input,'$.retry_of') IS NOT NULL OR json_extract(input,'$.continuation_of') IS NOT NULL)
        ORDER BY rowid LIMIT 1""").fetchone()
    if pending:
        return pending if now >= json.loads(pending["input"]).get("retry_after", 0) else None
    # The latest admission survives restarts and includes previous-version jobs.
    latest = store.db.execute("""SELECT MAX(at) FROM (
        SELECT MAX(first_attempt) AS at FROM jobs UNION ALL SELECT MAX(first_attempt) FROM memory_reviews
    )""").fetchone()[0]
    last = state(store, "dream", {}).get("at", 0)
    if (latest is not None or last) and now < max(latest or 0, last) + DREAM_INTERVAL:
        return None
    return daily_review.enqueue(store, data, now)[0]


DREAM_INSTRUCTION = f"""
在隔离记忆整理线程中，围绕 `review_window` 自主核查一手来源（`list_recordings(since, until)`、`read_recording`、`list_connector_activity(since, until, sender)`、`list_people_roster`、`session_search(since, until)`、`phone_context` 与 `search_memory` + `read_memory_evidence`），多段长录音或多位重要人物需深挖时主动调用 `subagent` 派生只读子线程并行查证，收回精炼事实后由你统一落盘：
- **人物盘点必做项**：结合 `people` 上下文中的 `direct_dms`（真 1v1 私聊）、`recent_speakers`、`focused_group_collaborators`、`co_occurring_peers` 与 `alias_clues`，完成三件事：① 为新晋高频核心人物补建 `people/<姓名>.md`；② 用 `mode='replace'` 瘦身重写近期活跃但臃肿或停滞的人物页，补齐 `[[people/...]]` 与 `[[projects/...]]` 双链；③ 对有独立硬证据的跨模态重复档案执行合并清理。
- **生活与主线维护**：同步更新 `USER.md`（家庭与同住成员、宠物与节律）、`MEMORY.md`、`journal/YYYY-MM/YYYY-MM-DD.md`、`projects/`、`LEARNINGS.md`（显式纠偏与高频流程，命中 ≥2 次自动晋升）与 `PROACTIVE_PREFERENCES.md`（结合 `proactive_feedback` 与 `chat_feedback`）。
- **对话反馈只读语境与托管区块保护（`chat_feedback`）**：`final_synthesis_context.chat_feedback` 仅供只读语境参考（反馈游标、提案审批、规则侧表与托管区块由独立反馈整理器统一维护）。使用 `write_memory_notebook(mode='replace')` 整理 `LEARNINGS.md` / `PROACTIVE_PREFERENCES.md` 时，**必须完整保留既有 `<!-- momo-fb:start -->` 至 `<!-- momo-fb:end -->`（以及 `<!-- momo-fb-archive:start -->` 至 `<!-- momo-fb-archive:end -->` 和 `<!-- momo-fb:... -->` 标记行）托管区块，严禁删除、改写或移除其中的规则与标记**；同时绝不复活 `revoked_rules` 中已被用户删除/忽略的规则，`LEARNINGS.md` 活跃段控在 {LEARNINGS_HOT_MAX_CHARS} 字内、`PROACTIVE_PREFERENCES.md` 控在 {PROACTIVE_PREFERENCES_HOT_MAX_CHARS} 字内。
- **晨报昼夜分工**：`00:00–07:59` 睡前整理不提前写死次日 `BRIEFING.md`；白天（`08:00` 及之后）结合健康节律、近期原音、日志、日程与待回应外部实质来信等全源动态更新当日 `BRIEFING.md`，仅写 `## 状态与节律` 与 `## 昨日原音与推进脉络`（2–5 条，不再重复生成 `## 今日焦点与必办` 或 `## 卡片：`）。若全部内容已最新整洁且无需修改，返回 `no_change`。"""


def prompt(job, dream_instruction=DREAM_INSTRUCTION):
    kind = job["kind"]
    instruction = (
        "整理这批真实聊天。用户本人明确表达可作为个人偏好、事实订正或说话人纠偏的最高优依据（例如用户指出某场会议/某段内容实际是某人说的，应回查 `search_recordings`/`read_recording`，订正理解，并通过 `relabel_speakers` 提出精确片段的标注建议，取得本次用户确认后才写回标签，并同步订正 `journal`、`project`、`person`、`topic` 与 `MEMORY.md` 中的旧记录）；不要把助手建议当成用户已经接受。按 offset 识别长消息片段，remaining 为真表示尚未读完。"
        if kind == "chat"
        else dream_instruction
    )
    return "MOMO_MEMORY_REVIEW\n" + POLICY + instruction + "\n" + RECEIPT + "\nEVIDENCE_JSON=" + job["input"]


def format_briefing_chat_message(markdown: str) -> str:
    """Format BRIEFING.md into a clean, warm assistant message for the chat timeline."""
    import re
    from urllib.parse import quote
    lines = (markdown or "").strip().splitlines()
    out_lines: list[str] = []
    in_card = False

    def _linkify_notebook_refs(line: str) -> str:
        def _repl(match: re.Match) -> str:
            rel = match.group(1).strip()
            encoded = "/".join(quote(part, safe="") for part in rel.split("/"))
            return f"[📔 {rel}](momoagent://memory/{encoded})"
        return re.sub(
            r"`((?:[\w\u4e00-\u9fff.-]+/)+[\w\u4e00-\u9fff.-]+\.md|BRIEFING\.md|MEMORY\.md|USER\.md|PROACTIVE_PREFERENCES\.md|LEARNINGS\.md)`",
            _repl,
            line,
        )

    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped.startswith("## ") or stripped.startswith("### "):
            heading = re.sub(r"^#{2,3}\s*", "", stripped)
            if re.match(r"^(卡片|建议)[：:]\s*", heading):
                in_card = True
                continue
            in_card = False
        if in_card:
            continue
        cleaned = re.sub(r"\[([^\]]+)\]\(momoagent://source/[^)]+\)", r"[\1]", raw_line)
        cleaned = _linkify_notebook_refs(cleaned)
        out_lines.append(cleaned)

    body = "\n".join(out_lines).strip()
    if not body:
        body = (markdown or "").strip()
    return body


def morning_briefing_evidence(data, db):
    """A bounded digest of recordings, physiology, schedule, chat requests, and dated notebook excerpts."""
    from morning_briefing import build_holistic_briefing_pack
    bundle = build_holistic_briefing_pack(Path(data), db)
    return bundle["evidence_json"], bundle["fallback"]


def finish(store, job, receipt, home):
    with store.write():
        changed = store.db.execute("UPDATE memory_reviews SET state='done',result=?,finished=?,error=NULL WHERE id=? AND state IN ('pending','running')",
                                   (canonical(receipt), time.time(), job["id"])).rowcount
        if not changed:
            return
        if job["kind"] == "chat":
            set_state(store, "chat_cursor", json.loads(job["input"])["cursor"])
        else:
            # A source arriving during this run has not necessarily been reviewed.
            reviewed = json.loads(job["input"])
            cursor = None
            if reviewed.get("daily"):
                import daily_review
                cursor = daily_review.finish_in_transaction(store, job, receipt)
                store.db.execute("UPDATE memory_reviews SET result=? WHERE id=?", (canonical(receipt), job["id"]))
            if receipt.get("pages_remaining"):
                return
            stamp = reviewed["signature"]
            snapshot_changed = cursor or receipt.get("native_writes") or reviewed.get("continuation_of")
            if snapshot_changed and "source_revision" in reviewed and "chat_cursor" in reviewed:
                stamp = signature(home, cursor or reviewed["chat_cursor"], reviewed["source_revision"])
            set_state(store, "dream", {"at": time.time(), "signature": stamp})


def recover_empty_legacy(store, home):
    """One upgrade replay, only for profiles that have NEVER successfully written memory."""
    if state(store, "v2_migrated"):
        return
    if store.db.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
        return
    empty = not any(p.read_text().strip() for p in (Path(home) / "memories").glob("*.md"))
    with store.write():
        if empty and not successful_writes(home):
            store.db.execute("UPDATE jobs SET state='legacy_reviewed' WHERE state='done' AND result IS NULL")
            store.db.execute("UPDATE jobs SET state='superseded' WHERE state='pending' AND first_attempt IS NULL")
            for row in store.db.execute("SELECT id,revision FROM sources WHERE deleted=0 AND id NOT IN (SELECT source_id FROM memory_exclusions)").fetchall():
                identity = str(uuid.uuid5(uuid.NAMESPACE_URL, "momo-memory-v2:" + row["id"] + row["revision"]))
                store.db.execute("INSERT OR IGNORE INTO jobs(id,source_id,source_revision,state) VALUES(?,?,?,'pending')", (identity,row["id"],row["revision"]))
        set_state(store, "v2_migrated", True)


def status(store, *, provider_blocked=False):
    latest = store.db.execute("SELECT kind,state,result,finished,error FROM memory_reviews ORDER BY rowid DESC LIMIT 1").fetchone()
    updates = store.db.execute("SELECT MAX(json_extract(result,'$.completed_at')) FROM (SELECT result FROM jobs WHERE state='done' UNION ALL SELECT result FROM memory_reviews WHERE state='done') WHERE json_extract(result,'$.outcome')='updated'").fetchone()[0]
    return {"enabled": True, "automatic_interval_seconds": AUTOMATIC_INTERVAL, "dream_interval_seconds": DREAM_INTERVAL, "chat_idle_seconds": CHAT_IDLE_SECONDS,
            "last_updated": updates,
            "running": bool(store.db.execute("SELECT 1 FROM jobs WHERE state='running' UNION ALL SELECT 1 FROM memory_reviews WHERE state='running' LIMIT 1").fetchone()),
            "latest": dict(latest) if latest else None, "dream": state(store, "dream"),
            "provider_blocked": provider_blocked,
            "pending": store.db.execute("SELECT COUNT(*) FROM memory_reviews WHERE state='running' OR (state='pending' AND ?)",
                                        (not provider_blocked,)).fetchone()[0],
            "needs_review": store.db.execute("SELECT COUNT(*) FROM memory_reviews WHERE state='needs_review'").fetchone()[0]}


STALLED_REVIEW = "review_read_loop"


def handle_failed_run(store, table, job, snapshot):
    error = snapshot.get("error") or "Native review failed"
    non_retryable = bool(snapshot.get("non_retryable")) or error in (
        STALLED_REVIEW,
        InvalidReviewReceipt.code,
        "content_rejected",
        "unprocessable_entity",
    )
    if non_retryable or not retry_completed(store, table, job, error):
        raise Conflict(str(error))


def retry_completed(store, table, job, error, *, provider_resume=False):
    """Retry only known terminal reviews; unknown admission/execution is never replayed."""
    if table not in {'jobs', 'memory_reviews'} or (not provider_resume and job['attempt'] >= 2):
        return False
    identity = str(uuid.uuid5(uuid.NAMESPACE_URL, job['id'] + (':provider-resume' if provider_resume else ':retry')))
    with store.write():
        job = store.db.execute(f'SELECT * FROM {table} WHERE id=?', (job['id'],)).fetchone()
        eligible = ("waiting_provider",) if provider_resume else ("pending", "running", "waiting_provider")
        if not job or job["state"] not in eligible:
            return True
        changed = store.db.execute(f"UPDATE {table} SET state='retrying',error=? WHERE id=? AND state=?",
                                   (str(error)[:500], job['id'], job["state"])).rowcount
        if not changed:
            return True
        if table == 'jobs':
            store.db.execute("INSERT OR IGNORE INTO jobs(id,source_id,source_revision,state,input,attempt) VALUES(?,?,?,'pending',?,?)",(identity,job['source_id'],job['source_revision'],job['input'],job['attempt']+1))
        else:
            payload = json.loads(job["input"])
            if not provider_resume:
                payload.pop("manual_requested_at", None)
            if payload.get("daily"):
                snapshot = payload.setdefault("snapshot_id", job["id"])
                payload["resume_after"] = job["checkpoint_page"]
                store.db.execute("UPDATE daily_review_pages SET seen=0 WHERE review_id=? AND seen=1 AND page>?",
                                 (snapshot, job["checkpoint_page"]))
            payload["retry_of"] = job["id"]
            payload["retry_after"] = 0 if provider_resume else time.time() + (300 if job["attempt"] == 0 else 900)
            store.db.execute("""INSERT INTO memory_reviews(id,kind,input,attempt,checkpoint_page)
                VALUES(?,?,?,?,?)""", (identity, job["kind"], canonical(payload), job["attempt"] + (0 if provider_resume else 1), job["checkpoint_page"]))
    return True
