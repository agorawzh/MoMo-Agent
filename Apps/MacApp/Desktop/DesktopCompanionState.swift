import Foundation
import MoMoAgentClient

struct DesktopCompanionQuotaRing: Equatable {
    enum Severity: Equatable {
        case healthy
        case warning
        case urgent
    }

    enum Kind: Equatable {
        case unavailable
        case loading
        case percent(fraction: Double, usedPercent: Int, displayedPercent: Int, severity: Severity)
        case balance(severity: Severity)
    }

    static let unavailable = DesktopCompanionQuotaRing(kind: .unavailable, tooltip: "")

    let kind: Kind
    let tooltip: String

    init(kind: Kind, tooltip: String) {
        self.kind = kind
        self.tooltip = tooltip
    }

    init(snapshot: ModelQuotaSnapshot?, loading: Bool, showingRemaining: Bool) {
        guard let snapshot else {
            if loading {
                self.kind = .loading
                self.tooltip = String(localized: "正在获取模型额度…")
            } else {
                self.kind = .unavailable
                self.tooltip = ""
            }
            return
        }

        guard snapshot.supported else {
            self.kind = .unavailable
            self.tooltip = ""
            return
        }

        let maxUsed = snapshot.maxUsedPercent
        let severity: Severity
        if snapshot.exhausted || maxUsed >= 90 {
            severity = .urgent
        } else if maxUsed >= 80 {
            severity = .warning
        } else {
            severity = .healthy
        }

        let provider = snapshot.displayProviderLabel.isEmpty
            ? String(localized: "模型额度")
            : snapshot.displayProviderLabel

        if let bucket = snapshot.primaryBucket {
            let displayed = bucket.displayedPercent(showingRemaining: showingRemaining)
            let fraction: Double = displayed > 0 ? max(0.05, min(1.0, Double(displayed) / 100.0)) : 0
            let prefix = showingRemaining ? String(localized: "剩余") : String(localized: "已用")
            let parts = snapshot.buckets.prefix(3).map { item -> String in
                let label = item.name.isEmpty ? item.window : item.name
                let pct = item.displayedPercent(showingRemaining: showingRemaining)
                return label.isEmpty ? "\(prefix) \(pct)%" : "\(label) \(prefix) \(pct)%"
            }
            self.kind = .percent(
                fraction: fraction,
                usedPercent: maxUsed,
                displayedPercent: displayed,
                severity: severity
            )
            self.tooltip = parts.isEmpty ? provider : "\(provider) · \(parts.joined(separator: " · "))"
        } else if !snapshot.balanceText.isEmpty {
            self.kind = .balance(severity: severity)
            self.tooltip = "\(provider) · \(snapshot.balanceText)"
        } else {
            self.kind = .unavailable
            self.tooltip = ""
        }
    }
}

struct DesktopCompanionState: Equatable {
    static let defaultVisibleOpenLimit = 4

    let prepared: Bool
    let online: Bool
    let openTodos: [TodayTodoItem]
    let completedTodos: [TodayTodoItem]
    let quotaRing: DesktopCompanionQuotaRing

    var totalCount: Int { openTodos.count + completedTodos.count }
    var openCount: Int { openTodos.count }
    var completedCount: Int { completedTodos.count }

    var subtitle: String {
        if !prepared { return String(localized: "开始设置") }
        if !online && totalCount == 0 { return String(localized: "暂时离线") }
        if totalCount == 0 { return String(localized: "今日暂无待办") }
        if openCount == 0 { return String(localized: "今日 \(totalCount) 项已全部完成") }
        if !online {
            return String(localized: "离线 · 剩 \(openCount) 项（\(completedCount)/\(totalCount)）")
        }
        return String(localized: "今日待办 · 剩 \(openCount) 项（\(completedCount)/\(totalCount)）")
    }

    init(
        prepared: Bool,
        online: Bool,
        todos: [TodayTodoItem] = [],
        pendingDismissID: String? = nil,
        quotaRing: DesktopCompanionQuotaRing = .unavailable
    ) {
        self.prepared = prepared
        self.online = online
        self.quotaRing = quotaRing

        var open: [TodayTodoItem] = []
        var completed: [TodayTodoItem] = []
        open.reserveCapacity(todos.count)
        for item in todos {
            if let pendingDismissID, item.id == pendingDismissID { continue }
            if item.completed {
                completed.append(item)
            } else {
                open.append(item)
            }
        }
        self.openTodos = open
        self.completedTodos = completed
    }

    func visibleOpenTodos(showAll: Bool, limit: Int = Self.defaultVisibleOpenLimit) -> [TodayTodoItem] {
        showAll ? openTodos : Array(openTodos.prefix(max(0, limit)))
    }

    func hiddenOpenCount(limit: Int = Self.defaultVisibleOpenLimit) -> Int {
        max(0, openTodos.count - max(0, limit))
    }

    func hasOverflowOrCompleted(limit: Int = Self.defaultVisibleOpenLimit) -> Bool {
        hiddenOpenCount(limit: limit) > 0 || !completedTodos.isEmpty
    }
}
