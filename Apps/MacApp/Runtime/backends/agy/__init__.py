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
    DEFAULT_IMAGE_TIMEOUT,
    SCENE_MEMORY_MCP_TOOLS,
    AgyIllustrationGenerator,
    clear_availability_cache,
)
from .mcp_bridge import (
    CHAT_ROUTER_MCP_TOOL_SPECS,
    MOMO_MCP_TOOL_SPECS,
    EphemeralMcpHttpServer,
    dream_readonly_tool_specs,
    handle_mcp_jsonrpc,
)
from .oneshot import (
    CURATOR_MCP_TOOLS,
    CURATOR_MCP_TOOL_SPECS,
    DEFAULT_CURATOR_TIMEOUT,
    DEFAULT_ONESHOT_MODEL,
    AgyAcpPool,
    AgyOneshotRunner,
    close_shared_curator_pool,
    extract_json_payload,
    run_agy_curator_loop,
    shared_curator_pool,
    validate_json_schema,
)
from .policies import (
    CHAT_ROUTER_MCP_TOOLS,
    DREAM_MCP_READ_TOOLS,
    MOMO_MCP_NETWORK_READ_TOOLS,
    MOMO_MCP_READONLY_TOOLS,
    MOMO_MCP_WRITE_TOOLS,
    AllowAllPolicy,
    DenyAllPolicy,
    ImageGeneratorOnlyPolicy,
    McpOnlyPolicy,
    PermissionDecision,
    PermissionPolicy,
)
from .triage import (
    DEFAULT_PROACTIVE_MODEL,
    AgyTriageRunner,
    AgyWorkerRunner,
    TriageDecision,
    WorkerResult,
    WorkerTrace,
    build_proactive_orchestrator_system_prompt,
    build_proactive_trigger_prompt,
)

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
    "AllowAllPolicy",
    "CHAT_ROUTER_MCP_TOOLS",
    "CHAT_ROUTER_MCP_TOOL_SPECS",
    "CURATOR_MCP_TOOLS",
    "CURATOR_MCP_TOOL_SPECS",
    "DEFAULT_AGY_CLI_DIR_NAME",
    "DEFAULT_AGY_MODELS",
    "DEFAULT_CURATOR_TIMEOUT",
    "DEFAULT_IMAGE_TIMEOUT",
    "DEFAULT_ONESHOT_MODEL",
    "DEFAULT_PROACTIVE_MODEL",
    "DREAM_MCP_READ_TOOLS",
    "DenyAllPolicy",
    "DreamReadGuard",
    "EphemeralMcpHttpServer",
    "ImageGeneratorOnlyPolicy",
    "McpOnlyPolicy",
    "MOMO_MCP_NETWORK_READ_TOOLS",
    "MOMO_MCP_READONLY_TOOLS",
    "MOMO_MCP_TOOL_SPECS",
    "MOMO_MCP_WRITE_TOOLS",
    "PermissionDecision",
    "PermissionPolicy",
    "SCENE_MEMORY_MCP_TOOLS",
    "TriageDecision",
    "WorkerResult",
    "WorkerTrace",
    "build_proactive_orchestrator_system_prompt",
    "build_proactive_trigger_prompt",
    "clear_availability_cache",
    "close_shared_curator_pool",
    "dream_readonly_tool_specs",
    "ensure_isolated_agy_cli_dir",
    "extract_json_payload",
    "find_agy_binary",
    "handle_mcp_jsonrpc",
    "parse_agy_models_output",
    "parse_agy_usage_json",
    "record_quota_notice_if_exhausted",
    "run_agy_curator_loop",
    "run_agy_gateway",
    "shared_curator_pool",
    "validate_dream_proposal",
    "validate_json_schema",
]
