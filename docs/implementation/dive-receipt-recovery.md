# MoMo Agent · Dive 改口回执、页面续接与剪贴板

2026-12-20。基线 `3741c640`。延用 [Dive 动作回执](dive-action-receipts.md) 的任务语义、动作次数和停止条件。Pipecat 负责工具生命周期，OpenDive 保留 Mac 输入权限、用户接管与画面票据。没有新增持续任务模式。

## 线上配置

本次在无通话时将 `MOMO_DIVE_STEP_DONE` 从 `shadow` 切到 `off`，保留 `MOMO_JEV_URL` 供文字判断使用。视觉探针和文字判断曾共用服务，视觉请求在实测中 38 次全部超过 650 ms。关闭后通过运行进程环境、语音桥 /ready、Qwen 模型列表和文字请求复核。恢复视觉探针前先验证独立的资源配额和排队时延。

## 改口期间只结算已发动作

- [computer_agent.py](../../Services/LiveVoice/computer_agent.py) 在收到 Mac 响应时统一校验回执。改口期间和 poll 返回的步骤必须与当前在途 step_id 相同。晚到的回执记录为 `dive_action_receipt.late`，旧计划不再产生下一条输入。
- [Dive.execute](../../Services/LiveVoice/realtime/dive.py) 在改口且步骤仍在处理时，最多补查一次当前目标，受 1.6 秒及原工具截止时间双重限制。复用 Mac 已有 poll，先结算再 steer。若返回被覆盖、未完成、缺失或矛盾，维持结果未知和防重保护。正常步骤不增加查询。用户明确停止、撤权或接管不等待这次改口补查。
- [CallTasks](../../Services/LiveVoice/realtime/tasks.py) 保留未核实的结果供判定。对已有 Mac 完成回执但效果未核实的目标，一条不同的新导航要求可在同一授权内重新检查当前画面。仅在新指令已提交、当前界面可识别且适合继续时建立独立操作，继续用 Mac StreamAction 校验实际命令。禁止借此重放旧计划、写入、发送或切换应用。未知执行结果不会因此变成成功。

## 剪贴板

[ClipboardReceipt](../../Vendor/OpenDive/Sources/DiveKit/Input/ClipboardReceipt.swift) 在 Mac 本地读取复制后的格式与版本。来源由获授权的复制快捷键或绑定的复制菜单项确定。优先文件引用，再判断图像，然后沿用文本路径。仅有文件承诺时不把预览当作文件。非文本凭据字段只有来源 ID 和类型，既有桌面观察仍受原来的屏幕授权约束。

粘贴沿用单独的 `press cmd+v` 和 `paste_result`。Mac 检查前台、焦点对象、可接收的 AX 角色和剪贴板变更计数，检查间发生变化就拒绝。类型凭据只能证明剪贴板已变化且存在相应格式，源对象是否匹配和粘贴是否成功仍需核验。未暴露可靠 AX 焦点的自绘区域可能无法完成粘贴。

## 复测与边界

按 [语音回放说明](dive-speech-semantics.md) 运行 LiveVoice、Swift 测试及带签名的独立 Mac 测试包。自动化覆盖迟到回执、工作中补查、错误步骤、预检拒绝、停止、旧目标未核实、当前画面不匹配、写入拦截和剪贴板引用变化。剪贴板测试使用 `NSPasteboard.withUniqueName()`，不修改系统通用剪贴板。

临时 Chrome 联调中，模拟上一任务未核实，使用真实 Qwen 检查测试页截图并限定动作脚本。网页应只收到一次 PageDown 且滚动位置前进。测试只发送本地生成的页面，未测用户真实应用之间的图片或文件粘贴。首次联调曾因前台检查返回 stale，测试在授权后重新确认临时页面焦点，保留了产品的前台校验。

上线时先部署签名 Mac 和 `mac_bridge.py`，再部署网关，继续使用 `MOMO_DIVE_STEP_DONE=off`。观察 `dive_revision_poll`、`dive_action_receipt`、`call_task`，结合目标和步骤 ID 判断是否重复执行。
