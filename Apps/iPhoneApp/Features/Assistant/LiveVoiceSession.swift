import AVFAudio
import Observation
@preconcurrency import AgoraRtcKit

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

    func start(earphone: EarphoneCaptureRuntime?, stopPlayback: @escaping () async -> Void) {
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
            case .room(let existing): credentials = existing
            case .session(let access):
                call = (access, id)
                do {
                    credentials = try await access.start(id)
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
            let rtc = AgoraRtcEngineKit.sharedEngine(withAppId: credentials.appID, delegate: listener)
            engine = rtc
            let options = AgoraRtcChannelMediaOptions()
            options.channelProfile = .communication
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
            rtc.enableAudioVolumeIndication(300, smooth: 3, reportVad: false)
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
        if result == 0 { muted.toggle() } else { fail(code: Int(result)) }
    }

    func waitUntilClosed() async {
        await closing?.value
    }

    func end() {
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
        case .reconnecting:
            agentSpeaking = false
            phase = .reconnecting
        case .expired:
            fail(code: 109)
        case .error(let code):
            fail(code: code)
        }
    }
}

private enum VoiceEvent: Sendable {
    case joined, agent(Bool), speaking(Bool), reconnecting, expired, error(Int)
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

    func rtcEngine(_ engine: AgoraRtcEngineKit, didOfflineOfUid uid: UInt, reason: AgoraUserOfflineReason) {
        if uid == agentUID { deliver(.agent(false)) }
    }

    func rtcEngine(_ engine: AgoraRtcEngineKit, reportAudioVolumeIndicationOfSpeakers speakers: [AgoraRtcAudioVolumeInfo],
                   totalVolume: Int) {
        // The SDK reports local audio separately with uid 0.
        guard !speakers.contains(where: { $0.uid == 0 }) else { return }
        deliver(.speaking(speakers.contains { $0.uid == agentUID && $0.volume > 5 }))
    }

    func rtcEngineRequestToken(_ engine: AgoraRtcEngineKit) { deliver(.expired) }

    func rtcEngine(_ engine: AgoraRtcEngineKit, didOccurError code: AgoraErrorCode) {
        deliver(.error(code.rawValue))
    }
}
