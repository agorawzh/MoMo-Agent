"""Isolated read-only Dream memory curation for AGY with native HTTP MCP reads and host-side atomic commit.

The ACP session runs strictly under McpOnlyPolicy on its own dedicated ACP client (never blocking
recording summary or morning briefing pools). It reads evidence natively via official ACP HTTP MCP
(either AgyGateway's read-only capability endpoint or an ephemeral per-run loopback MCP server)
and emits structured JSON proposals, which the host validates and commits atomically via
`SuperAgentGateway._run_memory_tool_op`, preserving `record_superagent_memory_write`,
`auto_link_voiceprint_memory_file`, and `verify_review_receipt`.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any

from .acp_client import AcpTimeoutError, AgyAcpClient, McpOnlyPolicy
from .mcp_bridge import (
    DREAM_MCP_READ_TOOLS,
    EphemeralMcpHttpServer,
    dream_readonly_tool_specs,
    execute_memory_mcp_op,
)
from .oneshot import DEFAULT_ONESHOT_MODEL, AgyAcpPool, extract_json_payload

DREAM_READ_OPS: frozenset[str] = frozenset({
    "read_daily_evidence",
    "list_memory_notebooks",
    "read_memory_notebook",
    "list_recordings",
    "read_recording",
    "list_connector_activity",
    "list_people_roster",
    "session_search",
    "phone_context",
    "search_memory",
    "read_memory_evidence",
    "search_recordings",
})

DREAM_WRITE_OPS: frozenset[str] = frozenset({
    "memory",
    "update_core_memory",
    "notebook",
    "write_memory_notebook",
    "move_memory_notebook",
    "remove_memory_notebook",
    "relabel_speakers",
    "relabel_recording_speakers",
})

_FORBIDDEN_PATH_TOKENS = ("..", "\x00", ".env", "api-key", "auth.json", "momo-bridge.json")
_VALID_CORE_MEMORY_ACTIONS = frozenset({"add", "patch", "remove"})
DEFAULT_DREAM_MAX_TOTAL_READS = 40
DEFAULT_DREAM_MAX_REPEAT_READS = 3


class _CombinedStopEvent:
    """Read-only Event adapter set when either an external stop or Dream stall abort fires."""

    def __init__(self, primary: threading.Event | None, secondary: threading.Event) -> None:
        self._primary = primary
        self._secondary = secondary

    def is_set(self) -> bool:
        return self._secondary.is_set() or (self._primary is not None and self._primary.is_set())


class DreamReadGuard:
    """Per-review-session MCP read & repeat-read circuit breaker (aligned with SuperAgentGateway RepeatedToolRead)."""

    def __init__(
        self,
        *,
        max_total_reads: int = DEFAULT_DREAM_MAX_TOTAL_READS,
        max_repeat_reads: int = DEFAULT_DREAM_MAX_REPEAT_READS,
        hard_stall_calls: int = 2,
    ) -> None:
        self.max_total_reads = max(1, int(max_total_reads))
        self.max_repeat_reads = max(1, int(max_repeat_reads))
        self.hard_stall_calls = max(1, int(hard_stall_calls))
        self._lock = threading.Lock()
        self.total_reads = 0
        self._counts: dict[tuple[str, str], int] = {}
        self.stalled = False
        self.stall_reason = ""
        self.stalled_calls = 0
        self.abort_event = threading.Event()

    @property
    def should_abort(self) -> bool:
        return self.abort_event.is_set()

    def check_read(self, tool_name: str, tool_args: dict[str, Any]) -> tuple[bool, str]:
        canonical = json.dumps(tool_args if isinstance(tool_args, dict) else {}, sort_keys=True, ensure_ascii=False)
        key = (str(tool_name or "").strip(), canonical)
        with self._lock:
            next_repeat = self._counts.get(key, 0) + 1
            next_total = self.total_reads + 1
            if next_repeat > self.max_repeat_reads:
                self.stalled = True
                self.stalled_calls += 1
                self.stall_reason = (
                    f"工具 {key[0]} 连续重复相同参数的读取已达上限（{self.max_repeat_reads} 次），"
                    "请立即停止读取并直接输出最终 JSON proposals 与 memory_review 回执。"
                )
                if self.stalled_calls >= self.hard_stall_calls:
                    self.abort_event.set()
                return False, self.stall_reason
            if next_total > self.max_total_reads:
                self.stalled = True
                self.stalled_calls += 1
                self.stall_reason = (
                    f"本次记忆整理读取次数已达上限（{self.max_total_reads} 次），"
                    "请立即停止读取并直接输出最终 JSON proposals 与 memory_review 回执。"
                )
                if self.stalled_calls >= self.hard_stall_calls:
                    self.abort_event.set()
                return False, self.stall_reason
            self._counts[key] = next_repeat
            self.total_reads = next_total
            return True, ""


def _require_non_empty_str(mapping: dict[str, Any], *keys: str, label: str) -> None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return
    raise ValueError(f"Dream proposal missing non-empty string field ({label})")


def _validate_core_memory_action(mapping: dict[str, Any]) -> None:
    act = str(mapping.get("action") or "").strip().lower()
    if act not in _VALID_CORE_MEMORY_ACTIONS:
        raise ValueError(f"Invalid core memory action: {act!r} (expected one of: add, patch, remove)")
    if act == "add":
        _require_non_empty_str(mapping, "content", "new_text", label="content")
    elif act == "patch":
        _require_non_empty_str(mapping, "old_text", label="old_text")
        _require_non_empty_str(mapping, "content", "new_text", label="content")
    elif act == "remove":
        _require_non_empty_str(mapping, "old_text", label="old_text")


def _validate_single_segment_token(raw: Any, field: str) -> None:
    if not isinstance(raw, str):
        raise ValueError(f"Unsafe notebook {field} in Dream proposal: {raw!r}")
    token = raw.strip()
    if (
        not token
        or token in (".", "..")
        or "/" in token
        or "\\" in token
        or any(tok in token.lower() for tok in _FORBIDDEN_PATH_TOKENS)
    ):
        raise ValueError(f"Unsafe notebook {field} in Dream proposal: {token!r}")


def validate_dream_proposal(entry: Any) -> tuple[str, dict[str, Any]]:
    """Validate a single host-side Dream write proposal before touching MoMoMemory."""
    if not isinstance(entry, dict):
        raise ValueError("Proposal item must be a JSON object")
    op = str(entry.get("op") or "").strip()
    args = entry.get("args")
    if op not in DREAM_WRITE_OPS:
        raise ValueError(f"Unsupported Dream write op: {op!r}")
    if not isinstance(args, dict):
        raise ValueError(f"Dream op '{op}' requires dict args")

    if op in ("memory", "update_core_memory"):
        target = str(args.get("target") or "memory").strip().lower()
        if target not in ("memory", "user"):
            raise ValueError(f"Invalid core memory target: {target!r}")
        if args.get("operations") is not None:
            ops_list = args.get("operations")
            if not isinstance(ops_list, list) or not ops_list:
                raise ValueError("Core memory 'operations' must be a non-empty list")
            for idx, sub in enumerate(ops_list, 1):
                if not isinstance(sub, dict):
                    raise ValueError("Each core memory operation must be a JSON object")
                if "target" in sub and sub["target"] is not None:
                    raw_sub_target = sub["target"]
                    if not isinstance(raw_sub_target, str):
                        raise ValueError(
                            f"Core memory operation {idx} has invalid non-string target: {raw_sub_target!r}"
                        )
                    sub_target = raw_sub_target.strip().lower()
                    if sub_target != target:
                        raise ValueError(
                            f"Core memory operation {idx} target {sub_target!r} does not match top-level target {target!r}"
                        )
                _validate_core_memory_action(sub)
        else:
            _validate_core_memory_action(args)
    elif op in ("notebook", "write_memory_notebook", "move_memory_notebook", "remove_memory_notebook"):
        if op == "notebook":
            act = str(args.get("action") or "").strip().lower()
            if act not in ("write", "move", "remove"):
                raise ValueError(f"Invalid notebook write action: {act!r}")
        for key in ("path", "from_path", "to_path"):
            raw_p = args.get(key)
            if raw_p is None:
                continue
            if not isinstance(raw_p, str):
                raise ValueError(f"Unsafe notebook {key} in Dream proposal: {raw_p!r}")
            p_str = raw_p.strip()
            if (
                not p_str
                or p_str.startswith("/")
                or "\\" in p_str
                or any(tok in p_str.lower() for tok in _FORBIDDEN_PATH_TOKENS)
            ):
                raise ValueError(f"Unsafe notebook path in Dream proposal: {p_str!r}")
        for key in ("category", "slug"):
            raw_seg = args.get(key)
            if raw_seg is not None:
                _validate_single_segment_token(raw_seg, key)
    norm_args = dict(args)
    if op in ("memory", "update_core_memory"):
        norm_args["target"] = str(args.get("target") or "memory").strip().lower()
        if isinstance(norm_args.get("operations"), list):
            norm_ops: list[dict[str, Any]] = []
            for sub in norm_args["operations"]:
                sub_copy = dict(sub)
                sub_copy["action"] = str(sub_copy.get("action") or "").strip().lower()
                if "target" in sub_copy and sub_copy["target"] is not None:
                    sub_copy["target"] = str(sub_copy["target"]).strip().lower()
                norm_ops.append(sub_copy)
            norm_args["operations"] = norm_ops
        else:
            norm_args["action"] = str(args.get("action") or "").strip().lower()
    if op in ("relabel_speakers", "relabel_recording_speakers"):
        if norm_args.get("from_speaker") and not norm_args.get("scope") and not norm_args.get("span_ids"):
            norm_args["scope"] = "cluster"
    return op, norm_args


def _default_host_memory_op(data_dir: Path, op: str, args: dict[str, Any], *, session_id: str) -> dict[str, Any]:
    """Delegate directly to `SuperAgentGateway._run_memory_tool_op` without duplicating MoMoMemory logic."""
    from superagent_gateway import SuperAgentGateway

    return SuperAgentGateway._run_memory_tool_op(
        SimpleNamespace(data=Path(data_dir)),
        op,
        args,
        session_id=session_id,
    )


def _default_dream_base_context(data_dir: Path, session_id: str) -> str:
    """Build the same rich Dream baseline context used by SuperAgent (`USER.md`/`MEMORY.md`, compaction alerts, vault tree, recordings, connectors)."""
    from superagent_gateway import SuperAgentGateway

    system_prompt, _, _ = SuperAgentGateway._build_memory_review_session(
        SimpleNamespace(data=Path(data_dir)),
        session_id,
    )
    return system_prompt


def _build_dream_system_prompt(base_context: str = "") -> str:
    agy_protocol = (
        "## AGY 只读沙盒与原生 MCP 工具协议\n"
        "你是 MoMo Agent 的闲时记忆整理器（Dream Memory Review），当前运行在严格只读沙盒中。\n"
        "禁止使用 shell 或文件系统工具读取或修改任何文件。\n"
        "上文基线上下文提到的只读查询工具在当前会话均已通过原生 MoMo Host MCP 接入（名称带 `momo_` 前缀），请直接调用：\n"
        "- `momo_read_daily_evidence`、`momo_list_notebooks`、`momo_read_notebook`\n"
        "- `momo_list_recordings`、`momo_read_recording`、`momo_search_recordings`\n"
        "- `momo_list_connector_activity`、`momo_list_people_roster`、`momo_session_search`\n"
        "- `momo_phone_context`、`momo_search_memory`、`momo_read_memory_evidence`\n"
        "写入操作不直接经工具执行；完成全部查证后，只输出一条纯 JSON 对象（不要 Markdown 代码围栏或额外说明），由宿主校验后原子落盘：\n"
        "{\n"
        '  "proposals": [\n'
        '    {"op": "memory", "args": {"action": "add|patch|remove", "target": "memory|user", "old_text": "patch/remove 必填（原条目唯一片段）", "content": "add/patch 必填（也可传 operations 批量提交）"}},\n'
        '    {"op": "notebook", "args": {"action": "write|move|remove", "path": "people/alice.md", "title": "...", "content": "...", "mode": "replace"}},\n'
        '    {"op": "relabel_speakers", "args": {"source_id": "...", "target_speaker": "...", "from_speaker": "...", "scope": "cluster", "span_ids": [], "reason": "...", "importance": "incidental", "benefit": "...", "supporting_source_ids": []}}\n'
        "  ],\n"
        '  "memory_review": {"outcome": "updated|no_change", "reason": "简明说明保存、合并或无需改动的原因"}\n'
        "}\n"
        "若无需任何修改，proposals 填 [] 且 memory_review.outcome 填 no_change。"
    )
    cleaned = (base_context or "").strip()
    if cleaned:
        return f"{cleaned}\n\n{agy_protocol}"
    return agy_protocol


DEFAULT_DREAM_TOTAL_TIMEOUT: float | None = None
DEFAULT_DREAM_IDLE_TIMEOUT = 360.0
DEFAULT_DREAM_REPAIR_IDLE_TIMEOUT = 180.0


class AgyDreamRunner:
    """Runs isolated read-only Dream curation via AGY ACP native MCP and commits validated proposals via MoMoMemory."""

    def __init__(
        self,
        data_dir: Path,
        *,
        run_tool_op: Callable[..., dict[str, Any]] | None = None,
        pool: AgyAcpPool | None = None,
        client_factory: Callable[[Path], AgyAcpClient] | None = None,
        env: dict[str, str] | None = None,
        add_dirs: Sequence[Path] = (),
        mcp_servers: Sequence[dict[str, Any]] = (),
        base_system_prompt: str = "",
        model: str = "",
        read_guard: DreamReadGuard | None = None,
        max_total_reads: int = DEFAULT_DREAM_MAX_TOTAL_READS,
        max_repeat_reads: int = DEFAULT_DREAM_MAX_REPEAT_READS,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._run_tool_op = run_tool_op
        self._pool = pool
        self._client_factory = client_factory
        self._env = dict(env) if env is not None else None
        self._add_dirs = tuple(Path(d) for d in add_dirs)
        self._mcp_servers = tuple(mcp_servers)
        self._base_system_prompt = base_system_prompt
        self._explicit_model = model
        self._read_guard = read_guard
        self._max_total_reads = max(1, int(max_total_reads))
        self._max_repeat_reads = max(1, int(max_repeat_reads))

    def _resolve_model(self) -> str:
        # Default Dream curation to the fast/light Gemini model unless explicitly overridden.
        if self._explicit_model.strip():
            return self._explicit_model.strip()
        return DEFAULT_ONESHOT_MODEL

    def _exec_host_op(self, op: str, args: dict[str, Any], *, session_id: str) -> dict[str, Any]:
        if self._run_tool_op is not None:
            return self._run_tool_op(op, args, session_id=session_id)
        return _default_host_memory_op(self.data_dir, op, args, session_id=session_id)

    def run(
        self,
        session_id: str,
        prompt: str,
        *,
        stop: threading.Event | None = None,
        heartbeat: Callable[[], None] | None = None,
    ) -> str:
        from memory_review import InvalidReviewReceipt, outcome as verify_review_receipt
        from momo_memory import memory_home
        from superagent_gateway import RepeatedToolRead

        base_context = self._base_system_prompt.strip() or _default_dream_base_context(self.data_dir, session_id)
        sys_prompt = _build_dream_system_prompt(base_context)
        is_review_session = session_id.startswith("momo-review-")
        allowed_dream_tools = (
            DREAM_MCP_READ_TOOLS
            if is_review_session
            else (DREAM_MCP_READ_TOOLS - {"momo_read_daily_evidence"})
        )
        policy = McpOnlyPolicy(allowed_tools=allowed_dream_tools, allowed_servers=("momo",))
        model = self._resolve_model()
        guard = self._read_guard or DreamReadGuard(
            max_total_reads=self._max_total_reads,
            max_repeat_reads=self._max_repeat_reads,
        )
        effective_stop: Any = _CombinedStopEvent(stop, guard.abort_event)
        last_update_beat = [0.0]

        def _beat() -> None:
            if guard.should_abort:
                raise RepeatedToolRead(guard.stall_reason)
            if stop is not None and stop.is_set():
                raise TimeoutError("Memory review stopped")
            if heartbeat is not None and not guard.stalled:
                heartbeat()

        def _on_update(su: dict[str, Any]) -> None:
            if guard.stalled or (stop is not None and stop.is_set()):
                return
            now = time.monotonic()
            utype = str(su.get("sessionUpdate") or "")
            if utype in ("tool_call", "tool_call_update") or (now - last_update_beat[0]) >= 2.0:
                last_update_beat[0] = now
                if heartbeat is not None:
                    heartbeat()

        committed_keys: set[tuple[str, str]] = set()

        def _apply_proposals(raw_proposals: Any, committed: list[dict[str, Any]]) -> None:
            if not isinstance(raw_proposals, list):
                return
            # Validate every proposal upfront so a malformed later entry never leaves partial writes.
            validated = [validate_dream_proposal(entry) for entry in raw_proposals]
            for op, args in validated:
                dedupe_key = (op, json.dumps(args, sort_keys=True, ensure_ascii=False))
                if dedupe_key in committed_keys:
                    committed.append(
                        {"op": op, "skipped_duplicate": True, "result": {"success": True, "skipped_duplicate": True}}
                    )
                    continue
                _beat()
                res = self._exec_host_op(op, args, session_id=session_id)
                committed.append({"op": op, "result": res})
                if isinstance(res, dict) and res.get("success") is False:
                    raise ValueError(f"Host write failed for '{op}': {res.get('error') or 'unknown error'}")
                committed_keys.add(dedupe_key)

        def _ephemeral_mcp_call(tool_name: str, tool_args: dict[str, Any]) -> Any:
            allowed, reason = guard.check_read(tool_name, tool_args)
            if not allowed:
                raise RuntimeError(reason)
            _beat()
            return execute_memory_mcp_op(
                lambda host_op, host_args: self._exec_host_op(host_op, host_args, session_id=session_id),
                tool_name,
                tool_args,
            )

        def _run_session(client: AgyAcpClient, sid: str) -> str:
            next_input = prompt
            for attempt in range(2):
                _beat()
                try:
                    turn = client.prompt(
                        sid,
                        next_input,
                        policy=policy,
                        timeout=DEFAULT_DREAM_TOTAL_TIMEOUT,
                        idle_timeout=DEFAULT_DREAM_IDLE_TIMEOUT if attempt == 0 else DEFAULT_DREAM_REPAIR_IDLE_TIMEOUT,
                        stop=effective_stop,
                        on_update=_on_update,
                    )
                except AcpTimeoutError:
                    if guard.should_abort:
                        raise RepeatedToolRead(guard.stall_reason)
                    raise
                if guard.should_abort or (guard.stalled and turn.stop_reason == "cancelled"):
                    raise RepeatedToolRead(guard.stall_reason)
                _beat()
                raw_text = turn.text.strip()
                try:
                    parsed = extract_json_payload(raw_text, prefer_object=True)
                except ValueError as err:
                    if guard.stalled:
                        raise RepeatedToolRead(guard.stall_reason) from err
                    if attempt == 0:
                        next_input = (
                            f"Host failed to parse JSON output ({err}). "
                            'Return ONLY one raw JSON object (no Markdown fences): '
                            '{"proposals": [...], "memory_review": {"outcome": "updated|no_change", "reason": "..."}}.'
                        )
                        continue
                    raise InvalidReviewReceipt(f"Dream output is not valid JSON: {err}") from err

                if not isinstance(parsed, dict):
                    if guard.stalled:
                        raise RepeatedToolRead(guard.stall_reason)
                    if attempt == 0:
                        next_input = (
                            "Host expected a JSON object. Return ONLY one raw JSON object: "
                            '{"proposals": [...], "memory_review": {"outcome": "updated|no_change", "reason": "..."}}.'
                        )
                        continue
                    raise InvalidReviewReceipt("Dream output must be a JSON object")

                commit_results: list[dict[str, Any]] = []
                if parsed.get("proposals"):
                    try:
                        _apply_proposals(parsed["proposals"], commit_results)
                    except ValueError as err:
                        if attempt == 0:
                            committed_note = (
                                f"Already committed writes (DO NOT re-submit these): "
                                f"{json.dumps(commit_results, ensure_ascii=False)}\n"
                                if commit_results
                                else ""
                            )
                            next_input = (
                                f"Host rejected invalid proposal ({err}).\n"
                                f"{committed_note}"
                                "Fix only the remaining/invalid proposal fields (safe relative paths only, valid op/args) and return valid JSON."
                            )
                            continue
                        raise

                if isinstance(parsed.get("memory_review"), dict):
                    receipt_output = json.dumps({"memory_review": parsed["memory_review"]}, ensure_ascii=False)
                else:
                    receipt_output = raw_text

                try:
                    verify_review_receipt(memory_home(self.data_dir), session_id, receipt_output)
                    return receipt_output
                except InvalidReviewReceipt as err:
                    if guard.stalled:
                        raise RepeatedToolRead(guard.stall_reason) from err
                    if attempt == 1:
                        raise
                    next_input = (
                        f"Host receipt verification failed ({err}). "
                        + (
                            f"Previous host commit receipts: {json.dumps(commit_results, ensure_ascii=False)}\n"
                            if commit_results
                            else ""
                        )
                        + "Keep already-persisted writes. If a write failed or is still needed, emit corrected proposals; "
                        'otherwise explain why no change was needed and return ONLY {"proposals": [...], "memory_review": {"outcome": "updated|no_change", "reason": "..."}}.'
                    )
            raise InvalidReviewReceipt("Dream memory review failed without a verified receipt")

        with contextlib.ExitStack() as stack:
            if self._mcp_servers:
                active_mcp_servers = list(self._mcp_servers)
            else:
                mcp_srv = stack.enter_context(
                    EphemeralMcpHttpServer(
                        name="momo",
                        tool_specs=dream_readonly_tool_specs(include_daily_evidence=is_review_session),
                        call_tool=_ephemeral_mcp_call,
                        server_name="momo-dream-mcp",
                    )
                )
                active_mcp_servers = [mcp_srv.mcp_server_config()]

            if self._pool is not None:
                return self._pool.run_ephemeral(
                    _run_session,
                    system_prompt_append=sys_prompt,
                    model=model,
                    mcp_servers=active_mcp_servers,
                )

            tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="momo-agy-dream-"))
            work_dir = Path(tmp)
            client = (
                self._client_factory(work_dir)
                if self._client_factory
                else AgyAcpClient(
                    cwd=work_dir,
                    env=self._env,
                    add_dirs=self._add_dirs,
                    dangerously_skip_permissions=False,
                )
            )
            try:
                client.start()
                sid = client.new_session(
                    cwd=work_dir,
                    system_prompt_append=sys_prompt,
                    model=model,
                    mcp_servers=active_mcp_servers,
                )
                try:
                    return _run_session(client, sid)
                finally:
                    with contextlib.suppress(Exception):
                        client.close_session(sid, timeout=3.0)
            finally:
                client.close()
