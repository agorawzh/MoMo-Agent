"""Warm-ACP AgyOneshotRunner & URL-verified Interest Reading curator loop (zero Gemini API Key).

Based on Phase 0 empirical benchmarks: warm `agy acp` sessions deliver 3.5x-4.9x lower latency
(2.77s vs 9.89s-13.56s for `agy -p`), avoid CLI ARG_MAX limits for 32KB transcripts/briefing packs,
and enforce a deterministic DenyAllPolicy permission gate on every request.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import json
from pathlib import Path
import queue
import tempfile
import threading
import time
from typing import Any

from backends.protocols import OneshotRequest, OneshotResponse
from .acp_client import AcpError, AcpTimeoutError, AgyAcpClient, DenyAllPolicy, McpOnlyPolicy
from .mcp_bridge import EphemeralMcpHttpServer

DEFAULT_ONESHOT_MODEL = "gemini-4-hydrogen-medium"
DEFAULT_MAX_SESSIONS_PER_CLIENT = 32
DEFAULT_POOL_IDLE_TIMEOUT = 180.0
DEFAULT_CURATOR_TIMEOUT = 240.0
_VALID_REASONING_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})


def apply_reasoning_effort_suffix(model_id: str, reasoning_effort: str | None) -> str:
    """Map an explicit `reasoning_effort` onto an AGY model ID carrying a known effort suffix."""
    effort = str(reasoning_effort or "").strip().lower()
    if effort not in _VALID_REASONING_EFFORTS:
        return model_id
    for suffix in ("-xhigh", "-high", "-medium", "-low"):
        if model_id.endswith(suffix):
            return f"{model_id[: -len(suffix)]}-{effort}"
    return model_id


def extract_json_payload(raw_text: str, *, prefer_object: bool = False) -> Any:
    """Extract a JSON object or array from model output (tolerating Markdown fences or brief prose).

    When `prefer_object=True`, scans for the first valid JSON object (`{...}`) before falling back
    to arrays so prose like `"Step [1]: {\"ok\": true}"` yields `{"ok": true}` rather than `[1]`.
    """
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty model output")
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
        if not prefer_object or isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    first_any: Any = None
    has_any = False
    for idx, ch in enumerate(text):
        if ch in "{[":
            with contextlib.suppress(json.JSONDecodeError):
                obj, _ = decoder.raw_decode(text, idx)
                if not prefer_object:
                    return obj
                if isinstance(obj, dict):
                    return obj
                if not has_any:
                    first_any = obj
                    has_any = True
    if has_any:
        return first_any
    raise ValueError("No valid JSON payload found in model output")


def validate_json_schema(instance: Any, schema: dict[str, Any], *, path: str = "$") -> list[str]:
    """Lightweight zero-dependency JSON Schema subset validator (type/required/properties/items/enum)."""
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: value {instance!r} not in enum {schema['enum']!r}")
        return errors

    expected_type = schema.get("type")
    if expected_type is not None:
        types = expected_type if isinstance(expected_type, list) else [expected_type]
        type_ok = False
        for t in types:
            if t == "null" and instance is None:
                type_ok = True
            elif t == "boolean" and isinstance(instance, bool):
                type_ok = True
            elif t == "integer" and isinstance(instance, int) and not isinstance(instance, bool):
                type_ok = True
            elif t == "number" and isinstance(instance, (int, float)) and not isinstance(instance, bool):
                type_ok = True
            elif t == "string" and isinstance(instance, str):
                type_ok = True
            elif t == "array" and isinstance(instance, list):
                type_ok = True
            elif t == "object" and isinstance(instance, dict):
                type_ok = True
        if not type_ok:
            errors.append(f"{path}: expected type {expected_type!r}, got {type(instance).__name__}")
            return errors

    if isinstance(instance, dict):
        for req_key in schema.get("required") or ():
            if req_key not in instance:
                errors.append(f"{path}: missing required property '{req_key}'")
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for k, v in instance.items():
            if k in props:
                errors.extend(validate_json_schema(v, props[k], path=f"{path}.{k}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected property '{k}'")
    elif isinstance(instance, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, elem in enumerate(instance):
                errors.extend(validate_json_schema(elem, item_schema, path=f"{path}[{idx}]"))
    return errors


class _PooledSlot:
    __slots__ = ("client", "work_dir", "tmpdir", "sessions_used", "idle_since")

    def __init__(self, client: AgyAcpClient, work_dir: Path, tmpdir: tempfile.TemporaryDirectory[str]) -> None:
        self.client = client
        self.work_dir = work_dir
        self.tmpdir = tmpdir
        self.sessions_used = 0
        self.idle_since = time.monotonic()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.client.close()
        with contextlib.suppress(Exception):
            self.tmpdir.cleanup()


class AgyAcpPool:
    """Thread-safe bounded pool of warm `agy acp` processes with automatic session & idle recycling.

    Supports `max_clients` concurrent callers without single-lock starvation, propagates
    `env`/`add_dirs`/`mcp_servers` cleanly, recycles warm processes after `max_sessions_per_client`
    ephemeral sessions, and reaps idle subprocesses after `idle_timeout` seconds so background memory
    returns to zero when MoMo is idle.
    """

    def __init__(
        self,
        *,
        client_factory: Callable[[Path], AgyAcpClient] | None = None,
        max_clients: int = 2,
        max_sessions_per_client: int = DEFAULT_MAX_SESSIONS_PER_CLIENT,
        idle_timeout: float | None = DEFAULT_POOL_IDLE_TIMEOUT,
        env: dict[str, str] | None = None,
        add_dirs: Sequence[Path] = (),
        mcp_servers: Sequence[dict[str, Any]] = (),
        dangerously_skip_permissions: bool = False,
    ) -> None:
        self._client_factory = client_factory
        self._max_clients = max(1, int(max_clients))
        self._max_sessions = max(1, int(max_sessions_per_client))
        self._idle_timeout = float(idle_timeout) if idle_timeout is not None and float(idle_timeout) > 0 else None
        self._env = dict(env) if env is not None else None
        self._add_dirs = tuple(Path(d) for d in add_dirs)
        self._mcp_servers = tuple(mcp_servers)
        self._dangerously_skip_permissions = bool(dangerously_skip_permissions)
        self._sem = threading.BoundedSemaphore(self._max_clients)
        self._idle_slots: list[_PooledSlot] = []
        self._lock = threading.Lock()
        self._all_slots: set[_PooledSlot] = set()
        self._reap_timer: threading.Timer | None = None
        self._closed = False

    def _schedule_reaper_locked(self) -> None:
        if self._closed or self._idle_timeout is None or not self._idle_slots:
            return
        if self._reap_timer is not None:
            return
        earliest_idle = min(s.idle_since for s in self._idle_slots)
        delay = max(0.02, (earliest_idle + self._idle_timeout) - time.monotonic())
        timer = threading.Timer(delay, self._on_reap_timer)
        timer.daemon = True
        self._reap_timer = timer
        timer.start()

    def _on_reap_timer(self) -> None:
        with self._lock:
            self._reap_timer = None
        self.reap_idle()

    def reap_idle(self) -> int:
        """Close idle pooled ACP clients that exceeded `idle_timeout` (or exited unexpectedly)."""
        now = time.monotonic()
        expired: list[_PooledSlot] = []
        with self._lock:
            if self._closed:
                return 0
            keep: list[_PooledSlot] = []
            for slot in self._idle_slots:
                is_expired = (
                    self._idle_timeout is not None
                    and (now - slot.idle_since) >= self._idle_timeout
                )
                if not slot.client.alive or slot.sessions_used >= self._max_sessions or is_expired:
                    self._all_slots.discard(slot)
                    expired.append(slot)
                else:
                    keep.append(slot)
            self._idle_slots = keep
            if self._idle_slots:
                self._schedule_reaper_locked()
        for slot in expired:
            slot.close()
        return len(expired)

    def _spawn_slot(self) -> _PooledSlot:
        tmpdir = tempfile.TemporaryDirectory(prefix="momo-agy-oneshot-")
        work_dir = Path(tmpdir.name)
        try:
            if self._client_factory is not None:
                client = self._client_factory(work_dir)
            else:
                client = AgyAcpClient(
                    cwd=work_dir,
                    env=self._env,
                    add_dirs=self._add_dirs,
                    dangerously_skip_permissions=self._dangerously_skip_permissions,
                )
            client.start()
        except Exception:
            with contextlib.suppress(Exception):
                tmpdir.cleanup()
            raise
        slot = _PooledSlot(client, work_dir, tmpdir)
        with self._lock:
            self._all_slots.add(slot)
        return slot

    def _acquire_slot(
        self,
        *,
        timeout: float | None = None,
        stop: threading.Event | None = None,
    ) -> _PooledSlot:
        deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
        acquired = False
        while not acquired:
            if stop is not None and stop.is_set():
                raise AcpTimeoutError("AgyAcpPool slot acquisition cancelled")
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AcpTimeoutError(f"Timed out waiting for AGY ACP pool slot after {timeout:.1f}s")
                wait_step: float | None = min(0.2, remaining)
            else:
                wait_step = 0.2 if stop is not None else None
            acquired = self._sem.acquire(timeout=wait_step) if wait_step is not None else self._sem.acquire()
        try:
            with self._lock:
                if self._closed:
                    raise AcpError("AgyAcpPool is closed")
            if stop is not None and stop.is_set():
                raise AcpTimeoutError("AgyAcpPool slot acquisition cancelled")
            while True:
                with self._lock:
                    if self._closed:
                        raise AcpError("AgyAcpPool is closed")
                    slot = self._idle_slots.pop() if self._idle_slots else None
                if slot is None:
                    return self._spawn_slot()
                expired = (
                    self._idle_timeout is not None
                    and (time.monotonic() - slot.idle_since) >= self._idle_timeout
                )
                if slot.client.alive and slot.sessions_used < self._max_sessions and not expired:
                    return slot
                self._discard_slot(slot)
        except Exception:
            self._sem.release()
            raise

    def _discard_slot(self, slot: _PooledSlot) -> None:
        with self._lock:
            self._all_slots.discard(slot)
        slot.close()

    def _release_slot(self, slot: _PooledSlot, *, healthy: bool) -> None:
        discard = False
        try:
            with self._lock:
                if self._closed or not healthy or not slot.client.alive or slot.sessions_used >= self._max_sessions:
                    self._all_slots.discard(slot)
                    discard = True
                else:
                    slot.idle_since = time.monotonic()
                    self._idle_slots.append(slot)
                    self._schedule_reaper_locked()
            if discard:
                slot.close()
        finally:
            self._sem.release()

    def run_ephemeral(
        self,
        fn: Callable[[AgyAcpClient, str], Any],
        *,
        system_prompt_append: str = "",
        model: str = "",
        mcp_servers: Sequence[dict[str, Any]] | None = None,
        acquire_timeout: float | None = None,
        stop: threading.Event | None = None,
    ) -> Any:
        slot = self._acquire_slot(timeout=acquire_timeout, stop=stop)
        sid = ""
        healthy = True
        servers = list(mcp_servers) if mcp_servers is not None else list(self._mcp_servers)
        try:
            sid = slot.client.new_session(
                cwd=slot.work_dir,
                system_prompt_append=system_prompt_append,
                model=model,
                mcp_servers=servers,
            )
            slot.sessions_used += 1
            return fn(slot.client, sid)
        except AcpError:
            healthy = False
            raise
        finally:
            if sid and healthy and slot.client.alive:
                with contextlib.suppress(Exception):
                    slot.client.close_session(sid, timeout=3.0)
            self._release_slot(slot, healthy=healthy)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            timer = self._reap_timer
            self._reap_timer = None
            self._idle_slots.clear()
            slots = list(self._all_slots)
            self._all_slots.clear()
        if timer is not None:
            timer.cancel()
        for slot in slots:
            slot.close()


_SHARED_POOLS_LOCK = threading.Lock()
_SHARED_POOLS: dict[str, AgyAcpPool] = {}
_SHARED_CURATOR_POOLS: dict[str, AgyAcpPool] = {}


def shared_oneshot_pool(data_dir: Path) -> AgyAcpPool:
    key = str(Path(data_dir).resolve())
    with _SHARED_POOLS_LOCK:
        pool = _SHARED_POOLS.get(key)
        if pool is None or pool._closed:
            pool = AgyAcpPool(max_clients=1)
            _SHARED_POOLS[key] = pool
        return pool


def shared_curator_pool(data_dir: Path) -> AgyAcpPool:
    """Dedicated 1-slot warm ACP pool for Interest Reading curation so web search loops never starve oneshots."""
    key = str(Path(data_dir).resolve())
    with _SHARED_POOLS_LOCK:
        pool = _SHARED_CURATOR_POOLS.get(key)
        if pool is None or pool._closed:
            pool = AgyAcpPool(max_clients=1)
            _SHARED_CURATOR_POOLS[key] = pool
        return pool


def close_shared_curator_pool(data_dir: Path) -> None:
    key = str(Path(data_dir).resolve())
    with _SHARED_POOLS_LOCK:
        pool = _SHARED_CURATOR_POOLS.pop(key, None)
    if pool is not None:
        pool.close()


def close_shared_oneshot_pool(data_dir: Path) -> None:
    key = str(Path(data_dir).resolve())
    with _SHARED_POOLS_LOCK:
        pool = _SHARED_POOLS.pop(key, None)
        curator_pool = _SHARED_CURATOR_POOLS.pop(key, None)
    first_err: Exception | None = None
    for target in (pool, curator_pool):
        if target is not None:
            try:
                target.close()
            except Exception as exc:
                if first_err is None:
                    first_err = exc
    if first_err is not None:
        raise first_err


class AgyOneshotRunner:
    """OneshotRunner executing single-turn text or schema-validated JSON via warm `agy acp`."""

    def __init__(
        self,
        data_dir: Path,
        *,
        pool: AgyAcpPool | None = None,
        model: str = "",
    ) -> None:
        self.data_dir = Path(data_dir)
        self._pool = pool
        self._explicit_model = model

    def _resolve_model(self, request_model: str, reasoning_effort: str | None = None) -> str:
        # Default generic fast oneshots (Today todos, recording screening, etc.) to the fast/light
        # Gemini model so 30s-60s extraction budgets never time out on heavy high-thinking models.
        # Callers that want the flagship model pass `model=` explicitly.
        if request_model.strip():
            base = request_model.strip()
        elif self._explicit_model.strip():
            base = self._explicit_model.strip()
        else:
            base = DEFAULT_ONESHOT_MODEL
        return apply_reasoning_effort_suffix(base, reasoning_effort)

    def complete(self, request: OneshotRequest) -> OneshotResponse:
        # ACP `session/prompt` selects thinking effort via the model ID suffix (`-low`/`-medium`/`-high`/`-xhigh`);
        # `max_tokens` has no ACP per-turn knob.
        model = self._resolve_model(request.model, request.reasoning_effort)
        pool = self._pool or shared_oneshot_pool(self.data_dir)
        policy = DenyAllPolicy()
        total_timeout = float(request.timeout_seconds or 90.0)
        deadline = time.monotonic() + total_timeout

        sys_parts = [
            "You are running in non-interactive oneshot completion mode. Do NOT call any tools.",
        ]
        if request.system_prompt.strip():
            sys_parts.append(request.system_prompt.strip())
        if request.instructions.strip():
            sys_parts.append(request.instructions.strip())
        if request.json_schema is not None:
            sys_parts.append(
                "Output ONLY valid raw JSON matching this JSON Schema (no Markdown fences or commentary):\n"
                + json.dumps(request.json_schema, ensure_ascii=False)
            )
        system_append = "\n\n".join(sys_parts)
        prefer_obj = bool(
            isinstance(request.json_schema, dict)
            and (
                request.json_schema.get("type") == "object"
                or (isinstance(request.json_schema.get("type"), list) and "object" in request.json_schema["type"])
            )
        )

        def _exec(client: AgyAcpClient, sid: str) -> OneshotResponse:
            rem_timeout = max(1.0, deadline - time.monotonic())
            turn = client.prompt(
                sid,
                request.prompt,
                policy=policy,
                timeout=rem_timeout,
                stop=request.stop,
            )
            if request.json_schema is None:
                return OneshotResponse(text=turn.text, structured=None, model=model, usage=turn.usage)

            # Strict JSON extraction + schema validation with one bounded repair turn.
            last_err = ""
            raw_text = turn.text
            for attempt in range(2):
                try:
                    parsed = extract_json_payload(raw_text, prefer_object=prefer_obj)
                    schema_errors = validate_json_schema(parsed, request.json_schema)
                    if not schema_errors:
                        return OneshotResponse(
                            text=json.dumps(parsed, ensure_ascii=False),
                            structured=parsed,
                            model=model,
                            usage=turn.usage,
                        )
                    last_err = "; ".join(schema_errors[:4])
                except ValueError as exc:
                    last_err = str(exc)
                if attempt == 0 and (request.stop is None or not request.stop.is_set()):
                    repair_rem = deadline - time.monotonic()
                    if repair_rem <= 0.0:
                        raise AcpTimeoutError(f"AGY oneshot deadline exhausted before JSON repair ({total_timeout:.1f}s)")
                    repair = client.prompt(
                        sid,
                        (
                            f"Your previous output did not satisfy the required JSON Schema ({last_err}). "
                            "Output ONLY the corrected raw JSON matching the schema, with no code fences or extra text."
                        ),
                        policy=policy,
                        timeout=min(45.0, repair_rem),
                        stop=request.stop,
                    )
                    raw_text = repair.text
            raise ValueError(f"AGY oneshot JSON schema validation failed: {last_err}")

        return pool.run_ephemeral(
            _exec,
            system_prompt_append=system_append,
            model=model,
            acquire_timeout=total_timeout,
            stop=request.stop,
        )


CURATOR_MCP_TOOLS: frozenset[str] = frozenset({
    "momo_curator_web_search",
    "momo_curator_web_extract",
})

CURATOR_MCP_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "momo_curator_web_search",
        "description": "Search the public web for candidate reading articles via MoMo host search engine.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Web search query."},
                "limit": {"type": "integer", "default": 6, "minimum": 1, "maximum": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "momo_curator_web_extract",
        "description": "Extract clean text from up to 4 public web URLs via MoMo host.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 4,
                    "description": "Up to 4 candidate public article URLs.",
                },
                "char_limit": {"type": "integer", "default": 6000},
            },
            "required": ["urls"],
        },
    },
]


def run_agy_curator_loop(
    data_dir: Path,
    system_prompt: str,
    user_prompt: str,
    *,
    search_fn: Callable[[str, int], dict[str, Any]],
    extract_fn: Callable[[list[str], int], dict[str, Any]],
    discovered_urls: set[str],
    url_validator: Callable[[str], bool],
    max_rounds: int = 4,
    max_search_calls: int = 8,
    max_extract_calls: int = 4,
    stop: threading.Event | None = None,
    pool: AgyAcpPool | None = None,
    model: str = "",
) -> str:
    """Run Today's Interest Reading curation on AGY via native ephemeral HTTP MCP & fail-closed URL integrity.

    Exposes ONLY `momo_curator_web_search` and `momo_curator_web_extract` over a per-run loopback
    HTTP MCP server under `McpOnlyPolicy`, guaranteeing every recommended URL passes `url_validator`
    AND was genuinely returned by host search/extract in `discovered_urls`.
    """
    _ = max_rounds  # Kept in signature for RuntimeBackend.run_curator_loop compatibility.
    # Default Interest Reading curation to the fast/light Gemini model on its own isolated 1-slot pool
    # so multi-round web search/extract loops converge fast and never starve Today todos / Morning Briefing.
    resolved_model = model.strip() or DEFAULT_ONESHOT_MODEL
    active_pool = pool or shared_curator_pool(Path(data_dir))
    policy = McpOnlyPolicy(allowed_tools=CURATOR_MCP_TOOLS, allowed_servers=("momo",))

    lock = threading.Lock()
    search_budget = max(1, int(max_search_calls))
    extract_budget = max(1, int(max_extract_calls))
    counts = {"search": 0, "extract": 0}

    def _check_stop() -> None:
        if stop is not None and stop.is_set():
            raise RuntimeError("interest reading generation cancelled")

    def _handle_curator_mcp(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        _check_stop()
        if tool_name == "momo_curator_web_search":
            query = str(args.get("query") or "").strip()
            if not query:
                return {"success": False, "error": "query is required", "results": []}
            try:
                limit = max(1, min(int(args.get("limit") or 6), 8))
            except (TypeError, ValueError):
                limit = 6
            with lock:
                if counts["search"] >= search_budget:
                    return {
                        "success": False,
                        "error": f"Search budget ({search_budget}) exhausted; finalize using already-discovered URLs.",
                        "results": [],
                    }
                counts["search"] += 1
            res = search_fn(query, limit)
            web_items = (res.get("data") or {}).get("web") if isinstance(res, dict) else None
            compact: list[dict[str, Any]] = []
            if isinstance(web_items, list):
                for item in web_items[:limit]:
                    if not isinstance(item, dict):
                        continue
                    u = str(item.get("url") or "").strip()
                    if url_validator(u):
                        with lock:
                            discovered_urls.add(u)
                        compact.append({
                            "title": str(item.get("title") or "")[:200],
                            "url": u,
                            "snippet": str(item.get("description") or item.get("snippet") or "")[:500],
                        })
            payload: dict[str, Any] = {"success": bool(compact), "results": compact}
            if not compact and isinstance(res, dict) and res.get("error"):
                payload["error"] = str(res["error"])[:300]
            return payload

        if tool_name == "momo_curator_web_extract":
            raw_urls = args.get("urls")
            if isinstance(raw_urls, str):
                raw_urls = [raw_urls]
            if not isinstance(raw_urls, list):
                raw_urls = []
            clean_urls = [
                u
                for u in (str(item or "").strip() for item in raw_urls)
                if u and url_validator(u)
            ][:4]
            if not clean_urls:
                return {"results": [], "error": "No valid public URLs supplied"}
            try:
                char_limit = max(500, min(int(args.get("char_limit") or 6000), 12000))
            except (TypeError, ValueError):
                char_limit = 6000
            with lock:
                if counts["extract"] >= extract_budget:
                    return {
                        "results": [],
                        "error": f"Extract budget ({extract_budget}) exhausted; finalize using already-discovered URLs.",
                    }
                counts["extract"] += 1
            res = extract_fn(clean_urls, char_limit)
            entries: list[dict[str, Any]] = []
            for entry in (res.get("results") or []) if isinstance(res, dict) else []:
                if not isinstance(entry, dict):
                    continue
                u = str(entry.get("url") or "").strip()
                err = entry.get("error")
                if u and url_validator(u) and not err:
                    with lock:
                        discovered_urls.add(u)
                content = str(entry.get("content") or "")[:4500]
                entries.append({
                    "url": u,
                    "title": str(entry.get("title") or "")[:200],
                    "content": content,
                    "error": err,
                })
            return {"results": entries}

        raise ValueError(f"Unsupported curator MCP tool: {tool_name}")

    protocol_instructions = (
        f"{system_prompt}\n\n"
        "You have access to two read-only MoMo Host MCP tools:\n"
        f"- `momo_curator_web_search(query, limit=6)`: search the public web for candidate articles (hard budget: at most {search_budget} calls).\n"
        f"- `momo_curator_web_extract(urls, char_limit=6000)`: read full text of up to 4 candidate URLs per call (hard budget: at most {extract_budget} calls).\n"
        "Use these native MCP tools directly to search and verify candidate articles (do NOT use shell or filesystem tools).\n"
        "Be concise and converge quickly: run 2-4 focused searches, batch-extract the best 3-5 candidate URLs in 1-2 calls, and finalize immediately once you have 3-4 verified articles.\n"
        "When ready, output ONLY one raw JSON object (no Markdown fences or extra commentary):\n"
        '{"related_reading": [...], "notes": "..."}\n'
        "Every URL in `related_reading` MUST come verbatim from URLs returned by `momo_curator_web_search` or `momo_curator_web_extract` in this session."
    )

    def _filter_verified(obj: dict[str, Any]) -> str:
        items = obj.get("related_reading")
        if not isinstance(items, list):
            return json.dumps({"related_reading": [], "notes": str(obj.get("notes") or "")}, ensure_ascii=False)
        with lock:
            allowed_urls = set(discovered_urls)
        verified_items = [
            it
            for it in items
            if isinstance(it, dict)
            and (u := str(it.get("url") or "").strip())
            and url_validator(u)
            and u in allowed_urls
        ]
        return json.dumps(
            {"related_reading": verified_items, "notes": str(obj.get("notes") or "")},
            ensure_ascii=False,
        )

    def _run_session(client: AgyAcpClient, sid: str) -> str:
        _check_stop()
        turn = client.prompt(sid, user_prompt, policy=policy, timeout=DEFAULT_CURATOR_TIMEOUT, stop=stop)
        raw_text = turn.text
        for attempt in range(2):
            _check_stop()
            try:
                obj = extract_json_payload(raw_text, prefer_object=True)
                if isinstance(obj, dict) and isinstance(obj.get("related_reading"), list):
                    return _filter_verified(obj)
                err_hint = "JSON object must include a 'related_reading' array"
            except ValueError as exc:
                err_hint = str(exc)
            if attempt == 0:
                repair = client.prompt(
                    sid,
                    (
                        f"Your previous output was malformed ({err_hint}). "
                        'Output ONLY one raw JSON object: {"related_reading": [...], "notes": "..."} '
                        "using ONLY verified URLs already returned by your MCP tool calls."
                    ),
                    policy=policy,
                    timeout=60.0,
                    stop=stop,
                )
                raw_text = repair.text
        return json.dumps({"related_reading": [], "notes": ""}, ensure_ascii=False)

    with EphemeralMcpHttpServer(
        name="momo",
        tool_specs=CURATOR_MCP_TOOL_SPECS,
        call_tool=_handle_curator_mcp,
        server_name="momo-curator-mcp",
    ) as mcp_server:
        return active_pool.run_ephemeral(
            _run_session,
            system_prompt_append=protocol_instructions,
            model=resolved_model,
            mcp_servers=[mcp_server.mcp_server_config()],
            acquire_timeout=DEFAULT_CURATOR_TIMEOUT,
            stop=stop,
        )
