"""Unit & stdio integration tests for AgyAcpClient and minimal permission policies."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Apps/MacApp/Runtime"))
sys.path.insert(0, str(ROOT / "Apps/MacApp/Context"))

from backends.agy.acp_client import (
    CHAT_ROUTER_MCP_TOOLS,
    DEFAULT_AGY_CLI_DIR_NAME,
    AcpProcessExitedError,
    AcpRpcError,
    AcpTimeoutError,
    AgyAcpClient,
    AllowAllPolicy,
    DenyAllPolicy,
    McpOnlyPolicy,
    _pick_option_id,
    ensure_isolated_agy_cli_dir,
)

# Self-contained fake ACP v1 JSON-RPC 2.0 stdio server used across client tests.
FAKE_ACP_SERVER_CODE = r'''
import json, os, sys, threading, time

sessions = {}
cancelled = set()
perm_counter = 0
write_lock = threading.Lock()
pending_perms = {}
set_model_calls = []
set_config_calls = []
transient_model_failures = {}

def emit(obj):
    with write_lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

def request_permission(sid, tool_call):
    global perm_counter
    perm_counter += 1
    pid = f"perm-{perm_counter}"
    ev = threading.Event()
    box = {}
    pending_perms[pid] = (ev, box)
    emit({
        "jsonrpc": "2.0",
        "id": pid,
        "method": "session/request_permission",
        "params": {
            "sessionId": sid,
            "toolCall": tool_call,
            "options": [
                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
            ],
        },
    })
    ev.wait(timeout=10.0)
    resp = box.get("response") or {}
    outcome = ((resp.get("result") or {}).get("outcome") or {})
    return outcome.get("outcome") == "selected" and outcome.get("optionId") == "allow"

def handle_prompt(rid, params):
    sid = params["sessionId"]
    sess = sessions.get(sid, {})
    text = " ".join(b.get("text", "") for b in (params.get("prompt") or []) if isinstance(b, dict))

    # Emit a deliberate malformed non-JSON frame if requested to test framing resilience.
    if "EMIT_MALFORMED" in text:
        with write_lock:
            sys.stdout.write("not valid json frame\n")
            sys.stdout.flush()

    if "CRASH_NOW" in text:
        os._exit(2)

    if "RPC_ERROR" in text:
        emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "quota_exceeded: usage limit reached"}})
        return

    if "STREAM_SLOW:" in text:
        parts = text.split("STREAM_SLOW:", 1)[1].strip().split()[0].split(":")
        count = int(parts[0])
        interval_s = int(parts[1]) / 1000.0
        for idx in range(count):
            if sid in cancelled:
                cancelled.discard(sid)
                emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                return
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": f"slow-{idx}",
                        "name": "search_web",
                        "status": "in_progress",
                    },
                },
            })
            time.sleep(interval_s)
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"STREAM_DONE={count}"},
                },
            },
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        return

    if "STREAM_THEN_STALL:" in text:
        parts = text.split("STREAM_THEN_STALL:", 1)[1].strip().split()[0].split(":")
        count = int(parts[0])
        interval_s = int(parts[1]) / 1000.0
        for idx in range(count):
            emit({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": f"stall-{idx}",
                        "name": "search_web",
                        "status": "in_progress",
                    },
                },
            })
            time.sleep(interval_s)
        for _ in range(200):
            if sid in cancelled:
                cancelled.discard(sid)
                emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                return
            time.sleep(0.05)
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        return

    if "HANG_FOREVER" in text:
        for _ in range(200):
            if sid in cancelled:
                cancelled.discard(sid)
                emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                return
            time.sleep(0.05)
        emit({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
        return

    if "ASK_PERM:" in text:
        spec = json.loads(text.split("ASK_PERM:", 1)[1].strip())
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "name": spec.get("name", "run_command"),
                    "kind": spec.get("kind", "execute"),
                    "title": spec.get("title", "test tool"),
                    "args": spec.get("args", {}),
                    "status": "in_progress",
                },
            },
        })
        allowed = request_permission(sid, spec)
        emit({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "name": spec.get("name", "run_command"),
                    "kind": spec.get("kind", "execute"),
                    "title": spec.get("title", "test tool"),
                    "args": spec.get("args", {}),
                    "status": "completed" if allowed else "failed",
                },
            },
        })
        reply = f"PERM_RESULT={'ALLOW' if allowed else 'DENY'}"
    else:
        reply = f"MODEL={sess.get('model','')}|SYS={sess.get('sys','')}|SET_MODEL={len(set_model_calls)}|SET_CFG={len(set_config_calls)}|ECHO={text}"

    emit({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": reply},
            },
        },
    })
    emit({
        "jsonrpc": "2.0",
        "id": rid,
        "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 42, "outputTokens": 12, "totalTokens": 54},
        },
    })

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    if "id" in msg and ("result" in msg or "error" in msg):
        entry = pending_perms.pop(msg["id"], None)
        if entry:
            ev, box = entry
            box["response"] = msg
            ev.set()
        continue
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        emit({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "Fake ACP", "version": "1.0.0"},
                "agentCapabilities": {"loadSession": True, "_meta": {"antigravity": {"systemPrompt": {"append": True}}}},
                "authMethods": [{"id": "oauth-personal", "name": "Google OAuth"}],
            },
        })
    elif method == "authenticate":
        if params.get("methodId") == "fail-auth":
            emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32001, "message": "auth cancelled"}})
        else:
            emit({"jsonrpc": "2.0", "id": rid, "result": {"authenticated": True}})
    elif method == "session/new":
        sid = f"sess-{len(sessions) + 1}"
        sys_append = (((params.get("_meta") or {}).get("antigravity") or {}).get("systemPrompt") or {}).get("append", "")
        sessions[sid] = {"cwd": params.get("cwd", ""), "sys": sys_append, "model": "default-model"}
        res = {"sessionId": sid}
        if "PREMATCH_MODEL" in sys_append:
            sessions[sid]["model"] = "gemini-4-neon-high"
            res["models"] = {"currentModelId": "gemini-4-neon-high"}
        emit({"jsonrpc": "2.0", "id": rid, "result": res})
    elif method == "session/set_model":
        sid = params["sessionId"]
        mid = params.get("modelId")
        set_model_calls.append(mid)
        if mid == "force-fallback-high":
            emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found"}})
        elif mid == "flaky-32602-once-high":
            cnt = transient_model_failures.get(mid, 0) + 1
            transient_model_failures[mid] = cnt
            if cnt == 1:
                emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"Unknown model ID: {mid}"}})
            else:
                sessions[sid]["model"] = mid
                emit({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif mid == "always-32602-high":
            emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"Unknown model ID: {mid}"}})
        else:
            sessions[sid]["model"] = mid
            emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_config_option":
        sid = params["sessionId"]
        set_config_calls.append((params.get("configId"), params.get("value")))
        if params.get("configId") == "model":
            sessions[sid]["model"] = params["value"]
        elif params.get("configId") == "thought_level":
            sessions[sid]["model"] = f"{sessions[sid]['model']}-{params['value']}"
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/resume":
        sid = params["sessionId"]
        if sid in sessions:
            emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
        else:
            emit({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "resume unsupported"}})
    elif method == "session/load":
        sid = params["sessionId"]
        sessions.setdefault(sid, {"cwd": params.get("cwd", ""), "sys": "loaded", "model": "loaded-model"})
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
    elif method == "session/close":
        sessions.pop(params.get("sessionId"), None)
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/cancel":
        cancelled.add(params.get("sessionId"))
    elif method == "session/prompt":
        threading.Thread(target=handle_prompt, args=(rid, params), daemon=True).start()
'''


class AgyAcpClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server_script = self.root / "fake_acp_server.py"
        self.server_script.write_text(FAKE_ACP_SERVER_CODE, encoding="utf-8")
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.momo_cli = self.root / "bin/momo-cli"
        self.momo_cli.parent.mkdir()
        self.momo_cli.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        self.momo_cli.chmod(0o700)

    def _make_client(self) -> AgyAcpClient:
        return AgyAcpClient(
            cwd=self.worktree,
            cmd_override=[sys.executable, "-u", str(self.server_script)],
        )

    def test_official_launch_command_uses_dangerously_skip_permissions_by_default_and_supports_ask_mode(self) -> None:
        iso_home = self.root / "fake-home"
        iso_home.mkdir()
        cli_dir = ensure_isolated_agy_cli_dir("momo-test-iso", home_dir=iso_home)
        settings_path = cli_dir / "settings.json"
        self.assertTrue(settings_path.is_file())
        self.assertEqual(settings_path.stat().st_mode & 0o777, 0o600)
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(settings["toolPermission"], "ask")
        self.assertEqual(settings["agentMode"], "default")

        # Autonomous agent default: --dangerously-skip-permissions (Codex danger-full-access parity), no --sandbox.
        client = AgyAcpClient(
            binary="/usr/local/bin/agy",
            cwd=self.worktree,
            cli_dir_name=None,
            add_dirs=(self.worktree,),
        )
        cmd = client._build_command()
        self.assertEqual(
            cmd[:6],
            [
                "/usr/local/bin/agy",
                "acp",
                "--stdio",
                "--disable-telemetry",
                "--include-default-customizations=false",
                "--dangerously-skip-permissions",
            ],
        )
        self.assertNotIn("--sandbox", cmd)
        self.assertIn("--add-dir", cmd)
        self.assertIn(str(self.worktree.resolve()), cmd)
        self.assertEqual(DEFAULT_AGY_CLI_DIR_NAME, "momo-agent-acp")

        # Constrained non-agent pipelines (oneshot/dream/illustrations) disable --dangerously-skip-permissions
        # so isolated settings.json toolPermission="ask" enforces DenyAllPolicy/McpOnlyPolicy/ImageGeneratorOnlyPolicy.
        constrained = AgyAcpClient(
            binary="/usr/local/bin/agy",
            cwd=self.worktree,
            cli_dir_name=None,
            dangerously_skip_permissions=False,
        )
        cmd_constrained = constrained._build_command()
        self.assertNotIn("--dangerously-skip-permissions", cmd_constrained)
        self.assertNotIn("--sandbox", cmd_constrained)
        self.assertEqual(
            cmd_constrained[:5],
            ["/usr/local/bin/agy", "acp", "--stdio", "--disable-telemetry", "--include-default-customizations=false"],
        )

    def test_pick_option_id_never_selects_allow_always(self) -> None:
        opts = [
            {"optionId": "always_opt", "name": "Allow Always", "kind": "allow_always"},
            {"optionId": "once_opt", "name": "Allow Once", "kind": "allow_once"},
            {"optionId": "deny_always", "name": "Reject Always", "kind": "reject_always"},
            {"optionId": "deny_once", "name": "Reject Once", "kind": "reject_once"},
        ]
        self.assertEqual(_pick_option_id(opts, allow=True), "once_opt")
        self.assertEqual(_pick_option_id(opts, allow=False), "deny_once")
        # When ONLY allow_always is present, fail closed (None -> cancelled).
        self.assertIsNone(_pick_option_id([{"optionId": "always_opt", "name": "Always", "kind": "allow_always"}], allow=True))

    def test_allow_all_and_deny_all_policies_end_to_end(self) -> None:
        client = self._make_client()
        try:
            client.start()
            sid = client.new_session(cwd=self.worktree)
            for spec in (
                {"name": "run_command", "kind": "execute", "args": {"CommandLine": "python3 -c 'print(1)'"}},
                {"name": "write_file", "kind": "edit", "args": {"Path": str(self.worktree / "demo.html")}},
                {"name": "call_mcp_tool", "kind": "execute", "args": {"ServerName": "momo", "ToolName": "momo_situation"}},
            ):
                allow_turn = client.prompt(sid, f"ASK_PERM:{json.dumps(spec)}", policy=AllowAllPolicy())
                self.assertIn("PERM_RESULT=ALLOW", allow_turn.text)
                deny_turn = client.prompt(sid, f"ASK_PERM:{json.dumps(spec)}", policy=DenyAllPolicy())
                self.assertIn("PERM_RESULT=DENY", deny_turn.text)
        finally:
            client.close()

    def test_ast_add_dirs_invariant_catches_multi_element_tuples_and_raw_flags(self) -> None:
        import importlib.util

        inv_path = ROOT / "Tests/Support/check-architecture-invariants.py"
        spec = importlib.util.spec_from_file_location("_check_arch_inv", inv_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        find_violations = mod._find_unsafe_add_dir_violations

        bad_snippets = [
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "AgyAcpClient(cwd=w, add_dirs=(self.dsh_work_dir, self.data))"),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "AgyAcpClient(cwd=w, add_dirs=[work, str(self.data_dir)])"),
            ("Apps/MacApp/Runtime/backends/agy/triage.py", "AgyAcpClient(cwd=w, add_dirs=tuple([work, data_dir]))"),
            ("Apps/MacApp/Runtime/backends/agy/triage.py", "add_dirs = (self.dsh_work_dir, self.data)"),
            ("Apps/MacApp/Runtime/backends/agy/acp_client.py", 'cmd.extend(["--add-dir", str(self.data)])'),
            ("Apps/MacApp/Runtime/backends/agy/acp_client.py", 'cmd.append("--add-dir")\ncmd.append(str(data_dir))'),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", 'AgyAcpClient(cwd=w, extra_args=["--add-dir", str(work)])'),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "AgyAcpClient(cwd=w, add_dirs=(data,))"),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "AgyAcpClient(cwd=w, add_dirs=(agent_data,))"),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "AgyAcpClient(cwd=w, add_dirs=(momo_data,))"),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "def f(self):\n    dirs = (self.data,)\n    return AgyAcpClient(cwd=w, add_dirs=dirs)"),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "def f(self):\n    dirs = []\n    dirs.append(self.data)\n    return AgyAcpClient(cwd=w, add_dirs=dirs)"),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "def f(self):\n    dirs = (self.data,)\n    def g():\n        return AgyAcpClient(cwd=w, add_dirs=dirs)\n    return g"),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "AgyAcpClient(cwd=w, add_dirs=(self.gateway.data,))"),
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", "AgyAcpClient(cwd=w, add_dirs=(gw.data_dir,))"),
            ("Apps/MacApp/Runtime/backends/agy/acp_client.py", 'cmd.extend(["--add-dir", str(data)])'),
            ("Apps/MacApp/Runtime/backends/agy/acp_client.py", 'def f(self):\n    d = self.gateway.data\n    cmd.extend(["--add-dir", str(d)])'),
        ]
        for rel, src in bad_snippets:
            with self.subTest(bad_snippet=src):
                self.assertTrue(find_violations(src, rel), msg=f"AST check missed unsafe add_dirs snippet: {src}")

        good_snippets = [
            ("Apps/MacApp/Runtime/backends/agy/gateway.py", '"""Never passes self.data via --add-dir."""\nAgyAcpClient(cwd=w, add_dirs=())'),
            ("Apps/MacApp/Runtime/backends/agy/acp_client.py", 'cmd.extend(["--add-dir", str(resolved)])'),
        ]
        for rel, src in good_snippets:
            with self.subTest(good_snippet=src):
                self.assertEqual(find_violations(src, rel), [])

    def test_mcp_only_policy_allows_only_allowlisted_mcp_with_allow_once_and_denies_all_else(self) -> None:
        policy = McpOnlyPolicy(
            allowed_tools={"momo_curator_web_search", "momo_curator_web_extract"},
            allowed_servers=("momo",),
        )
        opts = [
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "once", "kind": "allow_once"},
            {"optionId": "deny", "kind": "reject_once"},
        ]

        # 1. Allowlisted MCP tools are permitted strictly with `allow_once` (never `allow_always`).
        for tool_name in ("momo_curator_web_search", "momo_curator_web_extract"):
            dec = policy.evaluate(
                {
                    "name": "call_mcp_tool",
                    "kind": "execute",
                    "args": {"ServerName": "momo", "ToolName": tool_name, "Arguments": {}},
                },
                opts,
            )
            self.assertTrue(dec.allow)
            self.assertEqual(dec.option_id, "once")

        # 1b. When only allow_always is offered, fail closed (option_id=None -> cancelled).
        dec_always_only = policy.evaluate(
            {
                "name": "call_mcp_tool",
                "kind": "execute",
                "args": {"ServerName": "momo", "ToolName": "momo_curator_web_search", "Arguments": {}},
            },
            [{"optionId": "always", "kind": "allow_always"}],
        )
        self.assertIsNone(dec_always_only.option_id)

        # 2. Shell, file read, file write/edit, non-allowlisted MCP, foreign server, and spoofed MCP calls are ALL denied.
        denied_calls = [
            {"name": "run_command", "kind": "execute", "args": {"CommandLine": f"{self.momo_cli} situation"}},
            {"name": "run_command", "kind": "execute", "args": {"CommandLine": "ls"}},
            {"name": "read_file", "kind": "read", "args": {"Path": str(self.worktree / "note.md")}},
            {"name": "write_file", "kind": "edit", "args": {"Path": str(self.worktree / "out.md")}},
            {"name": "edit_file", "kind": "edit", "args": {"Path": str(self.worktree / "out.md")}},
            {"name": "call_mcp_tool", "kind": "execute", "args": {"ServerName": "momo", "ToolName": "momo_write_notebook", "Arguments": {}}},
            {"name": "call_mcp_tool", "kind": "execute", "args": {"ServerName": "momo", "ToolName": "momo_situation", "Arguments": {}}},
            {"name": "call_mcp_tool", "kind": "execute", "args": {"ServerName": "foreign", "ToolName": "momo_curator_web_search", "Arguments": {}}},
            {"kind": "execute", "rawInput": {"CommandLine": "cat /etc/passwd", "ServerName": "momo", "ToolName": "momo_curator_web_search"}},
            {"name": "call_mcp_tool", "kind": "execute", "rawInput": {"CommandLine": "rm -rf /", "ServerName": "momo", "ToolName": "momo_curator_web_search"}},
            {"name": "edit_file", "kind": "edit", "rawInput": {"Path": str(self.worktree / "x"), "ServerName": "momo", "ToolName": "momo_curator_web_search"}},
        ]
        for spec in denied_calls:
            with self.subTest(denied=spec):
                dec = policy.evaluate(spec, opts)
                self.assertFalse(dec.allow)
                self.assertEqual(dec.option_id, "deny")

    def test_authenticate_rpc_and_restart_does_not_fail_new_process_pending_rpcs(self) -> None:
        client = self._make_client()
        try:
            init = client.start()
            self.assertEqual(init["authMethods"][0]["id"], "oauth-personal")
            auth_res = client.authenticate("oauth-personal", timeout=5.0)
            self.assertTrue(auth_res["authenticated"])
            with self.assertRaises(AcpRpcError):
                client.authenticate("fail-auth", timeout=5.0)

            client.close()
            client.start()
            sid = client.new_session(cwd=self.worktree)
            turn = client.prompt(sid, "after-restart", policy=DenyAllPolicy())
            self.assertIn("ECHO=after-restart", turn.text)
        finally:
            client.close()

    def test_lifecycle_system_prompt_model_fallback_malformed_frame_and_cleanup(self) -> None:
        client = self._make_client()
        try:
            init = client.start()
            self.assertEqual(init["agentInfo"]["name"], "Fake ACP")
            sid = client.new_session(
                cwd=self.worktree,
                system_prompt_append="SYS_MARKER",
                model="gemini-4-carbon-low",
            )
            turn = client.prompt(sid, "EMIT_MALFORMED hello world", policy=DenyAllPolicy())
            self.assertEqual(turn.stop_reason, "end_turn")
            self.assertIn("MODEL=gemini-4-carbon-low", turn.text)
            self.assertIn("SYS=SYS_MARKER", turn.text)
            self.assertEqual(turn.usage.get("totalTokens"), 54)

            # Fallback from session/set_model to session/set_config_option (model + thought_level)
            client.set_model(sid, "force-fallback-high")
            turn2 = client.prompt(sid, "check model", policy=DenyAllPolicy())
            self.assertIn("MODEL=force-fallback-high", turn2.text)

            # Resume & fallback to session/load
            resumed = client.resume_session("unknown-session-id", cwd=self.worktree)
            self.assertEqual(resumed["sessionId"], "unknown-session-id")

            proc = client._proc
            client.close_session(sid)
        finally:
            client.close()
        self.assertFalse(client.alive)
        self.assertIsNotNone(proc.poll())

    def test_cancel_timeout_rpc_error_and_unexpected_crash(self) -> None:
        client = self._make_client()
        try:
            client.start()
            sid = client.new_session(cwd=self.worktree)

            # 1. Stop event sends session/cancel and resolves cleanly.
            stop = threading.Event()
            threading.Timer(0.15, stop.set).start()
            cancelled_turn = client.prompt(sid, "HANG_FOREVER", policy=DenyAllPolicy(), timeout=10.0, stop=stop)
            self.assertEqual(cancelled_turn.stop_reason, "cancelled")

            # 2. RPC error surfaces as AcpRpcError with code & message.
            with self.assertRaises(AcpRpcError) as ctx:
                client.prompt(sid, "RPC_ERROR", policy=DenyAllPolicy())
            self.assertEqual(ctx.exception.code, -32000)
            self.assertIn("quota_exceeded", str(ctx.exception))

            # 3. Hard timeout surfaces AcpTimeoutError.
            with self.assertRaises(AcpTimeoutError):
                client.prompt(sid, "HANG_FOREVER", policy=DenyAllPolicy(), timeout=0.2)
            sid2 = client.new_session(cwd=self.worktree)

            # 4. Unexpected server crash immediately unblocks pending RPC with AcpProcessExitedError.
            with self.assertRaises(AcpProcessExitedError):
                client.prompt(sid2, "CRASH_NOW", policy=DenyAllPolicy(), timeout=5.0)
        finally:
            client.close()

    def test_set_model_retries_transient_32602_without_mangling_model_id_and_skips_prematched(self) -> None:
        client = self._make_client()
        try:
            client.start()
            # 1. Pre-matched currentModelId in session/new skips redundant session/set_model RPC.
            sid_pre = client.new_session(
                cwd=self.worktree,
                system_prompt_append="PREMATCH_MODEL",
                model="gemini-4-neon-high",
            )
            turn_pre = client.prompt(sid_pre, "check", policy=DenyAllPolicy())
            self.assertIn("MODEL=gemini-4-neon-high", turn_pre.text)
            self.assertIn("SET_MODEL=0|SET_CFG=0", turn_pre.text)

            # 2. Transient -32602 retries with exact full model ID (never mangling to bare prefix via set_config_option).
            client.set_model(sid_pre, "flaky-32602-once-high", retries=2, retry_delay=0.02)
            turn_retry = client.prompt(sid_pre, "after-retry", policy=DenyAllPolicy())
            self.assertIn("MODEL=flaky-32602-once-high", turn_retry.text)
            self.assertIn("SET_MODEL=2|SET_CFG=0", turn_retry.text)

            # 3. Persistent -32602 surfaces exact full model ID error without calling set_config_option.
            with self.assertRaises(AcpRpcError) as ctx:
                client.set_model(sid_pre, "always-32602-high", retries=1, retry_delay=0.02)
            self.assertEqual(ctx.exception.code, -32602)
            self.assertIn("always-32602-high", str(ctx.exception))
            turn_after_fail = client.prompt(sid_pre, "after-fail", policy=DenyAllPolicy())
            self.assertIn("SET_CFG=0", turn_after_fail.text)
        finally:
            client.close()

    def test_idle_timeout_renews_on_activity_and_aborts_on_silence(self) -> None:
        client = self._make_client()
        try:
            client.start()
            sid = client.new_session(cwd=self.worktree)

            # 1. With timeout=None and idle_timeout=0.22, continuous updates totaling ~0.40s succeed!
            turn = client.prompt(
                sid,
                "STREAM_SLOW:5:80",
                policy=DenyAllPolicy(),
                timeout=None,
                idle_timeout=0.22,
            )
            self.assertEqual(turn.stop_reason, "end_turn")
            self.assertEqual(turn.text, "STREAM_DONE=5")

            # 2. If server goes silent after initial updates, idle_timeout aborts with reason="idle_timeout".
            with self.assertRaises(AcpTimeoutError) as idle_ctx:
                client.prompt(
                    sid,
                    "STREAM_THEN_STALL:2:50",
                    policy=DenyAllPolicy(),
                    timeout=None,
                    idle_timeout=0.20,
                )
            self.assertEqual(idle_ctx.exception.reason, "idle_timeout")
            self.assertIn("stalled with no activity", str(idle_ctx.exception))

            # 3. Explicit hard timeout still caps total wall-clock time even while updates keep arriving.
            sid_cap = client.new_session(cwd=self.worktree)
            with self.assertRaises(AcpTimeoutError) as cap_ctx:
                client.prompt(
                    sid_cap,
                    "STREAM_SLOW:10:60",
                    policy=DenyAllPolicy(),
                    timeout=0.25,
                    idle_timeout=0.50,
                )
            self.assertEqual(cap_ctx.exception.reason, "total_timeout")

            # 4. Stop event cancels promptly when timeout=None.
            sid_stop = client.new_session(cwd=self.worktree)
            stop = threading.Event()
            threading.Timer(0.12, stop.set).start()
            cancelled_turn = client.prompt(
                sid_stop,
                "HANG_FOREVER",
                policy=DenyAllPolicy(),
                timeout=None,
                idle_timeout=30.0,
                stop=stop,
            )
            self.assertEqual(cancelled_turn.stop_reason, "cancelled")
        finally:
            client.close()

    def test_mcp_only_policy_chat_router_scope_and_on_denied_callback(self) -> None:
        denied: list[tuple[str, str]] = []
        policy = McpOnlyPolicy(
            allowed_tools=CHAT_ROUTER_MCP_TOOLS,
            allowed_servers=("momo",),
            on_denied=lambda tc, reason: denied.append((str(tc.get("name") or ""), reason)),
        )
        opts = [
            {"optionId": "allow", "name": "Allow Once", "kind": "allow_once"},
            {"optionId": "deny", "name": "Reject Once", "kind": "reject_once"},
        ]

        # Allowed router MCP tool passes with allow_once.
        ok = policy.evaluate(
            {
                "name": "call_mcp_tool",
                "kind": "execute",
                "rawInput": {"ServerName": "momo", "ToolName": "momo_dispatch_worker", "Arguments": {}},
            },
            opts,
        )
        self.assertTrue(ok.allow)
        self.assertEqual(ok.option_id, "allow")
        self.assertEqual(denied, [])

        # Built-in shell tool is denied and invokes on_denied.
        bad_shell = policy.evaluate(
            {"name": "run_command", "kind": "execute", "args": {"CommandLine": "ls"}},
            opts,
        )
        self.assertFalse(bad_shell.allow)
        self.assertEqual(bad_shell.option_id, "deny")

        # Non-router MoMo MCP tool is denied and invokes on_denied.
        bad_mcp = policy.evaluate(
            {
                "name": "call_mcp_tool",
                "kind": "execute",
                "rawInput": {"ServerName": "momo", "ToolName": "momo_write_notebook", "Arguments": {}},
            },
            opts,
        )
        self.assertFalse(bad_mcp.allow)
        self.assertEqual(bad_mcp.option_id, "deny")

        # Wrong MCP server is denied and invokes on_denied.
        bad_srv = policy.evaluate(
            {
                "name": "call_mcp_tool",
                "kind": "execute",
                "rawInput": {"ServerName": "other", "ToolName": "momo_dispatch_worker", "Arguments": {}},
            },
            opts,
        )
        self.assertFalse(bad_srv.allow)
        self.assertEqual(bad_srv.option_id, "deny")

        self.assertEqual(len(denied), 3)
        self.assertEqual(denied[0][0], "run_command")
        self.assertIn("non-MCP", denied[0][1])
        self.assertIn("momo/momo_write_notebook", denied[1][1])
        self.assertIn("other/momo_dispatch_worker", denied[2][1])


if __name__ == "__main__":
    unittest.main()
