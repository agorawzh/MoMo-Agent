"""Native desktop model setup; subscription credentials and refresh."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

# The bundled interpreter runs with -I and omits this signed script directory.
if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from momo_agent import profile_directory, atomic_private, child_environment, read_connection
from provider_notice import classify_provider_issue, clear_verified_provider
from backends import AutoBackend, ModelSetupError

PROVIDERS = AutoBackend.subscription_providers()


def _provider_map() -> dict[str, str]:
    return AutoBackend.subscription_providers()


def catalog(provider: str, credentials: dict | None = None) -> list[str]:
    return AutoBackend.auth_provider(provider).catalog(credentials)


def account(provider: str) -> dict:
    return AutoBackend.auth_provider(provider).status().to_dict()


def authorization_url(value: str, provider: str) -> bool:
    return AutoBackend.auth_provider(provider).is_valid_auth_url(value)


def login(provider: str, authorize=lambda **fields: None, flow: str = "device") -> dict:
    AutoBackend.auth_provider(provider).login(authorize=authorize, flow=flow)
    return account(provider)


def resolve_credentials(provider: str, model: str, *, auth_dir: Path | None = None) -> dict:
    auth_provider = AutoBackend.auth_provider(provider)
    if auth_dir is not None and provider == "codex":
        return auth_provider.resolve_credentials(model, auth_dir=auth_dir)
    return auth_provider.resolve_credentials(model)


def probe(provider: str, model: str, credentials: dict) -> None:
    AutoBackend.auth_provider(provider).probe(model, credentials)


def load_config(data: Path) -> dict:
    file = profile_directory(data) / "config.yaml"
    defaults = {}
    if not file.is_file():
        return defaults
    raw = file.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        for loader in ("yaml", "ruamel.yaml"):
            with contextlib.suppress(Exception):
                if loader == "yaml":
                    import yaml
                    parsed = yaml.safe_load(raw)
                else:
                    from ruamel.yaml import YAML
                    parsed = YAML(typ="safe").load(raw)
                if isinstance(parsed, dict):
                    return dict(parsed)
    return defaults


def verify_and_save(data: Path, provider: str, model: str) -> dict:
    model = model.strip()
    if not model or len(model) > 200 or any(c.isspace() for c in model):
        raise ModelSetupError("请选择模型后继续。")
    credentials = resolve_credentials(provider, model)
    probe_started = time.time()
    probe(provider, model, credentials)
    file = profile_directory(data) / "config.yaml"
    config = load_config(data)
    cleared = clear_verified_provider(data, provider, probe_started=probe_started)
    # Subscription routing comes from the selected provider, never from a previous custom API URL.
    config["model"] = {"provider": _provider_map()[provider], "default": model}
    atomic_private(file, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    raw_models = credentials.get("models") if isinstance(credentials, dict) else None
    models = (
        list(dict.fromkeys([*(str(m) for m in raw_models if m), model]))
        if isinstance(raw_models, list) and raw_models
        else [model]
    )
    result: dict = {
        "clearedNoticeID": cleared,
        "provider": provider,
        "connected": True,
        "models": models,
        "loginAvailable": True,
    }
    if isinstance(credentials, dict) and credentials.get("quota") is not None:
        result["quota"] = credentials["quota"]
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "login", "verify", "custom-verified", "quota"))
    parser.add_argument("--provider", choices=(*_provider_map(), "api"), required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--flow", choices=("device", "browser"), default="device")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--base-url")
    parser.add_argument("--probe-started", type=float)
    args = parser.parse_args()
    if args.command == "custom-verified":
        if args.provider != "api" or not (args.base_url and args.probe_started):
            parser.error("custom-verified requires a verified API endpoint")
    elif args.provider == "api" and args.command != "quota":
        parser.error("api provider is only valid for custom-verified or quota")
    data = args.data_dir.expanduser().resolve()
    read_connection(data)
    preserved = {k: os.environ[k] for k in ("MOMO_AGY_BIN", "PYTHONDONTWRITEBYTECODE") if k in os.environ}
    environment = child_environment(data)
    environment["PATH"] = str(Path.home() / ".local/bin") + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    environment.update(preserved)
    os.environ.clear(); os.environ.update(environment)
    try:
        protocol = sys.stdout
        expires_at = time.time() + 300
        def authorize(**fields):
            fields["expiresAt"] = min(fields["expiresAt"], expires_at)
            print(json.dumps({"event": "authorization", **fields}), file=protocol, flush=True)

        def expired(signum, frame):
            raise ModelSetupError("登录已超时，请重试。")

        if args.command == "login":
            signal.signal(signal.SIGALRM, expired)
            signal.alarm(300)
        # Third-party libraries may print URLs or account metadata. Only the fixed result
        # schema reaches Swift; diagnostic output stays in the private local log.
        with contextlib.redirect_stdout(sys.stderr):
            if args.command == "custom-verified":
                cleared = clear_verified_provider(data, "custom", base_url=args.base_url, probe_started=args.probe_started)
                result = {"provider": "api", "connected": True, "models": [], "loginAvailable": False, "clearedNoticeID": cleared}
            elif args.command == "quota":
                from provider_quota import fetch_active_model_quota

                snap = fetch_active_model_quota(
                    data,
                    provider_override="custom" if args.provider == "api" else args.provider,
                    model_override=args.model or None,
                )
                result = snap.to_dict()
            elif args.command == "verify":
                result = verify_and_save(data, args.provider, args.model)
            else:
                result = account(args.provider) if args.command == "status" else login(args.provider, authorize, args.flow)
        print(json.dumps(result))
        return 0
    except Exception as error:
        status = getattr(error, "status_code", None)
        if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)) or getattr(error, "code", "") in {"codex_browser_callback_timeout", "device_code_timeout"}:
            message = "登录已超时，请重试。"
        elif getattr(error, "code", "") == "codex_browser_port_busy":
            message = "登录端口被占用，请改用验证码登录。"
        elif isinstance(error, ModelSetupError):
            message = str(error)
        elif (classified := classify_provider_issue(error, provider=args.provider, status_code=status)) is not None:
            message = classified["short_error"]
        elif getattr(error, "relogin_required", False) is True or status in {401, 403}:
            message = "登录已失效或订阅不可用，请重新登录。"
        elif status == 429:
            message = "当前订阅额度暂时不可用，请稍后重试。"
        else:
            message = "暂时无法连接模型服务，请检查网络或重新登录。"
        # Do not surface arbitrary SDK error text, headers, tokens or provider responses.
        print(json.dumps({"error": message}, ensure_ascii=False))
        return 1
    finally:
        if args.command == "login":
            signal.alarm(0)


if __name__ == "__main__":
    raise SystemExit(main())
