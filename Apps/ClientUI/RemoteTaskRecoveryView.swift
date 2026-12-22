import SwiftUI
import MoMoAgentClient
#if canImport(UIKit)
import UIKit
#elseif canImport(AppKit)
import AppKit
#endif

struct RemoteTaskRecoveryView: View {
    struct ConnectionStatus {
        var isConnecting: Bool = false
        var suppressCalmConnectingBanner: Bool = false
        let isWaitingForNetwork: Bool
        let isRetrying: Bool
        let isUnavailable: Bool
        let isAuthenticationRequired: Bool
        var isSilentRecovering: Bool = false
        var diagnosis: ConnectionDiagnosis? = nil
        var hostStall: HostEventLoopStall? = nil
        var onDismissHostStall: (() -> Void)? = nil

        var needsBanner: Bool {
            isConnecting || isWaitingForNetwork || isRetrying || isUnavailable || isAuthenticationRequired
        }

        /// Mac-as-Backend banner rule: only surface definite actionable outages
        /// (auth expired, offline network, or unrecoverable server unavailability).
        /// Transient connecting / background auto-retry / pending outbox states stay silent in chat.
        var showsActionableBanner: Bool {
            isAuthenticationRequired
                || isWaitingForNetwork
                || isUnavailable
        }
    }

    private struct PresentedDiagnosis: Identifiable {
        let id = UUID()
        let diagnosis: ConnectionDiagnosis
    }

    let store: RemoteTaskStore
    var connectionStatus: ConnectionStatus? = nil
    var reconnect: (() -> Void)? = nil
    var retry: (() async -> Void)? = nil
    @State private var retrying = false
    @State private var presentedDiagnosis: PresentedDiagnosis?

    private var isAuthRequired: Bool {
        store.connectionState == .authenticationRequired || connectionStatus?.isAuthenticationRequired == true
    }

    private var isWaitingForNetwork: Bool {
        !isAuthRequired && connectionStatus?.isWaitingForNetwork == true
    }

    static func shouldShowBanner(
        storeConnectionState: RemoteTaskStore.ConnectionState,
        connectionStatus: ConnectionStatus?
    ) -> Bool {
        let definiteStoreOutage = storeConnectionState == .authenticationRequired
            || storeConnectionState == .unavailable
        if let connectionStatus {
            if connectionStatus.suppressCalmConnectingBanner {
                return definiteStoreOutage || connectionStatus.showsActionableBanner
            }
            return definiteStoreOutage || connectionStatus.needsBanner
        }
        // Mac Desktop (loopback daemon): stay silent during startup/auto-retry (.retrying)
        // and only surface definite outages (.authenticationRequired / .unavailable).
        return definiteStoreOutage
    }

    private var shouldShow: Bool {
        Self.shouldShowBanner(storeConnectionState: store.connectionState, connectionStatus: connectionStatus)
    }

    var body: some View {
        VStack(spacing: 4) {
            if let stall = connectionStatus?.hostStall, !shouldShow {
                HStack(spacing: 8) {
                    Image(systemName: "cpu")
                    Text(stall.noticeTitle).lineLimit(1)
                    Spacer(minLength: 4)
                    if let dismiss = connectionStatus?.onDismissHostStall {
                        Button("知道了", action: dismiss).buttonStyle(.plain)
                    }
                }
                .font(.footnote)
                .foregroundStyle(.secondary)
                .padding(.horizontal, 20)
                .padding(.vertical, 8)
                .accessibilityIdentifier("remote.hostFreezeNotice")
            }
            if shouldShow {
                HStack(spacing: 10) {
                    Image(systemName: isAuthRequired ? "link.badge.plus" : "wifi.slash")
                    if isAuthRequired {
                        Text("配对已失效")
                    } else if let headline = connectionStatus?.diagnosis?.headline {
                        Text(headline).lineLimit(2)
                    } else if isWaitingForNetwork {
                        Text("等待网络")
                    } else {
                        Text("暂时无法同步")
                    }
                    Spacer(minLength: 8)
                    if let diag = connectionStatus?.diagnosis {
                        Button("诊断") { presentedDiagnosis = PresentedDiagnosis(diagnosis: diag) }
                            .buttonStyle(.plain)
                            .accessibilityIdentifier("remote.connectionDiagnosis")
                    }
                    if !isAuthRequired {
                        Button {
                            retrying = true
                            Task {
                                defer { retrying = false }
                                if let retry { await retry() }
                                else { await store.retryConnection() }
                            }
                        } label: {
                            HStack(spacing: 6) {
                                if retrying { ProgressView().controlSize(.small) }
                                Text(retrying ? "重连中" : "重连")
                            }
                        }.disabled(retrying).accessibilityIdentifier("remote.retryConnection")
                    } else if let reconnect { Button("重新配对", action: reconnect) }
                    else {
                        #if os(macOS)
                        SettingsLink { Text("检查连接") }
                        #endif
                    }
                }.font(.footnote).foregroundStyle(.secondary).padding(.horizontal, 20).padding(.vertical, 10)
                    .accessibilityIdentifier("remote.connectionRecovery")
            }
        }
        .sheet(item: $presentedDiagnosis) { item in
            ConnectionDiagnosisSheet(diagnosis: item.diagnosis)
        }
    }
}

private struct ConnectionDiagnosisSheet: View {
    let diagnosis: ConnectionDiagnosis
    @Environment(\.dismiss) private var dismiss
    @State private var copied = false

    var body: some View {
        NavigationStack {
            List {
                Section("问题定位") {
                    Text(diagnosis.headline).font(.headline)
                }
                Section("链路逐跳状态") {
                    ForEach(diagnosis.hops) { item in
                        HStack(spacing: 10) {
                            Image(systemName: iconName(for: item.result))
                                .foregroundStyle(iconColor(for: item.result))
                            Text(item.label)
                            Spacer()
                            Text(statusText(for: item.result))
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }
                }
                if !diagnosis.steps.isEmpty {
                    Section("建议排查") {
                        ForEach(Array(diagnosis.steps.enumerated()), id: \.offset) { idx, step in
                            Text("\(idx + 1). \(step)").font(.subheadline)
                        }
                    }
                }
                if !diagnosis.facts.isEmpty {
                    Section("连接详情") {
                        ForEach(Array(diagnosis.facts.enumerated()), id: \.offset) { _, pair in
                            HStack {
                                Text(pair.0).foregroundStyle(.secondary)
                                Spacer()
                                Text(pair.1).font(.caption.monospaced())
                            }
                        }
                    }
                }
                Section {
                    Button {
                        #if canImport(UIKit)
                        UIPasteboard.general.string = diagnosis.plainTextReport
                        #elseif canImport(AppKit)
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(diagnosis.plainTextReport, forType: .string)
                        #endif
                        copied = true
                    } label: {
                        Label(copied ? "已复制诊断报告" : "复制诊断报告", systemImage: copied ? "checkmark" : "doc.on.doc")
                    }
                }
            }
            .navigationTitle("连接诊断")
            #if os(iOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
    }

    private func iconName(for result: ConnectionHopResult) -> String {
        switch result {
        case .ok: "checkmark.circle.fill"
        case .failed: "xmark.circle.fill"
        case .unchecked: "circle.dashed"
        }
    }

    private func iconColor(for result: ConnectionHopResult) -> Color {
        switch result {
        case .ok: .green
        case .failed: .red
        case .unchecked: .secondary
        }
    }

    private func statusText(for result: ConnectionHopResult) -> String {
        switch result {
        case .ok: "正常"
        case .failed: "异常"
        case .unchecked: "未到达"
        }
    }
}


struct RemoteTaskControlsView: View {
    let store: RemoteTaskStore
    var viewport: CGRect = .zero
    var onControlVisibility: ((AgentRun, AgentControl, Bool) -> Void)? = nil
    var openDesktop: (() -> Void)? = nil
    var returnDesktop: (() -> Void)? = nil
    @State private var contentHeight: CGFloat = 0
    @State private var controlsViewport = CGRect.zero
    // The composer only surfaces decisions and recovery, never the execution queue.
    private var runs: [AgentRun] {
        store.sharedRuns.filter {
            !$0.isTerminal && ($0.pendingControls?.isEmpty == false ||
                ["computer", "computer_human"].contains($0.waitReason ?? ""))
        }
    }
    private var backgroundAttention: [ConversationWork] {
        store.backgroundWork.filter { work in
            guard work.isPending else { return false }
            if work.reportRetryAvailable == true && work.state != "unknown" && work.reportState != "unknown" { return true }
            return work.waitReason == "computer_human" && !runs.contains { $0.workID == work.workID }
        }
    }
    private var rejectedSupplements: [RemoteTask] {
        store.tasks.filter { task in task.deliveryFailed && task.needsReview && task.targetRunID != nil && !store.messages.contains(where: { $0.operationID == task.id }) }
    }
    private var hasControls: Bool {
        !runs.isEmpty || !backgroundAttention.isEmpty || !rejectedSupplements.isEmpty || !store.rejectedSharedSupplements.isEmpty
    }
    var body: some View {
        if hasControls {
            let visibleControls = viewport.intersection(controlsViewport)
            VStack(spacing: 8) {
                ScrollView {
                    VStack(spacing: 8) {
                        ForEach(backgroundAttention) { work in
                            RemoteBackgroundWorkRow(store: store, work: work, openDesktop: openDesktop, returnDesktop: returnDesktop)
                        }
                        ForEach(runs, id: \.runID) { run in
                            if let controls = run.pendingControls, !controls.isEmpty {
                                ForEach(controls) { control in
                                    RemoteControlCard(store: store, run: run, control: control,
                                                      openDesktop: openDesktop, returnDesktop: returnDesktop)
                                        .onGeometryChange(for: Bool.self) { geometry in
                                            let frame = geometry.frame(in: .global)
                                            return !visibleControls.isEmpty && frame.height > 0 && visibleControls.contains(frame)
                                        } action: { onControlVisibility?(run, control, $0) }
                                        .onDisappear { onControlVisibility?(run, control, false) }
                                }
                            } else {
                                RemoteRunRow(store: store, run: run, openDesktop: openDesktop,
                                             returnDesktop: returnDesktop)
                            }
                        }
                        ForEach(rejectedSupplements) { task in
                            VStack(alignment: .leading, spacing: 6) {
                                Label("这条补充未应用", systemImage: "arrow.uturn.backward")
                                Text(task.input).lineLimit(2).foregroundStyle(.secondary)
                                Button("改为新消息") { store.restoreAsNewMessage(task) }
                                    .disabled(store.hasDraftContent)
                                    .accessibilityIdentifier("remote.restoreSupplement.\(task.id)")
                            }.font(.footnote).frame(maxWidth: .infinity, alignment: .leading)
                        }
                        ForEach(store.rejectedSharedSupplements) { message in
                            VStack(alignment: .leading, spacing: 6) {
                                Label("这条补充未应用", systemImage: "arrow.uturn.backward")
                                Text(message.content).lineLimit(2).foregroundStyle(.secondary)
                                Button("改为新消息") { store.restoreAsNewMessage(message) }
                                    .disabled(store.hasDraftContent)
                            }.font(.footnote).frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                    .padding(.vertical, 4)
                    .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { contentHeight = $0 }
                }
                .frame(height: min(contentHeight, 220))
                .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { controlsViewport = $0 }
                .scrollBounceBehavior(.basedOnSize)
                .accessibilityIdentifier("remote.taskControls")
            }.padding(.horizontal, 20)
        }
    }
}

private struct RemoteRunRow: View {
    let store: RemoteTaskStore
    let run: AgentRun
    var openDesktop: (() -> Void)?
    var returnDesktop: (() -> Void)?
    private var waitingForComputer: Bool { ["computer", "computer_human"].contains(run.waitReason ?? "") }
    private var status: LocalizedStringKey {
        if run.cancelRequested == true { return "正在停止" }
        if waitingForComputer { return "等待交还电脑" }
        if run.waitReason == "computer_task" { return "等待另一任务使用完电脑" }
        if run.status == "queued" { return "排队中" }
        return "正在处理"
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(store.title(for: run)).font(.footnote.weight(.medium)).lineLimit(2)
            HStack(spacing: 12) {
                Text(status).foregroundStyle(.secondary)
                Spacer(minLength: 4)
                if waitingForComputer {
                    if let openDesktop { Button("查看电脑", action: openDesktop) }
                    if let returnDesktop { Button("交还控制权", action: returnDesktop) }
                }
            }.font(.footnote)
        }.padding(.vertical, 5).accessibilityElement(children: .contain)
            .accessibilityIdentifier("remote.task.\(run.runID)")
    }
}

private struct RemoteBackgroundWorkRow: View {
    let store: RemoteTaskStore
    let work: ConversationWork
    var openDesktop: (() -> Void)?
    var returnDesktop: (() -> Void)?
    private var stopping: Bool {
        store.isControlInFlight(work.id) || (work.cancelRequested == true && !["completed", "failed", "cancelled", "unknown"].contains(work.state))
    }
    private var status: LocalizedStringKey {
        if work.state == "cancelled" { return "已停止" }
        if work.state == "unknown" || work.reportState == "unknown" { return "结果待核对" }
        if stopping { return "正在停止" }
        if work.waitReason == "computer_human" { return "等待交还电脑" }
        if work.waitReason == "computer_task" { return "等待另一任务使用完电脑" }
        if work.state == "failed" { return "任务未完成" }
        if work.reportState == "failed" { return "结果回报未完成" }
        if ["running", "finalizing", "stalling"].contains(work.state) { return "后台进行中" }
        if work.reportState == "blocked" { return "结果已保存，等待继续" }
        return "正在整理任务结果"
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 6) {
                Image(systemName: work.kind == "process" ? "terminal" : "tray").accessibilityHidden(true)
                if let title = work.title { Text(title).lineLimit(2) }
                else { Text("后台任务") }
            }.font(.footnote.weight(.medium))
            HStack {
                Text(status).foregroundStyle(.secondary)
                Spacer(minLength: 4)
                if work.waitReason == "computer_human" {
                    if let openDesktop { Button("查看电脑", action: openDesktop) }
                    if let returnDesktop { Button("交还控制权", action: returnDesktop) }
                }
                if work.reportRetryAvailable == true {
                    Button { Task { await store.retryReport(work) } } label: {
                        HStack(spacing: 5) {
                            if store.isControlInFlight(work.id) { ProgressView().controlSize(.small) }
                            Text("重新汇报")
                        }
                    }.disabled(store.isControlInFlight(work.id) || !store.canContactServer)
                        .accessibilityIdentifier("remote.retryReport.\(work.id)")
                }
            }.font(.footnote)
        }.padding(.vertical, 5).accessibilityElement(children: .contain)
            .accessibilityIdentifier("remote.work.\(work.id)")
    }
}

private struct RemoteControlCard: View {
    let store: RemoteTaskStore
    let run: AgentRun
    let control: AgentControl
    var openDesktop: (() -> Void)?
    var returnDesktop: (() -> Void)?
    @State private var answer = ""
    @State private var answerBeingSent: String?
    private var sending: Bool { store.isControlInFlight(run.runID) }
    private var computer: Bool { ["computer", "computer_human"].contains(run.waitReason ?? "") || control.kind == "computer" }
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(store.title(for: run)).font(.footnote).foregroundStyle(.secondary).lineLimit(2)
            Label(computer ? "等待交还电脑" : control.kind == "approval" ? "需要你的确认" : "需要你补充", systemImage: computer ? "desktopcomputer" : "hand.raised")
                .font(.subheadline.weight(.semibold))
            if computer {
                HStack {
                    if let openDesktop { Button("查看电脑", action: openDesktop) }
                    if let returnDesktop { Button("交还控制权", action: returnDesktop) }
                    Spacer()
                }.font(.footnote)
            } else {
                if let detail = control.question ?? control.prompt ?? control.command { Text(detail).font(.footnote).textSelection(.enabled) }
            }
            if !computer && control.kind == "approval" {
                HStack {
                    Button { send("deny") } label: {
                        HStack { if answerBeingSent == "deny" { ProgressView().controlSize(.small) }; Text("拒绝") }
                    }.accessibilityIdentifier("remote.deny.\(run.runID)")
                    if control.choices?.contains("once") == true {
                        Button { send("once") } label: {
                            Text("允许这一次")
                        }.buttonStyle(ClientPrimaryButton(isLoading: answerBeingSent == "once"))
                            .accessibilityIdentifier("remote.approve.\(run.runID)")
                    }
                }.disabled(sending || run.cancelRequested == true || !store.canContactServer)
            } else if !computer {
                HStack {
                    TextField("回复", text: $answer).textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("remote.answer.\(run.runID)")
                    Button { send(answer) } label: {
                        HStack { if answerBeingSent != nil { ProgressView().controlSize(.small) }; Text("发送") }
                    }.disabled(sending || run.cancelRequested == true || !store.canContactServer || answer.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        .accessibilityIdentifier("remote.submitAnswer.\(run.runID)")
                }
            }
        }
        .padding(14).frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary, in: RoundedRectangle(cornerRadius: 14))
    }
    private func send(_ value: String) {
        guard !sending, answerBeingSent == nil else { return }
        answerBeingSent = value
        Task { await store.respond(run: run, control: control, answer: value); answerBeingSent = nil }
    }
}

struct AgentActiveTasksSnapshot: Equatable {
    enum Backing: Equatable {
        case work(ConversationWork)
    }

    struct Item: Identifiable, Equatable {
        let id: String
        let work: ConversationWork
        let title: String
        let statusLabel: String
        let originLabel: String?
        let dateBadge: String?
        let isCrossDaySource: Bool
        let summaryPreview: String?
        let isUrgent: Bool
        let isStopping: Bool
        let isHistorical: Bool
        let canStop: Bool
        var backing: Backing { .work(work) }
    }

    let items: [Item]
    var count: Int { items.count }
    var badgeText: String? {
        guard count > 0 else { return nil }
        return count > 9 ? "9+" : "\(count)"
    }

    @MainActor
    static func makeItem(from work: ConversationWork, store: RemoteTaskStore?, isRecent: Bool) -> Item {
        let parent = store?.sharedRuns.first {
            (work.workID != nil && $0.workID == work.workID) || $0.runID == work.originRunID
        }
        let rawTitle = (work.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let fallbackTitle = (parent?.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let resolvedTitle = !rawTitle.isEmpty ? rawTitle : (!fallbackTitle.isEmpty ? fallbackTitle : String(localized: "后台任务"))

        let terminalStates: Set<String> = ["completed", "dropped", "failed", "cancelled", "unknown"]
        let terminalWork = isRecent || terminalStates.contains(work.state)
        let stopping = (store?.isControlInFlight(work.id) == true) || (work.cancelRequested == true && !terminalWork)
        let urgent = !isRecent && (
            work.waitReason == "computer_human"
            || work.waitReason == "clarify"
            || work.state == "failed"
            || work.reportState == "failed"
        )
        let isWaitingExternal = !isRecent && (
            work.waitReason == "external"
            || work.nativeState == "idle"
            || work.nativeState == "proactive:idle"
        )
        let statusLabel: String
        if stopping {
            statusLabel = String(localized: "正在停止")
        } else if isRecent {
            switch work.state {
            case "dropped":
                statusLabel = String(localized: "核查后跳过")
            case "cancelled":
                statusLabel = String(localized: "已停止")
            case "failed":
                statusLabel = String(localized: "无法完成")
            default:
                statusLabel = String(localized: "已完成")
            }
        } else if work.waitReason == "computer_human" {
            statusLabel = String(localized: "等待交还电脑")
        } else if work.waitReason == "clarify" {
            statusLabel = String(localized: "等待确认")
        } else if work.state == "queued" || work.waitReason == "computer_task" {
            statusLabel = String(localized: "排队中")
        } else if work.state == "finalizing" {
            statusLabel = String(localized: "正在整理结果")
        } else if work.reportState == "failed" {
            statusLabel = String(localized: "结果未送达")
        } else if work.state == "failed" {
            statusLabel = String(localized: "无法完成")
        } else if isWaitingExternal {
            statusLabel = String(localized: "等待外部进展")
        } else {
            statusLabel = String(localized: "正在执行")
        }

        let cal = Calendar.current
        let refTime = work.createdAt ?? work.updatedAt ?? Date().timeIntervalSince1970
        let refDate = Date(timeIntervalSince1970: refTime)
        var isCrossDay = false
        let dateBadge: String?
        if let recTs = work.sourceRecordedAt, recTs > 0 {
            let recDate = Date(timeIntervalSince1970: recTs)
            isCrossDay = !cal.isDate(recDate, inSameDayAs: refDate)
            if isCrossDay {
                dateBadge = "源录音 " + AgentTaskDateFormatter.monthDay(recDate)
            } else {
                dateBadge = AgentTaskDateFormatter.shortTimestamp(refDate)
            }
        } else if let updated = work.updatedAt, updated > 0 {
            let formatted = AgentTaskDateFormatter.shortTimestamp(Date(timeIntervalSince1970: updated))
            if let created = work.createdAt, created > 0, (updated - created) >= 60 {
                dateBadge = String(localized: "更新 \(formatted)")
            } else {
                dateBadge = formatted
            }
        } else if let created = work.createdAt, created > 0 {
            dateBadge = AgentTaskDateFormatter.shortTimestamp(Date(timeIntervalSince1970: created))
        } else {
            dateBadge = nil
        }

        let cleanSummary = (work.summary ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let canStop = !isRecent && work.cancellable == true && !stopping && !terminalWork
        return Item(
            id: "work:\(work.id)",
            work: work,
            title: resolvedTitle,
            statusLabel: statusLabel,
            originLabel: work.originLabel,
            dateBadge: dateBadge,
            isCrossDaySource: isCrossDay,
            summaryPreview: cleanSummary.isEmpty ? nil : cleanSummary,
            isUrgent: urgent,
            isStopping: stopping,
            isHistorical: isRecent,
            canStop: canStop
        )
    }

    @MainActor
    init(store: RemoteTaskStore?) {
        guard let store else {
            self.items = []
            return
        }
        // Only surface non-main-thread background tasks (SuperAgent Worker tickets,
        // delegated subagents, and background processes) — never main-thread chat turns.
        let activeWorks = store.backgroundWork.filter { work in
            work.isPending && !(work.state == "cancelled" && work.reportState == "cancelled")
        }
        self.items = activeWorks.map { Self.makeItem(from: $0, store: store, isRecent: false) }
    }
}

private enum AgentTaskDateFormatter {
    private static let fullFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "zh_CN")
        f.dateFormat = "yyyy-MM-dd HH:mm:ss"
        return f
    }()

    private static let monthDayFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "zh_CN")
        f.dateFormat = "MM-dd HH:mm"
        return f
    }()

    private static let timeOnlyFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "zh_CN")
        f.dateFormat = "HH:mm:ss"
        return f
    }()

    private static let dayShortFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "zh_CN")
        f.dateFormat = "MM-dd"
        return f
    }()

    static func full(_ date: Date) -> String { fullFormatter.string(from: date) }
    static func monthDay(_ date: Date) -> String { dayShortFormatter.string(from: date) }
    static func timeOnly(_ date: Date) -> String { timeOnlyFormatter.string(from: date) }

    static func shortTimestamp(_ date: Date) -> String {
        if Calendar.current.isDateInToday(date) {
            return String(timeOnlyFormatter.string(from: date).prefix(5))
        }
        return monthDayFormatter.string(from: date)
    }
}

enum ScheduledTaskPromptBuilder {
    /// Clean, human-editable draft prefilled into the Chat composer (never auto-sent).
    static func newTaskDraft() -> String {
        String(localized: "帮我建一个定时任务：每天 22:00，结合我当天的录音和记忆，")
    }

    static func adjustTaskDraft(for task: ScheduledTask) -> String {
        let title = task.title.trimmingCharacters(in: .whitespacesAndNewlines)
        return String(localized: "帮我调整定时任务「\(title)」（当前：\(task.scheduleLabel)）：")
    }

    /// Maps transport and HTTP failures to calm, user-facing Chinese messages (never raw `NSURLErrorDomain` text).
    static func userFacingError(_ error: Error) -> String {
        if AgentTransportFailure.isSocketOrLinkFailure(error) {
            return String(localized: "暂时无法连接 Mac，请稍后重试")
        }
        if case AgentClientError.http(let status, _, _, _) = error {
            switch status {
            case 401, 403: return String(localized: "配对已失效，请重新连接")
            case 404: return String(localized: "这条定时任务已不存在")
            case 409: return String(localized: "任务正在执行中，请稍候")
            case 500...: return String(localized: "Mac 服务暂时繁忙，请稍后重试")
            default: return String(localized: "操作未完成，请稍后重试")
            }
        }
        return String(localized: "操作未完成，请稍后重试")
    }
}

struct AgentActiveTasksSheet: View {
    private enum PanelTab: String, Hashable {
        case live
        case scheduled
    }

    let store: RemoteTaskStore?
    var isPopover = false
    var onPrefillChat: ((String) -> Void)? = nil
    var onDetailPresentedChange: ((Bool) -> Void)? = nil
    @Environment(\.dismiss) private var dismiss
    @State private var activeTab: PanelTab = .live
    @State private var selectedWork: ConversationWork?
    @State private var selectedScheduledTaskID: String?
    @State private var isSkippedExpanded = false
    @State private var isIncompleteExpanded = false
    @State private var overviewFailed = false
    @State private var scheduledFailed = false
    @State private var scheduledRetryNonce: UInt64 = 0
    @State private var scheduledActionError: String?
    @State private var togglingTaskIDs: Set<String> = []

    private var activeItems: [AgentActiveTasksSnapshot.Item] {
        let overviewActive = store?.workOverview?.active ?? []
        let liveByID = Dictionary(uniqueKeysWithValues: overviewActive.map { ($0.id, $0) })
        let baseWorks = store?.backgroundWork.filter { work in
            work.isPending && !(work.state == "cancelled" && work.reportState == "cancelled")
        } ?? []
        if baseWorks.isEmpty && !overviewActive.isEmpty {
            return overviewActive.map { AgentActiveTasksSnapshot.makeItem(from: $0, store: store, isRecent: false) }
        }
        return baseWorks.map { work in
            var merged = work
            if let rich = liveByID[work.id] {
                if merged.originLabel == nil { merged.originLabel = rich.originLabel }
                if merged.originKind == nil { merged.originKind = rich.originKind }
                if merged.sourceRecordedAt == nil { merged.sourceRecordedAt = rich.sourceRecordedAt }
                if merged.createdAt == nil { merged.createdAt = rich.createdAt }
                if merged.updatedAt == nil { merged.updatedAt = rich.updatedAt }
                if merged.summary == nil { merged.summary = rich.summary }
            }
            return AgentActiveTasksSnapshot.makeItem(from: merged, store: store, isRecent: false)
        }
    }

    private var recentItems: [AgentActiveTasksSnapshot.Item] {
        let activeIDs = Set(activeItems.map { $0.work.id })
        return (store?.workOverview?.recent ?? [])
            .filter { !activeIDs.contains($0.id) && $0.state != "dropped" }
            .map { AgentActiveTasksSnapshot.makeItem(from: $0, store: store, isRecent: true) }
    }

    private var skippedItems: [AgentActiveTasksSnapshot.Item] {
        let activeIDs = Set(activeItems.map { $0.work.id })
        var seen = Set<String>()
        var combined: [ConversationWork] = []
        let overview = store?.workOverview
        for work in (overview?.skipped ?? []) + (overview?.recent ?? []).filter({ $0.state == "dropped" }) {
            guard !activeIDs.contains(work.id), seen.insert(work.id).inserted else { continue }
            combined.append(work)
        }
        return combined.map { AgentActiveTasksSnapshot.makeItem(from: $0, store: store, isRecent: true) }
    }

    private var scheduledTasks: [ScheduledTask] {
        store?.scheduledTasks ?? []
    }

    private var selectedScheduledTask: ScheduledTask? {
        guard let id = selectedScheduledTaskID else { return nil }
        return scheduledTasks.first(where: { $0.id == id })
    }

    private var isDetailPresented: Bool {
        selectedWork != nil || selectedScheduledTask != nil
    }

    var body: some View {
        Group {
            if let work = selectedWork {
                AgentTaskDetailView(
                    store: store,
                    initialWork: work,
                    isPopover: isPopover,
                    onBack: { selectedWork = nil },
                    onDismissSheet: { dismiss() }
                )
            } else if let task = selectedScheduledTask {
                ScheduledTaskDetailView(
                    store: store,
                    task: task,
                    isPopover: isPopover,
                    onPrefillChat: onPrefillChat,
                    onOpenLiveTab: {
                        selectedScheduledTaskID = nil
                        activeTab = .live
                    },
                    onBack: { selectedScheduledTaskID = nil },
                    onDismissSheet: { dismiss() }
                )
            } else {
                listSurface
            }
        }
        .onChange(of: isDetailPresented) { _, isDetail in
            onDetailPresentedChange?(isDetail)
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("activeTasks.panel")
    }

    private var listSurface: some View {
        Group {
            switch activeTab {
            case .live:
                liveTabContent
            case .scheduled:
                scheduledTabContent
            }
        }
        .phoneScrollHeader {
            VStack(spacing: 0) {
                headerBar
                #if os(macOS)
                Divider().overlay(MoMoPalette.line)
                #endif
            }
        }
        .phonePageSurface()
        .task(id: store.map(ObjectIdentifier.init)) {
            overviewFailed = false
            guard let store else { return }
            while !Task.isCancelled {
                do {
                    try await store.refreshWorkOverview()
                    overviewFailed = false
                } catch {
                    guard !Task.isCancelled else { return }
                    overviewFailed = true
                }
                do { try await Task.sleep(for: .milliseconds(3200)) } catch { return }
            }
        }
        .task(id: "\(store.map { ObjectIdentifier($0).hashValue } ?? 0)-\(activeTab.rawValue)-\(store?.connectionState.rawValue ?? "none")-\(store?.connectionReadyRevision ?? 0)-\(scheduledRetryNonce)") {
            guard let store, store.canContactServer else { return }
            guard activeTab == .scheduled || !store.scheduledTasksLoaded else { return }
            if store.connectionState == .ready, !store.scheduledTasksLoaded {
                scheduledFailed = false
            }
            while !Task.isCancelled {
                do {
                    try await store.refreshScheduledTasks()
                    scheduledFailed = false
                    return
                } catch {
                    guard !Task.isCancelled else { return }
                    if !store.scheduledTasksLoaded {
                        scheduledFailed = true
                    }
                    do { try await Task.sleep(for: .milliseconds(3200)) } catch { return }
                }
            }
        }
    }

    @ViewBuilder
    private var liveTabContent: some View {
        let history = self.recentItems
        let recentItems = history.filter { $0.work.state != "failed" }
        let incomplete = history.filter { $0.work.state == "failed" }
        if activeItems.isEmpty && history.isEmpty && skippedItems.isEmpty {
            emptyState
        } else {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if !activeItems.isEmpty {
                        VStack(alignment: .leading, spacing: 9) {
                            sectionTitle("正在进行", count: activeItems.count)
                            ForEach(activeItems) { item in
                                ActiveTaskItemRow(store: store, item: item) {
                                    selectedWork = item.work
                                }
                            }
                        }
                    }
                    if !recentItems.isEmpty {
                        VStack(alignment: .leading, spacing: 9) {
                            sectionTitle("最近派发记录", count: recentItems.count)
                            ForEach(recentItems) { item in
                                ActiveTaskItemRow(store: store, item: item) {
                                    selectedWork = item.work
                                }
                            }
                        }
                    }
                    if activeItems.isEmpty && history.isEmpty {
                        HStack(spacing: 8) {
                            Image(systemName: "checklist")
                                .font(.system(size: 13, weight: .medium))
                                .foregroundStyle(MoMoPalette.muted)
                                .accessibilityHidden(true)
                            Text("当前没有正在进行或已执行的任务")
                                .font(.system(size: 13))
                                .foregroundStyle(MoMoPalette.muted)
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, 4)
                        .padding(.top, 2)
                    }
                    if !incomplete.isEmpty {
                        DisclosureGroup(isExpanded: $isIncompleteExpanded) {
                            ForEach(incomplete) { item in
                                ActiveTaskItemRow(store: store, item: item) { selectedWork = item.work }
                            }
                        } label: {
                            sectionTitle("未完成的任务", count: incomplete.count)
                        }
                        .accessibilityIdentifier("activeTasks.incomplete")
                    }
                    if !skippedItems.isEmpty {
                        skippedCategorySection
                    }
                }
                .padding(16)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
    }

    @ViewBuilder
    private var scheduledTabContent: some View {
        let tasks = scheduledTasks
        if tasks.isEmpty {
            scheduledEmptyState
        } else {
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    HStack(spacing: 8) {
                        let activeCount = tasks.filter(\.enabled).count
                        Text("已启用 \(activeCount) / \(tasks.count)")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(MoMoPalette.muted)
                        Spacer(minLength: 8)
                        if let onPrefillChat {
                            Button {
                                onPrefillChat(ScheduledTaskPromptBuilder.newTaskDraft())
                            } label: {
                                HStack(spacing: 4) {
                                    Text("+ 定时")
                                    Image(systemName: "arrow.up.right")
                                        .font(.system(size: 10, weight: .semibold))
                                }
                                .font(.system(size: 12, weight: .medium))
                                .foregroundStyle(MoMoPalette.canvas)
                                .padding(.horizontal, 10)
                                .padding(.vertical, 5)
                                .background(MoMoPalette.ink, in: Capsule())
                                .contentShape(Capsule())
                            }
                            .buttonStyle(.plain)
                            .accessibilityIdentifier("activeTasks.scheduled.new")
                        }
                    }
                    .padding(.horizontal, 2)

                    if let err = scheduledActionError, !err.isEmpty {
                        HStack(spacing: 8) {
                            Text(err)
                                .font(.system(size: 12))
                                .foregroundStyle(MoMoPalette.failure)
                            Spacer(minLength: 4)
                            Button("知道了") { scheduledActionError = nil }
                                .font(.system(size: 11, weight: .medium))
                                .buttonStyle(.plain)
                                .foregroundStyle(MoMoPalette.muted)
                        }
                        .padding(10)
                        .background(MoMoPalette.failure.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
                    }

                    VStack(alignment: .leading, spacing: 9) {
                        ForEach(tasks) { task in
                            ScheduledTaskItemRow(
                                task: task,
                                busy: togglingTaskIDs.contains(task.id),
                                canContactServer: store?.canContactServer == true,
                                onSelect: { selectedScheduledTaskID = task.id },
                                onToggle: { enabled in
                                    guard let store else { return }
                                    togglingTaskIDs.insert(task.id)
                                    scheduledActionError = nil
                                    Task {
                                        defer { togglingTaskIDs.remove(task.id) }
                                        do {
                                            try await store.toggleScheduledTask(task, enabled: enabled)
                                        } catch {
                                            scheduledActionError = ScheduledTaskPromptBuilder.userFacingError(error)
                                        }
                                    }
                                }
                            )
                        }
                    }

                    Text("在聊天里直接告诉 MoMo 即可新建、改时间或调整内容。")
                        .font(.system(size: 11.5))
                        .foregroundStyle(MoMoPalette.muted)
                        .padding(.horizontal, 4)
                        .padding(.top, 2)
                }
                .padding(16)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
    }

    private var scheduledEmptyState: some View {
        VStack(spacing: 12) {
            if scheduledFailed && store?.scheduledTasksLoaded != true || store?.canContactServer != true {
                Text("暂时无法同步")
                    .font(.system(size: 14))
                    .foregroundStyle(MoMoPalette.muted)
                if let store, store.canContactServer {
                    Button("重试") {
                        scheduledFailed = false
                        scheduledRetryNonce &+= 1
                    }
                    .font(.system(size: 13, weight: .medium))
                    .buttonStyle(.plain)
                    .foregroundStyle(MoMoPalette.ink)
                }
            } else if store?.scheduledTasksLoaded != true {
                ProgressView().controlSize(.regular)
                Text("正在同步定时任务…")
                    .font(.system(size: 14))
                    .foregroundStyle(MoMoPalette.muted)
            } else {
                Image(systemName: "clock")
                    .font(.system(size: 26, weight: .regular))
                    .foregroundStyle(MoMoPalette.muted)
                    .accessibilityHidden(true)
                Text("还没有定时任务")
                    .font(.system(size: 15, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                Text("告诉 MoMo 时间和想做的事，它会结合你的录音与记忆按时主动推送。")
                    .font(.system(size: 12))
                    .foregroundStyle(MoMoPalette.muted)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: 248)
                if let onPrefillChat {
                    Button {
                        onPrefillChat(ScheduledTaskPromptBuilder.newTaskDraft())
                    } label: {
                        HStack(spacing: 5) {
                            Text("告诉 MoMo 新建")
                            Image(systemName: "arrow.up.right")
                                .font(.system(size: 11, weight: .semibold))
                        }
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(MoMoPalette.canvas)
                        .padding(.horizontal, 16)
                        .padding(.vertical, 9)
                        .background(MoMoPalette.ink, in: Capsule())
                        .contentShape(Capsule())
                    }
                    .buttonStyle(.plain)
                    .padding(.top, 4)
                    .accessibilityIdentifier("activeTasks.scheduled.emptyNew")
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(28)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("activeTasks.scheduled.empty")
    }

    private var skippedCategorySection: some View {
        VStack(alignment: .leading, spacing: 9) {
            sectionTitle("已归档分类", count: nil)
            Button {
                withAnimation(.snappy(duration: 0.2)) {
                    isSkippedExpanded.toggle()
                }
            } label: {
                HStack(spacing: 10) {
                    Image(systemName: "tray.2")
                        .font(.system(size: 14, weight: .medium))
                        .foregroundStyle(MoMoPalette.muted)
                        .frame(width: 28, height: 28)
                        .background(MoMoPalette.ink.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                        .accessibilityHidden(true)

                    VStack(alignment: .leading, spacing: 3) {
                        HStack(spacing: 6) {
                            Text("核查跳过")
                                .font(.system(size: 14, weight: .medium))
                                .foregroundStyle(MoMoPalette.ink)
                            Text("\(skippedItems.count)")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundStyle(MoMoPalette.muted)
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1.5)
                                .background(MoMoPalette.ink.opacity(0.07), in: Capsule())
                        }
                        if let latest = skippedItems.first {
                            Text(isSkippedExpanded ? String(localized: "已核查无需执行的触发记录，点击收起") : "最新：\(latest.title)")
                                .font(.system(size: 12))
                                .foregroundStyle(MoMoPalette.muted)
                                .lineLimit(1)
                        }
                    }

                    Spacer(minLength: 4)

                    Image(systemName: "chevron.right")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(MoMoPalette.muted.opacity(0.75))
                        .rotationEffect(.degrees(isSkippedExpanded ? 90 : 0))
                        .frame(width: 20, height: 28)
                        .accessibilityHidden(true)
                }
                .padding(14)
                .momoElevatedCard(cornerRadius: 12, shadowStrength: 0.6)
                .contentShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            }
            .buttonStyle(.plain)
            .accessibilityLabel("核查跳过，共 \(skippedItems.count) 项，\(isSkippedExpanded ? "已展开" : "点击展开")")
            .accessibilityIdentifier("activeTasks.skippedCategory")

            if isSkippedExpanded {
                VStack(alignment: .leading, spacing: 9) {
                    ForEach(skippedItems) { item in
                        ActiveTaskItemRow(store: store, item: item) {
                            selectedWork = item.work
                        }
                    }
                }
                .padding(.leading, 10)
            }
        }
    }

    private func sectionTitle(_ title: LocalizedStringKey, count: Int?) -> some View {
        HStack(spacing: 6) {
            Text(title)
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(MoMoPalette.muted)
            if let count, count > 0 {
                Text("\(count)")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(MoMoPalette.muted)
            }
            Spacer()
        }
        .padding(.horizontal, 2)
    }

    private var headerBar: some View {
        VStack(spacing: 10) {
            if !isPopover {
                HStack(spacing: 10) {
                    Text("任务")
                        .font(.system(size: 16, weight: .semibold))
                        .foregroundStyle(MoMoPalette.ink)
                        .accessibilityAddTraits(.isHeader)
                    if activeItems.count > 0 {
                        Text("\(activeItems.count)")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(MoMoPalette.canvas)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2)
                            .background(MoMoPalette.ink, in: Capsule())
                            .accessibilityLabel("共 \(activeItems.count) 项正在进行")
                    }
                    Spacer()
                    Button {
                        dismiss()
                    } label: {
                        Image(systemName: "xmark")
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundStyle(MoMoPalette.muted)
                            .frame(width: 30, height: 30)
                            .background(MoMoPalette.ink.opacity(0.06), in: Circle())
                            .contentShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("关闭")
                    .accessibilityIdentifier("activeTasks.close")
                }
            }

            segmentedControl
        }
        .padding(.horizontal, isPopover ? 14 : 18)
        .padding(.top, isPopover ? 10 : 14)
        .padding(.bottom, isPopover ? 10 : 12)
    }

    private var segmentedControl: some View {
        HStack(spacing: 3) {
            segmentButton(
                tab: .live,
                title: "实时动态",
                badge: activeItems.count > 0 ? "\(activeItems.count)" : nil,
                id: "activeTasks.tab.live"
            )
            segmentButton(
                tab: .scheduled,
                title: "定时任务",
                badge: scheduledTasks.isEmpty ? nil : "\(scheduledTasks.count)",
                id: "activeTasks.tab.scheduled"
            )
        }
        .padding(3)
        .background(MoMoPalette.ink.opacity(0.06), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    private func segmentButton(tab: PanelTab, title: LocalizedStringKey, badge: String?, id: String) -> some View {
        let selected = activeTab == tab
        return Button {
            withAnimation(.snappy(duration: 0.18)) {
                activeTab = tab
            }
        } label: {
            HStack(spacing: 5) {
                Text(title)
                    .font(.system(size: 12.5, weight: selected ? .semibold : .medium))
                if let badge {
                    Text(badge)
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(selected ? MoMoPalette.ink.opacity(0.7) : MoMoPalette.muted.opacity(0.8))
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .background(
                            MoMoPalette.ink.opacity(selected ? 0.08 : 0.05),
                            in: Capsule()
                        )
                }
            }
            .foregroundStyle(selected ? MoMoPalette.ink : MoMoPalette.muted)
            .frame(maxWidth: .infinity)
            .padding(.vertical, 6)
            .background {
                if selected {
                    RoundedRectangle(cornerRadius: 7.5, style: .continuous)
                        .fill(MoMoPalette.paper)
                        .shadow(color: MoMoPalette.ink.opacity(0.08), radius: 2, y: 1)
                }
            }
            .contentShape(RoundedRectangle(cornerRadius: 7.5, style: .continuous))
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier(id)
    }

    private var emptyState: some View {
        VStack(spacing: 10) {
            if overviewFailed || store?.canContactServer != true {
                Text("暂时无法同步")
                    .font(.system(size: 14))
                    .foregroundStyle(MoMoPalette.muted)
            } else if store?.workOverview == nil {
                ProgressView().controlSize(.regular)
                Text("正在同步任务列表…")
                    .font(.system(size: 14, weight: .regular))
                    .foregroundStyle(MoMoPalette.muted)
            } else {
                Image(systemName: "checklist")
                    .font(.system(size: 28, weight: .regular))
                    .foregroundStyle(MoMoPalette.muted)
                    .accessibilityHidden(true)
                Text("当前没有正在进行的任务")
                    .font(.system(size: 15, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                Text("SuperAgent 主动派发或后台执行的子任务会在这里实时展示，点进任意任务可查看具体执行步骤。")
                    .font(.system(size: 12))
                    .foregroundStyle(MoMoPalette.muted)
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: 260)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(28)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("activeTasks.empty")
    }
}

private struct ActiveTaskItemRow: View {
    let store: RemoteTaskStore?
    let item: AgentActiveTasksSnapshot.Item
    let onSelect: () -> Void
    @State private var hovered = false

    private var dotColor: Color {
        if item.isHistorical {
            switch item.work.state {
            case "failed": return MoMoPalette.failure
            case "dropped", "cancelled": return MoMoPalette.muted.opacity(0.55)
            default: return MoMoPalette.ink.opacity(0.75)
            }
        }
        if item.isUrgent { return Color.orange }
        if item.work.waitReason == "external" || item.work.nativeState == "idle" || item.work.nativeState == "proactive:idle" {
            return MoMoPalette.muted.opacity(0.65)
        }
        return MoMoPalette.ink
    }

    var body: some View {
        HStack(spacing: 10) {
            Button(action: onSelect) {
                VStack(alignment: .leading, spacing: 6) {
                    Text(item.title)
                        .font(.system(size: 14, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)
                        .lineLimit(2)
                        .multilineTextAlignment(.leading)
                        .frame(maxWidth: .infinity, alignment: .leading)

                    HStack(spacing: 6) {
                        if item.isStopping {
                            ProgressView().controlSize(.mini)
                        } else {
                            Circle()
                                .fill(dotColor)
                                .frame(width: 6, height: 6)
                                .accessibilityHidden(true)
                        }
                        Text(item.statusLabel)
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(item.isUrgent ? Color.orange : MoMoPalette.muted)

                        if let origin = item.originLabel, !origin.isEmpty {
                            Text("·")
                                .font(.system(size: 12))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.6))
                            Text(origin)
                                .font(.system(size: 11, weight: .regular))
                                .foregroundStyle(MoMoPalette.muted)
                                .lineLimit(1)
                        }

                        if let badge = item.dateBadge {
                            Spacer(minLength: 4)
                            Text(badge)
                                .font(.system(size: 11, weight: item.isCrossDaySource ? .semibold : .regular))
                                .foregroundStyle(item.isCrossDaySource ? Color.orange : MoMoPalette.muted)
                                .padding(.horizontal, item.isCrossDaySource ? 6 : 0)
                                .padding(.vertical, item.isCrossDaySource ? 2 : 0)
                                .background(
                                    item.isCrossDaySource ? Color.orange.opacity(0.12) : Color.clear,
                                    in: Capsule()
                                )
                        }
                    }

                    if let summary = item.summaryPreview {
                        Text(summary)
                            .font(.system(size: 12))
                            .foregroundStyle(MoMoPalette.muted)
                            .lineLimit(1)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("\(item.title)，\(item.statusLabel)，点击查看任务详情")

            if item.canStop, let store {
                Button {
                    Task {
                        await store.cancelBackgroundWork(item.work)
                    }
                } label: {
                    Text("停止")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 5)
                        .background(MoMoPalette.ink.opacity(0.08), in: Capsule())
                        .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .disabled(!store.canContactServer || item.isStopping)
                .accessibilityLabel("停止任务：\(item.title)")
                .accessibilityIdentifier("activeTasks.stop.\(item.id)")
            }

            Button(action: onSelect) {
                Image(systemName: "chevron.right")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(MoMoPalette.muted.opacity(0.75))
                    .frame(width: 20, height: 28)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHidden(true)
        }
        .padding(14)
        .momoElevatedCard(cornerRadius: 12, isFocused: hovered, shadowStrength: hovered ? 0.95 : 0.55)
        #if os(macOS)
        .onHover { hovered = $0 }
        #endif
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("activeTasks.item.\(item.id)")
    }
}

private struct AgentTaskDetailView: View {
    let store: RemoteTaskStore?
    let initialWork: ConversationWork
    let isPopover: Bool
    let onBack: () -> Void
    let onDismissSheet: () -> Void

    @State private var detail: ConversationWorkDetail?
    @State private var loading = true
    @State private var loadError: String?
    @State private var stopping = false
    @State private var previewAttachment: AgentAttachment?

    private var effectiveTitle: String {
        detail?.title ?? initialWork.title ?? String(localized: "后台任务")
    }

    private var effectiveStatusLabel: String {
        if stopping || store?.isControlInFlight(initialWork.id) == true {
            return String(localized: "正在停止")
        }
        if let detail { return detail.statusLabel }
        if initialWork.state == "failed" { return String(localized: "无法完成") }
        return initialWork.isPending ? String(localized: "正在执行") : String(localized: "已结束")
    }

    private var isActive: Bool {
        detail?.isActive ?? initialWork.isPending
    }

    private var canStop: Bool {
        guard let store, store.canContactServer, !stopping, !store.isControlInFlight(initialWork.id) else { return false }
        if let detail { return detail.cancellable && detail.isActive }
        return initialWork.cancellable == true && initialWork.isPending
    }

    private var isCrossDayBackfill: Bool {
        guard let recTs = detail?.sourceRecordedAt ?? initialWork.sourceRecordedAt, recTs > 0 else { return false }
        let dispatchTs = detail?.createdAt ?? initialWork.createdAt ?? Date().timeIntervalSince1970
        return !Calendar.current.isDate(
            Date(timeIntervalSince1970: recTs),
            inSameDayAs: Date(timeIntervalSince1970: dispatchTs)
        )
    }

    private var currentRunningActivity: ConversationWorkDetail.ActivityItem? {
        detail?.activities.last(where: { $0.status == "running" })
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                overviewCard

                if let question = detail?.attentionQuestion, !question.isEmpty {
                    detailSectionCard(title: "等待你的确认", icon: "exclamationmark.bubble.fill", tint: .orange) {
                        Text(question)
                            .font(.system(size: 13))
                            .foregroundStyle(MoMoPalette.ink)
                            .textSelection(.enabled)
                    }
                }

                if isActive {
                    liveStepBanner
                }

                if let summary = detail?.summary ?? initialWork.summary, !summary.isEmpty {
                    detailSectionCard(title: "处理结论", icon: "checkmark.seal", tint: MoMoPalette.ink) {
                        Text(summary)
                            .font(.system(size: 13))
                            .foregroundStyle(MoMoPalette.ink)
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        if let ws = detail?.workspacePath, !ws.isEmpty {
                            Text("工作目录：\(ws)")
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(MoMoPalette.muted)
                                .textSelection(.enabled)
                                .padding(.top, 4)
                        }
                    }
                }

                if let attachments = detail?.attachments, !attachments.isEmpty {
                    deliverablesCard(attachments)
                }

                if detail?.scope != nil || detail?.triggerPreview != nil {
                    dispatchMandateCard
                }

                if let todos = detail?.todos, !todos.isEmpty {
                    todosCard(todos)
                }

                activitiesCard
            }
            .padding(16)
        }
        .scrollBounceBehavior(.basedOnSize)
        .phoneScrollHeader {
            VStack(spacing: 0) {
                detailHeaderBar
                #if os(macOS)
                Divider().overlay(MoMoPalette.line)
                #endif
            }
        }
        .phonePageSurface()
        .clientAttachmentPreviewPresenter($previewAttachment) { item in
            guard let store else { return item }
            return try await store.resolveAttachment(item)
        }
        .task(id: initialWork.id) {
            await fetchDetail()
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(2))
                if Task.isCancelled { break }
                if let detail, !detail.isActive && !stopping {
                    break
                }
                await fetchDetail()
            }
        }
    }

    private func fetchDetail() async {
        guard let store else {
            loading = false
            return
        }
        do {
            let loaded = try await store.fetchWorkDetail(id: initialWork.id)
            detail = loaded
            loadError = nil
        } catch {
            if detail == nil {
                loadError = error.localizedDescription
            }
        }
        loading = false
    }

    private var detailHeaderBar: some View {
        HStack(spacing: 10) {
            Button(action: onBack) {
                HStack(spacing: 4) {
                    Image(systemName: "chevron.left")
                        .font(.system(size: 13, weight: .semibold))
                    Text("返回")
                        .font(.system(size: 14, weight: .medium))
                }
                .foregroundStyle(MoMoPalette.ink)
                .padding(.vertical, 4)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("activeTasks.detail.back")

            Spacer()

            Text(effectiveStatusLabel)
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(isActive ? MoMoPalette.ink : MoMoPalette.muted)
                .padding(.horizontal, 9)
                .padding(.vertical, 4)
                .background(MoMoPalette.ink.opacity(isActive ? 0.11 : 0.06), in: Capsule())

            if canStop, let store {
                Button {
                    stopping = true
                    Task {
                        await store.cancelBackgroundWorkByID(
                            initialWork.id,
                            generation: initialWork.executionGeneration ?? 1
                        )
                        await fetchDetail()
                        stopping = false
                    }
                } label: {
                    Text("停止")
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(MoMoPalette.failure)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 5)
                        .background(MoMoPalette.failure.opacity(0.12), in: Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("activeTasks.detail.stop")
            }

            if !isPopover {
                Button(action: onDismissSheet) {
                    Image(systemName: "xmark")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(MoMoPalette.muted)
                        .frame(width: 30, height: 30)
                        .background(MoMoPalette.ink.opacity(0.06), in: Circle())
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("关闭")
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
    }

    private var overviewCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(effectiveTitle)
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(MoMoPalette.ink)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)

            VStack(alignment: .leading, spacing: 6) {
                metaRow(
                    label: "任务来源",
                    value: detail?.originLabel ?? initialWork.originLabel ?? String(localized: "后台子任务")
                )

                if let rules = detail?.matchedRules, !rules.isEmpty {
                    metaRow(label: "命中规则", value: rules.joined(separator: "、"))
                }

                if let recTs = detail?.sourceRecordedAt ?? initialWork.sourceRecordedAt, recTs > 0 {
                    let recStr = AgentTaskDateFormatter.full(Date(timeIntervalSince1970: recTs))
                    let srcTitle = (detail?.sourceTitle ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    HStack(alignment: .top, spacing: 8) {
                        Text("录音时间")
                            .font(.system(size: 12))
                            .foregroundStyle(MoMoPalette.muted)
                            .frame(width: 56, alignment: .leading)
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 6) {
                                Text(recStr)
                                    .font(.system(size: 12, weight: isCrossDayBackfill ? .semibold : .regular))
                                    .foregroundStyle(isCrossDayBackfill ? Color.orange : MoMoPalette.ink)
                                if isCrossDayBackfill {
                                    Text("跨日历史录音")
                                        .font(.system(size: 10, weight: .semibold))
                                        .foregroundStyle(Color.orange)
                                        .padding(.horizontal, 6)
                                        .padding(.vertical, 2)
                                        .background(Color.orange.opacity(0.14), in: Capsule())
                                }
                            }
                            if !srcTitle.isEmpty {
                                Text(srcTitle)
                                    .font(.system(size: 11))
                                    .foregroundStyle(MoMoPalette.muted)
                            }
                        }
                    }
                }

                if let createdTs = detail?.createdAt ?? initialWork.createdAt, createdTs > 0 {
                    metaRow(
                        label: "派发时间",
                        value: AgentTaskDateFormatter.full(Date(timeIntervalSince1970: createdTs))
                    )
                }

                if let detail, detail.turnCount > 0 || detail.stepCount > 0 {
                    metaRow(label: "执行进度", value: "第 \(max(1, detail.turnCount)) 轮 · 已执行 \(detail.stepCount) 步")
                }
            }
        }
        .padding(14)
        .momoElevatedCard(cornerRadius: 12, shadowStrength: 0.6)
    }

    private func metaRow(label: String, value: String) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Text(label)
                .font(.system(size: 12))
                .foregroundStyle(MoMoPalette.muted)
                .frame(width: 56, alignment: .leading)
            Text(value)
                .font(.system(size: 12))
                .foregroundStyle(MoMoPalette.ink)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private var liveStepBanner: some View {
        HStack(alignment: .top, spacing: 10) {
            ProgressView()
                .controlSize(.small)
                .padding(.top, 2)
            VStack(alignment: .leading, spacing: 4) {
                Text("当前正在执行")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(MoMoPalette.muted)
                Text(currentRunningActivity?.title ?? String(localized: "正在分析上下文并规划下一步动作…"))
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                if let cmd = currentRunningActivity?.detail, !cmd.isEmpty {
                    Text(cmd)
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(MoMoPalette.muted)
                        .lineLimit(2)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(13)
        .momoElevatedCard(cornerRadius: 12, isFocused: true, shadowStrength: 0.7)
    }

    private var dispatchMandateCard: some View {
        detailSectionCard(title: "子任务派发说明", icon: "arrow.triangle.branch", tint: MoMoPalette.ink) {
            if let scope = detail?.scope, !scope.isEmpty {
                Text(scope)
                    .font(.system(size: 13))
                    .foregroundStyle(MoMoPalette.ink)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if let preview = detail?.triggerPreview, !preview.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    Text("触发上下文片段")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(MoMoPalette.muted)
                    Text(preview)
                        .font(.system(size: 12))
                        .foregroundStyle(MoMoPalette.muted)
                        .lineLimit(6)
                        .textSelection(.enabled)
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(MoMoPalette.ink.opacity(0.04), in: RoundedRectangle(cornerRadius: 10))
                }
                .padding(.top, detail?.scope == nil ? 0 : 6)
            }
        }
    }

    private func deliverablesCard(_ attachments: [AgentAttachment]) -> some View {
        detailSectionCard(title: "交付附件（\(attachments.count)）", icon: "doc.richtext", tint: MoMoPalette.ink) {
            VStack(alignment: .leading, spacing: 8) {
                ForEach(attachments) { item in
                    Button {
                        previewAttachment = item
                    } label: {
                        HStack(spacing: 10) {
                            Text(item.displayFormat)
                                .font(.system(size: 11, weight: .semibold, design: .monospaced))
                                .foregroundStyle(MoMoPalette.ink)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 6)
                                .background(MoMoPalette.ink.opacity(0.07), in: RoundedRectangle(cornerRadius: 8))

                            VStack(alignment: .leading, spacing: 2) {
                                Text(item.name)
                                    .font(.system(size: 13, weight: .medium))
                                    .foregroundStyle(MoMoPalette.ink)
                                    .lineLimit(1)
                                    .truncationMode(.middle)
                                Text("\(item.displaySize) · 点击查看")
                                    .font(.system(size: 11))
                                    .foregroundStyle(MoMoPalette.muted)
                            }
                            Spacer(minLength: 4)
                            Image(systemName: "chevron.right")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.75))
                        }
                        .padding(10)
                        .background(MoMoPalette.ink.opacity(0.035), in: RoundedRectangle(cornerRadius: 11))
                        .overlay {
                            RoundedRectangle(cornerRadius: 11)
                                .strokeBorder(MoMoPalette.line, lineWidth: 0.8)
                                .allowsHitTesting(false)
                        }
                        .contentShape(RoundedRectangle(cornerRadius: 11))
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("预览附件：\(item.name)")
                    .accessibilityIdentifier("activeTasks.detail.attachment.\(item.id)")
                }
            }
        }
    }

    private func todosCard(_ todos: [ConversationWorkDetail.TodoItem]) -> some View {
        detailSectionCard(title: "子任务检查项", icon: "checklist", tint: MoMoPalette.ink) {
            VStack(alignment: .leading, spacing: 7) {
                ForEach(todos) { todo in
                    HStack(alignment: .top, spacing: 8) {
                        Group {
                            switch todo.status {
                            case "completed":
                                Image(systemName: "checkmark.circle.fill")
                                    .foregroundStyle(MoMoPalette.success)
                            case "in_progress":
                                Image(systemName: "clock.arrow.circlepath")
                                    .foregroundStyle(Color.orange)
                            default:
                                Image(systemName: "circle")
                                    .foregroundStyle(MoMoPalette.muted)
                            }
                        }
                        .font(.system(size: 13))
                        .padding(.top, 1)

                        Text(todo.content)
                            .font(.system(size: 12))
                            .foregroundStyle(todo.status == "completed" ? MoMoPalette.muted : MoMoPalette.ink)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
        }
    }

    private var activitiesCard: some View {
        let activities = detail?.activities ?? []
        return detailSectionCard(
            title: activities.isEmpty ? "执行动态" : "执行动态（\(activities.count)）",
            icon: "waveform.path.ecg",
            tint: MoMoPalette.ink
        ) {
            if loading && detail == nil {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("正在加载 Worker 执行记录…")
                        .font(.system(size: 12))
                        .foregroundStyle(MoMoPalette.muted)
                }
                .padding(.vertical, 6)
            } else if activities.isEmpty {
                Text(loadError != nil ? "暂时无法读取详细步骤，请稍后重试。" : "暂无工具调用记录（任务可能在调度阶段直接完成或正在初始化）。")
                    .font(.system(size: 12))
                    .foregroundStyle(MoMoPalette.muted)
                    .padding(.vertical, 4)
            } else {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(Array(activities.enumerated().reversed()), id: \.element.id) { index, act in
                        activityRow(index: index + 1, item: act)
                        if index > 0 {
                            Divider().overlay(MoMoPalette.line.opacity(0.6))
                        }
                    }
                }
            }
        }
    }

    private func activityRow(index: Int, item: ConversationWorkDetail.ActivityItem) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: activityIcon(for: item.kind))
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(item.kind == "subagent" ? Color.blue : MoMoPalette.muted)
                .frame(width: 22, height: 22)
                .background(MoMoPalette.ink.opacity(0.05), in: Circle())

            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    Text("#\(index)")
                        .font(.system(size: 10, weight: .semibold, design: .monospaced))
                        .foregroundStyle(MoMoPalette.muted)
                    Text(item.title)
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    activityStatusBadge(item)
                }
                if let detailText = item.detail, !detailText.isEmpty {
                    Text(detailText)
                        .font(.system(size: 11, design: item.kind == "tool" ? .monospaced : .default))
                        .foregroundStyle(MoMoPalette.muted)
                        .lineLimit(4)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }
    }

    @ViewBuilder
    private func activityStatusBadge(_ item: ConversationWorkDetail.ActivityItem) -> some View {
        HStack(spacing: 4) {
            if item.status == "running" {
                ProgressView().controlSize(.mini)
            } else if item.status == "failed" {
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.system(size: 10))
                    .foregroundStyle(MoMoPalette.failure)
            } else {
                Image(systemName: "checkmark")
                    .font(.system(size: 9, weight: .bold))
                    .foregroundStyle(MoMoPalette.muted)
            }
            if let ts = item.timestamp, ts > 0 {
                Text(AgentTaskDateFormatter.timeOnly(Date(timeIntervalSince1970: ts)))
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundStyle(MoMoPalette.muted)
            }
        }
    }

    private func activityIcon(for kind: String) -> String {
        switch kind {
        case "subagent": return "person.2.wave.2"
        case "report": return "flag.checkered"
        case "thought": return "text.bubble"
        default: return "terminal"
        }
    }

    private func detailSectionCard<Content: View>(
        title: String,
        icon: String,
        tint: Color,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 6) {
                Image(systemName: icon)
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(tint)
                Text(title)
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(MoMoPalette.muted)
                Spacer()
            }
            content()
        }
        .padding(14)
        .momoElevatedCard(cornerRadius: 12, shadowStrength: 0.55)
    }
}

private struct ScheduledTaskItemRow: View {
    let task: ScheduledTask
    let busy: Bool
    let canContactServer: Bool
    let onSelect: () -> Void
    let onToggle: (Bool) -> Void
    @State private var hovered = false

    private var statusTag: (text: String, tint: Color)? {
        switch task.runStatus {
        case .running:
            return (String(localized: "正在执行"), MoMoPalette.ink)
        case .failed:
            return (String(localized: "上次失败"), MoMoPalette.failure)
        default:
            if !task.enabled {
                return (String(localized: "已暂停"), MoMoPalette.muted)
            }
            return nil
        }
    }

    var body: some View {
        HStack(spacing: 10) {
            Button(action: onSelect) {
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 6) {
                        Text(task.title)
                            .font(.system(size: 14, weight: .medium))
                            .foregroundStyle(task.enabled ? MoMoPalette.ink : MoMoPalette.muted)
                            .lineLimit(1)
                        if task.isRunning {
                            ProgressView().controlSize(.mini)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)

                    HStack(spacing: 5) {
                        Text(task.scheduleLabel)
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(task.enabled ? MoMoPalette.muted : MoMoPalette.muted.opacity(0.75))
                        if let tag = statusTag {
                            Text("·")
                                .font(.system(size: 12))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.6))
                            Text(tag.text)
                                .font(.system(size: 11.5, weight: .medium))
                                .foregroundStyle(tag.tint)
                                .lineLimit(1)
                        }
                    }

                    Text(task.prompt)
                        .font(.system(size: 12))
                        .foregroundStyle(MoMoPalette.muted.opacity(task.enabled ? 0.85 : 0.6))
                        .lineLimit(1)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("\(task.title)，\(task.scheduleLabel)，\(task.enabled ? "已启用" : "已暂停")，点击查看详情")

            Toggle("", isOn: Binding(
                get: { task.enabled },
                set: { newValue in
                    guard newValue != task.enabled else { return }
                    onToggle(newValue)
                }
            ))
            .labelsHidden()
            .toggleStyle(.switch)
            #if os(macOS)
            .controlSize(.small)
            #else
            .tint(MoMoPalette.ink)
            #endif
            .disabled(busy || !canContactServer)
            .accessibilityLabel(task.enabled ? "暂停定时任务：\(task.title)" : "启用定时任务：\(task.title)")
            .accessibilityIdentifier("activeTasks.scheduled.toggle.\(task.id)")

            Button(action: onSelect) {
                Image(systemName: "chevron.right")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(MoMoPalette.muted.opacity(0.75))
                    .frame(width: 16, height: 28)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHidden(true)
        }
        .padding(14)
        .momoElevatedCard(cornerRadius: 12, isFocused: hovered, shadowStrength: hovered ? 0.95 : 0.55)
        #if os(macOS)
        .onHover { hovered = $0 }
        #endif
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("activeTasks.scheduled.item.\(task.id)")
    }
}

private struct ScheduledTaskDetailView: View {
    let store: RemoteTaskStore?
    let task: ScheduledTask
    let isPopover: Bool
    let onPrefillChat: ((String) -> Void)?
    let onOpenLiveTab: () -> Void
    let onBack: () -> Void
    let onDismissSheet: () -> Void

    @State private var toggling = false
    @State private var triggering = false
    @State private var deleting = false
    @State private var confirmDelete = false
    @State private var actionError: String?
    @State private var runFeedback: String?

    private var statusLabel: String {
        if task.isRunning || triggering {
            return String(localized: "执行中")
        }
        return task.enabled ? String(localized: "已启用") : String(localized: "已暂停")
    }

    private var lastRunStatusText: String? {
        guard let st = task.runStatus else { return nil }
        switch st {
        case .running: return String(localized: "正在执行")
        case .completed: return String(localized: "已完成")
        case .skipped: return String(localized: "当日无新记录，已跳过")
        case .cancelled: return String(localized: "已停止")
        case .failed: return String(localized: "执行失败")
        case .unknown: return task.lastRunStatus
        }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                overviewCard

                promptCard

                if let summary = task.lastRunSummary, !summary.isEmpty {
                    let isFailure = task.runStatus == .failed
                    detailCard(
                        title: isFailure ? "上次执行异常" : "上次执行摘要",
                        icon: isFailure ? "exclamationmark.triangle" : "checkmark.seal",
                        tint: isFailure ? MoMoPalette.failure : MoMoPalette.ink
                    ) {
                        Text(summary)
                            .font(.system(size: 12.5))
                            .foregroundStyle(isFailure ? MoMoPalette.failure : MoMoPalette.ink)
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }

                if let feedback = runFeedback {
                    HStack(spacing: 8) {
                        Text(feedback)
                            .font(.system(size: 12))
                            .foregroundStyle(MoMoPalette.ink)
                        Spacer(minLength: 4)
                        Button("查看动态", action: onOpenLiveTab)
                            .font(.system(size: 12, weight: .semibold))
                            .buttonStyle(.plain)
                            .foregroundStyle(MoMoPalette.ink)
                    }
                    .padding(12)
                    .background(MoMoPalette.ink.opacity(0.06), in: RoundedRectangle(cornerRadius: 10))
                }

                if let actionError {
                    Text(actionError)
                        .font(.system(size: 12))
                        .foregroundStyle(MoMoPalette.failure)
                        .padding(.horizontal, 4)
                }

                actionButtons
            }
            .padding(16)
        }
        .scrollBounceBehavior(.basedOnSize)
        .phoneScrollHeader {
            VStack(spacing: 0) {
                detailHeaderBar
                #if os(macOS)
                Divider().overlay(MoMoPalette.line)
                #endif
            }
        }
        .phonePageSurface()
        .confirmationDialog("删除这条定时任务？", isPresented: $confirmDelete, titleVisibility: .visible) {
            Button("删除", role: .destructive) {
                guard let store else { return }
                deleting = true
                actionError = nil
                Task {
                    defer { deleting = false }
                    do {
                        try await store.deleteScheduledTask(id: task.id)
                        onBack()
                    } catch {
                        actionError = ScheduledTaskPromptBuilder.userFacingError(error)
                    }
                }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("删除后将不再按时推送「\(task.title)」，已推送的聊天记录不会受影响。")
        }
    }

    private var detailHeaderBar: some View {
        HStack(spacing: 10) {
            Button(action: onBack) {
                HStack(spacing: 4) {
                    Image(systemName: "chevron.left")
                        .font(.system(size: 13, weight: .semibold))
                    Text("返回")
                        .font(.system(size: 14, weight: .medium))
                }
                .foregroundStyle(MoMoPalette.ink)
                .padding(.vertical, 4)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("activeTasks.scheduled.detail.back")

            Spacer()

            Text(statusLabel)
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(task.enabled ? MoMoPalette.ink : MoMoPalette.muted)
                .padding(.horizontal, 9)
                .padding(.vertical, 4)
                .background(MoMoPalette.ink.opacity(task.enabled ? 0.1 : 0.06), in: Capsule())

            if !isPopover {
                Button(action: onDismissSheet) {
                    Image(systemName: "xmark")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(MoMoPalette.muted)
                        .frame(width: 30, height: 30)
                        .background(MoMoPalette.ink.opacity(0.06), in: Circle())
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("关闭")
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
    }

    private var overviewCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(task.title)
                .font(.system(size: 16, weight: .semibold))
                .foregroundStyle(MoMoPalette.ink)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)

            VStack(alignment: .leading, spacing: 6) {
                metaRow(label: "触发时间", value: task.scheduleLabel)
                if task.enabled, let nextTs = task.nextRunAt, nextTs > 0 {
                    metaRow(
                        label: "下次执行",
                        value: AgentTaskDateFormatter.full(Date(timeIntervalSince1970: nextTs))
                    )
                }
                if let lastTs = task.lastRunAt, lastTs > 0 {
                    let dateStr = AgentTaskDateFormatter.full(Date(timeIntervalSince1970: lastTs))
                    let value = lastRunStatusText.map { "\(dateStr) · \($0)" } ?? dateStr
                    metaRow(label: "上次执行", value: value)
                }
            }

            Divider().overlay(MoMoPalette.line.opacity(0.8))

            HStack {
                Text("自动按时执行")
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                Spacer()
                Toggle("", isOn: Binding(
                    get: { task.enabled },
                    set: { newValue in
                        guard let store, newValue != task.enabled else { return }
                        toggling = true
                        actionError = nil
                        Task {
                            defer { toggling = false }
                            do {
                                try await store.toggleScheduledTask(task, enabled: newValue)
                            } catch {
                                actionError = ScheduledTaskPromptBuilder.userFacingError(error)
                            }
                        }
                    }
                ))
                .labelsHidden()
                .toggleStyle(.switch)
                #if os(macOS)
                .controlSize(.small)
                #else
                .tint(MoMoPalette.ink)
                #endif
                .disabled(toggling || store?.canContactServer != true)
            }
        }
        .padding(14)
        .momoElevatedCard(cornerRadius: 12, shadowStrength: 0.6)
    }

    private var promptCard: some View {
        detailCard(title: "任务提示词", icon: "text.alignleft", tint: MoMoPalette.ink) {
            Text(task.prompt)
                .font(.system(size: 13))
                .foregroundStyle(MoMoPalette.ink)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
                .lineSpacing(3)

            Text("如需修改时间或内容，直接发消息让 MoMo 调整即可。")
                .font(.system(size: 11.5))
                .foregroundStyle(MoMoPalette.muted)
                .padding(.top, 4)
        }
    }

    private var actionButtons: some View {
        VStack(spacing: 10) {
            if let onPrefillChat {
                Button {
                    onPrefillChat(ScheduledTaskPromptBuilder.adjustTaskDraft(for: task))
                } label: {
                    HStack(spacing: 6) {
                        Text("让 MoMo 调整")
                        Image(systemName: "arrow.up.right")
                            .font(.system(size: 11.5, weight: .semibold))
                    }
                    .font(.system(size: 13.5, weight: .medium))
                    .foregroundStyle(MoMoPalette.canvas)
                    .frame(maxWidth: .infinity)
                    .frame(height: 40)
                    .background(MoMoPalette.ink, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                    .contentShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("activeTasks.scheduled.detail.editInChat")
            }

            HStack(spacing: 10) {
                Button {
                    guard let store else { return }
                    triggering = true
                    actionError = nil
                    runFeedback = nil
                    Task {
                        defer { triggering = false }
                        do {
                            _ = try await store.runScheduledTaskNow(id: task.id)
                            runFeedback = String(localized: "已开始执行，完成后会直接发到聊天里")
                        } catch {
                            actionError = ScheduledTaskPromptBuilder.userFacingError(error)
                        }
                    }
                } label: {
                    HStack(spacing: 5) {
                        if triggering {
                            ProgressView().controlSize(.mini)
                        } else {
                            Image(systemName: "play.fill")
                                .font(.system(size: 10.5))
                        }
                        Text(triggering ? "触发中…" : "立即试跑")
                    }
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                    .frame(maxWidth: .infinity)
                    .frame(height: 36)
                    .background(MoMoPalette.ink.opacity(0.07), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                    .contentShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .buttonStyle(.plain)
                .disabled(triggering || task.isRunning || store?.canContactServer != true)
                .accessibilityIdentifier("activeTasks.scheduled.detail.runNow")

                Button {
                    confirmDelete = true
                } label: {
                    HStack(spacing: 5) {
                        Image(systemName: "trash")
                            .font(.system(size: 11.5))
                        Text(deleting ? "删除中…" : "删除")
                    }
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(MoMoPalette.failure)
                    .frame(maxWidth: .infinity)
                    .frame(height: 36)
                    .background(MoMoPalette.failure.opacity(0.09), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                    .contentShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .buttonStyle(.plain)
                .disabled(deleting || store?.canContactServer != true)
                .accessibilityIdentifier("activeTasks.scheduled.detail.delete")
            }
        }
    }

    private func metaRow(label: String, value: String) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Text(label)
                .font(.system(size: 12))
                .foregroundStyle(MoMoPalette.muted)
                .frame(width: 56, alignment: .leading)
            Text(value)
                .font(.system(size: 12))
                .foregroundStyle(MoMoPalette.ink)
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func detailCard<Content: View>(
        title: String,
        icon: String,
        tint: Color,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 6) {
                Image(systemName: icon)
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(tint)
                Text(title)
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(MoMoPalette.muted)
                Spacer()
            }
            content()
        }
        .padding(14)
        .momoElevatedCard(cornerRadius: 12, shadowStrength: 0.55)
    }
}
