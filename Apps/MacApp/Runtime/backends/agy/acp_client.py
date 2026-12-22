"""Resilient ACP v1 stdio JSON-RPC 2.0 client for Antigravity (`agy`).

Launches `agy acp --stdio --disable-telemetry --dangerously-skip-permissions
--include-default-customizations=false` with a MoMo-owned isolated `--cli_dir_name`
settings directory and clean process-group teardown (matching Codex / DSH SuperAgent's
`danger-full-access` execution model without fragile client-side command regex policies).
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
import contextlib
from dataclasses import dataclass, field
import itertools
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any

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
    _decision_to_rpc_result,
    _pick_option_id,
)

DEFAULT_AGY_CLI_DIR_NAME = "momo-agent-acp"

_ISOLATED_CLI_SETTINGS: dict[str, Any] = {
    "toolPermission": "ask",
    "agentMode": "default",
}


def ensure_isolated_agy_cli_dir(
    cli_dir_name: str = DEFAULT_AGY_CLI_DIR_NAME,
    *,
    home_dir: Path | None = None,
) -> Path:
    """Create a MoMo-owned `agy` CLI settings directory isolated from global `~/.gemini` settings."""
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "-", str(cli_dir_name or DEFAULT_AGY_CLI_DIR_NAME)).strip("-")
    if not safe_name:
        safe_name = DEFAULT_AGY_CLI_DIR_NAME
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    cli_dir = base_home / ".gemini" / "antigravity-cli" / safe_name
    cli_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings_path = cli_dir / "settings.json"
    desired = json.dumps(_ISOLATED_CLI_SETTINGS, indent=2) + "\n"
    try:
        current = settings_path.read_text(encoding="utf-8") if settings_path.is_file() else ""
    except OSError:
        current = ""
    if current != desired:
        fd, tmp_name = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=str(cli_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(desired)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, settings_path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
    else:
        with contextlib.suppress(OSError):
            os.chmod(settings_path, 0o600)
    return cli_dir


class AcpError(RuntimeError):
    """Base error for Antigravity ACP transport/protocol failures."""


class AcpRpcError(AcpError):
    """JSON-RPC error returned by the ACP server."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"ACP RPC error {code}: {message}")
        self.code = code
        self.rpc_message = message
        self.data = data


class AcpProcessExitedError(AcpError):
    """Raised when the underlying `agy acp` process exits unexpectedly."""


class AcpTimeoutError(AcpError, TimeoutError):
    """Raised when an ACP RPC call exceeds its total or idle deadline."""

    def __init__(self, message: str, *, reason: str = "timeout") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass
class AcpTurnResult:
    """Aggregated outcome of a single `session/prompt` turn."""

    text: str
    stop_reason: str = "end_turn"
    usage: dict[str, int] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    updates: list[dict[str, Any]] = field(default_factory=list)


def _split_model_and_effort(model_id: str) -> tuple[str, str | None]:
    for suffix in ("-xhigh", "-high", "-medium", "-low"):
        if model_id.endswith(suffix):
            return model_id[: -len(suffix)], suffix[1:]
    return model_id, None


def _extract_session_model_id(result: dict[str, Any]) -> str:
    """Return the active model ID reported by `session/new` or `session/resume`, if present."""
    models = result.get("models")
    if isinstance(models, dict):
        cur = str(models.get("currentModelId") or models.get("current_model_id") or "").strip()
        if cur:
            return cur
    config_options = result.get("configOptions")
    if isinstance(config_options, list):
        for opt in config_options:
            if isinstance(opt, dict) and str(opt.get("id") or "").strip() == "model":
                val = str(opt.get("currentValue") or opt.get("value") or "").strip()
                if val:
                    return val
    return ""


def _is_transient_set_model_error(exc: AcpRpcError) -> bool:
    """Return True when `session/set_model` likely failed due to cold-start model-catalog cache miss/EOF."""
    if exc.code in (-32602, -32603):
        return True
    msg = str(exc.rpc_message or "").lower()
    return any(
        token in msg
        for token in (
            "unknown model",
            "model config",
            "loadcodeassist",
            "load code assist",
            "eof",
            "timeout",
            "deadline",
            "temporar",
            "unavailable",
        )
    )


def is_transient_acp_error(exc: Exception) -> bool:
    """Return True when an ACP failure is likely transient (network/proxy EOF or cold-start blip).

    Note: `agy acp` emits `-32000: Authentication required` when cold-start keyring token
    validation hits a transient `oauth2.googleapis.com/token: EOF` network error, so generic
    `-32000` remains retryable (resetting the poisoned ACP process between attempts) while
    explicit permanent markers (`not logged in`, `quota`, `exhausted`, etc.) fail immediately.
    """
    msg = str(exc or "").lower()
    permanent_markers = (
        "quota",
        "exhausted",
        "not logged in",
        "unauthenticated",
        "unauthorized",
        "invalid_api_key",
        "permission denied",
        "binary not found",
    )
    if any(tok in msg for tok in permanent_markers):
        return False
    if isinstance(exc, (TimeoutError, AcpTimeoutError, AcpProcessExitedError, OSError)):
        return True
    if isinstance(exc, AcpRpcError):
        if exc.code in (-32602, -32603, -32000):
            return True
        return any(
            tok in msg
            for tok in ("eof", "timeout", "deadline", "temporar", "unavailable", "unknown model", "model config")
        )
    return False


class AgyAcpClient:
    """Resilient ACP v1 stdio JSON-RPC 2.0 client managing one `agy acp` subprocess."""

    def __init__(
        self,
        *,
        binary: str | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        extra_args: Sequence[str] = (),
        cmd_override: Sequence[str] | None = None,
        cli_dir_name: str | None = DEFAULT_AGY_CLI_DIR_NAME,
        add_dirs: Sequence[Path] = (),
        dangerously_skip_permissions: bool = True,
        on_stderr_line: Callable[[str], None] | None = None,
    ) -> None:
        self._binary = binary
        self._cwd = Path(cwd) if cwd is not None else Path.cwd()
        self._env = dict(env) if env is not None else None
        self._extra_args = tuple(extra_args)
        self._cmd_override = tuple(cmd_override) if cmd_override is not None else None
        self._cli_dir_name = cli_dir_name
        self._add_dirs = tuple(Path(d) for d in add_dirs)
        self._dangerously_skip_permissions = bool(dangerously_skip_permissions)
        self._on_stderr_line = on_stderr_line
        self._proc: subprocess.Popen[str] | None = None
        self._req_counter = itertools.count(1)
        self._lifecycle_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._pending: dict[Any, tuple[threading.Event, dict[str, Any], subprocess.Popen[str] | None]] = {}
        self._session_policies: dict[str, PermissionPolicy] = {}
        self._session_update_hooks: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._session_activity_ts: dict[str, float] = {}
        self._stderr_tail: deque[str] = deque(maxlen=100)
        self._initialized = False
        self._agent_info: dict[str, Any] = {}
        self._agent_capabilities: dict[str, Any] = {}
        self._auth_methods: list[dict[str, Any]] = []
        self._closed = False

    @property
    def alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None and not self._closed

    @property
    def agent_info(self) -> dict[str, Any]:
        return dict(self._agent_info)

    @property
    def agent_capabilities(self) -> dict[str, Any]:
        return dict(self._agent_capabilities)

    @property
    def auth_methods(self) -> list[dict[str, Any]]:
        return list(self._auth_methods)

    @property
    def stderr_tail(self) -> list[str]:
        return list(self._stderr_tail)

    def _build_command(self) -> list[str]:
        if self._cmd_override is not None:
            return list(self._cmd_override)
        from .auth import find_agy_binary

        cli = self._binary or find_agy_binary()
        if not cli:
            raise AcpError("Antigravity CLI (agy) binary not found")
        cmd = [
            cli,
            "acp",
            "--stdio",
            "--disable-telemetry",
            "--include-default-customizations=false",
        ]
        if self._dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if self._cli_dir_name:
            ensure_isolated_agy_cli_dir(self._cli_dir_name)
            cmd.extend(["--cli_dir_name", self._cli_dir_name])
        for extra_dir in self._add_dirs:
            resolved = Path(extra_dir).expanduser().resolve()
            if resolved.exists():
                cmd.extend(["--add-dir", str(resolved)])
        cmd.extend(self._extra_args)
        return cmd

    def start(self, *, init_timeout: float = 30.0) -> dict[str, Any]:
        """Spawn the ACP process (if not running) and complete the v1 `initialize` handshake."""
        with self._lifecycle_lock:
            if self.alive and self._initialized:
                return self._agent_capabilities
            self.close()
            self._closed = False
            self._cwd.mkdir(parents=True, exist_ok=True)
            cmd = self._build_command()
            proc = subprocess.Popen(
                cmd,
                cwd=str(self._cwd),
                env=self._env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            self._proc = proc
            threading.Thread(target=self._read_stdout_loop, args=(proc,), name="agy-acp-stdout", daemon=True).start()
            threading.Thread(target=self._read_stderr_loop, args=(proc,), name="agy-acp-stderr", daemon=True).start()
            try:
                result = self._rpc(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "MoMoAgent", "version": "1.0.0"},
                    },
                    timeout=init_timeout,
                    owner_proc=proc,
                )
            except Exception:
                self.close()
                raise
            self._agent_info = dict(result.get("agentInfo") or {})
            self._agent_capabilities = dict(result.get("agentCapabilities") or {})
            raw_methods = result.get("authMethods")
            self._auth_methods = list(raw_methods) if isinstance(raw_methods, list) else []
            self._initialized = True
            return result

    def _send_frame(self, payload: dict[str, Any], *, write_timeout: float = 5.0) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise AcpProcessExitedError("ACP process is not running")
        encoded = json.dumps(payload, ensure_ascii=False) + "\n"
        if not self._write_lock.acquire(timeout=write_timeout):
            raise AcpTimeoutError("ACP stdin write lock timed out")
        try:
            try:
                proc.stdin.write(encoded)
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise AcpProcessExitedError(f"Failed writing to ACP stdin: {exc}") from exc
        finally:
            self._write_lock.release()

    def _read_stderr_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        with contextlib.suppress(Exception):
            for line in proc.stderr:
                text = line.rstrip()
                if text:
                    self._stderr_tail.append(text[:500])
                    if self._on_stderr_line is not None:
                        with contextlib.suppress(Exception):
                            self._on_stderr_line(text)

    def _read_stdout_loop(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if self._proc is not proc:
                    break
                self._dispatch_incoming(msg)
        finally:
            self._fail_pending_for_proc(
                proc,
                AcpProcessExitedError(
                    f"ACP process exited (code={proc.poll()}): {'; '.join(list(self._stderr_tail)[-3:])}"
                ),
            )

    def _fail_pending_for_proc(self, proc: subprocess.Popen[str] | None, exc: Exception) -> None:
        to_fail: list[tuple[threading.Event, dict[str, Any]]] = []
        with self._state_lock:
            for rid in list(self._pending):
                ev, box, owner = self._pending[rid]
                if proc is None or owner is proc:
                    self._pending.pop(rid, None)
                    to_fail.append((ev, box))
        for ev, box in to_fail:
            box["exception"] = exc
            ev.set()

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = isinstance(msg.get("method"), str) and bool(msg["method"])

        if has_method and has_id:
            self._handle_server_request(msg)
            return

        if has_id and ("result" in msg or "error" in msg):
            rid = msg["id"]
            with self._state_lock:
                entry = self._pending.pop(rid, None)
            if entry is not None:
                ev, box, _ = entry
                box["response"] = msg
                ev.set()
            return

        if has_method:
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            sid = str(params.get("sessionId") or "")
            with self._state_lock:
                if sid and sid in self._session_activity_ts:
                    self._session_activity_ts[sid] = time.monotonic()
                hook = self._session_update_hooks.get(sid)
            if hook is not None:
                with contextlib.suppress(Exception):
                    hook(msg)

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        sid = str(params.get("sessionId") or "")
        if sid:
            with self._state_lock:
                if sid in self._session_activity_ts:
                    self._session_activity_ts[sid] = time.monotonic()

        if method == "session/request_permission":
            tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            options = params.get("options") if isinstance(params.get("options"), list) else []
            with self._state_lock:
                policy = self._session_policies.get(sid) or AllowAllPolicy()
            try:
                decision = policy.evaluate(tool_call, options)
            except Exception as exc:
                decision = PermissionDecision(
                    allow=False,
                    reason=f"Permission policy evaluation failed: {exc}",
                    option_id=_pick_option_id(options, allow=False),
                )
            rpc_result = _decision_to_rpc_result(decision, options)
            with contextlib.suppress(AcpError):
                self._send_frame({"jsonrpc": "2.0", "id": req_id, "result": rpc_result})
            return

        with contextlib.suppress(AcpError):
            self._send_frame({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            })

    def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = 45.0,
        idle_timeout: float | None = None,
        activity_session_id: str | None = None,
        stop: threading.Event | None = None,
        cancel_session_id: str | None = None,
        owner_proc: subprocess.Popen[str] | None = None,
    ) -> dict[str, Any]:
        proc = owner_proc or self._proc
        rid = next(self._req_counter)
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._state_lock:
            self._pending[rid] = (ev, box, proc)
        try:
            self._send_frame({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        except Exception:
            with self._state_lock:
                self._pending.pop(rid, None)
            raise

        start_mono = time.monotonic()
        hard_deadline = (start_mono + float(timeout)) if timeout is not None else None
        idle_limit = float(idle_timeout) if idle_timeout is not None else None
        cancel_deadline: float | None = None
        cancel_sent = False
        while True:
            if ev.is_set():
                break
            now = time.monotonic()
            if cancel_sent:
                assert cancel_deadline is not None
                remaining = cancel_deadline - now
                if remaining <= 0:
                    with self._state_lock:
                        self._pending.pop(rid, None)
                    raise AcpTimeoutError(f"ACP {method} cancelled", reason="cancelled")
                if ev.wait(timeout=remaining):
                    break
                continue
            if stop is not None and stop.is_set():
                cancel_sent = True
                if cancel_session_id:
                    with contextlib.suppress(Exception):
                        self.cancel(cancel_session_id)
                    cancel_deadline = now + 5.0
                    if hard_deadline is not None:
                        cancel_deadline = min(cancel_deadline, hard_deadline)
                    continue
                with self._state_lock:
                    self._pending.pop(rid, None)
                raise AcpTimeoutError(f"ACP {method} cancelled", reason="cancelled")

            hard_remaining = (hard_deadline - now) if hard_deadline is not None else None
            idle_remaining: float | None = None
            if idle_limit is not None:
                with self._state_lock:
                    last_act = self._session_activity_ts.get(activity_session_id or "", start_mono)
                idle_remaining = (last_act + idle_limit) - now

            if hard_remaining is not None and hard_remaining <= 0:
                with self._state_lock:
                    self._pending.pop(rid, None)
                if cancel_session_id:
                    with contextlib.suppress(Exception):
                        self.cancel(cancel_session_id)
                raise AcpTimeoutError(
                    f"ACP {method} timed out after {float(timeout):.1f}s",
                    reason="total_timeout",
                )
            if idle_remaining is not None and idle_remaining <= 0:
                with self._state_lock:
                    self._pending.pop(rid, None)
                if cancel_session_id:
                    with contextlib.suppress(Exception):
                        self.cancel(cancel_session_id)
                raise AcpTimeoutError(
                    f"ACP {method} stalled with no activity for {idle_limit:.1f}s",
                    reason="idle_timeout",
                )

            candidates = [r for r in (hard_remaining, idle_remaining) if r is not None]
            if candidates:
                min_rem = min(candidates)
                wait_step: float | None = min(min_rem, 0.2) if stop is not None else min_rem
            else:
                wait_step = 0.2 if stop is not None else None
            if ev.wait(timeout=wait_step):
                break

        if "exception" in box:
            raise box["exception"]
        resp = box.get("response") or {}
        if "error" in resp:
            err = resp["error"] if isinstance(resp["error"], dict) else {"code": -1, "message": str(resp["error"])}
            raise AcpRpcError(
                int(err.get("code", -1)),
                str(err.get("message") or "unknown error"),
                data=err.get("data"),
            )
        result = resp.get("result")
        return result if isinstance(result, dict) else {"value": result}

    def authenticate(
        self,
        method_id: str = "oauth-personal",
        *,
        timeout: float = 290.0,
        stop: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run official ACP JSON-RPC `authenticate` (loopback OAuth callback & browser flow)."""
        if not self.alive or not self._initialized:
            self.start()
        return self._rpc("authenticate", {"methodId": method_id}, timeout=timeout, stop=stop)

    def new_session(
        self,
        *,
        cwd: Path | None = None,
        system_prompt_append: str = "",
        model: str = "",
        mode: str = "",
        mcp_servers: Sequence[dict[str, Any]] = (),
        timeout: float = 30.0,
    ) -> str:
        """Create a new ACP session with optional `_meta.antigravity.systemPrompt.append`, MCP servers, and model."""
        if not self.alive or not self._initialized:
            self.start()
        params: dict[str, Any] = {
            "cwd": str((cwd or self._cwd).resolve()),
            "mcpServers": list(mcp_servers),
        }
        if system_prompt_append.strip():
            params["_meta"] = {
                "antigravity": {
                    "systemPrompt": {
                        "append": system_prompt_append,
                    }
                }
            }
        deadline = time.monotonic() + float(timeout)
        result = self._rpc("session/new", params, timeout=timeout)
        sid = str(result.get("sessionId") or "").strip()
        if not sid:
            raise AcpError("ACP session/new returned empty sessionId")
        current_model = _extract_session_model_id(result)
        if model.strip() and current_model != model.strip():
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise AcpTimeoutError(f"ACP session/new budget exhausted before set_model ({timeout:.1f}s)")
            self.set_model(sid, model.strip(), timeout=min(15.0, rem))
        if mode.strip():
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise AcpTimeoutError(f"ACP session/new budget exhausted before set_config_option ({timeout:.1f}s)")
            with contextlib.suppress(AcpRpcError):
                self.set_config_option(sid, "mode", mode.strip(), timeout=min(15.0, rem))
        return sid

    def resume_session(
        self,
        session_id: str,
        *,
        cwd: Path | None = None,
        mcp_servers: Sequence[dict[str, Any]] = (),
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Resume an existing ACP session, falling back to `session/load` if needed."""
        if not self.alive or not self._initialized:
            self.start()
        params = {
            "sessionId": session_id,
            "cwd": str((cwd or self._cwd).resolve()),
            "mcpServers": list(mcp_servers),
        }
        try:
            return self._rpc("session/resume", params, timeout=timeout)
        except AcpRpcError as exc:
            if exc.code == -32601:
                return self._rpc("session/load", params, timeout=timeout)
            raise

    def set_model(
        self,
        session_id: str,
        model_id: str,
        *,
        timeout: float = 15.0,
        retries: int = 2,
        retry_delay: float = 0.6,
        stop: threading.Event | None = None,
    ) -> None:
        """Switch session model via `session/set_model`.

        - Retries transient cold-start catalog errors (e.g. `-32602` when `availableModels`
          failed `loadCodeAssist: EOF`) using the exact full `model_id` without mangling it.
        - Falls back to `session/set_config_option` strictly when the server returns `-32601`
          (legacy ACP server without `session/set_model`).
        """
        deadline = time.monotonic() + float(timeout)
        max_attempts = max(1, int(retries) + 1)
        for attempt in range(max_attempts):
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise AcpTimeoutError(f"ACP set_model timed out ({timeout:.1f}s)")
            try:
                self._rpc(
                    "session/set_model",
                    {"sessionId": session_id, "modelId": model_id},
                    timeout=rem,
                    stop=stop,
                )
                return
            except AcpRpcError as exc:
                if exc.code == -32601:
                    base, effort = _split_model_and_effort(model_id)
                    rem_fb = deadline - time.monotonic()
                    if rem_fb <= 0.0:
                        raise AcpTimeoutError(f"ACP set_model fallback timed out ({timeout:.1f}s)")
                    self.set_config_option(session_id, "model", base, timeout=rem_fb)
                    if effort:
                        rem2 = deadline - time.monotonic()
                        if rem2 <= 0.0:
                            raise AcpTimeoutError(f"ACP set_model thought_level timed out ({timeout:.1f}s)")
                        with contextlib.suppress(AcpRpcError):
                            self.set_config_option(session_id, "thought_level", effort, timeout=rem2)
                    return
                if attempt + 1 < max_attempts and _is_transient_set_model_error(exc):
                    sleep_for = min(float(retry_delay) * (attempt + 1), max(0.0, deadline - time.monotonic() - 0.25))
                    if sleep_for > 0.0:
                        if stop is not None:
                            if stop.wait(timeout=sleep_for):
                                raise AcpTimeoutError("ACP set_model cancelled")
                        else:
                            time.sleep(sleep_for)
                        continue
                raise

    def set_config_option(self, session_id: str, config_id: str, value: str, *, timeout: float = 15.0) -> dict[str, Any]:
        return self._rpc(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
            timeout=timeout,
        )

    def prompt(
        self,
        session_id: str,
        content: str | Sequence[dict[str, Any]],
        *,
        policy: PermissionPolicy | None = None,
        timeout: float | None = 180.0,
        idle_timeout: float | None = None,
        stop: threading.Event | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> AcpTurnResult:
        """Execute one `session/prompt` turn.

        When `timeout` is `None`, no hard wall-clock ceiling is enforced; pair with
        `idle_timeout` to abort only if the ACP server goes completely silent (no
        `session/update` notifications or server requests for `session_id`).
        """
        if isinstance(content, str):
            blocks: list[dict[str, Any]] = [{"type": "text", "text": content}]
        else:
            blocks = list(content)

        chunks: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        updates: list[dict[str, Any]] = []

        def _handle_update(msg: dict[str, Any]) -> None:
            updates.append(msg)
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            su = params.get("update") if isinstance(params.get("update"), dict) else {}
            utype = str(su.get("sessionUpdate") or "")
            if utype == "agent_message_chunk":
                body = su.get("content") if isinstance(su.get("content"), dict) else {}
                piece = body.get("text")
                if isinstance(piece, str):
                    chunks.append(piece)
            elif utype in {"tool_call", "tool_call_update"}:
                tool_calls.append(su)
            if on_update is not None:
                on_update(su)

        active_policy = policy or AllowAllPolicy()
        with self._state_lock:
            self._session_policies[session_id] = active_policy
            self._session_update_hooks[session_id] = _handle_update
            self._session_activity_ts[session_id] = time.monotonic()
        try:
            result = self._rpc(
                "session/prompt",
                {"sessionId": session_id, "prompt": blocks},
                timeout=timeout,
                idle_timeout=idle_timeout,
                activity_session_id=session_id if idle_timeout is not None else None,
                stop=stop,
                cancel_session_id=session_id,
            )
        finally:
            with self._state_lock:
                self._session_update_hooks.pop(session_id, None)
                self._session_policies.pop(session_id, None)
                self._session_activity_ts.pop(session_id, None)

        raw_usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        usage = {str(k): int(v) for k, v in raw_usage.items() if isinstance(v, (int, float))}
        return AcpTurnResult(
            text="".join(chunks).strip(),
            stop_reason=str(result.get("stopReason") or "end_turn"),
            usage=usage,
            tool_calls=tool_calls,
            updates=updates,
        )

    def cancel(self, session_id: str) -> None:
        """Send an asynchronous `session/cancel` JSON-RPC notification."""
        self._send_frame({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})

    def close_session(self, session_id: str, *, timeout: float = 5.0) -> None:
        """Close an ACP session cleanly (best-effort)."""
        if not self.alive:
            return
        with contextlib.suppress(AcpError):
            self._rpc("session/close", {"sessionId": session_id}, timeout=timeout)

    def close(self) -> None:
        """Terminate and reap the ACP subprocess group so zero zombie processes remain."""
        with self._lifecycle_lock:
            self._closed = True
            self._initialized = False
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        with contextlib.suppress(Exception):
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    proc.wait(timeout=2.0)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()
        self._fail_pending_for_proc(proc, AcpProcessExitedError("ACP client closed"))


__all__ = [
    "DEFAULT_AGY_CLI_DIR_NAME",
    "DREAM_MCP_READ_TOOLS",
    "MOMO_MCP_NETWORK_READ_TOOLS",
    "MOMO_MCP_READONLY_TOOLS",
    "MOMO_MCP_WRITE_TOOLS",
    "AcpError",
    "AcpProcessExitedError",
    "AcpRpcError",
    "AcpTimeoutError",
    "AcpTurnResult",
    "AgyAcpClient",
    "AllowAllPolicy",
    "DenyAllPolicy",
    "ImageGeneratorOnlyPolicy",
    "McpOnlyPolicy",
    "PermissionDecision",
    "PermissionPolicy",
    "_decision_to_rpc_result",
    "_extract_session_model_id",
    "_pick_option_id",
    "ensure_isolated_agy_cli_dir",
    "is_transient_acp_error",
]
