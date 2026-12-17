import AVFAudio
import SwiftUI
import UniformTypeIdentifiers

private struct WindowShareButton: View {
    let share: VoiceWindowShare

    var body: some View {
        VStack(spacing: 8) {
            if let notice = share.notice {
                Text(notice).phoneText(.caption).foregroundStyle(MoMoPalette.muted)
            }
            if share.navigationGranted {
                Button("暂停操作", systemImage: "pause.circle.fill") { share.request("pause") }
                    .buttonStyle(.borderedProminent).buttonBorderShape(.capsule)
                    .tint(MoMoPalette.ink).foregroundStyle(MoMoPalette.canvas)
                    .disabled(share.busy)
                    .accessibilityIdentifier("assistant.liveVoice.pauseNavigation")
            }
            Button {
                share.request(share.sharedApp == nil ? "preview_display" : "revoke")
            } label: {
                if let app = share.sharedApp {
                    Label("停止共享 · \(app)", systemImage: "xmark.circle")
                } else {
                    Label("共享 Mac 整屏", systemImage: "display")
                }
            }
            .disabled(share.busy)
            .buttonStyle(.bordered).buttonBorderShape(.capsule)
            .tint(MoMoPalette.ink)
            .accessibilityIdentifier("assistant.liveVoice.window")
            .contextMenu {
                if share.sharedApp == nil {
                    Button("仅共享 Mac 当前窗口", systemImage: "macwindow") { share.request("preview") }
                }
            }
            .accessibilityAction(named: "仅共享 Mac 当前窗口") {
                if share.sharedApp == nil { share.request("preview") }
            }
        }
        .padding(.horizontal)
        .alert(share.preview?.scope == "display" ? "共享 Mac 整屏？" : "共享这个窗口？", isPresented: Binding(get: { share.preview != nil }, set: {
            if !$0 { share.preview = nil }
        }), presenting: share.preview) { _ in
            Button("仅查看") { share.request("allow") }
            Button("允许滚动与定位") { share.request("allow_navigation") }
            if share.preview?.scope == "display" {
                Button("允许连续浏览") { share.request("allow_browse") }
                Button("允许跨应用操作") { share.request("allow_computer") }
            }
            Button("取消", role: .cancel) {}
        } message: { target in
            if target.scope == "display" {
                Text("共享 2 分钟。整屏截图会按需发给自部署的 Qwen，包含其他应用和通知。跨应用模式下，每项任务确认一次后自动执行，可随时暂停。通话会保存到聊天。")
            } else {
                Text("\(target.app ?? "Mac") · \(target.title ?? "")\n共享 2 分钟，包含同窗口切换后的标签页。提问时会将标题和部分文字发送给语音模型，通话会保存到聊天。允许操作后，可说「往下翻一点」「找到路线图」或「停」。")
            }
        }
        .task(id: share.computerGranted) { await share.watchReviews() }
        .sheet(isPresented: Binding(get: { share.review != nil }, set: { _ in })) {
            if let prompt = share.review, let id = prompt.reviewID {
                VStack(spacing: 18) {
                    Text(prompt.task == nil ? "确认 Mac 操作" : "确认任务").font(.headline)
                    if let data = share.reviewImage, let image = UIImage(data: data) {
                        Image(uiImage: image).resizable().scaledToFit()
                            .accessibilityLabel("当前 Mac 画面")
                    }
                    ScrollView {
                        Text(verbatim: prompt.task ?? prompt.commands ?? "")
                            .font(prompt.task == nil ? .body.monospaced() : .body)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    if prompt.task != nil {
                        Text("确认后，MoMo 会自动执行这项任务，包括你明确要求的发送或提交。")
                            .font(.footnote).foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    HStack {
                        Button(prompt.task == nil ? "停止" : "取消任务", role: .destructive) { share.request("decline", requestID: id) }
                            .buttonStyle(.bordered)
                        Button(prompt.task == nil ? "允许这次操作" : "确认并执行") { share.request("approve", requestID: id) }
                            .buttonStyle(.borderedProminent).tint(MoMoPalette.ink)
                    }
                    .controlSize(.large).disabled(share.busy)
                }
                .padding()
                .presentationDetents([.medium, .large])
                .interactiveDismissDisabled()
            }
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
        switch session.phase {
        case .idle, .connecting: String(localized: "正在连接…")
        case .waiting: String(localized: "等待 MoMo 加入…")
        case .reconnecting: String(localized: "正在重连…")
        case .connected:
            session.agentSpeaking ? String(localized: "MoMo 正在说话") :
                (session.muted ? String(localized: "麦克风已静音") : String(localized: "正在听"))
        case .credentials(let message), .failed(let message): message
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
            if let share = session.windowShare, session.phase == .connected {
                WindowShareButton(share: share)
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
