import Foundation
import CoreGraphics
import MoMoAgentClient

@main
enum CompanionStateChecks {
    static func todo(
        _ id: String,
        category: TodayTodoCategory = .work,
        title: String = "整理录音",
        completed: Bool = false
    ) -> TodayTodoItem {
        TodayTodoItem(
            id: id,
            day: "2026-12-18",
            category: category,
            title: title,
            completed: completed
        )
    }

    static func main() throws {
        // Todo partitioning, visible cap, and pending-dismiss exclusion
        let items = [
            todo("t1", title: "待办一"),
            todo("t2", title: "待办二"),
            todo("t3", category: .life, title: "待办三"),
            todo("t4", title: "待办四"),
            todo("t5", category: .life, title: "待办五"),
            todo("t6", title: "已完成一", completed: true),
        ]
        let normal = DesktopCompanionState(prepared: true, online: true, todos: items)
        precondition(normal.openCount == 5 && normal.completedCount == 1 && normal.totalCount == 6)
        precondition(normal.visibleOpenTodos(showAll: false).map(\.id) == ["t1", "t2", "t3", "t4"])
        precondition(normal.visibleOpenTodos(showAll: true).count == 5)
        precondition(normal.hiddenOpenCount() == 1 && normal.hasOverflowOrCompleted())
        precondition(normal.subtitle == "今日待办 · 剩 5 项（1/6）")

        let pendingDismiss = DesktopCompanionState(
            prepared: true,
            online: true,
            todos: items,
            pendingDismissID: "t2"
        )
        precondition(pendingDismiss.openCount == 4 && pendingDismiss.totalCount == 5)
        precondition(!pendingDismiss.openTodos.contains(where: { $0.id == "t2" }))
        precondition(pendingDismiss.visibleOpenTodos(showAll: false).map(\.id) == ["t1", "t3", "t4", "t5"])
        precondition(pendingDismiss.hiddenOpenCount() == 0 && pendingDismiss.hasOverflowOrCompleted())

        let allDone = DesktopCompanionState(
            prepared: true,
            online: true,
            todos: [todo("d1", completed: true), todo("d2", completed: true)]
        )
        precondition(allDone.openCount == 0 && allDone.completedCount == 2)
        precondition(allDone.subtitle == "今日 2 项已全部完成")
        precondition(allDone.hasOverflowOrCompleted())

        let empty = DesktopCompanionState(prepared: true, online: true, todos: [])
        precondition(empty.subtitle == "今日暂无待办" && !empty.hasOverflowOrCompleted())

        let offlineWithTodos = DesktopCompanionState(prepared: true, online: false, todos: items)
        precondition(offlineWithTodos.openCount == 5 && offlineWithTodos.subtitle == "离线 · 剩 5 项（1/6）")
        precondition(DesktopCompanionState(prepared: true, online: false, todos: []).subtitle == "暂时离线")
        precondition(DesktopCompanionState(prepared: false, online: false, todos: items).subtitle == "开始设置")

        // AI usage quota ring derivation (healthy, warning, urgent, remaining mode, balance, loading, unsupported)
        let loadingRing = DesktopCompanionQuotaRing(snapshot: nil, loading: true, showingRemaining: false)
        precondition(loadingRing.kind == .loading && !loadingRing.tooltip.isEmpty)
        let absentRing = DesktopCompanionQuotaRing(snapshot: nil, loading: false, showingRemaining: false)
        precondition(absentRing.kind == .unavailable && absentRing.tooltip.isEmpty)

        let healthySnapshot = ModelQuotaSnapshot(
            provider: "openai-codex",
            buckets: [ModelQuotaBucket(id: "5h", name: "5h", window: "5h", remainingPercent: 62, usedPercent: 38)]
        )
        let healthyUsed = DesktopCompanionQuotaRing(snapshot: healthySnapshot, loading: false, showingRemaining: false)
        if case let .percent(fraction, used, displayed, severity) = healthyUsed.kind {
            precondition(abs(fraction - 0.38) < 0.001 && used == 38 && displayed == 38 && severity == .healthy)
        } else {
            preconditionFailure("Expected healthy percent ring")
        }
        precondition(healthyUsed.tooltip.contains("Codex") && healthyUsed.tooltip.contains("38%"))

        let healthyRemaining = DesktopCompanionQuotaRing(snapshot: healthySnapshot, loading: false, showingRemaining: true)
        if case let .percent(fraction, used, displayed, severity) = healthyRemaining.kind {
            precondition(abs(fraction - 0.62) < 0.001 && used == 38 && displayed == 62 && severity == .healthy)
        } else {
            preconditionFailure("Expected healthy remaining percent ring")
        }

        let warningSnapshot = ModelQuotaSnapshot(
            provider: "claude",
            buckets: [ModelQuotaBucket(id: "5h", name: "5h", window: "5h", remainingPercent: 16, usedPercent: 84)]
        )
        if case let .percent(_, _, _, severity) = DesktopCompanionQuotaRing(snapshot: warningSnapshot, loading: false, showingRemaining: false).kind {
            precondition(severity == .warning)
        } else {
            preconditionFailure("Expected warning percent ring")
        }

        let urgentSnapshot = ModelQuotaSnapshot(
            provider: "claude",
            exhausted: false,
            buckets: [ModelQuotaBucket(id: "5h", name: "5h", window: "5h", remainingPercent: 5, usedPercent: 95)]
        )
        if case let .percent(_, _, _, severity) = DesktopCompanionQuotaRing(snapshot: urgentSnapshot, loading: false, showingRemaining: false).kind {
            precondition(severity == .urgent)
        } else {
            preconditionFailure("Expected urgent percent ring")
        }

        let balanceSnapshot = ModelQuotaSnapshot(provider: "custom", providerLabel: "DeepSeek", balanceText: "¥48.20")
        let balanceRing = DesktopCompanionQuotaRing(snapshot: balanceSnapshot, loading: false, showingRemaining: false)
        precondition(balanceRing.kind == .balance(severity: .healthy) && balanceRing.tooltip.contains("¥48.20"))

        let unsupportedSnapshot = ModelQuotaSnapshot(provider: "custom", supported: false)
        precondition(DesktopCompanionQuotaRing(snapshot: unsupportedSnapshot, loading: false, showingRemaining: false).kind == .unavailable)

        // Notch physical camera geometry checks
        let screen = CGRect(x: 0, y: 0, width: 1920, height: 1200)
        let notch = DesktopNotchLayout(
            screen: screen,
            safeTop: 38,
            left: CGRect(x: 0, y: 1162, width: 860, height: 38),
            right: CGRect(x: 1060, y: 1162, width: 860, height: 38)
        )!
        precondition(notch.notch.width == 200 && notch.compactFrame.midX == 960)
        precondition(notch.compactFrame.maxY == screen.maxY && notch.compactFrame.height == 38)
        precondition(notch.expandedFrame(contentHeight: 220).maxY == screen.maxY)
        precondition(notch.expandedFrame(contentHeight: 220).height == 258 && notch.topPadding == 38)
        let external = DesktopNotchLayout(screen: CGRect(x: -1920, y: -1080, width: 1920, height: 1080), safeTop: 0, left: nil, right: nil)
        precondition(external == nil, "No physical notch means a native menu-bar item, never a simulated notch")
        precondition(DesktopNotchLayout(screen: screen, safeTop: 38, left: nil, right: nil) == nil)
        let offset = DesktopNotchLayout(
            screen: screen.offsetBy(dx: -1920, dy: -1200),
            safeTop: 38,
            left: CGRect(x: -1920, y: -38, width: 860, height: 38),
            right: CGRect(x: -860, y: -38, width: 860, height: 38)
        )!
        precondition(offset.compactFrame.midX == -960 && offset.compactFrame.maxY == 0)
        precondition(offset.screen.contains(offset.expandedFrame(contentHeight: 2000)))
        print("Companion state checks passed: today todos, pending dismiss, offline, AI quota ring severities and modes")
        print("Notch layout checks passed: camera exclusion, expansion anchor, external screen and negative screen origin")
    }
}
