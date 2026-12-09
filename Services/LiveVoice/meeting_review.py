"""Durable, read-only meeting reviews on the Mac. A voice call can end at any time."""

import datetime
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from send_invitation import NoRedirect

logger = logging.getLogger(__name__)
WAIT_FOR_TRANSCRIPT = 120


def display_time(epoch):
    return (
        datetime.datetime.fromtimestamp(epoch).astimezone().strftime("%m月%d日 %H:%M")
    )


def read_options(data, hint, question, now):
    from context_store import ContextStore, natural_groups

    store = ContextStore(data / "context")
    try:
        date = datetime.datetime.fromtimestamp(now).date()
        days_ago = 2 if "前天" in question else 1 if "昨天" in question else 0
        latest = bool(
            re.search(
                r"(?:最近|最新|最后)(?:的)?(?:一次|一段|一场|那段|那次|一份|有录音|有转录)",
                question,
            )
        )
        if days_ago or "今天" in question:
            day = date - datetime.timedelta(days=days_ago)
            lower = datetime.datetime.combine(day, datetime.time()).timestamp()
            upper = min(
                now,
                datetime.datetime.combine(
                    day + datetime.timedelta(days=1), datetime.time()
                ).timestamp(),
            )
        else:
            lower, upper = (0 if latest else now - 4 * 3600), now
        # Lists of transcript groups are derived locally. Only the selected group goes to the model.
        candidates = []
        for rec in store.list_sources_in_window(since=lower, until=upper, limit=50)[
            "items"
        ]:
            sid = rec["id"]
            if store.db.execute(
                "SELECT 1 FROM memory_exclusions WHERE source_id=?", (sid,)
            ).fetchone():
                continue
            row = store.source(sid)
            payload = json.loads(row["payload"])
            spans = [s for s in payload["spans"] if lower <= s["recorded_at"] <= upper]
            for group in natural_groups(
                sorted(spans, key=lambda s: s["recorded_at"]), 0
            ):
                start = group["recorded_at"]
                end = min(upper, max(group["end_at"], start + 1) + 299)
                text = " ".join(group["texts"])
                topic = re.sub(
                    r"刚才|刚刚|最近|昨天|今天|前天|上次|那场|这场|会议|那次|的会|这次",
                    "",
                    hint,
                ).strip(" 的，。")
                candidates.append(
                    (
                        bool(len(topic) >= 2 and topic in text),
                        {
                            "source": sid,
                            "generation": row["generation"],
                            "from": start,
                            "until": end,
                            "label": f"{display_time(start)} 的录音",
                            "preview": text[:36],
                            "named_match": bool(len(topic) >= 2 and topic in text),
                        },
                    )
                )
        candidates.sort(key=lambda pair: pair[1]["from"], reverse=True)
        matched = [c for hit, c in candidates if hit]
        options = matched or [c for _, c in candidates]
        generic_latest = re.fullmatch(
            r"(?:刚才|刚刚|最近|最新|最后|上|一次|一段|一场|那段|那次|已有|有|的|转录|录音|会议|会|[，。\s])+",
            hint,
        )
        if latest and (matched or generic_latest):
            return [dict(x, explicit_latest=True) for x in options[:1]]
        return options[:3]
    finally:
        store.close()


def read_evidence(data, scope):
    from context_store import Conflict, ContextStore
    from transcript_speakers import classify_transcript_span

    store = ContextStore(data / "context")
    try:
        sid = scope["source"]
        if store.db.execute(
            "SELECT 1 FROM memory_exclusions WHERE source_id=?", (sid,)
        ).fetchone():
            return [], False, False
        try:
            row = store.source(sid)
        except Conflict:
            return [], False, False
        if row["generation"] != scope["generation"]:
            return [], False, False
        payload = json.loads(row["payload"])
        since, until = scope["from"], scope["until"]
        pending = any(
            r["start"] <= until and r["end"] >= since
            for r in payload.get("pending_transcription_ranges", [])
        )
        spans = sorted(
            (s for s in payload["spans"] if since <= s["recorded_at"] <= until),
            key=lambda s: s["recorded_at"],
        )
        spans = store._apply_speaker_overrides(sid, spans)
        # Bound local and model work; preserve both the original discussion and late corrections.
        partial = len(spans) > 1800
        if partial:
            spans = spans[:900] + spans[-900:]
        evidence, size = [], 0
        for span in spans:
            speaker, owner, text = classify_transcript_span(span)
            if not text:
                continue
            if size + len(text) > 96000 or len(text) > 14000:
                partial = True
                continue
            size += len(text)
            evidence.append(
                {
                    "n": len(evidence) + 1,
                    "time": display_time(span["recorded_at"]),
                    "speaker": speaker,
                    "owner": owner,
                    "text": text,
                    "citation": f"momoagent://source/{payload['session_id']}/{span['id']}?version={row['version']}&generation={row['generation']}",
                }
            )
        return evidence, pending, partial
    finally:
        store.close()


def selection(text, choices):
    for i, word in enumerate(("一", "二", "三")):
        if i < len(choices) and re.search(
            "第?[" + word + str(i + 1) + "](?:个|场|段)", text
        ):
            return choices[i]
    times = [c for c in choices if c["label"].split(" ")[1][:5] in text]
    return times[0] if len(times) == 1 else None


def stamp(evidence, pending, partial):
    stable = [
        {**e, "citation": re.sub(r"([?&])version=\d+&?", r"\1", e["citation"])}
        for e in evidence
    ]
    return hashlib.sha256(
        json.dumps(
            [stable, pending, partial], ensure_ascii=False, sort_keys=True
        ).encode()
    ).hexdigest()


class MeetingReviews:
    def __init__(self, data, gateway, mac_key, save_result):
        self.data = Path(data)
        self.path = self.data / "runtime/voice-meeting-reviews.sqlite"
        self.gateway = gateway.rstrip("/")
        parsed = urlsplit(self.gateway)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("invalid voice gateway URL")
        self.key = mac_key
        self.save_result = save_result
        self.wake = threading.Event()
        self.delivery = threading.Lock()
        with closing(self.db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS reviews(
                operation TEXT PRIMARY KEY, call_id TEXT NOT NULL, question TEXT NOT NULL, created REAL NOT NULL,
                scope TEXT, choices TEXT, status TEXT NOT NULL, result TEXT, revision TEXT, retry_at REAL DEFAULT 0,
                attempts INTEGER DEFAULT 0)""")

    def db(self):
        db = sqlite3.connect(self.path, timeout=4, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    def post(self, path, body):
        req = Request(
            self.gateway + path,
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={
                "Authorization": "Bearer " + self.key,
                "Content-Type": "application/json",
            },
        )
        with build_opener(NoRedirect()).open(req, timeout=45) as response:
            return json.load(response)

    def receipt(self, row):
        if row["status"] == "resolved":
            with closing(self.db()) as db:
                return self.receipt(
                    db.execute(
                        "SELECT * FROM reviews WHERE operation=?", (row["result"],)
                    ).fetchone()
                )
        if row["status"] == "scope":
            options = json.loads(row["choices"])
            return {
                "status": "needs_scope",
                "message": "请选一段录音："
                + "；".join(
                    f"第{i}段，{c['label']}，{c['preview']}"
                    for i, c in enumerate(options, 1)
                )
                + "。你要核对第几段？",
            }
        if row["status"] == "empty":
            return {
                "status": "no_recording",
                "message": "这个时段还没有可核对的转录。也可以告诉我核对最近一段已有转录的会议，查完回电。",
            }
        if row["status"] == "cancelled":
            return {"status": "cancelled", "message": "这次会议核对已取消。"}
        if row["status"] == "failed":
            return {
                "status": "failed",
                "message": "这次核对未能完成，详情已保存在聊天里。",
            }
        return {
            "status": "accepted",
            "run_id": row["operation"],
            "meeting": json.loads(row["scope"])["label"],
            "message": "接到了，我去核对"
            + json.loads(row["scope"])["label"]
            + "，查完给你回电。",
        }

    def cancel(self, call):
        with self.delivery, closing(self.db()) as db:
            rows = db.execute("""SELECT operation,call_id FROM reviews WHERE status IN ('queued','deliver','scope')
                                 ORDER BY created DESC""").fetchall()
            same = [row for row in rows if row["call_id"] == call]
            choices = same or rows
            if len(choices) != 1:
                return {
                    "message": "目前没有待取消的会议核对。"
                    if not choices
                    else "有多项会议核对，本次无法确定要取消哪一项。"
                }
            db.execute(
                "UPDATE reviews SET status='cancelled' WHERE operation=?",
                (choices[0]["operation"],),
            )
        return {"message": "这次会议核对已取消。"}

    def admit(self, body):
        operation, call = str(uuid.UUID(body["operation"])), str(uuid.UUID(body["id"]))
        question, hint = body["question"], body["hint"]
        if (
            not isinstance(question, str)
            or not 0 < len(question) <= 4000
            or not isinstance(hint, str)
            or len(hint) > 160
        ):
            raise ValueError("invalid review request")
        with closing(self.db()) as db:
            existing = db.execute(
                "SELECT * FROM reviews WHERE operation=?", (operation,)
            ).fetchone()
            if existing:
                if existing["call_id"] != call or existing["question"] != question:
                    raise ValueError("operation conflict")
                return self.receipt(existing)
            now = time.time()
            db.execute("BEGIN IMMEDIATE")
            if body.get("parent"):
                parent = db.execute(
                    "SELECT * FROM reviews WHERE operation=? AND call_id=?",
                    (str(uuid.UUID(body["parent"])), call),
                ).fetchone()
                if parent and parent["status"] == "resolved":
                    child = db.execute(
                        "SELECT * FROM reviews WHERE operation=?", (parent["result"],)
                    ).fetchone()
                    return self.receipt(child)
                if not parent or parent["status"] != "scope":
                    raise ValueError("unknown scope")
                choices = json.loads(parent["choices"])
                scope = selection(question, choices) or next(
                    (
                        c
                        for c in choices
                        if hint == c["label"] and c["label"] in question
                    ),
                    None,
                )
            else:
                choices = read_options(self.data, hint, question, now)
                generic = bool(
                    re.fullmatch(
                        r"(?:刚才|刚刚|最近|今天|昨天|前天|刚结束|那场|这场|那次|这次|的|会议|开会|会|录音|核对|里|中|上|[，。\s])+",
                        hint,
                    )
                )
                scope = (
                    choices[0]
                    if len(choices) == 1
                    and (
                        generic
                        or choices[0].get("explicit_latest")
                        or choices[0].get("named_match")
                    )
                    else None
                )
            state = "queued" if scope else ("scope" if choices else "empty")
            db.execute(
                "INSERT OR IGNORE INTO reviews(operation,call_id,question,created,scope,choices,status) VALUES(?,?,?,?,?,?,?)",
                (
                    operation,
                    call,
                    question,
                    now,
                    json.dumps(scope),
                    json.dumps(choices, ensure_ascii=False),
                    state,
                ),
            )
            row = db.execute(
                "SELECT * FROM reviews WHERE operation=?", (operation,)
            ).fetchone()
            if row["call_id"] != call or row["question"] != question:
                raise ValueError("operation conflict")
            if body.get("parent") and scope:
                db.execute(
                    "UPDATE reviews SET status='resolved',result=? WHERE operation=?",
                    (operation, body["parent"]),
                )
            db.commit()
        self.wake.set()
        return self.receipt(row)

    def summarize(self, row, evidence, pending, partial):
        def findings(page):
            inputs = [
                {**{k: v for k, v in e.items() if k != "citation"}, "n": i}
                for i, e in enumerate(page, 1)
            ]
            response = self.post("/v1/reviews/analyze", {"spans": inputs})
            return [
                {"text": item["text"], "refs": [page[n - 1]["n"] for n in item["refs"]]}
                for item in response["items"]
            ]

        items, page, size, pages = [], [], 0, 0
        for span in evidence:
            if page and (len(page) >= 150 or size + len(span["text"]) > 14000):
                items.extend(findings(page))
                page, size, pages = [], 0, pages + 1
            page.append(span)
            size += len(span["text"])
        if page:
            items.extend(findings(page))
        if pages and items:
            cited = sorted({n for item in items for n in item["refs"]})
            # Consolidate across pages against the original words, in chronological order.
            chosen, size = [], 0
            for n in reversed(cited):
                span = evidence[n - 1]
                if len(chosen) >= 150 or size + len(span["text"]) > 14000:
                    partial = True
                    break
                chosen.append(span)
                size += len(span["text"])
            items = findings(list(reversed(chosen)))
        lines, facts, excerpts = [], [], []
        for item in items:
            refs = [evidence[n - 1] for n in dict.fromkeys(item["refs"])]
            text = item["text"]
            if not any(ref["owner"] is True for ref in refs):
                text = "归属待核实：" + text
            facts.append(text)
            lines.append(
                text
                + " "
                + " ".join(f"[{r['time']} 原话]({r['citation']})" for r in refs)
            )
            for r in refs:
                excerpts.append(
                    f"{r['time']}，{r['speaker'] or '说话人待确认'}：{r['text'][:280]}"
                )
        if not lines:
            facts = [
                "在已核对的转录里，我没找到能确认的交付承诺。"
                if evidence
                else "这段录音已不可用，没有可以核对的原话。"
            ]
            lines = facts.copy()
        note = "部分分片仍在转录。" if pending else ""
        if partial:
            note += "本次只覆盖了该时段的一部分原文。"
        opening = ("会议核对好了。" + note + facts[0])[:155]
        return {
            "opening": opening,
            "chat": "\n\n".join(lines + ([note] if note else [])),
            "context": (
                "核对范围："
                + json.loads(row["scope"])["label"]
                + "。"
                + note
                + "\n"
                + "\n".join(facts)
                + "\n来源原话：\n"
                + "\n".join(dict.fromkeys(excerpts))
            )[:2350],
        }

    def context(self, run):
        with closing(self.db()) as db:
            row = db.execute(
                "SELECT * FROM reviews WHERE operation=? AND status IN ('deliver','done') AND result IS NOT NULL",
                (run,),
            ).fetchone()
        if not row:
            raise ValueError("unknown review")
        evidence, pending, partial = read_evidence(self.data, json.loads(row["scope"]))
        if stamp(evidence, pending, partial) != row["revision"]:
            return {
                "opening": "这场会议的转录已更新，需要重新核对。",
                "context": "原核对结果的引用已变化，请告知用户重新核对。",
            }
        result = json.loads(row["result"])
        return {"opening": result["opening"], "context": result["context"]}

    def step(self):
        with closing(self.db()) as db:
            row = db.execute(
                "SELECT * FROM reviews WHERE status IN ('queued','deliver') AND retry_at<=? ORDER BY created LIMIT 1",
                (time.time(),),
            ).fetchone()
            if not row:
                return False
            run = row["operation"]
            try:
                evidence, pending, partial = read_evidence(
                    self.data, json.loads(row["scope"])
                )
                revision = stamp(evidence, pending, partial)
                if row["status"] == "queued" or revision != row["revision"]:
                    if pending and time.time() < row["created"] + WAIT_FOR_TRANSCRIPT:
                        db.execute(
                            "UPDATE reviews SET retry_at=? WHERE operation=?",
                            (time.time() + 5, run),
                        )
                        return True
                    result = self.summarize(row, evidence, pending, partial)
                    db.execute(
                        "UPDATE reviews SET status='deliver',result=?,revision=?,retry_at=0 WHERE operation=? AND status IN ('queued','deliver')",
                        (json.dumps(result, ensure_ascii=False), revision, run),
                    )
                    return True
                result = json.loads(row["result"])
                with self.delivery:
                    if (
                        db.execute(
                            "SELECT status FROM reviews WHERE operation=?", (run,)
                        ).fetchone()[0]
                        != "deliver"
                    ):
                        return True
                    self.save_result(run, result["chat"])
                    self.post(
                        "/v1/invitations",
                        {
                            "id": run,
                            "origin_call": row["call_id"],
                            "reason": "会议承诺核对完成",
                            "opening": "会议核对好了。",
                            "context": "会议核对结果已保存在 Mac。",
                        },
                    )
                    db.execute(
                        "UPDATE reviews SET status='done' WHERE operation=?", (run,)
                    )
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                sqlite3.Error,
            ) as error:
                if row["status"] == "queued" and row["attempts"] >= 4:
                    self.save_result(
                        run,
                        "会议承诺核对未能完成：资料或分析服务暂时不可用，请稍后重新交办。",
                    )
                    db.execute(
                        "UPDATE reviews SET status='failed' WHERE operation=? AND status='queued'",
                        (run,),
                    )
                    return True
                logger.warning("Voice review retry: %s", type(error).__name__)
                db.execute(
                    "UPDATE reviews SET attempts=attempts+1,retry_at=? WHERE operation=?",
                    (time.time() + min(60, 2 ** min(6, row["attempts"] + 1)), run),
                )
        return True

    def work(self):
        while True:
            self.wake.clear()
            try:
                if self.step():
                    continue
                with closing(self.db()) as db:
                    deadline = db.execute(
                        "SELECT min(retry_at) FROM reviews WHERE status IN ('queued','deliver')"
                    ).fetchone()[0]
                self.wake.wait(
                    None if deadline is None else max(0, deadline - time.time())
                )
            except (sqlite3.Error, OSError):
                logger.exception("Voice review database unavailable")
                self.wake.wait(5)
