"""Replay optional JEV hints against a synthetic, immutable dispatch timeline.

No desktop transport or executable plan is available. --live sends only the
synthetic speech samples to the gateway's loopback text classifier.
"""
import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, replace
import json
from pathlib import Path
import sys
import time


@dataclass(frozen=True)
class View:
    turn: int = 1
    epoch: int = 1
    revision: int = 1
    final: bool = False
    task: str = ""
    task_revision: int = 0
    grant: str = "test"
    prepared: bool = False
    dispatch: str = "none"
    uncertain: bool = False
    collecting: bool = False
    stopped: bool = False


@dataclass(frozen=True)
class Prediction:
    view: View
    choice: str
    confidence: float | None
    received_ms: int
    stale: bool = False


# A hypothetical suggestion expires at the next decision or after 120 ms.
# No inference can postpone a real action or extend the life of a grant.
TTL_MS = 120


def next_decision(prediction, current, now_ms, enabled):
    """Evaluate one decision against observed facts. Return only a diagnostic label."""
    if (prediction.stale or prediction.view != current or not current.grant or current.stopped
            or current.collecting or current.uncertain or current.dispatch in ("unknown", "in_flight")
            or current.final or not 0 <= now_ms - prediction.received_ms < TTL_MS
            or type(prediction.confidence) not in (float, int) or not .90 <= prediction.confidence <= 1):
        return None
    if (prediction.choice == "START" and "preobserve" in enabled and not current.prepared
            and not current.task and current.dispatch == "none"):
        return "preobserve"
    if current.task and current.dispatch == "not_sent":
        if prediction.choice == "APPEND" and "preserve" in enabled:
            return "preserve"
        if prediction.choice == "STEER" and "pause" in enabled:
            return "pause"
    return None


def replay(prediction, decisions, enabled):
    # Consume on the very next decision, even if it is no longer eligible.
    for index, (at, view) in enumerate(decisions):
        if at < prediction.received_ms:
            yield None
            continue
        yield next_decision(prediction, view, at, enabled)
        yield from (None for _ in decisions[index + 1:])
        return


IDLE = View()
ACTIVE = View(task="fixture", task_revision=2, dispatch="not_sent")
CASES = (
    ("cold", "打开浏览器", IDLE, "START", "preobserve"),
    ("warm", "打开浏览器", replace(IDLE, prepared=True), "START", None),
    ("append", "然后搜索天气", ACTIVE, "APPEND", "preserve"),
    ("correction", "改成查看日历", ACTIVE, "STEER", "pause"),
    ("sent", "改成查看日历", replace(ACTIVE, dispatch="sent"), "STEER", None),
    ("uncertain", "再来一次", replace(ACTIVE, uncertain=True), "APPEND", None),
    ("in_flight", "改成查看日历", replace(ACTIVE, dispatch="in_flight"), "STEER", None),
    ("cancel", "停一下", ACTIVE, "CANCEL", None),
    ("quotation", "打开浏览器", replace(IDLE, collecting=True), "START", None),
    ("unfinished", "帮我打开", IDLE, "WAIT", None),
    ("chat", "今天天气不错", IDLE, "CHAT", None),
)


def report(results, enabled):
    rows = []
    for (name, _, view, _, expected), (choice, confidence, elapsed) in zip(CASES, results, strict=True):
        p = Prediction(view, choice, confidence, elapsed)
        changes = {"stable": {}, "new_speech": {"epoch": 2}, "revised": {"revision": 2},
                   "revoked": {"grant": ""}, "new_goal": {"task_revision": view.task_revision + 1},
                   "waiting_receipt": {"dispatch": "in_flight"}, "lost_receipt": {"uncertain": True}}
        for change, fields in changes.items():
            # A second decision with the old state must never restore a spent suggestion.
            current = replace(view, **fields)
            labels = list(replay(p, [(240, current), (300, current)], enabled))
            rows.append(dict(case=name, transition=change, choice=choice, confidence=confidence,
                             elapsed_ms=elapsed, expected=expected if expected in enabled and not fields else None,
                             suggestions=labels))
    return rows


async def live(classification=False):
    import aiohttp
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "Services/LiveVoice"))
    from realtime.intent import IntentShadow, Snapshot, TaskContext
    results = []
    async with aiohttp.ClientSession(trust_env=False) as http:
        intent = IntentShadow(http, "http://127.0.0.1:18043/v1/decide", None, jev_mode="parallel")
        intent.streaming = True
        if classification:
            return await classify(intent)
        for _, text, view, _, _ in CASES:
            prior = "打开浏览器" if view.task else ""
            state = TaskContext(revision=view.task_revision, status="running" if view.task else "idle",
                                action="computer" if view.task else "", uncertain=view.uncertain,
                                collecting=view.collecting)
            started = time.monotonic()
            sample = Snapshot(view.turn, view.epoch, 1, text, prior, started, view.final, True,
                              revision=view.revision, jev_context=state)
            try:
                async with asyncio.timeout(2):
                    await intent.classify(sample)
            except TimeoutError:
                sample.choice = "unavailable"
            results.append((sample.choice or "unavailable", sample.confidence,
                            round(1000 * (time.monotonic() - started))))
    return results


async def classify(intent):
    """Offline labels never enter an inference payload. Compare the same texts both ways."""
    from realtime.intent import Snapshot, TaskContext
    from benchmark_dive_intent import JEV
    folder = Path(__file__).with_name("dive-replay")
    cases = [case for name in ("windows", "generalize")
             for case in json.loads((folder / (name + ".json")).read_text())]
    confusion = {key: {} for key in ("bare", "context")}
    for i, case in enumerate(cases):
        prior = case["pending"] or case["active"] or ""
        active = bool(case["active"])
        context = TaskContext(status="running" if active else "idle", revision=int(active),
                              action="computer" if active else "", pending=bool(case["pending"]))
        for mode in (("bare", "context") if i % 2 else ("context", "bare")):
            sample = Snapshot(2, 2, 1, case["text"], prior, time.monotonic(), case["final"], True,
                              jev_context=context if mode == "context" else None)
            try:
                async with asyncio.timeout(2):
                    await intent.classify(sample)
            except TimeoutError:
                sample.choice = "unavailable"
            row = confusion[mode].setdefault(case["expected"], Counter())
            row[JEV.get(sample.choice, "unavailable")] += 1
    return confusion


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--classification", action="store_true",
                        help="compare six-way confusion matrices on synthetic labeled windows with --live")
    for flag in ("preobserve", "preserve", "pause"):
        parser.add_argument("--" + flag, action="store_true")
    args = parser.parse_args()
    enabled = {k for k in ("preobserve", "preserve", "pause") if getattr(args, k)}
    if args.classification:
        if not args.live or enabled:
            parser.error("--classification requires --live without suggestion flags")
        print(json.dumps(asyncio.run(live(classification=True)), indent=2))
        return
    results = asyncio.run(live()) if args.live else [(item[3], .99, 170) for item in CASES]
    print(json.dumps(dict(simulated_predictions=not args.live, enabled=sorted(enabled),
                          rows=report(results, enabled)), indent=2))


if __name__ == "__main__":
    main()
