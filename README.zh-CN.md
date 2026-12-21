<div align="center">

<img src="docs/assets/readme-icon-rounded.png" width="64" alt="MoMo" />

# MoMo Agent

**让生活成为你的上下文。**

[下载 Mac 版](https://momoagent.im/download/) · [iPhone 和 Apple Watch 公测](https://testflight.apple.com/join/CyXeY2MP) · [English](./README.md)

</div>

MoMo 是一款运行在 Mac 上的开源个人助手。用 Apple Watch 或蓝牙耳机录下谈话，MoMo 会记住你们的决定，主动跟进你答应的事。

**Hackday** · [代码评审指南与贡献记录](./docs/hackday/REVIEW_GUIDE.md) · [一页贡献说明（PDF）](./docs/hackday/MoMo-Agent-Contributions.pdf)

## 午饭时聊的需求，回到工位就有了 PR 草稿

> 「注册要走五步，太长了。只留邮箱和验证码吧。」
>
> 「那选模板也去掉？」
>
> 「等等，模板得留。挪到第一次建项目的时候。」

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/assets/lunch-pr-zh.png" />
  <img src="docs/assets/lunch-pr-zh.webp" width="100%" alt="场景演示。Apple Watch 记录午饭讨论，Mac 上的 MoMo 主动送来 PR 草稿。注册缩到两步，模板保留到首次新建项目时选择。" />
</picture>

MoMo 把注册改成了两步，也记住了最后那句「等等」。点「新建项目」，模板还在。**你只需检查改动，决定是否发布 PR。**

<sub>场景演示 · 使用 MoMo 的 Watch 界面和 Mac 客户端，讨论与 PR 均为示例数据。向 GitHub 推送或提交 PR 需要你明确确认。</sub>

## 第一次用 MoMo

准备一台 Apple 芯片 Mac（macOS 15 或更高版本）和一部 iPhone（iOS 18 或更高版本）。请先征得在场人员同意。录音可以用 Apple Watch（watchOS 10 或更高版本），也可以用兼容的蓝牙耳机。

1. **在 Mac 上安装。** 从[官网](https://momoagent.im/download/)或 [GitHub Releases](https://github.com/Miri-Labs/MoMo-Agent/releases/latest) 下载 `.dmg`，把 MoMo Agent 拖进「应用程序」。打开后按引导连接模型。首次使用需要下载约 1.41 GB 的[语音模型](./install.md#mac-speech-coreml-models)，可在「设置 → 声纹与转录」查看进度。
2. **配对手机。** 用 [TestFlight](https://testflight.apple.com/join/CyXeY2MP) 安装移动端，用 iPhone 扫描 Mac 上的配对码，再到 Mac 上点「允许配对」。如果手表上没看到 MoMo Agent，在 iPhone 的 Watch App 里找到它，点「安装」。
3. **自己录两句话。** 试试「周五给小林发初稿。等一下，改到周四下午。」保持 Mac 在线，等 iPhone 的「转录」里出现文字。
4. **问一句，听一遍。** 在聊天里问「我最后定的是什么时候？」看看 MoMo 能否答出「周四下午」，再回听原话核对。

![Apple Watch 录音，以及 iPhone 上的聊天、今日、转录与记忆](docs/assets/watch-and-iphone-zh.png)

## 过几天再问

- **「上次聊完，哪些事还得我跟进？」** 在「今日」查看简报和待办。授权后，MoMo 可以把你的安排写进 Apple 提醒事项、日历或备忘录。
- **「上次说好什么时候选模板？」** 在「记忆」里查看按项目和人物整理的 Markdown 笔记。点开引用回听当时的讨论，也可以告诉 MoMo 哪条记错了。
- **「上周六去了哪儿？」** 在转录时间线上翻看每日插画和足迹。足迹需要位置权限。

![Mac 上的今日简报、项目笔记和原音引用](docs/assets/mac-agent-zh.png)

## 数据去哪儿，哪些功能会花钱？

| 功能 | 数据与费用 |
| --- | --- |
| 本地转录 | Mac 用 Core ML 转录录音、区分说话人。这个过程不按分钟收费。声纹识别可能出错，重要承诺请回听核对。 |
| 对话、简报与记忆整理 | Mac 负责运行助手。使用云端模型时，相关转录、笔记或其他上下文会发给你选择的服务商。可连接 Codex、Claude 或兼容 API，额度和费用取决于你的方案。 |
| 可选的邮箱连接 | [连接 Gmail 或 Outlook](./install.md#在-mac-上连接-gmail-或-outlook) 后，Composio 托管邮箱 OAuth 凭据，代理邮件读取请求。 |

## 开发与贡献

<details>
<summary><strong>设备分工、语音模型与源码构建</strong></summary>

手表可以离线录音，iPhone 把录音同步到 Mac。手机和 Mac 支持局域网、Tailscale 和加密中继。授权电脑控制后，可以从手机远程操作 Mac。

![Apple Watch、iPhone 与 Mac 的协作示意图](docs/assets/devices-3d-zh.png)

[配图模型署名与使用限制](./docs/design/devices/README.md) · [Core ML 模型包](https://huggingface.co/xilanhua12138/MoMo-Agent-Mac-Speech-CoreML) · [模型下载、镜像与校验](./install.md#mac-speech-coreml-models)

源码构建需要 Xcode、uv 和 Go。工具链版本见 [go.mod](./Vendor/TailscaleKit/go.mod)。安装预编译版可以跳过本节。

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

执行以下命令构建 Mac 应用。

```bash
xcodebuild -project MoMoAgent.xcodeproj -scheme MoMoAgentMac -configuration Release build
```

在 Xcode 登录开发者账号，给 iPhone 和配对的手表启用开发者模式。打开 `MoMoAgent.xcodeproj`，选择 `MoMoAgent` 方案和目标 iPhone，按 **⌘R**。遇到安装问题可查[真机安装指南](./install.md)。

</details>

- [提交问题](https://github.com/Miri-Labs/MoMo-Agent/issues/new)时请用虚构对话复现，避免公开私人录音或转录。也欢迎[提交代码](https://github.com/Miri-Labs/MoMo-Agent/compare)。
- [MoMo Personal Agent Benchmark](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark) 用合成案例评测助手如何处理临时改口、说话人不明和操作授权。你可以按[贡献指南](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark/blob/main/CONTRIBUTING.md)提交案例，或主动请 MoMo 使用 `benchmark-contribute`。先检查完整的脱敏预览，确认后再提交 PR。

**后续计划**包括 AirPods 音频自动切换，以及与 Obsidian、Things 3 和本地 Git 仓库的双向同步。已发布版本见[更新记录](https://github.com/Miri-Labs/MoMo-Agent/releases)。

## Star 趋势

<a href="https://www.star-history.com/?repos=Miri-Labs%2FMoMo-Agent&type=date&legend=top-left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&theme=dark&legend=top-left" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&legend=top-left" />
    <img alt="MoMo Agent Star 增长趋势图" src="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&legend=top-left" width="100%" />
  </picture>
</a>

---

## 致谢

感谢以下项目的贡献。

[DeepSeek SuperAgent](https://github.com/deepseek-ai/dsh-superagent-prototype)、[MOSS-Transcribe-Diarize](https://huggingface.co/OpenMOSS-Team/MOSS-Transcribe-Diarize)、[ReDimNet](https://github.com/IDRnD/ReDimNet)、[Audio Spectrogram Transformer (MIT AST)](https://huggingface.co/MIT/ast-finetuned-audioset-10-10-0.4593)、[Sherpa-ONNX](https://github.com/k2-fsa/sherpa-onnx)、[SenseVoice](https://github.com/FunAudioLLM/SenseVoice)、**X-ASR**、**FunASR-Nano**、[Silero VAD](https://github.com/snakers4/silero-vad)、[libfvad](https://github.com/dpirch/libfvad)、[Tailscale](https://github.com/tailscale/tailscale) 与 [Hermes Agent](https://github.com/NousResearch/hermes-agent)。

---

## 开源许可证

MoMo Agent 原创应用源码采用 **[AGPL-3.0-only](LICENSE)**。第三方组件与模型权重保留各自许可证。README 设备配图另有非商业使用限制。详见[许可证与第三方声明](NOTICE.md)。

---

## 开发者微信群

想加入 MoMo Agent 开发者交流群，请在微信添加好友 `18780170056`，并在好友申请中备注「MoMo」。

## MoMo Agent 内测群

请用微信扫码加入。二维码有效期至 2026 年 12 月 19 日。

<p align="center">
  <img src="docs/assets/wechat-beta-group-qr.jpg" width="420" alt="MoMo Agent 内测群微信二维码" />
</p>
