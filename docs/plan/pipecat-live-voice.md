# MoMo Agent｜Pipecat 实时语音与通话内桌面任务施工方案

2026-12-18 · 施工提案 · 基线 `048f8611`（0.8.45）· Pipecat `v1.19.0`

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

1. 网关统一保留现有 HTTPS 接口。用服务端白名单为测试设备选择 `pipecat`，普通会话走 `convai`。第一次成功建会即锁定引擎、RTC 项目、频道和两个 UID。在现有 `calls` 记录兼容增加引擎与实例标识，旧记录默认 `convai`。只持久化建会清理和现有历史投递所需的信息。
2. 189 上将官方 `pipecat-ai==1.19.0` 作为网关运行时依赖。现有服务是同步 `ThreadingHTTPServer`，建议进程内启动一个长期 asyncio 事件循环，线程通过线程安全入口投递事件，每个 `call_id` 一个 `PipelineWorker`。模型、Mac HTTP 和火山请求用异步客户端或受限线程池，与取消和心跳分开。先在隔离环境验证 Linux x86_64、Python 3.14 的依赖，已有本地验证使用 Python 3.13。若有冲突，采用独立虚拟环境和本机 IPC，保留同一套事件协议。
3. iPhone 继续使用 `session/start`、`session/observation`、`session/stop` 和现有 RTC SDK。返回 `appID/channel/uid/agentUID/token/expiresAt/windowProof`。实验通话中只有 TEN 机器人发布回复。两个 RTC 项目的 App ID 不同，同名频道不能跨项目互听。先验证所选项目实际凭据、发音轨权限和 iPhone 的订阅白名单。旧的匿名入会配置要单独校验 SDK 所需的 token 形式。
4. Mac 复用现有配对、共享版本、屏幕预热、Freefall 控件表、OpenDive 观察票据与执行前检查。通话期间按现有规则续期。实时任务只在“允许跨应用操作”授权内提前执行。只读、滚动和暂停模式由 Mac 按现有权限决定。共享期间继续跳过个人记忆，普通聊天按需读取 Mac 上下文。

## 3. 会话与音频协议

提出两条内部通道。控制面复用 TEN 的 HTTP 接口。媒体桥通过一条双向 WebSocket 传输上行 JSON 事件和下行 PCM，连接用短期凭据绑定 `call_id`、引擎会话代次及 RTC 用户。每个 Graph 实例与唯一通话对应，令牌和应用证书保留在受控服务端。

| 生命周期 | 正常路径 | 部分失败处理 |
| --- | --- | --- |
| 创建 | 网关鉴权、预留 call_id、生成独立频道、建立事件接收端、启动 TEN、取得手机凭据，确认机器人已连接 | 相同 call_id 重试复用原绑定。启动请求超时先按频道查询实例，避免创建第二个机器人。失败时关闭已启动部分并释放 Mac 授权 |
| 活跃 | 工作者就绪、机器人已入会、用户音轨已订阅分别记时。建议 15 秒一次 `/ping`，先核实独立实例实际回收时间。当前示例为 60 秒 | 连续丢失事件时冻结新动作，重连后校验代次、最后序号、当前共享和未决回执。状态无法核实时结束实验通话，允许下一通使用基线 |
| 打断 | 用户续说时优先切断旧 TTS，增加播放代次，清空网关与 TEN 中的旧音频，回传清空确认 | 即使模型请求已取消，迟到 PCM 仍按播放代次丢弃。新语音是否需要中断桌面由任务控制器判断 |
| 挂断 | 先将会话标记为关闭，阻止新输入，关闭桌面授权、取消 Worker 和异步工具、清空缓存、停止 TEN 实例，投递最终历史 | 相同 stop 可重复调用。网关重启时按引擎清理遗留实例，重试历史投递。禁止恢复键鼠操作 |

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

**B 站首轮可能在后半句到达前已经结束。** 此时保留父任务和“已打开 B 站”的事实，把搜索作为新步骤派发。原任务仍执行时，新增筛选保留在队列里。只有当前步骤本身变更才调用 steer。final 到达后对照执行记录，只补充差异。

### 5.3 可直接回放的改口样例

设定 `turn_id=7`、`speech_epoch=3`、共享版本为 S，初始页面是空白浏览器。时间均为合成输入，采用同一个伪时钟。低风险动作已经过策略检查，首版仅提前发出导航。

| 相对时间 | 输入 | 状态转换与断言 |
| --- | --- | --- |
| 0ms | SOS | 创建语音轮次，桌面空闲 |
| 600ms | 窗口 1，“帮我打开” | WAIT，零操作 |
| 900ms | 窗口 2，“帮我打开 B 站” | 标记候选，保留首次出现时间 |
| 1150ms | 窗口 3，“帮我打开 B 站，我想看” | 稳定前缀足够，START。目标 T、版本 1、步骤 A，只发一次打开请求 |
| 1800ms | 窗口 4，“……搜英伟达” | APPEND，版本 2，候选搜索 B 依赖 A。允许模型开始准备 |
| 2050ms | Mac 确认 A 已完成 | 记录 B 站已打开。此时版本为 2，A 仍然有效 |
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

## 6. 仓库施工拆分

下表中 `realtime/` 与 `ten/` 是建议在 `Services/LiveVoice/` 下新增的目录。既有入口以基线代码为准。

| 顺序 | 交付内容和主要改动 | 通过条件 |
| --- | --- | --- |
| PR A · 合同与回放 | 在 [sessions.py](../../Services/LiveVoice/sessions.py) 拆出建会、心跳、停止和历史收集的引擎接口。实现 `realtime/events.py`、协议样例及模拟 RTC、Mac、模型适配器 | 旧配置仍默认 ConvAI。旧通话记录可读。重复建会与停止、旧回调、乱序、模拟重连全部通过 |
| PR B · 语音收发 | `ten/` 独立 Graph、边界转发、播放队列和事件桥。实现 `realtime/ten.py` 和 `realtime/pipeline.py`，接入官方 Worker、外部起止策略及火山流式 TTS | 测试项目 iPhone 可以双向讲话，MMEOS 确有响应，连续说话和打断可用。逐项验证音速、首音、静音、重连、挂断、实例回收 |
| PR C · 增量旁路 | `realtime/intent.py` 复用 [voice_decision.py](../../Services/LiveVoice/voice_decision.py) 与 Freefall 判断逻辑。实现版本、去重、动作策略和只记录模式 | 真实中文语音产生可比较的候选时间线。此阶段桌面执行次数为零 |
| PR D · 首个动作 | `realtime/tasks.py` 维护会话内状态。将 [callback.py](../../Services/LiveVoice/callback.py) 中桌面分派提为唯一入口，接入 [computer_agent.py](../../Services/LiveVoice/computer_agent.py) 和 [mac_bridge.py](../../Services/LiveVoice/mac_bridge.py) | B 站提前打开，收到 final 和重复工具调用仍只打开一次。暂停、撤销、挂断和人工接管可以阻断后续动作 |
| PR E · 连续任务 | 处理 APPEND、STEER、异步结果和一次性语音播报。复用 [Freefall](../../Services/LiveVoice/freefall.py) 控件、Qwen 图片 UUID 和双帧校验 | 同一句完成导航、搜索和筛选。改口后旧查询不会再次提交。联系人、草稿、剪贴板、棋局回读全部通过回归 |
| PR F · 小范围试用 | 增加按设备或下一通电话选择引擎的入口。iPhone 继续复用 [LiveVoiceAccess](../../Apps/iPhoneApp/Features/Assistant/LiveVoiceCredentials.swift) 和 [LiveVoiceSession](../../Apps/iPhoneApp/Features/Assistant/LiveVoiceSession.swift)。按通话引擎分派历史写回与主动来电 | 老设备可用，历史无重复，切回基线演练通过。灰度期间主动来电默认走已验收的 ConvAI |

建议第一个可体验版本为 PR A–D。先实现“说完前打开一次 B 站，完整转录后接续原任务”，再扩大站点和操作种类。PR B 与 PR C 可在 PR A 的事件样例稳定后分别验证。

### 6.1 现有依赖和生命周期

- 复用 [会话存储](../../Services/LiveVoice/sessions.py) 的单用户并发限制、邀请、授权凭据和 `history_outbox`。为实验引擎从确认转录和可核实的播报片段生成既有 `/history` 载荷，按角色、原文、起止时间和稳定顺序提交。ConvAI 的 `discover/collect/leave` 仅处理自己的通话。升级和回滚均支持缺少引擎字段的老记录。
- 同一通话只允许一个语音回复者和一个桌面任务控制器。桌面状态以 Mac 为准，Qwen 提议不能覆盖回执。Mac 未连接时语音可明确反馈操作不可用。普通聊天、历史写回、现有会议交办和主动来电分别回归。
- iPhone 本地 VAD 只触发预观察。现有共享心跳、失联 15 秒停止、网关单任务 90 秒、跨应用直接操作连续 60 步无进展停止继续生效。APPEND、重试或 ASR 修订均不能无限重置任务预算。通话挂断、授权撤销和重新共享分别清理任务引用、旧图、临时正文及未发出的动作。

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

将合成用例纳入语音测试目录。复用已有会话、桌面、联系人和验证测试。按当前项目约定执行以下检查，并在真实 iPhone、RTC、Mac、H800 上复测。

```sh
uv run --no-project --with-requirements Services/LiveVoice/requirements.txt python -B -m unittest discover -s Services/LiveVoice -p 'test_*.py'
uv run --no-project python -B Tests/Support/run-agent-runtime-tests.py
uv run --no-project python -B Tests/Support/check-architecture-invariants.py
swift test --package-path Vendor/OpenDive
uv run --no-project python -B Tests/Support/momo-doctor.py
```

第一条命令在 PR A 纳入 Pipecat 测试依赖后同步更新。部署前需要独立跑官方的预测工具调用、打断、轮次控制测试，并验收自定义适配器的事件顺序。

### 7.2 测量与发布门槛

用同一段录音在同一网络条件分别测 ConvAI 基线、Pipecat 仅最终文本、Pipecat 提前执行三组。建议首批包含至少 30 条长指令、30 条短指令、30 条改口或否定以及 10 条外部写入模拟。真实手机另做自由口述验证。以下指标为首批试验建议值，尚待测量。

| 指标 | 计算与门槛 |
| --- | --- |
| 首次动作相对语音结束时间 | `Mac 实际派发首个匹配动作 - 用户末个语音样本时间`。长指令首个目标至少提前 1.5 秒稳定，目标中位数小于 0，至少 80% 在用户说完前启动 |
| 首次可见效果 | 单独记录首个正确页面出现时间。预热、收到意图、发出 HTTP 请求和 TTS 应答分别统计，避免混作桌面动作 |
| 用户体验 | 报告 P50、P95、全部任务完成率、错误动作率、纠正成功率、首音延迟、打断至手机停播时间。短指令首动作 P95 目标为基线加 200ms 以内，完整任务成功率至少达到基线 |
| 强制停止条件 | 出现越权操作、重复外部提交、撤销后旧动作执行、跨通话读取正文或误报已发送时，立即停用提前执行并复盘 |

按 `call_id / turn_id / task_id / step_id` 关联音频采样、ASR 快照、候选、策略裁决、Mac 派发、结果回读及播报。单机耗时使用单调时钟。跨机通过同一音频时间轴与往返校时估算偏移，报告误差。时钟误差覆盖零点的样本标作不确定。分母包含失败和未产生动作的合格长指令，另列缺失原因。新增遥测只记录随机标识、类别、计数、时长和状态，录音留存沿用用户选择。

灰度依次开启 `shadow`、`navigation`、`incremental`。关掉提前执行时，先冻结候选、确认在途操作，再让后续轮次退回 final 处理。整条实验链路异常时，停止该通话的发布和操作、核实 TEN 实例退出，下一通回到 ConvAI。禁止在不确定旧实例是否仍在发布时向同一频道启动另一机器人。

## 8. 首个 PR 的完成定义

提交脱敏的 TEN 事件样例、标准化接口、只读回放器和引擎选择契约。用伪时钟验证重复、乱序、改口、EOS 与 final 交错、关闭后迟到回调。输出一张可逐事件核对的时间线，标明何时允许“打开 B 站”、何时保留或撤销目标。PR A 验收只依赖离线输入，生产开关默认使用 ConvAI。后续实施结果按版本和实际证据记入 [实施目录](../implementation/)。
