"""Streaming navigation policy and same-turn multi-step regressions."""

import asyncio
import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

import computer_agent
import desktop_loop

try:
    import test_dive
except unittest.SkipTest:
    test_dive = None


PIPECAT_MISSING = "Install requirements-replay.txt to run Pipecat tests"


def frame(token, *, browser=False, focus="other", **fields):
    control = dict(n=1, role="AXButton", title="展开", x=10, y=10, w=100, h=60)
    return dict(
        status="decide", frame=token, jpeg="test", context="Frontmost app: Safari.\n",
        focus=focus, browser=browser,
        ax=dict(table=token, frame_seq=1, frame=[1000, 1000], elements=[control],
                focused=1 if focus != "other" else 0),
        **fields,
    )


class StreamNavigationPolicyTests(unittest.TestCase):
    MISSING = object()

    def setUp(self):
        self.stream = desktop_loop.StreamWindow(
            (1, 1), "navigate", None, "打开 Safari，然后打开 https://example.org")
        self.request = dict(text="url https://example.org")
        self.event = dict(browser=True, focus="other")

    def action(self, stream=MISSING, event=None, request=None):
        return computer_agent.stream_action(
            self.stream if stream is self.MISSING else stream,
            self.request if request is None else request,
            self.event if event is None else event,
            False,
        )

    def test_url_requires_navigate_browser_and_non_secure_focus(self):
        self.assertEqual(self.action(), "navigate")
        self.assertEqual(self.action(event=dict(browser=True, focus="search")), "navigate")
        edit = desktop_loop.StreamWindow((1, 1), "edit", None, self.stream.transcript)
        for stream, event in (
            (None, self.event),
            (edit, self.event),
            (self.stream, dict(browser=False, focus="other")),
            (self.stream, dict(focus="other")),
            (self.stream, dict(browser=True, focus="secure")),
        ):
            with self.subTest(stream=stream, event=event):
                self.assertIsNone(self.action(stream=stream, event=event))

    def test_url_allows_only_root_http_or_https_entry_points(self):
        for text in (
            "url https://example.org",
            "goto http://example.net/",
            "navigate https://docs.example.org:8443/",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.action(request=dict(text=text)), "navigate")

        for text in (
            "url file:///tmp",
            "url javascript:alert(1)",
            "url ftp://example.org/file",
            "url https://user:secret@example.org",
            "url https://user@example.org",
            "url https://example.org/?q=partial",
            "url https://example.org/#secret",
            "url https://example.org/action",
            "url https://",
            "url https://example.org:0",
            "url //example.org",
            "url https://example.org\npress return",
            "url https://example.org\\npress return",
            "open Safari\nurl https://example.org",
        ):
            with self.subTest(text=text):
                self.assertIsNone(self.action(request=dict(text=text)))


class StreamNavigationRunTests(unittest.TestCase):
    def run_url(self, *, current_view=False, stream=None, browser=True, focus="other"):
        requests = []

        def mac(path, body):
            if path == "/desktop/status":
                return dict(direct=True, revision="grant-A", stream_actions=True)
            self.assertEqual(path, "/desktop/computer")
            requests.append(dict(body))
            command = body["command"]
            if command == "start":
                return frame("f1", browser=browser, focus=focus)
            if command in ("interrupt", "cancel"):
                return dict(status="cancelled")
            if command == "step":
                return dict(status="finished", answer="已完成")
            raise AssertionError(command)

        calls = Mock()
        calls.mac.side_effect = mac
        calls.journal.return_value = Mock()
        turn = desktop_loop.Turn(
            "url https://example.org", operations_only=True, live=False,
            current_view_only=current_view, revision="grant-A",
            goal="url https://example.org", stream=stream,
        )
        turn.effect = None
        turn.effect_limit = 1
        with patch.object(computer_agent, "commands", return_value="url https://example.org"), \
                patch.object(computer_agent, "wait_for_stream",
                             side_effect=lambda _turn, signal, _deadline: signal.is_set()):
            list(computer_agent.run(calls, None, "call", turn, {}, "start",
                                    deadline=time.monotonic() + 2))
        return requests

    def test_gateway_run_blocks_url_outside_an_early_navigation_window(self):
        navigate = desktop_loop.StreamWindow(
            (1, 1), "navigate", None, "url https://example.org")
        edit = desktop_loop.StreamWindow(
            (1, 1), "edit", None, "url https://example.org")
        cases = (
            ("current_view", dict(current_view=True), ["start", "interrupt"]),
            ("edit", dict(stream=edit), ["start", "cancel"]),
            ("non_browser", dict(stream=navigate, browser=False), ["start", "cancel"]),
            ("secure_focus", dict(stream=navigate, focus="secure"), ["start", "cancel"]),
        )
        for name, options, commands in cases:
            with self.subTest(name=name):
                requests = self.run_url(**options)
                self.assertEqual([request["command"] for request in requests], commands)
                self.assertFalse(any(request["command"] == "step" for request in requests))

        requests = self.run_url(stream=navigate)
        self.assertEqual([request["command"] for request in requests], ["start", "step"])
        self.assertEqual(requests[1]["stream_action"], "navigate")
        self.assertEqual(requests[1]["text"], "url https://example.org")


@unittest.skipUnless(test_dive, PIPECAT_MISSING)
class StreamNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = test_dive.DiveTests()
        self.fixture.enterContext = self.enterContext
        self.fixture.addAsyncCleanup = self.addAsyncCleanup
        self.fixture.setUp()

    async def asyncSetUp(self):
        await self.fixture.start_worker()

    async def stream(self, text, *, choice="START", action="computer", turn=1, window=1,
                     final=False, **fields):
        self.fixture.intent.decide.return_value = choice, .99
        self.fixture.model.return_value = {
            "content": json.dumps(dict(action=action, **fields), ensure_ascii=False),
        }
        self.fixture.feed(text, turn=turn, window=window, final=final)
        if self.fixture.intent.worker:
            await self.fixture.intent.worker
        await asyncio.sleep(0)

    async def test_same_turn_new_window_executes_open_then_url_before_eos(self):
        fixture = self.fixture
        release = threading.Event()
        first_step = {}
        base = fixture.calls.mac.side_effect

        def exchange(path, body):
            if path == "/desktop/computer":
                command = body["command"]
                if command in ("start", "step", "steer"):
                    fixture.requests.append(body.copy())
                    if command == "start":
                        return frame("f1", browser=False)
                    if command == "step" and body["text"] == "open Safari":
                        first_step["id"] = body["step_id"]
                        release.wait(3)
                        return dict(status="working")
                    if command == "step" and body["text"].startswith("url "):
                        return frame("f3", browser=True, verifying=True, step_id=body["step_id"],
                                     dispatched=True, line_outcomes=["dispatched"])
                    if command == "step" and body["text"].startswith("done "):
                        return dict(status="finished", answer="已完成")
                    if command == "steer":
                        return frame("f2", browser=True)
                    return dict(status="working")
                if command == "poll":
                    fixture.requests.append(body.copy())
                    if first_step.get("id") and not first_step.get("seen"):
                        first_step["seen"] = True
                        return dict(status="decide", step_id=first_step["id"], frame="receipt",
                                    dispatched=True, line_outcomes=["dispatched"])
                    return dict(status="working")
                if command == "interrupt":
                    fixture.requests.append(body.copy())
                    return dict(status="cancelled")
            return base(path, body)

        fixture.calls.mac.side_effect = exchange
        fixture.model.side_effect = [
            {"content": json.dumps(dict(
                action="computer", goal="打开 Safari", stream="navigate", open_app="Safari"),
                ensure_ascii=False)},
            {"content": json.dumps(dict(
                action="computer", goal="打开 Safari，然后打开 https://example.org",
                stream="navigate", open_app="Safari", target="example.org",
                open_url="https://example.org"), ensure_ascii=False)},
        ]

        def plan_done(_http, event, task, _timeout, **_kwargs):
            if event.get("verifying") is not True:
                raise AssertionError("URL must be dispatched without another planner call")
            task["verified"] = True
            return "done 已核对"

        def snapshot(window, text, end, *, final=False):
            return dict(
                turn_id=1, speech_epoch=1, window_id=window, asr_final=final,
                alignment_valid=True, speech_start_ms=0, window_start_ms=0, window_end_ms=end,
                sentence_text=text, audio_timestamp_basis="audio_frame_timestamp",
                trigger="final" if final else "partial",
            )

        with patch.object(computer_agent, "commands", side_effect=plan_done):
            await fixture.pipe.handle(dict(
                event="audio.start", seq=1, sample_rate=16000, channels=1, samples=160,
                unix_ms=1800000000000, timestamp=0))
            await fixture.pipe.handle(dict(event="speech.start", seq=2, turn_id=1, speech_epoch=1))
            await fixture.pipe.handle(dict(
                event="aligned_periodic_asr_result", seq=3,
                result=snapshot(1, "打开 Safari", 500)))
            await fixture.wait_for(["start", "step"])

            await fixture.pipe.handle(dict(
                event="aligned_periodic_asr_result", seq=4,
                result=snapshot(2, "打开 Safari，然后打开 https://example.org", 1200)))
            try:
                async with asyncio.timeout(2):
                    while not (fixture.tasks.goal
                               and "https://example.org" in fixture.tasks.goal.plan["text"]):
                        await asyncio.sleep(.01)
            finally:
                release.set()

            await fixture.wait_for(["start", "step", "steer", "step", "step"])
            await fixture.tasks.goal.worker

        steps = [request for request in fixture.requests if request["command"] == "step"]
        self.assertEqual([request["text"] for request in steps],
                         ["open Safari", "url https://example.org", "done 已核对"])
        self.assertEqual([request["stream_action"] for request in steps],
                         ["open", "navigate", "observe"])
        self.assertEqual([request["frame"] for request in steps], ["f1", "f2", "f3"])
        self.assertEqual(sum(request["command"] == "start" for request in fixture.requests), 1)
        self.assertEqual(sum(request["command"] == "steer" for request in fixture.requests), 1)
        self.assertEqual(fixture.tasks.goal.plan["stream"].site, "https://example.org")
        self.assertEqual(fixture.tasks.goal.state, "verified")
        self.assertFalse(fixture.pipe.turn.ended)
        self.assertFalse(fixture.pipe.turn.committed)

        stream = fixture.tasks.goal.plan["stream"]
        before_final = list(fixture.requests)
        await fixture.pipe.handle(dict(
            event="aligned_periodic_asr_result", seq=5,
            result=snapshot(3, "打开 Safari，然后打开 https://example.org", 1300, final=True)))
        await asyncio.sleep(.05)
        self.assertEqual(fixture.requests, before_final)
        self.assertFalse(stream.confirmed.is_set())

        await fixture.pipe.handle(dict(
            event="speech.end_confirmed", seq=6, turn_id=1, speech_epoch=1, timestamp=1500))
        await asyncio.sleep(.05)
        self.assertEqual(fixture.requests, before_final)
        self.assertTrue(stream.confirmed.is_set())
        self.assertTrue(fixture.pipe.turn.committed)

    def observe_browser_after_open(self):
        fixture = self.fixture
        base = fixture.calls.mac.side_effect

        def exchange(path, body):
            if path == "/desktop/computer" and body["command"] in ("start", "step", "steer"):
                fixture.requests.append(body.copy())
                if body["command"] == "start":
                    return frame("f1", browser=False)
                if body["command"] == "step" and body["text"] == "open Safari":
                    return frame("f2", browser=True, step_id=body["step_id"], dispatched=True,
                                 line_outcomes=["dispatched"])
                if body["command"] == "steer":
                    return frame("f3", browser=True)
                if body["command"] == "step" and body["text"].startswith("done "):
                    return dict(status="finished", answer="已完成")
                return dict(status="working")
            return base(path, body)

        fixture.calls.mac.side_effect = exchange

    async def test_stop_during_second_step_planning_never_dispatches_url(self):
        fixture = self.fixture
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()
        self.observe_browser_after_open()

        def plan_url(_http, _event, task, _timeout, **_kwargs):
            entered.set()
            release.wait(2)
            returned.set()
            task["verified"] = True
            return "url https://example.org"

        with patch.object(computer_agent, "commands", side_effect=plan_url):
            await self.stream(
                "打开 Safari，然后打开 https://example.org",
                goal="打开 Safari，然后打开 https://example.org",
                stream="navigate", open_app="Safari",
            )
            await fixture.wait_for(["start", "step"])
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            try:
                await fixture.say("停一下", "CANCEL", "pause", 2)
                await fixture.wait_for(["start", "step", "interrupt"])
            finally:
                release.set()
                self.assertTrue(await asyncio.to_thread(returned.wait, 2))

        await asyncio.sleep(.05)
        steps = [request for request in fixture.requests if request["command"] == "step"]
        self.assertEqual([request["text"] for request in steps], ["open Safari"])

    async def test_same_turn_correction_steers_without_old_url(self):
        fixture = self.fixture
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()
        self.observe_browser_after_open()

        def planner(_http, _event, task, _timeout, **_kwargs):
            if "Safari" in task["goal"]:
                entered.set()
                release.wait(2)
                returned.set()
                return "url https://example.org"
            task["verified"] = True
            return "done 已核对"

        with patch.object(computer_agent, "commands", side_effect=planner):
            await self.stream(
                "打开 Safari，然后打开 https://example.org",
                goal="打开 Safari，然后打开 https://example.org",
                stream="navigate", open_app="Safari",
            )
            await fixture.wait_for(["start", "step"])
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            goal = fixture.tasks.goal
            try:
                await self.stream(
                    "换成备忘录", action="steer", choice="STEER", window=2,
                    goal="打开备忘录", stream="navigate", relation="update",
                )
                async with asyncio.timeout(2):
                    while "备忘录" not in goal.plan["text"]:
                        await asyncio.sleep(.01)
            finally:
                release.set()
                self.assertTrue(await asyncio.to_thread(returned.wait, 2))
            await goal.worker

        self.assertIs(fixture.tasks.goal, goal)
        self.assertEqual(goal.state, "verified")
        steps = [request for request in fixture.requests if request["command"] == "step"]
        self.assertEqual([request["text"] for request in steps], ["open Safari", "done 已核对"])
        self.assertEqual([request["stream_action"] for request in steps], ["open", "observe"])
        self.assertEqual([request["text"] for request in fixture.requests
                          if request["command"] == "steer"], ["打开备忘录"])
        self.assertEqual(sum(request["command"] == "start" for request in fixture.requests), 1)

    async def test_expired_window_never_dispatches_open_or_url(self):
        self.fixture.tasks.budget = -1
        await self.stream(
            "打开 Safari，然后打开 https://example.org",
            goal="打开 Safari，然后打开 https://example.org",
            stream="navigate", open_app="Safari",
        )
        self.assertEqual(self.fixture.requests, [])
        self.assertIsNone(self.fixture.tasks.goal)
        self.assertEqual(self.fixture.intent.latest.outcome, "expired")


if __name__ == "__main__":
    unittest.main()
