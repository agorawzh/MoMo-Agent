# 可插拔 Agent 运行时抽象与自包含 Antigravity ACP 后端

2026-12-10。状态：已提议（PR #287，待维护者合入确认）。

## 背景

此前 MoMo Agent 仅支持 DeepSeek Harness（DSH）+ SuperAgent 作为唯一 Agent 运行时，并在 PR #117 移除了旧版基于非官方凭证与 Hermes 内部通道的 Antigravity 支持。

随着官方 Antigravity CLI（`agy`）提供标准 ACP v1 stdio JSON-RPC 2.0 协议（`agy acp --stdio`）、官方 Google 订阅 OAuth（`authenticate(methodId="oauth-personal")`）、原生 HTTP MCP 接入以及 `--dangerously-skip-permissions` / `--cli_dir_name` 选项，希望使用 Google 订阅运行 MoMo 的用户需要一条不依赖 Gemini API Key、不改动 `Vendor/SuperAgent/` 且可独立启用或移除的正式集成路径。

本 ADR 显式更新 `AGENTS.md` 中“DSH/SuperAgent 作为唯一运行时”的单一运行时约定（保留 DSH/SuperAgent 为 Codex、Claude 与 Custom API 的默认运行时）。

## 决策

1. **引入后端协议与注册表（`Apps/MacApp/Runtime/backends/`）**
   - 抽取 `RuntimeBackend`、`AuthProvider`、`OneshotRunner`、`BackendCapabilities` 等协议（`protocols.py`）与配置驱动的自动注册表（`registry.py`）。
   - `backends/superagent/` 封装既有 Codex / Claude / Custom API 路径，`backends/direct_http/` 保持原有直连 HTTP oneshot 与兴趣阅读策展逻辑不变。
   - 保持 `Vendor/SuperAgent/` 零改动。

2. **将 Antigravity（AGY）实现为完全自包含的可选插件目录（`Apps/MacApp/Runtime/backends/agy/`）**
   - 协议层（`acp_client.py`）：统一以 `--disable-telemetry --include-default-customizations=false --cli_dir_name momo-agent-acp` 启动 `agy acp --stdio`，从不通过 `--add-dir` 暴露 `<data>` 根目录。主动编排器（Proactive Orchestrator）与隔离后台 Worker（显式对话 Worker 与主动/定时 Worker）默认传入 `--dangerously-skip-permissions`（与 Codex / DSH SuperAgent 的 `danger-full-access` 执行模型对齐，不引入复杂的客户端 Shell 正则拦截策略）；前台主会话路由器（Chat Router）、纯文本 Oneshot、Dream 记忆整理、兴趣策展与插画子任务等受限流水线则关闭 `--dangerously-skip-permissions`，依赖隔离配置 `toolPermission: "ask"` 执行确定性的轻量边界。
   - 极简策略层（`policies.py`）：仅保留四类最小第一性原理策略——`AllowAllPolicy`（后台自主 Worker / 主动编排兜底）、`DenyAllPolicy`（纯文本/JSON Oneshot）、`McpOnlyPolicy`（前台 Chat Router / Dream / 策展 / 场景抽取）与 `ImageGeneratorOnlyPolicy`（插画子代理，永不选 `allow_always`）。
   - Host HTTP MCP 桥（`mcp_bridge.py`）：按独立能力令牌拆分三类作用域——前台 Chat Router 令牌仅开放 `CHAT_ROUTER_MCP_TOOLS`（`momo_dispatch_worker` / `momo_attach_worker` / `momo_manage_worker`）；只读令牌供主动编排器开放 `MOMO_MCP_READONLY_TOOLS | MOMO_MCP_NETWORK_READ_TOOLS`（Dream 仅在宿主登记的活跃 `momo-review-*` 会话中开放 `DREAM_MCP_READ_TOOLS` 含 `momo_read_daily_evidence`）；读写令牌仅开放给隔离后台 Worker。
   - 网关、双层对话路由与任务隔离（`gateway.py`、`triage.py`、`dream.py`、`oneshot.py`）：复用 `SuperAgentGateway` 的会话存储、SSE、回执（`acknowledgement`）、附件交付与 `_build_memory_review_session` Dream 基线上下文；前台聊天拆分为温热轻量 Chat Router（受 `McpOnlyPolicy(CHAT_ROUTER_MCP_TOOLS)` 约束，寒暄/已知上下文直接秒回，凡需查证/操作任务立刻调用 `momo_dispatch_worker` 或 `momo_attach_worker` 下发 `acknowledgement` 回执并释放主会话锁）与独立并发池（`_chat_worker_sem`，不与主动 Worker 互相抢占）的隔离 worktree Worker（支持流式补充、原生附件交付与失败诚实回执）；主动编排器维护持久化温热 ACP 会话并解耦并发主动 Worker；`AgyOneshotRunner` 未显式指定模型时默认使用快速模型 `DEFAULT_ONESHOT_MODEL`，并通过独立 `_summary_pool`、`_long_oneshot_pool`、curator 池与 Dream 专用进程隔离长任务。

3. **删除可逆性与零回归边界**
   - 删除 `Apps/MacApp/Runtime/backends/agy/` 目录后，Codex、Claude、Custom API 与 DSH/SuperAgent 仍 100% 完整可用。
   - `model.provider == "agy"` 走 `AgyBackend`/`AgyGateway`；历史旧配置（`antigravity` / `google-antigravity`）或误入 `resolve_superagent_llm` 的配置仍明确报错提示重新选择或切换。
   - 客户端与服务端通过 `Tests/Support/check-architecture-invariants.py` 静态守卫与 `Tests/AgentRuntime/` 回归套件持续验证上述安全不变量。

## 维护者决策要点

合入前维护者需显式确认：
- 是否接受在保留 DSH/SuperAgent 为默认主运行时的前提下，长期维护 `Apps/MacApp/Runtime/backends/` 可插拔边界与自包含的 `backends/agy/` 可选后端；
- 是否接受 `AGENTS.md` 对多后端能力的同步更新。
