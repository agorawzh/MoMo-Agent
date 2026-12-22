"""Catalog-backed multi-model & protocol adaptation for MoMo custom API endpoints.

Adapts arbitrary LLM providers and multi-model gateways (direct vendors, CC Switch,
Magpie, Orca, OpenRouter, OneAPI/NewAPI, self-hosted proxies) by combining:
1. Protocol detection & base URL normalization (`google-generative-ai`,
   `anthropic-messages`, `openai-responses`, `openai-completions`).
2. Live metadata lookup against the bundled `@earendil-works/pi-ai` provider
   catalogs (`providers/data/*.json`) when present, with a curated built-in
   family table as offline/test fallback.
3. Self-healing migration for legacy `context_length: 128000` entries written by
   older Desktop builds, upgrading them to the model's real context window when
   the catalog knows it is larger while preserving explicit user overrides.
4. Protocol-validated `compat` filtering against `dsh-llm-pi-ai`'s offered
   compatibility switches so generated configs never fail strict DSH validation.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

MIN_CUSTOM_CONTEXT_WINDOW = 4_096
MAX_CUSTOM_CONTEXT_WINDOW = 10_000_000
LEGACY_DESKTOP_DEFAULT_CONTEXT_LENGTH = 128_000
DEFAULT_DEEPSEEK_CONTEXT_WINDOW = 128_000
DEFAULT_CUSTOM_MAX_OUTPUT_TOKENS_CAP = 65_536
DEFAULT_CUSTOM_STREAM_IDLE_TIMEOUT_MS = 120_000

_MINIMAX_DIRECT_HOSTS = frozenset({"api.minimaxi.com", "api.minimax.io"})
_MINIMAX_DEFAULT_OPENAI_PATHS = frozenset({
    "",
    "/v1",
    "/v1/chat/completions",
    "/v1/text/chatcompletion_v2",
})

SUPPORTED_WIRE_APIS = frozenset({
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
    "google-generative-ai",
})

# Exact offered compat switches per wire protocol, mirroring
# `@deepseek-ai/dsh-llm-pi-ai/src/catalog.ts` (`COMPAT_GATES`).
OFFERED_COMPAT_FIELDS_BY_API: dict[str, frozenset[str]] = {
    "openai-completions": frozenset({
        "supportsStore",
        "supportsDeveloperRole",
        "supportsReasoningEffort",
        "supportsUsageInStreaming",
        "supportsFinishReason",
        "maxTokensField",
        "requiresToolResultName",
        "requiresAssistantAfterToolResult",
        "requiresThinkingAsText",
        "requiresReasoningContentOnAssistantMessages",
        "thinkingFormat",
        "chatTemplateKwargs",
        "chatTemplateArgs",
        "supportsThinkingTokenBudget",
        "thinkingTokenBudgetField",
        "vllmPriority",
        "supportsStrictMode",
        "cacheControlFormat",
        "supportsLongCacheRetention",
    }),
    "openai-responses": frozenset({
        "supportsDeveloperRole",
        "supportsMaxOutputTokens",
        "supportsStrictMode",
        "supportsLongCacheRetention",
    }),
    "anthropic-messages": frozenset({
        "supportsEagerToolInputStreaming",
        "supportsLongCacheRetention",
        "supportsCacheControlOnTools",
        "supportsTemperature",
        "forceAdaptiveThinking",
        "allowEmptySignature",
        "supportsStrictTools",
    }),
    "google-generative-ai": frozenset(),
}

SUPPORTED_THINKING_FORMATS = frozenset({
    "openai",
    "deepseek",
    "openrouter",
    "together",
    "baseten",
    "zai",
    "qwen",
    "chat-template",
    "qwen-chat-template",
    "string-thinking",
    "ant-ling",
})

SUPPORTED_MAX_TOKENS_FIELDS = frozenset({"max_completion_tokens", "max_tokens"})
SUPPORTED_THINKING_BUDGET_FIELDS = frozenset({
    "thinking_token_budget",
    "thinking_budget",
    "thinking_budget_tokens",
})
SUPPORTED_CACHE_CONTROL_FORMATS = frozenset({"anthropic"})

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class ModelSpec:
    """Resolved model capability & compatibility facts."""

    model_id: str
    context_window: int | None = None
    max_tokens: int | None = None
    api: str | None = None
    compat: dict[str, Any] = field(default_factory=dict)
    host_matched: bool = False
    source: str = "builtin"


@dataclass(frozen=True)
class ResolvedCustomProfile:
    """Complete `momo-custom` / `google` profile resolution for DSH and direct HTTP."""

    wire_api: str
    dsh_base_url: str
    context_window: int | None
    default_max_tokens: int | None
    compat: dict[str, Any]
    stream_idle_timeout_ms: int
    catalog_source: str


# Curated fallback specs for major model families when `pi-ai` provider JSONs are
# absent (e.g., offline unit tests) or when a provider releases a minor revision
# ahead of the bundled catalog. Ordered from most specific to most general.
_BUILTIN_FAMILY_SPECS: tuple[tuple[re.Pattern[str], int, int], ...] = (
    # MiniMax
    (re.compile(r"^minimax-m(?:3|4)(?:$|[.-])"), 1_000_000, 262_144),
    (re.compile(r"^minimax-m2(?:\.\d+)?(?:$|[.-])"), 204_800, 131_072),
    # DeepSeek
    (re.compile(r"^deepseek-(?:v4|flash|pro)(?:$|[.-])"), 1_000_000, 131_072),
    (re.compile(r"^deepseek-(?:chat|reasoner|v3|r1)(?:$|[.-])"), 128_000, 65_536),
    # Moonshot / Kimi
    (re.compile(r"^(?:kimi-)?k3(?:\.\d+)?-256k(?:$|[.-])"), 262_144, 131_072),
    (re.compile(r"^(?:kimi-)?k3(?:\.\d+)?(?:$|[.-])"), 1_048_576, 131_072),
    (re.compile(r"^(?:kimi-)?k2(?:\.\d+)?(?:$|[.-])"), 262_144, 131_072),
    (re.compile(r"^moonshot-v1-128k$"), 128_000, 32_768),
    (re.compile(r"^moonshot-v1-32k$"), 32_768, 16_384),
    (re.compile(r"^moonshot-v1-8k$"), 8_192, 4_096),
    # Zhipu / Z.AI GLM
    (re.compile(r"^glm-5(?:\.\d+)?(?:$|[.-])"), 1_000_000, 131_072),
    (re.compile(r"^glm-4\.[5-9](?:$|[.-])"), 200_000, 131_072),
    (re.compile(r"^glm-4(?:$|[.-])"), 128_000, 16_384),
    # Qwen (cloud API slugs; local Ollama tags containing ':' are excluded before matching)
    (re.compile(r"^qwen3\.5(?:$|[.-])"), 1_000_000, 65_536),
    (re.compile(r"^qwen3(?:$|[.-])"), 262_144, 65_536),
    (re.compile(r"^qwen-max(?:$|[.-])"), 262_144, 32_768),
    (re.compile(r"^qwen-plus(?:$|[.-])"), 1_000_000, 32_768),
    (re.compile(r"^qwen-turbo(?:$|[.-])"), 1_000_000, 16_384),
    # Xiaomi MiMo
    (re.compile(r"^mimo-v2(?:\.\d+)?(?:$|[.-])"), 1_048_576, 131_072),
    # Anthropic Claude
    (re.compile(r"^claude-(?:opus|sonnet|fable)-(?:4\.[6-9]|5)(?:$|[.-])"), 1_000_000, 128_000),
    (re.compile(r"^claude-(?:opus|sonnet|haiku)-(?:4|3\.7|3\.5|3)(?:$|[.-])"), 200_000, 64_000),
    # OpenAI GPT & reasoning models
    (re.compile(r"^gpt-5(?:\.\d+)?(?:$|[.-])"), 400_000, 128_000),
    (re.compile(r"^gpt-4\.1(?:$|[.-])"), 1_047_576, 32_768),
    (re.compile(r"^gpt-4o(?:$|[.-])"), 128_000, 16_384),
    (re.compile(r"^o[34](?:$|[.-])"), 200_000, 100_000),
    # Google Gemini
    (re.compile(r"^gemini-(?:2\.5|3|4)(?:$|[.-])"), 1_048_576, 65_536),
    # xAI Grok
    (re.compile(r"^grok-(?:3|4)(?:$|[.-])"), 256_000, 65_536),
)


def parse_custom_context_window(raw: object) -> int | None:
    """Validate optional `model.context_length` as a bounded positive integer."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        value = int(text)
    else:
        return None
    if MIN_CUSTOM_CONTEXT_WINDOW <= value <= MAX_CUSTOM_CONTEXT_WINDOW:
        return value
    return None


def is_anthropic_compatible_url(base_url: str) -> bool:
    """Return True when `base_url` points to Anthropic or a third-party `/anthropic` route."""
    text = str(base_url or "").strip()
    if not text:
        return False
    parsed = urlsplit(text)
    host = (parsed.hostname or "").lower()
    if host == "api.anthropic.com":
        return True
    segments = [seg.lower() for seg in parsed.path.split("/") if seg]
    return "anthropic" in segments


def _is_minimax_direct_anthropic_upgrade(base_url: str) -> bool:
    """Return True for direct MiniMax OpenAI-compat URLs that support native Anthropic Messages + prompt caching."""
    text = str(base_url or "").strip()
    if not text:
        return False
    parsed = urlsplit(text)
    host = (parsed.hostname or "").lower()
    if host not in _MINIMAX_DIRECT_HOSTS:
        return False
    path = parsed.path.rstrip("/").lower()
    return path in _MINIMAX_DEFAULT_OPENAI_PATHS


def normalize_anthropic_base_url(base_url: str) -> str:
    """Normalize an Anthropic Messages base URL so SDKs appending `/v1/messages` never double `/v1`.

    For direct MiniMax hosts (`api.minimaxi.com`, `api.minimax.io`), maps default OpenAI paths
    such as `/v1` onto `/anthropic` so both DSH (`pi-ai`) and direct Anthropic SDK calls target
    MiniMax's native Anthropic-compatible endpoint with explicit `cache_control` prompt caching.
    """
    text = str(base_url or "").strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    lower = path.lower()
    for suffix in ("/v1/messages", "/messages", "/v1/chat/completions", "/v1/text/chatcompletion_v2", "/v1"):
        if lower.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    if host in _MINIMAX_DIRECT_HOSTS:
        segments = [seg.lower() for seg in path.split("/") if seg]
        if "anthropic" not in segments:
            path = f"{path}/anthropic" if path else "/anthropic"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def normalize_google_gemini_base_url(base_url: str) -> str:
    """Normalize a Google Gemini OpenAI-compat URL (e.g. `.../v1beta/openai`) to native Gemini base URL."""
    parsed = urlsplit(str(base_url or "").strip())
    path = parsed.path.rstrip("/")
    if path.lower().endswith("/openai"):
        path = path[: -len("/openai")].rstrip("/")
    if not path:
        path = "/v1beta"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def detect_custom_wire_api(base_url: str, model_cfg: dict[str, Any] | None = None) -> str:
    """Resolve the wire protocol for a custom API endpoint (explicit `model.api` > URL rules)."""
    if isinstance(model_cfg, dict):
        explicit = str(model_cfg.get("api") or "").strip().lower()
        if explicit in SUPPORTED_WIRE_APIS:
            return explicit
    parsed = urlsplit(str(base_url or "").strip())
    host = (parsed.hostname or "").lower()
    if host == "generativelanguage.googleapis.com":
        return "google-generative-ai"
    if is_anthropic_compatible_url(base_url) or _is_minimax_direct_anthropic_upgrade(base_url):
        return "anthropic-messages"
    if host == "api.openai.com":
        return "openai-responses"
    return "openai-completions"


def canonical_custom_endpoint_url(base_url: str, model_cfg: dict[str, Any] | None = None) -> str:
    """Return the canonical effective endpoint URL shared by protocol routing and provider scoping."""
    cleaned = str(base_url or "").strip()
    if not cleaned:
        return ""
    wire_api = detect_custom_wire_api(cleaned, model_cfg)
    if wire_api == "google-generative-ai":
        return normalize_google_gemini_base_url(cleaned)
    if wire_api == "anthropic-messages":
        return normalize_anthropic_base_url(cleaned)
    return cleaned


def filter_offered_compat(wire_api: str, raw_compat: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only compat switches that `dsh-llm-pi-ai` accepts for `wire_api`."""
    if not isinstance(raw_compat, dict):
        return {}
    allowed = OFFERED_COMPAT_FIELDS_BY_API.get(wire_api)
    if not allowed:
        return {}
    filtered: dict[str, Any] = {}
    for key, val in raw_compat.items():
        if key not in allowed or val is None:
            continue
        if key == "thinkingFormat" and (not isinstance(val, str) or val not in SUPPORTED_THINKING_FORMATS):
            continue
        if key == "maxTokensField" and (not isinstance(val, str) or val not in SUPPORTED_MAX_TOKENS_FIELDS):
            continue
        if key == "thinkingTokenBudgetField" and (not isinstance(val, str) or val not in SUPPORTED_THINKING_BUDGET_FIELDS):
            continue
        if key == "cacheControlFormat" and (not isinstance(val, str) or val not in SUPPORTED_CACHE_CONTROL_FORMATS):
            continue
        if key in ("chatTemplateKwargs", "chatTemplateArgs") and (not isinstance(val, dict) or not val):
            continue
        filtered[key] = val
    return filtered


def _normalize_model_slug(model_id: str) -> str:
    """Normalize vendor prefixes (`openrouter` / aggregator namespaces) and `:tag` suffixes."""
    slug = str(model_id or "").strip().lower()
    if slug.startswith("~"):
        slug = slug[1:]
    if "/" in slug:
        slug = slug.rsplit("/", 1)[-1]
    if ":" in slug:
        base, tag = slug.split(":", 1)
        if tag in ("free", "extended", "thinking", "exacto", "tee", "nitro", "floor", "online"):
            slug = base
    return slug


def _is_local_ollama_tag(model_id: str, host: str) -> bool:
    """Avoid injecting cloud specs onto local Ollama/LMStudio tagged models like `qwen3:32b`."""
    if host in _LOCAL_HOSTS and ":" in model_id:
        return True
    if ":" in model_id:
        _, tag = model_id.rsplit(":", 1)
        if tag.lower() not in ("free", "extended", "thinking", "exacto", "tee", "nitro", "floor", "online"):
            return True
    return False


@lru_cache(maxsize=8)
def _load_pi_ai_catalog_index(
    catalog_dir_str: str,
) -> tuple[
    dict[tuple[str, str, str], ModelSpec],
    dict[tuple[str, str], ModelSpec],
    dict[str, ModelSpec],
    dict[str, ModelSpec],
]:
    """Load and index `@earendil-works/pi-ai/dist/providers/data/*.json` once per directory."""
    by_host_api_id: dict[tuple[str, str, str], ModelSpec] = {}
    by_host_id: dict[tuple[str, str], ModelSpec] = {}
    by_exact_id: dict[str, ModelSpec] = {}
    by_slug: dict[str, ModelSpec] = {}

    catalog_dir = Path(catalog_dir_str)
    if not catalog_dir.is_dir():
        return by_host_api_id, by_host_id, by_exact_id, by_slug

    for json_path in sorted(catalog_dir.glob("*.json")):
        try:
            doc = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        for api_name, bucket in doc.items():
            if api_name not in SUPPORTED_WIRE_APIS or not isinstance(bucket, dict):
                continue
            for entry in bucket.values():
                if not isinstance(entry, dict):
                    continue
                if entry.get("type", "chat") != "chat":
                    continue
                raw_id = str(entry.get("id") or "").strip()
                if not raw_id or raw_id.startswith("~"):
                    continue
                ctx = parse_custom_context_window(entry.get("contextWindow"))
                max_tok = entry.get("maxTokens")
                if not isinstance(max_tok, int) or isinstance(max_tok, bool) or max_tok <= 0:
                    max_tok = None
                raw_compat = entry.get("compat") if isinstance(entry.get("compat"), dict) else {}
                host = (urlsplit(str(entry.get("baseUrl") or "")).hostname or "").lower()
                id_lower = raw_id.lower()
                slug = _normalize_model_slug(raw_id)

                host_spec = ModelSpec(
                    model_id=raw_id,
                    context_window=ctx,
                    max_tokens=max_tok,
                    api=api_name,
                    compat=dict(raw_compat),
                    host_matched=True,
                    source="pi-ai-host",
                )
                generic_spec = ModelSpec(
                    model_id=raw_id,
                    context_window=ctx,
                    max_tokens=max_tok,
                    api=api_name,
                    compat={},
                    host_matched=False,
                    source="pi-ai-model",
                )
                if host:
                    by_host_api_id.setdefault((host, api_name, id_lower), host_spec)
                    by_host_id.setdefault((host, id_lower), host_spec)
                # Prefer direct-vendor entries for cross-catalog slug lookups; keep aggregator
                # entries (OpenRouter/Vercel/OpenCode) scoped to exact IDs or their own host so
                # aggregator-specific context windows never override direct vendor endpoints.
                is_aggregator = json_path.stem in ("openrouter", "vercel-ai-gateway", "opencode")
                if id_lower not in by_exact_id or not is_aggregator:
                    by_exact_id[id_lower] = generic_spec
                if slug and not is_aggregator and slug not in by_slug:
                    by_slug[slug] = generic_spec

    return by_host_api_id, by_host_id, by_exact_id, by_slug


def lookup_model_spec(
    model_id: str,
    *,
    base_url: str = "",
    wire_api: str = "",
    catalog_dirs: Sequence[Path] = (),
) -> ModelSpec | None:
    """Resolve model metadata via host+api match, host match, cross-catalog ID, then family fallback."""
    clean_id = str(model_id or "").strip()
    if not clean_id:
        return None
    host = (urlsplit(str(base_url or "")).hostname or "").lower()
    if _is_local_ollama_tag(clean_id, host):
        return None

    id_lower = clean_id.lower()
    slug = _normalize_model_slug(clean_id)

    for catalog_dir in catalog_dirs:
        if not catalog_dir:
            continue
        by_host_api_id, by_host_id, by_exact_id, by_slug = _load_pi_ai_catalog_index(str(Path(catalog_dir)))
        if host and wire_api:
            found = by_host_api_id.get((host, wire_api, id_lower))
            if found is not None:
                return found
        if host:
            found = by_host_id.get((host, id_lower))
            if found is not None:
                return found
        found = by_exact_id.get(id_lower)
        if found is not None:
            return found
        if slug:
            found = by_slug.get(slug)
            if found is not None:
                return found

    # Built-in family fallback (used when pi-ai catalogs are absent or model is a newer snapshot).
    if slug:
        for pattern, ctx_window, max_tokens in _BUILTIN_FAMILY_SPECS:
            if pattern.match(slug):
                return ModelSpec(
                    model_id=clean_id,
                    context_window=ctx_window,
                    max_tokens=max_tokens,
                    api=None,
                    compat={},
                    host_matched=False,
                    source="builtin",
                )
    return None


def resolve_effective_context_window(
    model_cfg: dict[str, Any],
    *,
    spec: ModelSpec | None,
    provider: str = "",
) -> tuple[int | None, str]:
    """Combine configured `context_length` with catalog knowledge, healing legacy 128K stamps."""
    configured = parse_custom_context_window(model_cfg.get("context_length"))
    explicit = bool(model_cfg.get("context_length_explicit"))
    catalog_window = spec.context_window if spec is not None else None

    if configured is not None:
        # Older DesktopModel builds unconditionally wrote `context_length: 128000` for every custom
        # API model. Automatically upgrade that legacy stamp when the catalog knows the model has a
        # larger real window (e.g., MiniMax-M3.1-Flash = 1,000,000, Kimi K2.6 = 262,144), unless the
        # user explicitly marked `context_length_explicit: true`.
        if (
            configured == LEGACY_DESKTOP_DEFAULT_CONTEXT_LENGTH
            and not explicit
            and catalog_window is not None
            and catalog_window > LEGACY_DESKTOP_DEFAULT_CONTEXT_LENGTH
        ):
            return catalog_window, f"{spec.source}:upgraded-legacy-128k"
        return configured, "configured"

    if catalog_window is not None:
        return catalog_window, spec.source if spec is not None else "catalog"

    if provider == "deepseek" or str(model_cfg.get("provider") or "").strip().lower() == "deepseek":
        return DEFAULT_DEEPSEEK_CONTEXT_WINDOW, "default-deepseek"

    return None, "default"


def resolve_custom_model_profile(
    model_id: str,
    *,
    base_url: str,
    model_cfg: dict[str, Any],
    provider: str = "custom",
    catalog_dirs: Sequence[Path] = (),
) -> ResolvedCustomProfile:
    """Resolve wire protocol, normalized base URL, capacities, and DSH-safe compat switches."""
    wire_api = detect_custom_wire_api(base_url, model_cfg)
    dsh_base_url = canonical_custom_endpoint_url(base_url, model_cfg)
    host = (urlsplit(dsh_base_url).hostname or "").lower()

    spec = lookup_model_spec(
        model_id,
        base_url=dsh_base_url,
        wire_api=wire_api,
        catalog_dirs=catalog_dirs,
    )
    context_window, catalog_source = resolve_effective_context_window(
        model_cfg,
        spec=spec,
        provider=provider,
    )

    compat: dict[str, Any] = {}
    if (
        spec is not None
        and spec.host_matched
        and spec.api == wire_api
        and spec.compat
        and not (host == "api.openai.com" and wire_api == "openai-responses")
    ):
        compat.update(filter_offered_compat(wire_api, spec.compat))
    if wire_api == "openai-completions" and host != "api.openai.com":
        # Always omit OpenAI-only `store: false` on third-party endpoints that reject unknown fields.
        compat["supportsStore"] = False

    default_max_tokens = spec.max_tokens if spec is not None else None
    if default_max_tokens is not None:
        if default_max_tokens > DEFAULT_CUSTOM_MAX_OUTPUT_TOKENS_CAP:
            default_max_tokens = DEFAULT_CUSTOM_MAX_OUTPUT_TOKENS_CAP
        if context_window is not None and default_max_tokens > context_window:
            default_max_tokens = context_window

    return ResolvedCustomProfile(
        wire_api=wire_api,
        dsh_base_url=dsh_base_url,
        context_window=context_window,
        default_max_tokens=default_max_tokens,
        compat=compat,
        stream_idle_timeout_ms=DEFAULT_CUSTOM_STREAM_IDLE_TIMEOUT_MS,
        catalog_source=catalog_source,
    )
