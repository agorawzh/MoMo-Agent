"""End-to-end pilot decisions with isolated Mac receipts and synthetic screenshots."""
import asyncio
from importlib.util import find_spec
import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import computer_agent

if find_spec("pipecat") is None:
    raise unittest.SkipTest("Install requirements-replay.txt to run Pipecat tests")

from realtime.navigation import Navigation, URL


def frame(app="Safari", *, verify=False, **fields):
    context = f"Frontmost app: {app}."
    if verify:
        context += "\nBefore finishing, look carefully at this new screenshot"
    return dict(status="decide", frame=str(uuid.uuid4()), context=context, jpeg="image", focus="other") | fields


SHARED = dict(window_access="shared", window_revision="r", computer_control=True, live_steering=True)
FINISHED = dict(status="finished", answer="不可信的完成文案")


class NavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = Mock()
        self.snapshot = SimpleNamespace(origin=(1, 1), id=str(uuid.uuid4()))
        self.navigation = Navigation(self.calls, None, "call", self.snapshot)
        classifier = patch("computer_agent.bilibili_page")
        self.page = classifier.start()
        self.addCleanup(classifier.stop)

    def requests(self):
        return [c.args[1] for c in self.calls.mac.call_args_list if c.args[0] == "/desktop/computer"]

    def commands(self):
        return [req["text"] for req in self.requests() if req["command"] == "step"]

    async def run_frames(self, *events, pages=()):
        self.calls.mac.side_effect = [SHARED, *events]
        self.page.side_effect = pages
        return (await self.navigation.run()).message

    async def test_other_app_then_browser_navigation_and_fresh_verification(self):
        answer = await self.run_frames(frame("微信"), frame(), frame(), frame(), frame(verify=True), FINISHED,
                                       pages=["other", "loading", "verified", "verified"])
        self.assertIn("已确认", answer)
        self.assertEqual(self.commands()[:3], ["open Safari", URL, "wait 500"])
        self.assertEqual(self.commands().count(URL), 1)
        self.assertTrue(all(req["revision"] == "r" and req["goal"] == self.navigation.goal
                            for req in self.requests()))
        self.assertNotIn("不可信", answer)

    async def test_already_on_homepage_uses_only_done(self):
        answer = await self.run_frames(frame("Google Chrome"), frame("Google Chrome", verify=True),
                                       FINISHED, pages=["verified", "verified"])
        self.assertIn("已确认", answer)
        self.assertEqual(len(self.commands()), 2)
        self.assertTrue(all(cmd.startswith("done ") for cmd in self.commands()))

    async def test_finished_cannot_substitute_for_verification(self):
        answer = await self.run_frames(frame(), FINISHED, pages=["other"])
        self.assertIn("还没确认", answer)
        self.assertEqual(self.commands(), [URL])

    async def test_blocked_verification_is_preserved(self):
        answer = await self.run_frames(frame(), frame(verify=True), FINISHED, pages=["verified", "blocked"])
        self.assertIn("验证或网络", answer)

    async def test_loading_followup_is_read_only(self):
        with patch("realtime.navigation.asyncio.sleep", new_callable=AsyncMock):
            answer = await self.run_frames(frame(), frame(verify=True), FINISHED,
                                           dict(status="ok", scope="display", jpeg="fresh"),
                                           pages=["verified", "loading", "verified"])
        self.assertIn("已确认", answer)
        self.assertEqual(self.calls.mac.call_args.args[0], "/desktop/observe")
        self.assertEqual(self.page.call_args.args[1], "fresh")

    async def test_no_direct_grant_no_start(self):
        for field in SHARED:
            self.calls.mac.return_value = {**SHARED, field: None}
            self.assertIn("授权", (await self.navigation.run()).message)
        self.assertFalse(self.requests())

    async def test_poll_only_when_url_receipt_lost(self):
        answer = await self.run_frames(frame(), OSError(), frame(), frame(verify=True), FINISHED,
                                       pages=["other", "verified", "verified"])
        self.assertIn("已确认", answer)
        self.assertEqual(self.commands().count(URL), 1)
        self.assertEqual(self.requests()[2]["command"], "poll")

    async def test_duplicate_frame_after_loss_aborts_instead_of_replaying(self):
        first = frame()
        answer = await self.run_frames(first, OSError(), first, dict(status="cancelled"), pages=["other"])
        self.assertIn("还没确认", answer)
        self.assertEqual(self.commands(), [URL])
        self.assertEqual(self.requests()[-1]["command"], "cancel")

    async def test_revoked_on_browser_switch(self):
        answer = await self.run_frames(frame("Finder"), dict(status="private"), dict(status="private"))
        self.assertIn("授权", answer)
        self.assertEqual(self.commands(), ["open Safari"])

    async def test_takeover_or_secure_focus_aborts(self):
        for event in (frame(focus="secure"), frame(focus="unknown"), frame(rejected_before_execution=True),
                      dict(status="stale")):
            self.assertIn("还没确认", await self.run_frames(event, dict(status="cancelled")))
        self.assertFalse(self.commands())

    async def test_slow_model_receives_same_goal_poll(self):
        first = frame()
        self.calls.mac.side_effect = [SHARED, first, first, dict(status="cancelled")]
        started = asyncio.Event()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow(*args):
            loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(8)
            return "blocked"

        self.page.side_effect = slow
        task = asyncio.create_task(self.navigation.run())
        try:
            await asyncio.wait_for(started.wait(), 1)
            async with asyncio.timeout(6):
                while len(self.requests()) < 2:
                    await asyncio.sleep(.02)
            self.assertEqual(self.requests()[1]["command"], "poll")
        finally:
            release.set()
            await task
        self.assertFalse(self.commands())

    async def test_cancel_during_model_wait_does_not_dispatch(self):
        self.calls.mac.side_effect = [SHARED, frame(), dict(status="cancelled")]
        pending = asyncio.Event()

        async def inspect(event):
            pending.set()
            await asyncio.sleep(10)

        self.navigation.inspect = inspect
        task = asyncio.create_task(self.navigation.run())
        await asyncio.wait_for(pending.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual([r["command"] for r in self.requests()], ["start", "cancel"])


class VerificationTests(unittest.TestCase):
    @patch("computer_agent.model")
    def test_only_explicit_home_proof_verifies(self, model):
        for state, verified, expected in [
            ("home", True, "verified"), ("home", 1, "unverified"), ("loading", False, "loading"),
            ("blocked", True, "unverified"), ("other", False, "other"), ("unknown", False, "unverified"),
            ("url https://example.org", False, "unverified"),
        ]:
            model.return_value = {"content": json.dumps(dict(state=state, verified=verified))}
            self.assertEqual(computer_agent.bilibili_page(None, "jpeg"), expected)
            self.assertNotIn("tools", model.call_args.kwargs)
