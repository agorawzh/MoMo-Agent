# MoMo Agent · Dive 语音边界与内容处理

2026-12-20，基线 5e7b4890。延续 [Pipecat 调度](dive-pipecat-runtime.md)。普通通话仍走 ConvAI，直接操作 Mac 需要单独开启 Dive。

## 语音、内容和操作

- 原始音频时间与归档文本继续沿用 TEN 和 AudioClock。ASR Final 可能先于语义 EOS，也可能晚到。未同时满足两个条件时，给 JEV 和 Qwen 的语义副本暂时忽略末尾的中文句号。保留内部标点、文件扩展名、小数点和完整引号中的标点。单独标点不创建任务或添加正文。归档原文不变。
- 传递 turn、speech_epoch、window、asr_final、semantic_eos。EOS 只界定一段发言。未完成的请求按授权版本保留，模型同时看原片段和组合候选，后句可以补充、修改或独立发起新任务。
- 统一使用 Pipecat 的 Qwen 服务，提交结构化输出约束并在本地再次校验。目标关系和内容来源分别表达。生成内容、引用具体值、等待用户补充、补充原文、修订和确认走同一理解入口。模型等待或请求澄清不会触发桌面输入。格式错误仅在允许的决策阶段有限重试，不重发不确定的桌面动作。
- 不再用“输入”“写下”等尾词开启全局口述。草稿只存本次通话的来源片段、位置、版本和目标。只有已确认的语音才能添加原文。“逐字记录下一句”只保护下一条内容，不执行其中的命令。连续逐字引文有歧义时先保留，用户可以说“暂停记录”再切换任务。普通记录中切换应用会冻结旧草稿，明确恢复后才可继续。替换时最多保留上一份冻结草稿，撤权或挂断后清除执行资格和临时内容。
- 已引用的完整单句可以直接进入受保护的单次写入。连续记录以“确认写入”“就写到这里”等明确指令提交。写入前检查当前应用、编辑对象、选区及目标，写入后回读。保留原有单行和大小上限。正文没有通过身份或内容校验时不会自动写入其他位置。
- 语音未说完时可以发起当前已经完整的独立低风险步骤。打开应用、定位、输入已明确文字等沿用现有凭据。提前使用 Cmd+T 需要 Mac 确认前台是支持的浏览器。普通键盘快捷键不因此解锁。发送、支付、删除等仍受终稿和既有授权限制。
- 同一语音版本链上的提前动作记录跨修订保留。终稿只更新未完成的目标。明确的派发前拒绝允许重新观察，派发后改口且回执不明则停止，不自动重放。

## 可复现测试

从仓库根目录运行。离线场景使用真实 Pipecat Worker、模拟模型与 Mac。无需手机或网络模型。

```sh
uv run --no-project --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B -m unittest discover -s Services/LiveVoice
swift test --package-path Vendor/OpenDive
```

重点回归在 [test_speech_semantics.py](../../Services/LiveVoice/test_speech_semantics.py)、[test_dive_scenarios.py](../../Services/LiveVoice/test_dive_scenarios.py) 和 [test_stream_actions.py](../../Services/LiveVoice/test_stream_actions.py)。覆盖故障后跨句补全、连续改口、引文内命令、生成与原文区分、草稿冻结、授权切换、终稿防重、同一发言追加操作和缺回执时停止。

模型联调使用现有回环 Qwen 服务 127.0.0.1:17864。下列第一条仅模拟桌面；第二条额外启动独立签名 Mac 测试包和临时 Chrome 资料目录。第二条会短暂占用前台，使用测试构建产物，不能传已安装的应用。先确认当前没有其他桌面操作。

```sh
uv run --no-project --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/run-dive-speech-smoke.py
uv run --no-project --with playwright==1.61.0 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/run-dive-speech-smoke.py --app "$DERIVED_DATA/Build/Products/Release/MoMo Agent.app"
```

实机路径使用合成 TEN 事件、真实 Pipecat 与 Qwen，固定视觉操作为单次 Cmd+T，独立检查 Chrome 标签页数。只在浏览器已经创建新标签后才注入终稿与 EOS。两次观察到 722 ms 和 649 ms，计时从注入首个有效转录到出现新标签页，不包含声音识别耗时，也没有验证自然停顿前的命中率。此路径不向模型发送桌面截图。模型输出和页面状态仍会影响复测结果。

## 通话核对

`asr_window` 记录运行时收到的窗口、尾句号布尔值和边界。终稿提前到达时同一个窗口可再次按已提交状态出现，按 turn、speech_epoch、window 去重。`speech_eos` 标记网关收到结束信号的时间。`dive_stream_step` 是派发尝试，`dive_stream_receipt` 是可识别的 Mac 回执，可按 goal 和语音轮次与 EOS 对比。回执缺失不能推断动作已执行。完成状态仍看 `call_task` 和桌面实际结果。JEV 始终为旁路。
