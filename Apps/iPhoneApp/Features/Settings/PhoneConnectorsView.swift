import SafariServices
import SwiftUI
import MoMoAgentClient

private enum PhoneMailProvider: String, CaseIterable, Identifiable {
    case gmail
    case outlook

    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .gmail: "Gmail"
        case .outlook: "Outlook"
        }
    }

    var shortSummary: String { "邮件" }

    var capabilitySummary: String {
        "由 Mac 后端只读同步最近 7 天收件箱邮件，帮助 MoMo 整理记忆与今日回顾。"
    }
}

private struct PhoneEmailKeySetupRequest: Identifiable {
    enum Mode {
        case connect(PhoneMailProvider)
        case replaceKey
    }

    let id = UUID()
    let mode: Mode
    let keyRejected: Bool

    var targetProvider: PhoneMailProvider? {
        if case .connect(let provider) = mode { return provider }
        return nil
    }
}

private struct PhoneOAuthSessionURL: Identifiable {
    let id = UUID()
    let url: URL
}

struct PhoneConnectorsView: View {
    private enum CategoryFilter: String, CaseIterable, Identifiable {
        case all = "全部"
        case mail = "邮箱"
        case collab = "办公协作"
        var id: Self { self }
    }

    let remoteAgent: PhoneRemoteAgent

    @State private var snapshot: ConnectorsStatusSnapshot?
    @State private var loading = false
    @State private var loadError: String?
    @State private var busyProvider: PhoneMailProvider?
    @State private var syncingConnector: String?
    @State private var checkingEmail = false
    @State private var emailError: String?
    @State private var feishuNotice: String?
    @State private var setupRequest: PhoneEmailKeySetupRequest?
    @State private var managingProvider: PhoneMailProvider?
    @State private var showingFeishuManage = false
    @State private var disconnectingConnector: String?
    @State private var oauthSession: PhoneOAuthSessionURL?
    @State private var polling = true
    @State private var categoryFilter: CategoryFilter = .all
    @State private var connectedOnly = false
    @Environment(\.scenePhase) private var scenePhase

    private var showMailSection: Bool {
        guard categoryFilter == .all || categoryFilter == .mail else { return false }
        if !connectedOnly { return true }
        return emailStatus == nil || activeMailProvider != nil
    }

    private var showCollabSection: Bool {
        guard categoryFilter == .all || categoryFilter == .collab else { return false }
        if !connectedOnly { return true }
        return feishuStatus?.connected == true
    }

    private var dataClient: AgentClient? {
        remoteAgent.backendDataClient
    }

    private var emailStatus: ConnectorsStatusSnapshot.EmailStatus? {
        snapshot?.connectors.email
    }

    private var feishuStatus: ConnectorsStatusSnapshot.FeishuStatus? {
        snapshot?.connectors.feishu
    }

    private var activeMailProvider: PhoneMailProvider? {
        guard let emailStatus, emailStatus.connected else { return nil }
        return PhoneMailProvider(rawValue: emailStatus.provider)
    }

    private var pendingMailProvider: PhoneMailProvider? {
        guard let emailStatus, emailStatus.pending, !emailStatus.connected else { return nil }
        return PhoneMailProvider(rawValue: emailStatus.provider)
    }

    var body: some View {
        Group {
            if dataClient == nil {
                ContentUnavailableView {
                    Label("尚未连接 Mac", systemImage: "link")
                } description: {
                    Text("配对并连接 Mac 后，即可在手机上管理邮箱与飞书连接器。")
                }
                .phonePageSurface()
            } else {
                List {
                    Section {
                        filterBar
                    }
                    if showMailSection {
                        mailSection
                    }
                    if showCollabSection {
                        feishuSection
                    }
                    if connectedOnly && !showMailSection && !showCollabSection {
                        Section {
                            Text("暂无已连接的应用")
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                                .frame(maxWidth: .infinity, alignment: .center)
                                .padding(.vertical, 12)
                        }
                    }
                    if let loadError, !loadError.isEmpty {
                        Section {
                            Text(loadError)
                                .font(.footnote)
                                .foregroundStyle(MoMoPalette.failure)
                        }
                    }
                }
                .listStyle(.insetGrouped)
                .refreshable {
                    await refreshStatus()
                }
            }
        }
        .navigationTitle("连接器")
        .navigationBarTitleDisplayMode(.inline)
        .accessibilityIdentifier("settings.connectors.page")
        .task(id: remoteAgent.desktopClientID) {
            await refreshStatus()
        }
        .task(id: emailStatus?.pending) {
            guard emailStatus?.pending == true else { return }
            polling = true
            for _ in 0..<72 {
                do { try await Task.sleep(for: .milliseconds(2500)) } catch { return }
                guard polling, !Task.isCancelled else { return }
                if busyProvider == nil && !checkingEmail {
                    await checkPendingEmail(automatic: true)
                }
            }
        }
        .onChange(of: scenePhase) { _, phase in
            guard phase == .active, emailStatus?.pending == true, busyProvider == nil, !checkingEmail else { return }
            Task { await checkPendingEmail(automatic: true) }
        }
        .sheet(item: $setupRequest) { request in
            if let client = dataClient {
                PhoneEmailConnectSetupSheet(
                    client: client,
                    request: request,
                    onKeySaved: {
                        await refreshStatus()
                    },
                    onProceedAuthorize: { provider in
                        Task { await startEmailOAuth(for: provider) }
                    }
                )
            }
        }
        .sheet(item: $managingProvider) { provider in
            PhoneEmailManageSheet(
                provider: provider,
                status: emailStatus,
                syncing: syncingConnector == "email",
                checking: checkingEmail,
                busy: busyProvider != nil,
                onConnect: {
                    managingProvider = nil
                    handleConnectTap(for: provider)
                },
                onResumeAuthorize: {
                    managingProvider = nil
                    Task { await startEmailOAuth(for: provider) }
                },
                onCheckConnection: {
                    Task { await checkPendingEmail(automatic: false) }
                },
                onSync: {
                    Task { await syncConnector("email") }
                },
                onReplaceKey: {
                    managingProvider = nil
                    setupRequest = PhoneEmailKeySetupRequest(mode: .replaceKey, keyRejected: false)
                },
                onRequestDisconnect: {
                    managingProvider = nil
                    disconnectingConnector = "email"
                }
            )
        }
        .sheet(item: $oauthSession, onDismiss: {
            Task { await checkPendingEmail(automatic: true) }
        }) { session in
            PhoneSafariAuthSheet(url: session.url)
                .ignoresSafeArea()
        }
        .sheet(isPresented: $showingFeishuManage) {
            PhoneFeishuManageSheet(
                status: feishuStatus,
                syncing: syncingConnector == "feishu",
                canAskMoMo: remoteAgent.store != nil,
                notice: feishuNotice,
                onAskMoMo: { reconnect in
                    askMoMoForFeishu(reconnect: reconnect)
                },
                onSync: {
                    Task { await syncConnector("feishu") }
                },
                onRequestDisconnect: {
                    showingFeishuManage = false
                    disconnectingConnector = "feishu"
                }
            )
        }
        .confirmationDialog(
            "断开账号连接？",
            isPresented: Binding(
                get: { disconnectingConnector != nil },
                set: { if !$0 { disconnectingConnector = nil } }
            ),
            titleVisibility: .visible
        ) {
            if let target = disconnectingConnector {
                Button("断开连接", role: .destructive) {
                    disconnectingConnector = nil
                    Task { await disconnectConnector(target) }
                }
                Button("取消", role: .cancel) {
                    disconnectingConnector = nil
                }
            }
        } message: {
            if disconnectingConnector == "email" {
                let label = emailStatus?.accountLabel ?? ""
                Text(
                    label.isEmpty
                        ? "MoMo 将无法再访问这个邮箱，已同步的邮件内容会保留。"
                        : "MoMo 将无法再访问 \(label)，已同步的邮件内容会保留。"
                )
            } else {
                Text("MoMo 将无法再同步飞书消息和云文档，已同步的内容会保留。")
            }
        }
    }

    // MARK: - Linger-Style Filter Bar

    private var filterBar: some View {
        HStack(spacing: 8) {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    ForEach(CategoryFilter.allCases) { item in
                        let selected = categoryFilter == item
                        Button {
                            categoryFilter = item
                        } label: {
                            Text(LocalizedStringKey(item.rawValue))
                                .font(.footnote.weight(selected ? .medium : .regular))
                                .foregroundStyle(selected ? MoMoPalette.ink : .secondary)
                                .padding(.horizontal, 10)
                                .frame(height: 28)
                                .background(
                                    selected ? MoMoPalette.ink.opacity(0.09) : Color.clear,
                                    in: Capsule()
                                )
                                .overlay {
                                    if !selected {
                                        Capsule()
                                            .strokeBorder(MoMoPalette.line, lineWidth: 0.75)
                                    }
                                }
                        }
                        .buttonStyle(.plain)
                    }
                }
            }

            Toggle("已连接", isOn: $connectedOnly)
                .labelsHidden()
                .tint(MoMoPalette.ink)
                .accessibilityLabel("仅看已连接")
                .accessibilityIdentifier("connectors.filter.connectedOnly")
        }
        .padding(.vertical, 2)
    }

    // MARK: - Mail Section (Linger-Style Gmail & Outlook Cards)

    private var mailSection: some View {
        Section("邮箱") {
            if emailStatus == nil {
                HStack(spacing: 12) {
                    ProgressView().controlSize(.small)
                    Text(loading ? "正在读取连接状态…" : "暂时无法读取连接状态")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                    Spacer()
                    if !loading {
                        Button("重试") { Task { await refreshStatus() } }
                            .font(.subheadline.weight(.medium))
                    }
                }
                .padding(.vertical, 4)
            } else {
                let providers = connectedOnly
                    ? PhoneMailProvider.allCases.filter { activeMailProvider == $0 }
                    : PhoneMailProvider.allCases
                ForEach(providers) { provider in
                    mailProviderRow(for: provider)
                }

                if emailStatus?.needsReconnect == true {
                    HStack(spacing: 8) {
                        Image(systemName: "exclamationmark.circle.fill")
                            .foregroundStyle(.orange)
                        Text("旧邮箱连接需要重新授权，已同步的邮件仍可搜索。")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                    }
                    .padding(.vertical, 2)
                }

                if let msg = emailError ?? emailStatus?.lastError, !msg.isEmpty {
                    HStack(alignment: .top, spacing: 6) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .font(.footnote)
                            .foregroundStyle(MoMoPalette.failure)
                        Text(msg)
                            .font(.footnote)
                            .foregroundStyle(MoMoPalette.failure)
                    }
                    .padding(.vertical, 2)
                }
            }
        }
    }

    private func mailProviderRow(for provider: PhoneMailProvider) -> some View {
        let isConnected = activeMailProvider == provider
        let isPending = pendingMailProvider == provider
        let otherConnected = activeMailProvider != nil && activeMailProvider != provider
        let isStartingThis = busyProvider == provider

        return HStack(spacing: 12) {
            Button {
                managingProvider = provider
            } label: {
                HStack(spacing: 12) {
                    PhoneEmailProviderIcon(
                        provider: provider,
                        connected: isConnected,
                        needsAttention: emailStatus?.needsReconnect == true && !isConnected && !otherConnected,
                        size: 32
                    )

                    VStack(alignment: .leading, spacing: 2) {
                        Text(provider.displayName)
                            .font(.body.weight(.medium))
                            .foregroundStyle(MoMoPalette.ink)

                        mailSubtitle(
                            provider: provider,
                            isConnected: isConnected,
                            isPending: isPending,
                            otherConnected: otherConnected,
                            isStartingThis: isStartingThis
                        )
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            mailTrailingControl(
                provider: provider,
                isConnected: isConnected,
                isPending: isPending,
                otherConnected: otherConnected,
                isStartingThis: isStartingThis
            )
        }
        .padding(.vertical, 2)
    }

    @ViewBuilder
    private func mailSubtitle(
        provider: PhoneMailProvider,
        isConnected: Bool,
        isPending: Bool,
        otherConnected: Bool,
        isStartingThis: Bool
    ) -> some View {
        if isConnected {
            HStack(spacing: 5) {
                Circle()
                    .fill(MoMoPalette.success)
                    .frame(width: 6, height: 6)
                Text("已连接")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
        } else if isPending || isStartingThis {
            HStack(spacing: 5) {
                ProgressView()
                    .controlSize(.mini)
                Text(isStartingThis ? "正在打开授权…" : "正在授权…")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        } else if otherConnected, let activeMailProvider {
            Text("当前已连接 \(activeMailProvider.displayName)")
                .font(.caption)
                .foregroundStyle(.tertiary)
                .lineLimit(1)
        } else {
            Text(provider.shortSummary)
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    @ViewBuilder
    private func mailTrailingControl(
        provider: PhoneMailProvider,
        isConnected: Bool,
        isPending: Bool,
        otherConnected: Bool,
        isStartingThis: Bool
    ) -> some View {
        if isConnected {
            Menu {
                Button("管理") { managingProvider = provider }
                Button("更换 Composio 密钥") {
                    setupRequest = PhoneEmailKeySetupRequest(mode: .replaceKey, keyRejected: false)
                }
                Divider()
                Button("断开连接", role: .destructive) {
                    disconnectingConnector = "email"
                }
            } label: {
                Image(systemName: "ellipsis.circle")
                    .font(.body)
                    .foregroundStyle(.secondary)
                    .frame(minWidth: 28, minHeight: 32)
            }
            .accessibilityLabel("\(provider.displayName) 操作")
        } else if isPending {
            HStack(spacing: 8) {
                Button("继续授权") {
                    Task { await startEmailOAuth(for: provider) }
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(busyProvider != nil)

                Menu {
                    Button("重新检查") { Task { await checkPendingEmail(automatic: false) } }
                    Button("更换 Composio 密钥") {
                        setupRequest = PhoneEmailKeySetupRequest(mode: .replaceKey, keyRejected: false)
                    }
                    Divider()
                    Button("取消授权", role: .destructive) {
                        Task { await disconnectConnector("email") }
                    }
                } label: {
                    Image(systemName: "ellipsis.circle")
                        .font(.body)
                        .foregroundStyle(.secondary)
                        .frame(minWidth: 28, minHeight: 32)
                }
                .accessibilityLabel("\(provider.displayName) 授权选项")
            }
        } else if !otherConnected {
            Button("连接") {
                handleConnectTap(for: provider)
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .disabled(busyProvider != nil || isStartingThis)
            .accessibilityIdentifier("connectors.email.connect.\(provider.rawValue)")
        } else {
            Button("管理") {
                managingProvider = provider
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .foregroundStyle(.secondary)
        }
    }

    // MARK: - Feishu Section (Linger-Style Clean Card Row)

    private var feishuSection: some View {
        Section("办公协作") {
            let connected = feishuStatus?.connected == true
            HStack(spacing: 12) {
                Button {
                    showingFeishuManage = true
                } label: {
                    HStack(spacing: 12) {
                        PhoneFeishuBrandIcon(connected: connected, size: 32)

                        VStack(alignment: .leading, spacing: 2) {
                            Text("飞书")
                                .font(.body.weight(.medium))
                                .foregroundStyle(MoMoPalette.ink)
                            if connected {
                                HStack(spacing: 5) {
                                    Circle()
                                        .fill(MoMoPalette.success)
                                        .frame(width: 6, height: 6)
                                    Text("已连接")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                            } else if let err = feishuStatus?.lastError, !err.isEmpty {
                                Text(err)
                                    .font(.caption)
                                    .foregroundStyle(MoMoPalette.failure)
                                    .lineLimit(1)
                            } else {
                                Text("消息与文档")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)

                if connected {
                    Menu {
                        Button("管理") { showingFeishuManage = true }
                        Button("让 MoMo 排查") { askMoMoForFeishu(reconnect: true) }
                        Divider()
                        Button("断开连接", role: .destructive) {
                            disconnectingConnector = "feishu"
                        }
                    } label: {
                        Image(systemName: "ellipsis.circle")
                            .font(.body)
                            .foregroundStyle(.secondary)
                            .frame(minWidth: 28, minHeight: 32)
                    }
                    .accessibilityLabel("飞书操作")
                } else {
                    Button("连接") {
                        showingFeishuManage = true
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                }
            }
            .padding(.vertical, 2)

            if let feishuNotice {
                Text(feishuNotice)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
    }

    // MARK: - Actions

    private func handleConnectTap(for provider: PhoneMailProvider) {
        emailError = nil
        if emailStatus?.hasApiKey != true {
            setupRequest = PhoneEmailKeySetupRequest(mode: .connect(provider), keyRejected: false)
        } else {
            Task { await startEmailOAuth(for: provider) }
        }
    }

    private func askMoMoForFeishu(reconnect: Bool) {
        guard let store = remoteAgent.store else {
            feishuNotice = "MoMo 尚未连接，请稍后再试。"
            return
        }
        let prompt = reconnect
            ? "帮我检查一下飞书连接器的状态和同步情况，如有问题请帮我修好，需要我授权时告诉我。"
            : "帮我接入飞书连接器，只读同步我的飞书群聊消息和云文档。"
        do {
            try store.enqueueIndependentMessage(prompt)
            feishuNotice = "已发送给 MoMo，返回聊天页即可继续完成飞书配置。"
            Task { await store.refresh(userInitiated: true) }
        } catch {
            feishuNotice = error.localizedDescription
        }
    }

    @MainActor
    private func refreshStatus() async {
        guard let client = dataClient else { return }
        loading = true
        defer { loading = false }
        do {
            snapshot = try await client.connectorsStatus()
            loadError = nil
        } catch let err as AgentClientError {
            loadError = err.connectorDisplayMessage
        } catch {
            loadError = error.localizedDescription
        }
    }

    @MainActor
    private func startEmailOAuth(for provider: PhoneMailProvider) async {
        guard let client = dataClient, busyProvider == nil else { return }
        busyProvider = provider
        emailError = nil
        defer { busyProvider = nil }
        do {
            let url = try await client.startEmailConnectorOAuth(provider: provider.rawValue, client: "ios")
            polling = true
            oauthSession = PhoneOAuthSessionURL(url: url)
        } catch let err as AgentClientError where err.isComposioKeyRejected {
            setupRequest = PhoneEmailKeySetupRequest(mode: .connect(provider), keyRejected: true)
            return
        } catch let err as AgentClientError {
            emailError = err.connectorDisplayMessage
            polling = false
        } catch {
            emailError = error.localizedDescription
            polling = false
        }
        await refreshStatus()
    }

    @MainActor
    private func checkPendingEmail(automatic: Bool) async {
        guard let client = dataClient, !checkingEmail else { return }
        checkingEmail = true
        if !automatic { emailError = nil }
        defer { checkingEmail = false }
        do {
            _ = try await client.checkEmailConnectorOAuth()
        } catch let err as AgentClientError where err.isComposioKeyRejected {
            polling = false
            if !automatic, let pendingMailProvider {
                setupRequest = PhoneEmailKeySetupRequest(mode: .connect(pendingMailProvider), keyRejected: true)
            }
        } catch let err as AgentClientError {
            if !automatic { emailError = err.connectorDisplayMessage }
            polling = false
        } catch {
            if !automatic { emailError = error.localizedDescription }
            polling = false
        }
        await refreshStatus()
    }

    @MainActor
    private func syncConnector(_ connector: String) async {
        guard let client = dataClient, syncingConnector == nil else { return }
        syncingConnector = connector
        if connector == "email" { emailError = nil }
        defer { syncingConnector = nil }
        do {
            if let err = try await client.syncConnector(connector), !err.isEmpty {
                if connector == "email" { emailError = err } else { loadError = err }
            }
        } catch let err as AgentClientError {
            if connector == "email" { emailError = err.connectorDisplayMessage } else { loadError = err.connectorDisplayMessage }
        } catch {
            if connector == "email" { emailError = error.localizedDescription } else { loadError = error.localizedDescription }
        }
        await refreshStatus()
    }

    @MainActor
    private func disconnectConnector(_ connector: String) async {
        guard let client = dataClient else { return }
        if connector == "email" {
            busyProvider = activeMailProvider ?? pendingMailProvider ?? .gmail
            emailError = nil
            polling = false
        }
        defer {
            if connector == "email" { busyProvider = nil }
        }
        do {
            try await client.disconnectConnector(connector, clearData: false)
        } catch let err as AgentClientError {
            if connector == "email" { emailError = err.connectorDisplayMessage } else { loadError = err.connectorDisplayMessage }
        } catch {
            if connector == "email" { emailError = error.localizedDescription } else { loadError = error.localizedDescription }
        }
        await refreshStatus()
    }
}

// MARK: - Linger-Style Two-Step In-Place Key & Connect Sheet (iOS)

private struct PhoneEmailConnectSetupSheet: View {
    private static let composioKeysURL = URL(string: "https://dashboard.composio.dev/~/project/settings/api-keys")!

    let client: AgentClient
    let request: PhoneEmailKeySetupRequest
    let onKeySaved: () async -> Void
    let onProceedAuthorize: (PhoneMailProvider) -> Void

    @Environment(\.dismiss) private var dismiss
    @Environment(\.accessibilityReduceMotion) private var reducedMotion
    @State private var apiKey = ""
    @State private var revealKey = false
    @State private var saving = false
    @State private var validationError: String?
    @State private var keyVerifiedForConnect = false
    @State private var safariKeyURL: PhoneOAuthSessionURL?
    @FocusState private var keyFocused: Bool

    private var trimmedKey: String {
        apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var sheetTitle: String {
        if let provider = request.targetProvider {
            return "连接 \(provider.displayName)"
        }
        return "更新 Composio 密钥"
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    if keyVerifiedForConnect, let provider = request.targetProvider {
                        readyToAuthorizeView(provider: provider)
                    } else {
                        enterKeyView
                    }
                }
                .padding(20)
            }
            .background(MoMoPalette.canvas.ignoresSafeArea())
            .navigationTitle(sheetTitle)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("取消") { dismiss() }
                        .disabled(saving)
                }
            }
        }
        .presentationDetents([.medium])
        .presentationDragIndicator(.visible)
        .sheet(item: $safariKeyURL) { session in
            PhoneSafariAuthSheet(url: session.url)
                .ignoresSafeArea()
        }
        .onAppear {
            keyFocused = true
        }
    }

    private var enterKeyView: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 12) {
                if let provider = request.targetProvider {
                    PhoneEmailProviderIcon(provider: provider, connected: false, size: 36)
                } else {
                    Image(systemName: "key.fill")
                        .font(.title3)
                        .foregroundStyle(MoMoPalette.ink)
                        .frame(width: 36, height: 36)
                        .background(MoMoPalette.surface, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
                }
                VStack(alignment: .leading, spacing: 3) {
                    Text(request.keyRejected ? "需要更新 Composio API 密钥" : "配置 Composio 项目密钥")
                        .font(.headline)
                        .foregroundStyle(MoMoPalette.ink)
                    Text(
                        request.keyRejected
                            ? "Composio 不再接受已保存的密钥，请保存新的密钥以继续连接。"
                            : "密钥安全保存在你的 Mac 本地，用于管理邮箱只读授权。"
                    )
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                }
            }

            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text("Composio API 密钥")
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(MoMoPalette.ink)
                    Spacer()
                    Button {
                        safariKeyURL = PhoneOAuthSessionURL(url: Self.composioKeysURL)
                    } label: {
                        HStack(spacing: 3) {
                            Text("获取密钥")
                            Image(systemName: "arrow.up.right")
                                .font(.caption2.weight(.semibold))
                        }
                        .font(.subheadline.weight(.medium))
                    }
                    .buttonStyle(.plain)
                    .foregroundStyle(Color.accentColor)
                }

                HStack(spacing: 8) {
                    Group {
                        if revealKey {
                            TextField("粘贴 API 密钥", text: $apiKey)
                        } else {
                            SecureField("粘贴 API 密钥", text: $apiKey)
                        }
                    }
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .font(apiKey.isEmpty ? .body : .callout.monospaced())
                    .focused($keyFocused)
                    .submitLabel(.done)
                    .onSubmit {
                        if !trimmedKey.isEmpty && !saving {
                            Task { await submitKey() }
                        }
                    }
                    .onChange(of: apiKey) { _, _ in
                        if validationError != nil { validationError = nil }
                    }

                    Button {
                        revealKey.toggle()
                    } label: {
                        Image(systemName: revealKey ? "eye.slash" : "eye")
                            .foregroundStyle(.secondary)
                            .frame(minWidth: 32, minHeight: 32)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(revealKey ? "隐藏 API 密钥" : "显示 API 密钥")
                }
                .padding(.horizontal, 12)
                .frame(minHeight: 44)
                .background(MoMoPalette.paper, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                .overlay {
                    RoundedRectangle(cornerRadius: 12, style: .continuous)
                        .strokeBorder(
                            validationError != nil ? MoMoPalette.failure.opacity(0.75) : MoMoPalette.borderDefault,
                            lineWidth: 0.75
                        )
                }

                HStack(spacing: 4) {
                    Text("创建密钥时请选择")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    permissionBadge("Read All")
                    Text("和")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    permissionBadge("Write All")
                    Text("。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                if let validationError {
                    HStack(alignment: .top, spacing: 6) {
                        Image(systemName: "exclamationmark.circle.fill")
                            .font(.footnote)
                        Text(validationError)
                            .font(.footnote)
                    }
                    .foregroundStyle(MoMoPalette.failure)
                    .padding(.top, 2)
                }
            }

            Button {
                Task { await submitKey() }
            } label: {
                HStack(spacing: 8) {
                    if saving {
                        ProgressView().tint(MoMoPalette.canvas)
                    }
                    Text(saving ? "正在检查密钥…" : "保存密钥")
                        .font(.body.weight(.semibold))
                }
                .frame(maxWidth: .infinity)
            }
            .buttonStyle(ClientPrimaryButton())
            .disabled(trimmedKey.isEmpty || saving)
        }
    }

    private func readyToAuthorizeView(provider: PhoneMailProvider) -> some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(spacing: 12) {
                PhoneEmailProviderIcon(provider: provider, connected: false, size: 40)
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 6) {
                        Text("连接 \(provider.displayName)")
                            .font(.headline)
                            .foregroundStyle(MoMoPalette.ink)
                        Label("密钥已验证", systemImage: "checkmark.circle.fill")
                            .font(.caption.weight(.medium))
                            .foregroundStyle(MoMoPalette.success)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 2)
                            .background(MoMoPalette.successBackground, in: Capsule())
                    }
                    Text("即将打开浏览器完成只读授权，批准后点左上角「完成」即可自动同步。")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                }
            }

            Button {
                dismiss()
                onProceedAuthorize(provider)
            } label: {
                Text("连接 \(provider.displayName)")
                    .font(.body.weight(.semibold))
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(ClientPrimaryButton())
        }
    }

    private func permissionBadge(_ title: String) -> some View {
        Text(verbatim: title)
            .font(.caption.weight(.medium))
            .foregroundStyle(MoMoPalette.ink)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(MoMoPalette.ink.opacity(0.08), in: RoundedRectangle(cornerRadius: 5, style: .continuous))
    }

    @MainActor
    private func submitKey() async {
        guard !trimmedKey.isEmpty, !saving else { return }
        saving = true
        validationError = nil
        defer { saving = false }
        do {
            try await client.updateEmailConnectorKey(trimmedKey)
            apiKey = ""
            revealKey = false
            await onKeySaved()
            if request.targetProvider != nil {
                withAnimation(reducedMotion ? nil : .easeInOut(duration: 0.2)) {
                    keyVerifiedForConnect = true
                }
            } else {
                dismiss()
            }
        } catch let err as AgentClientError {
            validationError = err.connectorDisplayMessage
        } catch {
            validationError = error.localizedDescription
        }
    }
}

// MARK: - Linger-Style Account Manage Sheet (iOS)

private struct PhoneFeishuManageSheet: View {
    let status: ConnectorsStatusSnapshot.FeishuStatus?
    let syncing: Bool
    let canAskMoMo: Bool
    let notice: String?
    let onAskMoMo: (Bool) -> Void
    let onSync: () -> Void
    let onRequestDisconnect: () -> Void

    @Environment(\.dismiss) private var dismiss

    private static let syncFormatter: DateFormatter = {
        let fmt = DateFormatter()
        fmt.dateFormat = "MM-dd HH:mm"
        return fmt
    }()

    private var isConnected: Bool { status?.connected == true }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    HStack(spacing: 12) {
                        PhoneFeishuBrandIcon(connected: isConnected, size: 36)
                        Text("只读同步飞书群聊消息与云文档，帮助 MoMo 整理记忆与主动提醒。")
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                    }
                    .padding(.vertical, 4)
                }

                if isConnected, let fs = status {
                    Section("已连接账号") {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(fs.accountLabel.isEmpty ? (fs.appId.isEmpty ? "飞书" : fs.appId) : fs.accountLabel)
                                .font(.body.weight(.medium))
                                .textSelection(.enabled)
                            HStack(spacing: 8) {
                                Text("正常")
                                    .font(.caption.weight(.medium))
                                    .foregroundStyle(MoMoPalette.success)
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 2)
                                    .background(MoMoPalette.successBackground, in: Capsule())

                                Text(syncSummary(fs))
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            if let err = fs.lastError, !err.isEmpty {
                                Text(err)
                                    .font(.caption)
                                    .foregroundStyle(MoMoPalette.failure)
                            }
                        }
                        .padding(.vertical, 2)

                        Button {
                            onSync()
                        } label: {
                            HStack {
                                Label("立即同步", systemImage: "arrow.clockwise")
                                Spacer()
                                if syncing { ProgressView().controlSize(.small) }
                            }
                        }
                        .disabled(syncing)

                        Button {
                            onAskMoMo(true)
                        } label: {
                            Label("让 MoMo 排查", systemImage: "sparkles")
                        }
                        .disabled(!canAskMoMo)

                        Button(role: .destructive) {
                            onRequestDisconnect()
                        } label: {
                            Label("断开连接", systemImage: "trash")
                        }
                    }
                } else {
                    Section {
                        Button {
                            onAskMoMo(false)
                        } label: {
                            Label("让 MoMo 帮我配置", systemImage: "plus.circle")
                        }
                        .disabled(!canAskMoMo)
                    } footer: {
                        Text("飞书个人 OAuth 回调运行在 Mac 本机，交给 MoMo 对话引导或在 Mac「设置 → 连接器」手动配置均可。")
                    }
                }

                if let notice, !notice.isEmpty {
                    Section {
                        Text(notice)
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                    }
                }
            }
            .listStyle(.insetGrouped)
            .navigationTitle("飞书")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
    }

    private func syncSummary(_ fs: ConnectorsStatusSnapshot.FeishuStatus) -> String {
        var parts = ["\(fs.itemCount) 条"]
        if let synced = fs.lastSynced {
            parts.append("同步于 \(Self.syncFormatter.string(from: Date(timeIntervalSince1970: synced)))")
        }
        return parts.joined(separator: " · ")
    }
}

private struct PhoneEmailManageSheet: View {
    let provider: PhoneMailProvider
    let status: ConnectorsStatusSnapshot.EmailStatus?
    let syncing: Bool
    let checking: Bool
    let busy: Bool
    let onConnect: () -> Void
    let onResumeAuthorize: () -> Void
    let onCheckConnection: () -> Void
    let onSync: () -> Void
    let onReplaceKey: () -> Void
    let onRequestDisconnect: () -> Void

    @Environment(\.dismiss) private var dismiss

    private static let syncFormatter: DateFormatter = {
        let fmt = DateFormatter()
        fmt.dateFormat = "MM-dd HH:mm"
        return fmt
    }()

    private var isConnectedHere: Bool {
        status?.connected == true && status?.provider == provider.rawValue
    }

    private var isPendingHere: Bool {
        status?.pending == true && status?.connected != true && status?.provider == provider.rawValue
    }

    private var otherConnected: PhoneMailProvider? {
        guard status?.connected == true, let raw = status?.provider, raw != provider.rawValue else { return nil }
        return PhoneMailProvider(rawValue: raw)
    }

    var body: some View {
        NavigationStack {
            List {
                Section {
                    HStack(spacing: 12) {
                        PhoneEmailProviderIcon(provider: provider, connected: isConnectedHere, size: 36)
                        Text(provider.capabilitySummary)
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                    }
                    .padding(.vertical, 4)
                }

                if isConnectedHere, let status {
                    Section("已连接账号") {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(status.accountLabel.isEmpty ? provider.displayName : status.accountLabel)
                                .font(.body.weight(.medium))
                                .textSelection(.enabled)
                            HStack(spacing: 8) {
                                Text("正常")
                                    .font(.caption.weight(.medium))
                                    .foregroundStyle(MoMoPalette.success)
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 2)
                                    .background(MoMoPalette.successBackground, in: Capsule())

                                Text(syncSummary(status))
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            if let err = status.lastError, !err.isEmpty {
                                Text(err)
                                    .font(.caption)
                                    .foregroundStyle(MoMoPalette.failure)
                            }
                        }
                        .padding(.vertical, 2)

                        Button {
                            onSync()
                        } label: {
                            HStack {
                                Label("立即同步", systemImage: "arrow.clockwise")
                                Spacer()
                                if syncing { ProgressView().controlSize(.small) }
                            }
                        }
                        .disabled(syncing || busy)

                        Button(role: .destructive) {
                            onRequestDisconnect()
                        } label: {
                            Label("断开连接", systemImage: "trash")
                        }
                        .disabled(busy)
                    }
                } else if isPendingHere {
                    Section("授权进行中") {
                        Text("请在浏览器中批准只读权限，完成后回到应用即可自动生效。")
                            .font(.subheadline)
                            .foregroundStyle(.secondary)

                        Button {
                            onResumeAuthorize()
                        } label: {
                            Label("打开授权页", systemImage: "safari")
                        }
                        .disabled(busy)

                        Button {
                            onCheckConnection()
                        } label: {
                            HStack {
                                Label("重新检查", systemImage: "arrow.clockwise")
                                Spacer()
                                if checking { ProgressView().controlSize(.small) }
                            }
                        }
                        .disabled(checking || busy)

                        Button("取消授权", role: .destructive) {
                            onRequestDisconnect()
                        }
                        .disabled(busy)
                    }
                } else if let other = otherConnected {
                    Section {
                        Text("当前已连接 \(other.displayName)（\(status?.accountLabel ?? "")）。如需切换到 \(provider.displayName)，请先断开当前邮箱连接。")
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                    }
                } else {
                    Section {
                        Button {
                            onConnect()
                        } label: {
                            Label("连接 \(provider.displayName)", systemImage: "plus.circle.fill")
                                .font(.body.weight(.medium))
                        }
                        .disabled(busy)
                    }
                }

                Section {
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text("Composio API 密钥")
                                .font(.body)
                            Text(status?.hasApiKey == true ? "已配置项目密钥" : "首次连接邮箱时配置")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        Button(status?.hasApiKey == true ? "更换密钥" : "配置密钥") {
                            onReplaceKey()
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                }
            }
            .listStyle(.insetGrouped)
            .navigationTitle(provider.displayName)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
        .presentationDetents([.medium, .large])
        .presentationDragIndicator(.visible)
    }

    private func syncSummary(_ status: ConnectorsStatusSnapshot.EmailStatus) -> String {
        var parts = ["\(status.itemCount) 封邮件"]
        if let synced = status.lastSynced {
            parts.append("同步于 \(Self.syncFormatter.string(from: Date(timeIntervalSince1970: synced)))")
        }
        return parts.joined(separator: " · ")
    }
}

// MARK: - In-App SFSafariViewController Sheet for OAuth & Key Creation

private struct PhoneSafariAuthSheet: UIViewControllerRepresentable {
    let url: URL

    func makeUIViewController(context: Context) -> SFSafariViewController {
        let config = SFSafariViewController.Configuration()
        config.entersReaderIfAvailable = false
        let vc = SFSafariViewController(url: url, configuration: config)
        vc.dismissButtonStyle = .done
        return vc
    }

    func updateUIViewController(_ uiViewController: SFSafariViewController, context: Context) {}
}

// MARK: - Vector Brand Icons (Gmail, Outlook, Feishu)

private struct PhoneEmailProviderIcon: View {
    let provider: PhoneMailProvider
    let connected: Bool
    var needsAttention: Bool = false
    var size: CGFloat = 32

    var body: some View {
        let radius = size * 0.24
        ZStack(alignment: .bottomTrailing) {
            ZStack {
                RoundedRectangle(cornerRadius: radius, style: .continuous)
                    .fill(provider == .gmail ? Color.white : Color(red: 0.05, green: 0.44, blue: 0.85))
                    .overlay {
                        RoundedRectangle(cornerRadius: radius, style: .continuous)
                            .strokeBorder(
                                provider == .gmail ? Color.black.opacity(0.09) : Color.white.opacity(0.18),
                                lineWidth: 0.5
                            )
                    }

                if provider == .gmail {
                    gmailGlyph
                        .frame(width: size * 0.68, height: size * 0.52)
                } else {
                    outlookGlyph
                        .frame(width: size * 0.66, height: size * 0.60)
                }
            }
            .frame(width: size, height: size)

            if connected || needsAttention {
                Circle()
                    .fill(connected ? Color.green : Color.orange)
                    .frame(width: 9, height: 9)
                    .overlay(Circle().stroke(MoMoPalette.paper, lineWidth: 1.5))
                    .offset(x: 2, y: 2)
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }

    private var gmailGlyph: some View {
        Canvas { context, size in
            let w = size.width
            let h = size.height
            let strokeW = max(2.4, w * 0.16)

            let leftBar = Path(roundedRect: CGRect(x: 0, y: h * 0.14, width: strokeW, height: h * 0.86), cornerRadius: strokeW * 0.35)
            context.fill(leftBar, with: .color(Color(red: 0.26, green: 0.52, blue: 0.96)))

            let rightBar = Path(roundedRect: CGRect(x: w - strokeW, y: h * 0.14, width: strokeW, height: h * 0.86), cornerRadius: strokeW * 0.35)
            context.fill(rightBar, with: .color(Color(red: 0.20, green: 0.66, blue: 0.33)))

            var vFold = Path()
            vFold.move(to: CGPoint(x: strokeW * 0.45, y: strokeW * 0.45))
            vFold.addLine(to: CGPoint(x: w * 0.50, y: h * 0.56))
            vFold.addLine(to: CGPoint(x: w - strokeW * 0.45, y: strokeW * 0.45))
            context.stroke(
                vFold,
                with: .color(Color(red: 0.92, green: 0.26, blue: 0.21)),
                style: StrokeStyle(lineWidth: strokeW, lineCap: .round, lineJoin: .round)
            )

            var yellowCorner = Path()
            yellowCorner.move(to: CGPoint(x: w - strokeW * 0.45, y: strokeW * 0.45))
            yellowCorner.addLine(to: CGPoint(x: w - strokeW * 0.45, y: h * 0.34))
            context.stroke(
                yellowCorner,
                with: .color(Color(red: 0.98, green: 0.74, blue: 0.02)),
                style: StrokeStyle(lineWidth: strokeW, lineCap: .round)
            )

            var darkRedCorner = Path()
            darkRedCorner.move(to: CGPoint(x: strokeW * 0.45, y: strokeW * 0.45))
            darkRedCorner.addLine(to: CGPoint(x: strokeW * 0.45, y: h * 0.34))
            context.stroke(
                darkRedCorner,
                with: .color(Color(red: 0.77, green: 0.13, blue: 0.12)),
                style: StrokeStyle(lineWidth: strokeW, lineCap: .round)
            )
        }
    }

    private var outlookGlyph: some View {
        Canvas { context, size in
            let w = size.width
            let h = size.height

            let envRect = CGRect(x: w * 0.24, y: h * 0.16, width: w * 0.76, height: h * 0.70)
            let envPath = Path(roundedRect: envRect, cornerRadius: max(2.0, w * 0.10))
            context.fill(envPath, with: .color(Color(red: 0.56, green: 0.85, blue: 1.00)))

            var flap = Path()
            flap.move(to: CGPoint(x: envRect.minX + 1, y: envRect.minY + 1))
            flap.addLine(to: CGPoint(x: envRect.midX, y: envRect.midY + h * 0.06))
            flap.addLine(to: CGPoint(x: envRect.maxX - 1, y: envRect.minY + 1))
            context.stroke(
                flap,
                with: .color(Color(red: 0.06, green: 0.45, blue: 0.86)),
                style: StrokeStyle(lineWidth: max(1.3, w * 0.08), lineCap: .round, lineJoin: .round)
            )

            let badgeRect = CGRect(x: 0, y: h * 0.22, width: w * 0.54, height: h * 0.58)
            let badgePath = Path(roundedRect: badgeRect, cornerRadius: max(2.0, w * 0.10))
            context.fill(badgePath, with: .color(Color(red: 0.01, green: 0.34, blue: 0.70)))

            let oRect = badgeRect.insetBy(dx: badgeRect.width * 0.24, dy: badgeRect.height * 0.22)
            context.stroke(
                Path(ellipseIn: oRect),
                with: .color(.white),
                style: StrokeStyle(lineWidth: max(1.6, w * 0.10))
            )
        }
    }
}

private struct PhoneFeishuBrandIcon: View {
    let connected: Bool
    var size: CGFloat = 32

    var body: some View {
        let radius = size * 0.24
        ZStack(alignment: .bottomTrailing) {
            ZStack {
                RoundedRectangle(cornerRadius: radius, style: .continuous)
                    .fill(Color.white)
                    .overlay {
                        RoundedRectangle(cornerRadius: radius, style: .continuous)
                            .strokeBorder(Color.black.opacity(0.08), lineWidth: 0.5)
                    }

                Canvas { context, size in
                    let w = size.width
                    let h = size.height

                    var upper = Path()
                    upper.move(to: CGPoint(x: w * 0.20, y: h * 0.22))
                    upper.addLine(to: CGPoint(x: w * 0.80, y: h * 0.45))
                    upper.addLine(to: CGPoint(x: w * 0.48, y: h * 0.62))
                    upper.addLine(to: CGPoint(x: w * 0.20, y: h * 0.48))
                    upper.closeSubpath()
                    context.fill(
                        upper,
                        with: .linearGradient(
                            Gradient(colors: [
                                Color(red: 0.00, green: 0.84, blue: 0.73),
                                Color(red: 0.00, green: 0.75, blue: 0.67),
                            ]),
                            startPoint: CGPoint(x: w * 0.2, y: h * 0.2),
                            endPoint: CGPoint(x: w * 0.8, y: h * 0.5)
                        )
                    )

                    var lower = Path()
                    lower.move(to: CGPoint(x: w * 0.20, y: h * 0.48))
                    lower.addLine(to: CGPoint(x: w * 0.82, y: h * 0.52))
                    lower.addLine(to: CGPoint(x: w * 0.36, y: h * 0.80))
                    lower.addLine(to: CGPoint(x: w * 0.20, y: h * 0.68))
                    lower.closeSubpath()
                    context.fill(
                        lower,
                        with: .linearGradient(
                            Gradient(colors: [
                                Color(red: 0.20, green: 0.44, blue: 1.00),
                                Color(red: 0.08, green: 0.34, blue: 0.94),
                            ]),
                            startPoint: CGPoint(x: w * 0.2, y: h * 0.5),
                            endPoint: CGPoint(x: w * 0.8, y: h * 0.8)
                        )
                    )

                    var fold = Path()
                    fold.move(to: CGPoint(x: w * 0.20, y: h * 0.48))
                    fold.addLine(to: CGPoint(x: w * 0.56, y: h * 0.50))
                    fold.addLine(to: CGPoint(x: w * 0.44, y: h * 0.61))
                    fold.closeSubpath()
                    context.fill(fold, with: .color(Color(red: 0.07, green: 0.24, blue: 0.61)))
                }
                .frame(width: size * 0.84, height: size * 0.84)
            }
            .frame(width: size, height: size)

            if connected {
                Circle()
                    .fill(Color.green)
                    .frame(width: 9, height: 9)
                    .overlay(Circle().stroke(MoMoPalette.paper, lineWidth: 1.5))
                    .offset(x: 2, y: 2)
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}
