# iPhone 实时语音

在聊天输入栏点波形即可进入通话。iPhone 先用本设备的授权向 HTTPS 网关申请新会话，然后发布麦克风，订阅该会话中 MoMo 的声音。窗口用实际 RTC 事件显示连接、等待、倾听、说话和静音。挂断、窗口关闭、系统中断或进入后台时会退房并通知网关结束智能体，异步释放引擎后交还耳机采集。

## 通话和记忆

网关给每次通话分配独立频道和短期 RTC Token。声网负责实时收发、断句和识别。每轮 HTTPS 模型回调通过 Mac 常驻的本地服务检索当前用户的 Markdown 记忆、历史录音和聊天，加入少量最近上下文，交给配置的 Qwen 流式生成。火山 TTS 合成回答并由 RTC 播回。Mac 离线时，建会接口会返回连接失败，用户可在通话窗口重试。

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
