# OpenDive 源码来源

MoMo Agent 的 Mac 通话标注与窗口画面比对使用 [OpenDive 18806c62e3e2bf9dbae8869189cd298ebe2b3678](https://github.com/zicojiao/opendive/tree/18806c62e3e2bf9dbae8869189cd298ebe2b3678)。本目录保留上游相对路径。下列 9 个 Swift 文件共 1,381 行，导入时均与该提交逐字节一致。

| 上游路径 | 用途 |
| --- | --- |
| [Sources/OpenDive/InkOverlay.swift](Sources/OpenDive/InkOverlay.swift) | 跨屏标注面板、形状绘制与清除，由 Mac 应用目标直接编译 |
| [Sources/DiveKit/Agent/Executor.swift](Sources/DiveKit/Agent/Executor.swift) | 解析后的绘图命令执行、坐标映射、标注事件 |
| [Sources/DiveKit/Commands/Command.swift](Sources/DiveKit/Commands/Command.swift) | 绘图命令解析 |
| [Sources/DiveKit/Screen/FrameDiff.swift](Sources/DiveKit/Screen/FrameDiff.swift) | 区域灰度差异 |
| [Sources/DiveKit/Screen/ScreenCapture.swift](Sources/DiveKit/Screen/ScreenCapture.swift) | Frame、坐标转换、JPEG 编码 |
| [TaskLog.swift](Sources/DiveKit/Agent/TaskLog.swift)、[AppLauncher.swift](Sources/DiveKit/Input/AppLauncher.swift)、[InputDriver.swift](Sources/DiveKit/Input/InputDriver.swift)、[KeyMap.swift](Sources/DiveKit/Input/KeyMap.swift) | 上游执行器的编译依赖 |

本地 [Package.swift](Package.swift) 将所需模块编译为 DiveKit。MoMo Agent 在 [VoiceWindow.swift](../../Apps/MacApp/Desktop/VoiceWindow.swift) 中处理授权、取帧、标注和模式选择。原有窗口导航使用受限动作，独立的跨应用授权使用完整的命令解析和执行器。

网页滚动直接调用上游 [InputDriver.scroll(at:direction:notches:)](Sources/DiveKit/Input/InputDriver.swift#L133)，每次发送一个刻度，授权和方向核验通过后再继续。MoMo 新增的 [ScrollVerification.swift](Sources/DiveKit/Screen/ScrollVerification.swift) 通过 FrameDiff 的灰度缩略图核验垂直移动，单独计入适配代码。

## 跨应用模式的上游适配

- [Agent.swift](Sources/DiveKit/Agent/Agent.swift) 移植自[上游任务循环](https://github.com/zicojiao/opendive/blob/18806c62e3e2bf9dbae8869189cd298ebe2b3678/Sources/DiveKit/Agent/Agent.swift)。保留任务启动、截图、稳定检测、命令批次、回读、接管监控、改口、恢复和停止。上游的 Gemini Live 和本机麦克风路径由异步决策接口替换，声网负责通话，[computer_agent.py](../../Services/LiveVoice/computer_agent.py) 负责 Qwen 工具调用。完成复核阶段只接受单行 done。
- [Companion.swift](Sources/OpenDive/Companion.swift) 保留伴随光标、状态、字幕、位置布局和停止交互，使用 MoMo 头像，移除上游隐藏系统光标的私有 API。[Overlays.swift](Sources/OpenDive/Overlays.swift) 提取关闭按钮等配套视图。MoMo 自有应用入口和通话界面负责发起任务。
- [VoiceComputer.swift](../../Apps/MacApp/Desktop/VoiceComputer.swift) 在 Mac 上绑定本次通话的授权与目标，管理画面凭据、共享期间的直接执行、旧客户端任务确认、超时和回执。上述适配文件与前述 9 个原样文件分开统计。

原有「允许连续浏览」的 [BrowseAgent.swift](Sources/DiveKit/Agent/BrowseAgent.swift) 与 [desktop_loop.py](../../Services/LiveVoice/desktop_loop.py) 继续限制在单窗口浏览权限内。

[MIT 许可证](LICENSE) 和 [第三方声明](THIRD_PARTY_NOTICES.md) 随 Mac 应用一起分发，位于 `Contents/Resources/OpenDiveLicenses/`。更新时逐一对照上游提交中的同名文件和许可声明，并重新运行窗口定位、标注清除、画面比对与暂停测试。
