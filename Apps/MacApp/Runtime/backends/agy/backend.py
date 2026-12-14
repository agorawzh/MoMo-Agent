"""AgyBackend: self-contained Antigravity (`agy`) RuntimeBackend implementation."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import threading
from typing import Any

from backends.protocols import AuthProvider, BackendCapabilities
from .auth import AgyAuthProvider
from .illustrations import AgyIllustrationGenerator
from .oneshot import AgyOneshotRunner, run_agy_curator_loop


class AgyBackend:
    """Self-contained Antigravity subscription RuntimeBackend (zero Gemini API Key, zero DSH)."""

    name = "agy"
    capabilities = BackendCapabilities(
        name="agy",
        supports_gateway=True,
        supports_oneshot=True,
        supports_dream=True,
        supports_proactive=True,
        supports_life_illustrations=True,
        requires_api_key=False,
        subscription_providers=("agy",),
    )

    def __init__(self) -> None:
        self._auth = AgyAuthProvider()

    def auth_provider(self, provider: str = "agy") -> AuthProvider:
        key = str(provider or "").strip().lower()
        if key != "agy":
            raise KeyError(f"AgyBackend only serves provider 'agy', got {provider!r}")
        return self._auth

    def oneshot_runner(self, data_dir: Path) -> AgyOneshotRunner:
        return AgyOneshotRunner(Path(data_dir))

    def illustration_generator(self, data_dir: Path) -> AgyIllustrationGenerator:
        return AgyIllustrationGenerator(Path(data_dir))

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
    ) -> str:
        import interest_reading

        return run_agy_curator_loop(
            Path(data_dir),
            system_prompt,
            user_prompt,
            search_fn=search_fn,
            extract_fn=extract_fn,
            discovered_urls=discovered_urls,
            url_validator=interest_reading.is_valid_direct_url,
            max_rounds=min(max_rounds, 5),
            stop=stop,
        )

    def prepare(
        self,
        data_dir: Path,
        base_env: dict[str, str],
        *,
        progress: Callable[[str], None] = lambda phase: None,
    ) -> None:
        # AGY runs directly via local `agy acp`; no Node/DSH download required.
        if not self._auth.binary():
            raise ValueError("Antigravity CLI (agy) is not installed; install agy before preparing AGY runtime")
        (Path(data_dir) / "agy").mkdir(parents=True, exist_ok=True, mode=0o700)
        progress("ready")

    def run_gateway(
        self,
        data_dir: Path,
        connection: dict[str, Any],
        *,
        python_executable: Path,
        base_env: dict[str, str],
    ) -> None:
        from .gateway import run_agy_gateway

        run_agy_gateway(
            Path(data_dir),
            connection,
            python_executable=Path(python_executable),
            base_env=base_env,
        )
