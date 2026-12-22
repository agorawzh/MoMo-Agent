import Observation
import SwiftUI
import MoMoAgentClient

@MainActor @Observable
final class DesktopCompanionDismissUndo {
    private(set) var pendingItem: TodayTodoItem?
    private(set) var generation: UInt64 = 0
    @ObservationIgnored private var timerTask: Task<Void, Never>?
    let undoDuration: TimeInterval

    init(undoDuration: TimeInterval = 5.0) {
        self.undoDuration = undoDuration
    }

    func stageDismiss(_ item: TodayTodoItem, store: InterestReadingStore) {
        commitNow(using: store)
        pendingItem = item
        generation &+= 1
        let expectedGen = generation
        let waitNanos = UInt64(max(0.1, undoDuration) * 1_000_000_000)
        timerTask = Task { @MainActor [weak self, weak store] in
            do {
                try await Task.sleep(nanoseconds: waitNanos)
            } catch {
                return
            }
            guard let self, let store, self.generation == expectedGen else { return }
            self.commitNow(using: store)
        }
    }

    @discardableResult
    func undo() -> Bool {
        guard pendingItem != nil else { return false }
        timerTask?.cancel()
        timerTask = nil
        pendingItem = nil
        return true
    }

    func commitNow(using store: InterestReadingStore) {
        timerTask?.cancel()
        timerTask = nil
        guard let item = pendingItem else { return }
        pendingItem = nil
        store.dismissTodo(item)
    }
}

extension DesktopModel {
    func companionState(
        pendingDismissID: String? = nil,
        showingRemainingQuota: Bool = false
    ) -> DesktopCompanionState {
        let online = status?.agentOnline == true && taskStore?.connectionState == .ready
        let quotaRing = DesktopCompanionQuotaRing(
            snapshot: modelQuota,
            loading: loadingModelQuota,
            showingRemaining: showingRemainingQuota
        )
        return DesktopCompanionState(
            prepared: setupStep == .completed,
            online: online,
            todos: interestReading.todayTodos,
            pendingDismissID: pendingDismissID,
            quotaRing: quotaRing
        )
    }

    func refreshCompanionData() {
        guard setupStep == .completed else { return }
        Task { @MainActor [weak self] in
            guard let self else { return }
            await self.interestReading.refreshLatestTodos(minimumInterval: 15)
        }
        Task { @MainActor [weak self] in
            guard let self else { return }
            await self.refreshModelQuota(force: false)
        }
    }
}

struct DesktopNotchQuotaRing: View {
    let ring: DesktopCompanionQuotaRing
    let online: Bool
    @Environment(\.accessibilityReduceMotion) private var reduced

    private func strokeColor(for severity: DesktopCompanionQuotaRing.Severity) -> Color {
        switch severity {
        case .urgent:
            return ModelQuotaStyle.urgentColor
        case .warning:
            return ModelQuotaStyle.warningColor(for: .dark)
        case .healthy:
            return .white.opacity(0.78)
        }
    }

    var body: some View {
        Group {
            switch ring.kind {
            case .unavailable:
                Circle()
                    .fill(.white.opacity(online ? 0.55 : 0.25))
                    .frame(width: 4.5, height: 4.5)
            case .loading:
                Circle()
                    .stroke(.white.opacity(0.22), lineWidth: 2.2)
                    .frame(width: 19, height: 19)
            case .percent(let fraction, _, _, let severity):
                ZStack {
                    Circle()
                        .stroke(.white.opacity(0.16), lineWidth: 2.2)
                    if fraction > 0 {
                        Circle()
                            .trim(from: 0, to: fraction)
                            .stroke(
                                strokeColor(for: severity),
                                style: StrokeStyle(lineWidth: 2.2, lineCap: .round)
                            )
                            .rotationEffect(.degrees(-90))
                            .animation(reduced ? nil : .easeOut(duration: 0.25), value: fraction)
                    }
                }
                .frame(width: 19, height: 19)
            case .balance(let severity):
                let color = strokeColor(for: severity)
                ZStack {
                    Circle()
                        .stroke(color, lineWidth: 2.2)
                    Circle()
                        .fill(color)
                        .frame(width: 4, height: 4)
                }
                .frame(width: 19, height: 19)
            }
        }
        .help(ring.tooltip)
        .accessibilityLabel(ring.tooltip.isEmpty ? (online ? String(localized: "在线") : String(localized: "离线")) : ring.tooltip)
        .accessibilityIdentifier("companion.quotaRing")
    }
}

struct DesktopCompanionCard: View {
    let model: DesktopModel
    let undo: DesktopCompanionDismissUndo
    let openChat: () -> Void
    let openToday: () -> Void
    let dispatchTodo: (TodayTodoItem) -> Void
    let pin: () -> Void
    @Environment(\.accessibilityReduceMotion) private var reduced
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @AppStorage(ModelQuotaDisplayMode.storageKey) private var quotaDisplayModeRaw = ModelQuotaDisplayMode.used.rawValue
    @State private var showAll = false

    private var quotaDisplayMode: ModelQuotaDisplayMode {
        ModelQuotaDisplayMode(rawValue: quotaDisplayModeRaw) ?? .used
    }

    private func statusColor(for state: DesktopCompanionState) -> Color {
        if !state.prepared || !state.online { return .white.opacity(0.32) }
        return .white.opacity(0.82)
    }

    private func foldLabel(for state: DesktopCompanionState) -> String {
        if showAll { return String(localized: "收起 ▴") }
        let hidden = state.hiddenOpenCount()
        var parts: [String] = []
        if hidden > 0 {
            parts.append(String(localized: "还有 \(hidden) 项"))
        }
        if state.completedCount > 0 {
            parts.append(String(localized: "已完成 \(state.completedCount)"))
        }
        return parts.joined(separator: " · ") + " ▾"
    }

    var body: some View {
        let state = model.companionState(
            pendingDismissID: undo.pendingItem?.id,
            showingRemainingQuota: quotaDisplayMode.showingRemaining
        )
        return VStack(alignment: .leading, spacing: 0) {
            // Preserved MoMo Avatar + Pebble Wordmark Header + Lightweight Chat Entry
            HStack(spacing: 12) {
                Button(action: openChat) {
                    PersonalAgentSlot(
                        size: 40,
                        active: false,
                        expression: !state.online ? .concerned : .present
                    )
                }
                .buttonStyle(.plain)
                .help(state.prepared ? String(localized: "和 MoMo 聊聊") : String(localized: "开始设置"))
                .accessibilityLabel(state.prepared ? String(localized: "和 MoMo 聊聊") : String(localized: "开始设置"))

                VStack(alignment: .leading, spacing: 3) {
                    PhoneBrandWordmark(.momo, size: 18)
                    HStack(spacing: 6) {
                        Circle()
                            .fill(statusColor(for: state))
                            .frame(width: 5.5, height: 5.5)
                            .accessibilityHidden(true)
                        Text(state.subtitle)
                            .font(.system(size: 11.5))
                            .monospacedDigit()
                            .foregroundStyle(.white.opacity(0.56))
                            .lineLimit(1)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)

                CompanionLightChatButton(
                    title: state.prepared ? String(localized: "聊聊") : String(localized: "设置"),
                    action: openChat
                )
                .accessibilityIdentifier("companion.openChat")
            }
            .padding(.horizontal, 20)
            .padding(.top, 10)
            .padding(.bottom, 12)

            if model.desktopHost?.humanHasControl == true {
                CompanionControlBanner {
                    do { try model.desktopHost?.returnControl() }
                    catch { model.desktopFailure = error.localizedDescription }
                }
                .padding(.horizontal, 20)
                .padding(.bottom, 10)
            }
            if let failure = model.desktopFailure {
                Text(failure)
                    .font(.caption)
                    .foregroundStyle(Color.red.opacity(0.9))
                    .padding(.horizontal, 20)
                    .padding(.bottom, 8)
            }

            Rectangle()
                .fill(.white.opacity(0.08))
                .frame(height: 0.5)
                .padding(.horizontal, 20)
                .accessibilityHidden(true)

            todoBody(for: state)

            if state.prepared {
                HStack(alignment: .center) {
                    CompanionQuietLinkButton(title: String(localized: "今日 ↗"), action: openToday)
                        .accessibilityIdentifier("companion.openToday")
                    Spacer(minLength: 8)
                    if state.hasOverflowOrCompleted() {
                        CompanionQuietLinkButton(title: foldLabel(for: state)) {
                            pin()
                            showAll.toggle()
                        }
                        .accessibilityIdentifier("companion.todos.toggleAll")
                    }
                }
                .padding(.horizontal, 20)
                .padding(.top, 6)
                .padding(.bottom, 12)
            }

            if let pending = undo.pendingItem {
                CompanionUndoStrip(
                    title: pending.title,
                    duration: undo.undoDuration
                ) {
                    _ = undo.undo()
                }
                .id(undo.generation)
            }
        }
        .frame(maxWidth: .infinity)
        .foregroundStyle(.white)
        .background {
            if reduceTransparency {
                Color(red: 0.08, green: 0.08, blue: 0.085)
            } else {
                ZStack {
                    LinearGradient(
                        colors: [
                            Color(red: 0.025, green: 0.025, blue: 0.03),
                            Color(red: 0.075, green: 0.075, blue: 0.088)
                        ],
                        startPoint: .top,
                        endPoint: .bottom
                    )
                    RadialGradient(
                        colors: [.white.opacity(0.04), .clear],
                        center: .topLeading,
                        startRadius: 4,
                        endRadius: 220
                    )
                }
            }
        }
        .environment(\.colorScheme, .dark)
        .animation(reduced ? nil : .easeOut(duration: 0.16), value: showAll)
        .animation(reduced ? nil : .easeOut(duration: 0.16), value: undo.pendingItem?.id)
    }

    @ViewBuilder
    private func todoBody(for state: DesktopCompanionState) -> some View {
        if !state.prepared {
            Button(action: openChat) {
                Text("完成设置后即可在这里查看今日待办")
                    .font(.system(size: 12))
                    .foregroundStyle(.white.opacity(0.45))
                    .frame(maxWidth: .infinity)
                    .padding(.horizontal, 20)
                    .padding(.vertical, 16)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
        } else if state.totalCount == 0 {
            Text("今日还没有待办事项")
                .font(.system(size: 12))
                .foregroundStyle(.white.opacity(0.42))
                .frame(maxWidth: .infinity)
                .padding(.horizontal, 20)
                .padding(.vertical, 16)
        } else if state.openCount == 0 && !showAll {
            HStack(spacing: 8) {
                Image(systemName: "checkmark")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.white.opacity(0.72))
                    .accessibilityHidden(true)
                Text("今日 \(state.totalCount) 项已全部完成")
                    .font(.system(size: 12.5))
                    .foregroundStyle(.white.opacity(0.78))
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 14)
        } else if showAll {
            ScrollView {
                todoStream(for: state)
            }
            .scrollBounceBehavior(.basedOnSize)
            .frame(maxHeight: 244)
        } else {
            todoStream(for: state)
        }
    }

    private func todoStream(for state: DesktopCompanionState) -> some View {
        let visibleOpen = state.visibleOpenTodos(showAll: showAll)
        let showingDone = showAll && !state.completedTodos.isEmpty
        let canDispatch = model.taskStore != nil

        return VStack(alignment: .leading, spacing: 0) {
            ForEach(Array(visibleOpen.enumerated()), id: \.element.id) { idx, item in
                CompanionTodoRow(
                    item: item,
                    canDispatch: canDispatch && !item.completed,
                    onToggle: {
                        pin()
                        model.interestReading.toggleTodo(item)
                    },
                    onDispatch: { dispatchTodo(item) },
                    onDismiss: {
                        pin()
                        undo.stageDismiss(item, store: model.interestReading)
                    }
                )
                .accessibilityIdentifier("companion.todo.\(item.id)")

                if idx + 1 < visibleOpen.count {
                    Rectangle()
                        .fill(.white.opacity(0.06))
                        .frame(height: 0.5)
                        .padding(.leading, 45)
                        .padding(.trailing, 20)
                        .accessibilityHidden(true)
                }
            }

            if showingDone {
                if !visibleOpen.isEmpty {
                    Rectangle()
                        .fill(.white.opacity(0.08))
                        .frame(height: 0.5)
                        .padding(.horizontal, 20)
                        .padding(.vertical, 4)
                        .accessibilityHidden(true)
                }
                ForEach(Array(state.completedTodos.enumerated()), id: \.element.id) { idx, item in
                    CompanionTodoRow(
                        item: item,
                        canDispatch: false,
                        onToggle: {
                            pin()
                            model.interestReading.toggleTodo(item)
                        },
                        onDispatch: { dispatchTodo(item) },
                        onDismiss: {
                            pin()
                            undo.stageDismiss(item, store: model.interestReading)
                        }
                    )
                    .accessibilityIdentifier("companion.todo.\(item.id)")

                    if idx + 1 < state.completedTodos.count {
                        Rectangle()
                            .fill(.white.opacity(0.06))
                            .frame(height: 0.5)
                            .padding(.leading, 45)
                            .padding(.trailing, 20)
                            .accessibilityHidden(true)
                    }
                }
            }
        }
    }
}

private struct CompanionTodoRow: View {
    let item: TodayTodoItem
    let canDispatch: Bool
    let onToggle: () -> Void
    let onDispatch: () -> Void
    let onDismiss: () -> Void

    @State private var isHovered = false
    @State private var delegateHovered = false
    @State private var dismissHovered = false
    @State private var hintHovered = false

    private static let hoverSurface = Color(.sRGB, red: 0.105, green: 0.105, blue: 0.118, opacity: 1.0)

    private var categoryIcon: String {
        switch item.category {
        case .work: return "briefcase"
        case .life: return "leaf"
        }
    }

    private var rightMetaText: String? {
        guard !item.completed else { return nil }
        var parts: [String] = []
        if let carried = item.carriedLabel, !carried.isEmpty {
            parts.append(carried)
        }
        if !item.due.isEmpty {
            parts.append(item.due)
        }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Button(action: onToggle) {
                ZStack {
                    RoundedRectangle(cornerRadius: 4, style: .continuous)
                        .fill(item.completed ? .white.opacity(0.85) : Color.clear)
                        .frame(width: 15, height: 15)
                        .overlay {
                            RoundedRectangle(cornerRadius: 4, style: .continuous)
                                .strokeBorder(
                                    item.completed ? .white.opacity(0.85) : .white.opacity(isHovered ? 0.65 : 0.35),
                                    lineWidth: 1.15
                                )
                        }
                    if item.completed {
                        Image(systemName: "checkmark")
                            .font(.system(size: 8.5, weight: .bold))
                            .foregroundStyle(.black)
                    }
                }
                .frame(width: 18, height: 18, alignment: .center)
                .padding(.top, 1)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(item.completed ? String(localized: "取消完成：\(item.title)") : String(localized: "标记完成：\(item.title)"))
            .accessibilityIdentifier("companion.todo.toggle.\(item.id)")

            VStack(alignment: .leading, spacing: 3) {
                HStack(alignment: .center, spacing: 6) {
                    Image(systemName: categoryIcon)
                        .font(.system(size: 9.5, weight: .regular))
                        .foregroundStyle(.white.opacity(0.32))
                        .frame(width: 11)
                        .accessibilityHidden(true)

                    Text(item.title)
                        .font(.system(size: 13, weight: .regular))
                        .foregroundStyle(.white.opacity(0.92))
                        .strikethrough(item.completed, color: .white.opacity(0.55))
                        .lineLimit(1)

                    Spacer(minLength: 6)

                    if let meta = rightMetaText {
                        Text(meta)
                            .font(.system(size: 11))
                            .monospacedDigit()
                            .foregroundStyle(.white.opacity(0.36))
                            .lineLimit(1)
                            .opacity(isHovered ? 0 : 1)
                    }
                }

                if !item.completed && !item.completionHint.isEmpty {
                    Button(action: onToggle) {
                        HStack(spacing: 4) {
                            Image(systemName: "checkmark.circle")
                                .font(.system(size: 10, weight: .regular))
                            Text("\(item.completionHint) · 标为完成")
                                .font(.system(size: 11))
                                .underline(hintHovered)
                        }
                        .foregroundStyle(.white.opacity(hintHovered ? 0.88 : 0.44))
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .onHover { hintHovered = $0 }
                }
            }
            .opacity(item.completed ? 0.38 : 1.0)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 9.5)
        .background(isHovered ? Self.hoverSurface : Color.clear)
        .overlay(alignment: .trailing) {
            if isHovered {
                HStack(spacing: 10) {
                    if canDispatch {
                        Button(action: onDispatch) {
                            Text("交给 MoMo ↗")
                                .font(.system(size: 11.5, weight: .medium))
                                .underline(delegateHovered)
                                .foregroundStyle(.white.opacity(0.92))
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .onHover { delegateHovered = $0 }
                        .help("跳转到聊天并预填输入框")
                        .accessibilityIdentifier("companion.todo.delegate.\(item.id)")
                    }

                    Button(action: onDismiss) {
                        Image(systemName: "xmark")
                            .font(.system(size: 9.5, weight: .semibold))
                            .foregroundStyle(.white.opacity(dismissHovered ? 0.95 : 0.48))
                            .frame(width: 18, height: 18)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .onHover { dismissHovered = $0 }
                    .help("删除待办（支持撤销）")
                    .accessibilityIdentifier("companion.todo.dismiss.\(item.id)")
                }
                .padding(.leading, 28)
                .padding(.trailing, 18)
                .padding(.vertical, 4)
                .background {
                    LinearGradient(
                        stops: [
                            .init(color: Self.hoverSurface.opacity(0), location: 0.0),
                            .init(color: Self.hoverSurface, location: 0.28),
                            .init(color: Self.hoverSurface, location: 1.0)
                        ],
                        startPoint: .leading,
                        endPoint: .trailing
                    )
                }
            }
        }
        .contentShape(Rectangle())
        .help(item.detail.isEmpty ? item.title : "\(item.title)\n\(item.detail)")
        .onHover { hovering in
            guard hovering != isHovered else { return }
            isHovered = hovering
            if !hovering {
                delegateHovered = false
                dismissHovered = false
                hintHovered = false
            }
        }
    }
}

private struct CompanionLightChatButton: View {
    let title: String
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 5) {
                Image(systemName: "bubble.left.fill")
                    .font(.system(size: 10))
                    .accessibilityHidden(true)
                Text(title)
                    .font(.system(size: 11.5, weight: .medium))
            }
            .foregroundStyle(.white.opacity(hovered ? 0.98 : 0.82))
            .padding(.horizontal, 10)
            .frame(height: 26)
            .background(.white.opacity(hovered ? 0.16 : 0.08), in: Capsule())
            .overlay(Capsule().strokeBorder(.white.opacity(hovered ? 0.16 : 0.08), lineWidth: 0.5))
            .contentShape(Capsule())
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.97))
        .onHover { hovered = $0 }
        .help("打开 MoMo 聊天")
    }
}

private struct CompanionQuietLinkButton: View {
    let title: String
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 11, weight: .regular))
                .foregroundStyle(.white.opacity(hovered ? 0.88 : 0.42))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovered = $0 }
    }
}

private struct CompanionUndoStrip: View {
    let title: String
    let duration: TimeInterval
    let onUndo: () -> Void

    @Environment(\.accessibilityReduceMotion) private var reduced
    @State private var hovered = false
    @State private var drained = false

    var body: some View {
        VStack(spacing: 0) {
            GeometryReader { proxy in
                ZStack(alignment: .leading) {
                    Rectangle().fill(.white.opacity(0.08))
                    Rectangle()
                        .fill(.white.opacity(0.45))
                        .frame(width: drained ? 0 : proxy.size.width)
                        .animation(reduced ? nil : .linear(duration: duration), value: drained)
                }
            }
            .frame(height: 0.5)
            .padding(.horizontal, 20)
            .onAppear {
                drained = false
                DispatchQueue.main.async {
                    drained = true
                }
            }

            HStack(spacing: 12) {
                Text("已删除「\(title)」")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.white.opacity(0.54))
                    .lineLimit(1)
                Spacer(minLength: 8)
                Button(action: onUndo) {
                    Text("撤销")
                        .font(.system(size: 11.5, weight: .semibold))
                        .underline(hovered)
                        .foregroundStyle(.white.opacity(0.92))
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .onHover { hovered = $0 }
                .accessibilityIdentifier("companion.todos.undo")
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 9.5)
        }
    }
}

private struct CompanionControlBanner: View {
    let returnControl: () -> Void
    @State private var hovered = false

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "hand.raised.fill").font(.system(size: 11)).foregroundStyle(.orange).accessibilityHidden(true)
            Text("电脑当前由你控制").font(.system(size: 12, weight: .medium)).foregroundStyle(.white.opacity(0.9))
            Spacer(minLength: 8)
            Button(action: returnControl) {
                Text("交还 MoMo")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.white)
                    .padding(.horizontal, 10).padding(.vertical, 5)
                    .background(.white.opacity(hovered ? 0.24 : 0.15), in: Capsule())
                    .contentShape(Capsule())
            }
            .buttonStyle(.plain)
            .onHover { hovered = $0 }
        }
        .padding(.horizontal, 12).padding(.vertical, 8)
        .background(.white.opacity(0.065), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 11, style: .continuous).strokeBorder(Color.orange.opacity(0.32), lineWidth: 0.5))
    }
}
