"""TDD Robustness Tests for Mac-side Audio Chunk Ingestion & Transfer Seams.

Covers:
  - Slice 1: Out-of-order Watch/iPhone chunk arrival with duplicate chunk_seq MUST NOT overwrite
    a different chunk_id, and window assembly + listing MUST order by (recorded_at, chunk_id).
    Also tests automatic schema migration of an existing DB created with UNIQUE(source_id, chunk_seq).
  - Slice 3: Matching retransmission MUST repair a missing or corrupted audio file on disk before
    returning an accepted receipt (never blindly deduplicating when bytes are gone/corrupted).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
import time
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "Apps/MacApp/Context"))

from context_store import ContextStore
from audio_pipeline import AudioPipeline


def _fake_wav(seed: bytes, length: int = 4096) -> bytes:
    return b"RIFF" + (seed * (length // len(seed) + 1))[:length]


class FakeSpeechBridge:
    def __init__(self):
        self.transcribed_paths: list[list[str]] = []

    def vad(self, audio_path: str, threshold: float = 0.45, **_kwargs) -> dict:
        return {"has_speech": True, "speech_seconds": 10.0, "duration_sec": 30.0, "intervals": [[0.0, 10.0]]}

    def transcribe_window(self, audio_paths: list[str], **kwargs) -> dict:
        self.transcribed_paths.append(list(audio_paths))
        return {
            "segments": [
                {"speaker_tag": "S01", "start_sec": 0.5, "end_sec": 5.0, "text": "第一分钟内容"},
                {"speaker_tag": "S01", "start_sec": 31.0, "end_sec": 35.0, "text": "第二分钟内容"},
            ],
            "speaker_embeddings": [],
        }


class MacAudioTransferRobustnessTests(unittest.TestCase):
    def test_playback_clip_keeps_the_selected_sound_and_length(self):
        import array
        import io
        import math
        import wave
        import av
        from audio_playback_clip import playback_clip

        rate = 16000
        with tempfile.TemporaryDirectory() as folder:
            audio = Path(folder) / "two-tones.wav"
            with wave.open(str(audio), "wb") as writer:
                writer.setparams((1, 2, rate, 0, "NONE", ""))
                samples = array.array("h", (round(8000 * math.sin(2 * math.pi * i *
                    (220 if i < rate else 880) / rate)) for i in range(2 * rate)))
                writer.writeframes(samples.tobytes())
            for offset, frequency in [(0, 220), (1_000_000, 880)]:
                payload = playback_clip(audio, offset, offset + 750_000)
                with av.open(io.BytesIO(payload)) as decoded:
                    self.assertEqual(decoded.duration, 750_000)
                    converter = av.AudioResampler(format="s16", layout="mono", rate=rate)
                    samples = array.array("h")
                    for frame in decoded.decode(audio=0):
                        for mono in converter.resample(frame):
                            samples.frombytes(bytes(mono.planes[0])[:mono.samples * 2])
                    middle = samples[rate // 8:rate * 5 // 8]
                    crossings = sum(a < 0 <= b for a, b in zip(middle, middle[1:]))
                    self.assertAlmostEqual(crossings * 2, frequency, delta=4)
            with self.assertRaises(ValueError):
                playback_clip(audio, 0, 9_000_000)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="momo-transfer-tdd-")
        self.data_dir = Path(self.tmp.name) / "agent-data"
        self.ctx_dir = self.data_dir / "context"
        self.ctx_dir.mkdir(parents=True)
        self.store = ContextStore(self.ctx_dir)
        self.pipeline = AudioPipeline(self.store, data_dir=self.data_dir)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_transient_inference_failures_survive_restart_without_blocking_another_recording(self):
        from unittest.mock import patch
        import urllib.error

        def ingest(seed):
            cid = str(uuid.uuid4())
            audio = _fake_wav(seed)
            self.pipeline.ingest_audio_chunk(meta={
                "chunk_id": cid, "library_id": str(uuid.uuid4()), "session_id": str(uuid.uuid4()),
                "device_id": str(uuid.uuid4()), "chunk_seq": 0, "recorded_at": 1000.0,
                "duration_sec": 30.0, "codec": "wav", "sha256": hashlib.sha256(audio).hexdigest(),
            }, audio_bytes=audio)
            return cid

        cid = ingest(b"RETRY")
        bridge = FakeSpeechBridge()
        def retry_at():
            return self.store.db.execute("SELECT retry_at FROM audio_chunks WHERE chunk_id=?", (cid,)).fetchone()[0]

        now = time.time()
        for attempt in range(4):
            with patch("audio_pipeline.time.time", return_value=now), patch.object(
                bridge, "transcribe_window", side_effect=urllib.error.HTTPError("local", 503, "unavailable", {}, None)
            ):
                result = self.pipeline.process_next_batch(bridge, flush_immediately=True)
                self.assertEqual(result["status"], "pending")
                self.assertAlmostEqual(retry_at() - now, 5 * 2**attempt)
                self.assertIsNone(self.pipeline.process_next_batch(bridge, flush_immediately=True))
            if attempt == 0:
                ingest(b"HEALTHY")
                with patch("audio_pipeline.time.time", return_value=now):
                    self.assertEqual(self.pipeline.process_next_batch(bridge, flush_immediately=True)["status"], "done")
                self.store.close()
                self.store = ContextStore(self.ctx_dir)
                self.pipeline = AudioPipeline(self.store, data_dir=self.data_dir)
                self.pipeline.recover_interrupted()
            now = retry_at() + 1
        with patch("audio_pipeline.time.time", return_value=now):
            self.assertEqual(self.pipeline.process_next_batch(bridge, flush_immediately=True)["status"], "done")
        self.assertEqual(retry_at(), 0)

    def test_slice1_out_of_order_chunks_with_same_chunk_seq_never_overwrite_each_other(self):
        """Watch delivers minute 2 before minute 1; even if both arrive with chunk_seq=0,
        Mac MUST preserve both distinct chunk_ids and assemble them chronologically by recorded_at."""
        lib_id = str(uuid.uuid4())
        sess_id = str(uuid.uuid4())
        dev_id = str(uuid.uuid4())
        t0 = 1_750_000_000.0

        minute2_id = str(uuid.uuid4())
        minute2_bytes = _fake_wav(b"MINUTE_TWO_")
        minute1_id = str(uuid.uuid4())
        minute1_bytes = _fake_wav(b"MINUTE_ONE_")

        # Minute 2 arrives FIRST with chunk_seq=0 (simulating partial local view on iPhone)
        r2 = self.pipeline.ingest_audio_chunk(
            meta={
                "chunk_id": minute2_id,
                "library_id": lib_id,
                "session_id": sess_id,
                "device_id": dev_id,
                "chunk_seq": 0,
                "recorded_at": t0 + 30.0,
                "duration_sec": 30.0,
                "codec": "wav",
                "sha256": hashlib.sha256(minute2_bytes).hexdigest(),
            },
            audio_bytes=minute2_bytes,
        )
        self.assertTrue(r2["accepted"])

        # Minute 1 arrives LATER, also claiming chunk_seq=0
        r1 = self.pipeline.ingest_audio_chunk(
            meta={
                "chunk_id": minute1_id,
                "library_id": lib_id,
                "session_id": sess_id,
                "device_id": dev_id,
                "chunk_seq": 0,
                "recorded_at": t0,
                "duration_sec": 30.0,
                "codec": "wav",
                "sha256": hashlib.sha256(minute1_bytes).hexdigest(),
            },
            audio_bytes=minute1_bytes,
        )
        self.assertTrue(r1["accepted"])
        self.assertFalse(r1["deduplicated"])

        source_id = f"{lib_id}/{sess_id}"
        listed = self.pipeline.list_source_audio_chunks(source_id)
        self.assertEqual(
            [c["chunk_id"] for c in listed],
            [minute1_id, minute2_id],
            "Both out-of-order chunks must survive and be listed in chronological recorded_at order",
        )
        self.assertTrue(all(c["exists"] for c in listed))

        # Window transcription MUST feed minute 1 BEFORE minute 2
        bridge = FakeSpeechBridge()
        self.pipeline.process_next_batch(bridge, flush_immediately=True)
        self.assertEqual(len(bridge.transcribed_paths), 1)
        ordered_files = bridge.transcribed_paths[0]
        self.assertEqual(len(ordered_files), 2)
        self.assertEqual(Path(ordered_files[0]).read_bytes(), minute1_bytes)
        self.assertEqual(Path(ordered_files[1]).read_bytes(), minute2_bytes)

    def test_slice1_legacy_db_with_unique_source_seq_migrates_cleanly(self):
        """An existing Mac database created before this fix (with UNIQUE(source_id, chunk_seq))
        must automatically migrate without losing existing chunks so out-of-order arrivals succeed."""
        legacy_dir = Path(self.tmp.name) / "legacy-agent"
        legacy_ctx = legacy_dir / "context"
        legacy_ctx.mkdir(parents=True)
        legacy_store = ContextStore(legacy_ctx)
        # Replace audio_chunks with the legacy schema explicitly WITH UNIQUE(source_id, chunk_seq)
        legacy_store.db.executescript(
            """
            DROP TABLE IF EXISTS audio_chunks;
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
                updated_at REAL NOT NULL,
                UNIQUE(source_id, chunk_seq)
            );
            """
        )
        legacy_store._audio_pipeline_schema_ready = False
        try:
            pipe = AudioPipeline(legacy_store, data_dir=legacy_dir)
            lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
            b1, b2 = _fake_wav(b"LEGACY_B_"), _fake_wav(b"LEGACY_A_")
            c2_id, c1_id = str(uuid.uuid4()), str(uuid.uuid4())
            pipe.ingest_audio_chunk(
                meta={
                    "chunk_id": c2_id, "library_id": lib_id, "session_id": sess_id, "device_id": dev_id,
                    "chunk_seq": 0, "recorded_at": 1_750_000_030.0, "duration_sec": 30.0, "codec": "wav",
                    "sha256": hashlib.sha256(b1).hexdigest(),
                },
                audio_bytes=b1,
            )
            pipe.ingest_audio_chunk(
                meta={
                    "chunk_id": c1_id, "library_id": lib_id, "session_id": sess_id, "device_id": dev_id,
                    "chunk_seq": 0, "recorded_at": 1_750_000_000.0, "duration_sec": 30.0, "codec": "wav",
                    "sha256": hashlib.sha256(b2).hexdigest(),
                },
                audio_bytes=b2,
            )
            listed = pipe.list_source_audio_chunks(f"{lib_id}/{sess_id}")
            self.assertEqual([c["chunk_id"] for c in listed], [c1_id, c2_id])
        finally:
            legacy_store.close()

    def test_slice3_retransmission_repairs_missing_or_corrupted_disk_audio_before_acknowledging(self):
        """If Mac's stored audio file was deleted or corrupted on disk, a matching SHA-256 retransmission
        MUST rewrite and fsync the file before returning accepted=True."""
        lib_id = str(uuid.uuid4())
        sess_id = str(uuid.uuid4())
        dev_id = str(uuid.uuid4())
        chunk_id = str(uuid.uuid4())
        wav_bytes = _fake_wav(b"REPAIR_ME_")
        sha = hashlib.sha256(wav_bytes).hexdigest()
        meta = {
            "chunk_id": chunk_id,
            "library_id": lib_id,
            "session_id": sess_id,
            "device_id": dev_id,
            "chunk_seq": 0,
            "recorded_at": 1_750_000_000.0,
            "duration_sec": 15.0,
            "codec": "wav",
            "sha256": sha,
        }
        first = self.pipeline.ingest_audio_chunk(meta=meta, audio_bytes=wav_bytes)
        self.assertTrue(first["accepted"] and not first["deduplicated"])

        row = self.store.db.execute("SELECT relative_path FROM audio_chunks WHERE chunk_id=?", (chunk_id,)).fetchone()
        stored_file = self.store.directory / row["relative_path"]
        self.assertTrue(stored_file.is_file())

        def verified_source():
            status = self.pipeline.batch_chunk_status([chunk_id], verify_files=True)
            self.assertTrue(status["files_verified"])
            return status["statuses"][chunk_id].get("verified_source_id")

        self.assertEqual(verified_source(), f"{lib_id}/{sess_id}")
        other_source = dict(meta, session_id=str(uuid.uuid4()))
        with self.assertRaisesRegex(ValueError, "another source"):
            self.pipeline.ingest_audio_chunk(meta=other_source, audio_bytes=wav_bytes)
        rejected = self.pipeline.ingest_audio_chunks_batch([(other_source, wav_bytes)])
        self.assertFalse(rejected["results"][0]["accepted"])
        self.assertNotIn("verified_source_id", self.pipeline.batch_chunk_status([chunk_id])["statuses"][chunk_id])
        with self.assertRaises(ValueError):
            self.pipeline.batch_chunk_status([chunk_id] * 25, verify_files=True)

        # Case A: File vanishes on disk -> retransmission must restore it!
        stored_file.unlink()
        self.assertFalse(stored_file.is_file())
        self.assertIsNone(verified_source())
        second = self.pipeline.ingest_audio_chunk(meta=meta, audio_bytes=wav_bytes)
        self.assertTrue(second["accepted"])
        self.assertTrue(stored_file.is_file(), "Retransmission must restore missing audio file on disk")
        self.assertEqual(stored_file.read_bytes(), wav_bytes)

        # Case B: File is truncated/corrupted on disk AND VAD already marked failed -> retransmission must repair AND re-queue!
        stored_file.write_bytes(bytes(len(wav_bytes)))
        self.assertIsNone(verified_source())
        with self.store.write():
            self.store.db.execute(
                "UPDATE audio_chunks SET vad_status='error', transcription_status='failed', error='Missing audio file' WHERE chunk_id=?",
                (chunk_id,),
            )
        third = self.pipeline.ingest_audio_chunk(meta=meta, audio_bytes=wav_bytes)
        self.assertTrue(third["accepted"])
        self.assertTrue(third["repaired"])
        self.assertEqual(verified_source(), f"{lib_id}/{sess_id}")
        self.assertEqual(third["transcription_status"], "pending", "Repaired failed chunk must reset to pending for VAD/transcription")
        self.assertEqual(stored_file.read_bytes(), wav_bytes, "Retransmission must repair corrupted audio file on disk")

    def test_batch_ingest_commits_healthy_and_isolates_corrupt_chunk_with_dedup(self):
        """POST /v1/audio/chunks/batch must commit healthy chunks in one transaction, isolate SHA mismatch
        per-chunk without failing neighbors, deduplicate cleanly on retry, and be allowlisted in rtc_transport."""
        import importlib.util
        if importlib.util.find_spec("aiohttp") is not None:
            access_dir = str(Path(__file__).resolve().parents[2] / "Apps" / "MacApp" / "Access")
            if access_dir not in sys.path:
                sys.path.insert(0, access_dir)
            from rtc_transport import permitted_route

            self.assertEqual(
                permitted_route("POST", "/context/v1/audio/chunks/batch"),
                ("/v1/audio/chunks/batch", True, False),
            )

        lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        c1, c2, c3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        b1, b2, b3 = _fake_wav(b"BATCH_1_"), _fake_wav(b"BATCH_2_"), _fake_wav(b"BATCH_3_")
        items = [
            ({
                "chunk_id": c1, "library_id": lib_id, "session_id": sess_id, "device_id": dev_id,
                "chunk_seq": 0, "recorded_at": 1_750_000_000.0, "duration_sec": 60.0, "codec": "wav",
                "sha256": hashlib.sha256(b1).hexdigest(),
            }, b1),
            ({
                "chunk_id": c2, "library_id": lib_id, "session_id": sess_id, "device_id": dev_id,
                "chunk_seq": 1, "recorded_at": 1_750_000_060.0, "duration_sec": 60.0, "codec": "wav",
                "sha256": "0" * 64,  # Corrupt SHA-256!
            }, b2),
            ({
                "chunk_id": c3, "library_id": lib_id, "session_id": sess_id, "device_id": dev_id,
                "chunk_seq": 2, "recorded_at": 1_750_000_120.0, "duration_sec": 60.0, "codec": "wav",
                "sha256": hashlib.sha256(b3).hexdigest(),
            }, b3),
        ]

        res = self.pipeline.ingest_audio_chunks_batch(items)
        results = res["results"]
        self.assertEqual(len(results), 3)
        self.assertTrue(results[0]["accepted"] and not results[0]["deduplicated"])
        self.assertFalse(results[1]["accepted"])
        self.assertIn("SHA-256 mismatch", results[1]["error"])
        self.assertTrue(results[2]["accepted"] and not results[2]["deduplicated"])

        # Replay of c1 + c3 must deduplicate cleanly without duplicating rows
        replay = self.pipeline.ingest_audio_chunks_batch([items[0], items[2]])
        self.assertTrue(all(r["accepted"] and r["deduplicated"] for r in replay["results"]))
        listed = self.pipeline.list_source_audio_chunks(f"{lib_id}/{sess_id}")
        self.assertEqual([c["chunk_id"] for c in listed], [c1, c3])

    def test_poison_chunk_isolation_http_error_detail_and_only_failed_retry(self):
        """A 3-chunk window hitting HTTP 422 on one corrupt chunk must isolate into single-chunk retries
        so healthy neighbors succeed, preserve the real JSON error detail, and support surgical only_failed retry."""
        import io
        import urllib.error

        lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        source_id = f"{lib_id}/{sess_id}"
        # Explicit 180s window so all three 60s chunks batch into one window on pass 1.
        self.pipeline.update_settings({"window_max_seconds": 180})
        c1, c2, c3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        for idx, cid in enumerate((c1, c2, c3)):
            wav = _fake_wav(f"ISO_{idx}_".encode())
            self.pipeline.ingest_audio_chunk(
                meta={
                    "chunk_id": cid,
                    "library_id": lib_id,
                    "session_id": sess_id,
                    "device_id": dev_id,
                    "chunk_seq": idx,
                    "recorded_at": 1_760_000_000.0 + idx * 60.0,
                    "duration_sec": 60.0,
                    "codec": "wav",
                    "sha256": hashlib.sha256(wav).hexdigest(),
                },
                audio_bytes=wav,
            )

        bad_path = str(
            self.store.directory
            / self.store.db.execute("SELECT relative_path FROM audio_chunks WHERE chunk_id=?", (c2,)).fetchone()["relative_path"]
        )
        transcribe_calls: list[list[str]] = []

        class FakeBridge:
            def vad(self, audio_path, threshold=0.45, **_kwargs):
                return {"has_speech": True, "speech_seconds": 10.0, "intervals": [[0.0, 10.0]], "duration_sec": 60.0}

            def transcribe_window(self, audio_paths, **_kwargs):
                transcribe_calls.append(list(audio_paths))
                if bad_path in audio_paths:
                    body = json.dumps({"error": "Audio decode failed: corrupt m4a frame"}).encode()
                    raise urllib.error.HTTPError(
                        "http://127.0.0.1:8779/internal/v1/transcribe-window",
                        422,
                        "Unprocessable Entity",
                        {},
                        io.BytesIO(body),
                    )
                return {
                    "segments": [{"start_sec": 1.0, "end_sec": 4.0, "speaker_tag": "S01", "text": "正常语音"}],
                    "speaker_embeddings": [],
                    "raw_text": "[1.0][S01]正常语音[4.0]",
                    "duration_sec": 60.0 * len(audio_paths),
                }

        bridge = FakeBridge()
        # Pass 1: 3-chunk window fails on c2 -> splits into [isolate] single-chunk retries
        r1 = self.pipeline.process_next_batch(bridge, flush_immediately=True)
        self.assertEqual(r1["status"], "pending")
        self.assertIn("corrupt m4a frame", r1["error"])
        self.assertEqual(len(transcribe_calls[-1]), 3)

        # Passes 2, 3, 4: each chunk runs alone -> c1 succeeds, c2 fails alone, c3 succeeds!
        for _ in range(3):
            self.pipeline.process_next_batch(bridge, flush_immediately=True)
        self.assertEqual([len(c) for c in transcribe_calls], [3, 1, 1, 1])

        statuses = {
            r["chunk_id"]: (r["transcription_status"], r["error"])
            for r in self.store.db.execute("SELECT chunk_id, transcription_status, error FROM audio_chunks").fetchall()
        }
        self.assertEqual(statuses[c1][0], "done")
        self.assertEqual(statuses[c2][0], "failed")
        self.assertIn("corrupt m4a frame", statuses[c2][1])
        self.assertEqual(statuses[c3][0], "done")

        # Surgical only_failed retry must ONLY requeue c2 without touching done c1/c3
        requeued = self.pipeline.request_retranscribe(source_id, only_failed=True)
        self.assertEqual(requeued["requeued_chunks"], 1)
        statuses_after = {
            r["chunk_id"]: r["transcription_status"]
            for r in self.store.db.execute("SELECT chunk_id, transcription_status FROM audio_chunks").fetchall()
        }
        self.assertEqual(statuses_after, {c1: "done", c2: "pending", c3: "done"})

    def test_boundary_span_preservation_on_out_of_order_retry_commit(self):
        """Retrying chunk 1 [t0, t0+60] must NOT delete chunk 2's span starting at exact boundary t0+60.000."""
        lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        source_id = f"{lib_id}/{sess_id}"
        c1, c2 = str(uuid.uuid4()), str(uuid.uuid4())
        t0 = 1_760_100_000.0
        for idx, cid in enumerate((c1, c2)):
            wav = _fake_wav(f"BND_{idx}_".encode())
            self.pipeline.ingest_audio_chunk(
                meta={
                    "chunk_id": cid, "library_id": lib_id, "session_id": sess_id, "device_id": dev_id,
                    "chunk_seq": idx, "recorded_at": t0 + idx * 60.0, "duration_sec": 60.0,
                    "codec": "wav", "sha256": hashlib.sha256(wav).hexdigest(),
                },
                audio_bytes=wav,
            )

        # Chunk 2 commits FIRST with a span at exact recorded_at = t0 + 60.000 (no chunk_id to also test legacy spans!)
        self.pipeline._commit_window_to_source(
            source_id=source_id, library_id=lib_id, session_id=sess_id, device_id=dev_id,
            window_id="w2", window_start=t0 + 60.0, window_end=t0 + 120.0,
            new_spans=[{"id": str(uuid.uuid4()), "recorded_at": t0 + 60.0, "end_at": t0 + 69.0, "text": "[说话人 1] 边界零点句子", "speaker": "说话人 1", "is_owner": False}],
            resolved_speakers={}, tag_span_ids={}, chunk_ids=[c2], raw_text="", duration_sec=60.0, elapsed_sec=1.0,
        )
        # Chunk 1 commits SECOND [t0, t0 + 60.0] with a span near 59.995s
        self.pipeline._commit_window_to_source(
            source_id=source_id, library_id=lib_id, session_id=sess_id, device_id=dev_id,
            window_id="w1", window_start=t0, window_end=t0 + 60.0,
            new_spans=[{"id": str(uuid.uuid4()), "chunk_id": c1, "recorded_at": t0 + 59.995, "end_at": t0 + 60.095, "text": "[说话人 1] 前一段末尾", "speaker": "说话人 1", "is_owner": False}],
            resolved_speakers={}, tag_span_ids={}, chunk_ids=[c1], raw_text="", duration_sec=60.0, elapsed_sec=1.0,
        )

        payload = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (source_id,)).fetchone()["payload"])
        texts = [sp["text"] for sp in payload["spans"]]
        self.assertIn("[说话人 1] 边界零点句子", texts, "Boundary span at t0+60.000 must NOT be wiped by previous window commit!")
        self.assertIn("[说话人 1] 前一段末尾", texts)

    def test_batch_chunk_status_reports_missing_failed_file_as_not_uploaded(self):
        """If Mac lost the audio file of a failed chunk, batch_chunk_status must report uploaded=False
        so iPhone automatically re-uploads its local copy and repairs it."""
        lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        cid = str(uuid.uuid4())
        wav = _fake_wav(b"MISSING_HEAL_")
        self.pipeline.ingest_audio_chunk(
            meta={
                "chunk_id": cid, "library_id": lib_id, "session_id": sess_id, "device_id": dev_id,
                "chunk_seq": 0, "recorded_at": 1_760_200_000.0, "duration_sec": 60.0,
                "codec": "wav", "sha256": hashlib.sha256(wav).hexdigest(),
            },
            audio_bytes=wav,
        )
        rel = self.store.db.execute("SELECT relative_path FROM audio_chunks WHERE chunk_id=?", (cid,)).fetchone()["relative_path"]
        (self.store.directory / rel).unlink()
        with self.store.write():
            self.store.db.execute(
                "UPDATE audio_chunks SET vad_status='error', transcription_status='failed', error='Missing audio file' WHERE chunk_id=?",
                (cid,),
            )
        status = self.pipeline.batch_chunk_status([cid])["statuses"][cid]
        self.assertFalse(status["uploaded"])
        self.assertEqual(status["error"], "Missing audio file")

    def test_voiceprint_compact_profiles_bounded_enrollment_and_async_rematch_flag(self):
        """Compact profile listing must skip sample rows; bind_transcript_speaker must cap auto-bind
        embeddings to 3 diverse samples per bind and support async_rematch=True."""
        vp = self.pipeline.voiceprints
        lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        source_id = f"{lib_id}/{sess_id}"
        span_id = str(uuid.uuid4())
        span_text = "[说话人 1] 你好"
        self.store.sync_source({
            "library_id": lib_id,
            "session_id": sess_id,
            "device_id": dev_id,
            "generation": 1,
            "version": 1,
            "deleted": False,
            "recorded_at": 1_760_300_000.0,
            "end_at": 1_760_300_010.0,
            "text_sha256": hashlib.sha256(span_text.encode("utf-8")).hexdigest(),
            "spans": [{"id": span_id, "recorded_at": 1_760_300_001.0, "end_at": 1_760_300_005.0, "text": span_text, "speaker": "说话人 1", "is_owner": False}],
        })
        from voiceprint_store import EMBEDDING_DIM, pack_embedding
        with self.store.write():
            for idx in range(6):
                vec = [0.0] * EMBEDDING_DIM
                vec[idx] = 1.0
                self.store.db.execute(
                    """
                    INSERT INTO session_speaker_clusters(
                        source_id, cluster_key, window_id, raw_speaker_tag, embedding,
                        clean_seconds, snr_db, matched_name, span_ids, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    """,
                    (source_id, f"w{idx}:S01", f"w{idx}", "S01", pack_embedding(vec), 5.0 + idx, 18.0, "说话人 1", json.dumps([span_id] if idx == 0 else []), 1_760_300_000.0),
                )

        res = vp.bind_transcript_speaker(
            source_id=source_id,
            span_ids=[span_id],
            target_name="Alice",
            enroll_voiceprint=True,
            rematch_history=True,
            async_rematch=True,
            scope="cluster",
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["enrolled_samples"], 3, "Must enroll at most 3 diverse clusters per bind")
        self.assertTrue(res["rematch_scheduled"])
        self.assertIsNone(res["rematch"])

        compact = vp.list_profiles(compact=True)
        self.assertEqual(len(compact), 1)
        self.assertEqual(compact[0]["sample_count"], 3)
        self.assertEqual(compact[0]["samples"], [])
        full = vp.list_profiles(compact=False)
        self.assertEqual(len(full[0]["samples"]), 3)

    def test_audio_retention_presets_and_forever_skip_age_pruning(self):
        """Retention settings accept only fixed presets (7/30/90/365/0=forever), default invalid stored rows, and 0 skips age pruning."""
        for days in (7, 30, 90, 365, 0):
            updated = self.pipeline.update_settings({"audio_retention_days": days})
            self.assertEqual(updated["audio_retention_days"], days)
        for invalid in (-1, 1, 37, 180, 999):
            with self.assertRaises(ValueError):
                self.pipeline.update_settings({"audio_retention_days": invalid})

        # Legacy non-preset persisted row (e.g. 37) falls back cleanly to default 30 on read.
        with self.store.write():
            self.store.db.execute(
                "INSERT INTO speech_settings(key, value, updated_at) VALUES('audio_retention_days', '37', 1) "
                "ON CONFLICT(key) DO UPDATE SET value='37'"
            )
        self.assertEqual(self.pipeline.read_settings()["audio_retention_days"], 30)

        # Ingest an old done chunk (~400 days old) and confirm 0 (forever) keeps it while 30 prunes it.
        wav = _fake_wav(b"OLD_RETENTION_")
        cid = str(uuid.uuid4())
        self.pipeline.ingest_audio_chunk(
            meta={
                "chunk_id": cid,
                "library_id": str(uuid.uuid4()),
                "session_id": str(uuid.uuid4()),
                "device_id": str(uuid.uuid4()),
                "chunk_seq": 0,
                "recorded_at": time.time() - 400 * 86400,
                "duration_sec": 30.0,
                "codec": "wav",
                "sha256": hashlib.sha256(wav).hexdigest(),
            },
            audio_bytes=wav,
        )
        with self.store.write():
            self.store.db.execute("UPDATE audio_chunks SET transcription_status='done' WHERE chunk_id=?", (cid,))
        rel = self.store.db.execute("SELECT relative_path FROM audio_chunks WHERE chunk_id=?", (cid,)).fetchone()["relative_path"]
        audio_file = self.store.directory / rel
        self.assertTrue(audio_file.is_file())

        self.pipeline.update_settings({"audio_retention_days": 0})
        res_forever = self.pipeline.prune_expired_audio()
        self.assertEqual(res_forever["deleted_files"], 0)
        self.assertTrue(audio_file.is_file())

        self.pipeline.update_settings({"audio_retention_days": 30})
        res_30 = self.pipeline.prune_expired_audio()
        self.assertEqual(res_30["deleted_files"], 1)
        self.assertFalse(audio_file.is_file())

    def test_decoupled_vad_acoustic_and_dual_lane_session_scheduling(self):
        """VAD runs newest-first without acoustic blocking; Live Lane beats Backfill on the same
        single-day source_id; Backfill picks newest session first and runs ASC within each session;
        async GPU acoustic tagging enriches committed sources without creating duplicate jobs."""
        lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        source_id = f"{lib_id}/{sess_id}"
        now = time.time()

        # Single day-long source_id containing:
        # - Session A (morning, 4h ago): a1, a2
        # - Session B (afternoon, 1h ago): b1, b2
        # - Live speech (2 min ago): l1 (speech), l2 (silent ambient)
        chunks_spec = [
            ("a1", now - 4 * 3600, True),
            ("a2", now - 4 * 3600 + 60.0, True),
            ("b1", now - 3600, True),
            ("b2", now - 3600 + 60.0, True),
            ("l1", now - 120.0, True),
            ("l2", now - 60.0, False),
        ]
        cid_by_name: dict[str, str] = {}
        name_by_path: dict[str, str] = {}
        for idx, (name, rec_at, _has_speech) in enumerate(chunks_spec):
            cid = f"{sess_id}:{name}"
            cid_by_name[name] = cid
            wav = _fake_wav(f"LANE_{name}_".encode())
            self.pipeline.ingest_audio_chunk(
                meta={
                    "chunk_id": cid,
                    "library_id": lib_id,
                    "session_id": sess_id,
                    "device_id": dev_id,
                    "chunk_seq": idx,
                    "recorded_at": rec_at,
                    "duration_sec": 60.0,
                    "codec": "wav",
                    "sha256": hashlib.sha256(wav).hexdigest(),
                },
                audio_bytes=wav,
            )
            rel = self.store.db.execute("SELECT relative_path FROM audio_chunks WHERE chunk_id=?", (cid,)).fetchone()["relative_path"]
            name_by_path[str(self.store.directory / rel)] = name

        vad_order: list[tuple[str, bool]] = []
        tx_order: list[tuple[list[str], str | None]] = []
        acoustic_order: list[str] = []
        speech_map = {name: sp for name, _, sp in chunks_spec}

        class DecoupledBridge:
            def vad(self, audio_path: str, threshold: float = 0.45, *, analyze_acoustic: bool = True):
                nm = name_by_path[audio_path]
                vad_order.append((nm, analyze_acoustic))
                sp = speech_map[nm]
                return {
                    "has_speech": sp,
                    "speech_seconds": 25.0 if sp else 0.0,
                    "intervals": [[1.0, 26.0]] if sp else [],
                    "duration_sec": 60.0,
                }

            def acoustic(self, audio_path: str, *, engine: str = "auto"):
                nm = name_by_path[audio_path]
                acoustic_order.append(nm)
                hint = "键盘敲击(办公)" if nm == "l2" else "室内对话"
                return {
                    "engine": "ast_coreml",
                    "duration_sec": 60.0,
                    "total_windows": 10,
                    "speech_ratio": 0.0 if nm == "l2" else 0.8,
                    "music_ratio": 0.0,
                    "bgm_dominant": False,
                    "media_likely": False,
                    "tags": [{"label": "typing_computer_keyboard" if nm == "l2" else "speech", "window_ratio": 0.5, "consecutive_windows": 3, "hit_windows": 5, "mean_confidence": 0.6, "peak_confidence": 0.8}],
                    "scene_hints": [hint],
                }

            def transcribe_window(self, audio_paths: list[str], *, lane: str | None = None, **_kwargs):
                names = [name_by_path[p] for p in audio_paths]
                tx_order.append((names, lane))
                return {
                    "segments": [{"start_sec": 1.0, "end_sec": 5.0, "speaker_tag": "S01", "text": f"内容_{'_'.join(names)}"}],
                    "speaker_embeddings": [],
                    "raw_text": f"[1.0][S01]内容_{'_'.join(names)}[5.0]",
                    "duration_sec": 60.0 * len(audio_paths),
                }

        bridge = DecoupledBridge()

        # 1. Decoupled VAD drains newest-first with analyze_acoustic=False
        vad_stats = self.pipeline.process_pending_vad_batch(bridge, limit=12, analyze_acoustic=False)
        self.assertEqual(vad_stats, {"processed": 6, "speech": 5, "silent": 1, "failed": 0})
        self.assertEqual([nm for nm, _ in vad_order], ["l2", "l1", "b2", "b1", "a2", "a1"])
        self.assertTrue(all(ac is False for _, ac in vad_order))
        self.assertEqual(acoustic_order, [])

        # 2. ASR drains in exact Dual-Lane order: Live (l1) -> Backfill newest session ASC (b1, b2) -> older session ASC (a1, a2)
        results = []
        while True:
            r = self.pipeline.process_next_transcription_window(bridge, lane="any", flush_immediately=True)
            if r is None:
                break
            results.append(r)
        self.assertEqual(len(results), 5)
        self.assertEqual(
            tx_order,
            [
                (["l1"], "live"),
                (["b1"], "backfill"),
                (["b2"], "backfill"),
                (["a1"], "backfill"),
                (["a2"], "backfill"),
            ],
        )

        # Record job count and source revision before async acoustic tagging
        jobs_before = self.store.db.execute("SELECT COUNT(*) FROM jobs WHERE source_id=?", (source_id,)).fetchone()[0]
        rev_before = self.store.db.execute("SELECT revision FROM sources WHERE id=?", (source_id,)).fetchone()[0]

        # 3. Decoupled acoustic tagging runs newest-first on both speech and silent chunks & backfills source metadata
        ac_stats = self.pipeline.process_pending_acoustic_batch(bridge, limit=12)
        self.assertEqual(ac_stats, {"processed": 6, "tagged": 6, "skipped": 0, "failed": 0})
        self.assertEqual(acoustic_order, ["l2", "l1", "b2", "b1", "a2", "a1"])

        jobs_after = self.store.db.execute("SELECT COUNT(*) FROM jobs WHERE source_id=?", (source_id,)).fetchone()[0]
        rev_after = self.store.db.execute("SELECT revision FROM sources WHERE id=?", (source_id,)).fetchone()[0]
        self.assertEqual(jobs_after, jobs_before, "Async acoustic metadata refresh must not spawn duplicate analysis jobs")
        self.assertEqual(rev_after, rev_before, "Async acoustic metadata refresh must preserve source revision")

        read_doc = self.store.read_source(source_id)
        self.assertIn("acoustic_tags", read_doc)
        self.assertIn("键盘敲击(办公)", read_doc["acoustic_tags"]["scene_hints"])

    def test_concurrent_live_and_backfill_workers_commit_same_source_without_losing_spans(self):
        """Two ASR threads (Live + Backfill) transcribing different windows of the SAME source_id
        concurrently must never double-claim chunks or overwrite each other's spans."""
        import threading

        lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        source_id = f"{lib_id}/{sess_id}"
        now = time.time()

        chunk_specs = [
            ("bf1", now - 3600.0),
            ("bf2", now - 3540.0),
            ("live1", now - 120.0),
            ("live2", now - 60.0),
        ]
        name_by_path: dict[str, str] = {}
        for idx, (name, rec_at) in enumerate(chunk_specs):
            cid = f"{sess_id}:{name}"
            wav = _fake_wav(f"CONC_{name}_".encode())
            self.pipeline.ingest_audio_chunk(
                meta={
                    "chunk_id": cid,
                    "library_id": lib_id,
                    "session_id": sess_id,
                    "device_id": dev_id,
                    "chunk_seq": idx,
                    "recorded_at": rec_at,
                    "duration_sec": 60.0,
                    "codec": "wav",
                    "sha256": hashlib.sha256(wav).hexdigest(),
                },
                audio_bytes=wav,
            )
            rel = self.store.db.execute("SELECT relative_path FROM audio_chunks WHERE chunk_id=?", (cid,)).fetchone()["relative_path"]
            name_by_path[str(self.store.directory / rel)] = name
        with self.store.write():
            self.store.db.execute("UPDATE audio_chunks SET vad_status='speech', speech_seconds=30.0")

        seen_lock = threading.Lock()
        seen_names: list[str] = []
        barrier = threading.Barrier(2, timeout=5.0)

        class ConcurrentBridge:
            def transcribe_window(self, audio_paths: list[str], *, lane: str | None = None, **_kwargs):
                nm = name_by_path[audio_paths[0]]
                with seen_lock:
                    seen_names.append(nm)
                # Force the first window of Live and Backfill to overlap right before commit!
                if nm in ("bf1", "live1"):
                    try:
                        barrier.wait()
                    except threading.BrokenBarrierError:
                        pass
                time.sleep(0.02)
                return {
                    "segments": [{"start_sec": 2.0, "end_sec": 8.0, "speaker_tag": "S01", "text": f"句子_{nm}"}],
                    "speaker_embeddings": [],
                    "raw_text": f"[2.0][S01]句子_{nm}[8.0]",
                    "duration_sec": 60.0,
                }

        bridge = ConcurrentBridge()
        errors: list[Exception] = []

        def _worker(lane_name: str):
            st = ContextStore(self.ctx_dir)
            try:
                pipe = AudioPipeline(st, data_dir=self.data_dir)
                while True:
                    r = pipe.process_next_transcription_window(bridge, lane=lane_name, flush_immediately=True)
                    if r is None:
                        break
                    if r.get("status") != "done":
                        raise AssertionError(f"Unexpected window result in {lane_name}: {r}")
            except Exception as exc:
                errors.append(exc)
            finally:
                st.close()

        t_live = threading.Thread(target=_worker, args=("live",))
        t_bf = threading.Thread(target=_worker, args=("backfill",))
        t_live.start()
        t_bf.start()
        t_live.join(timeout=10)
        t_bf.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(seen_names), ["bf1", "bf2", "live1", "live2"])

        payload = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (source_id,)).fetchone()["payload"])
        texts = [sp["text"] for sp in payload["spans"]]
        for name, _ in chunk_specs:
            self.assertTrue(any(f"句子_{name}" in t for t in texts), f"Missing span for {name} in {texts}")
        # Spans must remain strictly chronologically sorted
        rec_times = [float(sp["recorded_at"]) for sp in payload["spans"]]
        self.assertEqual(rec_times, sorted(rec_times))

    def test_legacy_window_max_seconds_180_migrates_once_to_60(self):
        """Legacy databases with saved default window_max_seconds=180 migrate once to 60s short-KV,
        while explicit future user edits to 180 remain respected."""
        from audio_pipeline import init_audio_pipeline_schema

        with self.store.write():
            self.store.db.execute("DELETE FROM speech_settings WHERE key='_migrated_short_kv_window_v1'")
            self.store.db.execute(
                "INSERT INTO speech_settings(key, value, updated_at) VALUES('window_max_seconds', '180', 1) "
                "ON CONFLICT(key) DO UPDATE SET value='180'"
            )
        init_audio_pipeline_schema(self.store.db)
        settings = self.pipeline.read_settings()
        self.assertEqual(settings["window_max_seconds"], 60)
        self.assertNotIn("_migrated_short_kv_window_v1", settings)

        # Subsequent explicit user override to 180 must survive future schema init calls.
        self.pipeline.update_settings({"window_max_seconds": 180})
        init_audio_pipeline_schema(self.store.db)
        self.assertEqual(self.pipeline.read_settings()["window_max_seconds"], 180)

    def test_preempted_backfill_503_requeues_cleanly_without_backoff_or_split(self):
        """HTTP 503 with `{"preempted": true}` must requeue all chunks cleanly (`retry_at=0`, `error=None`,
        `window_id=None`) with zero backoff, zero `[retry N]` pollution, and zero multi-chunk isolation split."""
        import io
        import urllib.error

        self.pipeline.update_settings({"window_max_seconds": 120})
        lib_id = str(uuid.uuid4())
        sess_id = str(uuid.uuid4())
        dev_id = str(uuid.uuid4())
        t0 = time.time() - 3600.0  # Historical backfill (> 10 min old)

        cids: list[str] = []
        for idx in range(2):
            cid = str(uuid.uuid4())
            cids.append(cid)
            wav = _fake_wav(f"PREEMPT_{idx}".encode())
            self.pipeline.ingest_audio_chunk(
                meta={
                    "chunk_id": cid,
                    "library_id": lib_id,
                    "session_id": sess_id,
                    "device_id": dev_id,
                    "chunk_seq": idx,
                    "recorded_at": t0 + idx * 30.0,
                    "duration_sec": 30.0,
                    "codec": "wav",
                    "sha256": hashlib.sha256(wav).hexdigest(),
                },
                audio_bytes=wav,
            )
        with self.store.write():
            self.store.db.execute("UPDATE audio_chunks SET vad_status='speech', speech_seconds=25.0")

        class PreemptThenSucceedBridge:
            def __init__(self):
                self.calls: list[list[str]] = []

            def transcribe_window(self, audio_paths: list[str], *, lane: str | None = None, **_kwargs):
                self.calls.append(list(audio_paths))
                if len(self.calls) == 1:
                    body = json.dumps(
                        {"error": "Preempted by higher-priority interactive request", "preempted": True}
                    ).encode("utf-8")
                    raise urllib.error.HTTPError(
                        "http://127.0.0.1:8779/internal/v1/transcribe-window",
                        503,
                        "Service Unavailable",
                        {"Content-Type": "application/json"},
                        io.BytesIO(body),
                    )
                return {
                    "segments": [
                        {"speaker_tag": "S01", "start_sec": 1.0, "end_sec": 5.0, "text": "抢占后恢复"},
                    ],
                    "speaker_embeddings": [],
                    "raw_text": "[1.0][S01]抢占后恢复[5.0]",
                    "duration_sec": 60.0,
                }

        bridge = PreemptThenSucceedBridge()
        res1 = self.pipeline.process_next_transcription_window(bridge, lane="backfill", flush_immediately=True)
        self.assertIsNotNone(res1)
        self.assertEqual(res1["status"], "preempted")
        self.assertTrue(res1["preempted"])
        self.assertEqual(len(bridge.calls[0]), 2)

        for cid in cids:
            row = self.store.db.execute(
                "SELECT transcription_status, retry_at, error, window_id FROM audio_chunks WHERE chunk_id=?",
                (cid,),
            ).fetchone()
            self.assertEqual(row["transcription_status"], "pending")
            self.assertEqual(row["retry_at"], 0)
            self.assertIsNone(row["error"])
            self.assertIsNone(row["window_id"])

        tw_row = self.store.db.execute(
            "SELECT status, error FROM transcription_windows WHERE window_id=?",
            (res1["window_id"],),
        ).fetchone()
        self.assertEqual(tw_row["status"], "preempted")
        self.assertIsNone(tw_row["error"])

        # Immediate next backfill run (no sleep, no backoff) MUST re-select BOTH chunks together without splitting!
        res2 = self.pipeline.process_next_transcription_window(bridge, lane="backfill", flush_immediately=True)
        self.assertIsNotNone(res2)
        self.assertEqual(res2["status"], "done")
        self.assertEqual(len(bridge.calls), 2)
        self.assertEqual(len(bridge.calls[1]), 2)

    def test_polling_query_plans_use_partial_indexes_and_acoustic_never_starves_short_window(self):
        """EXPLAIN QUERY PLAN must avoid full historical 'speech' scans and temp B-trees;
        repeated transient acoustic failures and preemption requeues must not delay <51s ASR settlement;
        and same-revision sync_source replay after async acoustic enrichment must not Conflict."""
        # 1. Verify EXPLAIN QUERY PLAN for all 4 hot polling queries
        def plan(sql: str, params: tuple = ()) -> str:
            return " | ".join(str(r[3]) for r in self.store.db.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall())

        p_sel = plan(
            "SELECT * FROM audio_chunks WHERE vad_status='speech' AND transcription_status='pending' AND retry_at<=? "
            "ORDER BY source_id ASC, recorded_at ASC, chunk_seq ASC, chunk_id ASC",
            (time.time(),),
        )
        self.assertIn("idx_audio_chunks_status", p_sel)

        p_live = plan(
            "SELECT COUNT(*) FROM audio_chunks WHERE vad_status='speech' AND transcription_status='pending' AND (recorded_at + duration_sec) >= ?",
            (time.time() - 600.0,),
        )
        self.assertIn("idx_audio_chunks_status", p_live)

        p_vad = plan(
            "SELECT * FROM audio_chunks WHERE vad_status='pending' AND retry_at<=? ORDER BY recorded_at DESC, chunk_seq DESC LIMIT 4",
            (time.time(),),
        )
        self.assertIn("idx_audio_chunks_vad_pending", p_vad)
        self.assertNotIn("TEMP B-TREE", p_vad)

        p_ac = plan(
            "SELECT chunk_id, source_id, relative_path FROM audio_chunks "
            "WHERE acoustic_status='pending' AND vad_status IN ('speech', 'silent') "
            "ORDER BY recorded_at DESC, chunk_seq DESC LIMIT 4"
        )
        self.assertIn("idx_audio_chunks_acoustic_pending", p_ac)
        self.assertNotIn("TEMP B-TREE", p_ac)

        # 2. A short 20s trailing speech chunk created 15s ago must stay settled (flush_immediately=False)
        # even after repeated transient acoustic failures and a dictate preemption!
        import io
        import urllib.error

        lib_id, sess_id, dev_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        source_id = f"{lib_id}/{sess_id}"
        cid = str(uuid.uuid4())
        wav = _fake_wav(b"SHORT_TRAIL_")
        now = time.time()
        self.pipeline.ingest_audio_chunk(
            meta={
                "chunk_id": cid, "library_id": lib_id, "session_id": sess_id, "device_id": dev_id,
                "chunk_seq": 0, "recorded_at": now - 900.0, "duration_sec": 20.0,
                "codec": "wav", "sha256": hashlib.sha256(wav).hexdigest(),
            },
            audio_bytes=wav,
        )
        with self.store.write():
            self.store.db.execute(
                "UPDATE audio_chunks SET vad_status='speech', speech_seconds=12.0, created_at=?, updated_at=? WHERE chunk_id=?",
                (now - 20.0, now - 20.0, cid),
            )

        class FailingAcousticBridge:
            def acoustic(self, _path: str, *, engine: str = "auto"):
                raise TimeoutError("simulated transient GPU timeout")

        ac_stats = self.pipeline.process_pending_acoustic_batch(FailingAcousticBridge(), limit=4)
        self.assertEqual(ac_stats["failed"], 1)

        class PreemptThenOkBridge:
            def __init__(self):
                self.n = 0

            def transcribe_window(self, audio_paths: list[str], *, lane: str | None = None, **_kwargs):
                self.n += 1
                if self.n == 1:
                    body = json.dumps({"error": "Preempted", "preempted": True}).encode("utf-8")
                    raise urllib.error.HTTPError("local", 503, "Unavailable", {}, io.BytesIO(body))
                return {
                    "segments": [{"speaker_tag": "S01", "start_sec": 1.0, "end_sec": 4.0, "text": "短尾片"}],
                    "speaker_embeddings": [],
                    "raw_text": "[1.0][S01]短尾片[4.0]",
                    "duration_sec": 20.0,
                }

            def acoustic(self, _path: str, *, engine: str = "auto"):
                return {
                    "engine": "ast_coreml", "duration_sec": 20.0, "total_windows": 4,
                    "speech_ratio": 0.6, "music_ratio": 0.0, "bgm_dominant": False, "media_likely": False,
                    "tags": [{"label": "rain", "window_ratio": 0.5, "consecutive_windows": 2, "hit_windows": 2, "mean_confidence": 0.7, "peak_confidence": 0.8}],
                    "scene_hints": ["雨声"],
                }

        bridge = PreemptThenOkBridge()
        # Note flush_immediately=False: settles via immutable created_at even after acoustic failure & preemption!
        r1 = self.pipeline.process_next_transcription_window(bridge, lane="backfill", flush_immediately=False)
        self.assertIsNotNone(r1)
        self.assertEqual(r1["status"], "preempted")

        r2 = self.pipeline.process_next_transcription_window(bridge, lane="backfill", flush_immediately=False)
        self.assertIsNotNone(r2)
        self.assertEqual(r2["status"], "done")

        # 3. Async acoustic enrichment must refresh transcription_windows + sources.payload without causing
        # a Conflict on a same-revision sync_source replay omitting acoustic_tags/acoustic_windows.
        src_row_before = self.store.db.execute("SELECT payload FROM sources WHERE id=?", (source_id,)).fetchone()
        replay_payload = json.loads(src_row_before["payload"])
        replay_payload.pop("acoustic_tags", None)
        replay_payload.pop("acoustic_windows", None)

        ac_ok = self.pipeline.process_pending_acoustic_batch(bridge, limit=4)
        self.assertEqual(ac_ok["tagged"], 1)
        tw = self.store.db.execute("SELECT acoustic_tags FROM transcription_windows WHERE window_id=?", (r2["window_id"],)).fetchone()
        self.assertIsNotNone(tw["acoustic_tags"])
        # Same-revision replay omitting acoustic_tags must NOT raise Conflict!
        res_replay = self.store.sync_source(replay_payload)
        self.assertEqual(res_replay["source_id"], source_id)


if __name__ == "__main__":
    unittest.main()
