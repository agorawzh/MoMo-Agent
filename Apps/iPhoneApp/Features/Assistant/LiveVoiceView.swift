import AVFAudio
import SwiftUI
import UniformTypeIdentifiers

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
