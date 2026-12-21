"""Offline checks for JEV C text-only readiness decisions."""

import asyncio
import json
import unittest

import aiohttp

from realtime.intent import IntentShadow, Snapshot, TaskContext


URL = "mock://jev-readiness"
GOAL = "打开日历"
ANSWER = {"answers": {"can_start": {"type": "noul", "noul": .82}}}


class Journal:
    def __init__(self):
        self.events = []

    def event(self, name, **fields):
        self.events.append(dict(fields, event=name))


class Response:
    def __init__(self, body=ANSWER, status=200, error=None):
        self.body = body
        self.status = status
        self.error = error

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(None, (), status=self.status)

    async def json(self):
        if self.error is not None:
            raise self.error
        return self.body


class PostContext:
    def __init__(self, response=None, error=None):
        self.response = response or Response()
        self.error = error

    async def __aenter__(self):
        if self.error is not None:
            raise self.error
        return self.response

    async def __aexit__(self, *_):
        return False


class HTTP:
    def __init__(self, body=ANSWER):
        self.body = body
        self.calls = []

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return PostContext(Response(self.body))


def all_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from all_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from all_keys(item)


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    def snapshot(self, *, text="打开日历。", final=False, context=True):
        snap = Snapshot(
            1, 2, 3, text, "打开备忘录", 10.0, final, True,
            revision=7, before_eos=False, eos=False,
            history=({"role": "user", "content": "SECRET_HISTORY"},),
            jev_context=TaskContext(
                identity="SECRET_IDENTITY", revision=7, status="running", action="computer",
                pending=True, collecting=False, uncertain=True, outcome="interrupted",
                stage="execution", dispatched=True,
            ) if context else None,
        )
        # These attributes are deliberately not part of the readiness contract.
        snap.image = "data:image/jpeg;base64,SECRET_IMAGE"
        snap.screenshot = "SECRET_SCREEN"
        snap.ax = {"elements": [{"title": "SECRET_CONTROL"}]}
        snap.controls = [{"title": "SECRET_CONTROL"}]
        return snap

    def make(self, body=ANSWER, *, mode="readiness", streaming=True):
        http = HTTP(body)
        shadow = IntentShadow(http, URL, Journal(), jev_mode=mode)
        shadow.streaming = streaming
        self.addAsyncCleanup(shadow.close)
        return shadow, http

    async def decision(self, probability, *, snapshot=None):
        body = {"answers": {"can_start": {"type": "noul", "noul": probability}}}
        shadow, _ = self.make(body)
        return await shadow.decide(snapshot or self.snapshot())

    async def test_readiness_request_is_text_only_and_carries_task_context(self):
        snap = self.snapshot()
        shadow, http = self.make()

        result = await shadow.decide(snap)

        self.assertIsInstance(result, tuple)
        self.assertEqual(result[0], "READY")
        self.assertAlmostEqual(result[1], .82)
        self.assertEqual(shadow.jev_mode, "readiness")
        self.assertEqual(len(http.calls), 1)
        args, kwargs = http.calls[0]
        self.assertEqual(args, (URL,))
        self.assertNotIn("data", kwargs)
        self.assertNotIn("files", kwargs)
        payload = kwargs["json"]
        self.assertNotIn("images", payload)
        self.assertEqual(set(payload["questions"]), {"can_start"})
        question = payload["questions"]["can_start"]
        self.assertEqual(question["type"], "noul")
        self.assertIsInstance(question["instructions"], str)
        self.assertTrue(question["instructions"].strip())

        state = payload["state"]
        self.assertEqual(state["已有请求"], "打开备忘录")
        self.assertEqual(state["用户当前说"], GOAL)
        for field in ("turn", "speech_epoch", "window", "asr_final", "semantic_eos"):
            self.assertIn(field, state)
        self.assertEqual(state["task"]["status"], "running")
        self.assertEqual(state["task"]["revision"], 7)
        self.assertEqual(state["task"]["action"], "computer")
        self.assertTrue(state["pending_instruction"])
        self.assertFalse(state["collecting"])
        self.assertEqual(state["last_result"]["status"], "interrupted")
        self.assertEqual(state["last_result"]["stage"], "execution")
        self.assertTrue(state["last_result"]["uncertain"])
        self.assertTrue(state["last_result"]["dispatched"])

        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("SECRET_IDENTITY", serialized)
        self.assertNotIn("SECRET_HISTORY", serialized)
        self.assertNotIn("SECRET_IMAGE", serialized)
        self.assertNotIn("SECRET_SCREEN", serialized)
        self.assertNotIn("SECRET_CONTROL", serialized)
        keys = set(all_keys(payload))
        for forbidden in ("images", "image", "jpeg", "screenshot", "ax", "controls",
                          "elements", "accessibility_structure", "frame"):
            self.assertNotIn(forbidden, keys)

    async def test_readiness_threshold_is_inclusive_at_point_seven(self):
        for probability, expected in ((0, "NOT_READY"), (.69, "NOT_READY"),
                                      (.7, "READY"), (.7001, "READY"), (1, "READY")):
            with self.subTest(probability=probability):
                self.assertEqual(await self.decision(probability), (expected, probability))

    async def test_streaming_boundary_uses_semantic_text_and_final_flags(self):
        partial = self.snapshot(text="打开日历。", final=False)
        _, http = self.make()
        shadow = IntentShadow(http, URL, Journal(), jev_mode="readiness")
        shadow.streaming = True
        self.addAsyncCleanup(shadow.close)
        await shadow.decide(partial)
        state = http.calls[0][1]["json"]["state"]
        self.assertEqual(state["用户当前说"], GOAL)
        self.assertFalse(state["asr_final"])
        self.assertFalse(state["semantic_eos"])

        final = self.snapshot(text="打开日历。", final=True)
        _, http = self.make()
        shadow = IntentShadow(http, URL, Journal(), jev_mode="readiness")
        shadow.streaming = True
        self.addAsyncCleanup(shadow.close)
        await shadow.decide(final)
        state = http.calls[0][1]["json"]["state"]
        self.assertEqual(state["用户当前说"], "打开日历。")
        self.assertTrue(state["asr_final"])
        self.assertTrue(state["semantic_eos"])

    async def test_invalid_readiness_answers_never_become_ready(self):
        invalid = (
            None,
            {},
            {"answers": {}},
            {"answers": {"can_start": None}},
            {"answers": {"can_start": {"type": "choice", "noul": .9}}},
            {"answers": {"can_start": {"type": "noul", "noul": None}}},
            {"answers": {"can_start": {"type": "noul", "noul": True}}},
            {"answers": {"can_start": {"type": "noul", "noul": "0.9"}}},
            {"answers": {"can_start": {"type": "noul", "noul": -.01}}},
            {"answers": {"can_start": {"type": "noul", "noul": 1.01}}},
            {"answers": {"can_start": {"type": "noul", "noul": float("nan")}}},
            {"answers": {"can_start": {"type": "noul", "noul": float("inf")}}},
        )
        for body in invalid:
            with self.subTest(body=body):
                shadow, _ = self.make(body)
                with self.assertRaises((ValueError, KeyError, TypeError)):
                    await shadow.decide(self.snapshot())

    async def test_invalid_json_is_not_ready(self):
        shadow, _ = self.make()
        shadow.http = HTTP()
        shadow.http.post = lambda *args, **kwargs: PostContext(error=ValueError("invalid JSON"))
        with self.assertRaises(ValueError):
            await shadow.decide(self.snapshot())


if __name__ == "__main__":
    unittest.main()
