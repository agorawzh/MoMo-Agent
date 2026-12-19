# Pipecat 通话内任务的生命周期

> 后续实现见 [Dive 通用调度](pipecat-dive.md)。下文记录首个站点试验，旧站点开关已退出实时管线。

2026-12-19 · [施工方案](../plan/pipecat-live-voice.md) · [上一轮 JEV 旁路验证](pipecat-jev-intent.md)

## 任务跟随通话

每个启用增量判断的 Pipecat 通话持有一个 [CallTasks](../../Services/LiveVoice/realtime/tasks.py)。它是 PipelineWorker 中位于 ExternalTurns 之前的 FrameProcessor。语音轮次、播报和桌面任务分别管理。播报可以被打断，一项操作可以跨过多次发言。

```text
TEN 转录帧 → CallTasks → ExternalTurns → Reply
               ↕                         │
            JEV 分类                      │
               ↕                         │
           任务状态与回执 ←────── 回复时读取 ─┘
               ↕
         经授权的执行器
```

[IntentShadow](../../Services/LiveVoice/realtime/intent.py) 合并转录并调用 JEV。它向控制器报告有效快照和分类。上一轮的意图请求迟到时，只记过期诊断。任务运行期间，用原始请求与最近修订为下一轮提供线索。闲聊不会替换正在执行的目标。

| 输入或事件 | 控制器行为 |
| --- | --- |
| START | 解析器返回获准的动作标识，同一目标跨两个有效窗口稳定至少 200 ms 或已收齐终稿后，允许首次派发。同一在途目标复用 ID |
| WAIT、跨轮闲聊、打断播报 | 保留在途操作与原截止时间。当前句改判为闲聊时停止该句刚启动的动作 |
| APPEND、STEER | 每轮保留最新修订并更新版本。已派发且目标未变的步骤可以继续核验。明确替换执行目标时停止旧步骤，不自动执行替代目标 |
| CANCEL、冲突终稿、挂断、到期 | 取消后续操作，最终回执迟到时不得覆盖已取消状态。Mac 每次交换独立检查授权，失权时停止 |
| 工具回执 | 只接受当前目标的回执。播报前最多等待候选判断 1 秒和在途回执 2 秒。等待结束后任务仍受从首次派发起算的 90 秒总预算限制 |

当前一次只执行一个步骤。追加与改口可以更新请求记录，执行器仍只完成已接受的原步骤。尚未实现通用的多步骤规划、按修订执行后续步骤或断线恢复。通话关闭时取消在途动作，任务不跨电话持久化。

## 首个受限执行器

[导航适配器](../../Services/LiveVoice/realtime/navigation.py) 负责识别允许的站点和生成固定命令。站点名称、浏览器、网址、视觉判断和结果文案都在工具侧。模型只给出结构化页面判断，不能提供任意桌面命令。

默认 ConvAI 路由不变。Pipecat 试用需要配置 TEN 桥，设置 MOMO_JEV_URL 后默认只记录候选。仅当网关设有 `MOMO_PIPECAT_NAVIGATION=bilibili` 时才注入执行器。通过原有试用入口选择新拨出通话，Mac 还必须确认当前已配对、整屏共享并允许直接跨应用操作。撤销当前共享可立即停止操作。移除该变量并重启试用网关可使后续试用恢复旁路。

每次调用沿用 /desktop/computer 的目标 ID、共享版本和画面凭据。回执不明时仅 poll 原目标，禁止重发网址。模型判断期间每 5 秒核对同一帧。页面已打开时复用，在其他应用中先激活 Safari。新画面明确核实首页且 Mac 返回 finished 才确认成功。遇到阻断、无法核实前台或焦点、相同凭据重放时停止。终态仍在加载时只读核验。工具不执行站内搜索或筛选。

诊断事件 call_task 保存目标 ID、发言、版本与状态。intent_shadow 的候选字段改为 action_candidate。site_navigation 中的 url_requested 表示网关发起请求，不能作为实际键鼠输入或站点加载成功的证明。

## 验证范围

- [通用状态测试](../../Services/LiveVoice/test_call_tasks.py) 使用生成报告和播放音乐两个模拟目标。覆盖跨轮追加、改口、闲聊、晚到回执、超时、无工具旁路和取消。真实 Pipecat Worker 中验证 InterruptionFrame 保留任务、CancelFrame 结束任务。
- [执行器测试](../../Services/LiveVoice/test_navigation.py) 使用模拟 Mac 回执，覆盖从浏览器或其他应用开始、复用首页、加载、阻断、撤权、慢模型保活及响应丢失。
- 集成复测使用真实 H800 JEV 和 Qwen、Pipecat Worker、合成转录与页面、临时配对库和 Python Mac 桥。原生窗口和桌面输入使用隔离回执。三次从 Safari、三次从 Finder 开始，六次各请求一次网址，均在样例语义结束前发起，收到核验回执。没有控制用户桌面。尚未通过真实 iPhone、TEN 音频与授权 Mac 同时验证。
- 在仓库根目录运行 `uv run --no-project --python 3.13 --with-requirements Services/LiveVoice/requirements-replay.txt python -B -m unittest discover -s Services/LiveVoice -p 'test_*.py'`。本轮 159 项通过，架构检查通过。核心运行时 440 项中跳过 7 项，其余通过。
