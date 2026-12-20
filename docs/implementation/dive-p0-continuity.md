# MoMo Agent · Dive 连续操作与填写核验

## 2026-12-21 续接与字段重构

基线为 `06a0f80a`。以下变更更新了前一版的同句赋值和重复计数规则。只更新 LiveVoice 网关，不更改 Mac、手机协议或线上开关。

- [CallTasks](../../Services/LiveVoice/realtime/tasks.py) 继续关联语音版本、授权和在途回执。没有运行中的工具时，语义上的继续不再必然继承旧工具。上一步预检确认未派发后的完整导航，或明确切换到独立目标的请求，按本轮原话从新观察开始，不携带旧组合计划或剪贴板。已核实的连续操作仍共享原期限。结果未知仍禁止重放，普通原文编辑还核对本次授权内的值摘要。
- [Dive](../../Services/LiveVoice/realtime/dive.py) 允许字段名来自同一次授权下尚未补全的请求。值必须来自本轮原话，标签和值要有各自的证据。补全沿用已有的 30 秒窗口。字段和值不完整时不写入。聊天发送与单字段赋值分开，收件人与生成意图冲突时只对当前语句核对标签和值。
- [电脑操作](../../Services/LiveVoice/computer_agent.py) 将具名字段和口述草稿分开，只共享内容核验。依据步骤回执确认输入。预检明确未发且可重试时，用 Mac 返回的新画面重绑一次。首次中心点命中失败后，在新控件内部换点，仍由 Mac 验证实际命中和焦点。选区不明、已有不同内容、结果未知均不自动覆盖。
- 连续无进展由 OpenDive 的 StepBudget 判断。网关取消重复的 60 批计数，保留 Pipecat 工具时限与跨轮动作关联。流式快捷键实际许可由 Mac 的 StreamAction 决定。明确次数须有原话证据，支持阿拉伯数字以及一至十的中文数字。B 站试验检查留在试验模块，棋盘和聊天控件快捷操作归入 desktop_targets。

本地通过真实 Pipecat Worker 与模拟 Mac 验证续接、换授权、预检拒绝、未知写入、重复指令、字段补全。网关隔离进程使用自部署 Qwen 回放主题、项目名称、部门三组操作，模拟控件及回读均各记录一次写入。未连接实际邮箱或进行真实发送。

## 2026-12-20 历史记录

2026-12-20，基线 `83208928`。合并代码和覆盖安装分开验收。测试使用本地签名 Release 包、隔离浏览器、模拟桌面回执和自部署推理服务。未写入真实邮件或发送消息。

## JEV 网关直连（2026-12-20 晚）

网关 `127.0.0.1:18043` 通过独立 SSH 转发访问 H800 `127.0.0.1:8043`。网关 `MOMO_JEV_URL` 保持为 `http://127.0.0.1:18043/v1/decide`。由 systemd 单元 `momo-jev-tunnel.service` 管理开机启动、保活和退出重启。原有网关密钥保留来源限制、命令限制与 Qwen 目标，仅新增 JEV 回环目标。Qwen 仍用原进程。Mac 不再中转 JEV，TEN 语音和桌面桥各自的连接要求不变。

切换前用生产 `IntentShadow.decide` 交替请求两条链路，6 条合成文本各重复 4 次，24 对分类一致。旧路径 P50/P95 为 217.0/444.4 毫秒，直连为 173.2/175.0 毫秒。统计包含传输和模型处理，不能当作语音到首个动作的耗时或分类准确率。JEV 仍仅运行文字旁路。

无活动通话时验证了转发进程退出后的自动重启。停用 Mac 中转后，正式入口再测 6 次全部收到有效分类，Qwen 推理也正常。复查时在网关检查 `systemctl is-active momo-jev-tunnel.service`、回环监听和 `/health`，再执行下方合成分类。

回退时先确认没有活动通话，停止并禁用直连单元，确认端口释放，再恢复 Mac 私有语音桥目录 `disabled-jev-relay` 中的两个 launchd 作业。旧路径验收后仅撤回新增的 JEV 授权。两条路径不能同时占用同一网关端口。

### 初次恢复记录（已由直连替代）

独立的 JEV 转发由当前 Mac 登录用户的两个 launchd 作业管理。来源仅绑定私有目录下的 Unix socket，网关只监听回环。Mac 需要在线。转发使用 SSH 的退出失败检测和保活，网关侧用有时限的只读心跳释放无响应会话。Mac 每 7 秒发送一次固定心跳，网关等待 30 秒。实测暂停心跳后原监听消失，恢复后 launchd 重建连接。从网关实际执行 `IntentShadow.decide`，合成“打开浏览器”得到 START。分类仍为旁路，不能单独授权桌面操作。

复查时先确认两端进程和对应监听，再从网关的 LiveVoice 发布目录用服务运行环境做一条合成分类。仅 TCP 可达无法证明模型能响应。不要输出令牌或实际通话内容。

```sh
uv run --no-project --offline --python "$VOICE_PYTHON" python -B -c '
import asyncio, os, aiohttp
from realtime.intent import IntentShadow, Snapshot
async def check():
    async with aiohttp.ClientSession() as http:
        intent = IntentShadow(http, os.environ["MOMO_JEV_URL"], None)
        intent.streaming = True
        print(await intent.decide(Snapshot(1,1,1,"打开浏览器","",0,True,True)))
asyncio.run(check())'
```

## 任务与输入

- Pipecat 保留同一任务的执行权和截止时间。正在进行的导航收到后续导航时，明确的继续请求和缺少独立切换目标的 START 会保留前置目标。显式独立应用或原话中给出的切换目标可另起任务。改口仍可替换旧目标。沿用 [在途回执结算](dive-receipt-recovery.md)，未知结果不得释放重复操作保护。
- 单字段赋值必须来自本轮原话，字段和值分别核对。只在生成意图与具名字段冲突时，在原推理时限内单独抽取原文。真正的生成请求不能把需求描述直接当作正文。字段的最终快照会重新核对授权和前一次编辑状态。新字段可在前一任务中断后从新观察开始，无需重放旧写入。
- 使用 Freefall 最新表按标题、标签、占位文字精确匹配。前置聚焦后重新绑定当前帧并核对 Mac 返回的焦点身份。写入前看当前字段内容，已有相同值时只复核，遇到其他非空值、重名、选区、敏感控件、授权变化或无法确认的画面则停止。只对尚未写入且表不完整或明确绑定预检拒绝的情况再观察一次。截断表中可见的唯一候选还需画面核对，不能由此证明表外没有同名字段。
- 原生 AX 插入在当前进程内核对焦点和 UTF-16 值。响应丢失时只重读，最长额外等待 180 ms，绝不补发输入。原生编辑前缺少字符数但能取得文本时使用实际长度。网页沿用受控键盘，指定字段写入后还需要 OpenDive 的新画面验证。日志不保存字段值。
- 目前不能恢复语音中没有被正确识别的目的地。若应用未暴露可匹配的字段名、字段被遮挡、同名或界面语言和口述名称不匹配，可能拒绝填写。隔离测试不代表已通过真实 Outlook 验收。

## 模型返回格式

Dive 视觉规划与预热共享 `computer` 的 JSON Schema 和固定提示。解析后的单条命令继续经过同一套授权、控件绑定及副作用检查。格式失败只在执行前回退一次，原生核验逻辑保留。配置 `MOMO_DIVE_COMMAND_SCHEMA=0` 可恢复原工具调用格式。ConvAI 不启用该选项。

在网关空闲时成对运行以下命令。测试使用 4 类合成双帧任务，每类 3 对，覆盖目标移动、数字变化、完成和仍在等待。仅统计规划请求耗时，含原有重试，不含预热、语音和 Mac 执行。

```sh
uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/benchmark-dive-visual.py --transitions --live --rounds 3 --timeout 5
uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/benchmark-dive-visual.py --transitions --live --rounds 3 --timeout 5 --command-schema
```

| 双帧前缀 | 工具格式 P50 / 正确数 | 结构化格式 P50 / 正确数 |
| --- | --- | --- |
| 开启 | 484 ms / 12/12 | 334 ms / 12/12 |
| 关闭 | 621 ms / 9/12 | 397 ms / 12/12 |

样本量小，格式分组先后执行，不能外推真实通话提速。签名测试包的隔离 Chrome 表单以 DOM 作为独立读回依据，起始焦点在另一个输入框。只允许定位目标和写入固定测试字符串，不允许提交。真实 Qwen 意图抽取和桌面动作分开测试。
