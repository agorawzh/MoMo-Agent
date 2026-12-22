"""Thin pluggable registration wrapper around existing DeepSeek SuperAgent & direct-HTTP providers."""
from __future__ import annotations

from collections.abc import Callable
import contextlib
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from backends.direct_http import DirectHttpOneshotRunner, run_direct_http_curator_loop
from backends.protocols import (
    AuthProvider,
    AuthStatus,
    BackendCapabilities,
    IllustrationGenerator,
    ModelSetupError,
    QuotaSnapshot,
)
from provider_notice import classify_provider_issue


def _stop_login_child(child: subprocess.Popen[Any]) -> None:
    if child.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


class CodexAuthProvider:
    """ChatGPT / Codex OAuth subscription provider (zero behavioral change)."""

    provider_id = "codex"
    config_provider = "openai-codex"

    def catalog(self, credentials: dict[str, Any] | None = None) -> list[str]:
        from codex_auth import get_codex_model_ids

        return list(
            get_codex_model_ids(
                access_token=(credentials or {}).get("api_key"),
                base_url=(credentials or {}).get("base_url"),
            )
        )

    def status(self) -> AuthStatus:
        from codex_auth import get_codex_auth_status

        connected = bool(get_codex_auth_status().get("logged_in"))
        return AuthStatus(
            provider=self.provider_id,
            connected=connected,
            models=tuple(self.catalog()),
            login_available=True,
        )

    def is_valid_auth_url(self, value: str) -> bool:
        url = urlsplit(value)
        if url.scheme != "https" or url.username or url.password or url.port not in {None, 443}:
            return False
        return url.hostname == "auth.openai.com" and url.path in {"/codex/device", "/oauth/authorize"}

    def login(
        self,
        authorize: Callable[..., None] = lambda **fields: None,
        flow: str = "device",
    ) -> None:
        if flow == "browser":
            from codex_auth import codex_browser_login, save_codex_tokens

            credentials = codex_browser_login(
                open_browser=False,
                timeout_seconds=300,
                on_authorize=lambda url: authorize(url=url, expiresAt=time.time() + 300),
            )
            save_codex_tokens(credentials["tokens"], last_refresh=credentials.get("last_refresh"))
            return

        from codex_auth import (
            CODEX_OAUTH_CLIENT_ID,
            exchange_authorization_code,
            poll_authorization_code,
            request_device_code,
            save_codex_tokens,
        )

        issuer = "https://auth.openai.com"
        device = request_device_code(issuer, CODEX_OAUTH_CLIENT_ID)
        authorize(url=issuer + "/codex/device", code=device["user_code"], expiresAt=time.time() + 300)
        response = poll_authorization_code(
            issuer,
            device_auth_id=device["device_auth_id"],
            user_code=device["user_code"],
            poll_interval=device["interval"],
        )
        tokens = exchange_authorization_code(issuer, CODEX_OAUTH_CLIENT_ID, response)
        save_codex_tokens(tokens)

    def resolve_credentials(self, model: str, *, auth_dir: Path | None = None) -> dict[str, Any]:
        del model
        from codex_auth import get_codex_auth_status, resolve_codex_runtime_credentials

        if not get_codex_auth_status(auth_dir=auth_dir).get("logged_in"):
            raise ModelSetupError("请先登录 Codex。", issue_kind="auth")
        return resolve_codex_runtime_credentials(auth_dir=auth_dir)

    def _probe_once(self, model: str, credentials: dict[str, Any]) -> None:
        from openai import OpenAI
        from codex_transport import apply_required_codex_headers, build_keepalive_http_client

        kwargs: dict[str, Any] = dict(
            api_key=credentials["api_key"],
            base_url=credentials["base_url"],
            timeout=30,
            max_retries=0,
        )
        transport = build_keepalive_http_client(base_url=credentials["base_url"])
        if transport is None:
            raise ModelSetupError("无法建立模型连接，请重试。")
        kwargs["http_client"] = transport
        apply_required_codex_headers(kwargs, access_token=credentials["api_key"], base_url=credentials["base_url"])
        with OpenAI(**kwargs) as client:
            with client.responses.create(
                model=model,
                instructions="Reply only OK.",
                input=[{"role": "user", "content": "Connection test. Reply OK."}],
                store=False,
                stream=True,
            ) as stream:
                text, completed = "", False
                for event in stream:
                    if event.type == "response.output_text.delta":
                        text += event.delta
                    elif event.type == "response.completed":
                        completed = event.response.status == "completed"
                    elif event.type in {"response.failed", "error"}:
                        notice = classify_provider_issue(
                            getattr(event, "error", None) or getattr(event, "response", None),
                            provider="codex",
                        )
                        if notice is not None:
                            raise ModelSetupError(notice["short_error"], issue_kind=notice["kind"])
                        raise ModelSetupError("Codex 连接验证失败，请检查订阅状态或更换模型。")
                if not text.strip() or not completed:
                    raise ModelSetupError("Codex 没有完成连接验证，请重试。")

    def probe(self, model: str, credentials: dict[str, Any]) -> None:
        try:
            self._probe_once(model, credentials)
        except Exception as exc:
            issue_kind = exc.issue_kind if isinstance(exc, ModelSetupError) else None
            status = getattr(exc, "status_code", None)
            if issue_kind is None and not isinstance(exc, ModelSetupError):
                classified = classify_provider_issue(exc, provider="codex", status_code=status)
                if classified is not None:
                    issue_kind = classified["kind"]
                elif status == 401:
                    issue_kind = "auth"
            if issue_kind != "auth":
                raise
            # Plan upgrades (e.g. Plus -> Pro) or server-side rotation can invalidate an access_token
            # before its local JWT exp; try one forced refresh before failing verification.
            refreshed: dict[str, Any] | None = None
            try:
                from codex_auth import get_codex_auth_status, resolve_codex_runtime_credentials

                if get_codex_auth_status().get("logged_in"):
                    refreshed = resolve_codex_runtime_credentials(force_refresh=True)
            except Exception as refresh_exc:
                print(
                    f"codex probe forced refresh failed: {type(refresh_exc).__name__}",
                    file=sys.stderr,
                )
            new_key = str((refreshed or {}).get("api_key") or "").strip()
            if not new_key or new_key == str(credentials.get("api_key") or "").strip():
                raise
            updated = {**credentials, **refreshed}
            self._probe_once(model, updated)
            credentials.update(refreshed)

    def quota(self) -> QuotaSnapshot | None:
        from provider_quota import fetch_codex_quota

        snap = fetch_codex_quota()
        return snap if snap.status == "ok" else None


class ClaudeAuthProvider:
    """Claude Code OAuth subscription provider (zero behavioral change)."""

    provider_id = "claude"
    config_provider = "anthropic"

    def catalog(self, credentials: dict[str, Any] | None = None) -> list[str]:
        from anthropic_transport import CLAUDE_MODELS

        return list(CLAUDE_MODELS)

    def status(self) -> AuthStatus:
        from anthropic_transport import find_claude_code_cli, is_claude_code_token_valid, read_claude_code_credentials

        credentials = read_claude_code_credentials()
        connected = bool(credentials and (is_claude_code_token_valid(credentials) or credentials.get("refreshToken")))
        available = find_claude_code_cli("claude") is not None
        return AuthStatus(
            provider=self.provider_id,
            connected=connected,
            models=tuple(self.catalog()),
            login_available=available,
        )

    def is_valid_auth_url(self, value: str) -> bool:
        url = urlsplit(value)
        if url.scheme != "https" or url.username or url.password or url.port not in {None, 443}:
            return False
        return url.hostname in {"claude.ai", "console.anthropic.com", "platform.claude.com"} and url.path == "/oauth/authorize"

    def login(
        self,
        authorize: Callable[..., None] = lambda **fields: None,
        flow: str = "device",
    ) -> None:
        from anthropic_transport import find_claude_code_cli

        cli = find_claude_code_cli("claude")
        if not cli:
            raise ModelSetupError("请先安装 Claude Code，再使用 Claude 订阅登录。")
        child = subprocess.Popen(
            [cli, "auth", "login", "--claudeai"],
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        def report() -> None:
            assert child.stdout is not None
            for line in child.stdout:
                for url in re.findall(r"https://[^\s\x1b<>\"']+", line):
                    with contextlib.suppress(ValueError):
                        if self.is_valid_auth_url(url):
                            authorize(url=url, expiresAt=time.time() + 300)

        reporter = threading.Thread(target=report, daemon=True)
        reporter.start()
        previous = signal.getsignal(signal.SIGTERM)

        def cancel(signum: int, frame: Any) -> None:
            _stop_login_child(child)
            raise SystemExit(130)

        signal.signal(signal.SIGTERM, cancel)
        try:
            if child.wait(timeout=300) != 0:
                raise ModelSetupError("Claude 登录没有完成，请重试。")
        finally:
            signal.signal(signal.SIGTERM, previous)
            _stop_login_child(child)
            reporter.join(timeout=1)

    def resolve_credentials(self, model: str) -> dict[str, Any]:
        from anthropic_transport import AnthropicAuthError, resolve_anthropic_credentials

        try:
            return resolve_anthropic_credentials(model=model)
        except AnthropicAuthError as exc:
            raise ModelSetupError(str(exc), issue_kind="auth") from exc

    def probe(self, model: str, credentials: dict[str, Any]) -> None:
        from anthropic_transport import build_anthropic_client, build_anthropic_kwargs, is_oauth_token

        token = credentials["api_key"]
        if not is_oauth_token(token):
            raise ModelSetupError("当前是 Claude API 凭据，请使用 Claude Code 登录订阅账号。")
        kwargs = build_anthropic_kwargs(
            model=model,
            messages=[{"role": "user", "content": "Reply only OK."}],
            tools=None,
            max_tokens=32,
            reasoning_config={"enabled": False},
            is_oauth=True,
            base_url=credentials["base_url"],
        )
        with build_anthropic_client(token, credentials["base_url"], timeout=30) as client:
            response = client.messages.create(**kwargs)
        if not any(getattr(block, "text", "").strip() for block in response.content):
            raise ModelSetupError("Claude 没有完成连接验证，请重试。")

    def quota(self) -> QuotaSnapshot | None:
        from provider_quota import fetch_claude_quota

        snap = fetch_claude_quota()
        return snap if snap.status == "ok" else None


class SuperAgentBackend:
    """RuntimeBackend delegating 100% to existing DSH SuperAgent + Direct HTTP stack."""

    name = "superagent"
    capabilities = BackendCapabilities(
        name="superagent",
        supports_gateway=True,
        supports_oneshot=True,
        supports_dream=True,
        supports_proactive=True,
        supports_life_illustrations=True,
        requires_api_key=False,
        subscription_providers=("codex", "claude"),
    )

    def __init__(self) -> None:
        self._auth: dict[str, AuthProvider] = {
            "codex": CodexAuthProvider(),
            "claude": ClaudeAuthProvider(),
        }

    def auth_provider(self, provider: str) -> AuthProvider:
        key = str(provider or "").strip().lower()
        if key in ("openai-codex", "codex"):
            return self._auth["codex"]
        if key in ("anthropic", "claude"):
            return self._auth["claude"]
        raise KeyError(f"SuperAgentBackend does not manage auth for {provider!r}")

    def oneshot_runner(self, data_dir: Path) -> DirectHttpOneshotRunner:
        return DirectHttpOneshotRunner(Path(data_dir))

    def illustration_generator(self, data_dir: Path) -> IllustrationGenerator:
        import life_illustration_generator

        return life_illustration_generator.CodexIllustrationGenerator(Path(data_dir))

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

        return run_direct_http_curator_loop(
            Path(data_dir),
            system_prompt,
            user_prompt,
            tools=interest_reading._CURATOR_TOOLS,
            search_fn=search_fn,
            extract_fn=extract_fn,
            discovered_urls=discovered_urls,
            url_validator=interest_reading.is_valid_direct_url,
            max_rounds=max_rounds,
            stop=stop,
        )

    def prepare(
        self,
        data_dir: Path,
        base_env: dict[str, str],
        *,
        progress: Callable[[str], None] = lambda phase: None,
    ) -> None:
        import superagent_runtime

        superagent_runtime.prepare_superagent(Path(data_dir), base_env, progress=progress)

    def run_gateway(
        self,
        data_dir: Path,
        connection: dict[str, Any],
        *,
        python_executable: Path,
        base_env: dict[str, str],
    ) -> None:
        import superagent_gateway

        superagent_gateway.run_superagent_gateway(
            Path(data_dir),
            connection,
            python_executable=Path(python_executable),
            base_env=base_env,
        )
