"""Unit tests for Dayflow-inspired 'Related to your interests' morning briefing pipeline."""
from __future__ import annotations

from datetime import datetime
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

from aiohttp.test_utils import AioHTTPTestCase
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
for rel in ("Apps/MacApp/Context", "Apps/MacApp/Runtime", "Apps/MacApp/Access"):
    p = str(REPO_ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import interest_reading as ir
import rtc_transport


def _make_jpeg_bytes(width: int, height: int, color=(80, 120, 160)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class InterestReadingURLAndDedupeTests(unittest.TestCase):
    def test_valid_direct_url_rejects_redirects_and_private_hosts(self) -> None:
        self.assertTrue(ir.is_valid_direct_url("https://anthropic.com/engineering/evals"))
        self.assertTrue(ir.is_valid_direct_url("https://github.com/Miri-Labs/MoMo-Agent"))
        # Reject Google/Vertex grounding redirects & Bing click redirects
        self.assertFalse(ir.is_valid_direct_url("https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"))
        self.assertFalse(ir.is_valid_direct_url("https://www.google.com/url?q=https://example.com"))
        self.assertFalse(ir.is_valid_direct_url("https://google.com/url?sa=t&url=https://example.com"))
        self.assertFalse(ir.is_valid_direct_url("https://www.bing.com/ck/a?u=123"))
        # Reject SSRF / non-http
        self.assertFalse(ir.is_valid_direct_url("http://127.0.0.1:8765/health"))
        self.assertFalse(ir.is_valid_direct_url("http://192.168.1.1/admin"))
        self.assertFalse(ir.is_valid_direct_url("http://198.18.0.58/fake-ip-literal"))
        self.assertFalse(ir.is_valid_direct_url("http://localhost:8080/foo"))
        self.assertFalse(ir.is_valid_direct_url("javascript:alert(1)"))

    def test_resolved_host_allows_tun_fake_ip_for_public_domain_but_blocks_lan(self) -> None:
        from unittest.mock import patch

        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("198.18.0.58", 0))]):
            self.assertTrue(ir._is_resolved_public_host("arxiv.org"))
            self.assertFalse(ir._is_resolved_public_host("198.18.0.58"))
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.168.1.10", 0))]):
            self.assertFalse(ir._is_resolved_public_host("internal.example.com"))

    def test_canonical_url_strips_tracking_and_normalizes(self) -> None:
        a = ir.canonical_url("https://www.Example.com/blog/post/?utm_source=twitter&utm_medium=social&id=42&fbclid=xyz#section")
        b = ir.canonical_url("https://example.com/blog/post?id=42&ref=hn")
        self.assertEqual(a, b)
        self.assertEqual(a, "https://example.com/blog/post?id=42")

        yt_a = ir.canonical_url("https://www.youtube.com/watch?v=abc123&si=tracking999")
        yt_b = ir.canonical_url("https://youtube.com/watch?v=abc123")
        self.assertEqual(yt_a, yt_b)

    def test_multi_window_cooldowns_and_multi_author_exemption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = ir.InterestReadingStore(base)
            now = 1_800_000_000.0
            day_5_ago = "2027-01-10"
            day_10_ago = "2027-01-05"
            day_20_ago = "2026-12-26"

            # 5 days ago: standalone domain + github.com (multi-author)
            store.save_edition(
                day_5_ago,
                [
                    {
                        "id": "ir_1",
                        "title": "Standalone Post",
                        "source": "Simon Willison",
                        "url": "https://simonwillison.net/2027/eval-tricks/",
                        "hook": "Simon Willison 拆解了本地评测缓存的三个陷阱",
                        "reason": "你最近在优化回归测试速度。",
                        "topic_slug": "local-eval-caching",
                        "angle": "sqlite caching",
                    },
                    {
                        "id": "ir_2",
                        "title": "GitHub Repo",
                        "source": "GitHub",
                        "url": "https://github.com/org/repo-a",
                        "hook": "一个零依赖的多轮对话评测框架",
                        "reason": "你昨天在整理多轮评测脚本。",
                        "topic_slug": "multi-turn-harness",
                        "angle": "open source harness",
                    },
                ],
                now=now - 5 * 86400,
            )
            # 10 days ago: topic still in 14d cooldown, standalone domain expired (>7d)
            store.save_edition(
                day_10_ago,
                [
                    {
                        "id": "ir_3",
                        "title": "Older Post",
                        "source": "Stratechery",
                        "url": "https://stratechery.com/2027/agent-ux/",
                        "hook": "Ben Thompson 谈主动式 Agent 的打扰边界",
                        "reason": "你上周讨论过主动推送的频次设计。",
                        "topic_slug": "proactive-ux-cadence",
                        "angle": "push cadence",
                    }
                ],
                now=now - 10 * 86400,
            )
            # 20 days ago: URL still blocked (60d), topic expired (>14d), domain expired (>7d)
            store.save_edition(
                day_20_ago,
                [
                    {
                        "id": "ir_4",
                        "title": "Ancient Post",
                        "source": "Anthropic",
                        "url": "https://anthropic.com/engineering/evals",
                        "hook": "Anthropic 总结 Agent 评测的三种打分器",
                        "reason": "你之前在看评测体系设计。",
                        "topic_slug": "agent-eval-graders",
                        "angle": "graders",
                    }
                ],
                now=now - 20 * 86400,
            )

            blocked_urls, cooled_topics, cooled_domains = store.cooldown_sets(exclude_day="2027-01-15", now=now)
            # 60d hard dedupe holds all 4 URLs
            self.assertIn(ir.canonical_url("https://anthropic.com/engineering/evals"), blocked_urls)
            self.assertIn(ir.canonical_url("https://simonwillison.net/2027/eval-tricks/"), blocked_urls)
            # 14d topic cooldown holds 5d and 10d topics, NOT 20d topic
            self.assertIn("local-eval-caching", cooled_topics)
            self.assertIn("proactive-ux-cadence", cooled_topics)
            self.assertNotIn("agent-eval-graders", cooled_topics)
            # 7d domain cooldown holds simonwillison.net (5d), NOT stratechery.com (10d), NOT github.com (multi-author!)
            self.assertIn("simonwillison.net", cooled_domains)
            self.assertNotIn("stratechery.com", cooled_domains)
            self.assertNotIn("github.com", cooled_domains)

            # Deduplication applies all rules + allows a different GitHub repo!
            candidates = [
                # Blocked by 60d URL dedupe (with tracking params!)
                {
                    "title": "Dup URL",
                    "source": "Anthropic",
                    "url": "https://www.anthropic.com/engineering/evals?utm_source=hn",
                    "hook": "重复链接应被拦截",
                    "reason": "测试拦截。",
                    "topic_slug": "brand-new-slug",
                },
                # Blocked by 7d standalone domain cooldown
                {
                    "title": "Same Domain",
                    "source": "Simon Willison",
                    "url": "https://simonwillison.net/2027/another-post/",
                    "hook": "同独立站点7天冷却应被拦截",
                    "reason": "测试拦截。",
                    "topic_slug": "another-fresh-topic",
                },
                # Blocked by 14d topic cooldown
                {
                    "title": "Same Topic",
                    "source": "Substack",
                    "url": "https://writer.substack.com/p/cadence",
                    "hook": "同话题14天冷却应被拦截",
                    "reason": "测试拦截。",
                    "topic_slug": "proactive-ux-cadence",
                },
                # Allowed: GitHub is multi-author exempt & fresh topic!
                {
                    "title": "Different GitHub Repo",
                    "source": "GitHub",
                    "url": "https://github.com/other/repo-b",
                    "hook": "另一个全新的开源语音降噪库！",
                    "reason": "你昨天聊到录音背景音乐过滤。",
                    "topic_slug": "audio-bgm-suppression",
                    "minutes": 5,
                },
                # Same-day duplicate topic_slug -> should be dropped
                {
                    "title": "Same Day Dup Topic",
                    "source": "arXiv",
                    "url": "https://arxiv.org/abs/2612.00001",
                    "hook": "同日重复主题应被拦截",
                    "reason": "测试同日去重。",
                    "topic_slug": "audio-bgm-suppression",
                },
            ]
            kept = ir.deduplicate_reading_items(
                candidates,
                blocked_urls=blocked_urls,
                cooled_topics=cooled_topics,
                cooled_domains=cooled_domains,
                discovered_urls={c["url"] for c in candidates},
            )
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0]["url"], "https://github.com/other/repo-b")
            # Exclamation mark stripped cleanly from hook
            self.assertFalse(kept[0]["hook"].endswith("！"))

    def test_grounding_drops_hallucinated_urls(self) -> None:
        candidates = [
            {
                "title": "Hallucinated Article",
                "source": "Blog",
                "url": "https://example.com/never-returned-by-search",
                "hook": "模型编造的链接应直接丢弃",
                "reason": "测试防幻觉。",
                "topic_slug": "hallucinated-link",
            },
            {
                "title": "Real Search Result",
                "source": "Anthropic",
                "url": "https://anthropic.com/engineering/real-post",
                "hook": "真实搜索返回的链接应当保留",
                "reason": "测试真实链接保留。",
                "topic_slug": "real-link",
            },
        ]
        kept = ir.deduplicate_reading_items(
            candidates,
            blocked_urls=set(),
            cooled_topics=set(),
            cooled_domains=set(),
            discovered_urls={"https://www.anthropic.com/engineering/real-post/"},
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["topic_slug"], "real-link")

    def test_feedback_hides_dismissed_marks_opened_and_feeds_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ir.InterestReadingStore(Path(tmp))
            now = 1_800_000_000.0
            store.save_edition(
                "2027-01-15",
                [
                    {
                        "id": "ir_a",
                        "title": "Article A",
                        "source": "Source A",
                        "url": "https://a.example.com/1",
                        "hook": "Hook A",
                        "reason": "Reason A",
                        "topic_slug": "topic-a",
                        "why": "SECRET INTERNAL AUDIT",
                    },
                    {
                        "id": "ir_b",
                        "title": "Article B",
                        "source": "Source B",
                        "url": "https://b.example.com/2",
                        "hook": "Hook B",
                        "reason": "Reason B",
                        "topic_slug": "topic-b",
                        "why": "SECRET INTERNAL AUDIT B",
                    },
                ],
                now=now,
            )
            store.record_feedback(
                day="2027-01-15",
                item_id="ir_a",
                action="opened",
                title="Article A",
                url="https://a.example.com/1",
                topic_slug="topic-a",
                now=now + 10,
            )
            store.record_feedback(
                day="2027-01-15",
                item_id="ir_b",
                action="dismissed",
                title="Article B",
                url="https://b.example.com/2",
                topic_slug="topic-b",
                now=now + 20,
            )

            edition = store.load_edition(day="2027-01-15", now=now + 30)
            self.assertEqual(len(edition["items"]), 1)
            self.assertEqual(edition["items"][0]["id"], "ir_a")
            self.assertTrue(edition["items"][0]["opened"])
            # Internal `why` field must never leak into public payload
            self.assertNotIn("why", edition["items"][0])

            fb_prompt = store.build_feedback_prompt_block(now=now + 60)
            self.assertIn("打开阅读 1 次", fb_prompt)
            self.assertIn("点击 X 关掉 1 次", fb_prompt)
            self.assertIn("Article B", fb_prompt)

            blocked_urls, cooled_topics, _ = store.cooldown_sets(exclude_day="2027-01-16", now=now + 86400)
            self.assertIn(ir.canonical_url("https://b.example.com/2"), blocked_urls)
            self.assertIn("topic-b", cooled_topics)


class InterestReadingVerificationAndImageTests(unittest.TestCase):
    def test_verify_drops_404_keeps_403_and_filters_cover_images(self) -> None:
        good_jpg = _make_jpeg_bytes(1200, 630)      # 1.90:1 -> VALID
        tiny_jpg = _make_jpeg_bytes(200, 120)       # too small -> REJECT
        portrait_jpg = _make_jpeg_bytes(500, 900)   # 0.55 aspect -> REJECT

        pages = {
            "https://dead.example.com/404": (404, "https://dead.example.com/404", ""),
            "https://gone.example.com/410": (410, "https://gone.example.com/410", ""),
            "https://gated.example.com/403": (403, "https://gated.example.com/403", ""),
            "https://photo.example.com/good": (
                200,
                "https://photo.example.com/good",
                '<html><head><meta property="og:image" content="/assets/cover.jpg"></head></html>',
            ),
            "https://gh.example.com/repo": (
                200,
                "https://gh.example.com/repo",
                '<html><head><meta property="og:image" content="https://opengraph.githubassets.com/123/owner/repo"></head></html>',
            ),
            "https://badimg.example.com/post": (
                200,
                "https://badimg.example.com/post",
                '<html><head><meta property="og:image" content="https://cdn.example.com/tiny.jpg"><meta name="twitter:image" content="https://cdn.example.com/portrait.jpg"></head></html>',
            ),
        }
        images = {
            "https://photo.example.com/assets/cover.jpg": good_jpg,
            "https://opengraph.githubassets.com/123/owner/repo": good_jpg,
            "https://cdn.example.com/tiny.jpg": tiny_jpg,
            "https://cdn.example.com/portrait.jpg": portrait_jpg,
        }

        items = [
            {"title": "Dead", "source": "Dead", "url": "https://dead.example.com/404", "hook": "H1", "reason": "R1", "topic_slug": "s1"},
            {"title": "Gone", "source": "Gone", "url": "https://gone.example.com/410", "hook": "H2", "reason": "R2", "topic_slug": "s2"},
            {"title": "Gated", "source": "Gated", "url": "https://gated.example.com/403", "hook": "H3", "reason": "R3", "topic_slug": "s3"},
            {"title": "Good Photo", "source": "Photo", "url": "https://photo.example.com/good", "hook": "H4", "reason": "R4", "topic_slug": "s4"},
            {"title": "Title Card", "source": "GitHub", "url": "https://gh.example.com/repo", "hook": "H5", "reason": "R5", "topic_slug": "s5"},
            {"title": "Bad Aspect", "source": "Blog", "url": "https://badimg.example.com/post", "hook": "H6", "reason": "R6", "topic_slug": "s6"},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            img_dir = Path(tmp) / "briefing_images"
            verified = ir.verify_and_enrich_items(
                items,
                img_dir,
                day="2027-01-15",
                page_fetcher=lambda u: pages[u],
                image_downloader=lambda u: images.get(u),
            )
            by_title = {it["title"]: it for it in verified}
            self.assertNotIn("Dead", by_title)
            self.assertNotIn("Gone", by_title)
            # 403 bot-gated page survives with poster fallback (image_file=None)
            self.assertIn("Gated", by_title)
            self.assertIsNone(by_title["Gated"]["image_file"])
            # Good photo cached as JPEG
            self.assertIn("Good Photo", by_title)
            self.assertTrue(ir.is_safe_image_filename(by_title["Good Photo"]["image_file"]))
            self.assertTrue((img_dir / by_title["Good Photo"]["image_file"]).is_file())
            # GitHub auto title card skipped -> poster fallback
            self.assertIsNone(by_title["Title Card"]["image_file"])
            # Tiny / portrait images rejected -> poster fallback
            self.assertIsNone(by_title["Bad Aspect"]["image_file"])


class InterestReadingRTCRouteTests(unittest.TestCase):
    def test_rtc_allowlist_permits_valid_routes_and_blocks_traversal(self) -> None:
        self.assertEqual(rtc_transport.permitted_route("GET", "/momo/v1/briefing/reading"), ("/momo/v1/briefing/reading", False, False))
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/briefing/reading?day=2026-12-02"),
            ("/momo/v1/briefing/reading?day=2026-12-02", False, False),
        )
        self.assertEqual(
            rtc_transport.permitted_route("POST", "/momo/v1/briefing/reading/refresh"),
            ("/momo/v1/briefing/reading/refresh", False, False),
        )
        self.assertEqual(
            rtc_transport.permitted_route("POST", "/momo/v1/briefing/reading/feedback"),
            ("/momo/v1/briefing/reading/feedback", False, False),
        )
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/briefing/editions"),
            ("/momo/v1/briefing/editions", False, False),
        )
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/briefing/editions?limit=30"),
            ("/momo/v1/briefing/editions?limit=30", False, False),
        )
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/briefing/edition"),
            ("/momo/v1/briefing/edition", False, False),
        )
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/briefing/edition?day=2026-11-30"),
            ("/momo/v1/briefing/edition?day=2026-11-30", False, False),
        )
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/briefing/edition?day=invalid"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/briefing/editions?limit=999"))
        for action in ("toggle", "renew", "add", "dismiss", "refresh"):
            self.assertEqual(
                rtc_transport.permitted_route("POST", f"/momo/v1/briefing/todos/{action}"),
                (f"/momo/v1/briefing/todos/{action}", False, False),
            )
            self.assertIsNone(rtc_transport.permitted_route("GET", f"/momo/v1/briefing/todos/{action}"))
        self.assertEqual(
            rtc_transport.permitted_route("GET", "/momo/v1/briefing/reading/image/abcdef0123456789abcdef01.jpg"),
            ("/momo/v1/briefing/reading/image/abcdef0123456789abcdef01.jpg", False, False),
        )
        # Disallowed methods / bad query / traversal
        self.assertIsNone(rtc_transport.permitted_route("DELETE", "/momo/v1/briefing/reading"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/briefing/reading?day=bad"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/briefing/reading/image/../../api-key"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/briefing/reading/image/not-hex.png"))


class InterestReadingGatewayHTTPTests(AioHTTPTestCase):
    async def get_application(self):
        import superagent_gateway

        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        (self.data_dir / "runtime").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "superagent").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "access").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "api-key").write_text("test-secret-key\n", encoding="utf-8")
        conn = {
            "port": 18765,
            "workspace_id": "00000000-0000-0000-0000-000000000001",
            "assistant_id": "00000000-0000-0000-0000-000000000002",
            "instance_id": "00000000-0000-0000-0000-000000000003",
            "base_url": "http://127.0.0.1:18765",
            "data_url": "http://127.0.0.1:18766",
        }
        self.gateway = superagent_gateway.SuperAgentGateway(
            self.data_dir,
            conn,
            python_executable=Path(sys.executable),
            base_env={},
            manage_dsh=False,
        )
        app = self.gateway.create_app()
        # Avoid spawning background loops in HTTP route unit test
        app.on_startup.clear()
        return app

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.gateway.bridge.close()
        self.gateway.store.db.close()
        self._tmp.cleanup()

    async def test_reading_feed_feedback_and_image_routes(self) -> None:
        headers = {"Authorization": "Bearer test-secret-key"}
        today = datetime.now().date().isoformat()
        store = ir.InterestReadingStore(self.data_dir)
        store.images_dir.mkdir(parents=True, exist_ok=True)
        img_name = "abcdef0123456789abcdef01.jpg"
        (store.images_dir / img_name).write_bytes(_make_jpeg_bytes(800, 420))
        store.save_edition(
            today,
            [
                {
                    "id": "ir_http_1",
                    "title": "Deep Dive",
                    "source": "Anthropic",
                    "url": "https://anthropic.com/engineering/deep-dive",
                    "hook": "多轮评测的隐藏漂移",
                    "reason": "你昨天正好在查多轮复问的误拦问题。",
                    "minutes": 6,
                    "topic_slug": "multi-turn-eval-drift",
                    "angle": "context drift",
                    "image_file": img_name,
                    "why": "internal audit only",
                }
            ],
            now=time.time(),
        )

        # Unauthenticated rejected
        unauth = await self.client.get("/momo/v1/briefing/reading")
        self.assertEqual(unauth.status, 401)

        # Authenticated GET returns card without internal `why`
        resp = await self.client.get("/momo/v1/briefing/reading", headers=headers)
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["day"], today)
        self.assertEqual(len(body["items"]), 1)
        self.assertEqual(body["items"][0]["image_file"], img_name)
        self.assertNotIn("why", body["items"][0])

        # Image route serves valid JPEG and blocks invalid filenames
        img_resp = await self.client.get(f"/momo/v1/briefing/reading/image/{img_name}", headers=headers)
        self.assertEqual(img_resp.status, 200)
        self.assertEqual(img_resp.content_type, "image/jpeg")
        self.assertGreater(len(await img_resp.read()), 500)

        bad_img = await self.client.get("/momo/v1/briefing/reading/image/bad_name.jpg", headers=headers)
        self.assertEqual(bad_img.status, 400)

        # Feedback dismiss immediately hides card on next GET
        fb_resp = await self.client.post(
            "/momo/v1/briefing/reading/feedback",
            headers=headers,
            json={
                "day": today,
                "item_id": "ir_http_1",
                "title": "Deep Dive",
                "url": "https://anthropic.com/engineering/deep-dive",
                "topic_slug": "multi-turn-eval-drift",
                "action": "dismissed",
            },
        )
        self.assertEqual(fb_resp.status, 200)
        after = await (await self.client.get("/momo/v1/briefing/reading", headers=headers)).json()
        self.assertEqual(after["items"], [])

    async def test_today_editions_merges_archive_briefing_md_and_chat_history(self) -> None:
        headers = {"Authorization": "Bearer test-secret-key"}
        # 1. Historical chat bubble from conversation.sqlite
        self.gateway.store.append_assistant(
            "dream-briefing:2026-11-30",
            "# 晨间简报 · 2026-11-30\n\n## 状态与节律\n旧期历史简报内容。",
            1_796_000_000.0,
        )
        # 2. Current BRIEFING.md in memories/
        (self.data_dir / "memories").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "memories/BRIEFING.md").write_text(
            "# 晨间简报 · 2026-12-02\n\n## 状态与节律\n今日简报正文。\n",
            encoding="utf-8",
        )
        # 3. Reading items for today
        store = ir.InterestReadingStore(self.data_dir)
        store.save_edition(
            "2026-12-02",
            [
                {
                    "id": "ir_ed_1",
                    "title": "Sample Read",
                    "source": "Anthropic",
                    "url": "https://anthropic.com/research/sample",
                    "hook": "测试钩子",
                    "reason": "测试理由。",
                    "topic_slug": "sample-read",
                }
            ],
            now=time.time(),
        )

        editions_resp = await self.client.get("/momo/v1/briefing/editions?limit=10", headers=headers)
        self.assertEqual(editions_resp.status, 200)
        editions = (await editions_resp.json())["editions"]
        self.assertEqual([e["day"] for e in editions], ["2026-12-02", "2026-11-30"])
        self.assertEqual(editions[0]["reading_count"], 1)
        self.assertEqual(editions[1]["reading_count"], 0)

        # Fetch historical edition by day
        old_resp = await self.client.get("/momo/v1/briefing/edition?day=2026-11-30", headers=headers)
        self.assertEqual(old_resp.status, 200)
        old_body = await old_resp.json()
        self.assertEqual(old_body["day"], "2026-11-30")
        self.assertIn("旧期历史简报内容", old_body["briefing_markdown"])
        self.assertEqual(old_body["reading"]["items"], [])
        self.assertEqual(old_body["available_days"], ["2026-12-02", "2026-11-30"])

        # Fetch default (latest) edition
        cur_resp = await self.client.get("/momo/v1/briefing/edition", headers=headers)
        self.assertEqual(cur_resp.status, 200)
        cur_body = await cur_resp.json()
        self.assertEqual(cur_body["day"], "2026-12-02")
        self.assertIn("今日简报正文", cur_body["briefing_markdown"])
        self.assertEqual(len(cur_body["reading"]["items"]), 1)

    async def test_today_todos_lifecycle_preserves_completed_dismissed_and_manual(self) -> None:
        headers = {"Authorization": "Bearer test-secret-key"}
        store = ir.InterestReadingStore(self.data_dir)
        store.save_auto_todos(
            "2026-12-02",
            [
                {"category": "work", "title": "交接首批 Benchmark 标注包", "detail": "说明盲标口径", "due": "今天", "source": "项目笔记"},
                {"category": "work", "title": "向 Haoyu 确认上线时间", "detail": "", "due": "今天", "source": "昨日录音"},
                {"category": "life", "title": "给屁屁补买猫粮", "detail": "", "due": "今晚", "source": "昨日录音"},
            ],
            now=time.time(),
        )

        # Manual add via HTTP
        add_resp = await self.client.post(
            "/momo/v1/briefing/todos/add",
            headers=headers,
            json={"day": "2026-12-02", "category": "life", "title": "晚上去取快递"},
        )
        self.assertEqual(add_resp.status, 200)
        manual_item = (await add_resp.json())["item"]
        self.assertEqual(manual_item["origin"], "manual")

        # Load edition & check 4 items present (2 work, 2 life)
        ed = await (await self.client.get("/momo/v1/briefing/edition?day=2026-12-02", headers=headers)).json()
        self.assertEqual(len(ed["todos"]), 4)
        work_first = next(t for t in ed["todos"] if t["title"] == "交接首批 Benchmark 标注包")
        work_second = next(t for t in ed["todos"] if t["title"] == "向 Haoyu 确认上线时间")

        # Toggle first work item completed & dismiss second work item
        tog = await self.client.post(
            "/momo/v1/briefing/todos/toggle",
            headers=headers,
            json={"day": "2026-12-02", "id": work_first["id"], "completed": True},
        )
        self.assertEqual(tog.status, 200)
        self.assertTrue((await tog.json())["item"]["completed"])

        dis = await self.client.post(
            "/momo/v1/briefing/todos/dismiss",
            headers=headers,
            json={"day": "2026-12-02", "id": work_second["id"]},
        )
        self.assertEqual(dis.status, 200)

        # Re-running auto extraction must NOT resurrect dismissed item or overwrite completed/manual items!
        after = store.save_auto_todos(
            "2026-12-02",
            [
                {"category": "work", "title": "交接首批 Benchmark 标注包", "source": "项目笔记"},
                {"category": "work", "title": "向 Haoyu 确认上线时间", "source": "昨日录音"},
                {"category": "work", "title": "同步概念测试排期", "source": "昨日录音"},
            ],
            now=time.time(),
        )
        titles = [t["title"] for t in after]
        self.assertIn("交接首批 Benchmark 标注包", titles)
        self.assertNotIn("向 Haoyu 确认上线时间", titles)
        self.assertIn("同步概念测试排期", titles)
        self.assertIn("晚上去取快递", titles)
        self.assertTrue(next(t for t in after if t["title"] == "交接首批 Benchmark 标注包")["completed"])

    async def test_todo_confirm_delegate_learning_and_dynamic_refresh(self):
        import morning_briefing
        import rtc_transport

        headers = {"Authorization": f"Bearer {self.gateway.api_key}"}
        store = ir.InterestReadingStore(self.data_dir)
        t0 = 1796190000.0
        store.save_briefing_edition("2026-12-02", "# 晨间简报 · 2026-12-02\n\n## 状态与节律\n精力平稳。\n", now=t0)
        saved = store.save_auto_todos(
            "2026-12-02",
            [
                {"category": "work", "title": "确认模型评测口径", "detail": "和算法团队对齐", "source": "昨日录音"},
                {"category": "work", "title": "帮我起草周会同步纪要", "source": "项目笔记"},
                {"category": "life", "title": "提醒买猫粮", "source": "提醒事项"},
            ],
            now=t0 + 60,
        )
        self.assertTrue(all(it["status"] == "suggested" for it in saved))

        # Confirm first item via HTTP route
        t1 = next(it for it in saved if it["title"] == "确认模型评测口径")
        t2 = next(it for it in saved if it["title"] == "帮我起草周会同步纪要")
        t3 = next(it for it in saved if it["title"] == "提醒买猫粮")

        resp_confirm = await self.client.post(
            "/momo/v1/briefing/todos/confirm",
            headers=headers,
            json={"day": "2026-12-02", "id": t1["id"]},
        )
        self.assertEqual(resp_confirm.status, 200)
        self.assertEqual((await resp_confirm.json())["item"]["status"], "confirmed")

        # Delegate second item via HTTP route (confirms + logs delegated feedback)
        resp_delegate = await self.client.post(
            "/momo/v1/briefing/todos/delegate",
            headers=headers,
            json={"day": "2026-12-02", "id": t2["id"]},
        )
        self.assertEqual(resp_delegate.status, 200)
        self.assertEqual((await resp_delegate.json())["item"]["status"], "confirmed")

        # Dismiss third item without rejecting its category.
        resp_dismiss = await self.client.post(
            "/momo/v1/briefing/todos/dismiss",
            headers=headers,
            json={"day": "2026-12-02", "id": t3["id"]},
        )
        self.assertEqual(resp_dismiss.status, 200)

        # Verify 21-day feedback learning block contains confirmed, delegated, and dismissed signals
        fb_block = store.build_todo_feedback_prompt_block(21, now=t0 + 120)
        self.assertIn("确认模型评测口径", fb_block)
        self.assertIn("确认收入", fb_block)
        self.assertIn("帮我起草周会同步纪要", fb_block)
        self.assertIn("交给MoMo做", fb_block)
        self.assertIn("提醒买猫粮", fb_block)
        self.assertIn("右滑删除", fb_block)

        # Edition payload exposes updated_at & todos_updated_at
        ed = await (await self.client.get("/momo/v1/briefing/edition?day=2026-12-02", headers=headers)).json()
        self.assertEqual(ed["todos_updated_at"], t0 + 60)
        self.assertEqual(ed["updated_at"], t0 + 60)

        # RTC allowlist permits confirm & delegate via POST only
        self.assertIsNotNone(rtc_transport.permitted_route("POST", "/momo/v1/briefing/todos/confirm"))
        self.assertIsNotNone(rtc_transport.permitted_route("POST", "/momo/v1/briefing/todos/delegate"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/briefing/todos/confirm"))
        self.assertIsNone(rtc_transport.permitted_route("GET", "/momo/v1/briefing/todos/delegate"))

        # Dynamic daytime activity detection ignores BRIEFING.md itself, detects new journal & user chat
        briefing_path = self.data_dir / "memories/BRIEFING.md"
        briefing_path.parent.mkdir(parents=True, exist_ok=True)
        briefing_path.write_text("# 晨间简报 · 2026-12-02\n\n测试", encoding="utf-8")
        before_ts = ir.latest_context_activity_ts(self.data_dir, chat_db=self.gateway.store.db)

        journal_file = self.data_dir / "memories/journal/2026-12-02.md"
        journal_file.parent.mkdir(parents=True, exist_ok=True)
        journal_file.write_text("# 2026-12-02\n下午刚开完客户对齐会，确定周五发版。", encoding="utf-8")
        after_journal_ts = ir.latest_context_activity_ts(self.data_dir, chat_db=self.gateway.store.db)
        self.assertGreater(after_journal_ts, before_ts)

        # Daytime briefing prompt uses live daytime tone instead of清晨
        prompt = morning_briefing.build_morning_briefing_prompt(
            "2026-12-02",
            {"has_rich_context": True, "pack": {"recent_journals": [{"note": "journal/2026-12-02.md", "excerpt": "下午对齐"}]}},
            daytime_update=True,
            local_time="15:20",
        )
        self.assertIn("2026-12-02 15:20", prompt)
        self.assertIn("今日脉络与最新进展", prompt)

        # Silent regeneration updates BRIEFING.md + briefing_editions WITHOUT appending duplicate chat bubbles
        before_msgs = self.gateway.store.db.execute(
            "SELECT COUNT(*) FROM messages WHERE role='assistant' AND source_key LIKE 'dream-briefing:%'"
        ).fetchone()[0]
        self.gateway._call_configured_llm_oneshot = lambda _p: "# 晨间简报 · 2026-12-02\n\n## 状态与节律\n下午专注度不错。\n\n## 今日脉络与最新进展\n- **客户对齐会**：已确认周五发版。\n"
        self.gateway._schedule_interest_reading = lambda *a, **k: None
        self.gateway._schedule_today_todos = lambda *a, **k: None
        regen_resp = await self.client.post("/momo/v1/briefing/regenerate", headers=headers, json={"silent": True})
        self.assertEqual(regen_resp.status, 200)
        regen_body = await regen_resp.json()
        self.assertTrue(regen_body["ok"])
        self.assertTrue(regen_body["silent"])
        self.assertIsNone(regen_body["message_id"])
        after_msgs = self.gateway.store.db.execute(
            "SELECT COUNT(*) FROM messages WHERE role='assistant' AND source_key LIKE 'dream-briefing:%'"
        ).fetchone()[0]
        self.assertEqual(before_msgs, after_msgs)

        # Default background dynamic refresh interval is 90m (5400s), while GET /momo/v1/briefing/edition
        # schedules a non-blocking background probe (>30m stale) without touching SQLite on the GET hot path.
        import inspect
        sig = inspect.signature(self.gateway._maybe_dynamic_refresh_today)
        self.assertEqual(sig.parameters["min_interval_seconds"].default, 5400.0)
        lazy_calls: list[float] = []
        orig_lazy = self.gateway._schedule_lazy_today_refresh
        self.gateway._schedule_lazy_today_refresh = lambda *, min_interval_seconds=1800.0: (lazy_calls.append(min_interval_seconds), None)[1]
        try:
            resp_today = await self.client.get("/momo/v1/briefing/edition", headers=headers)
            self.assertEqual(resp_today.status, 200)
        finally:
            self.gateway._schedule_lazy_today_refresh = orig_lazy
        self.assertEqual(lazy_calls, [1800.0])

    async def test_todo_tiered_rollover_cross_day_mutations_and_renew_route(self) -> None:
        headers = {"Authorization": f"Bearer {self.gateway.api_key}"}
        store = ir.InterestReadingStore(self.data_dir)
        t0 = 1_796_000_000.0

        # Day 1 (2026-11-28): manual todos + auto todos across all states
        m_ephemeral = store.add_manual_todo("2026-11-28", "work", "发 Tapien 评测报告", due="今天 18:00", now=t0)
        m_concrete = store.add_manual_todo("2026-11-28", "work", "准备季度复盘材料", due="本周五", now=t0 + 1)
        autos = store.save_auto_todos(
            "2026-11-28",
            [
                {"category": "work", "title": "和 Haoyu 对齐上线窗口", "due": "今天", "source": "昨日录音"},
                {"category": "work", "title": "未处理的 AI 建议项", "due": "今天", "source": "项目笔记"},
                {"category": "life", "title": "给猫买粮", "due": "今晚", "source": "提醒事项"},
                {"category": "life", "title": "不需要的琐碎提醒", "source": "昨日录音"},
            ],
            now=t0 + 2,
        )
        a_confirmed = next(x for x in autos if x["title"] == "和 Haoyu 对齐上线窗口")
        a_suggested = next(x for x in autos if x["title"] == "未处理的 AI 建议项")
        a_completed = next(x for x in autos if x["title"] == "给猫买粮")
        a_dismissed = next(x for x in autos if x["title"] == "不需要的琐碎提醒")

        store.confirm_todo("2026-11-28", a_confirmed["id"], now=t0 + 3)
        store.toggle_todo("2026-11-28", a_completed["id"], True, now=t0 + 4)
        store.dismiss_todo("2026-11-28", a_dismissed["id"], now=t0 + 5)

        # Roll forward 5 days to 2026-12-03: ALL incomplete non-dismissed todos (manual, confirmed, AND auto/suggested) move in-place
        moved = store.rollover_pending_todos("2026-12-03")
        self.assertEqual(moved, 4)
        # Strictly idempotent
        self.assertEqual(store.rollover_pending_todos("2026-12-03"), 0)

        dec03 = {it["id"]: it for it in store.load_todos("2026-12-03")}
        self.assertEqual(set(dec03.keys()), {m_ephemeral["id"], m_concrete["id"], a_confirmed["id"], a_suggested["id"]})
        # Single-entity move: origin_day preserved, carried_days == 5, ephemeral "今天" cleared, concrete "本周五" kept
        self.assertEqual(dec03[m_ephemeral["id"]]["origin_day"], "2026-11-28")
        self.assertEqual(dec03[m_ephemeral["id"]]["carried_days"], 5)
        self.assertEqual(dec03[m_ephemeral["id"]]["due"], "")
        self.assertEqual(dec03[m_concrete["id"]]["due"], "本周五")
        self.assertEqual(dec03[a_confirmed["id"]]["carried_days"], 5)
        self.assertEqual(dec03[a_confirmed["id"]]["due"], "")
        self.assertEqual(dec03[a_suggested["id"]]["origin_day"], "2026-11-28")
        self.assertEqual(dec03[a_suggested["id"]]["carried_days"], 5)
        self.assertEqual(dec03[a_suggested["id"]]["due"], "")

        # Original day retains only completed (and dismissed hidden) — no duplicate ghost rows!
        nov28_visible = {it["id"]: it for it in store.load_todos("2026-11-28")}
        self.assertEqual(set(nov28_visible.keys()), {a_completed["id"]})
        self.assertTrue(nov28_visible[a_completed["id"]]["completed"])

        # Cross-day offline mutation resilience: stale day="2026-11-28" still toggles rolled-over item cleanly
        store.apply_completion_hints("2026-12-03", {m_ephemeral["id"]: "录音中似已完成"})
        tog_resp = await self.client.post(
            "/momo/v1/briefing/todos/toggle",
            headers=headers,
            json={"day": "2026-11-28", "id": m_ephemeral["id"], "completed": True},
        )
        self.assertEqual(tog_resp.status, 200)
        tog_item = (await tog_resp.json())["item"]
        self.assertEqual(tog_item["day"], "2026-12-03")
        self.assertTrue(tog_item["completed"])
        self.assertEqual(tog_item["completion_hint"], "")

        # Renew ("拉回今日") resets carried_days to 0 while keeping origin_day intact
        renew_resp = await self.client.post(
            "/momo/v1/briefing/todos/renew",
            headers=headers,
            json={"day": "2026-12-03", "id": m_concrete["id"]},
        )
        self.assertEqual(renew_resp.status, 200)
        renewed = (await renew_resp.json())["item"]
        self.assertEqual(renewed["day"], "2026-12-03")
        self.assertEqual(renewed["origin_day"], "2026-11-28")
        self.assertEqual(renewed["carried_days"], 0)
        self.assertEqual(renewed["completion_hint"], "")

        fb_block = store.build_todo_feedback_prompt_block(21, now=time.time())
        self.assertIn("拉回今日", fb_block)
        self.assertIn("准备季度复盘材料", fb_block)

    async def test_momo_internal_pim_bridge_and_cli_maintain_today_todos_end_to_end(self) -> None:
        import datetime as _dt
        import momo_cli
        from unittest.mock import patch

        # Rollover only runs on the active business day or later.
        self.enterContext(patch.object(ir, "logical_today_day", return_value="2026-12-08"))

        self.gateway.bridge_secret = "test-bridge-secret"
        bridge_headers = {"x-momo-bridge": "test-bridge-secret"}
        api_headers = {"Authorization": f"Bearer {self.gateway.api_key}"}

        today = ir.logical_today_day(self.data_dir)
        today_date = _dt.date.fromisoformat(today)
        yesterday = (today_date - _dt.timedelta(days=1)).isoformat()
        aging_day = (today_date - _dt.timedelta(days=7)).isoformat()

        # Seed a yesterday briefing so we also prove today's todo-only edition surfaces first!
        store = ir.InterestReadingStore(self.data_dir)
        store.save_briefing_edition(yesterday, f"# 晨间简报 · {yesterday}\n\n昨日内容", now=time.time() - 86_400.0)

        # 1. Create a work todo via internal SuperAgent PIM bridge
        create_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={
                "op": "create_today_todo",
                "args": {
                    "day": today,
                    "category": "work",
                    "title": "向 Haoyu 确认发布窗口",
                    "detail": "先核对测试报告结论",
                    "due": "今天 16:00",
                    "source": "近期对话",
                },
            },
        )
        self.assertEqual(create_resp.status, 200)
        created = await create_resp.json()
        self.assertTrue(created["ok"])
        self.assertTrue(created["created"])
        self.assertFalse(created["deduplicated"])
        todo_id = created["item"]["id"]
        self.assertEqual(created["item"]["status"], "confirmed")
        self.assertEqual(created["item"]["origin"], "momo")
        # Creating a todo must NOT populate todo_editions (which would suppress scheduled morning extraction)
        self.assertFalse(store.has_todos_for_day(today))

        # 2. Normalized-title deduplication against open items
        dup_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={
                "op": "create_today_todo",
                "args": {
                    "day": today,
                    "category": "work",
                    "title": "向Haoyu确认发布窗口！",
                },
            },
        )
        self.assertEqual(dup_resp.status, 200)
        dup_body = await dup_resp.json()
        self.assertTrue(dup_body["ok"])
        self.assertFalse(dup_body["created"])
        self.assertTrue(dup_body["deduplicated"])
        self.assertEqual(dup_body["item"]["id"], todo_id)

        # 3. Todo-only day appears as the default latest Today edition on iPhone/Mac!
        edition_resp = await self.client.get("/momo/v1/briefing/edition", headers=api_headers)
        self.assertEqual(edition_resp.status, 200)
        edition = await edition_resp.json()
        self.assertEqual(edition["day"], today)
        self.assertIn(today, edition["available_days"])
        self.assertEqual([t["id"] for t in edition["todos"]], [todo_id])

        # 4. Update title, due, category, and gentle completion_hint via bridge
        upd_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={
                "op": "update_today_todo",
                "args": {
                    "todo_id": todo_id,
                    "due": "明天 10:00",
                    "detail": "带上回归测试指标",
                    "completion_hint": "飞书似已回复",
                },
            },
        )
        self.assertEqual(upd_resp.status, 200)
        upd_body = await upd_resp.json()
        self.assertTrue(upd_body["ok"])
        self.assertEqual(upd_body["item"]["due"], "明天 10:00")
        self.assertEqual(upd_body["item"]["completion_hint"], "飞书似已回复")

        # 5. Complete via bridge (clears completion_hint and records completed feedback)
        comp_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={"op": "complete_today_todo", "args": {"day": today, "todo_id": todo_id, "completed": True}},
        )
        self.assertEqual(comp_resp.status, 200)
        comp_body = await comp_resp.json()
        self.assertTrue(comp_body["ok"])
        self.assertTrue(comp_body["item"]["completed"])
        self.assertEqual(comp_body["item"]["completion_hint"], "")

        # 6. Multi-day carried item stays uncollapsed (is_aging_backlog=False) and can still be renewed via bridge
        old_item = store.add_manual_todo(aging_day, "life", "预约宠物年度体检", now=time.time() - 7 * 86_400.0)
        list_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={"op": "list_today_todos", "args": {"day": today, "include_completed": True}},
        )
        self.assertEqual(list_resp.status, 200)
        listed = await list_resp.json()
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["counts"]["aging_backlog"], 0)
        by_id = {it["id"]: it for it in listed["todos"]}
        self.assertFalse(by_id[old_item["id"]]["is_aging_backlog"])
        self.assertEqual(by_id[old_item["id"]]["carried_days"], 7)

        renew_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={"op": "renew_today_todo", "args": {"day": today, "todo_id": old_item["id"]}},
        )
        self.assertEqual(renew_resp.status, 200)
        renewed = await renew_resp.json()
        self.assertTrue(renewed["ok"])
        self.assertEqual(renewed["item"]["carried_days"], 0)
        self.assertFalse(renewed["item"]["is_aging_backlog"])

        # 7. Dismiss via bridge & verify unknown id returns ok=False
        dis_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={"op": "dismiss_today_todo", "args": {"day": today, "todo_id": old_item["id"]}},
        )
        self.assertEqual(dis_resp.status, 200)
        self.assertTrue((await dis_resp.json())["dismissed"])

        missing_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={"op": "update_today_todo", "args": {"todo_id": "td_does_not_exist", "title": "x"}},
        )
        self.assertEqual(missing_resp.status, 200)
        self.assertFalse((await missing_resp.json())["ok"])

        # 8. Refresh via bridge schedules background extraction and returns current list
        scheduled_days: list[str] = []
        self.gateway._schedule_today_todos = lambda d, force=False: scheduled_days.append(f"{d}:{force}") or None
        ref_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={"op": "refresh_today_todos", "args": {"day": today, "wait": False}},
        )
        self.assertEqual(ref_resp.status, 200)
        self.assertEqual(scheduled_days, [f"{today}:True"])

        # 9. Isolated Dream memory sessions remain barred from mutating Today todos
        dream_resp = await self.client.post(
            "/momo/internal/superagent/pim",
            headers=bridge_headers,
            json={
                "memory_session_id": "momo-review-123",
                "read_only": False,
                "op": "create_today_todo",
                "args": {"category": "work", "title": "不应允许 Dream 写入"},
            },
        )
        self.assertEqual(dream_resp.status, 409)

        # 10. CLI `today-todos` subcommand works cleanly against the same store
        import argparse
        cli_add = momo_cli._cmd_today_todos(
            self.data_dir,
            argparse.Namespace(
                action="add", day=today, category="life", title="晚上去取快递",
                detail="丰巢柜", due="今晚", source="MoMo", status="confirmed",
            ),
        )
        self.assertTrue(cli_add["ok"] and cli_add["created"])
        cli_id = cli_add["item"]["id"]
        cli_upd = momo_cli._cmd_today_todos(
            self.data_dir,
            argparse.Namespace(
                action="update", day=None, todo_id=cli_id, title=None, detail="南门丰巢柜",
                due=None, category=None, source=None, status=None, completed="true", completion_hint=None,
            ),
        )
        self.assertTrue(cli_upd["ok"] and cli_upd["item"]["completed"])
        self.assertEqual(cli_upd["item"]["detail"], "南门丰巢柜")
        cli_list = momo_cli._cmd_today_todos(
            self.data_dir,
            argparse.Namespace(action="list", day=today, category="life", open_only=False, include_dismissed=False),
        )
        self.assertIn(cli_id, [t["id"] for t in cli_list["todos"]])

        # 11. Editing an unconfirmed auto suggestion promotes it to confirmed so save_auto_todos preserves it
        autos = store.save_auto_todos(
            today,
            [{"category": "work", "title": "梳理季度复盘提纲", "source": "项目笔记"}],
            now=time.time(),
        )
        auto_item = next(t for t in autos if t["title"] == "梳理季度复盘提纲")
        self.assertEqual(auto_item["status"], "suggested")
        promoted = store.update_today_todo(auto_item["id"], due="周五前")
        self.assertIsNotNone(promoted)
        self.assertEqual(promoted["status"], "confirmed")
        after_auto = store.save_auto_todos(today, [], now=time.time())
        self.assertIn(auto_item["id"], [t["id"] for t in after_auto])

    async def test_gateway_interest_reading_decouples_cover_backfill_sizes_timeouts_and_handles_cancel(self) -> None:
        import asyncio
        import threading
        from unittest.mock import patch

        from backends.agy.illustrations import DEFAULT_IMAGE_TIMEOUT
        from backends.agy.oneshot import DEFAULT_CURATOR_TIMEOUT
        import superagent_gateway

        # 1. Outer gateway hang ceilings strictly exceed inner curator (+60s repair) and 4-cover (300s/cover) budgets.
        self.assertGreater(superagent_gateway.INTEREST_READING_GENERATION_TIMEOUT, DEFAULT_CURATOR_TIMEOUT + 60.0)
        self.assertGreaterEqual(superagent_gateway.READING_COVER_BACKFILL_TIMEOUT, 4 * (DEFAULT_IMAGE_TIMEOUT + 30.0))

        # 2. generate_interest_reading(fill_covers=False) persists text cards without inline cover generation,
        #    while default fill_covers=True preserves inline cover generation for direct callers.
        mem_dir = self.data_dir / "memories"
        mem_dir.mkdir(parents=True, exist_ok=True)
        (mem_dir / "USER.md").write_text("Deeply interested in distributed systems and compiler internals.\n", encoding="utf-8")
        cover_bytes = _make_jpeg_bytes(1536, 1024, color=(205, 190, 175))
        sample_url_1 = "https://compilers.example.org/distributed-compilers"
        sample_url_2 = "https://allocators.example.net/memory-allocators"

        def _make_fake_llm(url: str, topic_slug: str):
            def _fake_llm(_sys: str, _usr: str, discovered: set[str]) -> str:
                discovered.add(url)
                return json.dumps(
                    {
                        "related_reading": [
                            {
                                "title": f"Deep Dive on {topic_slug}",
                                "source": "Example",
                                "url": url,
                                "hook": "为什么并行调度的尾延迟来自缓存争用",
                                "reason": "你近期在关注系统吞吐和调度开销。",
                                "minutes": 6,
                                "topic_slug": topic_slug,
                                "angle": "tail latency",
                            }
                        ],
                        "notes": "ok",
                    },
                    ensure_ascii=False,
                )

            return _fake_llm

        cover_calls: list[str] = []

        def _fake_cover_gen(item: dict) -> bytes | None:
            cover_calls.append(str(item.get("id") or ""))
            return cover_bytes

        ed_no_covers = ir.generate_interest_reading(
            self.data_dir,
            day="2026-12-10",
            fill_covers=False,
            llm_runner=_make_fake_llm(sample_url_1, "compiler-scheduling"),
            page_fetcher=lambda u: (200, u, "<html></html>"),
            image_downloader=lambda _u: None,
            cover_generator=_fake_cover_gen,
        )
        self.assertEqual(ed_no_covers["status"], "ready")
        self.assertEqual(len(ed_no_covers["items"]), 1)
        self.assertIsNone(ed_no_covers["items"][0]["image_file"])
        self.assertEqual(cover_calls, [])

        ed_with_covers = ir.generate_interest_reading(
            self.data_dir,
            day="2026-12-11",
            llm_runner=_make_fake_llm(sample_url_2, "memory-allocators"),
            page_fetcher=lambda u: (200, u, "<html></html>"),
            image_downloader=lambda _u: None,
            cover_generator=_fake_cover_gen,
        )
        self.assertEqual(ed_with_covers["status"], "ready")
        self.assertIsNotNone(ed_with_covers["items"][0]["image_file"])
        self.assertEqual(len(cover_calls), 1)

        # 3. _schedule_interest_reading calls generate_interest_reading(..., fill_covers=False),
        #    notifies Today immediately BEFORE cover backfill completes, and spawns cover backfill asynchronously!
        store = ir.InterestReadingStore(self.data_dir)
        timeline: list[str] = []
        seen_gen_kwargs: list[dict] = []
        seen_wait_timeouts: list[float] = []
        backfill_started = threading.Event()
        release_backfill = threading.Event()
        backfill_stop_refs: list[threading.Event] = []
        orig_wait_for = asyncio.wait_for

        async def _spying_wait_for(aw, timeout):
            if timeout is not None:
                seen_wait_timeouts.append(float(timeout))
            return await orig_wait_for(aw, timeout=timeout)

        def _fake_generate(data_dir, *, day=None, stop=None, fill_covers=True):
            seen_gen_kwargs.append({"day": day, "stop": stop, "fill_covers": fill_covers})
            return store.save_edition(
                day,
                [
                    {
                        "id": "ir_gw_1",
                        "day": day,
                        "title": "Coverless Card",
                        "source": "Example",
                        "url": "https://example.org/gw-1",
                        "hook": "无封面卡片应先展示再异步补图",
                        "reason": "验证生成与封面回填解耦。",
                        "image_file": None,
                        "image_is_title_card": False,
                    }
                ],
                status="ready",
            )

        def _fake_backfill(data_dir, *, day=None, stop=None, on_cover_saved=None):
            backfill_stop_refs.append(stop)
            backfill_started.set()
            release_backfill.wait(timeout=5.0)
            if stop is not None and stop.is_set():
                return 0
            if on_cover_saved is not None:
                on_cover_saved(1)
            timeline.append("backfill_done")
            return 1

        orig_notify = self.gateway._notify_today_changed

        def _spy_notify() -> None:
            timeline.append("notify_today")
            orig_notify()

        self.gateway._notify_today_changed = _spy_notify
        with patch.object(ir, "generate_interest_reading", side_effect=_fake_generate), patch.object(
            ir, "backfill_missing_reading_covers", side_effect=_fake_backfill
        ), patch.object(superagent_gateway.asyncio, "wait_for", side_effect=_spying_wait_for):
            gen_task = self.gateway._schedule_interest_reading("2026-12-12", force=True)
            assert gen_task is not None
            await gen_task

            # Edition notification MUST fire immediately before cover backfill finishes!
            self.assertEqual(seen_gen_kwargs[-1]["fill_covers"], False)
            self.assertIn("notify_today", timeline)
            self.assertNotIn("backfill_done", timeline)
            bf_task = self.gateway._reading_cover_backfill_task
            self.assertIsNotNone(bf_task)
            assert bf_task is not None
            self.assertTrue(await asyncio.to_thread(backfill_started.wait, 5.0))
            self.assertFalse(backfill_stop_refs[-1].is_set())
            release_backfill.set()
            filled = await bf_task
            self.assertEqual(filled, 1)
            self.assertIn("backfill_done", timeline)
            self.assertEqual(timeline.count("notify_today"), 2)

        self.assertIn(superagent_gateway.INTEREST_READING_GENERATION_TIMEOUT, seen_wait_timeouts)
        self.assertIn(superagent_gateway.READING_COVER_BACKFILL_TIMEOUT, seen_wait_timeouts)

        # 4. Outer generation timeout AFTER store.save_edition still notifies Today (never silently drops edition!).
        timeline.clear()
        post_save_release = threading.Event()
        post_save_stop: list[threading.Event] = []

        def _hang_after_save(data_dir, *, day=None, stop=None, fill_covers=True):
            post_save_stop.append(stop)
            store.save_edition(
                day,
                [
                    {
                        "id": "ir_gw_saved_before_to",
                        "day": day,
                        "title": "Already Persisted",
                        "source": "Example",
                        "url": "https://example.org/persisted",
                        "hook": "落盘后超时也必须刷新 Today",
                        "reason": "避免静默丢失通知。",
                        "image_file": None,
                        "image_is_title_card": False,
                    }
                ],
                status="ready",
            )
            post_save_release.wait(timeout=5.0)
            return None

        with patch.object(superagent_gateway, "INTEREST_READING_GENERATION_TIMEOUT", 0.15), patch.object(
            ir, "generate_interest_reading", side_effect=_hang_after_save
        ), patch.object(self.gateway, "_schedule_reading_cover_backfill") as mock_sched_bf:
            try:
                t_to = self.gateway._schedule_interest_reading("2026-12-13", force=True)
                assert t_to is not None
                await t_to
            finally:
                post_save_release.set()
            self.assertTrue(post_save_stop and post_save_stop[0].is_set())
            self.assertIn("notify_today", timeline)
            mock_sched_bf.assert_called_once_with("2026-12-13", replace=True)

        # 5. Backfill partial save notifies Today incrementally even if a later cover hits outer timeout;
        #    explicit task cancellation sets stop_evt immediately.
        timeline.clear()
        partial_release = threading.Event()
        partial_stop: list[threading.Event] = []

        def _partial_then_hang(data_dir, *, day=None, stop=None, on_cover_saved=None):
            partial_stop.append(stop)
            if on_cover_saved is not None:
                on_cover_saved(1)
            partial_release.wait(timeout=5.0)
            return 1

        with patch.object(superagent_gateway, "READING_COVER_BACKFILL_TIMEOUT", 0.15), patch.object(
            ir, "backfill_missing_reading_covers", side_effect=_partial_then_hang
        ):
            try:
                t_bf_to = self.gateway._schedule_reading_cover_backfill("2026-12-14")
                assert t_bf_to is not None
                await t_bf_to
            finally:
                partial_release.set()
            self.assertTrue(partial_stop and partial_stop[0].is_set())
            self.assertIn("notify_today", timeline)

        cancel_started = threading.Event()
        cancel_stop_refs: list[threading.Event] = []
        cancel_release = threading.Event()

        def _wait_for_cancel(data_dir, *, day=None, stop=None, on_cover_saved=None):
            cancel_stop_refs.append(stop)
            cancel_started.set()
            cancel_release.wait(timeout=5.0)
            return 0

        with patch.object(ir, "backfill_missing_reading_covers", side_effect=_wait_for_cancel):
            t_cancel = self.gateway._schedule_reading_cover_backfill("2026-12-15")
            assert t_cancel is not None
            self.assertTrue(await asyncio.to_thread(cancel_started.wait, 5.0))
            self.assertFalse(cancel_stop_refs[-1].is_set())
            t_cancel.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t_cancel
            self.assertTrue(cancel_stop_refs[-1].is_set())
            cancel_release.set()

        # 6. End-to-end real backfill_missing_reading_covers + AgyIllustrationGenerator:
        #    inner per-cover AcpTimeoutError recovers valid cover because outer gateway timeout did NOT set stop_evt!
        import io
        import re
        from PIL import Image, ImageDraw
        from backends.agy.acp_client import AcpTimeoutError
        from backends.agy.illustrations import AgyIllustrationGenerator

        e2e_cover_img = Image.new("RGB", (1536, 1024), (242, 238, 230))
        ImageDraw.Draw(e2e_cover_img).ellipse((460, 180, 1076, 800), fill=(195, 118, 92))
        e2e_cover_buf = io.BytesIO()
        e2e_cover_img.save(e2e_cover_buf, format="JPEG", quality=88)
        e2e_cover_bytes = e2e_cover_buf.getvalue()

        brain_dir = self.data_dir / "test_brain"
        brain_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "profile").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "profile/config.yaml").write_text(
            json.dumps({"model": {"provider": "agy", "default": "gemini-4-hydrogen-medium"}}),
            encoding="utf-8",
        )
        store.save_edition(
            "2026-12-16",
            [
                {
                    "id": "ir_e2e_recover",
                    "day": "2026-12-16",
                    "title": "Inner Timeout Recovery Cover",
                    "source": "Example",
                    "url": "https://example.org/e2e-recover",
                    "hook": "内层单图超时恢复必须成功落盘",
                    "reason": "验证网关外层超时不再提前抢占内层 300s 恢复。",
                    "image_file": None,
                    "image_is_title_card": False,
                }
            ],
            status="ready",
        )

        class _RecoveringCoverClient:
            def __init__(self, _cwd: Path) -> None:
                self.alive = False

            def start(self, *, init_timeout: float = 30.0) -> dict:
                self.alive = True
                return {}

            def new_session(self, **_kwargs) -> str:
                return "sess-e2e-cover"

            def prompt(self, sid: str, blocks, *, policy=None, timeout=180.0, stop=None, on_update=None):
                m = re.search(r"momo_cover_[0-9a-f]{12}", str(blocks))
                assert m is not None
                out = brain_dir / sid / f"{m.group(0)}_final.jpg"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(e2e_cover_bytes)
                raise AcpTimeoutError("inner 300s cover timeout after writing valid plate")

            def close_session(self, sid: str, *, timeout: float = 5.0) -> None:
                pass

            def close(self) -> None:
                self.alive = False

        agy_gen = AgyIllustrationGenerator(
            self.data_dir,
            client_factory=lambda cwd: _RecoveringCoverClient(cwd),
            brain_root=brain_dir,
            image_timeout=0.5,
            image_lock=threading.Lock(),
        )
        timeline.clear()
        with patch("life_illustration_generator.create_illustration_generator", return_value=agy_gen), patch.object(
            agy_gen, "availability", return_value={"provider": "agy", "supported": True, "service_status": "ready"}
        ):
            t_e2e = self.gateway._schedule_reading_cover_backfill("2026-12-16")
            assert t_e2e is not None
            filled_e2e = await t_e2e
        self.assertEqual(filled_e2e, 1)
        self.assertIn("notify_today", timeline)
        loaded_e2e = store.load_edition(day="2026-12-16", fallback_recent_days=0)
        self.assertIsNotNone(loaded_e2e["items"][0]["image_file"])
        self.assertTrue((store.images_dir / loaded_e2e["items"][0]["image_file"]).is_file())

    async def test_gateway_force_refresh_supersedes_backfill_and_replaces_other_days(self) -> None:
        import asyncio
        import threading
        from unittest.mock import patch

        store = ir.InterestReadingStore(self.data_dir)
        day = "2026-12-18"
        fixed_now = 1797241000.0
        v1_jpg = _make_jpeg_bytes(1536, 1024, color=(180, 120, 100))
        v2_jpg = _make_jpeg_bytes(1536, 1024, color=(110, 165, 190))

        # 1. Gateway force=True refresh cancels V1 backfill immediately, schedules V2 backfill (not dropped),
        #    and even an uncooperative V1 worker unblocking later cannot clobber V2 or wipe V2's handle.
        store.save_edition(
            day,
            [
                {
                    "id": "id_v1",
                    "day": day,
                    "title": "Edition V1 Story",
                    "source": "Example",
                    "url": "https://example.org/v1",
                    "hook": "V1 card",
                    "reason": "Stale edition",
                    "image_file": None,
                    "image_is_title_card": False,
                }
            ],
            status="ready",
            now=fixed_now,
        )

        v1_started = threading.Event()
        release_v1 = threading.Event()
        v2_started = threading.Event()
        release_v2 = threading.Event()
        stops_by_item: dict[str, threading.Event] = {}

        def _fake_make_cover_gen(_base, *, stop=None):
            def _gen(item: dict) -> bytes | None:
                item_id = str(item.get("id") or "")
                stops_by_item[item_id] = stop
                if item_id == "id_v1":
                    v1_started.set()
                    release_v1.wait(timeout=5.0)
                    return v1_jpg
                if item_id == "id_v2":
                    v2_started.set()
                    release_v2.wait(timeout=5.0)
                    return v2_jpg
                return None

            return _gen

        def _fake_generate_v2(_data_dir, *, day=None, stop=None, fill_covers=True):
            return store.save_edition(
                day,
                [
                    {
                        "id": "id_v2",
                        "day": day,
                        "title": "Edition V2 Story",
                        "source": "Example",
                        "url": "https://example.org/v2",
                        "hook": "V2 card",
                        "reason": "Fresh replacement edition",
                        "image_file": None,
                        "image_is_title_card": False,
                    }
                ],
                status="ready",
                now=fixed_now,
            )

        with patch.object(ir, "_make_subscribed_cover_generator", side_effect=_fake_make_cover_gen), patch.object(
            ir, "generate_interest_reading", side_effect=_fake_generate_v2
        ):
            try:
                t_bf_v1 = self.gateway._schedule_reading_cover_backfill(day)
                self.assertIsNotNone(t_bf_v1)
                assert t_bf_v1 is not None
                self.assertTrue(await asyncio.to_thread(v1_started.wait, 5.0))
                self.assertFalse(stops_by_item["id_v1"].is_set())

                t_gen_v2 = self.gateway._schedule_interest_reading(day, force=True)
                self.assertIsNotNone(t_gen_v2)
                assert t_gen_v2 is not None
                # Cancelling V1 backfill must fire immediately on refresh admission.
                self.assertTrue(stops_by_item["id_v1"].is_set())
                self.assertTrue(t_bf_v1.cancelling() > 0 or t_bf_v1.cancelled())

                await t_gen_v2
                t_bf_v2 = self.gateway._reading_cover_backfill_task
                self.assertIsNotNone(t_bf_v2)
                assert t_bf_v2 is not None
                self.assertIsNot(t_bf_v2, t_bf_v1)
                self.assertEqual(self.gateway._reading_cover_backfill_day, day)
                self.assertTrue(await asyncio.to_thread(v2_started.wait, 5.0))

                # Let stale V1 unblock while V2 is still active; V1's finally must NOT clear V2's handle.
                release_v1.set()
                try:
                    await t_bf_v1
                except asyncio.CancelledError:
                    pass
                self.assertIs(self.gateway._reading_cover_backfill_task, t_bf_v2)
                self.assertEqual(self.gateway._reading_cover_backfill_day, day)

                release_v2.set()
                filled_v2 = await t_bf_v2
                self.assertEqual(filled_v2, 1)
                self.assertIsNone(self.gateway._reading_cover_backfill_task)
                self.assertIsNone(self.gateway._reading_cover_backfill_day)
                self.assertEqual(len(self.gateway._reading_cover_backfill_draining), 0)
            finally:
                release_v1.set()
                release_v2.set()

        loaded = store.load_edition(day=day, fallback_recent_days=0)
        self.assertEqual([it["id"] for it in loaded["items"]], ["id_v2"])
        self.assertIsNotNone(loaded["items"][0]["image_file"])
        self.assertTrue((store.images_dir / loaded["items"][0]["image_file"]).is_file())

        # 2. Different-day backfill replacement cancels day_1 and runs day_2 instead of dropping day_2.
        d1_started = threading.Event()
        d1_release = threading.Event()
        d2_ran = threading.Event()
        seen_stops: dict[str, threading.Event] = {}

        def _fake_bf_days(_data_dir, *, day=None, stop=None, on_cover_saved=None):
            seen_stops[str(day)] = stop
            if day == "2026-12-19":
                d1_started.set()
                d1_release.wait(timeout=5.0)
                return 0
            if day == "2026-12-20":
                d2_ran.set()
                return 1
            return 0

        with patch.object(ir, "backfill_missing_reading_covers", side_effect=_fake_bf_days):
            try:
                t_d1 = self.gateway._schedule_reading_cover_backfill("2026-12-19")
                assert t_d1 is not None
                self.assertTrue(await asyncio.to_thread(d1_started.wait, 5.0))
                self.assertFalse(seen_stops["2026-12-19"].is_set())

                t_d2 = self.gateway._schedule_reading_cover_backfill("2026-12-20")
                assert t_d2 is not None
                self.assertIsNot(t_d2, t_d1)
                self.assertTrue(seen_stops["2026-12-19"].is_set())
                self.assertEqual(self.gateway._reading_cover_backfill_day, "2026-12-20")

                filled_d2 = await t_d2
                self.assertEqual(filled_d2, 1)
                self.assertTrue(d2_ran.is_set())
                d1_release.set()
                try:
                    await t_d1
                except asyncio.CancelledError:
                    pass
            finally:
                d1_release.set()

        # 3. Same-day passive dedup (replace=False) returns the same running task without cancelling it.
        dedup_started = threading.Event()
        dedup_release = threading.Event()
        dedup_stops: list[threading.Event] = []

        def _fake_bf_dedup(_data_dir, *, day=None, stop=None, on_cover_saved=None):
            dedup_stops.append(stop)
            dedup_started.set()
            dedup_release.wait(timeout=5.0)
            return 1

        with patch.object(ir, "backfill_missing_reading_covers", side_effect=_fake_bf_dedup):
            try:
                t_first = self.gateway._schedule_reading_cover_backfill("2026-12-21")
                assert t_first is not None
                self.assertTrue(await asyncio.to_thread(dedup_started.wait, 5.0))
                t_second = self.gateway._schedule_reading_cover_backfill("2026-12-21")
                self.assertIs(t_second, t_first)
                self.assertFalse(dedup_stops[0].is_set())
                dedup_release.set()
                self.assertEqual(await t_first, 1)
            finally:
                dedup_release.set()


class TodayTodoRolloverAndDedupUnitTests(unittest.TestCase):
    def test_feedback_uses_current_state_and_keeps_closed_items_for_dedup(self):
        day = "2026-12-02"
        with tempfile.TemporaryDirectory() as tmp:
            store = ir.InterestReadingStore(Path(tmp))
            titles = ["重新打开", "恢复建议", "完成后清理", "删除通知", "提交报告", "未处理"]
            items = store.save_auto_todos(day, [
                {"category": "work", "source": "邮件", "title": title} for title in titles
            ], now=100)
            ids = {item["title"]: item["id"] for item in items}
            for title in ("重新打开", "完成后清理", "提交报告"):
                store.toggle_todo(day, ids[title], True, now=101)
            store.toggle_todo(day, ids["重新打开"], False, now=102)
            for title in ("恢复建议", "完成后清理", "删除通知"):
                store.dismiss_todo(day, ids[title], now=103)
            store.confirm_todo(day, ids["恢复建议"], now=104)

            block = store.build_todo_feedback_prompt_block(now=105)
            self.assertNotIn("重新打开", block)
            self.assertNotIn("完成后清理", block)
            self.assertNotIn("工作：未处理", block)
            self.assertIn("确认收入 · 工作：恢复建议", block)
            self.assertEqual(block.count("右滑删除 ·"), 1)
            self.assertIn("右滑删除 · 工作：删除通知", block)
            self.assertIn("已完成 · 工作：提交报告", block)
            prompt = ir.build_today_todos_prompt(
                day, {}, feedback_block=block, dismissed_or_done=store.load_recent_closed_titles(day),
            )
            self.assertIn("完成后清理", prompt)
            self.assertIn("单次删除只针对该事项", prompt)
            self.assertIn("同一来源中被接受或完成的反例", prompt)
            self.assertIn("新证据优先", prompt)
            self.assertEqual(store.build_todo_feedback_prompt_block(now=105 + 22 * 86400), "")

    def test_feedback_samples_distinct_items_across_actions_and_categories(self):
        day = "2026-12-02"
        with tempfile.TemporaryDirectory() as tmp:
            store = ir.InterestReadingStore(Path(tmp))
            items = store.save_auto_todos(day, [
                {"category": "life" if i == 1 else "work", "title": f"事项{i:02}", "source": "邮件"}
                for i in range(45)
            ], now=100)
            ids = {item["title"]: item["id"] for item in items}
            store.confirm_todo(day, ids["事项00"], now=101)
            for i in range(1, 44):
                store.dismiss_todo(day, ids[f"事项{i:02}"], now=102)
            for i in range(40):
                store.delegate_todo(day, ids["事项44"], now=103 + i)
            block = store.build_todo_feedback_prompt_block(now=150)
            self.assertEqual(block.count("- [2026-12-02]"), 36)
            self.assertEqual(block.count("事项44"), 1)
            self.assertIn("确认收入 · 工作：事项00", block)
            self.assertIn("右滑删除 · 生活：事项01", block)
            self.assertIn("右滑删除 · 工作：事项43", block)

    def test_generation_receives_feedback_and_allows_new_same_title_work(self) -> None:
        from contextlib import closing
        import sqlite3
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as db:
            base = Path(tmp)
            store = ir.InterestReadingStore(base)
            item = {"category": "work", "source": "邮件", "title": "提交质检报告"}
            prior = store.save_auto_todos("2026-12-02", [item], now=100)[0]
            store.toggle_todo("2026-12-02", prior["id"], True, now=101)
            bundle = {"pack": {"recent_connector_updates": [{"preview": "请提交新一期质检报告"}]}}

            def fake_llm(prompt: str) -> str:
                self.assertIn("已完成 · 工作：提交质检报告", prompt)
                self.assertIn("同一事项不要重复再提", prompt)
                self.assertIn("新一期交付", prompt)
                self.assertIn("请提交新一期质检报告", prompt)
                return json.dumps({"work": [{**item, "detail": "提交新一期报告"}]})

            with patch("morning_briefing.build_holistic_briefing_pack", return_value=bundle):
                saved = ir.generate_today_todos(base, day="2026-12-03", chat_db=db, now=86500, llm_fn=fake_llm)
            self.assertEqual([(x["title"], x["detail"]) for x in saved], [(item["title"], "提交新一期报告")])

    def test_natural_day_boundary_prevents_premature_overnight_rollover(self) -> None:
        import datetime as _dt

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "runtime").mkdir(parents=True, exist_ok=True)
            (base / "runtime/day-boundary.json").write_text('{"day_start_hour": 8}', encoding="utf-8")

            store = ir.InterestReadingStore(base)
            ts_dec02 = _dt.datetime(2026, 12, 2, 21, 0).timestamp()
            store.save_briefing_edition("2026-12-02", "# 晨间简报 · 2026-12-02\n\n## 状态与节律\nOK", now=ts_dec02)
            todo = store.add_manual_todo("2026-12-02", "work", "凌晨前补完测试用例", now=ts_dec02)

            # At 01:30 AM on Dec 3 (before day_start_hour=8), logical day is still 2026-12-02
            ts_0130 = _dt.datetime(2026, 12, 3, 1, 30).timestamp()
            self.assertEqual(ir.logical_today_day(base, now=ts_0130), "2026-12-02")
            ed_night = store.load_today_edition(now=ts_0130)
            self.assertEqual(ed_night["day"], "2026-12-02")
            self.assertEqual(len(ed_night["todos"]), 1)
            self.assertEqual(ed_night["todos"][0]["id"], todo["id"])
            self.assertEqual(ed_night["todos"][0]["carried_days"], 0)

            # At 08:30 AM on Dec 3 (after day_start_hour=8), logical day advances to 2026-12-03
            ts_0830 = _dt.datetime(2026, 12, 3, 8, 30).timestamp()
            self.assertEqual(ir.logical_today_day(base, now=ts_0830), "2026-12-03")
            ed_morning = store.load_today_edition(day="2026-12-03", now=ts_0830)
            self.assertEqual(ed_morning["day"], "2026-12-03")
            self.assertEqual(len(ed_morning["todos"]), 1)
            self.assertEqual(ed_morning["todos"][0]["id"], todo["id"])
            self.assertEqual(ed_morning["todos"][0]["origin_day"], "2026-12-02")
            self.assertEqual(ed_morning["todos"][0]["carried_days"], 1)

    def test_morning_load_today_edition_without_day_rolls_over_before_listing_editions(self) -> None:
        import datetime as _dt

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "runtime").mkdir(parents=True, exist_ok=True)
            (base / "runtime/day-boundary.json").write_text('{"day_start_hour": 8}', encoding="utf-8")

            store = ir.InterestReadingStore(base)
            ts_dec02 = _dt.datetime(2026, 12, 2, 21, 0).timestamp()
            store.save_briefing_edition("2026-12-02", "# 晨间简报 · 2026-12-02\n\n## 状态与节律\nOK", now=ts_dec02)
            manual_todo = store.add_manual_todo("2026-12-02", "work", "凌晨前补完测试用例", now=ts_dec02)
            auto_todos = store.save_auto_todos(
                "2026-12-02",
                [{"category": "work", "title": "核对 Estrella 账单地址并同步", "due": "今天", "source": "飞书"}],
                now=ts_dec02 + 5,
            )
            auto_todo = next(x for x in auto_todos if x["title"] == "核对 Estrella 账单地址并同步")
            # Simulate an empty morning reading edition already written at 08:00 before briefing/todos exist.
            ts_0800 = _dt.datetime(2026, 12, 3, 8, 0, 8).timestamp()
            store.save_edition("2026-12-03", [], status="empty", now=ts_0800)

            ts_0830 = _dt.datetime(2026, 12, 3, 8, 30).timestamp()
            ed_morning = store.load_today_edition(now=ts_0830)
            self.assertEqual(ed_morning["day"], "2026-12-03")
            self.assertEqual(ed_morning["available_days"][0], "2026-12-03")
            self.assertEqual(ed_morning["edition_summaries"][0]["day"], "2026-12-03")
            by_id = {it["id"]: it for it in ed_morning["todos"]}
            self.assertEqual(set(by_id.keys()), {manual_todo["id"], auto_todo["id"]})
            self.assertEqual(by_id[manual_todo["id"]]["carried_days"], 1)
            self.assertEqual(by_id[auto_todo["id"]]["origin_day"], "2026-12-02")
            self.assertEqual(by_id[auto_todo["id"]]["carried_days"], 1)
            self.assertEqual(by_id[auto_todo["id"]]["due"], "")
            # Rollover alone must NOT mark today's AI todo generation as done.
            self.assertFalse(store.has_todos_for_day("2026-12-03"))

    def test_auto_todo_unbounded_rollover_survives_refresh_dedups_closed_and_never_collapses(self) -> None:
        import datetime as _dt

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = ir.InterestReadingStore(base)
            t0 = _dt.datetime(2026, 12, 8, 10, 0).timestamp()

            # Older untouched auto todo (4 days earlier) MUST also roll over without expiring,
            # while an older duplicate of an item completed on Dec 9 must be retired rather than resurrected.
            dec08_items = store.save_auto_todos(
                "2026-12-08",
                [
                    {"category": "work", "title": "四天前的历史未完成待办", "source": "飞书"},
                    {"category": "work", "title": "后来已完成的旧重复项", "source": "飞书"},
                ],
                now=t0,
            )
            older_auto = next(x for x in dec08_items if x["title"] == "四天前的历史未完成待办")
            completed_later_dup = next(x for x in dec08_items if x["title"] == "后来已完成的旧重复项")

            dec09_done = store.save_auto_todos(
                "2026-12-09",
                [{"category": "work", "title": "后来已完成的旧重复项", "source": "飞书"}],
                now=t0 + 86400,
            )[0]
            store.toggle_todo("2026-12-09", dec09_done["id"], True, now=t0 + 86400 + 10)

            # Day 0 (2026-12-11): open auto todo, dismissed auto todo, and an auto todo later dismissed on Dec 12.
            dec11_items = store.save_auto_todos(
                "2026-12-11",
                [
                    {"category": "work", "title": "核对 Estrella 账单地址", "due": "今天", "source": "飞书"},
                    {"category": "work", "title": "帮郭明玥查剩余积分", "source": "飞书"},
                    {"category": "life", "title": "已忽略的琐事", "source": "昨日录音"},
                ],
                now=t0 + 3 * 86400,
            )
            open_auto = next(x for x in dec11_items if x["title"] == "核对 Estrella 账单地址")
            dup_auto = next(x for x in dec11_items if x["title"] == "帮郭明玥查剩余积分")
            dismissed_auto = next(x for x in dec11_items if x["title"] == "已忽略的琐事")
            store.dismiss_todo("2026-12-11", dismissed_auto["id"], now=t0 + 3 * 86400 + 10)

            # Simulate Dec 12 already having a dismissed copy with the same title.
            dec12_existing = store.save_auto_todos(
                "2026-12-12",
                [{"category": "work", "title": "帮郭明玥查剩余积分", "source": "飞书"}],
                now=t0 + 4 * 86400,
            )[0]
            store.dismiss_todo("2026-12-12", dec12_existing["id"], now=t0 + 4 * 86400 + 10)

            # Day 1 (2026-12-12): BOTH open_auto (1d) and older_auto (4d) roll over; dismissed/completed duplicates do not resurrect.
            moved = store.rollover_pending_todos("2026-12-12")
            self.assertEqual(moved, 2)
            # Second call is a zero-row no-op (stale duplicates were retired on first pass).
            self.assertEqual(store.rollover_pending_todos("2026-12-12"), 0)

            dec12 = {it["id"]: it for it in store.load_todos("2026-12-12")}
            self.assertEqual(set(dec12.keys()), {open_auto["id"], older_auto["id"]})
            self.assertEqual(dec12[open_auto["id"]]["origin_day"], "2026-12-11")
            self.assertEqual(dec12[open_auto["id"]]["carried_days"], 1)
            self.assertEqual(dec12[open_auto["id"]]["due"], "")
            self.assertEqual(dec12[older_auto["id"]]["origin_day"], "2026-12-08")
            self.assertEqual(dec12[older_auto["id"]]["carried_days"], 4)
            self.assertNotIn(dup_auto["id"], dec12)
            self.assertNotIn(completed_later_dup["id"], dec12)

            # Daytime save_auto_todos refresh must keep carried-over auto todos and dedup against same title.
            after_refresh = store.save_auto_todos(
                "2026-12-12",
                [
                    {"category": "work", "title": "核对 Estrella 账单地址", "source": "飞书"},
                    {"category": "work", "title": "今天新抽取的工作项", "source": "飞书"},
                ],
                now=t0 + 4 * 86400 + 60,
            )
            by_id = {it["id"]: it for it in after_refresh}
            self.assertIn(open_auto["id"], by_id)
            self.assertIn(older_auto["id"], by_id)
            self.assertEqual(by_id[open_auto["id"]]["carried_days"], 1)
            self.assertEqual(sum(1 for it in after_refresh if it["title"] == "核对 Estrella 账单地址"), 1)
            self.assertEqual(sum(1 for it in after_refresh if it["title"] == "今天新抽取的工作项"), 1)

            # Subsequent empty refresh clears same-day suggestion but STILL preserves both carried-over auto todos.
            after_empty = store.save_auto_todos("2026-12-12", [], now=t0 + 4 * 86400 + 120)
            self.assertEqual({it["id"] for it in after_empty}, {open_auto["id"], older_auto["id"]})

            # Day 7 (2026-12-18): continues rolling over indefinitely and never collapses (is_aging_backlog=False).
            self.assertEqual(store.rollover_pending_todos("2026-12-18"), 2)
            listed = store.list_today_todos(day="2026-12-18", now=_dt.datetime(2026, 12, 18, 10, 0).timestamp())
            self.assertEqual(listed["counts"]["aging_backlog"], 0)
            listed_by_id = {it["id"]: it for it in listed["todos"]}
            self.assertEqual(listed_by_id[open_auto["id"]]["carried_days"], 7)
            self.assertEqual(listed_by_id[older_auto["id"]]["carried_days"], 10)
            self.assertFalse(listed_by_id[open_auto["id"]]["is_aging_backlog"])
            self.assertFalse(listed_by_id[older_auto["id"]]["is_aging_backlog"])

    def test_generate_today_todos_dedup_prior_candidates_and_completion_hints(self) -> None:
        import datetime as _dt
        import sqlite3
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = ir.InterestReadingStore(base)
            t_yest = _dt.datetime(2026, 12, 2, 10, 0).timestamp()
            t_today = _dt.datetime(2026, 12, 3, 9, 0).timestamp()

            carried = store.add_manual_todo("2026-12-02", "work", "发 Tapien 评测报告给 Haoyu", now=t_yest)
            autos = store.save_auto_todos(
                "2026-12-02",
                [
                    {"category": "work", "title": "跟进设计师确认封面规范", "detail": "确认圆角参数", "source": "昨日录音"},
                    {"category": "life", "title": "给屁屁补买猫粮", "source": "提醒事项"},
                ],
                now=t_yest + 10,
            )
            carried_auto = next(x for x in autos if x["title"] == "跟进设计师确认封面规范")
            done_auto = next(x for x in autos if x["title"] == "给屁屁补买猫粮")
            store.toggle_todo("2026-12-02", done_auto["id"], True, now=t_yest + 20)

            chat_db = sqlite3.connect(":memory:")
            captured_prompts: list[str] = []

            def fake_llm(prompt: str) -> str:
                captured_prompts.append(prompt)
                return json.dumps(
                    {
                        "work": [
                            {"title": "跟进设计师确认封面规范", "detail": "继续推进圆角参数", "due": "今天", "source": "昨日录音"},
                            {"title": "同步本周发布排期", "detail": "", "due": "今天 16:00", "source": "飞书"},
                        ],
                        "life": [],
                        "completion_hints": [
                            {"id": carried["id"], "hint": "录音中似已完成"},
                            {"id": carried_auto["id"], "hint": "飞书似已对齐"},
                            {"id": "td_unknown_injected", "hint": "不应生效"},
                        ],
                    },
                    ensure_ascii=False,
                )

            fake_bundle = {
                "pack": {
                    "recent_recordings_36h": [{"transcript_excerpt": "上午已经把 Tapien 评测报告发给 Haoyu 了，另外下午要同步发布排期。"}],
                }
            }
            with patch("morning_briefing.build_holistic_briefing_pack", return_value=fake_bundle):
                todos = ir.generate_today_todos(base, day="2026-12-03", chat_db=chat_db, now=t_today, llm_fn=fake_llm)
            chat_db.close()

            self.assertEqual(len(captured_prompts), 1)
            prompt = captured_prompts[0]
            # Prompt includes both carried-over manual todo and carried-over auto todo in the active list
            # (for hard semantic dedup & soft completion hints), plus yesterday's completed item in exclusions.
            self.assertIn(carried["id"], prompt)
            self.assertIn(carried_auto["id"], prompt)
            self.assertIn("已顺延1天", prompt)
            self.assertIn("跟进设计师确认封面规范", prompt)
            self.assertIn("给屁屁补买猫粮", prompt)

            by_id = {it["id"]: it for it in todos}
            self.assertIn(carried["id"], by_id)
            carried_now = by_id[carried["id"]]
            self.assertFalse(carried_now["completed"], "Completion hints must NEVER auto-complete manual todos")
            self.assertEqual(carried_now["carried_days"], 1)
            self.assertEqual(carried_now["origin_day"], "2026-12-02")
            self.assertEqual(carried_now["completion_hint"], "录音中似已完成")
            self.assertIn(carried_auto["id"], by_id)
            auto_now = by_id[carried_auto["id"]]
            self.assertFalse(auto_now["completed"], "Completion hints must NEVER auto-complete carried auto todos")
            self.assertEqual(auto_now["carried_days"], 1)
            self.assertEqual(auto_now["origin_day"], "2026-12-02")
            self.assertEqual(auto_now["completion_hint"], "飞书似已对齐")
            self.assertEqual(sum(1 for it in todos if it["title"] == "跟进设计师确认封面规范"), 1)
            self.assertNotIn("td_unknown_injected", by_id)

            titles = {it["title"] for it in todos}
            self.assertIn("跟进设计师确认封面规范", titles)
            self.assertIn("同步本周发布排期", titles)
            self.assertNotIn("给屁屁补买猫粮", titles)

    def test_legacy_todo_schema_migration_backfills_origin_day(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "runtime/interest_reading.sqlite"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE today_todos (
                    id TEXT PRIMARY KEY,
                    day TEXT NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    due TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'suggested',
                    completed INTEGER NOT NULL DEFAULT 0,
                    completed_at REAL,
                    dismissed INTEGER NOT NULL DEFAULT 0,
                    origin TEXT NOT NULL DEFAULT 'auto',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                INSERT INTO today_todos(id, day, category, title, status, completed, dismissed, origin, sort_order, created_at)
                VALUES ('tdm_legacy', '2026-12-01', 'work', '旧表遗留待办', 'confirmed', 0, 0, 'manual', 0, 1796000000.0);
                """
            )
            conn.commit()
            conn.close()

            ir._SCHEMA_READY_PATHS.discard(str(db_path.resolve()))
            store = ir.InterestReadingStore(base)
            loaded = store.load_todos("2026-12-01")
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["origin_day"], "2026-12-01")
            self.assertEqual(loaded[0]["carried_days"], 0)
            self.assertEqual(loaded[0]["completion_hint"], "")

            moved = store.rollover_pending_todos("2026-12-03")
            self.assertEqual(moved, 1)
            rolled = store.load_todos("2026-12-03")
            self.assertEqual(len(rolled), 1)
            self.assertEqual(rolled[0]["origin_day"], "2026-12-01")
            self.assertEqual(rolled[0]["carried_days"], 2)

    def test_load_today_edition_single_rtt_embeds_summaries_and_caches_conv_scan(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            conv_path = base / "runtime/conversation.sqlite"
            conv_path.parent.mkdir(parents=True, exist_ok=True)
            cdb = sqlite3.connect(str(conv_path))
            cdb.execute(
                "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT, source_key TEXT, content TEXT, created_at REAL)"
            )
            cdb.execute(
                "INSERT INTO messages(role, source_key, content, created_at) VALUES ('assistant', 'dream-briefing:2026-11-30', '# 晨间简报 · 2026-11-30\n\n历史摘要', 1796000000.0)"
            )
            cdb.commit()
            cdb.close()

            store = ir.InterestReadingStore(base)
            store.save_briefing_edition("2026-12-03", "# 晨间简报 · 2026-12-03\n\n今日简报正文", now=1796250000.0)
            for d in ("2026-12-03", "2026-12-02", "2026-12-01"):
                store.save_edition(
                    d,
                    [
                        {
                            "id": f"ir_{d}",
                            "title": f"Read {d}",
                            "source": "Example",
                            "url": f"https://example.com/{d}",
                            "hook": "Hook",
                            "reason": "Reason",
                            "topic_slug": f"topic-{d}",
                        }
                    ],
                    now=1796250000.0,
                )

            # Warm call populates conversation.sqlite stat cache
            first = store.load_today_edition(now=1796250100.0)
            self.assertEqual(first["day"], "2026-12-03")
            summary_days = [s["day"] for s in first["edition_summaries"]]
            self.assertEqual(summary_days, ["2026-12-03", "2026-12-02", "2026-12-01", "2026-11-30"])
            self.assertEqual(first["available_days"], summary_days)

            # Second call MUST open exactly 1 interest_reading.sqlite connection and 0 conversation.sqlite connections!
            orig_connect = sqlite3.connect
            counts = {"ir": 0, "conv": 0}

            def counting_connect(path, *args, **kwargs):
                if "conversation.sqlite" in str(path):
                    counts["conv"] += 1
                elif "interest_reading.sqlite" in str(path):
                    counts["ir"] += 1
                return orig_connect(path, *args, **kwargs)

            sqlite3.connect = counting_connect
            try:
                second = store.load_today_edition(now=1796250101.0)
            finally:
                sqlite3.connect = orig_connect

            self.assertEqual(counts["ir"], 1)
            self.assertEqual(counts["conv"], 0)
            self.assertEqual(len(second["edition_summaries"]), 4)

            # Updating conversation.sqlite must invalidate stat cache automatically
            cdb2 = sqlite3.connect(str(conv_path))
            cdb2.execute(
                "INSERT INTO messages(role, source_key, content, created_at) VALUES ('assistant', 'dream-briefing:2026-11-29', '# 晨间简报 · 2026-11-29\n\n新增历史', 1795900000.0)"
            )
            cdb2.commit()
            cdb2.close()
            third = store.load_today_edition(now=1796250102.0)
            self.assertIn("2026-11-29", [s["day"] for s in third["edition_summaries"]])

    def test_per_section_budgeting_preserves_connectors_and_schedule_under_large_vault(self) -> None:
        huge_pack = {
            "user_and_core_memory": {
                "user_profile": "用户长期背景信息。" * 600,
                "core_memory": "核心记忆锚点条目。" * 600,
            },
            "situation_and_schedule": {
                "clock": {"iso_local": "2026-12-03T09:00:00+08:00"},
                "schedule": {
                    "upcoming_events": [{"title": "下午三点产品方案评审", "start_local": "15:00"}],
                    "due_reminders": [{"title": "确认季度预算表", "due_local": "今天"}],
                },
            },
            "recent_recordings_36h": [
                {"source_id": "rec-1", "title": "项目同步会", "transcript_excerpt": "重点对齐了离线转写与多端同步排期。" * 80},
            ],
            "recent_journals": [
                {"note": "journal/2026-12/2026-12-02.md", "excerpt": "昨日复盘长文内容。" * 400},
            ],
            "project_and_core_notes": [
                {"note": f"projects/proj-{i}.md", "excerpt": f"项目活页长文细节 {i}。" * 250}
                for i in range(4)
            ],
            "recent_chat_requests": [
                {"at": "2026-12-03 08:30", "request_excerpt": "今天帮我重点盯一下周明的飞书私聊。"},
            ],
            "recent_connector_updates": [
                {
                    "id": "feishu:msg:om_dm_1",
                    "connector": "feishu",
                    "type": "feishu_message",
                    "channel": "飞书私聊 (周明)",
                    "sender": "周明",
                    "awaiting_reply": True,
                    "pending_hours": 12.5,
                    "preview": "[周明] 请确认发布会案例页里的离线转写优势口径与自动摘要模块支持情况。",
                }
            ],
        }

        todos_prompt = ir.build_today_todos_prompt("2026-12-03", huge_pack)
        self.assertIn("awaiting_reply", todos_prompt)
        self.assertIn("飞书/邮件未回复来信优先抽取", todos_prompt)
        self.assertNotIn("\n...[truncated]", todos_prompt)

        json_part = todos_prompt.split("=== 用户近期多维上下文 ===\n", 1)[1]
        parsed = json.loads(json_part)
        self.assertEqual(parsed["recent_connector_updates"][0]["sender"], "周明")
        self.assertIn("自动摘要模块支持情况", parsed["recent_connector_updates"][0]["preview"])
        self.assertEqual(parsed["situation_and_schedule"]["schedule"]["upcoming_events"][0]["title"], "下午三点产品方案评审")
        self.assertEqual(parsed["recent_chat_requests"][0]["request_excerpt"], "今天帮我重点盯一下周明的飞书私聊。")

        # Sibling check: build_interest_reading_prompt also preserves recent_connector_updates without slicing raw JSON!
        _, reading_user_prompt = ir.build_interest_reading_prompt(
            {"day": "2026-12-03", "interest_pack": huge_pack, "ledger_block": "", "feedback_block": ""}
        )
        self.assertNotIn("\n...[truncated]", reading_user_prompt)
        self.assertIn("自动摘要模块支持情况", reading_user_prompt)


class InterestReadingSubscribedCoverFallbackTests(unittest.TestCase):
    def test_cover_fallback_uses_real_og_image_first_and_generates_only_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_dir = Path(tmp) / "briefing_images"
            live_jpg = _make_jpeg_bytes(1200, 750, color=(40, 80, 120))
            gen_jpg = _make_jpeg_bytes(1536, 1024, color=(180, 150, 120))

            items = [
                {
                    "title": "Has Real Photo",
                    "source": "Example",
                    "url": "https://example.com/with-cover",
                    "hook": "With real og:image cover",
                    "reason": "Testing priority of live cover",
                    "topic_slug": "real-cover",
                },
                {
                    "title": "ArXiv Paper Without Cover",
                    "source": "arXiv",
                    "url": "https://arxiv.org/abs/2501.00001",
                    "hook": "Academic paper without og:image",
                    "reason": "Testing subscribed fallback generation",
                    "topic_slug": "missing-cover",
                },
            ]

            def fake_fetch(url: str) -> tuple[int | None, str, str]:
                if "with-cover" in url:
                    return 200, url, '<html><head><meta property="og:image" content="https://example.com/cover.jpg"></head></html>'
                return 200, url, "<html><head><title>Plain arXiv</title></head></html>"

            def fake_download(url: str) -> bytes | None:
                return live_jpg if "cover.jpg" in url else None

            generated_titles: list[str] = []

            def fake_cover_gen(item: dict) -> bytes | None:
                generated_titles.append(str(item.get("title") or ""))
                return gen_jpg

            enriched = ir.verify_and_enrich_items(
                items,
                img_dir,
                day="2026-12-02",
                page_fetcher=fake_fetch,
                image_downloader=fake_download,
                cover_generator=fake_cover_gen,
            )
            self.assertEqual(len(enriched), 2)
            self.assertEqual(generated_titles, ["ArXiv Paper Without Cover"])
            self.assertIsNotNone(enriched[0]["image_file"])
            self.assertIsNotNone(enriched[1]["image_file"])
            self.assertNotEqual(enriched[0]["image_file"], enriched[1]["image_file"])
            self.assertFalse(enriched[1]["image_is_title_card"])
            self.assertTrue((img_dir / enriched[1]["image_file"]).is_file())

    def test_cover_fallback_failure_degrades_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            img_dir = Path(tmp) / "briefing_images"
            items = [
                {
                    "title": "Plain Post",
                    "source": "Blog",
                    "url": "https://example.org/plain",
                    "hook": "No cover photo and generator throws",
                    "reason": "Ensure graceful degradation",
                    "topic_slug": "graceful-fallback",
                }
            ]

            def failing_gen(_item: dict) -> bytes | None:
                raise RuntimeError("rate limited 429")

            enriched = ir.verify_and_enrich_items(
                items,
                img_dir,
                day="2026-12-02",
                page_fetcher=lambda u: (200, u, "<html></html>"),
                image_downloader=lambda _u: None,
                cover_generator=failing_gen,
            )
            self.assertEqual(len(enriched), 1)
            self.assertIsNone(enriched[0]["image_file"])

    def test_backfill_missing_reading_covers_updates_only_coverless_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = ir.InterestReadingStore(base)
            existing_bytes = _make_jpeg_bytes(1200, 750, color=(90, 90, 90))
            existing_name, _ = ir._process_and_save_cover_image(
                existing_bytes,
                "https://example.com/existing.jpg",
                store.images_dir,
            )
            self.assertIsNotNone(existing_name)

            store.save_edition(
                "2026-12-02",
                [
                    {
                        "id": "ir_has_img",
                        "day": "2026-12-02",
                        "title": "Already Has Cover",
                        "source": "Example",
                        "url": "https://example.com/1",
                        "hook": "Existing cover",
                        "reason": "Keep unchanged",
                        "image_file": existing_name,
                        "image_is_title_card": False,
                    },
                    {
                        "id": "ir_missing_img",
                        "day": "2026-12-02",
                        "title": "Needs Generated Cover",
                        "source": "Nature",
                        "url": "https://nature.com/articles/1",
                        "hook": "Missing cover",
                        "reason": "Should be backfilled",
                        "image_file": None,
                        "image_is_title_card": False,
                    },
                ],
                status="ready",
            )

            called_ids: list[str] = []
            gen_bytes = _make_jpeg_bytes(1536, 1024, color=(210, 195, 175))

            def fake_gen(item: dict) -> bytes | None:
                called_ids.append(str(item.get("id") or ""))
                return gen_bytes

            filled = ir.backfill_missing_reading_covers(
                base,
                day="2026-12-02",
                cover_generator=fake_gen,
            )
            self.assertEqual(filled, 1)
            self.assertEqual(called_ids, ["ir_missing_img"])

            loaded = store.load_edition(day="2026-12-02")
            by_id = {it["id"]: it for it in loaded["items"]}
            self.assertEqual(by_id["ir_has_img"]["image_file"], existing_name)
            self.assertIsNotNone(by_id["ir_missing_img"]["image_file"])
            self.assertTrue((store.images_dir / by_id["ir_missing_img"]["image_file"]).is_file())

    def test_make_subscribed_cover_generator_resolves_codex_generator(self) -> None:
        from unittest.mock import patch

        gen_bytes = _make_jpeg_bytes(1536, 1024, color=(170, 160, 140))

        class FakeCodexGen:
            def __init__(self, data_dir):
                self.data_dir = data_dir

            def availability(self):
                return {"provider": "openai-codex", "supported": True, "service_status": "ready"}

            def generate_reading_cover(self, **kwargs):
                self.last_kwargs = kwargs
                return gen_bytes

        with tempfile.TemporaryDirectory() as tmp:
            with patch("life_illustration_generator.CodexIllustrationGenerator", FakeCodexGen):
                fn = ir._make_subscribed_cover_generator(Path(tmp))
                self.assertIsNotNone(fn)
                out = fn({"id": "ir_123", "title": "Test Title", "hook": "Test Hook", "topic_slug": "test"})
                self.assertEqual(out, gen_bytes)

    def test_vision_title_card_filter_rejects_text_og_and_triggers_generated_cover(self) -> None:
        self.assertTrue(ir._is_known_title_card_url("https://cdn.ncbi.nlm.nih.gov/pmc/cms/images/pmc-card-share.jpg?_=0"))
        self.assertTrue(ir._is_known_title_card_url("https://media.nngroup.com/media/articles/opengraph_images/Slide16.png"))

        with tempfile.TemporaryDirectory() as tmp:
            img_dir = Path(tmp) / "briefing_images"
            text_banner = _make_jpeg_bytes(1200, 628, color=(150, 20, 20))
            gen_cover = _make_jpeg_bytes(1536, 1024, color=(200, 190, 175))
            generated_for: list[str] = []

            def fake_fetch(url: str):
                return (
                    200,
                    url,
                    '<html><head><meta property="og:image" content="https://example.org/banner.jpg"></head></html>',
                )

            def fake_gen(item: dict) -> bytes | None:
                generated_for.append(str(item.get("title") or ""))
                return gen_cover

            enriched = ir.verify_and_enrich_items(
                [
                    {
                        "title": "Text Banner Article",
                        "source": "Example",
                        "url": "https://example.org/post-with-text-banner",
                        "hook": "Text-heavy OG card should be rejected before caching",
                        "reason": "Verify OCR filter triggers generated editorial cover",
                        "topic_slug": "ocr-filter-test",
                    }
                ],
                img_dir,
                day="2026-12-04",
                page_fetcher=fake_fetch,
                image_downloader=lambda _u: text_banner,
                cover_generator=fake_gen,
                title_card_detector=lambda _b: True,
            )
            self.assertEqual(len(enriched), 1)
            self.assertEqual(generated_for, ["Text Banner Article"])
            saved_fn = enriched[0]["image_file"]
            self.assertIsNotNone(saved_fn)
            self.assertFalse(enriched[0]["image_is_title_card"])
            # Rejected banner was never persisted; only the generated cover + .tc=0 sidecar exist.
            saved_jpegs = sorted(p.name for p in img_dir.glob("*.jpg"))
            self.assertEqual(saved_jpegs, [saved_fn])
            self.assertEqual((img_dir / f"{saved_fn}.tc").read_text().strip(), "0")
            self.assertFalse(ir.item_needs_cover_backfill(enriched[0], img_dir, allow_ocr=False))

    def test_backfill_replaces_legacy_title_card_image_without_event_loop_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = ir.InterestReadingStore(base)
            bad_bytes = _make_jpeg_bytes(1200, 628, color=(12, 60, 140))
            good_bytes = _make_jpeg_bytes(1200, 630, color=(40, 120, 80))
            gen_bytes = _make_jpeg_bytes(1536, 1024, color=(215, 200, 180))

            store.images_dir.mkdir(parents=True, exist_ok=True)
            bad_fn = "aaaaaaaaaaaaaaaaaaaaaaaa.jpg"
            good_fn = "bbbbbbbbbbbbbbbbbbbbbbbb.jpg"
            (store.images_dir / bad_fn).write_bytes(bad_bytes)
            (store.images_dir / good_fn).write_bytes(good_bytes)
            (store.images_dir / f"{good_fn}.tc").write_text("0", encoding="utf-8")

            store.save_edition(
                "2026-12-04",
                [
                    {
                        "id": "ir_bad_tc",
                        "day": "2026-12-04",
                        "title": "Legacy PMC Banner",
                        "source": "BMJ",
                        "url": "https://example.org/bmj",
                        "hook": "Legacy text banner needs backfill",
                        "reason": "Should be replaced",
                        "image_file": bad_fn,
                        "image_is_title_card": False,
                    },
                    {
                        "id": "ir_good_photo",
                        "day": "2026-12-04",
                        "title": "Real Photo",
                        "source": "Yamaha",
                        "url": "https://example.org/yamaha",
                        "hook": "Real photo stays untouched",
                        "reason": "Keep real photo",
                        "image_file": good_fn,
                        "image_is_title_card": False,
                    },
                ],
                status="ready",
            )

            # Fast event-loop check (allow_ocr=False) flags the unchecked legacy image without running OCR.
            loaded_before = store.load_edition(day="2026-12-04")
            by_id_before = {it["id"]: it for it in loaded_before["items"]}
            self.assertTrue(ir.item_needs_cover_backfill(by_id_before["ir_bad_tc"], store.images_dir, allow_ocr=False))
            self.assertFalse(ir.item_needs_cover_backfill(by_id_before["ir_good_photo"], store.images_dir, allow_ocr=False))

            called_ids: list[str] = []

            def fake_gen(item: dict) -> bytes | None:
                called_ids.append(str(item.get("id") or ""))
                return gen_bytes

            filled = ir.backfill_missing_reading_covers(
                base,
                day="2026-12-04",
                cover_generator=fake_gen,
                title_card_detector=lambda raw: raw == bad_bytes,
            )
            self.assertEqual(filled, 1)
            self.assertEqual(called_ids, ["ir_bad_tc"])

            loaded_after = store.load_edition(day="2026-12-04")
            by_id_after = {it["id"]: it for it in loaded_after["items"]}
            self.assertNotEqual(by_id_after["ir_bad_tc"]["image_file"], bad_fn)
            self.assertEqual(by_id_after["ir_good_photo"]["image_file"], good_fn)
            self.assertFalse(ir.item_needs_cover_backfill(by_id_after["ir_bad_tc"], store.images_dir, allow_ocr=False))
            self.assertFalse(ir.item_needs_cover_backfill(by_id_after["ir_good_photo"], store.images_dir, allow_ocr=False))

    def test_backfill_cas_prevents_stale_edition_clobber_and_aborts_remaining_items(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = ir.InterestReadingStore(base)
            day = "2026-12-17"
            fixed_now = 1797240000.0
            gen_bytes = _make_jpeg_bytes(1536, 1024, color=(205, 185, 165))

            v1_items = [
                {
                    "id": f"id_v1_{suffix}",
                    "day": day,
                    "title": f"V1 Article {suffix}",
                    "source": "Example",
                    "url": f"https://example.org/v1-{suffix}",
                    "hook": f"V1 hook {suffix}",
                    "reason": "Stale V1 item",
                    "image_file": None,
                    "image_is_title_card": False,
                }
                for suffix in ("a", "b", "c")
            ]
            ed_v1 = store.save_edition(day, v1_items, status="ready", now=fixed_now)
            self.assertEqual(ed_v1["generated_at"], fixed_now)

            # Atomic loader returns status, raw_items, and exact persisted generated_at; legacy loader stays intact.
            st_atom, raw_atom, gen_atom = store.load_raw_edition_items_with_generated_at(day)
            self.assertEqual(st_atom, "ready")
            self.assertEqual([it["id"] for it in raw_atom], ["id_v1_a", "id_v1_b", "id_v1_c"])
            self.assertEqual(gen_atom, fixed_now)
            st_legacy, raw_legacy = store.load_raw_edition_items(day)
            self.assertEqual((st_legacy, [it["id"] for it in raw_legacy]), ("ready", ["id_v1_a", "id_v1_b", "id_v1_c"]))

            v1_started = threading.Event()
            release_v1 = threading.Event()
            called_ids: list[str] = []
            called_lock = threading.Lock()
            on_saved_calls: list[int] = []
            result_box: list[int] = []

            def _blocking_v1_gen(item: dict) -> bytes | None:
                item_id = str(item.get("id") or "")
                with called_lock:
                    called_ids.append(item_id)
                v1_started.set()
                release_v1.wait(timeout=5.0)
                return gen_bytes

            worker = threading.Thread(
                target=lambda: result_box.append(
                    ir.backfill_missing_reading_covers(
                        base,
                        day=day,
                        cover_generator=_blocking_v1_gen,
                        on_cover_saved=on_saved_calls.append,
                    )
                ),
                daemon=True,
            )
            worker.start()
            self.assertTrue(v1_started.wait(timeout=5.0))

            # Replace V1 with V2 using the EXACT same timestamp: save_edition must strictly bump generated_at!
            v2_items = [
                {
                    "id": "id_v2",
                    "day": day,
                    "title": "V2 Fresh Article",
                    "source": "Example",
                    "url": "https://example.org/v2",
                    "hook": "Fresh replacement",
                    "reason": "Must survive stale V1 backfill",
                    "image_file": None,
                    "image_is_title_card": False,
                }
            ]
            ed_v2 = store.save_edition(day, v2_items, status="ready", now=fixed_now)
            self.assertGreater(ed_v2["generated_at"], ed_v1["generated_at"])
            # Direct CAS call with stale V1 timestamp modifies 0 rows and returns False.
            self.assertFalse(
                store.update_edition_items(day, v1_items, expected_generated_at=ed_v1["generated_at"])
            )

            release_v1.set()
            worker.join(timeout=5.0)
            self.assertFalse(worker.is_alive())

            # Stale backfill must NOT overwrite V2, must NOT fire on_cover_saved, must report 0 filled,
            # and must abort early without starting the queued 3rd item (id_v1_c).
            self.assertEqual(result_box, [0])
            self.assertEqual(on_saved_calls, [])
            self.assertNotIn("id_v1_c", called_ids)
            loaded = store.load_edition(day=day, fallback_recent_days=0)
            self.assertEqual([it["id"] for it in loaded["items"]], ["id_v2"])
            self.assertIsNone(loaded["items"][0]["image_file"])

            # CAS with V2's current generated_at succeeds cleanly.
            v2_cover_name = "cccccccccccccccccccccccc.jpg"
            store.images_dir.mkdir(parents=True, exist_ok=True)
            (store.images_dir / v2_cover_name).write_bytes(gen_bytes)
            v2_with_cover = [dict(v2_items[0], image_file=v2_cover_name)]
            self.assertTrue(
                store.update_edition_items(day, v2_with_cover, expected_generated_at=ed_v2["generated_at"])
            )
            loaded_after_v2 = store.load_edition(day=day, fallback_recent_days=0)
            self.assertEqual([it["id"] for it in loaded_after_v2["items"]], ["id_v2"])
            self.assertEqual(loaded_after_v2["items"][0]["image_file"], v2_cover_name)

    def test_generate_interest_reading_raises_on_total_search_failure_without_locking_empty_or_clobbering_ready(self) -> None:
        from unittest.mock import patch
        import conversation_store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mem_dir = base / "memories"
            mem_dir.mkdir(parents=True, exist_ok=True)
            (mem_dir / "USER.md").write_text("# User\n\nBuilding local AI agents and climbing.\n", encoding="utf-8")
            (base / "runtime").mkdir(parents=True, exist_ok=True)
            conversation_store.ProductStore(base / "runtime/conversation.sqlite", {"assistant_id": "test"}).db.close()
            store = ir.InterestReadingStore(base)
            day = "2026-12-17"

            def _fake_curator_all_search_fail(
                data_dir, system_prompt, user_prompt, *, search_fn, extract_fn, discovered_urls, max_rounds=6, stop=None
            ):
                r1 = search_fn("local ai agents", 6)
                r2 = search_fn("bouldering technique", 6)
                self.assertFalse(r1.get("success"))
                self.assertFalse(r2.get("success"))
                return json.dumps({"related_reading": [], "notes": "all web searches failed"})

            # 1. Fresh day with total web-search failure: must raise InterestReadingSearchError and NOT lock day as empty.
            with patch.object(ir, "_run_llm_curator_loop", side_effect=_fake_curator_all_search_fail):
                with self.assertRaises(ir.InterestReadingSearchError) as ctx:
                    ir.generate_interest_reading(
                        base,
                        day=day,
                        fill_covers=False,
                        search_fn=lambda q, lim: {"success": False, "error": "ModuleNotFoundError: No module named 'plugins.web'"},
                        extract_fn=lambda urls, clim: {"results": []},
                    )
            self.assertIn("plugins.web", str(ctx.exception))
            self.assertFalse(store.has_edition_for_day(day))

            # 2. Existing 'ready' edition must be preserved untouched if a manual refresh hits total search failure.
            existing = store.save_edition(
                day,
                [
                    {
                        "id": "ir_existing_1",
                        "day": day,
                        "title": "Existing Verified Article",
                        "source": "Example",
                        "url": "https://example.org/existing-1",
                        "hook": "Keep me on transient search outage",
                        "reason": "Must not be clobbered",
                    }
                ],
                status="ready",
            )
            self.assertEqual(existing["status"], "ready")
            with patch.object(ir, "_run_llm_curator_loop", side_effect=_fake_curator_all_search_fail):
                with self.assertRaises(ir.InterestReadingSearchError):
                    ir.generate_interest_reading(
                        base,
                        day=day,
                        fill_covers=False,
                        search_fn=lambda q, lim: {"success": False, "error": "upstream search 503"},
                        extract_fn=lambda urls, clim: {"results": []},
                    )
            after = store.load_edition(day=day, fallback_recent_days=0)
            self.assertEqual(after["status"], "ready")
            self.assertEqual([it["id"] for it in after["items"]], ["ir_existing_1"])

            # 3. Genuine empty curation (at least one search returned candidates, curator picked 0) still saves status='empty'.
            day_empty = "2026-12-18"

            def _fake_curator_search_ok_zero_picked(
                data_dir, system_prompt, user_prompt, *, search_fn, extract_fn, discovered_urls, max_rounds=6, stop=None
            ):
                r = search_fn("local ai agents", 6)
                self.assertTrue(r.get("success"))
                return json.dumps({"related_reading": [], "notes": "no high-signal match today"})

            with patch.object(ir, "_run_llm_curator_loop", side_effect=_fake_curator_search_ok_zero_picked):
                ed_empty = ir.generate_interest_reading(
                    base,
                    day=day_empty,
                    fill_covers=False,
                    search_fn=lambda q, lim: {
                        "success": True,
                        "data": {"web": [{"title": "Candidate", "url": "https://example.org/cand", "description": "d"}]},
                    },
                    extract_fn=lambda urls, clim: {"results": []},
                )
            self.assertEqual(ed_empty["status"], "empty")
            self.assertTrue(store.has_edition_for_day(day_empty))

    def test_host_web_search_logs_and_surfaces_primary_error_when_fallback_fails(self) -> None:
        from unittest.mock import patch
        import momo_cli
        import web_search

        web_search.clear_search_cache()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with patch.object(
                web_search,
                "_default_http_request",
                side_effect=web_search.WebSearchError("upstream 503"),
            ), self.assertLogs("momo.web_search", level="WARNING") as captured:
                res = momo_cli.run_host_web_search(base, "test query", limit=4)

        self.assertFalse(res.get("success"))
        self.assertIn("upstream 503", str(res.get("error") or ""))
        self.assertTrue(any("exhausted all providers" in line for line in captured.output))

    def test_generate_today_todos_skips_llm_when_evidence_fingerprint_unchanged(self) -> None:
        from conversation_store import ProductStore
        import momo_agent

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "Agent"
            conn = momo_agent.initialize(base, 19899)
            day = "2026-12-19"
            journal = base / "memories/journal/2026-12-19.md"
            journal.parent.mkdir(parents=True, exist_ok=True)
            journal.write_text("# 2026-12-19\n上午对齐了测试计划，明天交稿。\n", encoding="utf-8")
            conv = ProductStore(base / "runtime/conversation.sqlite", conn)
            db = conv.db
            calls: list[str] = []

            def fake_llm(prompt: str) -> str:
                calls.append(prompt)
                return json.dumps({
                    "work": [{"title": "提交测试计划稿件", "detail": "明天交稿", "due": "明天", "source": "今日日志"}],
                    "life": [],
                    "completion_hints": [],
                }, ensure_ascii=False)

            t0 = 1_797_650_000.0
            first = ir.generate_today_todos(base, day=day, chat_db=db, now=t0, llm_fn=fake_llm, force=False)
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(first), 1)

            # Same evidence + force=False skips LLM call completely.
            second = ir.generate_today_todos(base, day=day, chat_db=db, now=t0 + 600, llm_fn=fake_llm, force=False)
            self.assertEqual(len(calls), 1)
            self.assertEqual([it["title"] for it in second], ["提交测试计划稿件"])

            # Explicit force=True re-runs LLM even with identical evidence.
            ir.generate_today_todos(base, day=day, chat_db=db, now=t0 + 900, llm_fn=fake_llm, force=True)
            self.assertEqual(len(calls), 2)

            # Updated evidence + force=False re-runs LLM.
            journal.write_text("# 2026-12-19\n上午对齐了测试计划，下午新增预约牙医。\n", encoding="utf-8")
            ir.generate_today_todos(base, day=day, chat_db=db, now=t0 + 1200, llm_fn=fake_llm, force=False)
            self.assertEqual(len(calls), 3)

            # Volatile wall-clock / countdown / pending_hours / telemetry fields must NOT bust evidence_sha256.
            pack_a = {
                "situation_and_schedule": {
                    "clock": {"timestamp": 1797650000, "time": "10:00"},
                    "concise_summary": "10:00 距离开会还有 45 分钟",
                    "upcoming_events": [{"title": "需求评审", "starts_in_minutes": 45}],
                    "due_reminders": [{"title": "寄合同", "due_in_hours": 3.5}],
                    "device_status": {"mac_battery": 90},
                    "age_seconds": 12,
                },
                "recent_connector_updates": [{"title": "客户私聊", "awaiting_reply": True, "pending_hours": 1.2}],
            }
            pack_b = {
                "situation_and_schedule": {
                    "clock": {"timestamp": 1797653600, "time": "11:00"},
                    "concise_summary": "11:00 距离开会还有 15 分钟",
                    "upcoming_events": [{"title": "需求评审", "starts_in_minutes": 15}],
                    "due_reminders": [{"title": "寄合同", "due_in_hours": 2.5}],
                    "device_status": {"mac_battery": 82},
                    "age_seconds": 72,
                },
                "recent_connector_updates": [{"title": "客户私聊", "awaiting_reply": True, "pending_hours": 2.2}],
            }
            sha_a = ir._compute_today_todos_evidence_sha256(
                day, pack_a, dismissed_or_done=[], active_carried_todos=[], prior_auto_candidates=[], feedback_block=""
            )
            sha_b = ir._compute_today_todos_evidence_sha256(
                day, pack_b, dismissed_or_done=[], active_carried_todos=[], prior_auto_candidates=[], feedback_block=""
            )
            self.assertEqual(sha_a, sha_b)
            pack_c = {**pack_b, "recent_connector_updates": [{"title": "新飞书需求", "awaiting_reply": True, "pending_hours": 0.1}]}
            sha_c = ir._compute_today_todos_evidence_sha256(
                day, pack_c, dismissed_or_done=[], active_carried_todos=[], prior_auto_candidates=[], feedback_block=""
            )
            self.assertNotEqual(sha_a, sha_c)
            db.close()


if __name__ == "__main__":
    unittest.main()
