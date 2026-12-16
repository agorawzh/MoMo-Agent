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

本地 [Package.swift](Package.swift) 将所需模块编译为 DiveKit。MoMo Agent 在 [VoiceWindow.swift](../../Apps/MacApp/Desktop/VoiceWindow.swift) 中处理授权、限定单窗口取帧、生成数值绘图命令和管理标注生命周期。执行器只接收本地生成的矩形与箭头指令。

[MIT 许可证](LICENSE) 和 [第三方声明](THIRD_PARTY_NOTICES.md) 随 Mac 应用一起分发，位于 `Contents/Resources/OpenDiveLicenses/`。更新时逐一对照上游提交中的同名文件和许可声明，并重新运行窗口定位、标注清除、画面比对与暂停测试。
