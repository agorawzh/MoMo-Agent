# MoMo Agent · JEV 独立采样和调度建议回放

2026-12-20，基线 `470870bd`。A 是 Dive 文字旁路的可选实现，B 只在测试目录里计算建议。保留旧旁路为默认值。没有部署到生产，也没有修改当前网关配置、GPU、应用或桌面权限。

## A · 采样与权限

[IntentShadow](../../Services/LiveVoice/realtime/intent.py) 在通过本地规则的 ASR 窗口到达时为 JEV 复制独立输入。每通至多一个在途 JEV 请求和一个可替换的最新待判窗口。Qwen 使用已有工作协程和跨轮收尾机制，无需等待 JEV。JEV 也不等 Qwen。服务慢时跳过排队中的中间版本。相同文本转终稿时只升级尚未发出的样本，已提交的同文请求不重发，过期结果只作统计。

[CallTasks](../../Services/LiveVoice/realtime/tasks.py) 仍独占任务生命周期和不确定回执。Pipecat DesktopTools 仍管理工具，Mac 保留输入前的授权与观察检查，暂停和撤权仍走原路径。JEV 请求前和完成时核对语音轮次、语音代次、文本修订、语音边界、期限和当前任务。独立模式还检查任务身份、修订和状态。任务快照描述最近一次任务回执，不能证明某个具体桌面步骤尚未发出。不会据此决定是否点击或输入。

| 网关设置 | 行为 |
| --- | --- |
| `MOMO_DIVE_JEV_MODE=legacy` | 默认。随 Qwen 采样，忙时跳过。未知配置回到此模式。 |
| `MOMO_DIVE_JEV_MODE=off` | 关闭 Dive 文字旁路，Qwen 与本地停止照常工作。 |
| `MOMO_DIVE_JEV_MODE=parallel` | 独立采样，仍只观察。 |
| `MOMO_DIVE_JEV_CONTEXT=0` | 独立模式不向 JEV 传新增状态，本地任务过期检查仍生效。默认为 1。 |

这些开关只管启用 Dive 时的文字判断。已有输入包含当前语音和上一请求。增量字段仅为状态、修订号、操作类别、待补和记录状态、最近结果阶段、派发与未决标记。任务 ID 只做本地比较，不发给 JEV。新增诊断不记录原文、字段值、授权凭据、截图、控件表或完整模型响应。

`jev_shadow` 用 turn、speech_epoch、revision、final 对齐同一版非缓存 Qwen 结果。window 标记采样时窗口。queue_ms、milliseconds、elapsed_ms 分别为等待、推理及自该版首次接收至返回耗时。stale_reason 区分轮次、修订、边界、过期和任务变化。skipped 表示取出时已失效，unavailable 表示未取得可用分类。尚未取出就被替换的窗口不会产生推理事件。通话结束取消工作协程，丢弃待判数据。

## B · 仅回放

[建议实验](../../Tests/Support/replay_jev_advice.py) 的三个独立选项默认关闭。它只能返回诊断标签，不能调用 Mac、取消任务、修改计划或释放不确定回执。

- `--preobserve` 用 START 模拟检查空闲且尚无 VAD 预观察的情况。保留手机原有按语音活动触发预热的时机。
- `--preserve` 用 APPEND 模拟建议保留前置依赖。
- `--pause` 用 STEER 模拟建议短暂暂停明确尚未派发的旧动作。后两项都要求同一任务、已明确 not_sent。仅第一次候选决策可消费建议。预测返回后 120 ms 失效。
- 置信度 0.90 和 120 ms 均为实验参数。语音、授权、任务或未决状态变化时丢弃。CANCEL、WAIT、CHAT 不产生建议。

## 结果与局限

网关空闲时使用独立临时目录中的新代码，真实 Pipecat、Qwen4、JEV 与模拟 Mac。在相同合成窗口上轮换各组顺序，最后一轮使用固定种子的随机顺序。普通轨迹每组 12 条，按仅一次正确启动或修订、或应保持静默计分。此指标仅为模拟调度结果，不代表真实桌面完成率。

| 模式 | 普通轨迹严格通过 | 终稿前正确启动 | 普通轨迹 JEV 请求 / 未过期 | 100 ms 密集轨迹 JEV 请求 / 未过期 |
| --- | --- | --- | --- | --- |
| 关闭 | 7/12 | 2 | 0 / 0 | 0 / 0 |
| 旧旁路 | 7/12 | 3 | 29 / 29 | 15 / 6 |
| 独立、无新增上下文 | 7/12 | 2 | 29 / 29 | 20 / 7 |
| 独立、带上下文 | 7/12 | 3 | 29 / 29 | 20 / 7 |

普通轨迹的独立带上下文组有 24 个可配对的有效窗口，JEV 提前量中位数 167.5 ms，分类与 Qwen 一致 15 次。与关闭组相比，11/12 条轨迹的命令序列相同，其中 6 对有可比较的实际动作请求，首步耗时差中位数为 +1.5 ms。时序抖动会改变提前执行次数。密集轨迹每组 6/6 通过，但均未生成可计时的模拟动作，不能声称首动作提速。

60 条独立分类题中，原输入与加状态分别命中 44 和 45 条。两组分别都将 3 条非取消样本判成取消，2 条真正取消均命中。题目不覆盖所有真实任务状态。11 条建议样本各复用 7 种模拟状态变化，共 77 个检查点。固定置信度的离线测试能分别触发三类建议，真实 JEV 返回时三类均未触发，不能由零触发得出策略安全的结论。优先增加独立的改口、引用、未决回执和慢推理轨迹，再评估阈值。现有结果不支持让 JEV 直接参与执行。

## 复测

本地运行前两条即可验证建议边界。后续命令使用网关已配置的回环服务。网关 JEV 入口为 18043，转发到 H800 的 8043，详见[直连验证](dive-p0-continuity.md)。仅使用仓库中的合成样本，输出目录需为私有临时目录。

```sh
uv run --no-project python3 -B Tests/Support/test_replay_jev_advice.py
uv run --no-project python3 -B Tests/Support/replay_jev_advice.py --preobserve --preserve --pause
umask 077
out=$(mktemp -d)
for dataset in holdout jev-bursts; do
  uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/benchmark-dive-stream.py "$out/$dataset.jsonl" --holdout "Tests/Support/dive-replay/$dataset.json" --jev-compare
done
uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/replay_jev_advice.py --live --classification
uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/replay_jev_advice.py --live --preobserve --preserve --pause
```
