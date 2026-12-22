"""Unit tests for MoMo's standalone host web search & extraction module (`web_search.py`)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIR = str(REPO_ROOT / "Apps/MacApp/Runtime")
if RUNTIME_DIR not in sys.path:
    sys.path.insert(0, RUNTIME_DIR)

import momo_cli
import web_search


def _mcp_json(text: str, *, is_error: bool = False) -> web_search.HttpResponse:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
        },
        ensure_ascii=False,
    )
    return web_search.HttpResponse(status_code=200, text=body, content_type="application/json")


def _mcp_sse(text: str) -> web_search.HttpResponse:
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}},
        ensure_ascii=False,
    )
    return web_search.HttpResponse(
        status_code=200,
        text=f"event: message\r\ndata: {payload}\r\n\r\n",
        content_type="text/event-stream",
    )


class StandaloneWebSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        web_search.clear_search_cache()

    def tearDown(self) -> None:
        web_search.clear_search_cache()

    def test_keyless_providers_parse_parallel_exa_sse_cjk_and_keenable(self) -> None:
        # 1. Parallel JSON payload
        def parallel_http(method, url, **kwargs):
            self.assertEqual(url, web_search.PARALLEL_MCP_URL)
            tool = kwargs["json_body"]["params"]["name"]
            if tool == "web_search":
                return _mcp_json(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "url": "https://example.org/p1",
                                    "title": "Parallel Article",
                                    "excerpts": ["first excerpt", "second excerpt"],
                                }
                            ]
                        }
                    )
                )
            return _mcp_json(
                json.dumps(
                    {
                        "results": [
                            {
                                "url": "https://example.org/p1",
                                "title": "Parallel Article",
                                "full_content": "Full body from Parallel",
                            }
                        ]
                    }
                )
            )

        with patch.object(web_search, "_next_ring_order", return_value=["parallel", "exa", "keenable"]):
            res = web_search.host_web_search("distributed systems", limit=4, http_request=parallel_http, env={})
            self.assertTrue(res["success"])
            self.assertEqual(res["data"]["provider"], "parallel")
            self.assertEqual(res["data"]["web"][0]["url"], "https://example.org/p1")
            self.assertIn("first excerpt second excerpt", res["data"]["web"][0]["description"])

            ext = web_search.host_web_extract(
                ["https://example.org/p1"],
                http_request=parallel_http,
                env={},
                url_checker=lambda _u: True,
            )
            self.assertEqual(ext["results"][0]["content"], "Full body from Parallel")
            self.assertIsNone(ext["results"][0]["error"])

        # 2. Exa SSE payload with CJK + U+2028 / U+0085 inside text (must NOT slice SSE frame)
        exa_text = (
            "Title: 中文架构笔记\n"
            "URL: https://example.org/exa-1\n"
            "Published: 2026-12-10\n"
            "Highlights: 第一段\u2028第二段\u0085总结内容\n"
            "\n---\n"
            "Title: Second Hit\n"
            "URL: https://example.org/exa-2\n"
            "Highlights: concise snippet"
        )

        def exa_http(method, url, **kwargs):
            self.assertEqual(url, web_search.EXA_MCP_URL)
            tool = kwargs["json_body"]["params"]["name"]
            if tool == "web_search_exa":
                return _mcp_sse(exa_text)
            return _mcp_sse("# 中文标题\n正文内容在这里。")

        with patch.object(web_search, "_next_ring_order", return_value=["exa", "parallel", "keenable"]):
            res_exa = web_search.host_web_search("中文架构", limit=5, http_request=exa_http, env={})
            self.assertTrue(res_exa["success"])
            self.assertEqual(res_exa["data"]["provider"], "exa")
            self.assertEqual(len(res_exa["data"]["web"]), 2)
            self.assertEqual(res_exa["data"]["web"][0]["title"], "中文架构笔记")

            ext_exa = web_search.host_web_extract(
                ["https://example.org/exa-1"],
                http_request=exa_http,
                env={},
                url_checker=lambda _u: True,
            )
            self.assertEqual(ext_exa["results"][0]["title"], "中文标题")
            self.assertIn("正文内容", ext_exa["results"][0]["content"])

        # 3. Keenable REST payload
        def keenable_http(method, url, **kwargs):
            self.assertEqual(kwargs["headers"]["X-Keenable-Title"], "momo-agent")
            if url.endswith("/v1/search/public"):
                return web_search.HttpResponse(
                    status_code=200,
                    text=json.dumps(
                        {
                            "results": [
                                {"url": "https://example.org/k1", "title": "Keenable Hit", "snippet": "fast search"}
                            ]
                        }
                    ),
                )
            return web_search.HttpResponse(
                status_code=200,
                text=json.dumps({"url": "https://example.org/k1", "title": "Keenable Page", "content": "page body"}),
            )

        with patch.object(web_search, "_next_ring_order", return_value=["keenable", "parallel", "exa"]):
            res_k = web_search.host_web_search("keenable query", limit=3, http_request=keenable_http, env={})
            self.assertTrue(res_k["success"])
            self.assertEqual(res_k["data"]["provider"], "keenable")
            self.assertEqual(res_k["data"]["web"][0]["url"], "https://example.org/k1")

            ext_k = web_search.host_web_extract(
                ["https://example.org/k1"],
                http_request=keenable_http,
                env={},
                url_checker=lambda _u: True,
            )
            self.assertEqual(ext_k["results"][0]["content"], "page body")

    def test_keyless_ring_failover_and_error_aggregation(self) -> None:
        calls: list[str] = []

        def flaky_http(method, url, **kwargs):
            calls.append(url)
            if url == web_search.PARALLEL_MCP_URL:
                return web_search.HttpResponse(status_code=429, text="rate limit exceeded")
            if url == web_search.EXA_MCP_URL:
                raise web_search.WebSearchError("request failed: timed out")
            if url.startswith(web_search.KEENABLE_API_URL):
                return web_search.HttpResponse(
                    status_code=200,
                    text=json.dumps(
                        {"results": [{"url": "https://example.org/ok", "title": "Fallback Win", "snippet": "survived"}]}
                    ),
                )
            raise AssertionError(f"Unexpected URL {url}")

        with patch.object(web_search, "_next_ring_order", return_value=["parallel", "exa", "keenable"]):
            res = web_search.host_web_search("failover test", limit=3, http_request=flaky_http, env={})
        self.assertTrue(res["success"])
        self.assertEqual(res["data"]["provider"], "keenable")
        self.assertEqual(calls, [web_search.PARALLEL_MCP_URL, web_search.EXA_MCP_URL, f"{web_search.KEENABLE_API_URL}/v1/search/public"])

        # All providers fail (including DDG 202 anti-bot): logs warning and surfaces aggregated error.
        def all_fail_http(method, url, **kwargs):
            if url.startswith(web_search.DDG_HTML_URL):
                return web_search.HttpResponse(status_code=202, text="<html>challenge</html>")
            return web_search.HttpResponse(status_code=503, text="service unavailable")

        with patch.object(web_search, "_next_ring_order", return_value=["parallel", "exa", "keenable"]), \
                self.assertLogs("momo.web_search", level="WARNING") as captured:
            failed = web_search.host_web_search("outage test", limit=3, http_request=all_fail_http, env={})
        self.assertFalse(failed["success"])
        self.assertIn("parallel: HTTP 503", failed["error"])
        self.assertIn("exa: HTTP 503", failed["error"])
        self.assertIn("keenable: HTTP 503", failed["error"])
        self.assertIn("duckduckgo-html: HTTP 202", failed["error"])
        self.assertTrue(any("exhausted all providers" in line for line in captured.output))

    def test_optional_keyed_providers_precede_keyless_ring(self) -> None:
        seen_urls: list[str] = []

        def keyed_http(method, url, **kwargs):
            seen_urls.append(url)
            if url == "https://api.tavily.com/search":
                self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tvly-test")
                return web_search.HttpResponse(
                    status_code=200,
                    text=json.dumps(
                        {"results": [{"url": "https://example.org/tv", "title": "Tavily Hit", "content": "keyed"}]}
                    ),
                )
            if url == web_search.BRAVE_SEARCH_URL:
                self.assertEqual(kwargs["headers"]["X-Subscription-Token"], "brv-test")
                return web_search.HttpResponse(
                    status_code=200,
                    text=json.dumps(
                        {"web": {"results": [{"url": "https://example.org/brv", "title": "Brave Hit", "description": "fast"}]}}
                    ),
                )
            raise AssertionError(f"Should not hit keyless endpoint {url}")

        r_tavily = web_search.host_web_search("q1", http_request=keyed_http, env={"TAVILY_API_KEY": "tvly-test"})
        self.assertEqual(r_tavily["data"]["provider"], "tavily")
        r_brave = web_search.host_web_search("q2", http_request=keyed_http, env={"BRAVE_SEARCH_API_KEY": "brv-test"})
        self.assertEqual(r_brave["data"]["provider"], "brave")
        self.assertEqual(seen_urls, ["https://api.tavily.com/search", web_search.BRAVE_SEARCH_URL])

    def test_ssrf_guard_redirect_blocking_and_direct_http_fallback(self) -> None:
        self.assertFalse(web_search.is_public_http_url("http://127.0.0.1:8775/health"))
        self.assertFalse(web_search.is_public_http_url("http://192.168.1.5/admin"))
        self.assertFalse(web_search.is_public_http_url("http://localhost:8000/"))
        self.assertFalse(web_search.is_public_http_url("https://foo.local/secret"))
        self.assertFalse(web_search.is_public_http_url("http://198.18.0.58/literal-fake-ip"))
        self.assertFalse(web_search.is_public_http_url("file:///etc/passwd"))

        # Public domain resolving to TUN Fake-IP (198.18.0.0/15) is permitted for proxy users.
        fake_addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.42", 443))]
        with patch.object(socket, "getaddrinfo", return_value=fake_addrinfo):
            self.assertTrue(web_search.is_public_http_url("https://example.org/article"))

        # Extract preserves input order, blocks private URL without network calls, falls back to direct HTTP
        # for readable HTML, and blocks redirects to loopback!
        def mixed_http(method, url, **kwargs):
            if url in (web_search.PARALLEL_MCP_URL, web_search.EXA_MCP_URL) or url.startswith(web_search.KEENABLE_API_URL):
                return web_search.HttpResponse(status_code=429, text="rate limit")
            if url == "https://public.example.org/post":
                return web_search.HttpResponse(
                    status_code=200,
                    text="<html><head><title>Direct Page</title></head><body><script>bad()</script><p>Hello world body.</p></body></html>",
                    content_type="text/html; charset=utf-8",
                )
            if url == "https://public.example.org/evil-redirect":
                return web_search.HttpResponse(
                    status_code=302,
                    text="",
                    headers={"location": "http://127.0.0.1:8775/secret"},
                )
            raise AssertionError(f"Blocked URL should never be fetched: {url}")

        def _checker(u: str) -> bool:
            return u.startswith("https://public.example.org/")

        with patch.object(web_search, "_next_ring_order", return_value=["parallel", "exa", "keenable"]):
            res = web_search.host_web_extract(
                [
                    "http://127.0.0.1:8775/internal",
                    "https://public.example.org/post",
                    "https://public.example.org/evil-redirect",
                ],
                char_limit=1000,
                http_request=mixed_http,
                env={},
                url_checker=_checker,
            )

        items = res["results"]
        self.assertEqual(len(items), 3)
        self.assertIn("Blocked", items[0]["error"])
        self.assertEqual(items[1]["title"], "Direct Page")
        self.assertEqual(items[1]["content"], "Hello world body.")
        self.assertIsNone(items[1]["error"])
        self.assertNotIn("bad()", items[1]["content"])
        self.assertEqual(items[2]["content"], "")
        self.assertIn("Blocked", items[2]["error"])

    def test_search_cache_isolation_and_profile_dotenv_without_env_mutation(self) -> None:
        hits = [0]

        def counting_default_http(method, url, **kwargs):
            hits[0] += 1
            return _mcp_json(
                json.dumps({"results": [{"url": "https://example.org/cached", "title": "Cached", "excerpts": ["x"]}]})
            )

        with patch.object(web_search, "_default_http_request", side_effect=counting_default_http), \
                patch.object(web_search, "_next_ring_order", return_value=["parallel"]):
            r1 = web_search.host_web_search("Cache Me", limit=3, env={})
            r1["data"]["web"][0]["title"] = "MUTATED"
            r2 = web_search.host_web_search("cache me", limit=3, env={})
        self.assertEqual(hits[0], 1)
        self.assertEqual(r2["data"]["web"][0]["title"], "Cached")

        # Reading profile/.env via momo_cli never mutates os.environ.
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "profile").mkdir()
            (data / "profile/.env").write_text('TAVILY_API_KEY="tvly-from-dotenv"\nUNRELATED=1\n', encoding="utf-8")
            before_env = dict(os.environ)
            with patch.dict(os.environ, {}, clear=True):
                loaded = momo_cli._read_web_search_env(data)
                self.assertEqual(loaded, {"TAVILY_API_KEY": "tvly-from-dotenv"})
                self.assertEqual(dict(os.environ), {})
            self.assertEqual(dict(os.environ), before_env)

    def test_concurrent_search_and_extract_are_thread_safe(self) -> None:
        def stub_http(method, url, **kwargs):
            if url == web_search.PARALLEL_MCP_URL:
                tool = kwargs["json_body"]["params"]["name"]
                if tool == "web_search":
                    q = kwargs["json_body"]["params"]["arguments"]["objective"]
                    return _mcp_json(
                        json.dumps({"results": [{"url": f"https://example.org/{q}", "title": q, "excerpts": ["ok"]}]})
                    )
                urls = kwargs["json_body"]["params"]["arguments"]["urls"]
                return _mcp_json(
                    json.dumps({"results": [{"url": u, "title": "T", "full_content": f"body {u}"} for u in urls]})
                )
            return web_search.HttpResponse(status_code=500, text="unexpected")

        with patch.object(web_search, "_next_ring_order", return_value=["parallel"]):
            def _worker(i: int):
                if i % 2 == 0:
                    return web_search.host_web_search(f"q{i}", limit=2, http_request=stub_http, env={})
                return web_search.host_web_extract(
                    [f"https://example.org/p{i}"], http_request=stub_http, env={}, url_checker=lambda _u: True
                )

            with ThreadPoolExecutor(max_workers=8) as ex:
                results = list(ex.map(_worker, range(8)))

        for i, res in enumerate(results):
            if i % 2 == 0:
                self.assertTrue(res["success"], msg=res)
                self.assertEqual(res["data"]["web"][0]["title"], f"q{i}")
            else:
                self.assertEqual(res["results"][0]["content"], f"body https://example.org/p{i}")


if __name__ == "__main__":
    unittest.main()
