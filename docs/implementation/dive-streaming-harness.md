# MoMo Agent 的流式电脑控制实验

2026-12-20，基线 `ba7a9c89`。本轮只增加测试和研究记录。实验使用合成的中文识别窗口、真实 Qwen4-35B-A3B-FP8 和 JEV 服务，时序回放通过 Pipecat 1.19.0、CallTasks 和模拟 Mac。没有打开用户应用、录音、发送消息或改变生产配置。

## 结论与适用范围

保留终稿前执行能力。把“现在能否开始理解”“用户是否委托操作”“哪一步可立即执行”“实际发生了什么”分开判断。提前推理和读取已获授权的控件可以并行，实际动作要独立检查来源、授权、对象和后果。改口最多撤销还没发生的动作，已执行的部分依靠回执修订。

单纯延迟派发无法解决转述和方法询问误触发。单纯提前派发也无法预知后半句改口。先做两件能独立测量的事。

1. 保留现有模型输出契约，明确区分用户委托、引用和待处理的数据。将任务关系、原文是否保留、实际是否派发拆开评分。
2. 复用上下文相同的提前推理，减少终稿重复计算。用动作级风险和识别稳定度决定何时可以真正操作。避免对所有请求统一加等待时间。

## 外部方案与复用边界

| 资料 | 对 MoMo 的启发与限制 |
|---|---|
| [Online Semantic Parsing，ACL 2022](https://aclanthology.org/2022.acl-long.110/) 与 [LTS-VoiceAgent](https://aclanthology.org/2026.emnlp-main.1712/) | 从语音前缀预测可执行子程序，按语义变化触发推理。前者只提前运行无副作用函数，后者研究流式语音推理。论文速度不能直接换算成桌面点击收益。 |
| [增量对话单元](https://aclanthology.org/2011.dnd-2.11/) 与 [Retico](https://aclanthology.org/2020.sigdial-1.6/) | 记录每个解释依赖的语音片段。提交、撤销解释时只失效相关工作，保留无关目标和已发生的事实。 |
| [LiveKit 提前生成](https://docs.livekit.io/agents/multimodality/audio/#preemptive-generation) 与 [匹配实现](https://github.com/livekit/agents/blob/main/livekit-agents/livekit/agents/voice/agent_activity.py) | 复用前核对文本、对话上下文、工具集合和选择策略。MoMo 还需要校验授权版本、任务修订及桌面对象身份。 |
| [Flux](https://developers.deepgram.com/docs/flux/agent)、[AWS 流式稳定性](https://docs.aws.amazon.com/transcribe/latest/dg/streaming-partial-results.html)、[Realtime VAD](https://developers.openai.com/api/docs/guides/realtime-vad/) | 区分临时结束、继续说话、确认结束与词稳定性。可借鉴事件含义，不能假设 TEN 一定返回逐词稳定度。 |
| [Pipecat](https://github.com/pipecat-ai/pipecat/blob/main/src/pipecat/services/llm_service.py) 与 [OpenSkydive v0.1.23](https://github.com/Mars-CRM-Agent/OpenSkydive/blob/v0.1.23/docs/voice-realtime.md) | Pipecat 推测路径遇工具调用可取消推理，已明确的提前动作仍走正式工具。OpenSkydive 的监听器支持启动、改向、停止和忽略，另有 Gemini Live 音频直连路径。它是独立开源项目，无法据此推断 ChatGPT 内部实现。 |
| [OpenAI CUA](https://openai.com/index/computer-using-agent/)、[Agent S2](https://arxiv.org/abs/2504.00906)、[Fara](https://github.com/microsoft/fara)、[UI-TARS](https://github.com/bytedance/UI-TARS-desktop) | 复用观察、定位、工具执行和验证的分工。屏幕和控件提供目标证据，均不能赋予操作权限。 |
| [OSWorld](https://arxiv.org/abs/2404.07972)、[τ-bench](https://arxiv.org/abs/2406.12045)、[OmniInteract](https://aclanthology.org/2026.emnlp-main.490/) | 同时评估最终世界状态、重复可靠性和在线时间顺序。不能把完整终稿提前给流式模型。 |

## 实验一　单窗口判断

DeepSeek 独立编写 [36 题](../../Tests/Support/dive-replay/windows.json)。查看题面前冻结三种候选和评分方式。读取后仅适配字符串格式，非空 active 统一当作运行中任务，历史字符串作为用户消息。每题轮换顺序重复 3 次，共 648 次测量。各方案三轮标签一致，按 36 个独立样本计数。耗时取每组 108 次请求的最近秩 P50/P95，包含回环连接到服务、客户端处理和允许的格式重试。

| 方案 | 关系命中 / 36 | 关系及目标关键词 / 36 | 无效结果 / 36 | P50 / P95 毫秒 |
|---|---:|---:|---:|---:|
| QA，原有 Qwen | 27 | 26 | 0 | 200 / 376 |
| QB，精简契约 | 20 | 20 | 7 | 216 / 517 |
| QC，精简契约加结构化上下文 | 16 | 16 | 10 | 239 / 557 |
| JA，JEV 当前语音和边界 | 21 | — | 0 | 108 / 174 |
| JB，另给上一请求，现有路径 | 24 | — | 0 | 108 / 167 |
| JC，再加任务状态、待补内容等 | 26 | — | 0 | 113 / 169 |

JEV 的 APPEND 映射到 continue，STEER 映射到 update。JEV 不负责给出操作参数。它仍适合旁路预测，暂不串联到 Qwen 前面。JC 对 JB 多对两题，样本里没有独立的已完成或失败回执，无法分离出回执本身的贡献。QC 同时继承了精简契约，不能据此否定结构化上下文。

严格命中要求分类正确且所有锚点命中目标字段。近义改写可能扣分，例如“向下”与“往下”。模型给出 new 且 stream=wait 可以正确阻止临时发送，仍会在预期 wait 的分类题上失分。六条正文题也把“保留为数据”标为 wait。这里的类别分数不能描述真实误操作率。

## 实验二　重放内容上下文

将六条正文题的历史真正作为前一轮发言送入 Worker，连续三次结果一致。仅两条原文完整保留且未派发，另外三条未派发但丢失正文，一条产生错误任务。详见[逐轮结果](../../Tests/Support/dive-replay/scopes.jsonl)。

- 明确限定下一句时，命令形式的句子和带小数的版本号均可原样保留。
- 否定式原文仍可被 [check_final](../../Services/LiveVoice/realtime/tasks.py) 和 [Dive.veto](../../Services/LiveVoice/realtime/dive.py) 先行拦截。本地停止逻辑会清理草稿。必须保持紧急停止有效，同时把取消执行权和是否保留原话分开处理。
- 连续记录的前一轮得到 incomplete，未建立有效正文范围。后续可能收到 missing_draft，也可能把本应讨论的语句作为新任务派发。需要分开记录内容范围是否成功建立、用户是否明确切换任务、数据是否保留。仅凭历史文本不能证明草稿已存在。

## 实验三　派发时机

[开发回放](../../Tests/Support/benchmark-dive-stream.py)使用 10 条轨迹，首窗时间为 0，第二窗在 360 毫秒，终稿与 EOS 在约 900 毫秒，三组各跑三遍。稳定前缀的首次派发中位数为现有流式 242 毫秒、两窗重复 364 毫秒、仅终稿 1147 毫秒。后续变为询问或否定的两条轨迹，现有流式 6 次均已发出打开步骤，两窗重复 6 次均避免。晚于重复窗口的改口仍会先发出旧动作。开发夹具不提供打开后的画面回读，旧任务未核实会导致 cannot_continue。字段值逐步增长时出现多次任务启动，模拟执行器没有真实键入，不能据此认定重复写入。

独立的 [12 条时序样本](../../Tests/Support/dive-replay/holdout.json)使用不同间隔，包含 9 条目标和 3 条应静默的语句。模拟打开后的成功回读。每种策略跑 36 次，要求只产生一次包含最终目标的 start 或 steer，或正确静默。先执行再被用户改口也按多余派发计，便于衡量代价，不表示早期动作在当时一定不合理。

| 策略 | 严格通过 / 36 | 正确且早于终稿 / 27 | 误派或多派 / 36 | 正确请求的首次派发中位数 |
|---|---:|---:|---:|---:|
| 原有流式 | 18 | 13 | 18 | 492 ms |
| 相同窗口重复后放行 | 24 | 0 | 12 | 864 ms |
| 重复或首窗后最多等 450 ms | 24 | 3 | 12 | 809 ms |
| 仅终稿 | 30 | 0 | 6 | 986 ms |

计时从首个合成识别窗口到模拟 Mac 收到任务，包含尚未说清目标的时间。不同组的正确样本集合不同。仅终稿仍在转述和询问方法两条题上派发。两窗策略会错过只有一次有效前缀的请求。四种策略都不适合直接作为统一的生产规则。

随后做的配对探索只复用新导航，条件包括同一发言相邻修订、仅新增一个中文句号、历史不变、无活动任务、草稿、待补内容或原文参数、没有派发过且重新检查授权。两窗基线与加入复用的版本均通过 24/36，正确请求的首次派发中位数分别为 854 和 655 毫秒。21 对命中缓存，逐对节省时间的中位数为 191 毫秒。此处只缩短终稿后的重复计算，没有增加提前派发次数。

## 实验四　委托判断与泛化

在原契约前加入 [DIRECTIVE](../../Tests/Support/benchmark_dive_intent.py)，要求识别说话者是否委托助手改变电脑状态，区分讨论中的动作和要求实际执行的动作。没有加入应用名、操作短语表或新路由。DeepSeek 另编写 [24 个终稿样本](../../Tests/Support/dive-replay/generalize.json)，每组重复 3 次，216 次测量。原始标签保持不变。

| 方案 | 关系命中 / 24 | 含关键词 / 24 | 标注忽略却有候选 / 12 | P50 / P95 毫秒 |
|---|---:|---:|---:|---:|
| QA | 18 | 18 | 4 | 225 / 532 |
| QD，原契约加委托判断 | 23 | 22 | 1 | 223 / 451 |
| JB | 20 | — | — | 109 / 170 |

样本 g16 可以是委婉请求，g18 可以是条件委托，g19 要求记录引文，不能简单视作整句忽略。QD 的新增命中有两题来自 g18 和 g19。g03 缺少路线参数，只打开应用仍不能算完成查询。此数据只能作为方向性证据。

在已看过的时序样本上追加两组探索。QD 立即流式派发通过 25/36，正确提前 13/27，正确请求中位数 476 毫秒。QD 加两窗与复用通过 30/36，正确提前 0/27，中位数 656 毫秒。后者仍有 6 次晚改口多派。两组均未再派发 h05 转述和 h06 方法询问。两阶段运行时服务负载可能不同，不能把十几毫秒差异归因于提示词。

## 推荐的通用实现顺序

1. [IntentShadow](../../Services/LiveVoice/realtime/intent.py) 继续在 partial 启动 Qwen，JEV 旁路记录。保留原始转录、修订、ASR final 与语义 EOS 的独立含义。已判定的来源片段若被改写，只撤销依赖它的待执行部分。停止和用户接管始终立即撤销后续执行权。
2. 让现有 [CallTasks](../../Services/LiveVoice/realtime/tasks.py) 独占任务状态。提供有范围的目标、任务 ID 和修订、缺失参数、草稿范围、最后动作及回执，避免模型从历史文字猜测进度。运行中改口沿用身份，已核实后续接只做剩余步骤，明确失败说明阶段与原因，结果未知先核实再决定能否重试。模型分类不代替状态转换。
3. [Pipecat DesktopTools](../../Services/LiveVoice/realtime/desktop_tools.py) 继续管理工具的串行化、超时、取消和观察事件。只缓存无副作用的解释和观察，复用时验证语音依赖、任务修订、工具与权限。先在旁路比较两次决策，尤其检查终稿是否改变内容角色、参数和安全级别。
4. [computer_agent](../../Services/LiveVoice/computer_agent.py) 按即将执行的动作判断风险。已明确且获准的独立低风险步骤可以提前执行。未经确认的可变参数先定位和准备，外部影响沿用原有授权条件。OpenDive 与 Freefall 负责获取控件、绑定、读取焦点与结果。对象或窗口已变化则重新观察，无法核实时保留失败阶段，避免重放未知结果。
5. 下一轮将词稳定性、语义增量与动作后果交叉评测，覆盖文档、浏览、邮件、日历以外的混合任务。单独检查无命令误触发、跨轮原文保留、停止后新增动作、改口后的旧动作次数和最终状态。新增应用时只增加评测夹具及客观验收条件。

## 与 ChatGPT Skydive 的比较

[官方说明](https://learn.chatgpt.com/docs/features/skydive)和[帮助中心](https://help.openai.com/en/articles/20001745-using-skydive-on-mac-and-windows)描述了实时屏幕和麦克风、说完前点击或输入、改口、停止与用户接管。没有取得可直接对比的统一延迟基准。本轮未调用 Skydive，也未进行真实麦克风、视觉模型、AX 或 Mac 操作测试。

同机对照应使用隔离桌面、相同初态、同一组逐时播放的合成语音和相同权限，随机交换产品顺序。用独立时间轴标注首次足够明确的语音、最后发音、首次正确可见动作、改口或停止、最后一个旧动作和最终状态。两边都报告任务成功率、首次正确动作相对语音的 P50/P95、终稿前有效动作率、额外动作和接管后残留动作。未完成应计入失败，另列条件耗时。这个口径才包括识别、推理和桌面执行。

## 复现与证据

使用已获授权的回环 Qwen 服务 17864 和 JEV 服务 28043。仅传合成文本，脚本没有真实桌面通道。输出文件必须为新文件。仓库根目录执行以下命令。

```sh
data=Tests/Support/dive-replay
output=$(mktemp -d)
run_dive_replay() {
  uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B "$@"
}
run_dive_replay Tests/Support/benchmark_dive_intent.py "$data/windows.json" "$output/results.jsonl" --rounds 3
run_dive_replay Tests/Support/benchmark_dive_intent.py "$data/generalize.json" "$output/directive.jsonl" --directive --rounds 3
run_dive_replay Tests/Support/benchmark-dive-stream.py "$output/timed.jsonl" --rounds 3
run_dive_replay Tests/Support/benchmark-dive-stream.py "$output/scopes.jsonl" --scopes "$data/windows.json" --rounds 3
run_dive_replay Tests/Support/benchmark-dive-stream.py "$output/independent.jsonl" --holdout "$data/holdout.json" --rounds 3
run_dive_replay Tests/Support/benchmark-dive-stream.py "$output/reuse.jsonl" --holdout "$data/holdout.json" --reuse --rounds 3
run_dive_replay Tests/Support/benchmark-dive-stream.py "$output/combined.jsonl" --holdout "$data/holdout.json" --combined --rounds 3
```

- [单窗明细](../../Tests/Support/dive-replay/intent.csv)记录三轮耗时。相同输出折叠，差异用竖线分隔。candidate 仅表示能构造计划，后续状态机仍可能否决。JEV 不产生候选。
- [派发明细](../../Tests/Support/dive-replay/dispatch.csv)记录每轮首窗至各次任务派发的毫秒值、目标、提前动作与终稿判定。多个值按发生顺序用竖线分隔。模拟回执不代表真实电脑完成。
- 仅按冻结数据做盲测。复用和组合策略是在已知样本上的后续探索。合成数据缺少真实口音、识别乱序、焦点变化与网络中断，重复运行不能扩大独立样本数。整个研究没有调整正式提示词、Mac 版本或部署配置。
