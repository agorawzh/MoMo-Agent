import AVFAudio
import MoMoAgentClient
import Observation
import OSLog
@preconcurrency import AgoraRtcKit

@MainActor
final class VoiceWindowShare {
    typealias Control = @MainActor (String, UUID) async throws -> VoiceWindowReply
    typealias ObservationSignal = @MainActor (String, UUID) async throws -> Void
    private let control: Control
    private let observation: ObservationSignal
    private let revision = UUID()
    private var closed = false
    private var granted = false
    private var requestedControl = false
    private var keepAlive: Task<Void, Never>?
    private var preparing: Task<Void, Never>?
    private var lastSpeech: ContinuousClock.Instant?
    private var speaking = false

    init(control: @escaping Control, observation: @escaping ObservationSignal) {
        self.control = control
        self.observation = observation
    }

    convenience init(client: AgentClient, access: LiveVoiceAccess, call: UUID, proof: String) {
        self.init(control: { action, revision in
            try await client.voiceWindow(call: call, proof: proof, revision: revision, action: action)
        }, observation: { event, revision in
            try await access.observation(call, revision: revision, proof: proof, event: event)
        })
    }

    private func signal(_ event: String) {
        let token = revision
        let previous = preparing
        preparing = Task { [observation] in
            await previous?.value
            guard !Task.isCancelled else { return }
            // Losing a hint leaves normal on-demand capture available.
            try? await observation(event, token)
        }
    }

    func localSpeech(_ voiced: Bool) {
        guard granted, !closed else { return }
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

    func authorize(onLoss: @escaping @MainActor (String) -> Void) async throws {
        let preview = try await control("preview_display", revision)
        guard !closed, !Task.isCancelled else { throw CancellationError() }
        guard preview.status == "preview", preview.scope == "display" else { throw problem(preview.status) }
        requestedControl = true
        let reply = try await control("allow_computer_direct", revision)
        guard !closed, !Task.isCancelled else {
            _ = await revoke()
            throw CancellationError()
        }
        guard reply.status == "shared_direct" else { throw problem(reply.status) }
        granted = true
        signal("ready")
        let lifetime = Duration.seconds(reply.leaseSeconds ?? 120)
        let action = reply.leaseSeconds == nil ? "computer_status" : "share_heartbeat"
        keepAlive = Task { [weak self, control, revision] in
            var deadline = ContinuousClock.now.advanced(by: lifetime)
            while !Task.isCancelled {
                do {
                    try await Task.sleep(until: min(ContinuousClock.now.advanced(by: .seconds(5)), deadline), clock: .continuous)
                    guard self?.closed == false, !Task.isCancelled else { return }
                    let sent = ContinuousClock.now
                    guard sent < deadline else { break }
                    let status = try await control(action, revision)
                    guard self?.closed == false, !Task.isCancelled else { return }
                    guard status.status == "active" else { break }
                    if action == "share_heartbeat" { deadline = sent.advanced(by: lifetime) }
                } catch {
                    if Task.isCancelled { return }
                    if ContinuousClock.now >= deadline { break }
                }
            }
            if self?.closed == false, !Task.isCancelled {
                onLoss(String(localized: "Mac 操作权限已结束，已退出 Dive 模式。"))
            }
        }
    }

    private func problem(_ status: String) -> NSError {
        let message: String
        switch status {
        case "permission": message = String(localized: "请在 Mac 上为 MoMo Agent 开启辅助功能权限")
        case "screen_permission": message = String(localized: "请在 Mac 上为 MoMo Agent 开启屏幕录制权限")
        case "busy": message = String(localized: "电脑正在被操作，请稍后重试")
        case "locked": message = String(localized: "请先解锁 Mac")
        default: message = String(localized: "暂时无法进入 Dive 模式，请检查 Mac 连接。")
        }
        return NSError(domain: "MoMoLiveVoice", code: 409, userInfo: [NSLocalizedDescriptionKey: message])
    }

    private func revoke() async -> Bool {
        do {
            let reply = try await control("revoke", revision)
            return reply.status == "private"
        } catch {
            return false
        }
    }

    func close() -> Task<Bool, Never> {
        closed = true
        keepAlive?.cancel()
        preparing?.cancel()
        resetSpeech()
        if granted { signal("clear") }
        return Task {
            let confirmed = await revoke()
            return confirmed || !requestedControl
        }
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
    @ObservationIgnored private var closing: Task<Bool, Never>?
    @ObservationIgnored private var deadline: Task<Void, Never>?
    @ObservationIgnored private var journal: PhoneVoiceJournal?

    @ObservationIgnored private var windowShare: VoiceWindowShare?
    @ObservationIgnored private var desktopClient: AgentClient?
    @ObservationIgnored private var retainAudio = false
    private(set) var mode = LiveVoiceMode.convai
    private(set) var switching = false
    private(set) var canEnterDive = false
    private(set) var modeNotice: String?

    func start(earphone: EarphoneCaptureRuntime?, client: AgentClient? = nil, invitationID: UUID? = nil, stopPlayback: @escaping () async -> Void) {
        end()
        let previous = prepare
        let lastClose = closing
        let id = generation
        phase = .connecting
        prepare = Task { [weak self] in
            await previous?.value
            await Self.teardown?.value
            _ = await lastClose?.value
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
                retainAudio = UserDefaults.standard.bool(forKey: LiveVoiceCredentials.retainAudioPreference)
                journal?.event("session_requested", ["retain_audio": retainAudio])
                do {
                    credentials = try await access.start(id, retainAudio: retainAudio, invitationID: invitationID, mode: .convai)
                    if generation == id {
                        desktopClient = client
                        canEnterDive = client != nil && credentials.diveAvailable == true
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
            join(credentials, id: id)
        }
    }

    func toggleDive() {
        guard phase == .connected, !switching, mode == .dive || canEnterDive else { return }
        changeMode(to: mode == .convai ? .dive : .convai)
    }

    private func changeMode(to next: LiveVoiceMode, notice: String? = nil) {
        guard let access = call?.access, let client = desktopClient else { return }
        closeLeg(keepAudio: true)
        let id = generation
        let stopped = closing
        phase = .connecting
        switching = true
        mode = next
        modeNotice = notice
        prepare = Task { [weak self] in
            await Self.teardown?.value
            let closed = await stopped?.value
            guard let self, self.generation == id, !Task.isCancelled else { return }
            guard closed == true else {
                end()
                phase = .failed(String(localized: "未能确认上一段通话已结束，请重试。"))
                return
            }
            call = (access, id)
            journal = PhoneVoiceJournal(id: id)
            journal?.event("session_requested", ["mode": next.rawValue, "retain_audio": retainAudio])
            do {
                let credentials = try await access.start(id, retainAudio: retainAudio, mode: next)
                guard generation == id, !Task.isCancelled else { return }
                journal?.wantsAudio = retainAudio && credentials.retainAudio == true
                canEnterDive = credentials.diveAvailable == true
                if next == .dive {
                    guard let proof = credentials.windowProof else { throw LiveVoiceCredentials.Problem.diveUnavailable }
                    let share = VoiceWindowShare(client: client, access: access, call: id, proof: proof)
                    windowShare = share
                    try await share.authorize { [weak self] message in
                        guard let self, self.generation == id else { return }
                        self.changeMode(to: .convai, notice: message)
                    }
                    guard generation == id, !Task.isCancelled else { return }
                }
                join(credentials, id: id)
            } catch {
                guard generation == id, !Task.isCancelled else { return }
                if next == .dive {
                    changeMode(to: .convai, notice: error.localizedDescription)
                } else {
                    end()
                    phase = .failed(error.localizedDescription)
                }
            }
        }
    }

    private func join(_ credentials: LiveVoiceCredentials, id: UUID) {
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
        options.publishMicrophoneTrack = !muted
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
            self.connectionFailed(String(localized: "MoMo 未能加入通话，请重试。"))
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
        _ = await closing?.value
    }

    func end() {
        closeLeg(keepAudio: false)
        desktopClient = nil
        canEnterDive = false
        mode = .convai
        switching = false
        modeNotice = nil
        muted = false
        phase = .idle
    }

    private func closeLeg(keepAudio: Bool) {
        let revocation = windowShare?.close()
        windowShare = nil
        generation = UUID()
        prepare?.cancel()
        deadline?.cancel()
        deadline = nil
        if let call {
            self.call = nil
            closing = Task {
                let desktopClosed: Bool
                // A lost stop can be retried with the same ID; Agora also expires empty rooms.
                do { desktopClosed = try await call.access.stop(call.id) }
                catch {
                    try? await Task.sleep(for: .seconds(1))
                    do { desktopClosed = try await call.access.stop(call.id) }
                    catch { return false }
                }
                if desktopClosed { return true }
                return await revocation?.value ?? true
            }
        }
        if let engine {
            journal?.finishRecording(engine)
            engine.leaveChannel(nil)
            self.engine = nil
            let reclaim = keepAudio ? nil : releaseAudio
            if !keepAudio { releaseAudio = nil }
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
        if !keepAudio {
            releaseAudio?()
            releaseAudio = nil
        }
        agentPresent = false
        agentSpeaking = false
    }

    private func connectionFailed(_ message: String) {
        if mode == .dive, call != nil {
            changeMode(to: .convai, notice: message)
        } else {
            end()
            phase = .failed(message)
        }
    }

    private func fail(code: Int) {
        if mode == .dive {
            connectionFailed(String(localized: "Dive 连接中断，已退出操作模式。"))
            return
        }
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
            if agentPresent { switching = false }
        case .didJoinChannel:
            journal?.event("rtc_joined")
            if let engine { journal?.startRecording(engine) }
        case let .remoteAudio(state, reason, elapsed):
            journal?.event("remote_audio", ["state": state, "reason": reason, "rtc_elapsed_ms": elapsed])
        case .agent(let present):
            agentPresent = present
            agentSpeaking = false
            if present { deadline?.cancel(); switching = false }
            if !present, call != nil {
                connectionFailed(String(localized: "MoMo 已离开通话。"))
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
