"""Explicit backend registry and AutoBackend factory (HuggingFace-style pluggable dispatch)."""
from __future__ import annotations

import importlib
from pathlib import Path
import threading
from typing import Any, Callable, TypeVar

from .protocols import AuthProvider, IllustrationGenerator, RuntimeBackend

T = TypeVar("T")

_LOCK = threading.RLock()
_DISCOVERY_LOCK = threading.Lock()
_BACKEND_CLASSES: dict[str, type[Any]] = {}
_BACKEND_INSTANCES: dict[str, RuntimeBackend] = {}
_ALIAS_TO_BACKEND: dict[str, str] = {}
_AUTH_PROVIDER_MAP: dict[str, tuple[str, str]] = {}
_DISCOVERED = False

_DEFAULT_BACKEND = "superagent"
_BUILTIN_REQUIRED = ("backends.superagent",)
_BUILTIN_OPTIONAL = ("backends.agy",)


def register_backend(
    name: str,
    *,
    aliases: tuple[str, ...] = (),
    auth_providers: dict[str, str] | None = None,
) -> Callable[[type[T]], type[T]]:
    """Register a RuntimeBackend implementation class under a canonical name and config aliases."""
    canonical = str(name or "").strip().lower()
    if not canonical:
        raise ValueError("Backend name must be non-empty")

    def decorator(cls: type[T]) -> type[T]:
        with _LOCK:
            _BACKEND_CLASSES[canonical] = cls
            _BACKEND_INSTANCES.pop(canonical, None)
            _ALIAS_TO_BACKEND[canonical] = canonical
            for alias in aliases:
                key = str(alias or "").strip().lower()
                if key:
                    _ALIAS_TO_BACKEND[key] = canonical
            if auth_providers:
                for ui_key, config_provider in auth_providers.items():
                    ukey = str(ui_key or "").strip().lower()
                    cprov = str(config_provider or "").strip()
                    if ukey and cprov:
                        _AUTH_PROVIDER_MAP[ukey] = (canonical, cprov)
                        _ALIAS_TO_BACKEND[ukey] = canonical
                        _ALIAS_TO_BACKEND[cprov.lower()] = canonical
        return cls

    return decorator


def unregister_backend(name: str) -> None:
    """Remove a backend and its aliases/auth mappings (primarily for isolation tests)."""
    canonical = str(name or "").strip().lower()
    with _LOCK:
        _BACKEND_CLASSES.pop(canonical, None)
        _BACKEND_INSTANCES.pop(canonical, None)
        for alias in [k for k, v in _ALIAS_TO_BACKEND.items() if v == canonical]:
            _ALIAS_TO_BACKEND.pop(alias, None)
        for ukey in [k for k, (bname, _) in _AUTH_PROVIDER_MAP.items() if bname == canonical]:
            _AUTH_PROVIDER_MAP.pop(ukey, None)


def _ensure_builtin_backends_loaded() -> None:
    global _DISCOVERED
    if _DISCOVERED:
        return
    # Dedicated discovery lock avoids holding _LOCK during module imports (eliminating lock-order inversion).
    with _DISCOVERY_LOCK:
        if _DISCOVERED:
            return
        for mod_name in _BUILTIN_REQUIRED:
            importlib.import_module(mod_name)
        for mod_name in _BUILTIN_OPTIONAL:
            try:
                importlib.import_module(mod_name)
            except ModuleNotFoundError as exc:
                # Deleting an optional backend directory must leave all other backends functional.
                # Re-raise if an inner dependency import inside an existing backend failed.
                if exc.name not in {mod_name, mod_name.split(".")[-1]}:
                    raise
        _DISCOVERED = True


def list_backends() -> tuple[str, ...]:
    """Return canonical names of all registered backends."""
    _ensure_builtin_backends_loaded()
    with _LOCK:
        return tuple(sorted(_BACKEND_CLASSES))


def resolve_backend_name(provider: str | None) -> str:
    """Map a model.provider string (or UI provider key) to its registered canonical backend name."""
    _ensure_builtin_backends_loaded()
    key = str(provider or "").strip().lower()
    with _LOCK:
        if not key:
            return _DEFAULT_BACKEND if _DEFAULT_BACKEND in _BACKEND_CLASSES else next(iter(_BACKEND_CLASSES))
        if key in _ALIAS_TO_BACKEND:
            return _ALIAS_TO_BACKEND[key]
        if _DEFAULT_BACKEND in _BACKEND_CLASSES:
            return _DEFAULT_BACKEND
    raise KeyError(f"No backend registered for provider {provider!r}")


def get_backend_class(name_or_provider: str | None) -> type[Any]:
    """Return the registered backend class for a backend name or provider alias."""
    canonical = resolve_backend_name(name_or_provider)
    with _LOCK:
        cls = _BACKEND_CLASSES.get(canonical)
        if cls is None:
            raise KeyError(f"Unknown backend: {name_or_provider!r}")
        return cls


def read_configured_provider(data_dir: Path) -> str:
    """Read model.provider from profile/config.yaml without triggering credential resolution."""
    from model_setup import load_config

    config = load_config(Path(data_dir))
    model_cfg = config.get("model", {}) if isinstance(config, dict) else {}
    return str(model_cfg.get("provider") or "").strip() if isinstance(model_cfg, dict) else ""


def read_configured_model(data_dir: Path) -> tuple[str, str]:
    """Return (provider, model_id) from profile/config.yaml."""
    from model_setup import load_config

    config = load_config(Path(data_dir))
    model_cfg = config.get("model", {}) if isinstance(config, dict) else {}
    if not isinstance(model_cfg, dict):
        return "", ""
    return str(model_cfg.get("provider") or "").strip(), str(model_cfg.get("default") or "").strip()


class AutoBackend:
    """Factory resolving RuntimeBackend and AuthProvider instances from config or provider key."""

    @classmethod
    def from_provider(cls, provider: str | None) -> RuntimeBackend:
        canonical = resolve_backend_name(provider)
        with _LOCK:
            instance = _BACKEND_INSTANCES.get(canonical)
            if instance is None:
                backend_cls = _BACKEND_CLASSES[canonical]
                instance = backend_cls()
                _BACKEND_INSTANCES[canonical] = instance
            return instance

    @classmethod
    def from_config(cls, data_dir: Path) -> RuntimeBackend:
        provider = read_configured_provider(Path(data_dir))
        return cls.from_provider(provider)

    @classmethod
    def subscription_providers(cls) -> dict[str, str]:
        """Return mapping of UI subscription provider key -> config.yaml model.provider value."""
        _ensure_builtin_backends_loaded()
        with _LOCK:
            return {ukey: cprov for ukey, (_, cprov) in _AUTH_PROVIDER_MAP.items()}

    @classmethod
    def auth_provider(cls, provider: str) -> AuthProvider:
        _ensure_builtin_backends_loaded()
        key = str(provider or "").strip().lower()
        with _LOCK:
            entry = _AUTH_PROVIDER_MAP.get(key)
        if entry is None:
            raise KeyError(f"Unsupported subscription auth provider: {provider!r}")
        backend_name, _ = entry
        return cls.from_provider(backend_name).auth_provider(key)

    @classmethod
    def illustration_generator(cls, data_dir: Path) -> IllustrationGenerator:
        """Resolve the configured backend's IllustrationGenerator, falling back to CodexIllustrationGenerator."""
        data_path = Path(data_dir)
        backend = cls.from_config(data_path)
        factory = getattr(backend, "illustration_generator", None)
        if callable(factory):
            generator = factory(data_path)
            if generator is not None:
                return generator
        import life_illustration_generator

        return life_illustration_generator.CodexIllustrationGenerator(data_path)
