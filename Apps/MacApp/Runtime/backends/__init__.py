"""Pluggable MoMo Agent runtime backend registry & orthogonal protocols."""
from __future__ import annotations

from .protocols import (
    AuthProvider,
    AuthStatus,
    BackendCapabilities,
    IllustrationGenerator,
    ModelSetupError,
    OneshotRequest,
    OneshotResponse,
    OneshotRunner,
    QuotaBucket,
    QuotaSnapshot,
    RuntimeBackend,
)
from .registry import (
    AutoBackend,
    get_backend_class,
    list_backends,
    read_configured_model,
    read_configured_provider,
    register_backend,
    resolve_backend_name,
    unregister_backend,
)

__all__ = [
    "AuthProvider",
    "AuthStatus",
    "AutoBackend",
    "BackendCapabilities",
    "IllustrationGenerator",
    "ModelSetupError",
    "OneshotRequest",
    "OneshotResponse",
    "OneshotRunner",
    "QuotaBucket",
    "QuotaSnapshot",
    "RuntimeBackend",
    "get_backend_class",
    "list_backends",
    "read_configured_model",
    "read_configured_provider",
    "register_backend",
    "resolve_backend_name",
    "unregister_backend",
]
