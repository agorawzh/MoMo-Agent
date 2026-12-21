<div align="center">

<img src="docs/assets/readme-icon-rounded.png" width="64" alt="MoMo" />

# MoMo Agent

**Make life your context.**

[Download for Mac](https://momoagent.im/en/download/) · [iPhone & Apple Watch beta](https://testflight.apple.com/join/CyXeY2MP) · [简体中文](./README.zh-CN.md)

</div>

MoMo is an open-source personal agent that runs on your Mac. Record a conversation with your Apple Watch or Bluetooth earphones. MoMo remembers what you decided and follows up on commitments.

**Hackday** · [Review guide and contribution history (中文)](./docs/hackday/REVIEW_GUIDE.md) · [One-page summary (PDF, 中文)](./docs/hackday/MoMo-Agent-Contributions.pdf)

## From lunch conversation to PR draft

> “Five steps to sign up? Let’s keep just the email address and verification code.”
>
> “So we drop the template picker too?”
>
> “Wait, keep it. Show it when someone creates their first project.”

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/assets/lunch-pr-en.png" />
  <img src="docs/assets/lunch-pr-en.webp" width="100%" alt="Illustrative scenario. Apple Watch records the discussion. MoMo on Mac prepares a PR with two signup steps and a template picker for the first project." />
</picture>

You return to a PR draft from MoMo. It caught that last detail. Signup takes two steps. The template picker appears when you click **New project**. All that’s left is to review the changes and decide whether to open the PR.

<sub>Illustrative demo with MoMo’s Watch UI and Mac app. The conversation and PR are fictional. MoMo needs your explicit approval to push changes or open a PR on GitHub.</sub>

## Try MoMo for the first time

You'll need an Apple silicon Mac with macOS 15 or later and an iPhone with iOS 18 or later. Ask everyone for permission before recording. Use an Apple Watch with watchOS 10 or later or compatible Bluetooth earphones to record.

1. **Install the Mac app.** Download the `.dmg` from [our website](https://momoagent.im/en/download/) or [GitHub Releases](https://github.com/Miri-Labs/MoMo-Agent/releases/latest). Drag MoMo Agent to Applications. Open it and connect a model. The initial [speech model download](./install.md#mac-speech-coreml-models) takes about 1.41 GB. Check progress in the voiceprint and transcription settings.
2. **Pair your phone.** Install the mobile app via [TestFlight](https://testflight.apple.com/join/CyXeY2MP). Scan the QR code on your Mac with your iPhone. Select **Approve Pairing** on the Mac. If MoMo Agent is missing from your watch, open the Watch app on your iPhone. Tap **Install** next to MoMo Agent.
3. **Record a change of plan.** Try saying “I'll send Sam the draft on Friday. Actually, make that Thursday afternoon.” Keep the Mac online. Wait until the text appears in **Transcripts** on your iPhone.
4. **Check the answer.** In chat, ask “When did I finally decide to send the draft?” Look for “Thursday afternoon” and replay the audio to check.

![Watch recording and the Chat, Today, Transcripts, and Memories tabs on iPhone](docs/assets/watch-and-iphone-en.png)

## A few days later

- **“What do I still owe the team?”** Check **Today** for your briefing and tasks. With your permission, MoMo can add items to Apple Reminders, Calendar, and Notes.
- **“When did we decide to show the template picker?”** Browse Markdown notes by project or person in **Memories**. Follow a citation to the original audio or tell MoMo what to correct.
- **“Where did I go last Saturday?”** Browse illustrations and the map on your transcript timeline. The map needs location access.

![The daily briefing, project notes, and audio references on Mac](docs/assets/mac-agent-en.png)

## Privacy and costs

| Feature | Where the data goes and what you pay for |
| --- | --- |
| Local transcription | Your Mac uses Core ML to transcribe audio and distinguish speakers. There is no per-minute fee. Check important commitments against the audio because voice matching can make mistakes. |
| Chat, briefings, and memory | Your Mac runs the agent. If you use a cloud model, its provider receives relevant context such as transcript excerpts and notes. Connect Codex, Claude, or a compatible API. Your provider sets usage limits and fees. |
| Optional mail access | If you [connect Gmail or Outlook](./install.md#在-mac-上连接-gmail-或-outlook), Composio stores mailbox OAuth credentials and proxies read requests. |

## Development and contributions

<details>
<summary><strong>Devices, speech models, and source builds</strong></summary>

Your watch can record offline. Your iPhone syncs recordings to the Mac over a local network, Tailscale, or an encrypted relay. You can also grant permission to control the Mac from your phone.

![How Apple Watch, iPhone, and Mac work together](docs/assets/devices-3d-en.png)

[Device artwork credits and restrictions](./docs/design/devices/README.md) · [Core ML models](https://huggingface.co/xilanhua12138/MoMo-Agent-Mac-Speech-CoreML) · [Model downloads, mirrors, and verification](./install.md#mac-speech-coreml-models)

Source builds require Xcode, uv, and Go. See [go.mod](./Vendor/TailscaleKit/go.mod) for the Go toolchain version. Skip this section if you use the prebuilt apps.

```bash
git clone https://github.com/Miri-Labs/MoMo-Agent.git
cd MoMo-Agent
```

Create `Config/Local.xcconfig` with your Apple development team ID, a unique iPhone bundle ID, and an App Group registered to your team for the watch and widget. Xcode derives both watch bundle IDs from the iPhone bundle ID. Replace the example values below.

```xcconfig
DEVELOPMENT_TEAM = YOUR_TEAM_ID
MOMO_PHONE_BUNDLE_ID = com.example.yourname.momo
MOMO_WATCH_APP_GROUP = group.com.example.yourname.momo.watch
```

Prepare the speech frameworks, models, and network framework before you open the Xcode project.

```bash
uv run Native/SpeechVendor/prepare-runtime.py --scratch-directory tmp_agent_output/runtime-download
uv run Native/SpeechVendor/prepare-models.py Models/Speech --scratch-directory tmp_agent_output/model-download
bash Scripts/build-tailscale-kit.sh
```

Build the Mac app.

```bash
xcodebuild -project MoMoAgent.xcodeproj -scheme MoMoAgentMac -configuration Release build
```

Sign in to your Apple developer account in Xcode. Enable Developer Mode on the iPhone and paired watch. Open `MoMoAgent.xcodeproj`. Select the `MoMoAgent` scheme and your iPhone as the destination. Press **⌘R**. See the [device installation guide](./install.md) for troubleshooting.

</details>

- [Report an issue](https://github.com/Miri-Labs/MoMo-Agent/issues/new) with a fictional example to protect private recordings and transcripts. [Pull requests](https://github.com/Miri-Labs/MoMo-Agent/compare) are welcome.
- The [MoMo Personal Agent Benchmark](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark) tests how agents handle changed plans, uncertain speakers, and permissions. [Contribute a synthetic case](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark/blob/main/CONTRIBUTING.md) or explicitly ask MoMo to use `benchmark-contribute`. Review the full anonymized preview before you approve a pull request.

**Roadmap** · We plan to add automatic AirPods switching and two-way sync with Obsidian, Things 3, and local Git repositories. See [releases](https://github.com/Miri-Labs/MoMo-Agent/releases) for shipped changes.

## Star History

<a href="https://www.star-history.com/?repos=Miri-Labs%2FMoMo-Agent&type=date&legend=top-left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&theme=dark&legend=top-left" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&legend=top-left" />
    <img alt="Star History Chart" src="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&legend=top-left" width="100%" />
  </picture>
</a>

---

## Acknowledgments

We thank the contributors to [DeepSeek SuperAgent](https://github.com/deepseek-ai/dsh-superagent-prototype), [MOSS-Transcribe-Diarize](https://huggingface.co/OpenMOSS-Team/MOSS-Transcribe-Diarize), [ReDimNet](https://github.com/IDRnD/ReDimNet), [Audio Spectrogram Transformer (MIT AST)](https://huggingface.co/MIT/ast-finetuned-audioset-10-10-0.4593), [Sherpa-ONNX](https://github.com/k2-fsa/sherpa-onnx), [SenseVoice](https://github.com/FunAudioLLM/SenseVoice), **X-ASR**, **FunASR-Nano**, [Silero VAD](https://github.com/snakers4/silero-vad), [libfvad](https://github.com/dpirch/libfvad), [Tailscale](https://github.com/tailscale/tailscale), and [Hermes Agent](https://github.com/NousResearch/hermes-agent).

---

## License

MoMo Agent's original application source is licensed under **[AGPL-3.0-only](LICENSE)**. Third-party components and model weights retain their own licenses. The README device illustrations have separate noncommercial restrictions. See [NOTICE.md](NOTICE.md).

---

## Developer WeChat Group

For an invitation to the MoMo Agent developer group, add `18780170056` on WeChat. Include `MoMo` in your friend request.

## MoMo Agent Beta WeChat Group

Scan the QR code in WeChat to join (valid until December 19, 2026).

<p align="center">
  <img src="docs/assets/wechat-beta-group-qr.jpg" width="420" alt="WeChat QR code for the MoMo Agent beta group (MoMo Agent 内测群)." />
</p>
