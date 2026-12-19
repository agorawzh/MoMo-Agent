# Dive 通话内桌面调度

2026-12-19 · [Pipecat 通话状态](pipecat-call-tasks.md) · [网关入口](../../Services/LiveVoice/realtime/ten.py)

## 试用边界

默认通话继续使用 ConvAI。仅对已有 Pipecat 试用入口选中的通话，网关读取 `MOMO_PIPECAT_DIVE=1`。该模式需要 TEN 连接和 `MOMO_JEV_URL`。关闭 Dive 后，配置 JEV 的 Pipecat 试用只做旁路判断。原 `MOMO_PIPECAT_NAVIGATION` 站点试验不再接入实时管线。

Dive 从建会起跳过个人记忆、个人画像、会议工具和 SuperAgent。仅使用本次通话和当前任务的内容。Mac 的 `/desktop/status` 仅读取配对、直接操作授权与共享版本，并按需确认一个明确点名的应用。没有该接口、没有授权或缺少共享版本时不派发。用户主动问屏幕内容时，使用同一授权版本只读获取当前画面。原有通话历史归档和用户选择的录音策略保持不变。

## 一通电话内如何调度

1. [意图处理器](../../Services/LiveVoice/realtime/intent.py) 接收 Pipecat 转录帧。每个有效快照并行发起 JEV 分类、Qwen 结构化目标提取及 Mac 授权检查。过期结果不进入当前任务。紧急停止和明确的拒绝语优先在本地处理。
2. [CallTasks](../../Services/LiveVoice/realtime/tasks.py) 持有任务 ID、目标版本、运行状态和 90 秒总预算。用户开始下一轮发言时打断播报，已确认的任务继续。仅临时激活应用而尚未确认的步骤会被撤回。重复结果不再创建新目标。
3. [Dive 适配器](../../Services/LiveVoice/realtime/dive.py) 复用 voice_decision 和 Computer Agent。明确点名且经 Mac 确认的已安装应用，跨窗口稳定 200 ms 后允许提前激活。提前阶段只允许一次 open，不向模型开放后续桌面输入。其余操作等待语义结束和最终转录，复用 Mac 的共享、画面凭据和输入检查。
4. 任务运行中的追加与修正通过同一目标 ID、同一共享版本的 steer 下发。若旧视觉推理未完成，其结果被丢弃。已在途的 Mac 交换须先读回，已提交的发送动作不得重放。原目标已结束后，只有已核实、同一授权、不同的明确新目标且不含消息投递，才允许以新操作 ID 接续。挂断或撤销时终止执行。
5. 任务接收、进度、完成、失败和取消保持静默。主动提问和必要澄清可触发 TTS。询问执行结果时只读真实回执，Mac 返回 finished 仍需视觉核验成功才能报告完成。对话不等待执行器跑完。

## 验证范围

- [Dive 测试](../../Services/LiveVoice/test_dive.py) 覆盖直接授权、伪造权限字段、共享版本变化、并行推理、迟到纠正、连续修订、明确否定、应用预激活、静默和主动提问。LiveVoice 共 172 项通过。架构检查通过。核心运行时 440 项中跳过 7 项，其余通过。
- 隔离联调使用真实 Pipecat Worker、H800 JEV 与 Qwen、Computer Agent、临时配对库和 Python Mac 桥。输入为合成的 TEN 转录帧，原生桌面回执和音频输出为模拟。打开日历、切换周视图、改成月视图、问时间、停一下，桌面收到同一目标的一次 start、两次 steer 和一次 interrupt。只有问时间触发合成。没有读取个人上下文。
- 尚未部署到线上网关，未验收 iPhone、真实桌面与 TTS 播放。更新 Mac 语音桥时应保留机器上独有的反馈与音频扩展。开启试用前应核对新授权接口与 TEN、JEV 和 Qwen 的实际可用性。
