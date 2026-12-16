# iPhone 实时语音

## 共享 Mac 当前窗口（M1 试用）

2026-12-16。在已配对的 iPhone 上进入托管通话，接通后点「共享 Mac 当前窗口」。手机先显示应用名和窗口标题，确认后共享两分钟，可手动停止或挂断。Mac 需要为 MoMo Agent 开启辅助功能。Mac 切走窗口期间读取暂停，同一窗口内新打开的标签页仍在共享范围。适合用 Safari 的正文、系统设置中的静态文字、文本编辑中选中的文字试用。图像、画布、隐藏内容以及没有辅助功能文本的控件可能无法读取。

网关建会时将通话凭据的独立摘要经语音桥登记到 Mac，原凭据经建会响应交给 iPhone。手机在配对通道调用 `POST /desktop/v1/voice-window` 进行预览、授权和撤销。Mac 原生宿主持有窗口引用和授权代次。网关沿用声网模型回调，授权期间由 Qwen 做二分类，命中后由网关直接调用 Mac 语音桥的 `/desktop/observe`。正文不会作为声网 REST 工具结果写入后续轮次。模型收到窗口标题与最多约 1800 字的局部摘录，语音问答按已有规则进入聊天。停止共享后已说出的内容仍会出现在对话历史中。

部署涉及 Mac 应用、手机、Mac 语音桥和语音网关。旧网关缺少 `windowProof` 时隐藏入口。同步网关时一起更新 `callback.py`、`sessions.py`、`review_tool.py`。窗口选择、读取和撤销均通过现有私有通道，公网沿用现有建会和模型回调地址。

2026-12-16 已核对安装包启动、网关到 Mac 的会话登记、未授权拒绝与关闭。macOS 辅助功能开关已开但应用仍报告无权限时，若系统日志显示签名与旧授权不匹配，在辅助功能列表中移除旧条目，再添加当前安装的 MoMo Agent。

用隔离的配对测试客户端连接已安装的 Mac 宿主，验证 AppKit 和 WebKit 测试窗口。保持标题不变并修改正文后，读取结果随之更新。换到同名窗口返回 `window_changed`，切回后恢复，撤销后拒绝读取。将两次 AppKit 摘录交给 Qwen，追问「现在呢」得到了更新后的答案。

WebKit 初次访问可能只返回窗口控件。首读不足 120 字且用时低于 400 毫秒时，Mac 桥等到本次读取开始后 400 毫秒，再核验授权并复读一次。测试窗口的三次短网页读取耗时 422–435 毫秒，均取得预期内容并排除输入框。

2026-12-16，用户在 iPhone 实际通话中确认 MoMo 能正常读取共享的 Mac 窗口。Safari 页面覆盖率和从说完问题到听到回答的端到端延迟仍待按[施工方案](../plan/live-voice-desktop.md)测量。

在聊天输入栏点波形即可进入通话。iPhone 先用本设备的授权向 HTTPS 网关申请新会话，然后发布麦克风，订阅该会话中 MoMo 的声音。窗口用实际 RTC 事件显示连接、等待、倾听、说话和静音。挂断、窗口关闭、系统中断或进入后台时会退房并通知网关结束智能体，异步释放引擎后交还耳机采集。

## 通话和记忆

网关给每次通话分配独立频道和短期 RTC Token。声网负责实时收发、断句和识别。每轮 HTTPS 模型回调通过 Mac 常驻的本地服务检索当前用户的 Markdown 记忆、历史录音和聊天，加入少量最近上下文，交给配置的 Qwen 流式生成。火山 TTS 以音色的默认语速（`speech_rate=0`）合成回答，再由 RTC 播回。Mac 离线时，建会接口会返回连接失败，用户可在通话窗口重试。

网关读取声网实际产生的短期对话历史，按通话 ID 和发言身份写入 Mac 的产品聊天库。带原音依据的文本可从聊天跳回录音；声纹标签和来源版本随原始转录维护。结束通话后 iPhone 刷新聊天。没有播报结束依据的尾部回答等后续历史确认。Mac 暂时掉线时，网关暂存待回写快照，收到确认后清除。重试建会、退会和历史投递均使用稳定身份去重。

## 部署和设备配置

- 网关运行 `Services/LiveVoice/callback.py`，依赖 `agora-agents==2.16.0`。服务绑定 loopback，由受信任的 HTTPS 入口转发 `/v1/session/start`、`/v1/session/stop`、`/v1/chat/completions` 和 `/v1/audio/speech`。生产配置中的域名、端口和密钥由部署者提供。
- 网关环境使用 `AGORA_APP_ID`、`AGORA_APP_CERTIFICATE`、`AGORA_CUSTOMER_ID`、`AGORA_CUSTOMER_SECRET`、`AGORA_USER_UID`、`AGORA_AGENT_UID`、`MOMO_VOICE_PHONE_KEY`、`MOMO_LLM_API_KEY`、`MOMO_LLM_URL`、`MOMO_TTS_URL`、`MOMO_CALLBACK_PORT`、`MOMO_MAC_CONTEXT_PORT`、`MOMO_MAC_CONTEXT_KEY`、`BYTEDANCE_TTS_API_KEY`、`BYTEDANCE_TTS_RESOURCE_ID` 和 `BYTEDANCE_TTS_VOICE_TYPE`。用 `STATE_DIRECTORY` 指定服务私有 SQLite 目录。个人部署支持一个同时进行的通话，空频道在 35 秒后由声网回收。
- Mac 用户登录服务运行 `mac_bridge.py <config.json>`。配置字段为 `runtime`（安装包内的 AgentRuntime）、`data`（用户的 Agent 数据目录）、`identityFile`、`sshTarget`、`remotePort` 和 `macKey`。隧道使用受限 SSH 身份，只开放网关指定的 loopback 反向端口。Mac 重连后继续使用同一资料库。
- iPhone 的托管配置是含 `sessionURL`（HTTPS 地址，以 `/v1/session` 结尾）和 `deviceToken` 的 JSON。首次可用文件选择器导入，或由开发机写入应用私有目录 `Library/Application Support/MoMoAgent/LiveVoice/channel.json`。之后每次点击都会换取相应的 RTC 凭据。旧联调文件的 `appID`、`channel`、`uid`、`agentUID`、`token`、`expiresAt` 格式继续支持已有的固定频道。

## 2026-12-08 验收

- iPhone 17 已覆盖安装并启动 0.8.33，读回的资料库身份与升级前一致，原有 2,938 个录音分片均在。iPhone 17 Pro 模拟器从空输入栏点波形后等到了真实智能体入会，随后完成静音、挂断和返回输入。
- 将随机口令临时写入 Mac 的记忆目录后，独立 RTC 客户端用中文语音询问口令。Qwen 的答复命中了该口令，客户端从远端音轨解码到有声 PCM。重复建会和挂断后，Mac 的同一通话仍只有一条提问和一条回答。测试结束后移除了临时记忆。真机麦克风、扬声器和实际听感需在设备上体验。
- 网关部署后从服务器检查 Mac 就绪接口返回成功，活动会话和待回写记录均为零。5 项会话回归通过，核心运行时套件共 228 项，跳过 7 项，其余通过。架构约束检查通过。
- 随后在同一台 iPhone 17 上用同一句中文复测外放。直接通过 RTC 播放参考录音时听感正常；使用 24 kHz 的正式 ConvAI 通话听起来像倍速，字音难辨。独立 ConvAI 通话将火山输出和声网接收同时设为 16 kHz PCM 后，用户确认语速正常。正式网关沿用此次试听的采样率与原音色。

## 正式聊天的语速与打断

用户在 23:38 的自由对话中仍听到语速过快和抢话。声网记录显示，一次计划播报 5.51 秒的回答在 1.68 秒处被新的人声截断，紧接着的输入只有 250 毫秒。当时已使用 16 kHz PCM，播报中的语音活动检测门限为 160 毫秒。

当时的 VAD 配置在开始收听时要求 320 毫秒人声，保留 800 毫秒前置音频，句尾等待 960 毫秒静音。MoMo 播报时，持续人声达到 800 毫秒可打断。排查期间曾用 `speech_rate=-25` 合成回答。对同一句中文各合成两次，默认语速用时 5.57–5.81 秒，调整后为 7.43–7.74 秒。

通过正式建会接口向麦克风轨道送入同一段中文提问，中间停顿 550 毫秒，再于 Qwen 自由回答时加入约 250 毫秒人声。修改前声网记为三轮；修改后完整提问进入同一轮，回答正常播完 10.61 秒。另一次测试在回答期间持续说话 1.20 秒，声网以 800 毫秒门限触发打断并回答新一轮。此处的接收音频来自独立 RTC 客户端，手机外放听感需在正式聊天中单独确认。

## 2026-12-09 语义轮次

正式网关在建会时将 `turn_detection.config.start_of_speech.mode` 和 `end_of_speech.mode` 都设为 `semantic`。公开文档列出了语义 EOS；本项目对语义 SOS 的依据是在同一声网项目中实际建会成功，并用无效模式复核得到 HTTP 400。[声网建会 API](https://docs.shengwang.cn/api-reference/api-ref/conversational-ai/join)

EOS 配置为最短静音 1440 毫秒、语义判定最长等待 3000 毫秒，并开启 `pause_state_enabled`。用默认的 240 毫秒联调时，中文条件句在停顿处被拆开。调到 1440 毫秒后，RTC 测试客户端从正式入口发出同一段问题，中间停 1.2 秒，Mac 聊天中保存了包含前后两段的一条用户消息。MoMo 回答时继续追问，声网记录了由新语音触发的打断，追问也作为一条完整用户消息保存。

## 通话日志和 WAV

托管通话按通话 UUID 分目录保存。网关的 `gateway.jsonl` 记录已识别的用户提问、声网返回的对话历史快照、每个 TTS 请求的播报文本和首段 PCM 时间。每个合成片段有独立标识，结束事件记录已收到的 PCM 字节数和是否读到火山完成事件。iPhone 的 `iphone.jsonl` 记录加入、退出、SDK 远端音轨状态及原因。两端的 `ts_ms` 使用各自设备的 Unix 毫秒时钟，`rtc_elapsed_ms` 使用 SDK 的入会相对时间。历史快照可重复包含早先发言。

在 iPhone「设置 → 通用 → 实时语音」打开「保留通话诊断音频」，对下一通生效，默认关闭。开启后，网关按请求把实际收到的单声道 16 kHz PCM 写入 `tts-*.wav`。iPhone 通过声网 SDK 的 playback 录制选项保存 `iphone-received.wav`，单声道 48 kHz，从入会持续到挂断，包含通话里的静音。该文件测量 SDK 播放链路，扬声器的物理输出需另行实录。

网关文件位于服务的 `STATE_DIRECTORY/diagnostics/<call-id>`。iPhone 文件位于私有容器的 `Library/Application Support/MoMoAgent/LiveVoice/diagnostics/<call-id>`，排除系统备份。文件保留到手动删除。可用网关目录名取得通话 ID。挂断后在配对的 Mac 运行以下命令，填入当前设备、SSH 主机及通话 ID。导出目录含两端原件以及按时间排序的 `timeline.jsonl`。

```sh
uv run --no-project python -B Services/LiveVoice/collect_diagnostics.py "$CALL_ID" \
  --gateway "$VOICE_HOST" --identity "$VOICE_SSH_KEY" \
  --device "$IPHONE_ID" --bundle-id "$PHONE_BUNDLE_ID" --output "$DIAGNOSTICS_DIR"
```

## 2026-12-09 iOS 接收端跳字

11:10 的真机通话保存了 8 个合成片段和 iPhone 接收 WAV。对同一片段内的有声窗口做归一化互相关匹配，第四段原音两个匹配区间之间有 1.98 秒，手机录音中仅相隔 8 毫秒。第六段的间隔从 2.02 秒缩为 11 毫秒。11:04 的另一通同时采集了 Web 与 iPhone 音轨，用户听感正常，其中 3.79 秒原音在两个接收端均连续匹配。单凭一次正常通话无法排除间歇性故障。

在同一 iOS 模拟器、声网 RTC SDK 4.7.1 和正式网关上，用固定中文播报逐次改变引擎音频场景和频道类型。每次将接收 WAV 与当次实际合成的原音匹配。默认音频场景搭配通信频道两次复现约两秒的跳段，搭配直播频道也复现。启用 `.aiClient` 后，通信频道的 6.02 秒原音在接收端连续匹配 6.02 秒，直播频道的两次验证也得到连续匹配。MoMo 在创建引擎时显式设置 `AgoraRtcEngineConfig.audioScenario = .aiClient`，沿用通信频道。用户在 iPhone 17 覆盖安装后复测，确认播放听感恢复正常。[声网对话式 AI 音频设置](https://docs.shengwang.cn/ai/build/harden-and-optimize/audio-setup)

## 前台事件来电

Mac 可以为一个已经发生的事件发送限时邀请。iPhone 在聊天、转录、今日和记忆页前台时，使用已配置的语音网关连接等待邀请。整屏来电界面显示 MoMo、来电原因、红色拒接键和绿色接听键。接听后在同一个窗口加入独立 RTC 频道，声网用事件的开场白先说话。网关按通话 ID 取用此事件的原因、开场和依据，将它们与 Mac 检索到的上下文一起交给 Qwen。挂断后按原有路径保存聊天。

从已配对 Mac 的仓库运行以下命令可触发「确认会议时间」测试。把 `VOICE_GATEWAY` 设为部署的 HTTPS 基地址（以 `/momo-voice` 结尾）。脚本使用本机 LiveVoiceBridge 配置中的 Mac 凭据，iPhone 使用自己的设备凭据。

```sh
uv run --no-project python -B Services/LiveVoice/send_invitation.py --gateway "$VOICE_GATEWAY"
```

测试邀请默认有效五分钟。接听后可以追问「是谁提议的，在哪个会议室？」。通过 `--event <JSON 文件>` 指定 `reason`（来电原因）、`opening`（接通后播报的第一句）和 `context`（供后续问答使用的依据）。需要安全重试的事件提供固定 UUID 字段 `id`，有效期可通过 `ttl_seconds` 指定。拒接、过期或已被另一通电话领取的邀请无法再次建会。

部署时将 `POST /v1/invitations` 和 `POST /v1/session/incoming` 转发到现有语音网关。前者由 Mac 发布事件，后者供 iPhone 等待或拒接邀请。前台长轮询最长 20 秒，代理读取超时需长于此值。

2026-12-09 实测中，独立 RTC 接收端在发送麦克风输入前听到了开场。口头追问后，Qwen 答出了仅保存在该测试事件中的提议人和会议室。两端通话历史均通过原有 Mac 聊天归档路径核对。iPhone 17 全屏版也完成了接听、MoMo 开场、用户发言和挂断。

## 语音交办会议核对（试用版）

对 MoMo 说「帮我核对最近一段已有转录的会议里我答应了什么，查完给我回电」。听到带录音日期的「接到了」后可以挂断。Mac 保存任务并继续核对；结果和引用写进聊天，来电邀请在 iPhone 前台显示。接听后可以问「是谁说的？」「有哪一项还不确定？」。只问会议内容仍走普通语音问答。「取消刚才的会议核对」可撤销能够唯一定位的待办核对。

首版通过声网同步 REST 工具和 Qwen function calling 交办。网关把同一轮的工具调用绑定到稳定操作 ID，Mac 在私有的 `runtime/voice-meeting-reviews.sqlite` 持久保存后返回 `run_id`。后续模型轮次读取真实工具收据。工作由 Mac 语音桥的专用只读处理函数执行，使用现有转录分组、说话人修订、产品聊天写入以及事件来电接口。该试用版的运行状态在语音核对库中；通用 SuperAgent 任务列表的整合留待后续版本。

「刚才」查交办前四小时，「今天」「昨天」「前天」查对应日历日；明确说「最近一段已有转录」可选最近的已同步录音分组。分组由转录连续性估算，有多个候选时请用「第一段」「第二段」明确选择。已知待转录片段最多等待两分钟，超过窗口或读取上限会标明覆盖范围。没有确认的承诺时，回报实际核对范围。会议间的静音间隔或录音边界可能与真实会议边界不同。

Mac 语音桥目录还需安装 `meeting_review.py` 和 `send_invitation.py`，在其私有配置中将 `voiceGateway` 指向本人的 HTTPS 语音网关基地址。网关同目录安装 `review_tool.py`，将 `POST /v1/tools/review-meeting-commitments` 和 `POST /v1/reviews/analyze` 代理到现有回调服务。前者只接受通话专用工具凭据及已登记的参数，后者用 Mac 桥凭据认证。网关依据 Mac 就绪接口报告的能力注册工具。

2026-12-09，真实 RTC 麦克风输入触发了声网工具 HTTP 调用，取得 Mac 回执并播报。挂断后，Mac 写入结果并生成邀请；接听结果邀请后接收端听到了开场并完成追问。另以隔离的合成会议测试改口情况，H800 Qwen 核对出周五初稿、下周一正式版，Mac 的结果中包含对应原音链接。
