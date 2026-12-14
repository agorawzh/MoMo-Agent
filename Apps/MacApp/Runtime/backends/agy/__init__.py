"""Self-contained Antigravity (`agy`) backend registration.

Deleting this package directory leaves Codex, Claude, Custom API, and DSH SuperAgent 100% functional.
"""
from __future__ import annotations

from backends.registry import register_backend
from provider_notice import register_provider_label
from .acp_client import (
    DEFAULT_AGY_CLI_DIR_NAME,
    AcpError,
    AcpProcessExitedError,
    AcpRpcError,
    AcpTimeoutError,
    AcpTurnResult,
    AgyAcpClient,
    ensure_isolated_agy_cli_dir,
)
from .policies import (
    DREAM_MCP_READ_TOOLS,
    MOMO_MCP_NETWORK_READ_TOOLS,
    MOMO_MCP_READONLY_TOOLS,
    MOMO_MCP_WRITE_TOOLS,
    DenyAllPolicy,
    EscalationRecord,
    ImageGeneratorOnlyPolicy,
    McpOnlyPolicy,
    OneTimeGrantStore,
    PermissionDecision,
    PermissionPolicy,
    ReadOnlyPolicy,
    ScopedWorktreePolicy,
    format_escalations_as_momo_choices,
    redact_host_grant_tokens,
    redact_host_grant_tokens_in_payload,
    sanitize_model_momo_choices,
)
from .auth import (
    DEFAULT_AGY_MODELS,
    AgyAuthProvider,
    find_agy_binary,
    parse_agy_models_output,
    parse_agy_usage_json,
    record_quota_notice_if_exhausted,
)
from .backend import AgyBackend
from .dream import AgyDreamRunner, DreamReadGuard, validate_dream_proposal
from .illustrations import (
    SCENE_MEMORY_MCP_TOOLS,
    AgyIllustrationGenerator,
    clear_availability_cache,
)
from .mcp_bridge import (
    MOMO_MCP_TOOL_SPECS,
    EphemeralMcpHttpServer,
    dream_readonly_tool_specs,
    handle_mcp_jsonrpc,
)
from .oneshot import (
    CURATOR_MCP_TOOLS,
    CURATOR_MCP_TOOL_SPECS,
    AgyAcpPool,
    AgyOneshotRunner,
    extract_json_payload,
    run_agy_curator_loop,
    validate_json_schema,
)
from .triage import AgyTriageRunner, AgyWorkerRunner, TriageDecision, WorkerResult, WorkerTrace

register_backend(
    "agy",
    aliases=("agy",),
    auth_providers={"agy": "agy"},
)(AgyBackend)

register_provider_label(
    "agy",
    "Antigravity",
    aliases=("agy",),
    text_hints=("antigravity", "cloudcode", "agy acp"),
)


def __getattr__(name: str):
    if name in ("AgyGateway", "run_agy_gateway"):
        from . import gateway as _gw

        return getattr(_gw, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AcpError",
    "AcpProcessExitedError",
    "AcpRpcError",
    "AcpTimeoutError",
    "AcpTurnResult",
    "AgyAcpClient",
    "AgyAcpPool",
    "AgyAuthProvider",
    "AgyBackend",
    "AgyDreamRunner",
    "AgyGateway",
    "AgyIllustrationGenerator",
    "AgyOneshotRunner",
    "AgyTriageRunner",
    "AgyWorkerRunner",
    "CURATOR_MCP_TOOLS",
    "CURATOR_MCP_TOOL_SPECS",
    "DEFAULT_AGY_CLI_DIR_NAME",
    "DEFAULT_AGY_MODELS",
    "DREAM_MCP_READ_TOOLS",
    "DenyAllPolicy",
    "DreamReadGuard",
    "EphemeralMcpHttpServer",
    "EscalationRecord",
    "ImageGeneratorOnlyPolicy",
    "McpOnlyPolicy",
    "MOMO_MCP_NETWORK_READ_TOOLS",
    "MOMO_MCP_READONLY_TOOLS",
    "MOMO_MCP_TOOL_SPECS",
    "MOMO_MCP_WRITE_TOOLS",
    "OneTimeGrantStore",
    "PermissionDecision",
    "ReadOnlyPolicy",
    "SCENE_MEMORY_MCP_TOOLS",
    "ScopedWorktreePolicy",
    "TriageDecision",
    "WorkerResult",
    "WorkerTrace",
    "clear_availability_cache",
    "dream_readonly_tool_specs",
    "ensure_isolated_agy_cli_dir",
    "extract_json_payload",
    "find_agy_binary",
    "format_escalations_as_momo_choices",
    "handle_mcp_jsonrpc",
    "parse_agy_models_output",
    "parse_agy_usage_json",
    "record_quota_notice_if_exhausted",
    "redact_host_grant_tokens",
    "redact_host_grant_tokens_in_payload",
    "run_agy_curator_loop",
    "run_agy_gateway",
    "sanitize_model_momo_choices",
    "validate_dream_proposal",
    "validate_json_schema",
]
