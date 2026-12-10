"""Tests for MoMo Weekly Wrapped extraction, hydration, anti-repetition ledger, schedule, and gateway delivery."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
for extra in (
    ROOT / "Apps/MacApp/Runtime",
    ROOT / "Apps/MacApp/Context",
    ROOT / "Apps/MacApp/Access",
    ROOT / "Vendor/HermesAgent",
):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from aiohttp.test_utils import TestClient, TestServer
from context_store import ContextStore, digest
from conversation_store import ProductStore
import momo_agent
from superagent_gateway import SuperAgentGateway
import weekly_wrapped


def _fake_story_llm_output(week_label: str = "12.03 – 12.09", include_sticker: bool = True) -> str:
    sticker_img = '<img src="{{STICKER:stk_1}}" alt="sticker" />' if include_sticker else ""
    return f"""===CHAT_INTRO===
这周你勾掉了 5 件事，周末还去爬了岩壁，我把这一周折好了。
===LEDGER_JSON===
{{
  "week_label": "{week_label}",
  "narrative_lens": "专注取舍与周末基本功的一周",
  "slide_count": 5,
  "middle_layouts_used": ["L1_stat", "L4_three_beats", "L5_sticker"],
  "featured_dimensions": ["todos_subtraction", "weekend_climbing_sticker", "momo_chats"],
  "palette_sequence": ["#171717", "#F5E5A4", "#C2D4CE", "#D97757", "#171717"],
  "persona_title": "清醒的基本功派",
  "share_card_metrics": ["5 项做到", "2 项划掉", "3 张贴纸", "6 次对话"]
}}
===HTML===
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>MoMo 周记 · {week_label}</title>
<style>body {{ background: #111110; color: #F4F4F4; }}</style>
</head>
<body>
<main class="frame">
  <section class="slide bg-dark active"><h1>少做一点</h1><div id="m1"></div></section>
  <section class="slide bg-butter"><h2>5 项做到</h2></section>
  <section class="slide bg-sage"><h2>周末基本功</h2>{sticker_img}</section>
  <section class="slide bg-terra"><h2>与 MoMo 对话</h2></section>
  <section class="slide bg-dark"><div class="share-card"><h2>清醒的基本功派</h2></div></section>
</main>
<script>
const EAR_L = "{{{{MOMO_EAR_L}}}}";
const EAR_R = "{{{{MOMO_EAR_R}}}}";
const HEAD = "{{{{MOMO_HEAD}}}}";
document.getElementById("m1").innerHTML = `<svg viewBox="-145 -150 290 275"><path d="${{EAR_L}}"/><path d="${{EAR_R}}"/><path d="${{HEAD}}"/></svg>`;
</script>
</body>
</html>
"""


class WeeklyWrappedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "Agent"
        self.conn = momo_agent.initialize(self.data, 19868)
        self.tz = dt.timezone(dt.timedelta(hours=8))

    def _seed_week_data(self) -> None:
        # 1. Context source (transcript spans + audio_chunks)
        store = ContextStore(self.data / "context")
        try:
            dev = str(uuid.uuid4())
            lib = str(uuid.uuid4())
            sess = str(uuid.uuid4())
            t0 = dt.datetime(2026, 12, 6, 18, 30, 0, tzinfo=self.tz).timestamp()
            spans = [
                {"id": str(uuid.uuid4()), "text": "[我] 周末在岩壁前琢磨换脚动作，觉得基本功特别重要。", "recorded_at": t0, "end_at": t0 + 4.5},
                {"id": str(uuid.uuid4()), "text": "[haoyu] 对，先把稳定性收口再考虑新功能。", "recorded_at": t0 + 10, "end_at": t0 + 15.0},
            ]
            joined = "\n".join(s["text"] for s in spans)
            store.sync_source({
                "library_id": lib,
                "session_id": sess,
                "device_id": dev,
                "generation": 1,
                "version": 1,
                "deleted": False,
                "recorded_at": t0,
                "updated": t0 + 20,
                "title": "周末攀岩讨论",
                "spans": spans,
                "text_sha256": digest(joined),
            })
            store.db.execute(
                """INSERT INTO audio_chunks
                   (chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                    recorded_at, duration_sec, sha256, byte_size, relative_path,
                    vad_status, speech_seconds, created_at, updated_at, acoustic_tags)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("chk-1", lib, sess, f"recording:{lib}:{sess}", dev, 1, t0, 5400.0, "deadbeef", 1024, "", "ready", 1200.0, t0, t0, None),
            )
            store.db.commit()
        finally:
            store.close()

        # 2. Life illustration sticker (real tiny transparent PNG)
        li_dir = self.data / "life-illustrations"
        assets_dir = li_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        sha = "abc123sticker"
        img = Image.new("RGBA", (64, 64), (244, 244, 244, 255))
        img.save(assets_dir / f"{sha}.png", format="PNG")
        li_db = sqlite3.connect(li_dir / "state.sqlite")
        try:
            li_db.execute(
                """CREATE TABLE slots (
                    logical_day TEXT, window_start REAL, place TEXT, summary TEXT,
                    state TEXT, thumbnail_sha256 TEXT, asset_sha256 TEXT
                )"""
            )
            li_db.execute(
                "INSERT INTO slots VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("2026-12-06", 1.0, "徐汇区 · 漕河泾", "攀岩练习时琢磨换脚与重心移动。", "ready", sha, sha),
            )
            li_db.commit()
        finally:
            li_db.close()

        # 3. Journal markdown
        j_dir = self.data / "memories" / "journal" / "2026-12"
        j_dir.mkdir(parents=True, exist_ok=True)
        (j_dir / "2026-12-06.md").write_text("# 2026-12-06 · 周末攀岩与减法思考\n\n练习攀岩和吉他拨弦。\n", encoding="utf-8")

        # 4. Todos & reading
        ir_path = self.data / "runtime" / "interest_reading.sqlite"
        ir_db = sqlite3.connect(ir_path)
        try:
            ir_db.execute(
                """CREATE TABLE today_todos (
                    day TEXT, category TEXT, title TEXT, completed INTEGER, dismissed INTEGER, carried_from_day TEXT
                )"""
            )
            for idx in range(5):
                ir_db.execute("INSERT INTO today_todos VALUES (?, 'work', ?, 1, 0, '')", ("2026-12-05", f"完成任务 {idx+1}"))
            for idx in range(2):
                ir_db.execute("INSERT INTO today_todos VALUES (?, 'work', ?, 0, 1, '')", ("2026-12-05", f"划掉任务 {idx+1}"))
            ir_db.execute("CREATE TABLE reading_history (day TEXT, topic_slug TEXT, title TEXT)")
            ir_db.execute("INSERT INTO reading_history VALUES ('2026-12-07', 'guitar-picking', 'Escape Motion Concepts')")
            ir_db.commit()
        finally:
            ir_db.close()

    def test_momo_svg_paths_bundled(self) -> None:
        paths = weekly_wrapped.load_momo_svg_paths()
        self.assertIn("EAR_L", paths)
        self.assertIn("EAR_R", paths)
        self.assertIn("HEAD", paths)
        self.assertTrue(paths["HEAD"].startswith("M"))

    def test_schedule_window_logic(self) -> None:
        # Sunday 20:29 -> not yet due (default Sunday 20:30)
        sun_early = dt.datetime(2026, 12, 6, 20, 29, tzinfo=self.tz)
        self.assertIsNone(weekly_wrapped.due_weekly_window(self.data, sun_early))

        # Sunday 20:30 -> due for Mon 11-30 .. Sun 12-06 (2026-W49)
        sun_due = dt.datetime(2026, 12, 6, 20, 30, tzinfo=self.tz)
        due = weekly_wrapped.due_weekly_window(self.data, sun_due)
        self.assertEqual(due, ("2026-W49", "2026-11-30", "2026-12-06"))

        # Monday 10:00 -> still within 48h catch-up for same ISO week
        mon_catchup = dt.datetime(2026, 12, 7, 10, 0, tzinfo=self.tz)
        self.assertEqual(weekly_wrapped.due_weekly_window(self.data, mon_catchup), ("2026-W49", "2026-11-30", "2026-12-06"))

        # Wednesday -> outside 48h catch-up -> None
        wed_late = dt.datetime(2026, 12, 9, 10, 0, tzinfo=self.tz)
        self.assertIsNone(weekly_wrapped.due_weekly_window(self.data, wed_late))

        # Config update: Monday 09:00 wraps just-ended Mon..Sun; disabled returns None
        weekly_wrapped.write_weekly_config(self.data, {"weekday": 0, "hour": 9, "minute": 0, "enabled": True})
        mon_morning = dt.datetime(2026, 12, 7, 9, 5, tzinfo=self.tz)
        self.assertEqual(weekly_wrapped.due_weekly_window(self.data, mon_morning), ("2026-W49", "2026-11-30", "2026-12-06"))

        weekly_wrapped.write_weekly_config(self.data, {"enabled": False})
        self.assertIsNone(weekly_wrapped.due_weekly_window(self.data, mon_morning))

    def test_extract_empty_install_graceful(self) -> None:
        facts, clip_map, sticker_map = weekly_wrapped.extract_weekly_facts(
            self.data, "2026-12-03", "2026-12-09", local_tz=self.tz
        )
        self.assertFalse(weekly_wrapped.has_sufficient_evidence(facts))
        self.assertEqual(clip_map, {})
        self.assertEqual(sticker_map, {})

    def test_extract_hydrate_and_anti_repetition_ledger(self) -> None:
        self._seed_week_data()
        facts, clip_map, sticker_map = weekly_wrapped.extract_weekly_facts(
            self.data, "2026-12-03", "2026-12-09", local_tz=self.tz
        )
        self.assertTrue(weekly_wrapped.has_sufficient_evidence(facts))
        self.assertEqual(facts["todos"]["completed_count"], 5)
        self.assertEqual(facts["todos"]["dismissed_count"], 2)
        self.assertEqual(len(facts["candidate_stickers"]), 1)
        self.assertIn("stk_1", sticker_map)

        raw = _fake_story_llm_output()
        intro, ledger, raw_html = weekly_wrapped.parse_weekly_llm_output(raw)
        self.assertIn("勾掉了 5 件事", intro)
        self.assertEqual(ledger["persona_title"], "清醒的基本功派")

        final_html, checks = weekly_wrapped.hydrate_and_validate_html(raw_html, clip_map, sticker_map)
        self.assertTrue(checks["valid"], checks)
        self.assertTrue(checks["has_story_meta"])
        self.assertTrue(checks["no_external_urls"])
        self.assertTrue(checks["no_unresolved_placeholders"])
        self.assertEqual(len(checks["hydrated_stickers"]), 1)
        self.assertIn("data:image/", final_html)
        self.assertNotIn("{{MOMO_HEAD}}", final_html)

        # Reject external CDN URLs
        bad_html = raw_html.replace("</head>", '<script src="https://cdn.example.com/x.js"></script></head>')
        _, bad_checks = weekly_wrapped.hydrate_and_validate_html(bad_html, clip_map, sticker_map)
        self.assertFalse(bad_checks["valid"])
        self.assertFalse(bad_checks["no_external_urls"])

        # Archive W1 and verify W2 prompt includes W1's anti-repetition ledger
        weekly_wrapped.archive_edition(
            self.data,
            edition_id="2026-W50",
            window=facts["window"],
            chat_intro=intro,
            ledger=ledger,
            html=final_html,
            message_id="msg-1",
            checks=checks,
        )
        recent = weekly_wrapped.load_recent_ledgers(self.data, limit=3, exclude_edition_id="2026-W51")
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["persona_title"], "清醒的基本功派")
        prompt_w2 = weekly_wrapped.build_weekly_wrapped_prompt(facts, recent)
        self.assertIn("强制换剧本约束", prompt_w2)
        self.assertIn("清醒的基本功派", prompt_w2)

    async def test_gateway_delivery_and_idempotency(self) -> None:
        self._seed_week_data()
        gw = SuperAgentGateway(
            self.data,
            self.conn,
            python_executable=sys.executable,
            base_env=dict(os.environ),
            manage_dsh=False,
        )
        try:
            with patch.object(gw, "_call_configured_llm_oneshot", return_value=_fake_story_llm_output()):
                res1 = await gw._deliver_weekly_wrapped(
                    start_day="2026-12-03",
                    end_day="2026-12-09",
                    edition_id="2026-W50",
                    force=False,
                    deliver=True,
                )
                self.assertIsNotNone(res1)
                self.assertTrue(res1["ok"])
                self.assertTrue(Path(res1["html_path"]).is_file())
                self.assertIsNotNone(res1["message_id"])

                # Verify conversation message has the text/html story attachment
                row = gw.store.db.execute("SELECT * FROM messages WHERE id=?", (res1["message_id"],)).fetchone()
                msg = ProductStore._format_message(row)
                self.assertEqual(msg["role"], "assistant")
                self.assertEqual(len(msg["attachments"]), 1)
                att = msg["attachments"][0]
                self.assertEqual(att["media_type"], "text/html")
                self.assertIn('content="story"', att["text"])
                self.assertIn("MoMo-周记-", att["name"])

                # Second non-forced run for same edition is strictly idempotent (no duplicate message)
                res2 = await gw._deliver_weekly_wrapped(
                    start_day="2026-12-03",
                    end_day="2026-12-09",
                    edition_id="2026-W50",
                    force=False,
                    deliver=True,
                )
                self.assertIsNone(res2)

            # Verify HTTP endpoints (list & config)
            app = gw.create_app()
            app.on_startup.clear()
            app.on_cleanup.clear()
            async with TestClient(TestServer(app)) as client:
                headers = {"Authorization": f"Bearer {gw.api_key}"}
                r_list = await client.get("/momo/v1/weekly-wrapped/editions", headers=headers)
                self.assertEqual(r_list.status, 200)
                body = await r_list.json()
                self.assertEqual(len(body["editions"]), 1)
                self.assertEqual(body["editions"][0]["edition_id"], "2026-W50")

                r_cfg = await client.post(
                    "/momo/v1/weekly-wrapped/config",
                    headers=headers,
                    json={"weekday": 0, "hour": 8, "minute": 30},
                )
                self.assertEqual(r_cfg.status, 200)
                cfg_body = await r_cfg.json()
                self.assertEqual(cfg_body["config"]["weekday"], 0)
                self.assertEqual(cfg_body["config"]["hour"], 8)
        finally:
            gw.store.db.close()
            gw.bridge.db.close()


if __name__ == "__main__":
    unittest.main()
