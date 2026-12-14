"""Register the built-in DeepSeek SuperAgent + Direct HTTP backend."""
from __future__ import annotations

from backends.registry import register_backend
from .backend import ClaudeAuthProvider, CodexAuthProvider, SuperAgentBackend

register_backend(
    "superagent",
    aliases=(
        "openai-codex",
        "codex",
        "anthropic",
        "claude",
        "custom",
        "momo-custom",
        "deepseek",
        "google",
        "openai",
        "api",
    ),
    auth_providers={
        "codex": "openai-codex",
        "claude": "anthropic",
    },
)(SuperAgentBackend)

__all__ = [
    "ClaudeAuthProvider",
    "CodexAuthProvider",
    "SuperAgentBackend",
]
