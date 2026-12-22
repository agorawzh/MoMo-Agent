"""Unit and gateway tests for multi-provider model quota & balance inspection."""
from __future__ import annotations

import asyncio
import base64
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Apps/MacApp/Runtime"))
sys.path.insert(0, str(ROOT / "Apps/MacApp/Access"))

import model_setup
import momo_agent
import provider_quota as pq
from rtc_transport import permitted_route
from superagent_gateway import SuperAgentGateway


def _make_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


class ProviderQuotaParserTests(unittest.TestCase):
    def test_codex_usage_windows_and_credits(self) -> None:
        token = _make_jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct_jwt_123"}})
        self.assertEqual(pq._extract_codex_jwt_account_id(token), "acct_jwt_123")

        captured: list[tuple[str, dict[str, str]]] = []

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            captured.append((url, headers))
            body = json.dumps({
                "plan_type": "plus",
                "rate_limit": {
                    "primary_window": {"used_percent": 27, "limit_window_seconds": 18000, "reset_at": 1_800_000_000},
                    "secondary_window": {"used_percent": 64, "limit_window_seconds": 604800, "reset_at": 1_800_500_000},
                },
                "credits": {"has_credits": True, "balance": "12.5"},
            }).encode("utf-8")
            return 200, body

        with patch.object(pq, "_read_codex_oauth_credentials", return_value=(token, "acct_jwt_123")):
            snap = pq.fetch_codex_quota(requester=fake_req, now=1_799_990_000.0)

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], pq.CODEX_USAGE_URL)
        self.assertEqual(captured[0][1]["ChatGPT-Account-Id"], "acct_jwt_123")
        self.assertEqual(snap.status, "ok")
        self.assertTrue(snap.supported)
        self.assertEqual(snap.provider_label, "Codex")
        self.assertEqual(snap.plan_type, "Plus")
        self.assertEqual(len(snap.buckets), 2)
        d = snap.to_dict()
        self.assertEqual(d["buckets"][0]["used_percent"], 27)
        self.assertEqual(d["buckets"][0]["remaining_percent"], 73)
        self.assertEqual(d["buckets"][1]["used_percent"], 64)
        self.assertEqual(d["buckets"][1]["remaining_percent"], 36)
        self.assertEqual(d["balance_text"], "额外额度 $12.50")
        self.assertFalse(d["exhausted"])
        self.assertNotIn(token, json.dumps(d))

    def test_codex_spend_control_monthly_fallback(self) -> None:
        snap = pq.parse_codex_usage_payload(
            {
                "plan_type": "team",
                "spend_control": {"individual_limit": {"remaining_percent": 0, "reset_at": 1_800_100_000}},
            },
            fetched_at=1000.0,
        )
        assert snap is not None
        self.assertTrue(snap.exhausted)
        self.assertEqual(snap.plan_type, "Team")
        self.assertEqual(len(snap.buckets), 1)
        self.assertEqual(snap.buckets[0].window, "30d")
        self.assertEqual(snap.to_dict()["buckets"][0]["used_percent"], 100)

    def test_codex_auth_error_prompts_relogin_in_model_settings(self) -> None:
        token = _make_jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct_jwt_123"}})
        with patch.object(pq, "_read_codex_oauth_credentials", return_value=(token, "acct_jwt_123")):
            snap = pq.fetch_codex_quota(requester=lambda *_a, **_kw: (401, b'{"detail":"token_expired"}'), now=1000.0)
        self.assertEqual(snap.status, "error")
        self.assertIn("设置 → 模型", snap.error)
        self.assertIn("重新登录", snap.error)

    def test_claude_oauth_usage_and_extra_usage(self) -> None:
        captured: list[tuple[str, dict[str, str]]] = []

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            captured.append((url, headers))
            return 200, json.dumps({
                "five_hour": {"utilization": 42.0, "resets_at": "2026-12-16T12:00:00Z"},
                "seven_day": {"utilization": 81.0, "resets_at": "2026-12-20T00:00:00Z"},
                "extra_usage": {"is_enabled": True, "used_credits": 350, "monthly_limit": 2000},
            }).encode("utf-8")

        with patch.object(pq, "_read_claude_oauth_token", return_value="sk-ant-oat01-secret-token"):
            snap = pq.fetch_claude_quota(requester=fake_req, now=1_799_990_000.0)

        self.assertEqual(captured[0][0], pq.CLAUDE_USAGE_URL)
        self.assertEqual(captured[0][1]["anthropic-beta"], "oauth-2025-04-20")
        self.assertEqual(snap.status, "ok")
        self.assertEqual(snap.provider_label, "Claude")
        self.assertEqual(len(snap.buckets), 2)
        self.assertEqual(snap.to_dict()["buckets"][0]["used_percent"], 42)
        self.assertEqual(snap.to_dict()["buckets"][1]["used_percent"], 81)
        self.assertEqual(snap.balance_text, "额外用量 $3.50 / $20.00")
        self.assertNotIn("sk-ant-oat01-secret-token", json.dumps(snap.to_dict()))

    def test_minimax_cn_and_overseas_hosts_and_dual_payload_formats(self) -> None:
        urls: list[str] = []

        def fake_percent_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            urls.append(url)
            return 200, json.dumps({
                "base_resp": {"status_code": 0},
                "model_remains": [
                    {"model_name": "speech-02", "current_interval_remaining_percent": 100},
                    {
                        "model_name": "MiniMax-M2.5",
                        "current_interval_remaining_percent": 73,
                        "remains_time": 9_240_000,
                        "current_weekly_remaining_percent": 36,
                        "weekly_remains_time": 385_200_000,
                    },
                ],
            }).encode("utf-8")

        snap_cn = pq.fetch_minimax_quota(
            "sk-cp-secret",
            "https://api.minimaxi.com/v1",
            model_id="MiniMax-M2.5-highspeed",
            requester=fake_percent_req,
            now=1_800_000_000.0,
        )
        self.assertEqual(urls[-1], pq.MINIMAX_CN_USAGE_URL)
        self.assertEqual(snap_cn.status, "ok")
        self.assertEqual(snap_cn.provider_label, "MiniMax")
        self.assertEqual(snap_cn.plan_type, "Token Plan")
        self.assertEqual(snap_cn.to_dict()["buckets"][0]["used_percent"], 27)
        self.assertEqual(snap_cn.to_dict()["buckets"][1]["used_percent"], 64)
        self.assertTrue(snap_cn.buckets[0].reset_time.endswith("Z"))
        self.assertTrue(snap_cn.buckets[1].reset_time.endswith("Z"))

        # Test count-based MiniMax payload where *_usage_count is remaining count.
        def fake_count_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            urls.append(url)
            return 200, json.dumps({
                "base_resp": {"status_code": 0},
                "model_remains": [
                    {
                        "model_name": "MiniMax-M2.5",
                        "current_interval_total_count": 1000,
                        "current_interval_usage_count": 250,
                        "end_time": 1_800_003_600_000,
                        "current_weekly_total_count": 5000,
                        "current_weekly_usage_count": 2000,
                        "weekly_end_time": 1_800_400_000_000,
                    }
                ],
            }).encode("utf-8")

        snap_io = pq.fetch_minimax_quota(
            "sk-cp-secret",
            "https://api.minimax.io/v1",
            model_id="MiniMax-M2.5",
            requester=fake_count_req,
            now=1_800_000_000.0,
        )
        self.assertEqual(urls[-1], pq.MINIMAX_OVERSEAS_USAGE_URL)
        self.assertEqual(snap_io.to_dict()["buckets"][0]["used_percent"], 75)
        self.assertEqual(snap_io.to_dict()["buckets"][1]["used_percent"], 60)

        # Auth error status_code 1004 never leaks raw upstream message.
        err_snap = pq.parse_minimax_usage_payload(
            {"base_resp": {"status_code": 1004, "status_msg": "internal secret leak token=xyz"}}
        )
        self.assertEqual(err_snap.status, "error")
        self.assertNotIn("secret leak", err_snap.error)

    def test_deepseek_balance_ordering_and_exhaustion(self) -> None:
        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            self.assertEqual(url, pq.DEEPSEEK_BALANCE_URL)
            return 200, json.dumps({
                "is_available": True,
                "balance_infos": [
                    {"currency": "USD", "total_balance": "4.50"},
                    {"currency": "CNY", "total_balance": "48.20"},
                ],
            }).encode("utf-8")

        snap = pq.fetch_deepseek_quota("sk-ds-secret", requester=fake_req, now=1000.0)
        self.assertEqual(snap.status, "ok")
        self.assertEqual(snap.provider_label, "DeepSeek")
        self.assertEqual(snap.balance_text, "可用余额 ¥48.20 / $4.50")
        self.assertFalse(snap.exhausted)

        low = pq.parse_deepseek_balance_payload({"is_available": False, "balance_infos": []})
        assert low is not None
        self.assertTrue(low.exhausted)
        self.assertEqual(low.balance_text, "余额不足")

    def test_zhipu_and_zai_coding_plan(self) -> None:
        seen_urls: list[str] = []

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            seen_urls.append(url)
            self.assertEqual(headers["Authorization"], "zp-key-123")
            return 200, json.dumps({
                "data": {
                    "level": "max",
                    "limits": [
                        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 35, "nextResetTime": 1_800_010_000_000},
                        {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "usage": 1000, "currentValue": 600, "nextResetTime": 1_800_500_000_000},
                        {"type": "TIME_LIMIT", "unit": 5, "number": 1, "percentage": 20},
                    ],
                }
            }).encode("utf-8")

        snap = pq.fetch_zhipu_quota("zp-key-123", "https://open.bigmodel.cn/api/coding/paas/v4", requester=fake_req, now=1000.0)
        self.assertEqual(seen_urls[-1], "https://open.bigmodel.cn/api/monitor/usage/quota/limit")
        self.assertEqual(snap.provider_label, "智谱 GLM")
        self.assertEqual(snap.plan_type, "Max")
        self.assertEqual([b.window for b in snap.buckets], ["5h", "7d", "30d"])
        self.assertEqual(snap.to_dict()["buckets"][0]["used_percent"], 35)
        self.assertEqual(snap.to_dict()["buckets"][1]["used_percent"], 60)

        snap_zai = pq.fetch_zhipu_quota("zp-key-123", "https://api.z.ai/api/coding/paas/v4", requester=fake_req, now=1000.0)
        self.assertEqual(seen_urls[-1], "https://api.z.ai/api/monitor/usage/quota/limit")
        self.assertEqual(snap_zai.provider_label, "Z.ai")

    def test_kimi_coding_plan_and_non_coding_fallback(self) -> None:
        calls: list[str] = []

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            calls.append(url)
            return 200, json.dumps({
                "limits": [
                    {"window": {"duration": 5, "timeUnit": "TIME_UNIT_HOUR"}, "detail": {"limit": 100, "used": 30, "resetTime": "2026-12-16T15:00:00Z"}}
                ],
                "usage": {"limit": 1000, "remaining": 400, "resetTime": "2026-12-21T00:00:00Z"},
                "usages": {"limit_month_total": {"used_ratio": 0.25, "reset_time": 1_801_000_000}},
            }).encode("utf-8")

        snap = pq.fetch_custom_api_quota("sk-kimi", "https://api.kimi.com/coding/v1", requester=fake_req, now=1000.0)
        self.assertEqual(calls, ["https://api.kimi.com/coding/v1/usages"])
        self.assertEqual(snap.provider_label, "Kimi")
        self.assertEqual([b.window for b in snap.buckets], ["5h", "7d", "30d"])
        self.assertEqual(snap.to_dict()["buckets"][0]["used_percent"], 30)
        self.assertEqual(snap.to_dict()["buckets"][1]["used_percent"], 60)
        self.assertEqual(snap.to_dict()["buckets"][2]["used_percent"], 25)

        # Standard non-coding Kimi or arbitrary custom API makes zero outbound calls.
        calls.clear()
        for url in ("https://api.kimi.com/v1", "https://api.example.com/v1", "http://127.0.0.1:11434/v1"):
            unsupported = pq.fetch_custom_api_quota("sk-any", url, requester=fake_req, now=1000.0)
            self.assertFalse(unsupported.supported)
            self.assertEqual(unsupported.status, "unavailable")
        self.assertEqual(calls, [])

    def test_no_redirect_handler_blocks_credential_redirects(self) -> None:
        handler = pq._NoRedirectHandler()
        req = urllib.request.Request("https://api.deepseek.com/user/balance", headers={"Authorization": "Bearer secret"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        self.assertEqual(ctx.exception.code, 302)
        ctx.exception.close()


class ProviderQuotaIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "agent"
        momo_agent.initialize(self.data, 8785)
        cfg_file = self.data / "profile/config.yaml"
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg["model"] = {
            "provider": "custom",
            "base_url": "https://api.minimaxi.com/v1",
            "default": "MiniMax-M2.5",
        }
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
        (self.data / "profile/.env").write_text("OPENAI_API_KEY=sk-cp-test-secret\n", encoding="utf-8")

    def test_saved_key_never_sent_to_different_override_host(self) -> None:
        called = False

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            nonlocal called
            called = True
            return 200, b"{}"

        snap = pq.fetch_active_model_quota(
            self.data,
            provider_override="custom",
            base_url_override="https://api.deepseek.com/v1",
            requester=fake_req,
            now=1000.0,
        )
        self.assertFalse(called)
        self.assertFalse(snap.supported)

    def test_codex_quota_never_falls_back_to_local_codex_cli_auth_when_momo_logged_out(self) -> None:
        cli_home = Path(self.tmp.name) / "local-codex-cli"
        cli_home.mkdir()
        cli_token = _make_jwt({
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_cli_only"},
            "exp": 4_102_444_800,
        })
        (cli_home / "auth.json").write_text(
            json.dumps({"tokens": {"access_token": cli_token, "refresh_token": "rt_cli_only"}}),
            encoding="utf-8",
        )
        called = False

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            nonlocal called
            called = True
            return 200, b"{}"

        with patch.dict(os.environ, {"CODEX_HOME": str(cli_home), "HOME": str(self.tmp.name)}, clear=False):
            snap = pq.fetch_active_model_quota(
                self.data,
                provider_override="codex",
                requester=fake_req,
                now=1000.0,
            )
        self.assertFalse(called)
        self.assertEqual(snap.status, "unavailable")
        self.assertEqual(snap.provider_label, "Codex")
        self.assertIn("尚未登录", snap.error)

    def test_codex_quota_reads_momo_hermes_auth_and_invalidates_cache_on_auth_change(self) -> None:
        cfg_file = self.data / "profile/config.yaml"
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg["model"] = {"provider": "openai-codex", "default": "gpt-5.4"}
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

        cli_home = Path(self.tmp.name) / "other-codex-cli"
        cli_home.mkdir()
        cli_token = _make_jwt({
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_cli_ignored"},
            "exp": 4_102_444_800,
        })
        (cli_home / "auth.json").write_text(
            json.dumps({"tokens": {"access_token": cli_token, "refresh_token": "rt_cli"}}),
            encoding="utf-8",
        )

        momo_token = _make_jwt({
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_momo_real"},
            "exp": 4_102_444_800,
        })
        auth_file = self.data / "profile/auth.json"
        seen_accounts: list[str] = []

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            seen_accounts.append(headers.get("ChatGPT-Account-Id", ""))
            return 200, json.dumps({
                "plan_type": "pro",
                "rate_limit": {
                    "primary_window": {"used_percent": 15, "limit_window_seconds": 18000, "reset_at": 1_800_000_000},
                },
            }).encode("utf-8")

        cache = pq.QuotaCache(ttl_seconds=60.0)
        with patch.dict(os.environ, {"CODEX_HOME": str(cli_home), "HOME": str(self.tmp.name)}, clear=False):
            # Before MoMo Codex login: unavailable despite local Codex CLI auth.json existing.
            before = cache.get(self.data, requester=fake_req, now=1000.0)
            self.assertEqual(before.status, "unavailable")
            self.assertEqual(seen_accounts, [])

            # After MoMo writes its own Codex OAuth store: cache busts automatically via auth.json fingerprint,
            # reads strictly read-only without rewriting auth.json or creating auth.lock, and caches follow-up calls.
            raw_auth = json.dumps({
                "auth_version": 1,
                "active_provider": "openai-codex",
                "providers": {
                    "openai-codex": {
                        "auth_mode": "chatgpt",
                        "tokens": {"access_token": momo_token, "refresh_token": "rt_momo"},
                        "last_refresh": "2026-12-18T10:00:00Z",
                    }
                },
            })
            auth_file.write_text(raw_auth, encoding="utf-8")
            os.utime(auth_file, ns=(auth_file.stat().st_atime_ns, auth_file.stat().st_mtime_ns + 5_000_000))
            after = cache.get(self.data, requester=fake_req, now=1010.0)
            self.assertEqual(after.status, "ok")
            self.assertEqual(after.plan_type, "Pro")
            self.assertEqual(seen_accounts, ["acct_momo_real"])
            self.assertEqual(auth_file.read_text(encoding="utf-8"), raw_auth)
            self.assertFalse((self.data / "profile/auth.lock").exists())

            # Second read inside TTL must hit QuotaCache (never self-bust by rewriting auth.json).
            cached = cache.get(self.data, requester=fake_req, now=1020.0)
            self.assertEqual(cached, after)
            self.assertEqual(seen_accounts, ["acct_momo_real"])

    def test_codex_quota_requires_refresh_token_on_singleton_and_reads_pool_oauth_readonly(self) -> None:
        auth_file = self.data / "profile/auth.json"
        momo_token = _make_jwt({
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_pool_real"},
            "exp": 4_102_444_800,
        })
        seen_accounts: list[str] = []

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            seen_accounts.append(headers.get("ChatGPT-Account-Id", ""))
            return 200, json.dumps({
                "plan_type": "plus",
                "rate_limit": {
                    "primary_window": {"used_percent": 100, "limit_window_seconds": 18000, "reset_at": 1_800_000_000},
                },
            }).encode("utf-8")

        # Singleton missing refresh_token does not count as logged in.
        auth_file.write_text(
            json.dumps({
                "providers": {"openai-codex": {"tokens": {"access_token": momo_token}}},
            }),
            encoding="utf-8",
        )
        missing_rt = pq.fetch_codex_quota(data_dir=self.data, requester=fake_req, now=1000.0)
        self.assertEqual(missing_rt.status, "unavailable")
        self.assertEqual(seen_accounts, [])

        # Pool entry with sk- API key is skipped; OAuth pool entry works read-only even during cooldown.
        pool_payload = json.dumps({
            "credential_pool": {
                "openai-codex": [
                    {"access_token": "sk-api-key-not-oauth"},
                    {
                        "access_token": momo_token,
                        "last_status": "exhausted",
                        "last_error_code": 429,
                        "last_error_reset_at": 4_102_444_800,
                    },
                ]
            }
        })
        auth_file.write_text(pool_payload, encoding="utf-8")
        pool_snap = pq.fetch_codex_quota(data_dir=self.data, requester=fake_req, now=1000.0)
        self.assertEqual(pool_snap.status, "ok")
        self.assertTrue(pool_snap.exhausted)
        self.assertEqual(seen_accounts, ["acct_pool_real"])
        self.assertEqual(auth_file.read_text(encoding="utf-8"), pool_payload)
        self.assertFalse((self.data / "profile/auth.lock").exists())

    def test_quota_cache_ttl_force_and_env_invalidation(self) -> None:
        calls = 0

        def fake_req(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
            nonlocal calls
            calls += 1
            return 200, json.dumps({
                "base_resp": {"status_code": 0},
                "model_remains": [
                    {"model_name": "MiniMax-M2.5", "current_interval_remaining_percent": 100 - calls * 10}
                ],
            }).encode("utf-8")

        cache = pq.QuotaCache(ttl_seconds=60.0)
        first = cache.get(self.data, requester=fake_req, now=1000.0)
        second = cache.get(self.data, requester=fake_req, now=1030.0)
        self.assertEqual(calls, 1)
        self.assertEqual(first, second)

        forced = cache.get(self.data, force=True, requester=fake_req, now=1035.0)
        self.assertEqual(calls, 2)
        self.assertEqual(forced.to_dict()["buckets"][0]["used_percent"], 20)

        # Updating .env mtime invalidates cache even inside TTL.
        env_path = self.data / "profile/.env"
        env_path.write_text("OPENAI_API_KEY=sk-cp-rotated\n", encoding="utf-8")
        os.utime(env_path, ns=(env_path.stat().st_atime_ns, env_path.stat().st_mtime_ns + 5_000_000))
        after_env = cache.get(self.data, requester=fake_req, now=1040.0)
        self.assertEqual(calls, 3)
        self.assertEqual(after_env.to_dict()["buckets"][0]["used_percent"], 30)

    def test_permitted_route_allowlist(self) -> None:
        self.assertEqual(permitted_route("GET", "/momo/v1/model/quota"), ("/momo/v1/model/quota", False, False))
        self.assertEqual(
            permitted_route("GET", "/momo/v1/model/quota?refresh=1"),
            ("/momo/v1/model/quota?refresh=1", False, False),
        )
        self.assertEqual(
            permitted_route("GET", "/momo/v1/model/quota?refresh=true"),
            ("/momo/v1/model/quota?refresh=true", False, False),
        )
        self.assertIsNone(permitted_route("POST", "/momo/v1/model/quota"))
        self.assertIsNone(permitted_route("GET", "/momo/v1/model/quota?refresh=1&extra=2"))
        self.assertIsNone(permitted_route("GET", "/momo/v1/model/quota?refresh=yes"))

    def test_model_setup_cli_quota_command(self) -> None:
        fake_snap = pq.QuotaSnapshot(
            provider="custom",
            provider_label="MiniMax",
            plan_type="Token Plan",
            buckets=(pq.QuotaBucket(id="session", name="5h 限额", window="5h", remaining_fraction=0.73),),
            summary="5h 限额 已用 27%",
            supported=True,
            status="ok",
            fetched_at=1000.0,
        )
        stdout = io.StringIO()
        with patch.object(pq, "fetch_active_model_quota", return_value=fake_snap) as mock_fetch, \
                patch.object(sys, "argv", ["model_setup.py", "quota", "--provider", "api", "--data-dir", str(self.data)]), \
                redirect_stdout(stdout):
            rc = model_setup.main()
        self.assertEqual(rc, 0)
        mock_fetch.assert_called_once()
        self.assertEqual(mock_fetch.call_args.kwargs["provider_override"], "custom")
        decoded = json.loads(stdout.getvalue().strip())
        self.assertEqual(decoded["provider_label"], "MiniMax")
        self.assertEqual(decoded["buckets"][0]["used_percent"], 27)

    def test_superagent_gateway_quota_endpoint(self) -> None:
        async def _run() -> None:
            conn = json.loads((self.data / "connection.json").read_text(encoding="utf-8"))
            gateway = SuperAgentGateway(
                self.data,
                conn,
                python_executable=Path(sys.executable),
                base_env=dict(os.environ),
                manage_dsh=False,
            )
            calls = 0

            def fake_get(data_dir: Path, *, force: bool = False, **kwargs) -> pq.QuotaSnapshot:
                nonlocal calls
                calls += 1
                return pq.QuotaSnapshot(
                    provider="custom",
                    provider_label="MiniMax",
                    plan_type="Token Plan",
                    buckets=(
                        pq.QuotaBucket(
                            id="session",
                            name="5h 限额",
                            window="5h",
                            remaining_fraction=0.5 if force else 0.73,
                        ),
                    ),
                    summary="5h 限额 已用 50%" if force else "5h 限额 已用 27%",
                    supported=True,
                    status="ok",
                    fetched_at=1000.0,
                )

            with patch.object(gateway._quota_cache, "get", side_effect=fake_get):
                app = gateway.create_app()
                async with TestClient(TestServer(app)) as client:
                    unauth = await client.get("/momo/v1/model/quota")
                    self.assertEqual(unauth.status, 401)

                    headers = {"Authorization": f"Bearer {gateway.api_key}"}
                    resp1 = await client.get("/momo/v1/model/quota", headers=headers)
                    self.assertEqual(resp1.status, 200)
                    body1 = await resp1.json()
                    self.assertEqual(body1["provider_label"], "MiniMax")
                    self.assertEqual(body1["buckets"][0]["used_percent"], 27)

                    resp2 = await client.get("/momo/v1/model/quota?refresh=1", headers=headers)
                    self.assertEqual(resp2.status, 200)
                    body2 = await resp2.json()
                    self.assertEqual(body2["buckets"][0]["used_percent"], 50)
            self.assertEqual(calls, 2)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
