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

网页滚动直接调用上游 [InputDriver.scroll(at:direction:notches:)](Sources/DiveKit/Input/InputDriver.swift#L133)，每次发送一个刻度，授权和方向核验通过后再继续。MoMo 新增的 [ScrollVerification.swift](Sources/DiveKit/Screen/ScrollVerification.swift) 通过 FrameDiff 的灰度缩略图核验垂直移动，单独计入适配代码。

另有一份适配文件 [Agent.swift](Sources/DiveKit/Agent/Agent.swift)，来自上述版本的 [原始 Agent.swift](https://github.com/zicojiao/opendive/blob/18806c62e3e2bf9dbae8869189cd298ebe2b3678/Sources/DiveKit/Agent/Agent.swift)。Mac 侧沿用画面稳定检测与完成后重看机制，并加入单次画面凭据、显示器绑定和操作预算。模型事件循环由 [desktop_loop.py](../../Services/LiveVoice/desktop_loop.py) 适配为逐轮 Qwen 视觉决策，复用现有声网通话。此文件单独记录，前述 9 个原样文件的计数保持独立。

[MIT 许可证](LICENSE) 和 [第三方声明](THIRD_PARTY_NOTICES.md) 随 Mac 应用一起分发，位于 `Contents/Resources/OpenDiveLicenses/`。更新时逐一对照上游提交中的同名文件和许可声明，并重新运行窗口定位、标注清除、画面比对与暂停测试。
