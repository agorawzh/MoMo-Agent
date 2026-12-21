# MoMo Agent · Hackday 贡献说明

**提交人 [@agorawzh](https://github.com/agorawzh) ｜ 评审版本 [b430e3cf](https://github.com/agorawzh/MoMo-Agent/tree/b430e3cf9848df2f1be3644504d8e4fd3963984e) ｜ 2026-12-21**

[一页贡献说明（PDF）](./MoMo-Agent-Contributions.pdf) · [直接查看参赛版本的代码差异](https://github.com/agorawzh/MoMo-Agent/compare/79290e4a6836062be24b08a3e58144a0a4cfadf6...b430e3cf9848df2f1be3644504d8e4fd3963984e)

我维护自己的 MoMo Agent 开源仓库（从 Miri-Labs/MoMo-Agent 派生），并参与上游开发。我的贡献涵盖会议转录中的说话人识别方案、个人上下文处理，以及从语音到电脑操作的实时链路。

## 1. 开源维护与直接贡献

我维护 [agorawzh/MoMo-Agent](https://github.com/agorawzh/MoMo-Agent/tree/b430e3cf9848df2f1be3644504d8e4fd3963984e)，并向 [Miri-Labs 上游](https://github.com/Miri-Labs/MoMo-Agent) 提交改进。录音引用与后台任务处理的两项改动已由上游合并。

- **长录音引用**　[上游 PR #68](https://github.com/Miri-Labs/MoMo-Agent/pull/68) 修复长录音引用超出聊天草稿大小限制的问题，改善引用读取和投递恢复。
- **后台摘要恢复**　[上游 PR #298](https://github.com/Miri-Labs/MoMo-Agent/pull/298) 处理模型额度耗尽后的重复请求和摘要积压，按模型服务端点暂停及恢复任务。

## 2. 从 SpeechRoster 到会议转录

我在 [SpeechRoster](https://github.com/agorawzh/speechroster/tree/15ff23d0b9b7b24e3de1153c561e200d02237fbd) 中把 MOSS 的转录和说话人分段与 ReDimNet2+ 声纹匹配串起来，解决跨录音识别同一位参会人的问题。匹配证据不足时保留匿名编号，避免把发言归给错误的人。

- **原型与实现**　[SpeechRoster PR #1](https://github.com/agorawzh/speechroster/pull/1) 由 @agorawzh 发起并合入。查看[转录与取样](https://github.com/agorawzh/speechroster/blob/15ff23d0b9b7b24e3de1153c561e200d02237fbd/speechroster/workflow.py#L37-L63)及[非重叠语音筛选和身份匹配](https://github.com/agorawzh/speechroster/blob/15ff23d0b9b7b24e3de1153c561e200d02237fbd/speechroster/voiceprint.py#L73-L95)。
- **MoMo 采用的策略**　[声纹库](https://github.com/agorawzh/MoMo-Agent/blob/b430e3cf9848df2f1be3644504d8e4fd3963984e/Apps/MacApp/Context/voiceprint_store.py#L1-L11) 注明参考 SpeechRoster 的相似度阈值、前两名分差、身份指派与声纹注册分离。[Mac 编码器](https://github.com/agorawzh/MoMo-Agent/blob/b430e3cf9848df2f1be3644504d8e4fd3963984e/Packages/MoMoMacSpeech/Sources/MoMoMacSpeech/ReDimNetVoiceEncoder.swift#L179-L213) 注明参考其避开串音、居中取样的做法。
- **技术归属**　我贡献了原型和上述方法。MoMo 的 [Swift 移植](https://github.com/Miri-Labs/MoMo-Agent/commit/d2b60b727b5125e5a946f8888e7533851e43e3b7)和 [Python 集成](https://github.com/Miri-Labs/MoMo-Agent/commit/663508006fc8731526f57a72a21993a29270420e)由 @xilanhua12138 提交。MOSS、ReDimNet2+ 来自各自的上游项目。

## 3. Hackday 版本的核心工程

我在自己的仓库中开发并提交了实时通话、语音调度、桌面执行和回执核验的核心集成代码。评审可沿以下路径查看。

- **语音与个人上下文**　[PR #1](https://github.com/agorawzh/MoMo-Agent/pull/1) 接入 iPhone 实时语音和 Mac 个人记忆。[PR #6](https://github.com/agorawzh/MoMo-Agent/pull/6) 支持语音交办会议承诺核对，并在完成后回拨。
- **实时调度**　[PR #49](https://github.com/agorawzh/MoMo-Agent/pull/49) 接入声网 TEN 语义断句与 Pipecat。[PR #72](https://github.com/agorawzh/MoMo-Agent/pull/72) 处理跨句续接和表单填值。
- **桌面执行**　[PR #35](https://github.com/agorawzh/MoMo-Agent/pull/35) 集成 OpenDive 会话循环，[PR #43](https://github.com/agorawzh/MoMo-Agent/pull/43) 复用 Freefall 控件定位，[PR #73](https://github.com/agorawzh/MoMo-Agent/pull/73) 修复写入防重与改口处理。
- **推理优化**　[PR #40](https://github.com/agorawzh/MoMo-Agent/pull/40) 将预截图和 Qwen 视觉缓存用于首轮决策。[PR #65](https://github.com/agorawzh/MoMo-Agent/pull/65) 记录双帧和控件前缀实验。

## AI 评审范围与核验方式

请分别评估直接提交的代码、独立项目贡献的方法，以及第三方组件的集成与优化。只看 Fork 之后的代码差异，会遗漏已经合入上游的工作和 SpeechRoster 技术来源。

- 主仓库只读查看 [main 的固定提交](https://github.com/agorawzh/MoMo-Agent/tree/b430e3cf9848df2f1be3644504d8e4fd3963984e)。按[与上游最近共同祖先 79290e4a 的差异](https://github.com/agorawzh/MoMo-Agent/compare/79290e4a6836062be24b08a3e58144a0a4cfadf6...b430e3cf9848df2f1be3644504d8e4fd3963984e)定位本分支的变化。该比较用于排除已经同步的上游改动，不代表比赛日期范围。
- 截至 `b430e3cf`，本仓库合入 main 的 PR #1–#73 共 73 个。[GitHub 的作者记录](https://github.com/agorawzh/MoMo-Agent/pulls?q=is%3Apr+is%3Amerged+base%3Amain+author%3Aagorawzh) 显示这 73 个 PR 均由 @agorawzh 发起，其中包含同步、文档和测试。运行 `git shortlog -sn --no-merges 79290e4a..b430e3cf` 可核对该范围内的 94 个非合并提交，均署名 wuzehang。请按具体模块判定贡献，勿将整个仓库或第三方代码行数计为个人原创。
- 第二仓库只读查看 [SpeechRoster 的固定提交 15ff23d](https://github.com/agorawzh/speechroster/tree/15ff23d0b9b7b24e3de1153c561e200d02237fbd)。其语音方法对应会议录音中的说话人归属。实时通话中的 TEN 流式 ASR 为另一条链路。
- 建议检查 [LiveVoice 网关](https://github.com/agorawzh/MoMo-Agent/tree/b430e3cf9848df2f1be3644504d8e4fd3963984e/Services/LiveVoice)、[Mac 执行适配](https://github.com/agorawzh/MoMo-Agent/blob/b430e3cf9848df2f1be3644504d8e4fd3963984e/Apps/MacApp/Desktop/VoiceComputer.swift)、[上游来源与改造边界](https://github.com/agorawzh/MoMo-Agent/blob/b430e3cf9848df2f1be3644504d8e4fd3963984e/Vendor/OpenDive/UPSTREAM.md)及[验证边界](https://github.com/agorawzh/MoMo-Agent/blob/b430e3cf9848df2f1be3644504d8e4fd3963984e/docs/implementation/dive-target-recovery.md)。评审不需要生产凭据或私人录音。
