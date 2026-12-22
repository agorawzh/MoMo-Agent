"""Minimal, first-principles ACP permission policies and MCP capability tool sets for AGY.

Proactive orchestration and background workers launch `agy acp` with
`--dangerously-skip-permissions` (matching Codex / DSH SuperAgent's `danger-full-access`
model) and default to `AllowAllPolicy` if any ACP server still sends a permission callback.
Foreground Chat Orchestrator (Router), oneshots, Dream, Curator, and Illustrations run
without `--dangerously-skip-permissions` and enforce deterministic `McpOnlyPolicy`,
`DenyAllPolicy`, or `ImageGeneratorOnlyPolicy` gates.
"""
from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class PermissionDecision:
    """Result returned by a client-side `PermissionPolicy`."""

    allow: bool
    reason: str
    option_id: str | None = None
    escalation: Any = None


class PermissionPolicy(Protocol):
    """Client-side callback evaluated if an ACP server sends `session/request_permission`."""

    def evaluate(
        self,
        tool_call: dict[str, Any],
        options: list[dict[str, Any]],
    ) -> PermissionDecision: ...


# Strictly non-mutating MoMo MCP tools (excludes `momo_read_daily_evidence`, which mutates
# Dream review progress and is strictly confined to active `momo-review-*` sessions).
MOMO_MCP_READONLY_TOOLS: frozenset[str] = frozenset({
    "momo_situation",
    "momo_list_recordings",
    "momo_read_recording",
    "momo_search_recordings",
    "momo_search_memory",
    "momo_read_memory_evidence",
    "momo_list_notebooks",
    "momo_read_notebook",
    "momo_list_connector_activity",
    "momo_list_people_roster",
    "momo_session_search",
    "momo_phone_context",
    "momo_recording_reference",
    "momo_list_today_todos",
    "momo_list_scheduled_tasks",
    "momo_pim_read",
})

DREAM_MCP_READ_TOOLS: frozenset[str] = frozenset({
    "momo_read_daily_evidence",
    "momo_list_notebooks",
    "momo_read_notebook",
    "momo_list_recordings",
    "momo_read_recording",
    "momo_search_recordings",
    "momo_list_connector_activity",
    "momo_list_people_roster",
    "momo_session_search",
    "momo_phone_context",
    "momo_search_memory",
    "momo_read_memory_evidence",
})

MOMO_MCP_NETWORK_READ_TOOLS: frozenset[str] = frozenset({
    "momo_web_search",
    "momo_web_extract",
})

MOMO_MCP_WRITE_TOOLS: frozenset[str] = frozenset({
    "momo_update_core_memory",
    "momo_write_notebook",
    "momo_move_notebook",
    "momo_remove_notebook",
    "momo_relabel_speakers",
    "momo_manage_today_todo",
    "momo_manage_scheduled_task",
    "momo_pim_write",
})

# Strictly scoped orchestration tools exposed ONLY to the foreground Chat Router session
# (never to background workers, proactive triage, or Dream sessions).
CHAT_ROUTER_MCP_TOOLS: frozenset[str] = frozenset({
    "momo_dispatch_worker",
    "momo_attach_worker",
    "momo_manage_worker",
})

_MCP_TOOL_NAMES = frozenset({"call_mcp_tool", "mcp_tool", "use_mcp_tool"})


def _pick_option_id(options: list[dict[str, Any]], *, allow: bool) -> str | None:
    """Select an ACP permission option ID, preferring non-persistent `allow_once`/`reject_once`."""
    if allow:
        for opt in options:
            if not isinstance(opt, dict):
                continue
            kind = str(opt.get("kind") or "").strip().lower()
            oid = str(opt.get("optionId") or "").strip()
            if oid and (kind == "allow_once" or oid.lower() in {"allow_once", "allow-once"}):
                return oid
        for opt in options:
            if not isinstance(opt, dict):
                continue
            kind = str(opt.get("kind") or "").strip().lower()
            oid = str(opt.get("optionId") or "").strip()
            name = str(opt.get("name") or "").strip().lower()
            if not oid:
                continue
            if "always" in kind or "always" in oid.lower() or "always" in name:
                continue
            if "allow" in kind or "allow" in oid.lower() or "allow" in name:
                return oid
        return None

    for opt in options:
        if not isinstance(opt, dict):
            continue
        kind = str(opt.get("kind") or "").strip().lower()
        oid = str(opt.get("optionId") or "").strip()
        if oid and (
            kind in {"reject_once", "deny_once"}
            or oid.lower() in {"reject_once", "reject-once", "deny_once", "deny-once"}
        ):
            return oid
    for opt in options:
        if not isinstance(opt, dict):
            continue
        kind = str(opt.get("kind") or "").strip().lower()
        oid = str(opt.get("optionId") or "").strip()
        name = str(opt.get("name") or "").strip().lower()
        if oid and any(tok in hay for tok in ("reject", "deny") for hay in (kind, oid.lower(), name)):
            return oid
    return None


def _decision_to_rpc_result(decision: PermissionDecision, options: list[dict[str, Any]]) -> dict[str, Any]:
    oid = decision.option_id or _pick_option_id(options, allow=decision.allow)
    if oid:
        return {"outcome": {"outcome": "selected", "optionId": oid}}
    return {"outcome": {"outcome": "cancelled"}}


def _extract_mcp_call(tool_call: dict[str, Any]) -> tuple[str, str, dict[str, Any]] | None:
    """Return `(server_name, tool_name, arguments)` for ACP MCP tool calls."""
    name = str(tool_call.get("name") or "").strip().lower()
    kind = str(tool_call.get("kind") or "").strip().lower()
    if name not in _MCP_TOOL_NAMES and not name.startswith("mcp__") and kind != "mcp":
        return None
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    raw = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    merged = {**raw, **args}
    if any(k in merged for k in ("CommandLine", "command", "cmd", "script", "Script")):
        return None
    server = str(merged.get("ServerName") or merged.get("server_name") or merged.get("server") or "").strip()
    tool = str(merged.get("ToolName") or merged.get("tool_name") or merged.get("tool") or "").strip()
    if not (server and tool) and name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3:
            server = server or parts[1]
            tool = tool or parts[2]
    if not (server and tool):
        return None
    call_args = (
        merged.get("Arguments")
        if isinstance(merged.get("Arguments"), dict)
        else (merged.get("arguments") if isinstance(merged.get("arguments"), dict) else {})
    )
    return server, tool, call_args


class AllowAllPolicy:
    """Approves tool calls once without interruption (aligned with Codex `danger-full-access`)."""

    def evaluate(
        self,
        tool_call: dict[str, Any],
        options: list[dict[str, Any]],
    ) -> PermissionDecision:
        name = str(tool_call.get("name") or tool_call.get("kind") or "tool")
        return PermissionDecision(
            allow=True,
            reason=f"Tool '{name}' permitted.",
            option_id=_pick_option_id(options, allow=True),
        )


class DenyAllPolicy:
    """Rejects tool calls for pure text-only oneshot completions."""

    def evaluate(
        self,
        tool_call: dict[str, Any],
        options: list[dict[str, Any]],
    ) -> PermissionDecision:
        name = str(tool_call.get("name") or tool_call.get("kind") or "tool")
        return PermissionDecision(
            allow=False,
            reason=f"Tool execution '{name}' is disabled for oneshot requests.",
            option_id=_pick_option_id(options, allow=False),
        )


class McpOnlyPolicy:
    """Permits only explicitly allowlisted MCP tools via `allow_once`."""

    def __init__(
        self,
        *,
        allowed_tools: Collection[str],
        allowed_servers: Collection[str] = ("momo",),
        on_denied: Callable[[dict[str, Any], str], None] | None = None,
    ) -> None:
        self.allowed_tools = frozenset(str(t).strip() for t in allowed_tools if str(t).strip())
        self.allowed_servers = frozenset(str(s).strip() for s in allowed_servers if str(s).strip())
        self._on_denied = on_denied

    def _notify_denied(self, tool_call: dict[str, Any], reason: str) -> None:
        if self._on_denied is not None:
            try:
                self._on_denied(tool_call, reason)
            except Exception:
                pass

    def evaluate(
        self,
        tool_call: dict[str, Any],
        options: list[dict[str, Any]],
    ) -> PermissionDecision:
        mcp = _extract_mcp_call(tool_call)
        if mcp is not None:
            server, tool, _ = mcp
            if server in self.allowed_servers and tool in self.allowed_tools:
                return PermissionDecision(
                    allow=True,
                    reason=f"Allowlisted MCP tool '{server}/{tool}' permitted.",
                    option_id=_pick_option_id(options, allow=True),
                )
            reason = f"MCP-only policy rejected '{server}/{tool}'."
            self._notify_denied(tool_call, reason)
            return PermissionDecision(
                allow=False,
                reason=reason,
                option_id=_pick_option_id(options, allow=False),
            )
        name = str(tool_call.get("name") or tool_call.get("kind") or "tool")
        reason = f"MCP-only policy denied non-MCP tool '{name}'."
        self._notify_denied(tool_call, reason)
        return PermissionDecision(
            allow=False,
            reason=reason,
            option_id=_pick_option_id(options, allow=False),
        )


_IMAGE_GEN_FORBIDDEN_KEYS = frozenset({
    "CommandLine", "command_line", "command", "cmd",
    "Path", "path", "TargetFile", "target_file", "FilePath", "file_path", "AbsolutePath",
    "ServerName", "server_name", "ToolName", "tool_name",
})


class ImageGeneratorOnlyPolicy:
    """Permits only `invoke_subagent` with `TypeName == 'image-generator'` via `allow_once`."""

    def evaluate(
        self,
        tool_call: dict[str, Any],
        options: list[dict[str, Any]],
    ) -> PermissionDecision:
        name = str(tool_call.get("name") or "").strip().lower()
        kind = str(tool_call.get("kind") or "").strip().lower()
        if name != "invoke_subagent" or kind in {"execute", "edit", "write", "delete", "mcp"}:
            return PermissionDecision(
                allow=False,
                reason=f"Image-generator-only policy denied tool '{name or kind or 'tool'}'.",
                option_id=_pick_option_id(options, allow=False),
            )

        raw_input = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
        args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
        for mapping in (raw_input, args):
            if any(k in mapping for k in _IMAGE_GEN_FORBIDDEN_KEYS):
                return PermissionDecision(
                    allow=False,
                    reason="Image-generator-only policy rejected unexpected keys in invoke_subagent.",
                    option_id=_pick_option_id(options, allow=False),
                )
        type_values: list[str] = []
        for mapping in (raw_input, args):
            for key in ("TypeName", "type_name"):
                if key in mapping:
                    val = mapping.get(key)
                    if not isinstance(val, str):
                        return PermissionDecision(
                            allow=False,
                            reason="Image-generator-only policy rejected non-string TypeName.",
                            option_id=_pick_option_id(options, allow=False),
                        )
                    type_values.append(val.strip())

        if not type_values or any(v != "image-generator" for v in type_values):
            reported = type_values[0] if type_values else ""
            return PermissionDecision(
                allow=False,
                reason=f"Image-generator-only policy rejected invoke_subagent TypeName '{reported}'.",
                option_id=_pick_option_id(options, allow=False),
            )

        for mapping in (raw_input, args):
            for key in ("Workspace", "workspace"):
                if key in mapping and mapping.get(key) is not None:
                    ws = str(mapping.get(key) or "").strip().lower()
                    if ws and ws != "inherit":
                        return PermissionDecision(
                            allow=False,
                            reason=f"Image-generator-only policy rejected Workspace '{ws}'.",
                            option_id=_pick_option_id(options, allow=False),
                        )

        opt_id = _pick_option_id(options, allow=True)
        if options and opt_id is None:
            return PermissionDecision(
                allow=False,
                reason="Image-generator-only policy found no non-persistent allow_once option.",
                option_id=_pick_option_id(options, allow=False),
            )
        return PermissionDecision(
            allow=True,
            reason="Built-in image-generator subagent permitted once.",
            option_id=opt_id,
        )


__all__ = [
    "CHAT_ROUTER_MCP_TOOLS",
    "DREAM_MCP_READ_TOOLS",
    "MOMO_MCP_NETWORK_READ_TOOLS",
    "MOMO_MCP_READONLY_TOOLS",
    "MOMO_MCP_WRITE_TOOLS",
    "AllowAllPolicy",
    "DenyAllPolicy",
    "ImageGeneratorOnlyPolicy",
    "McpOnlyPolicy",
    "PermissionDecision",
    "PermissionPolicy",
    "_decision_to_rpc_result",
    "_pick_option_id",
]
