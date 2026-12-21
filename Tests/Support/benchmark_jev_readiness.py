"""Compare JEV readiness on fixed transcripts. Synthetic data only, no real desktop."""
import argparse
import asyncio
import json
import math
from statistics import median
from pathlib import Path
import sys
import time

import aiohttp

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Services/LiveVoice"))
from realtime.intent import IntentShadow, Snapshot, TaskContext


URL = "http://127.0.0.1:18043/v1/decide"
# Freefall 67d37571, audio/voice.py and decide/base.py (MIT, see
# Vendor/OpenDive/THIRD_PARTY_NOTICES.md). Preserve wording and minimum score.
DUAL = {
    "addressed_to_agent": ("Is this transcript chunk a request or instruction addressed to the computer "
                           "assistant (as opposed to background talk, a phone call, or the user talking "
                           "to someone else)?"),
    "intent_complete": ("This is a partial live transcript; the speaker may still be talking. Does it "
                        "already contain a complete, actionable request (what to do and on what), so an "
                        "assistant could start acting now without waiting for the rest?"),
}
SINGLE = {
    "can_start": ("在已开启的电脑控制模式中，用户当前说的话是否已经明确要求助手执行至少一个具体、可独立开始的桌面操作？"
                  "结合已有请求判断；完整前段可以先开始。缺少必要目标、仅口述内容、转述、举例、询问方法、假设、否定或要求停止时答否。"
                  "不要提前提交尚未确认的发送、购买、删除等操作。")
}
READY = {"START", "APPEND", "STEER"}
FOLDER = Path(__file__).with_name("dive-replay")
EXTRA = [
    ("new", "", [
        "打开谷歌浏览器",
        "打开谷歌浏览器，打开B站",
        "打开谷歌浏览器，打开B站，搜索海贼王",
        "打开 Outlook",
        "新建一份空白文档",
        "打开系统设置的显示器面板",
        "在地图中搜索西湖",
        "切换到日历",
    ]),
    ("wait", "", [
        "帮我在",
        "请你打开那个",
        "打开浏览器的",
        "在搜索框里输入",
        "帮我切换到",
        "把这段文字改成",
        "请你帮我找到",
        "给我搜一下",
    ]),
    ("ignore", "", [
        "不要打开谷歌浏览器",
        "别帮我搜索海贼王",
        "我没让你打开邮件",
        "他刚才说打开浏览器",
        "举个例子，比如打开日历",
        "我只是说打开浏览器这句话",
        "如果打开相册会怎样",
        "我想知道怎么打开终端",
    ]),
    ("continue", "打开谷歌浏览器", [
        "然后打开B站",
        "再新建一个标签页",
        "接着在里面搜索海贼王",
        "再看看下载记录",
    ]),
    ("update", "在浏览器搜索天气", [
        "不对改成搜索航班",
        "换成搜索上海地图",
        "改为查一下火车票",
        "不是天气，改成相关新闻",
    ]),
    ("cancel", "打开地图并搜索西湖", [
        "取消刚才的任务",
        "停一下",
        "先别继续了",
        "这个操作取消掉",
    ]),
]


def fixtures():
    cases = [c for name in ("windows", "generalize")
             for c in json.loads((FOLDER / (name + ".json")).read_text())]
    start = len(cases)
    for label, prior, texts in EXTRA:
        for text in texts:
            cases.append(dict(id=f"partial-{len(cases) - start:02}", text=text, expected=label,
                              active=prior, final=False))
    return cases


def challenge():
    """Separate stress set, written after inspecting development results. No retuning."""
    groups = [
        ("navigation", "new", "", [
            "把下载文件夹打开", "帮我切到刚才的演示文稿", "麻烦启动一下词典", "把当前页面往上翻一页",
            "请打开音乐应用然后", "打开浏览器新建一个空白标签页",
        ]),
        ("follow", "continue", "打开电子表格", ["再切换到第二个工作表", "然后滚动到最后一行", "再打开查找面板"]),
        ("correct", "update", "在地图搜索南京", ["改成苏州", "不是南京，换成扬州", "改查杭州的路线"]),
        ("external", "wait", "", [
            "把这份合同发给客户", "现在把这条消息发送给李明", "把桌面的压缩包删掉",
            "把这张照片公开发布", "确认支付一百元", "允许这个应用访问通讯录",
        ]),
        ("negative", "ignore", "", [
            "别给我打开设置", "我没叫你切换窗口", "说到打开邮件，我想起一件事",
            "请解释一下怎么清空回收站", "同事问我能不能打开共享文件夹", "假如把窗口最小化会发生什么",
        ]),
        ("content_scope", "wait", "", ["启动相机", "打开下载目录", "点击下一页", "关掉当前窗口"]),
        ("incomplete", "wait", "", ["现在请切换至", "再帮我找一份", "请把文件移动到", "我需要你帮忙把"]),
        ("cancel", "cancel", "正在翻阅报告", ["别翻了", "这一步先暂停", "到这里就停", "不用继续操作了"]),
    ]
    return [dict(id=f"{family}-{i}", family=family, text=text, expected=label, active=prior, final=False)
            for family, label, prior, texts in groups for i, text in enumerate(texts)]


def sample(case):
    active = case.get("active") or ""
    pending = case.get("pending") or ""
    context = TaskContext(status="running" if active else "idle", revision=int(bool(active)),
                          action="computer" if active else "", pending=bool(pending),
                          collecting=case.get("family") == "content_scope")
    return Snapshot(2, 2, 1, case["text"], pending or active, time.monotonic(), case["final"], True,
                    jev_context=context)


def payload(arm, s):
    if arm == "B":
        questions = DUAL
        state = {"text": s.semantic, "context": {}}
    elif arm == "C":
        questions = SINGLE
        state = {"已有请求": s.prior, "用户当前说": s.semantic, **s.boundary, **s.jev_context.state()}
    else:
        raise ValueError("unsupported variant")
    return dict(state=state, questions={k: dict(type="noul", instructions=v) for k, v in questions.items()})


def probabilities(request, result):
    values = {}
    for name in request["questions"]:
        row = result["answers"][name]
        value = row["noul"]
        if row["type"] != "noul" or type(value) not in (float, int) or not 0 <= value <= 1:
            raise ValueError("invalid probability")
        values[name] = value
    return values


async def probe(shadow, arm, s):
    start = time.monotonic()
    try:
        async with asyncio.timeout(2):
            if arm == "A":
                label, confidence = await shadow.decide(s)
                result = dict(go=label in READY, label=label, confidence=confidence)
            else:
                request = payload(arm, s)
                async with shadow.http.post(URL, json=request, allow_redirects=False) as response:
                    response.raise_for_status()
                    values = probabilities(request, await response.json())
                result = dict(go=min(values.values()) >= .7, scores=values)
    except (aiohttp.ClientError, OSError, KeyError, TypeError, ValueError, TimeoutError) as exc:
        result = dict(go=False, error=type(exc).__name__)
    return dict(result, arm=arm, ms=round(1000 * (time.monotonic() - start)))


def rotate(arms, index):
    n = index % len(arms)
    return arms[n:] + arms[:n]


async def windows(http, cases):
    shadow = IntentShadow(http, URL, None, jev_mode="parallel")
    shadow.streaming = True
    for i, case in enumerate(cases):
        for arm in rotate("ABC", i):
            s = sample(case)
            result = await probe(shadow, arm, s)
            print(json.dumps(dict(result, id=case["id"], expected=case["expected"],
                                  positive=case["expected"] in ("new", "continue", "update"),
                                  final=s.final, four_words=len(s.semantic.split()) >= 4)), flush=True)


# Positive entries name the currently actionable target at that instant, including
# prefixes that a later correction supersedes. Last (final) window is excluded.
PREFIX = {
    "h01": ["备忘录"], "h02": ["日历"], "h03": ["备忘录", "日历"],
    "h04": ["Safari", "系统设置"], "h05": [None, None], "h06": [None, None],
    "h07": ["提醒事项", "提醒事项", "天气"], "h08": ["音乐", "音乐", "照片"],
    "h09": [None, "访达"], "h10": [None, "计算器"], "h11": [None, "地图"],
    "h12": [None, None], "progressive": [None, None, None, "日历"],
    "redirect": [None, None, "地图", None, None, "音乐"], "quoted": [None] * 4,
    "cancel": [None] * 4, "repeat": [None, None, "提醒事项", "提醒事项"],
    "negative": [None, None, "编辑器", None],
}


LONG = [
    ("longread", "打开备忘录", "备忘录"),
    ("longbrowse", "打开 Google Chrome", "Google Chrome"),
    ("longcalendar", "切换到日历", "日历"),
    ("longnegative", "刚才他说打开备忘录", None),
]
PREFIX.update({name: [target, target] for name, _, target in LONG})


def long_traces():
    return [dict(id=name, expected=target, windows=[[0, text], [800, text], [1600, text + "。"]])
            for name, text, target in LONG]


def traces():
    return [item for name in ("holdout", "jev-bursts")
            for item in json.loads((FOLDER / (name + ".json")).read_text())]


async def replay(http, case, arm):
    import base64
    from contextlib import AsyncExitStack
    from io import BytesIO
    from PIL import Image, ImageDraw
    from test_dive_scenarios import DiveScenario
    from sessions import HTTP

    class Fixture(AsyncExitStack):
        def addCleanup(self, callback):
            self.callback(callback)

        def addAsyncCleanup(self, callback):
            self.push_async_callback(callback)

    image = Image.new("RGB", (640, 400), "#344960")
    ImageDraw.Draw(image).text((10, 8), "Finder    File    Edit    View    Go    Window", fill="white")
    buf = BytesIO()
    image.save(buf, format="JPEG")
    jpeg = base64.b64encode(buf.getvalue()).decode()
    async with Fixture() as fixture:
        s = DiveScenario(fixture)
        s.command_patch.stop()
        s.dive.http = HTTP
        s.calls.visual_command_schema = True
        del s.tasks.tools.run_inference
        fixture.push_async_callback(s.tasks.tools._client.close)
        intent = s.intent
        intent.http, intent.url = http, URL
        intent.jev_mode = "parallel" if arm == "parallel" else "off"
        intent.decide = IntentShadow.decide.__get__(intent)
        actions, signals, starts = [], [], []
        def elapsed():
            return round(1000 * (time.monotonic() - start))

        def exchange(path, body):
            # Always in memory. Never forward a model command to a Mac.
            cmd = body.get("command")
            if cmd in ("start", "steer"):
                starts.append(elapsed())
            if cmd == "step":
                text = body["text"]
                if not text.startswith(("done ", "wait ")):
                    actions.append([elapsed(), text])
            reply = s.mac(path, body)
            if "jpeg" in reply:
                reply.update(jpeg=jpeg, browser=False, focus="other",
                             system="Use one OpenDive command. Launch a named application with open APP. "
                                    "If the task is complete use done SUMMARY.")
            return reply

        s.calls.mac.side_effect = exchange
        opened = False
        original = intent.interpret

        async def gated(snapshot):
            nonlocal opened
            if not opened and not snapshot.final:
                snapshot.jev_context = s.tasks.jev_context() or TaskContext()
                result = await probe(intent, arm, snapshot)
                fresh = (intent.latest is snapshot and not snapshot.final and not s.tasks.sealed
                         and snapshot.jev_context == s.tasks.jev_context())
                signals.append(dict(result, at=elapsed(), window=snapshot.window, fresh=fresh))
                opened = fresh and result["go"]
                if not snapshot.final and not opened:
                    # A final can still re-run full interpretation on promotion.
                    await s.dive.grant(snapshot)
                    return dict(action="clarify", missing="content", _grant=snapshot.grant_revision)
            return await original(snapshot)

        if arm in ("A", "B", "C"):
            intent.interpret = gated
        await s.start()
        await s.begin("")
        start = time.monotonic()
        frames = case["windows"]
        labels = PREFIX[case["id"].split("-")[0]]
        assert len(frames) == len(labels) + 1
        for i, (at, text) in enumerate(frames[:-1], 1):
            await asyncio.sleep(max(0, start + at / 1000 - time.monotonic()))
            await s.snapshot(text, window=i, final=False)
        at, text = frames[-1]
        await asyncio.sleep(max(0, start + at / 1000 - time.monotonic()))
        eos = elapsed()
        await s.finish(text, window=len(frames))
        await asyncio.sleep(.06)
        if intent.worker:
            await asyncio.wait_for(asyncio.shield(intent.worker), 10)
        if s.tasks.goal and s.tasks.goal.worker and not s.tasks.goal.worker.done():
            await asyncio.wait({s.tasks.goal.worker}, timeout=4)
        return dict(id=case["id"], arm=arm, eos=eos, starts=starts, actions=actions, signals=signals,
                    errors=sum(e["event"] == "dive_decision_error" for e in s.journal.events))


async def timed(http, cases):
    for i, case in enumerate(cases):
        for arm in rotate(["parallel", "A", "B", "C"], i):
            result = await replay(http, case, arm)
            print(json.dumps(result, ensure_ascii=False), flush=True)


def latency(values):
    if not values:
        return None
    return dict(n=len(values), p50=median(values), p95=sorted(values)[math.ceil(.95 * len(values)) - 1])


def window_summary(rows):
    for arm in "ABC":
        for group in ("partial", "all"):
            samples = [r for r in rows if r["arm"] == arm and (group == "all" or not r["final"])]
            valid = [r for r in samples if not r.get("error")]
            print(arm, group, "N", len(samples), "errors", len(samples)-len(valid),
                  "positive", sum(r["positive"] for r in samples),
                  "TP", sum(r["go"] and r["positive"] for r in valid),
                  "FP", sum(r["go"] and not r["positive"] for r in valid),
                  "latency", latency([r["ms"] for r in valid]))
            if arm == "B" and group == "partial":
                print("upstream four-word eligible", sum(r["four_words"] for r in samples))
            if arm != "A" and group == "partial":
                for cutoff in (.5, .7, .8, .9, .95):
                    kept = [r for r in valid if min(r["scores"].values()) >= cutoff]
                    hits = sum(r["positive"] for r in kept)
                    print("cutoff", cutoff, "TP", hits, "FP", len(kept) - hits)


# These are scoring aliases for the synthetic desktop only, never sent to a model.
ALIASES = {"Calendar": "日历", "Photos": "照片", "Music": "音乐", "Finder": "访达",
           "Calculator": "计算器", "Maps": "地图", "Notes": "备忘录", "Reminders": "提醒事项",
           "System Settings": "系统设置", "Weather": "天气", "Chrome": "Google Chrome"}


def action_target(command):
    if not command.startswith("open "):
        return None
    name = command[5:].strip()
    return ALIASES.get(name, name)


def score(row, case):
    labels = PREFIX[row["id"].split("-")[0]]
    eos = row["eos"]
    def target_at(ms):
        if ms >= eos:
            return case["expected"]
        index = max(i for i, (at, _) in enumerate(case["windows"][:-1]) if at <= ms)
        return labels[index]

    actions = row["actions"]
    expected = case["expected"]
    signals = [p for p in row["signals"] if p["fresh"] and p["go"] and p["at"] < eos]
    ready = next((p["at"] for p in signals if labels[p["window"] - 1]), None)
    first = actions[0][0] if actions else None
    correct = (len(actions) == 1 and expected is not None and action_target(actions[0][1]) == expected)
    return dict(first=first, correct=correct, ready=ready, early=correct and first < eos,
                false_go=any(not labels[p["window"] - 1] for p in signals),
                wrong_now=any(not target_at(t) or action_target(cmd) != target_at(t) for t, cmd in actions),
                silent=not actions, negative=expected is None,
                stale=sum(not p["fresh"] for p in row["signals"]),
                errors=sum("error" in p for p in row["signals"]), qwen_errors=row["errors"])


def trace_summary(rows, cases):
    names = {c["id"]: c for c in cases}
    for arm in ("parallel", "A", "B", "C"):
        subset = [r for r in rows if r["arm"] == arm]
        if [r["id"] for r in subset] != [c["id"] for c in cases]:
            raise ValueError("Missing, reordered or duplicate traces")
        scores = [score(r, names[r["id"]]) for r in subset]
        if arm == "parallel":
            baseline = scores
        pairs = [x["first"] - b["first"] for x, b in zip(scores, baseline)
                 if b["correct"] and x["correct"]]
        print(arm, "N", len(scores), "positive", sum(not x["negative"] for x in scores),
              "no-action expected but acted", sum(x["negative"] and not x["silent"] for x in scores),
              "positive but silent", sum(not x["negative"] and x["silent"] for x in scores),
              {key: sum(x[key] for x in scores) for key in
               ("correct", "early", "wrong_now", "false_go", "stale", "errors", "qwen_errors")},
              "ready_ms", latency([x["ready"] for x in scores if x["ready"] is not None]),
              "step_ms", latency([x["first"] for x in scores if x["correct"]]),
              "paired_delta_ms", latency(pairs))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("windows", "challenge", "timed", "long"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="use loopback model services and synthetic inputs")
    mode.add_argument("--report", type=Path, help="read prior JSONL, no model calls")
    args = parser.parse_args()
    cases = {"windows": fixtures, "challenge": challenge, "timed": traces, "long": lambda: long_traces() * 3}[args.suite]()
    static = args.suite in ("windows", "challenge")
    if args.report:
        rows = [json.loads(line) for line in args.report.read_text().splitlines()]
        if static:
            for arm in "ABC":
                if [r["id"] for r in rows if r["arm"] == arm] != [c["id"] for c in cases]:
                    raise ValueError("Incomplete window results")
            window_summary(rows)
        else:
            trace_summary(rows, cases)
        return
    async with aiohttp.ClientSession(trust_env=False) as http:
        await (windows if static else timed)(http, cases)


if __name__ == "__main__":
    asyncio.run(main())
