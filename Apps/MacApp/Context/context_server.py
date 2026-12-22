"""Authenticated source sync and transcript processing through DeepSeek Harness."""
import base64
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from context_store import ContextStore, Conflict
from audio_pipeline import AudioPipeline, MacSpeechBridgeClient
from memory_search import MemorySearch
from voiceprint_store import VoiceprintStore
from momo_memory import MoMoMemory, memory_home
import daily_review
import transcript_ingestion
import memory_review
import recording_summary
from life_illustrations import LifeIllustrations
from device_telemetry import read_device_telemetry, sync_device_telemetry
from health_store import read_health, sync_health
from phone_sources import read_phone_sources, sync_phone_source
from connectors import (
    ComposioKeyRejectedError,
    ConnectorError,
    _EMAIL_OAUTH,
    _FEISHU_OAUTH,
    start_email_oauth,
    update_email_key,
    refresh_email_oauth,
    connectors_status,
    has_connector_config,
    disconnect_connector,
    list_connector_items,
    read_connector_item,
    start_feishu_oauth,
    sync_connectors,
)
from situational_context import read_situational_context
import life_pulse


class ContextService:
    def __init__(self, data, connection):
        self.data = Path(data)
        self.directory = self.data / "context"
        self.connection = connection
        self.key = (self.data / "api-key").read_text().strip()
        self.memory = MoMoMemory(self.data)
        self.stopped = threading.Event()
        self._connector_sync_lock = threading.Lock()
        self._pending_connectors: set[str] = set()
        self._connector_wake = threading.Event()
        self.illustration_wake = threading.Event()
        self.illustration_manual = threading.Event()
        self.audio_vad_wake = threading.Event()
        self.audio_live_wake = threading.Event()
        self.audio_backfill_wake = threading.Event()
        self.audio_acoustic_wake = threading.Event()
        self.next_dispatch = time.monotonic() + 60
        base_port = int(connection.get("port") or (urllib.parse.urlsplit(connection["data_url"]).port - 1))
        speech_url = os.environ.get("MOMO_SPEECH_URL") or f"http://127.0.0.1:{base_port + 4}"
        self.speech_bridge = MacSpeechBridgeClient(speech_url, self.key)
        store = ContextStore(self.directory); store.close()
        illustrations = LifeIllustrations(self.data); illustrations.recover(); illustrations.close()
        service = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass  # Do not put personal source content or credentials into access logs.

            def respond(self, code, body):
                encoded = json.dumps(body, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(encoded)

            def respond_audio_file(self, file_path: Path, content_type: str, extra_headers: dict | None = None):
                total_size = file_path.stat().st_size
                range_hdr = self.headers.get("Range")
                start, end = 0, total_size - 1
                partial = False
                if range_hdr and range_hdr.startswith("bytes="):
                    spec = range_hdr[6:].split(",", 1)[0].strip()
                    if "-" in spec:
                        s_part, e_part = spec.split("-", 1)
                        if s_part:
                            start = max(0, int(s_part))
                            end = min(total_size - 1, int(e_part)) if e_part else total_size - 1
                        elif e_part:
                            length = max(1, int(e_part))
                            start = max(0, total_size - length)
                            end = total_size - 1
                        if start > end or start >= total_size:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{total_size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        partial = True
                length = max(0, end - start + 1)
                with open(file_path, "rb") as f:
                    f.seek(start)
                    chunk = f.read(length)
                self.send_response(206 if partial else 200)
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(chunk)))
                if partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
                self.send_header("Cache-Control", "private, no-store")
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, str(v))
                self.end_headers()
                self.wfile.write(chunk)

            def _read_body_bytes(self, max_bytes: int = 8_000_000) -> bytes:
                size = int(self.headers.get("Content-Length", "0"))
                if size < 0 or size > max_bytes:
                    raise ValueError(f"Request body exceeds {max_bytes} bytes")
                return self.rfile.read(size) if size > 0 else b""

            def _read_audio_payload(self) -> tuple[bytes, dict]:
                raw = self._read_body_bytes(8_000_000)
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    obj = json.loads(raw.decode("utf-8")) if raw else {}
                    b64 = obj.get("audio_base64") or ""
                    audio = base64.b64decode(b64) if b64 else b""
                    meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else obj
                    return audio, meta
                meta_hdr = self.headers.get("X-MoMo-Chunk-Meta", "")
                meta = {}
                if meta_hdr:
                    try:
                        meta = json.loads(base64.b64decode(meta_hdr).decode("utf-8"))
                    except Exception:
                        meta = json.loads(meta_hdr)
                return raw, meta

            def _read_audio_batch_payload(self) -> list[tuple[dict, bytes]]:
                raw = self._read_body_bytes(8_000_000)
                if len(raw) < 4:
                    raise ValueError("Truncated audio batch header")
                header_len = int.from_bytes(raw[:4], "big")
                if header_len <= 0 or header_len > 262_144 or 4 + header_len > len(raw):
                    raise ValueError("Invalid audio batch manifest length")
                manifest = json.loads(raw[4 : 4 + header_len].decode("utf-8"))
                entries = manifest.get("chunks") if isinstance(manifest, dict) else None
                if not isinstance(entries, list) or not (1 <= len(entries) <= 64):
                    raise ValueError("Audio batch manifest must contain 1..64 chunks")
                offset = 4 + header_len
                items: list[tuple[dict, bytes]] = []
                for entry in entries:
                    if not isinstance(entry, dict):
                        raise ValueError("Audio batch entry must be an object")
                    byte_size = int(entry.get("byte_size") or 0)
                    if byte_size <= 0 or offset + byte_size > len(raw):
                        raise ValueError("Invalid byte_size in audio batch payload")
                    chunk_bytes = raw[offset : offset + byte_size]
                    offset += byte_size
                    items.append((entry, chunk_bytes))
                if offset != len(raw):
                    raise ValueError("Trailing bytes in audio batch payload")
                return items

            def handle_request(self):
                supplied = self.headers.get("Authorization", "")
                if not hmac.compare_digest(supplied.encode(), ("Bearer " + service.key).encode()):
                    self.respond(401, {"error": {"code": "unauthorized", "message": "Invalid connection credential"}})
                    return
                store = ContextStore(service.directory)
                illustrations = None
                try:
                    url = urllib.parse.urlsplit(self.path)
                    query = urllib.parse.parse_qs(url.query)
                    after = query.get("after", [""])[0]
                    limit = int(query.get("limit", ["100"])[0])
                    if url.path.startswith('/v1/life-illustrations/'):
                        illustrations = LifeIllustrations(service.data)
                        illustrations.reconcile(store)
                        suffix = url.path.removeprefix('/v1/life-illustrations/')
                        if suffix in ('settings', 'retry', 'regenerate'):
                            from life_illustration_generator import create_illustration_generator
                            availability = create_illustration_generator(service.data).availability()
                        if self.command == 'POST':
                            size = int(self.headers.get('Content-Length', '0'))
                            if size > 4096 or (suffix != 'retry' and size <= 0):
                                self.respond(413, {'error': {'code': 'body_too_large'}}); return
                            body = json.loads(self.rfile.read(size)) if size > 0 else {}
                            if suffix == 'settings':
                                result = illustrations.update_settings(body, availability)
                                if result.get('enabled'):
                                    service.illustration_wake.set()
                            elif suffix == 'retry':
                                if not isinstance(body, dict) or body:
                                    raise ValueError('retry takes no parameters')
                                result = illustrations.retry_incomplete(store, availability)
                                service.illustration_wake.set()
                            elif suffix == 'regenerate':
                                if not isinstance(body, dict) or set(body) != {'id'}:
                                    raise ValueError('regenerate requires exact {"id": "<slot_id>"}')
                                result = illustrations.regenerate(body['id'], store, availability)
                                service.illustration_manual.set()
                                service.illustration_wake.set()
                            elif suffix == 'delete':
                                result = illustrations.delete(body['id'])
                            else:
                                self.respond(404, {'error': {'code': 'not_found'}}); return
                        elif suffix == 'settings':
                            result = illustrations.settings(availability)
                        elif suffix == 'manifest':
                            result = illustrations.manifest(query.get('cursor', ['0'])[0], limit)
                        elif suffix.startswith('assets/'):
                            raw = illustrations.asset(suffix.removeprefix('assets/'))
                            self.send_response(200)
                            self.send_header('Content-Type', 'image/png')
                            self.send_header('Content-Length', str(len(raw)))
                            self.send_header('Cache-Control', 'private, no-store')
                            self.end_headers(); self.wfile.write(raw); return
                        else:
                            self.respond(404, {'error': {'code': 'not_found'}}); return
                        self.respond(200, result); return

                    # ------------------------------------------------------------------
                    # Mac-as-Backend Speech, Audio Ingestion, Streaming & Voiceprint API
                    # ------------------------------------------------------------------
                    if (
                        url.path.startswith("/v1/audio/")
                        or url.path.startswith("/v1/transcription/")
                        or url.path.startswith("/v1/speech/")
                        or url.path.startswith("/v1/voiceprints/")
                    ):
                        pipeline = AudioPipeline(store, data_dir=service.data)

                        if url.path == "/v1/audio/chunks" and self.command == "POST":
                            audio_bytes, meta = self._read_audio_payload()
                            result = pipeline.ingest_audio_chunk(meta=meta, audio_bytes=audio_bytes)
                            service.wake_audio_pipeline(vad=True, asr=True, acoustic=True)
                            self.respond(200, result); return
                        if url.path == "/v1/audio/chunks/batch" and self.command == "POST":
                            items = self._read_audio_batch_payload()
                            result = pipeline.ingest_audio_chunks_batch(items)
                            if any(r.get("accepted") for r in result.get("results") or []):
                                service.wake_audio_pipeline(vad=True, asr=True, acoustic=True)
                            self.respond(200, result); return
                        if url.path == "/v1/audio/chunks" and self.command == "GET":
                            sid = query.get("source_id", [""])[0]
                            if not sid:
                                raise ValueError("source_id query parameter is required")
                            self.respond(200, {"source_id": sid, "chunks": pipeline.list_source_audio_chunks(sid)}); return
                        if url.path == "/v1/audio/chunks/batch-status" and self.command == "POST":
                            body = json.loads(self._read_body_bytes(262_144) or b"{}")
                            self.respond(200, pipeline.batch_chunk_status(
                                body.get("chunk_ids") or [], verify_files=body.get("verify_files") is True
                            )); return
                        if url.path == "/v1/audio/clip" and self.command == "GET":
                            from audio_playback_clip import playback_clip
                            if set(query) != {"chunk_id", "start_us", "end_us"} or any(len(v) != 1 for v in query.values()):
                                raise ValueError("Invalid audio clip selection")
                            path, _, _ = pipeline.resolve_audio_file(chunk_id=query["chunk_id"][0])
                            data = playback_clip(path, int(query["start_us"][0]), int(query["end_us"][0]))
                            self.send_response(200)
                            self.send_header("Content-Type", "audio/mp4")
                            self.send_header("Content-Length", str(len(data)))
                            self.send_header("Cache-Control", "private, no-store")
                            self.end_headers()
                            self.wfile.write(data)
                            return
                        if url.path == "/v1/audio/stream" and self.command == "GET":
                            chunk_id = query.get("chunk_id", [None])[0]
                            source_id = query.get("source_id", [None])[0]
                            at_ts_raw = query.get("at", [None])[0]
                            at_ts = float(at_ts_raw) if at_ts_raw is not None else None
                            fpath, ctype, rec_at = pipeline.resolve_audio_file(
                                chunk_id=chunk_id, source_id=source_id, at_timestamp=at_ts
                            )
                            self.respond_audio_file(fpath, ctype, {"X-MoMo-Chunk-Recorded-At": f"{rec_at:.3f}"})
                            return

                        if url.path == "/v1/transcription/status" and self.command == "GET":
                            self.respond(200, pipeline.transcription_status(service.speech_bridge)); return
                        if url.path == "/v1/transcription/retranscribe" and self.command == "POST":
                            body = json.loads(self._read_body_bytes(65_536) or b"{}")
                            result = pipeline.request_retranscribe(
                                body["source_id"],
                                only_failed=bool(body.get("only_failed", False)),
                            )
                            service.wake_audio_pipeline(vad=True, asr=True, acoustic=True)
                            self.respond(200, result); return

                        if url.path == "/v1/speech/settings":
                            if self.command == "GET":
                                self.respond(200, pipeline.read_settings()); return
                            if self.command in ("POST", "PATCH"):
                                body = json.loads(self._read_body_bytes(65_536) or b"{}")
                                result = pipeline.update_settings(body)
                                if not result.get("paused"):
                                    service.wake_audio_pipeline(vad=True, asr=True, acoustic=True)
                                self.respond(200, result); return
                        if url.path == "/v1/speech/dictate" and self.command == "POST":
                            audio_bytes, meta = self._read_audio_payload()
                            fname = self.headers.get("X-MoMo-Filename") or str(meta.get("filename") or "dictate.m4a")
                            result = pipeline.dictate_audio(service.speech_bridge, audio_bytes=audio_bytes, filename=fname)
                            self.respond(200, result); return

                        if url.path.startswith("/v1/voiceprints/"):
                            vp = pipeline.voiceprints
                        else:
                            vp = None

                        if url.path == "/v1/voiceprints/profiles":
                            if self.command == "GET":
                                compact = query.get("compact", ["0"])[0] == "1"
                                payload_out = {"profiles": vp.list_profiles(compact=compact)}
                                if query.get("include_guests", ["0"])[0] == "1":
                                    payload_out["unclaimed_guests"] = vp.list_unclaimed_guests()
                                self.respond(200, payload_out); return
                            if self.command == "POST":
                                body = json.loads(self._read_body_bytes(65_536) or b"{}")
                                prof = vp.create_or_update_profile(
                                    name=body.get("name", ""),
                                    is_owner=bool(body.get("is_owner", False)),
                                    aliases=body.get("aliases"),
                                    memory_file=body.get("memory_file"),
                                    notes=body.get("notes"),
                                )
                                self.respond(200, prof); return

                        m_prof = re.fullmatch(r"/v1/voiceprints/profiles/([A-Za-z0-9_-]+)", url.path)
                        if m_prof:
                            pid = m_prof.group(1)
                            if self.command == "GET":
                                prof = vp.get_profile(pid)
                                if not prof:
                                    raise FileNotFoundError("Voice profile not found")
                                self.respond(200, prof); return
                            if self.command == "PATCH":
                                body = json.loads(self._read_body_bytes(65_536) or b"{}")
                                existing = vp.get_profile(pid)
                                if not existing:
                                    raise FileNotFoundError("Voice profile not found")
                                prof = vp.create_or_update_profile(
                                    profile_id=pid,
                                    name=body.get("name", existing["name"]),
                                    is_owner=bool(body.get("is_owner", existing["is_owner"])),
                                    aliases=body.get("aliases"),
                                    memory_file=body.get("memory_file"),
                                    notes=body.get("notes"),
                                )
                                self.respond(200, prof); return
                            if self.command == "DELETE":
                                self.respond(200, vp.delete_profile(pid)); return

                        m_samples = re.fullmatch(r"/v1/voiceprints/profiles/([A-Za-z0-9_-]+)/samples", url.path)
                        if m_samples and self.command == "POST":
                            pid = m_samples.group(1)
                            audio_bytes, meta = self._read_audio_payload()
                            fname = self.headers.get("X-MoMo-Filename") or str(meta.get("filename") or "sample.m4a")
                            dev = self.headers.get("X-MoMo-Device-Kind") or str(meta.get("source_device") or "mac")
                            kind = str(meta.get("source_kind") or "enrollment")
                            result = pipeline.enroll_profile_sample_from_audio(
                                service.speech_bridge,
                                profile_id=pid,
                                audio_bytes=audio_bytes,
                                filename=fname,
                                source_device=dev,
                                source_kind=kind,
                            )
                            self.respond(200, result); return

                        m_sample_audio = re.fullmatch(r"/v1/voiceprints/profiles/([A-Za-z0-9_-]+)/samples/([A-Za-z0-9_-]+)/audio", url.path)
                        if m_sample_audio and self.command == "GET":
                            clip = vp.sample_clip_path(m_sample_audio.group(1), m_sample_audio.group(2))
                            if clip is None:
                                raise FileNotFoundError("Voice sample clip not found")
                            ctype = "audio/wav" if clip.suffix.lower() == ".wav" else "audio/mp4"
                            self.respond_audio_file(clip, ctype); return

                        m_sample_del = re.fullmatch(r"/v1/voiceprints/profiles/([A-Za-z0-9_-]+)/samples/([A-Za-z0-9_-]+)", url.path)
                        if m_sample_del and self.command == "DELETE":
                            self.respond(200, vp.delete_sample(m_sample_del.group(1), m_sample_del.group(2))); return

                        if url.path == "/v1/voiceprints/bind-transcript" and self.command == "POST":
                            body = json.loads(self._read_body_bytes(131_072) or b"{}")
                            async_rematch = bool(body.get("async_rematch", False))
                            result = vp.bind_transcript_speaker(
                                source_id=body["source_id"],
                                span_ids=body.get("span_ids"),
                                cluster_key=body.get("cluster_key"),
                                profile_id=body.get("profile_id"),
                                target_name=body.get("target_name"),
                                is_owner=bool(body.get("is_owner", False)),
                                enroll_voiceprint=bool(body.get("enroll_voiceprint", False)),
                                rematch_history=bool(body.get("rematch_history", True)),
                                async_rematch=async_rematch,
                                scope=str(body.get("scope") or "cluster"),
                                reason=str(body.get("reason") or "User voiceprint binding"),
                            )
                            if result.get("rematch_scheduled"):
                                service.schedule_voiceprint_rematch(profile_id=result.get("profile_id"))
                            self.respond(200, result); return

                        if url.path == "/v1/voiceprints/reject" and self.command == "POST":
                            body = json.loads(self._read_body_bytes(131_072) or b"{}")
                            result = vp.reject_speaker_match(
                                source_id=body["source_id"],
                                profile_id=body.get("profile_id"),
                                speaker_name=body.get("speaker_name"),
                                span_ids=body.get("span_ids"),
                                cluster_key=body.get("cluster_key"),
                                reason=str(body.get("reason") or "User rejected speaker match"),
                            )
                            self.respond(200, result); return

                        if url.path == "/v1/voiceprints/rematch" and self.command == "POST":
                            body = json.loads(self._read_body_bytes(65_536) or b"{}")
                            settings = pipeline.read_settings()
                            eff_thr = float(body.get("threshold") or settings.get("speaker_lock_threshold", 0.56))
                            eff_margin = float(body.get("margin") or settings.get("speaker_lock_margin", 0.08))
                            if body.get("profile_ids") is None and settings.get("auto_claim_guests", True):
                                vp.auto_claim_recurring_voices(
                                    threshold=eff_thr,
                                    margin=eff_margin,
                                    auto_adapt_enabled=bool(settings.get("auto_adapt_voiceprints", True)),
                                    auto_claim_enabled=True,
                                )
                            result = vp.rematch_history(
                                profile_ids=body.get("profile_ids"),
                                threshold=eff_thr,
                                margin=eff_margin,
                            )
                            self.respond(200, result); return

                        if url.path == "/v1/voiceprints/guests" and self.command == "GET":
                            limit = max(1, min(32, int(query.get("limit", ["8"])[0])))
                            min_rec = max(1, min(10, int(query.get("min_recordings", ["2"])[0])))
                            self.respond(200, {"guests": vp.list_unclaimed_guests(limit=limit, min_recordings=min_rec)}); return

                        if url.path == "/v1/voiceprints/guests/claim" and self.command == "POST":
                            body = json.loads(self._read_body_bytes(262_144) or b"{}")
                            async_rematch = bool(body.get("async_rematch", False))
                            result = vp.claim_unclaimed_guest(
                                clusters=body.get("clusters") or [],
                                profile_id=body.get("profile_id"),
                                target_name=body.get("target_name"),
                                is_owner=bool(body.get("is_owner", False)),
                                enroll_voiceprint=bool(body.get("enroll_voiceprint", True)),
                                rematch_history=bool(body.get("rematch_history", True)),
                                async_rematch=async_rematch,
                                reason=str(body.get("reason") or "User claimed recurring voice"),
                            )
                            if result.get("rematch_scheduled"):
                                service.schedule_voiceprint_rematch(profile_id=result.get("profile_id"))
                            self.respond(200, result); return

                        if url.path == "/v1/voiceprints/guests/dismiss" and self.command == "POST":
                            body = json.loads(self._read_body_bytes(262_144) or b"{}")
                            result = vp.dismiss_unclaimed_guest(clusters=body.get("clusters") or [])
                            self.respond(200, result); return

                        self.respond(404, {"error": {"code": "not_found", "message": "Unknown speech/voiceprint route"}}); return
                    if self.command == "POST":
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 8_000_000:
                            self.respond(413, {"error": {"code": "body_too_large", "message": "Source exceeds 8 MB; nothing was truncated or accepted"}})
                            return
                        body = json.loads(self.rfile.read(size))
                        if url.path == "/v1/sources":
                            result = store.sync_source(body)
                            if body["spans"]:
                                try:
                                    service.request("/momo/v1/proactive/ingest",
                                                    {"origin": "source_sync", "source_id": result["source_id"]})
                                except (OSError, ValueError):
                                    # The phone retries the same committed revision if its wakeup was lost.
                                    self.respond(503, {"error": {"code": "ingest_unavailable",
                                                                 "message": "Transcript saved; retry delivery"}})
                                    return
                        elif url.path == "/v1/device-telemetry":
                            result = sync_device_telemetry(store, body)
                            service.maybe_emit_life_pulse(store)
                        elif url.path == "/v1/keyboard-diag":
                            raw_log = body.get("log") if isinstance(body, dict) else None
                            if not isinstance(raw_log, str) or len(raw_log.encode("utf-8")) > 96_000:
                                self.respond(400, {"error": {"code": "invalid_keyboard_diag", "message": "Invalid keyboard diagnostics payload"}})
                                return
                            meta = {
                                "received_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                "app_version": str(body.get("app_version") or "")[:32],
                                "build": str(body.get("build") or "")[:32],
                                "os_version": str(body.get("os_version") or "")[:32],
                                "device_model": str(body.get("device_model") or "")[:64],
                            }
                            access_dir = service.data / "access"
                            access_dir.mkdir(parents=True, exist_ok=True)
                            diag_path = access_dir / "phone-keyboard-diag.log"
                            tmp_path = access_dir / "phone-keyboard-diag.log.tmp"
                            header = f"# meta {json.dumps(meta, ensure_ascii=False)}\n"
                            payload = header + raw_log[-65536:]
                            tmp_path.write_text(payload, encoding="utf-8")
                            os.chmod(tmp_path, 0o600)
                            os.replace(tmp_path, diag_path)
                            result = {"ok": True, "bytes": len(payload.encode("utf-8"))}
                        elif url.path == "/v1/health":
                            result = sync_health(store, body)
                            service.maybe_emit_life_pulse(store)
                        elif url.path == "/v1/phone-sources":
                            result = sync_phone_source(store, body)
                            service.maybe_emit_life_pulse(store)
                        elif url.path == "/v1/summaries":
                            result = recording_summary.enqueue(store, body, auto_background=body.get("user_requested") is not True,
                                                               hold=service.background_provider_hold())
                        elif url.path == "/v1/summaries/lookup":
                            result = recording_summary.completed_summaries(store, body["library_id"], body["revisions"])
                        elif url.path == "/v1/recordings/search":
                            result = MemorySearch(service.data).search(body.get("query"), kind="recording", limit=50)
                            result = {"matches": [{key: hit[key] for key in (
                                "source_id", "source_revision", "span_id", "source_offset", "source_end",
                                "text", "recorded_at", "speaker")} for hit in result["matches"]]}
                        elif url.path == "/v1/memories/forget":
                            identity, revision = body["id"], body.get("base_revision")
                            if isinstance(identity, str) and identity.startswith("momo-page-") and revision is None:
                                raise Conflict("Refresh memory before forgetting a notebook")
                            result = service.memory.forget(identity, revision, forget_person=lambda path: VoiceprintStore(store).forget_linked_profiles(path))
                        elif url.path == "/v1/memories/dream":
                            job, enqueued = memory_review.enqueue_manual_dream(store, service.data)
                            service.next_dispatch = 0
                            result = {"job_id": job["id"], "state": job["state"], "enqueued": enqueued}
                        elif url.path == "/v1/speakers/ack":
                            result = store.ack_speaker_relabels(body.get("ids") or [])
                        elif url.path == "/v1/connectors/email/oauth/start":
                            result = start_email_oauth(
                                service.data,
                                body,
                                on_connected=lambda: service.trigger_connector_sync("email"),
                            )
                        elif url.path == "/v1/connectors/email/key":
                            update_email_key(service.data, str(body.get("api_key") or ""))
                            result = {"updated": True}
                        elif url.path == "/v1/connectors/email/oauth/check":
                            result = refresh_email_oauth(service.data)
                            if result.get("new_connection"):
                                service.trigger_connector_sync("email")
                        elif url.path == "/v1/connectors/feishu/oauth/start":
                            result = start_feishu_oauth(
                                service.data,
                                body,
                                on_connected=lambda: service.trigger_connector_sync("feishu"),
                            )
                        elif url.path == "/v1/connectors/sync":
                            target = str(body.get("connector") or "all").strip()
                            result = sync_connectors(service.data, store, target)
                        elif url.path == "/v1/connectors/disconnect":
                            target = str(body.get("connector") or "").strip()
                            clear_data = bool(body.get("clear_data", False))
                            result = disconnect_connector(service.data, store, target, clear_data=clear_data)
                        else:
                            self.respond(404, {"error": {"code": "not_found", "message": "Unknown MoMo route"}}); return
                    elif url.path == "/v1/connectors":
                        result = connectors_status(service.data, store)
                    elif url.path == "/v1/connectors/items":
                        c_kind = query.get("connector", ["all"])[0]
                        c_limit = min(int(query.get("limit", ["30"])[0]), 100)
                        result = {"items": list_connector_items(store, connector=c_kind, limit=c_limit)}
                    elif url.path == "/v1/connectors/item":
                        item = read_connector_item(store, query.get("id", [""])[0])
                        if item is None:
                            self.respond(404, {"error": {"code": "not_found", "message": "Connector item not found"}}); return
                        result = item
                    elif url.path == "/v1/summaries":
                        result = recording_summary.read(store, query['id'][0], hold=service.background_provider_hold())
                    elif url.path == "/v1/device-telemetry":
                        result = read_device_telemetry(store, after, limit=min(limit, 50))
                    elif url.path == "/v1/situation":
                        result = read_situational_context(store, data_dir=service.data)
                    elif url.path == "/v1/health":
                        result = read_health(store, after, limit=min(limit, 50), category=query.get("category", ["all"])[0])
                    elif url.path == "/v1/phone-sources":
                        result = read_phone_sources(store, query.get("kind", [""])[0], after, limit=min(limit, 100))
                    elif url.path == "/v1/memories":
                        revision = query.get("revision", [None])[0]
                        since = query.get("since_revision", [None])[0]
                        result = service.memory.list(after, limit, int(revision) if revision is not None else None,
                                                     int(since) if since is not None else None)
                        result["workspace_id"] = connection["workspace_id"]
                    elif url.path == "/v1/sources":
                        summarize = query.get("summarize", ["0"])[0] == "1"
                        metadata_only = query.get("metadata_only", ["0"])[0] == "1"
                        order = query.get("order", ["id"])[0]
                        if order not in ("id", "updated_desc"):
                            raise ValueError("Invalid sources order")
                        result = store.list_sources(
                            after,
                            min(limit, 200),
                            summarize=summarize,
                            include_organization=False,
                            metadata_only=metadata_only,
                            order=order,
                        )
                        for item in result["items"]:
                            item["summary"] = item.pop("recorded_summary", None); item["organization"] = None
                    elif url.path == "/v1/source":
                        source_limit = min(int(query.get("limit", ["12000"])[0]), 24_000)
                        compact = query.get("compact", ["0"])[0] == "1"
                        result = store.read_source(
                            query["source_id"][0],
                            query["revision"][0],
                            int(query.get("offset", ["0"])[0]),
                            source_limit,
                            location_offset=int(query.get("location_offset", ["0"])[0]),
                            compact=compact,
                        )
                    elif url.path == "/v1/status":
                        blocked = service.background_provider_paused(time.time())
                        result = {"application": "MoMoAgent", "workspace_id": connection["workspace_id"],
                                  "engine": "superagent",
                                  "revision": store.revision, "source_sync": True,
                                  "memories_watermark": service.memory.stat_watermark(),
                                  "sources_watermark": store.sources_watermark(),
                                  "memory_writer": "SuperAgent",
                                  "memory_pending": store.db.execute("SELECT COUNT(*) FROM jobs WHERE state='running' OR (state='pending' AND ?)", (not blocked,)).fetchone()[0],
                                  "memory_needs_review": store.db.execute("SELECT COUNT(*) FROM jobs WHERE state='needs_review'").fetchone()[0]}
                        result['memory_review'] = memory_review.status(store, provider_blocked=blocked)
                        result['speaker_relabels'] = store.pending_speaker_relabels(limit=32)
                        result['speaker_exclusions'] = store.pending_speaker_exclusions()
                        result['retire_unknown_speaker'] = bool(store.db.execute(
                            "SELECT 1 FROM speaker_relabel_queue WHERE new_speaker='身份待确认' LIMIT 1"
                        ).fetchone())
                    else:
                        self.respond(404, {"error": {"code": "not_found", "message": "Unknown MoMo route"}}); return
                    self.respond(200, result)
                except Conflict as error:
                    self.respond(409, {"error": {"code": "revision_conflict", "message": str(error)}})
                except ComposioKeyRejectedError as error:
                    self.respond(400, {"error": {"code": "composio_key_rejected", "message": str(error)}})
                except ConnectorError as error:
                    self.respond(400, {"error": {"code": "connector_error", "message": str(error)}})
                except urllib.error.HTTPError as error:
                    detail = str(error)
                    try:
                        raw = error.read()
                        parsed = json.loads(raw.decode("utf-8")) if raw else {}
                        if isinstance(parsed, dict):
                            err_obj = parsed.get("error")
                            if isinstance(err_obj, str) and err_obj:
                                detail = err_obj
                            elif isinstance(err_obj, dict) and err_obj.get("message"):
                                detail = str(err_obj["message"])
                    except Exception:
                        pass
                    code = int(error.code) if 400 <= int(error.code) < 600 else 502
                    self.respond(code, {"error": {"code": "speech_engine_error", "message": detail}})
                except FileNotFoundError as error:
                    msg = "Audio or voiceprint resource is unavailable" if (
                        path.startswith("/v1/audio/") or path.startswith("/v1/voiceprints/")
                    ) else "Illustration is unavailable"
                    self.respond(404, {'error': {'code': 'not_found', 'message': msg}})
                except (ValueError, KeyError, TypeError) as error:
                    self.respond(400, {"error": {"code": "invalid_source", "message": str(error)}})
                except Exception as error:
                    logging.error("MoMo context transaction failed: %s", type(error).__name__)
                    self.respond(500, {"error": {"code": "storage_failure", "message": "MoMo context could not be committed"}})
                finally:
                    store.close()
                    if illustrations:
                        illustrations.close()

            do_GET = handle_request
            do_POST = handle_request
            do_PATCH = handle_request
            do_DELETE = handle_request

        address = urllib.parse.urlsplit(connection["data_url"])
        self.server = ThreadingHTTPServer(("127.0.0.1", address.port), Handler)
        self.server.daemon_threads = True
        self.threads = [threading.Thread(target=self.server.serve_forever, daemon=True, name="momo-sync"),
                        threading.Thread(target=self.dispatch, daemon=True, name="momo-transcript-dispatch"),
                        threading.Thread(target=self.dispatch_summaries, daemon=True, name="momo-summary-dispatch"),
                        threading.Thread(target=self.dispatch_audio_vad, daemon=True, name="momo-audio-vad"),
                        threading.Thread(target=self.dispatch_audio_live_transcription, daemon=True, name="momo-audio-asr-live"),
                        threading.Thread(target=self.dispatch_audio_backfill_transcription, daemon=True, name="momo-audio-asr-backfill"),
                        threading.Thread(target=self.dispatch_audio_acoustic, daemon=True, name="momo-audio-acoustic")]
        self.threads.append(threading.Thread(target=self.dispatch_illustrations, daemon=True, name='momo-life-illustrations'))
        self.threads.append(threading.Thread(target=self.dispatch_connectors, daemon=True, name="momo-connector-sync"))

    def start(self):
        try:
            store = ContextStore(self.directory)
            try:
                AudioPipeline(store, data_dir=self.data).recover_interrupted()
            finally:
                store.close()
        except Exception as exc:
            logging.warning("MoMo Mac audio startup recovery skipped: %s", exc)
        for thread in self.threads:
            thread.start()

    def schedule_voiceprint_rematch(self, profile_id: str | None = None) -> None:
        """Runs historical voiceprint rematch asynchronously with profile coalescing so
        interactive speaker binding HTTP requests return immediately without blocking UI."""
        lock = getattr(self, "_voiceprint_rematch_lock", None)
        if lock is None:
            self._voiceprint_rematch_lock = threading.Lock()
            self._voiceprint_rematch_pending: set[str] = set()
            self._voiceprint_rematch_all = False
            self._voiceprint_rematch_running = False
            lock = self._voiceprint_rematch_lock
        with lock:
            if profile_id:
                self._voiceprint_rematch_pending.add(str(profile_id))
            else:
                self._voiceprint_rematch_all = True
            if self._voiceprint_rematch_running:
                return
            self._voiceprint_rematch_running = True

        def _run():
            while not self.stopped.is_set():
                with lock:
                    if not self._voiceprint_rematch_all and not self._voiceprint_rematch_pending:
                        self._voiceprint_rematch_running = False
                        return
                    run_all = self._voiceprint_rematch_all
                    pids = None if run_all else sorted(self._voiceprint_rematch_pending)
                    self._voiceprint_rematch_all = False
                    self._voiceprint_rematch_pending.clear()
                store = None
                try:
                    store = ContextStore(self.directory)
                    pipeline = AudioPipeline(store, data_dir=self.data)
                    settings = pipeline.read_settings()
                    pipeline.voiceprints.rematch_history(
                        profile_ids=pids,
                        threshold=float(settings.get("speaker_lock_threshold", 0.56)),
                        margin=float(settings.get("speaker_lock_margin", 0.08)),
                    )
                    self.notify_domain_changed("voiceprints")
                    self.notify_domain_changed("transcripts")
                except Exception as exc:
                    logging.warning("Background voiceprint rematch failed: %s", exc)
                finally:
                    if store is not None:
                        store.close()
            with lock:
                self._voiceprint_rematch_running = False

        threading.Thread(target=_run, daemon=True, name="momo-voiceprint-rematch").start()

    def trigger_connector_sync(self, connector: str = "all") -> None:
        # An OAuth callback can arrive while periodic sync is reading the previous
        # credentials. Preserve one follow-up per connector instead of dropping it.
        with self._connector_sync_lock:
            self._pending_connectors.add(connector)
            self._connector_wake.set()

    def dispatch_connectors(self):
        while True:
            self._connector_wake.wait()
            with self._connector_sync_lock:
                if self.stopped.is_set():
                    return
                connector = self._pending_connectors.pop() if len(self._pending_connectors) == 1 else "all"
                self._pending_connectors.clear()
                self._connector_wake.clear()
            try:
                store = ContextStore(self.directory)
                try:
                    sync_connectors(self.data, store, connector)
                finally:
                    store.close()
            except Exception as exc:
                logging.warning("MoMo connector sync failed: %s", type(exc).__name__)

    def wake_audio_pipeline(self, *, vad: bool = True, asr: bool = True, acoustic: bool = False) -> None:
        if vad:
            self.audio_vad_wake.set()
        if asr:
            self.audio_live_wake.set()
            self.audio_backfill_wake.set()
        if acoustic:
            self.audio_acoustic_wake.set()

    def close(self):
        _EMAIL_OAUTH.stop()
        _FEISHU_OAUTH.stop()
        self.stopped.set()
        self._connector_wake.set()
        self.illustration_wake.set()
        self.wake_audio_pipeline(vad=True, asr=True, acoustic=True)
        if self.threads[0].is_alive():
            self.server.shutdown()
        self.server.server_close()
        for thread in self.threads:
            if thread.ident is not None:
                thread.join(timeout=6)

    def _notify_audio_source_committed(self, source_id: str, _sync_res: dict) -> None:
        try:
            self.request("/momo/v1/proactive/ingest", {"origin": "mac_audio_transcription", "source_id": source_id})
        except Exception:
            pass
        self.illustration_wake.set()
        self.next_dispatch = 0
        self.notify_domain_changed("transcripts")

    def dispatch_audio_vad(self):
        """Dedicated CPU Silero VAD thread (~0.13s/min, newest-first) feeding ASR & acoustic queues immediately."""
        while not self.stopped.is_set():
            self.audio_vad_wake.wait(4.0)
            self.audio_vad_wake.clear()
            if self.stopped.is_set():
                break
            store = ContextStore(self.directory)
            try:
                pipeline = AudioPipeline(store, data_dir=self.data)
                while not self.stopped.is_set():
                    stats = pipeline.process_pending_vad_batch(self.speech_bridge, limit=4, analyze_acoustic=False)
                    if stats["speech"] > 0:
                        self.audio_live_wake.set()
                        self.audio_backfill_wake.set()
                    if stats["speech"] > 0 or stats["silent"] > 0:
                        self.audio_acoustic_wake.set()
                    if stats["processed"] == 0:
                        break
            except Exception as error:
                logging.error("MoMo audio VAD dispatch failed: %s: %s", type(error).__name__, error)
            finally:
                store.close()

    def dispatch_audio_live_transcription(self):
        """Dedicated Live-Lane ASR thread (fresh speech <= 10 min, fast 60s short-KV windows)."""
        while not self.stopped.is_set():
            self.audio_live_wake.wait(2.0)
            self.audio_live_wake.clear()
            if self.stopped.is_set():
                break
            store = ContextStore(self.directory)
            ran_any = False
            try:
                pipeline = AudioPipeline(store, data_dir=self.data)
                while not self.stopped.is_set():
                    res = pipeline.process_next_transcription_window(
                        self.speech_bridge,
                        lane="live",
                        on_source_committed=self._notify_audio_source_committed,
                    )
                    if res is None:
                        break
                    ran_any = True
            except Exception as error:
                logging.error("MoMo audio live ASR dispatch failed: %s: %s", type(error).__name__, error)
            finally:
                store.close()
                if ran_any and not self.stopped.is_set():
                    self.audio_backfill_wake.set()

    def dispatch_audio_backfill_transcription(self):
        """Dedicated Backfill-Lane ASR thread (newest historical session first; yields immediately to Live Lane)."""
        last_prune = 0.0
        while not self.stopped.is_set():
            self.audio_backfill_wake.wait(4.0)
            self.audio_backfill_wake.clear()
            if self.stopped.is_set():
                break
            store = ContextStore(self.directory)
            try:
                pipeline = AudioPipeline(store, data_dir=self.data)
                while not self.stopped.is_set():
                    if pipeline.has_ready_live_window():
                        self.audio_live_wake.set()
                        break
                    res = pipeline.process_next_transcription_window(
                        self.speech_bridge,
                        lane="backfill",
                        on_source_committed=self._notify_audio_source_committed,
                    )
                    if res is None:
                        break
                now = time.monotonic()
                if now - last_prune >= 3600:
                    pipeline.prune_expired_audio()
                    last_prune = now
            except Exception as error:
                logging.error("MoMo audio backfill ASR dispatch failed: %s: %s", type(error).__name__, error)
            finally:
                store.close()

    def dispatch_audio_acoustic(self):
        """Dedicated low-priority Metal GPU acoustic tagging thread; never blocks VAD or ASR."""
        while not self.stopped.is_set():
            self.audio_acoustic_wake.wait(6.0)
            self.audio_acoustic_wake.clear()
            if self.stopped.is_set():
                break
            store = ContextStore(self.directory)
            try:
                pipeline = AudioPipeline(store, data_dir=self.data)
                while not self.stopped.is_set():
                    stats = pipeline.process_pending_acoustic_batch(self.speech_bridge, limit=4)
                    if stats["processed"] == 0 or stats["failed"] > 0:
                        break
            except Exception as error:
                logging.error("MoMo audio acoustic dispatch failed: %s: %s", type(error).__name__, error)
            finally:
                store.close()

    def notify_domain_changed(self, resource: str) -> None:
        """Best-effort ephemeral SSE invalidation hint so connected iPhones refresh immediately."""
        conn = getattr(self, "connection", None)
        if not isinstance(conn, dict) or not conn.get("base_url") or not conn.get("assistant_id"):
            return
        try:
            self.request("/momo/v1/conversation/invalidate", {"resource": resource})
        except urllib.error.HTTPError as error:
            logging.warning("MoMo domain invalidation rejected (%s) for %s", error.code, resource)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            logging.debug("MoMo domain invalidation unavailable for %s: %s", resource, error)

    def request(self, path, body=None, operation=None):
        headers = {"Authorization": "Bearer " + self.key, "Content-Type": "application/json",
                   "X-MoMo-Session-Key": "momo-memory:" + self.connection["assistant_id"]}
        if operation:
            headers["Idempotency-Key"] = operation
        request = urllib.request.Request(self.connection["base_url"] + path,
            data=json.dumps(body, sort_keys=True).encode() if body is not None else None, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=5) as response:
            return json.load(response)

    def background_provider_hold(self, now=None):
        from provider_notice import background_provider_hold
        return background_provider_hold(self.data, None, now)

    def background_provider_paused(self, now):
        return bool(self.background_provider_hold(now))

    def reconcile_provider_failure(self, store, table, snapshot, job):
        if not snapshot.get("provider_issue"):
            return False
        if job["state"] != "waiting_provider":
            store.db.execute(f"""UPDATE {table} SET state='waiting_provider',error=?
                WHERE id=? AND run_id=? AND state='running'""",
                (snapshot["provider_issue"], job["id"], snapshot["run_id"]))
        elif not self.background_provider_paused(time.time()):
            if table == "memory_reviews" and json.loads(job["input"]).get("daily"):
                # A new Dream attempt needs its checkpointed prompt and the frozen snapshot.
                memory_review.retry_completed(store, table, job, snapshot["provider_issue"], provider_resume=True)
            else:
                self.request("/v1/runs", {"session_id": snapshot["session_id"], "input": "resume",
                                          "resume_failed_at": snapshot["updated_at"]}, job["id"])
                store.db.execute(f"UPDATE {table} SET state='running',error=NULL WHERE id=? AND state='waiting_provider'",
                                 (job["id"],))
        return True

    def maybe_emit_life_pulse(self, store, now=None):
        conn = getattr(self, "connection", None)
        if not isinstance(conn, dict) or not conn.get("base_url") or not conn.get("assistant_id"):
            return None
        ts = time.time() if now is None else float(now)
        try:
            eng_file = Path(self.data) / "runtime/engine.json"
            if eng_file.is_file() and json.loads(eng_file.read_text(encoding="utf-8")).get("proactive_mode") == "off":
                return None
            if self.background_provider_paused(ts):
                return None
            return life_pulse.maybe_emit_pulse(
                store,
                lambda payload: self.request("/momo/v1/proactive/ingest", payload),
                data_dir=self.data,
                now=ts,
            )
        except Exception:
            return None

    def dispatch(self):
        # Only durable admission/reconciliation. Active runtime owns model calls, tools and execution.
        while not self.stopped.wait(2):
            store = ContextStore(self.directory)
            try:
                now = time.time()
                if time.monotonic() >= getattr(self, "next_pulse_dispatch", 0):
                    self.next_pulse_dispatch = time.monotonic() + 30
                    self.maybe_emit_life_pulse(store, now=now)
                if time.monotonic() >= getattr(self, "next_connector_sync", 0):
                    self.next_connector_sync = time.monotonic() + 900
                    if has_connector_config(self.data):
                        self.trigger_connector_sync("all")
                blocked = self.background_provider_paused(now)
                # Reconcile a known active run once even while the provider is unavailable.
                # Parked or unadmitted work becomes eligible again only after recovery.
                for table, advance in (("memory_reviews", self.advance_review), ("jobs", self.advance_job)):
                    job = store.db.execute(f"""SELECT * FROM {table} WHERE state='running' OR
                        (? AND (state='waiting_provider' OR (state='pending' AND first_attempt IS NOT NULL)))
                        ORDER BY rowid LIMIT 1""", (not blocked,)).fetchone()
                    if job:
                        advance(store, job)
                        break
                if job or blocked:
                    continue
                manual = store.db.execute(
                    "SELECT * FROM memory_reviews WHERE state='pending' AND json_extract(input,'$.manual_requested_at') IS NOT NULL ORDER BY rowid LIMIT 1"
                ).fetchone()
                if manual:
                    self.advance_review(store, manual)
                    continue
                if time.monotonic() >= self.next_dispatch and memory_review.chat_idle(self.data, now):
                    self.next_dispatch = time.monotonic() + 60
                    memory_review.recover_empty_legacy(store, memory_home(self.data))
                    review = memory_review.next_review(store, self.data, now)
                    if review:
                        self.advance_review(store, review)
                    elif time.monotonic() >= getattr(self, "next_feedback_consolidate", 0):
                        self.next_feedback_consolidate = time.monotonic() + 300
                        import chat_feedback

                        fb_res = chat_feedback.run_idle_consolidation(
                            self.data, now_ts=now, stop=self.stopped
                        )
                        if fb_res.get("status") == "done" and (
                            fb_res.get("proposals_added")
                            or fb_res.get("rules_updated")
                            or fb_res.get("observing_added")
                        ):
                            self.notify_domain_changed("memories")
                        elif (
                            not self.stopped.is_set()
                            and fb_res.get("status") == "skipped"
                            and time.monotonic() >= getattr(self, "next_feedback_maintenance", 0)
                        ):
                            self.next_feedback_maintenance = time.monotonic() + 900
                            maint = chat_feedback.run_idle_maintenance(self.data, now_ts=now)
                            if maint.get("revoked") or maint.get("edited") or maint.get("archived"):
                                self.notify_domain_changed("memories")
            except Exception as error:
                logging.error("MoMo memory dispatch transaction failed: %s", type(error).__name__)
            finally:
                store.close()

    def dispatch_summaries(self):
        while not self.stopped.wait(2):
            store = ContextStore(self.directory)
            try:
                recording_summary.recover_provider_failures(store, self.data)
                recording_summary.prune_orphaned_auto_jobs(store)
                job = recording_summary.next_job(store, provider_blocked=self.background_provider_paused(time.time()))
                if job:
                    before = (job["state"], job["result"], job["error"])
                    recording_summary.advance(store, job, self.request)
                    after = store.db.execute(
                        "SELECT state, result, error FROM recording_summaries WHERE id=?",
                        (job["id"],),
                    ).fetchone()
                    if after is not None and (after["state"], after["result"], after["error"]) != before:
                        self.notify_domain_changed("summaries")
            except Exception as error:
                logging.error('MoMo summary dispatch failed: %s', type(error).__name__)
            finally:
                store.close()

    def dispatch_illustrations(self):
        # A separate worker and idle admission keep image work out of chat and summary queues.
        while not self.stopped.is_set():
            self.illustration_wake.wait(30)
            self.illustration_wake.clear()
            if self.stopped.is_set():
                break
            if self.background_provider_paused(time.time()):
                continue
            store = ContextStore(self.directory)
            illustrations = LifeIllustrations(self.data)
            try:
                from life_illustration_generator import create_illustration_generator
                generator = create_illustration_generator(self.data)
                if generator.availability()['supported']:
                    illustrations.scan(store)
                    manual = self.illustration_manual.is_set()
                    if manual:
                        self.illustration_manual.clear()
                    while not self.stopped.is_set() and (manual or memory_review.chat_idle(self.data, time.time(), idle_seconds=60)):
                        manual = False
                        if not illustrations.advance(generator, store):
                            break
                        self.notify_domain_changed("illustrations")
                else:
                    illustrations.reconcile(store)
            except Exception as error:
                logging.error('MoMo illustration dispatch failed: %s', type(error).__name__)
            finally:
                illustrations.close(); store.close()

    @staticmethod
    def review_timed_out(job, snapshot, now):
        if snapshot.get("updated_at"):
            return now - float(snapshot["updated_at"]) > 420
        # Older gateways do not publish tool-round progress.
        return ((job["first_attempt"] and now - job["first_attempt"] > 420)
                or (job["replay_before"] and now >= job["replay_before"]))

    def advance_job(self, store, job):
        try:
            if not job["run_id"] and self.background_provider_paused(time.time()):
                return
            if job["run_id"]:
                snapshot = self.request("/v1/runs/" + urllib.parse.quote(job["run_id"], safe=""))
            else:
                batch = transcript_ingestion.prepare(store, job)
                if not batch["passages"]:
                    transcript_ingestion.finish(store, job)
                    return
                first, deadline = job["first_attempt"], job["replay_before"]
                if first is None:
                    guarantee = self.request("/v1/capabilities")["features"]["runs_idempotency"]
                    if not guarantee.get("durable") or not guarantee.get("supported") or guarantee.get("retention_seconds", 0) <= 120:
                        raise Conflict("Gateway lacks durable transcript admission")
                    first = time.time(); deadline = first + guarantee["retention_seconds"] - 60
                    claimed = store.db.execute("UPDATE jobs SET first_attempt=?,replay_before=? WHERE id=? AND state='pending'",
                                               (first, deadline, job["id"])).rowcount
                    if not claimed:
                        return  # A source update superseded this unadmitted batch.
                if time.time() >= deadline:
                    raise Conflict("Memory admission receipt expired; inspect the original run")
                prompt = transcript_ingestion.prompt(batch)
                snapshot = self.request("/v1/runs", {"input": prompt, "session_id": "momo-transcript-" + job["id"]}, job["id"])
                store.db.execute("UPDATE jobs SET run_id=?,state='running',error=NULL WHERE id=? AND state='pending'",
                                 (snapshot["run_id"], job["id"]))
                snapshot = self.request("/v1/runs/" + urllib.parse.quote(snapshot["run_id"], safe=""))
            if snapshot.get("session_id") != "momo-transcript-" + job["id"] or not snapshot.get("run_id") or (job["run_id"] and snapshot["run_id"] != job["run_id"]):
                raise Conflict("Memory task identity mismatch")
            if job["state"] == "waiting_provider" and snapshot["status"] != "failed":
                store.db.execute("UPDATE jobs SET state='running',error=NULL WHERE id=? AND state='waiting_provider'", (job["id"],))
            status = snapshot["status"]
            if status == "completed":
                receipt = memory_review.outcome(memory_home(self.data), snapshot['session_id'], snapshot.get('output'))
                transcript_ingestion.finish(store, job, receipt)
                self.notify_domain_changed("memories")
            elif status == 'failed':
                if not self.reconcile_provider_failure(store, 'jobs', snapshot, job):
                    memory_review.handle_failed_run(store, 'jobs', job, snapshot)
            elif status in {"started", "queued", "running", "stopping"}:
                now_ts = time.time()
                if self.review_timed_out(job, snapshot, now_ts):
                    if memory_review.retry_completed(store, 'jobs', job, 'Memory run timed out'):
                        return
                    raise Conflict("Memory execution timed out")
            else:
                raise Conflict("Memory execution needs review: " + status)
        except Exception as error:
            from provider_notice import provider_refusal
            if provider_refusal(error):
                store.db.execute("""UPDATE jobs SET first_attempt=NULL,replay_before=NULL
                    WHERE id=? AND state='pending' AND run_id IS NULL""", (job['id'],))
                return
            if isinstance(error, urllib.error.HTTPError) and error.code == 404 and job["run_id"]:
                if memory_review.retry_completed(store, 'jobs', job, 'Memory run missing'):
                    return
            review = isinstance(error, Conflict) or isinstance(error, urllib.error.HTTPError) and error.code in {400, 403, 404, 409, 410, 422}
            # Keep the same admission key after a transient failure or lost acknowledgement.
            store.db.execute("UPDATE jobs SET state=CASE WHEN ? THEN 'needs_review' ELSE state END,error=? WHERE id=? AND state IN ('pending','running','waiting_provider')",
                             (int(review), str(error)[:500], job["id"]))

    def advance_review(self, store, job):
        session = 'momo-review-' + job['id']
        try:
            if not job["run_id"] and self.background_provider_paused(time.time()):
                return
            if job['run_id']:
                snapshot = self.request('/v1/runs/' + urllib.parse.quote(job['run_id'], safe=''))
            else:
                deadline = job['replay_before']
                if job['first_attempt'] is None:
                    guarantee = self.request('/v1/capabilities')['features']['runs_idempotency']
                    if not guarantee.get('durable') or not guarantee.get('supported') or guarantee.get('retention_seconds', 0) <= 120:
                        raise Conflict('Gateway lacks durable memory admission')
                    first = time.time(); deadline = first + guarantee['retention_seconds'] - 60
                    with store.write():
                        job = store.db.execute("""UPDATE memory_reviews SET first_attempt=?,replay_before=?
                            WHERE id=? AND state='pending' AND first_attempt IS NULL RETURNING *""",
                            (first, deadline, job['id'])).fetchone()
                        if job is None:
                            return
                        if json.loads(job['input']).get('daily'):
                            job = daily_review.skip_superseded_in_transaction(store, job)
                if time.time() >= deadline:
                    raise Conflict('Memory review admission receipt expired; inspect the original run')
                prompt = daily_review.prompt(store, job) if json.loads(job['input']).get('daily') else memory_review.prompt(job)
                snapshot = self.request('/v1/runs', {'input': prompt, 'session_id': session}, job['id'])
                store.db.execute("UPDATE memory_reviews SET run_id=?,state='running',error=NULL WHERE id=?", (snapshot['run_id'],job['id']))
                snapshot = self.request('/v1/runs/' + urllib.parse.quote(snapshot['run_id'], safe=''))
            if snapshot.get('session_id') != session or not snapshot.get('run_id') or (job['run_id'] and snapshot['run_id'] != job['run_id']):
                raise Conflict('Memory review identity mismatch')
            if job["state"] == "waiting_provider" and snapshot["status"] != "failed":
                store.db.execute("UPDATE memory_reviews SET state='running',error=NULL WHERE id=? AND state='waiting_provider'", (job["id"],))
            if snapshot['status'] == 'completed':
                receipt = memory_review.outcome(memory_home(self.data), session, snapshot.get('output'))
                memory_review.finish(store, job, receipt, memory_home(self.data))
                self.notify_domain_changed("memories")
            elif snapshot['status'] == 'failed':
                if not self.reconcile_provider_failure(store, 'memory_reviews', snapshot, job):
                    memory_review.handle_failed_run(store, 'memory_reviews', job, snapshot)
            elif snapshot['status'] in {'started','queued','running','stopping'}:
                # The gateway owns the idle timeout. Only it can say a worker
                # has stopped writing; polling a stale heartbeat cannot.
                return
            else:
                raise Conflict('Memory review execution needs review: ' + snapshot['status'])
        except Exception as error:
            from provider_notice import provider_refusal
            if provider_refusal(error):
                store.db.execute("""UPDATE memory_reviews SET first_attempt=NULL,replay_before=NULL
                    WHERE id=? AND state='pending' AND run_id IS NULL""", (job['id'],))
                return
            if isinstance(error, urllib.error.HTTPError) and error.code == 404 and job['run_id']:
                if memory_review.retry_completed(store, 'memory_reviews', job, 'Memory review run missing'):
                    return
            review = isinstance(error, Conflict) or isinstance(error, urllib.error.HTTPError) and error.code in {400,403,404,409,410,422}
            store.db.execute("UPDATE memory_reviews SET state=CASE WHEN ? THEN 'needs_review' ELSE state END,error=? WHERE id=? AND state IN ('pending','running','waiting_provider')",
                             (int(review),str(error)[:500],job['id']))
