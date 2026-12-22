import SwiftUI
import UIKit
import MoMoArchive
import MoMoContracts
import MoMoAgentClient

struct SettingsView: View {
    let archive: ArchiveStore
    let remoteAgent: PhoneRemoteAgent
    var uploader: AudioUploadCoordinator? = nil
    let speechSettings: PhoneSpeechSettings
    var illustrations: LifeIllustrationStore? = nil
    var earphone: EarphoneCaptureRuntime? = nil
    var updater: PhoneUpdater? = nil
    var onSpeakersChanged: (() async -> Void)? = nil
    var onBeforePreviewPlayback: (() async -> Void)? = nil
    @State private var versionTapCount = 0
    @State private var previewingWelcome = false
    @AppStorage(LiveVoiceCredentials.retainAudioPreference) private var retainVoiceAudio = false

    private var macSpeechRowValue: String {
        if remoteAgent.backendDataClient == nil { return String(localized: "未连接") }
        if uploader?.macStatus?.settings.paused == true { return String(localized: "已暂停") }
        return remoteAgent.connectionManager.state.label
    }

    private var hasPhoneContextSources: Bool {
        remoteAgent.deviceTelemetry != nil
            || remoteAgent.health != nil
            || remoteAgent.sources != nil
            || remoteAgent.sourcesFailure != nil
    }

    private var phoneContextRowValue: String {
        var enabledCount = 0
        if remoteAgent.deviceTelemetry?.enabled == true { enabledCount += 1 }
        if remoteAgent.health?.enabled == true { enabledCount += 1 }
        if let sources = remoteAgent.sources {
            enabledCount += PhoneSourceKind.allCases.filter { sources.preference($0).enabled }.count
        }
        return enabledCount > 0 ? String(localized: "已开启 \(enabledCount) 项") : String(localized: "未开启")
    }

    private var macConnectionRowValue: String {
        guard remoteAgent.connection != nil else { return String(localized: "尚未配对") }
        return remoteAgent.connectionManager.state == .ready ? String(localized: "已连接") : String(localized: "已配对")
    }

    var body: some View {
        List {
            Section {
                settingsLink("通用", symbol: "gearshape", id: "settings.general") {
                    generalSettings
                }
                settingsLink("Mac 连接", symbol: "desktopcomputer", value: macConnectionRowValue, id: "settings.mac") {
                    PhoneMacConnectionView(agent: remoteAgent, showsDoneButton: false)
                }
                if remoteAgent.connection != nil, let store = remoteAgent.store {
                    settingsLink("模型额度", symbol: "chart.bar.xaxis", id: "settings.modelQuota") {
                        RemoteModelQuotaView(store: store)
                    }
                }
                settingsLink("通知", symbol: "bell", value: remoteAgent.notifications.title, id: "settings.notifications") {
                    PhoneNotificationSettings(notifications: remoteAgent.notifications, paired: remoteAgent.connection != nil)
                }
            }
            if remoteAgent.connection != nil || hasPhoneContextSources {
                Section("数据来源") {
                    if remoteAgent.connection != nil {
                        settingsLink("连接器", symbol: "link", value: "邮箱与飞书", id: "settings.connectors") {
                            PhoneConnectorsView(remoteAgent: remoteAgent)
                        }
                    }
                    if hasPhoneContextSources {
                        settingsLink("手机上下文", symbol: "iphone", value: phoneContextRowValue, id: "settings.phoneContext") {
                            PhoneContextSettingsView(remoteAgent: remoteAgent)
                        }
                    }
                }
            }
            Section("录音与声纹") {
                if let earphone {
                    settingsLink("录音设备", symbol: "mic", value: earphone.settings.device.title, id: "settings.captureDevice") {
                        CaptureDeviceSettingsView(runtime: earphone)
                    }
                }
                settingsLink("转录设置", symbol: "waveform", value: macSpeechRowValue, id: "settings.speech.mac") {
                    MacSpeechSettingsView(probe: remoteAgent.speechStatus, paired: remoteAgent.connection != nil,
                                          connectionManager: remoteAgent.connectionManager, uploader: uploader)
                        .id(remoteAgent.desktopClientID)
                }
                settingsLink("人物声纹", symbol: "person.wave.2", id: "settings.speakers") {
                    SpeakerProfilesView(
                        archive: archive,
                        remoteAgent: remoteAgent,
                        uploader: uploader,
                        onSpeakersChanged: onSpeakersChanged,
                        onBeforePreviewPlayback: onBeforePreviewPlayback,
                        acquireAudioSessionLease: earphone.map { runtime in { await runtime.acquireAudioSessionLease() } },
                        releaseAudioSessionLease: earphone.map { runtime in { runtime.releaseAudioSessionLease($0) } }
                    )
                }
            }
            Section {
                settingsLink("问题诊断", symbol: "doc.text.magnifyingglass", id: "settings.diagnostics") {
                    PhoneDiagnosticsView(remoteAgent: remoteAgent)
                }
                settingsLink("储存空间", symbol: "internaldrive", id: "settings.storage") {
                    StorageUsageView(archive: archive)
                }
                if let updater {
                    PhoneSettingsUpdateRow(updater: updater)
                }
            } footer: {
                VStack(spacing: 4) {
                    if let failure = updater?.manualFailureMessage {
                        Text(failure)
                            .font(.footnote)
                            .foregroundStyle(MoMoPalette.failure)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.bottom, 4)
                            .accessibilityIdentifier("settings.updates.failure")
                    }
                    Button {
                        versionTapCount += 1
                        if versionTapCount == 7 { versionTapCount = 0; previewingWelcome = true }
                    } label: {
                        Text("版本 \(Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "—")")
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, minHeight: 44)
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("settings.version")
                }
            }
        }
        .listStyle(.insetGrouped)
        .navigationTitle("设置")
        .navigationBarTitleDisplayMode(.large)
        .task { await illustrations?.refresh(minimumInterval: 3) }
        .onDisappear { versionTapCount = 0 }
        .fullScreenCover(isPresented: $previewingWelcome) {
            WelcomeExperienceView(finishTitle: "返回设置", finish: { previewingWelcome = false }, closePreview: { previewingWelcome = false })
        }
    }

    private var generalSettings: some View {
        Form {
            Section {
                Toggle("保留通话诊断音频", isOn: $retainVoiceAudio)
            } header: {
                Text("实时语音")
            } footer: {
                Text("从下一通起，保存服务端合成音频和 iPhone 接收到的 MoMo 声音，供对比播放问题。")
            }
            Section("时间线与插画") {
                settingsLink("新的一天起始时间", symbol: "clock", value: speechSettings.dayStartHourLabel, id: "settings.advanced.dayStartHour") {
                    DayStartSettingsView(settings: speechSettings)
                }
                if let illustrations {
                    settingsLink("生活插画", symbol: "photo", value: illustrations.settingsRowStatus, id: "settings.lifeIllustrations") {
                        LifeIllustrationSettingsView(store: illustrations)
                    }
                }
            }
            if let store = remoteAgent.store {
                Section("对话方式") { ChatModeSettings(store: store) }
            }
        }
        .navigationTitle("通用")
        .navigationBarTitleDisplayMode(.inline)
    }

    private func settingsLink<Destination: View>(
        _ title: String, symbol: String, value: String? = nil, id: String,
        @ViewBuilder destination: () -> Destination
    ) -> some View {
        NavigationLink(destination: destination()) {
            LabeledContent {
                if let value { Text(LocalizedStringKey(value)).multilineTextAlignment(.trailing) }
            } label: {
                Label {
                    Text(LocalizedStringKey(title))
                } icon: {
                    Image(systemName: symbol).symbolVariant(.none).foregroundStyle(.secondary)
                }
            }
        }
        .accessibilityIdentifier(id)
    }
}

private struct PhoneContextSettingsView: View {
    let remoteAgent: PhoneRemoteAgent

    var body: some View {
        List {
            Section {
                if let telemetry = remoteAgent.deviceTelemetry {
                    contextLink("设备电量与状态", symbol: "battery.100percent", value: telemetry.enabled ? "已开启" : "未开启", id: "settings.deviceTelemetry") {
                        PhoneDeviceTelemetrySettingsView(telemetry: telemetry)
                    }
                }
                if let health = remoteAgent.health {
                    contextLink("健康数据", symbol: "heart", value: health.enabled ? "已开启" : "未开启", id: "settings.health") {
                        PhoneHealthSettingsView(health: health)
                    }
                }
                if let sources = remoteAgent.sources {
                    ForEach(PhoneSourceKind.allCases, id: \.rawValue) { kind in
                        contextLink(
                            kind.title,
                            symbol: kind.symbol,
                            value: sources.preference(kind).enabled ? "已开启" : "未开启",
                            id: "settings.\(kind.rawValue)"
                        ) {
                            PhoneSourcesSettingsView(sources: sources, kind: kind)
                        }
                    }
                }
            } footer: {
                VStack(alignment: .leading, spacing: 6) {
                    Text("仅在你开启后同步到本机 Mac，用于对话问答与主动提醒。")
                    if let failure = remoteAgent.sourcesFailure {
                        Text(verbatim: failure).foregroundStyle(MoMoPalette.failure)
                    }
                }
            }
        }
        .listStyle(.insetGrouped)
        .navigationTitle("手机上下文")
        .navigationBarTitleDisplayMode(.inline)
        .accessibilityIdentifier("settings.phoneContext.page")
    }

    private func contextLink<Destination: View>(
        _ title: String, symbol: String, value: String, id: String,
        @ViewBuilder destination: () -> Destination
    ) -> some View {
        NavigationLink(destination: destination()) {
            LabeledContent {
                Text(LocalizedStringKey(value)).multilineTextAlignment(.trailing)
            } label: {
                Label {
                    Text(LocalizedStringKey(title))
                } icon: {
                    Image(systemName: symbol).symbolVariant(.none).foregroundStyle(.secondary)
                }
            }
        }
        .accessibilityIdentifier(id)
    }
}

extension AudioRetentionPolicy {
    var title: String {
        switch self {
        case .days(let days): String(localized: "\(days) 天")
        case .forever: String(localized: "永久")
        }
    }
}

private struct PhoneNotificationSettings: View {
    let notifications: PhoneNotifications
    let paired: Bool
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        Form {
            Section {
                Toggle("接收推送通知", isOn: Binding(
                    get: { notifications.isOn },
                    set: { enabled in Task { if enabled { await notifications.enable() } else { await notifications.disable() } } }
                ))
                .disabled(notifications.busy || notifications.needsSystemSettings)
                .accessibilityIdentifier("settings.notifications.enabled")
                if notifications.needsSystemSettings {
                    Button("打开系统设置") { Task { await notifications.enable() } }
                        .disabled(notifications.busy)
                }
                if notifications.busy { ProgressView().controlSize(.small) }
            } footer: {
                if !paired {
                    Text("配对 Mac 后才能接收推送通知。")
                } else if let status = notifications.status {
                    if !status.configured {
                        Text("Mac 尚未配置推送服务。")
                    } else {
                        Text("用于接收 MoMo 的主动守护提醒与长任务完成通知。")
                    }
                } else {
                    Text("用于接收 MoMo 的主动守护提醒与长任务完成通知。")
                }
            }
        }
        .navigationTitle("通知")
        .navigationBarTitleDisplayMode(.inline)
        .task(id: scenePhase) {
            if scenePhase == .active { await notifications.refresh() }
        }
    }
}

private struct DayStartSettingsView: View {
    let settings: PhoneSpeechSettings

    var body: some View {
        Form {
            Section {
                Picker("新的一天起始时间", selection: Binding(
                    get: { settings.dayStartHour }, set: { settings.selectDayStartHour($0) }
                )) {
                    ForEach(Array(PhoneSpeechSettings.dayStartHourRange), id: \.self) { hour in
                        Text(TranscriptReadingBoundary.label(for: hour)).monospacedDigit().tag(hour)
                    }
                }
                .pickerStyle(.menu)
                .accessibilityIdentifier("settings.advanced.dayStartHour.picker")
                Button("恢复默认") { settings.selectDayStartHour(PhoneSpeechSettings.defaultDayStartHour) }
                    .disabled(settings.dayStartHour == PhoneSpeechSettings.defaultDayStartHour)
                    .accessibilityIdentifier("settings.advanced.dayStartHour.reset")
            } footer: {
                Text("该时间点前的凌晨记录默认折叠，仅影响显示，不改变录音日期。默认 08:00；选择「全部展开」可按时间顺序阅读全天。")
            }
            if let failure = settings.failure { Text(verbatim: failure).foregroundStyle(MoMoPalette.failure) }
        }
        .navigationTitle("新的一天起始时间")
        .navigationBarTitleDisplayMode(.inline)
    }
}

private struct PhoneDiagnosticsView: View {
    let remoteAgent: PhoneRemoteAgent

    private var canUpload: Bool {
        remoteAgent.connection != nil && remoteAgent.store != nil
    }

    private var unavailableHint: String? {
        if remoteAgent.connection == nil {
            return String(localized: "尚未配对 Mac。配对后可从手机一键触发 Mac 打包上传诊断日志，也可直接在 Mac「设置 → 高级与诊断」上传。")
        }
        if remoteAgent.store == nil {
            return String(localized: "正在建立与 Mac 的连接，请稍后再试。")
        }
        return nil
    }

    var body: some View {
        Form {
            Section("一键上传诊断日志") {
                DiagnosticsUploadSection(
                    canUpload: canUpload,
                    unavailableHint: unavailableHint,
                    onUpload: { note in
                        guard let store = remoteAgent.store else {
                            throw AgentClientError.http(
                                status: 503,
                                code: "unavailable",
                                message: String(localized: "尚未连接到 Mac，请确认 Mac 端 MoMo 正在运行后重试。"),
                                retryAfter: nil
                            )
                        }
                        let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String
                        let appBuild = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String
                        var clientDiag: [String: String] = [
                            "ios_version": UIDevice.current.systemVersion,
                            "device_model": UIDevice.current.model,
                            "connection_state": remoteAgent.connectionManager.state.label,
                            "network_mode": remoteAgent.connection?.network ?? "direct",
                            "tailnet_state": remoteAgent.tailnet.state,
                        ]
                        if let warning = remoteAgent.tailnet.controlPlaneWarning, !warning.isEmpty {
                            clientDiag["tailnet_warning"] = String(warning.prefix(160))
                        }
                        for (key, value) in store.outboxDiagnosticsSummary() {
                            clientDiag[key] = value
                        }
                        let payload = DiagnosticsUploadPayload(
                            note: note,
                            platform: "iOS",
                            clientVersion: appVersion,
                            clientBuild: appBuild,
                            clientDiagnostics: clientDiag
                        )
                        return try await store.uploadDiagnostics(payload)
                    }
                )
            }
        }
        .navigationTitle("问题诊断")
        .navigationBarTitleDisplayMode(.inline)
    }
}
