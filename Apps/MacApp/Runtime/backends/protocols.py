"""Orthogonal protocols and immutable value types for pluggable MoMo Agent backends."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any, Protocol, runtime_checkable


class ModelSetupError(Exception):
    """Actionable user-facing error raised during subscription model setup, login, or probe."""

    def __init__(self, message: str, *, issue_kind: str | None = None) -> None:
        super().__init__(message)
        self.issue_kind = issue_kind


@dataclass(frozen=True)
class BackendCapabilities:
    """Static feature flags describing what a registered runtime backend supports."""

    name: str
    supports_gateway: bool = True
    supports_oneshot: bool = True
    supports_dream: bool = True
    supports_proactive: bool = True
    supports_life_illustrations: bool = False
    requires_api_key: bool = False
    subscription_providers: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuotaBucket:
    """A single rate/quota window reported by a provider (e.g. 5h or weekly limit)."""

    id: str
    name: str
    window: str
    remaining_fraction: float
    reset_time: str = ""
    description: str = ""
    group: str = ""

    def to_dict(self) -> dict[str, Any]:
        remaining_percent = max(0, min(100, int(round(self.remaining_fraction * 100))))
        return {
            "id": self.id,
            "name": self.name,
            "window": self.window,
            "remaining_fraction": self.remaining_fraction,
            "remaining_percent": remaining_percent,
            "used_percent": max(0, min(100, 100 - remaining_percent)),
            "reset_time": self.reset_time,
            "description": self.description,
            "group": self.group,
        }


@dataclass(frozen=True)
class QuotaSnapshot:
    """Normalized quota and balance summary across subscription and API providers."""

    provider: str
    buckets: tuple[QuotaBucket, ...] = ()
    summary: str = ""
    exhausted: bool = False
    fetched_at: float = 0.0
    provider_label: str = ""
    plan_type: str = ""
    balance_text: str = ""
    supported: bool = True
    status: str = "ok"
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "provider_label": self.provider_label,
            "plan_type": self.plan_type,
            "buckets": [bucket.to_dict() for bucket in self.buckets],
            "summary": self.summary,
            "balance_text": self.balance_text,
            "exhausted": self.exhausted,
            "supported": self.supported,
            "status": self.status,
            "error": self.error,
            "fetched_at": self.fetched_at,
        }


@dataclass(frozen=True)
class AuthStatus:
    """Provider connection status emitted by model_setup and AuthProvider."""

    provider: str
    connected: bool
    models: tuple[str, ...] = ()
    login_available: bool = True
    quota: QuotaSnapshot | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "provider": self.provider,
            "connected": self.connected,
            "models": list(self.models),
            "loginAvailable": self.login_available,
        }
        if self.quota is not None:
            payload["quota"] = self.quota.to_dict()
        return payload


@dataclass(frozen=True)
class OneshotRequest:
    """Single-turn text or structured-JSON completion request."""

    prompt: str
    system_prompt: str = ""
    instructions: str = ""
    max_tokens: int = 4096
    timeout_seconds: float = 90.0
    reasoning_effort: str | None = None
    json_schema: dict[str, Any] | None = None
    stop: threading.Event | None = None
    model: str = ""
    usage_source: str = ""


@dataclass(frozen=True)
class OneshotResponse:
    """Normalized response from an OneshotRunner."""

    text: str
    structured: dict[str, Any] | list[Any] | None = None
    model: str = ""
    usage: dict[str, int] | None = None
    finish_reason: str = ""


@runtime_checkable
class AuthProvider(Protocol):
    """Subscription login, model discovery, verification probe, and optional quota inspection."""

    provider_id: str
    config_provider: str

    def catalog(self, credentials: dict[str, Any] | None = None) -> list[str]: ...

    def status(self) -> AuthStatus: ...

    def is_valid_auth_url(self, value: str) -> bool: ...

    def login(
        self,
        authorize: Callable[..., None] = ...,
        flow: str = "device",
    ) -> None: ...

    def resolve_credentials(self, model: str) -> dict[str, Any]: ...

    def probe(self, model: str, credentials: dict[str, Any]) -> None: ...

    def quota(self) -> QuotaSnapshot | None: ...


@runtime_checkable
class OneshotRunner(Protocol):
    """Executes single-turn text or schema-constrained JSON completions."""

    def complete(self, request: OneshotRequest) -> OneshotResponse: ...


@runtime_checkable
class IllustrationGenerator(Protocol):
    """Backend-owned scene extraction, timeline life illustrations, and reading covers."""

    def availability(self) -> dict[str, Any]: ...

    def prepare(self, evidence: Any) -> str: ...

    def generate(
        self,
        brief: str,
        request_id: str,
        remember_response: Callable[[str], None],
    ) -> bytes: ...

    def generate_reading_cover(
        self,
        *,
        title: str,
        hook: str = "",
        reason: str = "",
        source: str = "",
        topic_slug: str = "",
        request_id: str | None = None,
    ) -> bytes: ...


@runtime_checkable
class RuntimeBackend(Protocol):
    """Full MoMo runtime backend composing auth, oneshot, illustrations, curator, preparation, and gateway."""

    name: str
    capabilities: BackendCapabilities

    def auth_provider(self, provider: str) -> AuthProvider: ...

    def oneshot_runner(self, data_dir: Path) -> OneshotRunner: ...

    def illustration_generator(self, data_dir: Path) -> IllustrationGenerator | None: ...

    def run_curator_loop(
        self,
        data_dir: Path,
        system_prompt: str,
        user_prompt: str,
        *,
        search_fn: Callable[[str, int], dict[str, Any]],
        extract_fn: Callable[[list[str], int], dict[str, Any]],
        discovered_urls: set[str],
        max_rounds: int = 6,
        stop: threading.Event | None = None,
    ) -> str: ...

    def prepare(
        self,
        data_dir: Path,
        base_env: dict[str, str],
        *,
        progress: Callable[[str], None] = ...,
    ) -> None: ...

    def run_gateway(
        self,
        data_dir: Path,
        connection: dict[str, Any],
        *,
        python_executable: Path,
        base_env: dict[str, str],
    ) -> None: ...
