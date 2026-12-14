import SwiftUI
import MoMoAgentClient
import MoMoContracts
#if os(macOS)
import AppKit
#else
import UIKit
#endif

// MARK: - Todo Chat Prefill Prompt Builder

enum TodayTodoPromptBuilder {
    /// Clean, human-editable draft prefilled into the Chat composer (never auto-sent).
    static func draft(for todo: TodayTodoItem) -> String {
        let title = todo.title.trimmingCharacters(in: .whitespacesAndNewlines)
        let detail = todo.detail.trimmingCharacters(in: .whitespacesAndNewlines)
        if detail.isEmpty {
            return String(localized: "帮我推进这项待办：「\(title)」")
        }
        return String(localized: "帮我推进这项待办：「\(title)」（\(detail)）")
    }
}

// MARK: - Cached Editorial Date & Time Formatting (Zero Per-Frame DateFormatter Overhead)

@MainActor
private enum TodayDateFormatter {
    struct DayLabels: Equatable {
        let pickerLabel: String
        let weekdayLabel: String
        let serifDateTitle: String
        let isToday: Bool
    }

    private static let isoFormatter: DateFormatter = {
        let f = DateFormatter()
        f.calendar = Calendar(identifier: .gregorian)
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()

    private static let cnMonthDayFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "zh_Hans_CN")
        f.dateFormat = "M月d日"
        return f
    }()

    private static let cnWeekdayFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "zh_Hans_CN")
        f.dateFormat = "EEEE"
        return f
    }()

    /// Non-Chinese interface languages use locale-aware formats ("Dec 7", "Monday", "December 7").
    nonisolated private static func localizedFormatter(template: String) -> DateFormatter {
        let f = DateFormatter()
        f.locale = AppLanguage.current.locale
        f.setLocalizedDateFormatFromTemplate(template)
        return f
    }

    private static let localizedMonthDayFormatter = localizedFormatter(template: "MMMd")
    private static let localizedWeekdayFormatter = localizedFormatter(template: "EEEE")
    private static let localizedLongMonthDayFormatter = localizedFormatter(template: "MMMMd")

    private static let timeHMFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "HH:mm"
        return f
    }()

    private static var cachedTodayKey: String = ""
    private static var labelCache: [String: DayLabels] = [:]

    static func todayString() -> String {
        isoFormatter.string(from: Date())
    }

    static func labels(for day: String) -> DayLabels {
        let todayKey = todayString()
        if todayKey != cachedTodayKey {
            cachedTodayKey = todayKey
            labelCache.removeAll(keepingCapacity: true)
        }
        let cacheKey = "\(AppLanguage.current.rawValue)|\(day)"
        if let hit = labelCache[cacheKey] {
            return hit
        }
        let built = computeLabels(for: day)
        labelCache[cacheKey] = built
        return built
    }

    static func updatedClockLabel(for timestamp: Double) -> String {
        timeHMFormatter.string(from: Date(timeIntervalSince1970: timestamp))
    }

    private static func computeLabels(for day: String) -> DayLabels {
        guard let date = isoFormatter.date(from: day) else {
            let todayTitle = String(localized: "今日")
            return DayLabels(
                pickerLabel: day.isEmpty ? todayTitle : day,
                weekdayLabel: "",
                serifDateTitle: day.isEmpty ? todayTitle : day,
                isToday: day.isEmpty
            )
        }
        let cal = Calendar.current
        let isToday = cal.isDateInToday(date)
        let isYesterday = cal.isDateInYesterday(date)
        guard AppLanguage.current == .chinese else {
            let md = localizedMonthDayFormatter.string(from: date)
            let picker: String
            if isToday {
                picker = String(localized: "今天 · \(md)")
            } else if isYesterday {
                picker = String(localized: "昨天 · \(md)")
            } else {
                picker = md
            }
            return DayLabels(
                pickerLabel: picker,
                weekdayLabel: localizedWeekdayFormatter.string(from: date),
                serifDateTitle: localizedLongMonthDayFormatter.string(from: date),
                isToday: isToday
            )
        }
        let md = cnMonthDayFormatter.string(from: date)
        let picker: String
        if isToday {
            picker = "今天 · \(md)"
        } else if isYesterday {
            picker = "昨天 · \(md)"
        } else {
            picker = md
        }
        let weekday = cnWeekdayFormatter.string(from: date)
        let comps = cal.dateComponents([.month, .day], from: date)
        let serifTitle: String
        if let m = comps.month, let d = comps.day {
            serifTitle = "\(chineseNumber(m))月\(chineseNumber(d))日"
        } else {
            serifTitle = md
        }
        return DayLabels(
            pickerLabel: picker,
            weekdayLabel: weekday,
            serifDateTitle: serifTitle,
            isToday: isToday
        )
    }

    private static func chineseNumber(_ n: Int) -> String {
        let digits = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九"]
        guard n > 0 && n <= 31 else { return "\(n)" }
        if n < 10 { return digits[n] }
        if n == 10 { return "十" }
        if n < 20 { return "十\(digits[n - 10])" }
        let tens = n / 10
        let ones = n % 10
        return ones == 0 ? "\(digits[tens])十" : "\(digits[tens])十\(digits[ones])"
    }
}

#if os(iOS)
@MainActor
private enum TodayHaptics {
    private static let light = UIImpactFeedbackGenerator(style: .light)
    static func tap() {
        light.impactOccurred()
    }
}

private struct TodayPagerSnapshot: Equatable {
    var viewportWidth: CGFloat = 0
    var contentWidth: CGFloat = 0
    var nearestIndex: Int = 0
    var isAligned = true

    init() {}

    init(_ geometry: ScrollGeometry) {
        let width = geometry.containerSize.width
        let content = geometry.contentSize.width
        self.viewportWidth = width
        self.contentWidth = content
        guard width > 1, content >= width else {
            self.nearestIndex = 0
            self.isAligned = true
            return
        }
        let offset = geometry.contentOffset.x + geometry.contentInsets.leading
        let maxOffset = max(0, content - width)
        let clampedIndex = max(0, Int((min(max(offset, 0), maxOffset) / width).rounded()))
        let alignedOffset = CGFloat(clampedIndex) * width
        self.nearestIndex = clampedIndex
        self.isAligned = offset >= -1.5 && offset <= maxOffset + 1.5 && abs(offset - alignedOffset) <= 1.5
    }
}

/// Non-Observable horizontal pager state so ScrollPhase / ScrollGeometry transitions never trigger
/// SwiftUI body re-evaluations while the user is actively dragging between days.
@MainActor
private final class TodayPagerController {
    var pagerPhase: ScrollPhase = .idle
    var pagerInteracted = false
    var pendingDaysSync = false
    var snapshot = TodayPagerSnapshot()

    var isPagerSettled: Bool {
        pagerPhase == .idle && !pagerInteracted
    }

    var isMisalignedWhileIdle: Bool {
        pagerPhase == .idle
            && snapshot.viewportWidth > 1
            && snapshot.contentWidth >= snapshot.viewportWidth
            && !snapshot.isAligned
    }

    func nearestDay(in days: [String]) -> String? {
        guard !days.isEmpty, snapshot.viewportWidth > 1 else { return nil }
        let index = min(max(snapshot.nearestIndex, 0), days.count - 1)
        return days[index]
    }
}
#endif

// MARK: - Unified "今日" Editorial Magazine View (Mac & iPhone, 120Hz Optimized)

struct TodayMagazineView: View {
    let store: InterestReadingStore
    let fallbackBriefing: DreamBriefingDocument?
    var canDispatchAction: Bool = true
    var isTabSelected: Bool = true
    var allowsAutoRefresh: () -> Bool = { true }
    var onSelectActionCard: ((DreamBriefingCard) -> Void)? = nil
    var onDispatchTodo: ((TodayTodoItem) -> Void)? = nil
    var onOpenMemoryURL: ((URL) -> Void)? = nil
    var onRefreshRequested: (() async -> Void)? = nil

    @Environment(\.openURL) private var systemOpenURL
    #if os(iOS)
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var pagedDay: String
    @State private var scrollPosition: ScrollPosition
    @State private var pager = TodayPagerController()
    @State private var isPagerStuck = false
    #endif

    init(
        store: InterestReadingStore,
        fallbackBriefing: DreamBriefingDocument?,
        canDispatchAction: Bool = true,
        isTabSelected: Bool = true,
        allowsAutoRefresh: @escaping () -> Bool = { true },
        onSelectActionCard: ((DreamBriefingCard) -> Void)? = nil,
        onDispatchTodo: ((TodayTodoItem) -> Void)? = nil,
        onOpenMemoryURL: ((URL) -> Void)? = nil,
        onRefreshRequested: (() async -> Void)? = nil
    ) {
        self.store = store
        self.fallbackBriefing = fallbackBriefing
        self.canDispatchAction = canDispatchAction
        self.isTabSelected = isTabSelected
        self.allowsAutoRefresh = allowsAutoRefresh
        self.onSelectActionCard = onSelectActionCard
        self.onDispatchTodo = onDispatchTodo
        self.onOpenMemoryURL = onOpenMemoryURL
        self.onRefreshRequested = onRefreshRequested
        #if os(iOS)
        let initialDay = !store.day.isEmpty ? store.day : TodayDateFormatter.todayString()
        _pagedDay = State(initialValue: initialDay)
        _scrollPosition = State(initialValue: ScrollPosition(id: initialDay))
        #endif
    }

    private var activeDay: String {
        #if os(iOS)
        if !pagedDay.isEmpty { return pagedDay }
        #endif
        if !store.day.isEmpty { return store.day }
        return TodayDateFormatter.todayString()
    }

    private var chronologicalDays: [String] {
        if store.availableDays.isEmpty {
            return [activeDay]
        }
        let reversed = Array(store.availableDays.reversed())
        if reversed.contains(activeDay) {
            return reversed
        }
        return reversed + [activeDay]
    }

    var body: some View {
        #if os(macOS)
        VStack(spacing: 0) {
            macEditionTopBar
            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)
                .accessibilityHidden(true)

            ScrollView {
                TodayEditionPageView(
                    day: activeDay,
                    isActivePage: true,
                    store: store,
                    fallbackBriefing: fallbackBriefing,
                    canDispatchAction: canDispatchAction,
                    onDispatchTodo: onDispatchTodo,
                    onRefreshRequested: onRefreshRequested
                )
                .frame(maxWidth: 680, alignment: .leading)
                .padding(.horizontal, 40)
                .padding(.top, 36)
                .padding(.bottom, 64)
                .frame(maxWidth: .infinity, alignment: .center)
            }
            .momoScrollEdgeFade(top: 12, surface: MoMoPalette.pane)
        }
        .background(MoMoPalette.pane)
        .environment(\.openURL, OpenURLAction { url in
            handleURL(url)
        })
        .task {
            await store.refresh(minimumInterval: 20)
        }
        #else
        let days = chronologicalDays
        let latestDay = store.availableDays.first
        let showBackToToday = latestDay != nil && latestDay != activeDay

        // Native ScrollView(.horizontal) + LazyHStack + .scrollTargetBehavior(.paging) —
        // identical to LibraryView, avoiding iOS 26 nested TabView(.page) animation & inset bugs.
        GeometryReader { geometry in
            ScrollView(.horizontal) {
                LazyHStack(alignment: .top, spacing: 0) {
                    ForEach(days, id: \.self) { pageDay in
                        ScrollView(.vertical) {
                            TodayEditionPageView(
                                day: pageDay,
                                isActivePage: pageDay == activeDay,
                                store: store,
                                fallbackBriefing: fallbackBriefing,
                                canDispatchAction: canDispatchAction,
                                onDispatchTodo: onDispatchTodo,
                                onRefreshRequested: onRefreshRequested
                            )
                            .padding(.horizontal, 22)
                            .padding(.top, 22)
                            .padding(.bottom, 52)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .onScrollPhaseChange { _, newPhase in
                            if pageDay == activeDay {
                                store.setVerticalScrolling(newPhase != .idle)
                            }
                        }
                        .refreshable {
                            let needsMemoryFallback = store.currentEdition?.briefingMarkdown?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true
                            let backgroundRefresh = onRefreshRequested.map { action in
                                Task(priority: .utility) { @MainActor in
                                    await action()
                                }
                            }
                            await store.refresh(minimumInterval: 0)
                            if needsMemoryFallback {
                                await backgroundRefresh?.value
                            }
                        }
                        .frame(width: geometry.size.width, height: geometry.size.height, alignment: .top)
                        .id(pageDay)
                        .accessibilityHidden(pageDay != activeDay)
                    }
                }
                .scrollTargetLayout()
            }
            .scrollTargetBehavior(.paging)
            .scrollPosition($scrollPosition, anchor: .leading)
            .scrollIndicators(.hidden)
            .frame(width: geometry.size.width, height: geometry.size.height)
            .onScrollPhaseChange { _, newPhase in
                if newPhase == .tracking || newPhase == .interacting {
                    pager.pagerPhase = newPhase
                    pager.pagerInteracted = true
                } else if newPhase == .idle {
                    commitSettledDay(in: days)
                    pager.pagerPhase = .idle
                } else {
                    pager.pagerPhase = newPhase
                }
                updatePagerStuckState()
            }
            .onScrollGeometryChange(for: TodayPagerSnapshot.self) { geo in
                TodayPagerSnapshot(geo)
            } action: { oldSnap, newSnap in
                pager.snapshot = newSnap
                let layoutChanged = abs(oldSnap.viewportWidth - newSnap.viewportWidth) > 0.5
                    || abs(oldSnap.contentWidth - newSnap.contentWidth) > 0.5
                if (layoutChanged || pager.pendingDaysSync),
                   newSnap.viewportWidth > 0, newSnap.contentWidth >= newSnap.viewportWidth {
                    // Defer scrollTo outside the active onScrollGeometryChange transaction so SwiftUI
                    // never logs "tried to update multiple times per frame" or stalls layout mid-scroll.
                    Task { @MainActor in
                        syncPagerToActiveDayIfNeeded(in: chronologicalDays)
                    }
                }
                updatePagerStuckState()
            }
            .onChange(of: days, initial: true) { _, _ in
                syncPagerToActiveDayIfNeeded(in: days)
            }
            .onChange(of: isTabSelected) { _, selected in
                if selected {
                    if pager.pendingDaysSync || !isPagerAligned(to: activeDay, in: days) {
                        syncPagerToActiveDayIfNeeded(in: days)
                    }
                } else {
                    isPagerStuck = false
                    store.setVerticalScrolling(false)
                }
            }
            .onDisappear {
                store.setVerticalScrolling(false)
            }
            .task(id: isPagerStuck) {
                guard isPagerStuck, isTabSelected else { return }
                do { try await Task.sleep(for: .milliseconds(80)) } catch { return }
                guard isTabSelected, pager.isMisalignedWhileIdle else {
                    isPagerStuck = false
                    return
                }
                snapMisalignedPager(in: chronologicalDays)
            }
        }
        .background(MoMoPalette.paper.ignoresSafeArea())
        .navigationTitle("今日")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            // Only insert the leading item when viewing an earlier edition so iOS 26 Liquid Glass
            // never renders an empty floating glass platter in the top-left corner on Today.
            if showBackToToday, let latestDay {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        TodayHaptics.tap()
                        navigateToDay(latestDay, animated: true)
                    } label: {
                        Text("今日")
                            .font(.system(size: 14, weight: .medium))
                            .foregroundStyle(MoMoPalette.ink)
                    }
                    .accessibilityLabel("回到今日")
                }
            }
            ToolbarItem(placement: .principal) {
                TodayEditionSwitcherBar(
                    store: store,
                    activeDay: activeDay,
                    onStepOlder: { stepDayFromControl(older: true) },
                    onStepNewer: { stepDayFromControl(older: false) },
                    onNavigateToDay: { navigateToDay($0, animated: true) }
                )
            }
            ToolbarItem(placement: .topBarTrailing) {
                TodayRefreshMenuButton(store: store, onRefreshRequested: onRefreshRequested)
            }
        }
        .onChange(of: store.day) { _, storeDay in
            guard !storeDay.isEmpty, storeDay != pagedDay, pager.isPagerSettled else { return }
            pagedDay = storeDay
            syncPagerToActiveDayIfNeeded(in: chronologicalDays)
        }
        .environment(\.openURL, OpenURLAction { url in
            handleURL(url)
        })
        .task {
            guard allowsAutoRefresh() else { return }
            await store.refresh(minimumInterval: 30)
            if !store.day.isEmpty && pagedDay != store.day && pager.isPagerSettled {
                pagedDay = store.day
                syncPagerToActiveDayIfNeeded(in: chronologicalDays)
            }
        }
        #endif
    }

    #if os(iOS)
    private func isPagerAligned(to day: String, in days: [String]) -> Bool {
        guard days.count > 1 else { return true }
        let width = pager.snapshot.viewportWidth
        let expectedContentWidth = CGFloat(days.count) * width
        return width > 1
            && abs(pager.snapshot.contentWidth - expectedContentWidth) <= 1.5
            && pager.snapshot.isAligned
            && pager.nearestDay(in: days) == day
    }

    private func scrollPager(to day: String, in days: [String], animated: Bool = false, snappy: Bool = false) {
        let width = pager.snapshot.viewportWidth
        let contentWidth = pager.snapshot.contentWidth
        let applyScroll: () -> Void
        if width > 1,
           let index = days.firstIndex(of: day),
           contentWidth >= CGFloat(days.count) * width - 1.5 {
            pager.pendingDaysSync = false
            let targetX = CGFloat(index) * width
            if let currentX = scrollPosition.point?.x, abs(currentX - targetX) <= 0.5 {
                applyScroll = { scrollPosition.scrollTo(id: day, anchor: .leading) }
            } else {
                applyScroll = { scrollPosition.scrollTo(x: targetX) }
            }
        } else {
            pager.pendingDaysSync = true
            applyScroll = { scrollPosition.scrollTo(id: day, anchor: .leading) }
        }
        if animated && !reduceMotion {
            withAnimation(snappy ? .snappy(duration: 0.28) : .smooth(duration: 0.25)) {
                applyScroll()
            }
        } else {
            applyScroll()
        }
    }

    private func syncPagerToActiveDayIfNeeded(in days: [String]) {
        guard days.count > 1 else {
            pager.pendingDaysSync = false
            return
        }
        guard isTabSelected, pager.isPagerSettled else {
            pager.pendingDaysSync = true
            return
        }
        guard !isPagerAligned(to: activeDay, in: days) else {
            pager.pendingDaysSync = false
            return
        }
        scrollPager(to: activeDay, in: days)
    }

    private func updatePagerStuckState() {
        let stuck = isTabSelected && pager.isMisalignedWhileIdle
        if isPagerStuck != stuck {
            isPagerStuck = stuck
        }
    }

    private func resolvedSwipedDay(in days: [String]) -> String {
        if let nearest = pager.nearestDay(in: days) {
            return nearest
        }
        if let settled = scrollPosition.viewID(type: String.self), !settled.isEmpty, days.contains(settled) {
            return settled
        }
        return activeDay
    }

    private func commitSettledDay(in days: [String]) {
        let wasUserSwipe = pager.pagerInteracted
        pager.pagerInteracted = false
        if wasUserSwipe {
            let target = resolvedSwipedDay(in: days)
            if target != pagedDay {
                pagedDay = target
                Task { await store.selectDay(target) }
            }
        }
        if pager.pendingDaysSync {
            scrollPager(to: activeDay, in: days)
        }
    }

    private func snapMisalignedPager(in days: [String]) {
        let target: String
        if pager.pagerInteracted || scrollPosition.isPositionedByUser {
            pager.pagerInteracted = false
            target = resolvedSwipedDay(in: days)
            if target != pagedDay {
                pagedDay = target
                Task { await store.selectDay(target) }
            }
        } else {
            target = activeDay
        }
        pager.pendingDaysSync = false
        isPagerStuck = false
        scrollPager(to: target, in: days, animated: true)
    }
    #endif

    private func navigateToDay(_ targetDay: String, animated: Bool = false) {
        guard !targetDay.isEmpty else { return }
        #if os(iOS)
        pager.pagerInteracted = false
        pager.pendingDaysSync = false
        isPagerStuck = false
        pagedDay = targetDay
        scrollPager(to: targetDay, in: chronologicalDays, animated: animated, snappy: true)
        Task { await store.selectDay(targetDay) }
        #else
        Task { await store.selectDay(targetDay) }
        #endif
    }

    private func stepDayFromControl(older: Bool) {
        #if os(iOS)
        let days = chronologicalDays
        guard let idx = days.firstIndex(of: activeDay) else { return }
        // chronologicalDays is oldest -> newest, so older = idx - 1, newer = idx + 1
        let targetIdx = older ? idx - 1 : idx + 1
        guard days.indices.contains(targetIdx) else { return }
        navigateToDay(days[targetIdx], animated: true)
        #else
        Task { await store.stepDay(older: older) }
        #endif
    }

    // MARK: - Top Edition Switcher & Controls (Pill-Free Editorial Chrome)

    #if os(macOS)
    private var macEditionTopBar: some View {
        ZStack {
            DesktopWindowDragRegion()

            HStack {
                if !store.isViewingLatestDay, let latest = store.availableDays.first {
                    Button {
                        Task { await store.selectDay(latest) }
                    } label: {
                        Text("← 回到今日")
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(MoMoPalette.muted)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
                Spacer(minLength: 12)
                if store.isLoadingEdition || store.isRegeneratingBriefing {
                    HStack(spacing: 6) {
                        ProgressView()
                            .controlSize(.mini)
                        Text(store.isRegeneratingBriefing ? String(localized: "正在更新…") : String(localized: "读取中…"))
                            .font(.system(size: 11.5))
                            .foregroundStyle(MoMoPalette.muted)
                    }
                }
                TodayRefreshMenuButton(store: store, onRefreshRequested: onRefreshRequested)
            }
            .padding(.horizontal, 20)

            TodayEditionSwitcherBar(
                store: store,
                activeDay: activeDay,
                onStepOlder: { stepDayFromControl(older: true) },
                onStepNewer: { stepDayFromControl(older: false) },
                onNavigateToDay: { navigateToDay($0, animated: true) }
            )
        }
        .frame(height: 44)
    }
    #endif

    private func handleURL(_ url: URL) -> OpenURLAction.Result {
        if DreamMemoryLinkResolver.isMemoryURL(url), let onOpenMemoryURL {
            onOpenMemoryURL(url)
            return .handled
        }
        #if os(macOS)
        NSWorkspace.shared.open(url)
        #else
        systemOpenURL(url)
        #endif
        return .handled
    }
}

/// Leaf toolbar switcher isolating `editionSummaryByDay` and `isLoadingEdition` from `TodayMagazineView`'s
/// 28-day horizontal pager and preventing O(N²) dictionary rebuilds inside the navigation bar menu.
private struct TodayEditionSwitcherBar: View {
    let store: InterestReadingStore
    let activeDay: String
    let onStepOlder: () -> Void
    let onStepNewer: () -> Void
    let onNavigateToDay: (String) -> Void

    private var chronologicalDays: [String] {
        if store.availableDays.isEmpty { return [activeDay] }
        let reversed = Array(store.availableDays.reversed())
        return reversed.contains(activeDay) ? reversed : (reversed + [activeDay])
    }

    private var canStepOlderDay: Bool {
        let days = chronologicalDays
        guard let idx = days.firstIndex(of: activeDay) else { return store.canStepOlder }
        return idx > 0
    }

    private var canStepNewerDay: Bool {
        let days = chronologicalDays
        guard let idx = days.firstIndex(of: activeDay) else { return store.canStepNewer }
        return idx + 1 < days.count
    }

    var body: some View {
        let summaries = store.editionSummaryByDay
        HStack(spacing: 2) {
            Button {
                #if os(iOS)
                TodayHaptics.tap()
                #endif
                onStepOlder()
            } label: {
                Image(systemName: "chevron.left")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(canStepOlderDay ? MoMoPalette.ink : MoMoPalette.muted.opacity(0.28))
                    #if os(iOS)
                    .frame(width: 30, height: 30)
                    #else
                    .frame(width: 24, height: 24)
                    #endif
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(!canStepOlderDay || store.isLoadingEdition)
            .help("查看前一期")
            .accessibilityLabel("前一期")

            Menu {
                if store.availableDays.isEmpty {
                    Text(TodayDateFormatter.labels(for: activeDay).pickerLabel)
                } else {
                    ForEach(store.availableDays, id: \.self) { day in
                        let info = summaries[day]
                        let badge: String = {
                            guard let info, info.readingCount > 0 else { return "" }
                            return " · " + String(localized: "\(info.readingCount) 篇阅读")
                        }()
                        let label = TodayDateFormatter.labels(for: day).pickerLabel
                        Button {
                            onNavigateToDay(day)
                        } label: {
                            if day == activeDay {
                                Label("\(label)\(badge)", systemImage: "checkmark")
                            } else {
                                Text("\(label)\(badge)")
                            }
                        }
                    }
                }
            } label: {
                Text(TodayDateFormatter.labels(for: activeDay).pickerLabel)
                    #if os(iOS)
                    .font(.system(size: 14, weight: .medium))
                    .padding(.horizontal, 8)
                    .frame(height: 30)
                    #else
                    .font(.system(size: 12.5, weight: .medium))
                    .padding(.horizontal, 8)
                    .frame(height: 24)
                    #endif
                    .foregroundStyle(MoMoPalette.ink)
                    .lineLimit(1)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("today.editionPicker")

            Button {
                #if os(iOS)
                TodayHaptics.tap()
                #endif
                onStepNewer()
            } label: {
                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(canStepNewerDay ? MoMoPalette.ink : MoMoPalette.muted.opacity(0.28))
                    #if os(iOS)
                    .frame(width: 30, height: 30)
                    #else
                    .frame(width: 24, height: 24)
                    #endif
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(!canStepNewerDay || store.isLoadingEdition)
            .help("查看后一期")
            .accessibilityLabel("后一期")
        }
    }
}

/// Leaf trailing refresh menu isolating `isRefreshing` / `isRegeneratingBriefing` / `isTodosGenerating` /
/// `isGenerating` from `TodayMagazineView` so refresh toggles never trigger `ToolbarBridge` bar rebuilds.
private struct TodayRefreshMenuButton: View {
    let store: InterestReadingStore
    let onRefreshRequested: (() async -> Void)?

    var body: some View {
        let isBusy = store.isRefreshing || store.isRegeneratingBriefing
        Menu {
            Button {
                Task {
                    await store.regenerateTodayBriefing()
                    await onRefreshRequested?()
                }
            } label: {
                Label("按最新进展更新今日刊", systemImage: "sun.horizon")
            }
            .disabled(!store.isConfigured || store.isRegeneratingBriefing)

            Button {
                Task { await store.refreshTodos() }
            } label: {
                Label("重新梳理工作与生活待办", systemImage: "checklist")
            }
            .disabled(!store.isConfigured || store.isTodosGenerating)

            Button {
                Task { await store.triggerServerRefresh() }
            } label: {
                Label("换一批「与你关心有关」", systemImage: "sparkles")
            }
            .disabled(!store.isConfigured || store.isGenerating)

            Divider()

            Button {
                Task {
                    if let onRefreshRequested {
                        Task(priority: .utility) { @MainActor in
                            await onRefreshRequested()
                        }
                    }
                    await store.refresh(minimumInterval: 0)
                }
            } label: {
                Label("同步最新状态", systemImage: "arrow.clockwise")
            }
        } label: {
            #if os(macOS)
            HStack(spacing: 5) {
                if store.isRefreshing && !store.isRegeneratingBriefing {
                    ProgressView()
                        .controlSize(.mini)
                        .scaleEffect(0.75)
                }
                Text("刷新")
                    .font(.system(size: 12, weight: .regular))
                    .foregroundStyle(MoMoPalette.muted)
            }
            .padding(.horizontal, 6)
            .frame(height: 26)
            .contentShape(Rectangle())
            #else
            Image(systemName: "arrow.clockwise")
                .font(.system(size: 15, weight: .medium))
                .foregroundStyle(MoMoPalette.ink)
                .opacity(isBusy ? 0 : 1)
                .overlay {
                    if isBusy {
                        ProgressView()
                            .controlSize(.small)
                            .scaleEffect(0.8)
                    }
                }
                .frame(width: 30, height: 30)
                .contentShape(Rectangle())
            #endif
        }
        #if os(macOS)
        .menuStyle(.borderlessButton)
        #endif
        .fixedSize()
        .accessibilityLabel("刷新今日刊")
        .accessibilityIdentifier("today.refreshMenu")
    }
}

// MARK: - Single Day Editorial Page

private struct TodayEditionPageView: View {
    let day: String
    let isActivePage: Bool
    let store: InterestReadingStore
    let fallbackBriefing: DreamBriefingDocument?
    let canDispatchAction: Bool
    let onDispatchTodo: ((TodayTodoItem) -> Void)?
    let onRefreshRequested: (() async -> Void)?

    private var edition: TodayEdition? {
        store.cachedEdition(for: day)
    }

    private var dayLabels: TodayDateFormatter.DayLabels {
        TodayDateFormatter.labels(for: day)
    }

    private var isTodayEdition: Bool {
        let isLatest = store.availableDays.first == nil || store.availableDays.first == day
        return isLatest && (dayLabels.isToday || store.availableDays.first == day)
    }

    private var activeRawMarkdown: String? {
        if let md = edition?.briefingMarkdown,
           !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return md
        }
        if isTodayEdition, let fallback = fallbackBriefing,
           !fallback.rawMarkdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return fallback.rawMarkdown
        }
        return nil
    }

    private var pageTodos: [TodayTodoItem] {
        if let edition { return edition.todos }
        return isActivePage && store.day == day ? store.todos : []
    }

    private var pageReadingItems: [InterestReadingItem] {
        if let edition { return edition.reading.items }
        return isActivePage && store.day == day ? store.items : []
    }

    private var showTodosSection: Bool {
        isTodayEdition || !pageTodos.isEmpty || (isActivePage && store.isTodosGenerating)
    }

    private func resolvedTodaySections() -> DreamBriefingDocument.TodaySections? {
        guard let raw = activeRawMarkdown else { return nil }
        return DreamBriefingDocument.extractTodaySections(
            from: raw,
            stripTodoSection: showTodosSection
        )
    }

    private func hasNarrativeContent(in sections: DreamBriefingDocument.TodaySections?) -> Bool {
        guard let sections else { return false }
        return sections.rhythmSummary != nil
            || !sections.pulseItems.isEmpty
            || sections.extraNarrativeMarkdown != nil
            || sections.narrativeMarkdown != nil
    }

    private var updatedLabel: String {
        if isTodayEdition {
            if isActivePage && (store.isRegeneratingBriefing || store.isTodosGenerating) {
                return String(localized: "更新中")
            }
            if let ts = edition?.updatedAt ?? edition?.briefingGeneratedAt, ts > 0 {
                return String(localized: "更新于 \(TodayDateFormatter.updatedClockLabel(for: ts))")
            }
            return ""
        }
        return String(localized: "往期")
    }

    var body: some View {
        let sections = resolvedTodaySections()
        let todos = pageTodos
        let readingItems = pageReadingItems
        let hasContent = hasNarrativeContent(in: sections)
            || !todos.isEmpty
            || !readingItems.isEmpty
            || (isActivePage && (store.isTodosGenerating || store.isGenerating))
        VStack(alignment: .leading, spacing: 0) {
            // 1. Editorial Serif Date Masthead
            TodayMastheadView(
                weekdayLabel: dayLabels.weekdayLabel,
                updatedLabel: updatedLabel,
                serifDateTitle: dayLabels.serifDateTitle
            )
            .equatable()
            .padding(.bottom, sectionLeadGap)

            if isActivePage, let error = store.error, !error.isEmpty {
                Text(error)
                    .font(.system(size: 12.5))
                    .foregroundStyle(MoMoPalette.failure)
                    .padding(.bottom, 16)
            }

            if !hasContent {
                if !isActivePage || store.isLoadingEdition {
                    HStack(spacing: 10) {
                        ProgressView()
                            .controlSize(.small)
                        Text("正在读取这一期…")
                            .font(.system(size: 14))
                            .foregroundStyle(MoMoPalette.muted)
                    }
                    .padding(.vertical, 24)
                } else {
                    emptyEditionView
                }
            } else {
                // 2. Open-Paper Rhythm Standfirst ("状态与节律" — No blockquote bar, no tinted box)
                if let rhythm = sections?.rhythmSummary {
                    TodayRhythmLeadView(text: rhythm)
                        .equatable()
                        .padding(.bottom, rhythmBottomGap)
                }

                // 3. Today's Pulse ("今日脉络" — 96pt Swiss rail on Mac, inline bold lead on iPhone)
                if let sections,
                   (!sections.pulseItems.isEmpty || sections.extraNarrativeMarkdown != nil || (sections.pulseItems.isEmpty && sections.narrativeMarkdown != nil)) {
                    TodayPulseSectionView(
                        pulseItems: sections.pulseItems,
                        fallbackMarkdown: sections.pulseItems.isEmpty ? sections.narrativeMarkdown : sections.extraNarrativeMarkdown
                    )
                    .equatable()
                    .padding(.bottom, sectionGap)
                }

                // 4. Work & Life Todo Section (Pure Direct 1-Tap — Zero "确认", Zero Secondary Menus, Zero Sources)
                if showTodosSection {
                    TodayTodoBoardSection(
                        todos: todos,
                        store: store,
                        isEditable: isActivePage && isTodayEdition,
                        isGenerating: isActivePage && store.isTodosGenerating,
                        canDispatch: isActivePage && canDispatchAction && onDispatchTodo != nil,
                        onDispatch: { item in
                            store.delegateTodo(item)
                            onDispatchTodo?(item)
                        }
                    )
                    .equatable()
                    .padding(.bottom, sectionGap)
                }

                // 5. "与你关心有关" Flat Editorial Reading Spread
                let showReadingSection = !readingItems.isEmpty || (isActivePage && (store.isGenerating || isTodayEdition))
                if showReadingSection {
                    InterestReadingSectionView(
                        store: store,
                        items: readingItems,
                        showsRefresh: isActivePage && isTodayEdition,
                        showsRefreshWhenEmpty: isActivePage && isTodayEdition
                    )
                    .equatable()
                }
            }
        }
    }

    private var sectionLeadGap: CGFloat {
        #if os(iOS)
        return 26
        #else
        return 30
        #endif
    }

    private var rhythmBottomGap: CGFloat {
        #if os(iOS)
        return 36
        #else
        return 42
        #endif
    }

    private var sectionGap: CGFloat {
        #if os(iOS)
        return 42
        #else
        return 48
        #endif
    }

    private var emptyEditionView: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("今天这期还没出炉")
                #if os(iOS)
                .font(.system(size: 16.5, weight: .medium))
                #else
                .font(.system(size: 15, weight: .medium))
                #endif
                .foregroundStyle(MoMoPalette.ink)

            Text("MoMo 会随着今天的录音、日程与进展动态更新今日脉络、工作与生活待办，并为你挑选延伸阅读。")
                #if os(iOS)
                .font(.system(size: 14.5))
                .lineSpacing(5)
                #else
                .font(.system(size: 13.5))
                .lineSpacing(4.5)
                #endif
                .foregroundStyle(MoMoPalette.muted)
                .fixedSize(horizontal: false, vertical: true)

            if store.isConfigured {
                Button {
                    Task {
                        await store.regenerateTodayBriefing()
                        await onRefreshRequested?()
                    }
                } label: {
                    HStack(spacing: 6) {
                        if store.isRegeneratingBriefing {
                            ProgressView().controlSize(.small)
                        }
                        Text(store.isRegeneratingBriefing ? String(localized: "正在生成今日刊…") : String(localized: "立即生成今日刊"))
                            #if os(iOS)
                            .font(.system(size: 14, weight: .medium))
                            #else
                            .font(.system(size: 13, weight: .medium))
                            #endif
                    }
                    .foregroundStyle(MoMoPalette.canvas)
                    .padding(.horizontal, 16)
                    .padding(.vertical, 9)
                    .background(MoMoPalette.ink, in: Capsule())
                }
                .buttonStyle(.plain)
                .disabled(store.isRegeneratingBriefing)
                .padding(.top, 4)
            }
        }
        .padding(.vertical, 12)
    }
}

// MARK: - Equatable Editorial Subviews (Fine-Grained SwiftUI Invalidation)

private struct TodayMastheadView: View, Equatable {
    let weekdayLabel: String
    let updatedLabel: String
    let serifDateTitle: String

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .firstTextBaseline) {
                Text(weekdayLabel)
                    #if os(iOS)
                    .font(.system(size: 13, weight: .regular))
                    #else
                    .font(.system(size: 12.5, weight: .regular))
                    #endif
                    .foregroundStyle(MoMoPalette.muted)

                Spacer(minLength: 12)

                if !updatedLabel.isEmpty {
                    Text(updatedLabel)
                        #if os(iOS)
                        .font(.system(size: 12.5, weight: .regular))
                        #else
                        .font(.system(size: 12, weight: .regular))
                        #endif
                        .monospacedDigit()
                        .foregroundStyle(MoMoPalette.muted.opacity(0.72))
                }
            }
            .padding(.bottom, 10)

            Text(serifDateTitle)
                #if os(iOS)
                .font(.system(size: 32, weight: .regular, design: .serif))
                .tracking(0.9)
                #else
                .font(.system(size: 36, weight: .regular, design: .serif))
                .tracking(1.1)
                #endif
                .foregroundStyle(MoMoPalette.ink)

            Rectangle()
                .fill(MoMoPalette.borderStrong)
                .frame(height: 0.5)
                .padding(.top, 16)
                .accessibilityHidden(true)
        }
    }
}

private struct TodayRhythmLeadView: View, Equatable {
    let text: String

    var body: some View {
        Text(text)
            #if os(iOS)
            .font(.system(size: 15.5, weight: .regular))
            .lineSpacing(6.5)
            #else
            .font(.system(size: 15, weight: .regular))
            .lineSpacing(6)
            #endif
            .foregroundStyle(MoMoPalette.ink.opacity(0.84))
            .fixedSize(horizontal: false, vertical: true)
            .accessibilityIdentifier("today.rhythmCard")
    }
}

private struct TodayPulseSectionView: View, Equatable {
    let pulseItems: [DreamBriefingDocument.TodayPulseItem]
    let fallbackMarkdown: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // Plain Chinese Section Header (Zero AI "01 / 02" numbers)
            Text("今日脉络")
                #if os(iOS)
                .font(.system(size: 14, weight: .medium))
                #else
                .font(.system(size: 13.5, weight: .medium))
                #endif
                .foregroundStyle(MoMoPalette.muted)
                .padding(.bottom, 10)

            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)
                .padding(.bottom, 20)
                .accessibilityHidden(true)

            if !pulseItems.isEmpty {
                #if os(macOS)
                VStack(alignment: .leading, spacing: 18) {
                    ForEach(pulseItems) { item in
                        if let lead = item.lead {
                            HStack(alignment: .firstTextBaseline, spacing: 20) {
                                Text(lead)
                                    .font(.system(size: 13.5, weight: .semibold))
                                    .foregroundStyle(MoMoPalette.ink)
                                    .frame(width: 96, alignment: .leading)
                                    .fixedSize(horizontal: false, vertical: true)

                                Text(item.body)
                                    .font(.system(size: 14.5, weight: .regular))
                                    .lineSpacing(5.5)
                                    .foregroundStyle(MoMoPalette.ink.opacity(0.84))
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        } else {
                            Text(item.body)
                                .font(.system(size: 14.5, weight: .regular))
                                .lineSpacing(5.5)
                                .foregroundStyle(MoMoPalette.ink.opacity(0.84))
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
                .accessibilityIdentifier("today.briefingMarkdown")
                #else
                VStack(alignment: .leading, spacing: 18) {
                    ForEach(pulseItems) { item in
                        mobilePulseText(item)
                            .lineSpacing(6.5)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .accessibilityIdentifier("today.briefingMarkdown")
                #endif
            }

            if let md = fallbackMarkdown, !md.isEmpty {
                MarkdownReadingView(
                    markdown: md,
                    accessibilityID: pulseItems.isEmpty ? "today.briefingMarkdown" : "today.briefingExtraMarkdown",
                    handwriting: false
                )
                .equatable()
                .padding(.top, pulseItems.isEmpty ? 0 : 18)
            }
        }
    }

    #if os(iOS)
    private func mobilePulseText(_ item: DreamBriefingDocument.TodayPulseItem) -> Text {
        if let lead = item.lead {
            return Text(lead)
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(MoMoPalette.ink)
                + Text(" · ")
                .font(.system(size: 15, weight: .regular))
                .foregroundStyle(MoMoPalette.muted.opacity(0.55))
                + Text(item.body)
                .font(.system(size: 15, weight: .regular))
                .foregroundStyle(MoMoPalette.ink.opacity(0.86))
        }
        return Text(item.body)
            .font(.system(size: 15, weight: .regular))
            .foregroundStyle(MoMoPalette.ink.opacity(0.86))
    }
    #endif
}

// MARK: - Work & Life Todo Board (Pure Direct 1-Tap — Zero "确认", Zero Secondary Menus, Zero Sources)

private struct TodayDeferredSyncBadge: View {
    let store: InterestReadingStore

    var body: some View {
        if store.hasDeferredTodoSync {
            Text("待同步")
                .font(.system(size: 11.5, weight: .regular))
                .foregroundStyle(MoMoPalette.muted.opacity(0.65))
                .accessibilityIdentifier("today.todos.pendingSync")
        }
    }
}

private struct TodayTodoBoardSection: View, Equatable {
    let todos: [TodayTodoItem]
    let store: InterestReadingStore
    let isEditable: Bool
    let isGenerating: Bool
    let canDispatch: Bool
    let onDispatch: (TodayTodoItem) -> Void

    @State private var showAgingBacklog = false

    nonisolated static func == (lhs: TodayTodoBoardSection, rhs: TodayTodoBoardSection) -> Bool {
        lhs.todos == rhs.todos
            && lhs.isEditable == rhs.isEditable
            && lhs.isGenerating == rhs.isGenerating
            && lhs.canDispatch == rhs.canDispatch
    }

    private var activeTodos: [TodayTodoItem] { todos.filter { !$0.isAgingBacklog } }
    private var workTodos: [TodayTodoItem] { activeTodos.filter { $0.category == .work } }
    private var lifeTodos: [TodayTodoItem] { activeTodos.filter { $0.category == .life } }
    private var agingTodos: [TodayTodoItem] { todos.filter(\.isAgingBacklog) }
    private var completedCount: Int { activeTodos.filter(\.completed).count }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .center, spacing: 10) {
                Text("今日待办")
                    #if os(iOS)
                    .font(.system(size: 14, weight: .medium))
                    #else
                    .font(.system(size: 13.5, weight: .medium))
                    #endif
                    .foregroundStyle(MoMoPalette.muted)

                if !activeTodos.isEmpty {
                    Text("\(completedCount) / \(activeTodos.count)")
                        .font(.system(size: 12, weight: .regular))
                        .monospacedDigit()
                        .foregroundStyle(MoMoPalette.muted.opacity(0.65))
                }

                TodayDeferredSyncBadge(store: store)

                Spacer(minLength: 8)

                if isEditable && store.isConfigured {
                    Button {
                        Task { await store.refreshTodos() }
                    } label: {
                        HStack(spacing: 5) {
                            if isGenerating {
                                ProgressView()
                                    .controlSize(.mini)
                                    .scaleEffect(0.75)
                                    .frame(width: 12, height: 12)
                            }
                            Text(isGenerating ? String(localized: "梳理中…") : (todos.isEmpty ? String(localized: "梳理") : String(localized: "重新梳理")))
                                .font(.system(size: 12, weight: .regular))
                                .foregroundStyle(MoMoPalette.muted)
                        }
                        .frame(height: 18)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .disabled(isGenerating)
                    .accessibilityIdentifier("today.todos.refresh")
                }
            }
            .frame(minHeight: 18)
            .padding(.bottom, 10)

            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)
                .padding(.bottom, 16)
                .accessibilityHidden(true)

            if isGenerating && todos.isEmpty {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("正在从今日脉络中梳理待办…")
                        #if os(iOS)
                        .font(.system(size: 14))
                        #else
                        .font(.system(size: 13))
                        #endif
                        .foregroundStyle(MoMoPalette.muted)
                }
                .padding(.vertical, 8)
            } else {
                #if os(macOS)
                VStack(alignment: .leading, spacing: 0) {
                    TodayMacTodoBandView(
                        title: String(localized: "工作"),
                        category: .work,
                        items: workTodos,
                        isEditable: isEditable,
                        canDispatch: canDispatch,
                        store: store,
                        onDispatch: onDispatch
                    )

                    Rectangle()
                        .fill(MoMoPalette.borderStrong)
                        .frame(height: 0.5)
                        .padding(.vertical, 20)
                        .accessibilityHidden(true)

                    TodayMacTodoBandView(
                        title: String(localized: "生活"),
                        category: .life,
                        items: lifeTodos,
                        isEditable: isEditable,
                        canDispatch: canDispatch,
                        store: store,
                        onDispatch: onDispatch
                    )

                    if !agingTodos.isEmpty {
                        TodayMacAgingBacklogView(
                            items: agingTodos,
                            isExpanded: $showAgingBacklog,
                            isEditable: isEditable,
                            canDispatch: canDispatch,
                            store: store,
                            onDispatch: onDispatch
                        )
                    }
                }
                #else
                VStack(alignment: .leading, spacing: 28) {
                    TodayMobileTodoBandView(
                        title: String(localized: "工作"),
                        category: .work,
                        items: workTodos,
                        isEditable: isEditable,
                        canDispatch: canDispatch,
                        store: store,
                        onDispatch: onDispatch
                    )

                    TodayMobileTodoBandView(
                        title: String(localized: "生活"),
                        category: .life,
                        items: lifeTodos,
                        isEditable: isEditable,
                        canDispatch: canDispatch,
                        store: store,
                        onDispatch: onDispatch
                    )

                    if !agingTodos.isEmpty {
                        TodayMobileAgingBacklogView(
                            items: agingTodos,
                            isExpanded: $showAgingBacklog,
                            isEditable: isEditable,
                            canDispatch: canDispatch,
                            store: store,
                            onDispatch: onDispatch
                        )
                    }
                }
                .padding(.top, 4)
                #endif
            }
        }
        .accessibilityIdentifier("today.todos.section")
    }
}

private enum TodayTodoEmptyText {
    static func text(for category: TodayTodoCategory, isEditable: Bool) -> String {
        switch (category, isEditable) {
        case (.work, true): String(localized: "暂无工作待办")
        case (.work, false): String(localized: "无工作待办")
        case (.life, true): String(localized: "暂无生活待办")
        case (.life, false): String(localized: "无生活待办")
        }
    }
}

// MARK: - Mac 96pt Rail Todo Band & Zero-Width-Stealing Hover Row

#if os(macOS)
private struct TodayMacTodoBandView: View {
    let title: String
    let category: TodayTodoCategory
    let items: [TodayTodoItem]
    let isEditable: Bool
    let canDispatch: Bool
    let store: InterestReadingStore
    let onDispatch: (TodayTodoItem) -> Void

    private var openCount: Int {
        items.reduce(into: 0) { if !$1.completed { $0 += 1 } }
    }

    private var categoryIcon: String {
        switch category {
        case .work: return "briefcase"
        case .life: return "leaf"
        }
    }

    var body: some View {
        HStack(alignment: .top, spacing: 20) {
            // 96pt Left Rail (aligned on the exact same vertical axis as 今日脉络)
            HStack(alignment: .center, spacing: 6) {
                Image(systemName: categoryIcon)
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundStyle(MoMoPalette.muted)
                    .frame(width: 14, alignment: .center)
                    .accessibilityHidden(true)

                Text(title)
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)

                Text("\(openCount)")
                    .font(.system(size: 12, weight: .regular))
                    .monospacedDigit()
                    .foregroundStyle(MoMoPalette.muted.opacity(0.65))
            }
            .frame(width: 96, alignment: .leading)
            .padding(.top, 12)

            // 564pt Fluid Single-Flow Todo Stream
            VStack(alignment: .leading, spacing: 0) {
                if items.isEmpty {
                    Text(TodayTodoEmptyText.text(for: category, isEditable: isEditable))
                        .font(.system(size: 13))
                        .foregroundStyle(MoMoPalette.muted.opacity(0.6))
                        .padding(.vertical, 12)
                } else {
                    ForEach(Array(items.enumerated()), id: \.element.id) { idx, item in
                        TodayMacTodoRowView(
                            item: item,
                            isEditable: isEditable,
                            canDispatch: canDispatch && !item.completed,
                            canRenew: false,
                            showsCategoryTag: false,
                            onToggle: { store.toggleTodo(item) },
                            onRenew: nil,
                            onDispatch: { onDispatch(item) },
                            onDismiss: { store.dismissTodo(item) }
                        )
                        .equatable()

                        if idx + 1 < items.count {
                            Rectangle()
                                .fill(MoMoPalette.borderSubtle)
                                .frame(height: 0.5)
                                .accessibilityHidden(true)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

private struct TodayMacAgingBacklogView: View {
    let items: [TodayTodoItem]
    @Binding var isExpanded: Bool
    let isEditable: Bool
    let canDispatch: Bool
    let store: InterestReadingStore
    let onDispatch: (TodayTodoItem) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)
                .padding(.top, 20)
                .padding(.bottom, 12)
                .accessibilityHidden(true)

            HStack(alignment: .top, spacing: 20) {
                Button {
                    withAnimation(.easeInOut(duration: 0.16)) {
                        isExpanded.toggle()
                    }
                } label: {
                    HStack(alignment: .center, spacing: 5) {
                        Image(systemName: isExpanded ? "chevron.down" : "chevron.right")
                            .font(.system(size: 9, weight: .semibold))
                            .foregroundStyle(MoMoPalette.muted.opacity(0.7))
                            .frame(width: 12, alignment: .center)

                        Text("之前未完成")
                            .font(.system(size: 12.5, weight: .regular))
                            .foregroundStyle(MoMoPalette.muted)

                        Text("\(items.count)")
                            .font(.system(size: 11.5, weight: .regular))
                            .monospacedDigit()
                            .foregroundStyle(MoMoPalette.muted.opacity(0.65))
                    }
                    .padding(.vertical, 4)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("today.todos.agingToggle")

                Spacer(minLength: 8)
            }

            if isExpanded {
                HStack(alignment: .top, spacing: 20) {
                    Color.clear
                        .frame(width: 96, height: 1)
                        .accessibilityHidden(true)

                    VStack(alignment: .leading, spacing: 0) {
                        ForEach(Array(items.enumerated()), id: \.element.id) { idx, item in
                            TodayMacTodoRowView(
                                item: item,
                                isEditable: isEditable,
                                canDispatch: canDispatch && !item.completed,
                                canRenew: isEditable && !item.completed,
                                showsCategoryTag: true,
                                onToggle: { store.toggleTodo(item) },
                                onRenew: { store.renewTodo(item) },
                                onDispatch: { onDispatch(item) },
                                onDismiss: { store.dismissTodo(item) }
                            )
                            .equatable()

                            if idx + 1 < items.count {
                                Rectangle()
                                    .fill(MoMoPalette.borderSubtle)
                                    .frame(height: 0.5)
                                    .accessibilityHidden(true)
                            }
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(.top, 6)
            }
        }
    }
}

private struct TodayMacTodoRowView: View, Equatable {
    let item: TodayTodoItem
    let isEditable: Bool
    let canDispatch: Bool
    let canRenew: Bool
    let showsCategoryTag: Bool
    let onToggle: () -> Void
    let onRenew: (() -> Void)?
    let onDispatch: () -> Void
    let onDismiss: () -> Void

    @Environment(\.colorScheme) private var colorScheme
    @State private var isHovered = false
    @State private var renewHovered = false
    @State private var delegateHovered = false
    @State private var dismissHovered = false
    @State private var hintHovered = false

    nonisolated static func == (lhs: TodayMacTodoRowView, rhs: TodayMacTodoRowView) -> Bool {
        lhs.item == rhs.item
            && lhs.isEditable == rhs.isEditable
            && lhs.canDispatch == rhs.canDispatch
            && lhs.canRenew == rhs.canRenew
            && lhs.showsCategoryTag == rhs.showsCategoryTag
    }

    private var opaqueHoverSurface: Color {
        colorScheme == .dark
            ? Color(.sRGB, red: 0.125, green: 0.125, blue: 0.133, opacity: 1)
            : Color(.sRGB, red: 0.965, green: 0.965, blue: 0.965, opacity: 1)
    }

    private var hasHoverActions: Bool {
        canRenew || canDispatch || isEditable
    }

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Button(action: onToggle) {
                ZStack {
                    RoundedRectangle(cornerRadius: 4, style: .continuous)
                        .fill(item.completed ? MoMoPalette.ink : Color.clear)
                        .frame(width: 16, height: 16)
                        .overlay {
                            RoundedRectangle(cornerRadius: 4, style: .continuous)
                                .strokeBorder(
                                    item.completed ? MoMoPalette.ink : MoMoPalette.borderStrong,
                                    lineWidth: 1.2
                                )
                        }

                    if item.completed {
                        Image(systemName: "checkmark")
                            .font(.system(size: 9, weight: .bold))
                            .foregroundStyle(MoMoPalette.pane)
                    }
                }
                .frame(width: 20, height: 20, alignment: .topLeading)
                .padding(.top, 2)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(item.completed ? String(localized: "取消完成：\(item.title)") : String(localized: "标记完成：\(item.title)"))
            .accessibilityIdentifier("today.todos.toggle.\(item.id)")

            VStack(alignment: .leading, spacing: 3) {
                HStack(alignment: .firstTextBaseline, spacing: 12) {
                    Text(item.title)
                        .font(.system(size: 14, weight: item.completed ? .regular : .medium))
                        .lineSpacing(2.5)
                        .foregroundStyle(showsCategoryTag ? MoMoPalette.ink.opacity(0.84) : MoMoPalette.ink)
                        .strikethrough(item.completed, color: MoMoPalette.muted)
                        .fixedSize(horizontal: false, vertical: true)

                    Spacer(minLength: 8)

                    HStack(alignment: .center, spacing: 6) {
                        if showsCategoryTag {
                            Text(item.category == .work ? String(localized: "工作") : String(localized: "生活"))
                                .font(.system(size: 11, weight: .regular))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.65))
                                .lineLimit(1)
                        }

                        if !item.completed, let carried = item.carriedLabel {
                            Text(carried)
                                .font(.system(size: 11, weight: .regular))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.82))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1.5)
                                .background(MoMoPalette.muted.opacity(0.08), in: Capsule())
                                .lineLimit(1)
                        }

                        if !item.due.isEmpty {
                            Text(item.due)
                                .font(.system(size: 11.5, weight: .regular))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.65))
                                .lineLimit(1)
                        }
                    }
                    .opacity(isHovered && hasHoverActions ? 0 : 1)
                }

                if !item.completed && !item.detail.isEmpty {
                    Text(item.detail)
                        .font(.system(size: 12.5, weight: .regular))
                        .lineSpacing(3)
                        .foregroundStyle(MoMoPalette.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }

                if !item.completed && !item.completionHint.isEmpty {
                    if isEditable {
                        Button(action: onToggle) {
                            HStack(spacing: 4) {
                                Image(systemName: "checkmark.circle")
                                    .font(.system(size: 10.5, weight: .regular))
                                Text("\(item.completionHint) · 标为完成")
                                    .font(.system(size: 11.5, weight: .regular))
                                    .underline(hintHovered)
                            }
                            .foregroundStyle(hintHovered ? MoMoPalette.ink : MoMoPalette.muted.opacity(0.85))
                            .padding(.top, 2)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .onHover { hintHovered = $0 }
                        .accessibilityIdentifier("today.todos.hint.\(item.id)")
                    } else {
                        HStack(spacing: 4) {
                            Image(systemName: "checkmark.circle")
                                .font(.system(size: 10.5, weight: .regular))
                            Text(item.completionHint)
                                .font(.system(size: 11.5, weight: .regular))
                        }
                        .foregroundStyle(MoMoPalette.muted.opacity(0.75))
                        .padding(.top, 2)
                    }
                }
            }
            .opacity(item.completed ? 0.42 : 1.0)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.vertical, 12)
        .background {
            if isHovered {
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .fill(opaqueHoverSurface)
                    .padding(.horizontal, -10)
            }
        }
        .overlay(alignment: .topTrailing) {
            // Hover overlay sits on top without stealing a single point of layout width.
            if isHovered && hasHoverActions {
                HStack(spacing: 14) {
                    if canRenew, let onRenew {
                        Button(action: onRenew) {
                            Text("拉回今日")
                                .font(.system(size: 12, weight: .medium))
                                .underline(renewHovered)
                                .foregroundStyle(MoMoPalette.ink)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .onHover { renewHovered = $0 }
                        .help("重新放回今日待办焦点区")
                        .accessibilityIdentifier("today.todos.renew.\(item.id)")
                    }

                    if canDispatch {
                        Button(action: onDispatch) {
                            Text("交给 MoMo ↗")
                                .font(.system(size: 12, weight: .medium))
                                .underline(delegateHovered)
                                .foregroundStyle(MoMoPalette.ink)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .onHover { delegateHovered = $0 }
                        .help("跳转到聊天并预填输入框")
                        .accessibilityIdentifier("today.todos.delegate.\(item.id)")
                    }

                    if isEditable {
                        Button(action: onDismiss) {
                            Image(systemName: "xmark")
                                .font(.system(size: 10, weight: .medium))
                                .foregroundStyle(MoMoPalette.muted.opacity(dismissHovered ? 1.0 : 0.7))
                                .frame(width: 18, height: 18)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .onHover { dismissHovered = $0 }
                        .help("删除并让 MoMo 少提此类事项")
                        .accessibilityIdentifier("today.todos.dismiss.\(item.id)")
                    }
                }
                .padding(.leading, 32)
                .padding(.trailing, 2)
                .padding(.vertical, 2)
                .background {
                    LinearGradient(
                        stops: [
                            .init(color: opaqueHoverSurface.opacity(0), location: 0.0),
                            .init(color: opaqueHoverSurface, location: 0.30),
                            .init(color: opaqueHoverSurface, location: 1.0),
                        ],
                        startPoint: .leading,
                        endPoint: .trailing
                    )
                }
                .padding(.top, 11)
            }
        }
        .contentShape(Rectangle())
        .onHover { hovering in
            guard hovering != isHovered else { return }
            isHovered = hovering
            if !hovering {
                renewHovered = false
                delegateHovered = false
                dismissHovered = false
                hintHovered = false
            }
        }
    }
}
#endif

// MARK: - iPhone Pure Direct 1-Tap Todo Band & Flat Row (Zero Secondary Menus / Sheets)

#if os(iOS)
private struct TodayMobileTodoBandView: View {
    let title: String
    let category: TodayTodoCategory
    let items: [TodayTodoItem]
    let isEditable: Bool
    let canDispatch: Bool
    let store: InterestReadingStore
    let onDispatch: (TodayTodoItem) -> Void

    private var openCount: Int {
        items.reduce(into: 0) { if !$1.completed { $0 += 1 } }
    }

    private var categoryIcon: String {
        switch category {
        case .work: return "briefcase"
        case .life: return "leaf"
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .center, spacing: 6) {
                Image(systemName: categoryIcon)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.muted)
                    .frame(width: 15, alignment: .center)
                    .accessibilityHidden(true)

                Text(title)
                    .font(.system(size: 13.5, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)

                Text("\(openCount)")
                    .font(.system(size: 12, weight: .regular))
                    .monospacedDigit()
                    .foregroundStyle(MoMoPalette.muted.opacity(0.65))
            }
            .padding(.bottom, 8)

            Rectangle()
                .fill(MoMoPalette.borderStrong)
                .frame(height: 0.75)
                .accessibilityHidden(true)

            if items.isEmpty {
                Text(TodayTodoEmptyText.text(for: category, isEditable: isEditable))
                    .font(.system(size: 13.5))
                    .foregroundStyle(MoMoPalette.muted.opacity(0.6))
                    .padding(.vertical, 14)
            } else {
                ForEach(Array(items.enumerated()), id: \.element.id) { idx, item in
                    TodayMobileTodoRowView(
                        item: item,
                        isEditable: isEditable,
                        canDispatch: canDispatch && !item.completed,
                        canRenew: false,
                        showsCategoryTag: false,
                        onToggle: { store.toggleTodo(item) },
                        onRenew: nil,
                        onDispatch: { onDispatch(item) },
                        onDismiss: { store.dismissTodo(item) }
                    )
                    .equatable()

                    if idx + 1 < items.count {
                        Rectangle()
                            .fill(MoMoPalette.borderSubtle)
                            .frame(height: 0.5)
                            .accessibilityHidden(true)
                    }
                }
            }
        }
    }
}

private struct TodayMobileAgingBacklogView: View {
    let items: [TodayTodoItem]
    @Binding var isExpanded: Bool
    let isEditable: Bool
    let canDispatch: Bool
    let store: InterestReadingStore
    let onDispatch: (TodayTodoItem) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Rectangle()
                .fill(MoMoPalette.borderSubtle)
                .frame(height: 0.5)
                .padding(.bottom, 12)
                .accessibilityHidden(true)

            Button {
                TodayHaptics.tap()
                withAnimation(.easeInOut(duration: 0.18)) {
                    isExpanded.toggle()
                }
            } label: {
                HStack(alignment: .center, spacing: 6) {
                    Image(systemName: isExpanded ? "chevron.down" : "chevron.right")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(MoMoPalette.muted.opacity(0.7))
                        .frame(width: 14, alignment: .center)

                    Text("之前未完成")
                        .font(.system(size: 13, weight: .regular))
                        .foregroundStyle(MoMoPalette.muted)

                    Text("\(items.count)")
                        .font(.system(size: 12, weight: .regular))
                        .monospacedDigit()
                        .foregroundStyle(MoMoPalette.muted.opacity(0.65))

                    Spacer(minLength: 8)
                }
                .padding(.vertical, 6)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("today.todos.agingToggle")

            if isExpanded {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Array(items.enumerated()), id: \.element.id) { idx, item in
                        TodayMobileTodoRowView(
                            item: item,
                            isEditable: isEditable,
                            canDispatch: canDispatch && !item.completed,
                            canRenew: isEditable && !item.completed,
                            showsCategoryTag: true,
                            onToggle: { store.toggleTodo(item) },
                            onRenew: { store.renewTodo(item) },
                            onDispatch: { onDispatch(item) },
                            onDismiss: { store.dismissTodo(item) }
                        )
                        .equatable()

                        if idx + 1 < items.count {
                            Rectangle()
                                .fill(MoMoPalette.borderSubtle)
                                .frame(height: 0.5)
                                .accessibilityHidden(true)
                        }
                    }
                }
                .padding(.top, 4)
            }
        }
    }
}

private struct TodayMobileTodoRowView: View, Equatable {
    let item: TodayTodoItem
    let isEditable: Bool
    let canDispatch: Bool
    let canRenew: Bool
    let showsCategoryTag: Bool
    let onToggle: () -> Void
    let onRenew: (() -> Void)?
    let onDispatch: () -> Void
    let onDismiss: () -> Void

    nonisolated static func == (lhs: TodayMobileTodoRowView, rhs: TodayMobileTodoRowView) -> Bool {
        lhs.item == rhs.item
            && lhs.isEditable == rhs.isEditable
            && lhs.canDispatch == rhs.canDispatch
            && lhs.canRenew == rhs.canRenew
            && lhs.showsCategoryTag == rhs.showsCategoryTag
    }

    private var hasMetadataRow: Bool {
        showsCategoryTag
            || (!item.completed && item.carriedLabel != nil)
            || !item.due.isEmpty
            || (canRenew && onRenew != nil)
    }

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Button {
                TodayHaptics.tap()
                onToggle()
            } label: {
                ZStack {
                    RoundedRectangle(cornerRadius: 4.5, style: .continuous)
                        .fill(item.completed ? MoMoPalette.ink : Color.clear)
                        .frame(width: 18, height: 18)
                        .overlay {
                            RoundedRectangle(cornerRadius: 4.5, style: .continuous)
                                .strokeBorder(
                                    item.completed ? MoMoPalette.ink : MoMoPalette.borderStrong,
                                    lineWidth: 1.2
                                )
                        }

                    if item.completed {
                        Image(systemName: "checkmark")
                            .font(.system(size: 10, weight: .bold))
                            .foregroundStyle(MoMoPalette.paper)
                    }
                }
                .frame(width: 28, height: 28, alignment: .topLeading)
                .padding(.top, 2)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(item.completed ? String(localized: "取消完成：\(item.title)") : String(localized: "标记完成：\(item.title)"))
            .accessibilityIdentifier("today.todos.toggle.\(item.id)")

            VStack(alignment: .leading, spacing: 4) {
                Text(item.title)
                    .font(.system(size: 15.5, weight: item.completed ? .regular : .medium))
                    .lineSpacing(3.5)
                    .foregroundStyle(showsCategoryTag ? MoMoPalette.ink.opacity(0.84) : MoMoPalette.ink)
                    .strikethrough(item.completed, color: MoMoPalette.muted)
                    .fixedSize(horizontal: false, vertical: true)

                if !item.completed && !item.detail.isEmpty {
                    Text(item.detail)
                        .font(.system(size: 13, weight: .regular))
                        .lineSpacing(4)
                        .foregroundStyle(MoMoPalette.muted)
                        .fixedSize(horizontal: false, vertical: true)
                }

                if !item.completed && !item.completionHint.isEmpty {
                    if isEditable {
                        Button {
                            TodayHaptics.tap()
                            onToggle()
                        } label: {
                            HStack(spacing: 4) {
                                Image(systemName: "checkmark.circle")
                                    .font(.system(size: 11, weight: .regular))
                                Text("\(item.completionHint) · 标为完成")
                                    .font(.system(size: 12, weight: .regular))
                            }
                            .foregroundStyle(MoMoPalette.muted.opacity(0.9))
                            .padding(.top, 2)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("today.todos.hint.\(item.id)")
                    } else {
                        HStack(spacing: 4) {
                            Image(systemName: "checkmark.circle")
                                .font(.system(size: 11, weight: .regular))
                            Text(item.completionHint)
                                .font(.system(size: 12, weight: .regular))
                        }
                        .foregroundStyle(MoMoPalette.muted.opacity(0.75))
                        .padding(.top, 2)
                    }
                }

                if hasMetadataRow {
                    HStack(alignment: .center, spacing: 8) {
                        if showsCategoryTag {
                            Text(item.category == .work ? String(localized: "工作") : String(localized: "生活"))
                                .font(.system(size: 11.5, weight: .regular))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.7))
                        }

                        if !item.completed, let carried = item.carriedLabel {
                            Text(carried)
                                .font(.system(size: 11, weight: .regular))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.85))
                                .padding(.horizontal, 6.5)
                                .padding(.vertical, 1.5)
                                .background(MoMoPalette.muted.opacity(0.08), in: Capsule())
                        }

                        if !item.due.isEmpty {
                            Text(item.due)
                                .font(.system(size: 11.5, weight: .regular))
                                .foregroundStyle(MoMoPalette.muted.opacity(0.65))
                        }

                        if canRenew, let onRenew {
                            Button {
                                TodayHaptics.tap()
                                onRenew()
                            } label: {
                                Text("拉回今日")
                                    .font(.system(size: 11.5, weight: .medium))
                                    .foregroundStyle(MoMoPalette.ink.opacity(0.78))
                                    .padding(.horizontal, 7)
                                    .padding(.vertical, 2)
                                    .background(MoMoPalette.borderSubtle.opacity(0.7), in: Capsule())
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel("拉回今日：\(item.title)")
                            .accessibilityIdentifier("today.todos.renew.\(item.id)")
                        }
                    }
                    .padding(.top, 2)
                }
            }
            .opacity(item.completed ? 0.42 : 1.0)
            .frame(maxWidth: .infinity, alignment: .leading)

            // Quiet single-level direct actions: ↗ (prefill Chat composer) & × (delete & learn)
            HStack(spacing: 2) {
                if canDispatch {
                    Button {
                        TodayHaptics.tap()
                        onDispatch()
                    } label: {
                        Image(systemName: "arrow.up.right")
                            .font(.system(size: 13, weight: .medium))
                            .foregroundStyle(MoMoPalette.ink.opacity(0.55))
                            .frame(width: 30, height: 32)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("跳转到聊天并预填：\(item.title)")
                    .accessibilityIdentifier("today.todos.delegate.\(item.id)")
                }

                if isEditable {
                    Button {
                        TodayHaptics.tap()
                        onDismiss()
                    } label: {
                        Image(systemName: "xmark")
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundStyle(MoMoPalette.ink.opacity(0.35))
                            .frame(width: 28, height: 32)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("删除待办：\(item.title)")
                    .accessibilityIdentifier("today.todos.dismiss.\(item.id)")
                }
            }
            .padding(.trailing, -6)
        }
        .padding(.vertical, 14)
    }
}
#endif
