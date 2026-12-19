"""Replay synthetic speech through Pipecat and the configured loopback Qwen.

Without --app all desktop receipts are simulated. With --app, use only a signed
test build and a temporary Chrome profile. No personal screen is sent to a model.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "Services/LiveVoice"), str(ROOT / "Apps/MacApp/Access")]
os.environ.setdefault("LOGURU_LEVEL", "WARNING")

from desktop_control import native_request, socket_path
from test_dive_scenarios import DiveScenario


def identifier():
    return str(uuid.uuid4())


@asynccontextmanager
async def desktop(app):
    from playwright.async_api import async_playwright

    app = app.resolve(strict=True)
    if app.parent in (Path("/Applications"), Path.home() / "Applications") or app.name != "MoMo Agent.app":
        raise ValueError("Pass the build product, not the installed application")
    subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)
    with tempfile.TemporaryDirectory(prefix="dive-smoke-") as temp:
        root = Path(temp)
        data = root / "Data"
        data.mkdir(mode=0o700)
        (data / "api-key").write_text(secrets.token_hex())
        (data / "connection.json").write_text(json.dumps(dict(workspace_id=identifier(),
            assistant_id=identifier(), instance_id=identifier(), base_url="http://127.0.0.1:49266")))
        call, viewer, proof, revision = (identifier() for _ in range(4))

        async def voice(action, **args):
            return await native_request(data, dict(actor="voice", op="voice-bridge", action=action,
                                                    call=call, revision=revision, **args))

        async def phone(action):
            return await native_request(data, dict(actor="human", op="voice-window", action=action,
                paired=True, viewer=viewer, proof=proof, revision=revision, call=call))

        def hosts():
            lines = subprocess.check_output(["ps", "-axo", "pid,command"], text=True).splitlines()
            return [int(line.split()[0]) for line in lines if str(app) in line and str(data) in line]

        try:
            subprocess.run(["open", "-g", "-n", str(app), "--args", "--data-dir", str(data),
                            "--repository", temp], check=True)
            async with asyncio.timeout(15):
                while not Path(socket_path(data)).exists():
                    await asyncio.sleep(.1)
            await asyncio.sleep(2)
            async with async_playwright() as pw:
                chrome = await pw.chromium.launch_persistent_context(str(root / "Chrome"), headless=False,
                    executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    args=["--no-first-run", "--no-default-browser-check"])
                try:
                    page = chrome.pages[0]
                    await page.goto("data:text/html,<title>Dive smoke</title><button>MoMo Agent</button>")
                    await page.bring_to_front()
                    await page.locator("button").click()
                    await asyncio.sleep(.6)
                    if not await page.evaluate("document.hasFocus()"):
                        raise RuntimeError("Isolated Chrome is not frontmost")
                    await voice("open", digest=hashlib.sha256(proof.encode()).hexdigest())
                    await phone("preview_display")
                    grant = await phone("allow_computer_direct")
                    if grant["status"] != "shared_direct":
                        raise RuntimeError("Test build needs the existing screen and AX grants")
                    loop = asyncio.get_running_loop()

                    def exchange(path, body):
                        if path == "/desktop/status":
                            state = asyncio.run(voice("status"))
                            return dict(direct=state.get("steering") is True, revision=state.get("revision"),
                                        stream_actions=state.get("stream_actions"))
                        if path != "/desktop/computer" or body.get("revision") != revision:
                            raise ValueError("Outside test scope")
                        if body["command"] == "step" and not body["text"].startswith("done "):
                            if body["text"] != "press cmd+t" or body.get("stream_action") != "navigate":
                                raise ValueError("Unexpected fixture action")
                            focused = asyncio.run_coroutine_threadsafe(page.evaluate("document.hasFocus()"), loop)
                            if not focused.result(2):
                                raise ValueError("Test browser lost focus")
                        result = asyncio.run(voice("computer", **{key: val for key, val in body.items()
                                                                if key not in ("revision", "id")}))
                        # The visual planner is replaced by one fixed test shortcut.
                        if "jpeg" in result:
                            result["jpeg"] = "fixture"
                            result.pop("ax", None)
                        return result

                    yield chrome, exchange
                finally:
                    await chrome.close()
        finally:
            try:
                if Path(socket_path(data)).exists():
                    await phone("revoke")
                    await voice("close")
            finally:
                for pid in hosts():
                    os.kill(pid, signal.SIGTERM)
                async with asyncio.timeout(8):
                    while hosts():
                        await asyncio.sleep(.1)
                sock = Path(socket_path(data))
                if sock.is_socket():
                    sock.unlink()
                if sock.parent.is_dir() and not any(sock.parent.iterdir()):
                    sock.parent.rmdir()


class Smoke(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.s = DiveScenario(self)
        del self.s.tasks.tools.run_inference  # real Qwen, no model fixture
        await self.s.start()

    async def test_split_request_after_failure(self):
        s = self.s
        s.mac.fail_markers.add("浏览器")
        await s.say("打开浏览器。")
        await s.wait_tasks("failed", 1)
        await s.say("打开那个。")
        await s.wait_final_processed(2)
        await s.say("备忘录。")
        await s.wait_tasks("verified", 1)
        starts = s.mac.commands("start")
        self.assertEqual(len(starts), 2)
        self.assertIn("备忘录", starts[1]["text"])

    async def test_literal_then_switch(self):
        s = self.s
        for n, text in enumerate(("逐字记录下一句。", "打开 Safari。", "打开日历。"), 1):
            await s.say(text)
            await s.wait_final_processed(n)
        await s.wait_tasks("verified", 1)
        starts = s.mac.commands("start")
        self.assertEqual(len(starts), 1)
        self.assertIn("日历", starts[0]["text"])
        self.assertNotIn("Safari", starts[0]["text"])

    async def test_new_tab_before_eos(self):
        if not options.app:
            self.skipTest("Pass --app to exercise the real Mac")
        async with desktop(options.app) as (browser, exchange):
            s = self.s
            s.calls.mac.side_effect = exchange
            def new_tab(http, event, task, timeout, **kwargs):
                if not task.get("attempted"):
                    task["attempted"] = True
                    return "press cmd+t"
                task["verified"] = len(browser.pages) == 2
                return "done 新标签页检查"
            s.command_patch.target.commands.side_effect = new_tab
            words = "在当前浏览器新建一个标签页。"
            self.assertEqual(len(browser.pages), 1)
            start = time.monotonic()
            try:
                async with browser.expect_page(timeout=10000):
                    await s.say(words, final=False, end=False)
            except Exception:
                print("Desktop fixture trace", s.journal.events)
                raise
            elapsed = round((time.monotonic() - start) * 1000)
            await s.journal.wait_count(lambda r: r["event"] == "dive_stream_receipt" and
                                       r["action"] == "navigate", 1, timeout=6)
            await s.finish(words)
            await s.wait_final_processed(1)
            await s.wait_tasks("verified", 1)
            self.assertEqual(len(browser.pages), 2)
            self.assertEqual(s.journal.count(lambda r: r["event"] == "dive_stream_step" and
                                            r["action"] == "navigate"), 1)
            print(f"Chrome opened exactly one new tab before final and EOS in {elapsed} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path)
    options = parser.parse_args()
    unittest.main(argv=[sys.argv[0]], verbosity=2)
