"""Unit tests for Scripts/attach-testflight-build.py retry, fallback, and preservation invariants."""
from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import unittest
import urllib.error


SCRIPT_PATH = Path(__file__).resolve().parents[2] / "Scripts" / "attach-testflight-build.py"
SPEC = importlib.util.spec_from_file_location("attach_testflight_build", SCRIPT_PATH)
assert SPEC and SPEC.loader
attach_tf = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = attach_tf
SPEC.loader.exec_module(attach_tf)


def _http_error(code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://api.appstoreconnect.apple.com/v1/test",
        code=code,
        msg=f"HTTP {code}",
        hdrs=None,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class AttachTestFlightBuildTests(unittest.TestCase):
    def _base_handler(
        self,
        *,
        group_builds_state: dict[str, str],
        on_attach: list,
        review_status: int = 201,
    ):
        calls: list[tuple[str, str]] = []

        def api(method: str, path: str, body=None):
            calls.append((method, path))
            if method == "GET" and path.startswith("/v1/builds?"):
                return {
                    "data": [
                        {
                            "id": "build-170",
                            "attributes": {
                                "processingState": "VALID",
                                "usesNonExemptEncryption": False,
                                "expired": False,
                            },
                        }
                    ],
                    "included": [],
                }
            if method == "GET" and path.endswith("/betaBuildLocalizations"):
                return {
                    "data": [
                        {"id": "loc-zh", "attributes": {"locale": "zh-Hans", "whatsNew": "zh"}},
                        {"id": "loc-en", "attributes": {"locale": "en-US", "whatsNew": "en"}},
                    ]
                }
            if method == "GET" and path == f"/v1/betaGroups/{attach_tf.BETA_GROUP_ID}":
                return {"data": {"id": attach_tf.BETA_GROUP_ID, "attributes": {"name": "Public"}}}
            if method == "GET" and path.startswith(f"/v1/betaGroups/{attach_tf.BETA_GROUP_ID}/builds"):
                return {
                    "data": [
                        {"id": bid, "attributes": {"version": ver}}
                        for bid, ver in group_builds_state.items()
                    ]
                }
            if method == "GET" and path.startswith("/v1/buildBetaDetails"):
                return {"data": []}
            if method == "POST" and ("/relationships/betaGroups" in path or "/relationships/builds" in path):
                handler = on_attach.pop(0)
                return handler(path, body)
            if method == "POST" and path == "/v1/betaAppReviewSubmissions":
                if review_status >= 400:
                    raise _http_error(review_status, '{"errors":[{"code":"ENTITY_UNPROCESSABLE.INVALID_QC_STATE"}]}')
                return {}
            raise AssertionError(f"Unexpected call: {method} {path}")

        return api, calls

    def test_retries_transient_404_and_attaches_via_canonical_builds_endpoint(self) -> None:
        group_state = {"build-168": "168"}
        sleeps: list[float] = []

        def fail_404(path, body):
            raise _http_error(404, '{"errors":[{"code":"NOT_FOUND"}]}')

        def succeed_attach(path, body):
            self.assertEqual(path, "/v1/builds/build-170/relationships/betaGroups")
            group_state["build-170"] = "170"
            return {}

        # Attempt 1: both endpoints 404; attempt 2: builds->betaGroups succeeds; review already submitted (422).
        api, _ = self._base_handler(
            group_builds_state=group_state,
            on_attach=[fail_404, fail_404, succeed_attach],
            review_status=422,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = attach_tf.attach_build(
                api,
                "0.8.44",
                "170",
                sleep_fn=sleeps.append,
                whats_new_fn=lambda v, b: {"zh-Hans": "zh", "en-US": "en"},
                attach_backoffs=(10, 15),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [10])
        self.assertIn("build-170", group_state)

    def test_falls_back_to_beta_groups_endpoint_when_builds_endpoint_fails(self) -> None:
        group_state = {"build-168": "168"}

        def fail_404(path, body):
            self.assertIn("/relationships/betaGroups", path)
            raise _http_error(404, '{"errors":[{"code":"NOT_FOUND"}]}')

        def succeed_fallback(path, body):
            self.assertIn("/relationships/builds", path)
            group_state["build-170"] = "170"
            return {}

        api, _ = self._base_handler(
            group_builds_state=group_state,
            on_attach=[fail_404, succeed_fallback],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = attach_tf.attach_build(
                api,
                "0.8.44",
                "170",
                sleep_fn=lambda _: None,
                whats_new_fn=lambda v, b: {"zh-Hans": "zh", "en-US": "en"},
                attach_backoffs=(10,),
            )
        self.assertEqual(rc, 0)
        self.assertIn("build-170", group_state)

    def test_skips_attach_when_already_present_and_rejects_missing_previous_builds(self) -> None:
        # Already in group -> no POST attach call.
        group_state = {"build-168": "168", "build-170": "170"}
        api, calls = self._base_handler(group_builds_state=group_state, on_attach=[], review_status=422)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = attach_tf.attach_build(
                api,
                "0.8.44",
                "170",
                sleep_fn=lambda _: None,
                whats_new_fn=lambda v, b: {"zh-Hans": "zh", "en-US": "en"},
            )
        self.assertEqual(rc, 0)
        self.assertFalse(any(m == "POST" and "/relationships/" in p for m, p in calls))

        # If a previous build disappeared during attach, must raise SystemExit.
        dropped_state = {"build-168": "168"}

        def drop_prev_and_add_new(path, body):
            dropped_state.clear()
            dropped_state["build-170"] = "170"
            return {}

        api2, _ = self._base_handler(group_builds_state=dropped_state, on_attach=[drop_prev_and_add_new])
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(SystemExit, "Missing previous beta builds"):
                attach_tf.attach_build(
                    api2,
                    "0.8.44",
                    "170",
                    sleep_fn=lambda _: None,
                    whats_new_fn=lambda v, b: {"zh-Hans": "zh", "en-US": "en"},
                )


if __name__ == "__main__":
    unittest.main()
