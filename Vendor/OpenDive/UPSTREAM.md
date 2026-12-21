# OpenDive 源码来源

MoMo Agent 的 Mac 桌面操作基于 [OpenDive 31e39f9f](https://github.com/zicojiao/opendive/tree/31e39f9ffcf3a6494817081a2a9825ef432614ae)，本次从 18806c62 更新。保留 [MIT 许可证](LICENSE) 和[第三方声明](THIRD_PARTY_NOTICES.md)，随 Mac 应用分发至 `Contents/Resources/OpenDiveLicenses/`。

## 来源核对

按 `Sources/DiveKit` 和 `Sources/OpenDive` 下同路径 Swift 文件逐一比对，`InterruptedTask.swift` 对应上游的 `Sources/OpenDive/InterruptedTask.swift`。22 个 Swift 文件中 13 个与上游逐字节相同。使用 Python `difflib.SequenceMatcher(autojunk=False)` 对各文件分别按行匹配，合计 3,875 / 4,203 行，包含注释与空行。另有五个直接引入的上游测试文件。

## Freefall 来源

[Freefall 67d37571](https://github.com/walidboulanouar/freefall/tree/67d375713405aab12cea4bc5eadab121d822af71) 使用 MIT 许可证，版权和全文收录于 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)，随 Mac 包分发。

- `Sources/FreefallCore` 直接引入上游 ElementTable、Mapping、ElementContext、FrameGate。AXElementInfo 来自 Protocol.swift，AXNode 来自 AX.swift，AXSearch 来自 LiveSupport.swift，ElementReader 来自 Elements.swift。采集范围限定在当前应用的焦点窗口和临时控件，跳过密码控件、可编辑值和对话框正文。Observation.swift 将本地控件引用绑定到 MoMo 当前画面凭据。
- `Tests/FreefallCoreTests` 取自上游的 ElementTableTests、ElementContextTests 和 FrameGateDriftTests，保留控件排序、身份检查、表淘汰、上下文和渐变检测用例。
- `Services/LiveVoice/freefall.py` 移植 commands.py 的控件描述、elements.py 的表解析和 live/resolve.py 的匹配逻辑，适配中文名称、序数和无标签控件。computer_agent.py 对接 Qwen 候选选择、截图定位，并按 brain/loop.py 的变化反馈机制处理连续无效点击。
- 2026-12-19 参照同一版本 [FreefallClient/Executor.swift 的 executeElement](https://github.com/walidboulanouar/freefall/blob/67d375713405aab12cea4bc5eadab121d822af71/app/Sources/FreefallClient/Executor.swift#L893-L1014)，在 [ElementBinding.swift](Sources/FreefallCore/ElementBinding.swift) 接入 AX 聚焦、按下及选区写入。AXSearch 报告未完成遍历。Agent 与 Executor 保留原有授权和接管检查，按批次传递经过核对的控件。原生动作结果不明时禁止改用事件重试。范围及验证见 [Dive 通用控件操作](../../docs/implementation/dive-native-elements.md)。
- 2026-12-19 MoMo Agent 在同一上游版本上调整 AXSearch 的批量属性读取和遍历顺序，Elements 按焦点、角色与请求中出现的名称选择摘要，Observation 单独报告文本控件覆盖情况。ElementBinding 对未带编号的单次左键点击执行系统命中测试。原始引用留在当前 Mac 任务，继续交给 OpenDive 的 Executor 核验和派发。

初次引入时原样复用的文件包括以下模块，后续修改见适配边界。

- **任务与安全** · `LiveSessionState`、`InterruptedTask`、`ActionRisk`、`ReviewTarget`、`ButtonLocations`、`TaskLog`。
- **命令与输入** · `Command`、`AppLauncher`、`InputDriver`、`KeyMap`、`PointerDestination`。
- **画面与标注** · `FrameDiff`、`InkOverlay`。

## 适配边界

- 2026-12-21 [连续导航](../../docs/implementation/dive-stream-actions.md) 让 StreamAction 的 navigate 复用 Executor 的 Web 地址检查，在已识别的前台浏览器中支持单步首页导航。保留原生焦点、授权和输入检查，上游版本不变。

- 2026-12-21 [Dive 写入回执和纠正](../../docs/implementation/dive-target-recovery.md) 在 LiveSessionState 只读公开既有核验状态，Agent 暴露核验及局部变化标志，StreamAction 共享浏览器能力判断。FreefallCore.Observation 使用 ElementOrdering.defaultLimit。上游提交不变。

- 2026-12-20 [Dive 流式动作](../../docs/implementation/dive-stream-actions.md) 将应用名解析统一到 AppLauncher。CommandParser 识别应用名外引号，Agent 与 Executor 传递本机解析的应用目标，执行前核对命令、画面与授权。上游版本不变。

- 2026-12-20 [Dive 剪贴板与回执恢复](../../docs/implementation/dive-receipt-recovery.md)在本地新增 ClipboardReceipt，使用 macOS 剪贴板和统一类型标识符识别图像及文件。FreefallCore 的 ElementBinding 提供复制菜单项判定。上游版本保持不变。

- 2026-12-20 [Dive 动作回执与核验](../../docs/implementation/dive-action-receipts.md)在 Agent 与 Executor 暴露批次各行的状态码，宿主将步骤 ID 与帧票据分开。网关适配 Freefall 67d37571 的 step_done、noul 回答校验和并行核验流程。

- 2026-12-20 [连续操作与填写核验](../../docs/implementation/dive-p0-continuity.md) 更新 FreefallCore 的 ElementBinding 与 AXAction。插入回执不明确时仅核对原控件的精确结果，禁止补写。增加 ElementExecutionTests 回归。

- 2026-12-20 [语音边界与内容处理](../../docs/implementation/dive-speech-semantics.md) 复用 Executor 的浏览器清单。StreamAction 只在 Mac 确认前台浏览器、非安全输入且单次按键时允许提前 Cmd+T。

- 2026-12-20 修复系统级 AX 坐标查询同步回调 MoMo Agent 自身悬浮条时的线程隔离崩溃。FreefallCore 的系统命中测试、DiveKit 的窗口归属检查和宿主的网页滚动命中测试在 MainActor 运行。查询返回后重新核对前台进程、控件身份和授权。见 [悬浮条重叠验收](../../docs/implementation/dive-native-elements.md#悬浮条重叠验收)。

- 2026-12-19 [Pipecat 调度迁移](../../docs/implementation/dive-pipecat-runtime.md) 在 Agent.BatchCheck 保留预检原因、记录是否进入执行器。动态画面复核和失败原因透传由宿主实现。FreefallCore 在网页文本控件写入前根据 AXWebArea 祖先选择经焦点和选区核验的键盘输入，避免 AX 写入后无法确认 DOM 事件又重复派发。

- 2026-12-19 的[流式动作](../../docs/implementation/dive-stream-actions.md)在 ActionRisk.swift 中增加临时转录阶段的动作检查，Observation.swift 提供当前观察的控件描述，宿主仍检查授权、画面与控件身份。对应文件以当前本地修改为准。

- [Agent.swift](Sources/DiveKit/Agent/Agent.swift) 沿用上游事件流、意图版本与画面票据、工具回执去重、改口、稳定检测、二次复核和停止。提前观察复用上游的 `.ready`、`.heard` 和 750 毫秒刷新判断，保留用户当前的应用焦点。正式任务可在首次就绪时接收同一显示器和前台进程的预截图。宿主通过 `captureFrame` 提供实时采样，在输入前复核共享范围和画面，按轮关闭原始调试日志。直接操作模式中，成功操作带来可见变化时重置连续无进展步数。上游 886 行中保留 815 行。
- [ScreenCapture.swift](Sources/DiveKit/Screen/ScreenCapture.swift) 向宿主公开帧对应的前台进程标识和灰度缩略图，供发送前复核和近期画面变化检测使用。
- [Executor.swift](Sources/DiveKit/Agent/Executor.swift) 沿用目标检查、输入控制和待核实结果机制。MoMo 宿主通过本次任务授权回调接入现有共享模式。原始引入时上游 573 行中保留 570 行，后续控件操作改动见上方记录。
- [GeminiLive.swift](Sources/DiveKit/Model/GeminiLive.swift) 只保留上游 LiveTransport 接口和事件类型。由 [VoiceComputer.swift](../../Apps/MacApp/Desktop/VoiceComputer.swift) 的 CallTransport 在本地注入 Qwen 工具结果。iPhone 与声网负责音频。上游桌面应用入口、Gemini 网络客户端、凭据和本地麦克风路径由 MoMo 的组件承担。
- [Companion.swift](Sources/OpenDive/Companion.swift) 更新伴随窗、停止、位置与淡出逻辑，保留 MoMo 头像和系统光标。`Overlays.swift` 提取配套视图。
- [TaskCheckpoint.swift](Sources/DiveKit/Agent/TaskCheckpoint.swift) 为 MoMo 的配对设备隔离最近一次任务目标和简要进度，使用上游 InterruptedTask 查找可恢复目标。原有 `BrowseAgent.swift` 和 `ScrollVerification.swift` 继续负责受限浏览与滚动核验。

上游事件状态、命令解析、执行守卫与授权回归测试保留在 [Tests/DiveKitTests](Tests/DiveKitTests)。在仓库根目录执行 `swift test --package-path Vendor/OpenDive`。更新时同步核验 [通话链路](../../docs/implementation/iphone-live-voice.md) 和实际 Mac 的旧帧拒绝、改口、恢复、接管行为。
