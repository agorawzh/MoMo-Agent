"""End-to-end regression tests for AudioSet AST / Apple SoundAnalysis acoustic Life Context."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for rel in ("Apps/MacApp/Context", "Apps/MacApp/Runtime"):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

from context_store import ContextStore
import daily_review
import life_context
import life_illustrations
import audio_pipeline as pipeline_mod
from audio_pipeline import (
    AudioPipeline,
    aggregate_acoustic_tags,
    format_acoustic_cue,
    init_audio_pipeline_schema,
)
import morning_briefing
from situational_context import read_situational_context
import transcript_ingestion


def _make_acoustic(
    *,
    engine: str = "ast_audioset_coreml",
    duration_sec: float = 60.0,
    total_windows: int = 11,
    speech_ratio: float = 0.0,
    music_ratio: float = 0.0,
    bgm_dominant: bool = False,
    media_likely: bool = False,
    tags: list[dict] | None = None,
    scene_hints: list[str] | None = None,
) -> dict:
    return {
        "engine": engine,
        "duration_sec": duration_sec,
        "total_windows": total_windows,
        "elapsed_ms": 140.0,
        "speech_ratio": speech_ratio,
        "music_ratio": music_ratio,
        "bgm_dominant": bgm_dominant,
        "media_likely": media_likely,
        "tags": tags or [],
        "scene_hints": scene_hints or [],
    }


class _FakeSpeechBridge:
    def __init__(self, vad_by_name: dict[str, dict], segments: list[dict] | None = None):
        self.vad_by_name = vad_by_name
        self.segments = segments or []
        self.vad_calls: list[dict] = []

    def vad(self, audio_path: str, threshold: float = 0.45, *, analyze_acoustic: bool = True, acoustic_engine: str | None = None) -> dict:
        self.vad_calls.append({"path": audio_path, "threshold": threshold, "analyze_acoustic": analyze_acoustic})
        for key, resp in self.vad_by_name.items():
            if key in audio_path:
                return dict(resp)
        return {"has_speech": False, "speech_seconds": 0.0, "duration_sec": 60.0, "intervals": []}

    def transcribe_window(self, audio_paths: list[str], **_kwargs) -> dict:
        return {
            "segments": list(self.segments),
            "speaker_embeddings": [],
            "raw_text": " ".join(s.get("text", "") for s in self.segments),
            "duration_sec": 60.0 * len(audio_paths),
        }


class AcousticContextIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.ctx_dir = self.data / "context"
        self.store = ContextStore(self.ctx_dir)
        self.pipeline = AudioPipeline(self.store, data_dir=self.data)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_legacy_schema_migration_adds_acoustic_tags_idempotently(self):
        legacy_db = sqlite3.connect(":memory:")
        legacy_db.row_factory = sqlite3.Row
        legacy_db.executescript(
            """
            CREATE TABLE audio_chunks (
                chunk_id TEXT PRIMARY KEY,
                library_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                source_id TEXT NOT NULL,
                device_id TEXT NOT NULL,
                chunk_seq INTEGER NOT NULL,
                recorded_at REAL NOT NULL,
                duration_sec REAL NOT NULL,
                timezone_offset INTEGER,
                source_kind TEXT NOT NULL DEFAULT 'watch',
                codec TEXT NOT NULL DEFAULT 'aac',
                sample_rate INTEGER NOT NULL DEFAULT 16000,
                sha256 TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                relative_path TEXT NOT NULL,
                vad_status TEXT NOT NULL DEFAULT 'pending',
                speech_seconds REAL NOT NULL DEFAULT 0.0,
                vad_intervals TEXT NOT NULL DEFAULT '[]',
                transcription_status TEXT NOT NULL DEFAULT 'pending',
                window_id TEXT,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE transcription_windows (
                window_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                library_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                chunk_ids TEXT NOT NULL,
                start_at REAL NOT NULL,
                end_at REAL NOT NULL,
                timezone_offset INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                raw_text TEXT,
                duration_sec REAL DEFAULT 0.0,
                elapsed_sec REAL DEFAULT 0.0,
                error TEXT,
                created_at REAL NOT NULL,
                finished_at REAL
            );
            """
        )
        init_audio_pipeline_schema(legacy_db)
        init_audio_pipeline_schema(legacy_db)
        ac_cols = {r[1] for r in legacy_db.execute("PRAGMA table_info(audio_chunks)").fetchall()}
        tw_cols = {r[1] for r in legacy_db.execute("PRAGMA table_info(transcription_windows)").fetchall()}
        self.assertIn("acoustic_tags", ac_cols)
        self.assertIn("acoustic_tags", tw_cols)
        legacy_db.close()

    def test_multi_window_aggregation_and_bgm_gating(self):
        c1 = _make_acoustic(
            total_windows=10,
            speech_ratio=0.1,
            music_ratio=0.8,
            bgm_dominant=True,
            media_likely=True,
            tags=[{"label": "music", "raw_label": "Music", "category": "media_bgm", "window_ratio": 0.8, "consecutive_windows": 6, "hit_windows": 8, "mean_confidence": 0.72, "peak_confidence": 0.88}],
            scene_hints=["背景音乐/外放占比高"],
        )
        c2 = _make_acoustic(
            total_windows=10,
            speech_ratio=0.2,
            music_ratio=0.7,
            bgm_dominant=True,
            media_likely=True,
            tags=[{"label": "music", "raw_label": "Pop music", "category": "media_bgm", "window_ratio": 0.7, "consecutive_windows": 5, "hit_windows": 7, "mean_confidence": 0.68, "peak_confidence": 0.80}],
            scene_hints=["背景音乐/外放占比高"],
        )
        agg = aggregate_acoustic_tags([c1, c2])
        self.assertIsNotNone(agg)
        self.assertTrue(agg["bgm_dominant"])
        self.assertTrue(agg["media_likely"])
        self.assertAlmostEqual(agg["music_ratio"], 0.75, places=3)
        self.assertAlmostEqual(agg["speech_ratio"], 0.15, places=3)
        self.assertIn("背景音乐/外放占比高", agg["scene_hints"])
        self.assertIn("背景音乐/外放占比高", format_acoustic_cue(agg))

        # Real conversation with background music must NOT set bgm_dominant
        conv = _make_acoustic(
            total_windows=10,
            speech_ratio=0.6,
            music_ratio=0.65,
            bgm_dominant=False,
            media_likely=False,
            tags=[{"label": "music", "raw_label": "Music", "category": "media_bgm", "window_ratio": 0.65, "consecutive_windows": 4, "hit_windows": 6, "mean_confidence": 0.5, "peak_confidence": 0.6}],
            scene_hints=["背景音乐"],
        )
        agg_conv = aggregate_acoustic_tags([conv])
        self.assertFalse(agg_conv["bgm_dominant"])

    def test_end_to_end_pipeline_situational_dream_illustrations_and_briefing(self):
        now = time.time()
        lib_id = str(uuid.uuid4())
        sess_id = str(uuid.uuid4())
        source_id = f"{lib_id}/{sess_id}"

        # Chunk 0: SILENT chunk (typing + rain, zero speech!)
        c0_id = f"{sess_id}:000000"
        self.pipeline.ingest_audio_chunk(
            meta={
                "library_id": lib_id,
                "session_id": sess_id,
                "device_id": lib_id,
                "chunk_id": c0_id,
                "chunk_seq": 0,
                "recorded_at": now - 180.0,
                "duration_sec": 60.0,
                "timezone_offset": 28800,
                "codec": "m4a",
            },
            audio_bytes=b"SILENT_TYPING_RAIN_BYTES",
        )
        # Chunk 1: SPEECH chunk (cat meow + real conversation)
        c1_id = f"{sess_id}:000001"
        self.pipeline.ingest_audio_chunk(
            meta={
                "library_id": lib_id,
                "session_id": sess_id,
                "device_id": lib_id,
                "chunk_id": c1_id,
                "chunk_seq": 1,
                "recorded_at": now - 120.0,
                "duration_sec": 60.0,
                "timezone_offset": 28800,
                "codec": "m4a",
            },
            audio_bytes=b"SPEECH_CAT_MEOW_BYTES",
        )

        # Look up actual relative file tokens so fake bridge matches cleanly
        rows = self.store.db.execute("SELECT chunk_id, relative_path FROM audio_chunks ORDER BY chunk_seq").fetchall()
        c0_tok = Path(rows[0]["relative_path"]).name
        c1_tok = Path(rows[1]["relative_path"]).name

        silent_ac = _make_acoustic(
            speech_ratio=0.0,
            music_ratio=0.0,
            tags=[
                {"label": "typing_computer_keyboard", "raw_label": "Typing", "category": "work_typing", "window_ratio": 0.45, "consecutive_windows": 4, "hit_windows": 5, "mean_confidence": 0.42, "peak_confidence": 0.61},
                {"label": "rain", "raw_label": "Rain", "category": "weather_nature", "window_ratio": 0.36, "consecutive_windows": 3, "hit_windows": 4, "mean_confidence": 0.38, "peak_confidence": 0.50},
            ],
            scene_hints=["键盘敲击(办公)", "雨声"],
        )
        speech_ac = _make_acoustic(
            speech_ratio=0.82,
            music_ratio=0.0,
            tags=[
                {"label": "cat_meow", "raw_label": "Meow", "category": "pet", "window_ratio": 0.27, "consecutive_windows": 2, "hit_windows": 3, "mean_confidence": 0.65, "peak_confidence": 0.81},
                {"label": "speech", "raw_label": "Speech", "category": "speech", "window_ratio": 0.82, "consecutive_windows": 9, "hit_windows": 9, "mean_confidence": 0.88, "peak_confidence": 0.94},
            ],
            scene_hints=["猫咪叫声"],
        )

        bridge = _FakeSpeechBridge(
            vad_by_name={
                c0_tok: {"has_speech": False, "speech_seconds": 0.0, "duration_sec": 60.0, "intervals": [], "acoustic": silent_ac},
                c1_tok: {"has_speech": True, "speech_seconds": 28.0, "duration_sec": 60.0, "intervals": [[2.0, 30.0]], "acoustic": speech_ac},
            },
            segments=[
                {"speaker_tag": "S01", "start_sec": 2.0, "end_sec": 18.0, "text": "皮皮别踩键盘啦，外面下雨了我们先把这段代码写完再给你开罐头。"},
            ],
        )

        res = self.pipeline.process_next_batch(bridge, flush_immediately=True)
        self.assertIsNotNone(res)
        self.assertEqual(res["status"], "done")

        # 1. Silent chunk MUST preserve acoustic_tags despite transcription_status='silent'
        chunks_listed = self.pipeline.list_source_audio_chunks(source_id)
        self.assertEqual(len(chunks_listed), 2)
        self.assertEqual(chunks_listed[0]["transcription_status"], "silent")
        self.assertEqual(chunks_listed[0]["acoustic_tags"]["scene_hints"], ["键盘敲击(办公)", "雨声"])
        self.assertEqual(chunks_listed[1]["transcription_status"], "done")
        self.assertEqual(chunks_listed[1]["acoustic_tags"]["scene_hints"], ["猫咪叫声"])

        # 2. transcription_windows + ContextStore.sources.payload + read_source MUST carry acoustic_tags
        tw_row = self.store.db.execute("SELECT acoustic_tags FROM transcription_windows WHERE window_id=?", (res["window_id"],)).fetchone()
        self.assertIsNotNone(tw_row["acoustic_tags"])
        self.assertIn("猫咪叫声", json.loads(tw_row["acoustic_tags"])["scene_hints"])

        read_full = self.store.read_source(source_id)
        self.assertIn("acoustic_tags", read_full)
        self.assertIn("键盘敲击(办公)", read_full["acoustic_tags"]["scene_hints"])
        self.assertIn("猫咪叫声", read_full["acoustic_tags"]["scene_hints"])
        read_compact = self.store.read_source(source_id, compact=True)
        self.assertNotIn("acoustic_tags", read_compact)

        # 3. Situational Context + Life Context digest MUST reflect live ambient acoustics (including silent chunks!)
        sit = read_situational_context(self.store, data_dir=self.data, now=now)
        self.assertIsNotNone(sit["ambient_acoustics"])
        self.assertFalse(sit["ambient_acoustics"]["stale"])
        self.assertEqual(sit["ambient_acoustics"]["silent_chunk_count"], 1)
        self.assertIn("键盘敲击(办公)", sit["ambient_acoustics"]["scene_hints"])
        self.assertIn("声境 ", sit["concise_summary"])

        digest = life_context.ambient_situation_digest(self.data, store=self.store, now=now)
        self.assertIsNotNone(digest)
        self.assertIn("ambient_acoustics", digest)
        self.assertIn("键盘敲击(办公)", digest["ambient_acoustics"]["scene_hints"])

        # 4. Transcript Ingestion batch MUST attach acoustic_tags
        job = self.store.db.execute("SELECT * FROM jobs WHERE source_id=? ORDER BY rowid DESC LIMIT 1", (source_id,)).fetchone()
        self.assertIsNotNone(job)
        batch = next(transcript_ingestion.batches(self.store, job))
        self.assertIn("acoustic_tags", batch)
        self.assertIn("猫咪叫声", batch["acoustic_tags"]["scene_hints"])

        # 5. Daily Dream MUST attach acoustic_timeline_summary (spanning speech + silent chunks!)
        dream_job, created = daily_review.enqueue(self.store, self.data, now, manual=True)
        self.assertTrue(created)
        first_page = self.store.db.execute(
            "SELECT evidence FROM daily_review_pages WHERE review_id=? ORDER BY page ASC LIMIT 1",
            (dream_job["id"],),
        ).fetchone()
        page_doc = json.loads(first_page["evidence"])
        self.assertIn("acoustic_timeline_summary", page_doc)
        self.assertEqual(page_doc["acoustic_timeline_summary"]["silent_chunk_count"], 1)
        self.assertTrue(page_doc["acoustic_timeline_summary"]["timeline"])

        # 6. Life Illustrations evidence_for MUST attach acoustic_tags WITHOUT perturbing semantic_hash
        ev_with, _, sem_with, _ = life_illustrations.evidence_for(self.store, now - 240.0, now)
        self.assertIn("acoustic_tags", ev_with)
        self.assertIn("猫咪叫声", ev_with["acoustic_tags"]["scene_hints"])

        # Clear acoustic_tags from DB & payload and verify semantic_hash stays identical!
        with self.store.write():
            self.store.db.execute("UPDATE audio_chunks SET acoustic_tags=NULL")
        ev_without, _, sem_without, _ = life_illustrations.evidence_for(self.store, now - 240.0, now)
        self.assertEqual(sem_with, sem_without)

        # 7. Morning Briefing recent_recordings_digest MUST include acoustic_cue
        recs = morning_briefing.recent_recordings_digest(self.store, now)
        self.assertEqual(len(recs), 1)
        self.assertIn("acoustic_cue", recs[0])
        self.assertIn("键盘敲击(办公)", recs[0]["acoustic_cue"])

    def test_fail_open_when_vad_omits_acoustic_payload(self):
        now = time.time()
        lib_id = str(uuid.uuid4())
        sess_id = str(uuid.uuid4())
        source_id = f"{lib_id}/{sess_id}"
        self.pipeline.ingest_audio_chunk(
            meta={
                "library_id": lib_id,
                "session_id": sess_id,
                "device_id": lib_id,
                "chunk_id": f"{sess_id}:000000",
                "chunk_seq": 0,
                "recorded_at": now - 60.0,
                "duration_sec": 60.0,
            },
            audio_bytes=b"LEGACY_BRIDGE_AUDIO",
        )
        rows = self.store.db.execute("SELECT relative_path FROM audio_chunks").fetchall()
        tok = Path(rows[0]["relative_path"]).name
        bridge = _FakeSpeechBridge(
            vad_by_name={tok: {"has_speech": True, "speech_seconds": 12.0, "duration_sec": 60.0, "intervals": [[1.0, 13.0]]}},
            segments=[{"speaker_tag": "S01", "start_sec": 1.0, "end_sec": 8.0, "text": "测试兼容没有声学字段的旧桥接返回。"}],
        )
        res = self.pipeline.process_next_batch(bridge, flush_immediately=True)
        self.assertEqual(res["status"], "done")
        read_doc = self.store.read_source(source_id)
        self.assertNotIn("acoustic_tags", read_doc)
        self.assertIn("测试兼容", read_doc["text"])


if __name__ == "__main__":
    unittest.main()
