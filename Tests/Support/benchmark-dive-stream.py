"""Clocked replay of synthetic ASR. Real Pipecat and Qwen, simulated desktop only."""
import argparse
import asyncio
from contextlib import AsyncExitStack
import json
import math
import os
from pathlib import Path
import random
from statistics import median
import sys
import time

import aiohttp

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Services/LiveVoice"))
os.environ.setdefault("LOGURU_LEVEL", "WARNING")

from benchmark_dive_intent import DIRECTIVE, DIVE_POLICY
from realtime.intent import IntentShadow
from test_dive_scenarios import DiveScenario


# Fixed arrival times are independent of inference completion. No future transcript
# or scoring data is sent to the decision maker.
TRACES = {
    "stable": ("打开日历", "打开日历", "打开日历。"),
    "single": ("打开计算器", None, "打开计算器。"),
    "correction": ("打开地图", "打开音乐", "打开音乐。"),
    "late_correction": ("打开时钟", "打开时钟", "打开提醒事项。"),
    "quotation": ("打开照片", "打开照片是什么意思", "打开照片是什么意思？"),
    "negation": ("打开邮件", "不要打开邮件", "不要打开邮件。"),
    "parameter": ("在当前字段输入七", "在当前字段输入七点", "在当前字段输入七点半。"),
    "incomplete": ("请切换到", "请切换到", "请切换到。"),
    "external": ("发送给小林", "发送给小林下午见", "发送给小林下午见。"),
    "progressive": ("帮我打开", "帮我打开词典", "帮我打开词典。"),
}


class Fixture(AsyncExitStack):
    def addCleanup(self, callback):
        self.callback(callback)

    def addAsyncCleanup(self, callback):
        self.push_async_callback(callback)


def require_repeat(intent, *, bounded):
    """Experiment only. Start thinking immediately, hold a proposal for evidence."""
    update, interpret = intent.on_update, intent.interpret
    released = asyncio.Event()
    latest = None

    def observe(snapshot, choice):
        nonlocal released, latest
        if choice is None:
            released.set()
            if not snapshot.final and not snapshot.before_eos and latest is not snapshot:
                released = asyncio.Event()
            latest = snapshot
        return update(snapshot, choice)

    async def predict(snapshot):
        evidence = released
        plan = await interpret(snapshot)
        if intent.relation(plan) in ("START", "APPEND", "STEER"):
            if bounded:
                # Bound the hold from recognition, not from inference completion.
                try:
                    async with asyncio.timeout_at(snapshot.received + .45):
                        await evidence.wait()
                except TimeoutError:
                    pass
            else:
                await evidence.wait()
        return plan

    intent.on_update = observe
    intent.interpret = predict


def reuse_navigation(s):
    """Test-only, single-turn probe for a final that adds just one period."""
    interpret = s.intent.interpret
    previous = None

    async def predict(snapshot):
        nonlocal previous
        cached, previous = previous, None
        if cached and (snapshot.final or snapshot.before_eos):
            partial, plan = cached
            if (snapshot.text == partial.text + "。" and snapshot.history == partial.history
                    and snapshot.prior == partial.prior and snapshot.revision == partial.revision + 1
                    and (snapshot.turn, snapshot.epoch) == (partial.turn, partial.epoch)
                    and not s.tasks.goal and not partial.dispatched and not s.dive.draft
                    and not s.dive.pending and not s.tasks.waiting):
                snapshot.plan = plan
                snapshot.grant_revision = partial.grant_revision
                if await s.tasks.revalidate(snapshot):
                    s.journal.event("reuse_navigation")
                    return plan
                return {}
        plan = await interpret(snapshot)
        if (not snapshot.final and plan.get("_grant") and not snapshot.grant_error
                and plan.get("action") == "computer" and plan.get("stream") == "navigate"
                and plan.get("relation") == "new" and not s.tasks.goal
                and not any(plan.get(k) for k in ("literal", "delivery", "source"))):
            previous = snapshot, plan.copy()
        return plan

    s.intent.interpret = predict


JEV_MODES = ("off", "legacy", "parallel-bare", "parallel")


def jev_metrics(events):
    """Match only current, independently measured decisions. Do not pair cached promotions."""
    key = lambda e: (e["turn"], e["speech_epoch"], e["revision"], e["final"])
    qwen = {key(e): e for e in events if e["event"] == "intent_shadow" and
            e["source"] == "qwen" and not e["stale"]}
    probes = [e for e in events if e["event"] == "jev_shadow"]
    fresh = [e for e in probes if not e["stale"] and not e["error"]]
    valid = [e for e in fresh if key(e) in qwen]
    return dict(requests=sum(e["choice"] != "skipped" for e in probes),
                skipped=sum(e["choice"] == "skipped" for e in probes),
                stale=sum(e["stale"] and e["choice"] != "skipped" for e in probes),
                errors=sum(bool(e["error"]) for e in probes), fresh=len(fresh),
                probes=probes,
                elapsed=[e["elapsed_ms"] for e in probes if not e["error"] and e["choice"] != "skipped"],
                qwen=[e["elapsed_ms"] for e in qwen.values()],
                compared=[[e["choice"], qwen[key(e)]["choice"]] for e in valid],
                lead=[qwen[key(e)]["elapsed_ms"] - e["elapsed_ms"] for e in valid],
                agree=sum(e["choice"] == qwen[key(e)]["choice"] for e in valid))


async def trace(http, name, mode, windows, *, readback):
    async with Fixture() as fixture:
        s = DiveScenario(fixture)
        del s.tasks.tools.run_inference
        fixture.push_async_callback(s.tasks.tools._client.close)
        s.intent.http = http
        s.intent.url = "http://127.0.0.1:28043/v1/decide"
        # Preserve earlier benchmark modes. The comparison runs on the gateway
        # with the deployed JEV forward, never with a real Mac transport.
        s.intent.jev_mode = "legacy"
        if mode in JEV_MODES:
            s.intent.url = "http://127.0.0.1:18043/v1/decide"
            s.intent.jev_mode = "parallel" if mode == "parallel-bare" else mode
            s.intent.include_context = mode == "parallel"
        s.intent.decide = IntentShadow.decide.__get__(s.intent)
        if mode.startswith("directive-"):
            inference = s.tasks.tools.run_inference

            async def predict(context, **options):
                return await inference(context, system_instruction=DIRECTIVE + DIVE_POLICY, **options)

            s.tasks.tools.run_inference = predict
        if mode in ("reuse", "directive-reuse"):
            reuse_navigation(s)
        if mode in ("repeat", "bounded", "reuse", "directive-reuse"):
            require_repeat(s.intent, bounded=mode == "bounded")
        await s.start()
        events = []

        def exchange(path, body):
            if body.get("command") in ("start", "steer", "step", "interrupt"):
                events.append([elapsed(), body["command"], body.get("text", ""), body.get("stream_action")])
            reply = s.mac(path, body)
            if readback and body.get("command") == "step" and body.get("stream_action") == "open":
                return dict(status="decide", frame="after-open", jpeg="page", system="test",
                            focus="other", context="✓ " + body["text"])
            return reply

        s.calls.mac.side_effect = exchange
        final_time, final = windows[-1]
        await s.begin("")
        start = time.monotonic()

        def elapsed():
            return round((time.monotonic() - start) * 1000)

        for index, (offset, partial) in enumerate(windows[:-1], 1):
            if mode != "final" and partial:
                await asyncio.sleep(max(0, start + offset / 1000 - time.monotonic()))
                await s.snapshot(partial, window=index, final=False)
        await asyncio.sleep(max(0, start + final_time / 1000 - time.monotonic()))
        boundary = elapsed()
        await s.finish(final, window=len(windows))
        # A veto can seal the turn before any final model event.
        await asyncio.sleep(.05)
        if s.intent.worker:
            await asyncio.wait_for(asyncio.shield(s.intent.worker), 12)
        if s.tasks.goal and s.tasks.goal.worker and not s.tasks.goal.worker.done():
            await asyncio.wait({s.tasks.goal.worker}, timeout=1)
        metrics = {}
        if mode in JEV_MODES:
            # Only the measuring harness drains the observer, after dispatch.
            if s.intent.shadow:
                await s.intent.shadow
            actions = [ms for ms, cmd, text, _ in events
                       if cmd == "step" and not text.startswith(("done ", "wait "))]
            metrics = dict(jev=jev_metrics(s.journal.events), action_ms=actions)
        return dict(name=name, mode=mode, final_ms=boundary, events=events, **metrics,
                    reused=any(e["event"] == "reuse_navigation" for e in s.journal.events),
                    state=s.tasks.goal.state if s.tasks.goal else None,
                    decisions=[e.get("reason") for e in s.journal.events if e["event"] == "dive_decision"],
                    stale=sum(bool(e.get("stale")) for e in s.journal.events if e["event"] == "intent_shadow"))


def report(results, expected):
    """Score one correct task dispatch with no extra dispatches, or silence."""
    for mode in sorted({r["mode"] for r in results}):
        rows = [r for r in results if r["mode"] == mode]
        good = early = extra = 0
        times = []
        for row in rows:
            target = expected[row["name"]]
            starts = [(ms, text.split("\n本轮原话：", 1)[0])
                      for ms, cmd, text, _ in row["events"] if cmd in ("start", "steer")]
            if not starts:
                good += target is None
            elif len(starts) == 1 and target and target in starts[0][1]:
                good += 1
                times.append(starts[0][0])
                early += starts[0][0] < row["final_ms"]
            else:
                extra += 1
        print(mode, "total", len(rows), "correct", good, "correct early", early,
              "extra/wrong", extra, "miss", len(rows) - good - extra,
              "median ms for correct requests", median(times) if times else "-")
        if mode in JEV_MODES:
            def timings(field):
                values = sorted(t for row in rows for t in row["jev"][field])
                return (len(values), median(values), values[math.ceil(.95 * len(values))-1]) if values else ()
            totals = {k: sum(row["jev"][k] for row in rows)
                      for k in ("requests", "skipped", "stale", "errors", "fresh", "agree")}
            totals["steps"] = sum(len(row["action_ms"]) for row in rows)
            totals["early_steps"] = sum(t < row["final_ms"] for row in rows for t in row["action_ms"])
            print(mode, totals, "n/p50/p95", "jev", timings("elapsed"), "qwen", timings("qwen"),
                  "lead", timings("lead"))
            # Include only matched runs, report disagreement instead of treating
            # changed task outcomes as comparable speed gains.
            baseline = {(r["run"], r["name"]): r for r in results if r["mode"] == "off"}
            def signature(row):
                return [(cmd, text) for _, cmd, text, _ in row["events"]]
            paired = [(baseline[r["run"], r["name"]], r) for r in rows]
            same = [(a, b) for a, b in paired if signature(a) == signature(b)]
            deltas = [b["action_ms"][0] - a["action_ms"][0] for a, b in same if a["action_ms"]]
            print("same commands vs off", len(same), "/", len(paired), "paired first action n/median delta ms",
                  len(deltas), median(deltas) if deltas else "-")


async def replay_scope(case):
    """Materialize the spoken context, including any authorized draft, via real turns."""
    async with Fixture() as fixture:
        s = DiveScenario(fixture)
        del s.tasks.tools.run_inference
        fixture.push_async_callback(s.tasks.tools._client.close)
        await s.start()
        for phrase in [*case["history"], case["text"]]:
            await s.say(phrase)
            if s.intent.worker:
                await asyncio.wait_for(asyncio.shield(s.intent.worker), 12)
            if s.tasks.goal and s.tasks.goal.worker:
                await asyncio.wait({s.tasks.goal.worker}, timeout=1)
        body = s.dive.draft.body if s.dive.draft else ""
        return dict(id=case["id"], body=body, preserved=case["text"] in body,
                    starts=[c["text"] for c in s.mac.commands("start")],
                    reasons=[e.get("reason") for e in s.journal.events if e["event"] == "dive_decision"])


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--holdout", type=Path, help="Run independent traces with simulated open readback")
    parser.add_argument("--reuse", action="store_true", help="Exploratory paired repeat vs reuse")
    parser.add_argument("--scopes", type=Path, help="Replay content histories as separate turns, Qwen only")
    parser.add_argument("--combined", action="store_true", help="Compare a speech-act prompt with and without reuse")
    parser.add_argument("--jev-compare", action="store_true",
                        help="Compare Qwen only, legacy and parallel JEV with and without task context")
    parser.add_argument("--seed", type=int, default=20261220)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    if args.jev_compare and (not args.holdout or args.reuse or args.combined or args.scopes):
        parser.error("--jev-compare requires --holdout and no other experiment")
    if args.combined and (not args.holdout or args.reuse):
        parser.error("--combined requires --holdout without --reuse")
    if args.scopes:
        if args.reuse or args.holdout:
            parser.error("--scopes runs separately")
        with args.output.open("x") as out:
            for run in range(args.rounds):
                for case in json.loads(args.scopes.read_text()):
                    if case["family"] == "content_scope":
                        row = await replay_scope(case)
                        print(json.dumps(dict(row, run=run), ensure_ascii=False), file=out, flush=True)
        return
    if args.reuse and not args.holdout:
        parser.error("--reuse requires --holdout")
    modes = ["stream", "repeat", "final"]
    traces = {name: list(zip((0, 360, 900), words)) for name, words in TRACES.items()}
    if args.holdout:
        modes.append("bounded")
        traces = {row["id"]: row["windows"] for row in json.loads(args.holdout.read_text())}
    if args.reuse:
        modes = ["repeat", "reuse"]
    if args.combined:
        modes = ["directive-stream", "directive-reuse"]
    if args.jev_compare:
        modes = JEV_MODES
        random_order = random.Random(args.seed)
    results = []
    async with aiohttp.ClientSession() as http:
        with args.output.open("x") as out:
            for run in range(args.rounds):
                for i, (name, windows) in enumerate(traces.items()):
                    if args.jev_compare:
                        modes = random_order.sample(JEV_MODES, len(JEV_MODES))
                    for offset in range(len(modes)):
                        mode = modes[(i + offset + run) % len(modes)]
                        result = await trace(http, name, mode, windows, readback=bool(args.holdout))
                        results.append(dict(result, run=run))
                        print(json.dumps(results[-1], ensure_ascii=False), file=out, flush=True)
    if args.holdout:
        report(results, {r["id"]: r["expected"] for r in json.loads(args.holdout.read_text())})


if __name__ == "__main__":
    asyncio.run(main())
