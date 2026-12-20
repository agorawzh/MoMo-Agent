"""Paired synthetic visual-prefix benchmark for Dive.

The default run is offline and only validates the benchmark contract. Live mode
is deliberately restricted to the local Qwen/vLLM service. It never saves
screenshots, prompts, model text, tool arguments, or clipboard values.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import re
from pathlib import Path
import random
import statistics
import sys
import textwrap
import time
import uuid
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "Services/LiveVoice")]
os.environ.setdefault("LOGURU_LEVEL", "ERROR")

import computer_agent
import vision_cache


ENDPOINT = "http://127.0.0.1:17864/v1/chat/completions"
METRICS_URL = "http://127.0.0.1:17864/metrics"
MODEL = "Qwen4-35B-A3B-FP8"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())
TASK = "只读检查当前最新画面上方的 SCREEN 编号。只调用一次 computer，commands 为 done 后接该数字。不要执行操作。"
AGENT_SWIFT = ROOT / "Vendor/OpenDive/Sources/DiveKit/Agent/Agent.swift"
COMMAND_SWIFT = ROOT / "Vendor/OpenDive/Sources/DiveKit/Commands/Command.swift"


def _triple_literal(path, marker):
    source = path.read_text()
    start = source.index(marker)
    opening = source.index('"""', start) + 3
    closing = source.index('"""', opening)
    block = source[opening:closing]
    if block.startswith("\n"):
        block = block[1:]
    return textwrap.dedent(block).rstrip("\n")


def _system_prompt():
    reference = _triple_literal(COMMAND_SWIFT, "public static let reference =")
    prompt = _triple_literal(AGENT_SWIFT, "public static func systemPrompt() -> String {")
    return prompt.replace(r"\(CommandParser.reference)", reference)


SYSTEM = _system_prompt()


def _valid_live_url(url, *, metrics=False):
    return url == (METRICS_URL if metrics else ENDPOINT)


def _jpeg(variant=0, elements=()):
    image = Image.new("RGB", (1440, 900), ("#f3f4f6", "#eef7f0", "#f7f0ee")[variant % 3])
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 40, 1400, 120), fill=("#1f2937", "#14532d", "#7c2d12")[variant % 3])
    draw.text((70, 52), "SYNTHETIC SCREEN " + str(variant), fill="white", font_size=46)
    for item in elements:
        x, y = round(item["x"] * 1.44), round(item["y"] * .9)
        draw.rectangle((x, y, x + 144, y + 36), fill="#dbeafe", outline="#2563eb", width=2)
        draw.text((x + 6, y + 9), item["title"], fill="#1e3a8a", font_size=15)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=80)
    return base64.b64encode(out.getvalue()).decode("ascii")


def _frame(count, *, offset=0, variant=0):
    token = "frame-" + uuid.uuid4().hex
    elements = []
    roles = ("AXButton", "AXRow", "AXTextField")
    for n in range(1, count + 1):
        role = roles[(n + offset) % len(roles)]
        x = 40 + ((n - 1) % 8) * 115
        y = 140 + ((n - 1) // 8) * 70
        element = {"n": n, "role": role, "x": x, "y": y, "w": 100, "h": 40,
                   "enabled": n % 7 != 0, "title": "Item " + str(100 + (n * 13 + variant) % 97)}
        if role == "AXTextField":
            element["value"] = "synthetic value"
        elements.append(element)
    ax = {"table": token, "frame_seq": 0, "frame": [1000, 1000], "elements": elements,
          "truncated": False, "fields_complete": True, "focused": 1 if count else 0}
    return _jpeg(variant, elements), {"frame": token, "ax": ax, "focus": "other", "context": "Frontmost app: Synthetic."}


def _image(jpeg, image_id, *, uuid_only=False):
    frame = {"jpeg": jpeg, "image_uuid": image_id} if uuid_only else {
        "jpeg": jpeg, "upload_uuid": image_id}
    return computer_agent.decision_image(frame)


def _request(system, image, text, *, previous_image=None, pair_prefix=False, ax_prefix=""):
    return computer_agent.vision_request(system, image, text, previous_image=previous_image,
                                         pair_prefix=pair_prefix, ax_prefix=ax_prefix)


def _ax_prefix(event):
    return vision_cache.ax_prefix(event)


def _cases():
    rows = [
        {"name": "single_cold", "pair": "single", "warm": False},
        {"name": "single_warm", "pair": "single", "warm": True},
        {"name": "dual_default", "pair": "dual", "warm": True, "pair_prefix": False},
        {"name": "dual_prefix", "pair": "dual", "warm": True, "pair_prefix": True},
    ]
    for count in (16, 32, 64):
        for mode in ("default", "prefix"):
            rows.append({"name": "ax%d_%s" % (count, mode), "pair": "ax%d" % count,
                         "warm": True, "controls": count, "ax_prefix": mode == "prefix"})
    return rows


def _parse_tool_response(response, expected=None):
    message = response.get("message") if isinstance(response, dict) else None
    if not isinstance(message, dict):
        message = {}
    calls = message.get("tool_calls")
    try:
        # Parse just as the gateway does. Never execute or store the command.
        command = computer_agent.parse_commands(message)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        command = ""
    done_only = bool(re.fullmatch(r"done [^\n]+", command))
    return {"tool_call": bool(calls), "arguments_valid": bool(command),
            "done_only": done_only, "correct": done_only and command == f"done {expected}"}


def _usage(response):
    usage = response.get("usage") if isinstance(response, dict) else None
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    return {"prompt_tokens": usage.get("prompt_tokens") or usage.get("input_tokens"),
            "cached_tokens": (details.get("cached_tokens") if isinstance(details, dict) else None),
            "output_tokens": usage.get("completion_tokens") or usage.get("output_tokens")}


def _json_request(body, timeout):
    request = Request(ENDPOINT, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with HTTP.open(request, timeout=timeout) as response:
        return json.loads(response.read())


def _metrics(url, timeout):
    try:
        request = Request(url, headers={"Accept": "text/plain"})
        with HTTP.open(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    names = {
        "prefix_cache_hits": "vllm:prefix_cache_hits_total",
        "prefix_cache_queries": "vllm:prefix_cache_queries_total",
        "ttft_sum": "vllm:time_to_first_token_seconds_sum",
        "ttft_count": "vllm:time_to_first_token_seconds_count",
        "queue_time_sum": "vllm:request_queue_time_seconds_sum",
        "queue_time_count": "vllm:request_queue_time_seconds_count",
        "prefill_time_sum": "vllm:request_prefill_time_seconds_sum",
        "prefill_time_count": "vllm:request_prefill_time_seconds_count",
        "num_requests_running": "vllm:num_requests_running",
        "num_requests_waiting": "vllm:num_requests_waiting",
    }
    lookup = {metric: key for key, metric in names.items()}
    values = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2 or not parts[0].startswith("vllm:"):
            continue
        name = parts[0].split("{", 1)[0]
        raw = parts[1]
        key = lookup.get(name)
        if key is None:
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        values[key] = values.get(key, 0.0) + value
    if not values:
        return None
    values["queue"] = {"running": values.pop("num_requests_running", None),
                       "waiting": values.pop("num_requests_waiting", None)}
    return values


def _queue_busy(snapshot):
    return any(value for value in (snapshot or {}).get("queue", {}).values())


def _delta(before, after):
    if not before or not after:
        return None
    diff = {k: after[k] - before[k] for k in before.keys() & after.keys() if k != "queue"}
    valid = (diff.get("queue_time_count") == diff.get("prefill_time_count") == 1
             and not _queue_busy(before) and not _queue_busy(after)
             and all(v >= 0 for v in diff.values()))
    def ms(key):
        if valid and key + "_sum" in diff and diff.get(key + "_count") == 1:
            return round(diff[key + "_sum"] * 1000, 3)
    return {"prefix_cache_hits": diff.get("prefix_cache_hits") if valid else None,
            "prefix_cache_queries": diff.get("prefix_cache_queries") if valid else None,
            "queue_wait_ms": ms("queue_time"), "prefill_ms": ms("prefill_time"), "ttft_ms": ms("ttft"),
            "queue_time_count": diff.get("queue_time_count"), "prefill_time_count": diff.get("prefill_time_count"),
            "request_samples_valid": valid}


def _body(messages, max_tokens):
    return dict(model=MODEL, messages=messages, stream=False, temperature=0, max_tokens=max_tokens,
                reasoning_effort="none", tools=[computer_agent.TOOL], tool_choice="required",
                parallel_tool_calls=False)


def _requests(case, variant):
    jpeg, event = _frame(case.get("controls", 0), variant=variant)
    dual = case["pair"] == "dual"
    prefix = _ax_prefix(event) if case.get("ax_prefix") else ""
    task = TASK
    if case.get("controls"):
        task = ("只读检查最新画面上方的 SCREEN 编号及控件 #5 的 Item 数字。"
                "只调用一次 computer，commands 为 done 后接这两个数字，用空格分开。不要执行操作。")
    task += computer_agent.control_suffix(event, prefixed=bool(prefix))
    image_id = uuid.uuid4().hex
    warm = None
    source = _jpeg(variant + 1) if dual else jpeg
    if case["warm"]:
        warm = _request(SYSTEM, _image(source, image_id), "等待本轮指令。", ax_prefix=prefix)
    previous = _image(source, image_id, uuid_only=case["warm"]) if dual else None
    current = _image(jpeg, uuid.uuid4().hex if dual else image_id, uuid_only=case["warm"] and not dual)
    formal = _request(SYSTEM, current, task, previous_image=previous,
                      pair_prefix=case.get("pair_prefix", False), ax_prefix=prefix)
    return warm, formal


def _run_case(case, round_number, order, args):
    variant = round_number + 10
    warm, formal = _requests(case, variant)
    row = dict(case=case["name"], pair=case["pair"], round=round_number, order=order,
               simulated=not args.live, warm_ms=None, formal_ms=None, usage=None, parse=None)
    if not args.live:
        return row
    before = _metrics(args.metrics_url, args.timeout)
    for name, messages, cap in (("warm", warm, 1), ("formal", formal, args.max_tokens)):
        if messages is None:
            continue
        if not before or None in before["queue"].values():
            row["excluded"] = "missing_metrics"
            return row
        if _queue_busy(before):
            row["excluded"] = "queue_busy"
            return row
        start = time.perf_counter()
        try:
            response = _json_request(_body(messages, cap), args.timeout)
        except (OSError, ValueError) as exc:
            row["excluded"] = name + "_" + type(exc).__name__
            return row
        row[name + "_ms"] = round((time.perf_counter() - start) * 1000, 3)
        after = _metrics(args.metrics_url, args.timeout)
        delta = _delta(before, after)
        row[name + "_metrics"] = delta
        if not delta or not delta["request_samples_valid"] or None in after["queue"].values():
            row["excluded"] = "shared_or_reset_counters"
            return row
        before = after
    row["usage"] = _usage(response)
    expected = f"{variant} {100 + (5 * 13 + variant) % 97}" if case.get("controls") else variant
    choices = response.get("choices") if isinstance(response, dict) else None
    row["parse"] = _parse_tool_response(choices[0] if isinstance(choices, list) and choices else None, expected)
    return row


def _board(index, task, old):
    """Contradictory frames, with the same user goal for both directions of a state change."""
    image = Image.new("RGB", (1440, 900), "#f7fafc")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 1440, 110), fill="#453860")
    draw.text((60, 26), "Workspace   /   Board " + str(index + 128), fill="white", font_size=42)
    selected = (index + 1 + (1 + index % 3 if old else 0)) % 4
    for n in range(4):
        x, y = 130 + n % 2 * 670, 230 + n // 2 * 310
        rect = (x, y, x + 510, y + 173)
        if n == selected:
            target = rect
        draw.rounded_rectangle(rect, radius=12, fill="#114ec7" if n == selected else "#dce4ed")
        draw.text((x + 40, y + 53), "SELECTED" if n == selected else "Card " + str(n + 1),
                  fill="white" if n == selected else "#213547", font_size=41)
    code = str(407 + index * 17 + int(old) * 116)
    label = "Code: " + code
    if task in ("complete", "pending"):
        label = "Progress: " + ("WORKING" if old == (task == "complete") else "FINISHED")
    draw.text((142, 780), label, fill="#102031", font_size=43)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return base64.b64encode(out.getvalue()).decode(), target, code


def _score_transition(task, command, target, code):
    if task == "read":
        return command == "done " + code
    if task == "complete":
        return bool(re.fullmatch(r"done [^\n]+", command))
    if task == "pending":
        return bool(re.fullmatch(r"wait \d+", command))
    point = re.fullmatch(r"click (\d+),\s*(\d+)", command)
    return bool(point and target[0] <= int(point[1])*1.44 <= target[2]
                and target[1] <= int(point[2])*.9 <= target[3])


def _transitions(args):
    # Exercise the gateway parser and its existing format retry. Only synthetic
    # images are sent, and no dispatcher or Mac connection is instantiated.
    state = "当前 Progress 如果仍为 WORKING 就 wait 500，变成 FINISHED 就 done 加一句结果。"
    tasks = {"click": "点击当前蓝色 SELECTED 卡片的中央，用 click X,Y。",
             "read": "只读取最新页面底部 Code 的数字，仅用 done 加这个数字回答。",
             "complete": state, "pending": state}
    rows = []
    for group, (task, goal) in enumerate(tasks.items()):
        for n in range(args.rounds):
            index = 24 + group * args.rounds + n
            old, _, _ = _board(index, task, True)
            new, target, code = _board(index, task, False)
            for order, enabled in enumerate((False, True) if index % 2 == 0 else (True, False), 1):
                name = task + ("_prefix" if enabled else "_default")
                row = dict(case=name, pair=task, round=n + 1, order=order, simulated=not args.live)
                rows.append(row)
                if not args.live:
                    continue
                before = _metrics(args.metrics_url, args.timeout)
                if not before or None in before["queue"].values() or _queue_busy(before):
                    row["excluded"] = "busy_or_missing_metrics"
                    continue
                ref = uuid.uuid4().hex
                event = dict(jpeg=new, system=SYSTEM, context="Frontmost app: Workspace.", focus="other",
                             previous=dict(jpeg=old, image_uuid=ref), upload_uuid=uuid.uuid4().hex,
                             _pair_prefix=enabled, _command_schema=args.command_schema)
                computer_agent.warm_image(HTTP, SYSTEM, old, ref, schema=args.command_schema)
                start = time.perf_counter()
                try:
                    command = computer_agent.commands(HTTP, event, dict(goal=goal), args.timeout)
                except (OSError, ValueError, TypeError, KeyError, IndexError):
                    command = ""
                row["formal_ms"] = round(1000 * (time.perf_counter() - start), 2)
                row["parse"] = dict(arguments_valid=bool(command), done_only=command.startswith("done "),
                                    correct=_score_transition(task, command, target, code))
    return rows


def _aggregate(rows):
    summary = []
    excluded = {(r["round"], r["pair"]) for r in rows if r.get("excluded")}
    for case in sorted({row["case"] for row in rows}):
        group = [r for r in rows if r["case"] == case and (r["round"], r["pair"]) not in excluded]
        result = dict(case=case, rounds=len(group),
                      excluded_rounds=sum(row["case"] == case for row in rows) - len(group))
        for key in ("warm_ms", "formal_ms", "ttft_ms", "queue_wait_ms", "prefill_ms",
                    "prompt_tokens", "output_tokens", "cached_tokens", "prefix_cache_hits", "prefix_cache_queries"):
            values = sorted(v for row in group if (v := row.get(key,
                (row.get("formal_metrics") or {}).get(key, (row.get("usage") or {}).get(key)))) is not None)
            if values:
                result[key] = {"p50": round(statistics.median(values), 2),
                               "p95": round(values[math.ceil(.95*len(values))-1], 2)}
        for key in ("arguments_valid", "done_only", "correct"):
            result[key] = sum(bool(row.get("parse") and row["parse"][key]) for row in group)
        summary.append(result)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="call the fixed 127.0.0.1:17864 service")
    parser.add_argument("--transitions", action="store_true",
                        help="score changed targets, readback and opposite state changes with gateway retries")
    parser.add_argument("--command-schema", action="store_true",
                        help="use the structured Dive planner for --transitions")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--jsonl", action="store_true")
    parser.add_argument("--seed", type=int, default=20261220)
    parser.add_argument("--endpoint", default=ENDPOINT)
    parser.add_argument("--metrics-url", default=METRICS_URL)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--max-tokens", type=int, default=96)
    args = parser.parse_args(argv)
    if args.command_schema and not args.transitions:
        parser.error("--command-schema requires --transitions")
    if args.rounds < 1 or args.max_tokens < 1 or args.timeout <= 0:
        parser.error("--rounds, --max-tokens and --timeout must be positive")
    if args.live and (not _valid_live_url(args.endpoint) or not _valid_live_url(args.metrics_url, metrics=True)):
        parser.error("--live only permits http://127.0.0.1:17864/v1/chat/completions and /metrics")
    cases = _cases()
    pairs = {}
    for case in ([] if args.transitions else cases):
        pairs.setdefault(case["pair"], []).append(case)
    rng = random.Random(args.seed)
    rows = _transitions(args) if args.transitions else []
    first = {name: rng.randrange(2) for name in pairs}
    for round_number in range(1, args.rounds + 1):
        for pair_name, pair_cases in pairs.items():
            pair_cases = list(pair_cases)
            if (round_number + first[pair_name]) % 2:
                pair_cases.reverse()
            for order, case in enumerate(pair_cases, 1):
                rows.append(_run_case(case, round_number, order, args))
    result = {"schema": 1, "dry_run": not args.live, "rounds": args.rounds,
              "rows": rows, "summary": _aggregate(rows)}
    text = ("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
            if args.jsonl else json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    if args.output:
        with args.output.open("x") as output:
            output.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
