"""Local-only voice context and conversation import, reached through a reverse SSH forward."""

import argparse
import asyncio
from contextlib import closing, contextmanager
import datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid


def fingerprint(text):
    return hashlib.sha256(re.sub(r"[^\w]", "", text).casefold().encode()).hexdigest()


class Archive:
    def __init__(self, data):
        from memory_search import MemorySearch

        self.data = data
        self.search = MemorySearch(data)
        self.conversation = data / "runtime/conversation.sqlite"
        self.refs = data / "runtime/voice-citations.sqlite"
        if (
            not (data / "context/context.sqlite").is_file()
            or not self.conversation.is_file()
        ):
            raise ValueError("MoMo archive is unavailable")
        with closing(sqlite3.connect(self.refs)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS refs(call TEXT,question TEXT,urls TEXT,at REAL,PRIMARY KEY(call,question))"
            )

    def context(self, call, queries):
        from life_context import core_memory_snapshot

        query = queries[-1][:300]
        specs = [
            {
                "query": query,
                "alternative_queries": [q[:300] for q in queries[:-1]],
                "kind": kind,
                "limit": 6,
            }
            for kind in ("all", "note")
        ]
        general, notes = self.search.search_batch(specs)
        sources, seen, urls = [], set(), {}
        for hit in [
            *general["matches"][:3],
            *notes["matches"][:2],
            *general["matches"][3:],
        ]:
            if (
                hit["id"] in seen
                or hit.get("speaker_attribution_excluded")
                or hit.get("basis") == "assistant_statement"
            ):
                continue
            seen.add(hit["id"])
            label = f"[E{len(sources) + 1}]"
            item = {"label": label, "type": hit["kind"], "text": hit["text"][:650]}
            if hit.get("recorded_at"):
                item["recorded_at"] = (
                    datetime.datetime.fromtimestamp(hit["recorded_at"])
                    .astimezone()
                    .isoformat(timespec="minutes")
                )
                item["speaker"] = hit.get("speaker")
                item["is_owner"] = hit.get("is_owner")
            if hit.get("path"):
                item["path"] = hit["path"]
            if hit["kind"] == "recording":
                session = hit["source_id"].split("/")[-1]
                generation, version, *_ = hit["source_revision"].split(":")
                urls[label] = (
                    f"momoagent://source/{session}/{hit['span_id']}?version={int(version)}&generation={int(generation)}"
                )
            sources.append(item)
            if len(sources) == 6:
                break
        with closing(sqlite3.connect(self.refs)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO refs VALUES(?,?,?,?)",
                (call, fingerprint(queries[-1]), json.dumps(urls), time.time()),
            )
            db.execute("DELETE FROM refs WHERE at<?", (time.time() - 7 * 86400,))
        core = core_memory_snapshot(self.data)
        with closing(
            sqlite3.connect(self.conversation.as_uri() + "?mode=ro", uri=True)
        ) as db:
            recent = db.execute(
                """SELECT role,content FROM messages
                WHERE role IN ('user','assistant') AND COALESCE(source_session,'')!=?
                ORDER BY seq DESC LIMIT 6""",
                ("voice:" + call,),
            ).fetchall()
        return {
            "sources": sources,
            "now": datetime.datetime.now().astimezone().isoformat(timespec="minutes"),
            "user_profile": core["user"][:1100],
            "current_topics": core["memory"][:1000],
            "recent_chat": [
                {"role": r, "text": t[:350]} for r, t in reversed(recent) if t
            ],
        }

    @contextmanager
    def messages(self):
        from conversation_events import ConversationEvents
        from conversation_store import ProductStore

        # The app owns migrations and restart recovery. A companion writer only appends chat events.
        class VoiceWriter(ProductStore):
            def __init__(self, db, identity):
                self.db = db
                self.events = ConversationEvents(db, identity)

        with closing(sqlite3.connect(self.conversation.as_uri() + "?mode=rw", uri=True)) as db:
            db.row_factory = sqlite3.Row
            identity = db.execute("SELECT id,root FROM identity LIMIT 1").fetchone()
            if identity is None or not identity["root"].startswith("momo-main-"):
                raise ValueError("Unknown conversation identity")
            yield VoiceWriter(db, identity["id"])

    def history(self, call, started, entries):
        urls = {}
        previous = ""
        with self.messages() as store:
            with closing(sqlite3.connect(self.refs)) as db:
                for index, item in enumerate(entries):
                    role, text = item.get("role"), item.get("content")
                    if (
                        role not in ("user", "assistant")
                        or not isinstance(text, str)
                        or not text.strip()
                    ):
                        continue
                    start_ms = item.get("speech_start_ms")
                    end_ms = item.get("speech_end_ms")
                    if role == "assistant" and not end_ms and index == len(entries) - 1:
                        continue
                    raw_text = text
                    if role == "user":
                        row = db.execute(
                            "SELECT urls FROM refs WHERE call=? AND question=?",
                            (call, fingerprint(text)),
                        ).fetchone()
                        urls = json.loads(row[0]) if row else {}
                    else:
                        text = re.sub(
                            r"\[E(\d+)\]",
                            lambda m: f"[原音]({urls[m[0]]})" if m[0] in urls else "",
                            text,
                        ).strip()
                    if not text:
                        continue
                    key = (
                        str(start_ms)
                        if isinstance(start_ms, (int, float)) and start_ms > 0
                        else fingerprint(previous + " " + raw_text)
                    )
                    created = (
                        start_ms / 1000
                        if isinstance(start_ms, (int, float)) and start_ms > 0
                        else started + index * 0.001
                    )
                    store.append_legacy(
                        "voice:" + call + ":" + role + ":" + key,
                        role,
                        text,
                        created,
                        None,
                        "voice:" + call,
                    )
                    previous = raw_text
        return {"saved": True}

    def save_review(self, run, text):
        with self.messages() as store:
            key = "voice-review:" + run + ":" + hashlib.sha256(text.encode()).hexdigest()[:20]
            previous = store.db.execute("SELECT 1 FROM messages WHERE run_id=? AND source_key<>? LIMIT 1", (run, key)).fetchone()
            return store.append_assistant(key, ("核对结果已更新。\n\n" if previous else "") + text, time.time(), run_id=run)


def window_request(data, call, action, **args):
    from desktop_control import native_request

    async def invoke():
        return await asyncio.wait_for(native_request(data, dict(
            op="voice-bridge", actor="voice", call=call, action=action, **args
        )), timeout=4.0 if action == "navigate" and args.get("count", 1) > 1 else 2.5)

    try:
        return asyncio.run(invoke())
    except (OSError, ValueError):
        return {"status": "unavailable"}


def clipboard_reference(source):
    """Allow only a live Mac-issued reference. Never forward pasteboard data."""
    if not isinstance(source, dict) or source.get("kind") not in ("image", "files"):
        return None
    identity = source.get("id")
    if not isinstance(identity, str):
        return None
    try:
        return {"id": str(uuid.UUID(identity)), "kind": source["kind"]}
    except ValueError:
        return None


def window_access(data, call, context=None):
    grant = window_request(data, call, "status")
    if grant.get("status") != "shared":
        return ("private" if grant.get("status") == "private" else "unavailable"), None
    path = data / "access/devices.sqlite3"
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            paired = db.execute("SELECT 1 FROM devices WHERE id=? AND state='approved'", (grant["viewer"],)).fetchone()
    except sqlite3.Error:
        return "unavailable", None
    if paired and context is not None and grant.get("navigation") is True:
        context["window_navigation"] = True
    if paired and context is not None and grant.get("browse") is True:
        context["continuous_browse"] = True
    if paired and context is not None and grant.get("computer") is True:
        context["computer_control"] = True
        if grant.get("steering") is True:
            context["live_steering"] = True
            context["stream_actions"] = grant.get("stream_actions") is True
            if isinstance(grant.get("text_result"), dict):
                context["text_result"] = grant["text_result"]
            if reference := clipboard_reference(grant.get("clipboard_result")):
                context["clipboard_result"] = reference
            if isinstance(grant.get("interrupted_goal"), str):
                context["interrupted_goal"] = grant["interrupted_goal"]
    return ("shared", grant["revision"]) if paired else ("revoked", None)


def window_status(data, call):
    return window_access(data, call)[1]


def frame_reply(data, call, body, result):
    """Return the fresh Mac receipt, eliding only byte-identical image data."""
    revision = body.get("revision")
    if not revision or window_status(data, call) != revision:
        return {"status": "private"}
    if "clipboard_result" in result:
        result = dict(result)
        source = clipboard_reference(result.pop("clipboard_result"))
        if (source and source["id"] == body.get("goal")
                and result.get("status") in ("decide", "finished")):
            result["clipboard_result"] = source
    jpeg = result.get("jpeg")
    digest = body.get("known_jpeg")
    if jpeg and digest and hashlib.sha256(jpeg.encode()).hexdigest() == digest:
        result = dict(result, known_jpeg=digest)
        del result["jpeg"]
    return result


def preobserve(data, call, body):
    scope = {}
    access, revision = window_access(data, call, scope)
    if access != "shared" or not scope.get("live_steering") or not revision or revision != body.get("revision"):
        return {"status": "private"}
    if "ax_for" in body:
        observation = body["ax_for"]
        if not isinstance(observation, str) or not re.fullmatch(r"[0-9a-fA-F]{8}", observation):
            return {"status": "stale"}
        result = window_request(data, call, "preobserve_ax", revision=revision, observation=observation)
    else:
        result = window_request(data, call, "preobserve", revision=revision)
    return frame_reply(data, call, body, result)


def installed_app(name):
    if not isinstance(name, str) or not re.fullmatch(r"[\w -]{2,48}", name):
        return None
    roots = ("/Applications", "/System/Applications", "/System/Applications/Utilities")
    if any((Path(root) / (name + ".app")).is_dir() for root in roots):
        return name
    # Spotlight supplies the localized display name. Require one exact installed
    # bundle, never the launcher's fuzzy prefix or substring fallback.
    if sys.platform != "darwin":
        return None
    query = f'kMDItemContentType == "com.apple.application-bundle" && kMDItemDisplayName == "{name}"c'
    try:
        matches = subprocess.run(["/usr/bin/mdfind", "-onlyin", roots[0], "-onlyin", roots[1], query],
                                 capture_output=True, text=True, check=True, timeout=.35)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    paths = [Path(line) for line in matches.stdout.splitlines()]
    if len(paths) != 1:
        return None
    path = paths[0]
    if str(path.parent) in roots and path.suffix == ".app" and path.is_dir():
        return path.stem
    return None


def desktop_status(data, call, app=None):
    """Never consult personal retrieval or expose the set of installed apps."""
    scope = {}
    access, revision = window_access(data, call, scope)
    if access != "shared" or not revision or scope.get("live_steering") is not True:
        return {"direct": False}
    result = {"direct": True, "revision": revision}
    if scope.get("stream_actions"):
        result["stream_actions"] = True
    if reference := clipboard_reference(scope.get("clipboard_result")):
        result["clipboard_result"] = reference
    installed = installed_app(app)
    if installed:
        result.update(app=app, installed=installed)
    return result


def computer_step(data, call, body):
    scope = {}
    access, revision = window_access(data, call, scope)
    if access != "shared" or not revision or revision != body.get("revision") or not scope.get("computer_control"):
        return {"status": "private"}
    goal = str(uuid.UUID(body["goal"]))
    command = body["command"]
    if command not in ("start", "step", "poll", "interrupt", "cancel", "steer", "resume", "result_text"):
        raise ValueError("Unknown computer command")
    if command == "result_text" and (scope.get("text_result") or {}).get("id") != goal:
        return {"status": "stale"}
    text = body.get("text", "")
    if not isinstance(text, str) or len(text.encode()) > 4096:
        raise ValueError("Invalid computer input")
    frame = str(uuid.UUID(body["frame"])) if command == "step" else ""
    observation = body.get("observation", "") if command == "start" and scope.get("live_steering") else ""
    reference = {}
    if "step_id" in body:
        if command != "step" or not isinstance(body["step_id"], str):
            return {"status": "stale"}
        reference["step_id"] = str(uuid.UUID(body["step_id"]))
    if "stream_action" in body:
        method = body["stream_action"]
        if (command != "step" or not scope.get("stream_actions") or "paste_result" in body
                or method not in ("open", "scroll", "navigate", "click", "focus", "type", "search", "observe")
                or text.splitlines() != [text]):
            return {"status": "stale"}
        if method == "open":
            installed = installed_app(text[5:]) if text.startswith("open ") else None
            if not installed:
                return {"status": "requires_final"}
            text = "open " + installed
        reference["stream_action"] = method
    if "paste_result" in body:
        source = clipboard_reference(scope.get("clipboard_result")) or scope.get("text_result") or {}
        if (command != "step" or not scope.get("live_steering") or text != "press cmd+v"
                or not isinstance(body["paste_result"], str) or source.get("id") != body["paste_result"]):
            return {"status": "stale"}
        reference["paste_result"] = str(uuid.UUID(body["paste_result"]))
    if "element" in body:
        if not (command == "step" and scope.get("live_steering") and type(body["element"]) is int
                and 1 <= body["element"] <= 64):
            return {"status": "stale"}
        reference["element"] = body["element"]
    result = window_request(data, call, "computer", revision=revision, goal=goal,
                            command=command, frame=frame, text=text, observation=observation, **reference)
    return frame_reply(data, call, body, result)


def browse_step(data, call, body):
    revision = body.get("revision")
    if not revision or revision != window_status(data, call):
        return {"status": "private"}
    goal = str(uuid.UUID(body["goal"]))
    command = body["command"]
    if command == "cancel":
        return window_request(data, call, "cancel_browse", revision=revision, goal=goal)
    if command not in ("start", "up", "down", "find", "commits", "verify", "finish"):
        raise ValueError("Invalid step")
    frame = str(uuid.UUID(body["frame"])) if command != "start" else ""
    target = body.get("target", "")
    if not isinstance(target, str) or len(target) > 80:
        raise ValueError("Invalid step target")
    result = window_request(data, call, "browse", revision=revision, goal=goal,
                            frame=frame, command=command, target=target)
    return result if window_status(data, call) == revision else {"status": "private"}


def navigate_window(data, call, body):
    command = body.get("command")
    target = body.get("target", "")
    count = body.get("count", 1)
    if type(count) is not int or not 1 <= count <= 5 or (count > 1 and command not in ("up", "down")):
        raise ValueError("Invalid scroll count")
    if command not in ("pause", "up", "down", "find") or not isinstance(target, str):
        raise ValueError("Invalid navigation command")
    if command == "find" and not 2 <= len(target.strip()) <= 80:
        raise ValueError("Invalid search text")
    capabilities = {}
    _, revision = window_access(data, call, capabilities)
    if not revision:
        return {"status": "private"}
    if command == "pause":
        return window_request(data, call, "pause", revision=revision)
    if body.get("revision") != revision:
        return {"status": "window_changed"}
    if capabilities.get("computer_control"):
        return {"status": "computer_mode"}
    return window_request(data, call, "navigate", command=command, target=target,
                          operation=str(uuid.UUID(body["operation"])), revision=revision, count=count)


def observe_window(data, call, revision):
    unavailable = {"status": "unavailable"}
    if not revision or window_status(data, call) != revision:
        return unavailable
    started = time.monotonic()
    result = window_request(data, call, "observe", revision=revision)
    # WebKit can expose window chrome before its web process publishes the AX tree.
    if result.get("status") == "ok" and result.get("scope") != "display" and len(result.get("excerpt", "")) < 120:
        delay = 0.4 - (time.monotonic() - started)
        if delay > 0:
            time.sleep(delay)
            if window_status(data, call) != revision:
                return unavailable
            result = window_request(data, call, "observe", revision=revision)
    return result if window_status(data, call) == revision else unavailable


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if not hmac.compare_digest(
            self.headers.get("Authorization", "").encode(), self.server.authorization
        ):
            return self.send(401, {"error": "unauthorized"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 256 * 1024:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if self.path == "/ready":
                return self.send(200, {"ready": True, "desktop_observe": True, "meeting_reviews": self.server.reviews is not None})
            call = str(uuid.UUID(body["id"]))
            data = self.server.archive.data
            if self.path == "/desktop/open":
                return self.send(200, window_request(data, call, "open", digest=body["digest"]))
            if self.path == "/desktop/close":
                return self.send(200, window_request(data, call, "close"))
            if self.path == "/desktop/status":
                return self.send(200, desktop_status(data, call, body.get("app")))
            if self.path == "/desktop/observe":
                result = observe_window(data, call, body.get("revision"))
                if body.get("known_jpeg"):
                    result = frame_reply(data, call, body, result)
                return self.send(200, result)
            if self.path == "/desktop/preobserve":
                return self.send(200, preobserve(data, call, body))
            if self.path == "/desktop/navigate":
                return self.send(200, navigate_window(data, call, body))
            if self.path == "/desktop/browse":
                return self.send(200, browse_step(data, call, body))
            if self.path == "/desktop/computer":
                return self.send(200, computer_step(data, call, body))
            if self.path == "/tasks/review-meeting-commitments" and self.server.reviews:
                result = self.server.reviews.admit(body)
            elif self.path == "/tasks/cancel-meeting-review" and self.server.reviews:
                result = self.server.reviews.cancel(call)
            elif self.path == "/tasks/review-result" and self.server.reviews:
                result = self.server.reviews.context(call)
            elif self.path == "/context":
                q = body["queries"]
                if (
                    not isinstance(q, list)
                    or not 1 <= len(q) <= 3
                    or not all(isinstance(s, str) and s.strip() for s in q)
                ):
                    raise ValueError
                result = {}
                if body.get("window_status"):
                    result["window_access"], result["window_revision"] = window_access(data, call, result)
                    if result["window_access"] == "shared":
                        # Sharing applies to every turn, including chat. Keep the gateway's sources contract.
                        return self.send(200, dict(result, sources=[]))
                result.update(self.server.archive.context(call, q))
            elif self.path == "/history":
                entries = body["contents"]
                if not isinstance(entries, list) or not all(
                    isinstance(s, dict) for s in entries
                ):
                    raise ValueError
                result = self.server.archive.history(
                    call, float(body["started"]), entries
                )
            else:
                return self.send(404, {"error": "unknown_path"})
            self.send(200, result)
        except (TypeError, KeyError, ValueError, AttributeError):
            self.send(400, {"error": "invalid_request"})
        except (OSError, sqlite3.Error, RuntimeError):
            self.send(503, {"error": "archive_unavailable"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    config = json.loads(parser.parse_args().config.read_text())
    runtime = Path(config["runtime"])
    sys.path[:0] = [
        str(runtime / "Apps/MacApp" / name) for name in ("Context", "Runtime", "Access")
    ]
    os.umask(0o077)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.authorization = ("Bearer " + config["macKey"]).encode()
        server.archive = Archive(Path(config["data"]).resolve())
        server.reviews = None
        if config.get("voiceGateway"):
            from meeting_review import MeetingReviews
            server.reviews = MeetingReviews(server.archive.data, config["voiceGateway"], config["macKey"], server.archive.save_review)
            threading.Thread(target=server.reviews.work, daemon=True).start()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        # launchd restarts the bridge when the SSH session drops or the Mac wakes.
        command = [
            "/usr/bin/ssh",
            "-NT",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            "-o",
            "ConnectTimeout=8",
            "-i",
            config["identityFile"],
            "-R",
            f"127.0.0.1:{config['remotePort']}:127.0.0.1:{server.server_port}",
            config["sshTarget"],
        ]
        try:
            return subprocess.call(command)
        finally:
            server.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
