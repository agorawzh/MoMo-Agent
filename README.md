<div align="center">

<img src="docs/assets/readme-cover.jpg" width="100%" alt="MoMo Agent in white on charcoal, surrounded by sketches of a coffee cup, keys, a ticket, and a wristwatch." />

# MoMo Agent

**Make Life Your Context — An Open-Source, Self-Hosted 24/7 Personal Agent for Apple Watch, iPhone & Mac**

*Local-First · Mac-as-Backend Architecture · Free Local CoreML Speech & Acoustic Context · Self-Organizing Living Memory*

[![Version](https://img.shields.io/badge/version-v0.8.35-1A1A19?style=flat-square)](https://github.com/Miri-Labs/MoMo-Agent/releases)
[![License](https://img.shields.io/badge/license-AGPL--3.0--only-3B82F6?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-watchOS%2010%2B%20%7C%20iOS%2018%2B%20%7C%20macOS%2015%2B-4A4A46?style=flat-square)](https://github.com/Miri-Labs/MoMo-Agent)
[![Models](https://img.shields.io/badge/Hugging%20Face-CoreML%20Models-FFD21E?style=flat-square)](https://huggingface.co/xilanhua12138/MoMo-Agent-Mac-Speech-CoreML)
[![Benchmark](https://img.shields.io/badge/Benchmark-MoMo%20Personal%20Agent-6E40C9?style=flat-square)](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark)

English | [简体中文](./README.zh-CN.md)

MoMo Agent is fully open source, and we thank the people behind every project we’ve built on or learned from and welcome [pull requests](https://github.com/Miri-Labs/MoMo-Agent/compare) from everyone in the community.

</div>

---

**MoMo Agent** is an open-source, **local-first, Mac-as-backend** all-day personal agent built natively for **Apple Watch, iPhone, and Mac**.

Your **Mac serves as your private personal backend**—running Apple Silicon CoreML speech transcription, speaker diarization, ambient acoustic sensing, memory organization, and agent workflows locally at **$0 inference cost**—while your **Apple Watch** and **iPhone** stay light, capture effortlessly even offline, and sync directly to your Mac over an encrypted private link. **Momo** reuses the **Codex** or **Claude** subscription you already have to turn fleeting conversations into **self-organizing long-term memory**, **timely reminders & morning briefings**, and **illustrated daily life journals**, without ever sending your life data to a third-party cloud.

<p align="center">
  <img src="docs/assets/devices-3d-en.png" width="100%" alt="Apple Watch, iPhone, and Mac mini working together as your self-hosted personal agent." />
  <br />
  <sub>Your devices, working together. Models shown are illustrative. <a href="docs/design/devices/README.md">Model credits &amp; noncommercial artwork license</a></sub>
</p>

### Why MoMo Agent?

- **A Living Memory That Organizes Itself**: Stop filing notes by hand. MoMo quietly distills your daily conversations into an Obsidian-style multi-level knowledge vault—connecting people, projects, and ideas automatically, keeping every memory one tap away from the original voice moment, and updating both notes and speaker names when you ask in plain language.
- **Native Apple Silicon CoreML Speech & Dual-Engine Acoustic Life Context**: Runs `MOSS-Transcribe-Diarize 0.9B`, `ReDimNet2+`, `Silero VAD v6`, and **dual-engine ambient acoustic tagging** (Apple `SoundAnalysis` + `MIT/ast-finetuned-audioset` CoreML INT8) locally on Mac—distinguishing real conversations from background music/TV and capturing rich environmental context (rain, cafe, cooking, typing, transit, pets) to ground Dream memory reviews and daily illustrations.
- **A Living Today Edition & Proactive Butler**: Open the dedicated **Today** tab each morning for your sleep & rhythm pulse, structured Work & Personal to-dos (with one-tap handoff to chat), and curated **For You** reading—while MoMo turns *your* spoken commitments into Apple Reminders, Calendar events, and Notes anchored to your voiceprint.
- **Your Day as an Illustrated Visual Journal**: Turns meaningful moments, ambient atmosphere, and real places you visited into warm kiss-cut sticker illustrations and an interactive daily footprint map—making your life log something you genuinely enjoy looking back on, not a wall of raw transcripts.
- **$0 Extra AI Bills — Reuse the Subscription You Already Own**: An all-day personal agent shouldn't rack up surprise API bills. Sign in with **OpenAI Codex** or **Claude** (or any custom API), switch providers anytime in one click, and run unlimited local speech, speaker, and acoustic models for **$0**.
- **Rock-Solid Private Connectivity & Low-Latency Remote Desktop**: Stay connected to your home Mac from anywhere via built-in **Tailscale** private mesh or a persistent E2E-encrypted multiplexed WebSocket **Relay**—complete with multi-route priority racing, automatic better-route promotion, 2-strike heartbeat & liveness leases, silent-socket healing, `runtime_epoch` auto-resync, and zero-copy NV12 WebRTC remote desktop control.

---

### Product Preview

#### 1. Wrist Capture, Chat, Living Today, Illustrated Journal & Mobile Memory (`watchOS` + `iOS`)

<p align="center">
  <img src="docs/assets/watch-and-iphone-en.png" width="100%" alt="Apple Watch recording screen next to four iPhones showing MoMo Chat, Today briefing and to-dos, the illustrated Transcripts timeline, and the Memories vault." />
</p>

- **Capture — Apple Watch All-Day Recording**: Pure, distraction-free wrist capture with a live dot-matrix waveform and fast automatic sync to iPhone.
- **Ask MoMo — Context-Aware Chat**: Follow up on meetings or plan personal events in one sentence—MoMo already knows your commitments, preferences, and family details.
- **Today — Living Daily Magazine**: Your morning rhythm, Today's Pulse, Work & Personal to-dos with one-tap chat handoff, and curated **For You** reading in one editorial view.
- **Look Back — Illustrated Journal & Timeline**: Browse daily kiss-cut sticker illustrations, footprint map, and speaker-aware transcripts with silence-skipping playback.
- **Remember — Self-Organizing Memory Vault**: Explore multi-level project, people, topic, and journal notes on the go, jump back to original audio, or refine memories in one sentence.

#### 2. Self-Hosted Mac Hub, Today Magazine & Living Memory Vault (`macOS`)

<p align="center">
  <img src="docs/assets/mac-agent-en.png" width="100%" alt="Two MoMo Agent windows on Mac: the editorial Today view with morning pulse and to-dos, overlapping the multi-level Memory Vault with linked notes and backlinks." />
</p>

- **Left — Today on Mac**: Read your morning briefing, follow Today's Pulse in a clean editorial layout, and manage Work & Personal to-dos alongside your day's recordings.
- **Right — Multi-Level Memory Vault**: Browse your self-organized Markdown knowledge tree, follow bidirectional links and backlinks, replay cited voice clips, and switch across **Codex** or **Claude** subscriptions anytime.

---

### How Your Devices Work Together (Local-First · Mac-as-Backend)

MoMo follows a **local-first, Mac-as-backend** architecture: every audio clip, transcript, voiceprint, SQLite index, and plain-Markdown note lives on your own devices with zero third-party cloud server. Heavy CoreML speech/acoustic inference and long-running agent tasks execute on your Mac backend, while Apple Watch and iPhone stay fast, battery-friendly, and fully capable of offline capture and local caching whenever away from your Mac.

```mermaid
flowchart LR
    W["Apple Watch / Earphones\nAll-Day Hands-Free Capture"] --> P["iPhone\nCapture Relay · Block Audio Replay\nJournal · Footprint Map · Mobile Memory"]
    P <-->|"Multi-Route Encrypted Link\n(LAN / Built-in Tailscale / E2E Multiplexed Relay)"| M["Mac (Self-Hosted Hub)\nCoreML MOSS + ReDimNet2+ + AudioSet AST\nProactive Butler · Living Vault · Remote Desktop"]
    M <--> AI["Your Existing Subscription\nCodex · Claude"]
```

| Device / Layer | What It Does for You | Ongoing Cost |
| :--- | :--- | :--- |
| **Apple Watch & Earphones** | Continuous hands-free capture with mute, bookmark, and automatic high-speed local Wi-Fi sync | **$0** |
| **iPhone** | Mobile capture sync, speaker-aware transcript review with block clip replay, illustrated journal, footprint map, mobile memory vault & low-latency Mac remote desktop | **$0** |
| **Private Connectivity** | Multi-route priority engine (LAN → built-in Tailscale mesh → persistent E2E multiplexed Relay) with automatic route promotion, 2-strike liveness lease, silent-socket healing & `runtime_epoch` resync | **$0** (Tailscale Free Plan / Self-hosted Relay) |
| **Mac Hub & CoreML Speech Engine** | Local Apple Silicon CoreML transcription, speaker diarization, voiceprints & dual-engine acoustic scene tagging (`SoundAnalysis` + `AudioSet AST`), self-organizing Markdown vault, Morning Briefing, Apple Reminders / Calendar / Notes & life illustrations | **Included in your Codex / Claude subscription** |

---

### Quick Start (Self-Hosting Guide)

Optional Gmail and Outlook sync uses your own Composio project. Composio holds the mailbox OAuth credentials and proxies read requests to the provider. [Connect a mailbox](./install.md#在-mac-上连接-gmail-或-outlook)

For step-by-step signing, on-device speech model setup, and troubleshooting, see [**`install.md`**](./install.md).

**Already running MoMo on your Mac?** Download the self-contained Apple Silicon macOS `.dmg` installer from the [Download Page](https://momoagent.im/en/download/) or [GitHub Releases](https://github.com/Miri-Labs/MoMo-Agent/releases), and join the iPhone & Apple Watch beta on [TestFlight](https://testflight.apple.com/join/CyXeY2MP) (or follow steps 1 and 3 below to build from source).

#### Prerequisites
1. **Devices**: A Mac (`macOS 15.0+`, Apple Silicon recommended), an iPhone (`iOS 18.0+`), and an Apple Watch (`watchOS 10.0+`, or compatible Bluetooth earphones).
2. **Build Tools**: Xcode (the project uses Xcode 27), `uv`, and Go (see `Vendor/TailscaleKit/go.mod` for the toolchain version).
3. **AI Subscription (Choose Any)**: **OpenAI Codex** (ChatGPT Plus / Pro), **Claude** (Claude Pro / Max), or a custom OpenAI-compatible API.
4. **Tailscale** *(Optional, for access outside home Wi-Fi)*: A free [Tailscale](https://tailscale.com) account.

#### 1. Prepare the project for your devices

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

Prepare the speech frameworks, speech models, and network framework before opening the Xcode project:

```bash
uv run Native/SpeechVendor/prepare-runtime.py --scratch-directory tmp_agent_output/runtime-download
uv run Native/SpeechVendor/prepare-models.py Models/Speech --scratch-directory tmp_agent_output/model-download
bash Scripts/build-tailscale-kit.sh
```

#### 2. Start MoMo on your Mac

If you already have MoMo Agent running, open its pairing QR code. For a new installation on Apple Silicon, download the `.dmg` installer from [momoagent.im/en/download](https://momoagent.im/en/download/) or [GitHub Releases](https://github.com/Miri-Labs/MoMo-Agent/releases) and drag **MoMo Agent** into **Applications**.

To build the Mac app from source after step 1, run:

```bash
xcodebuild -project MoMoAgent.xcodeproj -scheme MoMoAgentMac -configuration Release build
```

**Mac CoreML Speech & Acoustic Models (`speech-coreml-v1`, ~1.41 GB)**: On Apple Silicon Macs, MoMo Agent runs native CoreML transcription, speaker diarization, voiceprint matching, and ambient acoustic scene tagging (`MOSS-Transcribe-Diarize 0.9B`, `ReDimNet2+`, `Silero VAD v6`, and `MIT/ast-finetuned-audioset`). Official pre-compiled weights are hosted on Hugging Face at [`xilanhua12138/MoMo-Agent-Mac-Speech-CoreML`](https://huggingface.co/xilanhua12138/MoMo-Agent-Mac-Speech-CoreML). The Mac app automatically downloads and SHA-256 verifies them into `~/Library/Application Support/MoMoAgent/Agent/models/speech-coreml-v1/` (progress and retry are shown in **Settings → Voiceprints & Transcription**). You can also install via CLI (supports `HF_ENDPOINT` mirrors) or export locally from upstream checkpoints (see [`install.md`](./install.md#mac-speech-coreml-models)):

```bash
# Option A: Download and SHA-256 verify via MoMo's CLI (supports HF_ENDPOINT=https://hf-mirror.com)
uv run Native/SpeechVendor/prepare-mac-speech-models.py

# Option B: Download directly with Hugging Face CLI
uvx --from huggingface_hub hf download xilanhua12138/MoMo-Agent-Mac-Speech-CoreML \
  --local-dir "$HOME/Library/Application Support/MoMoAgent/Agent/models/speech-coreml-v1"

# Option C: Reproducible local CoreML export from upstream weights (see Tools/*/export_*_coreml.py)
# Tools/SileroVADCoreML/export_silero_vad_coreml.py
# Tools/ReDimNetCoreML/export_redimnet2_coreml.py
# Tools/MOSSCoreML/export_moss_coreml.py
# Tools/AudioSetASTCoreML/export_ast_audioset_coreml.py
```

#### 3. Install the iPhone and Watch apps

1. Sign in to your Apple developer account in Xcode. Enable Developer Mode on the iPhone and paired Apple Watch.
2. Open `MoMoAgent.xcodeproj`. Select the `MoMoAgent` scheme and your iPhone as the run destination. Press **⌘R**.
3. If the companion app does not install automatically, open the Watch app on your iPhone. Find MoMo Agent under **Available Apps** and tap **Install**.
4. Open MoMo Agent on the iPhone and scan the pairing QR code on your Mac.

---

### Open Benchmark & Built-in `benchmark-contribute` Skill

We maintain the open [**MoMo Personal Agent Benchmark**](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark) (standard **PALE LifePack 1.0** format, starting with 40 synthetic tasks and open to any scenario across `notes`, `tasks`, `mail`, `calendar`, `messages`, `contacts`, and `files`) to evaluate personal agents on real-world reliability: pending/failed transcripts, revised/deleted records, speaker ambiguity, cross-app conflicts, prompt injections, and write-authorization boundaries.

MoMo Agent ships with a built-in **`benchmark-contribute`** skill so you can turn any tricky real-world session or edge case into an anonymized benchmark PR directly from chat:

- **Explicit user-initiated only**: MoMo never triggers or suggests benchmark contributions proactively during normal chats, recordings, or daily pulses. It activates **only when you explicitly ask** in chat, e.g.:
  > *"Anonymize this case and open a PR to MoMo Personal Agent Benchmark"*
  > （or in Chinese: *「把刚才这个 case 脱敏后给 MoMo Personal Agent Benchmark 提个 PR」*）
- **100% synthetic anonymization & owner blocklist**: Replaces all real names, organizations, locations, dates, and amounts with coherent fictional equivalents (RFC 2606 `@example.com` emails, FCC `555-01xx` phones), and runs `scripts/pii_audit.py` against both your case and a local blocklist extracted from your `USER.md` / `MEMORY.md` (with **Presidio**, **`detect-secrets`**, and **Gitleaks** enforced in PR CI).
- **Mandatory preview & approval gate**: MoMo always displays the full sanitized preview and a one-tap confirmation card first—it will never run `git push`, fork, or `gh pr create` until you explicitly approve.

You can also contribute via CLI or other agents (Claude Code, Codex, Antigravity) using [`CONTRIBUTING.md`](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark/blob/main/CONTRIBUTING.md) and the portable skill [`skills/contribute-benchmark-case/SKILL.md`](https://github.com/Miri-Labs/MoMo-Personal-Agent-Benchmark/blob/main/skills/contribute-benchmark-case/SKILL.md).

---

### Roadmap

- [x] **v0.0.1 — Self-Hosted Foundation**: Apple Watch all-day capture, free offline transcription & speaker diarization, built-in Tailscale private mesh, and Mac agent hub.
- [x] **v0.3.x — Faster On-Device Speech & Earphone Capture**: Apple Neural Engine speech models, Watch local Wi-Fi fast sync, and Bluetooth earphone recording.
- [x] **v0.4.x — Proactive Butler & Apple Ecosystem**: Daily Morning Briefing, voiceprint-grounded owner-only task creation, and native Apple Reminders, Calendar & Notes integration.
- [x] **v0.5.3 — Self-Organizing Memory Vault, Life Illustrations & Subscription Switching**: Multi-level Obsidian-style Markdown vault with audio proof and plain-language editing, illustrated daily life stamps & footprint map, plus seamless switching across **Codex** and **Claude** subscriptions.
- [x] **v0.6.x – v0.7.x — Native Mac CoreML Speech Engine & Situational Context**: Apple Silicon `MOSS-Transcribe-Diarize 0.9B` + `ReDimNet2+` + `Silero VAD v6` CoreML bundle with 1-click Hugging Face auto-download, speaker-locked voiceprint learning, HealthKit/motion/calendar situational context, and block-level transcript audio playback.
- [x] **v0.8.x — Dual-Engine Acoustic Context, Orca-Grade Connectivity & Low-Latency Remote Desktop**: `MIT/ast-finetuned-audioset` CoreML + Apple `SoundAnalysis` ambient scene tagging wired into Life Context, Dream & Illustrations; Orca/T3-grade multi-route & persistent E2E multiplexed Relay resilience (`runtime_epoch` resync, 2-strike heartbeat/liveness lease, silent-socket healing, live route promotion); and zero-copy NV12 WebRTC remote desktop.
- [ ] **AirPods Seamless Route Switching**: Smooth automatic audio routing when wearing AirPods.
- [ ] **Two-Way External Vault & Workflow Sync**: Direct two-way sync with external Obsidian vaults, Things 3, and local Git repositories.

---

### Star History

<a href="https://www.star-history.com/?repos=Miri-Labs%2FMoMo-Agent&type=date&legend=top-left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&theme=dark&legend=top-left" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&legend=top-left" />
    <img alt="Star History Chart" src="https://api.star-history.com/image?repos=Miri-Labs/MoMo-Agent&type=date&legend=top-left" width="100%" />
  </picture>
</a>

---

### Acknowledgments

MoMo Agent builds upon outstanding open-source work from [DeepSeek SuperAgent](https://github.com/deepseek-ai/dsh-superagent-prototype), [MOSS-Transcribe-Diarize](https://huggingface.co/OpenMOSS-Team/MOSS-Transcribe-Diarize), [ReDimNet](https://github.com/IDRnD/ReDimNet), [Audio Spectrogram Transformer (MIT AST)](https://huggingface.co/MIT/ast-finetuned-audioset-10-10-0.4593), [Sherpa-ONNX](https://github.com/k2-fsa/sherpa-onnx), [SenseVoice](https://github.com/FunAudioLLM/SenseVoice), **X-ASR**, **FunASR-Nano**, [Silero VAD](https://github.com/snakers4/silero-vad), [libfvad](https://github.com/dpirch/libfvad), [Tailscale](https://github.com/tailscale/tailscale), and [Hermes Agent](https://github.com/NousResearch).

---

### License

MoMo Agent's original application source is licensed under **[AGPL-3.0-only](LICENSE)**. Third-party components and model weights retain their own licenses; the README device illustrations have separate noncommercial restrictions. See [NOTICE.md](NOTICE.md).

---

### Developer WeChat Group

For an invitation to the MoMo Agent developer group, add `18780170056` on WeChat. Include `MoMo` in your friend request.

### MoMo Agent Beta WeChat Group

Scan the QR code in WeChat to join (valid until December 19, 2026).

<p align="center">
  <img src="docs/assets/wechat-beta-group-qr.jpg" width="420" alt="WeChat QR code for the MoMo Agent beta group (MoMo Agent 内测群)." />
</p>
