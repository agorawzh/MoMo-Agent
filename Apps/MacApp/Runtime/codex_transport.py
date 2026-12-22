"""Native MoMo OpenAI Codex wire headers, env-only keepalive HTTP client, and Responses adapter.

Provides:
- `normalize_proxy_env_vars`: sanitizes bracketed IPv6 `NO_PROXY` entries (`[::1]`) and proxy
  schemes (`socks://`, scheme-less `host:port`) so `httpx 0.28+` never crashes with `InvalidURL`.
- `apply_required_codex_headers`: ChatGPT-Account-ID, data residency, and originator headers.
- `build_keepalive_http_client`: env-only proxy + NO_PROXY handling (bypassing macOS _scproxy
  while keeping SSL_CERT_FILE/SSL_CERT_DIR support), process-shared keepalive transports, and
  optional Python 3.14 stdlib zstd request compression.
- `CodexCompletionsAdapter`: translates OpenAI `chat.completions.create()` calls (messages +
  function tools) onto `client.responses.create(..., store=False, stream=True)` for the ChatGPT
  Codex backend, preserving structured failure metadata for `provider_notice`.
"""
from __future__ import annotations

import atexit
import base64
from contextlib import suppress
import ipaddress
import json
import os
import threading
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
_SHARED_TRANSPORTS_LOCK = threading.Lock()
_SHARED_TRANSPORTS: dict[tuple[Any, ...], Any] = {}
_SHARED_TRANSPORTS_MAX = 16


def normalize_proxy_url(raw: str) -> str:
    """Normalize proxy env URLs so httpx accepts `socks://` and scheme-less `host:port` values."""
    value = str(raw or "").strip()
    if not value:
        return ""
    if value.lower().startswith("socks://"):
        return "socks5://" + value[len("socks://") :]
    if "://" not in value:
        return "http://" + value
    return value


def _sanitize_no_proxy_entry(raw_entry: str) -> str:
    entry = raw_entry.strip()
    if not entry:
        return ""
    # httpx 0.28 raises InvalidURL on bracketed IPv6 in NO_PROXY (e.g. `[::1]` or `[::1]/128`
    # injected by Clash Verge / mihomo). Unwrap brackets when there is no explicit `:port`.
    if entry.startswith("[") and "]" in entry:
        end = entry.find("]")
        inner = entry[1:end]
        rest = entry[end + 1 :]
        if not rest or rest.startswith("/"):
            return inner + rest
    return entry


def normalize_proxy_env_vars() -> None:
    """Sanitize bracketed IPv6 `NO_PROXY` entries and proxy URL schemes in process env vars.

    Note: `httpx 0.28.1` still rejects IPv6 CIDRs/ports inside `NO_PROXY` when reading env vars
    automatically; native clients pass explicit `proxy=` or `transport=` via `get_proxy_for_base_url`.
    """
    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key)
        if not raw or "[" not in raw:
            continue
        cleaned = ",".join(part for item in raw.split(",") if (part := _sanitize_no_proxy_entry(item)))
        if cleaned != raw:
            os.environ[key] = cleaned
    for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        raw = os.environ.get(key)
        if not raw:
            continue
        fixed = normalize_proxy_url(raw)
        if fixed != raw:
            os.environ[key] = fixed


def is_official_codex_base_url(base_url: str) -> bool:
    """Identify OpenAI's official ChatGPT Codex endpoint without matching custom proxies."""
    try:
        parsed = urlparse(str(base_url or ""))
        path = parsed.path.rstrip("/")
        return (
            parsed.scheme == "https"
            and parsed.hostname == "chatgpt.com"
            and parsed.port in (None, 443)
            and (path == "/backend-api/codex" or path.startswith("/backend-api/codex/"))
        )
    except (TypeError, ValueError):
        return False


def codex_account_headers(access_token: str) -> dict[str, str]:
    """Derive ChatGPT workspace and data-residency headers from a Codex OAuth JWT."""
    headers: dict[str, str] = {}
    if not isinstance(access_token, str) or not access_token.strip():
        return headers
    parts = access_token.split(".")
    if len(parts) < 2:
        return headers
    try:
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return headers
    auth = claims.get("https://api.openai.com/auth") if isinstance(claims, dict) else None
    if not isinstance(auth, dict):
        return headers
    acct_id = auth.get("chatgpt_account_id")
    if isinstance(acct_id, str) and acct_id.strip():
        headers["ChatGPT-Account-ID"] = acct_id.strip()
    residency = auth.get("chatgpt_data_residency") or auth.get("chatgpt_compute_residency")
    if isinstance(residency, str) and residency.strip():
        headers["x-openai-internal-codex-residency"] = residency.strip()
    return headers


def apply_required_codex_headers(client_kwargs: dict[str, Any], *, access_token: str, base_url: str) -> None:
    """Attach required Codex harness identity and JWT account headers for the official endpoint."""
    if not is_official_codex_base_url(base_url):
        return
    required = {
        "User-Agent": "MoMoAgent/1.0",
        "originator": "momo-agent",
        **codex_account_headers(access_token),
    }
    required_lower = {k.lower() for k in required}
    existing = client_kwargs.get("default_headers") or {}
    client_kwargs["default_headers"] = {
        **{k: v for k, v in existing.items() if str(k).lower() not in required_lower},
        **required,
    }


def _host_matches_no_proxy(hostname: str, port: int | None, no_proxy: str) -> bool:
    if not no_proxy or not hostname:
        return False
    host = hostname.strip("[]").lower()
    host_ip = None
    with suppress(ValueError):
        host_ip = ipaddress.ip_address(host)
    for raw_entry in no_proxy.split(","):
        entry = _sanitize_no_proxy_entry(raw_entry).lower()
        if not entry:
            continue
        if entry == "*":
            return True
        if "/" in entry and host_ip is not None:
            with suppress(ValueError):
                if host_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            continue
        entry_host = entry
        entry_port: int | None = None
        if entry.startswith("["):
            end = entry.find("]")
            if end != -1:
                entry_host = entry[1:end]
                rest = entry[end + 1 :]
                if rest.startswith(":") and rest[1:].isdigit():
                    entry_port = int(rest[1:])
        elif entry.count(":") == 1:
            h, p = entry.rsplit(":", 1)
            if p.isdigit():
                entry_host, entry_port = h, int(p)
        if entry_port is not None and port is not None and entry_port != port:
            continue
        suffix = entry_host.lstrip("*").lstrip(".")
        if not suffix:
            continue
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


def get_proxy_for_base_url(base_url: str) -> str | None:
    parsed = urlparse(str(base_url or "https://chatgpt.com"))
    scheme = (parsed.scheme or "https").lower()
    hostname = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if _host_matches_no_proxy(hostname, port, no_proxy):
        return None
    if scheme == "https":
        keys = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    else:
        keys = ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    for key in keys:
        value = normalize_proxy_url(os.environ.get(key, ""))
        if value:
            return value
    return None


_get_proxy_for_base_url = get_proxy_for_base_url


def _codex_request_compression_hooks(base_url: str, *, async_mode: bool = False) -> dict[str, list[Any]] | None:
    if not is_official_codex_base_url(base_url):
        return None
    try:
        from compression import zstd
        import httpx
    except ImportError:
        return None

    def compress(request: httpx.Request) -> None:
        if (
            request.method != "POST"
            or not request.url.path.endswith("/responses")
            or "content-encoding" in request.headers
        ):
            return
        body = zstd.compress(request.read())
        request.stream = httpx.ByteStream(body)
        request._content = body
        request.headers["Content-Encoding"] = "zstd"
        request.headers["Content-Length"] = str(len(body))

    if not async_mode:
        return {"request": [compress]}

    async def compress_async(request: httpx.Request) -> None:
        compress(request)

    return {"request": [compress_async]}


def _shared_transport_view_cls():
    import httpx

    class _SharedTransportView(httpx.BaseTransport):
        def __init__(self, inner: httpx.HTTPTransport) -> None:
            self._inner = inner

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return self._inner.handle_request(request)

        def close(self) -> None:
            # Shared pool stays open across individual OpenAI client lifetimes.
            return

    return _SharedTransportView


def close_shared_transports() -> int:
    with _SHARED_TRANSPORTS_LOCK:
        transports = list(_SHARED_TRANSPORTS.values())
        _SHARED_TRANSPORTS.clear()
    for transport in transports:
        with suppress(Exception):
            transport.close()
    return len(transports)


atexit.register(close_shared_transports)


def build_keepalive_http_client(base_url: str = "", *, async_mode: bool = False, verify: Any = True) -> Any:
    """Create an httpx client with env-only proxy routing, keepalive pooling, and Codex zstd compression."""
    try:
        import httpx

        normalize_proxy_env_vars()
        proxy = _get_proxy_for_base_url(base_url)
        limits = httpx.Limits(max_keepalive_connections=20, max_connections=100, keepalive_expiry=20.0)
        timeout = httpx.Timeout(connect=15.0, read=None, write=15.0, pool=10.0)
        hooks = _codex_request_compression_hooks(base_url, async_mode=async_mode) or {}

        if proxy is not None:
            client_cls = httpx.AsyncClient if async_mode else httpx.Client
            return client_cls(limits=limits, timeout=timeout, proxy=proxy, verify=verify, event_hooks=hooks)

        if async_mode:
            mounts = {
                "http://": httpx.AsyncHTTPTransport(verify=verify, limits=limits),
                "https://": httpx.AsyncHTTPTransport(verify=verify, limits=limits),
            }
            # Passing explicit `transport=` suppresses httpx's trust_env proxy lookup (_scproxy)
            # while keeping `trust_env=True` for SSL_CERT_FILE/SSL_CERT_DIR.
            return httpx.AsyncClient(
                limits=limits,
                timeout=timeout,
                transport=mounts["https://"],
                mounts=mounts,
                verify=verify,
                event_hooks=hooks,
            )

        verify_key: Any = verify if isinstance(verify, (bool, str)) else ("id", id(verify))
        view_cls = _shared_transport_view_cls()
        direct_limits = httpx.Limits(max_keepalive_connections=50, max_connections=1000, keepalive_expiry=20.0)
        mounts: dict[str, Any] = {}
        for scheme in ("http", "https"):
            key = (scheme, verify_key)
            cached = True
            with _SHARED_TRANSPORTS_LOCK:
                shared = _SHARED_TRANSPORTS.get(key)
                if shared is None:
                    shared = httpx.HTTPTransport(verify=verify, limits=direct_limits)
                    if len(_SHARED_TRANSPORTS) < _SHARED_TRANSPORTS_MAX:
                        _SHARED_TRANSPORTS[key] = shared
                    else:
                        cached = False
            # Wrap only pool-owned transports with no-op close; uncached transports close with their client.
            mounts[f"{scheme}://"] = view_cls(shared) if cached else shared
        return httpx.Client(
            limits=limits,
            timeout=timeout,
            transport=mounts["https://"],
            mounts=mounts,
            event_hooks=hooks,
        )
    except Exception:
        return None


def _typed_message_item(role: str, content: Any) -> dict[str, Any]:
    part_type = "output_text" if role == "assistant" else "input_text"
    if isinstance(content, list):
        parts: list[dict[str, Any]] = []
        for item in content:
            if isinstance(item, dict):
                itype = item.get("type")
                if itype in ("text", "input_text", "output_text"):
                    parts.append({"type": part_type, "text": str(item.get("text") or "")})
                elif itype == "image_url" and role != "assistant":
                    img = item.get("image_url")
                    url = img.get("url", "") if isinstance(img, dict) else str(img or "")
                    if url:
                        parts.append({"type": "input_image", "image_url": url})
                else:
                    parts.append(item)
            elif isinstance(item, str):
                parts.append({"type": part_type, "text": item})
        if not parts:
            parts = [{"type": part_type, "text": ""}]
        return {"type": "message", "role": role, "content": parts}
    return {"type": "message", "role": role, "content": [{"type": part_type, "text": str(content or "")}]}


def _extract_system_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "") if isinstance(item, dict) else str(item or "")
            for item in content
        ]
        return "\n".join(p for p in parts if p.strip()).strip()
    return str(content or "").strip()


def _chat_messages_to_responses_input(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    instructions_parts: list[str] = []
    items: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role == "system":
            sys_text = _extract_system_text(content)
            if sys_text:
                instructions_parts.append(sys_text)
            continue
        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip() or "call_0"
            output = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            items.append({"type": "function_call_output", "call_id": call_id, "output": output})
            continue
        if role == "assistant":
            if content:
                if isinstance(content, str) and content.strip():
                    items.append(_typed_message_item("assistant", content))
                elif isinstance(content, list):
                    items.append(_typed_message_item("assistant", content))
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                raw_args = fn.get("arguments", "{}")
                args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
                items.append({
                    "type": "function_call",
                    "call_id": str(tc.get("id") or "call_0"),
                    "name": str(fn.get("name") or ""),
                    "arguments": args_str,
                })
            continue
        items.append(_typed_message_item("user", content))
    instructions = "\n\n".join(instructions_parts).strip() or "You are a helpful assistant."
    return instructions, items or [_typed_message_item("user", "")]


def _openai_tools_to_responses(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        converted.append({
            "type": "function",
            "name": name,
            "description": str(fn.get("description") or ""),
            "strict": False,
            "parameters": params,
        })
    return converted


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _extract_usage(resp: Any) -> Any:
    raw = _field(resp, "usage")
    if not raw:
        return None
    prompt = int(_field(raw, "input_tokens", 0) or 0)
    completion = int(_field(raw, "output_tokens", 0) or 0)
    total = int(_field(raw, "total_tokens", 0) or (prompt + completion))
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)


def _extract_message_text(item: Any) -> list[str]:
    parts: list[str] = []
    for block in _field(item, "content") or []:
        if _field(block, "type") in ("output_text", "text"):
            txt = _field(block, "text")
            if isinstance(txt, str) and txt:
                parts.append(txt)
    return parts


def _consume_responses_stream(event_stream: Any) -> tuple[list[str], list[Any], Any, str]:
    from provider_notice import check_stream_failure

    delta_text_parts: list[str] = []
    done_text_parts: list[str] = []
    completed_text_parts: list[str] = []
    fallback_output_text = ""
    pending_calls: dict[str, dict[str, str]] = {}
    ordered_call_keys: list[str] = []
    completed_calls: list[Any] = []
    seen_call_ids: set[str] = set()
    usage: Any = None
    status = ""
    saw_terminal = False

    def _record_tool_call(call_id: str, name: str, arguments: str) -> None:
        cid = call_id or f"call_{len(completed_calls)}"
        if cid in seen_call_ids or not name:
            return
        seen_call_ids.add(cid)
        completed_calls.append(
            SimpleNamespace(
                id=cid,
                type="function",
                function=SimpleNamespace(name=name, arguments=arguments or "{}"),
            )
        )

    def _pending_args_for(item_id: str, call_id: str) -> str:
        for lookup in (item_id, call_id):
            if lookup and lookup in pending_calls and pending_calls[lookup]["arguments"]:
                return pending_calls[lookup]["arguments"]
        for entry in pending_calls.values():
            if call_id and entry["call_id"] == call_id and entry["arguments"]:
                return entry["arguments"]
        return ""

    for event in event_stream:
        check_stream_failure(event)
        etype = str(_field(event, "type") or "")
        if etype == "response.output_text.delta":
            delta = _field(event, "delta")
            if isinstance(delta, str) and delta:
                delta_text_parts.append(delta)
        elif etype == "response.output_item.added":
            item = _field(event, "item")
            if _field(item, "type") == "function_call":
                key = str(_field(item, "id") or _field(item, "call_id") or _field(event, "output_index", len(ordered_call_keys)))
                pending_calls[key] = {
                    "call_id": str(_field(item, "call_id") or _field(item, "id") or key),
                    "name": str(_field(item, "name") or ""),
                    "arguments": str(_field(item, "arguments") or ""),
                }
                if key not in ordered_call_keys:
                    ordered_call_keys.append(key)
        elif etype == "response.function_call_arguments.delta":
            key = str(_field(event, "item_id") or _field(event, "output_index", ""))
            delta = _field(event, "delta")
            if key in pending_calls and isinstance(delta, str):
                pending_calls[key]["arguments"] += delta
        elif etype == "response.function_call_arguments.done":
            key = str(_field(event, "item_id") or _field(event, "output_index", ""))
            args = _field(event, "arguments")
            if key in pending_calls and isinstance(args, str) and args:
                pending_calls[key]["arguments"] = args
        elif etype == "response.output_item.done":
            item = _field(event, "item")
            itype = _field(item, "type")
            if itype == "function_call":
                item_id = str(_field(item, "id") or "")
                call_id = str(_field(item, "call_id") or item_id)
                name = str(_field(item, "name") or "")
                raw_args = str(_field(item, "arguments") or "")
                args = raw_args or _pending_args_for(item_id, call_id) or "{}"
                _record_tool_call(call_id, name, args)
            elif itype == "message":
                done_text_parts.extend(_extract_message_text(item))
        elif etype in ("response.completed", "response.incomplete"):
            saw_terminal = True
            resp = _field(event, "response")
            usage = _extract_usage(resp) or usage
            status = str(_field(resp, "status") or ("incomplete" if etype == "response.incomplete" else "completed"))
            output_text = _field(resp, "output_text")
            if isinstance(output_text, str) and output_text:
                fallback_output_text = output_text
            for item in _field(resp, "output") or []:
                itype = _field(item, "type")
                if itype == "function_call":
                    item_id = str(_field(item, "id") or "")
                    call_id = str(_field(item, "call_id") or item_id)
                    raw_args = str(_field(item, "arguments") or "")
                    args = raw_args or _pending_args_for(item_id, call_id) or "{}"
                    _record_tool_call(call_id, str(_field(item, "name") or ""), args)
                elif itype == "message":
                    completed_text_parts.extend(_extract_message_text(item))

    if not saw_terminal:
        raise RuntimeError("Codex Responses stream ended before response.completed.")

    for key in ordered_call_keys:
        entry = pending_calls[key]
        _record_tool_call(entry["call_id"], entry["name"], entry["arguments"])

    text_parts = delta_text_parts or done_text_parts or completed_text_parts or (
        [fallback_output_text] if fallback_output_text else []
    )
    if completed_calls:
        finish_reason = "tool_calls"
    elif status == "incomplete":
        finish_reason = "length"
    else:
        finish_reason = "stop"
    return text_parts, completed_calls, usage, finish_reason


class CodexCompletionsAdapter:
    """Drop-in shim routing chat.completions.create() kwargs through Codex Responses streaming."""

    def __init__(self, real_client: Any, model: str) -> None:
        self._client = real_client
        self._model = model

    def create(self, **kwargs: Any) -> Any:
        model = str(kwargs.get("model") or self._model)
        instructions, input_items = _chat_messages_to_responses_input(kwargs.get("messages") or [])
        resp_kwargs: dict[str, Any] = {
            "model": model,
            "instructions": instructions,
            "input": input_items,
            "store": False,
            "stream": True,
        }
        wire_tools = _openai_tools_to_responses(kwargs.get("tools"))
        if wire_tools:
            resp_kwargs["tools"] = wire_tools
        timeout = kwargs.get("timeout")
        if timeout is not None:
            resp_kwargs["timeout"] = timeout
        if isinstance(kwargs.get("extra_headers"), dict) and kwargs["extra_headers"]:
            resp_kwargs["extra_headers"] = dict(kwargs["extra_headers"])

        timed_out = threading.Event()
        active_stream: list[Any] = []
        timer: threading.Timer | None = None
        if isinstance(timeout, (int, float)) and timeout > 0:
            def _abort() -> None:
                timed_out.set()
                for stream in list(active_stream):
                    with suppress(Exception):
                        stream.close()

            timer = threading.Timer(float(timeout), _abort)
            timer.daemon = True
            timer.start()

        try:
            event_stream = self._client.responses.create(**resp_kwargs)
            active_stream.append(event_stream)
            if timed_out.is_set():
                with suppress(Exception):
                    event_stream.close()
                raise TimeoutError(f"Codex Responses request timed out after {timeout}s")
            try:
                if hasattr(event_stream, "output"):
                    synthetic_type = (
                        "response.failed"
                        if (_field(event_stream, "status") == "failed" or _field(event_stream, "error"))
                        else "response.completed"
                    )
                    text_parts, tool_calls, usage, finish_reason = _consume_responses_stream(
                        [SimpleNamespace(type=synthetic_type, response=event_stream)]
                    )
                else:
                    text_parts, tool_calls, usage, finish_reason = _consume_responses_stream(event_stream)
            finally:
                with suppress(Exception):
                    event_stream.close()
            if timed_out.is_set():
                raise TimeoutError(f"Codex Responses request timed out after {timeout}s")
        except Exception as exc:
            if timed_out.is_set():
                raise TimeoutError(f"Codex Responses request timed out after {timeout}s") from exc
            raise
        finally:
            if timer is not None:
                timer.cancel()

        message = SimpleNamespace(
            role="assistant",
            content="".join(text_parts).strip() or None,
            tool_calls=tool_calls or None,
        )
        choice = SimpleNamespace(index=0, message=message, finish_reason=finish_reason)
        return SimpleNamespace(choices=[choice], model=model, usage=usage)
