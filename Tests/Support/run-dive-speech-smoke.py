"""Replay synthetic speech through Pipecat and the configured loopback Qwen.

Without --app all desktop receipts are simulated. With --app, use only a signed
test build and a temporary Chrome profile. No personal screen is sent to a model.
"""
import argparse
import asyncio
import base64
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
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "Services/LiveVoice"), str(ROOT / "Apps/MacApp/Access")]
os.environ.setdefault("LOGURU_LEVEL", "WARNING")

from desktop_control import native_request, socket_path
from sessions import HTTP
import vision_cache
import freefall
from test_dive_scenarios import DiveScenario


def identifier():
    return str(uuid.uuid4())


@asynccontextmanager
async def desktop(app, *, page_down=False, accessibility=False, form=False, search=False):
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
                            "--repository", temp, "-ApplePersistenceIgnoreState", "YES"], check=True)
            async with asyncio.timeout(15):
                while not Path(socket_path(data)).exists():
                    await asyncio.sleep(.1)
            await asyncio.sleep(2)
            async with async_playwright() as pw:
                flags = ["--no-first-run", "--no-default-browser-check"]
                if accessibility or form:
                    flags.append("--force-renderer-accessibility")
                chrome = await pw.chromium.launch_persistent_context(str(root / "Chrome"), headless=False,
                    executable_path="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    # Chrome startup warning bars can be AX dialogs. Geometry warmup
                    # intentionally refuses overlays on the active window.
                    ignore_default_args=["--enable-automation"] if accessibility or form else None,
                    chromium_sandbox=accessibility or form,
                    args=flags)
                try:
                    page = chrome.pages[0]
                    await page.goto("data:text/html,<title>Dive smoke</title><button>MoMo Agent</button>")
                    if page_down:
                        await page.evaluate("""() => {
                          document.body.style.height = "8000px";
                          document.body.style.background = "linear-gradient(white, darkblue)";
                          window.pageKeys = 0;
                          window.onkeydown = e => { if (e.key === 'PageDown') window.pageKeys++; };
                        }""")
                    await page.bring_to_front()
                    await page.locator("button").click()
                    await asyncio.sleep(.6)
                    if not await page.evaluate("document.hasFocus()"):
                        raise RuntimeError("Isolated Chrome is not frontmost")
                    await voice("open", digest=hashlib.sha256(proof.encode()).hexdigest())
                    await phone("preview_display")
                    grant = await phone("allow_computer_direct")
                    if grant["status"] != "shared_direct":
                        raise RuntimeError(f"Test desktop grant failed ({grant['status']})")
                    # The share overlay can briefly become frontmost on startup.
                    # Return to the isolated tab before producing any ASR event.
                    await asyncio.sleep(.6)
                    await page.bring_to_front()
                    await page.wait_for_function("document.hasFocus()", timeout=3000)
                    loop = asyncio.get_running_loop()

                    prepared_digest = None
                    field = None

                    def exchange(path, body):
                        nonlocal prepared_digest, field
                        if path == "/desktop/status":
                            state = asyncio.run(voice("status"))
                            return dict(direct=state.get("steering") is True, revision=state.get("revision"),
                                        stream_actions=state.get("stream_actions"))
                        if path == "/desktop/preobserve":
                            if "ax_for" in body:
                                return asyncio.run(voice("preobserve_ax", observation=body["ax_for"]))
                            snapshot = asyncio.run(voice("preobserve"))
                            if snapshot.get("jpeg"):
                                prepared_digest = hashlib.sha256(snapshot["jpeg"].encode()).digest()
                            return {k: snapshot.get(k) for k in ("status", "observation", "ax_geometry")}
                        if path == "/desktop/computer" and accessibility:
                            if body["command"] != "start":
                                raise ValueError("Read-only observation only")
                            current = asyncio.run(voice("computer", command="start", goal=identifier(),
                                                        text="查看当前页面", observation=body["observation"]))
                            current_digest = hashlib.sha256(current.get("jpeg", "").encode()).digest()
                            return dict(status=current.get("status"), prepared=current.get("prepared"),
                                        same_image=prepared_digest == current_digest,
                                        prefix=vision_cache.ax_prefix(current))
                        if path != "/desktop/computer" or body.get("revision") != revision:
                            raise ValueError("Outside test scope")
                        if body["command"] == "step" and not body["text"].startswith("done "):
                            expected = "press pagedown" if page_down else "press cmd+t"
                            if search and body["text"] == "press return":
                                check = page.evaluate("""document.hasFocus() &&
                                    document.activeElement === document.querySelector('#query') &&
                                    document.activeElement.value === 'Cedar' && window.submits === 0""")
                                if not asyncio.run_coroutine_threadsafe(check, loop).result(2):
                                    raise ValueError("Search is outside the isolated fixture")
                            elif form:
                                if body["text"] != "wait 250" and (
                                        not field or body.get("element") != field or
                                        not (body["text"].startswith("click ") or body["text"] == "type Cedar")):
                                    raise ValueError("Only the synthetic field is authorized")
                            elif body["text"] != expected or (not page_down and body.get("stream_action") != "navigate"):
                                raise ValueError("Unexpected fixture action")
                            focused = asyncio.run_coroutine_threadsafe(page.evaluate("document.hasFocus()"), loop)
                            if not focused.result(2):
                                raise ValueError("Test browser lost focus")
                        result = asyncio.run(voice("computer", **{key: val for key, val in body.items()
                                                                if key not in ("revision", "id")}))
                        # The visual planner is replaced by one fixed test shortcut.
                        if "jpeg" in result:
                            result["jpeg"] = "fixture"
                            if form:
                                field = freefall.named_field(result, "Project")
                            else:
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

    async def test_read_only_geometry_matches_native_observation(self):
        if not options.app:
            self.skipTest("Pass --app to exercise the real Mac")
        async with desktop(options.app, accessibility=True) as (browser, exchange):
            page = browser.pages[0]
            await page.evaluate("""() => {
                const field = document.createElement("input");
                document.body.prepend(field);
                field.focus();
                for (let i=0; i<64; i++) {
                    const control = document.createElement('button');
                    control.textContent = 'test label ' + i;
                    document.body.append(control);
                }
            }""")
            await page.wait_for_function("document.hasFocus()")
            await page.wait_for_function("document.activeElement.tagName === 'INPUT'")
            ready = await asyncio.to_thread(exchange, "/desktop/preobserve", {})
            self.assertEqual(ready["status"], "ok")
            self.assertTrue(ready["ax_geometry"])
            token = ready["observation"]
            stale = await asyncio.to_thread(exchange, "/desktop/preobserve", {"ax_for": "wrong"})
            self.assertEqual(stale.get("status"), "stale")
            geometry = await asyncio.to_thread(exchange, "/desktop/preobserve", {"ax_for": token})
            self.assertEqual(geometry.get("status"), "ok", geometry.get("reason"))
            self.assertEqual(geometry["frame"], token)
            self.assertNotIn("jpeg", geometry)
            for item in geometry["ax"]["elements"]:
                self.assertFalse(set(item) - {"n", "role", "x", "y", "w", "h", "enabled"})
            prefix = vision_cache.ax_prefix(geometry)
            self.assertTrue(prefix)
            self.assertTrue(await page.evaluate("document.hasFocus()"))
            live = await asyncio.to_thread(exchange, "/desktop/computer", dict(command="start", observation=token))
            self.assertEqual(live["status"], "decide")
            self.assertTrue(live["prepared"] and live["same_image"])
            self.assertEqual(prefix, live["prefix"])
            print("Read-only Mac geometry, controls:", len(geometry["ax"]["elements"]))

    async def test_bound_form_edit_only_changes_the_named_field(self):
        if not options.app:
            self.skipTest("Pass --app to exercise the real Mac")
        async with desktop(options.app, form=True) as (browser, exchange):
            page = browser.pages[0]
            await page.set_content('<input aria-label="Owner" value="Other"><input aria-label="Project">'
                                   '<script>window.writes=0;document.oninput=()=>window.writes++</script>')
            await page.locator("input").first.click()
            await page.wait_for_function("document.hasFocus() && document.activeElement.tagName === 'INPUT'")
            await page.wait_for_timeout(600)
            s = self.s
            s.calls.mac.side_effect = exchange
            async def classify(request):
                return dict(goal="填写 Project", relation="new", stream="edit", source="literal",
                            field="Project", literal="Cedar")
            s.dive.predict = classify
            loop = asyncio.get_running_loop()
            def readback(*args, **kwargs):
                check = page.evaluate("document.activeElement.getAttribute('aria-label') === 'Project' "
                                      "? document.activeElement.value : null")
                value = asyncio.run_coroutine_threadsafe(check, loop).result(2)
                return dict(content=json.dumps(dict(target=value is not None, text=value)))
            with patch("computer_agent.model", side_effect=readback):
                await s.say("把 Cedar 填到 Project")
                await s.journal.wait_count(lambda e: e["event"] == "call_task" and e["state"] != "running",
                                           1, timeout=12)
            self.assertEqual(s.tasks.goal.state, "verified", str(s.journal.events))
            self.assertEqual(await page.locator("input").first.input_value(), "Other")
            self.assertEqual(await page.locator("input").last.input_value(), "Cedar")
            self.assertEqual(await page.evaluate("window.writes"), 1)

    async def test_search_continues_after_ax_focus_once(self):
        if not options.app:
            self.skipTest("Pass --app to exercise the real Mac")
        async with desktop(options.app, form=True, search=True) as (browser, exchange):
            page = browser.pages[0]
            await page.set_content("""
                <input id="owner" aria-label="Owner" value="Other"><input id="query" aria-label="Project"><output></output>
                <script>
                window.writes = window.submits = 0;
                const input = document.querySelector('#query');
                input.oninput = () => window.writes++;
                input.onkeydown = e => {
                    if (e.key !== 'Enter') return;
                    e.preventDefault();
                    window.submits++;
                    document.querySelector('output').textContent = input.value;
                };
                </script>""")
            await page.locator("#owner").click()
            await page.wait_for_function("document.hasFocus() && document.activeElement.id === 'owner'")
            await page.wait_for_timeout(600)
            s = self.s
            s.calls.mac.side_effect = exchange
            loop = asyncio.get_running_loop()

            async def classify(request):
                # Inject the misleading one-click budget seen in the offline reproduction.
                return dict(goal="查找 Cedar", stream="navigate", relation="new",
                            literal="Cedar", effect="click", count=1)

            def planner(http, event, task, timeout, **kwargs):
                state = page.evaluate("""[document.activeElement.id, window.writes,
                    window.submits, document.querySelector('output').textContent]""")
                focused, writes, submits, result = asyncio.run_coroutine_threadsafe(state, loop).result(2)
                if "Before finishing" in event["context"]:
                    task["verified"] = writes == submits == 1 and result == "Cedar"
                    return "done 核验结果"
                if submits:
                    return "done 核验结果"
                if writes:
                    return "press return"
                field = freefall.named_field(event, "Project")
                if not field:
                    return "wait 250"
                return f'type #{field} "Cedar"' if focused == "query" else f"focus #{field}"

            s.dive.predict = classify
            s.command_patch.target.commands.side_effect = planner
            await s.say("查找 Cedar")
            await s.wait_tasks("running", 1)
            await s.journal.wait_count(lambda e: e["event"] == "call_task" and e["state"] != "running",
                                       1, timeout=12)
            self.assertEqual(s.tasks.goal.state, "verified", str(s.journal.events))
            self.assertEqual(s.journal.count(lambda e: e.get("auxiliary_focus") is True), 1)
            self.assertEqual(await page.locator("#owner").input_value(), "Other")
            self.assertEqual(await page.evaluate("[window.writes,window.submits]"), [1, 1])
            print("AX focus, one text input, one Enter and a verified local result")

    async def test_generic_planner_repeating_page_down_only_moves_once(self):
        if not options.app:
            self.skipTest("Pass --app to exercise the real Mac")
        async with desktop(options.app, page_down=True) as (browser, exchange):
            s = self.s
            page = browser.pages[0]
            s.calls.mac.side_effect = exchange
            # Force the generic route that used to bypass the scroll counter.
            async def classify(request):
                return dict(action="computer", goal="向下翻一页", relation="new", stream="navigate")
            s.dive.predict = classify
            loop = asyncio.get_running_loop()

            def planner(http, event, task, timeout, **kwargs):
                if "Before finishing" in event["context"]:
                    check = page.evaluate("window.pageKeys === 1 && window.scrollY > 0")
                    task["verified"] = asyncio.run_coroutine_threadsafe(check, loop).result(2)
                    return "done 检查翻页"
                return "press pagedown"

            s.command_patch.target.commands.side_effect = planner
            await s.say("向下翻一页")
            await s.journal.wait_count(lambda e: e["event"] == "call_task" and e["state"] == "verified",
                                       1, timeout=12)
            self.assertEqual(await page.evaluate("window.pageKeys"), 1)
            self.assertGreater(await page.evaluate("window.scrollY"), 0)
            self.assertEqual(s.journal.count(lambda e: e["event"] == "dive_repeat_blocked"), 1)
            self.assertEqual(s.journal.count(lambda e: e["event"] == "dive_action_receipt"), 1)
            print("Generic repeated PageDown produced one key event and a verified page movement")

    async def test_page_navigation_after_unverified_goal(self):
        if not options.app:
            self.skipTest("Pass --app to exercise the real Mac")
        s = self.s
        # Only the old, inconclusive receipt is simulated.
        async def classify(request):
            current = json.loads(request[-1]["content"])["current"]
            if current == "打开阅读器":
                return dict(action="computer", goal=current, relation="new")
            return dict(action="computer", goal="在当前阅读器中向下翻一页", relation="continue",
                        stream="navigate", effect="scroll")
        s.dive.predict = classify
        s.dive.http = HTTP

        async with desktop(options.app, page_down=True) as (browser, exchange):
            page = browser.pages[0]
            loop = asyncio.get_running_loop()
            await page.evaluate("""() => {
              document.body.innerHTML = '<h1>阅读器 / Reader</h1><p>Page 1 of 8</p>' +
                '<p>Sample document with more content below. Page Down to continue.</p>'.repeat(60);
            }""")

            async def read_fixture():
                if not page.url.startswith("data:text/html,") or not await page.evaluate("document.hasFocus()"):
                    raise RuntimeError("Test page lost focus")
                # Only this locally generated web page is available to the verifier.
                return base64.b64encode(await page.screenshot(type="jpeg")).decode()

            def route(path, body):
                if path == "/desktop/observe":
                    image = asyncio.run_coroutine_threadsafe(read_fixture(), loop).result(3)
                    return dict(status="ok", scope="display", jpeg=image)
                if body.get("command") == "start" and body.get("text") == "打开阅读器":
                    return dict(status="finished")
                return exchange(path, body)

            s.calls.mac.side_effect = route
            await s.say("打开阅读器")
            await s.wait_tasks("unverified", 1)

            def planner(http, event, task, timeout, **kwargs):
                if "Before finishing" in event["context"]:
                    check = page.evaluate("window.pageKeys === 1 && window.scrollY > 0")
                    task["verified"] = asyncio.run_coroutine_threadsafe(check, loop).result(2)
                    return "done 检查翻页"
                return "press pagedown"

            s.command_patch.target.commands.side_effect = planner
            await s.say("下一页")
            await s.journal.wait_count(lambda e: e["event"] == "call_task" and e["state"] == "verified",
                                       1, timeout=14)
            self.assertEqual(await page.evaluate("window.pageKeys"), 1)
            self.assertGreater(await page.evaluate("window.scrollY"), 0)
            print("Unverified predecessor, fresh Qwen screen check, one physical PageDown")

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
            receipts = [e for e in s.journal.events if e["event"] == "dive_action_receipt"]
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0]["lines"], ["dispatched"])
            self.assertTrue(receipts[0]["dispatched"])
            self.assertEqual(s.tasks.goal.receipt.step_id, receipts[0]["step_id"])
            self.assertEqual(s.journal.count(lambda r: r["event"] == "dive_stream_step" and
                                            r["action"] == "navigate"), 1)
            print(f"Chrome opened exactly one new tab before final and EOS in {elapsed} ms")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path)
    options = parser.parse_args()
    unittest.main(argv=[sys.argv[0]], verbosity=2)
