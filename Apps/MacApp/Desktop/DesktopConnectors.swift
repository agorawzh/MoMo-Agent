import AppKit
import SwiftUI

private struct FeishuAuthorization: Decodable {
    let authorize_url: URL
    let redirect_uri: String
    let expires_at: Double
}

private extension View {
    func watchFeishuAuthorization(until deadline: Double?, refresh: @escaping @MainActor () async -> Void) -> some View {
        task(id: deadline) {
            guard let deadline else { return }
            repeat {
                do { try await Task.sleep(for: .seconds(2)) } catch { return }
                await refresh()
            } while !Task.isCancelled && Date.now.timeIntervalSince1970 < deadline
        }
    }
}

private struct ConnectorsStatusResponse: Decodable {
    struct FeishuStatus: Decodable {
        let enabled: Bool
        let connected: Bool
        let pending: Bool?
        let expires_at: Double?
        let redirect_uri: String?
        let domain: String
        let app_id: String
        let has_secret: Bool
        let account_label: String
        let last_synced: Double?
        let last_error: String?
        let item_count: Int
    }

    struct EmailStatus: Decodable {
        let enabled: Bool
        let connected: Bool
        let provider: String
        let pending: Bool
        let has_api_key: Bool
        let needs_reconnect: Bool
        let account_label: String
        let last_synced: Double?
        let last_error: String?
        let item_count: Int
    }

    struct ConnectorsBlock: Decodable {
        let feishu: FeishuStatus
        let email: EmailStatus
    }

    let connectors: ConnectorsBlock
}

struct DesktopConnectorsView: View {
    private enum CategoryFilter: String, CaseIterable, Identifiable {
        case all = "全部"
        case mail = "邮箱"
        case collab = "办公协作"
        var id: Self { self }
    }

    let model: DesktopModel
    @Environment(\.dismiss) private var dismiss

    @State private var status: ConnectorsStatusResponse?
    @State private var busyConnector: String?
    @State private var errorMessage: String?

    @State private var categoryFilter: CategoryFilter = .all
    @State private var connectedOnly = false
    @State private var showingFeishuManage = false
    @State private var confirmingFeishuDisconnect = false

    @State private var expandFeishuManual = false
    @State private var feishuDomain = "feishu"
    @State private var feishuAppID = ""
    @State private var feishuAppSecret = ""
    @State private var feishuDeadline: Double?
    @State private var feishuRedirectURI = ""

    private var mailConnected: Bool { status?.connectors.email.connected == true }
    private var feishuConnected: Bool { status?.connectors.feishu.connected == true }

    private var showMailSection: Bool {
        guard categoryFilter == .all || categoryFilter == .mail else { return false }
        if !connectedOnly { return true }
        return status == nil || mailConnected
    }

    private var showCollabSection: Bool {
        guard categoryFilter == .all || categoryFilter == .collab else { return false }
        if !connectedOnly { return true }
        return feishuConnected
    }

    var body: some View {
        Form {
            Section {
                filterBar
            }

            if showMailSection {
                EmailConnectorsSection(
                    model: model,
                    status: status?.connectors.email,
                    presentation: .settings,
                    connectedOnly: connectedOnly
                ) {
                    await refreshStatus(hydrateFields: false)
                }
            }

            if showCollabSection {
                Section("办公协作") {
                    feishuRow
                }
            }

            if connectedOnly && !showMailSection && !showCollabSection {
                Section {
                    Text("暂无已连接的应用")
                        .font(.system(size: 13))
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .center)
                        .padding(.vertical, 12)
                }
            }

            if let errorMessage, !errorMessage.isEmpty {
                Section {
                    Text(errorMessage)
                        .font(.system(size: 12))
                        .foregroundStyle(MoMoPalette.failure)
                        .textSelection(.enabled)
                }
            }
        }
        .formStyle(.grouped)
        .task { await refreshStatus(hydrateFields: true) }
        .watchFeishuAuthorization(until: feishuDeadline) { await refreshStatus(hydrateFields: false) }
        .sheet(isPresented: $showingFeishuManage) {
            FeishuAppManageSheet(
                status: status?.connectors.feishu,
                busy: busyConnector == "feishu",
                domain: $feishuDomain,
                appID: $feishuAppID,
                appSecret: $feishuAppSecret,
                expandManual: $expandFeishuManual,
                waitingCallback: feishuDeadline != nil && !feishuRedirectURI.isEmpty,
                redirectURI: feishuRedirectURI,
                errorMessage: errorMessage,
                onAskMoMo: { reconnect in
                    showingFeishuManage = false
                    askMoMoToConfigureFeishu(reconnect: reconnect)
                },
                onStartOAuth: {
                    Task { await startFeishuOAuth() }
                },
                onSync: {
                    Task { await syncNow("feishu") }
                },
                onRequestDisconnect: {
                    showingFeishuManage = false
                    confirmingFeishuDisconnect = true
                }
            )
        }
        .confirmationDialog(
            "断开飞书连接？",
            isPresented: $confirmingFeishuDisconnect,
            titleVisibility: .visible
        ) {
            Button("断开连接", role: .destructive) {
                Task { await disconnect("feishu") }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("MoMo 将无法再同步飞书消息和云文档，已同步的内容会保留。")
        }
    }

    // MARK: - Linger-Style Filter Bar

    private var filterBar: some View {
        HStack(spacing: 8) {
            HStack(spacing: 6) {
                ForEach(CategoryFilter.allCases) { item in
                    let selected = categoryFilter == item
                    Button {
                        categoryFilter = item
                    } label: {
                        Text(LocalizedStringKey(item.rawValue))
                            .font(.system(size: 12.5, weight: selected ? .medium : .regular))
                            .foregroundStyle(selected ? MoMoPalette.ink : .secondary)
                            .padding(.horizontal, 10)
                            .frame(height: 26)
                            .background(
                                selected ? MoMoPalette.activeFill : Color.clear,
                                in: Capsule()
                            )
                            .overlay {
                                if !selected {
                                    Capsule()
                                        .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.75)
                                }
                            }
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(selected ? .isSelected : [])
                }
            }

            Spacer(minLength: 12)

            Toggle("仅看已连接", isOn: $connectedOnly)
                .toggleStyle(.switch)
                .controlSize(.small)
                .font(.system(size: 12.5))
                .foregroundStyle(.secondary)
                .accessibilityIdentifier("connectors.filter.connectedOnly")
        }
        .padding(.vertical, 1)
    }

    // MARK: - Feishu (Linger-Style Clean Card Row)

    private var feishuRow: some View {
        let fs = status?.connectors.feishu
        let connected = fs?.connected == true
        let pending = fs?.pending == true
        return HStack(spacing: 12) {
            Button {
                showingFeishuManage = true
            } label: {
                HStack(spacing: 12) {
                    FeishuConnectorIcon(connected: connected)

                    VStack(alignment: .leading, spacing: 2) {
                        Text("飞书")
                            .font(.system(size: 14, weight: .medium))
                            .foregroundStyle(MoMoPalette.ink)
                        if connected {
                            HStack(spacing: 5) {
                                Circle()
                                    .fill(MoMoPalette.success)
                                    .frame(width: 6, height: 6)
                                Text("已连接")
                                    .font(.system(size: 11.5))
                                    .foregroundStyle(.secondary)
                            }
                        } else if pending {
                            HStack(spacing: 5) {
                                ProgressView()
                                    .controlSize(.mini)
                                    .scaleEffect(0.75)
                                Text("正在授权…")
                                    .font(.system(size: 11.5))
                                    .foregroundStyle(.secondary)
                            }
                        } else if let err = fs?.last_error, !err.isEmpty {
                            Text(err)
                                .font(.system(size: 11.5))
                                .foregroundStyle(MoMoPalette.failure)
                                .lineLimit(1)
                        } else {
                            Text("消息与文档")
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                        }
                    }

                    Spacer(minLength: 8)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("飞书")

            if connected {
                Menu {
                    Button("管理") { showingFeishuManage = true }
                    Button("让 MoMo 排查") { askMoMoToConfigureFeishu(reconnect: true) }
                    Divider()
                    Button("断开连接", role: .destructive) { confirmingFeishuDisconnect = true }
                } label: {
                    Image(systemName: "ellipsis.circle")
                        .font(.system(size: 14))
                        .foregroundStyle(.secondary)
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                .accessibilityLabel("飞书操作")
            } else {
                Button(pending ? "继续授权" : "连接") {
                    if pending { expandFeishuManual = true }
                    showingFeishuManage = true
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(busyConnector != nil)
                .accessibilityLabel("连接飞书")
            }
        }
        .padding(.vertical, 3)
    }

    // MARK: - AI-Native Handoff

    private func askMoMoToConfigureFeishu(reconnect: Bool) {
        errorMessage = nil
        guard let store = model.taskStore else {
            errorMessage = "MoMo 尚未在线，请稍候再试。"
            return
        }
        let prompt = reconnect
            ? "帮我检查一下飞书连接器的状态和同步情况，如有问题请帮我修好，需要我授权时告诉我。"
            : "帮我接入飞书连接器，只读同步我的飞书群聊消息和云文档。"
        do {
            try store.enqueueIndependentMessage(prompt)
            dismiss()
            if let mainWindow = NSApp.windows.first(where: { $0.canBecomeMain && !$0.title.localizedCaseInsensitiveContains("setting") && !$0.title.contains("设置") }) {
                mainWindow.makeKeyAndOrderFront(nil)
            }
            NSApp.activate(ignoringOtherApps: true)
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    // MARK: - API Actions

    private func refreshStatus(hydrateFields: Bool) async {
        errorMessage = nil
        do {
            let data = try await model.contextAPIRequest(path: "/v1/connectors")
            let decoded = try JSONDecoder().decode(ConnectorsStatusResponse.self, from: data)
            status = decoded
            if hydrateFields {
                let fs = decoded.connectors.feishu
                feishuDomain = fs.domain
                if !fs.app_id.isEmpty { feishuAppID = fs.app_id }
            }
            let fs = decoded.connectors.feishu
            let wasWaiting = feishuDeadline != nil
            feishuDeadline = fs.pending == true ? fs.expires_at : nil
            feishuRedirectURI = fs.redirect_uri ?? ""
            if fs.pending == true {
                expandFeishuManual = true
            } else if wasWaiting, let error = fs.last_error {
                errorMessage = error
            } else if fs.connected {
                feishuAppSecret = ""
                expandFeishuManual = false
            } else if wasWaiting {
                errorMessage = "飞书授权已中断，请重新授权。"
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func startFeishuOAuth() async {
        busyConnector = "feishu"
        errorMessage = nil
        defer { busyConnector = nil }
        do {
            var payload: [String: Any] = ["domain": feishuDomain, "app_id": feishuAppID]
            if !feishuAppSecret.isEmpty { payload["app_secret"] = feishuAppSecret }
            let data = try await model.contextAPIRequest(path: "/v1/connectors/feishu/oauth/start", method: "POST", body: payload)
            let authorization = try JSONDecoder().decode(FeishuAuthorization.self, from: data)
            feishuRedirectURI = authorization.redirect_uri
            feishuDeadline = authorization.expires_at
            if !NSWorkspace.shared.open(authorization.authorize_url) {
                errorMessage = "无法打开浏览器，请设置默认浏览器后重新授权。"
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func syncNow(_ connector: String) async {
        busyConnector = connector
        errorMessage = nil
        defer { busyConnector = nil }
        do {
            let data = try await model.contextAPIRequest(path: "/v1/connectors/sync", method: "POST", body: ["connector": connector])
            let result = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            let sync = (result?["results"] as? [String: [String: Any]])?[connector]
            await refreshStatus(hydrateFields: false)
            if let message = (sync?["error"] ?? sync?["warning"]) as? String {
                errorMessage = message
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func disconnect(_ connector: String) async {
        busyConnector = connector
        errorMessage = nil
        defer { busyConnector = nil }
        do {
            _ = try await model.contextAPIRequest(path: "/v1/connectors/disconnect", method: "POST", body: ["connector": connector, "clear_data": false])
            await refreshStatus(hydrateFields: false)
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}

// MARK: - Linger-Style Feishu Manage Sheet

private struct FeishuAppManageSheet: View {
    let status: ConnectorsStatusResponse.FeishuStatus?
    let busy: Bool
    @Binding var domain: String
    @Binding var appID: String
    @Binding var appSecret: String
    @Binding var expandManual: Bool
    let waitingCallback: Bool
    let redirectURI: String
    let errorMessage: String?
    let onAskMoMo: (Bool) -> Void
    let onStartOAuth: () -> Void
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
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                FeishuConnectorIcon(connected: isConnected)
                Text("飞书")
                    .font(.system(size: 16, weight: .semibold))
                    .foregroundStyle(MoMoPalette.ink)
                Spacer()
                Button { dismiss() } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .frame(width: 24, height: 24)
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .keyboardShortcut(.cancelAction)
                .accessibilityLabel("关闭")
            }
            .padding(.horizontal, 20)
            .padding(.top, 18)
            .padding(.bottom, 12)

            VStack(alignment: .leading, spacing: 14) {
                Text("只读同步飞书群聊消息与云文档，帮助 MoMo 整理记忆与主动提醒。")
                    .font(.system(size: 12.5))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)

                if isConnected, let fs = status {
                    connectedCard(fs)
                } else {
                    HStack(spacing: 10) {
                        Button {
                            onAskMoMo(false)
                        } label: {
                            HStack(spacing: 6) {
                                Image(systemName: "plus")
                                    .font(.system(size: 11.5, weight: .semibold))
                                Text("让 MoMo 帮我配置")
                            }
                        }
                        .buttonStyle(DesktopSetupButton(filled: true, minimumHeight: 32, fontSize: 13))
                        .disabled(busy)

                        Button(expandManual ? "收起手动凭证" : "手动填写凭证") {
                            withAnimation(.easeInOut(duration: 0.16)) {
                                expandManual.toggle()
                            }
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.regular)
                        .disabled(busy)
                    }
                }

                if expandManual {
                    manualCredentialsBox
                }

                if waitingCallback {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text(redirectURI)
                            .font(.system(size: 11, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                            .lineLimit(1)
                        Spacer()
                        Button("复制") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(redirectURI, forType: .string)
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.mini)
                    }
                }

                if let errorMessage, !errorMessage.isEmpty {
                    Text(errorMessage)
                        .font(.system(size: 12))
                        .foregroundStyle(MoMoPalette.failure)
                        .textSelection(.enabled)
                }
            }
            .padding(.horizontal, 20)
            .padding(.bottom, 18)
        }
        .frame(width: 440)
        .background(MoMoPalette.paper)
    }

    private func connectedCard(_ fs: ConnectorsStatusResponse.FeishuStatus) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 5) {
                    Text(fs.account_label.isEmpty ? (fs.app_id.isEmpty ? "飞书" : fs.app_id) : fs.account_label)
                        .font(.system(size: 13.5, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)
                        .lineLimit(1)

                    HStack(spacing: 7) {
                        Text("正常")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(MoMoPalette.success)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 1.5)
                            .background(MoMoPalette.successBackground, in: Capsule())

                        let syncDetail: String = {
                            var parts = ["\(fs.item_count) 条"]
                            if let synced = fs.last_synced {
                                parts.append("同步于 \(Self.syncFormatter.string(from: Date(timeIntervalSince1970: synced)))")
                            }
                            return parts.joined(separator: " · ")
                        }()
                        Text(syncDetail)
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                    }
                }

                Spacer(minLength: 8)

                Button { onSync() } label: {
                    if busy {
                        ProgressView().controlSize(.mini)
                    } else {
                        Image(systemName: "arrow.clockwise")
                            .font(.system(size: 12.5, weight: .medium))
                    }
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(busy)
                .help("立即同步")
                .accessibilityLabel("同步飞书")

                Button(role: .destructive) { onRequestDisconnect() } label: {
                    Image(systemName: "trash")
                        .font(.system(size: 12.5, weight: .medium))
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(busy)
                .help("断开连接")
                .accessibilityLabel("断开飞书连接")
            }

            HStack(spacing: 10) {
                Button("让 MoMo 排查") { onAskMoMo(true) }
                    .buttonStyle(.plain)
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                Button(expandManual ? "收起重新授权" : "重新授权") {
                    withAnimation(.easeInOut(duration: 0.16)) { expandManual.toggle() }
                }
                .buttonStyle(.plain)
                .font(.system(size: 12))
                .foregroundStyle(.secondary)
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(MoMoPalette.pane, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.75)
        }
    }

    private var manualCredentialsBox: some View {
        VStack(alignment: .leading, spacing: 10) {
            Picker("区域", selection: $domain) {
                Text("飞书").tag("feishu")
                Text("Lark").tag("lark")
            }
            .pickerStyle(.segmented)

            TextField("App ID", text: $appID, prompt: Text(verbatim: "cli_xxxxxxxx"))
                .textFieldStyle(.roundedBorder)

            SecureField("App Secret", text: $appSecret, prompt: Text(status?.has_secret == true ? "已保存" : "App Secret"))
                .textFieldStyle(.roundedBorder)

            HStack {
                Spacer()
                Button("授权登录") { onStartOAuth() }
                    .buttonStyle(DesktopSetupButton(filled: true, minimumHeight: 28, fontSize: 12))
                    .disabled(busy || appID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(12)
        .background(MoMoPalette.pane, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.75)
        }
    }
}

// MARK: - Onboarding Step

struct DesktopOnboardingConnectors: View {
    @Bindable var model: DesktopModel

    @State private var status: ConnectorsStatusResponse?
    @State private var busyConnector: String?
    @State private var errorMessage: String?

    @State private var expandFeishu = false
    @State private var feishuDomain = "feishu"
    @State private var feishuAppID = ""
    @State private var feishuAppSecret = ""
    @State private var feishuDeadline: Double?
    @State private var feishuRedirectURI = ""

    private var anyConnected: Bool {
        status?.connectors.feishu.connected == true || status?.connectors.email.connected == true
    }

    var body: some View {
        VStack(spacing: 24) {
            PersonalAgentSlot(size: 64, active: busyConnector != nil, expression: anyConnected ? .settled : .present)

            Text("连接飞书与邮件")
                .font(.system(size: 28, weight: .semibold))
                .accessibilityAddTraits(.isHeader)

            VStack(spacing: 0) {
                onboardingRow(
                    title: "飞书",
                    connected: status?.connectors.feishu.connected == true,
                    account: status?.connectors.feishu.account_label ?? "",
                    expanded: $expandFeishu
                ) {
                    FeishuConnectorIcon(connected: status?.connectors.feishu.connected == true)
                }

                if expandFeishu {
                    VStack(spacing: 8) {
                        Picker("", selection: $feishuDomain) {
                            Text("飞书").tag("feishu")
                            Text("Lark").tag("lark")
                        }
                        .labelsHidden()
                        .pickerStyle(.segmented)
                        TextField("", text: $feishuAppID, prompt: Text(verbatim: "App ID"))
                            .labelsHidden()
                            .textFieldStyle(.roundedBorder)
                        SecureField("", text: $feishuAppSecret, prompt: Text("App Secret"))
                            .labelsHidden()
                            .textFieldStyle(.roundedBorder)
                        if feishuDeadline != nil, !feishuRedirectURI.isEmpty {
                            HStack(spacing: 6) {
                                ProgressView().controlSize(.mini)
                                Text(feishuRedirectURI)
                                    .font(.system(size: 11, design: .monospaced))
                                    .foregroundStyle(.secondary)
                                    .lineLimit(1)
                                    .textSelection(.enabled)
                                Spacer()
                                Button("复制") {
                                    NSPasteboard.general.clearContents()
                                    NSPasteboard.general.setString(feishuRedirectURI, forType: .string)
                                }
                                .buttonStyle(.bordered)
                                .controlSize(.mini)
                            }
                        }
                        HStack {
                            Spacer()
                            Button("授权登录") { Task { await startFeishuOAuth() } }
                                .buttonStyle(DesktopSetupButton(filled: true, minimumHeight: 28, fontSize: 12))
                                .disabled(busyConnector != nil || feishuAppID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        }
                    }
                    .padding(.bottom, 12)
                }

                Rectangle().fill(MoMoPalette.borderSubtle).frame(height: 0.5)

                EmailConnectorsSection(
                    model: model,
                    status: status?.connectors.email,
                    presentation: .onboarding
                ) {
                    await refreshStatus()
                }
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 6)
            .momoElevatedCard(cornerRadius: 18)

            if let errorMessage, !errorMessage.isEmpty {
                Text(errorMessage)
                    .font(.system(size: 12))
                    .foregroundStyle(MoMoPalette.failure)
                    .textSelection(.enabled)
            }

            Button(anyConnected ? "继续" : "稍后设置") { model.advanceSetup(.pair) }
                .buttonStyle(DesktopSetupButton())
                .accessibilityIdentifier(anyConnected ? "onboarding.connectorsContinue" : "onboarding.skipConnectors")

            Button("返回") { model.advanceSetup(.permissions) }
                .buttonStyle(.plain)
                .font(.system(size: 13))
                .foregroundStyle(.secondary)
                .disabled(busyConnector != nil)
                .accessibilityIdentifier("onboarding.connectorsBack")
        }
        .multilineTextAlignment(.center)
        .task { await refreshStatus() }
        .watchFeishuAuthorization(until: feishuDeadline) { await refreshStatus() }
    }

    @ViewBuilder
    private func onboardingRow<Icon: View>(
        title: String,
        connected: Bool,
        account: String,
        expanded: Binding<Bool>,
        @ViewBuilder icon: () -> Icon
    ) -> some View {
        HStack(spacing: 12) {
            icon()
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.system(size: 14, weight: .medium))
                if connected, !account.isEmpty {
                    Text(account)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
            .multilineTextAlignment(.leading)

            Spacer(minLength: 8)

            if connected {
                Label("已连接", systemImage: "checkmark.circle.fill")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.success)
            } else {
                Button("让 MoMo 配") {
                    handoffFeishuToMoMo()
                }
                .buttonStyle(DesktopSetupButton(filled: true, minimumHeight: 28, fontSize: 12))
                .disabled(busyConnector != nil)

                Button(expanded.wrappedValue ? "收起" : "手动") {
                    withAnimation(.easeInOut(duration: 0.16)) {
                        expanded.wrappedValue.toggle()
                    }
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(busyConnector != nil)
            }
        }
        .padding(.vertical, 12)
    }

    private func handoffFeishuToMoMo() {
        errorMessage = nil
        let prompt = "帮我接入飞书连接器，只读同步我的飞书群聊消息和云文档。"
        if let store = model.taskStore {
            do {
                try store.enqueueIndependentMessage(prompt)
                model.advanceSetup(.completed)
            } catch {
                errorMessage = error.localizedDescription
            }
        } else {
            errorMessage = "MoMo 尚未就绪，请稍候再试。"
        }
    }

    private func refreshStatus() async {
        errorMessage = nil
        do {
            let data = try await model.contextAPIRequest(path: "/v1/connectors")
            let decoded = try JSONDecoder().decode(ConnectorsStatusResponse.self, from: data)
            status = decoded
            let fs = decoded.connectors.feishu
            let wasWaiting = feishuDeadline != nil
            feishuDeadline = fs.pending == true ? fs.expires_at : nil
            feishuRedirectURI = fs.redirect_uri ?? ""
            if fs.pending == true {
                expandFeishu = true
            } else if wasWaiting, let error = fs.last_error {
                errorMessage = error
            } else if fs.connected {
                feishuAppSecret = ""
                expandFeishu = false
            } else if wasWaiting {
                errorMessage = "飞书授权已中断，请重新授权。"
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func startFeishuOAuth() async {
        busyConnector = "feishu"
        errorMessage = nil
        defer { busyConnector = nil }
        do {
            var payload: [String: Any] = ["domain": feishuDomain, "app_id": feishuAppID]
            if !feishuAppSecret.isEmpty { payload["app_secret"] = feishuAppSecret }
            let data = try await model.contextAPIRequest(path: "/v1/connectors/feishu/oauth/start", method: "POST", body: payload)
            let authorization = try JSONDecoder().decode(FeishuAuthorization.self, from: data)
            feishuRedirectURI = authorization.redirect_uri
            feishuDeadline = authorization.expires_at
            if !NSWorkspace.shared.open(authorization.authorize_url) {
                errorMessage = "无法打开浏览器，请设置默认浏览器后重新授权。"
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }


}

// MARK: - Apple Settings-Style Connector Icons

struct FeishuConnectorIcon: View {
    let connected: Bool

    private static let installedAppIcon: NSImage? = {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let candidates = [
            "/Applications/Feishu.app",
            "/Applications/Lark.app",
            "\(home)/Applications/Feishu.app",
            "\(home)/Applications/Lark.app",
        ]
        for path in candidates where FileManager.default.fileExists(atPath: path) {
            return NSWorkspace.shared.icon(forFile: path)
        }
        return nil
    }()

    var body: some View {
        ZStack(alignment: .bottomTrailing) {
            if let appIcon = Self.installedAppIcon {
                Image(nsImage: appIcon)
                    .resizable()
                    .interpolation(.high)
                    .frame(width: 28, height: 28)
            } else {
                ZStack {
                    RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                        .fill(Color.white)
                        .overlay(
                            RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                                .strokeBorder(Color.black.opacity(0.08), lineWidth: 0.5)
                        )
                        .shadow(color: .black.opacity(0.08), radius: 1, y: 0.5)

                    Canvas { context, size in
                        let w = size.width
                        let h = size.height

                        // Upper teal-green Feishu/Lark wing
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

                        // Lower signature blue Feishu/Lark wing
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

                        // Inner overlap fold
                        var fold = Path()
                        fold.move(to: CGPoint(x: w * 0.20, y: h * 0.48))
                        fold.addLine(to: CGPoint(x: w * 0.56, y: h * 0.50))
                        fold.addLine(to: CGPoint(x: w * 0.44, y: h * 0.61))
                        fold.closeSubpath()
                        context.fill(fold, with: .color(Color(red: 0.07, green: 0.24, blue: 0.61)))
                    }
                    .frame(width: 24, height: 24)
                }
                .frame(width: 28, height: 28)
            }

            if connected {
                Circle()
                    .fill(Color.green)
                    .frame(width: 8, height: 8)
                    .overlay(Circle().stroke(Color(nsColor: .windowBackgroundColor), lineWidth: 1.5))
                    .offset(x: 2, y: 2)
            }
        }
        .frame(width: 28, height: 28)
    }
}

struct MailConnectorIcon: View {
    let connected: Bool

    var body: some View {
        ZStack(alignment: .bottomTrailing) {
            ZStack {
                RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                    .fill(
                        LinearGradient(
                            colors: [
                                Color(red: 0.29, green: 0.71, blue: 1.00),
                                Color(red: 0.09, green: 0.41, blue: 0.95),
                            ],
                            startPoint: .top,
                            endPoint: .bottom
                        )
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                            .strokeBorder(Color.white.opacity(0.18), lineWidth: 0.5)
                    )
                    .shadow(color: .black.opacity(0.10), radius: 1, y: 0.5)

                Image(systemName: "envelope.fill")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundStyle(.white)
            }
            .frame(width: 28, height: 28)

            if connected {
                Circle()
                    .fill(Color.green)
                    .frame(width: 8, height: 8)
                    .overlay(Circle().stroke(Color(nsColor: .windowBackgroundColor), lineWidth: 1.5))
                    .offset(x: 2, y: 2)
            }
        }
        .frame(width: 28, height: 28)
    }
}

// MARK: - Linger-Inspired Mail Connectors (Gmail & Outlook via Composio Managed Auth)

private enum MailProvider: String, CaseIterable, Identifiable {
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
        "只读同步最近 7 天收件箱邮件，帮助 MoMo 整理记忆与今日回顾。"
    }

    var other: MailProvider {
        self == .gmail ? .outlook : .gmail
    }
}

private struct EmailKeySetupRequest: Identifiable {
    enum Mode {
        case connect(MailProvider)
        case replaceKey
    }

    let id = UUID()
    let mode: Mode
    let keyRejected: Bool

    var targetProvider: MailProvider? {
        if case .connect(let provider) = mode { return provider }
        return nil
    }
}

/// First-class Gmail & Outlook connector cards modeled after Linger's Connected Apps flow:
/// - Direct 1-click OAuth when Composio API key is already saved.
/// - Focused modal sheet with key link, visibility toggle, Read All + Write All permission reminder,
///   live key validation, and in-place transition to the browser authorization button when no key is configured.
/// - Instant loopback return + foreground app-activation refresh + gentle fallback poll.
private struct EmailConnectorsSection: View {
    enum Presentation {
        case settings
        case onboarding
    }

    let model: DesktopModel
    let status: ConnectorsStatusResponse.EmailStatus?
    let presentation: Presentation
    var connectedOnly: Bool = false
    let refresh: () async -> Void

    @State private var busyProvider: MailProvider?
    @State private var syncing = false
    @State private var checking = false
    @State private var rowError: (provider: MailProvider?, message: String)?
    @State private var setupRequest: EmailKeySetupRequest?
    @State private var managingProvider: MailProvider?
    @State private var disconnectingProvider: MailProvider?
    @State private var polling = true
    @Environment(\.accessibilityReduceMotion) private var reducedMotion

    private static let syncTimeFormatter: DateFormatter = {
        let fmt = DateFormatter()
        fmt.dateFormat = "MM-dd HH:mm"
        return fmt
    }()

    private var activeProvider: MailProvider? {
        guard let status, status.connected else { return nil }
        return MailProvider(rawValue: status.provider)
    }

    private var pendingProvider: MailProvider? {
        guard let status, status.pending, !status.connected else { return nil }
        return MailProvider(rawValue: status.provider)
    }

    var body: some View {
        Group {
            if presentation == .settings {
                Section("邮箱") {
                    rowsContent
                }
            } else {
                VStack(spacing: 0) {
                    rowsContent
                }
            }
        }
        .sheet(item: $setupRequest) { request in
            EmailConnectSetupSheet(
                model: model,
                request: request,
                onKeySaved: {
                    await refresh()
                },
                onProceedAuthorize: { provider in
                    Task { await startOAuth(for: provider) }
                }
            )
        }
        .sheet(item: $managingProvider) { provider in
            EmailAppManageSheet(
                provider: provider,
                status: status,
                syncing: syncing,
                checking: checking,
                busy: busyProvider != nil,
                onConnect: {
                    managingProvider = nil
                    handleConnectTap(for: provider)
                },
                onResumeAuthorize: {
                    Task { await startOAuth(for: provider) }
                },
                onCheckConnection: {
                    Task { await checkPending(automatic: false) }
                },
                onSync: {
                    Task { await syncEmail() }
                },
                onReplaceKey: {
                    managingProvider = nil
                    setupRequest = EmailKeySetupRequest(mode: .replaceKey, keyRejected: false)
                },
                onRequestDisconnect: {
                    managingProvider = nil
                    disconnectingProvider = provider
                }
            )
        }
        .confirmationDialog(
            "断开账号连接？",
            isPresented: Binding(
                get: { disconnectingProvider != nil },
                set: { if !$0 { disconnectingProvider = nil } }
            ),
            titleVisibility: .visible
        ) {
            if disconnectingProvider != nil {
                Button("断开连接", role: .destructive) {
                    disconnectingProvider = nil
                    Task { await disconnectEmail() }
                }
                Button("取消", role: .cancel) {
                    disconnectingProvider = nil
                }
            }
        } message: {
            let label = status?.account_label ?? ""
            Text(
                label.isEmpty
                    ? "MoMo 将无法再访问这个邮箱，已同步的邮件内容会保留。"
                    : "MoMo 将无法再访问 \(label)，已同步的邮件内容会保留。"
            )
        }
        .task(id: status?.pending) {
            guard status?.pending == true else { return }
            polling = true
            for _ in 0..<72 {
                do { try await Task.sleep(for: .milliseconds(2500)) } catch { return }
                guard polling, !Task.isCancelled else { return }
                if busyProvider == nil && !checking {
                    await checkPending(automatic: true)
                }
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            guard status?.pending == true, busyProvider == nil, !checking else { return }
            Task { await checkPending(automatic: true) }
        }
    }

    @ViewBuilder
    private var rowsContent: some View {
        if status == nil {
            HStack(spacing: 10) {
                MailConnectorIcon(connected: false)
                Text("正在读取邮箱连接状态…")
                    .font(.system(size: 13))
                    .foregroundStyle(.secondary)
                Spacer()
                Button("重试") { Task { await refresh() } }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
            }
            .padding(.vertical, presentation == .onboarding ? 12 : 2)
        } else {
            let providers = connectedOnly
                ? MailProvider.allCases.filter { activeProvider == $0 }
                : MailProvider.allCases
            ForEach(Array(providers.enumerated()), id: \.element.id) { index, provider in
                if presentation == .onboarding && index > 0 {
                    Rectangle().fill(MoMoPalette.borderSubtle).frame(height: 0.5)
                }
                providerRow(for: provider)
            }

            if status?.needs_reconnect == true {
                HStack(spacing: 6) {
                    Image(systemName: "exclamationmark.circle.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(.orange)
                    Text("旧邮箱连接需要重新授权，已同步的邮件仍可搜索。")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                    Spacer()
                }
                .padding(.vertical, presentation == .onboarding ? 8 : 2)
            }

            if let message = rowError?.message ?? status?.last_error, !message.isEmpty {
                HStack(alignment: .top, spacing: 6) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 11.5))
                        .foregroundStyle(MoMoPalette.failure)
                        .padding(.top, 1)
                    Text(message)
                        .font(.system(size: 11.5))
                        .foregroundStyle(MoMoPalette.failure)
                        .textSelection(.enabled)
                        .multilineTextAlignment(.leading)
                    Spacer(minLength: 4)
                }
                .padding(.vertical, presentation == .onboarding ? 6 : 2)
            }
        }
    }

    private func providerRow(for provider: MailProvider) -> some View {
        let isConnected = activeProvider == provider
        let isPending = pendingProvider == provider
        let otherConnected = activeProvider != nil && activeProvider != provider
        let isStartingThis = busyProvider == provider

        return HStack(spacing: 12) {
            Button {
                if presentation == .settings {
                    managingProvider = provider
                } else if !isConnected && !otherConnected {
                    handleConnectTap(for: provider)
                }
            } label: {
                HStack(spacing: 12) {
                    EmailProviderIcon(
                        provider: provider,
                        connected: isConnected,
                        needsAttention: status?.needs_reconnect == true && !isConnected && !otherConnected,
                        size: 28
                    )

                    VStack(alignment: .leading, spacing: 2) {
                        Text(provider.displayName)
                            .font(.system(size: 14, weight: .medium))
                            .foregroundStyle(MoMoPalette.ink)

                        subtitleView(
                            provider: provider,
                            isConnected: isConnected,
                            isPending: isPending,
                            otherConnected: otherConnected,
                            isStartingThis: isStartingThis
                        )
                    }
                    .multilineTextAlignment(.leading)

                    Spacer(minLength: 8)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(provider.displayName)

            trailingActions(
                for: provider,
                isConnected: isConnected,
                isPending: isPending,
                otherConnected: otherConnected,
                isStartingThis: isStartingThis
            )
        }
        .padding(.vertical, presentation == .onboarding ? 12 : 3)
    }

    @ViewBuilder
    private func subtitleView(
        provider: MailProvider,
        isConnected: Bool,
        isPending: Bool,
        otherConnected: Bool,
        isStartingThis: Bool
    ) -> some View {
        if isConnected, let status {
            HStack(spacing: 5) {
                Circle()
                    .fill(MoMoPalette.success)
                    .frame(width: 6, height: 6)
                Text(presentation == .settings ? "已连接" : connectedMeta(status))
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
        } else if isPending || isStartingThis {
            HStack(spacing: 5) {
                ProgressView()
                    .controlSize(.mini)
                    .scaleEffect(0.75)
                Text(isStartingThis ? "正在打开授权…" : "正在授权…")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
            }
        } else if otherConnected, let activeProvider {
            Text("当前已连接 \(activeProvider.displayName)")
                .font(.system(size: 11.5))
                .foregroundStyle(.tertiary)
                .lineLimit(1)
        } else {
            Text(provider.shortSummary)
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
                .lineLimit(1)
        }
    }

    @ViewBuilder
    private func trailingActions(
        for provider: MailProvider,
        isConnected: Bool,
        isPending: Bool,
        otherConnected: Bool,
        isStartingThis: Bool
    ) -> some View {
        if isConnected {
            if presentation == .onboarding {
                Label("已连接", systemImage: "checkmark.circle.fill")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.success)
            } else {
                Menu {
                    Button("管理") { managingProvider = provider }
                    Button("更换 Composio 密钥") {
                        setupRequest = EmailKeySetupRequest(mode: .replaceKey, keyRejected: false)
                    }
                    Divider()
                    Button("断开连接", role: .destructive) {
                        disconnectingProvider = provider
                    }
                } label: {
                    Image(systemName: "ellipsis.circle")
                        .font(.system(size: 14))
                        .foregroundStyle(.secondary)
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                .accessibilityLabel("\(provider.displayName) 操作")
            }
        } else if isPending {
            HStack(spacing: 6) {
                Button("继续授权") {
                    Task { await startOAuth(for: provider) }
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(busyProvider != nil)

                Menu {
                    Button("重新检查") { Task { await checkPending(automatic: false) } }
                    Button("更换 Composio 密钥") {
                        setupRequest = EmailKeySetupRequest(mode: .replaceKey, keyRejected: false)
                    }
                    Divider()
                    Button("取消授权", role: .destructive) {
                        Task { await disconnectEmail() }
                    }
                } label: {
                    Image(systemName: "ellipsis.circle")
                        .font(.system(size: 14))
                        .foregroundStyle(.secondary)
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                .accessibilityLabel("\(provider.displayName) 授权选项")
            }
        } else if !otherConnected {
            Button {
                handleConnectTap(for: provider)
            } label: {
                Text("连接")
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .disabled(busyProvider != nil || isStartingThis)
            .accessibilityLabel("连接 \(provider.displayName)")
        } else if presentation == .settings {
            Button("管理") {
                managingProvider = provider
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .help("MoMo 当前支持同时连接一个邮箱，点击查看切换方式。")
        }
    }

    private func connectedMeta(_ status: ConnectorsStatusResponse.EmailStatus) -> String {
        var parts: [String] = []
        if !status.account_label.isEmpty {
            parts.append(status.account_label)
        } else {
            parts.append("已连接")
        }
        if status.item_count > 0 {
            parts.append("\(status.item_count) 封")
        }
        if let synced = status.last_synced {
            parts.append(Self.syncTimeFormatter.string(from: Date(timeIntervalSince1970: synced)))
        }
        return parts.joined(separator: " · ")
    }

    private func handleConnectTap(for provider: MailProvider) {
        rowError = nil
        if status?.has_api_key != true {
            setupRequest = EmailKeySetupRequest(mode: .connect(provider), keyRejected: false)
        } else {
            Task { await startOAuth(for: provider) }
        }
    }

    @MainActor
    private func startOAuth(for provider: MailProvider) async {
        guard busyProvider == nil else { return }
        busyProvider = provider
        rowError = nil
        defer { busyProvider = nil }
        do {
            let data = try await model.contextAPIRequest(
                path: "/v1/connectors/email/oauth/start",
                method: "POST",
                body: ["provider": provider.rawValue]
            )
            struct LinkResponse: Decodable { let authorize_url: URL }
            let link = try JSONDecoder().decode(LinkResponse.self, from: data)
            polling = true
            if !NSWorkspace.shared.open(link.authorize_url) {
                rowError = (provider, "无法打开浏览器，请点击「继续授权」重试。")
            }
        } catch let err as DesktopError where err.apiCode == "composio_key_rejected" {
            setupRequest = EmailKeySetupRequest(mode: .connect(provider), keyRejected: true)
            return
        } catch {
            rowError = (provider, error.localizedDescription)
            polling = false
        }
        await refresh()
    }

    @MainActor
    private func checkPending(automatic: Bool) async {
        guard !checking else { return }
        checking = true
        if !automatic { rowError = nil }
        defer { checking = false }
        do {
            _ = try await model.contextAPIRequest(path: "/v1/connectors/email/oauth/check", method: "POST", body: [:])
        } catch let err as DesktopError where err.apiCode == "composio_key_rejected" {
            polling = false
            if !automatic, let pendingProvider {
                setupRequest = EmailKeySetupRequest(mode: .connect(pendingProvider), keyRejected: true)
            }
        } catch {
            if !automatic {
                rowError = (pendingProvider, error.localizedDescription)
            }
            polling = false
        }
        await refresh()
    }

    @MainActor
    private func syncEmail() async {
        guard !syncing else { return }
        syncing = true
        rowError = nil
        defer { syncing = false }
        do {
            let data = try await model.contextAPIRequest(
                path: "/v1/connectors/sync",
                method: "POST",
                body: ["connector": "email"]
            )
            struct SyncResult: Decodable {
                struct MailResult: Decodable { let error: String? }
                let results: [String: MailResult]
            }
            if let syncErr = try JSONDecoder().decode(SyncResult.self, from: data).results["email"]?.error,
               !syncErr.isEmpty {
                rowError = (activeProvider, syncErr)
            }
        } catch {
            rowError = (activeProvider, error.localizedDescription)
        }
        await refresh()
    }

    @MainActor
    private func disconnectEmail() async {
        guard busyProvider == nil else { return }
        busyProvider = activeProvider ?? pendingProvider ?? .gmail
        rowError = nil
        polling = false
        defer { busyProvider = nil }
        do {
            _ = try await model.contextAPIRequest(
                path: "/v1/connectors/disconnect",
                method: "POST",
                body: ["connector": "email", "clear_data": false]
            )
        } catch {
            rowError = (nil, error.localizedDescription)
        }
        await refresh()
    }
}

// MARK: - Linger-Style Two-Step In-Place Connect / Key Setup Sheet

private struct EmailConnectSetupSheet: View {
    private static let composioKeysURL = URL(string: "https://dashboard.composio.dev/~/project/settings/api-keys")!

    let model: DesktopModel
    let request: EmailKeySetupRequest
    let onKeySaved: () async -> Void
    let onProceedAuthorize: (MailProvider) -> Void

    @Environment(\.dismiss) private var dismiss
    @Environment(\.accessibilityReduceMotion) private var reducedMotion
    @State private var apiKey = ""
    @State private var revealKey = false
    @State private var saving = false
    @State private var validationError: String?
    @State private var keyVerifiedForConnect = false
    @FocusState private var keyFieldFocused: Bool

    private var trimmedKey: String {
        apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var sheetTitle: String {
        if let provider = request.targetProvider {
            return "连接 \(provider.displayName)"
        }
        return "更新 Composio API 密钥"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if keyVerifiedForConnect, let provider = request.targetProvider {
                readyToAuthorizeContent(provider: provider)
            } else {
                enterKeyContent
            }
        }
        .frame(width: 430)
        .background(MoMoPalette.paper)
        .onAppear {
            keyFieldFocused = true
        }
    }

    private var enterKeyContent: some View {
        VStack(alignment: .leading, spacing: 0) {
            // Header
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 10) {
                    if let provider = request.targetProvider {
                        EmailProviderIcon(provider: provider, connected: false, size: 28)
                    } else {
                        MailConnectorIcon(connected: false)
                    }

                    Text(sheetTitle)
                        .font(.system(size: 15.5, weight: .semibold))
                        .foregroundStyle(MoMoPalette.ink)

                    Spacer(minLength: 8)

                    Button {
                        dismiss()
                    } label: {
                        Image(systemName: "xmark")
                            .font(.system(size: 11.5, weight: .semibold))
                            .foregroundStyle(.secondary)
                            .frame(width: 24, height: 24)
                            .contentShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .disabled(saving)
                    .keyboardShortcut(.cancelAction)
                    .accessibilityLabel("关闭")
                }

                if request.keyRejected {
                    Text("Composio 不再接受已保存的 API 密钥。请保存新的密钥，才能继续连接应用。")
                        .font(.system(size: 12.5))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            .padding(.horizontal, 20)
            .padding(.top, 18)
            .padding(.bottom, 14)

            // Body
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .firstTextBaseline) {
                    Text("Composio API 密钥")
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)

                    Spacer(minLength: 8)

                    Link(destination: Self.composioKeysURL) {
                        HStack(spacing: 3) {
                            Text("获取密钥")
                            Image(systemName: "arrow.up.right")
                                .font(.system(size: 10, weight: .semibold))
                        }
                        .font(.system(size: 12, weight: .medium))
                    }
                    .accessibilityLabel("前往 Composio 获取项目 API 密钥")
                }

                HStack(spacing: 6) {
                    Group {
                        if revealKey {
                            TextField("粘贴 API 密钥", text: $apiKey)
                        } else {
                            SecureField("粘贴 API 密钥", text: $apiKey)
                        }
                    }
                    .textFieldStyle(.plain)
                    .font(apiKey.isEmpty ? .system(size: 13) : .system(size: 12.5, design: .monospaced))
                    .focused($keyFieldFocused)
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
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(.secondary)
                            .frame(width: 24, height: 24)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .help(revealKey ? "隐藏 API 密钥" : "显示 API 密钥")
                    .accessibilityLabel(revealKey ? "隐藏 API 密钥" : "显示 API 密钥")
                }
                .padding(.horizontal, 10)
                .frame(height: 34)
                .background(MoMoPalette.pane, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                .overlay {
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .strokeBorder(
                            validationError != nil
                                ? MoMoPalette.failure.opacity(0.75)
                                : (keyFieldFocused ? MoMoPalette.borderFocus : MoMoPalette.borderDefault),
                            lineWidth: keyFieldFocused ? 1 : 0.75
                        )
                }

                // Linger's critical permission hint so users don't accidentally mint a read-only key.
                HStack(spacing: 4) {
                    Text("创建密钥时请选择")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                    permissionBadge("Read All")
                    Text("和")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                    permissionBadge("Write All")
                    Text("。")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                }
                .padding(.top, 2)

                if let validationError {
                    HStack(alignment: .top, spacing: 5) {
                        Image(systemName: "exclamationmark.circle.fill")
                            .font(.system(size: 11.5))
                            .padding(.top, 1)
                        Text(validationError)
                            .font(.system(size: 12))
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .foregroundStyle(MoMoPalette.failure)
                    .padding(.top, 2)
                }
            }
            .padding(.horizontal, 20)
            .padding(.bottom, 18)

            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)

            // Footer
            HStack(spacing: 8) {
                Spacer()
                Button("取消") { dismiss() }
                    .buttonStyle(.bordered)
                    .controlSize(.regular)
                    .disabled(saving)

                Button {
                    Task { await submitKey() }
                } label: {
                    HStack(spacing: 6) {
                        if saving {
                            ProgressView()
                                .controlSize(.mini)
                                .tint(MoMoPalette.canvas)
                        }
                        Text(saving ? "正在检查密钥…" : "保存密钥")
                    }
                }
                .buttonStyle(DesktopSetupButton(filled: true, minimumHeight: 30, fontSize: 12.5))
                .disabled(trimmedKey.isEmpty || saving)
                .keyboardShortcut(.defaultAction)
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 12)
        }
    }

    private func readyToAuthorizeContent(provider: MailProvider) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .top, spacing: 12) {
                EmailProviderIcon(provider: provider, connected: false, size: 32)

                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 7) {
                        Text("连接 \(provider.displayName)")
                            .font(.system(size: 15.5, weight: .semibold))
                            .foregroundStyle(MoMoPalette.ink)

                        HStack(spacing: 3) {
                            Image(systemName: "checkmark.circle.fill")
                                .font(.system(size: 10.5))
                            Text("密钥已验证")
                                .font(.system(size: 11, weight: .medium))
                        }
                        .foregroundStyle(MoMoPalette.success)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(MoMoPalette.successBackground, in: Capsule())
                    }

                    Text("即将打开浏览器完成只读授权，完成后会自动返回 MoMo Agent。")
                        .font(.system(size: 12.5))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }

                Spacer(minLength: 4)

                Button {
                    dismiss()
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .frame(width: 24, height: 24)
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .keyboardShortcut(.cancelAction)
                .accessibilityLabel("关闭")
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 18)

            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)

            HStack(spacing: 8) {
                Spacer()
                Button("取消") { dismiss() }
                    .buttonStyle(.bordered)
                    .controlSize(.regular)

                Button("连接 \(provider.displayName)") {
                    dismiss()
                    onProceedAuthorize(provider)
                }
                .buttonStyle(DesktopSetupButton(filled: true, minimumHeight: 30, fontSize: 12.5))
                .keyboardShortcut(.defaultAction)
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 12)
        }
    }

    private func permissionBadge(_ title: String) -> some View {
        Text(verbatim: title)
            .font(.system(size: 11, weight: .medium))
            .foregroundStyle(MoMoPalette.ink)
            .padding(.horizontal, 5.5)
            .padding(.vertical, 1.5)
            .background(MoMoPalette.ink.opacity(0.07), in: RoundedRectangle(cornerRadius: 4.5, style: .continuous))
    }

    @MainActor
    private func submitKey() async {
        guard !trimmedKey.isEmpty, !saving else { return }
        saving = true
        validationError = nil
        defer { saving = false }
        do {
            _ = try await model.contextAPIRequest(
                path: "/v1/connectors/email/key",
                method: "POST",
                body: ["api_key": trimmedKey]
            )
            apiKey = ""
            revealKey = false
            await onKeySaved()
            if request.targetProvider != nil {
                withAnimation(reducedMotion ? nil : .easeInOut(duration: 0.18)) {
                    keyVerifiedForConnect = true
                }
            } else {
                dismiss()
            }
        } catch {
            validationError = error.localizedDescription
        }
    }
}

// MARK: - Linger-Style Account Manage Sheet

private struct EmailAppManageSheet: View {
    let provider: MailProvider
    let status: ConnectorsStatusResponse.EmailStatus?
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

    private var otherConnectedProvider: MailProvider? {
        guard status?.connected == true, let raw = status?.provider, raw != provider.rawValue else { return nil }
        return MailProvider(rawValue: raw)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // Header
            HStack(spacing: 10) {
                EmailProviderIcon(provider: provider, connected: isConnectedHere, size: 28)
                Text(provider.displayName)
                    .font(.system(size: 16, weight: .semibold))
                    .foregroundStyle(MoMoPalette.ink)
                Spacer()
                Button {
                    dismiss()
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .frame(width: 24, height: 24)
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .keyboardShortcut(.cancelAction)
                .accessibilityLabel("关闭")
            }
            .padding(.horizontal, 20)
            .padding(.top, 18)
            .padding(.bottom, 12)

            VStack(alignment: .leading, spacing: 14) {
                Text(provider.capabilitySummary)
                    .font(.system(size: 12.5))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)

                if isConnectedHere, let status {
                    connectedCard(status)
                } else if isPendingHere {
                    pendingCard
                } else if let other = otherConnectedProvider {
                    HStack(spacing: 8) {
                        Image(systemName: "info.circle")
                            .font(.system(size: 13))
                            .foregroundStyle(.secondary)
                        Text("当前已连接 \(other.displayName)（\(status?.account_label ?? "")）。如需切换到 \(provider.displayName)，请先断开当前邮箱连接。")
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(MoMoPalette.pane, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                    .overlay {
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.75)
                    }
                } else {
                    Button {
                        onConnect()
                    } label: {
                        HStack(spacing: 6) {
                            Image(systemName: "plus")
                                .font(.system(size: 11.5, weight: .semibold))
                            Text("连接 \(provider.displayName)")
                        }
                    }
                    .buttonStyle(DesktopSetupButton(filled: true, minimumHeight: 32, fontSize: 13))
                    .disabled(busy)
                }
            }
            .padding(.horizontal, 20)
            .padding(.bottom, 18)

            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)

            // Quiet Composio API key management row
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 1.5) {
                    Text("Composio API 密钥")
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)
                    Text(status?.has_api_key == true ? "已配置项目密钥" : "首次连接邮箱时配置")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button(status?.has_api_key == true ? "更换密钥" : "配置密钥") {
                    onReplaceKey()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 12)
        }
        .frame(width: 440)
        .background(MoMoPalette.paper)
    }

    private func connectedCard(_ status: ConnectorsStatusResponse.EmailStatus) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 5) {
                    Text(status.account_label.isEmpty ? provider.displayName : status.account_label)
                        .font(.system(size: 13.5, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)
                        .lineLimit(1)
                        .textSelection(.enabled)

                    HStack(spacing: 7) {
                        Text("正常")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(MoMoPalette.success)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 1.5)
                            .background(MoMoPalette.successBackground, in: Capsule())

                        let syncDetail: String = {
                            var parts = ["\(status.item_count) 封邮件"]
                            if let synced = status.last_synced {
                                parts.append("同步于 \(Self.syncFormatter.string(from: Date(timeIntervalSince1970: synced)))")
                            }
                            return parts.joined(separator: " · ")
                        }()
                        Text(syncDetail)
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                    }
                }

                Spacer(minLength: 8)

                HStack(spacing: 4) {
                    Button(action: onSync) {
                        Group {
                            if syncing {
                                ProgressView().controlSize(.mini)
                            } else {
                                Image(systemName: "arrow.clockwise")
                                    .font(.system(size: 12.5, weight: .medium))
                            }
                        }
                        .foregroundStyle(.secondary)
                        .frame(width: 28, height: 28)
                        .contentShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                    }
                    .buttonStyle(.plain)
                    .disabled(syncing || busy)
                    .help("立即同步")
                    .accessibilityLabel("立即同步")

                    Button(action: onRequestDisconnect) {
                        Image(systemName: "trash")
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(.secondary)
                            .frame(width: 28, height: 28)
                            .contentShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                    }
                    .buttonStyle(.plain)
                    .disabled(busy)
                    .help("断开连接")
                    .accessibilityLabel("断开连接")
                }
            }

            if let err = status.last_error, !err.isEmpty {
                Text(err)
                    .font(.system(size: 11.5))
                    .foregroundStyle(MoMoPalette.failure)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(12)
        .background(MoMoPalette.pane, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.75)
        }
    }

    private var pendingCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                VStack(alignment: .leading, spacing: 2) {
                    Text("授权进行中")
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)
                    Text("请在浏览器中批准只读权限，完成后会自动回跳并生效。")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                }
            }

            HStack(spacing: 8) {
                Button("打开授权页", action: onResumeAuthorize)
                    .buttonStyle(DesktopSetupButton(filled: true, minimumHeight: 28, fontSize: 12))
                    .disabled(busy)
                Button(checking ? "检查中…" : "重新检查", action: onCheckConnection)
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .disabled(checking || busy)
                Spacer()
                Button("取消授权", role: .destructive, action: onRequestDisconnect)
                    .buttonStyle(.plain)
                    .font(.system(size: 12))
                    .foregroundStyle(MoMoPalette.failure)
                    .disabled(busy)
            }
        }
        .padding(12)
        .background(MoMoPalette.pane, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.75)
        }
    }
}

// MARK: - Crisp Vector Brand Icons for Gmail & Outlook

private struct EmailProviderIcon: View {
    let provider: MailProvider
    let connected: Bool
    var needsAttention: Bool = false
    var size: CGFloat = 28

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
                    .shadow(color: .black.opacity(0.08), radius: 1.5, y: 0.5)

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
                    .frame(width: 8, height: 8)
                    .overlay(Circle().stroke(Color(nsColor: .windowBackgroundColor), lineWidth: 1.5))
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
            let strokeW = max(2.2, w * 0.16)

            // Left blue vertical leg
            let leftBar = Path(roundedRect: CGRect(x: 0, y: h * 0.14, width: strokeW, height: h * 0.86), cornerRadius: strokeW * 0.35)
            context.fill(leftBar, with: .color(Color(red: 0.26, green: 0.52, blue: 0.96)))

            // Right green vertical leg
            let rightBar = Path(roundedRect: CGRect(x: w - strokeW, y: h * 0.14, width: strokeW, height: h * 0.86), cornerRadius: strokeW * 0.35)
            context.fill(rightBar, with: .color(Color(red: 0.20, green: 0.66, blue: 0.33)))

            // Red central V fold
            var vFold = Path()
            vFold.move(to: CGPoint(x: strokeW * 0.45, y: strokeW * 0.45))
            vFold.addLine(to: CGPoint(x: w * 0.50, y: h * 0.56))
            vFold.addLine(to: CGPoint(x: w - strokeW * 0.45, y: strokeW * 0.45))
            context.stroke(
                vFold,
                with: .color(Color(red: 0.92, green: 0.26, blue: 0.21)),
                style: StrokeStyle(lineWidth: strokeW, lineCap: .round, lineJoin: .round)
            )

            // Yellow top-right shoulder accent
            var yellowCorner = Path()
            yellowCorner.move(to: CGPoint(x: w - strokeW * 0.45, y: strokeW * 0.45))
            yellowCorner.addLine(to: CGPoint(x: w - strokeW * 0.45, y: h * 0.34))
            context.stroke(
                yellowCorner,
                with: .color(Color(red: 0.98, green: 0.74, blue: 0.02)),
                style: StrokeStyle(lineWidth: strokeW, lineCap: .round)
            )

            // Deep red top-left shoulder accent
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

            // Back envelope card (bright sky blue)
            let envRect = CGRect(x: w * 0.24, y: h * 0.16, width: w * 0.76, height: h * 0.70)
            let envPath = Path(roundedRect: envRect, cornerRadius: max(1.8, w * 0.10))
            context.fill(envPath, with: .color(Color(red: 0.56, green: 0.85, blue: 1.00)))

            var flap = Path()
            flap.move(to: CGPoint(x: envRect.minX + 1, y: envRect.minY + 1))
            flap.addLine(to: CGPoint(x: envRect.midX, y: envRect.midY + h * 0.06))
            flap.addLine(to: CGPoint(x: envRect.maxX - 1, y: envRect.minY + 1))
            context.stroke(
                flap,
                with: .color(Color(red: 0.06, green: 0.45, blue: 0.86)),
                style: StrokeStyle(lineWidth: max(1.2, w * 0.08), lineCap: .round, lineJoin: .round)
            )

            // Front deep-blue Outlook tile with crisp white O
            let badgeRect = CGRect(x: 0, y: h * 0.22, width: w * 0.54, height: h * 0.58)
            let badgePath = Path(roundedRect: badgeRect, cornerRadius: max(1.8, w * 0.10))
            context.fill(badgePath, with: .color(Color(red: 0.01, green: 0.34, blue: 0.70)))

            let oRect = badgeRect.insetBy(dx: badgeRect.width * 0.24, dy: badgeRect.height * 0.22)
            context.stroke(
                Path(ellipseIn: oRect),
                with: .color(.white),
                style: StrokeStyle(lineWidth: max(1.5, w * 0.10))
            )
        }
    }
}
