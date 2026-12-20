# Dive 视觉前缀实验（2026-12-20）

## 范围与决策

两项实验在网关独立配置，均默认关闭。保留既有单帧预热。此次不调整 vLLM、视觉完成判断、流式派发、任务语义、授权或执行次数。先验证正确性，再看从语音到动作的收益。

[NaivePilot 的介绍](https://aigemscout.com/products/naivepilot)无法确认其使用 Qwen4。这里借鉴 [open-skydive 的稳定上下文顺序](https://github.com/lancelin111/open-skydive/tree/408c2edda2af1c897cdf46df2769512d479c841c/cloud/skydive_cloud)，复用现有 OpenDive 观察凭据、Freefall 控件表和 vLLM Automatic Prefix Caching。未引入新的执行器或 GPU 缓存服务。

| 配置 | 生效范围 |
| --- | --- |
| `MOMO_DIVE_PAIR_PREFIX=1` | Dive 普通双帧规划。保持前图与先前单图请求的 token 位置一致。接着标明前图仅供比较，后图才是行动依据。保持原有凭据匹配、不同图判断和结果核验。 |
| `MOMO_DIVE_AX_PREFIX=1` 与 `MOMO_DIVE_KV_BLOCK_TOKENS` | Pipecat 直接控制的预观察。仅在服务端真实块大小已知且 Mac 支持只读几何采集时尝试。该实例测得 2112，其他实例需单独确认。 |

清除对应开关并重启网关即可关闭实验。网关部署需要包含 `vision_cache.py`。AX 还需要更新 Mac 桥和原生应用，旧 Mac 会继续单图预热。

## 时序和失效

1. VAD 触发的既有预热保留单图、系统提示词、工具定义及固定等待语。返回一个 token 即丢弃，不进入执行器。用同一系统提示和 JPEG 尺寸的纯图请求校准 token 数。
2. 后续可选 AX 采集在有并发上限的预热线程完成，使用原有共享授权和观察凭据。Mac 校验前台进程、显示器、焦点及授权，只从 Freefall 表提取编号、角色、框、可用状态、焦点和选区等结构。标签、内容、控件句柄、用户目标均不加入预热文本。原有图像预热本身仍包含已授权屏幕的像素。
3. 网关仅将结构文本送回环 `/tokenize`。相对已测纯图请求，到下一个完整缓存块再留 32 token 余量。达不到就保持纯图。该估算只能筛掉无效的小表，无法保证命中或判断模型正确性。实测纯图 3305 token，16、32、64 个控件分别约 376、718、1401 token，只有最后一组符合条件。
4. 正式请求随时可以取走画面，无需等 AX 或预热完成。只有授权、图片摘要、预观察、系统提示和新表的几何与焦点均匹配才使用 AX 前缀。名称从正式表补充，点击或输入只绑定正式表。过期、撤权、焦点变化、表重排或超时无法发布过时引用。图像引用被驱逐时使用原图，实验格式解析失败时用原始顺序和普通表进行已有的一次重试。两种重试均发生在向 Mac 派发动作之前。

## 实测

自部署 Qwen4-35B-A3B-FP8，vLLM `0.35.0rc1.dev505+g26cabc89c`，APC 已打开。下表采用第二轮实现，每组 12 对，正式请求总耗时与首 token 时间均为中位数，单位毫秒。AX 对照组强制前置以测量无收益情况。结果按第一次请求严格计分，未把线上格式重试计作成功。

| 对照 | 正式请求 | 首 token | 命中 token | 正确数 |
| --- | --- | --- | --- | --- |
| 单帧冷请求 → 既有预热 | 433.96 → 320.57 | 206.32 → 94.00 | 0 → 2112 | 12 → 12 |
| 双帧默认 → 前图前置 | 478.43 → 412.50 | 251.79 → 187.70 | 0 → 2112 | 12 → 12 |
| AX 16 | 347.89 → 355.91 | 94.27 → 100.00 | 2112 → 2112 | 9 → 10 |
| AX 32 | 356.20 → 369.81 | 101.90 → 115.36 | 2112 → 2112 | 10 → 12 |
| AX 64 | 379.10 → 359.55 | 125.63 → 94.32 | 2112 → 4224 | 12 → 10 |

[三轮匿名汇总](../../Tests/Support/dive-replay/visual-prefix-20261220.csv)共 340 个正式请求，未排除样本。首轮只读画面编号，采用较长几何格式。后两轮还要求 AX 题读出指定编号对应的标签数字。第三轮尝试让动态标签重复角色，AX 64 正确数从 9/12 降到 7/12，P95 从 391.31 升至 753.20 毫秒，已撤掉这项变体。双帧三轮分别节省 62.52、65.93、61.58 毫秒，但第三轮实验组仅 11/12，三轮合计 33/34，对照为 34/34。重复题面和小样本不足以证明可靠性。

AX 64 第二轮预热本身从 211.69 增至 260.56 毫秒，另有 Mac 采集和分词开销。正式请求耗时未计预热、网络转发到 Mac、语音、动作或验收。双帧优先做更多只读回放，AX 暂不启用。后续按实际双帧占比、预热及时率、表匹配率、工具解析成功率、目标控件正确率及语音到首动作的 P50/P95 决定是否开放。

## 复测与观测

在仓库根目录执行，默认离线。最后一条仅在空闲、已授权且回环服务和指标可用时运行。

```sh
uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/test_benchmark_dive_visual.py
uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/benchmark-dive-visual.py --rounds 1
uv run --no-project --python 3.12 --with-requirements Services/LiveVoice/requirements-replay.txt python3 -B Tests/Support/benchmark-dive-visual.py --live --rounds 12 --output visual-results.json
```

使用 1440×900 合成画面，配对交替请求，双帧只预热旧图。仅在正式请求给出目标。脚本只解析返回值，不执行动作。连接固定在回环 17864，缺少指标、并发污染或计数器重置时整对排除。TTFT、排队、预填和缓存命中取自隔离请求前后 vLLM 指标差。

通话事件 `vision_inference` 记录阶段、图片和引用数量、请求总耗时及上游实际提供的 token 数。`vision_fallback` 记录回退原因。`frame_warm` 和 `frame_handoff` 记录预热选择和结构匹配。图片 UUID 命中仅代表多模态输入可复用。当前实例常省略 `usage.prompt_tokens_details.cached_tokens`，缺失时保持未知，不从共享指标推断单次通话的 KV 命中。

## Mac 验证

签名 Release 测试包与临时 Chrome 配置运行 `Tests/Support/run-dive-speech-smoke.py --app`，六项通过。普通自动化窗口出现 AX 弹层时采集被拒绝。只读用例在开启 Chromium 沙箱、启用渲染器辅助功能且无自动化提示条的测试窗口中取得 64 个控件，错误凭据被拒绝。随后启动只读任务，正式帧的图片摘要与控件结构均匹配。实际桌面图像未交给模型。另有用例确认重复翻页只派发一次、流式新建标签在终稿和 EOS 前完成。上述用例分别验证执行和取图路径，未测量真实通话启用实验后的端到端速度。
