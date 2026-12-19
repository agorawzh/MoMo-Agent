# MoMo Agent · TEN 与 Pipecat 实时语音联调

2026-12-19 · [施工方案 PR B](../plan/pipecat-live-voice.md) · 服务端试用

## 当前通话入口

新拨号和来电由 ConvAI 接入。用户在通话中主动选择 Dive 并确认授权后，切到静默 TEN 操作。见[普通通话与 Dive 模式](convai-dive-switch.md)。以下默认路由和试用标记仅供追溯。

## 旧版主动拨出默认使用 TEN Dive

在单用户网关配置 `MOMO_TEN_DIVE_DEFAULT=1`、`MOMO_PIPECAT_DIVE=1`、`MOMO_TEN_URL`、`MOMO_TEN_KEY` 和 `MOMO_JEV_URL`，在无活动通话时重启网关。此后每次新主动拨出都进入静默 Dive，不依赖一小时试用标记。缺少所需引擎或配置时建会失败，避免意外切回语音聊天。桌面共享和控制仍需用户逐通授权。

已绑定的通话沿用原引擎。邀请来电保留 ConvAI 的问候和邀请上下文。要恢复原默认路由，在无活动通话时撤下默认设置、移除未消费的试用标记并重启网关。下文为原试用记录。

## 试用与切回

iPhone 继续用原有建会、入房与停止接口，按服务端返回的项目、频道和 UID 订阅音轨。单用户网关在配置 `MOMO_TEN_URL` 和 `MOMO_TEN_KEY` 后加载实验引擎。管理员在网关 `STATE_DIRECTORY` 下创建 `pipecat-next` 空文件，只在一小时内下一通主动拨出时生效。删除该文件可撤回试用。接听邀请、重试已绑定通话均保留原路由。新通话恢复 ConvAI。

此版试用语音对话。个人上下文走现有 Mac 的 `/context` 接口，共享时由 Mac 跳过记忆读取。桌面动作仍需后续 PR C、D 验证。遇到语音桥断开时结束当前通话并释放实例，重拨建立新频道。内部事件流断点续接尚待验证。

## 部署关系

- [TEN 控制与媒体桥](../../Services/LiveVoice/ten/server.py) 读取私有 TEN 安装内的 `property-agroa-fd.json`，只选取所需节点，生成独立的 `momo_streaming_asr`。以 TEN 应用根目录运行，提供 `bin/start`、`manifest.json`、`ten_packages/system` 与引用的扩展。把 [momo_bridge](../../Services/LiveVoice/ten/momo_bridge) 放在 `ten_packages/extension` 并在应用 manifest 的 dependencies 中声明版本 0.1.0。应用目录只读，临时 Graph 放在容器 tmpfs。容器 8080 映射到宿主机回环端口 8091，需要宿主机网关映射以访问 ASR、对齐和语义服务。
- 测试基线为 Python 3.10、TEN 应用 0.10.0、RTC 0.23.9-t1、streamid_adapter 0.2.0、aligned_periodic_asr 0.1.0、agora_sos_eos 0.0.1、mmeos_python 0.1.0。镜像 ID 为 `sha256:ac718026842e1579664ac8bcdd24809885208ce23cfb4873e6cf7323576ce08e`。TEN 框架仓库标注 Apache 2.0，运行时复用服务器既有挂载和扩展。镜像本身不含完整私有安装。
- [网关](../../Services/LiveVoice/realtime/ten.py) 使用 Python 3.14 和 [独立依赖](../../Services/LiveVoice/requirements-replay.txt)。本轮复用 MoMo 的 RTC 项目，每通独立频道，机器人使用临时 token。通过 Mac 上两段 SSH 转发访问 `/session`，这条试用链路依赖 Mac 在线和隧道存续。每个受鉴权 WebSocket 独占一个 TEN 进程。服务端只绑定一个工作实例。手机入会超时为 35 秒。
- [语音管线](../../Services/LiveVoice/realtime/pipeline.py) 使用 Pipecat 1.19.0 的 PipelineWorker、ExternalUserTurnStrategies 和原生转录帧。语义结束及最终文本齐备后请求 Qwen，按句调用火山流式合成。PCM16 单声道 16 kHz，每包最多 320 个采样点。打断时取消旧推理和合成，按播放代次丢弃迟到音频。历史只记录已确认发布的完整句子，实际扬声器听感由 iPhone 验收。

## 验证结果

| 项目 | 观测 |
| --- | --- |
| 真实 RTC 双端 | 使用独立测试端发布合成的中文语音。机器人收到 160 样本帧，完成“一加一等于几”转录和回答，对端检测到非静音音频。测试端已移除 |
| 打断 | 故事播放期间追加算术问题。复测得到“6”，对端退出后活动实例归零 |
| 短句重复 | 同一段“三加三”在流式窗口内两次误识别为“三加三加三”。同模型完整音频识别正确。在 5 秒内的疑似重复短句上用原生 ASR 复核，固定样本两次复测均正确。复核超时上限 1 秒 |
| 建会与回收 | 设备使用的 HTTPS 入口一次建会 1.28 秒。重复建会复用频道，模拟手机未入会，第 36 秒观察到自动关闭。重复停止成功 |
| 回归 | LiveVoice 128 项通过。核心运行时 440 项中跳过 7 项，其余通过。架构检查通过 |

复测命令沿用 [PR A](pipecat-offline-replay.md)。语音往返使用真实声网频道和合成测试端。实际 iPhone 的外放语速、主观打断体验和移动网络重连仍需真机反馈。
