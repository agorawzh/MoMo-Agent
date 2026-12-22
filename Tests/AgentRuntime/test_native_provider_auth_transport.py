"""Unit tests for native Codex OAuth/transport and Anthropic/Claude OAuth transport modules."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "Apps/MacApp/Runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import anthropic_transport as at
import codex_auth as ca
import codex_transport as ct
import httpx
import provider_notice as pn


def _make_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


class CodexAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.profile = Path(self.tmp.name) / "profile"
        self.profile.mkdir(mode=0o700)

    def test_status_is_strictly_readonly_and_never_reads_codex_cli(self) -> None:
        cli_home = Path(self.tmp.name) / "cli-codex"
        cli_home.mkdir()
        cli_jwt = _make_jwt({"exp": 4_102_444_800})
        (cli_home / "auth.json").write_text(
            json.dumps({"tokens": {"access_token": cli_jwt, "refresh_token": "rt_cli"}}),
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"CODEX_HOME": str(cli_home), "HOME": self.tmp.name}, clear=False):
            status = ca.get_codex_auth_status(auth_dir=self.profile)
        self.assertFalse(status["logged_in"])
        self.assertFalse((self.profile / "auth.lock").exists())

    def test_save_status_and_locked_refresh_adopt_peer_rotation(self) -> None:
        expired_jwt = _make_jwt({"exp": 1000, "https://api.openai.com/auth": {"chatgpt_account_id": "acct_1"}})
        fresh_jwt = _make_jwt({"exp": 4_102_444_800, "https://api.openai.com/auth": {"chatgpt_account_id": "acct_1"}})

        ca.save_codex_tokens({"access_token": expired_jwt, "refresh_token": "rt_v1"}, auth_dir=self.profile)
        auth_path = self.profile / "auth.json"
        self.assertEqual(auth_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(ca.get_codex_auth_status(auth_dir=self.profile)["logged_in"])

        with patch.object(
            ca,
            "refresh_codex_oauth_pure",
            return_value={"access_token": fresh_jwt, "refresh_token": "rt_v2", "last_refresh": "2026-12-18T10:00:00Z"},
        ) as refresh_mock:
            creds = ca.resolve_codex_runtime_credentials(auth_dir=self.profile)
        refresh_mock.assert_called_once_with("rt_v1", timeout_seconds=20.0)
        self.assertEqual(creds["api_key"], fresh_jwt)
        stored = json.loads(auth_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["providers"]["openai-codex"]["tokens"]["refresh_token"], "rt_v2")

        # Subsequent call with fresh token does not refresh again.
        with patch.object(ca, "refresh_codex_oauth_pure") as no_refresh:
            creds2 = ca.resolve_codex_runtime_credentials(auth_dir=self.profile)
        no_refresh.assert_not_called()
        self.assertEqual(creds2["api_key"], fresh_jwt)

    def test_browser_login_port_busy_and_timeout_error_codes(self) -> None:
        with patch.object(ca, "_ReusableLoopbackHTTPServer", side_effect=OSError("address in use")):
            with self.assertRaises(ca.CodexAuthError) as ctx:
                ca.codex_browser_login(open_browser=False)
        self.assertEqual(ctx.exception.code, "codex_browser_port_busy")

        class _IdleServer:
            server_address = ("127.0.0.1", 1455)
            timeout = 0.01

            def __init__(self, _addr, _handler):
                pass

            def handle_request(self):
                return None

            def server_close(self):
                return None

        with patch.object(ca, "_ReusableLoopbackHTTPServer", _IdleServer):
            with self.assertRaises(ca.CodexAuthError) as ctx:
                ca.codex_browser_login(open_browser=False, timeout_seconds=0.02)
        self.assertEqual(ctx.exception.code, "codex_browser_callback_timeout")

    def test_force_refresh_adopts_peer_rotation_and_handles_deleted_store(self) -> None:
        old_jwt = _make_jwt({"exp": 4_102_444_800})
        new_jwt = _make_jwt({"exp": 4_102_500_000})
        ca.save_codex_tokens({"access_token": old_jwt, "refresh_token": "rt_v1"}, auth_dir=self.profile)

        # Case 1: peer rotates tokens (even only access_token) while we wait to enter lock.
        original_load = ca._load_auth_store
        calls = {"n": 0}

        def _peer_rotated_load(path: Path, *, backup_corrupt: bool = False):
            calls["n"] += 1
            store = original_load(path, backup_corrupt=backup_corrupt)
            if calls["n"] == 2:
                store["providers"]["openai-codex"]["tokens"] = {
                    "access_token": new_jwt,
                    "refresh_token": "rt_v1",
                }
            return store

        with patch.object(ca, "_load_auth_store", side_effect=_peer_rotated_load), \
                patch.object(ca, "refresh_codex_oauth_pure") as refresh_mock:
            creds = ca.resolve_codex_runtime_credentials(auth_dir=self.profile, force_refresh=True)
        refresh_mock.assert_not_called()
        self.assertEqual(creds["api_key"], new_jwt)

        # Case 2: store disappears right before refresh lock reads it -> CodexAuthError(relogin_required=True).
        calls["n"] = 0

        def _deleted_load(path: Path, *, backup_corrupt: bool = False):
            calls["n"] += 1
            if calls["n"] == 2:
                return {"version": 1, "providers": {}}
            return original_load(path, backup_corrupt=backup_corrupt)

        with patch.object(ca, "_load_auth_store", side_effect=_deleted_load), \
                patch.object(ca, "refresh_codex_oauth_pure") as refresh_mock:
            with self.assertRaises(ca.CodexAuthError) as ctx:
                ca.resolve_codex_runtime_credentials(auth_dir=self.profile, force_refresh=True)
        refresh_mock.assert_not_called()
        self.assertEqual(ctx.exception.code, "codex_auth_missing")
        self.assertTrue(ctx.exception.relogin_required)

    def test_transient_oserror_does_not_corrupt_auth_store_and_dead_pool_is_skipped(self) -> None:
        auth_path = self.profile / "auth.json"
        auth_path.write_text(json.dumps({"version": 1, "providers": {}}), encoding="utf-8")

        with patch.object(Path, "read_text", side_effect=PermissionError("busy")):
            with self.assertRaises(PermissionError):
                ca.save_codex_tokens({"access_token": "a", "refresh_token": "r"}, auth_dir=self.profile)
        self.assertFalse((self.profile / "auth.json.corrupt").exists())

        # Corrupt JSON does create a backup and still saves cleanly.
        auth_path.write_text("{corrupt", encoding="utf-8")
        ca.save_codex_tokens({"access_token": "a2", "refresh_token": "r2"}, auth_dir=self.profile)
        self.assertTrue((self.profile / "auth.json.corrupt").is_file())

        # Dead credential_pool entries must not report logged_in or resolve credentials.
        auth_path.write_text(
            json.dumps({
                "version": 1,
                "providers": {},
                "credential_pool": {
                    "openai-codex": [
                        {"access_token": "dead_tok", "last_status": "dead"},
                    ]
                },
            }),
            encoding="utf-8",
        )
        self.assertFalse(ca.get_codex_auth_status(auth_dir=self.profile)["logged_in"])
        with self.assertRaises(ca.CodexAuthError) as ctx:
            ca.resolve_codex_runtime_credentials(auth_dir=self.profile)
        self.assertTrue(ctx.exception.relogin_required)

    def test_refresh_error_preserves_status_code_and_classifies_as_auth(self) -> None:
        resp_400 = httpx.Response(
            400,
            json={"error": {"code": "refresh_token_reused", "message": "already used"}},
        )
        err = ca._decode_refresh_error(resp_400)
        self.assertEqual(err.status_code, 400)
        self.assertEqual(err.code, "refresh_token_reused")
        self.assertTrue(err.relogin_required)
        notice = pn.classify_provider_issue(err, provider="codex")
        self.assertIsNotNone(notice)
        self.assertEqual(notice["kind"], "auth")

    def test_browser_login_ignores_stray_requests_and_closes_socket_on_callback_error(self) -> None:
        # 1. Stray GETs without code/error must not abort the login flow.
        import threading

        probe_errors: list[BaseException] = []
        probe_threads: list[threading.Thread] = []

        def _drive_browser(auth_url: str) -> None:
            parsed = urlsplit(auth_url)
            q = parse_qs(parsed.query)
            redirect_uri = q["redirect_uri"][0]
            state = q["state"][0]
            base = redirect_uri.rsplit("/auth/callback", 1)[0]

            def _send_requests() -> None:
                try:
                    # 404 favicon
                    with self.assertRaises(urllib.error.HTTPError) as e404:
                        urllib.request.urlopen(f"{base}/favicon.ico", timeout=2)
                    self.assertEqual(e404.exception.code, 404)
                    e404.exception.close()
                    # 400 stray callback with no code/error
                    with self.assertRaises(urllib.error.HTTPError) as e400:
                        urllib.request.urlopen(redirect_uri, timeout=2)
                    self.assertEqual(e400.exception.code, 400)
                    e400.exception.close()
                    # Real callback succeeds with 200 HTML
                    with urllib.request.urlopen(f"{redirect_uri}?code=ok_code&state={state}", timeout=2) as resp:
                        self.assertEqual(resp.status, 200)
                except BaseException as exc:  # pragma: no cover - surfaced below
                    probe_errors.append(exc)

            t = threading.Thread(target=_send_requests, daemon=True)
            probe_threads.append(t)
            t.start()

        with patch.object(ca, "CODEX_BROWSER_CALLBACK_PORT", 0), \
                patch.object(
                    ca,
                    "_codex_browser_exchange_code",
                    return_value={"access_token": "acc_1", "refresh_token": "rt_1"},
                ) as exchange:
            result = ca.codex_browser_login(open_browser=False, on_authorize=_drive_browser, timeout_seconds=5)
        for t in probe_threads:
            t.join(timeout=2)
        self.assertEqual(probe_errors, [])
        self.assertEqual(result["tokens"]["access_token"], "acc_1")
        self.assertEqual(exchange.call_args.args[0], "ok_code")

        # 2. If on_authorize raises, server_close() must still run so the port is released.
        closed = {"called": False}

        class _TrackingServer(ca._ReusableLoopbackHTTPServer):
            def server_close(self) -> None:
                closed["called"] = True
                super().server_close()

        def _boom(_url: str) -> None:
            raise RuntimeError("emit failed")

        with patch.object(ca, "CODEX_BROWSER_CALLBACK_PORT", 0), \
                patch.object(ca, "_ReusableLoopbackHTTPServer", _TrackingServer):
            with self.assertRaises(RuntimeError):
                ca.codex_browser_login(open_browser=False, on_authorize=_boom, timeout_seconds=2)
        self.assertTrue(closed["called"])

    def test_oauth_http_client_handles_clash_no_proxy_and_schemeless_proxy(self) -> None:
        with patch.dict(
            os.environ,
            {
                "NO_PROXY": "127.0.0.1,localhost,[::1],[::1]/128",
                "HTTPS_PROXY": "127.0.0.1:7890",
                "ALL_PROXY": "socks://127.0.0.1:7891",
            },
            clear=False,
        ):
            with ca._oauth_http_client(timeout=5.0) as client:
                self.assertIsInstance(client, httpx.Client)


class CodexTransportTests(unittest.TestCase):
    def test_headers_extract_account_and_residency_for_official_endpoint_only(self) -> None:
        jwt = _make_jwt({
            "https://api.openai.com/auth": {
                "chatgpt_account_id": "acct_momo",
                "chatgpt_data_residency": "us",
            }
        })
        official_kwargs: dict = {"default_headers": {"User-Agent": "override-me", "X-Custom": "keep"}}
        ct.apply_required_codex_headers(official_kwargs, access_token=jwt, base_url="https://chatgpt.com/backend-api/codex")
        headers = official_kwargs["default_headers"]
        self.assertEqual(headers["ChatGPT-Account-ID"], "acct_momo")
        self.assertEqual(headers["x-openai-internal-codex-residency"], "us")
        self.assertEqual(headers["originator"], "momo-agent")
        self.assertEqual(headers["X-Custom"], "keep")

        proxy_kwargs: dict = {}
        ct.apply_required_codex_headers(proxy_kwargs, access_token=jwt, base_url="https://proxy.example.com/backend-api/codex")
        self.assertEqual(proxy_kwargs, {})

    def test_no_proxy_matching_handles_cidr_wildcard_and_ports(self) -> None:
        self.assertTrue(ct._host_matches_no_proxy("127.0.0.1", 8765, "127.0.0.0/8"))
        self.assertTrue(ct._host_matches_no_proxy("sub.local.test", 443, "*.local.test"))
        self.assertTrue(ct._host_matches_no_proxy("api.example.com", 8443, "api.example.com:8443"))
        self.assertFalse(ct._host_matches_no_proxy("api.example.com", 443, "api.example.com:8443"))
        self.assertTrue(ct._host_matches_no_proxy("anything.invalid", 443, "*"))

    def test_codex_completions_adapter_emits_typed_parts_and_assembles_tool_calls(self) -> None:
        captured: dict = {}

        def fake_responses_create(**kwargs):
            captured.update(kwargs)
            events = [
                SimpleNamespace(
                    type="response.output_item.added",
                    item=SimpleNamespace(type="function_call", id="fc_1", call_id="call_1", name="search_memory", arguments=""),
                ),
                SimpleNamespace(type="response.function_call_arguments.delta", item_id="fc_1", delta='{"query":"pipi"}'),
                SimpleNamespace(
                    type="response.output_item.done",
                    item=SimpleNamespace(type="function_call", id="fc_1", call_id="call_1", name="search_memory", arguments='{"query":"pipi"}'),
                ),
                SimpleNamespace(
                    type="response.completed",
                    response=SimpleNamespace(
                        status="completed",
                        output=None,
                        usage=SimpleNamespace(input_tokens=12, output_tokens=5, total_tokens=17),
                    ),
                ),
            ]

            class _Stream:
                def __iter__(self):
                    return iter(events)

                def close(self):
                    return None

            return _Stream()

        fake_client = SimpleNamespace(responses=SimpleNamespace(create=fake_responses_create))
        adapter = ct.CodexCompletionsAdapter(fake_client, "gpt-5.4")
        resp = adapter.create(
            model="gpt-5.4",
            messages=[
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Who is Pipi?"},
                {
                    "role": "assistant",
                    "content": "Checking.",
                    "tool_calls": [{"id": "c0", "type": "function", "function": {"name": "search_memory", "arguments": "{}"}}],
                },
                {"role": "tool", "tool_call_id": "c0", "content": "Pipi is a cat."},
            ],
            tools=[{"type": "function", "function": {"name": "search_memory", "description": "search", "parameters": {"type": "object", "properties": {}}}}],
            timeout=30,
        )
        self.assertEqual(captured["instructions"], "Be concise.")
        self.assertEqual(captured["input"][0], {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Who is Pipi?"}]})
        self.assertEqual(captured["input"][1], {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Checking."}]})
        self.assertEqual(captured["input"][2]["type"], "function_call")
        self.assertEqual(captured["input"][3], {"type": "function_call_output", "call_id": "c0", "output": "Pipi is a cat."})
        self.assertFalse(captured["store"])
        self.assertTrue(captured["stream"])
        self.assertEqual(resp.choices[0].finish_reason, "tool_calls")
        self.assertEqual(resp.choices[0].message.tool_calls[0].id, "call_1")
        self.assertEqual(resp.choices[0].message.tool_calls[0].function.name, "search_memory")
        self.assertEqual(resp.choices[0].message.tool_calls[0].function.arguments, '{"query":"pipi"}')
        self.assertEqual(resp.usage.total_tokens, 17)

    def test_keepalive_client_handles_clash_no_proxy_and_async_mode(self) -> None:
        self.assertEqual(ct.normalize_proxy_url("socks://127.0.0.1:7890"), "socks5://127.0.0.1:7890")
        self.assertEqual(ct.normalize_proxy_url("127.0.0.1:7890"), "http://127.0.0.1:7890")
        with patch.dict(
            os.environ,
            {
                "NO_PROXY": "127.0.0.1,localhost,[::1],[::1]/128",
                "HTTPS_PROXY": "127.0.0.1:7890",
            },
            clear=False,
        ):
            sync_client = ct.build_keepalive_http_client(base_url="https://chatgpt.com/backend-api/codex")
            async_client = ct.build_keepalive_http_client(base_url="https://chatgpt.com/backend-api/codex", async_mode=True)
            self.assertIsInstance(sync_client, httpx.Client)
            self.assertIsInstance(async_client, httpx.AsyncClient)
            sync_client.close()

    def test_codex_stream_handles_multi_message_streamed_args_dropped_stream_and_failure_body(self) -> None:
        class _ListStream:
            def __init__(self, items):
                self._items = items

            def __iter__(self):
                return iter(self._items)

            def close(self):
                return None

        # 1. Dropped stream without terminal event must raise RuntimeError (never silent empty reply).
        dropped_client = SimpleNamespace(
            responses=SimpleNamespace(create=lambda **_kw: _ListStream([
                SimpleNamespace(type="response.output_text.delta", delta="partial"),
            ]))
        )
        with self.assertRaises(RuntimeError):
            ct.CodexCompletionsAdapter(dropped_client, "gpt-5.4").create(
                model="gpt-5.4",
                messages=[{"role": "user", "content": "hi"}],
            )

        # 2. Multi-message output_item.done + streamed tool args preserved over empty done.arguments.
        multi_events = [
            SimpleNamespace(
                type="response.output_item.done",
                item=SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text="Part 1. ")]),
            ),
            SimpleNamespace(
                type="response.output_item.done",
                item=SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text="Part 2.")]),
            ),
            SimpleNamespace(
                type="response.output_item.added",
                item=SimpleNamespace(type="function_call", id="fc_2", call_id="call_2", name="lookup", arguments=""),
            ),
            SimpleNamespace(type="response.function_call_arguments.delta", item_id="fc_2", delta='{"k":1}'),
            SimpleNamespace(
                type="response.output_item.done",
                item=SimpleNamespace(type="function_call", id="fc_2", call_id="call_2", name="lookup", arguments=""),
            ),
            SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(status="completed", output=None, usage=None),
            ),
        ]
        multi_client = SimpleNamespace(responses=SimpleNamespace(create=lambda **_kw: _ListStream(multi_events)))
        res = ct.CodexCompletionsAdapter(multi_client, "gpt-5.4").create(
            model="gpt-5.4",
            messages=[
                {"role": "system", "content": [{"type": "text", "text": "Sys block"}]},
                {"role": "user", "content": "hi"},
            ],
        )
        self.assertEqual(res.choices[0].message.content, "Part 1. Part 2.")
        self.assertEqual(res.choices[0].message.tool_calls[0].function.arguments, '{"k":1}')

        # 3. response.failed preserves structured body/status_code for provider_notice classification.
        failed_events = [
            SimpleNamespace(
                type="response.failed",
                response=SimpleNamespace(
                    error=SimpleNamespace(code="usage_limit_reached", message="weekly quota reached", status_code=429)
                ),
            )
        ]
        failed_client = SimpleNamespace(responses=SimpleNamespace(create=lambda **_kw: _ListStream(failed_events)))
        with self.assertRaises(RuntimeError) as ctx:
            ct.CodexCompletionsAdapter(failed_client, "gpt-5.4").create(
                model="gpt-5.4",
                messages=[{"role": "user", "content": "hi"}],
            )
        notice = pn.classify_provider_issue(ctx.exception, provider="codex")
        self.assertIsNotNone(notice)
        self.assertEqual(notice["kind"], "quota")


class AnthropicTransportTests(unittest.TestCase):
    def test_oauth_token_classification(self) -> None:
        self.assertTrue(at.is_oauth_token("sk-ant-oat01-xyz"))
        self.assertTrue(at.is_oauth_token("eyJhbGciOi"))
        self.assertTrue(at.is_oauth_token("cc-token"))
        self.assertFalse(at.is_oauth_token("sk-ant-api03-xyz"))
        self.assertFalse(at.is_oauth_token("sk-ant-admin-xyz"))
        self.assertFalse(at.is_oauth_token(""))

    def test_build_anthropic_kwargs_normalizes_model_oauth_tools_and_thinking(self) -> None:
        kwargs = at.build_anthropic_kwargs(
            model="anthropic/claude-sonnet-4.6",
            messages=[
                {"role": "system", "content": "System instructions."},
                {"role": "user", "content": "Search now"},
                {
                    "role": "assistant",
                    "content": "   ",
                    "tool_calls": [{"id": "call:1", "type": "function", "function": {"name": "web_search", "arguments": '{"q":"hi"}'}}],
                },
                {"role": "tool", "tool_call_id": "call:1", "content": "result"},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "web_search",
                        "description": "Search web",
                        "parameters": {
                            "type": "object",
                            "properties": {"q": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
                        },
                    },
                }
            ],
            max_tokens=1024,
            reasoning_config={"enabled": False},
            is_oauth=True,
        )
        self.assertEqual(kwargs["model"], "claude-sonnet-4-6")
        self.assertEqual(kwargs["system"][0]["text"], at._CLAUDE_CODE_SYSTEM_PREFIX)
        self.assertEqual(kwargs["tools"][0]["name"], "mcp__web_search")
        self.assertEqual(kwargs["tools"][0]["input_schema"]["properties"]["q"], {"type": "string"})
        self.assertEqual(kwargs["messages"][1]["content"][0]["name"], "mcp__web_search")
        self.assertEqual(kwargs["messages"][1]["content"][0]["id"], "call_1")
        self.assertEqual(kwargs["messages"][2]["content"][0]["tool_use_id"], "call_1")
        self.assertEqual(kwargs["thinking"], {"type": "disabled"})

        # Mandatory-thinking Claude family must omit thinking:disabled.
        fable = at.build_anthropic_kwargs(
            model="claude-fable-5",
            messages=[{"role": "user", "content": "Hi"}],
            tools=None,
            max_tokens=32,
            reasoning_config={"enabled": False},
            is_oauth=True,
        )
        self.assertNotIn("thinking", fable)

    def test_read_claude_code_credentials_prefers_valid_over_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_file = Path(tmp) / ".credentials.json"
            cred_file.write_text(
                json.dumps({
                    "claudeAiOauth": {
                        "accessToken": "sk-ant-oat-file-valid",
                        "refreshToken": "rt-file",
                        "expiresAt": 4_102_444_800_000,
                    }
                }),
                encoding="utf-8",
            )
            expired_kc = {
                "claudeAiOauth": {
                    "accessToken": "sk-ant-oat-kc-expired",
                    "refreshToken": "rt-kc",
                    "expiresAt": 1_000,
                }
            }
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": tmp}, clear=False), \
                    patch.object(at, "_read_keychain_payload", return_value=expired_kc):
                creds = at.read_claude_code_credentials()
        self.assertIsNotNone(creds)
        self.assertEqual(creds["accessToken"], "sk-ant-oat-file-valid")

    def test_create_anthropic_message_streams_and_falls_back_when_unsupported(self) -> None:
        final_msg = SimpleNamespace(content=[SimpleNamespace(type="text", text="streamed")])

        class _FakeStream:
            _raw_stream = None

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                yield SimpleNamespace(type="message_stop")

            def get_final_message(self):
                return final_msg

        client = SimpleNamespace(messages=SimpleNamespace(stream=MagicMock(return_value=_FakeStream()), create=MagicMock()))
        res = at.create_anthropic_message(client, {"model": "claude-sonnet-4-6", "messages": []})
        self.assertIs(res, final_msg)
        client.messages.create.assert_not_called()

        fallback_msg = SimpleNamespace(content=[SimpleNamespace(type="text", text="created")])
        fallback_client = SimpleNamespace(
            messages=SimpleNamespace(
                stream=MagicMock(side_effect=RuntimeError("stream not supported on endpoint")),
                create=MagicMock(return_value=fallback_msg),
            )
        )
        res2 = at.create_anthropic_message(fallback_client, {"model": "claude-sonnet-4-6", "messages": []})
        self.assertIs(res2, fallback_msg)

    def test_third_party_jwt_and_host_matching_skip_claude_code_oauth_transforms(self) -> None:
        self.assertFalse(at._is_third_party("https://api.anthropic.com"))
        self.assertTrue(at._is_third_party("https://evil-anthropic.com/v1"))
        self.assertTrue(at._is_third_party("https://api.minimaxi.com/anthropic"))

        kwargs = at.build_anthropic_kwargs(
            model="MiniMax-M2.5",
            messages=[
                {"role": "system", "content": "Helper."},
                {"role": "user", "content": "Run tool"},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {"name": "web_search", "description": "s", "parameters": {"type": "object"}},
                }
            ],
            max_tokens=256,
            is_oauth=True,
            base_url="https://api.minimaxi.com/anthropic",
        )
        self.assertEqual(kwargs["tools"][0]["name"], "web_search")
        self.assertNotIn(at._CLAUDE_CODE_SYSTEM_PREFIX, json.dumps(kwargs.get("system", [])))

    def test_build_anthropic_kwargs_strips_orphaned_tool_blocks_and_handles_clash_no_proxy(self) -> None:
        kwargs = at.build_anthropic_kwargs(
            model="claude-sonnet-4-6",
            messages=[
                {"role": "user", "content": "Start"},
                {
                    "role": "assistant",
                    "content": "Calling both",
                    "tool_calls": [
                        {"id": "orphan_call", "type": "function", "function": {"name": "a", "arguments": "{}"}},
                        {"id": "paired_call", "type": "function", "function": {"name": "b", "arguments": "{}"}},
                    ],
                },
                {"role": "tool", "tool_call_id": "paired_call", "content": "ok"},
                {"role": "tool", "tool_call_id": "stray_result", "content": "orphan"},
            ],
            tools=None,
            max_tokens=256,
            is_oauth=False,
        )
        assistant_blocks = kwargs["messages"][1]["content"]
        tool_use_ids = [b["id"] for b in assistant_blocks if b.get("type") == "tool_use"]
        self.assertEqual(tool_use_ids, ["paired_call"])
        user_tool_results = [
            b["tool_use_id"]
            for m in kwargs["messages"]
            if m["role"] == "user" and isinstance(m["content"], list)
            for b in m["content"]
            if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
        self.assertEqual(user_tool_results, ["paired_call"])

        with patch.dict(
            os.environ,
            {
                "NO_PROXY": "127.0.0.1,localhost,[::1]",
                "HTTPS_PROXY": "127.0.0.1:7890",
                "ALL_PROXY": "socks://127.0.0.1:7891",
            },
            clear=False,
        ):
            client = at.build_anthropic_client("sk-ant-oat01-test", "https://api.anthropic.com", timeout=5)
            client.close()

    def test_claude_refresh_mirrors_keychain_when_file_write_fails_and_preserves_metadata(self) -> None:
        existing_kc = {
            "claudeAiOauth": {
                "accessToken": "sk-ant-oat-old",
                "refreshToken": "rt-old",
                "expiresAt": 1000,
                "scopes": ["user:inference", "user:profile"],
                "subscriptionType": "max",
                "rateLimitTier": "default_claude_max_20x",
            }
        }
        mirrored_payloads: list[dict] = []

        def _fake_security(cmd, *, input="", **_kw):
            self.assertEqual(cmd, ["security", "-i"])
            hex_blob = input.strip().rsplit(" -X ", 1)[1]
            mirrored_payloads.append(json.loads(bytes.fromhex(hex_blob).decode("utf-8")))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        class _FakeUrlResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "access_token": "sk-ant-oat-new",
                    "refresh_token": "rt-new",
                    "expires_in": 3600,
                }).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": tmp}, clear=False), \
                    patch.object(at.platform, "system", return_value="Darwin"), \
                    patch.object(at, "_find_keychain_item", return_value=("acct", existing_kc)), \
                    patch.object(at, "_read_keychain_payload", return_value=existing_kc), \
                    patch.object(at.subprocess, "run", side_effect=_fake_security), \
                    patch.object(at, "_atomic_write_credentials_file", side_effect=OSError("ro fs")), \
                    patch.object(at.urllib.request, "urlopen", return_value=_FakeUrlResp()):
                refreshed = at._refresh_claude_code_token(dict(existing_kc["claudeAiOauth"]))

        self.assertEqual(refreshed, "sk-ant-oat-new")
        self.assertEqual(len(mirrored_payloads), 1)
        oauth = mirrored_payloads[0]["claudeAiOauth"]
        self.assertEqual(oauth["accessToken"], "sk-ant-oat-new")
        self.assertEqual(oauth["refreshToken"], "rt-new")
        self.assertEqual(oauth["scopes"], ["user:inference", "user:profile"])
        self.assertEqual(oauth["subscriptionType"], "max")
        self.assertEqual(oauth["rateLimitTier"], "default_claude_max_20x")

    def test_claude_auth_error_wraps_as_model_setup_error_and_classifies_as_auth(self) -> None:
        from backends.superagent.backend import ClaudeAuthProvider
        from model_setup import ModelSetupError

        with patch.object(at, "read_claude_code_credentials", return_value=None):
            with self.assertRaises(ModelSetupError) as ctx:
                ClaudeAuthProvider().resolve_credentials("claude-sonnet-4-6")
        self.assertEqual(ctx.exception.issue_kind, "auth")

        raw = at.AnthropicAuthError("请先通过 Claude Code 登录 Claude 订阅账号。")
        notice = pn.classify_provider_issue(raw, provider="claude")
        self.assertIsNotNone(notice)
        self.assertEqual(notice["kind"], "auth")


if __name__ == "__main__":
    unittest.main()
