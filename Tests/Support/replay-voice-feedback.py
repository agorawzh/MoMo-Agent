#!/usr/bin/env python3
"""Replay synthetic pairs or explicitly selected Mac calls against a self-hosted Qwen."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Apps/MacApp/Context"))
from voice_feedback import KINDS, MODEL, POLICIES, SCENES, VERSION, Pair, judge, response_schema


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def model_client(endpoint, *, feedback=True):
    url = urlsplit(endpoint)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("use a loopback model endpoint or local SSH forward")
    opener = build_opener(ProxyHandler({}), NoRedirect())

    def complete(messages):
        schema = (response_schema(json.loads(messages[1]["content"])["pair_id"]) if feedback else
                  {"type": "object", "properties": {"opening": {"type": "string"}},
                   "required": ["opening"], "additionalProperties": False})
        body = dict(model=MODEL, messages=messages, temperature=0, reasoning_effort="none",
                    stream=False, max_tokens=1400, response_format={"type": "json_schema",
                    "json_schema": {"name": "momo_feedback" if feedback else "momo_opening",
                                    "strict": True, "schema": schema}})
        req = Request(endpoint, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with opener.open(req, timeout=60) as res:
            choice = json.load(res)["choices"][0]
        if choice["finish_reason"] != "stop":
            raise ValueError("model output unfinished")
        return choice["message"]["content"]
    return complete


def fixture_rows(path):
    seen = set()
    for line in path.read_text().splitlines():
        row = json.loads(line)
        key = row["id"]
        if (key in seen or row["scene"] not in SCENES or row["kind"] not in KINDS
                or (row["policy"] is not None and row["policy"] not in POLICIES)
                or (row["kind"] == "preference") != (row["policy"] is not None)):
            raise ValueError("invalid fixture")
        seen.add(key)
        yield Pair(key, row["assistant"], row["user"], row["scene"]), row


def archive_rows(path, calls):
    # Keep role boundaries and order within each call. Never join consecutive calls.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for index, call in enumerate(dict.fromkeys(calls), 1):
            rows = db.execute(
                "SELECT seq,role,content,created_at FROM messages WHERE source_session=? "
                "ORDER BY created_at,seq", ("voice:" + call,))
            previous = None
            count = 0
            for row in rows:
                if (row[1] == "user" and previous and previous[1] == "assistant"
                        and previous[3] < row[3] and previous[2] and row[2]):
                    count += 1
                    # Local reference only. The model receives an ordinal, never DB keys.
                    yield Pair(f"c{index}-p{count}", previous[2], row[2]), {
                        "source": f"{previous[0]}/{row[0]}"}
                previous = row
            if not count:
                raise ValueError(f"selected call {index} has no ordered feedback pairs")


def keyword_promotion(text):
    return bool(re.search("以后|下次|下回|每次|每回|往后|之后", text))


def cell(text):
    return str(text).replace("|", "｜").replace("\n", " ")


def run(rows, complete):
    details, results = [], []
    totals = dict(total=0, valid=0, retried=0, labeled=0, correct=0, positives=0, wrong_preference=0, false_promotions=0,
                  missed=0, baseline_false=0, baseline_missed=0, promoted=0)
    for pair, expected in rows:
        totals["total"] += 1
        result = None
        failure = ""
        try:
            result = judge(pair, complete)
            totals["valid"] += 1
            totals["retried"] += result["attempts"] > 1
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            failure = f"无效结果 ({type(exc).__name__})"
        inferred = result["kind"] if result else "invalid"
        policy = result["policy"] if result else None
        promoted = inferred == "preference"
        totals["promoted"] += promoted
        baseline = keyword_promotion(pair.user)
        label = "待人工复核"
        if "kind" in expected:
            label = f"{expected['kind']} / {expected['policy'] or '—'}"
            positive = expected["kind"] == "preference"
            totals["labeled"] += 1
            totals["positives"] += positive
            totals["false_promotions"] += promoted and not positive
            totals["missed"] += positive and not promoted
            if positive and promoted and (policy != expected["policy"] or result["scene"] != pair.scene):
                totals["wrong_preference"] += 1
            totals["baseline_false"] += baseline and not positive
            totals["baseline_missed"] += positive and not baseline
            totals["correct"] += (expected["kind"] == inferred and expected["policy"] == policy
                                  and (not positive or result["scene"] == pair.scene))
        if result:
            results.append(result)
        reason = result["reason"] if result else failure
        details.append("| " + " | ".join(map(cell, (pair.key, expected.get("source", "—"), pair.assistant,
                       pair.user, label, inferred, policy or "—", result["scene"] if result else "—",
                       "晋升" if baseline else "跳过", reason))) + " |")
    if not totals["total"]:
        raise ValueError("no feedback pairs")
    return totals, details, results


def callback_replay(results, complete):
    from momo_memory import MoMoMemory
    with tempfile.TemporaryDirectory(prefix="momo-feedback-sim-") as temp:
        store = MoMoMemory(Path(temp) / "memories")
        note = "LEARNINGS.md"
        lines = []
        checked = set()
        facts = {"交付物": "初稿", "对象": "小陈", "交付日期": "周五"}
        for result in results:
            policy = result["policy"]
            if result["scene"] != "meeting_callback" or policy not in {"date_first", "person_first"}:
                continue
            entry = f"# 会议核对回拨\n\n{policy}\n\n{result['candidate']}\n\n用户原话：{result['quote']}"
            saved = store.write_notebook(path=note, content=entry)
            if not saved["success"]:
                raise ValueError("sandbox notebook write failed")
            current = MoMoMemory(Path(temp) / "memories").read_notebook(path=note)["content"]
            messages = [{"role": "system", "content": "你是 MoMo。现在发起会议核对回拨。依据已核实的事实，"
                         "结合用户的开场偏好，直接用一句口语交代交付物、对象、日期。原样保留专名与日期。"
                         '只输出 JSON {"opening":"实际要说的第一句话"}。'},
                        {"role": "user", "content": json.dumps(
                            {"已核实": facts,
                             "Mac记忆": current}, ensure_ascii=False)}]
            opening = json.loads(complete(messages))["opening"]
            has_facts = all(fact in opening for fact in ("小陈", "周五", "初稿"))
            matches = has_facts and ((opening.index("周五") < opening.index("小陈")) == (policy == "date_first"))
            persisted = current.splitlines()[2]
            if persisted == "date_first":
                first = "{交付日期}要交{交付物}，收件人是{对象}。".format_map(facts)
            elif persisted == "person_first":
                first = "你答应{对象}，{交付日期}给{交付物}。".format_map(facts)
            else:
                raise ValueError("unknown saved opening preference")
            checked.add(persisted)
            lines.append(f"- {result['pair_id']} · 按记忆排好的首句「{first}」；"
                         f"自由生成「{opening}」；自由生成的字段顺序{'吻合' if matches else '不符'}。")
        return lines, checked == {"date_first", "person_first"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--input", type=Path)
    group.add_argument("--call", action="append", metavar="CALL_ID")
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--simulate-callback", action="store_true")
    parser.add_argument("--endpoint", default=os.environ.get("MOMO_FEEDBACK_ENDPOINT",
                        "http://127.0.0.1:17864/v1/chat/completions"))
    args = parser.parse_args()
    if bool(args.archive) != bool(args.call):
        parser.error("--archive and --call must be supplied together")
    if args.report.exists():
        parser.error("choose a new report path")
    rows = archive_rows(args.archive, args.call) if args.call else fixture_rows(args.input)
    complete = model_client(args.endpoint)
    totals, details, results = run(rows, complete)
    lines = ["# 通话反馈回放", "", f"模型 `{MODEL}`，提示版本 `{VERSION}`。", "",
             json.dumps(totals), "", "| 编号 | 归档消息 | 助手 | 用户原话 | 预期 | 分类 | 策略 | 场景 | 关键词 | 依据 |",
             "|---|---|---|---|---|---|---|---|---|---|", *details]
    passed = (totals["total"] == totals["valid"] and not totals["false_promotions"]
              and not totals["missed"] and not totals["wrong_preference"])
    if args.simulate_callback:
        openings, ok = callback_replay(results, model_client(args.endpoint, feedback=False))
        lines.extend(["", "## 同一份合成结果的回拨开场", "", *openings])
        passed = passed and ok
    with private_output(args.report) as stream:
        stream.write("\n".join(lines) + "\n")
    print(json.dumps(totals))
    return 0 if passed else 1


def private_output(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
