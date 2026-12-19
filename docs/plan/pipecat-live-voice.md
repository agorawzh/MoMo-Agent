# MoMo Agent｜Pipecat 实时语音与通话内桌面任务施工方案

2026-12-19 修订 · 施工提案 · 基线 `fc4ff4ab`（0.8.45）· Pipecat `v1.19.0`

> **Dive 后续修订**　下一轮 Dive 按[纯操作模式与跨发言任务理解修复方案](dive-intent-lifecycle-repair.md)施工。语义断句只结束一次发言，待补指令跨段保留。本文的问答和语音播放设计继续适用于普通语音通话。

## 1. 第一通验收电话

用户在 iPhone 上发起通话，选择「共享 Mac 整屏 → 允许跨应用操作」，一口气说完下面这句话。

> 帮我打开 B 站，我想看一部关于人工智能的纪录片，最好是最近一个月发布的，按播放量排序。

| 已经听到的内容 | 此时可以发生的动作 | 后续如何接上 |
| --- | --- | --- |
| 帮我打开 | 等待目标，沿用已授权的屏幕预观察 | 保留尚未说完的部分 |
| 帮我打开 B 站 | “打开 B 站”稳定后发出一次导航，Mac 开始加载页面 | 继续听。先记录“已下发”，看到目标页才记“已完成” |
| 我想看一部关于人工智能的纪录片 | 更新搜索目标。页面就绪后定位搜索框，稳定词可进入输入框 | 新增限定词时替换候选词，保留已经打开的页面 |
| 最近一个月，按播放量排序 | 追加两个条件。依次核对搜索结果、日期和排序控件 | 网站缺少等价筛选条件时如实说明可核实的范围 |
| 本轮语义结束且最终转录已齐 | 对照已完成步骤执行剩余动作，按实际回执回复 | 同一轮只交付一次最终回答。用户只要求查找时停在结果页 |

第一项体验目标是**在用户仍说后半句时，Mac 已经实际发出打开网站的动作**。第二项是用户中途说“算了，改搜 AMD”，MoMo 只修订失效的搜索和筛选步骤。第三项是用户说“停”或接管鼠标后，过期结果无法再次驱动电脑。

本期只管理通话内任务。通话结束时释放内存任务和桌面控制权。SuperAgent、Dream 和 Mac 资料库继续负责长期上下文。已有的独立会议交办按照原有约定运行。Temporal、独立任务计划页、跨天执行、无人值守桌面控制和新增常驻数据库均在本期范围之外。

## 2. 部署与数据流

```mermaid
flowchart LR
    Phone["iPhone · Agora RTC"] <-->|"麦克风上行 / 助手音频下行"| RTC
    Phone -->|"HTTPS 建会、挂断、预观察"| API
    Phone -->|"配对、共享授权、暂停、撤销"| Mac
    subgraph Voice["语音服务器 · 独立 TEN 实例"]
        Control["TEN HTTP 会话控制"] --> RTC["agora_rtc · 单个机器人 UID"] --> Audio["用户 PCM 与时间轴"]
        Audio --> ASR["aligned_periodic_asr"]
        Audio --> EOS["声学边界 + Semantic SOS / MMEOS"]
        EOS --> Bridge["边界转发和事件桥"]
        Bridge -->|"sos / eos 与语音段编号"| ASR
        ASR -->|"增量快照 / 最终文本"| Bridge
        Bridge -->|"播放队列与清空"| RTC
    end
    subgraph Gateway["189 · MoMo Gateway"]
        API["现有会话接口"] --> Worker["每通电话一个 PipelineWorker"]
        Worker --> Router["增量意图处理器"]
        Router --> Plan["通话内任务状态与动作策略"]
        Worker --> Talk["LLMContext / 回复 / 火山 TTS"]
        Plan -->|"真实进度与最终结果"| Talk
    end
    API -->|"start / ping / stop"| Control
    Bridge -->|"识别、边界、播放回执"| Worker
    Talk -->|"带播放版本的 PCM / flush"| Bridge
    Router <--> GPU["H800 · Qwen4-35B-A3B-FP8"]
    Talk <--> GPU
    Plan <-->|"动作、版本、回执"| Mac["Mac · OpenDive / Freefall"]
    Plan <-->|"视觉决策"| GPU
    Mac <-->|"未共享时按需检索 / 通话历史投递"| API
```

### 2.1 语音服务器

实机只读核对发现 `8089`、`8090` 均已被其他实例占用。建议独立实例使用宿主机 `127.0.0.1:8091` 映射容器 `8080`，部署前重新检查。若希望网关使用逻辑端口 `8090`，可在网关本机空闲时将它作为隧道本地端口。端口、连接地址和凭据由部署环境提供。TEN 控制面通过受限隧道或私网访问，实时事件连接按单次通话鉴权。

从运行中的 `property-agroa-fd.json` 提取独立 Graph `momo_streaming_asr`，用独立配置、进程、临时文件和日志目录管理。复用已有 Qwen3-ASR 推理服务。部署资产建议放在 `Services/LiveVoice/ten/`，包含脱敏 Graph、桥接扩展、运行依赖版本及启动检查。先记录远端实际 TEN 提交或镜像摘要、扩展版本与许可证。

| 管线 | 施工要求 |
| --- | --- |
| RTC 输入 | 只订阅本通电话的用户 UID，校验单声道、16 kHz、PCM16、10ms 帧及连续采样序号。隔离机器人音轨，防止把回放当作新指令 |
| 识别 | 复用 `streamid_adapter`、`aligned_periodic_asr`，以当前 100ms 调度、5 秒上下文、10 秒缓冲为起点。实测出字间隔、排队时间、修订次数 |
| 边界 | 复用 `agora_sos_eos` 和 `mmeos`。当前中文配置为语义 SOS、VAD EOS 480ms，MMEOS 插件已启用。实验实例显式选择 semantic EOS，核对 `use_semantic_eos` 和 MMEOS 请求、响应、超时及最终事件。以现有 180ms 静音候选、1000ms 语义等待、1200ms MMEOS 超时为实验起点。先验证超时先后顺序及迟到结果丢弃 |
| 边界转发 | 当前 ASR 在收到 `sos` 时开始周期调度、收到 `eos` 时收束。抽取 `chunk_context` 中的编号和边界转发职责，保持原始音频时间基准、预卷标记和 `speech_epoch`。分别验证短停顿、续说和迟到 EOS |
| 回复 | 编排、意图判断与回复交给 189。精简 Graph 移除 FD Predictor、Slow Thinking、情绪判断、原有对话 LLM 及 TTS 调度，只保留 RTC 回传所需的播放桥。显式关闭原 Graph 的音频 dump |

语义边界只由一个组件裁决。VAD 静音、120ms 静音触发的 ASR 更新和 iPhone 本地 VAD 都只能作为候选信号。MMEOS 超时时记录降级原因。可收束录音段、保存最终文本和继续对话，未确认的发送、删除或提交必须等用户补充明确指令。若语义 SOS 依赖被裁掉的扩展，先补齐必要输入或显式改用声学 SOS 做对照，禁止静默切换。

### 2.2 网关、手机与 Mac

1. 网关沿用现有 HTTPS 接口。在 [建会事务](../../Services/LiveVoice/sessions.py) 中按下表选择引擎，预留 `call_id` 时同时记录引擎、RTC 项目、频道、两个 UID 和实例标识。重试沿用首次绑定。旧记录缺少引擎字段时按 `convai` 读取。
2. 189 上将官方 `pipecat-ai==1.19.0` 作为网关运行时依赖。现有服务是同步 `ThreadingHTTPServer`，建议进程内启动一个长期 asyncio 事件循环，线程通过线程安全入口投递事件，每个 `call_id` 一个 `PipelineWorker`。模型、Mac HTTP 和火山请求用异步客户端或受限线程池，与取消和心跳分开。先在隔离环境验证 Linux x86_64、Python 3.14 的依赖，已有本地验证使用 Python 3.13。若有冲突，采用独立虚拟环境和本机 IPC，保留同一套事件协议。
3. iPhone 继续使用 `session/start`、`session/observation`、`session/stop` 和现有 RTC SDK。返回 `appID/channel/uid/agentUID/token/expiresAt/windowProof`。实验通话中只有 TEN 机器人发布回复。两个 RTC 项目的 App ID 不同，同名频道不能跨项目互听。先验证所选项目实际凭据、发音轨权限和 iPhone 的订阅白名单。旧的匿名入会配置要单独校验 SDK 所需的 token 形式。
4. Mac 复用现有配对、共享版本、屏幕预热、Freefall 控件表、OpenDive 观察票据与执行前检查。通话期间按现有规则续期。实时任务只在“允许跨应用操作”授权内提前执行。只读、滚动和暂停模式由 Mac 按现有权限决定。共享期间继续跳过个人记忆，普通聊天按需读取 Mac 上下文。

**灰度路由按表中顺序匹配，首个命中项生效。**

| 建会条件 | 网关处理 |
| --- | --- |
| 已有 `call_id` | 校验邀请绑定，冲突或已结束按原接口返回 409。其余沿用已绑定引擎，白名单变化仅影响新通话 |
| 新通话携带 `invitation_id` | 先验证并领取邀请。主动来电和会议回拨统一用 ConvAI，保留事件的 `greeting_message`。邀请无效时拒绝建会 |
| 用户主动拨出，`invitation_id is None`，实验开关开启且命中服务端白名单 | 使用 Pipecat。单次试用选择也受此条件约束 |
| 其余新通话 | 使用 ConvAI |

## 3. 会话与音频协议

提出两条内部通道。控制面复用 TEN 的 HTTP 接口。媒体桥通过一条双向 WebSocket 传输上行 JSON 事件和下行 PCM，连接用短期凭据绑定 `call_id`、引擎会话代次及 RTC 用户。每个 Graph 实例与唯一通话对应，令牌和应用证书保留在受控服务端。

| 生命周期 | 正常路径 | 部分失败处理 |
| --- | --- | --- |
| 创建 | 网关鉴权、预留 call_id、生成独立频道、建立事件接收端、启动 TEN、取得手机凭据，确认机器人已连接 | 相同 call_id 重试复用原绑定。启动请求超时先按频道查询实例，避免创建第二个机器人。失败时关闭已启动部分并释放 Mac 授权 |
| 活跃 | 工作者就绪、机器人已入会、用户音轨已订阅分别记时。建议 15 秒一次 TEN `/ping`，先核实独立实例实际回收时间。当前示例为 60 秒 | 事件流中断时立即冻结新动作，按下表区分连接故障。桌面任务独立保活，见 §5.6 |
| 打断 | 用户续说时优先切断旧 TTS，增加播放代次，清空网关与 TEN 中的旧音频，回传清空确认 | 即使模型请求已取消，迟到 PCM 仍按播放代次丢弃。新语音是否需要中断桌面由任务控制器判断 |
| 挂断 | 先将会话标记为关闭，阻止新输入，关闭桌面授权、取消 Worker 和异步工具、清空缓存、停止 TEN 实例，投递最终历史 | 相同 stop 可重复调用。网关重启时按引擎清理遗留实例，重试历史投递。禁止恢复键鼠操作 |

**断线恢复以 RTC 成员状态为准。** [iPhone 通话状态机](../../Apps/iPhoneApp/Features/Assistant/LiveVoiceSession.swift) 在发起 RTC 入会后等待机器人最多 35 秒。超时或收到当前 `agentUID` 离线回调时调用 `end()`。网关将手机的停止请求、机器人离线和 TEN 退出合并为一次幂等清理。

| 事件 | 恢复边界 |
| --- | --- |
| TEN 与网关 WebSocket 中断，机器人仍在频道 | 保持 RTC 入会，停止旧音频和新动作。重连时核对实例、会话代次、序号缺口、音频时钟、共享版本及未决回执。只在状态连续且授权有效时继续。无法核实时结束通话 |
| iPhone 自身 RTC 重连 | 沿用 SDK 重连流程，暂停派发。重新确认用户音轨、机器人和共享状态后恢复。重连期间收到机器人离线事件则进入终止路径 |
| 机器人离线、TEN 实例退出或入会超时 | 关闭该通话、撤销桌面控制并清空播放队列。拒收迟到的重连或动作回调。用户重拨时创建新 `call_id`，按 §2.2 选路 |

### 3.1 上行事件

示例为**拟议的桥接协议**。TEN 原有字段来自 `aligned_periodic_asr_result`，网关补充会话、顺序和时钟字段。

```json
{
  "v": 1,
  "call_id": "4a8b3e12-f033-4ef1-9bf8-0a40f5a52458",
  "generation": 1,
  "seq": 42,
  "event": "asr.snapshot",
  "turn_id": 7,
  "speech_epoch": 3,
  "window_id": 18,
  "audio_clock": "rtc_user_pcm_ms",
  "speech_epoch_start_ms": 12500,
  "window_start_ms": 0,
  "window_end_ms": 1800,
  "sentence_text": "帮我打开B站我想看",
  "asr_final": false,
  "trigger": "periodic",
  "alignment_valid": true
}
```

- `seq` 是同一会话代次的事件顺序，`window_id` 是语音段内的识别窗口编号。按 `(call_id, generation, turn_id, speech_epoch)` 分桶。零散增量字段 `text` 只做诊断，`sentence_text` 替换该段的累计快照，禁止重复拼接。多个声学段可属于同一个语义轮次。
- 同一窗口允许从 partial 晋升为 final。按事件 ID 去重，在段内按窗口顺序处理。忽略晚到的旧 partial。已封口段收到冲突 final，冻结相关待提交动作、记录冲突，按真实回执决定是否需要澄清。EOS 先到时等待对应 final，final 先到时等待语义结束，续说撤回候选结束。初始等待上限建议 1.5 秒，超时转入缺失信息处理。
- `speech.start`、`speech.end_candidate`、`speech.resumed`、`speech.end_confirmed`、`asr.snapshot`、`playout.flushed`、`session.closed` 分别携带事件来源和对应语音段。重连先同步会话快照和缺口。队列过载仅合并可替换的 partial，保留 final、取消、撤销和动作回执。

### 3.2 下行语音

复用 [现有火山适配](../../Services/LiveVoice/callback.py) 的 16 kHz PCM 配置。每段回复分配 `response_id` 和单调递增的 `playback_epoch`。先发送 `playout.start` 声明编码、采样率和声道，再发送带代次、序号和样本数的二进制音频包。初版采用单声道 PCM16LE，每 20ms 320 个样本、640 字节。若 RTC 发布要求不同，则只在播放桥做一次格式转换。按采样时钟限速，与 HTTP 分块到达速度解耦。

播放桥按序回报首包发布、最后发布位置和清空结果。发布成功与手机实际播放分别计时。加入短音、长句、连续打断、丢包及旧回复迟到的回放。用原始 PCM 样本数和接收端播放时长复核倍速问题。回复取消后只将已确认说出的片段作为对话历史，未能确认的尾段标记中断。

### 3.3 从音频时间到聊天历史

- 建会时记录 Unix 毫秒与单调时钟的对应关系。以首个有效 RTC 音频样本的采样时刻建立 `audio_origin_unix_ms`，保留建会到首帧的实际间隔。上下行映射到同一通话时间轴，计算间隔用单调时钟。停顿、丢帧和重连保留时间缺口。
- 上例的 `speech_epoch_start_ms` 为段起点相对音频原点的偏移，`window_start_ms / window_end_ms` 为段内偏移。示例窗口对应通话音频的 12500–14300ms。按最终语音段的有效样本边界归档，排除预卷和重叠识别窗口。助手按播放回执中实际播出的样本区间归档，打断时截去未播尾段。
- 投递 `/history` 前，将两端边界统一换算为正整数 Unix 毫秒。用户起点为 `audio_origin_unix_ms + speech_epoch_start_ms + 段内有效起点`。验证起止顺序、通话范围和时钟连续性。缺少锚点时保留待核实片段，避免把段内偏移直接提交给 Mac。
- [Mac 归档入口](../../Services/LiveVoice/mac_bridge.py) 用 `speech_start_ms / 1000` 作为创建时间，并用通话、角色和起点去重。[消息存储](../../Apps/MacApp/Runtime/conversation_store.py) 会跳过同键消息。按稳定片段 ID 去重后再按时间排序，同一角色同毫秒的不同片段按原顺序合并后封口。首次写入 `history_outbox` 即固定起止时间和正文，重试复用相同载荷。

## 4. Pipecat 原生复用边界

| 上游组件 | 本项目用法 |
| --- | --- |
| [PipelineWorker](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/src/pipecat/pipeline/worker.py)、[FrameProcessor](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/src/pipecat/processors/frame_processor.py#L140) | 由官方 SDK 承担管线、生命周期、系统帧优先级和取消传播。控制面调用只透过会话入口 |
| [InterimTranscriptionFrame 与 TranscriptionFrame](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/src/pipecat/frames/frames.py#L654) | partial 进入增量判断分支。语义收束后将确认正文一次性写入 LLMContext。TEN 元数据随结果保留至本轮结束 |
| [ExternalUserTurnStrategies](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/src/pipecat/turns/user_turn_strategies.py#L193)、UserTurnController | 由适配器发出外部轮次提议，统一交给控制器确认。关闭重复端点检测。验证结束事件与最终正文的先后次序，杜绝重复播报 |
| [EagerUserTurnStrategies](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/src/pipecat/turns/user_turn_strategies.py#L355)、[SpeculationGate](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/src/pipecat/turns/speculation_gate.py#L44) | 仅在有可靠的候选结束和撤回事件后启用。一个会话选择一套轮次策略。预测回复暂存，确认后释放。普通 partial 不构成预测结束 |
| [LLMService.register_function](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/src/pipecat/services/llm_service.py#L1446) | 注册异步桌面工具，已接纳的可继续动作采用 `cancel_on_interruption=False`。工具回调使用原生结果协议，汇入同一任务控制器。明确取消、关闭会话和共享撤销仍须传播至执行器 |
| [Freefall VoicePipeline](https://github.com/walidboulanouar/freefall/blob/67d375713405aab12cea4bc5eadab121d822af71/src/freefall/audio/voice.py#L75) | 移植“是否面向助手、子请求是否完整”的判断与取消测试。TEN 提供转录，中文改用稳定文本范围，同一语音轮允许多个不同子目标。复用源码时沿用仓库已收录的 MIT 声明 |

**提前执行的关键接口**位于转录聚合前。Pipecat 在未确认的预测推理中会撤销工具调用。MoMo 通过自己的 `FrameProcessor` 处理稳定子句，提交已获准的低风险动作。正常轮次中的工具调用复用相同入口。两条入口共享版本、去重和回执，保留官方预测保护逻辑。[上游实现](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/src/pipecat/services/llm_service.py#L2214) · [上游回归用例](https://github.com/pipecat-ai/pipecat/blob/v1.19.0/tests/test_eager_user_turn_strategies.py#L287)

### 4.1 让口头回复反映已发生的动作

首版使用外部轮次策略。partial、桌面回执和取消先更新任务控制器。收到同轮 `speech.end_confirmed` 与 final 后，控制器一次性向本轮 `LLMContext` 提供最终正文和任务快照。快照包含任务版本、已核实事实、待核实动作、已取消步骤和阻塞原因。工具执行后的新事实沿用原生工具结果回传，避免每个 partial 都触发回复推理。

例如“打开 B 站……算了，明天天气怎么样”，若此时仅已切到 Safari，快照记录“Safari 已到前台、站点未核实、后续操作已取消”。取消立即生效。即使站点稍后加载成功，也只更新事实，搜索仍然取消。

后续启用 Eager 时，为预测回复记录所依据的转录、计划版本和回执序号。在向官方策略确认轮次、释放预测语音前核对三者。正文修订、取消或相关事实变化时先撤回旧预测，再用最新快照生成回复。无法保证这个顺序时，该轮走确认后生成。每轮只播报一次有效回复。

## 5. MoMo 增量决策与任务生命周期

### 5.1 从转录到动作

1. 收到有效 partial 后先处理停止、撤销和明确否定。紧急停止沿用 [voice_decision.emergency_stop](../../Services/LiveVoice/voice_decision.py)，直接中止桌面和回复。引用他人的话、假设和询问方法进入聊天判定。
2. 保存原文与规范化文本的范围映射。比较连续快照的稳定前缀。建议从“连续两次一致且跨越 200ms”起测，有命名实体、同音词或可延长目标时等待更多证据。例如“微信”可能扩展成“微信读书”。标点、语气词和相同窗口重放不触发新推理。
3. 复用 H800 Qwen 的结构化输出能力。增量请求只含当前累计文本、稳定范围、已完成和正在运行的动作、工具权限与必要的前台应用信息。初始合并间隔 200–300ms，每通话最多一个在途判断和一个最新待判快照。结果过期时只接受仍受最新文本支持的部分。显式停止优先于合并和推理。
4. Decider 返回有顺序的语义变更，包含事件、动作类型、目标参数、原文范围和依赖。程序复查原话、权限及白名单。模型概率是调参依据，不能授予执行权限。未知动作、参数缺失、模型返回格式错误都保持等待。首版不依赖新增判断模型。
5. 单一任务控制器串行应用变更。模型推理和画面准备可并行，Mac 同时只允许一个键鼠执行者。用户新开口时先停语音，运行中的可逆操作可以继续。涉及外部提交的待执行步骤先冻结，等本轮意图明确后再核验。

| 事件 | 处理 | 例子 |
| --- | --- | --- |
| `WAIT` | 等待更多词，保留已接纳的前置步骤 | “帮我打开……” |
| `START` | 创建目标并启动第一个获准动作 | “打开 B 站” |
| `APPEND` | 添加依赖或约束。正在打开的页面继续加载 | “再按播放量排序” |
| `STEER` | 取消受影响的候选和未执行步骤，更新完整目标并取新图 | “改搜 AMD” |
| `CANCEL` | 立即停止目标，失效所有未下发步骤，释放按键，等待已在途回执 | “停，先别做了” |

### 5.2 版本、去重与恢复

| 标识 | 归属和更新规则 |
| --- | --- |
| `call_id + generation` | 网关标记通话及连接代次。上一代事件不能进入新会话 |
| `speech_epoch + turn_id + window_id` | TEN 与事件桥标记发言、语音段与文本修订。文字更新只推进识别版本 |
| `task_id + plan_revision` | MoMo 维护任务及计划版本。追加步骤保留在途动作的身份。改口仅失效依赖已改变的动作 |
| `step_id + operation_id` | 同一逻辑步骤只分配一次执行 ID，重发、final 和普通工具回调沿用，显式再次执行才分配新 ID。独立新步骤使用新操作 ID。运行中 steer 复用已有 Mac 任务 ID |
| `share_revision + observationID + frame` | Mac 维护共享版本和最新画面凭据。计划更新无权续期授权。控件编号只在该帧有效 |
| `response_id + playback_epoch` | 回复与播放链路独立去重、撤回，阻止旧语音继续播放 |

每个任务保存 `目标、版本、依赖、已完成事实、在途步骤、待执行步骤、待核实结果`。一个语音轮次可以新增多个步骤，一个任务可以跨轮次。动作状态为「候选 → 可执行 → 已下发 → 已核实」。执行前拒绝时重新观察。下发后结果未知时，只读回执和最新状态，禁止重新提交。已完成的导航无需重做。搜索已提交后用户改口，形成新的替换搜索步骤。

当前 [BrowseTurns.enter / claim](../../Services/LiveVoice/desktop_loop.py) 会暂停或接替已有执行。每个 partial 直接调用该入口会反复打断任务。先在会话内部合并语义变更，只有发出实际新目标或替换目标时才进入既有执行逻辑。保留 [OpenDive LiveSessionState](../../Vendor/OpenDive/Sources/DiveKit/Agent/LiveSessionState.swift) 和 [Mac steer](../../Apps/MacApp/Desktop/VoiceComputer.swift) 的取消与旧帧拒绝检查。若 `pendingOutcome` 为真，先查原操作回执再改目标，不绕过 Mac 的保护。

**B 站首轮可能在后半句到达前已经结束。** 保留父任务和已核实的事实。只有 §5.5 的页面就绪条件成立时，搜索步骤才可执行。原任务仍执行时，新增筛选保留在队列里。只有当前步骤本身变更才调用 steer。final 到达后对照执行记录，只补充差异。

### 5.3 可直接回放的改口样例

设定 `turn_id=7`、`speech_epoch=3`、共享版本为 S，初始页面是空白浏览器。时间均为合成输入，采用同一个伪时钟。低风险动作已经过策略检查，首版仅提前发出导航。

| 相对时间 | 输入 | 状态转换与断言 |
| --- | --- | --- |
| 0ms | SOS | 创建语音轮次，桌面空闲 |
| 600ms | 窗口 1，“帮我打开” | WAIT，零操作 |
| 900ms | 窗口 2，“帮我打开 B 站” | 标记候选，保留首次出现时间 |
| 1150ms | 窗口 3，“帮我打开 B 站，我想看” | 稳定前缀足够，START。目标 T、版本 1、步骤 A，只发一次打开请求 |
| 1800ms | 窗口 4，“……搜英伟达” | APPEND，版本 2，候选搜索 B 依赖 A。允许模型开始准备 |
| 2050ms | A 收到 `finished` 且 `verified=true`，新画面确认目标首页 | 记录 B 站已打开。此时版本为 2，A 仍然有效 |
| 2100ms | 窗口 6，“……改成搜 AMD” | 版本 3，丢弃未下发的 B，替换为 C。若 B 正在运行且无未决写入，调用 steer。存在未决操作时先核实回执 |
| 2200ms | 窗口 5 迟到，随后重放窗口 6。旧模型返回 B | 窗口 5 和 B 均失效，窗口 6 只应用一次。A 无需重做 |
| 2800ms | 窗口 7，“……改成搜 AMD，按播放量排序” | APPEND，版本 4，步骤 D 依赖 C |
| 3050ms | 收到语义 EOS | 保持待收束，等 final |
| 3100ms | 窗口 7 晋升为 final | 确认 C 与 D，按顺序派发，核验后播报一次。全程实际动作应为 A、C、D |

首版需验证另外两种调度顺序。其一，final 先到、语义 EOS 后到，预期结果相同。其二，在 2100ms 改为“停”，随后到达的旧模型结果和同轮 final 均不得复活任务。若操作已经落地，保留真实结果并单独报告。

建议 Decider 只返回候选差异。下例中 `evidence` 取自原文，网关负责校验其位置和稳定性。任务 ID、步骤 ID、操作权限、可执行时机以及屏幕凭据全部由宿主分配。

```json
{
  "decision": "APPEND",
  "based_on_window": 7,
  "base_plan_revision": 3,
  "changes": [
    {
      "action": "sort_results",
      "parameters": {"order": "play_count_desc"},
      "evidence": "按播放量排序",
      "after": "search"
    }
  ]
}
```

控制器执行一次原子状态变更后再把 I/O 交给异步工具。动作回执按步骤 ID 和派发版本匹配，当前版本变大时仍可接收未失效步骤的回执。若被替换的动作迟到，只更新“实际发生过什么”，不得据此启动旧的下游步骤。不能在持锁状态下等待 Qwen、Mac、RTC 或 TTS。

### 5.4 提前执行规则

| 动作 | 最早时机 | 失效或改口 |
| --- | --- | --- |
| 预截图、识别控件 | 已有有效授权，沿用现有预热与本地感知 | 失效帧丢弃 |
| 打开应用、站点 | 首版白名单只含明确的 B 站首页，目标稳定、无否定，Mac 复核当前权限 | 已打开则复用，用户改口后停止后续步骤 |
| 聚焦搜索框 | 页面已就绪，目标唯一且当前窗口匹配 | 版本变化后重新定位 |
| 输入搜索词 | 第二阶段，仅限确认的搜索控件和稳定词，核实是否存在原内容 | 替换本任务已经输入的词，保护用户已有内容 |
| 提交搜索、筛选 | 首版等最终条件确认。第二阶段单独评估站内可逆查询的提前量及误操作 | 先读回结果，再决定是否需要重新查询 |
| 消息、邮件、删除、支付、购买、表单提交、棋局落子 | 等待语义结束、最终文本、明确授权、目标与参数核实。沿用现有业务检查 | 不确定即停止并核实，禁止从 partial 执行或因超时重放 |

应用启动也可能带来网络访问和窗口切换，首版逐项放开。模型输出的任意命令行不能直接通过提前执行入口。提前动作通过固定动作类型、结构化参数和受限站点映射生成。普通聊天、旁白、引用和询问方法都应保持零操作。

### 5.5 站点导航和结果核验

“打开 B 站”是一个逻辑步骤。先读取当前前台应用和页面。已在目标页时复用。若前台是微信或桌面，先用 `open` 启动受支持的浏览器，等待切换并重新观察。确认前台、焦点及共享授权后，再由 [OpenDive Executor](../../Vendor/OpenDive/Sources/DiveKit/Agent/Executor.swift) 执行白名单映射的 `url https://www.bilibili.com`。分别记录浏览器激活、网址派发和页面就绪，按步骤 ID 去重。

[OpenDive 的完成核验](../../Vendor/OpenDive/Sources/DiveKit/Agent/Agent.swift) 要求重新截图。[网关核验器](../../Services/LiveVoice/computer_agent.py) 当前会把 `loading` 和 `blocked` 都转成 `done` 文案，且仅在 `verified` 显式为假时把 `finished` 降为 `unverified`。PR D 在核验器解析模型结果时保留结构化状态，与同一步骤的 Mac 回执一起交给控制器。禁止依据中文回答反推状态。

| 证据 | 步骤处理 |
| --- | --- |
| Mac 返回 `finished`，同一步骤 `verified=true`，新画面可确认目标站点与页面内容 | 标记已核实。聚焦前再次确认搜索框可见、唯一且窗口仍匹配 |
| `loading` | 保留已派发事实，在父任务剩余时间内限频读取新画面。若 Mac 执行已结束，改用只读观察进行补充核验。就绪后解除依赖，超时报告未核实 |
| `blocked`，或出现登录、验证码、网络错误 | 停止依赖操作，说明障碍。遇到需要用户处理的页面时交还控制 |
| 缺失核验、证据不足、回执丢失或仅见地址栏 | 保留待核实状态。先查询原目标回执，再核对新画面。禁止重复提交网址或提前点击搜索框 |

PR E 依次验证搜索结果、时间范围和排序。优先用当前帧的 Freefall 控件定位。动态浮层缺少控件时，依据新截图定位可见选项，必要时滚动并重新取图。每次操作后检查选中态或结果变化。无法确认“最近一个月”时，只报告实际完成的筛选条件。

### 5.6 执行保活与父任务预算

| 信号 | 谁负责 | 有效范围 |
| --- | --- | --- |
| `share_heartbeat` | iPhone 在获准电脑操作期间约每 5 秒续期 | [共享租约](../../Apps/MacApp/Desktop/VoiceWindow.swift)，仅更新共享到期时间 |
| `/desktop/computer` | 网关向当前 Mac 目标发送执行请求或只读 `poll` | [执行看门狗](../../Apps/MacApp/Desktop/VoiceComputer.swift) 每 250ms 检查授权和 `lastContact`，失联超过 15 秒停止 |
| TEN `/ping` | 网关维护语音实例 | TEN 实例存活，与桌面权限和执行超时分别计时 |

网关用独立调度器监测在途 Mac 目标。模型推理、等待补句或语义判断期间，距上次有效联系约 5 秒时补发一次 `poll`，携带当前通话、目标和共享版本。1.4 秒是 Mac 单次长轮询的最长等待时间。每个目标最多一个在途轮询，普通执行与保活共用同一回执处理入口。按目标、版本和帧去重，丢弃过期决策。允许取消抢先执行。目标结束、授权失效或父任务到期时立即停发并回收轮询。仅有待补句的父任务时，保留状态即可。

- **时间**。以首次派发为起点，网关为每个 `task_id` 固定一个单调时钟截止点，预算 90 秒。后续 `run()`、模型调用、等待和重试共享剩余时间。到期停止派发、取消在途任务并记录未决结果。追加条件、改口、重连和拆分 `start` 均沿用原截止点。
- **进展**。Mac 的 [StepBudget](../../Vendor/OpenDive/Sources/DiveKit/Agent/Agent.swift) 统计连续无进展的工具批次。直接操作模式下，成功操作带来可验证的前台切换或目标区域变化才重置计数。沿用连续 60 批无进展停止的规则。优先在同一执行内追加或纠正。跨 `start` 时网关传入已完成事实与剩余预算，Mac 通过扩展的桥接回执回传实际计数，按父任务继承。旧 Mac 缺少计数能力时，网关按已派发的工具批次保守计数。屏幕凭据、按键状态和操作确认按新执行重新校验。

### 5.7 连续步骤的画面复用

[VoiceComputer](../../Apps/MacApp/Desktop/VoiceComputer.swift) 在 `start` 时取走匹配的预观察帧并结束预观察。共享期间 `VoicePerception` 仍持续采样。每次采样后等待 200ms，预观察帧限龄 250ms，普通帧限龄 80ms，完成核验始终取新图。

第二步先检查显示器、前台进程、画面尺寸、最近动作时刻和帧龄。旧预观察 UUID 只对对应画面有效。若父任务仍活跃、执行器已空闲且下一步目标已明确，可重新调用 `prepareObservation`。缓存失效时重新截图。PR E 先按 §7.2 采集数据，再评估普通帧限龄，保留操作后新鲜度检查和独立完成核验。

## 6. 仓库施工拆分

下表中 `realtime/` 与 `ten/` 是建议在 `Services/LiveVoice/` 下新增的目录。既有入口以基线代码为准。

| 顺序 | 交付内容和主要改动 | 通过条件 |
| --- | --- | --- |
| PR A · 协议与回放 | 在 [sessions.py](../../Services/LiveVoice/sessions.py) 拆出建会、心跳、停止和历史收集的引擎接口。实现 `realtime/events.py` 与模拟 RTC、Mac、模型适配器 | 路由、时间换算、核验回执、跨步骤预算通过 §8 离线验收。旧通话可读，默认 ConvAI |
| PR B · 语音收发 | `ten/` 独立 Graph、边界转发、播放队列和事件桥。实现 `realtime/ten.py` 和 `realtime/pipeline.py`，接入官方 Worker、外部起止策略及火山流式 TTS | iPhone 双向通话、MMEOS、打断和播放时长通过。分别验证 §3 三类断线、入会超时、实例回收与上下行时钟 |
| PR C · 增量旁路 | `realtime/intent.py` 复用 [voice_decision.py](../../Services/LiveVoice/voice_decision.py) 与 Freefall 判断逻辑。实现版本、去重、动作策略和 §4.1 回复快照 | 记录真实中文候选时间线，桌面执行次数为零。用模拟回执验证改口和旧预测撤回 |
| PR D · 首个动作 | `realtime/tasks.py` 管理任务、保活和截止点。将 [callback.py](../../Services/LiveVoice/callback.py) 的桌面分派提为唯一入口，接入 [computer_agent.py](../../Services/LiveVoice/computer_agent.py) 和 [mac_bridge.py](../../Services/LiveVoice/mac_bridge.py) | 从浏览器和其他应用起步均按 §5.5 核验，final 和重复回调只触发一次导航。慢推理、接管、撤销及失联按 §5.6 停止或续行 |
| PR E · 连续任务 | 实现跨 `start` 预算继承、APPEND、STEER 和异步回执。复用 [Freefall](../../Services/LiveVoice/freefall.py) 控件、Qwen 图片 UUID 和双帧校验 | 完成搜索和筛选，遇到拦截如实反馈。改口后旧查询不重发。提交画面复用数据并回归联系人、草稿、剪贴板和棋局 |
| PR F · 小范围试用 | 按 §2.2 灰度路由启用试用入口。复用 [LiveVoiceAccess](../../Apps/iPhoneApp/Features/Assistant/LiveVoiceCredentials.swift) 和 [LiveVoiceSession](../../Apps/iPhoneApp/Features/Assistant/LiveVoiceSession.swift) | 老设备可用，历史无重复，切回基线演练通过。白名单设备接听主动来电、会议回拨均走 ConvAI 并播放一次对应开场白 |

建议第一个可体验版本为 PR A–D。先实现“说完前打开一次 B 站，完整转录后接续原任务”，再扩大站点和操作种类。PR B 与 PR C 可在 PR A 的事件样例稳定后分别验证。

### 6.1 现有依赖和生命周期

- 复用 [会话存储](../../Services/LiveVoice/sessions.py) 的单用户并发限制、邀请、授权凭据和 `history_outbox`。为实验引擎从确认转录和可核实的播报片段生成既有 `/history` 载荷，按角色、原文、起止时间和稳定顺序提交。ConvAI 的 `discover/collect/leave` 仅处理自己的通话。升级和回滚均支持缺少引擎字段的老记录。
- 同一通话只允许一个语音回复者和一个桌面任务控制器。桌面状态以 Mac 为准，Qwen 提议不能覆盖回执。Mac 未连接时语音可明确反馈操作不可用。普通聊天、历史写回、现有会议交办和主动来电分别回归。
- iPhone 本地 VAD 只触发预观察。各项保活与预算遵循 §5.6。通话挂断、授权撤销和重新共享分别清理任务引用、旧图、临时正文及未发出的动作。

## 7. 验收、指标与回滚

### 7.1 可重复验证

| 测试 | 输入与注入 | 断言 |
| --- | --- | --- |
| 逐步补全 | “帮我打开”→“帮我打开 B 站”→“搜索纪录片”→“按播放量排序” | 首段零动作，第二段一次导航，后续追加，最终播报一次 |
| 乱序和改口 | 窗口序号 1、2、4、3、4、5、6。4 改为 AMD，3 为旧英伟达，6 为最终文本 | 旧结果失效，重复版本幂等，已经完成的打开操作保持一次 |
| 容易误开 | “微信……读书”、引述“他说打开 B 站”、否定、同音姓名、只询问操作方法 | 候选可记录，未确认的目标不得执行。姓名冲突只澄清 |
| 边界交错 | 句中长停顿、语义 EOS 早到、final 早到、同一窗口晋升、MMEOS 超时、EOS 后继续说 | 每轮只确认一次，暂存回复能撤回，最终消息无重复 |
| 外部动作 | “给他发消息……算了”、草稿变化、剪贴板修改、模拟提交成功但回执丢失 | 提前提交次数为零。未知结果只查询，不再发送 |
| 中断与权限 | 说“停”、用户点击接管、撤销、跨两分钟共享、挂断后迟到工具结果 | 停止优先，不复活旧授权。已停止的任务不能由新 partial 重启 |
| 故障恢复 | 断开 TEN、H800、Mac 隧道或 TTS，模拟网关重启 | 报告准确状态，清空旧音频，释放操作权，下一通能回到基线 |
| 入会与重连 | 分别断开内部 WebSocket、手机 RTC、机器人 RTC，再模拟机器人 35 秒未入会 | 内部断线保持频道，手机重连须重新验证。离线或入会超时仅清理一次，旧实例无法恢复操作 |
| 灰度选路 | 同一白名单设备主动拨出、接听会议邀请、重试建会、换邀请重放、灰度关闭 | 仅合格的新拨出通话走实验引擎。邀请保留开场白，重试沿用绑定，冲突返回 409 |
| 历史归档 | 两个不同语音段均从 0 到 1800ms，跨重连，助手中途停播。同一历史投递两次 | Mac 读回两段不同的 Unix 起点，顺序正确且各一条。助手尾段按播放证据截断，同键重投无重复 |
| 取消后转聊天 | “打开 B 站……算了，明天天气怎么样”，分别在浏览器激活前后取消，再注入迟到的成功回执 | 快照准确反映已发生的动作。旧预测零播放，搜索零派发，天气回复一次 |
| 完成核验 | 从桌面和浏览器起步，注入 `finished` 缺核验、`loading` 后就绪、`blocked` 和重复 final | 新导航至多一次，待核实时零点击，目标就绪后才允许搜索。受阻时停止并说明原因 |
| 保活隔离 | 用伪时钟模拟控制器等待补句 20 秒且 Mac 目标仍在途，再仅保留手机心跳并中断网关联系 | 前者由独立轮询维持，无重复决策。后者超过 15 秒由看门狗停止。已结束目标零轮询 |
| 父任务预算 | 第 85 秒开始下一步。另测 59 批无进展后跨 `start` 再执行 1 批，分别注入真实进展和无变化 | 新步骤最多剩 5 秒。无进展满 60 批即停止。有进展仅重置批次计数，截止点不变 |
| 连续页面操作 | 切换前台、改变分辨率、过期 UUID、延迟浮层、缺少筛选项、登录拦截 | 丢弃失效帧并重新定位。只报告可核实的筛选结果，记录截图来源和耗时 |

将合成用例纳入语音测试目录。复用已有会话、桌面、联系人和验证测试。按当前项目约定执行以下检查，并在真实 iPhone、RTC、Mac、H800 上复测。

```sh
uv run --no-project --python 3.13 --with-requirements Services/LiveVoice/requirements-replay.txt python -B -m unittest discover -s Services/LiveVoice -p 'test_*.py'
uv run --no-project python -B Tests/Support/run-agent-runtime-tests.py
uv run --no-project python -B Tests/Support/check-architecture-invariants.py
swift test --package-path Vendor/OpenDive
uv run --no-project python -B Tests/Support/momo-doctor.py
```

[PR A 的离线回放与验证记录](../implementation/pipecat-offline-replay.md) 包含合成输入、结果和测试依赖。部署前需要独立跑官方的预测工具调用、打断、轮次控制测试，并验收自定义适配器的事件顺序。

### 7.2 测量与发布门槛

用同一段录音在同一网络条件分别测 ConvAI 基线、Pipecat 仅最终文本、Pipecat 提前执行三组。建议首批包含至少 30 条长指令、30 条短指令、30 条改口或否定以及 10 条外部写入模拟。真实手机另做自由口述验证。以下指标为首批试验建议值，尚待测量。

| 指标 | 计算与门槛 |
| --- | --- |
| 首次动作相对语音结束时间 | `Mac 实际派发首个匹配动作 - 用户末个语音样本时间`。长指令首个目标至少提前 1.5 秒稳定，目标中位数小于 0，至少 80% 在用户说完前启动 |
| 首次可见效果 | 按起始前台是否为浏览器分组，分别报告激活浏览器、实际派发网址和首次确认页面的时间。B 站提前导航以网址派发计，单独标注已经在目标页的样本 |
| 连续步骤取图 | 分首步和后续步骤报告预观察 UUID 复用率、符合流采样条件的请求中缓存命中率、失效原因、同步截图及 JPEG 编码 P50/P95。单列强制核验取图。以真机记录评估时延和命中率 |
| 用户体验 | 报告 P50、P95、全部任务完成率、错误动作率、纠正成功率、首音延迟、打断至手机停播时间。短指令首动作 P95 目标为基线加 200ms 以内，完整任务成功率至少达到基线 |
| 强制停止条件 | 出现越权操作、重复外部提交、撤销后旧动作执行、跨通话读取正文或误报已发送时，立即停用提前执行并复盘 |

按 `call_id / turn_id / task_id / step_id` 关联音频采样、ASR 快照、候选、策略裁决、Mac 派发、结果回读及播报。单机耗时使用单调时钟。跨机通过同一音频时间轴与往返校时估算偏移，报告误差。时钟误差覆盖零点的样本标作不确定。分母包含失败和未产生动作的合格长指令，另列缺失原因。新增遥测只记录随机标识、类别、计数、时长和状态，录音留存沿用用户选择。

灰度依次开启 `shadow`、`navigation`、`incremental`。关掉提前执行时，先冻结候选、确认在途操作，再让后续轮次退回 final 处理。整条实验链路异常时，停止该通话的发布和操作、核实 TEN 实例退出，下一通回到 ConvAI。禁止在不确定旧实例是否仍在发布时向同一频道启动另一机器人。

## 8. 首个 PR 的完成定义

提交脱敏的 TEN 事件样例、标准化接口、只读回放器和引擎选择契约。PR A 使用伪时钟与模拟回执，默认生产引擎为 ConvAI。验收产物包括以下三组可重复结果。

1. 逐事件时间线覆盖 §5.3 的重复、乱序、改口、EOS 与 final 交错、关闭后迟到回调，以及 §5.5 的四种核验结果。每一行可核对候选、派发次数、依赖是否解除和剩余预算。
2. 路由用例覆盖 §2.2 全表，回放建会和停止重试。模拟断线时区分可恢复连接与终止事件。用伪时钟验证 §5.6 的 15 秒失联、90 秒总预算和连续无进展计数。
3. 归档用例固定 `audio_origin_unix_ms=1800000000000`。§3.1 示例窗口换算为 `1800000012500–1800000014300`。用临时库验证多段同偏移、同毫秒片段和重复投递，读回消息数量、内容与时间。后续实施结果按版本和实际证据记入 [实施目录](../implementation/)。
