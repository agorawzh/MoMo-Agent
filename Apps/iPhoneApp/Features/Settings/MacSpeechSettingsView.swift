import SwiftUI
import MoMoAgentClient

struct MacSpeechSettingsView: View {
    let probe: MacSpeechStatusProbe?
    let paired: Bool
    let connectionManager: PhoneMacConnectionManager
    var uploader: AudioUploadCoordinator?

    @Environment(\.scenePhase) private var scenePhase
    @State private var retryGeneration = 0
    @State private var settings = MacSpeechSettings()
    @State private var hotwordsText = ""
    @State private var showAdvanced = false
    @State private var loaded = false
    @State private var saveGeneration = 0
    @State private var error: String?

    var body: some View {
        Form {
            statusSection
            if loaded {
                preferencesSection
                advancedSection
            }
        }
        .navigationTitle("转录设置")
        .navigationBarTitleDisplayMode(.inline)
        .onChange(of: connectionManager.restorationCount) {
            if case .failed = probe?.state { retryGeneration += 1 }
        }
        .task(id: scenePhase == .active ? retryGeneration : nil) {
            guard scenePhase == .active else { return }
            await reload()
        }
        .refreshable { await reload(force: true) }
        .onDisappear {
            if loaded {
                Task { await saveIfHotwordsChanged() }
            }
        }
    }

    private var statusSection: some View {
        Section {
            if let probe {
                LabeledContent("Mac", value: connectionManager.state.label)
                switch probe.state {
                case .checking:
                    LabeledContent("转录引擎") { ProgressView().accessibilityLabel("正在检查连接") }
                case .connected(let status):
                    if status.engine?.reachable != true {
                        LabeledContent("转录引擎", value: status.engine?.reachable == false
                            ? String(localized: "暂不可用") : String(localized: "状态未知"))
                        retryButton
                    } else if status.engine?.mossAvailable == false || status.engine?.redimnetAvailable == false {
                        LabeledContent("语音模型", value: String(localized: "未就绪"))
                        Text("Mac 正在下载或尚未安装本地语音模型，请在 Mac「设置 → 声纹与转录」查看进度。")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                        retryButton
                    }
                case .failed(let message):
                    LabeledContent("转录引擎", value: String(localized: "未能读取状态"))
                    Text(message).font(.footnote).foregroundStyle(MoMoPalette.failure)
                    retryButton
                }
                if let date = probe.lastResponseAt {
                    LabeledContent("上次收到响应") {
                        Text(date.formatted(date: .abbreviated, time: .standard))
                    }
                }
                if let uploader, uploader.pendingCount + uploader.failedCount > 0 {
                    LabeledContent(uploader.isUploading ? String(localized: "同步中") : String(localized: "等待同步")) {
                        Text("\(uploader.pendingCount + uploader.failedCount) 段")
                            .monospacedDigit()
                            .foregroundStyle(.secondary)
                    }
                    if !uploader.isUploading, uploader.failedCount > 0 {
                        Button("立即同步") {
                            if !connectionManager.permitsForegroundTransfers { connectionManager.request(.manual) }
                            uploader.retryNow()
                        }
                    }
                }
            } else {
                Label(paired ? String(localized: "转录服务未配置") : String(localized: "请先连接 Mac"), systemImage: "desktopcomputer")
                    .foregroundStyle(.secondary)
            }
            if let error {
                Text(error).font(.footnote).foregroundStyle(MoMoPalette.failure)
            }
        }
    }

    private var retryButton: some View {
        Button("重试") {
            if connectionManager.state != .ready { connectionManager.request(.manual) }
            Task { await reload(force: true) }
        }
    }

    private var preferencesSection: some View {
        Section {
            Toggle("自动转录新录音", isOn: Binding(
                get: { !settings.paused },
                set: { active in
                    settings.paused = !active
                    Task { await save() }
                }
            ))
            Picker("主要语言", selection: Binding(
                get: { settings.languageHint },
                set: { val in
                    settings.languageHint = val
                    Task { await save() }
                }
            )) {
                Text("自动识别").tag("auto")
                Text("中文").tag("中文")
                Text("English").tag("English")
                Text("日本語").tag("日本語")
                Text("한국어").tag("한국어")
            }
            LabeledContent("自定义热词") {
                TextField("人名、专有名词，逗号分隔", text: $hotwordsText)
                    .multilineTextAlignment(.trailing)
                    .submitLabel(.done)
                    .onSubmit { Task { await save() } }
            }
        }
    }

    private var advancedSection: some View {
        Section {
            DisclosureGroup("高级", isExpanded: $showAdvanced) {
                VStack(alignment: .leading, spacing: 4) {
                    Picker("原音保留时长", selection: Binding(
                        get: { settings.audioRetentionDays },
                        set: { val in
                            settings.audioRetentionDays = val
                            Task { await save() }
                        }
                    )) {
                        Text("7 天").tag(7)
                        Text("30 天").tag(30)
                        Text("90 天").tag(90)
                        Text("1 年").tag(365)
                        Text("永久").tag(0)
                    }
                    Text("到期后仅清理原始音频文件，转录文字与记忆永久保留。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text("人声判定阈值")
                        Spacer()
                        Text("\(String(format: "%.2f", settings.vadThreshold))（默认 0.45）")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                    HStack(spacing: 8) {
                        Text("灵敏")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Slider(value: $settings.vadThreshold, in: 0.15...0.85, step: 0.05) { editing in
                            if !editing { Task { await save() } }
                        }
                        Text("抗噪")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Text("阈值越低越容易收进轻声说话；环境嘈杂常误录背景音时往右调高。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                VStack(alignment: .leading, spacing: 6) {
                    HStack {
                        Text("声纹匹配严格度")
                        Spacer()
                        Text("\(String(format: "%.2f", settings.speakerLockThreshold))（默认 0.56）")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                    HStack(spacing: 8) {
                        Text("宽松")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Slider(value: $settings.speakerLockThreshold, in: 0.40...0.80, step: 0.02) { editing in
                            if !editing { Task { await save() } }
                        }
                        Text("严格")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Text("调高可减少认错人，但声音沙哑或距离较远时可能识别为未知说话人。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                if case .connected(let status) = probe?.state {
                    LabeledContent("Mac 原音占用") {
                        Text(String(format: "%.1f MB", status.storage.totalMb))
                            .monospacedDigit()
                            .foregroundStyle(.secondary)
                    }
                }
            }
        } footer: {
            Text("这些设置保存在 Mac 端，双端修改实时同步。")
        }
    }

    private func reload(force: Bool = false) async {
        guard let probe else { return }
        let previousSettings = settings
        guard let response = try? await probe.refresh(force: force), !Task.isCancelled, settings == previousSettings else { return }
        let hasHotwordDraft = loaded && parsedHotwords() != settings.customHotwords
        settings = response.settings
        if !hasHotwordDraft { hotwordsText = settings.customHotwords.joined(separator: ", ") }
        loaded = true
    }

    private func parsedHotwords() -> [String] {
        hotwordsText
            .split(whereSeparator: { $0 == "," || $0 == "，" || $0 == "\n" })
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
    }

    private func saveIfHotwordsChanged() async {
        if parsedHotwords() != settings.customHotwords {
            await save()
        }
    }

    private func save() async {
        guard let probe, loaded else { return }
        error = nil
        settings.customHotwords = parsedHotwords()
        saveGeneration += 1
        let generation = saveGeneration
        let snapshot = settings
        do {
            let updated = try await probe.updateSettings(snapshot)
            guard generation == saveGeneration else { return }
            settings = updated
            hotwordsText = settings.customHotwords.joined(separator: ", ")
        } catch {
            guard generation == saveGeneration else { return }
            self.error = error.localizedDescription
        }
    }
}
