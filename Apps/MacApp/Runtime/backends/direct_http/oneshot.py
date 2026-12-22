"""Consolidated direct-HTTP OpenAI / Codex / Anthropic oneshot and bounded tool-loop runner.

Preserves exact behavior for existing Codex OAuth, Claude OAuth, and Custom API providers.
"""
from __future__ import annotations

from collections.abc import Callable
import concurrent.futures
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any
import urllib.parse

from backends.protocols import OneshotRequest, OneshotResponse
from llm_usage_ledger import record_llm_usage, record_response_usage
from runtime_logging import safe_endpoint_host

log = logging.getLogger("momo.direct_http")


def _str_attr(obj: Any, attr: str) -> str:
    val = getattr(obj, attr, None)
    return val.strip() if isinstance(val, str) else ""


def _is_timeout_exc(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()


def _resolve_wire_api(llm: dict[str, Any], provider: str) -> str:
    explicit = str(llm.get("wire_api") or "").strip().lower()
    if explicit:
        return explicit
    if provider == "openai-codex":
        return "openai-codex-responses"
    if provider == "anthropic":
        return "anthropic-messages"
    return "openai-completions"


def _usage(response) -> dict[str, int] | None:
    """Normalize optional provider usage. OpenAI total_tokens already includes cache hits."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    total = getattr(usage, "total_tokens", None)
    if not isinstance(total, int):
        total = sum(getattr(usage, name, 0) or 0 for name in (
            "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
        ))
    return {"total_tokens": total} if isinstance(total, int) and total > 0 else None


def run_direct_http_oneshot(
    data_dir: Path,
    request: OneshotRequest,
) -> OneshotResponse:
    """Execute a single-turn completion via Codex Responses, Anthropic Messages, or OpenAI Chat Completions."""
    from provider_notice import (
        background_provider_request,
        check_stream_failure,
        provider_scope,
        require_background_provider,
    )
    from superagent_runtime import resolve_superagent_llm

    data = Path(data_dir)
    llm = resolve_superagent_llm(data)
    provider = llm["dsh_provider"]
    scope = provider_scope(data, provider, base_url=llm["base_url"])
    require_background_provider(data, scope)
    model_id = request.model or llm["model_id"]
    timeout = float(request.timeout_seconds or 90.0)
    instructions = request.instructions or request.system_prompt or "Follow the user prompt accurately."
    endpoint_host = safe_endpoint_host(llm.get("base_url")) or "-"
    wire_api = _resolve_wire_api(llm, provider)
    usage_source = request.usage_source or "oneshot"
    t0 = time.monotonic()

    try:
        return _execute_direct_http_oneshot(
            data=data,
            llm=llm,
            provider=provider,
            scope=scope,
            model_id=model_id,
            wire_api=wire_api,
            usage_source=usage_source,
            timeout=timeout,
            instructions=instructions,
            request=request,
            background_provider_request=background_provider_request,
            check_stream_failure=check_stream_failure,
        )
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        http_status = getattr(exc, "status_code", None)
        if http_status is None:
            resp_obj = getattr(exc, "response", None)
            http_status = getattr(resp_obj, "status_code", None)
        record_llm_usage(
            data,
            source=usage_source,
            model=model_id,
            wire_api=wire_api,
            calls=1,
            timeout=_is_timeout_exc(exc),
            error=True,
        )
        log.warning(
            "llm.oneshot_failed provider=%s model=%s host=%s status=%s elapsed_ms=%d error_type=%s detail=%s",
            provider,
            model_id,
            endpoint_host,
            http_status if http_status is not None else "-",
            elapsed_ms,
            type(exc).__name__,
            str(exc)[:240],
        )
        raise


def _execute_direct_http_oneshot(
    *,
    data: Path,
    llm: dict[str, Any],
    provider: str,
    scope: str,
    model_id: str,
    wire_api: str,
    usage_source: str,
    timeout: float,
    instructions: str,
    request: OneshotRequest,
    background_provider_request: Any,
    check_stream_failure: Any,
) -> OneshotResponse:

    if provider == "openai-codex":
        from openai import OpenAI
        from codex_transport import apply_required_codex_headers, build_keepalive_http_client

        token = llm["env"]["MOMO_LLM_API_KEY"]
        kwargs: dict[str, Any] = dict(api_key=token, base_url=llm["base_url"], timeout=timeout, max_retries=0)
        transport = build_keepalive_http_client(base_url=llm["base_url"])
        if transport is not None:
            kwargs["http_client"] = transport
        apply_required_codex_headers(kwargs, access_token=token, base_url=llm["base_url"])
        create_kwargs: dict[str, Any] = dict(
            model=model_id,
            instructions=instructions,
            input=[{"role": "user", "content": request.prompt}],
            store=False,
            stream=True,
        )
        if request.reasoning_effort:
            create_kwargs["reasoning"] = {"effort": request.reasoning_effort}
        with background_provider_request(data, scope), OpenAI(**kwargs) as client:
            with client.responses.create(**create_kwargs) as stream:
                chunks: list[str] = []
                usage = None
                completed_resp = None
                finish_reason = ""
                for event in stream:
                    if request.stop is not None and request.stop.is_set():
                        raise InterruptedError("cancelled")
                    check_stream_failure(event)
                    if event.type in ("response.completed", "response.incomplete"):
                        completed_resp = event.response
                        usage = _usage(completed_resp)
                        inc = getattr(completed_resp, "incomplete_details", None)
                        inc_reason = _str_attr(inc, "reason")
                        if inc_reason == "max_output_tokens":
                            finish_reason = "length"
                        else:
                            finish_reason = _str_attr(completed_resp, "status")
                    if event.type == "response.output_text.delta":
                        chunks.append(event.delta)
                record_response_usage(
                    data,
                    source=usage_source,
                    model=model_id,
                    wire_api=wire_api,
                    response=completed_resp,
                )
                return OneshotResponse(
                    text="".join(chunks).strip(),
                    model=model_id,
                    usage=usage,
                    finish_reason=finish_reason,
                )

    if provider == "anthropic" or wire_api == "anthropic-messages":
        from anthropic_transport import build_anthropic_client, build_anthropic_kwargs, is_oauth_token
        from model_catalog import normalize_anthropic_base_url

        token = llm["env"].get("ANTHROPIC_OAUTH_TOKEN") or llm["env"]["MOMO_LLM_API_KEY"]
        anthropic_base = normalize_anthropic_base_url(str(llm.get("base_url") or "")) or llm["base_url"]
        messages: list[dict[str, Any]] = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": request.prompt})
        kwargs = build_anthropic_kwargs(
            model=model_id,
            messages=messages,
            tools=None,
            max_tokens=int(request.max_tokens or 4096),
            reasoning_config={"enabled": False},
            is_oauth=is_oauth_token(token),
            base_url=anthropic_base,
        )
        with background_provider_request(data, scope), build_anthropic_client(token, anthropic_base, timeout=timeout) as client:
            resp = client.messages.create(**kwargs)
        record_response_usage(
            data,
            source=usage_source,
            model=model_id,
            wire_api="anthropic-messages",
            response=resp,
        )
        text = "".join(
            t for block in resp.content
            if getattr(block, "type", None) != "thinking"
            and isinstance((t := getattr(block, "text", None)), str)
        ).strip()
        return OneshotResponse(
            text=text,
            model=model_id,
            usage=_usage(resp),
            finish_reason=_str_attr(resp, "stop_reason"),
        )

    from openai import OpenAI

    messages = []
    if request.system_prompt:
        messages.append({"role": "system", "content": request.system_prompt})
    messages.append({"role": "user", "content": request.prompt})
    host = (urllib.parse.urlsplit(str(llm.get("base_url") or "")).hostname or "").lower()
    provider_cfg = (llm.get("providers_config") or {}).get(provider) or {}
    compat = provider_cfg.get("compat") if isinstance(provider_cfg, dict) else {}
    chat_kwargs: dict[str, Any] = dict(model=model_id, messages=messages)
    if isinstance(request.max_tokens, int) and not isinstance(request.max_tokens, bool) and request.max_tokens > 0:
        chat_kwargs["max_tokens"] = request.max_tokens
    if request.reasoning_effort and (
        host == "api.openai.com"
        or (isinstance(compat, dict) and compat.get("supportsReasoningEffort") is True)
    ):
        chat_kwargs["reasoning_effort"] = request.reasoning_effort
    with background_provider_request(data, scope), OpenAI(
        api_key=llm["env"]["MOMO_LLM_API_KEY"],
        base_url=llm["base_url"],
        timeout=timeout,
        max_retries=0,
    ) as client:
        resp = client.chat.completions.create(**chat_kwargs)
        record_response_usage(
            data,
            source=usage_source,
            model=model_id,
            wire_api=wire_api,
            response=resp,
        )
        choice = resp.choices[0]
        return OneshotResponse(
            text=(choice.message.content or "").strip(),
            model=model_id,
            usage=_usage(resp),
            finish_reason=_str_attr(choice, "finish_reason"),
        )


def run_direct_http_curator_loop(
    data_dir: Path,
    system_prompt: str,
    user_prompt: str,
    *,
    tools: list[dict[str, Any]],
    search_fn: Callable[[str, int], dict[str, Any]],
    extract_fn: Callable[[list[str], int], dict[str, Any]],
    discovered_urls: set[str],
    url_validator: Callable[[str], bool],
    max_rounds: int = 6,
    stop: threading.Event | None = None,
) -> str:
    """Bounded multi-turn direct-HTTP tool loop for Today Interest Reading curation."""
    from provider_notice import background_provider_request, provider_scope, require_background_provider
    from superagent_runtime import resolve_superagent_llm

    data = Path(data_dir)
    llm = resolve_superagent_llm(data)
    provider = llm["dsh_provider"]
    scope = provider_scope(data, provider, base_url=llm["base_url"])
    require_background_provider(data, scope)
    model_id = llm["model_id"]

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    def run_single_tool(name: str, raw_args: Any) -> str:
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except Exception:
                args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}

        clean_name = name[5:] if name.startswith("mcp__") else name
        try:
            if clean_name == "web_search":
                query = str(args.get("query") or "").strip()
                limit = int(args.get("limit") or 6)
                res = search_fn(query, limit)
                web_items = (res.get("data") or {}).get("web") if isinstance(res, dict) else None
                compact: list[dict[str, Any]] = []
                if isinstance(web_items, list):
                    for item in web_items[:limit]:
                        if not isinstance(item, dict):
                            continue
                        u = str(item.get("url") or "").strip()
                        if url_validator(u):
                            discovered_urls.add(u)
                            compact.append({
                                "title": str(item.get("title") or "")[:200],
                                "url": u,
                                "snippet": str(item.get("description") or item.get("snippet") or "")[:500],
                            })
                payload: dict[str, Any] = {"success": bool(compact), "results": compact}
                if not compact and isinstance(res, dict) and res.get("error"):
                    payload["error"] = str(res["error"])[:300]
                return json.dumps(payload, ensure_ascii=False)

            if clean_name == "web_extract":
                urls = args.get("urls") or []
                if isinstance(urls, str):
                    urls = [urls]
                char_limit = int(args.get("char_limit") or 6000)
                res = extract_fn([str(u) for u in urls], char_limit)
                out_entries: list[dict[str, Any]] = []
                for entry in (res.get("results") or []) if isinstance(res, dict) else []:
                    if not isinstance(entry, dict):
                        continue
                    u = str(entry.get("url") or "").strip()
                    if url_validator(u):
                        discovered_urls.add(u)
                    content = str(entry.get("content") or "")
                    if len(content) > 4500:
                        content = content[:4500] + "\n...[truncated]"
                    out_entries.append({
                        "url": u,
                        "title": str(entry.get("title") or "")[:200],
                        "content": content,
                        "error": entry.get("error"),
                    })
                return json.dumps({"results": out_entries}, ensure_ascii=False)

            return json.dumps({"error": f"Unknown tool: {clean_name}"}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)

    def run_tools_parallel(calls: list[tuple[str, str, Any]]) -> list[tuple[str, str, str]]:
        if len(calls) == 1:
            cid, cname, cargs = calls[0]
            return [(cid, cname, run_single_tool(cname, cargs))]
        ordered: list[tuple[str, str, str] | None] = [None] * len(calls)
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(calls))) as pool:
            fmap = {
                pool.submit(run_single_tool, cname, cargs): (idx, cid, cname)
                for idx, (cid, cname, cargs) in enumerate(calls)
            }
            for fut in concurrent.futures.as_completed(fmap):
                idx, cid, cname = fmap[fut]
                ordered[idx] = (cid, cname, fut.result())
        return [x for x in ordered if x is not None]

    def check_stop() -> None:
        require_background_provider(data, scope)
        if stop is not None and stop.is_set():
            raise RuntimeError("interest reading generation cancelled")

    wire_api = str(llm.get("wire_api") or "").strip().lower()
    if provider == "anthropic" or wire_api == "anthropic-messages":
        from anthropic_transport import (
            build_anthropic_client,
            build_anthropic_kwargs,
            create_anthropic_message,
            is_oauth_token,
        )
        from model_catalog import normalize_anthropic_base_url

        token = llm["env"].get("ANTHROPIC_OAUTH_TOKEN") or llm["env"]["MOMO_LLM_API_KEY"]
        anthropic_base = normalize_anthropic_base_url(str(llm.get("base_url") or "")) or llm["base_url"]
        is_oauth = is_oauth_token(token)
        with background_provider_request(data, scope), build_anthropic_client(token, anthropic_base, timeout=90) as client:
            for round_idx in range(max_rounds):
                check_stop()
                tools_for_turn = tools if round_idx < max_rounds - 1 else None
                kwargs = build_anthropic_kwargs(
                    model=model_id,
                    messages=messages,
                    tools=tools_for_turn,
                    max_tokens=4096,
                    reasoning_config={"enabled": False},
                    is_oauth=is_oauth,
                    base_url=anthropic_base,
                )
                resp = create_anthropic_message(client, kwargs)
                record_response_usage(
                    data,
                    source="curator",
                    model=model_id,
                    wire_api="anthropic-messages",
                    response=resp,
                )
                text_blocks = [getattr(b, "text", "") for b in resp.content if getattr(b, "type", None) == "text"]
                tool_uses = [b for b in resp.content if getattr(b, "type", None) == "tool_use"]
                if not tool_uses or round_idx == max_rounds - 1:
                    return "".join(text_blocks).strip()
                messages.append({
                    "role": "assistant",
                    "content": "".join(text_blocks) or None,
                    "tool_calls": [
                        {
                            "id": b.id,
                            "type": "function",
                            "function": {
                                "name": b.name[5:] if b.name.startswith("mcp__") else b.name,
                                "arguments": json.dumps(getattr(b, "input", {}) or {}, ensure_ascii=False),
                            },
                        }
                        for b in tool_uses
                    ],
                })
                batch = [(b.id, b.name, getattr(b, "input", {}) or {}) for b in tool_uses]
                for cid, cname, result_str in run_tools_parallel(batch):
                    messages.append({
                        "role": "tool",
                        "tool_call_id": cid,
                        "name": cname[5:] if cname.startswith("mcp__") else cname,
                        "content": result_str,
                    })
            return ""

    from openai import OpenAI

    if provider == "openai-codex":
        from codex_transport import apply_required_codex_headers, build_keepalive_http_client

        token = llm["env"]["MOMO_LLM_API_KEY"]
        client_kwargs: dict[str, Any] = dict(api_key=token, base_url=llm["base_url"], timeout=90, max_retries=0)
        transport = build_keepalive_http_client(base_url=llm["base_url"])
        if transport is not None:
            client_kwargs["http_client"] = transport
        apply_required_codex_headers(client_kwargs, access_token=token, base_url=llm["base_url"])
        client_ctx = OpenAI(**client_kwargs)
    else:
        client_ctx = OpenAI(api_key=llm["env"]["MOMO_LLM_API_KEY"], base_url=llm["base_url"], timeout=90, max_retries=0)

    use_responses_api = (
        provider == "openai-codex"
        or (urllib.parse.urlsplit(str(llm.get("base_url") or "")).hostname or "").lower() == "api.openai.com"
    )
    with background_provider_request(data, scope), client_ctx as client:
        if use_responses_api:
            from codex_transport import CodexCompletionsAdapter

            completions = CodexCompletionsAdapter(client, model_id)
        else:
            completions = client.chat.completions

        for round_idx in range(max_rounds):
            check_stop()
            tools_for_turn = tools if round_idx < max_rounds - 1 else None
            create_kwargs: dict[str, Any] = dict(model=model_id, messages=messages, timeout=90)
            if tools_for_turn:
                create_kwargs["tools"] = tools_for_turn
            resp = completions.create(**create_kwargs)
            record_response_usage(
                data,
                source="curator",
                model=model_id,
                wire_api=_resolve_wire_api(llm, provider),
                response=resp,
            )
            msg = resp.choices[0].message
            tool_calls = getattr(msg, "tool_calls", None) or []
            if not tool_calls or round_idx == max_rounds - 1:
                return (getattr(msg, "content", None) or "").strip()
            messages.append({
                "role": "assistant",
                "content": getattr(msg, "content", None),
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments or "{}",
                        },
                        **(
                            {"extra_content": extra}
                            if (extra := getattr(tc, "extra_content", None)) is not None
                            else {}
                        ),
                    }
                    for tc in tool_calls
                ],
            })
            batch = [(tc.id, tc.function.name, tc.function.arguments or "{}") for tc in tool_calls]
            for cid, cname, result_str in run_tools_parallel(batch):
                messages.append({
                    "role": "tool",
                    "tool_call_id": cid,
                    "name": cname,
                    "content": result_str,
                })
        return ""


class DirectHttpOneshotRunner:
    """OneshotRunner delegating to Codex, Anthropic, or OpenAI-compatible HTTP endpoints."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)

    def complete(self, request: OneshotRequest) -> OneshotResponse:
        return run_direct_http_oneshot(self.data_dir, request)
