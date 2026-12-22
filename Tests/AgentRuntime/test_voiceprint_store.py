"""Unit & integration tests for Mac VoiceprintStore enhancements:
  1. Shared-channel cone centering (`VoiceprintCone`) for far-field / reverberant rooms
  2. Cross-person chimera sample sanitization (`sanitize_profile_samples`)
  3. Gated online voiceprint auto-adaptation (`maybe_auto_adapt_from_window`) + reject rollback
  4. Cross-recording recurring unclaimed guests (`list_unclaimed_guests`, `claim_unclaimed_guest`, `dismiss_unclaimed_guest`)
  5. Acoustic cross-day recurrence feeding `speaker_proposals._worth_asking`
  6. HTTP endpoints (`/v1/voiceprints/profiles?include_guests=1`, `/v1/voiceprints/guests*`) & `rtc_transport.permitted_route`
  7. SQLite `EXPLAIN QUERY PLAN` verifying indexed unmatched cluster lookups
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import socket
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Apps/MacApp/Context"))
sys.path.insert(0, str(ROOT / "Apps/MacApp/Access"))

from context_server import ContextService
from context_store import ContextStore
from audio_pipeline import AudioPipeline as MacAudioPipeline
from rtc_transport import permitted_route
import speaker_proposals
from voiceprint_store import (
    AUTO_ADAPT_MAX_SAMPLES,
    EMBEDDING_DIM,
    SessionClusterItem,
    TrackRescuePlan,
    VoiceprintStore,
    _session_pool_weight,
    cluster_session_tracks,
    cosine,
    pack_embedding,
)


def _norm(vec: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in vec))
    return [x / n for x in vec]


def _basis(idx: int, value: float = 1.0) -> list[float]:
    v = [0.0] * EMBEDDING_DIM
    v[idx] = value
    return _norm(v)


def _mix(*pairs: tuple[list[float], float]) -> list[float]:
    acc = [0.0] * EMBEDDING_DIM
    for vec, w in pairs:
        for i in range(EMBEDDING_DIM):
            acc[i] += vec[i] * w
    return _norm(acc)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_mac_source_with_cluster(
    store: ContextStore,
    vp: VoiceprintStore,
    pipeline: MacAudioPipeline,
    *,
    source_id: str,
    window_id: str,
    cluster_key: str,
    raw_tag: str,
    speaker_label: str,
    embedding: list[float],
    recorded_at: float,
    clean_seconds: float = 4.5,
    snr_db: float = 18.0,
    span_texts: list[str] | None = None,
    create_audio_file: bool = True,
    chunk_id: str | None = None,
    matched_profile_id: str | None = None,
) -> tuple[str, list[str], str]:
    texts = span_texts or ["我们明天上午十点同步一下进度。"]
    cid = chunk_id or str(uuid.uuid4())
    rel_audio = f"audio/test/{cid}.m4a"
    if create_audio_file:
        abs_audio = store.directory / rel_audio
        abs_audio.parent.mkdir(parents=True, exist_ok=True)
        abs_audio.write_bytes(b"fake-m4a-bytes")

    spans = []
    span_ids = []
    t = recorded_at + 2.0
    for text in texts:
        spid = str(uuid.uuid4())
        span_ids.append(spid)
        spans.append(
            {
                "id": spid,
                "chunk_id": cid,
                "recorded_at": round(t, 3),
                "end_at": round(t + 3.2, 3),
                "text": f"[{speaker_label}] {text}",
                "speaker": speaker_label,
                "is_owner": False,
                "cluster_key": cluster_key,
                "timezone_offset": 28800,
            }
        )
        t += 4.0

    row = store.db.execute("SELECT payload, version FROM sources WHERE id=?", (source_id,)).fetchone()
    if row:
        payload = json.loads(row["payload"])
        payload["version"] = int(row["version"]) + 1
        payload["spans"] = list(payload.get("spans") or []) + spans
        payload["end_at"] = max(float(payload.get("end_at") or recorded_at), t)
    else:
        lib_id, sess_id = source_id.split("/", 1)
        dev_id = str(uuid.uuid4())
        payload = {
            "library_id": lib_id,
            "session_id": sess_id,
            "device_id": dev_id,
            "generation": 1,
            "version": 1,
            "deleted": False,
            "recorded_at": recorded_at,
            "end_at": t,
            "timezone_offset": 28800,
            "transcribed_on_mac": True,
            "spans": spans,
        }
    payload["text_sha256"] = hashlib.sha256(
        "\n".join(str(s["text"]) for s in payload["spans"]).encode("utf-8")
    ).hexdigest()
    store.sync_source(payload)

    now = time.time()
    with store.write():
        if create_audio_file:
            store.db.execute(
                """
                INSERT OR IGNORE INTO audio_chunks(
                    chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                    recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate,
                    sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals,
                    transcription_status, window_id, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid,
                    payload["library_id"],
                    payload["session_id"],
                    source_id,
                    payload["device_id"],
                    0,
                    recorded_at,
                    60.0,
                    28800,
                    "watch",
                    "aac",
                    16000,
                    "0" * 64,
                    14,
                    rel_audio,
                    "speech",
                    clean_seconds,
                    "[]",
                    "done",
                    window_id,
                    now,
                    now,
                ),
            )
        store.db.execute(
            """
            INSERT INTO session_speaker_clusters(
                source_id, cluster_key, window_id, raw_speaker_tag, embedding,
                clean_seconds, snr_db, sample_start_sec, sample_end_sec,
                matched_profile_id, matched_name, match_score, match_margin,
                locked_by_user, span_ids, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)
            """,
            (
                source_id,
                cluster_key,
                window_id,
                raw_tag,
                pack_embedding(embedding),
                clean_seconds,
                snr_db,
                2.0,
                5.2,
                matched_profile_id,
                speaker_label,
                None,
                None,
                json.dumps(span_ids),
                now,
            ),
        )
    return source_id, span_ids, cid


class VoiceprintStoreEnhancementTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="momo-vp-test-")
        self.data_dir = Path(self._tmp.name)
        self.store = ContextStore(self.data_dir / "context")
        self.pipeline = MacAudioPipeline(self.store, data_dir=self.data_dir)
        self.vp = self.pipeline.voiceprints

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_shared_channel_cone_separates_far_field_speakers(self) -> None:
        # Three speakers sharing a tight reverberant room channel cone:
        # Raw pairwise cosine is ~0.92, squeezing raw margins below 0.08.
        channel = _basis(0)
        v_a = _mix((channel, 0.96), (_basis(1), 0.28))
        v_b = _mix((channel, 0.96), (_basis(2), 0.28))
        v_c = _mix((channel, 0.96), (_basis(3), 0.28))
        self.assertGreater(cosine(v_a, v_b), 0.90)

        pa = self.vp.create_or_update_profile(name="Alice")
        pb = self.vp.create_or_update_profile(name="Bob")
        pc = self.vp.create_or_update_profile(name="Carol")
        self.vp.add_sample(pa["id"], v_a, clean_seconds=4.0)
        self.vp.add_sample(pb["id"], v_b, clean_seconds=4.0)
        self.vp.add_sample(pc["id"], v_c, clean_seconds=4.0)

        # Query slightly noisier version of Alice in the same room cone:
        # Raw diff to Bob is < 0.08 (raw matcher alone would fail margin), yet cone-centered margin locks Alice.
        query_a = _mix((channel, 0.96), (_basis(1), 0.22), (_basis(4), 0.17))
        raw_a = cosine(query_a, v_a)
        raw_b = cosine(query_a, v_b)
        self.assertLess(raw_a - raw_b, 0.08)

        res = self.vp.match_embedding(query_a)
        self.assertTrue(res["matched"], res)
        self.assertEqual(res["profile_id"], pa["id"])
        self.assertEqual(res["reason"], "locked_cone")

        # Pure orthogonal noise far outside the channel cone must still fail raw floor.
        noise = _basis(50)
        noise_res = self.vp.match_embedding(noise)
        self.assertFalse(noise_res["matched"])
        self.assertEqual(noise_res["reason"], "below_threshold")

    def test_cross_person_chimera_sample_sanitization(self) -> None:
        v_a = _basis(10)
        v_b = _basis(20)
        pa = self.vp.create_or_update_profile(name="Alice")
        pb = self.vp.create_or_update_profile(name="Bob")

        # Alice has 3 clean anchors plus 1 contaminated transcript_bind carrying Bob's voice.
        self.vp.add_sample(pa["id"], _mix((v_a, 0.98), (_basis(11), 0.15)), source_kind="enrollment", clean_seconds=4.0)
        self.vp.add_sample(pa["id"], _mix((v_a, 0.97), (_basis(12), 0.18)), source_kind="enrollment", clean_seconds=4.0)
        self.vp.add_sample(pa["id"], _mix((v_a, 0.96), (_basis(13), 0.20)), source_kind="transcript_bind", clean_seconds=3.0)
        self.vp.add_sample(pa["id"], _mix((v_b, 0.96), (_basis(21), 0.20)), source_kind="transcript_bind", clean_seconds=3.0)

        self.vp.add_sample(pb["id"], _mix((v_b, 0.98), (_basis(22), 0.15)), source_kind="enrollment", clean_seconds=4.0)
        self.vp.add_sample(pb["id"], _mix((v_b, 0.97), (_basis(23), 0.18)), source_kind="enrollment", clean_seconds=4.0)

        # Querying Bob must lock cleanly to Bob, NOT fail margin due to Alice's contaminated sample.
        query_b = _mix((v_b, 0.95), (_basis(24), 0.30))
        res = self.vp.match_embedding(query_b)
        self.assertTrue(res["matched"], res)
        self.assertEqual(res["profile_id"], pb["id"])

    def test_gated_auto_adaptation_guardrails_cap_and_reject_rollback(self) -> None:
        v_owner = _basis(30)
        v_other = _basis(40)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        other = self.vp.create_or_update_profile(name="同事")
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0)
        self.vp.add_sample(other["id"], v_other, source_kind="enrollment", clean_seconds=5.0)

        # Novel far-field watch voice (~0.80 cosine to enrollment, well below 0.93 dup ceiling)
        v_watch = _mix((v_owner, 0.80), (_basis(31), 0.60))
        self.assertTrue(0.75 < cosine(v_watch, v_owner) < 0.85)

        def _entry(emb, *, score=0.80, margin=0.45, clean=4.2, snr=16.0):
            return {
                "S01": {
                    "profile_id": owner["id"],
                    "embedding": emb,
                    "score": score,
                    "margin": margin,
                    "clean_seconds": clean,
                    "snr_db": snr,
                }
            }

        # Guardrail rejects: disabled, low score, tight margin, short clip, low SNR, near-duplicate
        self.assertEqual(self.vp.maybe_auto_adapt_from_window("l/s0", _entry(v_watch), {}, enabled=False), [])
        self.assertEqual(self.vp.maybe_auto_adapt_from_window("l/s0", _entry(v_watch, score=0.61), {}), [])
        self.assertEqual(self.vp.maybe_auto_adapt_from_window("l/s0", _entry(v_watch, margin=0.09), {}), [])
        self.assertEqual(self.vp.maybe_auto_adapt_from_window("l/s0", _entry(v_watch, clean=2.1), {}), [])
        self.assertEqual(self.vp.maybe_auto_adapt_from_window("l/s0", _entry(v_watch, snr=6.0), {}), [])
        v_dup = _mix((v_owner, 0.99), (_basis(32), 0.10))
        self.assertEqual(self.vp.maybe_auto_adapt_from_window("l/s0", _entry(v_dup), {}), [])

        # Valid high-confidence novel clip adapts once per source_id
        adapted = self.vp.maybe_auto_adapt_from_window("l/s1", _entry(v_watch), {"S01": ["sp-1"]}, source_device="watch")
        self.assertEqual(len(adapted), 1)
        # Same source_id rate-limited to 1 sample
        v_watch2 = _mix((v_owner, 0.78), (_basis(33), 0.62))
        self.assertEqual(self.vp.maybe_auto_adapt_from_window("l/s1", _entry(v_watch2), {"S01": ["sp-2"]}), [])

        # Rolling cap of AUTO_ADAPT_MAX_SAMPLES never prunes manual enrollment
        for i in range(AUTO_ADAPT_MAX_SAMPLES + 4):
            vec = _mix((v_owner, 0.78), (_basis(60 + i), 0.62))
            self.vp.maybe_auto_adapt_from_window(f"l/cap-{i}", _entry(vec), {"S01": [f"sp-c-{i}"]})
        rows = self.store.db.execute(
            "SELECT source_kind FROM voice_embeddings WHERE profile_id=?", (owner["id"],)
        ).fetchall()
        kinds = [r["source_kind"] for r in rows]
        self.assertEqual(kinds.count("enrollment"), 1)
        self.assertEqual(kinds.count("auto_adapt"), AUTO_ADAPT_MAX_SAMPLES)

        # Rejecting the recording rolls back auto_adapt from that source_id
        src_rej = f"{uuid.uuid4()}/{uuid.uuid4()}"
        v_rej = _mix((v_owner, 0.79), (_basis(90), 0.61))
        _, sp_ids, _ = _seed_mac_source_with_cluster(
            self.store,
            self.vp,
            self.pipeline,
            source_id=src_rej,
            window_id="w-rej",
            cluster_key="w-rej:S01",
            raw_tag="S01",
            speaker_label="我",
            embedding=v_rej,
            recorded_at=time.time() - 100,
            matched_profile_id=owner["id"],
        )
        adapted_rej = self.vp.maybe_auto_adapt_from_window(src_rej, _entry(v_rej), {"S01": sp_ids})
        self.assertEqual(len(adapted_rej), 1)
        self.vp.reject_speaker_match(source_id=src_rej, profile_id=owner["id"], cluster_key="w-rej:S01")
        rem = self.store.db.execute(
            "SELECT COUNT(*) FROM voice_embeddings WHERE profile_id=? AND source_kind='auto_adapt' AND origin_source_id=?",
            (owner["id"], src_rej),
        ).fetchone()[0]
        self.assertEqual(rem, 0)

    def test_recurring_unclaimed_guests_aggregate_preview_dismiss_and_claim(self) -> None:
        # Enrolled owner to verify grey-zone known-speaker guard
        v_owner = _basis(1)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0)

        # Recurring unknown colleague across 2 days + 2 recordings, plus a 3rd short fragment
        v_colleague = _basis(5)
        v_other_guest = _basis(6)
        now = time.time()
        day1 = now - 86400 * 2
        day2 = now - 3600

        src1 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src3 = f"{uuid.uuid4()}/{uuid.uuid4()}"

        _, s1_spans, s1_chunk = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src1, window_id="w1", cluster_key="w1:S02", raw_tag="S02",
            speaker_label="说话人 1", embedding=_mix((v_colleague, 0.96), (_basis(7), 0.20)),
            recorded_at=day1, clean_seconds=4.5, snr_db=20.0,
            span_texts=["这个季度先把声纹自动优化做上线。"],
        )
        # Another speaker in the exact same window must never merge (cannot-link)
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src1, window_id="w1", cluster_key="w1:S03", raw_tag="S03",
            speaker_label="说话人 2", embedding=_mix((v_colleague, 0.85), (v_other_guest, 0.52)),
            recorded_at=day1, clean_seconds=2.2, snr_db=15.0,
            span_texts=["我也同意这个安排。"],
        )
        _, s2_spans, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="w2", cluster_key="w2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_mix((v_colleague, 0.95), (_basis(8), 0.25)),
            recorded_at=day2, clean_seconds=3.8, snr_db=17.0,
            span_texts=["我刚测完真机延迟很低。"],
        )
        # Grey-zone owner fragment (sim ~0.53 to owner) across two recordings must NOT seed a fake guest
        v_grey = _mix((v_owner, 0.53), (_basis(9), 0.848))
        for idx, ts in enumerate((day1, day2)):
            _seed_mac_source_with_cluster(
                self.store, self.vp, self.pipeline,
                source_id=f"{uuid.uuid4()}/{uuid.uuid4()}", window_id=f"wg{idx}",
                cluster_key=f"wg{idx}:S01", raw_tag="S01", speaker_label="说话人 1",
                embedding=v_grey, recorded_at=ts, clean_seconds=3.5, snr_db=14.0,
                span_texts=["噪音比较大的一句话。"],
            )
        # 3rd short fragment of colleague (< GUEST_MIN_CLEAN_SECONDS=1.5) to verify rematch sweep on claim
        _, s3_spans, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src3, window_id="w3", cluster_key="w3:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_mix((v_colleague, 0.94), (_basis(10), 0.30)),
            recorded_at=day2 + 60, clean_seconds=1.1, snr_db=16.0,
            span_texts=["好的。"],
        )

        # Verify SQLite index usage on unmatched cluster scan
        plan_rows = self.store.db.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT source_id, cluster_key FROM session_speaker_clusters
            WHERE matched_profile_id IS NULL AND locked_by_user = 0 AND embedding IS NOT NULL AND updated_at >= 0
            ORDER BY updated_at DESC LIMIT 600
            """
        ).fetchall()
        plan_text = " ".join(str(r[3]) for r in plan_rows)
        self.assertIn("idx_clusters_unmatched_updated", plan_text)

        guests = self.vp.list_unclaimed_guests()
        self.assertEqual(len(guests), 1, guests)
        guest = guests[0]
        self.assertEqual(guest["recording_count"], 2)
        self.assertEqual(guest["day_count"], 2)
        self.assertEqual(guest["cluster_count"], 2)
        self.assertIn("声纹自动优化", guest["sample_excerpt"])
        self.assertIsNotNone(guest["preview_clip"])
        self.assertEqual(guest["preview_clip"]["chunk_id"], s1_chunk)
        self.assertGreater(guest["preview_clip"]["end_us"], guest["preview_clip"]["start_us"])

        # Acoustic cross-day recurrence should make a single-source recurring speaker proposal eligible
        proposal_res = speaker_proposals.propose(
            self.store,
            src1,
            "Alex",
            is_owner=False,
            span_ids=s1_spans,
            scope="selection",
            reason="在会议中提到声纹自动优化",
            importance="recurring",
            benefit="后续会议自动标出 Alex",
        )
        self.assertTrue(proposal_res["eligible_for_question"], proposal_res)

        # Dismissing suppresses the guest from list_unclaimed_guests
        self.vp.dismiss_unclaimed_guest(clusters=guest["clusters"])
        self.assertEqual(self.vp.list_unclaimed_guests(), [])

        # Explicitly claiming later still works, clears matching dismissal, updates all sources + rematches src3!
        rev1_before = self.store.db.execute("SELECT revision FROM sources WHERE id=?", (src1,)).fetchone()["revision"]
        claim = self.vp.claim_unclaimed_guest(
            clusters=guest["clusters"],
            target_name="Alex",
            is_owner=False,
            enroll_voiceprint=True,
            rematch_history=True,
        )
        self.assertTrue(claim["success"])
        self.assertEqual(claim["target_name"], "Alex")
        self.assertEqual(claim["enrolled_samples"], 2)
        self.assertIn(src1, claim["touched_sources"])
        self.assertIn(src2, claim["touched_sources"])
        self.assertIsNotNone(claim["rematch"])
        self.assertIn(src3, claim["rematch"]["touched_sources"])

        rev1_after = self.store.db.execute("SELECT revision FROM sources WHERE id=?", (src1,)).fetchone()["revision"]
        self.assertNotEqual(rev1_before, rev1_after)

        # Verify src3 short span got rematched to Alex
        src3_payload = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src3,)).fetchone()["payload"])
        self.assertEqual(src3_payload["spans"][0]["speaker"], "Alex")
        self.assertEqual(src3_payload["spans"][0]["voice_profile_id"], claim["profile_id"])
        self.assertEqual(self.vp.list_unclaimed_guests(), [])

    def test_http_guest_endpoints_and_route_allowlist(self) -> None:
        for method, path in [
            ("GET", "/context/v1/voiceprints/profiles?include_guests=1"),
            ("GET", "/context/v1/voiceprints/guests"),
            ("GET", "/context/v1/voiceprints/guests?limit=6&min_recordings=2"),
            ("POST", "/context/v1/voiceprints/guests/claim"),
            ("POST", "/context/v1/voiceprints/guests/dismiss"),
        ]:
            self.assertIsNotNone(permitted_route(method, path), f"Route rejected: {method} {path}")

        api_key = "vp-test-key-" + uuid.uuid4().hex
        (self.data_dir / "api-key").write_text(api_key, encoding="utf-8")
        data_port = _free_port()
        connection = {
            "port": _free_port(),
            "base_url": f"http://127.0.0.1:{_free_port()}",
            "data_url": f"http://127.0.0.1:{data_port}",
            "workspace_id": str(uuid.uuid4()),
            "assistant_id": str(uuid.uuid4()),
            "instance_id": str(uuid.uuid4()),
        }
        # Seed recurring guest across two recordings before starting ContextService
        v_guest = _basis(12)
        now = time.time()
        for idx, ts in enumerate((now - 90000, now - 600)):
            _seed_mac_source_with_cluster(
                self.store, self.vp, self.pipeline,
                source_id=f"{uuid.uuid4()}/{uuid.uuid4()}",
                window_id=f"hw{idx}",
                cluster_key=f"hw{idx}:S01",
                raw_tag="S01",
                speaker_label="说话人 1",
                embedding=_mix((v_guest, 0.96), (_basis(13 + idx), 0.22)),
                recorded_at=ts,
                clean_seconds=4.0,
                span_texts=[f"测试常客语音第 {idx + 1} 段。"],
            )

        svc = ContextService(self.data_dir, connection)
        svc.start()
        base = f"http://127.0.0.1:{data_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def _req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            hdrs = {"Authorization": f"Bearer {api_key}"}
            raw = None
            if body is not None:
                hdrs["Content-Type"] = "application/json"
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(base + path, data=raw, headers=hdrs, method=method)
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            # PATCH speech settings toggles auto_adapt_voiceprints
            code, st = _req("PATCH", "/v1/speech/settings", {"auto_adapt_voiceprints": False})
            self.assertEqual(code, 200)
            self.assertFalse(st["auto_adapt_voiceprints"])
            code, st2 = _req("GET", "/v1/speech/settings")
            self.assertEqual(code, 200)
            self.assertFalse(st2["auto_adapt_voiceprints"])

            # Single-RTT roster endpoint returns both profiles and unclaimed_guests
            code, roster = _req("GET", "/v1/voiceprints/profiles?include_guests=1")
            self.assertEqual(code, 200)
            self.assertIn("profiles", roster)
            self.assertEqual(len(roster["unclaimed_guests"]), 1)

            # Standalone guests endpoint matches
            code, guests_resp = _req("GET", "/v1/voiceprints/guests")
            self.assertEqual(code, 200)
            self.assertEqual(len(guests_resp["guests"]), 1)
            guest = guests_resp["guests"][0]

            # Claim via HTTP
            code, claimed = _req(
                "POST",
                "/v1/voiceprints/guests/claim",
                {"clusters": guest["clusters"], "target_name": "Dana", "enroll_voiceprint": True},
            )
            self.assertEqual(code, 200)
            self.assertTrue(claimed["success"])
            self.assertEqual(claimed["target_name"], "Dana")

            code, roster_after = _req("GET", "/v1/voiceprints/profiles?include_guests=1")
            self.assertEqual(code, 200)
            self.assertEqual(len(roster_after["unclaimed_guests"]), 0)
            self.assertTrue(any(p["name"] == "Dana" for p in roster_after["profiles"]))
        finally:
            svc.close()

    def test_cone_mode_auto_adapt_requires_strong_centered_confidence(self) -> None:
        v_owner = _basis(30)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0)
        v_novel = _mix((v_owner, 0.80), (_basis(31), 0.60))

        # High raw score under locked_cone but weak centered_score (<0.50) must be rejected
        weak_cone = {
            "S01": {
                "profile_id": owner["id"],
                "embedding": v_novel,
                "score": 0.80,
                "margin": 0.16,
                "centered_score": 0.38,
                "match_reason": "locked_cone",
                "clean_seconds": 4.5,
                "snr_db": 18.0,
            }
        }
        self.assertEqual(self.vp.maybe_auto_adapt_from_window("l/cone-weak", weak_cone, {"S01": ["sp-1"]}), [])

        # Strong centered_score (>=0.50) + strong margin (>=0.14) passes
        strong_cone = dict(weak_cone)
        strong_cone["S01"] = {**weak_cone["S01"], "centered_score": 0.58}
        self.assertEqual(len(self.vp.maybe_auto_adapt_from_window("l/cone-strong", strong_cone, {"S01": ["sp-2"]})), 1)

    def test_transductive_acoustic_auto_claim_into_known_profile(self) -> None:
        v_alice = _basis(100)
        v_bob = _basis(101)
        alice = self.vp.create_or_update_profile(name="Alice")
        bob = self.vp.create_or_update_profile(name="Bob")
        self.vp.add_sample(alice["id"], v_alice, source_kind="enrollment", clean_seconds=5.0)
        self.vp.add_sample(bob["id"], v_bob, source_kind="enrollment", clean_seconds=5.0)

        # Two noisy far-field recordings of Alice that individually sit below 0.56 (~0.55),
        # sharing a far-field room component with opposite orthogonal noise so their pooled
        # centroid cancels noise (~0.59 >= 0.56) and clusters cleanly (~0.73 >= 0.60).
        room = _basis(104)
        v_far_1 = _mix((v_alice, 0.55), (room, 0.75), (_basis(102), 0.367))
        v_far_2 = _mix((v_alice, 0.55), (room, 0.75), (_basis(102), -0.367))
        self.assertLess(cosine(v_far_1, v_alice), 0.56)
        self.assertLess(cosine(v_far_2, v_alice), 0.56)
        self.assertGreater(cosine(v_far_1, v_far_2), 0.60)

        now = time.time()
        src1 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src1, window_id="tf1", cluster_key="tf1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_far_1, recorded_at=now - 7200,
            clean_seconds=3.5, snr_db=14.0, span_texts=["我在会议室远处说话第一句。"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="tf2", cluster_key="tf2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_far_2, recorded_at=now - 3600,
            clean_seconds=3.5, snr_db=14.0, span_texts=["我在会议室远处说话第二句。"],
        )

        res = self.vp.auto_claim_recurring_voices(auto_claim_enabled=True, auto_adapt_enabled=True)
        self.assertEqual(res["acoustic_claimed_clusters"], 2, res)
        self.assertIn(src1, res["touched_sources"])
        self.assertIn(src2, res["touched_sources"])
        p1 = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src1,)).fetchone()["payload"])
        p2 = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src2,)).fetchone()["payload"])
        self.assertEqual(p1["spans"][0]["speaker"], "Alice")
        self.assertEqual(p2["spans"][0]["speaker"], "Alice")

    def test_cross_recording_semantic_acoustic_consensus_auto_claim_and_rollback(self) -> None:
        # Prepare existing person memory file to verify auto-linking
        people_dir = self.data_dir / "memories" / "people"
        people_dir.mkdir(parents=True, exist_ok=True)
        (people_dir / "李四.md").write_text("# 李四（产品负责）\n\n协作同事。\n", encoding="utf-8")

        v_lisi = _basis(120)
        now = time.time()
        src1 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src3 = f"{uuid.uuid4()}/{uuid.uuid4()}"

        _, sp1, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src1, window_id="ls1", cluster_key="ls1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_mix((v_lisi, 0.96), (_basis(121), 0.25)),
            recorded_at=now - 86400 * 2, clean_seconds=4.2, snr_db=18.0,
            span_texts=["我是李四，这周我跟进发布节奏。"],
        )
        _, sp2, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="ls2", cluster_key="ls2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_mix((v_lisi, 0.95), (_basis(122), 0.28)),
            recorded_at=now - 1800, clean_seconds=3.9, snr_db=17.0,
            span_texts=["李四这边已经验收完毕。"],
        )
        # 3rd short fragment that Dream hasn't proposed yet — should be swept by rematch after auto-claim!
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src3, window_id="ls3", cluster_key="ls3:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_mix((v_lisi, 0.94), (_basis(123), 0.31)),
            recorded_at=now - 600, clean_seconds=1.1, snr_db=16.0,
            span_texts=["收到。"],
        )

        # Single recording proposal stays pending (no hasty auto-claim from one turn)
        p1 = speaker_proposals.propose(
            self.store, src1, "李四", is_owner=False, span_ids=sp1, scope="selection",
            reason="自报姓名李四", importance="recurring", benefit="自动识别李四",
        )
        self.assertEqual(p1["state"], "pending")

        # Second independent recording proposal + matching 192-d voiceprint triggers automatic claim!
        p2 = speaker_proposals.propose(
            self.store, src2, "李四", is_owner=False, span_ids=sp2, scope="selection",
            reason="第二次会议中确认为李四", importance="recurring", benefit="自动识别李四",
        )
        self.assertEqual(p2["state"], "auto_applied", p2)
        self.assertTrue(p2.get("auto_claimed"))
        self.assertFalse(p2.get("eligible_for_question"))

        prof = self.vp.find_profile_by_name("李四")
        self.assertIsNotNone(prof)
        self.assertTrue(prof["auto_claimed"])
        self.assertEqual(prof["memory_file"], "people/李四.md")
        self.assertEqual(self.vp.list_unclaimed_guests(), [])
        # Chat should not ask about already auto_applied proposals
        self.assertIsNone(speaker_proposals.next_question(self.store))

        # Verify all 3 recordings (including short fragment src3) are labeled 李四
        for sid in (src1, src2, src3):
            pl = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (sid,)).fetchone()["payload"])
            self.assertEqual(pl["spans"][0]["speaker"], "李四")

        # Rollback check: rejecting src1 removes its auto_claim sample and strips the label
        self.vp.reject_speaker_match(source_id=src1, profile_id=prof["id"], cluster_key="ls1:S01")
        rem = self.store.db.execute(
            "SELECT COUNT(*) FROM voice_embeddings WHERE profile_id=? AND source_kind='auto_claim' AND origin_source_id=?",
            (prof["id"], src1),
        ).fetchone()[0]
        self.assertEqual(rem, 0)

        # Negative acoustic check: two orthogonal voices both proposed as "王五" must NOT auto-claim!
        src_w1 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src_w2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _, sp_w1, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_w1, window_id="ww1", cluster_key="ww1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_basis(140), recorded_at=now - 86400,
            clean_seconds=4.0, span_texts=["王五一号。"],
        )
        _, sp_w2, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_w2, window_id="ww2", cluster_key="ww2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_basis(141), recorded_at=now - 500,
            clean_seconds=4.0, span_texts=["王五二号。"],
        )
        pw1 = speaker_proposals.propose(
            self.store, src_w1, "王五", is_owner=False, span_ids=sp_w1, scope="selection",
            reason="疑似王五", importance="recurring", benefit="识别王五",
        )
        pw2 = speaker_proposals.propose(
            self.store, src_w2, "王五", is_owner=False, span_ids=sp_w2, scope="selection",
            reason="疑似王五", importance="recurring", benefit="识别王五",
        )
        self.assertEqual(pw1["state"], "pending")
        self.assertEqual(pw2["state"], "pending")
        self.assertIsNone(self.vp.find_profile_by_name("王五"))

    def test_chat_proposal_decide_syncs_mac_voiceprint_and_skips_named_overrides_in_guests(self) -> None:
        v_zhao = _basis(150)
        now = time.time()
        src1 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _, sp1, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src1, window_id="zh1", cluster_key="zh1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_mix((v_zhao, 0.97), (_basis(151), 0.22)),
            recorded_at=now - 86400, clean_seconds=4.0, span_texts=["我是赵六，下周对齐。"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="zh2", cluster_key="zh2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=_mix((v_zhao, 0.96), (_basis(152), 0.26)),
            recorded_at=now - 1000, clean_seconds=3.8, span_texts=["好的下周见。"],
        )

        # Before confirmation, user explicitly naming src1's span via override excludes src1 from unclaimed guests
        prop = speaker_proposals.propose(
            self.store, src1, "赵六", is_owner=False, span_ids=sp1, scope="selection",
            reason="自报姓名赵六", importance="task", benefit="明确下周对齐负责人",
        )
        self.assertEqual(prop["state"], "pending")
        with self.store.write():
            self.store.db.execute("UPDATE speaker_proposals SET delivered=? WHERE id=?", (now - 10, prop["proposal_id"]))
        decided = speaker_proposals.decide(self.store, prop["proposal_id"], True, "op-zhao-1")
        self.assertEqual(decided["state"], "applied")
        self.assertTrue(decided.get("mac_voiceprint_enrolled"))

        # Confirming in chat enrolled Mac voiceprint AND automatically rematched src2!
        prof = self.vp.find_profile_by_name("赵六")
        self.assertIsNotNone(prof)
        self.assertFalse(prof["auto_claimed"])  # user-confirmed, not auto-claimed
        p2 = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src2,)).fetchone()["payload"])
        self.assertEqual(p2["spans"][0]["speaker"], "赵六")
        self.assertEqual(self.vp.list_unclaimed_guests(), [])

    def test_session_track_pooling_rescues_borderline_low_snr_windows(self) -> None:
        v_owner = _basis(160)
        v_bob = _basis(161)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        bob = self.vp.create_or_update_profile(name="Bob", is_owner=False)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)
        self.vp.add_sample(bob["id"], v_bob, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        # Two windows in the same recording where each single clip is below 0.56 (dot ≈ 0.53)
        # due to opposite transient noise, while sharing >= 0.64 similarity so pooling cancels noise -> ~0.584.
        v1 = _mix((v_owner, 0.53), (_basis(162), 0.7366), (_basis(163), 0.42))
        v2 = _mix((v_owner, 0.53), (_basis(162), 0.7366), (_basis(163), -0.42))
        self.assertLess(cosine(v1, v_owner), 0.56)
        self.assertLess(cosine(v2, v_owner), 0.56)
        self.assertGreaterEqual(cosine(v1, v2), 0.62)

        now = time.time()
        src = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src, window_id="pw1", cluster_key="pw1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v1, recorded_at=now - 180,
            clean_seconds=4.0, snr_db=11.0, span_texts=["第一段远场偏噪语音。"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src, window_id="pw2", cluster_key="pw2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v2, recorded_at=now - 60,
            clean_seconds=4.5, snr_db=15.0, span_texts=["第二段同场连续发言。"],
        )

        # Single-cluster match fails on both, then unified rematch_history(source_ids=[src]) rescues both windows!
        self.assertFalse(self.vp.match_embedding(v1)["matched"])
        self.assertFalse(self.vp.match_embedding(v2)["matched"])

        res = self.vp.rematch_history(source_ids=[src])
        self.assertEqual(res["pooled_rescued_clusters"], 2)
        self.assertEqual(res["updated_clusters"], 2)
        self.assertEqual(res["updated_spans"], 2)

        rows = self.store.db.execute(
            "SELECT cluster_key, matched_profile_id, matched_name FROM session_speaker_clusters WHERE source_id=? ORDER BY cluster_key",
            (src,),
        ).fetchall()
        self.assertEqual([(r["cluster_key"], r["matched_profile_id"], r["matched_name"]) for r in rows], [
            ("pw1:S01", owner["id"], "我"),
            ("pw2:S01", owner["id"], "我"),
        ])
        ov_reasons = [
            r["reason"]
            for r in self.store.db.execute(
                "SELECT reason FROM span_speaker_overrides WHERE source_id=?", (src,)
            ).fetchall()
        ]
        self.assertTrue(ov_reasons and all(r.startswith("Voiceprint session pool") for r in ov_reasons))
        payload = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src,)).fetchone()["payload"])
        self.assertEqual([sp["speaker"] for sp in payload["spans"]], ["我", "我"])
        self.assertEqual([sp.get("voice_profile_id") for sp in payload["spans"]], [owner["id"], owner["id"]])

    def test_session_track_pooling_respects_cannot_link_within_same_window(self) -> None:
        v_owner = _basis(170)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        v1 = _mix((v_owner, 0.53), (_basis(171), 0.7366), (_basis(172), 0.42))
        v2 = _mix((v_owner, 0.53), (_basis(171), 0.7366), (_basis(172), -0.42))

        # 1. Pure helper check: same (source, window, half) must NEVER merge even when cosine >= 0.62
        tracks = cluster_session_tracks([
            SessionClusterItem(
                source_id="s1", cluster_key="same_win:S01", window_id="same_win", half="B1",
                vec=v1, cluster_vec=v1, weight=4.0, clean_seconds=4.0, snr_db=15.0, span_ids=[],
            ),
            SessionClusterItem(
                source_id="s1", cluster_key="same_win:S02", window_id="same_win", half="B1",
                vec=v2, cluster_vec=v2, weight=4.0, clean_seconds=4.0, snr_db=15.0, span_ids=[],
            ),
        ])
        self.assertEqual(tracks, [])

        # 2. DB check: two borderline tags in the SAME window half must NOT pool or lock
        now = time.time()
        src = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src, window_id="clw1", cluster_key="clw1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v1, recorded_at=now - 120,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src, window_id="clw1", cluster_key="clw1:S02", raw_tag="S02",
            speaker_label="说话人 2", embedding=v2, recorded_at=now - 110,
        )
        res = self.vp.rematch_history(source_ids=[src])
        self.assertEqual(res["updated_clusters"], 0)

        # 3. Conflict with already-locked profile in one window drops conflicted member;
        #    with <2 non-conflicting members remaining, the track must NOT lock.
        src2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="cw1", cluster_key="cw1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v1, recorded_at=now - 180,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="cw2", cluster_key="cw2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v2, recorded_at=now - 60,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="cw2", cluster_key="cw2:S02", raw_tag="S02",
            speaker_label="我", embedding=v_owner, recorded_at=now - 55,
            matched_profile_id=owner["id"],
        )
        res2 = self.vp.rematch_history(source_ids=[src2])
        self.assertEqual(res2["updated_clusters"], 0)

    def test_session_track_pooling_respects_rejections_and_rematch_history_filter(self) -> None:
        v_owner = _basis(180)
        v_bob = _basis(181)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        bob = self.vp.create_or_update_profile(name="Bob", is_owner=False)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)
        self.vp.add_sample(bob["id"], v_bob, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        v1 = _mix((v_owner, 0.53), (_basis(182), 0.7366), (_basis(183), 0.42))
        v2 = _mix((v_owner, 0.53), (_basis(182), 0.7366), (_basis(183), -0.42))
        now = time.time()
        src = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src, window_id="rh1", cluster_key="rh1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v1, recorded_at=now - 180,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src, window_id="rh2", cluster_key="rh2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v2, recorded_at=now - 60,
        )

        # Filtering rematch_history to Bob only must NOT rescue Owner's pooled track
        r_bob = self.vp.rematch_history(profile_ids=[bob["id"]])
        self.assertEqual(r_bob["pooled_rescued_clusters"], 0)
        self.assertEqual(r_bob["updated_clusters"], 0)

        # Filtering to Owner DOES rescue both clusters via Pass 2 session pooling
        r_owner = self.vp.rematch_history(profile_ids=[owner["id"]])
        self.assertEqual(r_owner["pooled_rescued_clusters"], 2)
        self.assertEqual(r_owner["updated_clusters"], 2)

        # Rejecting rh1:S01 for Owner clears its match and adds a voice_rejection;
        # subsequent rematch_history must NOT re-lock the rejected cluster!
        self.vp.reject_speaker_match(source_id=src, profile_id=owner["id"], cluster_key="rh1:S01")
        # Also clear rh2:S01 back to unmatched to verify rh1:S01 stays rejected
        with self.store.write():
            self.store.db.execute(
                "UPDATE session_speaker_clusters SET matched_profile_id=NULL, matched_name='说话人 1' WHERE source_id=? AND cluster_key='rh2:S01'",
                (src,),
            )
        r_after = self.vp.rematch_history(source_ids=[src])
        self.assertEqual(r_after["updated_clusters"], 0)

        # Pass 1 direct rematch must also honor exact (profile_id, source_id, cluster_key) rejections
        src_direct = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_direct, window_id="dr1", cluster_key="dr1:S01", raw_tag="S01",
            speaker_label="我", embedding=v_owner, recorded_at=now - 30,
            matched_profile_id=owner["id"],
        )
        self.vp.reject_speaker_match(source_id=src_direct, profile_id=owner["id"], cluster_key="dr1:S01")
        # Remove the generic embedding veto by replacing it with a cluster-key-only rejection row
        # (simulates exact cluster rejection when another sample raises direct similarity).
        with self.store.write():
            self.store.db.execute(
                "UPDATE voice_rejections SET embedding=? WHERE source_id=? AND cluster_key='dr1:S01'",
                (pack_embedding(_basis(184)), src_direct),
            )
        r_direct = self.vp.rematch_history(source_ids=[src_direct])
        self.assertEqual(r_direct["updated_clusters"], 0)

    def test_session_track_pooling_anchored_by_locked_window_rescues_far_field_and_blocks_impure_track(self) -> None:
        v_owner = _basis(188)
        v_bob = _basis(189)
        v_room = _basis(190)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        bob = self.vp.create_or_update_profile(name="Bob", is_owner=False)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)
        self.vp.add_sample(bob["id"], v_bob, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        # Window 1: Owner in reverberant room, clearly above 0.56 (~0.70) so already locked.
        v_anchor = _mix((v_owner, 0.70), (v_room, 0.714))
        # Window 2: Owner walked further away — direct cosine with Owner drops to ~0.46 (<0.56),
        # but shares strong same-room acoustic similarity (~0.94) with Window 1's locked anchor!
        v_far = _mix((v_owner, 0.46), (v_room, 0.888))
        self.assertTrue(self.vp.match_embedding(v_anchor)["matched"])
        self.assertFalse(self.vp.match_embedding(v_far)["matched"])
        self.assertGreaterEqual(cosine(v_anchor, v_far), 0.62)

        now = time.time()
        src = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src, window_id="aw1", cluster_key="aw1:S01", raw_tag="S01",
            speaker_label="我", embedding=v_anchor, recorded_at=now - 180,
            clean_seconds=5.0, snr_db=19.0, matched_profile_id=owner["id"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src, window_id="aw2", cluster_key="aw2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_far, recorded_at=now - 60,
            clean_seconds=3.5, snr_db=10.5, span_texts=["走远后在房间另一头说的话。"],
        )

        res = self.vp.rematch_history(source_ids=[src])
        self.assertEqual(res["pooled_rescued_clusters"], 1)
        self.assertEqual(res["updated_clusters"], 1)
        self.assertEqual(res["updated_spans"], 1)
        row = self.store.db.execute(
            "SELECT matched_profile_id, matched_name FROM session_speaker_clusters WHERE source_id=? AND cluster_key='aw2:S01'",
            (src,),
        ).fetchone()
        self.assertEqual((row["matched_profile_id"], row["matched_name"]), (owner["id"], "我"))

        # Impure track check: if two different locked profiles fall into one track, must NOT rescue!
        # Use asymmetric weights and an Owner-leaning bridge so `tr.centroid` passes `match_embedding`
        # with large margin and `v_bridge` passes `_is_track_member_eligible` — proving ONLY the
        # `len(anchor_pids) > 1` purity guard blocks the rescue.
        src_impure = f"{uuid.uuid4()}/{uuid.uuid4()}"
        v_i1 = _mix((v_owner, 0.64), (v_room, 0.7684))
        v_i2 = _mix((v_bob, 0.58), (v_room, 0.8146))
        v_bridge = _mix((v_owner, 0.52), (v_bob, 0.44), (v_room, 0.732))
        self.assertGreaterEqual(cosine(v_i1, v_i2), 0.62)
        self.assertFalse(self.vp.match_embedding(v_bridge)["matched"])
        # Verify the impure track's pooled centroid genuinely matches Owner on its own:
        impure_tracks = cluster_session_tracks([
            SessionClusterItem(
                source_id=src_impure, cluster_key="iw1:S01", window_id="iw1", half="B1",
                vec=v_i1, cluster_vec=v_i1, weight=_session_pool_weight(6.0, 22.0),
                clean_seconds=6.0, snr_db=22.0, span_ids=[], matched_profile_id=owner["id"], is_anchor=True,
            ),
            SessionClusterItem(
                source_id=src_impure, cluster_key="iw2:S01", window_id="iw2", half="B1",
                vec=v_i2, cluster_vec=v_i2, weight=_session_pool_weight(1.5, 8.0),
                clean_seconds=1.5, snr_db=8.0, span_ids=[], matched_profile_id=bob["id"], is_anchor=True,
            ),
            SessionClusterItem(
                source_id=src_impure, cluster_key="iw3:S01", window_id="iw3", half="B1",
                vec=v_bridge, cluster_vec=v_bridge, weight=_session_pool_weight(2.0, 10.0),
                clean_seconds=2.0, snr_db=10.0, span_ids=[], is_unmatched=True,
            ),
        ])
        self.assertEqual(len(impure_tracks), 1)
        self.assertTrue(self.vp.match_embedding(impure_tracks[0].centroid)["matched"])
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_impure, window_id="iw1", cluster_key="iw1:S01", raw_tag="S01",
            speaker_label="我", embedding=v_i1, recorded_at=now - 180,
            clean_seconds=6.0, snr_db=22.0, matched_profile_id=owner["id"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_impure, window_id="iw2", cluster_key="iw2:S01", raw_tag="S01",
            speaker_label="Bob", embedding=v_i2, recorded_at=now - 120,
            clean_seconds=1.5, snr_db=8.0, matched_profile_id=bob["id"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_impure, window_id="iw3", cluster_key="iw3:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_bridge, recorded_at=now - 60,
            clean_seconds=2.0, snr_db=10.0,
        )
        res_impure = self.vp.rematch_history(source_ids=[src_impure])
        self.assertEqual(res_impure["updated_clusters"], 0)

    def test_live_window_commit_session_pool_resolves_before_sync_and_retroactively_promotes_prior(self) -> None:
        v_owner = _basis(10)
        v_room = _basis(11)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        now = time.time()

        # Case A: Window 1 already locked (anchor); incoming Window 2 is borderline far-field.
        # Incoming tag resolves directly via session track BEFORE sync_source -> single version bump,
        # no retroactive promotion, and NO auto_adapt sample added from `locked_session_pool`
        # even when pooled score >= 0.68, margin >= 0.12, clean_seconds >= 3.0, snr_db >= 10.0!
        lib_a, sess_a = str(uuid.uuid4()), str(uuid.uuid4())
        src_a = f"{lib_a}/{sess_a}"
        v_anchor = _mix((v_owner, 0.86), (v_room, 0.51))
        v_far = _mix((v_owner, 0.52), (v_room, 0.854))
        self.assertFalse(self.vp.match_embedding(v_far)["matched"])
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_a, window_id="la1", cluster_key="la1:S01", raw_tag="S01",
            speaker_label="我", embedding=v_anchor, recorded_at=now - 180,
            clean_seconds=6.0, snr_db=22.0, matched_profile_id=owner["id"],
        )
        v_before_a = int(self.store.db.execute("SELECT version FROM sources WHERE id=?", (src_a,)).fetchone()["version"])

        retro_a: list = []
        resolved_a = self.vp.resolve_window_speakers(
            source_id=src_a,
            window_id="la2",
            speaker_embeddings=[
                {"speaker_tag": "S01", "embedding": v_far, "clean_seconds": 3.5, "snr_db": 11.0},
            ],
            retroactive_out=retro_a,
        )
        self.assertEqual(resolved_a["S01"]["profile_id"], owner["id"])
        self.assertEqual(resolved_a["S01"]["label"], "我")
        self.assertEqual(resolved_a["S01"]["match_reason"], "locked_session_pool")
        self.assertGreaterEqual(resolved_a["S01"]["score"], 0.68)
        self.assertGreaterEqual(resolved_a["S01"]["margin"], 0.12)
        self.assertEqual(retro_a, [])

        cid_a2 = str(uuid.uuid4())
        spid_a2 = str(uuid.uuid4())
        with self.store.write():
            self.store.db.execute(
                """
                INSERT INTO transcription_windows(
                    window_id, source_id, library_id, session_id, chunk_ids, start_at, end_at, status, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                ("la2", src_a, lib_a, sess_a, json.dumps([cid_a2]), now - 60, now, "processing", now),
            )
            self.store.db.execute(
                """
                INSERT INTO audio_chunks(
                    chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                    recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate,
                    sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals,
                    transcription_status, window_id, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid_a2, lib_a, sess_a, src_a, "dev-a", 2, now - 60, 60.0, 28800,
                    "watch", "m4a", 16000, "sha-a2", 1024, f"audio/test/{cid_a2}.m4a",
                    "speech", 10.0, "[]", "processing", "la2", now, now,
                ),
            )
        sync_a = self.pipeline._commit_window_to_source(
            source_id=src_a,
            library_id=lib_a,
            session_id=sess_a,
            device_id=str(self.store.db.execute("SELECT owner FROM sources WHERE id=?", (src_a,)).fetchone()["owner"]),
            window_id="la2",
            window_start=now - 60,
            window_end=now,
            new_spans=[{
                "id": spid_a2, "chunk_id": cid_a2, "recorded_at": now - 55, "end_at": now - 50,
                "text": "[我] 走远后说的一句话。", "speaker": "我", "is_owner": True,
                "voice_profile_id": owner["id"], "cluster_key": "la2:S01", "timezone_offset": 28800,
            }],
            resolved_speakers=resolved_a,
            tag_span_ids={"S01": [spid_a2]},
            chunk_ids=[cid_a2],
            raw_text="走远后说的一句话。",
            duration_sec=60.0,
            elapsed_sec=0.5,
            auto_adapt_enabled=True,
            auto_claim_enabled=False,
            retroactive_rescues=retro_a,
        )
        src_row_a = self.store.db.execute("SELECT version, revision, payload FROM sources WHERE id=?", (src_a,)).fetchone()
        # Exactly one version bump (no redundant double-write!)
        self.assertEqual(int(src_row_a["version"]), v_before_a + 1)
        self.assertEqual(sync_a["source_revision"], src_row_a["revision"])
        # Borderline pooled clip must NOT feed online `auto_adapt`
        adapt_cnt = self.store.db.execute(
            "SELECT COUNT(*) AS c FROM voice_embeddings WHERE profile_id=? AND source_kind='auto_adapt'",
            (owner["id"],),
        ).fetchone()["c"]
        self.assertEqual(adapt_cnt, 0)

        # Case B: Window 1 arrived earlier as unmatched borderline ("说话人 1"); Window 2 arrives
        # and pools with Window 1 -> incoming Window 2 resolves directly AND Window 1 is atomically
        # promoted inside the same commit transaction with refreshed `sync_res["source_revision"]`.
        lib_b, sess_b = str(uuid.uuid4()), str(uuid.uuid4())
        src_b = f"{lib_b}/{sess_b}"
        v1 = _mix((v_owner, 0.53), (_basis(12), 0.7366), (_basis(13), 0.42))
        v2 = _mix((v_owner, 0.53), (_basis(12), 0.7366), (_basis(13), -0.42))
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_b, window_id="lb1", cluster_key="lb1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v1, recorded_at=now - 180,
            clean_seconds=4.5, snr_db=14.0, span_texts=["第一段边界低信噪比发言。"],
        )
        retro_b: list = []
        resolved_b = self.vp.resolve_window_speakers(
            source_id=src_b,
            window_id="lb2",
            speaker_embeddings=[
                {"speaker_tag": "S01", "embedding": v2, "clean_seconds": 5.0, "snr_db": 18.0},
            ],
            retroactive_out=retro_b,
        )
        self.assertEqual(resolved_b["S01"]["profile_id"], owner["id"])
        self.assertEqual(resolved_b["S01"]["match_reason"], "locked_session_pool")
        self.assertEqual(len(retro_b), 1)
        self.assertEqual(retro_b[0].cluster_key, "lb1:S01")

        cid_b2 = str(uuid.uuid4())
        spid_b2 = str(uuid.uuid4())
        with self.store.write():
            self.store.db.execute(
                """
                INSERT INTO transcription_windows(
                    window_id, source_id, library_id, session_id, chunk_ids, start_at, end_at, status, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                ("lb2", src_b, lib_b, sess_b, json.dumps([cid_b2]), now - 60, now, "processing", now),
            )
            self.store.db.execute(
                """
                INSERT INTO audio_chunks(
                    chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                    recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate,
                    sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals,
                    transcription_status, window_id, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid_b2, lib_b, sess_b, src_b, "dev-b", 2, now - 60, 60.0, 28800,
                    "watch", "m4a", 16000, "sha-b2", 1024, f"audio/test/{cid_b2}.m4a",
                    "speech", 10.0, "[]", "processing", "lb2", now, now,
                ),
            )
        sync_b = self.pipeline._commit_window_to_source(
            source_id=src_b,
            library_id=lib_b,
            session_id=sess_b,
            device_id=str(self.store.db.execute("SELECT owner FROM sources WHERE id=?", (src_b,)).fetchone()["owner"]),
            window_id="lb2",
            window_start=now - 60,
            window_end=now,
            new_spans=[{
                "id": spid_b2, "chunk_id": cid_b2, "recorded_at": now - 55, "end_at": now - 50,
                "text": "[我] 第二段汇总触发追溯升级。", "speaker": "我", "is_owner": True,
                "voice_profile_id": owner["id"], "cluster_key": "lb2:S01", "timezone_offset": 28800,
            }],
            resolved_speakers=resolved_b,
            tag_span_ids={"S01": [spid_b2]},
            chunk_ids=[cid_b2],
            raw_text="第二段汇总触发追溯升级。",
            duration_sec=60.0,
            elapsed_sec=0.5,
            auto_adapt_enabled=True,
            auto_claim_enabled=False,
            retroactive_rescues=retro_b,
        )
        src_row_b = self.store.db.execute("SELECT revision, payload FROM sources WHERE id=?", (src_b,)).fetchone()
        # Returned revision matches the refreshed DB revision (never stale!)
        self.assertEqual(sync_b["source_revision"], src_row_b["revision"])
        self.assertEqual(sync_b["revision"], self.store.revision)
        payload_b = json.loads(src_row_b["payload"])
        self.assertEqual([sp["speaker"] for sp in payload_b["spans"]], ["我", "我"])
        self.assertEqual([sp.get("voice_profile_id") for sp in payload_b["spans"]], [owner["id"], owner["id"]])
        lb1_row = self.store.db.execute(
            "SELECT matched_profile_id, matched_name FROM session_speaker_clusters WHERE source_id=? AND cluster_key='lb1:S01'",
            (src_b,),
        ).fetchone()
        self.assertEqual((lb1_row["matched_profile_id"], lb1_row["matched_name"]), (owner["id"], "我"))

    def test_manual_span_overrides_never_clobbered_by_rematch_session_pool_or_auto_claim(self) -> None:
        v_owner = _basis(20)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        now = time.time()
        # 1. Pass 1 direct rematch must preserve a manual selection override (`locked_by_user=0` on cluster)
        #    INCLUDING when the manual reason starts with lowercase "voiceprint" (case-sensitive GLOB check),
        #    AND must NOT stamp the cluster's `voice_profile_id` onto the manually overridden span!
        src1 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _, spans1, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src1, window_id="m1", cluster_key="m1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_owner, recorded_at=now - 300,
            span_texts=["这一句被用户手动改成外部嘉宾。", "这一句保持自动识别。"],
        )
        self.vp.bind_transcript_speaker(
            source_id=src1, span_ids=[spans1[0]], target_name="外部嘉宾",
            enroll_voiceprint=False, rematch_history=False, scope="selection",
            reason="voiceprint manual fix by user",
        )
        res1 = self.vp.rematch_history(source_ids=[src1])
        self.assertEqual(res1["updated_clusters"], 1)
        self.assertEqual(res1["updated_spans"], 1)  # Only spans1[1] updated; spans1[0] preserved!
        p1 = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src1,)).fetchone()["payload"])
        by_id1 = {sp["id"]: sp for sp in p1["spans"]}
        self.assertEqual(by_id1[spans1[0]]["speaker"], "外部嘉宾")
        self.assertIsNone(by_id1[spans1[0]].get("voice_profile_id"))
        self.assertEqual(by_id1[spans1[1]]["speaker"], "我")
        self.assertEqual(by_id1[spans1[1]].get("voice_profile_id"), owner["id"])

        # 2. Pass 2 session track pooling must preserve manual selection overrides AND keep voice_profile_id=None
        v1 = _mix((v_owner, 0.53), (_basis(21), 0.7366), (_basis(22), 0.42))
        v2 = _mix((v_owner, 0.53), (_basis(21), 0.7366), (_basis(22), -0.42))
        src2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _, spans2a, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="mp1", cluster_key="mp1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v1, recorded_at=now - 180,
            span_texts=["手动指定的句子。", "未覆盖的句子。"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src2, window_id="mp2", cluster_key="mp2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v2, recorded_at=now - 60,
            span_texts=["第二窗口。"],
        )
        self.vp.bind_transcript_speaker(
            source_id=src2, span_ids=[spans2a[0]], target_name="手动嘉宾",
            enroll_voiceprint=False, rematch_history=False, scope="selection",
            reason="User manual correction",
        )
        res2 = self.vp.rematch_history(source_ids=[src2])
        self.assertEqual(res2["pooled_rescued_clusters"], 2)
        p2 = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src2,)).fetchone()["payload"])
        by_id2 = {sp["id"]: sp for sp in p2["spans"]}
        self.assertEqual(by_id2[spans2a[0]]["speaker"], "手动嘉宾")
        self.assertIsNone(by_id2[spans2a[0]].get("voice_profile_id"))
        self.assertEqual(by_id2[spans2a[1]]["speaker"], "我")
        self.assertEqual(by_id2[spans2a[1]].get("voice_profile_id"), owner["id"])

        # 3. `auto_claim_recurring_voices` Pass 1 must also preserve manual selection overrides
        src3a = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src3b = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _, spans3a, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src3a, window_id="ac1", cluster_key="ac1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v1, recorded_at=now - 240,
            clean_seconds=4.0, span_texts=["跨录音手动覆盖句。", "跨录音自动句。"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src3b, window_id="ac2", cluster_key="ac2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v2, recorded_at=now - 120,
            clean_seconds=4.0, span_texts=["跨录音第二句。"],
        )
        self.vp.bind_transcript_speaker(
            source_id=src3a, span_ids=[spans3a[0]], target_name="特邀嘉宾",
            enroll_voiceprint=False, rematch_history=False, scope="selection",
            reason="User manual correction",
        )
        ac_res = self.vp.auto_claim_recurring_voices(auto_adapt_enabled=False, auto_claim_enabled=True)
        self.assertGreaterEqual(ac_res["acoustic_claimed_clusters"], 2)
        p3 = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src3a,)).fetchone()["payload"])
        by_id3 = {sp["id"]: sp for sp in p3["spans"]}
        self.assertEqual(by_id3[spans3a[0]]["speaker"], "特邀嘉宾")
        self.assertIsNone(by_id3[spans3a[0]].get("voice_profile_id"))
        self.assertEqual(by_id3[spans3a[1]]["speaker"], "我")
        self.assertEqual(by_id3[spans3a[1]].get("voice_profile_id"), owner["id"])

        # 4. Profile rename (`Voice profile renamed`) followed by rematch to a newly enrolled better-matching
        #    profile MUST update the renamed override cleanly without speaker/voice_profile_id split-brain.
        v_bob = _basis(23)
        v_near_bob = _mix((v_owner, 0.60), (v_bob, 0.80))
        src4 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _, spans4, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src4, window_id="rn1", cluster_key="rn1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_near_bob, recorded_at=now - 90,
            span_texts=["重命名后再重匹配测试。"],
        )
        self.vp.rematch_history(source_ids=[src4])
        # Rename Owner profile -> writes `reason='Voice profile renamed'` on rn1:S01 spans
        self.vp.create_or_update_profile(profile_id=owner["id"], name="我改名了", is_owner=True)
        # Now enroll Bob (who matches v_near_bob at 0.80 >> 0.60) and rematch!
        bob = self.vp.create_or_update_profile(name="Bob", is_owner=False)
        self.vp.add_sample(bob["id"], v_bob, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)
        res4 = self.vp.rematch_history(source_ids=[src4])
        self.assertEqual(res4["updated_clusters"], 1)
        self.assertEqual(res4["updated_spans"], 1)
        p4 = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src4,)).fetchone()["payload"])
        self.assertEqual(p4["spans"][0]["speaker"], "Bob")
        self.assertEqual(p4["spans"][0].get("voice_profile_id"), bob["id"])

    def test_session_track_pooling_defends_against_reverb_cone_rejections_weak_anchors_and_filter_cannot_link(self) -> None:
        now = time.time()

        # 0. Strictly monotonic `_session_pool_weight` for low/negative SNR and zero clean_seconds
        self.assertLessEqual(_session_pool_weight(4.0, -5.0), _session_pool_weight(4.0, 0.0))
        self.assertLess(_session_pool_weight(4.0, 0.0), _session_pool_weight(4.0, 15.0))
        self.assertLess(_session_pool_weight(0.0, 10.0), _session_pool_weight(2.0, 10.0))

        # 1. Shared room reverberation with active `VoiceprintCone`:
        #    3 enrolled speakers share heavy `v_room`, activating `VoiceprintCone`.
        #    (a) Orthogonal stranger in the SAME room shares raw cosine >= 0.72 with Owner's anchor,
        #        but cone-centered clustering & per-member cone floor must NOT merge/lock the stranger!
        #    (b) `auto_claim_recurring_voices` Pass 1 must ALSO refuse to merge/lock/adapt the stranger!
        #    (c) `list_unclaimed_guests` must NOT merge two distinct orthogonal strangers in the same room!
        #    (d) Positive cone pooling: two borderline Owner clips in the same cone DO pool and rescue!
        v_room = _basis(30)
        e_owner, e_bob, e_carol = _basis(31), _basis(32), _basis(33)
        e_stranger1, e_stranger2 = _basis(34), _basis(35)
        p_owner = _mix((v_room, 0.85), (e_owner, 0.527))
        p_bob = _mix((v_room, 0.85), (e_bob, 0.527))
        p_carol = _mix((v_room, 0.85), (e_carol, 0.527))
        v_stranger1 = _mix((v_room, 0.85), (e_stranger1, 0.527))
        v_stranger2 = _mix((v_room, 0.85), (e_stranger2, 0.527))
        self.assertGreaterEqual(cosine(p_owner, v_stranger1), 0.70)  # High raw room overlap!
        self.assertGreaterEqual(cosine(v_stranger1, v_stranger2), 0.70)

        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        bob = self.vp.create_or_update_profile(name="Bob", is_owner=False)
        carol = self.vp.create_or_update_profile(name="Carol", is_owner=False)
        self.vp.add_sample(owner["id"], p_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=20.0)
        self.vp.add_sample(bob["id"], p_bob, source_kind="enrollment", clean_seconds=5.0, snr_db=20.0)
        self.vp.add_sample(carol["id"], p_carol, source_kind="enrollment", clean_seconds=5.0, snr_db=20.0)
        protos = self.vp._load_profile_prototypes()
        cone = protos[0]["cone"]
        self.assertIsNotNone(cone)

        # (a) Anchored session pool must NOT lock orthogonal stranger
        src_cone = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_cone, window_id="cn1", cluster_key="cn1:S01", raw_tag="S01",
            speaker_label="我", embedding=p_owner, recorded_at=now - 180,
            clean_seconds=6.0, snr_db=22.0, matched_profile_id=owner["id"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_cone, window_id="cn2", cluster_key="cn2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_stranger1, recorded_at=now - 60,
            clean_seconds=5.0, snr_db=18.0,
        )
        res_cone = self.vp.rematch_history(source_ids=[src_cone])
        self.assertEqual(res_cone["updated_clusters"], 0)

        # (b) `auto_claim_recurring_voices` Pass 1 under active cone: two borderline Owner clips +
        #     an orthogonal stranger sharing v_room (with highest duration/SNR!) must rescue ONLY
        #     the Owner clips and NEVER lock or auto-adapt the stranger!
        v_own_c1 = _mix((v_room, 0.85), (e_owner, 0.19), (_basis(36), 0.38), (_basis(37), 0.19))
        v_own_c2 = _mix((v_room, 0.85), (e_owner, 0.19), (_basis(36), 0.38), (_basis(37), -0.19))
        self.assertFalse(self.vp.match_embedding(v_own_c1)["matched"])
        self.assertFalse(self.vp.match_embedding(v_own_c2)["matched"])
        self.assertGreaterEqual(cosine(cone.center(v_own_c1), cone.center(v_own_c2)), 0.62)

        src_ac_cone1 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src_ac_cone2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_ac_cone1, window_id="acc1", cluster_key="acc1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_own_c1, recorded_at=now - 300,
            clean_seconds=4.0, snr_db=14.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_ac_cone2, window_id="acc2", cluster_key="acc2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_own_c2, recorded_at=now - 240,
            clean_seconds=4.0, snr_db=14.0,
        )
        ac_cone = self.vp.auto_claim_recurring_voices(auto_adapt_enabled=True, auto_claim_enabled=True)
        self.assertEqual(ac_cone["acoustic_claimed_clusters"], 2)
        stranger_row = self.store.db.execute(
            "SELECT matched_profile_id FROM session_speaker_clusters WHERE source_id=? AND cluster_key='cn2:S01'",
            (src_cone,),
        ).fetchone()
        self.assertIsNone(stranger_row["matched_profile_id"])
        # Confirm stranger vector was NOT absorbed as an auto_adapt sample into Owner
        for er in self.store.db.execute(
            "SELECT embedding FROM voice_embeddings WHERE profile_id=? AND source_kind='auto_adapt'",
            (owner["id"],),
        ).fetchall():
            self.assertLess(cosine(cone.center(v_stranger1), cone.center(list(__import__("struct").unpack("<192f", er["embedding"])))), 0.5)

        # (c) `list_unclaimed_guests` under active cone keeps two distinct orthogonal strangers separate
        src_g1 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        src_g2 = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_g1, window_id="g1", cluster_key="g1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_stranger1, recorded_at=now - 90000,
            clean_seconds=4.0, snr_db=16.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_g2, window_id="g2", cluster_key="g2:S01", raw_tag="S01",
            speaker_label="说话人 2", embedding=v_stranger2, recorded_at=now - 86400,
            clean_seconds=4.0, snr_db=16.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_cone, window_id="cn3", cluster_key="cn3:S01", raw_tag="S01",
            speaker_label="说话人 2", embedding=v_stranger2, recorded_at=now - 30,
            clean_seconds=4.0, snr_db=16.0,
        )
        guests = self.vp.list_unclaimed_guests()
        self.assertEqual(len(guests), 2)
        for g in guests:
            g_keys = {(c["source_id"], c["cluster_key"]) for c in g["clusters"]}
            # Stranger 1's clusters and Stranger 2's clusters must NEVER be mixed in one guest card
            self.assertFalse((src_g1, "g1:S01") in g_keys and (src_g2, "g2:S01") in g_keys)

        # (d) Positive session track pooling rescue under active `VoiceprintCone`
        #     + bisected window halves (`S01` / `B2_S01`) in the SAME window!
        src_cone_pos = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_cone_pos, window_id="cp1", cluster_key="cp1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_own_c1, recorded_at=now - 120,
            clean_seconds=4.0, snr_db=15.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_cone_pos, window_id="cp1", cluster_key="cp1:B2_S01", raw_tag="B2_S01",
            speaker_label="说话人 1", embedding=v_own_c2, recorded_at=now - 90,
            clean_seconds=4.0, snr_db=15.0,
        )
        res_cone_pos = self.vp.rematch_history(source_ids=[src_cone_pos])
        self.assertEqual(res_cone_pos["pooled_rescued_clusters"], 2)

        # 2–5. Non-cone isolated store for exact acoustic geometry & concurrency checks:
        with tempfile.TemporaryDirectory() as tmp2:
            d2 = Path(tmp2)
            st2 = ContextStore(d2 / "context")
            pipe2 = MacAudioPipeline(st2, data_dir=d2)
            vp2 = pipe2.voiceprints
            o_vec, b_vec, room2 = _basis(40), _basis(41), _basis(42)
            o2 = vp2.create_or_update_profile(name="我", is_owner=True)
            b2 = vp2.create_or_update_profile(name="Bob", is_owner=False)
            vp2.add_sample(o2["id"], o_vec, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)
            vp2.add_sample(b2["id"], b_vec, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

            # 2. Non-vacuous per-member `voice_rejections` embedding veto (before-and-after proof!):
            #    v_anchor + v_rej_voice genuinely merge (cos > 0.90) and rescue BEFORE rejection,
            #    then are strictly VETOED AFTER inserting a negative rejection from another recording!
            v_anchor2 = _mix((o_vec, 0.70), (room2, 0.714))
            v_rej_voice = _mix((o_vec, 0.48), (room2, 0.877))
            self.assertGreaterEqual(cosine(v_anchor2, v_rej_voice), 0.90)
            self.assertFalse(vp2.match_embedding(v_rej_voice)["matched"])

            src_rej = f"{uuid.uuid4()}/{uuid.uuid4()}"
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_rej, window_id="rj1", cluster_key="rj1:S01", raw_tag="S01",
                speaker_label="我", embedding=v_anchor2, recorded_at=now - 180,
                clean_seconds=6.0, snr_db=22.0, matched_profile_id=o2["id"],
            )
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_rej, window_id="rj2", cluster_key="rj2:S01", raw_tag="S01",
                speaker_label="说话人 1", embedding=v_rej_voice, recorded_at=now - 60,
                clean_seconds=3.5, snr_db=14.0,
            )
            # Before rejection: genuinely rescues!
            self.assertEqual(vp2.rematch_history(source_ids=[src_rej])["pooled_rescued_clusters"], 1)
            # Reset rj2:S01 back to unmatched and add a negative rejection embedding from another recording
            with st2.write():
                st2.db.execute(
                    "UPDATE session_speaker_clusters SET matched_profile_id=NULL, matched_name='说话人 1' WHERE source_id=? AND cluster_key='rj2:S01'",
                    (src_rej,),
                )
                st2.db.execute(
                    """
                    INSERT INTO voice_rejections(id, profile_id, embedding, source_id, cluster_key, reason, created_at)
                    VALUES(?,?,?,?,?,?,?)
                    """,
                    (str(uuid.uuid4()), o2["id"], pack_embedding(v_rej_voice), "other/src", "o1:S01", "Not owner", now),
                )
            # After rejection: strictly vetoed!
            self.assertEqual(vp2.rematch_history(source_ids=[src_rej])["updated_clusters"], 0)
            # Clear sub-test 2's rejection row so subsequent sub-tests on o2 start from a clean profile.
            with st2.write():
                st2.db.execute("DELETE FROM voice_rejections WHERE profile_id=?", (o2["id"],))

            # 2b. Rival-favoring member (closer to Bob than Owner by +0.07) must NEVER be locked to Owner,
            #     even with a heavy Owner anchor and even if `margin` is raised to 0.15!
            v_rival_clip = _mix((o_vec, 0.45), (b_vec, 0.52), (room2, 0.726))
            self.assertGreaterEqual(cosine(v_anchor2, v_rival_clip), 0.62)
            self.assertFalse(vp2.match_embedding(v_rival_clip)["matched"])
            src_riv = f"{uuid.uuid4()}/{uuid.uuid4()}"
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_riv, window_id="rv1", cluster_key="rv1:S01", raw_tag="S01",
                speaker_label="我", embedding=v_anchor2, recorded_at=now - 180,
                clean_seconds=6.0, snr_db=22.0, matched_profile_id=o2["id"],
            )
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_riv, window_id="rv2", cluster_key="rv2:S01", raw_tag="S01",
                speaker_label="说话人 1", embedding=v_rival_clip, recorded_at=now - 60,
                clean_seconds=2.0, snr_db=12.0,
            )
            self.assertEqual(vp2.rematch_history(source_ids=[src_riv], margin=0.08)["updated_clusters"], 0)
            self.assertEqual(vp2.rematch_history(source_ids=[src_riv], margin=0.15)["updated_clusters"], 0)

            # 3. Weak/prior pooled rescues (`locked_by_user=0` and failing direct `match_embedding`)
            #    must NEVER act as authoritative anchors to cascade-lock a single borderline window!
            v_prev_pooled = _mix((o_vec, 0.53), (room2, 0.7366), (_basis(43), 0.42))
            v_new_weak = _mix((o_vec, 0.53), (room2, 0.7366), (_basis(43), -0.42))
            self.assertFalse(vp2.match_embedding(v_prev_pooled)["matched"])
            self.assertFalse(vp2.match_embedding(v_new_weak)["matched"])

            src_cas = f"{uuid.uuid4()}/{uuid.uuid4()}"
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_cas, window_id="cs1", cluster_key="cs1:S01", raw_tag="S01",
                speaker_label="我", embedding=v_prev_pooled, recorded_at=now - 180,
                matched_profile_id=o2["id"],
            )
            resolved_cas = vp2.resolve_window_speakers(
                source_id=src_cas,
                window_id="cs2",
                speaker_embeddings=[{"speaker_tag": "S01", "embedding": v_new_weak, "clean_seconds": 4.0, "snr_db": 14.0}],
            )
            self.assertIsNone(resolved_cas["S01"]["profile_id"])

            # 4. `rematch_history(profile_ids=[...])` Pass 1->2 cannot-link integrity +
            #    empty filter guard (`source_ids=[]` / `profile_ids=[]`) +
            #    `embedding IS NULL` user-locked cannot-link protection!
            self.assertEqual(vp2.rematch_history(source_ids=[])["scanned_clusters"], 0)
            self.assertEqual(vp2.rematch_history(profile_ids=[])["scanned_clusters"], 0)

            src_flt = f"{uuid.uuid4()}/{uuid.uuid4()}"
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_flt, window_id="fw1", cluster_key="fw1:S01", raw_tag="S01",
                speaker_label="说话人 1", embedding=b_vec, recorded_at=now - 180,
            )
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_flt, window_id="fw1", cluster_key="fw1:S02", raw_tag="S02",
                speaker_label="我", embedding=o_vec, recorded_at=now - 175,
                matched_profile_id=o2["id"],
            )
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_flt, window_id="fw1", cluster_key="fw1:S03", raw_tag="S03",
                speaker_label="说话人 2", embedding=v_prev_pooled, recorded_at=now - 170,
            )
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_flt, window_id="fw2", cluster_key="fw2:S01", raw_tag="S01",
                speaker_label="说话人 2", embedding=v_new_weak, recorded_at=now - 60,
            )
            r_flt = vp2.rematch_history(profile_ids=[o2["id"]], source_ids=[src_flt])
            row_s01 = st2.db.execute(
                "SELECT matched_profile_id FROM session_speaker_clusters WHERE source_id=? AND cluster_key='fw1:S01'",
                (src_flt,),
            ).fetchone()
            row_s03 = st2.db.execute(
                "SELECT matched_profile_id FROM session_speaker_clusters WHERE source_id=? AND cluster_key='fw1:S03'",
                (src_flt,),
            ).fetchone()
            self.assertIsNone(row_s01["matched_profile_id"])
            self.assertIsNone(row_s03["matched_profile_id"])
            self.assertEqual(r_flt["pooled_rescued_clusters"], 0)

            # `embedding IS NULL` user-locked short turn in same window half blocks Pass 1 cannot-link!
            src_null = f"{uuid.uuid4()}/{uuid.uuid4()}"
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_null, window_id="nw1", cluster_key="nw1:S01", raw_tag="S01",
                speaker_label="说话人 1", embedding=o_vec, recorded_at=now - 100,
            )
            with st2.write():
                st2.db.execute(
                    """
                    INSERT INTO session_speaker_clusters(
                        source_id, cluster_key, window_id, raw_speaker_tag, embedding,
                        clean_seconds, snr_db, matched_profile_id, matched_name, locked_by_user, span_ids, updated_at
                    ) VALUES(?,?,?,?,NULL,0.5,12.0,?,?,1,'[]',?)
                    """,
                    (src_null, "nw1:S02", "nw1", "S02", o2["id"], "我", now),
                )
            self.assertEqual(vp2.rematch_history(source_ids=[src_null])["updated_clusters"], 0)

            # 5. Track-level quorum in `apply_track_rescues_in_txn`: if 1 of 2 anchorless plans fails
            #    live check inside txn (e.g. concurrently user-locked), the lone survivor MUST NOT commit!
            src_q = f"{uuid.uuid4()}/{uuid.uuid4()}"
            _, q_sp1, _ = _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_q, window_id="qw1", cluster_key="qw1:S01", raw_tag="S01",
                speaker_label="说话人 1", embedding=v_prev_pooled, recorded_at=now - 180,
            )
            _, q_sp2, _ = _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_q, window_id="qw2", cluster_key="qw2:S01", raw_tag="S01",
                speaker_label="说话人 1", embedding=v_new_weak, recorded_at=now - 60,
            )
            # Simulate concurrent user lock on qw1:S01 right before `apply_track_rescues_in_txn`
            with st2.write():
                st2.db.execute(
                    "UPDATE session_speaker_clusters SET locked_by_user=1, matched_profile_id=?, matched_name='Bob' WHERE source_id=? AND cluster_key='qw1:S01'",
                    (b2["id"], src_q),
                )
                c_q, _, _ = vp2.apply_track_rescues_in_txn([
                    TrackRescuePlan(
                        source_id=src_q, cluster_key="qw1:S01", window_id="qw1", half="B1",
                        profile_id=o2["id"], name="我", is_owner=True, score=0.58, margin=0.20,
                        centered_score=None, match_reason="locked_session_pool", span_ids=tuple(q_sp1),
                        track_id=1, anchor_keys=(),
                    ),
                    TrackRescuePlan(
                        source_id=src_q, cluster_key="qw2:S01", window_id="qw2", half="B1",
                        profile_id=o2["id"], name="我", is_owner=True, score=0.58, margin=0.20,
                        centered_score=None, match_reason="locked_session_pool", span_ids=tuple(q_sp2),
                        track_id=1, anchor_keys=(),
                    ),
                ])
            self.assertEqual(c_q, 0)
            q2_row = st2.db.execute(
                "SELECT matched_profile_id FROM session_speaker_clusters WHERE source_id=? AND cluster_key='qw2:S01'",
                (src_q,),
            ).fetchone()
            self.assertIsNone(q2_row["matched_profile_id"])

            # 6. Retrying same `window_id` in `resolve_window_speakers` never self-blocks Pass 1 or
            #    shadows Pass 2, and Pass 1 honors exact `rejected_cluster_keys`.
            src_retry = f"{uuid.uuid4()}/{uuid.uuid4()}"
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_retry, window_id="rt1", cluster_key="rt1:S01", raw_tag="S01",
                speaker_label="我", embedding=o_vec, recorded_at=now - 120,
                matched_profile_id=o2["id"],
            )
            res_retry1 = vp2.resolve_window_speakers(
                source_id=src_retry, window_id="rt1",
                speaker_embeddings=[{"speaker_tag": "S01", "embedding": o_vec, "clean_seconds": 4.0, "snr_db": 20.0}],
            )
            self.assertEqual(res_retry1["S01"]["profile_id"], o2["id"])

            # Retry an unmatched window that pools with prior window rt0:S01 -> resolves incoming tag cleanly!
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_retry, window_id="rt0", cluster_key="rt0:S01", raw_tag="S01",
                speaker_label="说话人 1", embedding=v_prev_pooled, recorded_at=now - 240,
            )
            _seed_mac_source_with_cluster(
                st2, vp2, pipe2,
                source_id=src_retry, window_id="rt2", cluster_key="rt2:S01", raw_tag="S01",
                speaker_label="说话人 1", embedding=v_new_weak, recorded_at=now - 60,
            )
            retro_rt: list = []
            res_retry2 = vp2.resolve_window_speakers(
                source_id=src_retry, window_id="rt2",
                speaker_embeddings=[{"speaker_tag": "S01", "embedding": v_new_weak, "clean_seconds": 4.0, "snr_db": 15.0}],
                retroactive_out=retro_rt,
            )
            self.assertEqual(res_retry2["S01"]["profile_id"], o2["id"])
            self.assertEqual([p.cluster_key for p in retro_rt], ["rt0:S01"])

            # Pass 1 in `resolve_window_speakers` honors exact `(profile_id, source_id, cluster_key)` rejection
            with st2.write():
                st2.db.execute(
                    "INSERT INTO voice_rejections(id, profile_id, embedding, source_id, cluster_key, reason, created_at) VALUES(?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()), o2["id"], pack_embedding(_basis(44)), src_retry, "rt1:S01", "Rejected", now),
                )
            res_retry_rej = vp2.resolve_window_speakers(
                source_id=src_retry, window_id="rt1",
                speaker_embeddings=[{"speaker_tag": "S01", "embedding": o_vec, "clean_seconds": 4.0, "snr_db": 20.0}],
            )
            self.assertIsNone(res_retry_rej["S01"]["profile_id"])
            st2.close()

    def test_live_commit_refreshes_revision_when_auto_claim_touches_source(self) -> None:
        v_owner = _basis(50)
        owner = self.vp.create_or_update_profile(name="我", is_owner=True)
        self.vp.add_sample(owner["id"], v_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        v1 = _mix((v_owner, 0.53), (_basis(51), 0.7366), (_basis(52), 0.42))
        v2 = _mix((v_owner, 0.53), (_basis(51), 0.7366), (_basis(52), -0.42))
        now = time.time()

        # Prior DIFFERENT recording has unmatched borderline v1
        src_prev = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_prev, window_id="acp1", cluster_key="acp1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v1, recorded_at=now - 300,
            clean_seconds=4.5, snr_db=15.0,
        )

        # New recording commits borderline v2 with `auto_claim_enabled=True`:
        # Same-recording Pass 2 doesn't trigger (only 1 window in src_cur), then cross-recording
        # `auto_claim_recurring_voices` matches BOTH recordings and bumps src_cur's revision!
        lib_c, sess_c, dev_c = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        src_cur = f"{lib_c}/{sess_c}"
        cid = str(uuid.uuid4())
        spid = str(uuid.uuid4())
        resolved_c = self.vp.resolve_window_speakers(
            source_id=src_cur,
            window_id="acc_cur",
            speaker_embeddings=[{"speaker_tag": "S01", "embedding": v2, "clean_seconds": 4.5, "snr_db": 15.0}],
        )
        self.assertIsNone(resolved_c["S01"]["profile_id"])
        with self.store.write():
            self.store.db.execute(
                """
                INSERT INTO transcription_windows(
                    window_id, source_id, library_id, session_id, chunk_ids, start_at, end_at, status, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                """,
                ("acc_cur", src_cur, lib_c, sess_c, json.dumps([cid]), now - 60, now, "processing", now),
            )
            self.store.db.execute(
                """
                INSERT INTO audio_chunks(
                    chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                    recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate,
                    sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals,
                    transcription_status, window_id, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid, lib_c, sess_c, src_cur, dev_c, 1, now - 60, 60.0, 28800,
                    "watch", "m4a", 16000, "sha-c1", 1024, f"audio/test/{cid}.m4a",
                    "speech", 10.0, "[]", "processing", "acc_cur", now, now,
                ),
            )
        sync_c = self.pipeline._commit_window_to_source(
            source_id=src_cur,
            library_id=lib_c,
            session_id=sess_c,
            device_id=dev_c,
            window_id="acc_cur",
            window_start=now - 60,
            window_end=now,
            new_spans=[{
                "id": spid, "chunk_id": cid, "recorded_at": now - 55, "end_at": now - 50,
                "text": "[说话人 1] 跨录音自动认领触发修订号刷新。", "speaker": "说话人 1",
                "is_owner": False, "cluster_key": "acc_cur:S01", "timezone_offset": 28800,
            }],
            resolved_speakers=resolved_c,
            tag_span_ids={"S01": [spid]},
            chunk_ids=[cid],
            raw_text="跨录音自动认领触发修订号刷新。",
            duration_sec=60.0,
            elapsed_sec=0.4,
            auto_adapt_enabled=False,
            auto_claim_enabled=True,
        )
        fresh = self.store.db.execute("SELECT revision, payload FROM sources WHERE id=?", (src_cur,)).fetchone()
        self.assertEqual(sync_c["source_revision"], fresh["revision"])
        self.assertEqual(sync_c["revision"], self.store.revision)
        payload_c = json.loads(fresh["payload"])
        self.assertEqual(payload_c["spans"][0]["speaker"], "我")
        self.assertEqual(payload_c["spans"][0].get("voice_profile_id"), owner["id"])
        pending_job = self.store.db.execute(
            "SELECT source_revision FROM jobs WHERE source_id=? AND state='pending'",
            (src_cur,),
        ).fetchone()
        self.assertIsNotNone(pending_job)
        self.assertEqual(pending_job["source_revision"], fresh["revision"])

    def test_explain_query_plan_uses_voice_rejections_source_index(self) -> None:
        plan_rows = self.store.db.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT profile_id, source_id, cluster_key
            FROM voice_rejections
            WHERE source_id = ? AND cluster_key IS NOT NULL
            """,
            ("lib/sess",),
        ).fetchall()
        plan_text = " ".join(str(r[3]) for r in plan_rows)
        self.assertIn("COVERING INDEX idx_voice_rejections_source", plan_text)

    def test_v4_track_atomicity_post_drop_anchor_coherence_profile_drift_and_custom_owner(self) -> None:
        now = time.time()
        e_owner, e_bob, e1, e2 = _basis(60), _basis(61), _basis(62), _basis(63)
        owner = self.vp.create_or_update_profile(name="小明", is_owner=True)
        bob = self.vp.create_or_update_profile(name="Bob", is_owner=False)
        self.vp.add_sample(owner["id"], e_owner, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)
        self.vp.add_sample(bob["id"], e_bob, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        # 1. Custom-named Owner profile ("小明", is_owner=True) bound via `scope="cluster"`:
        #    `_relabel_speakers` normalizes speaker to "我" while cluster keeps `matched_name="小明"`.
        #    `refresh_mac_source_speakers` MUST preserve `voice_profile_id == owner["id"]`, while a
        #    manual selection override to "外部嘉宾" still gets `voice_profile_id=None`.
        src_own = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _, own_spans, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_own, window_id="ow1", cluster_key="ow1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=e_owner, recorded_at=now - 200,
            span_texts=["我是小明第一句。", "这句手动改成外部嘉宾。"],
        )
        self.vp.bind_transcript_speaker(
            source_id=src_own, cluster_key="ow1:S01", profile_id=owner["id"],
            enroll_voiceprint=False, rematch_history=False, scope="cluster",
        )
        self.vp.bind_transcript_speaker(
            source_id=src_own, span_ids=[own_spans[1]], target_name="外部嘉宾",
            enroll_voiceprint=False, rematch_history=False, scope="selection",
            reason="User manual correction",
        )
        p_own = json.loads(self.store.db.execute("SELECT payload FROM sources WHERE id=?", (src_own,)).fetchone()["payload"])
        by_own = {sp["id"]: sp for sp in p_own["spans"]}
        self.assertEqual(by_own[own_spans[0]]["speaker"], "我")
        self.assertEqual(by_own[own_spans[0]].get("voice_profile_id"), owner["id"])
        self.assertEqual(by_own[own_spans[1]]["speaker"], "外部嘉宾")
        self.assertIsNone(by_own[own_spans[1]].get("voice_profile_id"))

        # 2. Post-drop centroid coherence MUST filter incoherent low-weight anchors too:
        #    A (low-weight anchor) + U1 (heavy rejected bridge) + U2 (heavy unmatched, cos(A, U2)=0.459 < 0.62)
        #    Dropping U1 leaves [A, U2] where A is incoherent with repooled_c -> MUST rescue 0!
        v_a = _mix((e_owner, 0.85), (e1, 0.527))
        v_u1 = _mix((e_owner, 0.54), (e1, 0.60), (e2, 0.59))
        v_u2 = _mix((e_owner, 0.54), (e2, 0.842))
        self.assertLess(cosine(v_a, v_u2), 0.50)
        self.assertGreaterEqual(cosine(v_a, v_u1), 0.62)
        self.assertFalse(self.vp.match_embedding(v_u2)["matched"])

        src_coh = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_coh, window_id="ch1", cluster_key="ch1:S01", raw_tag="S01",
            speaker_label="小明", embedding=v_a, recorded_at=now - 240,
            clean_seconds=1.0, snr_db=3.0, matched_profile_id=owner["id"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_coh, window_id="ch2", cluster_key="ch2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_u1, recorded_at=now - 180,
            clean_seconds=6.0, snr_db=22.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_coh, window_id="ch3", cluster_key="ch3:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_u2, recorded_at=now - 120,
            clean_seconds=5.5, snr_db=20.0,
        )
        # Reject bridge ch2:S01 for owner so U1 is dropped after clustering
        with self.store.write():
            self.store.db.execute(
                "INSERT INTO voice_rejections(id, profile_id, embedding, source_id, cluster_key, reason, created_at) VALUES(?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), owner["id"], pack_embedding(_basis(64)), src_coh, "ch2:S01", "Rejected bridge", now),
            )
        self.assertEqual(self.vp.rematch_history(source_ids=[src_coh])["updated_clusters"], 0)

        # 3. Track-level all-or-nothing evidence proof in `apply_track_rescues_in_txn`:
        #    When the sole anchor in a `1 anchor + 2 weak members` track is concurrently reassigned
        #    before commit, BOTH weak members MUST abort (`0` commits, never failing open on `0 + 2 >= 2`).
        src_anc = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _, anc_s1, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_anc, window_id="ta1", cluster_key="ta1:S01", raw_tag="S01",
            speaker_label="小明", embedding=e_owner, recorded_at=now - 240,
            matched_profile_id=owner["id"],
        )
        _, anc_s2, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_anc, window_id="ta2", cluster_key="ta2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_u2, recorded_at=now - 180,
        )
        _, anc_s3, _ = _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_anc, window_id="ta3", cluster_key="ta3:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_u2, recorded_at=now - 120,
        )
        with self.store.write():
            # Concurrently reassign sole anchor ta1:S01 to Bob before `apply_track_rescues_in_txn`
            self.store.db.execute(
                "UPDATE session_speaker_clusters SET matched_profile_id=?, matched_name='Bob', locked_by_user=1 WHERE source_id=? AND cluster_key='ta1:S01'",
                (bob["id"], src_anc),
            )
            c_anc, _, _ = self.vp.apply_track_rescues_in_txn([
                TrackRescuePlan(
                    source_id=src_anc, cluster_key="ta2:S01", window_id="ta2", half="B1",
                    profile_id=owner["id"], name="小明", is_owner=True, score=0.62, margin=0.25,
                    centered_score=None, match_reason="locked_session_pool", span_ids=tuple(anc_s2),
                    track_id=1, anchor_keys=((src_anc, "ta1:S01"),),
                ),
                TrackRescuePlan(
                    source_id=src_anc, cluster_key="ta3:S01", window_id="ta3", half="B1",
                    profile_id=owner["id"], name="小明", is_owner=True, score=0.62, margin=0.25,
                    centered_score=None, match_reason="locked_session_pool", span_ids=tuple(anc_s3),
                    track_id=1, anchor_keys=((src_anc, "ta1:S01"),),
                ),
            ])
        self.assertEqual(c_anc, 0)
        rem_rows = self.store.db.execute(
            "SELECT matched_profile_id FROM session_speaker_clusters WHERE source_id=? AND cluster_key IN ('ta2:S01', 'ta3:S01')",
            (src_anc,),
        ).fetchall()
        self.assertTrue(all(r["matched_profile_id"] is None for r in rem_rows))

        # 4. Concurrent profile rename & delete between `resolve_window_speakers` and `_commit_window_to_source`:
        #    `record_window_clusters` detects drift, writes overrides, and `_commit_window_to_source`
        #    atomically refreshes `sources.payload` + returned `source_revision`!
        alice = self.vp.create_or_update_profile(name="Alice", is_owner=False)
        e_alice = _basis(65)
        self.vp.add_sample(alice["id"], e_alice, source_kind="enrollment", clean_seconds=5.0, snr_db=22.0)

        # (a) Concurrent rename: Alice -> Alice Chen
        lib_r, sess_r, dev_r = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        src_ren = f"{lib_r}/{sess_r}"
        cid_r, spid_r = str(uuid.uuid4()), str(uuid.uuid4())
        resolved_ren = self.vp.resolve_window_speakers(
            source_id=src_ren, window_id="dr_ren",
            speaker_embeddings=[{"speaker_tag": "S01", "embedding": e_alice, "clean_seconds": 4.0, "snr_db": 20.0}],
        )
        self.assertEqual(resolved_ren["S01"]["label"], "Alice")
        # Concurrently rename Alice before `_commit_window_to_source`!
        self.vp.create_or_update_profile(profile_id=alice["id"], name="Alice Chen", is_owner=False)
        with self.store.write():
            self.store.db.execute(
                "INSERT INTO transcription_windows(window_id, source_id, library_id, session_id, chunk_ids, start_at, end_at, status, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("dr_ren", src_ren, lib_r, sess_r, json.dumps([cid_r]), now - 60, now, "processing", now),
            )
            self.store.db.execute(
                """
                INSERT INTO audio_chunks(
                    chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                    recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate,
                    sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals,
                    transcription_status, window_id, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid_r, lib_r, sess_r, src_ren, dev_r, 1, now - 60, 60.0, 28800,
                    "watch", "m4a", 16000, "sha-r1", 1024, f"audio/test/{cid_r}.m4a",
                    "speech", 10.0, "[]", "processing", "dr_ren", now, now,
                ),
            )
        sync_ren = self.pipeline._commit_window_to_source(
            source_id=src_ren, library_id=lib_r, session_id=sess_r, device_id=dev_r,
            window_id="dr_ren", window_start=now - 60, window_end=now,
            new_spans=[{
                "id": spid_r, "chunk_id": cid_r, "recorded_at": now - 55, "end_at": now - 50,
                "text": "[Alice] 并发改名测试。", "speaker": "Alice", "is_owner": False,
                "voice_profile_id": alice["id"], "cluster_key": "dr_ren:S01", "timezone_offset": 28800,
            }],
            resolved_speakers=resolved_ren, tag_span_ids={"S01": [spid_r]}, chunk_ids=[cid_r],
            raw_text="并发改名测试。", duration_sec=60.0, elapsed_sec=0.3,
            auto_adapt_enabled=False, auto_claim_enabled=False,
        )
        fresh_ren = self.store.db.execute("SELECT revision, payload FROM sources WHERE id=?", (src_ren,)).fetchone()
        self.assertEqual(sync_ren["source_revision"], fresh_ren["revision"])
        p_ren = json.loads(fresh_ren["payload"])
        self.assertEqual(p_ren["spans"][0]["speaker"], "Alice Chen")
        self.assertEqual(p_ren["spans"][0].get("voice_profile_id"), alice["id"])

        # (b) Concurrent delete of Alice Chen before `_commit_window_to_source`!
        lib_d, sess_d, dev_d = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        src_del = f"{lib_d}/{sess_d}"
        cid_d, spid_d = str(uuid.uuid4()), str(uuid.uuid4())
        resolved_del = self.vp.resolve_window_speakers(
            source_id=src_del, window_id="dr_del",
            speaker_embeddings=[{"speaker_tag": "S01", "embedding": e_alice, "clean_seconds": 4.0, "snr_db": 20.0}],
        )
        self.assertEqual(resolved_del["S01"]["profile_id"], alice["id"])
        self.vp.delete_profile(alice["id"])
        with self.store.write():
            self.store.db.execute(
                "INSERT INTO transcription_windows(window_id, source_id, library_id, session_id, chunk_ids, start_at, end_at, status, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("dr_del", src_del, lib_d, sess_d, json.dumps([cid_d]), now - 60, now, "processing", now),
            )
            self.store.db.execute(
                """
                INSERT INTO audio_chunks(
                    chunk_id, library_id, session_id, source_id, device_id, chunk_seq,
                    recorded_at, duration_sec, timezone_offset, source_kind, codec, sample_rate,
                    sha256, byte_size, relative_path, vad_status, speech_seconds, vad_intervals,
                    transcription_status, window_id, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cid_d, lib_d, sess_d, src_del, dev_d, 1, now - 60, 60.0, 28800,
                    "watch", "m4a", 16000, "sha-d1", 1024, f"audio/test/{cid_d}.m4a",
                    "speech", 10.0, "[]", "processing", "dr_del", now, now,
                ),
            )
        sync_del = self.pipeline._commit_window_to_source(
            source_id=src_del, library_id=lib_d, session_id=sess_d, device_id=dev_d,
            window_id="dr_del", window_start=now - 60, window_end=now,
            new_spans=[{
                "id": spid_d, "chunk_id": cid_d, "recorded_at": now - 55, "end_at": now - 50,
                "text": "[Alice Chen] 并发删除测试。", "speaker": "Alice Chen", "is_owner": False,
                "voice_profile_id": alice["id"], "cluster_key": "dr_del:S01", "timezone_offset": 28800,
            }],
            resolved_speakers=resolved_del, tag_span_ids={"S01": [spid_d]}, chunk_ids=[cid_d],
            raw_text="并发删除测试。", duration_sec=60.0, elapsed_sec=0.3,
            auto_adapt_enabled=False, auto_claim_enabled=False,
        )
        fresh_del = self.store.db.execute("SELECT revision, payload FROM sources WHERE id=?", (src_del,)).fetchone()
        self.assertEqual(sync_del["source_revision"], fresh_del["revision"])
        p_del = json.loads(fresh_del["payload"])
        self.assertEqual(p_del["spans"][0]["speaker"], "说话人")
        self.assertIsNone(p_del["spans"][0].get("voice_profile_id"))

        # 5. `auto_claim_recurring_voices` Pass 1 ranks candidate tracks by `_match_rank_score`
        #    rather than seed duration, so a stronger track wins a shared cannot-link window slot
        #    ahead of a longer-seeded weaker track!
        v_weak1 = _mix((e_bob, 0.53), (_basis(66), 0.7366), (_basis(67), 0.42))
        v_weak2 = _mix((e_bob, 0.53), (_basis(66), 0.7366), (_basis(67), -0.42))
        v_strong1 = _mix((e_bob, 0.85), (_basis(68), 0.527))
        v_strong2 = _mix((e_bob, 0.85), (_basis(68), 0.50), (_basis(69), 0.16))
        src_pr1, src_pr2 = f"{uuid.uuid4()}/{uuid.uuid4()}", f"{uuid.uuid4()}/{uuid.uuid4()}"
        # Shared window `prw1` has S01 (weak track, longer clean_seconds=6.0s) & S02 (strong track, shorter 2.5s)
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_pr1, window_id="prw1", cluster_key="prw1:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_weak1, recorded_at=now - 300,
            clean_seconds=6.0, snr_db=20.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_pr2, window_id="prw2", cluster_key="prw2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_weak2, recorded_at=now - 240,
            clean_seconds=6.0, snr_db=20.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_pr1, window_id="prw1", cluster_key="prw1:S02", raw_tag="S02",
            speaker_label="说话人 2", embedding=v_strong1, recorded_at=now - 295,
            clean_seconds=2.5, snr_db=15.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_pr2, window_id="prw3", cluster_key="prw3:S01", raw_tag="S01",
            speaker_label="说话人 2", embedding=v_strong2, recorded_at=now - 180,
            clean_seconds=2.5, snr_db=15.0,
        )
        self.vp.auto_claim_recurring_voices(auto_adapt_enabled=False, auto_claim_enabled=True)
        pr_rows = {
            r["cluster_key"]: r["matched_profile_id"]
            for r in self.store.db.execute(
                "SELECT cluster_key, matched_profile_id FROM session_speaker_clusters WHERE source_id=?",
                (src_pr1,),
            ).fetchall()
        }
        # Stronger track (prw1:S02) MUST win the `prw1` cannot-link slot over longer weak track (prw1:S01)!
        self.assertEqual(pr_rows["prw1:S02"], bob["id"])
        self.assertIsNone(pr_rows["prw1:S01"])

        # 6. No-drop greedy chaining incoherent anchor check:
        #    A low-weight anchor A (w=1.0) seeds a track and two heavier unmatched clips U1 (w=3.0)
        #    and U2 (w=3.0) chain onto it with ZERO unmatched members dropped, pulling `tr.centroid`
        #    away from A (`cos(A, tr.cluster_centroid) < 0.62`, `cos(A, U2) ≈ 0.27`).
        #    Initial anchor coherence filter drops A -> `[U1, U2]` repools to `0.508 < 0.56` -> 0 rescued!
        v_ca = _mix((e_owner, 0.90), (_basis(70), 0.43589))
        v_cu1 = _mix((e_owner, 0.50), (_basis(70), 0.40), (_basis(71), 0.76811))
        v_cu2 = _mix((e_owner, 0.45), (_basis(70), -0.30), (_basis(71), 0.84113))
        self.assertGreaterEqual(cosine(v_ca, v_cu1), 0.62)
        self.assertLess(cosine(v_ca, v_cu2), 0.35)
        self.assertFalse(self.vp.match_embedding(v_cu1)["matched"])
        self.assertFalse(self.vp.match_embedding(v_cu2)["matched"])
        src_chain = f"{uuid.uuid4()}/{uuid.uuid4()}"
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_chain, window_id="gc1", cluster_key="gc1:S01", raw_tag="S01",
            speaker_label="小明", embedding=v_ca, recorded_at=now - 240,
            clean_seconds=2.0, snr_db=3.0, matched_profile_id=owner["id"],
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_chain, window_id="gc2", cluster_key="gc2:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_cu1, recorded_at=now - 180,
            clean_seconds=3.0, snr_db=13.0,
        )
        _seed_mac_source_with_cluster(
            self.store, self.vp, self.pipeline,
            source_id=src_chain, window_id="gc3", cluster_key="gc3:S01", raw_tag="S01",
            speaker_label="说话人 1", embedding=v_cu2, recorded_at=now - 120,
            clean_seconds=3.0, snr_db=13.0,
        )
        self.assertEqual(self.vp.rematch_history(source_ids=[src_chain])["updated_clusters"], 0)


if __name__ == "__main__":
    unittest.main()
