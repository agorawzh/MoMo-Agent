"""Host-side authenticated loopback HTTP MCP bridge for AGY ACP sessions.

Exposes MoMo's personal context, memory, recording, PIM, Today todo, and web tools over
official ACP HTTP MCP (`type: "http"`, `X-MoMo-Bridge` capability token) with server-side
read-only vs read-write scoping.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
import contextlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading
from types import SimpleNamespace
from typing import Any

from apple_pim import PIM_OPS, PIM_WRITE_OPS
from .policies import (
    CHAT_ROUTER_MCP_TOOLS,
    DREAM_MCP_READ_TOOLS,
    MOMO_MCP_NETWORK_READ_TOOLS,
    MOMO_MCP_READONLY_TOOLS,
)

MCP_PROTOCOL_VERSION = "2024-11-05"

_PIM_READ_OPS = sorted(PIM_OPS - set(PIM_WRITE_OPS))
_PIM_WRITE_OPS = sorted(PIM_WRITE_OPS)

MOMO_MCP_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "momo_situation",
        "description": "Read a live overview of the user's current local time, recent recordings, memory summary, connectors, and today todos.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hours": {"type": "number", "description": "Lookback hours for recent recordings (default 24)."},
            },
        },
    },
    {
        "name": "momo_list_recordings",
        "description": "List synchronized phone/watch audio transcript recordings newest-first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string"},
                "until": {"type": "string"},
                "after": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "momo_read_recording",
        "description": "Read full transcript spans of a recording by source_id (character-based offset & limit pagination, default 12000 chars, max 24000).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string"},
                "source_revision": {"type": "string"},
                "offset": {"type": "integer", "default": 0, "description": "Character offset into the recording transcript."},
                "limit": {"type": "integer", "default": 12000, "description": "Max characters to return (1..24000, default 12000)."},
                "location_offset": {"type": "integer", "default": 0},
            },
            "required": ["source_id"],
        },
    },
    {
        "name": "momo_search_recordings",
        "description": "Full-text search across synchronized recording transcripts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "alternative_queries": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "momo_search_memory",
        "description": "Search across personal memories, recordings, notebooks, and connector history.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "alternative_queries": {"type": "array", "items": {"type": "string"}},
                "kind": {"type": "string"},
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "momo_read_memory_evidence",
        "description": "Read full evidence text by evidence id and revision returned from momo_search_memory or momo_list_connector_activity (character-based pagination, default 12000 chars).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "revision": {"type": "string", "description": "Required evidence revision returned by momo_search_memory."},
                "offset": {"type": "integer", "default": 0, "description": "Character offset into the evidence text."},
                "limit": {"type": "integer", "default": 12000, "description": "Max characters to return (1..24000, default 12000)."},
            },
            "required": ["id", "revision"],
        },
    },
    {
        "name": "momo_list_notebooks",
        "description": "List structured personal memory Markdown notebooks under memories/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "path": {"type": "string"},
            },
        },
    },
    {
        "name": "momo_read_notebook",
        "description": "Read a personal memory Markdown notebook by relative path or category/slug.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "category": {"type": "string"},
                "slug": {"type": "string"},
            },
        },
    },
    {
        "name": "momo_list_connector_activity",
        "description": "Browse synchronized Feishu messages/docs and Emails grouped by thread.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string"},
                "until": {"type": "string"},
                "connector": {"type": "string", "enum": ["all", "feishu", "email"]},
                "sender": {"type": "string"},
                "limit": {"type": "integer", "default": 25},
            },
        },
    },
    {
        "name": "momo_list_people_roster",
        "description": "Inspect confirmed voiceprints, recent collaborators, and people dossiers.",
        "inputSchema": {
            "type": "object",
            "properties": {"days": {"type": "integer", "default": 14}},
        },
    },
    {
        "name": "momo_session_search",
        "description": "Search or list MoMo conversation messages for context. Pass `query` for ranked keyword recall, or `since`/`until` (YYYY-MM-DD or ISO-8601) with empty query to browse messages in a time window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "since": {"type": "string"},
                "until": {"type": "string"},
                "alternative_queries": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "default": 15},
            },
        },
    },
    {
        "name": "momo_read_daily_evidence",
        "description": "Fetch the next Dream daily evidence page while next_page is not null. Pass completed_page to persist progress.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "review_id": {"type": "string"},
                "page": {"type": "integer"},
                "completed_page": {"type": "integer", "minimum": 1},
            },
            "required": ["review_id", "page"],
        },
    },
    {
        "name": "momo_phone_context",
        "description": "Read synced iPhone context. Pass kind='all' for visits/calendar/reminders, or explicitly kind='health' or kind='motion' for HealthKit/motion data.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["all", "visits", "calendar", "reminders", "motion", "health"],
                    "default": "all",
                },
                "after": {"type": "string", "description": "Optional pagination cursor for a single specific kind."},
            },
        },
    },
    {
        "name": "momo_recording_reference",
        "description": "Read transcript spans attached via a user-selected recording reference operation_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "operation_id": {"type": "string"},
                "offset": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 80},
            },
            "required": ["operation_id"],
        },
    },
    {
        "name": "momo_list_today_todos",
        "description": "List Today todos (work & life).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "day": {"type": "string"},
                "category": {"type": "string", "enum": ["all", "work", "life"]},
                "include_completed": {"type": "boolean", "default": True},
                "include_dismissed": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "momo_list_scheduled_tasks",
        "description": "List user-defined recurring/one-shot scheduled MoMo tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "momo_pim_read",
        "description": f"Read local Apple Calendar, Reminders, or Notes. Allowed ops: {', '.join(_PIM_READ_OPS)}.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": _PIM_READ_OPS},
                "args": {"type": "object", "default": {}},
            },
            "required": ["op"],
        },
    },
    {
        "name": "momo_web_search",
        "description": "Search the public web via MoMo host search engine.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 6},
            },
            "required": ["query"],
        },
    },
    {
        "name": "momo_web_extract",
        "description": "Extract clean text from one or more public web URLs via MoMo host.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {"type": "array", "items": {"type": "string"}},
                "char_limit": {"type": "integer", "default": 6000},
            },
            "required": ["urls"],
        },
    },
    {
        "name": "momo_update_core_memory",
        "description": (
            "Add, patch, or remove entries in USER.md or MEMORY.md via atomic host commit. "
            "Use 'action' (add/patch/remove) for a single change or 'operations' for an atomic batch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "patch", "remove"],
                    "description": "Single-op action ('add', 'patch', or 'remove'). Omit when using 'operations'.",
                },
                "target": {"type": "string", "enum": ["memory", "user"]},
                "content": {"type": "string", "description": "Required for 'add' and 'patch' (alias: 'new_text')."},
                "old_text": {"type": "string", "description": "Required for 'patch' and 'remove': unique substring from the target entry."},
                "new_text": {"type": "string", "description": "Alias for 'content'."},
                "operations": {
                    "type": "array",
                    "description": "Atomic batch of {action, content?, new_text?, old_text?} items.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": ["add", "patch", "remove"]},
                            "content": {"type": "string"},
                            "new_text": {"type": "string"},
                            "old_text": {"type": "string"},
                        },
                        "required": ["action"],
                    },
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "momo_write_notebook",
        "description": "Write or append pure Markdown to a personal notebook under memories/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "category": {"type": "string"},
                "slug": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["replace", "append"], "default": "replace"},
            },
            "required": ["content"],
        },
    },
    {
        "name": "momo_move_notebook",
        "description": "Move or rename a personal memory notebook under memories/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "to_path": {"type": "string"},
                "overwrite": {"type": "boolean", "default": False},
            },
            "required": ["path", "to_path"],
        },
    },
    {
        "name": "momo_remove_notebook",
        "description": "Remove a personal memory notebook under memories/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "category": {"type": "string"},
                "slug": {"type": "string"},
            },
        },
    },
    {
        "name": "momo_relabel_speakers",
        "description": "Propose speaker relabeling on a recording (creates user consent proposal). Use scope='cluster' with from_speaker, or scope='selection' with explicit span_ids.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_id": {"type": "string"},
                "target_speaker": {"type": "string"},
                "from_speaker": {"type": "string"},
                "span_ids": {"type": "array", "items": {"type": "string"}},
                "scope": {"type": "string", "enum": ["cluster", "selection"], "default": "cluster"},
                "is_owner": {"type": "boolean", "default": False},
                "reason": {"type": "string"},
                "importance": {"type": "string", "enum": ["incidental", "recurring", "task"], "default": "incidental"},
                "benefit": {"type": "string"},
                "supporting_source_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["source_id", "target_speaker", "reason"],
        },
    },
    {
        "name": "momo_manage_today_todo",
        "description": "Create, update, complete, dismiss, renew, or refresh Today todos.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "create_today_todo",
                        "update_today_todo",
                        "complete_today_todo",
                        "dismiss_today_todo",
                        "renew_today_todo",
                        "refresh_today_todos",
                    ],
                },
                "args": {"type": "object", "default": {}},
            },
            "required": ["op"],
        },
    },
    {
        "name": "momo_manage_scheduled_task",
        "description": (
            "Create, update, pause/resume (toggle), delete, or immediately run a user-defined scheduled MoMo task. "
            "For update/toggle/delete/run, call momo_list_scheduled_tasks first to locate task_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["create", "update", "toggle", "delete", "run"],
                },
                "task_id": {"type": "string", "description": "Required for update/toggle/delete/run."},
                "title": {"type": "string", "description": "Short descriptive title (e.g. 每日承诺与思考复盘)."},
                "prompt": {"type": "string", "description": "Full natural-language prompt executed on schedule with MoMo's full tools."},
                "schedule_kind": {
                    "type": "string",
                    "enum": ["daily", "weekdays", "weekly", "once"],
                    "default": "daily",
                },
                "time": {"type": "string", "description": "Local 24-hour HH:MM trigger time (e.g. 22:00)."},
                "weekdays": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0, "maximum": 6},
                    "description": "Required for schedule_kind='weekly' (0=Mon .. 6=Sun).",
                },
                "once_date": {"type": "string", "description": "YYYY-MM-DD, required for schedule_kind='once'."},
                "enabled": {"type": "boolean", "default": True},
            },
            "required": ["op"],
        },
    },
    {
        "name": "momo_pim_write",
        "description": f"Modify local Apple Calendar, Reminders, or Notes. Allowed ops: {', '.join(_PIM_WRITE_OPS)}.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": _PIM_WRITE_OPS},
                "args": {"type": "object", "default": {}},
            },
            "required": ["op"],
        },
    },
]

# Orchestration-only MCP tools exposed strictly on the Chat Router capability scope.
CHAT_ROUTER_MCP_TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "momo_dispatch_worker",
        "description": (
            "Dispatch an isolated background Worker (with full local CLI, files, memory, recordings, "
            "Today todos, Apple PIM, scheduled tasks, and web tools) to carry out a user request, "
            "and immediately send a warm, specific acknowledgement bubble to the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short task title faithfully summarizing the user's request (<= 64 chars, no implementation plan).",
                },
                "scope": {
                    "type": "string",
                    "description": "Clear execution scope for the background Worker (goal, targets, expected deliverable).",
                },
                "acknowledgement": {
                    "type": "string",
                    "description": (
                        "One warm, concrete sentence in the user's language (<= 80 chars) naming what you are "
                        "about to check or do (sent immediately to chat). Avoid generic '收到，正在处理'."
                    ),
                },
                "supersedes_ticket_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional active worker ticket IDs superseded and stopped by this replacement task.",
                },
            },
            "required": ["title", "scope", "acknowledgement"],
        },
    },
    {
        "name": "momo_attach_worker",
        "description": (
            "Attach a user follow-up, correction, or extra constraint onto an actively running Worker "
            "(keeping its worktree and session progress), and immediately send a brief acknowledgement to chat."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {
                    "type": "string",
                    "description": "Active worker ticket ID from the current Active Workers Board.",
                },
                "acknowledgement": {
                    "type": "string",
                    "description": "One brief warm sentence confirming the follow-up is being applied to the running task.",
                },
                "note": {
                    "type": "string",
                    "description": "Concise summary of the user's follow-up instruction or correction for the Worker.",
                },
            },
            "required": ["ticket_id", "acknowledgement"],
        },
    },
    {
        "name": "momo_manage_worker",
        "description": "Inspect live progress/steps of an active or recent Worker, or stop a running Worker on user request.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["inspect", "stop"],
                    "description": "'inspect' reads live progress/activities; 'stop' cancels a running worker.",
                },
                "ticket_id": {
                    "type": "string",
                    "description": "Target worker ticket ID (optional for 'inspect' to list all active workers).",
                },
                "reason": {
                    "type": "string",
                    "description": "Optional reason when op='stop'.",
                },
            },
            "required": ["op"],
        },
    },
]

_MEMORY_OP_MAP: dict[str, str] = {
    "momo_list_recordings": "list_recordings",
    "momo_read_recording": "read_recording",
    "momo_search_recordings": "search_recordings",
    "momo_search_memory": "search_memory",
    "momo_read_memory_evidence": "read_memory_evidence",
    "momo_list_notebooks": "list_memory_notebooks",
    "momo_read_notebook": "read_memory_notebook",
    "momo_list_connector_activity": "list_connector_activity",
    "momo_list_people_roster": "list_people_roster",
    "momo_session_search": "session_search",
    "momo_read_daily_evidence": "read_daily_evidence",
    "momo_phone_context": "phone_context",
    "momo_update_core_memory": "update_core_memory",
    "momo_write_notebook": "write_memory_notebook",
    "momo_move_notebook": "move_memory_notebook",
    "momo_remove_notebook": "remove_memory_notebook",
    "momo_relabel_speakers": "relabel_recording_speakers",
}

def dream_readonly_tool_specs(*, include_daily_evidence: bool = True) -> list[dict[str, Any]]:
    """Return the read-only MCP tool schemas exposed to Dream curation sessions."""
    allowed = DREAM_MCP_READ_TOOLS if include_daily_evidence else (DREAM_MCP_READ_TOOLS - {"momo_read_daily_evidence"})
    return [s for s in MOMO_MCP_TOOL_SPECS if s["name"] in allowed]


def execute_memory_mcp_op(
    op_runner: Callable[[str, dict[str, Any]], Any],
    name: str,
    arguments: dict[str, Any],
) -> Any:
    """Normalize MCP memory tool arguments and delegate directly to the host op runner."""
    host_op = _MEMORY_OP_MAP.get(name)
    if not host_op:
        raise ValueError(f"Unknown MoMo memory MCP tool: {name}")
    args = dict(arguments) if isinstance(arguments, dict) else {}
    if name == "momo_relabel_speakers":
        if args.get("from_speaker") and not args.get("scope") and not args.get("span_ids"):
            args["scope"] = "cluster"
    elif name == "momo_read_daily_evidence":
        if not str(args.get("review_id") or "").strip():
            raise ValueError("review_id is required")
    elif name == "momo_phone_context":
        # Support singular `kind` natively and gracefully normalize legacy `kinds` arrays if supplied.
        raw_kinds = args.pop("kinds", None)
        if not args.get("kind") and isinstance(raw_kinds, list):
            clean = [str(k).strip().lower() for k in raw_kinds if str(k).strip()]
            if len(clean) == 1:
                args["kind"] = clean[0]
            elif len(clean) > 1:
                merged: dict[str, Any] = {}
                for k in clean:
                    sub = op_runner("phone_context", {"kind": k})
                    if isinstance(sub, dict):
                        merged.update(sub)
                return merged
    return op_runner(host_op, args)


async def _execute_mcp_tool(
    gateway: Any,
    name: str,
    arguments: dict[str, Any],
    *,
    session_id: str = "",
) -> Any:
    args = dict(arguments) if isinstance(arguments, dict) else {}
    if name in _MEMORY_OP_MAP:
        def _runner(host_op: str, host_args: dict[str, Any]) -> Any:
            if session_id:
                return gateway._run_memory_tool_op(host_op, host_args, session_id=session_id)
            return gateway._run_memory_tool_op(host_op, host_args)

        return await asyncio.to_thread(execute_memory_mcp_op, _runner, name, args)

    if name == "momo_situation":
        import momo_cli

        ns = SimpleNamespace(hours=float(args.get("hours") or 24.0))
        return await asyncio.to_thread(momo_cli._cmd_situation, gateway.data, ns)

    if name == "momo_recording_reference":
        import momo_cli

        ns = SimpleNamespace(
            operation_id=str(args.get("operation_id") or "").strip(),
            offset=int(args.get("offset") or 0),
            limit=int(args.get("limit") or 80),
        )
        return await asyncio.to_thread(momo_cli._cmd_recording_reference, gateway.data, ns)

    if name == "momo_list_today_todos":
        return await gateway._run_today_todo_tool_op("list_today_todos", args)

    if name == "momo_list_scheduled_tasks":
        tasks = await asyncio.to_thread(gateway.scheduled_tasks.list_tasks)
        return {"ok": True, "tasks": tasks}

    if name == "momo_manage_scheduled_task":
        import time as _time

        op = str(args.get("op") or "").strip().lower()
        if op == "create":
            created = await asyncio.to_thread(
                gateway.scheduled_tasks.create_task,
                title=args.get("title", ""),
                prompt=args.get("prompt", ""),
                schedule_kind=args.get("schedule_kind") or "daily",
                time_hhmm=args.get("time") or "22:00",
                weekdays=args.get("weekdays"),
                once_date=args.get("once_date"),
                enabled=bool(args.get("enabled", True)),
            )
            gateway._notify_scheduled_tasks_changed()
            return {"ok": True, "task": created}
        task_id = str(args.get("task_id") or "").strip()
        if not task_id:
            raise ValueError(f"task_id is required for scheduled task op '{op}'")
        if op == "update":
            fields = {k: v for k, v in args.items() if k in ("title", "prompt", "schedule_kind", "time", "weekdays", "once_date", "enabled") and v is not None}
            updated = await asyncio.to_thread(gateway.scheduled_tasks.update_task, task_id, fields)
            gateway._notify_scheduled_tasks_changed()
            return {"ok": True, "task": updated}
        if op == "toggle":
            enabled_arg = None if "enabled" not in args else bool(args["enabled"])
            updated = await asyncio.to_thread(gateway.scheduled_tasks.toggle_task, task_id, enabled_arg)
            gateway._notify_scheduled_tasks_changed()
            return {"ok": True, "task": updated}
        if op == "delete":
            await asyncio.to_thread(gateway.scheduled_tasks.delete_task, task_id)
            gateway._notify_scheduled_tasks_changed()
            return {"ok": True, "deleted": task_id}
        if op == "run":
            task, slot_key, work_id = await asyncio.to_thread(gateway.scheduled_tasks.claim_manual_run, task_id)
            gateway._dispatch_scheduled_task(task, slot_key=slot_key, work_id=work_id, trigger_kind="manual")
            return {"ok": True, "run": {"run_id": work_id, "task_id": task_id, "state": "running", "started_at": _time.time()}}
        raise ValueError(f"Unsupported scheduled task op: {op!r}")

    if name == "momo_manage_today_todo":
        op = str(args.get("op") or "").strip()
        if op not in {
            "create_today_todo",
            "update_today_todo",
            "complete_today_todo",
            "dismiss_today_todo",
            "renew_today_todo",
            "refresh_today_todos",
        }:
            raise ValueError(f"Unsupported today-todo op: {op!r}")
        sub_args = args.get("args") if isinstance(args.get("args"), dict) else {}
        return await gateway._run_today_todo_tool_op(op, sub_args)

    if name == "momo_pim_read":
        op = str(args.get("op") or "").strip()
        if op not in PIM_OPS or op in PIM_WRITE_OPS:
            raise PermissionError(f"PIM op '{op}' is not read-only")
        sub_args = args.get("args") if isinstance(args.get("args"), dict) else {}
        return await gateway.pim.call(op, sub_args)

    if name == "momo_pim_write":
        op = str(args.get("op") or "").strip()
        if op not in PIM_WRITE_OPS:
            raise PermissionError(f"Unsupported PIM write op '{op}'")
        sub_args = args.get("args") if isinstance(args.get("args"), dict) else {}
        return await gateway.pim.call(op, sub_args)

    if name == "momo_web_search":
        import momo_cli

        query = str(args.get("query") or "").strip()
        limit = max(1, min(int(args.get("limit") or 6), 10))
        return await asyncio.to_thread(momo_cli.run_host_web_search, gateway.data, query, limit)

    if name == "momo_web_extract":
        import momo_cli

        raw_urls = args.get("urls")
        if isinstance(raw_urls, str):
            raw_urls = [raw_urls]
        urls = [str(u).strip() for u in (raw_urls or []) if str(u).strip()]
        char_limit = max(500, min(int(args.get("char_limit") or 6000), 24000))
        return await asyncio.to_thread(momo_cli.run_host_web_extract, gateway.data, urls, char_limit)

    raise ValueError(f"Unknown MoMo MCP tool: {name}")


def _mcp_error_reply(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _mcp_tool_result_reply(
    req_id: Any,
    payload: Any,
    *,
    is_error: bool = False,
    max_result_chars: int = 32000,
) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": text[:max_result_chars]}],
            "isError": is_error,
        },
    }


def _mcp_static_reply(
    method: str,
    req_id: Any,
    *,
    server_name: str,
    tool_specs: Sequence[dict[str, Any]],
) -> tuple[bool, dict[str, Any] | None]:
    """Handle shared MCP JSON-RPC lifecycle methods (`notifications/*`, `server/discover`, `initialize`, `tools/list`)."""
    if method.startswith("notifications/"):
        return True, None
    if method == "server/discover":
        return True, {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "initialize":
        return True, {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": server_name, "version": "1.0.0"},
            },
        }
    if method == "tools/list":
        return True, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list(tool_specs)}}
    return False, None


async def handle_mcp_jsonrpc(
    gateway: Any,
    body: dict[str, Any],
    *,
    read_only: bool = False,
    router_only: bool = False,
    session_id: str = "",
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP HTTP request with server-side capability scoping.

    Capability rules (defense in depth alongside client-side policies):
    - When `router_only=True` (foreground Chat Router token), server-side tools are strictly
      scoped to `CHAT_ROUTER_MCP_TOOLS` (`momo_dispatch_worker`, `momo_attach_worker`,
      `momo_manage_worker`); all execution, PIM, memory, and web tools are omitted and rejected.
    - On non-router tokens (`ro` and `rw`), `CHAT_ROUTER_MCP_TOOLS` are never exposed or callable.
    - `momo_read_daily_evidence` is ONLY exposed/callable when `session_id.startswith("momo-review-")`
      (on both RO and RW tokens); otherwise omitted from `tools/list` and rejected with `-32003`.
    - When `read_only=True` and a valid `momo-review-*` memory review session is active, server-side
      tools are strictly narrowed to `DREAM_MCP_READ_TOOLS` (blocking `momo_pim_read`, `momo_situation`,
      `momo_list_today_todos`, and all write/network tools).
    - When `read_only=True` and `session_id.startswith("momo-transcript-")`, tools are narrowed to
      `DREAM_MCP_READ_TOOLS - {"momo_read_daily_evidence"}`.
    - Otherwise on `read_only=True` (ambient triage), tools are scoped to `MOMO_MCP_READONLY_TOOLS`.
    """
    req_id = body.get("id")
    method = str(body.get("method") or "").strip()
    params = body.get("params") if isinstance(body.get("params"), dict) else {}

    if router_only:
        allowed_tools = CHAT_ROUTER_MCP_TOOLS
        scoped_specs = list(CHAT_ROUTER_MCP_TOOL_SPECS)
    else:
        is_review_session = bool(session_id and session_id.startswith("momo-review-"))
        is_transcript_session = bool(session_id and session_id.startswith("momo-transcript-"))
        if read_only:
            if is_review_session:
                allowed_tools = DREAM_MCP_READ_TOOLS
            elif is_transcript_session:
                allowed_tools = DREAM_MCP_READ_TOOLS - {"momo_read_daily_evidence"}
            else:
                allowed_tools = MOMO_MCP_READONLY_TOOLS | MOMO_MCP_NETWORK_READ_TOOLS
        else:
            allowed_tools = frozenset(
                s["name"]
                for s in MOMO_MCP_TOOL_SPECS
                if s["name"] != "momo_read_daily_evidence" or is_review_session
            )
        scoped_specs = [s for s in MOMO_MCP_TOOL_SPECS if s["name"] in allowed_tools]

    handled, static_reply = _mcp_static_reply(
        method,
        req_id,
        server_name="momo-host-mcp",
        tool_specs=scoped_specs,
    )
    if handled:
        return static_reply

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if tool_name not in allowed_tools:
            return _mcp_error_reply(
                req_id,
                -32003,
                f"Tool '{tool_name}' is forbidden in the current MCP capability scope",
            )
        try:
            if router_only:
                res = await gateway._execute_router_mcp_tool(tool_name, tool_args)
            else:
                res = await _execute_mcp_tool(gateway, tool_name, tool_args, session_id=session_id)
            return _mcp_tool_result_reply(req_id, res, is_error=False)
        except Exception as exc:
            return _mcp_tool_result_reply(req_id, {"error": str(exc)}, is_error=True)

    return _mcp_error_reply(req_id, -32601, f"Method not found: {method}")


def dispatch_mcp_jsonrpc_sync(
    body: dict[str, Any],
    *,
    tool_specs: Sequence[dict[str, Any]],
    call_tool: Callable[[str, dict[str, Any]], Any],
    server_name: str = "momo-ephemeral-mcp",
    max_result_chars: int = 32000,
) -> dict[str, Any] | None:
    """Process one synchronous JSON-RPC 2.0 MCP request against a fixed allowlisted tool catalog."""
    req_id = body.get("id")
    method = str(body.get("method") or "").strip()
    params = body.get("params") if isinstance(body.get("params"), dict) else {}

    handled, static_reply = _mcp_static_reply(
        method,
        req_id,
        server_name=server_name,
        tool_specs=tool_specs,
    )
    if handled:
        return static_reply

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        allowed = {str(s.get("name") or "").strip() for s in tool_specs if isinstance(s, dict)}
        if tool_name not in allowed:
            return _mcp_error_reply(
                req_id,
                -32003,
                f"Tool '{tool_name}' is not permitted on this MCP server",
            )
        try:
            res = call_tool(tool_name, tool_args)
            return _mcp_tool_result_reply(req_id, res, is_error=False, max_result_chars=max_result_chars)
        except Exception as exc:
            return _mcp_tool_result_reply(req_id, {"error": str(exc)}, is_error=True, max_result_chars=max_result_chars)

    return _mcp_error_reply(req_id, -32601, f"Method not found: {method}")


class _LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


_MAX_MCP_BODY_BYTES = 2 * 1024 * 1024


class EphemeralMcpHttpServer:
    """Lightweight per-run loopback HTTP MCP server (`127.0.0.1:0`) with per-run bearer secret.

    Shared by standalone Dream curation and Interest Reading curation so `agy acp` invokes host
    read-only tools natively over official ACP HTTP MCP without duplicating HTTP plumbing.
    """

    def __init__(
        self,
        *,
        tool_specs: Sequence[dict[str, Any]],
        call_tool: Callable[[str, dict[str, Any]], Any],
        name: str = "momo",
        path: str = "/mcp",
        server_name: str = "momo-ephemeral-mcp",
        token: str | None = None,
        max_result_chars: int = 32000,
    ) -> None:
        self.name = str(name or "momo").strip() or "momo"
        self.path = path if path.startswith("/") else f"/{path}"
        self.server_name = server_name
        self.token = token or secrets.token_urlsafe(32)
        self._tool_specs = tuple(tool_specs)
        self._call_tool = call_tool
        self._max_result_chars = max(1000, int(max_result_chars))
        self._server: _LoopbackThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int = 0

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        if not self._port:
            raise RuntimeError("EphemeralMcpHttpServer is not started")
        return f"http://127.0.0.1:{self._port}{self.path}"

    def mcp_server_config(self) -> dict[str, Any]:
        """Return the official ACP `session/new` `mcpServers` entry for this ephemeral server."""
        return {
            "name": self.name,
            "type": "http",
            "url": self.url,
            "headers": [{"name": "X-MoMo-Bridge", "value": self.token}],
        }

    def start(self) -> EphemeralMcpHttpServer:
        if self._server is not None:
            return self
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_bytes(self, status: int, payload: bytes, content_type: str = "application/json; charset=utf-8") -> None:
                self.send_response(status)
                if payload:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                if payload:
                    self.wfile.write(payload)
                self.close_connection = True

            def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                self._send_bytes(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

            def _check_auth(self) -> bool:
                provided = str(self.headers.get("X-MoMo-Bridge") or "").strip()
                return bool(provided) and hmac.compare_digest(provided, parent.token)

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_auth():
                    self._send_json(403, {"error": "forbidden"})
                    return
                self._send_json(405, {"error": "method_not_allowed"})

            def do_DELETE(self) -> None:  # noqa: N802
                if not self._check_auth():
                    self._send_json(403, {"error": "forbidden"})
                    return
                self._send_bytes(202, b"")

            def do_POST(self) -> None:  # noqa: N802
                req_path = self.path.split("?", 1)[0]
                if req_path != parent.path:
                    self._send_json(404, {"error": "not_found"})
                    return
                if not self._check_auth():
                    self._send_json(403, {"error": "forbidden"})
                    return
                raw_len = self.headers.get("Content-Length")
                try:
                    length = int(raw_len) if raw_len is not None else 0
                except ValueError:
                    self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid Content-Length"}})
                    return
                if length < 0 or length > _MAX_MCP_BODY_BYTES:
                    self._send_json(413, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request body too large"}})
                    return
                raw_body = self.rfile.read(length) if length > 0 else b""
                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                    return
                if not isinstance(body, dict):
                    self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                    return
                reply = dispatch_mcp_jsonrpc_sync(
                    body,
                    tool_specs=parent._tool_specs,
                    call_tool=parent._call_tool,
                    server_name=parent.server_name,
                    max_result_chars=parent._max_result_chars,
                )
                if reply is None:
                    self._send_bytes(202, b"")
                    return
                self._send_json(200, reply)

        server = _LoopbackThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server = server
        self._port = int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"momo-ephemeral-mcp-{self._port}",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return self

    def close(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        self._port = 0
        if server is not None:
            with contextlib.suppress(Exception):
                server.shutdown()
            with contextlib.suppress(Exception):
                server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def __enter__(self) -> EphemeralMcpHttpServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
