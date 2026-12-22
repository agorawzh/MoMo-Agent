"""Self-contained host web search and page extraction for MoMo Agent.

Provides thread-safe, zero-config web search and URL content extraction for all
MoMo backends (DSH / SuperAgent, AGY, Interest Reading curator, and `momo_cli`)
with zero dependency on `Vendor/HermesAgent` or third-party provider SDKs.

Resolution order:
1. Optional keyed providers when API keys are supplied in `env` / `os.environ`
   (`TAVILY_API_KEY`, `BRAVE_SEARCH_API_KEY` / `BRAVE_API_KEY`).
2. Keyless public failover ring (`parallel`, `exa`, `keenable`) with per-process
   round-robin load spreading and automatic failover on throttling, refusals,
   transport errors, or empty result sets.
3. Last-resort stdlib fallback: DuckDuckGo HTML for search; direct SSRF-guarded
   HTTP fetch + readable HTML extraction for any URL the extract ring missed.

Keyless MCP endpoint schemas and SSE/Exa parsing are adapted from Nous Research's
Hermes Agent (`plugins/web/keyless_mcp.py`, MIT License; see `NOTICE.md`).
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse
import uuid

log = logging.getLogger("momo.web_search")

PARALLEL_MCP_URL = "https://search.parallel.ai/mcp"
EXA_MCP_URL = "https://mcp.exa.ai/mcp"
KEENABLE_API_URL = "https://api.keenable.ai"
TAVILY_DEFAULT_BASE_URL = "https://api.tavily.com"
BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
DDG_HTML_URL = "https://html.duckduckgo.com/html/"

KEYLESS_VENDORS: tuple[str, ...] = ("parallel", "exa", "keenable")

DEFAULT_TIMEOUT_SECONDS = 25.0
MAX_DIRECT_FETCH_BYTES = 1_500_000
MAX_REDIRECT_HOPS = 5
SEARCH_CACHE_TTL_SECONDS = 300.0
SEARCH_CACHE_MAX_ENTRIES = 128

_USER_AGENT = "momo-agent"
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Random per-process correlation id for Parallel free-tier rate limiting; never persisted.
_SESSION_ID = uuid.uuid4().hex
_RING_LOCK = threading.Lock()
_RING_CURSOR = int(_SESSION_ID, 16) % len(KEYLESS_VENDORS)

_CACHE_LOCK = threading.Lock()
_SEARCH_CACHE: OrderedDict[tuple[str, int], tuple[float, dict[str, Any]]] = OrderedDict()

# Synthetic RFC 2544 TUN Fake-IP block used by macOS Clash/Surge/Mihomo proxies
# when resolving genuine public domain names.
_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")

_EXA_LABELS = ("Title:", "URL:", "Highlights:", "Published:", "Author:")
_RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate-limit",
    "ratelimit",
    "too many requests",
    "429",
    "quota exceeded",
    "slow down",
)
_VENDOR_REFUSAL_RE = re.compile(
    r"(?:http(?:\s+status)?|status(?:\s+code)?|client\s+error|error\s+code)"
    r"\s*[:=']*\s*(?:40[123]|429|5\d\d)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response returned by the injectable `http_request` seam."""

    status_code: int
    text: str
    content_type: str = ""
    headers: Mapping[str, str] | None = None
    final_url: str = ""


HttpRequestFn = Callable[..., HttpResponse]


class WebSearchError(RuntimeError):
    """Raised internally when a single vendor call fails."""


# ── SSRF & Public URL Guard ────────────────────────────────────────────────────


def is_public_http_url(url: str) -> bool:
    """Return True iff *url* is an http(s) URL resolving exclusively to public IPs.

    Rejects loopback, RFC1918 private, link-local, multicast, reserved, and
    unspecified addresses, while allowing macOS TUN Fake-IPs (`198.18.0.0/15`)
    returned for non-literal public domain names.
    """
    cleaned = str(url or "").strip()
    if not cleaned or len(cleaned) > 2048:
        return False
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(
        (".local", ".internal", ".localhost")
    ):
        return False

    is_literal_ip = False
    try:
        lit = ipaddress.ip_address(host.strip("[]"))
        is_literal_ip = True
        if (
            lit.is_private
            or lit.is_loopback
            or lit.is_link_local
            or lit.is_multicast
            or lit.is_reserved
            or lit.is_unspecified
        ):
            return False
    except ValueError:
        if "." not in host:
            return False

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        if not is_literal_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _TUN_FAKE_IP_NET:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return False
    return True


# ── Default HTTP Seam (requests, UTF-8 safe, byte-bounded) ─────────────────────


def _decode_bytes(raw: bytes, content_type: str) -> str:
    """Decode response bytes using declared charset, defaulting to UTF-8.

    SSE (`text/event-stream`) omits a charset header; letting `requests.Response.text`
    fall back to ISO-8859-1 produces mojibake and stray U+0085 breaks on CJK text.
    """
    charset = ""
    if "charset=" in (content_type or "").lower():
        m = re.search(r"charset=([^\s;\"']+)", content_type, re.IGNORECASE)
        if m:
            charset = m.group(1).strip()
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _default_http_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    json_body: Any = None,
    params: Mapping[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    allow_redirects: bool = True,
    max_bytes: int = MAX_DIRECT_FETCH_BYTES,
) -> HttpResponse:
    import requests

    try:
        with requests.request(
            method.upper(),
            url,
            headers=dict(headers or {}),
            json=json_body,
            params=dict(params or {}) if params is not None else None,
            timeout=timeout,
            allow_redirects=allow_redirects,
            stream=True,
        ) as resp:
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=32_768):
                if not chunk:
                    continue
                remaining = max_bytes - total
                if remaining <= 0:
                    break
                chunks.append(chunk[:remaining])
                total += min(len(chunk), remaining)
            ctype = resp.headers.get("Content-Type", "")
            text = _decode_bytes(b"".join(chunks), ctype)
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return HttpResponse(
                status_code=int(resp.status_code),
                text=text,
                content_type=ctype,
                headers=hdrs,
                final_url=str(resp.url or url),
            )
    except requests.RequestException as exc:
        raise WebSearchError(f"request failed: {exc}") from exc


# ── MCP JSON-RPC / SSE Parsing ─────────────────────────────────────────────────


def _parse_mcp_body(body: str) -> str:
    """Extract the first text item from an MCP `tools/call` JSON or SSE body."""

    def _from_payload(payload: str) -> str | None:
        cleaned = payload.strip()
        if not cleaned.startswith("{"):
            return None
        data = json.loads(cleaned)
        err = data.get("error")
        if err:
            msg = err.get("message") if isinstance(err, dict) else err
            raise WebSearchError(str(msg or err))
        result = data.get("result") or {}
        texts = [str(c.get("text") or "") for c in (result.get("content") or []) if isinstance(c, dict)]
        if result.get("isError"):
            raise WebSearchError(" ".join(t for t in texts if t) or "MCP tool call failed")
        return next((t for t in texts if t), "")

    stripped = (body or "").strip()
    candidates = [stripped] if stripped.startswith("{") else []
    # Split strictly on SSE line terminators (CRLF, CR, LF) so U+0085/U+2028/U+2029
    # inside CJK page content never slice a `data:` frame in half.
    candidates.extend(
        line[len("data: ") :] for line in re.split(r"\r\n|\r|\n", body or "") if line.startswith("data: ")
    )
    envelope_seen = False
    for candidate in candidates:
        try:
            text = _from_payload(candidate)
        except json.JSONDecodeError:
            continue
        if text:
            return text
        if text == "":
            envelope_seen = True
    raise WebSearchError(
        "MCP response contained no text content" if envelope_seen else "Unrecognized MCP response shape"
    )


def _mcp_call(
    http_request: HttpRequestFn,
    url: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    timeout: float,
) -> str:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": _USER_AGENT,
    }
    resp = http_request("POST", url, headers=headers, json_body=payload, timeout=timeout)
    if resp.status_code >= 400:
        raise WebSearchError(f"HTTP {resp.status_code}: {resp.text.strip()[:240]}")
    return _parse_mcp_body(resp.text)


# ── Row / Document Normalization & Truncation ──────────────────────────────────


def _hit(url: str, title: str, description: str, position: int) -> dict[str, Any]:
    return {
        "position": position,
        "title": str(title or "").strip(),
        "url": str(url or "").strip(),
        "description": str(description or "").strip(),
    }


def _clean_rows(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        url = str(row.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        out.append(
            _hit(
                url=url,
                title=str(row.get("title") or "").strip() or url,
                description=str(row.get("description") or "").strip(),
                position=len(out) + 1,
            )
        )
        if len(out) >= limit:
            break
    return out


def _doc(url: str, title: str, content: str, *, error: str | None = None) -> dict[str, Any]:
    text = str(content or "").strip()
    resolved_error = error if error is not None else (None if text else "Empty page content")
    return {
        "url": str(url or "").strip(),
        "title": str(title or "").strip(),
        "content": text,
        "error": resolved_error,
    }


def _truncate_doc(entry: dict[str, Any], char_limit: int) -> dict[str, Any]:
    content = str(entry.get("content") or "")
    if char_limit > 0 and len(content) > char_limit:
        content = content[:char_limit] + "\n...[truncated]"
    return {
        "url": str(entry.get("url") or ""),
        "title": str(entry.get("title") or ""),
        "content": content,
        "error": entry.get("error"),
    }


# ── Keyless Public Providers (Parallel, Exa, Keenable) ─────────────────────────


def _parallel_search(http_request: HttpRequestFn, query: str, limit: int, timeout: float) -> list[dict[str, Any]]:
    text = _mcp_call(
        http_request,
        PARALLEL_MCP_URL,
        "web_search",
        {"objective": query, "search_queries": [query], "session_id": _SESSION_ID},
        timeout=timeout,
    )
    try:
        results = (json.loads(text) or {}).get("results") or []
    except (json.JSONDecodeError, AttributeError) as exc:
        raise WebSearchError(f"unexpected Parallel payload: {exc}") from exc
    rows = [
        _hit(
            r.get("url") or "",
            r.get("title") or "",
            " ".join(str(x) for x in (r.get("excerpts") or []) if x),
            idx + 1,
        )
        for idx, r in enumerate(results)
        if isinstance(r, dict)
    ]
    return _clean_rows(rows, limit)


def _parallel_extract(http_request: HttpRequestFn, urls: list[str], timeout: float) -> list[dict[str, Any]]:
    text = _mcp_call(
        http_request,
        PARALLEL_MCP_URL,
        "web_fetch",
        {"urls": list(urls), "objective": "Full page content", "session_id": _SESSION_ID},
        timeout=timeout,
    )
    try:
        data = json.loads(text) or {}
    except json.JSONDecodeError as exc:
        raise WebSearchError(f"unexpected Parallel extract payload: {exc}") from exc

    by_url: dict[str, dict[str, Any]] = {}
    for item in data.get("results") or []:
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip()
        if not u:
            continue
        body = (
            item.get("full_content")
            or item.get("content")
            or "\n\n".join(str(x) for x in (item.get("excerpts") or []) if x)
        )
        by_url[u] = _doc(u, item.get("title") or "", str(body or ""))
    for err in data.get("errors") or []:
        if not isinstance(err, dict):
            continue
        u = str(err.get("url") or "").strip()
        if u and u not in by_url:
            by_url[u] = _doc(u, "", "", error=str(err.get("content") or err.get("error_type") or "extraction failed"))
    return [by_url.get(u) or _doc(u, "", "", error="No content returned") for u in urls]


def _after_label(line: str, prefix: str) -> str:
    return line[len(prefix) :].strip()


def _parse_exa_search_text(text: str, limit: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for block in (text or "").split("\n---\n"):
        title = url = ""
        highlights: list[str] = []
        in_highlights = False
        for raw_line in block.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("Title:"):
                title = _after_label(stripped, "Title:")
            elif stripped.startswith("URL:"):
                url = _after_label(stripped, "URL:")
            elif in_highlights and stripped and not stripped.startswith(_EXA_LABELS):
                highlights.append(stripped)
            if stripped.startswith(_EXA_LABELS):
                in_highlights = stripped.startswith("Highlights:")
        if url:
            rows.append(_hit(url, title, " ".join(highlights), len(rows) + 1))
        if len(rows) >= limit:
            break
    return _clean_rows(rows, limit)


def _exa_search(http_request: HttpRequestFn, query: str, limit: int, timeout: float) -> list[dict[str, Any]]:
    text = _mcp_call(
        http_request,
        EXA_MCP_URL,
        "web_search_exa",
        {"query": query, "numResults": max(1, int(limit))},
        timeout=timeout,
    )
    return _parse_exa_search_text(text, limit)


def _exa_extract(http_request: HttpRequestFn, urls: list[str], timeout: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for u in urls:
        try:
            text = _mcp_call(http_request, EXA_MCP_URL, "web_fetch_exa", {"urls": [u]}, timeout=timeout)
            title = next(
                (
                    _after_label(s, "# " if s.startswith("# ") else "Title:")
                    for s in (ln.strip() for ln in text.splitlines())
                    if s.startswith(("# ", "Title:"))
                ),
                "",
            )
            out.append(_doc(u, title, text))
        except WebSearchError as exc:
            out.append(_doc(u, "", "", error=str(exc)))
    return out


def _keenable_search(http_request: HttpRequestFn, query: str, limit: int, timeout: float) -> list[dict[str, Any]]:
    resp = http_request(
        "POST",
        f"{KEENABLE_API_URL}/v1/search/public",
        headers={"X-Keenable-Title": _USER_AGENT, "Content-Type": "application/json"},
        json_body={"query": query, "max_results": max(1, int(limit))},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise WebSearchError(f"HTTP {resp.status_code}: {resp.text.strip()[:240]}")
    try:
        data = json.loads(resp.text) or {}
    except json.JSONDecodeError as exc:
        raise WebSearchError(f"unexpected Keenable payload: {exc}") from exc
    rows = [
        _hit(
            r.get("url") or "",
            r.get("title") or "",
            r.get("snippet") or r.get("description") or "",
            idx + 1,
        )
        for idx, r in enumerate(data.get("results") or [])
        if isinstance(r, dict)
    ]
    return _clean_rows(rows, limit)


def _keenable_extract(http_request: HttpRequestFn, urls: list[str], timeout: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for u in urls:
        try:
            resp = http_request(
                "GET",
                f"{KEENABLE_API_URL}/v1/fetch/public",
                headers={"X-Keenable-Title": _USER_AGENT},
                params={"url": u},
                timeout=timeout,
            )
            if resp.status_code >= 400:
                raise WebSearchError(f"HTTP {resp.status_code}: {resp.text.strip()[:240]}")
            data = json.loads(resp.text) or {}
            out.append(_doc(data.get("url") or u, data.get("title") or "", data.get("content") or ""))
        except (WebSearchError, json.JSONDecodeError) as exc:
            out.append(_doc(u, "", "", error=str(exc)))
    return out


# ── Optional Keyed Providers (Tavily, Brave) ───────────────────────────────────


def _tavily_search(
    http_request: HttpRequestFn, query: str, limit: int, api_key: str, base_url: str, timeout: float
) -> list[dict[str, Any]]:
    endpoint = f"{(base_url or TAVILY_DEFAULT_BASE_URL).rstrip('/')}/search"
    resp = http_request(
        "POST",
        endpoint,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Client-Name": _USER_AGENT,
        },
        json_body={"query": query, "max_results": limit, "include_raw_content": False, "include_images": False},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise WebSearchError(f"HTTP {resp.status_code}: {resp.text.strip()[:240]}")
    try:
        data = json.loads(resp.text) or {}
    except json.JSONDecodeError as exc:
        raise WebSearchError(f"unexpected Tavily payload: {exc}") from exc
    rows = [
        _hit(r.get("url") or "", r.get("title") or "", r.get("content") or "", idx + 1)
        for idx, r in enumerate(data.get("results") or [])
        if isinstance(r, dict)
    ]
    return _clean_rows(rows, limit)


def _tavily_extract(
    http_request: HttpRequestFn, urls: list[str], api_key: str, base_url: str, timeout: float
) -> list[dict[str, Any]]:
    endpoint = f"{(base_url or TAVILY_DEFAULT_BASE_URL).rstrip('/')}/extract"
    resp = http_request(
        "POST",
        endpoint,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Client-Name": _USER_AGENT,
        },
        json_body={"urls": list(urls)},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise WebSearchError(f"HTTP {resp.status_code}: {resp.text.strip()[:240]}")
    try:
        data = json.loads(resp.text) or {}
    except json.JSONDecodeError as exc:
        raise WebSearchError(f"unexpected Tavily extract payload: {exc}") from exc
    by_url: dict[str, dict[str, Any]] = {}
    for r in data.get("results") or []:
        if not isinstance(r, dict):
            continue
        u = str(r.get("url") or "").strip()
        if u:
            by_url[u] = _doc(u, r.get("title") or "", str(r.get("raw_content") or r.get("content") or ""))
    return [by_url.get(u) or _doc(u, "", "", error="No content returned") for u in urls]


def _brave_search(
    http_request: HttpRequestFn, query: str, limit: int, api_key: str, timeout: float
) -> list[dict[str, Any]]:
    resp = http_request(
        "GET",
        BRAVE_SEARCH_URL,
        headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
        params={"q": query, "count": max(1, min(int(limit), 20))},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise WebSearchError(f"HTTP {resp.status_code}: {resp.text.strip()[:240]}")
    try:
        data = json.loads(resp.text) or {}
    except json.JSONDecodeError as exc:
        raise WebSearchError(f"unexpected Brave payload: {exc}") from exc
    raw_items = (data.get("web") or {}).get("results") or []
    rows = [
        _hit(r.get("url") or "", r.get("title") or "", r.get("description") or "", idx + 1)
        for idx, r in enumerate(raw_items)
        if isinstance(r, dict)
    ]
    return _clean_rows(rows, limit)


# ── Last-Resort Stdlib Fallbacks (DuckDuckGo HTML + Direct HTTP Fetch) ─────────


class _ReadableHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in ("script", "style", "noscript", "svg", "template"):
            self._skip_depth += 1
        elif lower == "title":
            self._in_title = True
        elif self._skip_depth == 0 and lower in (
            "p",
            "div",
            "section",
            "article",
            "li",
            "h1",
            "h2",
            "h3",
            "h4",
            "br",
            "tr",
        ):
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in ("script", "style", "noscript", "svg", "template") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower == "title":
            self._in_title = False
        elif self._skip_depth == 0 and lower in (
            "p",
            "div",
            "section",
            "article",
            "li",
            "h1",
            "h2",
            "h3",
            "h4",
            "br",
            "tr",
        ):
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif self._skip_depth == 0:
            self.chunks.append(data)


def _duckduckgo_html_search(http_request: HttpRequestFn, query: str, limit: int, timeout: float) -> list[dict[str, Any]]:
    url = f"{DDG_HTML_URL}?q={quote_plus(query)}"
    resp = http_request(
        "GET",
        url,
        headers={"User-Agent": _BROWSER_UA, "Accept": "text/html,application/xhtml+xml"},
        timeout=min(timeout, 15.0),
    )
    if resp.status_code != 200:
        raise WebSearchError(f"HTTP {resp.status_code}")
    body = resp.text
    link_re = re.compile(
        r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    snippet_re = re.compile(
        r'<a[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>|'
        r'<div[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</div>',
        re.IGNORECASE | re.DOTALL,
    )
    snippets = [
        unescape(re.sub(r"<[^>]+>", "", m.group(1) or m.group(2) or "")).strip()
        for m in snippet_re.finditer(body)
    ]
    rows: list[dict[str, Any]] = []
    for idx, match in enumerate(link_re.finditer(body)):
        href = unescape(match.group(1)).strip()
        if "uddg=" in href:
            qs = parse_qs(urlparse(href).query)
            if qs.get("uddg"):
                href = unquote(qs["uddg"][0])
        title = unescape(re.sub(r"<[^>]+>", "", match.group(2))).strip()
        if not href.startswith(("http://", "https://")) or not title:
            continue
        rows.append(_hit(href, title, snippets[idx] if idx < len(snippets) else "", len(rows) + 1))
        if len(rows) >= limit:
            break
    return rows


def _direct_http_extract_one(
    http_request: HttpRequestFn,
    url: str,
    timeout: float,
    *,
    url_checker: Callable[[str], bool] = is_public_http_url,
) -> dict[str, Any]:
    current = url
    resp: HttpResponse | None = None
    for _hop in range(MAX_REDIRECT_HOPS + 1):
        if not url_checker(current):
            return _doc(url, "", "", error="Blocked: URL targets a private or internal network address")
        try:
            resp = http_request(
                "GET",
                current,
                headers={
                    "User-Agent": _BROWSER_UA,
                    "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown;q=0.9,*/*;q=0.5",
                },
                timeout=min(timeout, 20.0),
                allow_redirects=False,
            )
        except WebSearchError as exc:
            return _doc(url, "", "", error=str(exc))

        if resp.status_code in (301, 302, 303, 307, 308):
            location = (resp.headers or {}).get("location") or ""
            if not location:
                return _doc(url, "", "", error=f"HTTP {resp.status_code} redirect without Location")
            current = urljoin(current, location.strip())
            continue
        break
    else:
        return _doc(url, "", "", error="Too many redirects")

    assert resp is not None
    if resp.status_code >= 400:
        return _doc(url, "", "", error=f"HTTP {resp.status_code}")

    raw = resp.text
    ctype = (resp.content_type or "").lower()
    if "html" in ctype or "<html" in raw[:1000].lower():
        parser = _ReadableHTMLParser()
        parser.feed(raw)
        title = " ".join("".join(parser.title_parts).split()).strip()
        lines = [" ".join(line.split()) for line in "".join(parser.chunks).splitlines()]
        content = "\n".join(line for line in lines if line).strip()
    else:
        title = ""
        content = raw.strip()
    return _doc(url, title, content)


# ── Ring Scheduling, Failover & Memoization ────────────────────────────────────


_KEYLESS_SEARCHERS: dict[str, Callable[[HttpRequestFn, str, int, float], list[dict[str, Any]]]] = {
    "parallel": _parallel_search,
    "exa": _exa_search,
    "keenable": _keenable_search,
}
_KEYLESS_EXTRACTORS: dict[str, Callable[[HttpRequestFn, list[str], float], list[dict[str, Any]]]] = {
    "parallel": _parallel_extract,
    "exa": _exa_extract,
    "keenable": _keenable_extract,
}


def _next_ring_order() -> list[str]:
    global _RING_CURSOR
    with _RING_LOCK:
        start = _RING_CURSOR
        _RING_CURSOR = (_RING_CURSOR + 1) % len(KEYLESS_VENDORS)
    return list(KEYLESS_VENDORS[start:] + KEYLESS_VENDORS[:start])


def _is_vendor_failover_error(message: str) -> bool:
    lower = (message or "").lower()
    if any(m in lower for m in _RATE_LIMIT_MARKERS):
        return True
    if "request failed" in lower or "timed out" in lower or "timeout" in lower:
        return True
    return bool(_VENDOR_REFUSAL_RE.search(message or ""))


def clear_search_cache() -> None:
    """Clear the in-process web search TTL cache (primarily for unit tests)."""
    with _CACHE_LOCK:
        _SEARCH_CACHE.clear()


def _cache_get(key: tuple[str, int]) -> dict[str, Any] | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _SEARCH_CACHE.get(key)
        if hit is None:
            return None
        expires_at, payload = hit
        if now >= expires_at:
            _SEARCH_CACHE.pop(key, None)
            return None
        _SEARCH_CACHE.move_to_end(key)
        return _clone_search_result(payload)


def _cache_put(key: tuple[str, int], payload: dict[str, Any]) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        _SEARCH_CACHE[key] = (now + SEARCH_CACHE_TTL_SECONDS, _clone_search_result(payload))
        _SEARCH_CACHE.move_to_end(key)
        while len(_SEARCH_CACHE) > SEARCH_CACHE_MAX_ENTRIES:
            _SEARCH_CACHE.popitem(last=False)


def _clone_search_result(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data") or {}
    return {
        "success": bool(payload.get("success")),
        "data": {
            "web": [dict(item) for item in (data.get("web") or [])],
            **({"provider": data["provider"]} if data.get("provider") else {}),
        },
    }


def _env_val(env: Mapping[str, str], key: str) -> str:
    return str(env.get(key) or "").strip()


# ── Public Interface ───────────────────────────────────────────────────────────


def host_web_search(
    query: str,
    *,
    limit: int = 6,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    http_request: HttpRequestFn | None = None,
    env: Mapping[str, str] | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Search the public web via optional keyed providers or the keyless MCP ring.

    Thread-safe, side-effect-free (never mutates `sys.stdout` or `os.environ`),
    and completely decoupled from `Vendor/HermesAgent`.
    """
    clean_query = str(query or "").strip()
    if not clean_query:
        return {"success": False, "error": "Query is required"}
    clean_limit = max(1, min(int(limit), 20))

    active_env = env if env is not None else os.environ
    req = http_request or _default_http_request
    cache_enabled = use_cache and http_request is None
    cache_key = (clean_query.lower(), clean_limit)
    if cache_enabled:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

    errors: list[str] = []

    # 1. Optional keyed providers when the user explicitly supplies an API key.
    tavily_key = _env_val(active_env, "TAVILY_API_KEY")
    if tavily_key:
        try:
            rows = _tavily_search(
                req, clean_query, clean_limit, tavily_key, _env_val(active_env, "TAVILY_BASE_URL"), timeout
            )
            if rows:
                out = {"success": True, "data": {"web": rows, "provider": "tavily"}}
                if cache_enabled:
                    _cache_put(cache_key, out)
                return out
            errors.append("tavily: no results")
        except WebSearchError as exc:
            errors.append(f"tavily: {exc}")
            log.warning("Tavily web search failed; failing over: %s", exc)

    brave_key = _env_val(active_env, "BRAVE_SEARCH_API_KEY") or _env_val(active_env, "BRAVE_API_KEY")
    if brave_key:
        try:
            rows = _brave_search(req, clean_query, clean_limit, brave_key, timeout)
            if rows:
                out = {"success": True, "data": {"web": rows, "provider": "brave"}}
                if cache_enabled:
                    _cache_put(cache_key, out)
                return out
            errors.append("brave: no results")
        except WebSearchError as exc:
            errors.append(f"brave: {exc}")
            log.warning("Brave web search failed; failing over: %s", exc)

    # 2. Zero-config keyless failover ring (Parallel, Exa, Keenable).
    for vendor in _next_ring_order():
        try:
            rows = _KEYLESS_SEARCHERS[vendor](req, clean_query, clean_limit, timeout)
            if rows:
                out = {"success": True, "data": {"web": rows, "provider": vendor}}
                if cache_enabled:
                    _cache_put(cache_key, out)
                return out
            errors.append(f"{vendor}: no results")
        except WebSearchError as exc:
            errors.append(f"{vendor}: {exc}")
            log.warning("Keyless web search vendor %s failed; failing over: %s", vendor, exc)

    # 3. Last-resort DuckDuckGo HTML fallback.
    try:
        rows = _duckduckgo_html_search(req, clean_query, clean_limit, timeout)
        if rows:
            out = {"success": True, "data": {"web": rows, "provider": "duckduckgo-html"}}
            if cache_enabled:
                _cache_put(cache_key, out)
            return out
        errors.append("duckduckgo-html: no results")
    except WebSearchError as exc:
        errors.append(f"duckduckgo-html: {exc}")

    summary = "; ".join(errors) if errors else "Web search unavailable"
    log.warning("Host web search exhausted all providers: %s", summary)
    return {"success": False, "error": summary}


def host_web_extract(
    urls: Sequence[str],
    *,
    char_limit: int = 6000,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    http_request: HttpRequestFn | None = None,
    env: Mapping[str, str] | None = None,
    url_checker: Callable[[str], bool] = is_public_http_url,
) -> dict[str, Any]:
    """Extract clean readable text from up to 8 public URLs with SSRF protection.

    Preserves input URL order, blocks private/internal targets before any network
    call, runs safe URLs through the keyed/keyless extract ring, and falls back
    per-URL to direct SSRF-guarded HTTP HTML extraction when needed.
    """
    clean_urls = [str(u).strip() for u in (urls or ()) if str(u).strip()][:8]
    clean_char_limit = max(500, min(int(char_limit), 60_000))
    if not clean_urls:
        return {"results": [], "error": "No URLs supplied"}

    active_env = env if env is not None else os.environ
    req = http_request or _default_http_request

    by_index: dict[int, dict[str, Any]] = {}
    safe_indices: list[int] = []
    safe_urls: list[str] = []
    for idx, u in enumerate(clean_urls):
        if url_checker(u):
            safe_indices.append(idx)
            safe_urls.append(u)
        else:
            by_index[idx] = _doc(u, "", "", error="Blocked: URL targets a private or internal network address")

    if not safe_urls:
        return {"results": [_truncate_doc(by_index[i], clean_char_limit) for i in range(len(clean_urls))]}

    provider_entries: list[dict[str, Any]] | None = None

    # 1. Optional keyed Tavily extract.
    tavily_key = _env_val(active_env, "TAVILY_API_KEY")
    if tavily_key:
        try:
            cand = _tavily_extract(req, safe_urls, tavily_key, _env_val(active_env, "TAVILY_BASE_URL"), timeout)
            if any(bool(e.get("content")) and not e.get("error") for e in cand):
                provider_entries = cand
        except WebSearchError as exc:
            log.warning("Tavily web extract failed; failing over: %s", exc)

    # 2. Keyless extract ring with failover when every URL in the batch hits throttling/refusal.
    if provider_entries is None:
        last_entries: list[dict[str, Any]] | None = None
        for vendor in _next_ring_order():
            try:
                cand = _KEYLESS_EXTRACTORS[vendor](req, safe_urls, timeout)
            except WebSearchError as exc:
                log.warning("Keyless web extract vendor %s failed; failing over: %s", vendor, exc)
                continue
            last_entries = cand
            if any(bool(e.get("content")) and not e.get("error") for e in cand):
                provider_entries = cand
                break
            all_throttled = bool(cand) and all(
                bool(e.get("error")) and _is_vendor_failover_error(str(e.get("error"))) for e in cand
            )
            if not all_throttled:
                provider_entries = cand
                break
            log.warning("Keyless web extract vendor %s throttled/refused; failing over", vendor)
        if provider_entries is None and last_entries is not None:
            provider_entries = last_entries

    # 3. Merge safe results and fill any missing/failed URL via direct SSRF-guarded HTTP fetch.
    for pos, idx in enumerate(safe_indices):
        u = safe_urls[pos]
        entry = provider_entries[pos] if (provider_entries and pos < len(provider_entries)) else None
        if entry is not None and entry.get("content") and not entry.get("error"):
            by_index[idx] = entry
            continue
        direct = _direct_http_extract_one(req, u, timeout, url_checker=url_checker)
        if (direct.get("content") and not direct.get("error")) or str(direct.get("error") or "").startswith("Blocked:"):
            by_index[idx] = direct
        elif entry is not None:
            by_index[idx] = entry
        else:
            by_index[idx] = direct

    return {"results": [_truncate_doc(by_index[i], clean_char_limit) for i in range(len(clean_urls))]}
