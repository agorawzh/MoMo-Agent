#!/usr/bin/env python3
"""MoMo Agent personal context, memory, and runtime CLI.

Used by MoMo Agent workers (SuperAgent & AGY), external scripts, and terminal users
to inspect and manage recordings, memories, Today briefings/todos/reading, connectors,
Apple PIM, model quota, proactive status, works, chat, and redacted diagnostics.
"""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import contextlib
import json
import logging
import os
from pathlib import Path
import plistlib
import re
import socket
import sqlite3
import sys
import time
import urllib.error
from urllib.parse import quote, urlencode
import urllib.request
import uuid

REPOSITORY = Path(__file__).resolve().parents[3]
if str(REPOSITORY / "Apps/MacApp/Runtime") not in sys.path:
    sys.path.insert(0, str(REPOSITORY / "Apps/MacApp/Runtime"))
sys.path.insert(0, str(REPOSITORY / "Apps/MacApp/Context"))

from superagent_runtime import classify_transcript_span

_HOST_GRANT_TOKEN_RE = re.compile(r"\[#[0-9a-f]{12}\]")
log = logging.getLogger("momo.cli")


def _redact_host_grant_tokens(value):
    if isinstance(value, str):
        return _HOST_GRANT_TOKEN_RE.sub("[#redacted]", value) if "[#" in value else value
    if isinstance(value, list):
        return [_redact_host_grant_tokens(item) for item in value]
    if isinstance(value, dict):
        return {k: _redact_host_grant_tokens(v) for k, v in value.items()}
    return value


def _speaker_role(is_owner: bool | None) -> str:
    if is_owner is True:
        return "owner"
    if is_owner is False:
        return "other"
    return "unattributed"


def _local_dt(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    try:
        val = float(ts)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(val))


def _open_context(data: Path):
    from context_store import ContextStore
    return ContextStore(data / "context")


def _default_data_dir(*, beta: bool = False) -> Path | None:
    if not beta and os.environ.get("MOMO_DATA_DIR"):
        return Path(os.environ["MOMO_DATA_DIR"])
    if sys.platform == "darwin":
        folder = "MoMoAgent Beta" if beta else "MoMoAgent"
        return Path.home() / "Library/Application Support" / folder / "Agent"
    return None


def _read_momo_version() -> dict[str, str]:
    version = ""
    build = ""
    xcconfig = REPOSITORY / "Config/App.xcconfig"
    if xcconfig.is_file():
        with contextlib.suppress(OSError):
            for line in xcconfig.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if stripped.startswith("MARKETING_VERSION") and "=" in stripped:
                    version = stripped.split("=", 1)[1].strip()
                elif stripped.startswith("CURRENT_PROJECT_VERSION") and "=" in stripped:
                    build = stripped.split("=", 1)[1].strip()
    if not version:
        # Bundled inside <App>.app/Contents/Resources/AgentRuntime/Apps/MacApp/Runtime/momo_cli.py
        info_plist = REPOSITORY.parent.parent / "Info.plist"
        if info_plist.is_file():
            with contextlib.suppress(Exception):
                plist = plistlib.loads(info_plist.read_bytes())
                version = str(plist.get("CFBundleShortVersionString") or "").strip()
                build = str(plist.get("CFBundleVersion") or "").strip()
    return {"version": version or "unknown", "build": build or "unknown"}


def _parse_bool_flag(raw: object) -> bool:
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Expected boolean value (true|false), got {raw!r}")


def _validate_iso_day(day: str | None) -> str | None:
    cleaned = str(day or "").strip()
    if not cleaned:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        raise ValueError(f"Invalid --day format (expected YYYY-MM-DD): {cleaned!r}")
    return cleaned


def _extract_http_error_message(raw: str, fallback: str) -> str:
    try:
        err_obj = json.loads(raw)
        if isinstance(err_obj, dict):
            nested = err_obj.get("error")
            if isinstance(nested, dict) and nested.get("message"):
                return str(nested["message"])
            if err_obj.get("message"):
                return str(err_obj["message"])
            if nested:
                return str(nested)
    except ValueError:
        pass
    return raw.strip() or fallback


def _local_api_request(
    data: Path,
    path: str,
    *,
    service: str = "data",
    method: str | None = None,
    body: dict | None = None,
    timeout: float = 30.0,
    optional: bool = False,
    timeout_message: str | None = None,
) -> dict | None:
    conn_file = data / "connection.json"
    key_file = data / "api-key"
    if not conn_file.is_file() or not key_file.is_file():
        if optional:
            return None
        raise ValueError("MoMo 本地服务尚未初始化（缺少 connection.json 或 api-key），请确认 MoMo Agent 已启动后重试。")
    try:
        conn_info = json.loads(conn_file.read_text(encoding="utf-8"))
        url_key = "data_url" if service == "data" else "base_url"
        base_url = str(conn_info.get(url_key) or "").rstrip("/")
        token = key_file.read_text(encoding="utf-8").strip()
        if not base_url or not token:
            if optional:
                return None
            raise ValueError(f"MoMo 本地服务配置缺少 {url_key} 或凭证，请确认 MoMo Agent 已启动后重试。")
        effective_method = method or ("GET" if body is None else "POST")
        encoded_body = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        if encoded_body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=encoded_body,
            headers=headers,
            method=effective_method,
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()
        raise ValueError(_extract_http_error_message(raw, str(exc))) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise ValueError(timeout_message or "MoMo 本地服务请求超时，请先检查当前状态，避免重复提交。") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise ValueError(timeout_message or "MoMo 本地服务请求超时，请先检查当前状态，避免重复提交。") from exc
        if optional:
            return None
        svc_label = "本地上下文服务" if service == "data" else "本地网关服务"
        raise ValueError(f"MoMo {svc_label}未运行或不可达，请确认 MoMo Agent 已启动后重试。") from exc
    except (OSError, ValueError):
        if optional:
            return None
        raise


def _notify_resource_changed(data: Path, resource: str) -> None:
    """Best-effort live UI invalidation so CLI edits show up immediately in Mac/iPhone apps."""
    if not ((data / "connection.json").is_file() and (data / "api-key").is_file()):
        return
    with contextlib.suppress(Exception):
        _local_api_request(
            data,
            "/momo/v1/conversation/invalidate",
            service="gateway",
            body={"resource": resource},
            timeout=1.5,
            optional=True,
        )


def _cmd_recordings(data: Path, args: argparse.Namespace) -> dict:
    store = _open_context(data)
    try:
        since = getattr(args, "since", None)
        until = getattr(args, "until", None)
        if since or until:
            result = store.list_sources_in_window(since=since, until=until, limit=args.limit)
            result["current_local_time"] = _local_dt(time.time())
            return result
        result = store.list_sources(args.after, args.limit)
        items = result.get("items") or []
        for item in items:
            windows = item.pop("windows", None) or []
            item.pop("recorded_summary", None)
            if item.get("recorded_at") is None and windows:
                item["recorded_at"] = windows[0].get("recorded_at")
            if windows:
                item["ended_at"] = windows[-1].get("end_at")
            item["recorded_at_local"] = _local_dt(item.get("recorded_at"))
            item["ended_at_local"] = _local_dt(item.get("ended_at"))
        items.sort(key=lambda x: float(x.get("ended_at") or x.get("recorded_at") or 0.0), reverse=True)
        result["current_local_time"] = _local_dt(time.time())
        return result
    finally:
        store.close()


def _cmd_life_illustrations(data: Path, args: argparse.Namespace) -> dict:
    if getattr(args, "regenerate", None):
        return _local_api_request(
            data,
            "/v1/life-illustrations/regenerate",
            service="data",
            body={"id": args.regenerate},
            timeout=20.0,
        )
    from life_illustrations import LifeIllustrations
    from life_illustration_generator import create_illustration_generator
    queue = LifeIllustrations(data)
    try:
        return dict(settings=queue.settings(create_illustration_generator(data).availability()),
                    **queue.status(args.after, args.limit))
    finally:
        queue.close()


def _cmd_recording(data: Path, args: argparse.Namespace) -> dict:
    store = _open_context(data)
    try:
        result = store.read_source(args.source_id, args.revision or None, args.offset, args.limit, location_offset=args.location_offset)
        spans = result.get("spans") or []
        for span in spans:
            span["recorded_at_local"] = _local_dt(span.get("recorded_at"))
            spk_label, spk_is_owner, _ = classify_transcript_span(span)
            if spk_label and "speaker" not in span:
                span["speaker"] = spk_label
            span["speaker_role"] = _speaker_role(spk_is_owner)
        if spans:
            result["recorded_start_local"] = spans[0].get("recorded_at_local")
            result["recorded_end_local"] = spans[-1].get("recorded_at_local")
        result["speaker_ownership_note"] = (
            "Spans with speaker_role='owner' ([我]) matched the user's voiceprint; "
            "speaker_role='other' matched a known non-owner speaker; "
            "speaker_role='unattributed' (e.g. [说话人 N] or untagged spans) has unverified voiceprint identity "
            "(in far-field, Watch, or multi-person meetings this may be a colleague or the user) — "
            "infer speaker and action ownership from conversational context rather than assuming [说话人 N] cannot be the user."
        )
        result["current_local_time"] = _local_dt(time.time())
        return result
    finally:
        store.close()


def _cmd_recording_reference(data: Path, args: argparse.Namespace) -> dict:
    operation = str(uuid.UUID(args.operation_id))
    if args.offset < 0 or not 1 <= args.limit <= 100:
        raise ValueError("Use a nonnegative offset and a limit between 1 and 100 spans")
    db_path = data / "runtime/conversation.sqlite"
    with contextlib.closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as db:
        row = db.execute("SELECT attachments_json FROM inputs WHERE operation_id=?", (operation,)).fetchone()
    attachments = json.loads(row[0] or "[]") if row else []
    reference = next((item["recording"] for item in attachments if "recording" in item), None)
    if reference is None:
        raise ValueError("Recording reference not found for this operation")
    from context_store import Conflict
    with contextlib.closing(_open_context(data)) as store:
        try:
            spans = store.recording_reference_spans(reference)
        except Conflict as error:
            raise ValueError("recording_reference_changed") from error
    page = []
    text_bytes = 0
    for span in spans[args.offset:args.offset + args.limit]:
        size = len(span["text"].encode("utf-8"))
        if page and text_bytes + size > 12_000:
            break
        page.append(span)
        text_bytes += size
    end = args.offset + len(page)
    return {"spans": page, "next_offset": end if end < len(spans) else None}


def _cmd_search(data: Path, args: argparse.Namespace) -> dict:
    from memory_search import MemorySearch
    result = MemorySearch(data).search(args.query, args.alternative_query, kind="recording", limit=max(1, min(args.limit, 50)))
    for match in result["matches"]:
        speaker, owner, _ = classify_transcript_span(match)
        match["speaker"] = speaker
        match["speaker_role"] = _speaker_role(owner)
        match["recorded_at_local"] = _local_dt(match["recorded_at"])
        match["evidence_revision"] = match["revision"]
        match["revision"] = match["source_revision"]  # Existing recording --revision contract.
    return {"query": args.query, "current_local_time": _local_dt(time.time()), **result}


def _cmd_save_recording_result(data: Path, args: argparse.Namespace) -> dict:
    store = _open_context(data)
    try:
        return store.write_result(args.source_id, args.revision, args.title, args.text)
    finally:
        store.close()


def _cmd_phone_context(data: Path, args: argparse.Namespace) -> dict:
    from phone_sources import read_phone_sources
    store = _open_context(data)
    try:
        return read_phone_sources(store, args.kind, "" if args.kind == "all" else args.after, args.limit)
    finally:
        store.close()


def _cmd_health(data: Path, args: argparse.Namespace) -> dict:
    from health_store import read_health
    store = _open_context(data)
    try:
        return read_health(store, args.after, args.limit, category=args.category)
    finally:
        store.close()


def _context_server_request(data: Path, path: str, body: dict | None) -> dict | None:
    return _local_api_request(
        data,
        path,
        service="data",
        body=body,
        timeout=30.0,
        optional=True,
        timeout_message="连接器请求超时，请先检查当前状态，避免重复提交。",
    )


def _cmd_connectors(data: Path, args: argparse.Namespace) -> dict:
    from connectors import (
        connector_policy_stats,
        connectors_status,
        delete_connector_policy_rule,
        disconnect_connector,
        list_connector_activity_in_window,
        list_connector_items,
        load_connector_policy,
        mute_connector_channel,
        read_connector_item,
        read_feishu_doc_live,
        read_feishu_thread_live,
        refresh_email_oauth,
        search_feishu_live,
        sync_connectors,
        upsert_connector_policy_rule,
    )
    action = str(getattr(args, "action", "") or "").strip()
    if args.item_id or action == "item":
        store = _open_context(data)
        try:
            item = read_connector_item(store, args.item_id)
            if item is None:
                raise ValueError(f"Connector item not found: {args.item_id}")
            return item
        finally:
            store.close()
    if args.items or action == "items":
        store = _open_context(data)
        try:
            return {"items": list_connector_items(store, connector=args.connector, limit=args.limit)}
        finally:
            store.close()
    if action == "activity":
        store = _open_context(data)
        try:
            conn_filter = None if args.connector == "all" else args.connector
            result = list_connector_activity_in_window(
                store,
                since=getattr(args, "since", None) or None,
                until=getattr(args, "until", None) or None,
                connector=conn_filter,
                sender=getattr(args, "sender", None) or None,
                limit=args.limit,
            )
            result["current_local_time"] = _local_dt(time.time())
            return result
        finally:
            store.close()
    if action == "check-email-oauth":
        live = _context_server_request(data, "/v1/connectors/email/oauth/check", {})
        if live is not None:
            return live
        return refresh_email_oauth(data)
    if action == "start-feishu-oauth":
        payload = {
            "domain": args.domain or "feishu",
            "app_id": args.app_id,
        }
        if args.app_secret:
            payload["app_secret"] = args.app_secret
        live = _context_server_request(data, "/v1/connectors/feishu/oauth/start", payload)
        if live is None:
            raise ValueError("MoMo 本地上下文服务未运行，请确认 MoMo Agent 已启动后重试。")
        if getattr(args, "open_browser", False) and live.get("authorize_url"):
            import subprocess
            opened = subprocess.run(["open", str(live.pop("authorize_url"))], capture_output=True, timeout=10)
            live["opened_in_browser"] = opened.returncode == 0
        return live
    if action == "sync":
        live = _context_server_request(data, "/v1/connectors/sync", {"connector": args.connector})
        if live is not None:
            return live
        store = _open_context(data)
        try:
            return sync_connectors(data, store, connector=args.connector)
        finally:
            store.close()
    if action == "live-doc":
        return read_feishu_doc_live(data, args.url or args.target)
    if action == "live-thread":
        return read_feishu_thread_live(
            data,
            args.chat_id or args.target,
            limit=args.limit,
            include_bots=bool(getattr(args, "include_bots", False)),
        )
    if action == "live-search":
        return search_feishu_live(data, args.query or args.target, limit=args.limit)
    if action in ("mute", "unmute"):
        conn_target = args.connector if args.connector in ("feishu", "email") else "feishu"
        store = _open_context(data)
        try:
            return mute_connector_channel(
                data,
                store,
                conn_target,
                args.target or args.chat_id,
                mute=(action == "mute"),
            )
        finally:
            store.close()
    if action == "policy-list":
        return load_connector_policy(data)
    if action == "policy-stats":
        store = _open_context(data)
        try:
            return connector_policy_stats(data, store, days=args.sync_days or 7, limit=args.limit)
        finally:
            store.close()
    if action == "policy-upsert":
        if not args.rule_json:
            raise ValueError("Provide --rule-json with the policy rule JSON object")
        rule = json.loads(args.rule_json)
        store = _open_context(data)
        try:
            return upsert_connector_policy_rule(data, store, rule)
        finally:
            store.close()
    if action == "policy-delete":
        store = _open_context(data)
        try:
            return delete_connector_policy_rule(data, store, args.rule_id or args.target)
        finally:
            store.close()
    if action == "disconnect":
        target = args.connector
        if target not in ("feishu", "email"):
            raise ValueError("Specify --connector feishu or --connector email to disconnect")
        live = _context_server_request(data, "/v1/connectors/disconnect", {"connector": target, "clear_data": False})
        if live is not None:
            return live
        store = _open_context(data)
        try:
            return disconnect_connector(data, store, target)
        finally:
            store.close()
    # Pending OAuth lives in the long-running context server, not this CLI process.
    live = _context_server_request(data, "/v1/connectors", None)
    if live is not None:
        return live
    store = _open_context(data)
    try:
        return connectors_status(data, store)
    finally:
        store.close()


def _cmd_situation(data: Path, args: argparse.Namespace) -> dict:
    from situational_context import read_situational_context
    store = _open_context(data)
    try:
        return read_situational_context(store, data_dir=data)
    finally:
        store.close()


def _cmd_memories(data: Path, args: argparse.Namespace) -> dict:
    from momo_memory import MoMoMemory
    return MoMoMemory(data).list(after=args.after, limit=args.limit)


def _cmd_search_memory(data: Path, args: argparse.Namespace) -> dict:
    from memory_search import MemorySearch
    limit = max(1, min(int(args.limit), 50))
    return _redact_host_grant_tokens(MemorySearch(data).search(args.query, args.alternative_query, args.kind, limit))


def _cmd_read_memory_evidence(data: Path, args: argparse.Namespace) -> dict:
    from memory_search import MemorySearch
    return _redact_host_grant_tokens(MemorySearch(data).read(args.id, args.revision, args.offset, args.limit))


def _cmd_remember(data: Path, args: argparse.Namespace) -> dict:
    from momo_memory import MoMoMemory, execute_memory_tool
    memory = MoMoMemory(data)
    action = str(getattr(args, "action", None) or "add").strip().lower()
    raw_text = getattr(args, "text", None)
    with memory.store() as store:
        if action == "add":
            cleaned = (raw_text or "").strip()
            if not cleaned:
                raise ValueError("Text is required for remember (action=add)")
            result = store.add(args.target, cleaned)
        else:
            raw = execute_memory_tool(
                store,
                action=action,
                target=args.target,
                content=raw_text,
                old_text=getattr(args, "old_text", None),
                new_text=getattr(args, "new_text", None),
            )
            result = json.loads(raw)
    if isinstance(result, dict) and result.get("success"):
        _notify_resource_changed(data, "memories")
    return result


def _cmd_forget(data: Path, args: argparse.Namespace) -> dict:
    from momo_memory import MoMoMemory
    result = MoMoMemory(data).forget(args.memory_id)
    _notify_resource_changed(data, "memories")
    return result


def _maybe_link_people_voiceprint(data: Path, res: dict, *, title: str | None = None, content: str | None = None, from_path: str | None = None) -> None:
    written = str(res.get("path") or "")
    if res.get("success") is True and written.startswith("people/") and (data / "context").exists():
        with contextlib.suppress(Exception):
            import memory_review
            vp_store = _open_context(data)
            try:
                linked = memory_review.auto_link_voiceprint_memory_file(
                    vp_store, written, title=title, content=content, from_path=from_path
                )
                if linked:
                    res["linked_voiceprints"] = linked
            finally:
                vp_store.close()


def _cmd_notebook(data: Path, args: argparse.Namespace) -> dict:
    from momo_memory import MoMoMemory
    memory = MoMoMemory(data)
    act = args.action
    rel_path = getattr(args, "path", None) or None
    if act == "list":
        return {"notes": memory.list_notebook(args.category or None, path_prefix=rel_path)}
    if act == "read":
        lower_target = (rel_path or args.category or "").strip().lower()
        if lower_target in ("user", "memory", "user.md", "memory.md"):
            is_user = lower_target.startswith("user")
            fname = "USER.md" if is_user else "MEMORY.md"
            fpath = memory.memories_dir / fname
            txt = fpath.read_text(encoding="utf-8").strip() if fpath.is_file() else ""
            return {"success": True, "category": "user" if is_user else "memory", "path": fname, "content": txt, "characters": len(txt)}
        return memory.read_notebook(args.category or (None if rel_path else "briefing"), args.slug or None, path=rel_path)
    if act == "write":
        content = args.content
        content_file = getattr(args, "content_file", None)
        if content_file:
            content = Path(content_file).expanduser().read_text(encoding="utf-8")
        elif content == "-":
            content = sys.stdin.read()
        res = memory.write_notebook(
            args.category or (None if rel_path else "briefing"),
            content or "",
            slug=args.slug or None,
            title=args.title or None,
            mode=args.mode or "replace",
            path=rel_path,
        )
        _maybe_link_people_voiceprint(data, res, title=args.title or res.get("title"), content=content or "")
        if res.get("success"):
            _notify_resource_changed(data, "memories")
        return res
    if act == "remove":
        res = memory.remove_notebook(args.category or None, args.slug or None, path=rel_path)
        if res.get("success"):
            _notify_resource_changed(data, "memories")
        return res
    if act == "move":
        res = memory.move_notebook(
            args.category or None,
            args.slug or None,
            path=rel_path,
            to_path=getattr(args, "to_path", None) or None,
            to_category=getattr(args, "to_category", None) or None,
            to_slug=getattr(args, "to_slug", None) or None,
            overwrite=bool(getattr(args, "overwrite", False)),
        )
        _maybe_link_people_voiceprint(data, res, from_path=res.get("from_path"))
        if res.get("success"):
            _notify_resource_changed(data, "memories")
        return res
    raise ValueError(f"Unknown notebook action: {act}")


def _cmd_exclude_speaker(data: Path, args: argparse.Namespace) -> dict:
    store = _open_context(data)
    try:
        return store.exclude_speaker(args.speaker, source_id=args.source_id,
                                     span_ids=args.span_ids.split(",") if args.span_ids else None,
                                     recorded_from=args.recorded_from)
    finally:
        store.close()


def _cmd_relabel_speakers(data: Path, args: argparse.Namespace) -> dict:
    store = _open_context(data)
    try:
        span_ids = [s.strip() for s in (args.span_ids or "").split(",") if s.strip()] or None
        return store.relabel_speakers(
            args.source_id,
            args.target_speaker,
            is_owner=bool(args.is_owner),
            from_speaker=args.from_speaker or None,
            span_ids=span_ids,
            scope=args.scope,
            reason=args.reason or "",
            importance=args.importance,
            benefit=args.benefit,
            supporting_source_ids=args.supporting_source,
        )
    finally:
        store.close()


def _cmd_today_todos(data: Path, args: argparse.Namespace) -> dict:
    import interest_reading

    store = interest_reading.InterestReadingStore(data)
    act = args.action
    day = _validate_iso_day(getattr(args, "day", None))

    if act == "list":
        return store.list_today_todos(
            day,
            category=getattr(args, "category", "all") or "all",
            include_completed=not bool(getattr(args, "open_only", False)),
            include_dismissed=bool(getattr(args, "include_dismissed", False)),
        )
    if act == "add":
        title = (getattr(args, "title", None) or "").strip()
        if not title:
            raise ValueError("--title is required for action=add")
        res = store.create_today_todo(
            day,
            category=getattr(args, "category", None) or "work",
            title=title,
            detail=getattr(args, "detail", "") or "",
            due=getattr(args, "due", "") or "",
            source=getattr(args, "source", "") or "MoMo",
            status=getattr(args, "status", None) or "confirmed",
        )
        if res.get("ok"):
            _notify_resource_changed(data, "today")
        return res
    if act == "update":
        todo_id = (getattr(args, "todo_id", None) or "").strip()
        if not todo_id:
            raise ValueError("--todo-id is required for action=update")
        kwargs: dict = {}
        if day is not None:
            kwargs["day"] = day
        for field in ("title", "detail", "due", "category", "source", "status", "completion_hint"):
            val = getattr(args, field, None)
            if val is not None:
                kwargs[field] = val
        completed_raw = getattr(args, "completed", None)
        if completed_raw is not None:
            kwargs["completed"] = _parse_bool_flag(completed_raw)
        updated = store.update_today_todo(todo_id, **kwargs)
        if updated is None:
            return {"ok": False, "error": "Todo not found"}
        _notify_resource_changed(data, "today")
        return {"ok": True, "item": updated}
    if act == "complete":
        todo_id = (getattr(args, "todo_id", None) or "").strip()
        if not todo_id:
            raise ValueError("--todo-id is required for action=complete")
        target_day = day or interest_reading.logical_today_day(data)
        updated = store.toggle_todo(target_day, todo_id, not bool(getattr(args, "reopen", False)))
        if updated is None:
            return {"ok": False, "error": "Todo not found"}
        _notify_resource_changed(data, "today")
        return {"ok": True, "item": store._annotate_todo_for_agent(updated)}
    if act == "confirm":
        todo_id = (getattr(args, "todo_id", None) or "").strip()
        if not todo_id:
            raise ValueError("--todo-id is required for action=confirm")
        target_day = day or interest_reading.logical_today_day(data)
        updated = store.confirm_todo(target_day, todo_id)
        if updated is None:
            return {"ok": False, "error": "Todo not found"}
        _notify_resource_changed(data, "today")
        return {"ok": True, "item": store._annotate_todo_for_agent(updated)}
    if act == "delegate":
        todo_id = (getattr(args, "todo_id", None) or "").strip()
        if not todo_id:
            raise ValueError("--todo-id is required for action=delegate")
        target_day = day or interest_reading.logical_today_day(data)
        updated = store.delegate_todo(target_day, todo_id)
        if updated is None:
            return {"ok": False, "error": "Todo not found"}
        _notify_resource_changed(data, "today")
        return {"ok": True, "item": store._annotate_todo_for_agent(updated)}
    if act == "dismiss":
        todo_id = (getattr(args, "todo_id", None) or "").strip()
        if not todo_id:
            raise ValueError("--todo-id is required for action=dismiss")
        target_day = day or interest_reading.logical_today_day(data)
        ok = store.dismiss_todo(target_day, todo_id)
        if not ok:
            return {"ok": False, "error": "Todo not found"}
        _notify_resource_changed(data, "today")
        return {"ok": True, "dismissed": True, "id": todo_id}
    if act == "renew":
        todo_id = (getattr(args, "todo_id", None) or "").strip()
        if not todo_id:
            raise ValueError("--todo-id is required for action=renew")
        target_day = day or interest_reading.logical_today_day(data)
        updated = store.renew_todo(target_day, todo_id)
        if updated is None:
            return {"ok": False, "error": "Todo not found"}
        _notify_resource_changed(data, "today")
        return {"ok": True, "item": store._annotate_todo_for_agent(updated)}
    if act == "refresh":
        payload: dict = {"wait": bool(getattr(args, "wait", False))}
        if day:
            payload["day"] = day
        return _local_api_request(
            data,
            "/momo/v1/briefing/todos/refresh",
            service="gateway",
            body=payload,
            timeout=60.0,
        )
    raise ValueError(f"Unknown today-todos action: {act}")


def _cmd_pim(data: Path, args: argparse.Namespace) -> dict:
    from apple_pim import ApplePIM, PIM_OPS, PIM_WRITE_OPS

    if getattr(args, "list_ops", False):
        return {
            "read_ops": sorted(PIM_OPS - set(PIM_WRITE_OPS)),
            "write_ops": sorted(PIM_WRITE_OPS),
        }
    if not getattr(args, "op", None):
        raise ValueError("Provide a PIM operation name (or pass --list-ops to see available operations)")
    payload = json.loads(args.args_json) if args.args_json else {}
    if not isinstance(payload, dict):
        raise ValueError("--args-json must decode to a JSON object")
    return ApplePIM(data).call_sync(args.op, payload)


def _cmd_conversation(data: Path, args: argparse.Namespace) -> dict:
    db_path = data / "runtime/conversation.sqlite"
    if not db_path.is_file():
        return {"current_local_time": _local_dt(time.time()), "messages": []}
    query = str(getattr(args, "query", None) or "").strip()
    since = getattr(args, "since", None)
    until = getattr(args, "until", None)
    limit = max(1, min(int(args.limit), 50))
    if query or since or until:
        from context_store import parse_time_bound
        since_ts = parse_time_bound(since, is_end=False)
        until_ts = parse_time_bound(until, is_end=True)
        if query:
            from memory_search import MemorySearch
            alt = getattr(args, "alternative_query", None) or []
            result = MemorySearch(data).search(query, alt, kind="chat", limit=limit)
            matches = [{**m, "content": m["text"]} for m in result["matches"]]
            if since_ts is not None:
                matches = [m for m in matches if float(m.get("created_at") or 0) >= since_ts]
            if until_ts is not None:
                matches = [m for m in matches if float(m.get("created_at") or 0) <= until_ts]
            for m in matches:
                if m.get("created_at"):
                    m["created_at_local"] = _local_dt(m.get("created_at"))
            return _redact_host_grant_tokens({
                "current_local_time": _local_dt(time.time()),
                "query": query,
                "messages": matches,
                "method": result["method"],
                "has_more": result["has_more"],
            })
        clauses, params = [], []
        if since_ts is not None:
            clauses.append("created_at >= ?")
            params.append(since_ts)
        if until_ts is not None:
            clauses.append("created_at <= ?")
            params.append(until_ts)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                f"SELECT seq, id, role, content, created_at, run_id FROM messages {where_sql} ORDER BY seq DESC LIMIT ?",
                params,
            ).fetchall()
            messages = []
            for row in reversed(rows):
                item = dict(row)
                if isinstance(item.get("content"), str):
                    item["content"] = _redact_host_grant_tokens(item["content"])
                item["created_at_local"] = _local_dt(item.get("created_at"))
                messages.append(item)
            return {"current_local_time": _local_dt(time.time()), "messages": messages}
        finally:
            conn.close()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT seq, id, role, content, created_at, run_id FROM messages ORDER BY seq DESC LIMIT ?",
            (limit,),
        ).fetchall()
        messages = []
        for row in reversed(rows):
            item = dict(row)
            if isinstance(item.get("content"), str):
                item["content"] = _redact_host_grant_tokens(item["content"])
            item["created_at_local"] = _local_dt(item.get("created_at"))
            messages.append(item)
        return {"current_local_time": _local_dt(time.time()), "messages": messages}
    finally:
        conn.close()


_WEB_SEARCH_ENV_KEYS = ("TAVILY_API_KEY", "TAVILY_BASE_URL", "BRAVE_SEARCH_API_KEY", "BRAVE_API_KEY")


def _configure_provider_env(data: Path) -> None:
    from momo_agent import credentials_directory
    os.environ.setdefault("MOMO_PROFILE_DIR", str(credentials_directory(data)))


def _read_web_search_env(data_dir: Path | None) -> dict[str, str]:
    """Read optional search provider keys from os.environ or profile/.env without mutating os.environ."""
    env = {k: v for k in _WEB_SEARCH_ENV_KEYS if (v := os.environ.get(k, "").strip())}
    if data_dir is None or len(env) == len(_WEB_SEARCH_ENV_KEYS):
        return env
    with contextlib.suppress(Exception):
        from momo_agent import profile_directory

        dotenv = profile_directory(Path(data_dir)) / ".env"
        if dotenv.is_file():
            for raw in dotenv.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                if key in _WEB_SEARCH_ENV_KEYS and key not in env:
                    cleaned = val.strip().strip('"').strip("'")
                    if cleaned:
                        env[key] = cleaned
    return env


def run_host_web_search(data_dir: Path, query: str, limit: int = 6) -> dict:
    """Thread-safe host web search backed by MoMo's standalone `web_search` module."""
    import web_search

    return web_search.host_web_search(
        query,
        limit=int(limit),
        env=_read_web_search_env(data_dir),
    )


def run_host_web_extract(data_dir: Path, urls: Sequence[str], char_limit: int = 6000) -> dict:
    """Thread-safe host web extraction backed by MoMo's standalone `web_search` module."""
    import web_search

    return web_search.host_web_extract(
        urls,
        char_limit=int(char_limit),
        env=_read_web_search_env(data_dir),
    )


def _cmd_web_search(data: Path, args: argparse.Namespace) -> dict:
    return run_host_web_search(data, args.query, limit=int(args.limit))


def _cmd_web_extract(data: Path, args: argparse.Namespace) -> dict:
    return run_host_web_extract(data, args.urls or (), char_limit=max(1000, int(args.char_limit)))


def _cmd_dream(data: Path, args: argparse.Namespace) -> dict:
    if args.run:
        return _local_api_request(
            data,
            "/v1/memories/dream",
            service="data",
            body={},
            timeout=20.0,
        )
    live = _local_api_request(data, "/v1/status", service="data", timeout=15.0, optional=True)
    if live is not None:
        return live.get("memory_review") or live
    import memory_review
    store = _open_context(data)
    try:
        status = memory_review.status(store, provider_blocked=False)
        status["source"] = "offline"
        return status
    finally:
        store.close()


def _cmd_briefing(data: Path, args: argparse.Namespace) -> dict:
    if getattr(args, "regenerate", False):
        return _local_api_request(
            data,
            "/momo/v1/briefing/regenerate",
            service="gateway",
            body={},
            timeout=110.0,
        )
    if getattr(args, "editions", False):
        limit = max(1, min(int(getattr(args, "limit", 30) or 30), 90))
        live = _local_api_request(
            data,
            f"/momo/v1/briefing/editions?limit={limit}",
            service="gateway",
            timeout=15.0,
            optional=True,
        )
        if live is not None:
            return live
        import interest_reading
        store = interest_reading.InterestReadingStore(data)
        return {"editions": store.list_today_editions(limit=limit), "source": "offline"}
    day = _validate_iso_day(getattr(args, "day", None))
    if getattr(args, "edition", False) or day is not None:
        query = f"?{urlencode({'day': day})}" if day else ""
        live = _local_api_request(
            data,
            f"/momo/v1/briefing/edition{query}",
            service="gateway",
            timeout=15.0,
            optional=True,
        )
        if live is not None:
            return live
        import interest_reading
        store = interest_reading.InterestReadingStore(data)
        payload = store.load_today_edition(day)
        payload["source"] = "offline"
        return payload
    import memory_review
    import morning_briefing
    conv_path = data / "runtime/conversation.sqlite"
    if not conv_path.is_file():
        return {"has_rich_context": False, "pack": {}}
    with contextlib.closing(memory_review.readonly(conv_path)) as db:
        bundle = morning_briefing.build_holistic_briefing_pack(data, db)
    return {"has_rich_context": bundle["has_rich_context"], "pack": bundle["pack"]}


def _cmd_pulse_config(data: Path, args: argparse.Namespace) -> dict:
    from life_pulse import ensure_proactive_preferences, read_pulse_config, write_pulse_config

    updates: dict = {}
    if getattr(args, "interval_minutes", None) is not None:
        updates["interval_minutes"] = int(args.interval_minutes)
    quiet_raw = getattr(args, "quiet_enabled", None)
    if quiet_raw is not None:
        updates["quiet_enabled"] = _parse_bool_flag(quiet_raw)
    if getattr(args, "quiet_start", None):
        updates["quiet_start"] = str(args.quiet_start).strip()
    if getattr(args, "quiet_end", None):
        updates["quiet_end"] = str(args.quiet_end).strip()

    cfg = write_pulse_config(data, updates) if updates else read_pulse_config(data)
    pref_path = ensure_proactive_preferences(data)
    return {
        "ok": True,
        "updated": bool(updates),
        "config": cfg,
        "preferences_path": str(pref_path),
    }


def _cmd_scheduled_tasks(data: Path, args: argparse.Namespace) -> dict:
    act = str(args.action or "").strip().lower()
    if act == "list":
        res = _local_api_request(data, "/momo/v1/scheduled-tasks", service="gateway", method="GET", timeout=20.0) or {}
        return {"ok": True, **res}
    if act == "create":
        body: dict = {
            "title": getattr(args, "title", "") or "",
            "prompt": getattr(args, "prompt", "") or "",
            "schedule_kind": getattr(args, "schedule_kind", None) or "daily",
            "time": getattr(args, "time", None) or "22:00",
        }
        if getattr(args, "weekdays", None) is not None:
            body["weekdays"] = args.weekdays
        if getattr(args, "once_date", None) is not None:
            body["once_date"] = args.once_date
        if getattr(args, "enabled", None) is not None:
            body["enabled"] = _parse_bool_flag(args.enabled)
        res = _local_api_request(data, "/momo/v1/scheduled-tasks", service="gateway", method="POST", body=body, timeout=20.0) or {}
        return {"ok": True, **res}
    task_id = str(getattr(args, "task_id", None) or "").strip()
    if not task_id:
        raise ValueError(f"--task-id is required for action={act}")
    encoded_id = quote(task_id, safe="")
    if act == "update":
        body = {}
        for attr in ("title", "prompt", "schedule_kind", "time", "weekdays", "once_date"):
            val = getattr(args, attr, None)
            if val is not None:
                body[attr] = val
        if getattr(args, "enabled", None) is not None:
            body["enabled"] = _parse_bool_flag(args.enabled)
        res = _local_api_request(data, f"/momo/v1/scheduled-tasks/{encoded_id}/update", service="gateway", method="POST", body=body, timeout=20.0) or {}
        return {"ok": True, **res}
    if act == "toggle":
        body = {}
        if getattr(args, "enabled", None) is not None:
            body["enabled"] = _parse_bool_flag(args.enabled)
        res = _local_api_request(data, f"/momo/v1/scheduled-tasks/{encoded_id}/toggle", service="gateway", method="POST", body=body, timeout=20.0) or {}
        return {"ok": True, **res}
    if act == "delete":
        return _local_api_request(data, f"/momo/v1/scheduled-tasks/{encoded_id}/delete", service="gateway", method="POST", body={}, timeout=20.0) or {}
    if act == "run":
        return _local_api_request(data, f"/momo/v1/scheduled-tasks/{encoded_id}/run", service="gateway", method="POST", body={}, timeout=20.0) or {}
    raise ValueError(f"Unknown scheduled-tasks action: {act}")


def _cmd_weekly_wrapped(data: Path, args: argparse.Namespace) -> dict:
    import weekly_wrapped

    updates: dict = {}
    if getattr(args, "enabled", None) is not None:
        updates["enabled"] = _parse_bool_flag(args.enabled)
    if getattr(args, "weekday", None) is not None:
        updates["weekday"] = int(args.weekday)
    if getattr(args, "hour", None) is not None:
        updates["hour"] = int(args.hour)
    if getattr(args, "minute", None) is not None:
        updates["minute"] = int(args.minute)

    if updates:
        cfg = weekly_wrapped.write_weekly_config(data, updates)
        return {"ok": True, "updated": True, "config": cfg}

    if getattr(args, "generate", False):
        payload: dict = {"force": True, "deliver": True, "wait": bool(getattr(args, "wait", False))}
        if getattr(args, "start", None):
            payload["start"] = str(args.start).strip()
        if getattr(args, "end", None):
            payload["end"] = str(args.end).strip()
        timeout = 370.0 if payload["wait"] else 30.0
        return _local_api_request(
            data,
            "/momo/v1/weekly-wrapped/generate",
            service="gateway",
            body=payload,
            timeout=timeout,
        )

    return {
        "ok": True,
        "config": weekly_wrapped.read_weekly_config(data),
        "editions": weekly_wrapped.list_archived_editions(data),
    }


def _cmd_status(data: Path, args: argparse.Namespace) -> dict:
    _ = args
    from backends.registry import list_backends, read_configured_model, resolve_backend_name
    from life_pulse import read_pulse_config
    from provider_notice import read_provider_notice
    from runtime_engine import read_engine_config

    engine_cfg = read_engine_config(data)
    provider, model_id = read_configured_model(data)
    backend_name = resolve_backend_name(provider)
    notice = read_provider_notice(data)
    pulse_cfg = read_pulse_config(data)

    context_live = _local_api_request(data, "/v1/status", service="data", timeout=5.0, optional=True)
    conv_live = _local_api_request(data, "/momo/v1/conversation", service="gateway", timeout=5.0, optional=True)
    mode_live = _local_api_request(data, "/momo/v1/conversation/mode", service="gateway", timeout=5.0, optional=True)
    proactive_live = _local_api_request(data, "/momo/v1/proactive", service="gateway", timeout=5.0, optional=True)

    proactive_summary = None
    if isinstance(proactive_live, dict):
        proactive_summary = {
            "dsh_ready": proactive_live.get("dsh_ready"),
            "dsh_error": proactive_live.get("dsh_error"),
            "proactive_mode": proactive_live.get("proactive_mode"),
            "ticket_count": len(proactive_live.get("tickets") or []),
            "decision_count": len(proactive_live.get("decisions") or []),
            "recording_usage": proactive_live.get("recording_usage"),
        }

    return {
        "current_local_time": _local_dt(time.time()),
        "cli": _read_momo_version(),
        "data_dir": str(data),
        "data_dir_exists": data.is_dir(),
        "engine": engine_cfg["engine"],
        "backend": backend_name,
        "available_backends": list(list_backends()),
        "provider": provider or None,
        "model": model_id or None,
        "proactive_mode": (proactive_live or {}).get("proactive_mode", engine_cfg["proactive_mode"]),
        "chat_mode": (mode_live or {}).get("mode"),
        "provider_notice": notice,
        "pulse_config": pulse_cfg,
        "services": {
            "context_server": {"running": context_live is not None},
            "gateway": {
                "running": conv_live is not None,
                "latest_seq": (conv_live or {}).get("latest_seq"),
                "conversation_id": (conv_live or {}).get("conversation_id"),
            },
        },
        "context_status": context_live,
        "proactive_summary": proactive_summary,
    }


def _cmd_quota(data: Path, args: argparse.Namespace) -> dict:
    from provider_notice import read_provider_notice

    refresh = bool(getattr(args, "refresh", False))
    query = "?refresh=1" if refresh else ""
    live = _local_api_request(
        data,
        f"/momo/v1/model/quota{query}",
        service="gateway",
        timeout=20.0,
        optional=True,
    )
    if live is not None:
        result = dict(live)
        result["source"] = "gateway"
    else:
        from provider_quota import fetch_active_model_quota
        result = fetch_active_model_quota(data).to_dict()
        result["source"] = "direct"
    notice = read_provider_notice(data)
    if notice is not None:
        result["provider_notice"] = notice
    result["current_local_time"] = _local_dt(time.time())
    return result


def _cmd_reading(data: Path, args: argparse.Namespace) -> dict:
    import interest_reading

    act = str(getattr(args, "action", None) or "list").strip().lower()
    day = _validate_iso_day(getattr(args, "day", None))

    if act == "list":
        query = f"?{urlencode({'day': day})}" if day else ""
        live = _local_api_request(
            data,
            f"/momo/v1/briefing/reading{query}",
            service="gateway",
            timeout=15.0,
            optional=True,
        )
        if live is not None:
            return live
        store = interest_reading.InterestReadingStore(data)
        edition = store.load_edition(day)
        edition["source"] = "offline"
        return edition

    if act == "refresh":
        payload: dict = {"wait": bool(getattr(args, "wait", False))}
        if day:
            payload["day"] = day
        timeout = 430.0 if payload["wait"] else 30.0
        return _local_api_request(
            data,
            "/momo/v1/briefing/reading/refresh",
            service="gateway",
            body=payload,
            timeout=timeout,
        )

    if act == "feedback":
        fb_action = str(getattr(args, "feedback", None) or "").strip().lower()
        if fb_action not in interest_reading.VALID_FEEDBACK_ACTIONS:
            valid = ", ".join(sorted(interest_reading.VALID_FEEDBACK_ACTIONS))
            raise ValueError(f"--feedback is required and must be one of: {valid}")
        payload = {
            "day": day or interest_reading.logical_today_day(data),
            "item_id": str(getattr(args, "item_id", "") or ""),
            "action": fb_action,
            "title": str(getattr(args, "title", "") or ""),
            "url": str(getattr(args, "url", "") or ""),
            "topic_slug": str(getattr(args, "topic_slug", "") or ""),
        }
        live = _local_api_request(
            data,
            "/momo/v1/briefing/reading/feedback",
            service="gateway",
            body=payload,
            timeout=15.0,
            optional=True,
        )
        if live is not None:
            return live
        store = interest_reading.InterestReadingStore(data)
        return store.record_feedback(**payload)

    raise ValueError(f"Unknown reading action: {act}")


def _cmd_summaries(data: Path, args: argparse.Namespace) -> dict:
    import recording_summary

    act = str(getattr(args, "action", None) or "list").strip().lower()
    summary_id = str(getattr(args, "summary_id", None) or "").strip()

    if act == "read":
        if not summary_id:
            raise ValueError("summary_id is required for summaries read")
        normalized_id = str(uuid.UUID(summary_id))
        live = _local_api_request(
            data,
            f"/v1/summaries?{urlencode({'id': normalized_id})}",
            service="data",
            timeout=15.0,
            optional=True,
        )
        if live is not None:
            return live
        store = _open_context(data)
        try:
            return recording_summary.read(store, normalized_id)
        finally:
            store.close()

    if act == "retry":
        if not summary_id:
            raise ValueError("summary_id is required for summaries retry")
        normalized_id = str(uuid.UUID(summary_id))
        store = _open_context(data)
        try:
            row = store.db.execute("SELECT * FROM recording_summaries WHERE id=?", (normalized_id,)).fetchone()
            if row is None:
                raise ValueError(f"Recording summary not found: {normalized_id}")
            if row["state"] != "failed":
                raise ValueError(f"Only failed summaries can be retried (current state: {row['state']})")
            with store.write():
                recording_summary.retry_failed(store, row)
            updated = recording_summary.read(store, normalized_id)
        finally:
            store.close()
        _notify_resource_changed(data, "summaries")
        return {"ok": True, "summary": updated}

    if act == "list":
        state_filter = str(getattr(args, "state", "all") or "all").strip().lower()
        limit = max(1, min(int(getattr(args, "limit", 20) or 20), 100))
        include_full = bool(getattr(args, "full", False))
        store = _open_context(data)
        try:
            if state_filter == "all":
                rows = store.db.execute(
                    """SELECT id, fingerprint, input, state, attempt, error, result, finished,
                              first_attempt, window_end_at, auto_background
                       FROM recording_summaries
                       ORDER BY COALESCE(finished, window_end_at, first_attempt, 0) DESC
                       LIMIT ?""",
                    (limit,),
                ).fetchall()
            else:
                rows = store.db.execute(
                    """SELECT id, fingerprint, input, state, attempt, error, result, finished,
                              first_attempt, window_end_at, auto_background
                       FROM recording_summaries
                       WHERE state=?
                       ORDER BY COALESCE(finished, window_end_at, first_attempt, 0) DESC
                       LIMIT ?""",
                    (state_filter, limit),
                ).fetchall()
            items = []
            for row in rows:
                meta = {}
                with contextlib.suppress(ValueError, TypeError):
                    meta = json.loads(row["input"] or "{}")
                text = row["result"] or ""
                entry = {
                    "id": row["id"],
                    "state": row["state"],
                    "source_id": meta.get("source_id"),
                    "window_id": meta.get("window_id"),
                    "revision": meta.get("revision"),
                    "auto_background": bool(row["auto_background"]),
                    "attempt": int(row["attempt"] or 0),
                    "error": row["error"],
                    "finished": row["finished"],
                    "finished_local": _local_dt(row["finished"]),
                    "window_end_at": row["window_end_at"],
                    "window_end_local": _local_dt(row["window_end_at"]),
                    "text_length": len(text),
                }
                if include_full:
                    entry["text"] = text
                elif text:
                    entry["preview"] = text[:280] + ("..." if len(text) > 280 else "")
                items.append(entry)
            return {
                "current_local_time": _local_dt(time.time()),
                "state": state_filter,
                "count": len(items),
                "items": items,
            }
        finally:
            store.close()

    raise ValueError(f"Unknown summaries action: {act}")


def _cmd_people(data: Path, args: argparse.Namespace) -> dict:
    import memory_review
    from voiceprint_store import VoiceprintStore

    days = max(1, min(int(getattr(args, "days", 14) or 14), 365))
    detailed = bool(getattr(args, "detailed", False))
    store = _open_context(data)
    try:
        roster = memory_review.people_context(store, data, days=days)
        vp = VoiceprintStore(store, data)
        voiceprints = vp.list_profiles(compact=not detailed)
        pending_relabels = store.pending_speaker_relabels(limit=32)
        return {
            "current_local_time": _local_dt(time.time()),
            "days": days,
            "roster": roster,
            "voiceprints": voiceprints,
            "pending_relabels": pending_relabels,
        }
    finally:
        store.close()


def _cmd_proactive(data: Path, args: argparse.Namespace) -> dict:
    from life_pulse import read_pulse_config
    from runtime_engine import read_engine_config, write_engine_config

    new_mode = getattr(args, "mode", None)
    if new_mode:
        live = _local_api_request(
            data,
            "/momo/v1/proactive",
            service="gateway",
            body={"proactive_mode": new_mode},
            timeout=15.0,
            optional=True,
        )
        if live is not None:
            return {"ok": True, "updated": True, "source": "gateway", **live}
        cfg = write_engine_config(data, proactive_mode=new_mode)
        return {"ok": True, "updated": True, "source": "offline", **cfg}

    live = _local_api_request(data, "/momo/v1/proactive", service="gateway", timeout=15.0, optional=True)
    if live is not None:
        return {"live": True, **live}
    return {
        "live": False,
        **read_engine_config(data),
        "pulse_config": read_pulse_config(data),
    }


def _cmd_works(data: Path, args: argparse.Namespace) -> dict:
    cancel_id = str(getattr(args, "cancel", None) or "").strip()
    if cancel_id:
        encoded = quote(cancel_id, safe="")
        exec_gen = getattr(args, "execution_generation", None)
        target_run_id = getattr(args, "target_run_id", None)
        if exec_gen is None:
            detail = _local_api_request(
                data,
                f"/momo/v1/conversation/work/{encoded}",
                service="gateway",
                timeout=15.0,
            )
            raw_gen = detail.get("execution_generation")
            exec_gen = int(raw_gen) if isinstance(raw_gen, int) else 1
        body: dict = {
            "operation_id": str(uuid.uuid4()),
            "execution_generation": int(exec_gen),
        }
        if target_run_id:
            body["target_run_id"] = str(target_run_id).strip()
        return _local_api_request(
            data,
            f"/momo/v1/conversation/work/{encoded}/cancel",
            service="gateway",
            body=body,
            timeout=20.0,
        )

    work_id = str(getattr(args, "work_id", None) or "").strip()
    if work_id:
        encoded = quote(work_id, safe="")
        detail = _local_api_request(
            data,
            f"/momo/v1/conversation/work/{encoded}",
            service="gateway",
            timeout=15.0,
        )
        return _redact_host_grant_tokens(detail)

    limit = max(1, min(int(getattr(args, "limit", 15) or 15), 50))
    res = _local_api_request(
        data,
        f"/momo/v1/conversation/works?limit={limit}",
        service="gateway",
        timeout=15.0,
    )
    return _redact_host_grant_tokens(res)


def _cmd_chat(data: Path, args: argparse.Namespace) -> dict:
    set_mode = getattr(args, "set_mode", None)
    if set_mode:
        return _local_api_request(
            data,
            "/momo/v1/conversation/mode",
            service="gateway",
            body={"mode": set_mode},
            timeout=15.0,
        )
    if getattr(args, "mode", False):
        return _local_api_request(
            data,
            "/momo/v1/conversation/mode",
            service="gateway",
            timeout=15.0,
        )

    message = str(getattr(args, "message", None) or "")
    if not message.strip():
        raise ValueError("Provide a message to send (or pass --mode / --set-mode)")
    payload: dict = {
        "operation_id": str(uuid.uuid4()),
        "content": message,
    }
    target_run = getattr(args, "target_run_id", None)
    if target_run:
        payload["intent"] = "steer"
        payload["target_run_id"] = str(target_run).strip()
        if getattr(args, "execution_generation", None) is not None:
            payload["execution_generation"] = int(args.execution_generation)
        if getattr(args, "work_id", None):
            payload["work_id"] = str(args.work_id).strip()

    receipt = _local_api_request(
        data,
        "/momo/v1/conversation/messages",
        service="gateway",
        body=payload,
        timeout=30.0,
    )
    if not getattr(args, "wait", False):
        return _redact_host_grant_tokens({"ok": True, "receipt": receipt})

    run_id = receipt.get("run_id")
    deadline = time.monotonic() + max(5.0, float(getattr(args, "timeout", 120.0) or 120.0))
    terminal_statuses = {"completed", "failed", "cancelled", "waiting_for_input"}
    run_state = receipt
    replies: list[dict] = []
    timed_out = False

    while True:
        snap = _local_api_request(
            data,
            "/momo/v1/conversation/snapshot",
            service="gateway",
            timeout=15.0,
        )
        runs = snap.get("runs") or []
        matched_run = next((r for r in runs if r.get("run_id") == run_id), None)
        if matched_run is not None:
            run_state = matched_run
        msgs = ((snap.get("messages") or {}).get("data")) or []
        replies = [m for m in msgs if m.get("run_id") == run_id and m.get("role") == "assistant"]
        if str(run_state.get("status") or "") in terminal_statuses:
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(0.5)

    reply_text = "\n\n".join(str(m.get("content") or "").strip() for m in replies if str(m.get("content") or "").strip())
    return _redact_host_grant_tokens({
        "ok": not timed_out and run_state.get("status") in ("completed", "waiting_for_input"),
        "timed_out": timed_out,
        "receipt": receipt,
        "run": run_state,
        "replies": replies,
        "reply_text": reply_text,
    })


def _cmd_diagnostics(data: Path, args: argparse.Namespace) -> dict:
    import diagnostics_bundle

    act = str(getattr(args, "action", None) or "summary").strip().lower()
    note = str(getattr(args, "note", None) or "").strip()
    client_context = {"platform": "cli", **({"note": note} if note else {})}

    if act == "summary":
        return diagnostics_bundle.build_diagnostics_summary(
            data,
            client_context=client_context,
            repo_root=REPOSITORY,
        )
    if act == "export":
        live = _local_api_request(
            data,
            "/momo/v1/diagnostics/export",
            service="gateway",
            body=client_context,
            timeout=60.0,
            optional=True,
        )
        if live is not None:
            return live
        return diagnostics_bundle.export_diagnostics_zip(
            data,
            client_context=client_context,
            repo_root=REPOSITORY,
        )
    if act == "upload":
        live = _local_api_request(
            data,
            "/momo/v1/diagnostics/upload",
            service="gateway",
            body=client_context,
            timeout=90.0,
            optional=True,
        )
        if live is not None:
            return live
        return diagnostics_bundle.upload_diagnostics_zip(
            data,
            client_context=client_context,
            repo_root=REPOSITORY,
        )
    raise ValueError(f"Unknown diagnostics action: {act}")


def _cmd_telemetry(data: Path, args: argparse.Namespace) -> dict:
    from device_telemetry import read_device_telemetry
    store = _open_context(data)
    try:
        return read_device_telemetry(store, args.after, limit=max(1, min(int(args.limit), 50)))
    finally:
        store.close()


def _build_parser() -> argparse.ArgumentParser:
    ver = _read_momo_version()
    default_data = _default_data_dir(beta=False)
    parser = argparse.ArgumentParser(
        description="MoMo Agent personal context, memory, and runtime CLI",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"MoMo Agent CLI {ver['version']} ({ver['build']})",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help=f"MoMo Agent data directory (default: $MOMO_DATA_DIR or {default_data or 'required'})",
    )
    parser.add_argument(
        "--beta",
        action="store_true",
        help="Target MoMo Agent Beta data directory when --data-dir is omitted",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit single-line compact JSON output",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Inspect MoMo runtime, engine, model, Dream, proactive, and service health", allow_abbrev=False)

    quota_cmd = sub.add_parser("quota", help="Read active model provider quota, balance, and hold notices", allow_abbrev=False)
    quota_cmd.add_argument("--refresh", action="store_true", help="Bypass quota cache and fetch fresh upstream usage")

    rec_list = sub.add_parser("recordings", help="List synchronized voice recordings (with optional time window)", allow_abbrev=False)
    rec_list.add_argument("--after", default="")
    rec_list.add_argument("--since", default=None, help="Filter recordings starting on/after YYYY-MM-DD or ISO-8601 timestamp")
    rec_list.add_argument("--until", default=None, help="Filter recordings ending on/before YYYY-MM-DD or ISO-8601 timestamp")
    rec_list.add_argument("--limit", type=int, default=25)

    illustrations = sub.add_parser("life-illustrations", help="Read actual background illustration states or queue single-slot regeneration", allow_abbrev=False)
    illustrations.add_argument("--after", type=int, default=0)
    illustrations.add_argument("--limit", type=int, default=50)
    illustrations.add_argument("--regenerate", default=None, help="Queue regeneration of a specific illustration slot ID via ContextService")

    rec_read = sub.add_parser("recording", help="Read full voice transcript with citations", allow_abbrev=False)
    rec_read.add_argument("source_id")
    rec_read.add_argument("--revision", default="")
    rec_read.add_argument("--offset", type=int, default=0)
    rec_read.add_argument("--location-offset", type=int, default=0)
    rec_read.add_argument("--limit", type=int, default=12000)

    rec_reference = sub.add_parser("recording-reference", help="Read selected recording spans for a chat operation", allow_abbrev=False)
    rec_reference.add_argument("operation_id")
    rec_reference.add_argument("--offset", type=int, default=0)
    rec_reference.add_argument("--limit", type=int, default=50)

    rec_search = sub.add_parser("search", help="Search voice recording transcripts", allow_abbrev=False)
    rec_search.add_argument("query")
    rec_search.add_argument("--limit", type=int, default=20)
    rec_search.add_argument("--alternative-query", action="append", default=[])

    rec_save = sub.add_parser("save-result", help="Save a Markdown note attached to a recording", allow_abbrev=False)
    rec_save.add_argument("source_id")
    rec_save.add_argument("--revision", required=True)
    rec_save.add_argument("--title", required=True)
    rec_save.add_argument("--text", required=True)

    summaries_cmd = sub.add_parser("summaries", help="List, read, or retry recording summaries", allow_abbrev=False)
    summaries_cmd.add_argument("action", nargs="?", choices=("list", "read", "retry"), default="list")
    summaries_cmd.add_argument("summary_id", nargs="?", default=None, help="Summary UUID for read/retry")
    summaries_cmd.add_argument("--state", choices=("all", "done", "pending", "running", "failed", "waiting_provider", "superseded"), default="all")
    summaries_cmd.add_argument("--limit", type=int, default=20)
    summaries_cmd.add_argument("--full", action="store_true", help="Include full summary text when listing")

    phone = sub.add_parser("phone-context", help="Read calendar, reminders, visits, or motion snapshots", allow_abbrev=False)
    phone.add_argument("--kind", choices=("calendar", "reminders", "visits", "motion", "all"), default="all")
    phone.add_argument("--after", default="")
    phone.add_argument("--limit", type=int, default=30)

    health = sub.add_parser("health", help="Read HealthKit v2 snapshots across sleep, workouts, activity, vitals, and audio", allow_abbrev=False)
    health.add_argument("--category", choices=("all", "overview", "sleep", "workouts", "activity", "vitals", "audio"), default="all")
    health.add_argument("--after", default="")
    health.add_argument("--limit", type=int, default=20)

    tel_cmd = sub.add_parser("telemetry", help="Read Mac, iPhone, and Watch device telemetry snapshots", allow_abbrev=False)
    tel_cmd.add_argument("--after", default="")
    tel_cmd.add_argument("--limit", type=int, default=20)

    conn_p = sub.add_parser("connectors", help="Read and configure read-only external connectors (Feishu personal OAuth & Composio mail)", allow_abbrev=False)
    conn_p.add_argument(
        "--action",
        choices=(
            "status",
            "items",
            "item",
            "activity",
            "sync",
            "start-feishu-oauth",
            "check-email-oauth",
            "disconnect",
            "live-doc",
            "live-thread",
            "live-search",
            "mute",
            "unmute",
            "policy-list",
            "policy-stats",
            "policy-upsert",
            "policy-delete",
        ),
        default="status",
        help="Action to perform on connectors",
    )
    conn_p.add_argument("--connector", choices=("all", "feishu", "email"), default="all")
    conn_p.add_argument("--items", action="store_true", help="List recent synced connector items")
    conn_p.add_argument("--item-id", default="", help="Read full content of a specific connector item")
    conn_p.add_argument("--since", default=None, help="For action=activity: start date/time bound")
    conn_p.add_argument("--until", default=None, help="For action=activity: end date/time bound")
    conn_p.add_argument("--sender", default=None, help="For action=activity: optional sender filter")
    conn_p.add_argument("--limit", type=int, default=25)
    conn_p.add_argument("--sync-days", type=int, default=0, help="Optional lookback days (1-30)")
    conn_p.add_argument("--app-id", default="", help="Feishu app_id for start-feishu-oauth")
    conn_p.add_argument("--app-secret", default="", help="Feishu app_secret for start-feishu-oauth")
    conn_p.add_argument("--domain", choices=("feishu", "lark"), default="feishu", help="Feishu or Lark domain")
    conn_p.add_argument("--open", dest="open_browser", action="store_true", help="Open Feishu OAuth authorize URL in default browser")
    conn_p.add_argument("--url", default="", help="Feishu document URL or token for live-doc")
    conn_p.add_argument("--chat-id", default="", help="Feishu chat_id for live-thread or mute/unmute")
    conn_p.add_argument("--query", default="", help="Keyword for live-search")
    conn_p.add_argument("--target", default="", help="Target chat_id/channel name for mute/unmute")
    conn_p.add_argument("--include-bots", action="store_true", help="Include bot/app messages in live-thread")
    conn_p.add_argument("--rule-json", default="", help="JSON rule object for policy-upsert")
    conn_p.add_argument("--rule-id", default="", help="Rule ID for policy-delete")

    sub.add_parser("situation", help="Read unified situational context across devices, mobility, sleep/vitals, and schedule", allow_abbrev=False)

    mem_list = sub.add_parser("memories", help="List shared MoMo memories and user profile facts", allow_abbrev=False)
    mem_list.add_argument("--after", default="")
    mem_list.add_argument("--limit", type=int, default=100)

    recall = sub.add_parser("search-memory", help="Rank all Markdown, recordings, chat, and connector activity; add focused query variants for broader recall", allow_abbrev=False)
    recall.add_argument("query")
    recall.add_argument("--alternative-query", action="append", default=[])
    recall.add_argument("--kind", choices=("all", "note", "recording", "chat", "connector"), default="all")
    recall.add_argument("--limit", type=int, default=10)

    evidence = sub.add_parser("read-memory-evidence", help="Read a search result in full with revision validation and paging", allow_abbrev=False)
    evidence.add_argument("id")
    evidence.add_argument("--revision", required=True)
    evidence.add_argument("--offset", type=int, default=0)
    evidence.add_argument("--limit", type=int, default=12000)

    mem_add = sub.add_parser("remember", help="Add, patch, or remove an entry in shared MEMORY.md or USER.md", allow_abbrev=False)
    mem_add.add_argument("--target", choices=("memory", "user"), default="memory")
    mem_add.add_argument("--action", choices=("add", "patch", "remove"), default="add")
    mem_add.add_argument("--old-text", dest="old_text", default=None, help="Existing substring to match for action=patch|remove")
    mem_add.add_argument("--new-text", dest="new_text", default=None, help="Replacement text for action=patch")
    mem_add.add_argument("text", nargs="?", default=None)

    mem_del = sub.add_parser("forget", help="Delete a shared memory entry by id", allow_abbrev=False)
    mem_del.add_argument("memory_id")

    nb = sub.add_parser("notebook", help="List, read, write, move, or remove pure Markdown (.md) living memory notes", allow_abbrev=False)
    nb.add_argument("action", choices=("list", "read", "write", "remove", "move"))
    nb.add_argument("--path", default=None, help="Relative path inside memories/ (supports multi-level folders, USER.md, MEMORY.md)")
    nb.add_argument("--to-path", default=None, help="Destination relative path for action=move")
    nb.add_argument("--to-category", default=None, help="Destination category for action=move")
    nb.add_argument("--to-slug", default=None, help="Destination slug for action=move")
    nb.add_argument("--category", default=None)
    nb.add_argument("--slug", default=None)
    nb.add_argument("--title", default=None)
    nb.add_argument("--content", default=None, help="Markdown body (pass '-' to read from stdin)")
    nb.add_argument("--content-file", default=None, help="Read Markdown body from a local file for action=write")
    nb.add_argument("--mode", choices=("replace", "append"), default="replace")
    nb.add_argument("--overwrite", action="store_true")

    people_cmd = sub.add_parser("people", help="Inspect people roster, voiceprint profiles, and pending speaker relabels", allow_abbrev=False)
    people_cmd.add_argument("--days", type=int, default=14, help="Lookback window in days for active people context")
    people_cmd.add_argument("--detailed", action="store_true", help="Include per-sample metadata in voiceprint profiles")

    exclude = sub.add_parser("exclude-speaker", help="Exclude a known speaker from selected spans or from a timezone-qualified date forward", allow_abbrev=False)
    exclude.add_argument("speaker")
    exclude.add_argument("--source-id")
    exclude.add_argument("--span-ids")
    exclude.add_argument("--recorded-from")

    relabel = sub.add_parser("relabel-speakers", help="Propose speaker labels for explicit user confirmation in chat", allow_abbrev=False)
    relabel.add_argument("source_id")
    relabel.add_argument("target_speaker")
    relabel.add_argument("--from-speaker", default="")
    relabel.add_argument("--span-ids", default="")
    relabel.add_argument("--is-owner", action="store_true")
    relabel.add_argument("--scope", choices=("cluster", "selection"), default="cluster")
    relabel.add_argument("--reason", required=True)
    relabel.add_argument("--importance", choices=("incidental", "recurring", "task"), default="incidental")
    relabel.add_argument("--benefit", default="")
    relabel.add_argument("--supporting-source", action="append", default=[])

    conv = sub.add_parser("conversation", help="Read or search MoMo chat history", allow_abbrev=False)
    conv.add_argument("--limit", type=int, default=20)
    conv.add_argument("--query", default=None, help="Optional full-text query across chat history")
    conv.add_argument("--alternative-query", action="append", default=[])
    conv.add_argument("--since", default=None, help="Optional start YYYY-MM-DD or ISO-8601 bound")
    conv.add_argument("--until", default=None, help="Optional end YYYY-MM-DD or ISO-8601 bound")

    chat_cmd = sub.add_parser("chat", help="Send a chat message to MoMo or inspect/switch chat mode", allow_abbrev=False)
    chat_cmd.add_argument("message", nargs="?", default=None, help="Message content to send to MoMo")
    chat_cmd.add_argument("--wait", action="store_true", help="Wait for MoMo's reply before exiting")
    chat_cmd.add_argument("--timeout", type=float, default=120.0, help="Seconds to wait when --wait is set")
    chat_cmd.add_argument("--target-run-id", default=None, help="Steer an active chat run by run_id")
    chat_cmd.add_argument("--execution-generation", type=int, default=None, help="Optional execution_generation for steering")
    chat_cmd.add_argument("--work-id", default=None, help="Optional work_id for steering")
    chat_cmd.add_argument("--mode", action="store_true", help="Query current chat mode (standard|creator)")
    chat_cmd.add_argument("--set-mode", choices=("standard", "creator"), default=None, help="Switch chat mode")

    works_cmd = sub.add_parser("works", help="List, inspect, or cancel MoMo active and recent works", allow_abbrev=False)
    works_cmd.add_argument("--limit", type=int, default=15)
    works_cmd.add_argument("--work-id", default=None, help="Inspect full detail of a specific work ID")
    works_cmd.add_argument("--cancel", default=None, help="Cancel an active work by work ID")
    works_cmd.add_argument("--execution-generation", type=int, default=None, help="Optional execution_generation for --cancel")
    works_cmd.add_argument("--target-run-id", default=None, help="Optional target_run_id for --cancel")

    wsearch = sub.add_parser("web-search", help="Search the public web via configured or keyless search providers", allow_abbrev=False)
    wsearch.add_argument("query")
    wsearch.add_argument("--limit", type=int, default=5)

    wextract = sub.add_parser("web-extract", help="Extract clean readable text from public web URLs", allow_abbrev=False)
    wextract.add_argument("urls", nargs="+")
    wextract.add_argument("--char-limit", type=int, default=15000)

    pim_cmd = sub.add_parser("pim", help="Manage Apple Reminders, Calendar events, and Notes", allow_abbrev=False)
    pim_cmd.add_argument("op", nargs="?", default=None)
    pim_cmd.add_argument("--args-json", default="{}")
    pim_cmd.add_argument("--list-ops", action="store_true", help="List all supported Apple PIM read/write operations")

    todos_cmd = sub.add_parser("today-todos", help="List and maintain MoMo Today Todo List (Work & Life)", allow_abbrev=False)
    todos_cmd.add_argument("action", choices=("list", "add", "update", "complete", "confirm", "delegate", "dismiss", "renew", "refresh"))
    todos_cmd.add_argument("--day", default=None, help="Target YYYY-MM-DD day (defaults to logical today)")
    todos_cmd.add_argument("--todo-id", default=None, help="Todo ID for update/complete/confirm/delegate/dismiss/renew")
    todos_cmd.add_argument("--category", default=None, help="work, life, or all (for list)")
    todos_cmd.add_argument("--title", default=None, help="Todo title")
    todos_cmd.add_argument("--detail", default=None, help="Optional detail note")
    todos_cmd.add_argument("--due", default=None, help="Optional due anchor (e.g. 今天, 本周五)")
    todos_cmd.add_argument("--source", default=None, help="Short source label (default MoMo)")
    todos_cmd.add_argument("--status", choices=("confirmed", "suggested"), default=None)
    todos_cmd.add_argument("--completed", default=None, help="For action=update: true|false")
    todos_cmd.add_argument("--completion-hint", dest="completion_hint", default=None, help="Gentle completion hint (<=24 chars)")
    todos_cmd.add_argument("--open-only", action="store_true", help="For action=list: exclude completed todos")
    todos_cmd.add_argument("--include-dismissed", action="store_true", help="For action=list: include dismissed todos")
    todos_cmd.add_argument("--reopen", action="store_true", help="For action=complete: mark incomplete instead of completed")
    todos_cmd.add_argument("--wait", action="store_true", help="For action=refresh: wait for re-extraction")

    brief_cmd = sub.add_parser("briefing", help="Inspect holistic morning briefing evidence, read Today editions, or trigger regeneration", allow_abbrev=False)
    brief_cmd.add_argument("--regenerate", action="store_true", help="Regenerate today's holistic Morning Briefing via gateway")
    brief_cmd.add_argument("--edition", action="store_true", help="Read generated Today edition (briefing, todos, reading)")
    brief_cmd.add_argument("--editions", action="store_true", help="List archived Today editions")
    brief_cmd.add_argument("--day", default=None, help="Target YYYY-MM-DD day for --edition")
    brief_cmd.add_argument("--limit", type=int, default=30, help="Maximum editions to list for --editions")

    reading_cmd = sub.add_parser("reading", help="Inspect, refresh, or submit feedback on Interest Reading recommendations", allow_abbrev=False)
    reading_cmd.add_argument("action", nargs="?", choices=("list", "refresh", "feedback"), default="list")
    reading_cmd.add_argument("--day", default=None, help="Target YYYY-MM-DD day")
    reading_cmd.add_argument("--wait", action="store_true", help="For action=refresh: wait for curation to finish")
    reading_cmd.add_argument("--feedback", choices=("opened", "saved", "dismissed"), default=None, help="Feedback action for action=feedback")
    reading_cmd.add_argument("--item-id", default="", help="Reading item ID for action=feedback")
    reading_cmd.add_argument("--title", default="", help="Reading item title for action=feedback")
    reading_cmd.add_argument("--url", default="", help="Reading item URL for action=feedback")
    reading_cmd.add_argument("--topic-slug", default="", help="Reading topic slug for action=feedback")

    dream_cmd = sub.add_parser("dream", help="Inspect Dream memory curation status or enqueue a manual Dream run", allow_abbrev=False)
    dream_cmd.add_argument("--run", action="store_true", help="Enqueue immediate manual Dream curation via ContextService")

    proactive_cmd = sub.add_parser("proactive", help="Inspect or switch MoMo proactive evaluation mode (auto|observe|off)", allow_abbrev=False)
    proactive_cmd.add_argument("--mode", choices=("auto", "observe", "off"), default=None, help="Update proactive evaluation mode")

    pulse_cmd = sub.add_parser("pulse-config", help="Read or update Life Pulse trigger interval and quiet hours", allow_abbrev=False)
    pulse_cmd.add_argument("--interval-minutes", type=int, default=None, help="Minutes between Life Pulse runs (15..360)")
    pulse_cmd.add_argument("--quiet-enabled", default=None, help="Enable or disable quiet hours (true|false)")
    pulse_cmd.add_argument("--quiet-start", default=None, help="Quiet hours start in HH:MM (e.g. 23:00 or 00:00)")
    pulse_cmd.add_argument("--quiet-end", default=None, help="Quiet hours end in HH:MM (e.g. 08:00 or 06:30)")

    weekly_cmd = sub.add_parser("weekly-wrapped", help="Generate, list, or configure MoMo Weekly Wrapped interactive HTML stories", allow_abbrev=False)
    weekly_cmd.add_argument("--generate", action="store_true", help="Fork a background weekly wrapped generation and push the HTML story to chat")
    weekly_cmd.add_argument("--wait", action="store_true", help="With --generate, wait for completion before returning")
    weekly_cmd.add_argument("--start", default=None, help="Optional YYYY-MM-DD start date")
    weekly_cmd.add_argument("--end", default=None, help="Optional YYYY-MM-DD end date")
    weekly_cmd.add_argument("--enabled", default=None, help="Enable or disable automatic weekly delivery (true|false)")
    weekly_cmd.add_argument("--weekday", type=int, default=None, help="Auto-delivery weekday (0=Mon .. 6=Sun)")
    weekly_cmd.add_argument("--hour", type=int, default=None, help="Auto-delivery local hour (0..23)")
    weekly_cmd.add_argument("--minute", type=int, default=None, help="Auto-delivery local minute (0..59)")

    sched_cmd = sub.add_parser("scheduled-tasks", help="List, create, update, toggle, delete, or trigger user-defined scheduled MoMo tasks", allow_abbrev=False)
    sched_cmd.add_argument("action", choices=("list", "create", "update", "toggle", "delete", "run"))
    sched_cmd.add_argument("--task-id", default=None, help="Task ID for update/toggle/delete/run")
    sched_cmd.add_argument("--title", default=None, help="Short descriptive task title")
    sched_cmd.add_argument("--prompt", default=None, help="Natural-language task instructions for MoMo")
    sched_cmd.add_argument("--schedule-kind", choices=("daily", "weekdays", "weekly", "once"), default=None, help="Schedule recurrence kind")
    sched_cmd.add_argument("--time", default=None, help="Trigger time in local HH:MM (e.g. 22:00)")
    sched_cmd.add_argument("--weekdays", default=None, help="Comma-separated weekdays for weekly tasks (0=Mon .. 6=Sun, e.g. 0,2,4)")
    sched_cmd.add_argument("--once-date", default=None, help="Trigger date YYYY-MM-DD for once tasks")
    sched_cmd.add_argument("--enabled", default=None, help="Enable or disable task (true|false)")

    diag_cmd = sub.add_parser("diagnostics", help="Inspect redacted runtime diagnostics or export/upload a support ZIP", allow_abbrev=False)
    diag_cmd.add_argument("action", nargs="?", choices=("summary", "export", "upload"), default="summary")
    diag_cmd.add_argument("--note", default="", help="Optional short diagnostic note")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    resolved_data = args.data_dir or _default_data_dir(beta=bool(getattr(args, "beta", False)))
    if resolved_data is None:
        parser.error("--data-dir is required (or set MOMO_DATA_DIR)")
    data = resolved_data.expanduser().resolve()
    if args.command in ("web-search", "web-extract"):
        _configure_provider_env(data)
    handlers = {
        "status": _cmd_status,
        "quota": _cmd_quota,
        "recordings": _cmd_recordings,
        "life-illustrations": _cmd_life_illustrations,
        "recording": _cmd_recording,
        "recording-reference": _cmd_recording_reference,
        "search": _cmd_search,
        "save-result": _cmd_save_recording_result,
        "summaries": _cmd_summaries,
        "phone-context": _cmd_phone_context,
        "health": _cmd_health,
        "telemetry": _cmd_telemetry,
        "situation": _cmd_situation,
        "memories": _cmd_memories,
        "search-memory": _cmd_search_memory,
        "read-memory-evidence": _cmd_read_memory_evidence,
        "remember": _cmd_remember,
        "forget": _cmd_forget,
        "notebook": _cmd_notebook,
        "people": _cmd_people,
        "exclude-speaker": _cmd_exclude_speaker,
        "relabel-speakers": _cmd_relabel_speakers,
        "conversation": _cmd_conversation,
        "chat": _cmd_chat,
        "works": _cmd_works,
        "web-search": _cmd_web_search,
        "web-extract": _cmd_web_extract,
        "pim": _cmd_pim,
        "today-todos": _cmd_today_todos,
        "briefing": _cmd_briefing,
        "reading": _cmd_reading,
        "dream": _cmd_dream,
        "connectors": _cmd_connectors,
        "proactive": _cmd_proactive,
        "pulse-config": _cmd_pulse_config,
        "weekly-wrapped": _cmd_weekly_wrapped,
        "scheduled-tasks": _cmd_scheduled_tasks,
        "diagnostics": _cmd_diagnostics,
    }
    try:
        output = handlers[args.command](data, args)
        if getattr(args, "compact", False):
            print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
        else:
            print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
