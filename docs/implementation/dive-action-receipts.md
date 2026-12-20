# MoMo Agent · Dive 动作回执和完成核验

2026-12-20，基线 `fa91c735`。本次保留 TEN 转录、Pipecat 工具生命周期和 OpenDive Mac 执行链。普通 ConvAI 通话不创建完成探针。

## 执行边界

- [VoiceComputer](../../Apps/MacApp/Desktop/VoiceComputer.swift) 继续核对授权、任务、画面和控件。每批有操作的请求带一个由运行时生成的 `step_id`，不由模型指定。OpenDive 的工具调用 ID 使用这个值。旧客户端缺少该字段时仍使用画面编号。Mac 的现有接纳集合拒绝重复的步骤 ID，画面票据仍独立校验。
- [Executor](../../Vendor/OpenDive/Sources/DiveKit/Agent/Executor.swift) 按原顺序返回每行的状态。同一批中的行由步骤 ID 和行序号定位。前面的已派发动作不会因为后面失败而被抹掉。回执只带 dispatched、observe、skipped、unknown 等机器值。OpenDive 的连续两次完成确认和用户接管保持原有流程。
- [网关](../../Services/LiveVoice/computer_agent.py) 在已有的语音范围内为整批操作先检查再登记。ASR 修订和正在执行的改口共享已派发记录。独立新请求可以重复已核实的动作。预检明确表明未派发、可重试且证据一致时，允许在新观察上重排。连接中断仅查询同一目标。终稿确认、模型超时、画面变化都不能单独释放已执行的动作。
- [动作关联](../../Services/LiveVoice/action_receipts.py) 把滚轮和翻页键归入同一种效果。用户指定有限次数时，计数须有原话支持，范围为 1 到 5。单次和计数目标达到上限后只做结果核验。未指定类型的通用操作也检查相同动作。持续滚动须有已提交的原话条件和相邻画面的进展证据。识别不到有效进展就停止。鼠标双击属于一个系统手势，滚轮刻度也不等同于翻页次数。
- [CallTasks](../../Services/LiveVoice/realtime/tasks.py) 保留不确定结果，区分已完成和未核实。不同正文按内容摘要区分，摘要不进入日志。最后一步的派发状态、阶段、原因及步骤 ID 随 Pipecat 回调及后续模型上下文传递。完整批次轨迹按 goal 关联诊断事件。模型 JSON 格式错误只重试同一画面上的推理一次，结果仍需通过现有控制和授权检查。

## 完成判断探针

[step_done](../../Services/LiveVoice/realtime/step_done.py) 适配 [Freefall 的谓词与回答校验](https://github.com/walidboulanouar/freefall/blob/67d375713405aab12cea4bc5eadab121d822af71/src/freefall/decide/jev.py)，并参考 [Brain 的并行核验](https://github.com/walidboulanouar/freefall/blob/67d375713405aab12cea4bc5eadab121d822af71/src/freefall/brain/loop.py#L2394-L2438)。不启动另一个桌面执行循环。

通过网关环境变量 `MOMO_DIVE_STEP_DONE` 控制。默认 `off`。仅在确认 `MOMO_JEV_URL` 是配置好的自部署回环转发、允许处理画面时开启。输入包含精简目标、当前一张截图、前台应用和同帧 AX 结构。探针不会把此前的图片、控件文本或原始命令写入诊断。回环转发背后的模型服务仍会收到当前截图。

| 模式 | 行为 |
|---|---|
| `shadow` | 与下一步规划并行，记录判断耗时与分数，不等待它决定动作 |
| `verify` | 单次或目标导向操作中，达到 0.8 时可以放弃新的规划结果，请求 OpenDive 获取新画面复核。不会据此标记完成或跳过指定次数。 |
| `off` | 保留本地动作保护和 OpenDive 核验，不发探针请求 |

建议上线先用 shadow 评估，再决定是否启用 verify。探针限制 650 ms。低分和超时不构成重放依据。持续滚动在 verify 模式缺少判断时进入只读核验。终止任务仍以实际工具回执和结果核验为准。排查时对照 `dive_action_planned`、`dive_action_receipt`、`dive_repeat_blocked`、`dive_step_done`、`dive_early_check`、`call_task`。

## 验收与限制

按[既有联调说明](dive-speech-semantics.md)运行 LiveVoice、OpenDive 测试及独立签名 Mac 测试包。先更新 Mac 与 `mac_bridge.py`，再启用新网关，才能保留独立步骤 ID 和逐行回执。旧桥会忽略新字段。

- 原问题的隔离重放中，通用 computer 规划器反复要求向下翻一页，修复前发出了 4 次滚动，测试主动终止。新回归覆盖点击、输入、滚动、拖动、快捷键、预检冲突、批次部分执行、低分、超时、明确重复、正文差异、独立新请求和改口。
- 临时 Chrome 资料目录内，固定规划器反复请求 PageDown，独立网页只收到一次按键且滚动位置前进。另一路用真实 Qwen 理解合成语音窗口，固定视觉动作 Cmd+T，终稿和 EOS 前只新增一个标签页，回执与任务对应。曾出现一次 Mac 预检要求等待终稿，未确认具体触发条件。保留前台、授权和屏幕检查。
- 单独用合成页码画面测试自部署 pplx-decider-v1.2，目标为第 2 页时，第 2 页约 0.99，第 3 页约 0.004。这里只验证接口，不推算真实通话准确率。临时桌面的截图没有传给判断服务。
- 控件别名、无标签控件位置变化和跨轮同义改写仍可能影响识别。通用进展证据无法精确测量每页距离。未做真实麦克风同条件 Skydive 对比，评估口径见[流式研究](dive-streaming-harness.md)。
