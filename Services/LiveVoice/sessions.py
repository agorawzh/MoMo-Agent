"""The single-user voice gateway owns each agent until its phone hangs up."""

import base64
import hashlib
import hmac
import json
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from agora_agent.agentkit.token import generate_client_token, generate_convo_ai_token
from diagnostics import CallJournal
from desktop_loop import BrowseTurns
from computer_agent import warm_image
import review_tool
import vision_cache

HTTP = build_opener(ProxyHandler({}))
TTS_SAMPLE_RATE_HZ = 16_000


class CallError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


class ConvAI:
    """Provider operations. Calls owns admission, retries and history delivery."""

    def __init__(self, calls):
        self.calls = calls
        self.env = calls.env

    def binding(self, call_id):
        return {
            "appID": self.env["AGORA_APP_ID"],
            "channel": self.calls.channel(call_id),
            "uid": int(self.env["AGORA_USER_UID"]),
            "agentUID": int(self.env["AGORA_AGENT_UID"]),
        }

    def discover(self, room):
        # The list endpoint filters by channel on the server; its rows omit the channel name.
        for state in ("RUNNING", "STARTING"):
            page = self.calls.api(
                "/agents?"
                + urlencode({"channel": room, "state": state})
            )
            items = page["data"]["list"]
            if items:
                return items[0]["agent_id"]
        return None

    def join(self, call_id, rtc, ready, event):
        app, certificate = rtc["appID"], self.env["AGORA_APP_CERTIFICATE"]
        room, agent, user = rtc["channel"], rtc["agentUID"], rtc["uid"]
        secret = self.calls.callback_key(call_id)
        reply = self.calls.api(
            "/join",
            {
                "name": room,
                "properties": {
                    "channel": room,
                    "token": generate_convo_ai_token(
                        app, certificate, room, agent, token_expire=86400
                    ),
                    "agent_rtc_uid": str(agent),
                    "remote_rtc_uids": [str(user)],
                    "idle_timeout": 35,
                    "asr": {"vendor": "fengming", "language": "zh-CN"},
                    **({"advanced_features": {"enable_tools": True}} if ready.get("meeting_reviews") else {}),
                    "turn_detection": {
                        "mode": "default",
                        "config": {
                            "start_of_speech": {"mode": "semantic"},
                            "end_of_speech": {
                                "mode": "semantic",
                                "semantic_config": {
                                    "silence_duration_ms": 480,
                                    "max_wait_ms": 3000,
                                    "pause_state_enabled": True,
                                },
                            },
                        },
                    },
                    "llm": {
                        **({"tools": [review_tool.tool(
                            self.env["MOMO_LLM_URL"], call_id + "." + self.calls.tool_key(call_id)
                        )]} if ready.get("meeting_reviews") else {}),
                        "greeting_message": (
                            event["opening"] if event
                            else self.env.get("MOMO_CONVAI_GREETING", "").strip() or "我在。"
                        ),
                        "url": self.env["MOMO_LLM_URL"],
                        "api_key": secret,
                        "vendor": "custom",
                        "style": "openai",
                        "max_history": 16,
                        "params": {"model": "momo-voice"},
                        "system_messages": [
                            {
                                "role": "system",
                                "content": "你是 MoMo，一位私人助手。",
                            }
                        ],
                    },
                    "tts": {
                        "vendor": "generic_http",
                        "url": self.env["MOMO_TTS_URL"],
                        "headers": {"Authorization": "Bearer " + secret},
                        "params": {
                            "model": self.env["BYTEDANCE_TTS_RESOURCE_ID"],
                            "voice": self.env["BYTEDANCE_TTS_VOICE_TYPE"],
                            "sample_rate": TTS_SAMPLE_RATE_HZ,
                            "response_format": "pcm",
                        },
                    },
                },
            },
        )
        return reply["agent_id"]

    def credentials(self, rtc):
        expires = 86400
        return {
            **rtc,
            "token": generate_client_token(
                rtc["appID"], self.env["AGORA_APP_CERTIFICATE"], rtc["channel"], rtc["uid"],
                token_expire=expires,
            ),
            "expiresAt": time.time() + expires - 5,
        }

    def history(self, agent):
        return self.calls.api("/agents/" + agent + "/history").get("contents", [])

    def heartbeat(self, agent):
        # ConvAI exposes liveness via history. Only probe status on an ambiguous 400.
        try:
            return self.history(agent)
        except HTTPError as error:
            if error.code == 404:
                return None
            if error.code != 400:
                raise
            details = self.calls.api("/agents/" + agent)
            if str(details.get("status", "")).upper() in ("4", "6", "STOPPED", "FAILED"):
                return None
            raise

    def leave(self, agent):
        try:
            self.calls.api("/agents/" + agent + "/leave", {})
        except HTTPError as error:
            if error.code != 404:
                raise


class Calls:
    def __init__(self, env, state, *, pipecat=None):
        self.env = env
        self.engines = {"convai": ConvAI(self)}
        if pipecat is not None:
            self.engines["pipecat"] = pipecat
        self.lock = threading.RLock()
        self.browsing = BrowseTurns()
        self.frame_lock = threading.Lock()
        self.prepared = {}
        self.warming = threading.BoundedSemaphore(2)
        self.visual_pair_prefix = env.get("MOMO_DIVE_PAIR_PREFIX") == "1"
        self.visual_command_schema = env.get("MOMO_DIVE_COMMAND_SCHEMA", "1") == "1"
        # Opt in only with a measured block size for this serving instance.
        size = env.get("MOMO_DIVE_KV_BLOCK_TOKENS", "")
        self.ax_block = (int(size) if env.get("MOMO_DIVE_AX_PREFIX") == "1" and
                         isinstance(size, str) and size.isdecimal() and len(size) <= 6 else 0)
        self.image_calibration = None
        self.invite_changed = threading.Condition()
        self.path = Path(state) / "calls.sqlite"
        with closing(self.db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS calls(
                id TEXT PRIMARY KEY, agent TEXT, state TEXT NOT NULL, created REAL NOT NULL,
                pending_history TEXT, history_hash TEXT)""")
            with db:
                db.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(calls)")}
                if "engine" not in columns:
                    db.execute("ALTER TABLE calls ADD COLUMN engine TEXT NOT NULL DEFAULT 'convai'")
                if "rtc" not in columns:
                    db.execute("ALTER TABLE calls ADD COLUMN rtc TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS audio_capture(
                call_id TEXT PRIMARY KEY REFERENCES calls(id) ON DELETE CASCADE)""")
            db.execute("""CREATE TABLE IF NOT EXISTS history_outbox(
                call_id TEXT, signature TEXT, payload TEXT NOT NULL,
                PRIMARY KEY(call_id,signature))""")
            db.execute("""CREATE TABLE IF NOT EXISTS voice_invitations(
                id TEXT PRIMARY KEY, reason TEXT NOT NULL, opening TEXT NOT NULL, context TEXT NOT NULL,
                expires REAL NOT NULL, ignored INTEGER NOT NULL DEFAULT 0, call_id TEXT UNIQUE)""")
            db.execute("""CREATE TABLE IF NOT EXISTS voice_tool_calls(
                call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE, tool_id TEXT NOT NULL,
                operation TEXT NOT NULL, question TEXT NOT NULL, hint TEXT NOT NULL, parent TEXT, result TEXT,
                PRIMARY KEY(call_id,tool_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS review_invitations(
                id TEXT PRIMARY KEY REFERENCES voice_invitations(id) ON DELETE CASCADE)""")
            db.execute("""INSERT OR IGNORE INTO history_outbox
                SELECT id,history_hash,pending_history FROM calls WHERE pending_history IS NOT NULL""")
            db.execute(
                "UPDATE calls SET pending_history=NULL WHERE pending_history IS NOT NULL"
            )
        self.base = (
            "https://api.agora.io/cn/api/conversational-ai-agent/v2/projects/"
            + env["AGORA_APP_ID"]
        )
        self.authorization = (
            "Basic "
            + base64.b64encode(
                (env["AGORA_CUSTOMER_ID"] + ":" + env["AGORA_CUSTOMER_SECRET"]).encode()
            ).decode()
        )

    def db(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        db.execute("PRAGMA foreign_keys=ON")
        db.row_factory = sqlite3.Row
        return db

    def callback_key(self, call_id):
        signature = hmac.new(
            self.env["MOMO_LLM_API_KEY"].encode(), call_id.encode(), hashlib.sha256
        ).hexdigest()
        return call_id + "." + signature

    def journal(self, call_id):
        return CallJournal(self.path.parent, call_id)

    def window_proof(self, call_id):
        return hmac.new(self.callback_key(call_id).encode(), b"voice-window", hashlib.sha256).hexdigest()

    def window_credentials(self, call_id, engine):
        if engine != "pipecat":
            return {}
        # Retries of the same admission return the same proof. Only its digest goes to the Mac.
        proof = self.window_proof(call_id)
        try:
            result = self.mac("/desktop/open", {"id": call_id, "digest": hashlib.sha256(proof.encode()).hexdigest()})
        except (OSError, ValueError):
            return {}
        return {"windowProof": proof} if result.get("status") == "ready" else {}

    def tool_key(self, call_id):
        return hmac.new(self.callback_key(call_id).encode(), b"meeting-review", hashlib.sha256).hexdigest()

    def tool_call(self, bearer):
        call, _, signature = bearer.partition(".")
        if len(call) != 36 or not hmac.compare_digest(signature.encode(), self.tool_key(call).encode()):
            return None
        with closing(self.db()) as db:
            active = db.execute(
                "SELECT 1 FROM calls WHERE id=? AND state='active' AND engine='convai'", (call,)
            ).fetchone()
            return call if active else None

    def retains_audio(self, call_id):
        with closing(self.db()) as db:
            return db.execute("SELECT 1 FROM audio_capture WHERE call_id=?", (call_id,)).fetchone() is not None

    def authorize_callback(self, bearer):
        call_id = bearer.partition(".")[0]
        if len(call_id) != 36 or not hmac.compare_digest(
            bearer.encode(), self.callback_key(call_id).encode()
        ):
            return None
        with closing(self.db()) as db:
            row = db.execute(
                "SELECT state FROM calls WHERE id=? AND engine='convai'", (call_id,)
            ).fetchone()
        return (
            call_id
            if row and row["state"] in ("starting", "active", "stopping")
            else None
        )

    def api(self, path, body=None):
        req = Request(
            self.base + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": self.authorization,
                "Content-Type": "application/json",
            },
        )
        with HTTP.open(req, timeout=10) as res:
            return json.loads(res.read() or b"{}")

    def clear_frame(self, call, revision=None, ticket=None):
        with self.frame_lock:
            entry = self.prepared.get(call)
            if not entry or (revision and entry["revision"] != revision):
                return
            if ticket is None or entry["ticket"] is ticket:
                self.prepared.pop(call)

    def _warm_frame(self, call, entry, system):
        started = time.monotonic()
        image_id = uuid.uuid4().hex
        journal = self.journal(call)
        shape = None
        prefix = ""
        selection = "off"
        try:
            with self.frame_lock:
                if self.prepared.get(call) is not entry:
                    return
                calibration = self.image_calibration
            if self.ax_block and entry.get("ax_geometry"):
                shape = vision_cache.image_shape(entry["jpeg"])
                selection = "calibrate"
                if shape and calibration and (system, shape) == calibration[:2]:
                    # Optional lookup runs on this bounded worker, never in mac(start).
                    geometry = self._mac_request("/desktop/preobserve", {
                        "id": call, "revision": entry["revision"], "ax_for": entry["observation"]
                    }, timeout=.45)
                    with self.frame_lock:
                        if self.prepared.get(call) is not entry:
                            return
                    if (not isinstance(geometry, dict) or geometry.get("status") not in ("ok", "unavailable")
                            or (geometry["status"] == "ok" and geometry.get("frame") != entry["observation"])):
                        journal.event("vision_fallback", reason="stale_observation")
                        return
                    selection = "geometry_unavailable"
                    if geometry.get("reason") in ("focus", "controls", "overlay"):
                        selection = geometry["reason"] + "_unavailable"
                    if geometry["status"] == "ok":
                        candidate = vision_cache.ax_prefix(geometry)
                        selection = "no_extra_block" if candidate else "ineligible"
                        if vision_cache.adds_block(HTTP, candidate, calibration[2], self.ax_block):
                            prefix = candidate
                            selection = "geometry"
            with self.frame_lock:
                if self.prepared.get(call) is not entry:
                    return
            usage = warm_image(HTTP, system, entry["jpeg"], image_id, ax_prefix=prefix, journal=journal,
                               schema=entry.get("schema", False))
            with self.frame_lock:
                if self.prepared.get(call) is not entry:
                    return
                entry["image_uuid"] = image_id
                if prefix:
                    entry["ax_prefix"] = prefix
                elif shape and usage and usage.get("prompt_tokens"):
                    self.image_calibration = (system, shape, usage["prompt_tokens"])
        except (OSError, IncompleteRead, ValueError, KeyError, TypeError, IndexError) as exc:
            journal.event("vision_fallback", reason="warm_failed", error=type(exc).__name__)
            image_id = None
        finally:
            self.warming.release()
        journal.event("frame_warm", ready=bool(image_id), selection=selection,
                                 milliseconds=round((time.monotonic() - started) * 1000))

    def prepare_frame(self, call, body):
        revision = str(uuid.UUID(body["revision"]))
        event = body["event"]
        if event not in ("ready", "heard", "end", "clear"):
            raise ValueError("Invalid observation signal")
        if not hmac.compare_digest(self.window_proof(call).encode(), str(body.get("proof", "")).encode()):
            raise CallError(403, "invalid_window_proof")
        if event == "clear":
            self.clear_frame(call, revision)
            return {"status": "cleared"}
        ticket = object()
        started = time.monotonic()
        with self.frame_lock, closing(self.db()) as db:
            active = db.execute("SELECT engine FROM calls WHERE id=? AND state='active'", (call,)).fetchone()
            if not active:
                raise CallError(410, "call_ended")
            if active["engine"] != "pipecat":
                raise CallError(403, "invalid_window_proof")
            old = self.prepared.get(call)
            if old and old["revision"] == revision and ("jpeg" not in old or old.get("refreshing")):
                return {"status": "busy"}
            # Keep the last complete frame available while the next VAD edge refreshes it.
            entry = old.copy() if old and old["revision"] == revision else {"revision": revision}
            entry.update(ticket=ticket, refreshing=True)
            self.prepared[call] = entry
        try:
            request = {"id": call, "revision": revision}
            if old and old["revision"] == revision and "digest" in old:
                request["known_jpeg"] = old["digest"]
            reply = self.mac("/desktop/preobserve", request)
            jpeg = reply.get("jpeg")
            if reply.get("known_jpeg") and reply["known_jpeg"] == request.get("known_jpeg"):
                jpeg = old["jpeg"]
            if reply.get("status") != "ok" or not isinstance(jpeg, str) or not 0 < len(jpeg) <= 2_000_000:
                self.clear_frame(call, revision, ticket)
                return {"status": "skipped"}
            digest = hashlib.sha256(jpeg.encode()).hexdigest()
        except (OSError, IncompleteRead, ValueError, KeyError):
            self.clear_frame(call, revision, ticket)
            return {"status": "unavailable"}
        with self.frame_lock:
            entry = self.prepared.get(call)
            if not entry or entry["ticket"] is not ticket:
                return {"status": "discarded"}
            # Byte-identical image references can survive a VAD refresh.
            # Geometry, unlike the image itself, belongs to one observation.
            same_geometry_source = (reply.get("ax_geometry") is True
                                    and entry.get("system") == reply.get("system")
                                    and entry.get("observation") == reply.get("observation"))
            if entry.get("digest") != digest or (entry.get("ax_prefix") and not same_geometry_source):
                entry.pop("image_uuid", None)
                entry.pop("ax_prefix", None)
            entry.update(system=reply.get("system"),
                         schema=self.visual_command_schema,
                         ax_geometry=reply.get("ax_geometry") is True)
            entry.update(jpeg=jpeg, digest=digest, at=time.monotonic(), refreshing=False,
                         observation=reply.get("observation"))
        if entry["observation"] and reply.get("system") and not entry.get("image_uuid") and self.warming.acquire(False):
            threading.Thread(target=self._warm_frame, args=(call, entry, reply["system"]), daemon=True).start()
        expiry = threading.Timer(8, self.clear_frame, args=(call, revision, ticket))
        expiry.daemon = True
        expiry.start()
        self.journal(call).event("frame_prepared", signal=event, reused=reply.get("reused") is True,
                                 milliseconds=round((time.monotonic() - started) * 1000))
        return {"status": "ready"}

    def mac(self, path, body):
        computer_frame = path == "/desktop/computer" and body.get("command") in ("start", "poll", "resume")
        if path != "/desktop/observe" and not computer_frame:
            return self._mac_request(path, body)
        call = body["id"]
        with self.frame_lock:
            entry = self.prepared.get(call)
            if (entry and entry["revision"] == body.get("revision") and "jpeg" in entry
                    and time.monotonic() - entry["at"] < 8):
                # Claim this image once. Late VAD hints see a busy slot, while clear can still revoke it.
                claim = {"revision": entry["revision"], "ticket": object()}
                self.prepared[call] = claim
            else:
                entry = None
        if entry is None:
            return self._mac_request(path, body)
        try:
            request = dict(body, known_jpeg=entry["digest"])
            if computer_frame and body["command"] == "start" and entry.get("observation"):
                request["observation"] = entry["observation"]
            result = self._mac_request(path, request)
            if result.get("status") in ("decide", "ok"):
                hit = result.pop("known_jpeg", None) == entry["digest"]
                with self.frame_lock:
                    if self.prepared.get(call) is not claim:
                        return {"status": "private"}
                    if hit:
                        result["jpeg"] = entry["jpeg"]
                        if computer_frame and entry.get("image_uuid"):
                            prefix = entry.get("ax_prefix")
                            if (not prefix or (result.get("prepared") is True
                                    and result.get("system") == entry.get("system")
                                    and vision_cache.ax_prefix(result) == prefix)):
                                result["image_uuid"] = entry["image_uuid"]
                                if prefix:
                                    result["_ax_prefix"] = prefix
                self.journal(call).event("frame_handoff", hit=hit, prepared=result.get("prepared") is True,
                                         warmed="image_uuid" in result, ax_warmed=bool(entry.get("ax_prefix")),
                                         ax_matched="_ax_prefix" in result,
                                         age_ms=round((time.monotonic() - entry["at"]) * 1000))
            return result
        finally:
            self.clear_frame(call, claim["revision"], claim["ticket"])

    def _mac_request(self, path, body, *, timeout=5):
        req = Request(
            "http://127.0.0.1:" + self.env["MOMO_MAC_CONTEXT_PORT"] + path,
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.env["MOMO_MAC_CONTEXT_KEY"],
            },
        )
        with HTTP.open(req, timeout=timeout) as res:
            result = json.load(res)
        if isinstance(result, dict) and path == "/desktop/computer":
            for key in ("_ax_prefix", "_pair_prefix", "_command_schema", "_vision_journal", "image_uuid", "upload_uuid"):
                result.pop(key, None)
        return result

    @staticmethod
    def channel(call_id):
        return "momo-" + uuid.UUID(call_id).hex

    def invite(self, body):
        event_id = str(uuid.UUID(body["id"]))
        values = [body[key] for key in ("reason", "opening", "context")]
        for value, limit in zip(values, (100, 160, 2400)):
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError("invalid invitation")
        ttl = body.get("ttl_seconds", 300)
        if type(ttl) is not int or not 10 <= ttl <= 3600:
            raise ValueError("invalid invitation lifetime")
        with self.invite_changed, closing(self.db()) as db:
            if "origin_call" in body:
                origin = str(uuid.UUID(body["origin_call"]))
                if db.execute("SELECT 1 FROM calls WHERE id=? AND state!='stopped'", (origin,)).fetchone():
                    raise CallError(409, "original_call_active")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO voice_invitations(id,reason,opening,context,expires)
                          VALUES(?,?,?,?,?)""", (event_id, *values, time.time() + ttl))
            row = db.execute("SELECT * FROM voice_invitations WHERE id=?", (event_id,)).fetchone()
            if [row[key] for key in ("reason", "opening", "context")] != values:
                raise CallError(409, "event_id_conflict")
            if "origin_call" in body:
                db.execute("INSERT OR IGNORE INTO review_invitations VALUES(?)", (event_id,))
            db.commit()
            self.invite_changed.notify_all()
            return {"id": event_id, "expiresAt": row["expires"]}

    def incoming(self, timeout=20):
        def pending():
            with closing(self.db()) as db:
                row = db.execute("""SELECT id,reason,expires AS expiresAt FROM voice_invitations
                    WHERE ignored=0 AND call_id IS NULL AND expires>? ORDER BY rowid LIMIT 1""",
                    (time.time(),)).fetchone()
                return dict(row) if row else None
        with self.invite_changed:
            return {"invitation": self.invite_changed.wait_for(pending, timeout) or None}

    def ignore(self, event_id):
        with closing(self.db()) as db:
            db.execute("UPDATE voice_invitations SET ignored=1 WHERE id=? AND call_id IS NULL", (event_id,))
        return {"ignored": True}

    def event_for_call(self, call_id):
        with closing(self.db()) as db:
            row = db.execute("SELECT id,reason,opening,context FROM voice_invitations WHERE call_id=?", (call_id,)).fetchone()
            if not row:
                return None
            event = dict(row)
            identifier = event.pop("id")
            if db.execute("SELECT 1 FROM review_invitations WHERE id=?", (identifier,)).fetchone():
                event.update(self.mac("/tasks/review-result", {"id": identifier}))
            return event

    def engine_for(self, row):
        engine = self.engines.get(row["engine"])
        if engine is None:
            raise CallError(503, "voice_engine_unavailable")
        return engine

    def dive_available(self):
        return "pipecat" in self.engines and self.env.get("MOMO_PIPECAT_DIVE") == "1"

    def start(self, call_id, retain_audio=False, invitation_id=None, *, mode=None):
        if mode not in (None, "convai", "dive") or (invitation_id is not None and mode == "dive"):
            raise CallError(400, "invalid_voice_mode")
        with self.lock, closing(self.db()) as db:
            row = db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
            if row:
                bound = db.execute("SELECT id FROM voice_invitations WHERE call_id=?", (call_id,)).fetchone()
                if (bound["id"] if bound else None) != invitation_id:
                    raise CallError(409, "call_invitation_conflict")
            if row and row["state"] in ("stopped", "stopping"):
                raise CallError(409, "call_ended")
            # Each RTC leg is immutable. Switching requires a fresh ID after stop.
            if row:
                if mode is not None and row["engine"] != ("pipecat" if mode == "dive" else "convai"):
                    raise CallError(409, "call_mode_conflict")
                name = row["engine"]
                engine = self.engine_for(row)
                rtc = json.loads(row["rtc"]) if row["rtc"] else engine.binding(call_id)
            else:
                if mode == "dive" and not self.dive_available():
                    raise CallError(503, "voice_engine_unavailable")
                name = "pipecat" if mode == "dive" else "convai"
                engine = self.engines[name]
                binding = engine.binding(call_id)
                rtc = {key: binding[key] for key in ("appID", "channel", "uid", "agentUID")}
            if not row or row["state"] != "active":
                try:
                    ready = self.mac("/ready", {})
                except (OSError, ValueError):
                    raise CallError(503, "mac_unavailable") from None
                if db.execute(
                    "SELECT 1 FROM calls WHERE id<>? AND state IN ('starting','active','stopping')",
                    (call_id,),
                ).fetchone():
                    raise CallError(409, "call_in_progress")
                if not row:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        if invitation_id is not None:
                            claimed = db.execute("""UPDATE voice_invitations SET call_id=? WHERE id=?
                                AND ignored=0 AND call_id IS NULL AND expires>?""", (call_id, invitation_id, time.time()))
                            if not claimed.rowcount:
                                raise CallError(410, "invitation_unavailable")
                        db.execute(
                            "INSERT INTO calls(id,state,created,engine,rtc) VALUES(?,'starting',?,?,?)",
                            (call_id, time.time(), name, json.dumps(rtc)),
                        )
                        if retain_audio:
                            db.execute("INSERT INTO audio_capture VALUES(?)", (call_id,))
                    self.journal(call_id).event("session_start", retain_audio=retain_audio, engine=name)
                existing = engine.discover(rtc["channel"]) if row else None
                if not existing:
                    event = self.event_for_call(call_id) if invitation_id else None
                    try:
                        existing = engine.join(call_id, rtc, ready, event)
                    except (OSError, ValueError):
                        if not row and mode == "dive" and not engine.discover(rtc["channel"]):
                            # Serialize cleanup on TEN's event loop even when
                            # a timed-out join never returned its room handle.
                            engine.leave(rtc["channel"])
                            db.execute("UPDATE calls SET state='stopped' WHERE id=?", (call_id,))
                        raise
                db.execute(
                    "UPDATE calls SET agent=?,state='active' WHERE id=?",
                    (existing, call_id),
                )
            return {
                **engine.credentials(rtc),
                "mode": "dive" if name == "pipecat" else "convai",
                "diveAvailable": self.dive_available(),
                "retainAudio": self.retains_audio(call_id),
                **self.window_credentials(call_id, name),
            }

    def collect(self, db, row, *, heartbeat=False):
        engine = self.engine_for(row)
        history = engine.heartbeat(row["agent"]) if heartbeat else engine.history(row["agent"])
        if heartbeat and history is None:
            db.execute("UPDATE calls SET state='stopped' WHERE id=?", (row["id"],))
            return
        if history:
            payload = json.dumps(history, ensure_ascii=False)
            signature = hashlib.sha256(payload.encode()).hexdigest()
            if signature != row["history_hash"]:
                self.journal(row["id"]).event(
                    "transcript_snapshot",
                    messages=[
                        {k: item[k] for k in ("role", "content", "speech_start_ms", "speech_end_ms") if k in item}
                        for item in history if isinstance(item, dict) and item.get("role") in ("user", "assistant")
                    ],
                )
                db.execute(
                    "INSERT OR IGNORE INTO history_outbox VALUES(?,?,?)",
                    (row["id"], signature, payload),
                )
                db.execute(
                    "UPDATE calls SET history_hash=? WHERE id=?", (signature, row["id"])
                )

    def deliver(self, db, call_id):
        rows = db.execute(
            """SELECT o.signature,o.payload,c.created
            FROM history_outbox o JOIN calls c ON c.id=o.call_id
            WHERE c.id=? ORDER BY o.rowid""",
            (call_id,),
        ).fetchall()
        for row in rows:
            self.mac(
                "/history",
                {
                    "id": call_id,
                    "started": row["created"],
                    "contents": json.loads(row["payload"]),
                },
            )
            db.execute(
                "DELETE FROM history_outbox WHERE call_id=? AND signature=?",
                (call_id, row["signature"]),
            )

    def stop(self, call_id):
        self.browsing.close(call_id)
        with self.lock, closing(self.db()) as db:
            db.execute(
                "INSERT OR IGNORE INTO calls(id,state,created) VALUES(?,'stopped',?)",
                (call_id, time.time()),
            )
            row = db.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
            desktop_closed = False
            if row["state"] != "stopped":
                db.execute("UPDATE calls SET state='stopping' WHERE id=?", (call_id,))
                if row["engine"] == "pipecat":
                    self.clear_frame(call_id)
                    try:
                        result = self.mac("/desktop/close", {"id": call_id})
                        desktop_closed = result.get("status") == "closed"
                    except (OSError, ValueError):
                        pass  # The phone also revokes directly. Native grants expire independently.
                engine = self.engine_for(row)
                room = json.loads(row["rtc"])["channel"] if row["rtc"] else self.channel(call_id)
                agent = row["agent"] or engine.discover(room)
                if not agent and row["engine"] == "pipecat":
                    agent = room
                if agent:
                    if row["agent"]:
                        try:
                            self.collect(db, row)
                        except (OSError, ValueError):
                            pass
                    engine.leave(agent)
                db.execute("UPDATE calls SET state='stopped' WHERE id=?", (call_id,))
                self.journal(call_id).event("session_stop")
            try:
                self.deliver(db, call_id)
            except (OSError, ValueError):
                pass  # The outbox is retried by maintain().
            return {"stopped": True, "desktopClosed": desktop_closed}

    def maintain(self):
        while True:
            time.sleep(8)
            with self.lock, closing(self.db()) as db:
                for row in db.execute(
                    "SELECT * FROM calls WHERE state!='stopped' OR id IN (SELECT call_id FROM history_outbox)"
                ).fetchall():
                    try:
                        if row["state"] == "active":
                            self.collect(db, row, heartbeat=True)
                        elif row["state"] == "stopping" or (
                            row["state"] == "starting"
                            and time.time() - row["created"] > 45
                        ):
                            self.stop(row["id"])
                        self.deliver(db, row["id"])
                    except (OSError, ValueError, KeyError, CallError):
                        continue
                db.execute(
                    """DELETE FROM calls WHERE state='stopped' AND created<?
                       AND NOT EXISTS (SELECT 1 FROM history_outbox WHERE call_id=calls.id)""",
                    (time.time() - 86400 * 2,),
                )
                db.execute("""DELETE FROM voice_invitations WHERE expires<?
                    AND (call_id IS NULL OR NOT EXISTS (SELECT 1 FROM calls WHERE id=voice_invitations.call_id))""",
                    (time.time() - 86400 * 2,))
