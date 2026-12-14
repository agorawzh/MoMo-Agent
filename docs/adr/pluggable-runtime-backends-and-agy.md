# 可插拔 Agent 运行时抽象与自包含 Antigravity ACP 后端

2026-12-10。状态：已提议（PR #287，待维护者合入确认）。

## 背景

此前 MoMo Agent 仅支持 DeepSeek Harness（DSH）+ SuperAgent 作为唯一 Agent 运行时，并在 PR #117 移除了旧版基于非官方凭证与 Hermes 内部通道的 Antigravity 支持。

随着官方 Antigravity CLI（`agy`）提供标准 ACP v1 stdio JSON-RPC 2.0 协议（`agy acp --stdio`）、官方 Google 订阅 OAuth（`authenticate(methodId="oauth-personal")`）、原生 HTTP MCP 接入以及 `--sandbox` / `--cli_dir_name` 隔离选项，希望使用 Google 订阅运行 MoMo 的用户需要一条不依赖 Gemini API Key、不改动 `Vendor/SuperAgent/` 且可独立启用或移除的正式集成路径。

本 ADR 显式更新 `AGENTS.md` 中“DSH/SuperAgent 作为唯一运行时”的单一运行时约定（保留 DSH/SuperAgent 为 Codex、Claude 与 Custom API 的默认运行时）。

## 决策

1. **引入后端协议与注册表（`Apps/MacApp/Runtime/backends/`）**
   - 抽取 `RuntimeBackend`、`AuthProvider`、`OneshotRunner`、`BackendCapabilities` 等协议（`protocols.py`）与配置驱动的自动注册表（`registry.py`）。
   - `backends/superagent/` 封装既有 Codex / Claude / Custom API 路径，`backends/direct_http/` 保持原有直连 HTTP oneshot 与兴趣阅读策展逻辑不变。
   - 保持 `Vendor/SuperAgent/` 零改动。

2. **将 Antigravity（AGY）实现为完全自包含的可选插件目录（`Apps/MacApp/Runtime/backends/agy/`）**
   - 协议层（`acp_client.py`）：统一以 `--disable-telemetry --sandbox --include-default-customizations=false --cli_dir_name momo-agent-acp` 启动 `agy acp --stdio`，从不通过 `--add-dir` 暴露 `<data>` 根目录。
   - 安全策略层（`policies.py`）：独立维护 `DenyAllPolicy`、`McpOnlyPolicy`、`ReadOnlyPolicy`、`ScopedWorktreePolicy`、`OneTimeGrantStore` 与 `momo-choices` 确认卡格式化，所有敏感路径/凭据（`api-key`、`.env`、`.git/` 等）硬拦截不进入待授权池。
   - Host HTTP MCP 桥（`mcp_bridge.py`）：按能力令牌拆分只读（Triage / Dream）与读写（Chat / Worker）权限；`momo_read_daily_evidence` 仅在宿主已登记的活跃 `momo-review-*` Dream 会话且使用只读令牌时开放，服务端二次收敛至 `DREAM_MCP_READ_TOOLS`。
   - 网关与任务隔离（`gateway.py`、`dream.py`、`oneshot.py`、`triage.py`）：复用 `SuperAgentGateway` 的会话存储、SSE、附件与 `_build_memory_review_session` Dream 基线上下文；通过独立的 `_summary_pool`、`_long_oneshot_pool`、`_triage_pool` 与 Dream 专用进程避免长任务（如 Weekly Wrapped / Dream）阻塞录音总结和聊天。

3. **删除可逆性与零回归边界**
   - 删除 `Apps/MacApp/Runtime/backends/agy/` 目录后，Codex、Claude、Custom API 与 DSH/SuperAgent 仍 100% 完整可用。
   - `model.provider == "agy"` 走 `AgyBackend`/`AgyGateway`；历史旧配置（`antigravity` / `google-antigravity`）或误入 `resolve_superagent_llm` 的配置仍明确报错提示重新选择或切换。
   - 客户端与服务端通过 `Tests/Support/check-architecture-invariants.py` 静态守卫与 `Tests/AgentRuntime/` 回归套件持续验证上述安全不变量。

## 维护者决策要点

合入前维护者需显式确认：
- 是否接受在保留 DSH/SuperAgent 为默认主运行时的前提下，长期维护 `Apps/MacApp/Runtime/backends/` 可插拔边界与自包含的 `backends/agy/` 可选后端；
- 是否接受 `AGENTS.md` 对多后端能力的同步更新。
