import AVFAudio
import SwiftUI
import UniformTypeIdentifiers

private struct DiveModeButton: View {
    let session: LiveVoiceSession
    @State private var confirmEntry = false

    var body: some View {
        Button {
            if session.mode == .dive {
                session.toggleDive()
            } else {
                confirmEntry = true
            }
        } label: {
            if session.mode == .dive {
                Label("退出 Dive 模式", systemImage: "xmark.circle")
            } else {
                Label("Dive 模式", systemImage: "display")
            }
        }
        .buttonStyle(.bordered)
        .buttonBorderShape(.capsule)
        .tint(MoMoPalette.ink)
        .accessibilityIdentifier("assistant.liveVoice.dive")
        .alert("进入 Dive 模式？", isPresented: $confirmEntry) {
            Button("取消", role: .cancel) {}
            Button("允许并进入") { session.toggleDive() }
        } message: {
            Text("MoMo 将暂停语音回复，按你的指令直接操作 Mac，包括发送和提交。Mac 整屏画面会传给语音网关和自部署的 Qwen，可能包含其他应用和通知。退出后停止共享并恢复语音对话。")
        }
    }
}

struct LiveVoiceView: View {
    let session: LiveVoiceSession
    let start: () -> Void
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scenePhase
    @State private var importing = false
    @State private var importFailure: String?

    private var status: String {
        if session.switching {
            return session.mode == .dive ? String(localized: "正在进入 Dive 模式…") : String(localized: "正在恢复语音对话…")
        }
        switch session.phase {
        case .idle, .connecting: return String(localized: "正在连接…")
        case .waiting: return String(localized: "等待 MoMo 加入…")
        case .reconnecting: return String(localized: "正在重连…")
        case .connected:
            if session.mode == .dive {
                return session.muted ? String(localized: "Dive 模式 · 麦克风已静音") : String(localized: "Dive 模式 · 静默操作 Mac")
            }
            return session.agentSpeaking ? String(localized: "MoMo 正在说话") :
                (session.muted ? String(localized: "麦克风已静音") : String(localized: "正在听"))
        case .credentials(let message), .failed(let message): return message
        }
    }

    private var expression: PersonalAgentExpression {
        switch session.phase {
        case .idle, .connecting, .reconnecting: .connecting
        case .connected: session.agentSpeaking ? .speaking : (session.muted ? .present : .listening)
        case .waiting, .credentials: .present
        case .failed: .concerned
        }
    }

    private var canMute: Bool {
        session.phase == .waiting || session.phase == .connected || session.phase == .reconnecting
    }

    var body: some View {
        VStack(spacing: 0) {
            Spacer()
            VStack(spacing: 16) {
                PersonalAgentActor(size: 144, active: scenePhase == .active, greeting: 0, expression: expression)
                    .frame(width: 144, height: 144)
                    .accessibilityHidden(true)
                PhoneBrandWordmark(.momo, size: 29)
                Text(status).phoneText(.caption).foregroundStyle(MoMoPalette.muted)
                    .multilineTextAlignment(.center)
                    .accessibilityIdentifier("assistant.liveVoice.status")
                switch session.phase {
                case .credentials:
                    Button("导入入会凭据") { importing = true }
                        .buttonStyle(.bordered).buttonBorderShape(.capsule)
                case .failed:
                    Button("重试", action: start)
                        .buttonStyle(.bordered).buttonBorderShape(.capsule)
                default: EmptyView()
                }
            }
            .padding(.horizontal, 28)
            Spacer()
            if let notice = session.modeNotice, session.phase == .connected {
                Text(verbatim: notice).phoneText(.caption).foregroundStyle(MoMoPalette.muted)
                    .multilineTextAlignment(.center).padding(.horizontal)
            }
            if (session.mode == .dive || session.canEnterDive), session.phase == .connected {
                DiveModeButton(session: session)
                    .padding(.bottom, 24)
            }
            HStack(spacing: 26) {
                Button { session.toggleMute() } label: {
                    Image(systemName: session.muted ? "mic.slash.fill" : "mic.fill")
                        .frame(width: 60, height: 60)
                        .foregroundStyle(session.muted ? MoMoPalette.canvas : MoMoPalette.ink)
                        .background(session.muted ? MoMoPalette.ink : MoMoPalette.surface, in: Circle())
                }
                .disabled(!canMute)
                .opacity(canMute ? 1 : 0.45)
                .accessibilityLabel(session.muted ? "取消静音" : "静音")
                .accessibilityIdentifier("assistant.liveVoice.mute")
                Button {
                    session.end()
                    dismiss()
                } label: {
                    Image(systemName: "phone.down.fill")
                        .frame(width: 60, height: 60)
                        .foregroundStyle(.white).background(MoMoPalette.failure, in: Circle())
                }
                .accessibilityLabel("结束实时语音")
                .accessibilityIdentifier("assistant.liveVoice.end")
            }
            .font(.system(size: 23, weight: .medium))
            .buttonStyle(.plain)
            .padding(.bottom, 28)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(MoMoPalette.canvas.ignoresSafeArea())
        .tint(MoMoPalette.ink)
        .task { start() }
        .onDisappear { session.end() }
        .onChange(of: scenePhase) { _, phase in
            if phase == .background { session.end(); dismiss() }
        }
        .onReceive(NotificationCenter.default.publisher(for: AVAudioSession.interruptionNotification)) { event in
            if (event.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt) == AVAudioSession.InterruptionType.began.rawValue {
                session.end()
                dismiss()
            }
        }
        .fileImporter(isPresented: $importing, allowedContentTypes: [.json]) { result in
            do {
                try LiveVoiceCredentials.importFile(result.get())
                start()
            } catch let error as CocoaError where error.code == .userCancelled {
                return
            } catch {
                importFailure = error.localizedDescription
            }
        }
        .alert("无法导入入会凭据", isPresented: Binding(get: { importFailure != nil }, set: { if !$0 { importFailure = nil } })) {
            Button("好", role: .cancel) {}
        } message: { Text(importFailure ?? "") }
    }
}

private struct OpenMoMoVoiceCallKey: EnvironmentKey {
    static let defaultValue: (@MainActor @Sendable () -> Void)? = nil
}

extension EnvironmentValues {
    var openMoMoVoiceCall: (@MainActor @Sendable () -> Void)? {
        get { self[OpenMoMoVoiceCallKey.self] }
        set { self[OpenMoMoVoiceCallKey.self] = newValue }
    }
}

private struct VoicePresentation: Identifiable {
    let id = UUID()
    var invitation: LiveVoiceInvitation?
}

struct ForegroundVoiceCalls: ViewModifier {
    let runtime: PhoneRuntime
    let listening: Bool
    @State private var session = LiveVoiceSession()
    @State private var presentation: VoicePresentation?
    @State private var closing = false

    func body(content: Content) -> some View {
        content
            .environment(\.openMoMoVoiceCall, {
                guard presentation == nil, !closing else { return }
                presentation = VoicePresentation()
            })
            .task(id: listening && presentation == nil && !closing) {
                guard listening, presentation == nil, !closing else { return }
                await listen()
            }
            .fullScreenCover(item: $presentation, onDismiss: {
                session.end()
                closing = true
                Task {
                    await session.waitUntilClosed()
                    closing = false
                    await runtime.remoteAgent.store?.refresh(userInitiated: true)
                }
            }) { item in
                ForegroundVoiceWindow(invitation: item.invitation, session: session) {
                    session.start(earphone: runtime.earphone, client: runtime.remoteAgent.desktopClient,
                                  invitationID: item.invitation?.id) {
                        await runtime.playback.stop(deactivateImmediately: true)
                    }
                }
            }
    }

    private func listen() async {
        guard let configuration = try? LiveVoiceCredentials.load(), case .session(let access) = configuration else { return }
        var backoff = 1
        while !Task.isCancelled {
            do {
                let next = try await access.waitForInvitation()
                try Task.checkCancellation()
                if let next, next.expiresAt > Date().timeIntervalSince1970 {
                    guard presentation == nil, !closing else { return }
                    presentation = VoicePresentation(invitation: next)
                    return
                }
                backoff = 1
            } catch {
                do { try await Task.sleep(for: .seconds(backoff)) } catch { return }
                backoff = min(backoff * 2, 30)
            }
        }
    }
}

private struct ForegroundVoiceWindow: View {
    let invitation: LiveVoiceInvitation?
    let session: LiveVoiceSession
    let start: () -> Void
    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scenePhase
    @State private var answered = false
    @State private var declining = false
    @State private var declineError: String?

    var body: some View {
        if let invitation, !answered {
            IncomingVoiceView(reason: invitation.reason, error: declineError, declining: declining) {
                guard invitation.expiresAt > Date().timeIntervalSince1970 else {
                    dismiss()
                    return
                }
                answered = true
            } decline: {
                guard !declining else { return }
                declining = true
                Task {
                    defer { declining = false }
                    do {
                        guard case .session(let access) = try LiveVoiceCredentials.load() else {
                            throw LiveVoiceCredentials.Problem.invalid
                        }
                        try await access.ignore(invitation.id)
                        dismiss()
                    } catch { declineError = error.localizedDescription }
                }
            }
            .interactiveDismissDisabled()
            .onChange(of: scenePhase) { _, phase in
                if phase == .background { dismiss() }
            }
            .task {
                let remaining = max(0, invitation.expiresAt - Date().timeIntervalSince1970)
                do { try await Task.sleep(for: .seconds(remaining)) } catch { return }
                if !answered { dismiss() }
            }
        } else {
            LiveVoiceView(session: session, start: start)
        }
    }
}

private struct IncomingVoiceView: View {
    let reason: String
    let error: String?
    let declining: Bool
    let answer: () -> Void
    let decline: () -> Void
    @Environment(\.verticalSizeClass) private var verticalSize
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        let compact = verticalSize == .compact
        VStack(spacing: 0) {
            Spacer()
            VStack(spacing: compact ? 6 : 14) {
                PersonalAgentActor(size: compact ? 76 : 160, active: scenePhase == .active, greeting: 0, expression: .present)
                    .accessibilityHidden(true)
                PhoneBrandWordmark(.momo, size: compact ? 28 : 40)
                Text("语音来电").phoneText(.caption).foregroundStyle(MoMoPalette.muted)
                Text(verbatim: reason).font(.title3).multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(.horizontal, 28)
            Spacer()
            if let error {
                Text(verbatim: error).phoneText(.caption).padding(.horizontal).padding(.bottom, 8)
            }
            HStack {
                callButton("拒接", icon: "phone.down.fill", color: Color(uiColor: .systemRed),
                           identifier: "assistant.voiceInvite.ignore", action: decline)
                Spacer()
                callButton("接听", icon: "phone.fill", color: Color(uiColor: .systemGreen),
                           identifier: "assistant.voiceInvite.accept", action: answer)
            }
            .frame(maxWidth: 276)
            .padding(.horizontal, 40)
            .padding(.bottom, compact ? 8 : 32)
            .disabled(declining)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .foregroundStyle(MoMoPalette.ink)
        .background(MoMoPalette.canvas.ignoresSafeArea())
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("assistant.voiceInvite")
    }

    private func callButton(_ title: LocalizedStringKey, icon: String, color: Color,
                            identifier: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            VStack(spacing: 8) {
                Image(systemName: icon)
                    .font(.system(size: 28, weight: .semibold))
                    .foregroundStyle(.white)
                    .frame(width: 70, height: 70)
                    .background(color, in: Circle())
                Text(title).phoneText(.body)
            }
        }
        .buttonStyle(.plain)
        .accessibilityLabel(Text(title))
        .accessibilityIdentifier(identifier)
    }
}
