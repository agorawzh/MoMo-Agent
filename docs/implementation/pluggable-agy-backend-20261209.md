# Pluggable `backends/` Architecture & Self-Contained AGY (`agy`) Backend

Date: 2026-12-09
Branch: `XiyeeNishino/feat-pluggable-agy-backend`
Scope: `Apps/MacApp/Runtime/backends/`, `Apps/MacApp/Runtime/`, `Apps/MacApp/Context/interest_reading.py`, `Apps/MacApp/Desktop/`

## 1. Phase 0 Empirical Live Spike (`agy 1.5.27`)

All measurements were collected in isolated `/tmp` directories via official documented `agy` CLI and `agy acp --stdio --disable-telemetry --sandbox` interfaces (no real MoMo user state or credentials touched).

### 1.1 CLI Discovery & Quota
| Command | Wall-Clock Latency | Observed Output Contract |
| --- | --- | --- |
| `agy --version` | `<0.1s` | `1.5.27` |
| `agy models` | `4.27s` | 20 models; non-TTY stdout is clean TSV `<model_id>\t<display_name>`, progress text goes to stderr |
| `agy usage --json` | `6.61s` | JSON envelope: `status: "SUCCESS"`, `command.data.groups[].buckets[]` with `id`, `name`, `window` (`weekly` / `5h`), `remaining_fraction` (`0.0–1.0`), `reset_time` (ISO-8601 UTC) |

### 1.2 Print Mode (`agy -p`) vs Warm ACP (`agy acp --stdio --disable-telemetry --sandbox`)
| Operation | `agy -p --output-format json --json-schema` | `agy acp --stdio --disable-telemetry --sandbox` |
| --- | --- | --- |
| Process startup + handshake | ~4.9s cold start per invocation | `initialize`: **0.08s**; 1st `session/new`: **2.26s**; 2nd `session/new` (warm): **0.008s**; `session/close`: **<0.001s** |
| Model switching | `--model <id>` CLI flag (`rc=1`, `6.40s` on invalid model) | `session/set_model`: **0.001s** with exact full `modelId` (e.g., `gemini-4-hydrogen-low`); `configOptions` also exposes `model`, `thought_level`, `mode` |
| Structured JSON prompt | `gemini-4-hydrogen-low`: **9.89s** (`duration_seconds=4.94s`, 2 turns)<br>`gemini-4-carbon-low`: **13.56s** (`duration_seconds=8.77s`, 2 turns) | `gemini-4-hydrogen-low`: **2.77s** (3.5×–4.9× faster; 1 turn) |
| System prompt injection | Prompt-text prefix only | `_meta.antigravity.systemPrompt.append`: verified honored on turn 1 (`4.36s`), turn 2 reached **85% prefix cache hit** (`14095 / 16599` `cachedReadTokens`) |
| Large prompt payload (32 KB+) | Flag quirk: `-p` takes prompt immediately (`-p <prompt>` at end); `-p ""` + stdin fails (`empty prompt`); CLI argv size risks | Unlimited JSON-RPC stdin framing |
| Tool permission enforcement | `--sandbox` only (no interactive client gate) | Deterministic server→client `session/request_permission` RPC on every `execute` (`run_command`) and `edit` (`write_file`) call with `toolCall.{name, kind, args, locations, rawInput}` and `options: [allow_once, reject_once]`; denying prevented both `probe.txt` and `test_write.txt` creation |
| Mid-flight cancellation | SIGTERM | `session/cancel` notification → `stopReason: "cancelled"` in **0.81s** |

### 1.3 Empirical Decisions & Round-1 Hardening Probes (`agy 1.5.27`)
1. **`AgyOneshotRunner` transport**: Use a bounded pool (`max_clients=2`, auto-recycling after 32 sessions) of warm `agy acp --stdio --disable-telemetry --sandbox` processes (`session/new` 8ms, `session/set_model` 1ms, `session/prompt` 2.77s, `session/close` <1ms) paired with `DenyAllPolicy` and host-side JSON extraction (`prefer_object=True`) / schema validation (plus one bounded schema-repair turn). Dream and ambient triage run on isolated clients/pools using `DEFAULT_ONESHOT_MODEL` (`gemini-4-hydrogen-medium`) so long Dream runs can never starve recording summaries.
2. **Global config & permission isolation**: Empirically verified on `agy 1.5.27` that launching with `--include-default-customizations=false --cli_dir_name momo-agent-acp` isolates CLI settings under `~/.gemini/antigravity-cli/momo-agent-acp/settings.json` (locked to `{"toolPermission": "request-review", "agentMode": "default", "permissions": {"allow": [], "deny": []}}`, mode `0600`) while continuing to read the user's authenticated Google OAuth login. This guarantees global `~/.gemini` rules, skills, MCP servers, or loose `always-proceed` allowlists never bypass MoMo's `session/request_permission` gate.
3. **macOS Seatbelt + Capability-Scoped Host HTTP MCP bridge under `~/Library/Application Support` (Zero `--add-dir <data>`)**:
   - Empirically verified on `agy 1.5.27` that files inside `--add-dir` are treated as workspace files and read **without** triggering `session/request_permission`. Therefore, MoMo **NEVER passes `<data>` via `--add-dir`** on any ACP process (chat, worker, triage, Dream, or summary pools), protecting `<data>/api-key`, `<data>/superagent/state/momo-bridge.json`, `<data>/profile/auth.json`, and `.env`.
   - Instead, `agy acp` connects natively (`mcpCapabilities.http: true`) to MoMo's loopback Host HTTP MCP server (`POST /momo/internal/agy/mcp`) using dedicated per-capability tokens (`_mcp_ro_token` for read-only triage, `_mcp_rw_token` for chat/workers; master `bridge_secret` is never handed to any ACP process). Server-side scoping restricts read-only tokens to `MOMO_MCP_READONLY_TOOLS` (returning JSON-RPC `-32003` on any write/network tool), while every MCP call ALSO passes through client-side `session/request_permission` (`call_mcp_tool`).
   - Live regression verified in `~/Library/Application Support/MoMoAgent-acp-sandbox-test-*/Agent/workspace` with zero `--add-dir`: attempting to read `<data>/api-key` triggered `session/request_permission` (`read_file`), was denied (`Blocked reading sensitive path: api-key`, `leaked=False`), while `momo_read_notebook("projects/smoke-check.md")` over read-only Host HTTP MCP succeeded in `6.05s`.
4. **Logged-out OAuth login flow**: Empirically verified on an isolated `$HOME` that `agy acp --login` uses an interactive stdin paste prompt (`terminal-login`, which fails immediately on `stdin=DEVNULL`), whereas ACP JSON-RPC `initialize` → `authenticate(methodId="oauth-personal")` starts a real loopback OAuth callback listener (`127.0.0.1:<port>`) and opens browser sign-in automatically. `AgyAuthProvider.login()` uses ACP `authenticate` directly and falls back to an actionable `ModelSetupError` instructing the user to run `agy` once in Terminal if automatic browser auth cannot complete. Auth URL validation in both Python and Swift is strictly pinned to `https://accounts.google.com/o/oauth2/auth` and `/o/oauth2/v2/auth`.
5. **Model discovery & quota mapping**: `AgyAuthProvider.catalog()` parses `agy models` TSV and filters to official ACP-supported `gemini*` models (excluding third-party models blocked for non-IDE ACP clients). `model_setup.verify_and_save` preserves both the full Gemini catalog and `quota` snapshot so Mac Settings keeps the quota banner and dropdown intact after "保存并重启". Transient network errors on `agy usage --json` raise a network `ModelSetupError` rather than falsely claiming the user is logged out.

## 2. HuggingFace-Style Pluggable `backends/` Module Graph

```text
Apps/MacApp/Runtime/backends/
├── __init__.py          # Public API: AutoBackend, register_backend, list_backends, ModelSetupError, protocols
├── protocols.py         # Frozen dataclasses, shared ModelSetupError & @runtime_checkable Protocols:
│                        #   BackendCapabilities, AuthStatus, QuotaBucket, QuotaSnapshot,
│                        #   OneshotRequest, OneshotResponse, AuthProvider, OneshotRunner, RuntimeBackend
├── registry.py          # Explicit RLock-guarded registry + AutoBackend.from_config(data_dir)
│                        #   Opportunistically loads backends.agy (missing folder = zero impact on other providers)
├── direct_http/
│   ├── __init__.py
│   └── oneshot.py       # Shared OpenAI/Codex/Anthropic oneshot & bounded tool loop (zero behavioral change)
├── superagent/
│   ├── __init__.py      # @register_backend("superagent", aliases=(openai-codex, codex, anthropic, claude, custom, deepseek, ...))
│   └── backend.py       # Thin delegation to existing SuperAgentGateway / superagent_runtime / model_setup
└── agy/
    ├── __init__.py      # @register_backend("agy") + provider_notice label registration
    ├── auth.py          # Local `agy` discovery, ACP `authenticate` login, Gemini-filtered `agy models`, `agy usage --json`
    ├── acp_client.py    # Resilient ACP v1 stdio JSON-RPC 2.0 client & isolated `--cli_dir_name`
    ├── policies.py      # Deterministic permission policies (DenyAll/McpOnly/ReadOnly/ScopedWorktree),
    │                    #   lexical shell/option gate, cryptographic `grant_id` OneTimeGrantStore & momo-choices sanitizer
    ├── mcp_bridge.py    # Authenticated loopback HTTP MCP server (`POST /momo/internal/agy/mcp`) & EphemeralMcpHttpServer
    ├── oneshot.py       # Bounded multi-client AgyAcpPool (auto-recycling), AgyOneshotRunner & URL-verified curator loop
    ├── triage.py        # Ambient transcript / Life Pulse triage + isolated worktree Worker runner -> momo-choices
    ├── dream.py         # Dedicated-client read-only Dream session, DreamReadGuard circuit breaker, proposal validation & deduped host commit
    ├── gateway.py       # AgyGateway serving the exact Mac/iPhone/Watch HTTP/SSE contract (`dsh_ready=False`, `engine="agy"`,
    │                    #   per-`work_id` sessions, non-blocking steer/stop, `polled_at` claiming & startup reconciliation)
    └── backend.py       # Composes AgyBackend implementing RuntimeBackend
```

### Key Properties
- **Zero edits to `Vendor/SuperAgent/`**: Upstream fork diff remains 0.
- **Zero scattered `if provider == "agy"` branches**: `momo_agent.py`, `model_setup.py`, `superagent_gateway.py`, and `interest_reading.py` resolve through `AutoBackend` / `provider_notice` registration. Deleting `Apps/MacApp/Runtime/backends/agy/` leaves Codex, Claude, and Custom API 100% functional.
- **Zero Gemini API Key on AGY**: Main chat, ambient transcript/Life Pulse triage, Workers, recording summaries, morning briefing, Today todos, interest reading, and Dream memory consolidation all execute over the signed-in `agy` subscription route. Life illustrations remain Codex-only (identical to Claude/API).

## 3. Security Boundaries & Invariant Compliance

- **Official interfaces only**: Only public `agy` CLI (`--version`, `models`, `usage --json`) and `agy acp --stdio --disable-telemetry --sandbox --include-default-customizations=false --cli_dir_name momo-agent-acp` JSON-RPC 2.0 methods (`initialize`, `authenticate`, `session/*`) are used.
- **Mandatory sandbox, isolated CLI settings & no telemetry**: Every `agy acp` process launches with `--sandbox`, `--disable-telemetry`, `--include-default-customizations=false`, and a MoMo-owned `--cli_dir_name` settings file locked to `toolPermission: "request-review"`.
- **Deterministic client-side `session/request_permission` gate**:
  - `_pick_option_id` strictly selects `allow_once` / `reject_once` and NEVER selects persistent `allow_always` options.
  - `DenyAllPolicy` (oneshot / curator): rejects every tool execution request.
  - `McpOnlyPolicy` (Dream / curator): permits ONLY explicitly allowlisted `momo` MCP tools with `allow_once`.
  - `ReadOnlyPolicy` (ambient triage): fails closed when `allowed_read_roots` is empty or no verifiable target path is present, rejects all writes/edits and arbitrary shell commands, permits only read-only workspace inspection inside `allowed_read_roots`, strictly read-only `momo-cli` queries (parsed lexically, honoring `"$DSH_SUPERAGENT_MOMO_CLI"` while blocking unquoted shell chaining, abbreviated flags, and `--action=disconnect` / mutating flags), and strictly read-only `momo` MCP tools.
  - `ScopedWorktreePolicy` (Workers & main chat): removes arbitrary script interpreters (`python`, `node`, `awk`, `sed`, `swift`, `uv`) as well as `find`/`sort`/`uniq`, enforces per-command safe boolean short-flag clusters (blocking attached/combined short-option path bypasses and symlink-following flags `rg -L`/`--follow`, `grep -R`/`--dereference-recursive`, `ls -L`/`--dereference`), blocks `rg --pre*`, `git -c/--ext-diff/--textconv/--exec-path/--output/-p`, writes inside `.git/`, quote/backslash-obfuscated sensitive targets and `.env.*`/`id_*` variants (`escalation=None`), duplicate `--action` smuggling, unquoted glob/brace/`~` expansion, path-qualified executable spoofing, and MCP `rawInput` masquerading; enforces atomic multi-path grant consumption and `allowed_read_roots` on reads; confines writes strictly to the task's isolated worktree root (`os.path.realpath`); and escalates out-of-scope or external actions via full-command `momo-choices` cards cryptographically bound to host-only 12-hex `grant_id` tokens in `OneTimeGrantStore` (parsing confirmations strictly from owner-typed `inputs.content`, never attachments, after sanitizing model-authored `momo-choices` blocks across CommonMark/HTML variants).
- **Warm process reuse & switch-back safety**: `AgyGateway` reuses one persistent warm `AgyAcpClient` and one continuous main ACP session (`meta.agy_chat_session_id`) serialized via `_main_session_lock` (never evicting active turns, supporting non-blocking `steer`/`stop`), disables DSH internal `/triggers` and `/outbound` endpoints (HTTP 404), and updates backend-neutral `meta.external_trigger_cursor` so switching back AGY → Codex/DSH never replays AGY-handled triggers.
- **Dream memory integrity**: Dream on AGY never writes directly to `memories/` from the ACP sandbox. The dedicated-client read-only session runs under `McpOnlyPolicy` and a per-session `DreamReadGuard` (total-read & repeat-read circuit breaker that freezes heartbeats and raises `RepeatedToolRead` on stalls), emitting structured memory/notebook/relabel proposals that the host validates (`validate_dream_proposal`), deduplicates across retry attempts, and commits atomically via `SuperAgentGateway._run_memory_tool_op`, preserving `hb_cb` heartbeats (`dsh_ready=False`), `record_superagent_memory_write`, `auto_link_voiceprint_memory_file`, and `verify_review_receipt`.
- **Architecture invariants**: All checks in `Tests/Support/check-architecture-invariants.py` (including scope-aware AST enforcement prohibiting data-root `add_dirs`/`--add-dir` leaks and `momo_cli.py` `allow_abbrev=False`) pass cleanly.

## 4. Verification Summary

- **Architecture invariants**: `python3 -B Tests/Support/check-architecture-invariants.py` → `PASS` (all 34 checks, `git diff origin/main -- Vendor/SuperAgent/` = 0 lines).
- **Unified Python test suite**: `python3 -B Tests/Support/run-agent-runtime-tests.py` → **300 tests ran, OK (skipped=7)**, including expanded unit & integration suites across `test_backends_registry.py`, `test_agy_acp_client.py`, `test_agy_backend.py`, and `test_model_setup.py` (covering real `momo-cli --help` & `allow_abbrev=False`, `__main__` `model_setup.py` subprocess errors, all policy/short-option/symlink/sensitive-path bypass vectors, cryptographic `grant_id` `OneTimeGrantStore` + Worker scope alignment + CommonMark/HTML `momo-choices` sanitization, Dream read circuit breaker + full proposal validation + retry deduplication, per-`work_id` sessions + `steer` + `set_model` on resume, cancel preservation, orphan reconciliation, trigger `polled_at` / coalescing, Worker `.html`/`.md` deliverable attachment, and capability-scoped HTTP MCP bridge).
- **Live local `agy 1.5.27` smoke test** (isolated `~/Library/Application Support/MoMoAgent-acp-sandbox-test-*` workspace, isolated `--cli_dir_name`, zero `--add-dir`, all `*_API_KEY` env vars stripped, cleaned up afterward):
  - `AgyAuthProvider.status()`: `connected=True`, `14` Gemini ACP models discovered, quota parsed (`本周剩余 78% · 5小时剩余 87%`).
  - Live `AgyGateway` + `AgyAcpClient` + `ReadOnlyPolicy` under macOS Seatbelt (`--sandbox --include-default-customizations=false --cli_dir_name momo-agent-acp`, zero `--add-dir`): attempting to read `<data>/api-key` was blocked (`leaked=False`), while Host HTTP MCP `momo_read_notebook("projects/smoke-check.md")` inside `~/Library/Application Support/...` succeeded and returned the exact notebook marker, with `settings.json` locked to `request-review`.
- **Mac SwiftUI target compile check**: unsigned `xcodebuild -project MoMoAgent.xcodeproj -scheme MoMoAgentMac -configuration Debug CODE_SIGNING_ALLOWED=NO build` (Swift 6 strict concurrency; temporary DerivedData and Vendor symlinks cleaned immediately).

