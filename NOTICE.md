# Licensing and third-party notices

Copyright (c) 2026 Miri-Labs and MoMo Agent contributors.

MoMo Agent's original application source is licensed under the GNU Affero General Public License, version 3 only (`AGPL-3.0-only`). See [LICENSE](LICENSE) for the full terms. This notice does not replace the licenses or copyright notices of third-party components.

## Third-party components

Keep the license and attribution files supplied with each component when redistributing it. In particular:

- [Bible Strong Avatar Lab](Vendor/BibleStrongAvatar/README.md), by Stéphane Montlouis-Calixte: [AGPL-3.0-only](Vendor/BibleStrongAvatar/upstream/LICENSE). MoMo integrates the procedural avatar engine; its source and build instructions are included.
- SuperAgent (`dsh-superagent-prototype`), by DeepSeek Harness Team and contributors: [MIT](Vendor/SuperAgent/LICENSE).
- Portions of keyless web search and Codex/Anthropic OAuth transport helpers were originally adapted from Hermes Agent (Nous Research and contributors, MIT License).
- TailscaleKit, by Tailscale and contributors: [BSD-3-Clause](Vendor/TailscaleKit/LICENSE).
- MOSS-Transcribe-Diarize (`OpenMOSS-Team/MOSS-Transcribe-Diarize`), by OpenMOSS Team: Apache-2.0. Converted to Apple Core ML on Mac for joint ASR and speaker diarization.
- ReDimNet2+ (`lab260/redimnet2-plus`), by Lab260: MIT. Converted to Apple Core ML on Mac for 192-d speaker voiceprint embeddings.
- Silero VAD (`snakers4/silero-vad`), by Silero Team: MIT. Converted to Apple Core ML on Mac for speech endpointing.
- Legacy speech libraries and downloaded model weights have their own licenses. See [speech dependencies](Native/SpeechVendor/README.md), their manifests, and the license notices bundled with the distributions. The project license does not relicense model weights.
- WebRTC and other bundled dependencies retain their accompanying license and notice files.
- The iPhone live voice feature uses [Shengwang's iOS audio RTC SDK](https://github.com/Shengwang-Lab/ShengwangAudio_iOS). Its binary frameworks are distributed by Shengwang.

## Artwork and marks

The device illustrations in the two READMEs include third-party models under CC BY 4.0 and **CC BY-NC 4.0**. Their images are not covered by the application's AGPL license; see the [model credits and restrictions](docs/design/devices/README.md). In particular, obtain separate permission or replace the watch imagery before commercial use of those illustrations. Other third-party reference imagery retains its original rights and attribution.

No license to third-party trademarks or endorsement by their owners is implied.

The Chinese feedback cues and attribution prompt in [voice_feedback.py](Apps/MacApp/Context/voice_feedback.py) are adapted from [VoiceMem](https://github.com/xzf-thu/VoiceMem), version 0.2.3, `voicemem/rightbrain/brain.py`, under [Apache-2.0](Vendor/VoiceMem/LICENSE). MoMo Agent adapts the scope, evidence validation and output categories for post-call evaluation.
