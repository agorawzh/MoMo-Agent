"""Dayflow-inspired 'Related to your interests' discovery pipeline for MoMo Morning Briefing.

Runs decoupled/in-parallel alongside the 4D internal Morning Briefing so external web
discovery never blocks or degrades BRIEFING.md. Features:
- Multi-source interest synthesis (36h recordings, journals, projects, chats, connectors, USER.md)
- Parallel multi-turn web_search + web_extract grounding (zero hallucinated links)
- 4-layer anti-repetition SQLite ledger (60d URL dedupe, 14d topic cooldown, 7d domain cooldown
  with multi-author platform exemption, and already-seen URL exclusion)
- 21-day explicit engagement feedback loop (opened / saved / dismissed) fed back to curation
- Concurrent live HTTP verification (drops 404/410 dead links, tolerates 403/429 bot gates)
  and smart og:image / twitter:image caching with aspect/size/title-card guards.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
from contextlib import closing
import copy
import ctypes
import datetime as _dt
import hashlib
import html
import io
import ipaddress
import json
import logging
import os
from pathlib import Path
import platform
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("momo.interest_reading")

READING_LEDGER_DAYS = 30
READING_TOPIC_COOLDOWN_DAYS = 14
READING_DOMAIN_COOLDOWN_DAYS = 7
READING_HARD_DEDUPE_DAYS = 60
READING_FEEDBACK_DAYS = 21
IMAGE_RETENTION_DAYS = 30

MIN_IMAGE_WIDTH = 400
MIN_IMAGE_HEIGHT = 200
MIN_IMAGE_ASPECT = 1.2
MAX_IMAGE_ASPECT = 3.2
MAX_IMAGE_EDGE = 1200
MAX_HTML_BYTES = 3 * 1024 * 1024
MAX_IMAGE_BYTES = 6 * 1024 * 1024

DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MULTI_AUTHOR_DOMAINS: frozenset[str] = frozenset({
    "github.com",
    "arxiv.org",
    "huggingface.co",
    "youtube.com",
    "youtu.be",
    "medium.com",
    "dev.to",
    "substack.com",
    "reddit.com",
    "news.ycombinator.com",
    "zhihu.com",
    "mp.weixin.qq.com",
    "bilibili.com",
    "juejin.cn",
    "x.com",
    "twitter.com",
    "podcasts.apple.com",
    "xiaoyuzhoufm.com",
    "openreview.net",
    "lesswrong.com",
    "alignmentforum.org",
    "notion.site",
    "mirror.xyz",
    "wordpress.com",
    "blogspot.com",
    "yuque.com",
})

TRACKING_QUERY_PARAMS: frozenset[str] = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "ref", "ref_src", "fbclid", "gclid", "mc_cid", "mc_eid", "s", "si", "os", "source",
    "spm", "from", "isappinstalled", "chksm", "poc_token", "share_token", "vd_source",
    "share_source", "share_medium", "share_plat", "share_session_id", "share_tag",
    "timestamp", "igshid", "yclid", "msclkid",
})

TITLE_CARD_IMAGE_SUBSTRINGS: tuple[str, ...] = (
    "opengraph.githubassets.com",
    "og.github.com",
    "s0.wp.com/mshots",
    "/api/og",
    "/og-image",
    "/og_image",
    "/opengraph_images/",
    "/opengraph-images/",
    "social-card",
    "social_card",
    "card-share",
    "share-card",
    "share_card",
    "pmc-card",
    "default-og",
    "default_og",
)
VISION_TITLE_CARD_AREA_THRESHOLD = 0.03
_VISION_OCR_LOCK = threading.Lock()
_VISION_OCR_BRIDGE: Any = None
_VISION_OCR_INIT_FAILED = False

VALID_FEEDBACK_ACTIONS: frozenset[str] = frozenset({"opened", "saved", "dismissed"})
VALID_TODO_CATEGORIES: frozenset[str] = frozenset({"work", "life"})
VALID_TODO_STATUSES: frozenset[str] = frozenset({"confirmed", "suggested"})
VALID_TODO_FEEDBACK_ACTIONS: frozenset[str] = frozenset({"confirmed", "completed", "dismissed", "manual_added", "delegated", "renewed"})
TODO_FEEDBACK_DAYS = 21
TODO_PRIOR_AUTO_CANDIDATE_DAYS = 2
_EPHEMERAL_DUE_RE = re.compile(r"^(?:今天|今日|今晚)(?:[\s·,，:：\-]*.*)?$")


def logical_today_day(
    data_dir: Path | str,
    *,
    now: float | None = None,
    tz: _dt.tzinfo | None = None,
) -> str:
    """Return the active Today edition date honoring the user's configured day_start_hour.

    Before day_start_hour (e.g. 01:30 when day_start_hour=8), the active Today day stays
    on the previous calendar date so overnight work does not prematurely roll tonight's
    todos into tomorrow or label them '昨日'.
    """
    ts = time.time() if now is None else float(now)
    dt = _dt.datetime.fromtimestamp(ts, tz) if tz is not None else _dt.datetime.fromtimestamp(ts)
    day_hour = 8
    with contextlib.suppress(Exception):
        from context_store import read_day_start_hour

        day_hour = int(read_day_start_hour(data_dir))
    if dt.hour < day_hour:
        return (dt.date() - _dt.timedelta(days=1)).isoformat()
    return dt.date().isoformat()

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]\)]+")
_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_META_TAG_RE = re.compile(r"<meta\b[^>]+>", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"""([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""",
    re.IGNORECASE,
)
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")
_IMAGE_FILENAME_RE = re.compile(r"^[a-f0-9]{16,64}\.jpg$")

_SCHEMA_READY_PATHS: set[str] = set()
_SCHEMA_LOCK = threading.Lock()
_CONV_BRIEFING_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, tuple[str, float]]]] = {}
_CONV_BRIEFING_LOCK = threading.Lock()


# ── URL hygiene, SSRF guard & canonicalization ─────────────────────────────────


def _is_public_host(hostname: str) -> bool:
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        return not (
            ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        )
    except ValueError:
        pass
    return True


def _is_resolved_public_host(hostname: str) -> bool:
    if not _is_public_host(hostname):
        return False
    # Reject literal IPv4/IPv6 private addresses (already filtered by _is_public_host),
    # while allowing synthetic RFC 2544 TUN Fake-IP (198.18.0.0/15) returned by macOS
    # Clash/Surge/Mihomo proxy DNS for genuine public domain names.
    is_literal_ip = False
    try:
        ipaddress.ip_address(hostname.strip("[]"))
        is_literal_ip = True
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        return True
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
            if not is_literal_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _TUN_FAKE_IP_NET:
                continue
            if (
                ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified
            ):
                return False
        except ValueError:
            continue
    return True


def is_valid_direct_url(raw: str | None) -> bool:
    """Validate that a candidate URL is a direct public web URL (never Google/Vertex redirects)."""
    if not isinstance(raw, str):
        return False
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 2048:
        return False
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host or "." not in host or not _is_public_host(host):
        return False
    if parsed.username or parsed.password:
        return False
    # Reject search-engine grounding / click-tracking redirects (Dayflow rule).
    if host == "vertexaisearch.cloud.google.com" or host.endswith(".vertexaisearch.cloud.google.com"):
        return False
    if host in ("google.com", "www.google.com") and parsed.path.startswith("/url"):
        return False
    if host in ("bing.com", "www.bing.com") and parsed.path.startswith("/ck/"):
        return False
    return True


def normalized_domain(raw: str | None) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        host = (urllib.parse.urlsplit(raw.strip()).hostname or "").lower()
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def is_multi_author_domain(domain: str) -> bool:
    dom = (domain or "").strip().lower()
    if dom.startswith("www."):
        dom = dom[4:]
    if dom in MULTI_AUTHOR_DOMAINS:
        return True
    return dom.endswith(".substack.com") or dom.endswith(".medium.com") or dom.endswith(".github.io")


def canonical_url(raw: str | None) -> str:
    """Normalize a URL for 60-day dedupe: strip www., fragment, trailing slash, tracking params."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return cleaned.lower().rstrip("/")
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return cleaned.lower().rstrip("/")
    scheme = (parsed.scheme or "https").lower()
    port = parsed.port
    netloc = f"{host}:{port}" if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)) else host
    path = parsed.path or ""
    if path != "/":
        path = path.rstrip("/")
    else:
        path = ""
    kept_query: list[tuple[str, str]] = []
    if parsed.query:
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
            kl = k.lower()
            if kl.startswith("utm_") or kl in TRACKING_QUERY_PARAMS:
                continue
            kept_query.append((k, v))
        kept_query.sort()
    query_str = urllib.parse.urlencode(kept_query, doseq=True)
    return urllib.parse.urlunsplit((scheme, netloc, path, query_str, ""))


def normalize_topic_slug(raw: str | None, fallback_title: str = "") -> str:
    text = (raw or "").strip().lower().replace("_", "-").replace(" ", "-")
    text = _SLUG_CLEAN_RE.sub("-", text).strip("-")
    text = re.sub(r"-{2,}", "-", text)
    if text:
        parts = [p for p in text.split("-") if p][:4]
        return "-".join(parts)
    if fallback_title:
        digest = hashlib.sha256(fallback_title.encode("utf-8")).hexdigest()[:8]
        return f"topic-{digest}"
    return "general-reading"


def make_item_id(day: str, url: str) -> str:
    basis = f"{day}|{canonical_url(url) or url}"
    return "ir_" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def extract_urls_from_text(text: str) -> set[str]:
    found: set[str] = set()
    if not text:
        return found
    for match in _URL_IN_TEXT_RE.findall(text):
        cleaned = match.rstrip(".,;:!?。，；：！？）》】")
        if is_valid_direct_url(cleaned):
            canon = canonical_url(cleaned)
            if canon:
                found.add(canon)
    return found


def is_safe_image_filename(filename: str | None) -> bool:
    return isinstance(filename, str) and bool(_IMAGE_FILENAME_RE.fullmatch(filename))


# ── SQLite Ledger & Engagement Feedback Store ──────────────────────────────────


class InterestReadingStore:
    """SQLite persistence for editions, 60-day dedupe ledger, and 21-day user feedback."""

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir)
        self.runtime_dir = self.data_dir / "runtime"
        self.db_path = self.runtime_dir / "interest_reading.sqlite"
        self.images_dir = self.runtime_dir / "briefing_images"
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_schema(self) -> None:
        key = str(self.db_path.resolve())
        with _SCHEMA_LOCK:
            if key in _SCHEMA_READY_PATHS and self.db_path.is_file():
                return
            self.runtime_dir.mkdir(parents=True, exist_ok=True)
            with closing(self._connect()) as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS briefing_editions (
                        day TEXT PRIMARY KEY,
                        markdown TEXT NOT NULL DEFAULT '',
                        generated_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS reading_editions (
                        day TEXT PRIMARY KEY,
                        status TEXT NOT NULL DEFAULT 'ready',
                        generated_at REAL NOT NULL,
                        items_json TEXT NOT NULL DEFAULT '[]',
                        notes TEXT NOT NULL DEFAULT '',
                        error TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE IF NOT EXISTS reading_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        day TEXT NOT NULL,
                        canonical_url TEXT NOT NULL,
                        url TEXT NOT NULL,
                        domain TEXT NOT NULL,
                        topic_slug TEXT NOT NULL,
                        angle TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL DEFAULT '',
                        hook TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        UNIQUE(day, canonical_url)
                    );
                    CREATE INDEX IF NOT EXISTS idx_reading_history_created
                        ON reading_history(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_reading_history_day
                        ON reading_history(day DESC);
                    CREATE TABLE IF NOT EXISTS reading_feedback (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        day TEXT NOT NULL,
                        item_id TEXT NOT NULL,
                        title TEXT NOT NULL DEFAULT '',
                        url TEXT NOT NULL DEFAULT '',
                        canonical_url TEXT NOT NULL DEFAULT '',
                        topic_slug TEXT NOT NULL DEFAULT '',
                        action TEXT NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_reading_feedback_created
                        ON reading_feedback(created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_reading_feedback_item
                        ON reading_feedback(item_id, action);
                    CREATE TABLE IF NOT EXISTS todo_editions (
                        day TEXT PRIMARY KEY,
                        generated_at REAL NOT NULL,
                        status TEXT NOT NULL DEFAULT 'ready',
                        evidence_sha256 TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE IF NOT EXISTS today_todos (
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
                        origin_day TEXT NOT NULL DEFAULT '',
                        carried_from_day TEXT NOT NULL DEFAULT '',
                        carried_reset_day TEXT NOT NULL DEFAULT '',
                        completion_hint TEXT NOT NULL DEFAULT '',
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_today_todos_day
                        ON today_todos(day, dismissed, sort_order);
                    CREATE INDEX IF NOT EXISTS idx_today_todos_pending_rollover
                        ON today_todos(completed, dismissed, day);
                    CREATE TABLE IF NOT EXISTS todo_feedback (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        day TEXT NOT NULL,
                        item_id TEXT NOT NULL,
                        category TEXT NOT NULL DEFAULT 'work',
                        title TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL DEFAULT '',
                        action TEXT NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_todo_feedback_created
                        ON todo_feedback(created_at DESC);
                    """
                )
                # Forward-compatible migrations for existing DBs.
                cols = {r[1] for r in conn.execute("PRAGMA table_info(today_todos)").fetchall()}
                if "status" not in cols:
                    conn.execute("ALTER TABLE today_todos ADD COLUMN status TEXT NOT NULL DEFAULT 'suggested'")
                    conn.execute("UPDATE today_todos SET status='confirmed' WHERE origin='manual' OR completed=1")
                if "origin_day" not in cols:
                    conn.execute("ALTER TABLE today_todos ADD COLUMN origin_day TEXT NOT NULL DEFAULT ''")
                    conn.execute("UPDATE today_todos SET origin_day=day WHERE origin_day=''")
                te_cols = {r[1] for r in conn.execute("PRAGMA table_info(todo_editions)").fetchall()}
                if "evidence_sha256" not in te_cols:
                    conn.execute("ALTER TABLE todo_editions ADD COLUMN evidence_sha256 TEXT NOT NULL DEFAULT ''")
                if "carried_from_day" not in cols:
                    conn.execute("ALTER TABLE today_todos ADD COLUMN carried_from_day TEXT NOT NULL DEFAULT ''")
                if "carried_reset_day" not in cols:
                    conn.execute("ALTER TABLE today_todos ADD COLUMN carried_reset_day TEXT NOT NULL DEFAULT ''")
                if "completion_hint" not in cols:
                    conn.execute("ALTER TABLE today_todos ADD COLUMN completion_hint TEXT NOT NULL DEFAULT ''")
                conn.commit()
            _SCHEMA_READY_PATHS.add(key)

    def has_edition_for_day(self, day: str) -> bool:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT status FROM reading_editions WHERE day=?",
                (day,),
            ).fetchone()
            return row is not None and row["status"] in ("ready", "empty")

    def save_briefing_edition(self, day: str, markdown: str, *, now: float | None = None) -> None:
        clean_day = str(day or "").strip()
        text = (markdown or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean_day) or not text:
            return
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO briefing_editions(day, markdown, generated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(day) DO UPDATE SET
                     markdown=excluded.markdown,
                     generated_at=excluded.generated_at""",
                (clean_day, text, ts),
            )
            conn.commit()

    @staticmethod
    def _conv_briefing_archive(conv_path: Path) -> dict[str, tuple[str, float]]:
        """Read historical dream-briefing chat rows with mtime+WAL caching to avoid repeated 12MB+ table scans."""
        try:
            st = conv_path.stat()
            wal = Path(str(conv_path) + "-wal")
            try:
                wst = wal.stat()
                sig = (st.st_mtime_ns, st.st_size, wst.st_mtime_ns, wst.st_size)
            except OSError:
                sig = (st.st_mtime_ns, st.st_size, 0, 0)
        except OSError:
            return {}

        cache_key = str(conv_path.resolve())
        with _CONV_BRIEFING_LOCK:
            cached = _CONV_BRIEFING_CACHE.get(cache_key)
            if cached is not None and cached[0] == sig:
                return dict(cached[1])

        found: dict[str, tuple[str, float]] = {}
        try:
            with closing(sqlite3.connect(str(conv_path), timeout=3.0)) as cdb:
                cdb.execute("PRAGMA query_only=ON")
                cdb.execute("PRAGMA busy_timeout=1000")
                rows = cdb.execute(
                    """SELECT source_key, content, created_at FROM messages
                       WHERE role='assistant' AND source_key LIKE 'dream-briefing:%'
                       ORDER BY created_at ASC"""
                ).fetchall()
            for skey, content, created_at in rows:
                text = str(content or "").strip()
                if not text:
                    continue
                m = re.search(r"(\d{4}-\d{2}-\d{2})", str(skey or "")) or re.search(
                    r"(\d{4}-\d{2}-\d{2})", text.splitlines()[0]
                )
                if not m:
                    continue
                day_key = m.group(1)
                ts = float(created_at or 0.0)
                prev = found.get(day_key)
                if prev is None or ts >= prev[1]:
                    found[day_key] = (text, ts)
        except Exception:
            return {}

        with _CONV_BRIEFING_LOCK:
            if len(_CONV_BRIEFING_CACHE) >= 8 and cache_key not in _CONV_BRIEFING_CACHE:
                _CONV_BRIEFING_CACHE.pop(next(iter(_CONV_BRIEFING_CACHE)))
            _CONV_BRIEFING_CACHE[cache_key] = (sig, found)
        return dict(found)

    def _collect_briefing_archive(self, *, conn: sqlite3.Connection | None = None) -> dict[str, tuple[str, float]]:
        """Merge archived briefing_editions, current BRIEFING.md, and historical dream-briefing chat bubbles."""
        by_day: dict[str, tuple[str, float]] = {}

        # 1. Historical dream-briefing assistant messages in runtime/conversation.sqlite (stat-cached)
        for conv_path in (self.data_dir / "runtime/conversation.sqlite", self.data_dir / "conversation.sqlite"):
            if not conv_path.is_file():
                continue
            by_day.update(self._conv_briefing_archive(conv_path))
            break

        # 2. Current BRIEFING.md file (overwrites chat-formatted version for its day since it retains ## 卡片 blocks)
        note_candidates = [self.data_dir / "memories/BRIEFING.md"]
        with contextlib.suppress(Exception):
            from momo_memory import memory_home

            alt = memory_home(self.data_dir) / "memories/BRIEFING.md"
            if alt not in note_candidates:
                note_candidates.append(alt)
        for note in note_candidates:
            if not note.is_file():
                continue
            try:
                text = note.read_text(encoding="utf-8").strip()
                if not text:
                    continue
                first_line = text.splitlines()[0]
                m = re.search(r"(\d{4}-\d{2}-\d{2})", first_line)
                if m:
                    by_day[m.group(1)] = (text, float(note.stat().st_mtime))
                    break
            except OSError:
                continue

        # 3. Canonical briefing_editions table (highest priority when fresher or equal)
        cm = contextlib.nullcontext(conn) if conn is not None else closing(self._connect())
        with cm as active_conn:
            for r in active_conn.execute("SELECT day, markdown, generated_at FROM briefing_editions").fetchall():
                d = str(r["day"])
                md = str(r["markdown"] or "").strip()
                ts = float(r["generated_at"] or 0.0)
                if md:
                    prev = by_day.get(d)
                    if prev is None or ts >= prev[1]:
                        by_day[d] = (md, ts)

        return by_day

    @staticmethod
    def _briefing_preview(markdown: str) -> str:
        for raw in (markdown or "").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith("```"):
                continue
            cleaned = re.sub(r"^[-*•]\s*", "", line)
            cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", cleaned)
            cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned).strip()
            if cleaned:
                return cleaned[:90]
        return ""

    @staticmethod
    def _load_feedback_sets_conn(
        conn: sqlite3.Connection,
        ts: float,
    ) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
        feedback_rows = conn.execute(
            """SELECT item_id, canonical_url, action FROM reading_feedback
               WHERE created_at >= ?""",
            (ts - READING_HARD_DEDUPE_DAYS * 86400,),
        ).fetchall()
        dismissed_ids: set[str] = set()
        dismissed_urls: set[str] = set()
        opened_ids: set[str] = set()
        opened_urls: set[str] = set()
        saved_ids: set[str] = set()
        for fb in feedback_rows:
            act = fb["action"]
            iid = fb["item_id"] or ""
            curl = fb["canonical_url"] or ""
            if act == "dismissed":
                if iid:
                    dismissed_ids.add(iid)
                if curl:
                    dismissed_urls.add(curl)
            elif act == "opened":
                if iid:
                    opened_ids.add(iid)
                if curl:
                    opened_urls.add(curl)
            elif act == "saved":
                if iid:
                    saved_ids.add(iid)
        return dismissed_ids, dismissed_urls, opened_ids, opened_urls, saved_ids

    def _format_reading_edition_row(
        self,
        row: sqlite3.Row,
        feedback_sets: tuple[set[str], set[str], set[str], set[str], set[str]],
        *,
        include_dismissed: bool = False,
        include_audit_why: bool = False,
    ) -> dict[str, Any]:
        dismissed_ids, dismissed_urls, opened_ids, opened_urls, saved_ids = feedback_sets
        try:
            raw_items = json.loads(row["items_json"] or "[]")
            if not isinstance(raw_items, list):
                raw_items = []
        except Exception:
            raw_items = []

        public_items: list[dict[str, Any]] = []
        edition_day = str(row["day"])
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            item_id = str(entry.get("id") or make_item_id(edition_day, str(entry.get("url") or "")))
            canon = canonical_url(str(entry.get("url") or ""))
            if not include_dismissed and (item_id in dismissed_ids or (canon and canon in dismissed_urls)):
                continue
            image_file = entry.get("image_file")
            if not is_safe_image_filename(image_file) or not (self.images_dir / str(image_file)).is_file():
                image_file = None
            pub: dict[str, Any] = {
                "id": item_id,
                "day": edition_day,
                "title": str(entry.get("title") or "").strip(),
                "source": str(entry.get("source") or "").strip(),
                "url": str(entry.get("url") or "").strip(),
                "hook": str(entry.get("hook") or "").strip(),
                "reason": str(entry.get("reason") or "").strip(),
                "minutes": int(entry["minutes"]) if isinstance(entry.get("minutes"), (int, float)) and int(entry["minutes"]) > 0 else None,
                "topic_slug": str(entry.get("topic_slug") or "").strip(),
                "angle": str(entry.get("angle") or "").strip(),
                "image_file": image_file,
                "image_is_title_card": bool(entry.get("image_is_title_card", False)),
                "opened": (item_id in opened_ids) or bool(canon and canon in opened_urls),
                "saved": item_id in saved_ids,
            }
            if include_audit_why and entry.get("why"):
                pub["why"] = str(entry["why"])
            public_items.append(pub)

        status = str(row["status"])
        if status == "ready" and not public_items:
            status = "empty"
        return {
            "day": edition_day,
            "status": status,
            "generated_at": float(row["generated_at"]),
            "items": public_items,
        }

    def list_today_editions(
        self,
        *,
        limit: int = 30,
        now: float | None = None,
        briefings: dict[str, tuple[str, float]] | None = None,
        conn: sqlite3.Connection | None = None,
        feedback_sets: tuple[set[str], set[str], set[str], set[str], set[str]] | None = None,
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        clamped_limit = max(1, min(int(limit), 90))
        cm = contextlib.nullcontext(conn) if conn is not None else closing(self._connect())
        with cm as active_conn:
            resolved_briefings = briefings if briefings is not None else self._collect_briefing_archive(conn=active_conn)
            fb_sets = feedback_sets if feedback_sets is not None else self._load_feedback_sets_conn(active_conn, ts)
            dismissed_ids, dismissed_urls, _, _, _ = fb_sets
            rows = active_conn.execute(
                "SELECT day, status, generated_at, items_json FROM reading_editions WHERE status IN ('ready', 'empty') ORDER BY day DESC LIMIT ?",
                (clamped_limit,),
            ).fetchall()
            todo_rows = active_conn.execute(
                "SELECT day, COUNT(*) AS cnt, MAX(COALESCE(completed_at, created_at)) AS latest_at "
                "FROM today_todos WHERE dismissed=0 GROUP BY day ORDER BY day DESC LIMIT ?",
                (clamped_limit,),
            ).fetchall()

        reading_days: dict[str, tuple[int, float]] = {}
        for r in rows:
            d = str(r["day"])
            try:
                raw_items = json.loads(r["items_json"] or "[]")
                if not isinstance(raw_items, list):
                    raw_items = []
            except Exception:
                raw_items = []
            visible_count = 0
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                url_str = str(entry.get("url") or "")
                item_id = str(entry.get("id") or make_item_id(d, url_str))
                canon = canonical_url(url_str)
                if item_id in dismissed_ids or (canon and canon in dismissed_urls):
                    continue
                visible_count += 1
            reading_days[d] = (visible_count, float(r["generated_at"] or 0.0))

        todo_days: dict[str, tuple[int, float]] = {
            str(r["day"]): (int(r["cnt"] or 0), float(r["latest_at"] or 0.0))
            for r in todo_rows
            if int(r["cnt"] or 0) > 0
        }

        all_days = sorted(
            set(resolved_briefings.keys()) | set(reading_days.keys()) | set(todo_days.keys()),
            reverse=True,
        )[:clamped_limit]
        out: list[dict[str, Any]] = []
        for d in all_days:
            b = resolved_briefings.get(d)
            rc = reading_days.get(d)
            td = todo_days.get(d)
            reading_count = rc[0] if rc else 0
            todo_count = td[0] if td else 0
            if b is None and reading_count == 0 and todo_count == 0:
                continue
            primary_gen_at = max(b[1] if b else 0.0, rc[1] if rc else 0.0)
            gen_at = primary_gen_at if primary_gen_at > 0 else (td[1] if td else 0.0)
            out.append({
                "day": d,
                "has_briefing": b is not None,
                "reading_count": reading_count,
                "preview": self._briefing_preview(b[0]) if b else "",
                "generated_at": gen_at if gen_at > 0 else None,
            })
        return out

    def load_today_edition(
        self,
        day: str | None = None,
        *,
        generating: bool = False,
        todos_generating: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        active_today = logical_today_day(self.data_dir, now=ts)
        calendar_today = _dt.datetime.fromtimestamp(ts).date().isoformat()
        with closing(self._connect()) as conn:
            if day is None or day >= active_today:
                rollover_day = day if (day and day > active_today) else active_today
                self.rollover_pending_todos(rollover_day, conn=conn)
            briefings = self._collect_briefing_archive(conn=conn)
            feedback_sets = self._load_feedback_sets_conn(conn, ts)
            editions = self.list_today_editions(
                limit=30,
                now=ts,
                briefings=briefings,
                conn=conn,
                feedback_sets=feedback_sets,
            )
            available_days = [e["day"] for e in editions]

            target_day = day if day else (available_days[0] if available_days else active_today)
            briefing_entry = briefings.get(target_day)
            reading = self.load_edition(
                day=target_day,
                fallback_recent_days=0,
                now=ts,
                conn=conn,
                feedback_sets=feedback_sets,
            )
            todos = self.load_todos(target_day, conn=conn)
            todos_updated_at = self.get_todos_generated_at(target_day, conn=conn)

        briefing_gen_at = briefing_entry[1] if briefing_entry and briefing_entry[1] > 0 else None
        reading_gen_at = reading.get("generated_at") if isinstance(reading.get("generated_at"), (int, float)) else None
        candidates = [v for v in (briefing_gen_at, todos_updated_at, reading_gen_at) if v and v > 0]
        updated_at = max(candidates) if candidates else None
        is_today = target_day >= active_today or target_day == calendar_today
        if generating and is_today and reading.get("status") == "idle":
            reading["status"] = "generating"
        reading["generating"] = bool(generating and is_today)

        return {
            "day": target_day,
            "briefing_markdown": briefing_entry[0] if briefing_entry else None,
            "briefing_generated_at": briefing_gen_at,
            "todos_updated_at": todos_updated_at,
            "updated_at": updated_at,
            "reading": reading,
            "todos": todos,
            "todos_generating": bool(todos_generating and is_today),
            "available_days": available_days if available_days else ([target_day] if (briefing_entry or reading["items"] or todos) else []),
            "edition_summaries": editions,
        }

    # ── Daily Work & Life Todos ────────────────────────────────────────────────

    def has_todos_for_day(self, day: str) -> bool:
        return self.get_todos_generated_at(day) is not None

    def get_todos_generated_at(self, day: str, *, conn: sqlite3.Connection | None = None) -> float | None:
        cm = contextlib.nullcontext(conn) if conn is not None else closing(self._connect())
        with cm as active_conn:
            row = active_conn.execute(
                "SELECT generated_at FROM todo_editions WHERE day=?",
                (day,),
            ).fetchone()
            if row is None or not row["generated_at"]:
                return None
            return float(row["generated_at"])

    def get_todos_evidence_sha256(self, day: str, *, conn: sqlite3.Connection | None = None) -> str:
        cm = contextlib.nullcontext(conn) if conn is not None else closing(self._connect())
        with cm as active_conn:
            row = active_conn.execute(
                "SELECT evidence_sha256 FROM todo_editions WHERE day=?",
                (day,),
            ).fetchone()
            if row is None or not row["evidence_sha256"]:
                return ""
            return str(row["evidence_sha256"])

    def get_briefing_generated_at(self, day: str) -> float | None:
        briefings = self._collect_briefing_archive()
        entry = briefings.get(str(day or "").strip())
        if entry and entry[1] > 0:
            return float(entry[1])
        return None

    @staticmethod
    def _normalize_todo_key(title: str) -> str:
        return re.sub(r"[\s\-_.,，。、；;：:！？!?'\"`（）()【】\[\]]+", "", (title or "").strip().lower())

    @staticmethod
    def _parse_iso_day(value: str) -> _dt.date | None:
        text = str(value or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return None
        try:
            return _dt.date.fromisoformat(text)
        except ValueError:
            return None

    @classmethod
    def _compute_carried_days(cls, day: str, origin_day: str, carried_reset_day: str = "") -> int:
        cur = cls._parse_iso_day(day)
        if cur is None:
            return 0
        base_str = (carried_reset_day or "").strip() or (origin_day or "").strip() or day
        base = cls._parse_iso_day(base_str)
        if base is None:
            return 0
        return max(0, (cur - base).days)

    @classmethod
    def _serialize_todo_row(cls, r: sqlite3.Row, *, include_dismissed: bool = False) -> dict[str, Any]:
        day_str = str(r["day"])
        origin_day = str(r["origin_day"] or "").strip() or day_str
        reset_day = str(r["carried_reset_day"] or "").strip()
        completed = bool(r["completed"])
        origin = str(r["origin"] or "auto")
        item: dict[str, Any] = {
            "id": str(r["id"]),
            "day": day_str,
            "category": str(r["category"]),
            "title": str(r["title"]),
            "detail": str(r["detail"] or ""),
            "due": str(r["due"] or ""),
            "source": str(r["source"] or ""),
            "status": str(r["status"] or ("confirmed" if (origin == "manual" or completed) else "suggested")),
            "completed": completed,
            "origin": origin,
            "origin_day": origin_day,
            "carried_days": cls._compute_carried_days(day_str, origin_day, reset_day),
            "completion_hint": "" if completed else str(r["completion_hint"] or ""),
        }
        if include_dismissed:
            item["dismissed"] = bool(r["dismissed"])
        return item

    def rollover_pending_todos(self, target_day: str, *, conn: sqlite3.Connection | None = None) -> int:
        """Idempotently move all prior incomplete todos in-place to target_day.

        - Single-entity movement: preserves `id` and `origin_day`, advances `day = target_day`,
          never duplicates rows across days, and stays compatible with offline mutation outboxes.
        - Every incomplete, non-dismissed todo (manual, MoMo-created, confirmed, or auto-extracted)
          continues rolling over indefinitely until completed or dismissed.
        - Older `auto + suggested` duplicates whose normalized title already exists on `target_day`
          or was completed/dismissed on or after their day are softly retired (without recording
          negative feedback) so they never resurrect closed items or rescan on future loads.
        - Completed & dismissed todos stay archived on their original day forever.
        """
        clean_day = str(target_day or "").strip()
        if self._parse_iso_day(clean_day) is None:
            return 0
        moved = 0
        retired = 0
        cm = contextlib.nullcontext(conn) if conn is not None else closing(self._connect())
        with cm as active_conn:
            rows = active_conn.execute(
                """SELECT id, day, title, due, origin, status, origin_day, carried_reset_day
                   FROM today_todos
                   WHERE completed = 0
                     AND dismissed = 0
                     AND day < ?
                   ORDER BY CASE WHEN origin = 'manual' OR status = 'confirmed' THEN 0 ELSE 1 END ASC,
                            day DESC,
                            sort_order ASC,
                            created_at ASC""",
                (clean_day,),
            ).fetchall()
            if not rows:
                return 0

            has_auto_candidate = any(
                str(r["origin"] or "auto") != "manual" and str(r["status"] or "suggested") != "confirmed"
                for r in rows
            )
            seen_target_keys: set[str] = set()
            latest_closed_day: dict[str, str] = {}
            if has_auto_candidate:
                for existing in active_conn.execute(
                    "SELECT title FROM today_todos WHERE day = ?",
                    (clean_day,),
                ).fetchall():
                    k = self._normalize_todo_key(str(existing["title"] or ""))
                    if k:
                        seen_target_keys.add(k)
                for closed in active_conn.execute(
                    """SELECT day, title
                       FROM today_todos
                       WHERE day <= ?
                         AND (completed = 1 OR dismissed = 1)""",
                    (clean_day,),
                ).fetchall():
                    k = self._normalize_todo_key(str(closed["title"] or ""))
                    cday = str(closed["day"] or "")
                    if k and cday > latest_closed_day.get(k, ""):
                        latest_closed_day[k] = cday

            for r in rows:
                old_day = str(r["day"])
                origin_day = str(r["origin_day"] or "").strip() or old_day
                is_committed = str(r["origin"] or "auto") == "manual" or str(r["status"] or "suggested") == "confirmed"
                key = self._normalize_todo_key(str(r["title"] or ""))
                if not is_committed:
                    if key and (key in seen_target_keys or latest_closed_day.get(key, "") >= old_day):
                        active_conn.execute(
                            "UPDATE today_todos SET dismissed = 1, completion_hint = '' WHERE id = ?",
                            (str(r["id"]),),
                        )
                        retired += 1
                        continue
                if key:
                    seen_target_keys.add(key)
                raw_due = str(r["due"] or "").strip()
                next_due = "" if (raw_due and _EPHEMERAL_DUE_RE.match(raw_due)) else raw_due
                active_conn.execute(
                    """UPDATE today_todos
                       SET day = ?,
                           origin_day = ?,
                           carried_from_day = ?,
                           due = ?,
                           completion_hint = ''
                       WHERE id = ?""",
                    (clean_day, origin_day, old_day, next_due, str(r["id"])),
                )
                moved += 1
            if moved > 0 or retired > 0:
                active_conn.commit()
        return moved

    def load_prior_auto_candidates(
        self,
        target_day: str,
        *,
        lookback_days: int = TODO_PRIOR_AUTO_CANDIDATE_DAYS,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Load recent unhandled auto+suggested todos from prior days for AI re-evaluation."""
        parsed = self._parse_iso_day(target_day)
        if parsed is None or lookback_days <= 0:
            return []
        cutoff = (parsed - _dt.timedelta(days=int(lookback_days))).isoformat()
        with closing(self._connect()) as conn:
            target_keys = {
                self._normalize_todo_key(str(r["title"] or ""))
                for r in conn.execute("SELECT title FROM today_todos WHERE day = ?", (target_day,)).fetchall()
            }
            target_keys.discard("")
            rows = conn.execute(
                """SELECT id, day, category, title, detail, due, source
                   FROM today_todos
                   WHERE COALESCE(NULLIF(origin_day, ''), day) >= ?
                     AND day < ?
                     AND origin = 'auto'
                     AND status = 'suggested'
                     AND completed = 0
                     AND dismissed = 0
                   ORDER BY day DESC, sort_order ASC, created_at ASC
                   LIMIT ?""",
                (cutoff, target_day, max(1, int(limit) * 2)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        seen: set[str] = set(target_keys)
        for r in rows:
            title = str(r["title"] or "").strip()
            key = self._normalize_todo_key(title)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append({
                "id": str(r["id"]),
                "day": str(r["day"]),
                "category": str(r["category"]),
                "title": title,
                "detail": str(r["detail"] or ""),
                "due": str(r["due"] or ""),
                "source": str(r["source"] or ""),
            })
            if len(out) >= limit:
                break
        return out

    def load_recent_closed_titles(
        self,
        target_day: str,
        *,
        lookback_days: int = 2,
        limit: int = 30,
    ) -> list[str]:
        """Return titles of completed or dismissed todos from recent days so AI won't re-suggest them."""
        parsed = self._parse_iso_day(target_day)
        if parsed is None:
            return []
        cutoff = (parsed - _dt.timedelta(days=max(0, int(lookback_days)))).isoformat()
        with closing(self._connect()) as conn:
            open_target_keys = {
                self._normalize_todo_key(str(r["title"] or ""))
                for r in conn.execute(
                    "SELECT title FROM today_todos WHERE day = ? AND completed = 0 AND dismissed = 0",
                    (target_day,),
                ).fetchall()
            }
            open_target_keys.discard("")
            rows = conn.execute(
                """SELECT title
                   FROM today_todos
                   WHERE day >= ? AND day <= ?
                     AND (completed = 1 OR dismissed = 1)
                   ORDER BY day DESC, COALESCE(completed_at, created_at) DESC
                   LIMIT ?""",
                (cutoff, target_day, max(1, int(limit) * 2)),
            ).fetchall()
        out: list[str] = []
        seen: set[str] = set(open_target_keys)
        for r in rows:
            title = str(r["title"] or "").strip()
            key = self._normalize_todo_key(title)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(title)
            if len(out) >= limit:
                break
        return out

    def apply_completion_hints(self, day: str, hints: dict[str, str]) -> int:
        """Attach gentle AI possible-completion hints onto open confirmed or carried-over todos without mutating completion."""
        clean_day = str(day or "").strip()
        if not clean_day:
            return 0
        sanitized: dict[str, str] = {}
        for raw_id, raw_hint in (hints or {}).items():
            tid = str(raw_id or "").strip()
            hint = _clean_single_line(str(raw_hint or ""))[:24]
            if tid and hint:
                sanitized[tid] = hint
        updated = 0
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """SELECT id, completion_hint
                   FROM today_todos
                   WHERE day = ?
                     AND completed = 0
                     AND dismissed = 0
                     AND (
                         origin = 'manual'
                         OR status = 'confirmed'
                         OR carried_from_day != ''
                         OR (origin_day != '' AND origin_day < ?)
                     )""",
                (clean_day, clean_day),
            ).fetchall()
            for r in rows:
                tid = str(r["id"])
                next_hint = sanitized.get(tid, "")
                if str(r["completion_hint"] or "") != next_hint:
                    conn.execute(
                        "UPDATE today_todos SET completion_hint = ? WHERE id = ?",
                        (next_hint, tid),
                    )
                    if next_hint:
                        updated += 1
            conn.commit()
        return updated

    def load_todos(
        self,
        day: str,
        *,
        include_dismissed: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        clean_day = str(day or "").strip()
        if not clean_day:
            return []
        where = "day=?" if include_dismissed else "day=? AND dismissed=0"
        cm = contextlib.nullcontext(conn) if conn is not None else closing(self._connect())
        with cm as active_conn:
            rows = active_conn.execute(
                f"""SELECT id, day, category, title, detail, due, source, status, completed, completed_at,
                           dismissed, origin, origin_day, carried_from_day, carried_reset_day, completion_hint,
                           sort_order, created_at
                    FROM today_todos
                    WHERE {where}
                    ORDER BY completed ASC,
                             CASE category WHEN 'work' THEN 0 ELSE 1 END,
                             CASE WHEN carried_reset_day != '' THEN carried_reset_day ELSE COALESCE(NULLIF(origin_day, ''), day) END DESC,
                             sort_order ASC,
                             created_at ASC""",
                (clean_day,),
            ).fetchall()
        return [self._serialize_todo_row(r, include_dismissed=include_dismissed) for r in rows]

    def _record_todo_feedback_conn(
        self,
        conn: sqlite3.Connection,
        *,
        day: str,
        item_id: str,
        category: str,
        title: str,
        source: str,
        action: str,
        now: float,
    ) -> None:
        if action not in VALID_TODO_FEEDBACK_ACTIONS:
            return
        conn.execute(
            """INSERT INTO todo_feedback(day, item_id, category, title, source, action, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (day, item_id, category, title[:160], source[:40], action, now),
        )

    def build_todo_feedback_prompt_block(self, days: int = TODO_FEEDBACK_DAYS, *, now: float | None = None) -> str:
        ts = time.time() if now is None else float(now)
        cutoff = ts - days * 86400
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """WITH effective AS (
                       SELECT f.*, ROW_NUMBER() OVER (
                           PARTITION BY f.item_id ORDER BY f.created_at DESC, f.id DESC
                       ) AS item_rank
                       FROM todo_feedback f JOIN today_todos t ON t.id = f.item_id
                       WHERE f.created_at >= ?
                         AND ((t.completed=1 AND t.dismissed=0 AND f.action='completed')
                           OR (t.dismissed=1 AND t.completed=0 AND f.action='dismissed')
                           OR (t.completed=0 AND t.dismissed=0
                               AND f.action IN ('confirmed','delegated','manual_added','renewed')))
                   )
                   SELECT day, category, title, source, action
                   FROM effective WHERE item_rank=1
                   ORDER BY ROW_NUMBER() OVER (
                       PARTITION BY action, category ORDER BY created_at DESC, id DESC
                   ), created_at DESC, id DESC LIMIT 36""",
                (cutoff,),
            ).fetchall()
        if not rows:
            return ""

        lines = [
            f"=== 过去 {days} 天待办反馈样本（每项一次，按动作和类别均衡抽样，数量不代表偏好）===",
            "- 先按语义去重：已完成或删除的同一事项不要换个说法再提。完成主要用于去重，不代表认可整类事项。",
            "- 未处理、过期、系统替换、完成后又删除都不能用于推断偏好。单次删除只针对该事项，不推断类别偏好。",
            "- 仅当多个不同事项反复被删除，才对相似且依据薄弱的候选轻微降权。确认、委派、手动补录和拉回仅供参考。",
            "- 检查同一来源中被接受或完成的反例，不得整体屏蔽某个来源、人物或类别。",
            "- 新证据优先：明确由用户负责、有具体交付物、截止时间或阻塞点时，优先考虑，历史偏好不能覆盖这些证据。",
        ]
        labels = {
            "confirmed": "确认收入",
            "delegated": "交给MoMo做",
            "completed": "已完成",
            "dismissed": "右滑删除",
            "manual_added": "手动补录",
            "renewed": "拉回今日",
        }
        for r in rows:
            cat_cn = "工作" if r["category"] == "work" else "生活"
            src_part = f"（来源：{r['source']}）" if r["source"] else ""
            lines.append(f"- [{r['day']}] {labels.get(r['action'], r['action'])} · {cat_cn}：{r['title']}{src_part}")
        return "\n".join(lines) + "\n"

    def save_auto_todos(
        self,
        day: str,
        items: list[dict[str, Any]],
        *,
        now: float | None = None,
        evidence_sha256: str = "",
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        clean_day = str(day or _dt.datetime.fromtimestamp(ts).date().isoformat()).strip()
        with closing(self._connect()) as conn:
            existing_rows = conn.execute(
                """SELECT id, category, title, status, completed, dismissed, origin, origin_day, carried_from_day
                   FROM today_todos
                   WHERE day=?""",
                (clean_day,),
            ).fetchall()

            preserved_keys: set[str] = set()
            for r in existing_rows:
                origin_day = str(r["origin_day"] or "").strip()
                carried_from = str(r["carried_from_day"] or "").strip()
                is_carried_over = bool(carried_from) or (bool(origin_day) and origin_day < clean_day)
                if (
                    r["origin"] == "manual"
                    or r["status"] == "confirmed"
                    or r["completed"]
                    or r["dismissed"]
                    or is_carried_over
                ):
                    k = self._normalize_todo_key(r["title"])
                    if k:
                        preserved_keys.add(k)

            # Replace only same-day unconfirmed, uncompleted, non-dismissed auto suggestions.
            # Carried-over auto todos from prior days stay intact across daytime refreshes.
            conn.execute(
                """DELETE FROM today_todos
                   WHERE day=?
                     AND origin='auto'
                     AND status='suggested'
                     AND completed=0
                     AND dismissed=0
                     AND carried_from_day=''
                     AND (origin_day='' OR origin_day>=?)""",
                (clean_day, clean_day),
            )

            seen_new: set[str] = set()
            for idx, raw in enumerate(items):
                if not isinstance(raw, dict):
                    continue
                cat = str(raw.get("category") or "").strip().lower()
                if cat not in VALID_TODO_CATEGORIES:
                    continue
                title = _clean_single_line(str(raw.get("title") or ""))[:120]
                if not title:
                    continue
                key = self._normalize_todo_key(title)
                if not key or key in preserved_keys or key in seen_new:
                    continue
                seen_new.add(key)
                detail = _clean_single_line(str(raw.get("detail") or ""))[:180]
                due = _clean_single_line(str(raw.get("due") or ""))[:40]
                source = _clean_single_line(str(raw.get("source") or ""))[:32]
                tid = "td_" + hashlib.sha256(f"{clean_day}|{cat}|{key}".encode("utf-8")).hexdigest()[:16]
                conn.execute(
                    """INSERT OR REPLACE INTO today_todos
                       (id, day, category, title, detail, due, source, status, completed, completed_at,
                        dismissed, origin, origin_day, carried_from_day, carried_reset_day, completion_hint,
                        sort_order, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'suggested', 0, NULL, 0, 'auto', ?, '', '', '', ?, ?)""",
                    (tid, clean_day, cat, title, detail, due, source, clean_day, idx, ts),
                )

            conn.execute(
                """INSERT INTO todo_editions(day, generated_at, status, evidence_sha256)
                   VALUES (?, ?, 'ready', ?)
                   ON CONFLICT(day) DO UPDATE SET
                       generated_at=excluded.generated_at,
                       status='ready',
                       evidence_sha256=CASE
                           WHEN excluded.evidence_sha256 != '' THEN excluded.evidence_sha256
                           ELSE todo_editions.evidence_sha256
                       END""",
                (clean_day, ts, str(evidence_sha256 or "")),
            )
            conn.commit()
        return self.load_todos(clean_day)

    def add_manual_todo(
        self,
        day: str,
        category: str,
        title: str,
        *,
        detail: str = "",
        due: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        cat = str(category or "").strip().lower()
        if cat not in VALID_TODO_CATEGORIES:
            raise ValueError(f"Unsupported todo category: {category!r}")
        clean_title = _clean_single_line(title)[:120]
        if not clean_title:
            raise ValueError("Todo title cannot be empty")
        ts = time.time() if now is None else float(now)
        clean_day = str(day or logical_today_day(self.data_dir, now=ts)).strip()
        clean_detail = _clean_single_line(detail)[:180]
        clean_due = _clean_single_line(due)[:40]
        tid = "tdm_" + hashlib.sha256(f"{clean_day}|{cat}|{clean_title}|{ts}".encode("utf-8")).hexdigest()[:16]
        with closing(self._connect()) as conn:
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM today_todos WHERE day=? AND category=?",
                (clean_day, cat),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO today_todos
                   (id, day, category, title, detail, due, source, status, completed, completed_at,
                    dismissed, origin, origin_day, carried_from_day, carried_reset_day, completion_hint,
                    sort_order, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, '手动添加', 'confirmed', 0, NULL, 0, 'manual', ?, '', '', '', ?, ?)""",
                (tid, clean_day, cat, clean_title, clean_detail, clean_due, clean_day, int(max_order) + 1, ts),
            )
            self._record_todo_feedback_conn(
                conn,
                day=clean_day,
                item_id=tid,
                category=cat,
                title=clean_title,
                source="手动添加",
                action="manual_added",
                now=ts,
            )
            conn.commit()
        return {
            "id": tid,
            "day": clean_day,
            "category": cat,
            "title": clean_title,
            "detail": clean_detail,
            "due": clean_due,
            "source": "手动添加",
            "status": "confirmed",
            "completed": False,
            "origin": "manual",
            "origin_day": clean_day,
            "carried_days": 0,
            "completion_hint": "",
        }

    def confirm_todo(self, day: str, item_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (str(item_id),),
            ).fetchone()
            if row is None:
                return None
            was_suggested = str(row["status"] or "suggested") != "confirmed"
            conn.execute(
                "UPDATE today_todos SET status='confirmed', dismissed=0 WHERE id=?",
                (str(item_id),),
            )
            if was_suggested:
                self._record_todo_feedback_conn(
                    conn,
                    day=str(row["day"] or day),
                    item_id=str(item_id),
                    category=str(row["category"]),
                    title=str(row["title"]),
                    source=str(row["source"] or ""),
                    action="confirmed",
                    now=ts,
                )
            updated = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (str(item_id),),
            ).fetchone()
            conn.commit()
        return self._serialize_todo_row(updated) if updated is not None else None

    def delegate_todo(self, day: str, item_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        """Confirm a todo and record its delegation to MoMo."""
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (str(item_id),),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE today_todos SET status='confirmed', dismissed=0 WHERE id=?",
                (str(item_id),),
            )
            self._record_todo_feedback_conn(
                conn,
                day=str(row["day"] or day),
                item_id=str(item_id),
                category=str(row["category"]),
                title=str(row["title"]),
                source=str(row["source"] or ""),
                action="delegated",
                now=ts,
            )
            updated = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (str(item_id),),
            ).fetchone()
            conn.commit()
        return self._serialize_todo_row(updated) if updated is not None else None

    def toggle_todo(self, day: str, item_id: str, completed: bool, *, now: float | None = None) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (str(item_id),),
            ).fetchone()
            if row is None:
                return None
            next_status = "confirmed" if completed else str(row["status"] or "confirmed")
            next_hint = "" if completed else str(row["completion_hint"] or "")
            conn.execute(
                "UPDATE today_todos SET status=?, completed=?, completed_at=?, completion_hint=? WHERE id=?",
                (next_status, 1 if completed else 0, ts if completed else None, next_hint, str(item_id)),
            )
            if completed and not bool(row["completed"]):
                self._record_todo_feedback_conn(
                    conn,
                    day=str(row["day"] or day),
                    item_id=str(item_id),
                    category=str(row["category"]),
                    title=str(row["title"]),
                    source=str(row["source"] or ""),
                    action="completed",
                    now=ts,
                )
            updated = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (str(item_id),),
            ).fetchone()
            conn.commit()
        return self._serialize_todo_row(updated) if updated is not None else None

    def renew_todo(self, day: str, item_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        """Bring an aging carried-over todo back into today's active focus (resets carried_days to 0)."""
        ts = time.time() if now is None else float(now)
        requested_day = str(day or logical_today_day(self.data_dir, now=ts)).strip()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (str(item_id),),
            ).fetchone()
            if row is None:
                return None
            current_day = str(row["day"])
            target_day = requested_day if (self._parse_iso_day(requested_day) is not None and requested_day >= current_day) else current_day
            origin_day = str(row["origin_day"] or "").strip() or current_day
            conn.execute(
                """UPDATE today_todos
                   SET day=?,
                       origin_day=?,
                       carried_reset_day=?,
                       completion_hint='',
                       status='confirmed',
                       dismissed=0
                   WHERE id=?""",
                (target_day, origin_day, target_day, str(item_id)),
            )
            self._record_todo_feedback_conn(
                conn,
                day=target_day,
                item_id=str(item_id),
                category=str(row["category"]),
                title=str(row["title"]),
                source=str(row["source"] or ""),
                action="renewed",
                now=ts,
            )
            updated = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (str(item_id),),
            ).fetchone()
            conn.commit()
        return self._serialize_todo_row(updated) if updated is not None else None

    def dismiss_todo(self, day: str, item_id: str, *, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT day, category, title, source, dismissed FROM today_todos WHERE id=?",
                (str(item_id),),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE today_todos SET dismissed=1, completion_hint='' WHERE id=?",
                (str(item_id),),
            )
            if not bool(row["dismissed"]):
                self._record_todo_feedback_conn(
                    conn,
                    day=str(row["day"] or day),
                    item_id=str(item_id),
                    category=str(row["category"]),
                    title=str(row["title"]),
                    source=str(row["source"] or ""),
                    action="dismissed",
                    now=ts,
                )
            conn.commit()
            return True

    @staticmethod
    def _annotate_todo_for_agent(item: dict[str, Any]) -> dict[str, Any]:
        annotated = dict(item)
        annotated["is_aging_backlog"] = False
        return annotated

    def list_today_todos(
        self,
        day: str | None = None,
        *,
        category: str | None = None,
        include_completed: bool = True,
        include_dismissed: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """List Today todos for `day` (defaulting to logical today) after idempotent carry-over rollover."""
        ts = time.time() if now is None else float(now)
        active_today = logical_today_day(self.data_dir, now=ts)
        target_day = str(day or "").strip() or active_today
        if self._parse_iso_day(target_day) is None:
            raise ValueError(f"Invalid day format (expected YYYY-MM-DD): {target_day!r}")
        cat = str(category or "").strip().lower()
        if cat in ("", "all"):
            cat_filter: str | None = None
        elif cat in VALID_TODO_CATEGORIES:
            cat_filter = cat
        else:
            raise ValueError(f"Unsupported todo category: {category!r}")

        with closing(self._connect()) as conn:
            if target_day >= active_today:
                self.rollover_pending_todos(target_day, conn=conn)
            raw_todos = self.load_todos(target_day, include_dismissed=include_dismissed, conn=conn)

        annotated = [self._annotate_todo_for_agent(it) for it in raw_todos]
        visible = [it for it in annotated if not it.get("dismissed")]
        counts = {
            "total": len(visible),
            "open": sum(1 for it in visible if not it.get("completed")),
            "completed": sum(1 for it in visible if it.get("completed")),
            "work_open": sum(1 for it in visible if not it.get("completed") and it.get("category") == "work"),
            "life_open": sum(1 for it in visible if not it.get("completed") and it.get("category") == "life"),
            "aging_backlog": sum(1 for it in visible if it.get("is_aging_backlog")),
        }

        filtered: list[dict[str, Any]] = []
        for it in annotated:
            if cat_filter is not None and it.get("category") != cat_filter:
                continue
            if not include_completed and it.get("completed") and not it.get("dismissed"):
                continue
            filtered.append(it)

        return {
            "ok": True,
            "day": target_day,
            "todos": filtered,
            "counts": counts,
        }

    def create_today_todo(
        self,
        day: str | None = None,
        *,
        category: str = "work",
        title: str,
        detail: str = "",
        due: str = "",
        source: str = "MoMo",
        status: str = "confirmed",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Create a Today todo on behalf of MoMo with normalized-title dedup against open items."""
        ts = time.time() if now is None else float(now)
        active_today = logical_today_day(self.data_dir, now=ts)
        target_day = str(day or "").strip() or active_today
        if self._parse_iso_day(target_day) is None:
            raise ValueError(f"Invalid day format (expected YYYY-MM-DD): {target_day!r}")
        cat = str(category or "").strip().lower()
        if cat not in VALID_TODO_CATEGORIES:
            raise ValueError(f"Unsupported todo category: {category!r}")
        clean_title = _clean_single_line(title)[:120]
        if not clean_title:
            raise ValueError("Todo title cannot be empty")
        clean_status = str(status or "confirmed").strip().lower()
        if clean_status not in VALID_TODO_STATUSES:
            raise ValueError(f"Unsupported todo status: {status!r}")
        clean_detail = _clean_single_line(detail)[:180]
        clean_due = _clean_single_line(due)[:40]
        clean_source = _clean_single_line(source)[:32] or "MoMo"
        origin = "momo" if clean_status == "confirmed" else "auto"
        norm_key = self._normalize_todo_key(clean_title)

        with closing(self._connect()) as conn:
            if target_day >= active_today:
                self.rollover_pending_todos(target_day, conn=conn)
            existing_rows = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos
                   WHERE day=? AND dismissed=0 AND completed=0""",
                (target_day,),
            ).fetchall()
            for r in existing_rows:
                if norm_key and self._normalize_todo_key(str(r["title"])) == norm_key:
                    return {
                        "ok": True,
                        "created": False,
                        "deduplicated": True,
                        "item": self._annotate_todo_for_agent(self._serialize_todo_row(r)),
                    }

            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM today_todos WHERE day=? AND category=?",
                (target_day, cat),
            ).fetchone()[0]
            tid = "tda_" + hashlib.sha256(
                f"{target_day}|{cat}|{clean_title}|{ts}|{secrets.token_hex(4)}".encode("utf-8")
            ).hexdigest()[:16]
            conn.execute(
                """INSERT INTO today_todos
                   (id, day, category, title, detail, due, source, status, completed, completed_at,
                    dismissed, origin, origin_day, carried_from_day, carried_reset_day, completion_hint,
                    sort_order, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, 0, ?, ?, '', '', '', ?, ?)""",
                (tid, target_day, cat, clean_title, clean_detail, clean_due, clean_source, clean_status, origin, target_day, int(max_order) + 1, ts),
            )
            created_row = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (tid,),
            ).fetchone()
            conn.commit()
        return {
            "ok": True,
            "created": True,
            "deduplicated": False,
            "item": self._annotate_todo_for_agent(self._serialize_todo_row(created_row)),
        }

    def update_today_todo(
        self,
        item_id: str,
        *,
        day: str | None = None,
        title: str | None = None,
        detail: str | None = None,
        due: str | None = None,
        category: str | None = None,
        source: str | None = None,
        status: str | None = None,
        completed: bool | None = None,
        completion_hint: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Update fields of an existing Today todo by `item_id`."""
        ts = time.time() if now is None else float(now)
        clean_id = str(item_id or "").strip()
        if not clean_id:
            return None
        if day is not None:
            clean_day = str(day).strip()
            if self._parse_iso_day(clean_day) is None:
                raise ValueError(f"Invalid day format (expected YYYY-MM-DD): {day!r}")
        else:
            clean_day = None
        if category is not None:
            clean_cat = str(category).strip().lower()
            if clean_cat not in VALID_TODO_CATEGORIES:
                raise ValueError(f"Unsupported todo category: {category!r}")
        else:
            clean_cat = None
        if status is not None:
            clean_status = str(status).strip().lower()
            if clean_status not in VALID_TODO_STATUSES:
                raise ValueError(f"Unsupported todo status: {status!r}")
        else:
            clean_status = None
        if title is not None:
            clean_title = _clean_single_line(title)[:120]
            if not clean_title:
                raise ValueError("Todo title cannot be empty")
        else:
            clean_title = None
        clean_detail = _clean_single_line(detail)[:180] if detail is not None else None
        clean_due = _clean_single_line(due)[:40] if due is not None else None
        clean_source = _clean_single_line(source)[:32] if source is not None else None
        clean_hint = _clean_single_line(completion_hint)[:24] if completion_hint is not None else None

        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, completed_at,
                          dismissed, origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (clean_id,),
            ).fetchone()
            if row is None:
                return None

            prev_day = str(row["day"])
            prev_completed = bool(row["completed"])
            prev_status = str(row["status"] or "suggested")
            origin_day = str(row["origin_day"] or "").strip() or prev_day

            next_day = clean_day if clean_day is not None else prev_day
            next_cat = clean_cat if clean_cat is not None else str(row["category"])
            next_title = clean_title if clean_title is not None else str(row["title"])
            next_detail = clean_detail if clean_detail is not None else str(row["detail"] or "")
            next_due = clean_due if clean_due is not None else str(row["due"] or "")
            next_source = clean_source if clean_source is not None else str(row["source"] or "")
            next_completed = prev_completed if completed is None else bool(completed)
            if next_completed:
                next_completed_at = float(row["completed_at"]) if (prev_completed and row["completed_at"] is not None) else ts
            else:
                next_completed_at = None

            edited_content = any(x is not None for x in (clean_day, clean_cat, clean_title, clean_detail, clean_due))
            if next_completed:
                next_status = "confirmed"
            elif clean_status is not None:
                next_status = clean_status
            elif edited_content:
                next_status = "confirmed"
            else:
                next_status = prev_status

            if next_completed:
                next_hint = ""
            elif clean_hint is not None:
                next_hint = clean_hint
            else:
                next_hint = str(row["completion_hint"] or "")

            next_dismissed = int(row["dismissed"] or 0)
            if clean_status == "confirmed" or completed is not None or edited_content:
                next_dismissed = 0

            conn.execute(
                """UPDATE today_todos
                   SET day=?,
                       origin_day=?,
                       category=?,
                       title=?,
                       detail=?,
                       due=?,
                       source=?,
                       status=?,
                       completed=?,
                       completed_at=?,
                       dismissed=?,
                       completion_hint=?
                   WHERE id=?""",
                (
                    next_day,
                    origin_day,
                    next_cat,
                    next_title,
                    next_detail,
                    next_due,
                    next_source,
                    next_status,
                    1 if next_completed else 0,
                    next_completed_at,
                    next_dismissed,
                    next_hint,
                    clean_id,
                ),
            )
            if next_completed and not prev_completed:
                self._record_todo_feedback_conn(
                    conn,
                    day=next_day,
                    item_id=clean_id,
                    category=next_cat,
                    title=next_title,
                    source=next_source,
                    action="completed",
                    now=ts,
                )
            elif next_status == "confirmed" and prev_status != "confirmed" and not next_completed:
                self._record_todo_feedback_conn(
                    conn,
                    day=next_day,
                    item_id=clean_id,
                    category=next_cat,
                    title=next_title,
                    source=next_source,
                    action="confirmed",
                    now=ts,
                )
            updated = conn.execute(
                """SELECT id, day, category, title, detail, due, source, status, completed, dismissed,
                          origin, origin_day, carried_from_day, carried_reset_day, completion_hint
                   FROM today_todos WHERE id=?""",
                (clean_id,),
            ).fetchone()
            conn.commit()
        return self._annotate_todo_for_agent(self._serialize_todo_row(updated)) if updated is not None else None

    def save_edition(
        self,
        day: str,
        items: list[dict[str, Any]],
        *,
        status: str | None = None,
        notes: str = "",
        error: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        resolved_status = status or ("ready" if items else "empty")
        encoded = json.dumps(items, ensure_ascii=False)
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO reading_editions(day, status, generated_at, items_json, notes, error)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(day) DO UPDATE SET
                     status=excluded.status,
                     generated_at=CASE
                       WHEN excluded.generated_at > reading_editions.generated_at THEN excluded.generated_at
                       ELSE reading_editions.generated_at + 1e-6
                     END,
                     items_json=excluded.items_json,
                     notes=excluded.notes,
                     error=excluded.error""",
                (day, resolved_status, ts, encoded, notes or "", error or ""),
            )
            for item in items:
                url = str(item.get("url") or "").strip()
                canon = canonical_url(url)
                if not canon:
                    continue
                conn.execute(
                    """INSERT INTO reading_history(day, canonical_url, url, domain, topic_slug, angle, title, hook, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(day, canonical_url) DO UPDATE SET
                         url=excluded.url,
                         domain=excluded.domain,
                         topic_slug=excluded.topic_slug,
                         angle=excluded.angle,
                         title=excluded.title,
                         hook=excluded.hook,
                         created_at=excluded.created_at""",
                    (
                        day,
                        canon,
                        url,
                        normalized_domain(url),
                        str(item.get("topic_slug") or ""),
                        str(item.get("angle") or ""),
                        str(item.get("title") or ""),
                        str(item.get("hook") or ""),
                        ts,
                    ),
                )
            conn.commit()
            return self.load_edition(day=day, conn=conn)

    def update_edition_items(
        self,
        day: str,
        items: list[dict[str, Any]],
        *,
        expected_generated_at: float | None = None,
    ) -> bool:
        """Update cached items_json (e.g. after backfilling generated cover images) without altering history.

        When expected_generated_at is provided, performs an atomic SQLite CAS update so a stale backfill
        can never clobber a newer edition for the same day. Returns True iff a row was updated.
        """
        serialized = json.dumps(items, ensure_ascii=False)
        with closing(self._connect()) as conn:
            if expected_generated_at is None:
                cur = conn.execute(
                    "UPDATE reading_editions SET items_json=? WHERE day=?",
                    (serialized, day),
                )
            else:
                cur = conn.execute(
                    "UPDATE reading_editions SET items_json=? WHERE day=? AND generated_at=?",
                    (serialized, day, float(expected_generated_at)),
                )
            conn.commit()
            return cur.rowcount > 0

    def load_raw_edition_items_with_generated_at(
        self, day: str
    ) -> tuple[str | None, list[dict[str, Any]], float | None]:
        """Atomically return (status, raw_items, generated_at) for a specific day without filtering dismissed items."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT status, items_json, generated_at FROM reading_editions WHERE day=?",
                (day,),
            ).fetchone()
        if row is None:
            return None, [], None
        try:
            parsed = json.loads(row["items_json"] or "[]")
            if not isinstance(parsed, list):
                parsed = []
        except Exception:
            parsed = []
        gen_at = float(row["generated_at"]) if row["generated_at"] is not None else None
        return str(row["status"]), [entry for entry in parsed if isinstance(entry, dict)], gen_at

    def load_raw_edition_items(self, day: str) -> tuple[str | None, list[dict[str, Any]]]:
        """Return (status, raw_items) for a specific day without filtering dismissed items."""
        status, raw_items, _generated_at = self.load_raw_edition_items_with_generated_at(day)
        return status, raw_items

    def load_edition(
        self,
        day: str | None = None,
        *,
        include_dismissed: bool = False,
        include_audit_why: bool = False,
        fallback_recent_days: int = 3,
        now: float | None = None,
        conn: sqlite3.Connection | None = None,
        feedback_sets: tuple[set[str], set[str], set[str], set[str], set[str]] | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        cm = contextlib.nullcontext(conn) if conn is not None else closing(self._connect())
        with cm as active_conn:
            row = None
            if day:
                row = active_conn.execute(
                    "SELECT day, status, generated_at, items_json, notes, error FROM reading_editions WHERE day=?",
                    (day,),
                ).fetchone()
            if row is None and fallback_recent_days > 0:
                cutoff_day = (_dt.datetime.fromtimestamp(ts) - _dt.timedelta(days=fallback_recent_days)).date().isoformat()
                row = active_conn.execute(
                    """SELECT day, status, generated_at, items_json, notes, error
                       FROM reading_editions
                       WHERE day >= ? AND status IN ('ready', 'empty')
                       ORDER BY day DESC LIMIT 1""",
                    (cutoff_day,),
                ).fetchone()
            if row is None:
                return {
                    "day": day or _dt.datetime.fromtimestamp(ts).date().isoformat(),
                    "status": "idle",
                    "generated_at": None,
                    "items": [],
                }
            fb_sets = feedback_sets if feedback_sets is not None else self._load_feedback_sets_conn(active_conn, ts)

        return self._format_reading_edition_row(
            row,
            fb_sets,
            include_dismissed=include_dismissed,
            include_audit_why=include_audit_why,
        )

    def record_feedback(
        self,
        *,
        day: str,
        item_id: str,
        action: str,
        title: str = "",
        url: str = "",
        topic_slug: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in VALID_FEEDBACK_ACTIONS:
            raise ValueError(f"Unsupported feedback action: {action!r}")
        ts = time.time() if now is None else float(now)
        canon = canonical_url(url)
        clean_day = str(day or _dt.datetime.fromtimestamp(ts).date().isoformat()).strip()
        clean_id = str(item_id or make_item_id(clean_day, url)).strip()
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO reading_feedback(day, item_id, title, url, canonical_url, topic_slug, action, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    clean_day,
                    clean_id,
                    str(title or "")[:240],
                    str(url or "")[:1024],
                    canon,
                    str(topic_slug or "")[:80],
                    act,
                    ts,
                ),
            )
            conn.commit()
        return {
            "ok": True,
            "day": clean_day,
            "item_id": clean_id,
            "action": act,
            "recorded_at": ts,
        }

    def recent_history(
        self,
        days: int = READING_LEDGER_DAYS,
        *,
        exclude_day: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        cutoff = ts - days * 86400
        with closing(self._connect()) as conn:
            if exclude_day:
                rows = conn.execute(
                    """SELECT day, canonical_url, url, domain, topic_slug, angle, title, hook, created_at
                       FROM reading_history
                       WHERE created_at >= ? AND day != ?
                       ORDER BY day DESC, id DESC""",
                    (cutoff, exclude_day),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT day, canonical_url, url, domain, topic_slug, angle, title, hook, created_at
                       FROM reading_history
                       WHERE created_at >= ?
                       ORDER BY day DESC, id DESC""",
                    (cutoff,),
                ).fetchall()
        return [dict(r) for r in rows]

    def cooldown_sets(
        self,
        *,
        exclude_day: str | None = None,
        now: float | None = None,
    ) -> tuple[set[str], set[str], set[str]]:
        """Return (blocked_canonical_urls_60d, cooled_topic_slugs_14d, cooled_domains_7d)."""
        ts = time.time() if now is None else float(now)
        cutoff_60d = ts - READING_HARD_DEDUPE_DAYS * 86400
        cutoff_14d = ts - READING_TOPIC_COOLDOWN_DAYS * 86400
        cutoff_7d = ts - READING_DOMAIN_COOLDOWN_DAYS * 86400

        blocked_urls: set[str] = set()
        cooled_topics: set[str] = set()
        cooled_domains: set[str] = set()

        with closing(self._connect()) as conn:
            params_60 = (cutoff_60d, exclude_day) if exclude_day else (cutoff_60d,)
            where_excl = " AND day != ?" if exclude_day else ""
            for r in conn.execute(
                f"SELECT canonical_url, domain, topic_slug, created_at FROM reading_history WHERE created_at >= ?{where_excl}",
                params_60,
            ).fetchall():
                curl = r["canonical_url"]
                if curl:
                    blocked_urls.add(curl)
                created = float(r["created_at"])
                slug = (r["topic_slug"] or "").strip().lower()
                dom = (r["domain"] or "").strip().lower()
                if created >= cutoff_14d and slug:
                    cooled_topics.add(slug)
                if created >= cutoff_7d and dom and not is_multi_author_domain(dom):
                    cooled_domains.add(dom)

            # Dismissed URLs and their topics stay blocked / cooled even if from the same day.
            for fb in conn.execute(
                "SELECT canonical_url, topic_slug, created_at FROM reading_feedback WHERE action='dismissed' AND created_at >= ?",
                (cutoff_60d,),
            ).fetchall():
                if fb["canonical_url"]:
                    blocked_urls.add(fb["canonical_url"])
                if float(fb["created_at"]) >= cutoff_14d and fb["topic_slug"]:
                    cooled_topics.add(str(fb["topic_slug"]).strip().lower())

        return blocked_urls, cooled_topics, cooled_domains

    def build_ledger_prompt_block(
        self,
        *,
        exclude_day: str | None = None,
        now: float | None = None,
    ) -> str:
        ts = time.time() if now is None else float(now)
        history = self.recent_history(READING_LEDGER_DAYS, exclude_day=exclude_day, now=ts)
        _, cooled_topics, cooled_domains = self.cooldown_sets(exclude_day=exclude_day, now=ts)
        if not history and not cooled_topics and not cooled_domains:
            return "(过去 30 天尚无历史推荐记录。)"

        lines: list[str] = []
        if cooled_topics:
            lines.append("14 天内冷却的 topic_slug（禁止复用或换壳重复）: " + ", ".join(sorted(cooled_topics)))
        if cooled_domains:
            lines.append("7 天内冷却的独立站点域名（禁止再次推荐同站）: " + ", ".join(sorted(cooled_domains)))
        if history:
            lines.append("过去 30 天已推荐过的文章（绝对禁止重复推荐同链接或同角度）:")
            for h in history[:30]:
                slug = h.get("topic_slug") or "-"
                angle = h.get("angle") or ""
                angle_part = f" | angle={angle}" if angle else ""
                lines.append(
                    f"- [{h['day']}] topic={slug}{angle_part} | {h['title']} ({h['domain']}) | {h['url']}"
                )
        return "\n".join(lines)

    def build_feedback_prompt_block(
        self,
        days: int = READING_FEEDBACK_DAYS,
        *,
        now: float | None = None,
    ) -> str:
        ts = time.time() if now is None else float(now)
        cutoff = ts - days * 86400
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """SELECT day, action, title, url, topic_slug, created_at
                   FROM reading_feedback
                   WHERE created_at >= ?
                   ORDER BY created_at DESC LIMIT 30""",
                (cutoff,),
            ).fetchall()
        if not rows:
            return "(过去 21 天尚无阅读卡片点击或关闭反馈。)"

        counts = {"opened": 0, "saved": 0, "dismissed": 0}
        for r in rows:
            act = r["action"]
            if act in counts:
                counts[act] += 1

        lines = [
            f"过去 {days} 天阅读卡片真实交互统计：打开阅读 {counts['opened']} 次，收藏 {counts['saved']} 次，点击 X 关掉 {counts['dismissed']} 次。",
            "原则：用户主动打开/收藏的题材与角度代表真实口味；点击 X 关掉是强烈负反馈，务必避开相近题材、来源与行文风格。",
            "近期交互明细（新→旧）：",
        ]
        for r in rows:
            act_cn = {"opened": "打开阅读", "saved": "收藏", "dismissed": "点X关闭"}.get(r["action"], r["action"])
            slug = f" [{r['topic_slug']}]" if r["topic_slug"] else ""
            dom = normalized_domain(r["url"])
            dom_part = f" ({dom})" if dom else ""
            lines.append(f"- [{r['day']}] {act_cn}{slug}：{r['title']}{dom_part}")
        return "\n".join(lines)


# ── Deduplication & Quality Post-Filtering ─────────────────────────────────────


def deduplicate_reading_items(
    items: list[dict[str, Any]],
    *,
    blocked_urls: set[str],
    cooled_topics: set[str],
    cooled_domains: set[str],
    already_seen_urls: set[str] | None = None,
    discovered_urls: set[str] | None = None,
    max_items: int = 4,
) -> list[dict[str, Any]]:
    """Apply Dayflow's 4-layer anti-repetition, grounding, and editorial hygiene filters."""
    seen_urls_ext = already_seen_urls or set()
    kept: list[dict[str, Any]] = []
    used_urls: set[str] = set()
    used_topics: set[str] = set()
    used_domains: set[str] = set()

    # Precompute discovered domains + normalized paths for redirect-tolerant grounding check.
    discovered_canon = {canonical_url(u) for u in (discovered_urls or set()) if u}
    discovered_canon.discard("")

    for raw in items:
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url") or "").strip()
        if not is_valid_direct_url(url):
            continue
        canon = canonical_url(url)
        if not canon:
            continue

        # Anti-hallucination guard: when search/extract ran, URL must come from tool output.
        if discovered_canon and canon not in discovered_canon:
            # Allow minor trailing/http->https or prefix match only if exact path matches a discovered URL.
            raw_no_scheme = canon.split("://", 1)[-1]
            if not any(dc.split("://", 1)[-1] == raw_no_scheme for dc in discovered_canon):
                log.info("Dropping ungrounded interest reading URL not seen in tool results: %s", url)
                continue

        if canon in blocked_urls or canon in seen_urls_ext or canon in used_urls:
            continue

        title = _clean_single_line(str(raw.get("title") or ""))
        source = _clean_single_line(str(raw.get("source") or "")) or normalized_domain(url)
        hook = _clean_hook(str(raw.get("hook") or ""))
        reason = _clean_single_line(str(raw.get("reason") or ""))
        if not title or not hook or not reason:
            continue

        slug = normalize_topic_slug(str(raw.get("topic_slug") or ""), fallback_title=title)
        if slug in cooled_topics or slug in used_topics:
            continue

        dom = normalized_domain(url)
        if dom and not is_multi_author_domain(dom):
            if dom in cooled_domains or dom in used_domains:
                continue

        minutes_raw = raw.get("minutes")
        minutes: int | None = None
        if isinstance(minutes_raw, (int, float)) and 1 <= int(minutes_raw) <= 180:
            minutes = int(minutes_raw)
        elif isinstance(minutes_raw, str) and minutes_raw.strip().isdigit():
            val = int(minutes_raw.strip())
            if 1 <= val <= 180:
                minutes = val

        image_url_raw = raw.get("image_url")
        image_url = str(image_url_raw).strip() if isinstance(image_url_raw, str) and is_valid_direct_url(image_url_raw) else None

        used_urls.add(canon)
        used_topics.add(slug)
        if dom and not is_multi_author_domain(dom):
            used_domains.add(dom)

        kept.append({
            "title": title[:160],
            "source": source[:60],
            "url": url,
            "hook": hook[:80],
            "reason": reason[:140],
            "minutes": minutes,
            "topic_slug": slug,
            "angle": _clean_single_line(str(raw.get("angle") or ""))[:140],
            "image_url": image_url,
            "why": _clean_single_line(str(raw.get("why") or ""))[:320],
        })
        if len(kept) >= max_items:
            break

    return kept


def _clean_single_line(text: str) -> str:
    return " ".join((text or "").split()).strip()


def _clean_hook(text: str) -> str:
    cleaned = _clean_single_line(text)
    cleaned = cleaned.rstrip("!！")
    return cleaned


# ── Concurrent Link Verification & Smart Cover Image Selection ─────────────────


def _extract_meta_images(html_text: str, base_url: str) -> list[str]:
    """Parse og:image / twitter:image URLs from HTML head (supporting any attribute order)."""
    head_slice = html_text[:250_000]
    og_urls: list[str] = []
    tw_urls: list[str] = []
    for tag in _META_TAG_RE.findall(head_slice):
        attrs: dict[str, str] = {}
        for m in _ATTR_RE.finditer(tag):
            key = m.group(1).lower()
            val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else (m.group(4) or ""))
            attrs[key] = html.unescape(val.strip())
        prop = (attrs.get("property") or attrs.get("name") or "").lower()
        content = attrs.get("content") or ""
        if not content:
            continue
        if prop in ("og:image", "og:image:secure_url", "og:image:url"):
            resolved = urllib.parse.urljoin(base_url, content)
            if is_valid_direct_url(resolved) and resolved not in og_urls:
                og_urls.append(resolved)
        elif prop in ("twitter:image", "twitter:image:src"):
            resolved = urllib.parse.urljoin(base_url, content)
            if is_valid_direct_url(resolved) and resolved not in tw_urls:
                tw_urls.append(resolved)
    return og_urls + [u for u in tw_urls if u not in og_urls]


def _is_known_title_card_url(image_url: str) -> bool:
    low = (image_url or "").lower()
    return any(sub in low for sub in TITLE_CARD_IMAGE_SUBSTRINGS)


class _VisionCGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _VisionCGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _VisionCGRect(ctypes.Structure):
    _fields_ = [("origin", _VisionCGPoint), ("size", _VisionCGSize)]


class _MacVisionOCRBridge:
    """Zero-dependency Apple Vision OCR bridge via libobjc on Apple Silicon macOS."""

    def __init__(self) -> None:
        libobjc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
        ctypes.CDLL("/System/Library/Frameworks/Vision.framework/Vision")

        libobjc.objc_getClass.restype = ctypes.c_void_p
        libobjc.objc_getClass.argtypes = [ctypes.c_char_p]
        libobjc.sel_registerName.restype = ctypes.c_void_p
        libobjc.sel_registerName.argtypes = [ctypes.c_char_p]
        libobjc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
        libobjc.objc_autoreleasePoolPush.argtypes = []
        libobjc.objc_autoreleasePoolPop.restype = None
        libobjc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
        self._libobjc = libobjc

        msg_addr = ctypes.cast(libobjc.objc_msgSend, ctypes.c_void_p).value

        def bind(restype: Any, argtypes: list[Any]) -> Any:
            return ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)(msg_addr)

        self._send_id0 = bind(ctypes.c_void_p, [])
        self._send_id_bytes_len = bind(ctypes.c_void_p, [ctypes.c_char_p, ctypes.c_ulong])
        self._send_id_id = bind(ctypes.c_void_p, [ctypes.c_void_p])
        self._send_id_id_id = bind(ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_void_p])
        self._send_void_long = bind(None, [ctypes.c_long])
        self._send_void_bool = bind(None, [ctypes.c_bool])
        self._send_void0 = bind(None, [])
        self._send_bool_id_ptr = bind(ctypes.c_bool, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)])
        self._send_ulong0 = bind(ctypes.c_ulong, [])
        self._send_id_ulong = bind(ctypes.c_void_p, [ctypes.c_ulong])
        self._send_float0 = bind(ctypes.c_float, [])
        self._send_rect0 = bind(_VisionCGRect, [])

        self._cls_nsdata = libobjc.objc_getClass(b"NSData")
        self._cls_nsdict = libobjc.objc_getClass(b"NSDictionary")
        self._cls_nsarray = libobjc.objc_getClass(b"NSArray")
        self._cls_req = libobjc.objc_getClass(b"VNRecognizeTextRequest")
        self._cls_handler = libobjc.objc_getClass(b"VNImageRequestHandler")
        if not all((self._cls_nsdata, self._cls_nsdict, self._cls_nsarray, self._cls_req, self._cls_handler)):
            raise RuntimeError("Required Vision/Foundation ObjC classes unavailable")

        self._sel_alloc = libobjc.sel_registerName(b"alloc")
        self._sel_init = libobjc.sel_registerName(b"init")
        self._sel_release = libobjc.sel_registerName(b"release")
        self._sel_data_with_bytes = libobjc.sel_registerName(b"dataWithBytes:length:")
        self._sel_dict = libobjc.sel_registerName(b"dictionary")
        self._sel_array_with_obj = libobjc.sel_registerName(b"arrayWithObject:")
        self._sel_set_level = libobjc.sel_registerName(b"setRecognitionLevel:")
        self._sel_set_lang_corr = libobjc.sel_registerName(b"setUsesLanguageCorrection:")
        self._sel_init_with_data = libobjc.sel_registerName(b"initWithData:options:")
        self._sel_perform = libobjc.sel_registerName(b"performRequests:error:")
        self._sel_results = libobjc.sel_registerName(b"results")
        self._sel_count = libobjc.sel_registerName(b"count")
        self._sel_obj_at = libobjc.sel_registerName(b"objectAtIndex:")
        self._sel_confidence = libobjc.sel_registerName(b"confidence")
        self._sel_bbox = libobjc.sel_registerName(b"boundingBox")

    def recognized_text_area(self, image_bytes: bytes) -> float:
        if not image_bytes:
            return 0.0
        pool = self._libobjc.objc_autoreleasePoolPush()
        req = None
        handler = None
        try:
            ns_data = self._send_id_bytes_len(self._cls_nsdata, self._sel_data_with_bytes, image_bytes, len(image_bytes))
            if not ns_data:
                return 0.0
            req = self._send_id0(self._send_id0(self._cls_req, self._sel_alloc), self._sel_init)
            if not req:
                return 0.0
            self._send_void_long(req, self._sel_set_level, 1)  # VNRequestTextRecognitionLevelFast
            self._send_void_bool(req, self._sel_set_lang_corr, False)
            empty_dict = self._send_id0(self._cls_nsdict, self._sel_dict)
            handler = self._send_id_id_id(
                self._send_id0(self._cls_handler, self._sel_alloc),
                self._sel_init_with_data,
                ns_data,
                empty_dict,
            )
            if not handler:
                return 0.0
            req_arr = self._send_id_id(self._cls_nsarray, self._sel_array_with_obj, req)
            err = ctypes.c_void_p(0)
            ok = self._send_bool_id_ptr(handler, self._sel_perform, req_arr, ctypes.byref(err))
            if not ok:
                return 0.0
            results = self._send_id0(req, self._sel_results)
            if not results:
                return 0.0
            count = int(self._send_ulong0(results, self._sel_count))
            total_area = 0.0
            for idx in range(count):
                obs = self._send_id_ulong(results, self._sel_obj_at, idx)
                if not obs:
                    continue
                if float(self._send_float0(obs, self._sel_confidence)) >= 0.4:
                    rect = self._send_rect0(obs, self._sel_bbox)
                    total_area += max(0.0, float(rect.size.width)) * max(0.0, float(rect.size.height))
            return total_area
        finally:
            if handler:
                self._send_void0(handler, self._sel_release)
            if req:
                self._send_void0(req, self._sel_release)
            self._libobjc.objc_autoreleasePoolPop(pool)


def _detect_title_card_bytes_vision(image_bytes: bytes) -> bool:
    """Detect text-heavy OG title cards / boilerplate share banners using Apple Vision OCR.

    Matches the iOS/macOS client detector (VNRecognizeTextRequest fast, confidence >= 0.4,
    cumulative text bounding-box area >= 3% of image area) so server-side cover curation
    rejects text banners early and triggers editorial cover generation instead.
    Returns False cleanly on non-Apple-Silicon-macOS platforms.
    """
    global _VISION_OCR_BRIDGE, _VISION_OCR_INIT_FAILED
    if not image_bytes or sys.platform != "darwin" or platform.machine().lower() != "arm64":
        return False
    with _VISION_OCR_LOCK:
        if _VISION_OCR_INIT_FAILED:
            return False
        if _VISION_OCR_BRIDGE is None:
            try:
                _VISION_OCR_BRIDGE = _MacVisionOCRBridge()
            except Exception:
                _VISION_OCR_INIT_FAILED = True
                log.debug("Apple Vision OCR bridge unavailable for reading cover filtering", exc_info=True)
                return False
        try:
            area = _VISION_OCR_BRIDGE.recognized_text_area(image_bytes)
            return area >= VISION_TITLE_CARD_AREA_THRESHOLD
        except Exception:
            log.debug("Apple Vision OCR cover check failed", exc_info=True)
            return False


def _write_title_card_sidecar(image_path: Path, is_title_card: bool) -> None:
    sidecar = image_path.with_name(f"{image_path.name}.tc")
    with contextlib.suppress(OSError):
        tmp = image_path.with_name(f".{image_path.name}.tc.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text("1" if is_title_card else "0", encoding="utf-8")
        tmp.replace(sidecar)


def is_cached_cover_title_card(
    image_path: Path,
    *,
    title_card_detector: Callable[[bytes], bool] | None = None,
    allow_ocr: bool = True,
) -> bool | None:
    """Check cached .tc verdict for a cover image, optionally running OCR once to populate it.

    Returns None when allow_ocr is False and no cached .tc sidecar exists yet.
    """
    sidecar = image_path.with_name(f"{image_path.name}.tc")
    try:
        if sidecar.is_file():
            raw_flag = sidecar.read_text(encoding="utf-8").strip()
            if raw_flag in ("0", "1"):
                return raw_flag == "1"
    except OSError:
        pass
    if not allow_ocr:
        return None
    try:
        raw_bytes = image_path.read_bytes()
    except OSError:
        return False
    detector = title_card_detector or _detect_title_card_bytes_vision
    verdict = bool(detector(raw_bytes))
    _write_title_card_sidecar(image_path, verdict)
    return verdict


def item_needs_cover_backfill(
    item: dict[str, Any],
    image_dir: Path,
    *,
    title_card_detector: Callable[[bytes], bool] | None = None,
    allow_ocr: bool = True,
) -> bool:
    """Return True when a reading card has no usable local cover or holds a text title-card banner."""
    fn = item.get("image_file")
    if not is_safe_image_filename(fn):
        return True
    if bool(item.get("image_is_title_card")):
        return True
    image_path = image_dir / str(fn)
    if not image_path.is_file():
        return True
    verdict = is_cached_cover_title_card(
        image_path,
        title_card_detector=title_card_detector,
        allow_ocr=allow_ocr,
    )
    if verdict is None:
        # Unchecked legacy image: trigger background backfill thread to OCR once off the event loop.
        return True
    return verdict


def _fetch_page_status_and_html(url: str, *, timeout: float = 12.0) -> tuple[int | None, str, str]:
    """Fetch a candidate URL once. Returns (http_status_or_None, final_url, html_text)."""
    parsed = urllib.parse.urlsplit(url)
    if not _is_resolved_public_host(parsed.hostname or ""):
        return 403, url, ""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.5",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode() or 200
            final_url = resp.geturl() or url
            if not is_valid_direct_url(final_url):
                return 403, final_url, ""
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "html" not in ctype and "xhtml" not in ctype and "xml" not in ctype and ctype:
                return int(status), final_url, ""
            raw = resp.read(MAX_HTML_BYTES)
            return int(status), final_url, raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), url, ""
    except urllib.error.URLError as exc:
        # Permanent DNS failure (nodename nor servname / NXDOMAIN) indicates dead link.
        if isinstance(exc.reason, socket.gaierror):
            return 404, url, ""
        return None, url, ""
    except Exception:
        return None, url, ""


def _download_bytes(url: str, *, max_bytes: int = MAX_IMAGE_BYTES, timeout: float = 10.0) -> bytes | None:
    if not is_valid_direct_url(url):
        return None
    parsed = urllib.parse.urlsplit(url)
    if not _is_resolved_public_host(parsed.hostname or ""):
        return None
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_BROWSER_UA,
            "Accept": "image/avif,image/webp,image/apng,image/jpeg,image/png,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode() or 200
            if status < 200 or status >= 300:
                return None
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "svg" in ctype or "html" in ctype or "json" in ctype:
                return None
            data = resp.read(max_bytes + 1)
            if not data or len(data) > max_bytes:
                return None
            return data
    except Exception:
        return None


def _process_and_save_cover_image(
    raw_bytes: bytes,
    image_url: str,
    image_dir: Path,
    *,
    check_title_card: bool = True,
    title_card_detector: Callable[[bytes], bool] | None = None,
) -> tuple[str | None, bool]:
    """Validate dimensions/aspect ratio, filter title cards, downscale to JPEG, and save."""
    try:
        from PIL import Image
    except ImportError:
        return None, False

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            w, h = img.size
            if w < MIN_IMAGE_WIDTH or h < MIN_IMAGE_HEIGHT:
                return None, False
            aspect = float(w) / float(h)
            if aspect < MIN_IMAGE_ASPECT or aspect > MAX_IMAGE_ASPECT:
                return None, False

            is_title_card = check_title_card and _is_known_title_card_url(image_url)
            if is_title_card:
                return None, True

            if img.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", img.size, (248, 246, 242))
                rgba = img.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            elif img.mode != "RGB":
                rgb = img.convert("RGB")
            else:
                rgb = img.copy()

            if max(rgb.size) > MAX_IMAGE_EDGE:
                rgb.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE), Image.Resampling.LANCZOS)

            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=82, optimize=True)
            jpeg_bytes = buf.getvalue()
    except Exception:
        return None, False

    if check_title_card:
        detector = title_card_detector or _detect_title_card_bytes_vision
        if detector(jpeg_bytes):
            return None, True

    digest = hashlib.sha256(jpeg_bytes).hexdigest()[:24]
    filename = f"{digest}.jpg"
    image_dir.mkdir(parents=True, exist_ok=True)
    target = image_dir / filename
    if not target.is_file():
        tmp = image_dir / f".{filename}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_bytes(jpeg_bytes)
        tmp.replace(target)
    _write_title_card_sidecar(target, False)
    return filename, False


def prune_old_briefing_images(image_dir: Path, *, max_age_days: int = IMAGE_RETENTION_DAYS, now: float | None = None) -> int:
    if not image_dir.is_dir():
        return 0
    cutoff = (time.time() if now is None else float(now)) - max_age_days * 86400
    removed = 0
    for path in list(image_dir.iterdir()):
        if not path.is_file():
            continue
        if path.name.endswith(".jpg.tc"):
            parent_img = image_dir / path.name[:-3]
            if not parent_img.is_file():
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
            continue
        if not is_safe_image_filename(path.name):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                path.with_name(f"{path.name}.tc").unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def _make_subscribed_cover_generator(
    data_dir: Path,
    *,
    stop: threading.Event | None = None,
) -> Callable[[dict[str, Any]], bytes | None] | None:
    """Build a cover-image generator backed by the active subscription backend (Codex or Antigravity), or None if unavailable."""
    import inspect

    runtime_dir = Path(__file__).resolve().parents[1] / "Runtime"
    if runtime_dir.is_dir() and str(runtime_dir) not in sys.path:
        sys.path.insert(0, str(runtime_dir))
    try:
        from life_illustration_generator import create_illustration_generator
    except Exception:
        log.debug("Illustration generator factory unavailable for reading covers", exc_info=True)
        return None

    from provider_notice import BackgroundProviderPaused
    gen = create_illustration_generator(data_dir)
    try:
        avail = gen.availability()
    except Exception:
        log.debug("Checking subscription availability for reading covers failed", exc_info=True)
        return None
    if not avail.get("supported"):
        return None

    supports_stop = False
    if stop is not None:
        with contextlib.suppress(TypeError, ValueError):
            supports_stop = "stop" in inspect.signature(gen.generate_reading_cover).parameters

    def _generate_one(item: dict[str, Any]) -> bytes | None:
        item_id = str(item.get("id") or "").strip() or "item"
        try:
            kwargs: dict[str, Any] = dict(
                title=str(item.get("title") or ""),
                hook=str(item.get("hook") or ""),
                reason=str(item.get("reason") or ""),
                source=str(item.get("source") or ""),
                topic_slug=str(item.get("topic_slug") or ""),
                request_id=f"reading-cover-{item_id}",
            )
            if supports_stop and stop is not None:
                kwargs["stop"] = stop
            return gen.generate_reading_cover(**kwargs)
        except BackgroundProviderPaused:
            raise
        except Exception as exc:
            log.warning("Subscribed cover generation failed for %s: %s", item_id, exc)
            return None

    return _generate_one


class _CompositeStopEvent(threading.Event):
    """Stop event that reflects either a local abort (e.g. CAS superseding) or a parent stop event."""

    def __init__(self, parent: threading.Event | None = None) -> None:
        super().__init__()
        self._parent = parent

    def is_set(self) -> bool:
        return super().is_set() or (self._parent is not None and self._parent.is_set())


def fill_missing_covers(
    items: list[dict[str, Any]],
    image_dir: Path,
    *,
    cover_generator: Callable[[dict[str, Any]], bytes | None] | None,
    title_card_detector: Callable[[bytes], bool] | None = None,
    stop: threading.Event | None = None,
    on_item_updated: Callable[[list[dict[str, Any]]], bool | None] | None = None,
) -> int:
    """Generate and cache editorial cover images for reading items that lacked a usable live cover."""
    if not items or cover_generator is None:
        return 0

    missing_indices = [
        idx
        for idx, item in enumerate(items)
        if item_needs_cover_backfill(item, image_dir, title_card_detector=title_card_detector, allow_ocr=True)
    ]
    if not missing_indices:
        return 0

    filled = 0
    from provider_notice import BackgroundProviderPaused
    paused = threading.Event()
    aborted = threading.Event()
    update_lock = threading.Lock()

    def _should_stop() -> bool:
        return paused.is_set() or aborted.is_set() or (stop is not None and stop.is_set())

    def _run_one(idx: int) -> tuple[int, str | None]:
        if _should_stop():
            return idx, None
        item = items[idx]
        try:
            raw_bytes = cover_generator(item)
        except BackgroundProviderPaused:
            paused.set()
            return idx, None
        if not raw_bytes or _should_stop():
            return idx, None
        item_id = str(item.get("id") or f"item_{idx}")
        saved_name, _ = _process_and_save_cover_image(
            raw_bytes,
            f"generated://{item_id}",
            image_dir,
            check_title_card=False,
        )
        return idx, saved_name

    # Bound concurrency to 2 workers and submit via a sliding window so an abort/CAS mismatch
    # never dispatches queued items to idle workers before the main thread checks on_item_updated.
    max_workers = min(2, len(missing_indices))
    next_pos = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        in_flight: set[concurrent.futures.Future[tuple[int, str | None]]] = set()
        while next_pos < len(missing_indices) and len(in_flight) < max_workers and not _should_stop():
            in_flight.add(pool.submit(_run_one, missing_indices[next_pos]))
            next_pos += 1
        while in_flight:
            done, in_flight = concurrent.futures.wait(
                in_flight,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done:
                try:
                    idx, saved_name = fut.result()
                except Exception as exc:
                    log.warning("Reading cover fallback worker error: %s", exc)
                    continue
                if not saved_name:
                    continue
                with update_lock:
                    if aborted.is_set() or (stop is not None and stop.is_set()):
                        continue
                    prev_image_file = items[idx].get("image_file")
                    prev_is_tc = items[idx].get("image_is_title_card")
                    items[idx]["image_file"] = saved_name
                    items[idx]["image_is_title_card"] = False
                    if on_item_updated is not None:
                        try:
                            accepted = on_item_updated(items)
                        except Exception:
                            accepted = None
                        if accepted is False:
                            items[idx]["image_file"] = prev_image_file
                            items[idx]["image_is_title_card"] = prev_is_tc
                            aborted.set()
                            break
                    filled += 1
            if _should_stop():
                break
            while next_pos < len(missing_indices) and len(in_flight) < max_workers and not _should_stop():
                in_flight.add(pool.submit(_run_one, missing_indices[next_pos]))
                next_pos += 1
    return filled


def verify_and_enrich_items(
    items: list[dict[str, Any]],
    image_dir: Path,
    *,
    day: str,
    page_fetcher: Callable[[str], tuple[int | None, str, str]] | None = None,
    image_downloader: Callable[[str], bytes | None] | None = None,
    cover_generator: Callable[[dict[str, Any]], bytes | None] | None = None,
    title_card_detector: Callable[[bytes], bool] | None = None,
    stop: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """Concurrently verify live URLs (drop 404/410, keep 403/429), cache clean og:image covers,
    and optionally generate subscribed-account editorial covers when no usable cover was fetched."""
    if not items:
        return []

    fetch_page = page_fetcher or _fetch_page_status_and_html
    download_img = image_downloader or _download_bytes

    def process_one(item: dict[str, Any]) -> dict[str, Any] | None:
        url = str(item.get("url") or "").strip()
        if not is_valid_direct_url(url):
            return None

        status, final_url, html_text = fetch_page(url)
        # Drop confirmed dead links (404 / 410); tolerate 403 / 429 / bot blocks / transient errors!
        if status in (404, 410):
            log.info("Dropping dead interest reading link (HTTP %d): %s", status, url)
            return None

        effective_url = final_url if (final_url and is_valid_direct_url(final_url)) else url
        candidates: list[str] = []
        if html_text:
            candidates.extend(_extract_meta_images(html_text, effective_url))
        hint = item.get("image_url")
        if isinstance(hint, str) and is_valid_direct_url(hint) and hint not in candidates:
            candidates.append(hint)

        # Prefer non-title-card candidates first; fall back to subscribed cover generator or Serif poster.
        ordered_candidates = [u for u in candidates if not _is_known_title_card_url(u)]

        image_file: str | None = None
        image_is_title_card = False
        for img_url in ordered_candidates[:3]:
            raw_img = download_img(img_url)
            if not raw_img:
                continue
            saved_name, is_tc = _process_and_save_cover_image(
                raw_img,
                img_url,
                image_dir,
                check_title_card=True,
                title_card_detector=title_card_detector,
            )
            if saved_name and not is_tc:
                image_file = saved_name
                image_is_title_card = False
                break

        enriched = dict(item)
        enriched["id"] = make_item_id(day, url)
        enriched["day"] = day
        enriched["image_file"] = image_file
        enriched["image_is_title_card"] = image_is_title_card
        return enriched

    results: list[dict[str, Any] | None] = [None] * len(items)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, max(1, len(items)))) as pool:
        future_map = {pool.submit(process_one, it): idx for idx, it in enumerate(items)}
        for fut in concurrent.futures.as_completed(future_map):
            idx = future_map[fut]
            try:
                results[idx] = fut.result()
            except Exception as exc:
                log.warning("Interest reading item enrichment failed: %s", exc)
                results[idx] = None

    surviving = [r for r in results if r is not None]
    if surviving and cover_generator is not None and (stop is None or not stop.is_set()):
        fill_missing_covers(
            surviving,
            image_dir,
            cover_generator=cover_generator,
            title_card_detector=title_card_detector,
            stop=stop,
        )

    with contextlib.suppress(Exception):
        prune_old_briefing_images(image_dir)

    return surviving


# ── Context Assembly & Editorial Prompt ────────────────────────────────────────


def build_interest_context_pack(
    data_dir: Path | str,
    *,
    chat_db: sqlite3.Connection | None = None,
    day: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Assemble multi-source personal+work interest context alongside cooldown ledger & feedback."""
    import morning_briefing

    base = Path(data_dir)
    now_ts = time.time() if now is None else float(now)
    target_day = day or _dt.datetime.fromtimestamp(now_ts).date().isoformat()

    opened_chat_db: sqlite3.Connection | None = None
    db = chat_db
    if db is None:
        for candidate in (base / "runtime/conversation.sqlite", base / "conversation.sqlite"):
            if candidate.is_file():
                opened_chat_db = sqlite3.connect(str(candidate), timeout=5.0)
                db = opened_chat_db
                break

    try:
        if db is not None:
            bundle = morning_briefing.build_holistic_briefing_pack(base, db, now=now_ts)
            pack = bundle.get("pack") or {}
        else:
            pack = {}
    finally:
        if opened_chat_db is not None:
            opened_chat_db.close()

    # Keep only interest-relevant sections (skip raw physiological vitals & device telemetry).
    interest_pack = {
        "user_and_core_memory": pack.get("user_and_core_memory"),
        "recent_recordings_36h": pack.get("recent_recordings_36h") or [],
        "recent_journals": pack.get("recent_journals") or [],
        "project_and_core_notes": pack.get("project_and_core_notes") or [],
        "recent_chat_requests": pack.get("recent_chat_requests") or [],
        "recent_connector_updates": pack.get("recent_connector_updates") or [],
        "proactive_preferences": pack.get("proactive_preferences"),
    }

    has_signal = bool(
        interest_pack["recent_recordings_36h"]
        or interest_pack["recent_journals"]
        or interest_pack["project_and_core_notes"]
        or interest_pack["recent_chat_requests"]
        or interest_pack["recent_connector_updates"]
        or (interest_pack["user_and_core_memory"] or {}).get("user_profile")
        or (interest_pack["user_and_core_memory"] or {}).get("core_memory")
    )

    # Extract URLs already mentioned in recent user context so we never recommend pages already viewed.
    already_seen_urls = extract_urls_from_text(json.dumps(interest_pack, ensure_ascii=False))

    store = InterestReadingStore(base)
    ledger_block = store.build_ledger_prompt_block(exclude_day=target_day, now=now_ts)
    feedback_block = store.build_feedback_prompt_block(READING_FEEDBACK_DAYS, now=now_ts)
    blocked_urls, cooled_topics, cooled_domains = store.cooldown_sets(exclude_day=target_day, now=now_ts)

    return {
        "day": target_day,
        "has_signal": has_signal,
        "interest_pack": interest_pack,
        "already_seen_urls": already_seen_urls,
        "ledger_block": ledger_block,
        "feedback_block": feedback_block,
        "blocked_urls": blocked_urls,
        "cooled_topics": cooled_topics,
        "cooled_domains": cooled_domains,
    }


def _shrink_largest_string(obj: Any, *, ratio: float = 0.65) -> tuple[Any, bool]:
    """Return a copy with its single longest string (>80 chars) shortened, or (obj, False)."""
    best_path: tuple[Any, ...] | None = None
    best_len = 80

    def _walk(cur: Any, path: tuple[Any, ...]) -> None:
        nonlocal best_path, best_len
        if isinstance(cur, str):
            if len(cur) > best_len:
                best_len = len(cur)
                best_path = path
        elif isinstance(cur, dict):
            for k, v in cur.items():
                _walk(v, (*path, k))
        elif isinstance(cur, list):
            for idx, v in enumerate(cur):
                _walk(v, (*path, idx))

    _walk(obj, ())
    if best_path is None:
        return obj, False

    copied = copy.deepcopy(obj)
    parent = copied
    for step in best_path[:-1]:
        parent = parent[step]
    leaf_key = best_path[-1]
    old_val = parent[leaf_key]
    target_len = max(40, min(best_len - 20, int(best_len * ratio)))
    parent[leaf_key] = old_val[:target_len] + "…"
    return copied, True


def _fit_json_value(value: Any, budget: int) -> Any:
    """Trim a JSON-serializable section cleanly so it fits inside `budget` characters as valid JSON."""
    if budget <= 0:
        return [] if isinstance(value, list) else ({} if isinstance(value, dict) else "")
    if len(json.dumps(value, ensure_ascii=False, indent=2)) <= budget:
        return value

    if isinstance(value, str):
        keep = max(0, budget - 16)
        return (value[:keep] + "…") if keep > 0 else ""

    if isinstance(value, list):
        kept: list[Any] = []
        for item in value:
            candidate = kept + [item]
            if len(json.dumps(candidate, ensure_ascii=False, indent=2)) <= budget:
                kept.append(item)
                continue
            cur = copy.deepcopy(item)
            fitted = False
            for _ in range(12):
                cur, changed = _shrink_largest_string(cur)
                if not changed:
                    break
                if len(json.dumps(kept + [cur], ensure_ascii=False, indent=2)) <= budget:
                    kept.append(cur)
                    fitted = True
                    break
            if not kept and not fitted and budget >= 120:
                # Even a trimmed item0 missed; keep compact summary strings if dict
                if isinstance(cur, dict):
                    compact = {
                        k: (v[:80] + "…" if isinstance(v, str) and len(v) > 80 else v)
                        for k, v in cur.items()
                        if isinstance(v, (str, int, float, bool)) or v is None
                    }
                    if len(json.dumps([compact], ensure_ascii=False, indent=2)) <= budget:
                        kept.append(compact)
            break
        return kept

    if isinstance(value, dict):
        cur = copy.deepcopy(value)
        for _ in range(28):
            if len(json.dumps(cur, ensure_ascii=False, indent=2)) <= budget:
                break
            cur, changed = _shrink_largest_string(cur)
            if changed:
                continue
            list_key = max(
                (k for k, v in cur.items() if isinstance(v, list) and len(v) > 1),
                key=lambda k: len(cur[k]),
                default=None,
            )
            if list_key is not None:
                cur[list_key].pop()
                continue
            drop_key = max(
                (k for k in cur.keys()),
                key=lambda k: len(json.dumps(cur[k], ensure_ascii=False)),
                default=None,
            )
            if drop_key is not None and len(cur) > 1:
                del cur[drop_key]
            else:
                break
        return cur

    return value


def _serialize_budgeted_context_pack(
    sections: list[tuple[str, Any, int, int]],
    *,
    total_budget: int = 28_000,
) -> str:
    """Serialize context sections with per-section guaranteed floors and slack redistribution.

    High-actionability sections appear first and never lose their floor budget to large
    background memories or project notes.
    """
    raw_lens = {
        key: len(json.dumps(val, ensure_ascii=False, indent=2))
        for key, val, _, _ in sections
    }
    alloc = {
        key: min(raw_lens[key], floor)
        for key, _, floor, _ in sections
    }
    remaining = max(0, total_budget - sum(alloc.values()))
    for key, _, _, ceiling in sections:
        if remaining <= 0:
            break
        need = min(raw_lens[key], ceiling) - alloc[key]
        if need > 0:
            grant = min(need, remaining)
            alloc[key] += grant
            remaining -= grant

    budgeted = {
        key: _fit_json_value(val, alloc[key])
        for key, val, _, _ in sections
    }
    return json.dumps(budgeted, ensure_ascii=False, indent=2)


def build_interest_reading_prompt(context_pack: dict[str, Any]) -> tuple[str, str]:
    """Return (system_prompt, user_prompt) capturing Dayflow's editorial taste for MoMo."""
    day = context_pack["day"]
    ipack = context_pack["interest_pack"]
    pack_json = _serialize_budgeted_context_pack(
        [
            ("recent_recordings_36h", ipack.get("recent_recordings_36h") or [], 6_000, 9_000),
            ("recent_connector_updates", ipack.get("recent_connector_updates") or [], 5_000, 7_500),
            ("recent_chat_requests", ipack.get("recent_chat_requests") or [], 2_000, 3_000),
            ("recent_journals", ipack.get("recent_journals") or [], 3_500, 5_000),
            ("project_and_core_notes", ipack.get("project_and_core_notes") or [], 3_500, 6_000),
            ("user_and_core_memory", ipack.get("user_and_core_memory"), 2_500, 4_500),
            ("proactive_preferences", ipack.get("proactive_preferences"), 800, 1_500),
        ],
        total_budget=26_000,
    )

    system_prompt = (
        "你是 MoMo 的晨间精选主编，负责为用户的晨间简报策划「与你关心有关」（Related to your interests）阅读卡片。\n"
        "你的目标不是罗列新闻，也不是凑数，而是像一位极有品味、真正了解用户的朋友，从公开互联网上挑出 2 到 4 篇"
        "「用户今天点开后会觉得太值了、甚至会心一笑或立刻转发」的真实高质量网页/论文/长文/开源项目/深度播客。\n\n"
        "### 工作流程（严格控制在 2–4 轮工具调用内完成）\n"
        "1. 先从下方用户的近 36 小时真实录音、日志、项目笔记、聊天与长期画像里，提炼 2–4 条【互不重叠、且未在冷却期内的】真实兴趣/工作/生活脉络。\n"
        "   - 主动兼顾【真实业务/技术深度】与【个人生活/非工作兴趣】（如旅行、美食、影视、健康、阅读、消费、兴趣爱好等，若资料中有线索）。\n"
        "   - 严禁让“调试 MoMo 软件自身”的元对话喧宾夺主。\n"
        "2. 第 1 轮：并行发出 2–4 个精准 `web_search` 查询（每个查一条不同脉络；技术/前沿议题优先查英文一手源，中文生活/行业议题查优质中文源）。\n"
        "3. 第 2 轮：对最有潜力的 3–6 个候选 URL 并行调用 `web_extract` 实读正文！**绝不靠搜索摘要脑补内容，绝不编造 URL**。\n"
        "4. 如果某条候选打开失败、内容水、或已被用户看过/在冷却期内，可补搜 1 轮；如果没有够格的好内容，宁缺毋滥，直接返回空数组 `[]`。\n\n"
        "### 编辑品味与红线（极重要）\n"
        "1. **只挑一手好内容**：官方工程博客、创始人/作者长文、顶会论文、真实开源项目、严谨测评/复盘、深度特写或播客；拒绝 SEO 农场、营销通稿、内容水文和泛泛的“入门指南”。\n"
        "2. **`hook` 是灵魂（封面下方大标题 / 无图海报文案）**：\n"
        "   - 简洁、诚实、有抓力的编辑钩子：**中文建议 14–28 字（英文 ≤ 60 字符）**。\n"
        "   - 点出**具体人物/机构背书**，或文章里**最反直觉/最锋利的一个结论、失效模式或真实数字**。\n"
        "   - **严禁**复述或改写 `title`；**严禁**感叹号（`!`/`！`）；**严禁**标题党套话（如“震惊”、“必看”、“深度解析”、“值得一看”）。\n"
        "3. **`reason` 是桥梁**：\n"
        "   - 用一句简短的第二人称中文（约 18–45 字，如“你昨天排查复问误拦和前题摘要漏细节时，正好卡在类似问题上。”）自然点出它和你昨天/近期哪条真实线索有关。\n"
        "   - 不要总结文章，不要暴露文件名、UUID、时间戳或系统内部术语（禁止出现 `BRIEFING.md`、`recording`、`span` 等词）。\n"
        "4. **严格防重复**：\n"
        "   - 绝对禁止推荐 60 天内已推荐过的 URL、用户资料中已出现过的 URL、14 天内冷却的 `topic_slug`、以及 7 天内冷却的独立站点（多作者平台如 GitHub/arXiv/YouTube/Substack/知乎/B站/微信公众号等豁免）。\n"
        "   - 同一天内的 2–4 张卡片必须覆盖完全不同的 `topic_slug` 与不同角度。\n"
        "5. **严格输出纯 JSON（不要 Markdown 代码围栏，不要前后解释）**：\n"
        "{\n"
        '  "related_reading": [\n'
        "    {\n"
        '      "title": "文章原始标题",\n'
        '      "source": "媒体/作者/机构简称（如 Anthropic Engineering / 晚点 LatePost / arXiv）",\n'
        '      "url": "必须是本轮 web_search/web_extract 真实返回的直接公开 URL，严禁重定向链接",\n'
        '      "hook": "14-28字有抓力的编辑钩子（不重复 title、无感叹号）",\n'
        '      "reason": "一句第二人称中文，点出与用户近期真实脉络的关联",\n'
        '      "minutes": 7,\n'
        '      "topic_slug": "2-4-word-english-kebab-case",\n'
        '      "angle": "这篇具体切入角度（英文或中文短语）",\n'
        '      "image_url": null,\n'
        '      "why": "内部审计：注明触发的用户线索 + 从 web_extract 实读核验的一处具体细节（不展示给用户）"\n'
        "    }\n"
        "  ],\n"
        '  "notes": "简短策展说明"\n'
        "}"
    )

    user_prompt = (
        f"今天日期：{day}\n\n"
        "=== 过去 30 天推荐账本与冷却约束 ===\n"
        f"{context_pack['ledger_block']}\n\n"
        "=== 过去 21 天用户阅读卡片反馈 ===\n"
        f"{context_pack['feedback_block']}\n\n"
        "=== 用户近期多维上下文（录音 / 日志 / 项目 / 聊天 / 画像） ===\n"
        f"{pack_json}\n\n"
        "现在请开始并行搜索、实读验证，最后只输出符合 Schema 的纯 JSON。"
    )
    return system_prompt, user_prompt


# ── Tool Schema & In-Process Execution ─────────────────────────────────────────

_CURATOR_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the public web for high-signal articles, papers, repos, or essays. Call multiple times in parallel for different user interest threads. Never include user private names/PII in queries.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Focused public web search query (no personal PII)."},
                    "limit": {"type": "integer", "description": "Number of results (1-10, default 6)."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_extract",
            "description": "Fetch and read readable text from 1-4 candidate public web URLs to verify substance, exact claims, reading time, and ensure the link is alive and worth recommending.",
            "parameters": {
                "type": "object",
                "properties": {
                    "urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of 1-4 candidate URLs returned by web_search.",
                    },
                    "char_limit": {"type": "integer", "description": "Max characters per page (default 6000)."},
                },
                "required": ["urls"],
            },
        },
    },
]


def _default_web_search(data_dir: Path, query: str, limit: int = 6) -> dict[str, Any]:
    import momo_cli

    ns = SimpleNamespace(query=str(query or "").strip(), limit=max(1, min(int(limit or 6), 10)))
    if not ns.query:
        return {"success": False, "error": "empty query"}
    return momo_cli._cmd_web_search(data_dir, ns)


def _default_web_extract(data_dir: Path, urls: list[str], char_limit: int = 6000) -> dict[str, Any]:
    import momo_cli

    clean_urls = [str(u).strip() for u in (urls or []) if is_valid_direct_url(str(u).strip())][:4]
    if not clean_urls:
        return {"results": [], "error": "no valid public urls"}
    ns = SimpleNamespace(urls=clean_urls, char_limit=max(1500, min(int(char_limit or 6000), 15_000)))
    return momo_cli._cmd_web_extract(data_dir, ns)


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        loaded = json.loads(text)
        return loaded if isinstance(loaded, dict) else {}
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            loaded = json.loads(text[start : end + 1])
            return loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _ensure_runtime_path() -> None:
    runtime_dir = Path(__file__).resolve().parents[1] / "Runtime"
    if runtime_dir.is_dir() and str(runtime_dir) not in sys.path:
        sys.path.insert(0, str(runtime_dir))


def _run_llm_curator_loop(
    data_dir: Path,
    system_prompt: str,
    user_prompt: str,
    *,
    search_fn: Callable[[str, int], dict[str, Any]],
    extract_fn: Callable[[list[str], int], dict[str, Any]],
    discovered_urls: set[str],
    max_rounds: int = 6,
    stop: threading.Event | None = None,
) -> str:
    """Run a bounded multi-turn tool loop using MoMo's configured runtime backend."""
    _ensure_runtime_path()
    from backends import AutoBackend

    return AutoBackend.from_config(Path(data_dir)).run_curator_loop(
        Path(data_dir),
        system_prompt,
        user_prompt,
        search_fn=search_fn,
        extract_fn=extract_fn,
        discovered_urls=discovered_urls,
        max_rounds=max_rounds,
        stop=stop,
    )


# ── End-to-End Orchestrator ────────────────────────────────────────────────────


class InterestReadingSearchError(RuntimeError):
    """Raised when every host web-search call fails during curation so the day is retried instead of locked empty."""


def generate_interest_reading(
    data_dir: Path | str,
    *,
    day: str | None = None,
    chat_db: sqlite3.Connection | None = None,
    now: float | None = None,
    max_items: int = 4,
    fill_covers: bool = True,
    stop: threading.Event | None = None,
    llm_runner: Callable[[str, str, set[str]], str] | None = None,
    search_fn: Callable[[str, int], dict[str, Any]] | None = None,
    extract_fn: Callable[[list[str], int], dict[str, Any]] | None = None,
    page_fetcher: Callable[[str], tuple[int | None, str, str]] | None = None,
    image_downloader: Callable[[str], bytes | None] | None = None,
    cover_generator: Callable[[dict[str, Any]], bytes | None] | None = None,
) -> dict[str, Any]:
    """Generate, verify, cache images (falling back to subscribed-account editorial cover generation),
    and persist today's 'Related to your interests' edition."""
    base = Path(data_dir)
    now_ts = time.time() if now is None else float(now)
    target_day = day or _dt.datetime.fromtimestamp(now_ts).date().isoformat()
    store = InterestReadingStore(base)

    ctx = build_interest_context_pack(base, chat_db=chat_db, day=target_day, now=now_ts)
    if not ctx["has_signal"]:
        return store.save_edition(target_day, [], status="empty", notes="no_user_context", now=now_ts)

    system_prompt, user_prompt = build_interest_reading_prompt(ctx)
    discovered_urls: set[str] = set()
    search_stats = {"calls": 0, "succeeded": 0, "last_error": ""}
    search_stats_lock = threading.Lock()

    if llm_runner is not None:
        raw_output = llm_runner(system_prompt, user_prompt, discovered_urls)
    else:
        resolved_search = search_fn or (lambda q, lim: _default_web_search(base, q, lim))
        resolved_extract = extract_fn or (lambda urls, clim: _default_web_extract(base, urls, clim))

        def _tracked_search(q: str, lim: int) -> dict[str, Any]:
            res = resolved_search(q, lim)
            web_items = (res.get("data") or {}).get("web") if isinstance(res, dict) else None
            ok = isinstance(web_items, list) and bool(web_items) and (res.get("success") is not False)
            err = str(res.get("error") or "").strip() if isinstance(res, dict) else ""
            with search_stats_lock:
                search_stats["calls"] += 1
                if ok:
                    search_stats["succeeded"] += 1
                elif err:
                    search_stats["last_error"] = err[:300]
            return res

        raw_output = _run_llm_curator_loop(
            base,
            system_prompt,
            user_prompt,
            search_fn=_tracked_search,
            extract_fn=resolved_extract,
            discovered_urls=discovered_urls,
            stop=stop,
        )

    parsed = _parse_json_object(raw_output)
    raw_items = parsed.get("related_reading")
    if not isinstance(raw_items, list):
        raw_items = []
    notes = str(parsed.get("notes") or "").strip()[:500]

    filtered = deduplicate_reading_items(
        raw_items,
        blocked_urls=ctx["blocked_urls"],
        cooled_topics=ctx["cooled_topics"],
        cooled_domains=ctx["cooled_domains"],
        already_seen_urls=ctx["already_seen_urls"],
        discovered_urls=discovered_urls if discovered_urls else None,
        max_items=max_items,
    )

    verified = verify_and_enrich_items(
        filtered,
        store.images_dir,
        day=target_day,
        page_fetcher=page_fetcher,
        image_downloader=image_downloader,
        stop=stop,
    )

    if not verified and search_stats["calls"] > 0 and search_stats["succeeded"] == 0:
        detail = search_stats["last_error"] or "all searches returned no results"
        raise InterestReadingSearchError(
            f"All {search_stats['calls']} web search calls failed during curation: {detail}"
        )

    # Persist text + live og:image cards immediately so clients show the new edition within seconds.
    saved = store.save_edition(
        target_day,
        verified,
        status="ready" if verified else "empty",
        notes=notes,
        now=now_ts,
    )

    # Fall back to subscribed-account editorial cover generation for any card that lacked a real cover photo.
    if fill_covers:
        effective_stop = _CompositeStopEvent(stop)
        expected_generated_at = saved.get("generated_at")
        resolved_cover_gen = cover_generator
        if resolved_cover_gen is None and llm_runner is None:
            resolved_cover_gen = _make_subscribed_cover_generator(base, stop=effective_stop)

        if verified and resolved_cover_gen is not None and not effective_stop.is_set():
            def _on_gen_updated(cur: list[dict[str, Any]]) -> bool:
                updated = store.update_edition_items(
                    target_day,
                    cur,
                    expected_generated_at=expected_generated_at,
                )
                if not updated:
                    effective_stop.set()
                return updated

            filled = fill_missing_covers(
                verified,
                store.images_dir,
                cover_generator=resolved_cover_gen,
                stop=effective_stop,
                on_item_updated=_on_gen_updated,
            )
            if filled > 0:
                saved = store.load_edition(day=target_day)
    return saved


def backfill_missing_reading_covers(
    data_dir: Path | str,
    *,
    day: str | None = None,
    now: float | None = None,
    cover_generator: Callable[[dict[str, Any]], bytes | None] | None = None,
    title_card_detector: Callable[[bytes], bool] | None = None,
    stop: threading.Event | None = None,
    on_cover_saved: Callable[[int], None] | None = None,
) -> int:
    """Backfill generated editorial covers for any existing reading card missing a usable local cover."""
    base = Path(data_dir)
    now_ts = time.time() if now is None else float(now)
    target_day = day or _dt.datetime.fromtimestamp(now_ts).date().isoformat()
    store = InterestReadingStore(base)
    status, raw_items, expected_generated_at = store.load_raw_edition_items_with_generated_at(target_day)
    if status != "ready" or not raw_items or expected_generated_at is None:
        return 0
    effective_stop = _CompositeStopEvent(stop)
    resolved_cover_gen = cover_generator or _make_subscribed_cover_generator(base, stop=effective_stop)
    if resolved_cover_gen is None:
        return 0
    saved_count = [0]

    def _on_updated(cur: list[dict[str, Any]]) -> bool:
        updated = store.update_edition_items(
            target_day,
            cur,
            expected_generated_at=expected_generated_at,
        )
        if not updated:
            effective_stop.set()
            log.info("Aborting stale reading cover backfill for %s (edition superseded)", target_day)
            return False
        saved_count[0] += 1
        if on_cover_saved is not None:
            with contextlib.suppress(Exception):
                on_cover_saved(saved_count[0])
        return True

    return fill_missing_covers(
        raw_items,
        store.images_dir,
        cover_generator=resolved_cover_gen,
        title_card_detector=title_card_detector,
        stop=effective_stop,
        on_item_updated=_on_updated,
    )


# ── Daily Work & Life Todo Extraction ──────────────────────────────────────────


def build_today_todos_prompt(
    day: str,
    pack: dict[str, Any],
    *,
    dismissed_or_done: list[str] | None = None,
    active_carried_todos: list[dict[str, Any]] | None = None,
    prior_auto_candidates: list[dict[str, Any]] | None = None,
    feedback_block: str = "",
) -> str:
    """Build a crisp, zero-slop prompt separating actionable Work vs Life todos with semantic dedup & rollover hygiene."""
    pack_json = _serialize_budgeted_context_pack(
        [
            ("situation_and_schedule", pack.get("situation_and_schedule"), 3_500, 5_000),
            ("recent_connector_updates", pack.get("recent_connector_updates") or [], 7_000, 10_000),
            ("recent_recordings_36h", pack.get("recent_recordings_36h") or [], 6_000, 9_000),
            ("recent_chat_requests", pack.get("recent_chat_requests") or [], 2_000, 3_000),
            ("recent_journals", pack.get("recent_journals") or [], 3_500, 5_000),
            ("project_and_core_notes", pack.get("project_and_core_notes") or [], 3_500, 6_000),
            ("user_and_core_memory", pack.get("user_and_core_memory"), 2_500, 4_500),
        ],
        total_budget=28_000,
    )

    active_block = ""
    if active_carried_todos:
        lines: list[str] = []
        for it in active_carried_todos[:24]:
            tid = str(it.get("id") or "").strip()
            cat_cn = "工作" if str(it.get("category") or "") == "work" else "生活"
            title = str(it.get("title") or "").strip()
            detail = str(it.get("detail") or "").strip()
            carried = int(it.get("carried_days") or 0)
            age_tag = f"已顺延{carried}天" if carried > 0 else "今日已确认"
            detail_part = f"（{detail}）" if detail else ""
            lines.append(f"- [id={tid}] [{cat_cn} · {age_tag}] {title}{detail_part}")
        if lines:
            active_block = (
                "\n=== 用户清单中已在推进的待办（含从之前顺延的未完成事项）===\n"
                "处理规则（极重要）：\n"
                "1. **严格语义消重**：上述事项已经在用户今日待办里，严禁在 `work`/`life` 中重复或换个说法再生成同义待办！\n"
                "2. **温和完成核对（可选 `completion_hints`）**：如果下方最新录音、日志、飞书/邮件或聊天里有**明确、具体的完成证据**（例如明确提到“已经发了/办完了/对齐完了”），"
                "可在输出 JSON 的 `completion_hints` 里轻声提示 `{\"id\": \"原id\", \"hint\": \"≤12字依据\"}`（如 `录音中似已完成`、`飞书已确认发出`）；"
                "如果不确定或没提到，**不要瞎猜、留空即可**，绝对不要替用户删掉它。\n"
                + "\n".join(lines)
                + "\n"
            )

    candidates_block = ""
    if prior_auto_candidates:
        cand_lines: list[str] = []
        for it in prior_auto_candidates[:10]:
            cat_cn = "工作" if str(it.get("category") or "") == "work" else "生活"
            cday = str(it.get("day") or "").strip()
            title = str(it.get("title") or "").strip()
            detail = str(it.get("detail") or "").strip()
            detail_part = f"（{detail}）" if detail else ""
            cand_lines.append(f"- [{cday} · {cat_cn}] {title}{detail_part}")
        if cand_lines:
            candidates_block = (
                "\n=== 近两日 AI 曾建议但用户未操作的候选池（请结合今日新上下文重新评估）===\n"
                "评估规则：不要机械复制！结合今日最新资料判断：\n"
                "- 若最新上下文显示已经完成/已解决 → 直接丢弃；\n"
                "- 若已过时效/不再重要/已被上述已在推进的待办覆盖 → 直接丢弃；\n"
                "- 若今天仍真实待办且重要 → 重新纳入下方 `work` 或 `life` 输出（可刷新 `detail`/`due`/`source`）。\n"
                + "\n".join(cand_lines)
                + "\n"
            )

    excl_block = ""
    if dismissed_or_done:
        excl_lines = "\n".join(f"- {t}" for t in dismissed_or_done[:24])
        excl_block = f"\n=== 近期已完成或已删除的事项（同一事项不要重复再提，有明确新请求、新期限或新一期交付时可列为新事项并注明变化）===\n{excl_lines}\n"

    fb_part = f"\n{feedback_block}" if feedback_block else ""

    return (
        f"你是用户的私人管家 MoMo，今天是 {day}。请从下方用户的多维上下文（近 36 小时录音、提醒事项/日程、昨日日志、项目笔记、飞书/邮件、聊天与画像）中，"
        "为用户梳理今天真正需要推进的待办清单，**严格拆成「工作（work）」和「生活（life）」两类**。\n\n"
        "### 极重要原则\n"
        "1. **只抽真实、具体、可执行的待办，宁缺毋滥**：\n"
        "   - **work（工作）**：真实业务交付、会议约定、对外同步/确认、项目卡点、工作类提醒事项或飞书/邮件待复；**不要**把在聊天框里调试 MoMo 软件本身的元对话塞成工作待办。\n"
        "     * **飞书/邮件未回复来信优先抽取**：认真核查 `recent_connector_updates` 中标注 `\"awaiting_reply\": true` 或他人直接发给主人（咨询、求助、交办、确认）且主人尚未回复的飞书私聊/邮件（留意 `preview` 中的多条连续追问细节与 `pending_hours`）。只要涉及具体工作或生活事务而非纯寒暄，务必优先抽成具体可执行的待办（`source` 写 `飞书` 或 `邮件`），`title` 点明对方与核心事项，`detail` 概括全部待回应的关键点。\n"
        "   - **life（生活）**：个人生活琐事、租房/办事、宠物/伴侣/家人/朋友约定、体检/运动/采购、生活类提醒事项等。**如果资料里今天确实没有具体的生活待办，直接返回空数组 `[]`！严禁编造“多喝水”“早点休息”“保持好心情”这类空话鸡汤！**\n"
        "2. **动词开头、一目了然**：\n"
        "   - `title`：简洁动词短语，建议 8–22 个汉字（如 `交接首批 Benchmark 标注包`、`向 Haoyu 确认 Tapien 上线时间`）。\n"
        "   - `detail`：可选，1 句具体补充（≤45 字，如关键口径、联系人或前置核对点）；无必要可留空 `\"\"`。\n"
        "   - `due`：仅在资料中有明确时间锚点时填写（如 `今天`、`今天 15:00`、`本周五`），绝不瞎猜截止时间，无则留空 `\"\"`。\n"
        "   - `source`：2–4 字自然来源标签（如 `昨日录音`、`提醒事项`、`日程`、`项目笔记`、`飞书`、`近期对话`），严禁暴露 UUID、文件路径或内部术语。\n"
        "3. **数量克制**：`work` 最多 5 条，`life` 最多 5 条，按优先级排序；已明显办完的不要再列，不确定是否线下办完的可在 `detail` 里轻描一句“先核对是否已完成”。\n"
        "4. **只输出纯 JSON（不要 Markdown 代码围栏，不要解释）**：\n"
        "{\n"
        '  "work": [{"title": "...", "detail": "...", "due": "...", "source": "..."}],\n'
        '  "life": [{"title": "...", "detail": "...", "due": "...", "source": "..."}],\n'
        '  "completion_hints": [{"id": "仅限上方已在推进清单中的id", "hint": "≤12字，无明确证据则输出空数组[]"}]\n'
        "}\n"
        f"{active_block}"
        f"{candidates_block}"
        f"{excl_block}"
        f"{fb_part}\n"
        "=== 用户近期多维上下文 ===\n"
        + pack_json
    )


_VOLATILE_TODO_EVIDENCE_KEYS = frozenset({
    "clock",
    "concise_summary",
    "age_seconds",
    "snapshot_age_seconds",
    "starts_in_minutes",
    "starts_in_hours",
    "ends_in_minutes",
    "due_in_hours",
    "due_in_minutes",
    "pending_hours",
    "device_status",
    "devices",
    "battery",
    "generated_at",
})


def _strip_volatile_todo_evidence(obj: Any) -> Any:
    """Strip wall-clock/countdown/telemetry fields so `evidence_sha256` changes only on semantic updates."""
    if isinstance(obj, dict):
        return {
            k: _strip_volatile_todo_evidence(v)
            for k, v in obj.items()
            if k not in _VOLATILE_TODO_EVIDENCE_KEYS
        }
    if isinstance(obj, list):
        return [_strip_volatile_todo_evidence(item) for item in obj]
    return obj


def _compute_today_todos_evidence_sha256(
    day: str,
    pack: dict[str, Any],
    *,
    dismissed_or_done: list[str],
    active_carried_todos: list[dict[str, Any]],
    prior_auto_candidates: list[dict[str, Any]],
    feedback_block: str,
) -> str:
    canonical = {
        "day": day,
        "pack": _strip_volatile_todo_evidence(pack),
        "dismissed_or_done": dismissed_or_done,
        "active_carried_todos": [
            {
                "id": str(it.get("id") or ""),
                "category": str(it.get("category") or ""),
                "title": str(it.get("title") or ""),
                "detail": str(it.get("detail") or ""),
                "carried_days": int(it.get("carried_days") or 0),
            }
            for it in active_carried_todos[:24]
        ],
        "prior_auto_candidates": [
            {
                "day": str(it.get("day") or ""),
                "category": str(it.get("category") or ""),
                "title": str(it.get("title") or ""),
                "detail": str(it.get("detail") or ""),
            }
            for it in prior_auto_candidates[:10]
        ],
        "feedback_block": feedback_block,
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _call_configured_llm_oneshot(data_dir: Path, prompt: str) -> str:
    """Single-turn LLM completion reusing MoMo's configured runtime backend."""
    _ensure_runtime_path()
    from backends import AutoBackend, OneshotRequest

    runner = AutoBackend.from_config(Path(data_dir)).oneshot_runner(Path(data_dir))
    return runner.complete(
        OneshotRequest(
            prompt=prompt,
            instructions="Follow the user prompt accurately and output strict JSON only.",
            max_tokens=2048,
            timeout_seconds=90.0,
            usage_source="today_todos",
        )
    ).text


def generate_today_todos(
    data_dir: Path | str,
    *,
    day: str | None = None,
    chat_db: sqlite3.Connection | None = None,
    now: float | None = None,
    llm_fn: Callable[[str], str] | None = None,
    force: bool = True,
) -> list[dict[str, Any]]:
    """Extract and persist today's structured Work & Life todos with tiered rollover & semantic dedup."""
    import morning_briefing

    base = Path(data_dir)
    now_ts = time.time() if now is None else float(now)
    target_day = day or logical_today_day(base, now=now_ts)
    store = InterestReadingStore(base)

    # Roll over eligible prior incomplete todos in-place before extraction.
    store.rollover_pending_todos(target_day)

    opened_chat_db: sqlite3.Connection | None = None
    db = chat_db
    if db is None:
        for candidate in (base / "runtime/conversation.sqlite", base / "conversation.sqlite"):
            if candidate.is_file():
                opened_chat_db = sqlite3.connect(str(candidate), timeout=5.0)
                db = opened_chat_db
                break

    try:
        if db is not None:
            bundle = morning_briefing.build_holistic_briefing_pack(base, db, now=now_ts)
            pack = bundle.get("pack") or {}
        else:
            pack = {}
    finally:
        if opened_chat_db is not None:
            opened_chat_db.close()

    has_signal = any(
        bool(pack.get(k))
        for k in (
            "recent_recordings_36h",
            "situation_and_schedule",
            "recent_journals",
            "project_and_core_notes",
            "recent_chat_requests",
            "recent_connector_updates",
        )
    )
    if not has_signal:
        return store.save_auto_todos(target_day, [], now=now_ts)

    existing_all = store.load_todos(target_day, include_dismissed=True)
    active_carried = [
        it for it in existing_all
        if not it.get("completed")
        and not it.get("dismissed")
        and (
            it.get("origin") == "manual"
            or it.get("status") == "confirmed"
            or int(it.get("carried_days") or 0) > 0
        )
    ]
    active_carried_ids = {str(it["id"]) for it in active_carried}
    closed_titles = store.load_recent_closed_titles(target_day, lookback_days=2)
    prior_auto_candidates = store.load_prior_auto_candidates(target_day)
    feedback_block = store.build_todo_feedback_prompt_block(TODO_FEEDBACK_DAYS, now=now_ts)
    evidence_sha256 = _compute_today_todos_evidence_sha256(
        target_day,
        pack,
        dismissed_or_done=closed_titles,
        active_carried_todos=active_carried,
        prior_auto_candidates=prior_auto_candidates,
        feedback_block=feedback_block,
    )
    if not force and store.has_todos_for_day(target_day) and store.get_todos_evidence_sha256(target_day) == evidence_sha256:
        return store.load_todos(target_day)
    prompt = build_today_todos_prompt(
        target_day,
        pack,
        dismissed_or_done=closed_titles,
        active_carried_todos=active_carried,
        prior_auto_candidates=prior_auto_candidates,
        feedback_block=feedback_block,
    )
    raw = llm_fn(prompt) if llm_fn is not None else _call_configured_llm_oneshot(base, prompt)
    parsed = _parse_json_object(raw)

    flattened: list[dict[str, Any]] = []
    for cat in ("work", "life"):
        entries = parsed.get(cat)
        if not isinstance(entries, list):
            continue
        for entry in entries[:5]:
            if not isinstance(entry, dict):
                continue
            flattened.append({
                "category": cat,
                "title": entry.get("title") or "",
                "detail": entry.get("detail") or "",
                "due": entry.get("due") or "",
                "source": entry.get("source") or "",
            })

    hints_map: dict[str, str] = {}
    raw_hints = parsed.get("completion_hints")
    if isinstance(raw_hints, list):
        for entry in raw_hints[:20]:
            if not isinstance(entry, dict):
                continue
            tid = str(entry.get("id") or "").strip()
            hint = str(entry.get("hint") or entry.get("reason") or "").strip()
            if tid in active_carried_ids and hint:
                hints_map[tid] = hint

    store.save_auto_todos(target_day, flattened, now=now_ts, evidence_sha256=evidence_sha256)
    store.apply_completion_hints(target_day, hints_map)
    return store.load_todos(target_day)


def latest_context_activity_ts(
    data_dir: Path | str,
    *,
    chat_db: sqlite3.Connection | None = None,
) -> float:
    """Return the latest timestamp of genuine new daytime user activity.

    Inspects substantive recordings (>= 40 chars), connector items (Feishu/Email),
    updated journal/project vault notes (excluding BRIEFING.md), and substantive
    user chat messages (>= 12 chars). Deliberately ignores periodic device/health
    heartbeats so daytime Today refreshes stay calm and signal-driven.
    """
    base = Path(data_dir)
    latest = 0.0

    # 1. ContextStore recordings & connector items
    ctx_db = base / "context/context.sqlite"
    if ctx_db.is_file():
        with contextlib.suppress(Exception):
            with closing(sqlite3.connect(str(ctx_db), timeout=3.0)) as conn:
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "sources" in tables:
                    row = conn.execute(
                        "SELECT MAX(updated) FROM sources WHERE deleted=0 AND length(trim(text)) >= 40"
                    ).fetchone()
                    if row and row[0]:
                        latest = max(latest, float(row[0]))
                if "connector_items" in tables:
                    row = conn.execute(
                        "SELECT MAX(CASE WHEN updated_at > occurred_at THEN updated_at ELSE occurred_at END) FROM connector_items"
                    ).fetchone()
                    if row and row[0]:
                        latest = max(latest, float(row[0]))

    # 2. Vault journal & project notes (never BRIEFING.md itself!)
    vault_dirs = [base / "memories"]
    with contextlib.suppress(Exception):
        from momo_memory import memory_home

        alt = memory_home(base) / "memories"
        if alt not in vault_dirs:
            vault_dirs.append(alt)
    for vault in vault_dirs:
        if not vault.is_dir():
            continue
        for subdir in ("journal", "projects"):
            target = vault / subdir
            if not target.is_dir():
                continue
            with contextlib.suppress(OSError):
                for md_path in target.rglob("*.md"):
                    if md_path.is_symlink() or not md_path.is_file():
                        continue
                    with contextlib.suppress(OSError):
                        latest = max(latest, float(md_path.stat().st_mtime))
        break

    # 3. Substantive user chat messages
    opened_chat: sqlite3.Connection | None = None
    db = chat_db
    if db is None:
        for candidate in (base / "runtime/conversation.sqlite", base / "conversation.sqlite"):
            if candidate.is_file():
                with contextlib.suppress(Exception):
                    opened_chat = sqlite3.connect(str(candidate), timeout=3.0)
                    db = opened_chat
                break
    if db is not None:
        try:
            row = db.execute(
                "SELECT MAX(created_at) FROM messages WHERE role='user' AND length(trim(content)) >= 12"
            ).fetchone()
            if row and row[0]:
                latest = max(latest, float(row[0]))
        except Exception:
            pass
        finally:
            if opened_chat is not None:
                opened_chat.close()

    return latest
