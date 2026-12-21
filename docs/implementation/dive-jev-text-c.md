# MoMo Agent · Dive 的 JEV 纯文本 C 方案

本分支以已部署的火山 ASR 和原网关为基线。独立分支上的连续网站导航改动没有包含在此试验中。

在网关配置 `MOMO_DIVE_JEV_MODE=readiness`、`MOMO_DIVE_JEV_CONTEXT=1`、`MOMO_DIVE_STEP_DONE=off`。只有 Dive 启用。即使遗留环境意外开启画面检查，readiness 模式也不会给 JEV 装配视觉探针。Qwen 的桌面视觉规划和原有操作授权保持原样。

JEV 和 Qwen 同时消费语音窗口。JEV 收到当前文本、已有请求、边界和精简任务状态，回答一个 can_start 概率问题。阈值沿用 C 组实验的 0.7。诊断记录概率、时间和修订号，不记录语音原文。JEV 不接收截图、AX 表、可执行计划或完整对话。

- Qwen 先完成、JEV 超时、回答格式错误、版本或任务过期时，不等 JEV，不改变已有决策。READY 无权启动 Qwen 未同意的动作。
- 如果同一版本仍有效，JEV 已返回 NOT_READY 并且 Qwen 给出带授权的操作计划，Pipecat 请 Qwen 再做一次纯文本委托判断。只接受布尔值，不能生成动作。明确否定时不派发，也不将引用记为待补请求。复核不确定或一秒超时时沿用原计划，派发前重新检查授权。停止、口述数据及已派发步骤不走这次复核。
- 该方案不把 JEV 串在 Qwen 之前。分歧时可能增加一次推理，尚无实机加速结论。若 Qwen 先返回，仍可能发生转述或询问被当作指令的情况。

验收时检查 pipecat_mode 的 jev_mode、step_done 和 revision，按 turn 与 revision 对齐 jev_shadow、dive_directive_review、intent_shadow 和桌面步骤回执。回退可在无活动通话时移除本次独立的 systemd 覆盖配置并重启网关，恢复上一版并行六分类。无需改动 TEN、Mac 或手机。
