import AVFAudio
import MoMoAgentClient
import Observation
import OSLog
@preconcurrency import AgoraRtcKit

@MainActor @Observable
final class VoiceWindowShare {
    private let client: AgentClient
    private let access: LiveVoiceAccess
    private let call: UUID
    private let proof: String
    private var revision = UUID()
    private(set) var sharedApp: String?
    private(set) var navigationGranted = false
    private(set) var busy = false
    private(set) var notice: String?
    var preview: VoiceWindowReply?
    private(set) var computerGranted = false
    @ObservationIgnored private var keepAlive: Task<Void, Never>?
    @ObservationIgnored private var preparing: Task<Void, Never>?
    @ObservationIgnored private var lastSpeech: ContinuousClock.Instant?
    @ObservationIgnored private var speaking = false

    init(client: AgentClient, access: LiveVoiceAccess, call: UUID, proof: String) {
        self.client = client
        self.access = access
        self.call = call
        self.proof = proof
    }

    private func signal(_ event: String) {
        let token = revision
        let previous = preparing
        preparing = Task { [access, call, proof] in
            await previous?.value
            guard !Task.isCancelled else { return }
            // Losing a hint leaves normal on-demand capture available.
            _ = try? await access.observation(call, revision: token, proof: proof, event: event)
        }
    }

    func localSpeech(_ voiced: Bool) {
        guard computerGranted, !busy else { return }
        if voiced {
            lastSpeech = .now
            if !speaking {
                speaking = true
                signal("heard")
            }
        } else if speaking, let lastSpeech, lastSpeech.duration(to: .now) >= .milliseconds(300) {
            speaking = false
            signal("end")
        }
    }

    func resetSpeech() {
        speaking = false
        lastSpeech = nil
    }

    private func clearObservation() {
        resetSpeech()
        guard computerGranted else { return }
        preparing?.cancel()
        preparing = nil
        signal("clear")
    }

    private func maintainShare(leaseSeconds: Int?) {
        keepAlive?.cancel()
        let token = revision
        let lifetime = Duration.seconds(leaseSeconds ?? 120)
        keepAlive = Task { [weak self, client, call, proof] in
            var deadline = ContinuousClock.now.advanced(by: lifetime)
            while !Task.isCancelled, self?.revision == token, self?.sharedApp != nil {
                let checkingComputer = self?.computerGranted == true
                let next = ContinuousClock.now.advanced(by: .seconds(checkingComputer ? 5 : 30))
                do { try await Task.sleep(until: min(next, deadline), clock: .continuous) } catch { return }
                guard let self, token == revision, !Task.isCancelled else { return }
                if .now >= deadline {
                    endShare(String(localized: "本次共享已到期"))
                    return
                }
                // Older Macs only support the original fixed grant.
                guard leaseSeconds != nil || computerGranted else { continue }
                let sent = ContinuousClock.now
                do {
                    let action = leaseSeconds == nil ? "computer_status" : "share_heartbeat"
                    let reply = try await client.voiceWindow(call: call, proof: proof, revision: token, action: action)
                    guard token == revision, !Task.isCancelled else { return }
                    if reply.status == "private" {
                        endShare(String(localized: "本次共享已结束"))
                        return
                    }
                    guard ["active", "paused", "shared_navigation"].contains(reply.status) else { continue }
                    if leaseSeconds != nil { deadline = sent.advanced(by: lifetime) }
                    if reply.status == "paused", navigationGranted {
                        clearObservation()
                        computerGranted = false
                        navigationGranted = false
                        notice = String(localized: "电脑操作已停止")
                    }
                } catch {
                    if Task.isCancelled { return }
                }
            }
        }
    }

    private func endShare(_ message: String? = nil) {
        keepAlive?.cancel()
        keepAlive = nil
        clearObservation()
        sharedApp = nil
        computerGranted = false
        navigationGranted = false
        notice = message
    }

    func request(_ action: String) {
        guard !busy else { return }
        if action == "pause" || action == "revoke" { clearObservation() }
        if action == "revoke" { keepAlive?.cancel() }
        if action == "preview" || action == "preview_display" { revision = UUID() }
        let token = revision
        busy = true
        notice = nil
        Task {
            defer { if token == revision { busy = false } }
            do {
                let reply = try await client.voiceWindow(call: call, proof: proof, revision: token, action: action)
                guard token == revision else { return }
                switch reply.status {
                case "preview": preview = reply
                case "shared", "shared_navigation", "shared_direct":
                    navigationGranted = reply.status != "shared"
                    computerGranted = reply.status == "shared_direct"
                    if computerGranted { signal("ready") }
                    sharedApp = reply.app ?? "Mac"
                    maintainShare(leaseSeconds: reply.leaseSeconds)
                case "paused":
                    computerGranted = false
                    navigationGranted = false
                    notice = String(localized: "已暂停操作。重新共享可再次授权。")
                case "private":
                    endShare()
                case "permission": notice = String(localized: "请在 Mac 上为 MoMo Agent 开启辅助功能权限")
                case "busy": notice = String(localized: "电脑正在被操作，请稍后重试")
                case "screen_permission": notice = String(localized: "请在 Mac 上为 MoMo Agent 开启屏幕录制权限")
                case "locked": notice = String(localized: "请先解锁 Mac")
                case "window_changed": notice = String(localized: "当前窗口不可用，点「共享 Mac 整屏」可直接共享屏幕")
                default: notice = String(localized: "窗口授权已过期，请重新选择")
                }
            } catch {
                guard token == revision else { return }
                if action.hasPrefix("allow") {
                    sharedApp = "Mac"
                    busy = false
                    request("revoke")
                }
                notice = sharedApp == nil ? String(localized: "暂时连不到已配对的 Mac") :
                    String(localized: "共享状态尚未确认，请停止共享或挂断")
            }
        }
    }

    func close() {
        let shouldRevoke = sharedApp != nil || busy
        endShare()
        let token = revision
        revision = UUID()
        guard shouldRevoke else { return }
        Task { _ = try? await client.voiceWindow(call: call, proof: proof, revision: token, action: "revoke") }
    }
}

@MainActor @Observable
final class LiveVoiceSession {
    // Agora owns one process-wide engine. A newly presented window must wait for its predecessor.
    private static var teardown: Task<Void, Never>?
    enum Phase: Equatable {
        case idle, connecting, waiting, connected, reconnecting, credentials(String), failed(String)
    }

    private(set) var phase: Phase = .idle
    private(set) var muted = false
    private(set) var agentSpeaking = false
    @ObservationIgnored private var engine: AgoraRtcEngineKit?
    @ObservationIgnored private var delegate: VoiceDelegate?
    @ObservationIgnored private var generation = UUID()
    @ObservationIgnored private var prepare: Task<Void, Never>?
    @ObservationIgnored private var releaseAudio: (() -> Void)?
    @ObservationIgnored private var agentPresent = false
    @ObservationIgnored private var call: (access: LiveVoiceAccess, id: UUID)?
    @ObservationIgnored private var closing: Task<Void, Never>?
    @ObservationIgnored private var deadline: Task<Void, Never>?
    @ObservationIgnored private var journal: PhoneVoiceJournal?

    private(set) var windowShare: VoiceWindowShare?

    func start(earphone: EarphoneCaptureRuntime?, client: AgentClient? = nil, invitationID: UUID? = nil, stopPlayback: @escaping () async -> Void) {
        end()
        let previous = prepare
        let lastClose = closing
        let id = generation
        phase = .connecting
        prepare = Task { [weak self] in
            await previous?.value
            await Self.teardown?.value
            await lastClose?.value
            guard let self, generation == id, !Task.isCancelled else { return }
            let configuration: LiveVoiceCredentials.Configuration
            do {
                configuration = try LiveVoiceCredentials.load()
            } catch {
                phase = .credentials(error.localizedDescription)
                return
            }
            let permitted = await AVAudioApplication.requestRecordPermission()
            guard generation == id, !Task.isCancelled else { return }
            guard permitted else {
                phase = .failed(String(localized: "请在系统设置中允许 MoMo Agent 使用麦克风。"))
                return
            }
            let credentials: LiveVoiceCredentials
            switch configuration {
            case .room(let existing):
                guard invitationID == nil else {
                    phase = .failed(String(localized: "来电需要托管语音连接。"))
                    return
                }
                credentials = existing
            case .session(let access):
                call = (access, id)
                journal = PhoneVoiceJournal(id: id)
                let retainAudio = UserDefaults.standard.bool(forKey: LiveVoiceCredentials.retainAudioPreference)
                journal?.event("session_requested", ["retain_audio": retainAudio])
                do {
                    credentials = try await access.start(id, retainAudio: retainAudio, invitationID: invitationID)
                    if generation == id, let proof = credentials.windowProof, let client {
                        windowShare = VoiceWindowShare(client: client, access: access, call: id, proof: proof)
                    }
                    if generation == id {
                        journal?.wantsAudio = retainAudio && credentials.retainAudio == true
                    }
                } catch {
                    guard generation == id else { return }
                    end()
                    phase = error is LiveVoiceCredentials.Problem ? .credentials(error.localizedDescription) : .failed(error.localizedDescription)
                    return
                }
            }
            guard generation == id, !Task.isCancelled else { return }
            await stopPlayback()
            guard generation == id, !Task.isCancelled else { return }
            await earphone?.yieldAudioSession()
            guard generation == id, !Task.isCancelled else {
                earphone?.reclaimAudioSession()
                return
            }
            releaseAudio = { earphone?.reclaimAudioSession() }
            let listener = VoiceDelegate(agentUID: credentials.agentUID) { [weak self] event in
                Task { @MainActor in
                    guard let self, self.generation == id else { return }
                    self.receive(event)
                }
            }
            delegate = listener
            let config = AgoraRtcEngineConfig()
            config.appId = credentials.appID
            config.channelProfile = .communication
            config.audioScenario = .aiClient
            let rtc = AgoraRtcEngineKit.sharedEngine(with: config, delegate: listener)
            engine = rtc
            let options = AgoraRtcChannelMediaOptions()
            options.channelProfile = config.channelProfile
            options.clientRoleType = .broadcaster
            options.publishMicrophoneTrack = true
            options.publishCameraTrack = false
            options.autoSubscribeAudio = true
            options.autoSubscribeVideo = false
            rtc.enableAudio()
            rtc.setDefaultAudioRouteToSpeakerphone(true)
            let subscribe = rtc.setSubscribeAudioAllowlist([NSNumber(value: credentials.agentUID)])
            guard subscribe == 0 else {
                fail(code: Int(subscribe))
                return
            }
            rtc.enableAudioVolumeIndication(150, smooth: 3, reportVad: true)
            let result = rtc.joinChannel(byToken: credentials.token, channelId: credentials.channel,
                                         uid: credentials.uid, mediaOptions: options)
            if result != 0 { fail(code: Int(result)); return }
            deadline = Task { [weak self] in
                try? await Task.sleep(for: .seconds(35))
                guard !Task.isCancelled, let self, self.generation == id, self.phase != .connected else { return }
                self.end()
                self.phase = .failed(String(localized: "MoMo 未能加入通话，请重试。"))
            }
        }
    }

    func toggleMute() {
        guard let engine else { return }
        let result = engine.muteLocalAudioStream(!muted)
        if result == 0 {
            muted.toggle()
            windowShare?.resetSpeech()
        } else { fail(code: Int(result)) }
    }

    func waitUntilClosed() async {
        await closing?.value
    }

    func end() {
        windowShare?.close()
        windowShare = nil
        generation = UUID()
        prepare?.cancel()
        deadline?.cancel()
        deadline = nil
        if let call {
            self.call = nil
            closing = Task {
                // A lost stop can be retried with the same ID; Agora also expires empty rooms.
                do { try await call.access.stop(call.id) }
                catch {
                    try? await Task.sleep(for: .seconds(1))
                    try? await call.access.stop(call.id)
                }
            }
        }
        if let engine {
            journal?.finishRecording(engine)
            engine.leaveChannel(nil)
            self.engine = nil
            let reclaim = releaseAudio
            releaseAudio = nil
            Self.teardown = Task {
                await withCheckedContinuation { (finished: CheckedContinuation<Void, Never>) in
                    DispatchQueue.global(qos: .userInitiated).async {
                        AgoraRtcEngineKit.destroy { finished.resume() }
                    }
                }
                reclaim?()
            }
        }
        delegate = nil
        journal?.event("session_closed")
        journal = nil
        releaseAudio?()
        releaseAudio = nil
        agentPresent = false
        agentSpeaking = false
        muted = false
        phase = .idle
    }

    private func fail(code: Int) {
        end()
        if [101, 109, 110].contains(abs(code)) {
            phase = .credentials(String(localized: "入会凭据失效，请导入新的凭据。"))
        } else {
            phase = .failed(String(localized: "语音连接失败（\(code)），请重试。"))
        }
    }

    private func receive(_ event: VoiceEvent) {
        switch event {
        case .joined:
            phase = agentPresent ? .connected : .waiting
        case .didJoinChannel:
            journal?.event("rtc_joined")
            if let engine { journal?.startRecording(engine) }
        case let .remoteAudio(state, reason, elapsed):
            journal?.event("remote_audio", ["state": state, "reason": reason, "rtc_elapsed_ms": elapsed])
        case .agent(let present):
            agentPresent = present
            agentSpeaking = false
            if present { deadline?.cancel() }
            if !present, call != nil {
                end()
                phase = .failed(String(localized: "MoMo 已离开通话。"))
                return
            }
            if phase != .reconnecting { phase = present ? .connected : .waiting }
        case .speaking(let speaking):
            if phase == .connected, agentSpeaking != speaking { agentSpeaking = speaking }
        case .localSpeech(let voiced):
            if phase == .connected, !muted { windowShare?.localSpeech(voiced) }
        case .reconnecting:
            windowShare?.resetSpeech()
            agentSpeaking = false
            phase = .reconnecting
        case .expired:
            fail(code: 109)
        case .error(let code):
            journal?.event("rtc_error", ["code": code])
            fail(code: code)
        }
    }
}

private enum VoiceEvent: Sendable {
    case joined, agent(Bool), speaking(Bool), localSpeech(Bool), reconnecting, expired, error(Int)
    case didJoinChannel, remoteAudio(UInt, UInt, Int)
}

private final class VoiceDelegate: NSObject, AgoraRtcEngineDelegate {
    let agentUID: UInt
    let deliver: @Sendable (VoiceEvent) -> Void

    init(agentUID: UInt, deliver: @escaping @Sendable (VoiceEvent) -> Void) {
        self.agentUID = agentUID
        self.deliver = deliver
    }

    func rtcEngine(_ engine: AgoraRtcEngineKit, connectionChangedTo state: AgoraConnectionState,
                   reason: AgoraConnectionChangedReason) {
        switch state {
        case .connected: deliver(.joined)
        case .reconnecting: deliver(.reconnecting)
        case .failed:
            switch reason {
            case .reasonInvalidAppId, .reasonInvalidChannelName, .reasonInvalidToken, .reasonTokenExpired:
                deliver(.expired)
            default: deliver(.error(reason.rawValue))
            }
        default: break
        }
    }

    func rtcEngine(_ engine: AgoraRtcEngineKit, didJoinedOfUid uid: UInt, elapsed: Int) {
        if uid == agentUID { deliver(.agent(true)) }
    }

    func rtcEngine(_ engine: AgoraRtcEngineKit, didJoinChannel channel: String, withUid uid: UInt, elapsed: Int) {
        deliver(.didJoinChannel)
    }

    func rtcEngine(_ engine: AgoraRtcEngineKit, remoteAudioStateChangedOfUid uid: UInt,
                   state: AgoraAudioRemoteState, reason: AgoraAudioRemoteReason, elapsed: Int) {
        if uid == agentUID { deliver(.remoteAudio(state.rawValue, reason.rawValue, elapsed)) }
    }

    func rtcEngine(_ engine: AgoraRtcEngineKit, didOfflineOfUid uid: UInt, reason: AgoraUserOfflineReason) {
        if uid == agentUID { deliver(.agent(false)) }
    }

    func rtcEngine(_ engine: AgoraRtcEngineKit, reportAudioVolumeIndicationOfSpeakers speakers: [AgoraRtcAudioVolumeInfo],
                   totalVolume: Int) {
        // The SDK reports local audio separately with uid 0.
        if let local = speakers.first(where: { $0.uid == 0 }) {
            deliver(.localSpeech(local.vad == 1))
            return
        }
        deliver(.speaking(speakers.contains { $0.uid == agentUID && $0.volume > 5 }))
    }

    func rtcEngineRequestToken(_ engine: AgoraRtcEngineKit) { deliver(.expired) }

    func rtcEngine(_ engine: AgoraRtcEngineKit, didOccurError code: AgoraErrorCode) {
        deliver(.error(code.rawValue))
    }
}

/// The gateway writes its side of the same call using the same UUID and Unix milliseconds.
private final class PhoneVoiceJournal {
    private static let logger = Logger(subsystem: "MoMoAgent", category: "LiveVoiceDiagnostics")
    private let folder: URL
    private let handle: FileHandle
    var wantsAudio = false
    private var recording = false

    init?(id: UUID) {
        do {
            var folder = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                                     appropriateFor: nil, create: true)
                .appendingPathComponent("MoMoAgent/LiveVoice/diagnostics/\(id.uuidString.lowercased())", isDirectory: true)
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true,
                                                    attributes: [.protectionKey: FileProtectionType.complete])
            var values = URLResourceValues()
            values.isExcludedFromBackup = true
            try folder.setResourceValues(values)
            let file = folder.appendingPathComponent("iphone.jsonl")
            try Data().write(to: file, options: [.withoutOverwriting, .completeFileProtection])
            self.folder = folder
            handle = try FileHandle(forWritingTo: file)
        } catch {
            Self.logger.error("Could not open call diagnostics: \(error.localizedDescription)")
            return nil
        }
    }

    func event(_ name: String, _ fields: [String: Any] = [:]) {
        var row = fields
        row["ts_ms"] = Int64(Date().timeIntervalSince1970 * 1000)
        row["event"] = name
        row["call_id"] = folder.lastPathComponent
        do {
            var line = try JSONSerialization.data(withJSONObject: row)
            line.append(0x0A)
            try handle.write(contentsOf: line)
        } catch {
            Self.logger.error("Could not write call diagnostics: \(error.localizedDescription)")
        }
    }

    func startRecording(_ engine: AgoraRtcEngineKit) {
        guard wantsAudio, !recording else { return }
        let config = AgoraAudioRecordingConfiguration()
        config.filePath = folder.appendingPathComponent("iphone-received.wav").path
        config.fileRecordOption = .playback
        config.sampleRate = 48_000
        config.recordingChannel = 1
        let code = engine.startAudioRecording(withConfig: config)
        recording = code == 0
        event("playback_record_start", ["sdk_code": code, "sample_rate_hz": 48_000])
    }

    func finishRecording(_ engine: AgoraRtcEngineKit) {
        guard recording else { return }
        event("playback_record_stop", ["sdk_code": engine.stopAudioRecording()])
        recording = false
    }
}
