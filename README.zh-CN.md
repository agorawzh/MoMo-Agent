<div align="center">

<img src="docs/assets/readme-cover.jpg" width="100%" alt="炭灰色画面中央是白色 MoMo Agent 字标，四周画着咖啡杯、钥匙、车票和腕表。" />

# MoMo Agent

**让生活成为你的上下文 —— 全天候无感记录 · 完全自托管（Self-Hosted）的开源个人智能体**

*Local-First · Mac-as-Backend 架构 · 本地 CoreML 语音与环境感知永久免费 · 会自己生长与整理的长期记忆*

[![Version](https://img.shields.io/badge/version-v0.8.35-1A1A19?style=flat-square)](https://github.com/Miri-Labs/MoMo-Agent/releases)
[![License](https://img.shields.io/badge/license-AGPL--3.0--only-3B82F6?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-watchOS%2010%2B%20%7C%20iOS%2018%2B%20%7C%20macOS%2015%2B-4A4A46?style=flat-square)](https://github.com/Miri-Labs/MoMo-Agent)
[![Models](https://img.shields.io/badge/Hugging%20Face-CoreML%20模型包-FFD21E?style=flat-square)](https://huggingface.co/xilanhua12138/MoMo-Agent-Mac-Speech-CoreML)
[![Benchmark](https://img.shields.io/badge/评测集-MoMo%20Personal%20Agent%20Benchmark-6E40C9?style=flat-square)](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark)

[English](./README.md) | 简体中文

MoMo Agent 是一个纯开源项目，感谢所有我们借鉴过的项目及其背后的贡献者，也欢迎每一位社区成员[提交 PR](https://github.com/Miri-Labs/MoMo-Agent/compare)。

</div>

---

**MoMo Agent** 是专为 **Apple Watch、iPhone 与 Mac** 原生打造的开源、**Local-First（本地优先）+ Mac-as-Backend（Mac 即个人后端）** 全天候个人智能体。

你的 **Apple Silicon Mac 就是你的私密个人后端**：高精度 CoreML 语音转写、说话人声纹识别、双引擎环境声学感知、长期记忆整理与智能体任务全部在 Mac 本地以**零推理费用**运行；**Apple Watch** 与 **iPhone** 保持轻量省电、支持完全离线采集与本地缓存，并在联网时通过内置加密私网直连同步到你的 Mac。贴心管家 **Momo** 直接复用你已有的 **Codex** 或 **Claude** 订阅，把散落的对话与生活氛围沉淀为**会自己整理的长期记忆库**、生成**晨间简报与每日手账插画**，并替你打理提醒事项、日历与备忘录——**不依赖任何第三方云端服务器，也没有额外 API Token 账单。**

<p align="center">
  <img src="docs/assets/devices-3d-zh.png" width="100%" alt="Apple Watch、iPhone 与 Mac mini 协同工作的自托管个人智能体。" />
  <br />
  <sub>用你自己的设备，让 MoMo 随身相伴。图中机型仅作示意。<a href="docs/design/devices/README.md">模型署名与非商用许可</a></sub>
</p>

### 为什么选择 MoMo Agent？

- **不用手动记笔记，记忆会自己生长与归档**：告别建文件夹和整理会议纪要的负担。MoMo 会在后台把每天的对话自动提炼为像 Obsidian 一样清晰的多级知识库，自动串联人物、项目与想法；每条记忆点一下就能听回当时的原音，说一句话就能同时改好笔记和说话人声纹。
- **Mac 原生 CoreML 语音 + 双引擎环境声学感知**：在 Apple Silicon 上本地运行 `MOSS-Transcribe-Diarize 0.9B`、`ReDimNet2+`、`Silero VAD v6` 及**双引擎环境音识别**（Apple `SoundAnalysis` 零磁盘 IO + `MIT/ast-finetuned-audioset` 527 类 CoreML INT8），区分真实对话与背景音乐/电视，并捕捉雨声、咖啡馆、做饭、敲键盘、通勤、宠物等生活氛围，赋能 Dream 记忆整理、每日插画与晨间简报。
- **专属「今日」刊与懂分寸的主动式管家**：每天打开独立**「今日」**页，一屏看完睡眠节律、今日脉络、工作与生活待办（可一键交给对话推进）及「与你关心有关」延伸阅读；平时听到*你本人*亲口答应的事项，自动帮你记进 Apple 提醒事项、日历和备忘录——依托你的个人声纹识别，绝不会把旁人的话误记成你的任务。
- **把每一天变成有温度的插画手账与足迹**：不只是冷冰冰的文字流水账。MoMo 会结合你当天真实走过的停留点、环境氛围与难忘片段，自动绘制温暖的模切贴纸插画与今日足迹地图，让日常回看真正成为一种享受。
- **零额外 AI 账单，复用已有订阅随心切换**：全天候运行个人智能体，不该变成昂贵的按量计费黑洞。直接登录你已有的 **OpenAI Codex** 或 **Claude** 订阅（也支持自定义 API），在设置里一键随时切换；本地语音、声纹与环境声模型更是 **100% 免费**。
- **Orca 级高可靠私密互联与低延迟远程桌面**：同时支持局域网直连、内置 **Tailscale** 私网与持久化 E2E 加密复用 WebSocket **Relay**，具备多路由并发竞速与自动升迁、流量感知双次容错心跳与前台活性租约、双路径静默断链自愈、`runtime_epoch` 重启自动重同步，以及零拷贝 NV12 WebRTC 低延迟远程桌面控制。

---

### 界面预览

#### 1. 抬腕无感记录 · 问 MoMo · 今日刊 · 手账转录 · 随身记忆库（`watchOS` + `iOS`）

<p align="center">
  <img src="docs/assets/watch-and-iphone-zh.png" width="100%" alt="Apple Watch 录音界面与四台 iPhone，分别展示 MoMo 对话、今日简报与待办、插画转录时间线和记忆库。" />
</p>

- **记录 — Apple Watch 全天候采集**：纯粹无干扰的抬腕录音界面，带实时点阵声波反馈，回手机自动高速同步。
- **问 MoMo — 懂上下文的对话**：一句「把早会上答应的事跟进一下」或「妈妈生日那天安排一下」，无需重新交代背景。
- **今日 — 动态更新的每日专刊**：汇聚睡眠节律、今日脉络、工作与生活待办（一键交由 MoMo 推进）以及「与你关心有关」延伸阅读。
- **回看 — 生活插画手账与转录时间轴**：顶部呈现当日水彩模切贴纸与足迹地图，下方按说话人清晰展示转写并支持跳过静音回放。
- **记住 — 随身多级记忆库**：像翻阅个人知识库一样按层级查看项目、人物、专题与日志，一键回听原音证据，或直接口述修改。

#### 2. Mac 自托管中枢 · 今日专刊 · 多级记忆库（`macOS`）

<p align="center">
  <img src="docs/assets/mac-agent-zh.png" width="100%" alt="Mac 上的两个 MoMo Agent 窗口：今日专刊的晨间脉络与待办，叠放在带双向链接与原音引用的多级记忆库前。" />
</p>

- **左 — Mac 端「今日」专刊**：杂志式排版的晨间简报、今日脉络与工作/生活待办，随着当天的录音与日程动态更新。
- **右 — 多级记忆库与多订阅切换**：三栏式浏览模型自主整理的多级目录树、双向关联与原音引用，并支持随时热切换 **Codex** 或 **Claude** 订阅。

---

### 三端如何协同工作（Local-First · Mac-as-Backend）

MoMo 采用 **Local-First（本地优先）+ Mac-as-Backend（Mac 作为个人后端）** 架构：所有原始录音、转写文本、声纹特征、SQLite 索引与纯文本 Markdown 记忆全部沉淀在你的自有设备本地，不经过任何第三方云端后端。重度 CoreML 语音/环境音推理与常驻智能体编排集中在 Mac 后端运行，Apple Watch 和 iPhone 保持轻量低功耗，断网时照常离线录音与本地回看，恢复连接后自动增量同步。

```mermaid
flowchart LR
    W["Apple Watch / 蓝牙耳机\n全天候无感采集"] --> P["iPhone\n录音接力 · 分块原音回放\n插画手账 · 足迹地图 · 随身记忆"]
    P <-->|"多路由加密直连\n(局域网 / 内置 Tailscale / E2E 复用中继)"| M["Mac 自托管中枢\nCoreML MOSS + ReDimNet2+ + AudioSet AST\n主动式管家 · 多级记忆库 · 低延迟远程桌面"]
    M <--> AI["直接复用已有订阅\nCodex · Claude"]
```

| 终端 / 层级 | 为你解决什么问题 | 持续使用成本 |
| :--- | :--- | :--- |
| **Apple Watch 与耳机** | 全天候免提无感采集，随时静音、打标记，局域网 Wi-Fi 高速回传 | **免费 ($0)** |
| **iPhone 随身端** | 录音同步接力、按说话人分块原音回放、插画手账、足迹地图、随身知识库与低延迟远程控 Mac | **免费 ($0)** |
| **跨网私密互联** | 多路由优先引擎（局域网 → 内置 Tailscale 私网 → E2E 持久化复用 Relay），支持自动更优路由升迁、双次容错心跳、静默断链自愈与 `runtime_epoch` 重启自动重同步 | **免费**（Tailscale 个人免费版 / 自建中继） |
| **Mac 管家与 CoreML 引擎** | Apple Silicon 本地 CoreML 语音转写、声纹识别与双引擎环境声学感知（`SoundAnalysis` + `AudioSet AST`）、多级记忆库、晨间简报、Apple 提醒事项/日历/备忘录与每日手账插画 | **直接复用已有 Codex / Claude 订阅** |

---

### 快速开始（Self-Host 指南）

Gmail 和 Outlook 是可选的数据源。启用后，Composio 托管邮箱 OAuth 凭据，并代理 MoMo 的邮件读取请求。[连接邮箱](./install.md#在-mac-上连接-gmail-或-outlook)

完整的真机签名、端侧语音模型下载与常见问题排查，请参阅 [**`install.md`**](./install.md)。

**Mac 上已经装好了 MoMo？** 可在 [官网下载页](https://momoagent.im/download/) 或 [GitHub Releases](https://github.com/Miri-Labs/MoMo-Agent/releases) 获取开箱即用的 Apple Silicon Mac `.dmg` 安装包，iPhone 与 Apple Watch 端可直接通过 [TestFlight 公测链接](https://testflight.apple.com/join/CyXeY2MP) 安装（也可按下面第 1、3 步从源码构建）。

#### 准备条件
1. **设备**：一台 Mac（`macOS 15.0+`，推荐 Apple Silicon）、一部 iPhone（`iOS 18.0+`），以及一块 Apple Watch（`watchOS 10.0+`，或蓝牙耳机）。
2. **构建工具**：Xcode（工程使用 Xcode 27）、`uv` 和 Go（工具链版本见 `Vendor/TailscaleKit/go.mod`）。
3. **AI 订阅（任选其一）**：**OpenAI Codex**（ChatGPT Plus / Pro）、**Claude**（Claude Pro / Max），或任意兼容自定义 API。
4. **Tailscale** *(可选，外网直连推荐)*：免费注册 [Tailscale](https://tailscale.com) 账号。

#### 1. 准备工程和设备签名

```bash
git clone https://github.com/Miri-Labs/MoMo-Agent.git
cd MoMo-Agent
```

创建 `Config/Local.xcconfig`。将示例值换成你的 Apple 开发团队 ID、唯一的 iPhone Bundle ID，以及团队为手表和小组件注册的 App Group。Xcode 从 iPhone Bundle ID 生成手表和小组件的 Bundle ID。

```xcconfig
DEVELOPMENT_TEAM = YOUR_TEAM_ID
MOMO_PHONE_BUNDLE_ID = com.example.yourname.momo
MOMO_WATCH_APP_GROUP = group.com.example.yourname.momo.watch
```

打开 Xcode 工程前，在仓库根目录准备语音框架、模型和网络框架。

```bash
uv run Native/SpeechVendor/prepare-runtime.py --scratch-directory tmp_agent_output/runtime-download
uv run Native/SpeechVendor/prepare-models.py Models/Speech --scratch-directory tmp_agent_output/model-download
bash Scripts/build-tailscale-kit.sh
```

#### 2. 启动 Mac 端

如果 MoMo Agent 已经在运行，打开配对二维码。首次安装的 Apple Silicon 用户可直接从 [官网下载页](https://momoagent.im/download/) 或 [GitHub Releases](https://github.com/Miri-Labs/MoMo-Agent/releases) 下载 `.dmg` 安装包，将 **MoMo Agent** 拖入 **Applications** 即可安装。

如需从源码构建 Mac App，先完成第 1 步，再运行以下命令。

```bash
xcodebuild -project MoMoAgent.xcodeproj -scheme MoMoAgentMac -configuration Release build
```

**Mac 端 CoreML 语音、声纹与环境声模型（`speech-coreml-v1`，约 1.41 GB）**：在 Apple Silicon Mac 上，本地转录、说话人区分、声纹识别与环境声学感知使用原生 CoreML 模型（`MOSS-Transcribe-Diarize 0.9B`、`ReDimNet2+`、`Silero VAD v6`、`MIT/ast-finetuned-audioset`）。官方预编译模型包托管在 Hugging Face：[`xilanhua12138/MoMo-Agent-Mac-Speech-CoreML`](https://huggingface.co/xilanhua12138/MoMo-Agent-Mac-Speech-CoreML)。Mac App 启动后会自动下载并校验 SHA-256 至 `~/Library/Application Support/MoMoAgent/Agent/models/speech-coreml-v1/`（可在「设置 → 声纹与转录」查看进度或手动重试）；也可以用命令行下载（支持 `hf-mirror.com` 镜像）或本地从上游权重导出，详见 [`install.md`](./install.md#mac-speech-coreml-models)：

```bash
# 方式 A：命令行一键下载并校验 SHA-256（支持国内镜像）
uv run Native/SpeechVendor/prepare-mac-speech-models.py
# 国内镜像加速：
HF_ENDPOINT=https://hf-mirror.com uv run Native/SpeechVendor/prepare-mac-speech-models.py

# 方式 B：直接使用 Hugging Face CLI 拉取到模型目录
uvx --from huggingface_hub hf download xilanhua12138/MoMo-Agent-Mac-Speech-CoreML \
  --local-dir "$HOME/Library/Application Support/MoMoAgent/Agent/models/speech-coreml-v1"

# 方式 C：从上游开源权重本地自行导出 CoreML（用法见各脚本头部注释）
# Tools/SileroVADCoreML/export_silero_vad_coreml.py
# Tools/ReDimNetCoreML/export_redimnet2_coreml.py
# Tools/MOSSCoreML/export_moss_coreml.py
# Tools/AudioSetASTCoreML/export_ast_audioset_coreml.py
```

#### 3. 安装 iPhone 和手表 App

1. 在 Xcode 中登录 Apple 开发者账号。在 iPhone 和配对的 Apple Watch 上启用开发者模式。
2. 打开 `MoMoAgent.xcodeproj`，选择 `MoMoAgent` scheme 和你的 iPhone，按 **⌘R** 运行。
3. 如果手表没有自动安装，在 iPhone 上打开 Watch App，在「可用 App」中找到 MoMo Agent，点「安装」。
4. 在 iPhone 上打开 MoMo Agent，扫描 Mac 上的配对二维码。

---

### 开源评测集与内置 `benchmark-contribute` 脱敏贡献 Skill

我们同时开源了 [**MoMo Personal Agent Benchmark**](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark)（标准 **PALE LifePack 1.0** 格式，首发 40 个合成任务，并向社区开放覆盖 `notes`、`tasks`、`mail`、`calendar`、`messages`、`contacts`、`files` 全部 7 个 PALE 应用的任意个人助理场景），专门测试转写未就绪/失败、录音修订/删除、说话人归属歧义、跨应用日程冲突、提示注入与写权限边界等真实可靠性难题。

MoMo Agent 已内置 **`benchmark-contribute`** Skill，方便你直接从日常真实使用场景脱敏贡献 benchmark 用例：

- **仅限用户主动触发（绝不打扰）**：日常聊天、同步录音或生活脉搏绝不会主动触发或顺口推销；**只有当你自己在聊天中明确要求时**才会启用，例如直接发一句：
  > *「把刚才这个 case 脱敏后给 MoMo Personal Agent Benchmark 提个 PR」*
- **100% 合成替换 + 主人实体黑名单门禁**：自动将原素材中的真实人名、公司、地点、日期与金额改写为逻辑自洽的虚构实体（仅用 `@example.com` 合成邮箱与 `555-01xx` 合成号段），并结合你本地 `USER.md` / `MEMORY.md` 自动生成隔离黑名单跑 `pii_audit.py` 校验（PR CI 同步强制跑 **Presidio + `detect-secrets` + Gitleaks**）。
- **先审阅完整预览，确认后才推送远端**：MoMo 会先向你展示完整的脱敏用例预览和一键确认卡片，在你明确点选同意前绝不执行 `git push`、fork 或 `gh pr create`。

如需通过命令行或其他 Agent（Claude Code / Codex / Antigravity）贡献，也可直接使用仓库内的 [`CONTRIBUTING.md`](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark/blob/main/CONTRIBUTING.md) 与通用 Skill [`skills/contribute-benchmark-case/SKILL.md`](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark/blob/main/skills/contribute-benchmark-case/SKILL.md)。

---

### 路线图 (Roadmap)

- [x] **v0.0.1 — 自托管底座**：Apple Watch 全天候录音、手机端免费离线转录与声纹分离、内置 Tailscale 私网互联、Mac 智能体中枢。
- [x] **v0.3.x — 端侧加速与多设备采集**：神经网络加速离线语音模型、手表局域网高速快传、支持蓝牙耳机采集。
- [x] **v0.4.x — 主动式管家与 Apple 生态打通**：每日晨间简报、声纹驱动的「本人承诺才建待办」机制，原生联动提醒事项、日历与备忘录。
- [x] **v0.5.3 — 多级记忆库、生活插画手账与订阅自由切换**：会自主整理的多级双向链接记忆库（支持原音回听与一句话改笔记/声纹）、每日生活插画与足迹地图，以及 **Codex · Claude** 订阅随时热切换。
- [x] **v0.6.x – v0.7.x — Mac 原生 CoreML 语音引擎与情境上下文**：Apple Silicon 原生 `MOSS-Transcribe-Diarize 0.9B` + `ReDimNet2+` + `Silero VAD v6` 一键 Hugging Face 自动下载与校验、声纹锁定学习、健康/运动/日程情境融合，以及分块级原音片段回放。
- [x] **v0.8.x — 双引擎环境声学感知、Orca 级稳定连接与低延迟远程桌面**：`MIT/ast-finetuned-audioset` CoreML + Apple `SoundAnalysis` 双引擎环境音标签接入 Life Context / Dream / 插画；Orca/T3 级多路由与 E2E 持久化复用中继加固（`runtime_epoch` 重启自动重同步、双次容错心跳与前台活性租约、静默断链自愈、自动更优路由升迁）；以及零拷贝 NV12 WebRTC 远程桌面。
- [ ] **AirPods 无缝音频路由**：优化佩戴 AirPods 时的通话与媒体路由自动切换体验。
- [ ] **外部知识库与效率工具双向同步**：支持与本地外部 Obsidian 仓库、Things 3 及 Git 仓库直接双向同步。

---

### Star 趋势

<a href="https://www.star-history.com/?repos=Miri-Labs%2FMoMo-Agent&type=date&legend=top-left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&theme=dark&legend=top-left" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&legend=top-left" />
    <img alt="MoMo Agent Star 增长趋势图" src="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&legend=top-left" width="100%" />
  </picture>
</a>

---

### 致谢

MoMo Agent 基于众多优秀的开源项目构建：[DeepSeek SuperAgent](https://github.com/deepseek-ai/dsh-superagent-prototype)、[MOSS-Transcribe-Diarize](https://huggingface.co/OpenMOSS-Team/MOSS-Transcribe-Diarize)、[ReDimNet](https://github.com/IDRnD/ReDimNet)、[Audio Spectrogram Transformer (MIT AST)](https://huggingface.co/MIT/ast-finetuned-audioset-10-10-0.4593)、[Sherpa-ONNX](https://github.com/k2-fsa/sherpa-onnx)、[SenseVoice](https://github.com/FunAudioLLM/SenseVoice)、**X-ASR**、**FunASR-Nano**、[Silero VAD](https://github.com/snakers4/silero-vad)、[libfvad](https://github.com/dpirch/libfvad)、[Tailscale](https://github.com/tailscale/tailscale) 与 [Hermes Agent](https://github.com/NousResearch)。

---

### 开源许可证

MoMo Agent 原创应用源码采用 **[AGPL-3.0-only](LICENSE)**。第三方组件与模型权重保留各自许可证；README 设备配图另有非商业使用限制。详见[许可证与第三方声明](NOTICE.md)。

---

### 开发者微信群

想加入 MoMo Agent 开发者交流群，请在微信添加好友 `18780170056`，并在好友申请中备注「MoMo」。
