import CryptoKit
import Foundation
import ImageIO
import Observation
import Vision

@MainActor @Observable
public final class InterestReadingStore {
    public private(set) var feed: InterestReadingFeed = .empty
    public private(set) var items: [InterestReadingItem] = []
    public private(set) var todos: [TodayTodoItem] = []
    public private(set) var isTodosGenerating = false
    public private(set) var currentEdition: TodayEdition?
    public private(set) var availableDays: [String] = []
    public private(set) var editionSummaries: [TodayEditionSummary] = []
    public private(set) var editionSummaryByDay: [String: TodayEditionSummary] = [:]
    public private(set) var selectedDay: String = ""
    public private(set) var isLoadingEdition = false
    public private(set) var isRegeneratingBriefing = false
    public private(set) var isRefreshing = false
    public private(set) var hasLoaded = false
    public private(set) var error: String?
    /// Number of local Today mutations (todos + reading feedback) queued for sync to Mac.
    public private(set) var pendingMutationCount = 0
    /// True when todo edits are cached offline / waiting for Mac reconnection (avoids flicker on normal online taps).
    public private(set) var hasDeferredTodoSync = false

    private struct PendingTodoMutation: Codable, Equatable, Sendable {
        var day: String
        let todoId: String
        var confirm: Bool
        var delegate: Bool
        var renew: Bool
        var completed: Bool?
        var dismiss: Bool
        var sequence: UInt64

        init(
            day: String,
            todoId: String,
            confirm: Bool,
            delegate: Bool,
            renew: Bool = false,
            completed: Bool?,
            dismiss: Bool,
            sequence: UInt64
        ) {
            self.day = day
            self.todoId = todoId
            self.confirm = confirm
            self.delegate = delegate
            self.renew = renew
            self.completed = completed
            self.dismiss = dismiss
            self.sequence = sequence
        }

        private enum CodingKeys: String, CodingKey {
            case day, todoId, confirm, delegate, renew, completed, dismiss, sequence
        }

        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            day = try c.decode(String.self, forKey: .day)
            todoId = try c.decode(String.self, forKey: .todoId)
            confirm = try c.decodeIfPresent(Bool.self, forKey: .confirm) ?? false
            delegate = try c.decodeIfPresent(Bool.self, forKey: .delegate) ?? false
            renew = try c.decodeIfPresent(Bool.self, forKey: .renew) ?? false
            completed = try c.decodeIfPresent(Bool.self, forKey: .completed)
            dismiss = try c.decodeIfPresent(Bool.self, forKey: .dismiss) ?? false
            sequence = try c.decodeIfPresent(UInt64.self, forKey: .sequence) ?? 0
        }
    }

    private struct PendingReadingFeedback: Codable, Equatable, Sendable {
        let day: String
        let itemId: String
        let title: String
        let url: String
        let topicSlug: String
        var opened: Bool
        var dismissed: Bool
        var sequence: UInt64
    }

    private struct PendingMutationsEnvelope: Codable, Sendable {
        var version: Int = 1
        var nextSequence: UInt64 = 1
        var todos: [PendingTodoMutation] = []
        var reading: [PendingReadingFeedback] = []
    }

    private struct PersistedTodayCache: Codable, Sendable {
        var version: Int = 1
        var latestDay: String = ""
        var editionSummaries: [TodayEditionSummary] = []
        var editions: [TodayEdition] = []
    }

    /// Per-day observable slot so updating an adjacent prefetched day only invalidates that day's page,
    /// never the active Today page while the user is scrolling vertically.
    @MainActor @Observable
    fileprivate final class EditionSlot {
        var edition: TodayEdition?
        init(_ edition: TodayEdition? = nil) { self.edition = edition }
    }

    /// Per-image observable slot so downloading/classifying a cover image (especially for a prefetched
    /// neighbor day) never invalidates unrelated cards or the active Today reading section.
    @MainActor @Observable
    fileprivate final class CoverImageSlot {
        var url: URL?
        init(_ url: URL? = nil) { self.url = url }
    }

    /// Serializes Apple Vision OCR classification on a low-priority background executor so multiple
    /// arriving cover images never contend with scrolling or GPU/ANE display compositing.
    private actor VisionTitleCardClassifier {
        static let shared = VisionTitleCardClassifier()

        func classify(at fileURL: URL) -> Bool {
            InterestReadingStore.loadOrClassifyTitleCard(at: fileURL)
        }
    }

    /// Non-Observable backing dictionary paired with per-day `EditionSlot`s for fine-grained observation.
    @ObservationIgnored private var editionCache: [String: TodayEdition] = [:]
    @ObservationIgnored private var editionSlots: [String: EditionSlot] = [:]
    /// Non-Observable raw disk URL & Vision verdict maps paired with per-filename `CoverImageSlot`s.
    @ObservationIgnored private var localImageURLs: [String: URL] = [:]
    @ObservationIgnored private var visionTitleCardFlags: [String: Bool] = [:]
    @ObservationIgnored private var coverSlots: [String: CoverImageSlot] = [:]
    private var locallyDismissedIDs: Set<String> = []
    private var locallyOpenedIDs: Set<String> = []

    @ObservationIgnored public var onAuthenticationRequired: ((Error) -> Void)?
    @ObservationIgnored public var onLinkFailure: ((Error) -> Void)?
    @ObservationIgnored public var onPendingMutationsChanged: (() -> Void)?

    @ObservationIgnored private let baseDirectory: URL
    @ObservationIgnored private var scopeDirectory: URL?
    @ObservationIgnored private var client: AgentClient?
    @ObservationIgnored private var scope: String?
    @ObservationIgnored private var revision = 0
    @ObservationIgnored private var refreshedAt = Date.distantPast
    @ObservationIgnored private var editionFetchedAt: [String: Date] = [:]
    @ObservationIgnored private var refreshTask: Task<Void, Never>?
    @ObservationIgnored private var pollTask: Task<Void, Never>?
    @ObservationIgnored private var persistTask: Task<Void, Never>?
    @ObservationIgnored private var flushTask: Task<Void, Error>?
    @ObservationIgnored private var retryFlushTask: Task<Void, Never>?
    @ObservationIgnored private var flushRetryAttempt = 0
    @ObservationIgnored private var pendingTodoMutations: [String: PendingTodoMutation] = [:]
    @ObservationIgnored private var pendingReadingFeedback: [String: PendingReadingFeedback] = [:]
    @ObservationIgnored private var mutationSequence: UInt64 = 1
    @ObservationIgnored private var inFlightDayTasks: [String: Task<TodayEdition?, Never>] = [:]
    @ObservationIgnored private var deferredPrefetchTask: Task<Void, Never>?
    @ObservationIgnored private var summariesFallbackTask: Task<Void, Never>?
    @ObservationIgnored private var inFlightImages: Set<String> = []
    @ObservationIgnored private var verticalScrolling = false
    @ObservationIgnored private var scrollIdleWaiters: [CheckedContinuation<Void, Never>] = []
    @ObservationIgnored private let diskQueue = DispatchQueue(label: "com.momoagent.today.disk", qos: .utility)

    private static let retryBackoffSeconds: [UInt64] = [3, 10, 25]
    private static let maxPersistedEditions = 4
    @ObservationIgnored internal var imageRetryDelay: Duration = .milliseconds(1500)

    private static let isoDayFormatter: DateFormatter = {
        let f = DateFormatter()
        f.calendar = Calendar(identifier: .gregorian)
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()

    public var isConfigured: Bool { client != nil }
    public var hasPendingMutations: Bool { pendingMutationCount > 0 }
    public var hasPendingTodoMutations: Bool { !pendingTodoMutations.isEmpty }
    public var isGenerating: Bool { feed.generating || feed.status == "generating" }
    public var workTodos: [TodayTodoItem] { todos.filter { $0.category == .work } }
    public var lifeTodos: [TodayTodoItem] { todos.filter { $0.category == .life } }
    public var activeWorkTodos: [TodayTodoItem] { todos.filter { $0.category == .work && !$0.isAgingBacklog } }
    public var activeLifeTodos: [TodayTodoItem] { todos.filter { $0.category == .life && !$0.isAgingBacklog } }
    public var agingBacklogTodos: [TodayTodoItem] { todos.filter(\.isAgingBacklog) }
    public var suggestedTodos: [TodayTodoItem] { todos.filter(\.isSuggested) }
    public var confirmedTodos: [TodayTodoItem] { todos.filter { !$0.isSuggested } }
    public var lastUpdatedAt: Date? {
        if let ts = currentEdition?.updatedAt ?? currentEdition?.briefingGeneratedAt, ts > 0 {
            return Date(timeIntervalSince1970: ts)
        }
        return nil
    }
    public var day: String { selectedDay.isEmpty ? feed.day : selectedDay }
    public var latestDay: String {
        if let latest = availableDays.first, !latest.isEmpty {
            return latest
        }
        if let currentDay = currentEdition?.day, !currentDay.isEmpty {
            return currentDay
        }
        return feed.day
    }

    /// Always returns the latest (today's) todos even when the Today magazine is viewing an older day.
    public var todayTodos: [TodayTodoItem] {
        if isViewingLatestDay {
            return todos
        }
        if let latest = availableDays.first, !latest.isEmpty,
           let cached = cachedEdition(for: latest) {
            return cached.todos
        }
        return todos
    }

    public func cachedEdition(for day: String) -> TodayEdition? {
        guard !day.isEmpty else { return currentEdition }
        return editionSlot(for: day).edition
    }

    private func editionSlot(for day: String) -> EditionSlot {
        if let existing = editionSlots[day] {
            return existing
        }
        let created = EditionSlot(editionCache[day])
        editionSlots[day] = created
        return created
    }

    private func setCachedEdition(_ edition: TodayEdition, for day: String) {
        guard !day.isEmpty else { return }
        editionCache[day] = edition
        let slot = editionSlot(for: day)
        if slot.edition != edition {
            slot.edition = edition
        }
    }

    private func coverSlot(for filename: String) -> CoverImageSlot {
        if let existing = coverSlots[filename] {
            return existing
        }
        let initial: URL? = (visionTitleCardFlags[filename] == true) ? nil : localImageURLs[filename]
        let created = CoverImageSlot(initial)
        coverSlots[filename] = created
        return created
    }

    private func publishCoverImageState(filename: String, fileURL: URL, isTitleCard: Bool) {
        localImageURLs[filename] = fileURL
        visionTitleCardFlags[filename] = isTitleCard
        let resolved: URL? = isTitleCard ? nil : fileURL
        if let existing = coverSlots[filename] {
            if existing.url != resolved {
                existing.url = resolved
            }
        } else if let resolved {
            coverSlots[filename] = CoverImageSlot(resolved)
        }
    }
    public var isViewingLatestDay: Bool {
        guard let latest = availableDays.first, !latest.isEmpty else { return true }
        return selectedDay.isEmpty || selectedDay == latest
    }
    public var canStepOlder: Bool {
        guard let idx = currentDayIndex else { return false }
        return idx + 1 < availableDays.count
    }
    public var canStepNewer: Bool {
        guard let idx = currentDayIndex else { return false }
        return idx > 0
    }
    private var currentDayIndex: Int? {
        let active = selectedDay.isEmpty ? availableDays.first : selectedDay
        guard let active else { return nil }
        return availableDays.firstIndex(of: active)
    }

    public init(directory: URL) {
        self.baseDirectory = directory
    }

    public func configure(client: AgentClient, scope: String) {
        self.client = client
        revision += 1
        refreshTask?.cancel(); refreshTask = nil
        isRefreshing = false
        isTodosGenerating = false
        isLoadingEdition = false
        isRegeneratingBriefing = false
        pollTask?.cancel(); pollTask = nil
        flushTask?.cancel(); flushTask = nil
        retryFlushTask?.cancel(); retryFlushTask = nil
        flushRetryAttempt = 0
        for task in inFlightDayTasks.values { task.cancel() }
        inFlightDayTasks.removeAll()
        deferredPrefetchTask?.cancel(); deferredPrefetchTask = nil
        summariesFallbackTask?.cancel(); summariesFallbackTask = nil
        inFlightImages.removeAll()
        setVerticalScrolling(false)
        if self.scope == scope {
            if hasPendingMutations {
                scheduleFlush()
            }
            prefetchImages(for: items)
            return
        }
        persistTask?.cancel(); persistTask = nil
        editionFetchedAt.removeAll()
        self.scope = scope

        let scopeHash = SHA256.hash(data: Data(scope.utf8)).prefix(12).map { String(format: "%02x", $0) }.joined()
        let dir = baseDirectory.appendingPathComponent(scopeHash, isDirectory: true)
        self.scopeDirectory = dir
        let imagesDir = dir.appendingPathComponent("images", isDirectory: true)
        diskQueue.async {
            try? FileManager.default.createDirectory(at: imagesDir, withIntermediateDirectories: true)
        }

        feed = .empty
        items = []
        todos = []
        isTodosGenerating = false
        currentEdition = nil
        availableDays = []
        setEditionSummaries([])
        selectedDay = ""
        editionCache = [:]
        for slot in editionSlots.values where slot.edition != nil {
            slot.edition = nil
        }
        editionSlots.removeAll()
        isLoadingEdition = false
        isRegeneratingBriefing = false
        localImageURLs = [:]
        visionTitleCardFlags = [:]
        for slot in coverSlots.values where slot.url != nil {
            slot.url = nil
        }
        coverSlots.removeAll()
        locallyDismissedIDs = []
        locallyOpenedIDs = []
        pendingTodoMutations = [:]
        pendingReadingFeedback = [:]
        mutationSequence = 1
        pendingMutationCount = 0
        hasDeferredTodoSync = false
        hasLoaded = false
        error = nil
        refreshedAt = .distantPast

        hydrateFromDisk(dir: dir)
        prefetchImages(for: items)
        if hasPendingMutations {
            scheduleFlush()
        }
    }

    public func invalidate() {
        revision += 1
        refreshTask?.cancel(); refreshTask = nil
        isRefreshing = false
        isTodosGenerating = false
        isLoadingEdition = false
        isRegeneratingBriefing = false
        pollTask?.cancel(); pollTask = nil
        persistTask?.cancel(); persistTask = nil
        flushTask?.cancel(); flushTask = nil
        retryFlushTask?.cancel(); retryFlushTask = nil
        flushRetryAttempt = 0
        for task in inFlightDayTasks.values { task.cancel() }
        inFlightDayTasks.removeAll()
        deferredPrefetchTask?.cancel(); deferredPrefetchTask = nil
        summariesFallbackTask?.cancel(); summariesFallbackTask = nil
        inFlightImages.removeAll()
        setVerticalScrolling(false)
        editionFetchedAt.removeAll()
        client = nil
        refreshedAt = .distantPast
        if hasPendingTodoMutations {
            hasDeferredTodoSync = true
        }
    }

    /// Returns a verified non-title-card local cover image URL when ready; nil triggers the editorial Serif poster.
    /// Tracks ONLY this specific filename's `CoverImageSlot` (O(1) per-card observation isolation).
    public func coverImageURL(for item: InterestReadingItem) -> URL? {
        guard let filename = item.imageFile, !filename.isEmpty, !item.imageIsTitleCard else { return nil }
        return coverSlot(for: filename).url
    }

    /// Marks cached Today edition freshness stale so the next tab appearance or refresh fetches immediately
    /// without issuing an eager network request while the user is on another tab.
    public func markStale() {
        refreshedAt = .distantPast
        editionFetchedAt.removeAll()
    }

    /// Tracks whether the user is actively dragging/decelerating the vertical Today scroll view so
    /// low-priority offscreen neighbor-day commits and Vision OCR pause until scrolling settles.
    public func setVerticalScrolling(_ active: Bool) {
        guard verticalScrolling != active else { return }
        verticalScrolling = active
        if !active && !scrollIdleWaiters.isEmpty {
            let waiters = scrollIdleWaiters
            scrollIdleWaiters.removeAll()
            for waiter in waiters {
                waiter.resume()
            }
        }
    }

    private func waitUntilVerticalScrollIdle() async {
        guard verticalScrolling else { return }
        await withCheckedContinuation { continuation in
            if !verticalScrolling {
                continuation.resume()
            } else {
                scrollIdleWaiters.append(continuation)
            }
        }
    }

    public func refresh(minimumInterval: TimeInterval = 0) async {
        if let existing = refreshTask {
            await existing.value
            if hasPendingMutations {
                _ = await flushPendingMutations()
            }
            return
        }
        guard let client else { return }
        let shouldFetch = Date().timeIntervalSince(refreshedAt) >= minimumInterval
        if !shouldFetch {
            prefetchImages(for: items)
            if hasPendingMutations {
                _ = await flushPendingMutations()
            }
            return
        }
        let owner = revision
        isRefreshing = true
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.revision == owner {
                    self.isRefreshing = false
                    self.refreshTask = nil
                }
            }
            if self.hasPendingMutations {
                let flushed = await self.flushPendingMutations()
                guard self.revision == owner else { return }
                if !flushed && self.hasLoaded {
                    return
                }
            }
            do {
                let targetDay: String? = (self.selectedDay.isEmpty || self.isViewingLatestDay) ? nil : self.selectedDay
                do {
                    let edition = try await client.todayEdition(day: targetDay, prefetch: false)
                    guard self.revision == owner else { return }
                    self.applyEdition(edition)
                    self.refreshedAt = Date()
                    if self.error != nil { self.error = nil }
                    if edition.reading.generating || edition.todosGenerating {
                        self.scheduleGenerationPoll(owner: owner)
                    }
                    // Single-RTT path: modern servers embed edition_summaries directly in /edition.
                    // Only fall back to /editions asynchronously on legacy servers without blocking refresh.
                    if edition.editionSummaries.isEmpty && self.editionSummaries.isEmpty {
                        self.fetchLegacySummariesInBackground(using: client, owner: owner)
                    }
                } catch AgentClientError.http(404, _, _, _) {
                    // Older gateway build: gracefully fall back to /momo/v1/briefing/reading
                    let fetched = try await client.interestReadingFeed()
                    guard self.revision == owner else { return }
                    self.applyFeed(fetched)
                    self.refreshedAt = Date()
                    if self.error != nil { self.error = nil }
                    if fetched.generating {
                        self.scheduleGenerationPoll(owner: owner)
                    }
                }
            } catch {
                guard self.revision == owner else { return }
                if case AgentClientError.http(404, _, _, _) = error {
                    self.hasLoaded = true
                    return
                }
                if !self.hasLoaded {
                    self.error = error.localizedDescription
                }
            }
        }
        refreshTask = task
        await task.value
    }

    /// Refreshes today's (latest day's) edition without disturbing `selectedDay` when browsing historical days.
    public func refreshLatestTodos(minimumInterval: TimeInterval = 20) async {
        if isViewingLatestDay {
            await refresh(minimumInterval: minimumInterval)
            return
        }
        guard let client else { return }
        let targetLatest = latestDay
        if !targetLatest.isEmpty,
           let fetchedAt = editionFetchedAt[targetLatest],
           Date().timeIntervalSince(fetchedAt) < minimumInterval,
           editionCache[targetLatest] != nil {
            if hasPendingMutations {
                _ = await flushPendingMutations()
            }
            return
        }
        let owner = revision
        if hasPendingMutations {
            let flushed = await flushPendingMutations()
            guard revision == owner else { return }
            if !flushed && editionCache[targetLatest] != nil {
                return
            }
        }
        do {
            let edition = try await client.todayEdition(day: nil, prefetch: false)
            guard revision == owner else { return }
            let resolved = overlayPendingEdition(edition)
            if !resolved.availableDays.isEmpty, availableDays != resolved.availableDays {
                availableDays = resolved.availableDays
            } else if !resolved.day.isEmpty, !availableDays.contains(resolved.day) {
                availableDays = [resolved.day] + availableDays
            }
            if !resolved.editionSummaries.isEmpty, editionSummaries != resolved.editionSummaries {
                setEditionSummaries(resolved.editionSummaries)
            }
            if !resolved.day.isEmpty {
                setCachedEdition(resolved, for: resolved.day)
                editionFetchedAt[resolved.day] = Date()
            }
            persistFeedToDisk()
        } catch {
            // Keep existing cached today todos on transient background refresh failures.
        }
    }

    public func selectLatestDay() async {
        if let latest = availableDays.first, !latest.isEmpty {
            if selectedDay != latest {
                await selectDay(latest)
            }
            return
        }
        selectedDay = ""
        await refresh(minimumInterval: 0)
    }

    public func selectDay(_ day: String) async {
        let trimmed = day.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        selectedDay = trimmed
        let hadCached = editionCache[trimmed] != nil
        if let cached = editionCache[trimmed] {
            applyEdition(cached, persist: false)
        }
        guard let client else { return }
        let isLatest = availableDays.first == nil || availableDays.first == trimmed
        let freshWindow: TimeInterval = isLatest ? 15 : 120
        if hadCached && !hasPendingMutations,
           let fetchedAt = editionFetchedAt[trimmed],
           Date().timeIntervalSince(fetchedAt) < freshWindow {
            prefetchAdjacentDays(around: trimmed)
            return
        }
        if isLatest, let existingRefresh = refreshTask, !hasPendingMutations {
            await existingRefresh.value
            return
        }
        let owner = revision
        if !hadCached {
            isLoadingEdition = true
        }
        defer { if revision == owner { isLoadingEdition = false } }

        // Coalesce with an already in-flight prefetch or selectDay request for the exact same day.
        if let existingTask = inFlightDayTasks[trimmed] {
            if let fetched = await existingTask.value, revision == owner, selectedDay == trimmed {
                applyEdition(fetched)
                error = nil
                if fetched.reading.generating || fetched.todosGenerating {
                    scheduleGenerationPoll(owner: owner)
                }
            }
            return
        }

        let fetchTask = Task<TodayEdition?, Never> { @MainActor [weak self] in
            guard let self else { return nil }
            defer { self.inFlightDayTasks.removeValue(forKey: trimmed) }
            do {
                let fetched = try await client.todayEdition(day: trimmed, prefetch: false)
                guard self.revision == owner else { return nil }
                let resolved = self.overlayPendingEdition(fetched)
                self.setCachedEdition(resolved, for: trimmed)
                self.editionFetchedAt[trimmed] = Date()
                return fetched
            } catch {
                guard self.revision == owner else { return nil }
                if !hadCached && self.selectedDay == trimmed {
                    self.error = error.localizedDescription
                }
                return nil
            }
        }
        inFlightDayTasks[trimmed] = fetchTask
        if let fetched = await fetchTask.value, revision == owner, selectedDay == trimmed {
            applyEdition(fetched)
            error = nil
            if fetched.reading.generating || fetched.todosGenerating {
                scheduleGenerationPoll(owner: owner)
            }
        }
    }

    public func stepDay(older: Bool) async {
        guard let idx = currentDayIndex else { return }
        let nextIdx = older ? idx + 1 : idx - 1
        guard availableDays.indices.contains(nextIdx) else { return }
        await selectDay(availableDays[nextIdx])
    }

    public func regenerateTodayBriefing() async {
        guard let client, !isRegeneratingBriefing else { return }
        let owner = revision
        isRegeneratingBriefing = true
        error = nil
        defer { if revision == owner { isRegeneratingBriefing = false } }
        do {
            try await client.regenerateBriefing(silent: true)
            guard revision == owner else { return }
            selectedDay = ""
            refreshedAt = .distantPast
            let edition = try await client.todayEdition(day: nil, prefetch: false)
            guard revision == owner else { return }
            applyEdition(edition)
            if edition.reading.generating || edition.todosGenerating {
                scheduleGenerationPoll(owner: owner)
            }
            if edition.editionSummaries.isEmpty {
                fetchLegacySummariesInBackground(using: client, owner: owner)
            }
        } catch {
            guard revision == owner else { return }
            self.error = error.localizedDescription
        }
    }

    public func triggerServerRefresh() async {
        guard let client else { return }
        let owner = revision
        isRefreshing = true
        error = nil
        defer { if revision == owner { isRefreshing = false } }
        do {
            let targetDay = selectedDay.isEmpty ? nil : selectedDay
            let updated = try await client.refreshInterestReading(day: targetDay, wait: false)
            guard revision == owner else { return }
            applyFeed(updated)
            refreshedAt = Date()
            if updated.generating {
                scheduleGenerationPoll(owner: owner)
            }
        } catch {
            guard revision == owner else { return }
            self.error = error.localizedDescription
        }
    }

    public func markOpened(_ item: InterestReadingItem) {
        locallyOpenedIDs.insert(item.id)
        if let idx = items.firstIndex(where: { $0.id == item.id }) {
            items[idx].opened = true
        }
        syncCurrentEditionReading()
        persistFeedToDisk()
        enqueueReadingFeedback(item: item, opened: true, dismissed: false)
        persistOutboxToDisk()
        scheduleFlush()
    }

    public func dismiss(_ item: InterestReadingItem) {
        locallyDismissedIDs.insert(item.id)
        items.removeAll { $0.id == item.id }
        syncCurrentEditionReading()
        persistFeedToDisk()
        enqueueReadingFeedback(item: item, opened: false, dismissed: true)
        persistOutboxToDisk()
        scheduleFlush()
    }

    // MARK: - Work & Life Todo Mutations (Offline-First Optimistic + Persistent Outbox)

    public func confirmTodo(_ item: TodayTodoItem) {
        let targetDay = resolvedTodoDay(for: item)
        applyOptimisticTodoChange(day: targetDay, id: item.id) { list in
            if let idx = list.firstIndex(where: { $0.id == item.id }) {
                list[idx].status = .confirmed
            }
        }
        enqueueTodoMutation(day: targetDay, id: item.id) { entry in
            entry.confirm = true
            entry.dismiss = false
        }
        persistOutboxToDisk()
        scheduleFlush()
    }

    public func delegateTodo(_ item: TodayTodoItem) {
        let targetDay = resolvedTodoDay(for: item)
        applyOptimisticTodoChange(day: targetDay, id: item.id) { list in
            if let idx = list.firstIndex(where: { $0.id == item.id }) {
                list[idx].status = .confirmed
            }
        }
        enqueueTodoMutation(day: targetDay, id: item.id) { entry in
            entry.delegate = true
            entry.confirm = true
            entry.dismiss = false
        }
        persistOutboxToDisk()
        scheduleFlush()
    }

    public func toggleTodo(_ item: TodayTodoItem) {
        let targetDay = resolvedTodoDay(for: item)
        let currentCompleted = liveTodo(day: targetDay, id: item.id)?.completed ?? item.completed
        let nextCompleted = !currentCompleted
        applyOptimisticTodoChange(day: targetDay, id: item.id) { list in
            if let idx = list.firstIndex(where: { $0.id == item.id }) {
                list[idx].completed = nextCompleted
                if nextCompleted {
                    list[idx].status = .confirmed
                    list[idx].completionHint = ""
                }
            }
        }
        enqueueTodoMutation(day: targetDay, id: item.id) { entry in
            entry.completed = nextCompleted
            if nextCompleted {
                entry.confirm = true
            }
            entry.dismiss = false
        }
        persistOutboxToDisk()
        scheduleFlush()
    }

    /// Bring an aging carried-over todo back into today's active focus (resets carry-over clock).
    public func renewTodo(_ item: TodayTodoItem) {
        let activeDay = day.isEmpty ? resolvedTodoDay(for: item) : day
        applyOptimisticTodoChange(day: activeDay, id: item.id) { list in
            if let idx = list.firstIndex(where: { $0.id == item.id }) {
                list[idx].day = activeDay
                list[idx].carriedDays = 0
                list[idx].completionHint = ""
                list[idx].status = .confirmed
            }
        }
        enqueueTodoMutation(day: activeDay, id: item.id) { entry in
            entry.renew = true
            entry.confirm = true
            entry.dismiss = false
        }
        persistOutboxToDisk()
        scheduleFlush()
    }

    public func addTodo(category: TodayTodoCategory, title: String, detail: String = "", due: String = "") async {
        let trimmed = title.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let activeDay = day.isEmpty ? Self.todayISOString() : day
        let tempID = "td_tmp_\(UUID().uuidString.prefix(8))"
        let optimistic = TodayTodoItem(
            id: tempID,
            day: activeDay,
            category: category,
            title: trimmed,
            detail: detail.trimmingCharacters(in: .whitespacesAndNewlines),
            due: due.trimmingCharacters(in: .whitespacesAndNewlines),
            source: "手动添加",
            status: .confirmed,
            completed: false,
            origin: "manual"
        )
        todos.append(optimistic)
        sortTodosInPlace()
        syncCurrentEditionTodos()
        persistFeedToDisk()

        guard let client else { return }
        let owner = revision
        do {
            let created = try await client.addTodayTodo(
                day: activeDay,
                category: category,
                title: trimmed,
                detail: optimistic.detail,
                due: optimistic.due
            )
            guard revision == owner else { return }
            if let idx = todos.firstIndex(where: { $0.id == tempID }) {
                todos[idx] = created
            } else {
                todos.append(created)
            }
            sortTodosInPlace()
            syncCurrentEditionTodos()
            persistFeedToDisk()
        } catch {
            guard revision == owner else { return }
            todos.removeAll { $0.id == tempID }
            syncCurrentEditionTodos()
            self.error = error.localizedDescription
        }
    }

    public func dismissTodo(_ item: TodayTodoItem) {
        let targetDay = resolvedTodoDay(for: item)
        applyOptimisticTodoChange(day: targetDay, id: item.id) { list in
            list.removeAll { $0.id == item.id }
        }
        enqueueTodoMutation(day: targetDay, id: item.id) { entry in
            entry.dismiss = true
            entry.confirm = false
            entry.delegate = false
            entry.renew = false
            entry.completed = nil
        }
        persistOutboxToDisk()
        scheduleFlush()
    }

    /// Best-effort flush of all locally queued todo and reading mutations to Mac.
    /// Returns `true` when the outbox is completely drained, `false` if deferred (offline/retryable).
    @discardableResult
    public func flushPendingMutations() async -> Bool {
        do {
            try await synchronizePendingMutations()
            return true
        } catch {
            return false
        }
    }

    /// Flushes all locally queued Today mutations to Mac serially, throwing on transient/auth failure
    /// so background delivery schedulers (`PhoneContextDelivery`) can retry once connectivity returns.
    public func synchronizePendingMutations() async throws {
        while true {
            if let existing = flushTask {
                try await existing.value
                if !hasPendingMutations {
                    return
                }
                continue
            }
            guard hasPendingMutations else {
                hasDeferredTodoSync = false
                return
            }
            guard let client else {
                if hasPendingTodoMutations {
                    hasDeferredTodoSync = true
                }
                throw URLError(.notConnectedToInternet)
            }
            retryFlushTask?.cancel()
            retryFlushTask = nil
            let owner = revision
            let task = Task<Void, Error> { @MainActor [weak self] in
                guard let self else { return }
                defer {
                    if self.revision == owner {
                        self.flushTask = nil
                    }
                }
                try await self.drainOutbox(using: client, owner: owner)
            }
            flushTask = task
            try await task.value
            if !hasPendingMutations {
                return
            }
        }
    }

    public func refreshTodos() async {
        guard let client else { return }
        let owner = revision
        isTodosGenerating = true
        error = nil
        if hasPendingMutations {
            _ = await flushPendingMutations()
            guard revision == owner else { return }
        }
        do {
            let targetDay = selectedDay.isEmpty ? nil : selectedDay
            let result = try await client.refreshTodayTodos(day: targetDay, wait: false)
            guard revision == owner else { return }
            let resolvedDay = targetDay ?? currentEdition?.day ?? day
            todos = overlayPendingTodos(result.todos, day: resolvedDay)
            sortTodosInPlace()
            isTodosGenerating = result.generating
            syncCurrentEditionTodos()
            persistFeedToDisk()
            if result.generating {
                scheduleGenerationPoll(owner: owner)
            }
        } catch {
            guard revision == owner else { return }
            isTodosGenerating = false
            self.error = error.localizedDescription
        }
    }

    internal func waitForPendingDiskWrites() async {
        await persistTask?.value
        await withCheckedContinuation { continuation in
            diskQueue.async {
                continuation.resume()
            }
        }
    }

    // MARK: - Outbox Coalescing, Overlay & Serial Flush

    private func resolvedTodoDay(for item: TodayTodoItem) -> String {
        if !item.day.isEmpty { return item.day }
        if !day.isEmpty { return day }
        return Self.todayISOString()
    }

    private func liveTodo(day targetDay: String, id: String) -> TodayTodoItem? {
        if let found = todos.first(where: { $0.id == id }) {
            return found
        }
        return editionCache[targetDay]?.todos.first(where: { $0.id == id })
    }

    private func applyOptimisticTodoChange(day targetDay: String, id: String, mutate: (inout [TodayTodoItem]) -> Void) {
        let activeDay = currentEdition?.day ?? day
        if activeDay.isEmpty || activeDay == targetDay || todos.contains(where: { $0.id == id }) {
            mutate(&todos)
            sortTodosInPlace()
            syncCurrentEditionTodos()
        }
        if let cached = editionCache[targetDay], currentEdition?.day != targetDay {
            var updatedTodos = cached.todos
            mutate(&updatedTodos)
            updatedTodos = Self.sortedTodos(updatedTodos)
            setCachedEdition(TodayEdition(
                day: cached.day,
                briefingMarkdown: cached.briefingMarkdown,
                briefingGeneratedAt: cached.briefingGeneratedAt,
                todosUpdatedAt: cached.todosUpdatedAt,
                updatedAt: cached.updatedAt,
                reading: cached.reading,
                todos: updatedTodos,
                todosGenerating: cached.todosGenerating,
                availableDays: cached.availableDays
            ), for: targetDay)
        }
        persistFeedToDisk(immediate: true)
    }

    private func nextMutationSequence() -> UInt64 {
        let seq = mutationSequence
        mutationSequence &+= 1
        return seq
    }

    private func enqueueTodoMutation(day targetDay: String, id: String, update: (inout PendingTodoMutation) -> Void) {
        var entry = pendingTodoMutations[id] ?? PendingTodoMutation(
            day: targetDay,
            todoId: id,
            confirm: false,
            delegate: false,
            renew: false,
            completed: nil,
            dismiss: false,
            sequence: 0
        )
        entry.day = targetDay
        update(&entry)
        entry.sequence = nextMutationSequence()
        pendingTodoMutations[id] = entry
        flushRetryAttempt = 0
        if client == nil {
            hasDeferredTodoSync = true
        }
        updatePendingSyncMetrics()
        onPendingMutationsChanged?()
    }

    private func enqueueReadingFeedback(item: InterestReadingItem, opened: Bool, dismissed: Bool) {
        var entry = pendingReadingFeedback[item.id] ?? PendingReadingFeedback(
            day: item.day.isEmpty ? day : item.day,
            itemId: item.id,
            title: item.title,
            url: item.url,
            topicSlug: item.topicSlug,
            opened: false,
            dismissed: false,
            sequence: 0
        )
        if opened { entry.opened = true }
        if dismissed { entry.dismissed = true }
        entry.sequence = nextMutationSequence()
        pendingReadingFeedback[item.id] = entry
        flushRetryAttempt = 0
        updatePendingSyncMetrics()
        onPendingMutationsChanged?()
    }

    private func updatePendingSyncMetrics() {
        pendingMutationCount = pendingTodoMutations.count + pendingReadingFeedback.count
        if pendingTodoMutations.isEmpty {
            hasDeferredTodoSync = false
        }
    }

    private func scheduleFlush() {
        guard hasPendingMutations else { return }
        guard client != nil else {
            if hasPendingTodoMutations {
                hasDeferredTodoSync = true
            }
            return
        }
        if flushTask != nil { return }
        let owner = revision
        Task { @MainActor [weak self] in
            guard let self, self.revision == owner else { return }
            _ = await self.flushPendingMutations()
        }
    }

    private func scheduleRetryFlush(owner: Int) {
        guard flushRetryAttempt < Self.retryBackoffSeconds.count else { return }
        let delay = Self.retryBackoffSeconds[flushRetryAttempt]
        flushRetryAttempt += 1
        retryFlushTask?.cancel()
        retryFlushTask = Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard let self, !Task.isCancelled, self.revision == owner, self.client != nil, self.hasPendingMutations else { return }
            self.retryFlushTask = nil
            _ = await self.flushPendingMutations()
        }
    }

    private func drainOutbox(using client: AgentClient, owner: Int) async throws {
        while true {
            guard revision == owner else { throw CancellationError() }

            if let nextTodo = pendingTodoMutations.values.min(by: { $0.sequence < $1.sequence }) {
                let todoId = nextTodo.todoId
                do {
                    let serverItem = try await sendTodoMutation(nextTodo, via: client)
                    guard revision == owner else { throw CancellationError() }
                    flushRetryAttempt = 0
                    if pendingTodoMutations[todoId]?.sequence == nextTodo.sequence {
                        pendingTodoMutations.removeValue(forKey: todoId)
                        updatePendingSyncMetrics()
                        persistOutboxToDisk()
                        if let serverItem {
                            reconcileServerTodo(serverItem)
                        }
                    }
                    continue
                } catch {
                    guard revision == owner else { throw CancellationError() }
                    if Self.isPermanentMutationRejection(error) {
                        if pendingTodoMutations[todoId]?.sequence == nextTodo.sequence {
                            pendingTodoMutations.removeValue(forKey: todoId)
                            updatePendingSyncMetrics()
                            persistOutboxToDisk()
                        }
                        continue
                    }
                    hasDeferredTodoSync = true
                    if Self.isAuthenticationError(error) {
                        onAuthenticationRequired?(error)
                    } else {
                        onLinkFailure?(error)
                        scheduleRetryFlush(owner: owner)
                    }
                    throw error
                }
            }

            if let nextReading = pendingReadingFeedback.values.min(by: { $0.sequence < $1.sequence }) {
                do {
                    try await sendReadingFeedback(nextReading, via: client)
                    guard revision == owner else { throw CancellationError() }
                    flushRetryAttempt = 0
                    if pendingReadingFeedback[nextReading.itemId]?.sequence == nextReading.sequence {
                        pendingReadingFeedback.removeValue(forKey: nextReading.itemId)
                        updatePendingSyncMetrics()
                        persistOutboxToDisk()
                    }
                    continue
                } catch {
                    guard revision == owner else { throw CancellationError() }
                    if Self.isPermanentMutationRejection(error) {
                        if pendingReadingFeedback[nextReading.itemId]?.sequence == nextReading.sequence {
                            pendingReadingFeedback.removeValue(forKey: nextReading.itemId)
                            updatePendingSyncMetrics()
                            persistOutboxToDisk()
                        }
                        continue
                    }
                    if Self.isAuthenticationError(error) {
                        onAuthenticationRequired?(error)
                    } else {
                        onLinkFailure?(error)
                        scheduleRetryFlush(owner: owner)
                    }
                    throw error
                }
            }

            flushRetryAttempt = 0
            hasDeferredTodoSync = false
            updatePendingSyncMetrics()
            return
        }
    }

    private func sendTodoMutation(_ mutation: PendingTodoMutation, via client: AgentClient) async throws -> TodayTodoItem? {
        if mutation.dismiss {
            try await client.dismissTodayTodo(day: mutation.day, id: mutation.todoId)
            return nil
        }
        var latestItem: TodayTodoItem?
        if mutation.renew {
            do {
                latestItem = try await client.renewTodayTodo(day: mutation.day, id: mutation.todoId)
            } catch let AgentClientError.http(status, _, _, _) where status == 404 || status == 405 {
                // Fallback gracefully on older servers without /renew.
                latestItem = try await client.confirmTodayTodo(day: mutation.day, id: mutation.todoId)
            }
        }
        if mutation.delegate {
            do {
                latestItem = try await client.delegateTodayTodo(day: mutation.day, id: mutation.todoId)
            } catch let AgentClientError.http(status, _, _, _) where status == 404 || status == 405 {
                // Fallback gracefully on older servers without /delegate; if confirm also 404s, item is gone.
                latestItem = try await client.confirmTodayTodo(day: mutation.day, id: mutation.todoId)
            }
        } else if mutation.confirm && !mutation.renew && mutation.completed != true {
            latestItem = try await client.confirmTodayTodo(day: mutation.day, id: mutation.todoId)
        }
        if let completed = mutation.completed {
            latestItem = try await client.toggleTodayTodo(day: mutation.day, id: mutation.todoId, completed: completed)
        }
        return latestItem
    }

    private func sendReadingFeedback(_ feedback: PendingReadingFeedback, via client: AgentClient) async throws {
        let stub = InterestReadingItem(
            id: feedback.itemId,
            day: feedback.day,
            title: feedback.title,
            source: "",
            url: feedback.url,
            hook: "",
            reason: "",
            topicSlug: feedback.topicSlug,
            opened: feedback.opened
        )
        if feedback.opened && !feedback.dismissed {
            try await client.recordInterestReadingFeedback(item: stub, action: .opened)
        }
        if feedback.dismissed {
            try await client.recordInterestReadingFeedback(item: stub, action: .dismissed)
        }
    }

    private func reconcileServerTodo(_ updated: TodayTodoItem) {
        let targetDay = updated.day.isEmpty ? day : updated.day
        guard pendingTodoMutations[updated.id] == nil else { return }
        if let idx = todos.firstIndex(where: { $0.id == updated.id }) {
            todos[idx] = updated
            sortTodosInPlace()
            syncCurrentEditionTodos()
            persistFeedToDisk()
        } else if let cached = editionCache[targetDay],
                  let idx = cached.todos.firstIndex(where: { $0.id == updated.id }) {
            var updatedTodos = cached.todos
            updatedTodos[idx] = updated
            updatedTodos = Self.sortedTodos(updatedTodos)
            setCachedEdition(TodayEdition(
                day: cached.day,
                briefingMarkdown: cached.briefingMarkdown,
                briefingGeneratedAt: cached.briefingGeneratedAt,
                todosUpdatedAt: cached.todosUpdatedAt,
                updatedAt: cached.updatedAt,
                reading: cached.reading,
                todos: updatedTodos,
                todosGenerating: cached.todosGenerating,
                availableDays: cached.availableDays
            ), for: targetDay)
        }
    }

    private func overlayPendingEdition(_ edition: TodayEdition) -> TodayEdition {
        let overlaidTodos = overlayPendingTodos(edition.todos, day: edition.day)
        let overlaidItems = overlayPendingReading(edition.reading.items)
        let overlaidFeed = InterestReadingFeed(
            day: edition.reading.day,
            status: edition.reading.status,
            generatedAt: edition.reading.generatedAt,
            items: overlaidItems,
            generating: edition.reading.generating
        )
        return TodayEdition(
            day: edition.day,
            briefingMarkdown: edition.briefingMarkdown,
            briefingGeneratedAt: edition.briefingGeneratedAt,
            todosUpdatedAt: edition.todosUpdatedAt,
            updatedAt: edition.updatedAt,
            reading: overlaidFeed,
            todos: overlaidTodos,
            todosGenerating: edition.todosGenerating,
            availableDays: edition.availableDays,
            editionSummaries: edition.editionSummaries
        )
    }

    private func overlayPendingTodos(_ source: [TodayTodoItem], day targetDay: String) -> [TodayTodoItem] {
        guard !pendingTodoMutations.isEmpty else { return Self.sortedTodos(source) }
        var result: [TodayTodoItem] = []
        result.reserveCapacity(source.count)
        for var item in source {
            // Match by globally unique todoId so offline mutations queued under an earlier day
            // still overlay cleanly after the Mac rolls the item forward into today.
            if let pending = pendingTodoMutations[item.id] {
                if pending.dismiss { continue }
                if pending.renew {
                    item.carriedDays = 0
                    item.completionHint = ""
                    item.status = .confirmed
                }
                if let completed = pending.completed {
                    item.completed = completed
                    if completed {
                        item.completionHint = ""
                    }
                }
                if pending.confirm || pending.delegate || pending.completed == true {
                    item.status = .confirmed
                }
            }
            result.append(item)
        }
        return Self.sortedTodos(result)
    }

    private func overlayPendingReading(_ source: [InterestReadingItem]) -> [InterestReadingItem] {
        source
            .filter { item in
                if locallyDismissedIDs.contains(item.id) { return false }
                if pendingReadingFeedback[item.id]?.dismissed == true { return false }
                return true
            }
            .map { item in
                var copy = item
                if locallyOpenedIDs.contains(copy.id) || pendingReadingFeedback[copy.id]?.opened == true {
                    copy.opened = true
                }
                return copy
            }
    }

    private static func isAuthenticationError(_ error: Error) -> Bool {
        if case let AgentClientError.http(status, _, _, _) = error {
            return status == 401 || status == 403
        }
        return false
    }

    private static func isPermanentMutationRejection(_ error: Error) -> Bool {
        if case let AgentClientError.http(status, _, _, _) = error {
            return status == 400 || status == 404 || status == 410 || status == 422
        }
        return false
    }

    private static func sortedTodos(_ source: [TodayTodoItem]) -> [TodayTodoItem] {
        // Stable partition: keep active items ahead of completed items without jumping rows on delegation.
        var copy = source
        copy.sort { lhs, rhs in
            if lhs.completed != rhs.completed {
                return !lhs.completed && rhs.completed
            }
            if lhs.category != rhs.category {
                return lhs.category == .work
            }
            return false
        }
        return copy
    }

    private func sortTodosInPlace() {
        todos = Self.sortedTodos(todos)
    }

    private func syncCurrentEditionTodos() {
        guard let cur = currentEdition else { return }
        let updated = TodayEdition(
            day: cur.day,
            briefingMarkdown: cur.briefingMarkdown,
            briefingGeneratedAt: cur.briefingGeneratedAt,
            todosUpdatedAt: cur.todosUpdatedAt,
            updatedAt: cur.updatedAt,
            reading: cur.reading,
            todos: todos,
            todosGenerating: isTodosGenerating,
            availableDays: cur.availableDays,
            editionSummaries: cur.editionSummaries
        )
        currentEdition = updated
        if !updated.day.isEmpty {
            setCachedEdition(updated, for: updated.day)
        }
    }

    private func syncCurrentEditionReading() {
        guard let cur = currentEdition else { return }
        let updatedFeed = InterestReadingFeed(
            day: cur.reading.day,
            status: items.isEmpty && cur.reading.status == "ready" ? "empty" : cur.reading.status,
            generatedAt: cur.reading.generatedAt,
            items: items,
            generating: cur.reading.generating
        )
        let updated = TodayEdition(
            day: cur.day,
            briefingMarkdown: cur.briefingMarkdown,
            briefingGeneratedAt: cur.briefingGeneratedAt,
            todosUpdatedAt: cur.todosUpdatedAt,
            updatedAt: cur.updatedAt,
            reading: updatedFeed,
            todos: cur.todos,
            todosGenerating: cur.todosGenerating,
            availableDays: cur.availableDays,
            editionSummaries: cur.editionSummaries
        )
        currentEdition = updated
        if !updated.day.isEmpty {
            setCachedEdition(updated, for: updated.day)
        }
    }

    private static func todayISOString() -> String {
        isoDayFormatter.string(from: Date())
    }

    // MARK: - Private helpers

    private func setEditionSummaries(_ summaries: [TodayEditionSummary]) {
        guard editionSummaries != summaries else { return }
        editionSummaries = summaries
        editionSummaryByDay = Dictionary(summaries.map { ($0.day, $0) }, uniquingKeysWith: { _, latest in latest })
    }

    private func applyEdition(_ edition: TodayEdition, persist: Bool = true) {
        let wasViewingLatest = isViewingLatestDay
        let resolved = overlayPendingEdition(edition)
        var stateChanged = false
        if currentEdition != resolved {
            currentEdition = resolved
            stateChanged = true
        }
        if todos != resolved.todos {
            todos = resolved.todos
            stateChanged = true
        }
        if isTodosGenerating != resolved.todosGenerating {
            isTodosGenerating = resolved.todosGenerating
            stateChanged = true
        }
        if !resolved.editionSummaries.isEmpty {
            if editionSummaries != resolved.editionSummaries {
                setEditionSummaries(resolved.editionSummaries)
                stateChanged = true
            }
        }
        let nextAvailableDays: [String]?
        if !resolved.availableDays.isEmpty {
            nextAvailableDays = resolved.availableDays
        } else if !resolved.editionSummaries.isEmpty {
            nextAvailableDays = resolved.editionSummaries.map(\.day)
        } else if !resolved.day.isEmpty, !availableDays.contains(resolved.day) {
            nextAvailableDays = [resolved.day]
        } else {
            nextAvailableDays = nil
        }
        if let nextAvailableDays, availableDays != nextAvailableDays {
            availableDays = nextAvailableDays
            stateChanged = true
        }
        if !resolved.day.isEmpty {
            if editionCache[resolved.day] != resolved {
                setCachedEdition(resolved, for: resolved.day)
                stateChanged = true
            }
            if persist {
                editionFetchedAt[resolved.day] = Date()
            }
            if selectedDay.isEmpty || (wasViewingLatest && resolved.day >= selectedDay) {
                if selectedDay != resolved.day {
                    selectedDay = resolved.day
                    stateChanged = true
                }
            }
        }
        applyFeed(resolved.reading, persist: persist, onlyPersistIfChanged: !stateChanged)
        if !resolved.day.isEmpty {
            prefetchAdjacentDays(around: resolved.day)
        }
    }

    private func fetchLegacySummariesInBackground(using client: AgentClient, owner: Int) {
        summariesFallbackTask?.cancel()
        summariesFallbackTask = Task(priority: .utility) { @MainActor [weak self] in
            guard let self, self.revision == owner else { return }
            defer {
                if self.revision == owner {
                    self.summariesFallbackTask = nil
                }
            }
            guard let summaries = try? await client.todayEditions(limit: 30),
                  !Task.isCancelled,
                  self.revision == owner,
                  !summaries.isEmpty else { return }
            self.setEditionSummaries(summaries)
            let nextDays = summaries.map(\.day)
            if self.availableDays != nextDays {
                self.availableDays = nextDays
            }
            self.persistFeedToDisk()
        }
    }

    private func applyFeed(_ next: InterestReadingFeed, persist: Bool = true, onlyPersistIfChanged: Bool = false) {
        var feedChanged = false
        if feed != next {
            feed = next
            feedChanged = true
        }
        if !hasLoaded {
            hasLoaded = true
            feedChanged = true
        }
        let visible = overlayPendingReading(next.items)
        if items != visible {
            items = visible
            feedChanged = true
        }
        if let cur = currentEdition, cur.day == next.day || cur.day.isEmpty {
            let updatedFeed = InterestReadingFeed(
                day: next.day,
                status: next.status,
                generatedAt: next.generatedAt,
                items: visible,
                generating: next.generating
            )
            let updatedEdition = TodayEdition(
                day: cur.day.isEmpty ? next.day : cur.day,
                briefingMarkdown: cur.briefingMarkdown,
                briefingGeneratedAt: cur.briefingGeneratedAt,
                todosUpdatedAt: cur.todosUpdatedAt,
                updatedAt: cur.updatedAt,
                reading: updatedFeed,
                todos: cur.todos,
                todosGenerating: isTodosGenerating,
                availableDays: cur.availableDays,
                editionSummaries: cur.editionSummaries
            )
            if currentEdition != updatedEdition {
                currentEdition = updatedEdition
                feedChanged = true
            }
            if !updatedEdition.day.isEmpty, editionCache[updatedEdition.day] != updatedEdition {
                setCachedEdition(updatedEdition, for: updatedEdition.day)
                feedChanged = true
            }
        }
        if persist && (!onlyPersistIfChanged || feedChanged) {
            persistFeedToDisk()
        }
        prefetchImages(for: visible)
    }

    /// Quietly warms immediate neighbor editions after a brief settle delay on the low-priority
    /// background lane so horizontal day swiping is instant without contending with active fetches.
    private func prefetchAdjacentDays(around centerDay: String) {
        guard let client, let idx = availableDays.firstIndex(of: centerDay) else { return }
        var candidates: [String] = []
        if idx + 1 < availableDays.count { candidates.append(availableDays[idx + 1]) }
        if idx - 1 >= 0 { candidates.append(availableDays[idx - 1]) }
        let missing = candidates.filter { editionCache[$0] == nil && inFlightDayTasks[$0] == nil }
        guard !missing.isEmpty else { return }

        let owner = revision
        deferredPrefetchTask?.cancel()
        deferredPrefetchTask = Task(priority: .utility) { @MainActor [weak self] in
            try? await Task.sleep(for: .milliseconds(600))
            guard let self, !Task.isCancelled, self.revision == owner, self.client != nil else { return }
            await self.waitUntilVerticalScrollIdle()
            guard !Task.isCancelled, self.revision == owner, self.client != nil else { return }
            self.deferredPrefetchTask = nil
            for targetDay in missing {
                if self.editionCache[targetDay] != nil || self.inFlightDayTasks[targetDay] != nil {
                    continue
                }
                let task = Task<TodayEdition?, Never>(priority: .utility) { @MainActor [weak self] in
                    defer { self?.inFlightDayTasks.removeValue(forKey: targetDay) }
                    guard let self, self.revision == owner else { return nil }
                    guard let fetched = try? await client.todayEdition(day: targetDay, prefetch: true),
                          self.revision == owner else { return nil }
                    // Wait until any active vertical scroll settles before mounting an offscreen neighbor page.
                    await self.waitUntilVerticalScrollIdle()
                    guard !Task.isCancelled, self.revision == owner else { return nil }
                    let resolved = self.overlayPendingEdition(fetched)
                    self.setCachedEdition(resolved, for: targetDay)
                    self.editionFetchedAt[targetDay] = Date()
                    self.prefetchImages(for: resolved.reading.items)
                    self.persistFeedToDisk()
                    return fetched
                }
                self.inFlightDayTasks[targetDay] = task
            }
        }
    }

    private func scheduleGenerationPoll(owner: Int) {
        pollTask?.cancel()
        pollTask = Task { @MainActor [weak self] in
            for _ in 0..<45 {
                try? await Task.sleep(for: .seconds(4))
                guard let self, !Task.isCancelled, self.revision == owner, let client = self.client else { return }
                do {
                    let targetDay = self.selectedDay.isEmpty ? nil : self.selectedDay
                    if let edition = try? await client.todayEdition(day: targetDay) {
                        guard self.revision == owner else { return }
                        self.applyEdition(edition)
                        self.refreshedAt = Date()
                        if !edition.reading.generating && !edition.todosGenerating {
                            return
                        }
                    } else {
                        let fetched = try await client.interestReadingFeed(day: targetDay)
                        guard self.revision == owner else { return }
                        self.applyFeed(fetched)
                        self.refreshedAt = Date()
                        if !fetched.generating {
                            return
                        }
                    }
                } catch {
                    return
                }
            }
        }
    }

    private func prefetchImages(for list: [InterestReadingItem]) {
        guard let client, let dir = scopeDirectory else { return }
        let owner = revision
        let retryDelay = imageRetryDelay
        let imagesDir = dir.appendingPathComponent("images", isDirectory: true)
        for item in list {
            guard let filename = item.imageFile, !filename.isEmpty, !item.imageIsTitleCard else { continue }
            if let existingURL = localImageURLs[filename] {
                if visionTitleCardFlags[filename] == nil {
                    classifyTitleCardAsync(filename: filename, fileURL: existingURL, owner: owner)
                }
                continue
            }
            guard !inFlightImages.contains(filename) else { continue }
            inFlightImages.insert(filename)
            let fileURL = imagesDir.appendingPathComponent(filename)
            Task(priority: .utility) { @MainActor [weak self] in
                defer {
                    if self?.revision == owner {
                        self?.inFlightImages.remove(filename)
                    }
                }
                let fileExists: Bool = await Task.detached(priority: .background) {
                    FileManager.default.fileExists(atPath: fileURL.path)
                }.value
                guard let self, self.revision == owner else { return }
                if fileExists {
                    await self.waitUntilVerticalScrollIdle()
                    guard !Task.isCancelled, self.revision == owner else { return }
                    let isTC = await Task.detached(priority: .background) {
                        await VisionTitleCardClassifier.shared.classify(at: fileURL)
                    }.value
                    guard self.revision == owner else { return }
                    self.publishCoverImageState(filename: filename, fileURL: fileURL, isTitleCard: isTC)
                    return
                }
                var downloaded: Data?
                for attempt in 0..<2 {
                    do {
                        let data = try await client.interestReadingImage(filename: filename)
                        guard self.revision == owner else { return }
                        if !data.isEmpty {
                            downloaded = data
                            break
                        }
                    } catch is CancellationError {
                        return
                    } catch let AgentClientError.http(status, _, _, _) where status == 401 || status == 403 || status == 404 {
                        return
                    } catch {
                        if attempt == 0 {
                            try? await Task.sleep(for: retryDelay)
                            guard !Task.isCancelled, self.revision == owner else { return }
                        }
                    }
                }
                guard let data = downloaded, self.revision == owner else { return }
                let wrote: Bool = await Task.detached(priority: .background) {
                    do {
                        try FileManager.default.createDirectory(at: imagesDir, withIntermediateDirectories: true)
                        try data.write(to: fileURL, options: .atomic)
                        return true
                    } catch {
                        return false
                    }
                }.value
                guard wrote, self.revision == owner else { return }
                await self.waitUntilVerticalScrollIdle()
                guard !Task.isCancelled, self.revision == owner else { return }
                let isTitleCard = await Task.detached(priority: .background) {
                    await VisionTitleCardClassifier.shared.classify(at: fileURL)
                }.value
                guard self.revision == owner else { return }
                // Publish into the single filename's CoverImageSlot only after Vision verdict settles.
                self.publishCoverImageState(filename: filename, fileURL: fileURL, isTitleCard: isTitleCard)
            }
        }
    }

    private func classifyTitleCardAsync(filename: String, fileURL: URL, owner: Int) {
        Task.detached(priority: .background) {
            let isTitleCard = await VisionTitleCardClassifier.shared.classify(at: fileURL)
            await MainActor.run { [weak self] in
                guard let self, self.revision == owner else { return }
                self.publishCoverImageState(filename: filename, fileURL: fileURL, isTitleCard: isTitleCard)
            }
        }
    }

    nonisolated private static func loadOrClassifyTitleCard(at fileURL: URL) -> Bool {
        let flagURL = fileURL.appendingPathExtension("tc")
        if let saved = try? String(contentsOf: flagURL, encoding: .utf8) {
            let trimmed = saved.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed == "1" { return true }
            if trimmed == "0" { return false }
        }
        let isTitleCard = Self.detectTitleCardWithVision(at: fileURL)
        try? (isTitleCard ? "1" : "0").write(to: flagURL, atomically: true, encoding: .utf8)
        return isTitleCard
    }

    /// Dayflow-grade Vision OCR title-card detector: images whose recognized text covers >= 3% of
    /// image area are auto-generated text share cards; preferring the native Serif poster looks much cleaner.
    /// Always downsamples to <= 512px before Vision OCR so multi-megapixel covers never allocate huge
    /// RGBA pixel buffers or starve display compositing during active scrolling.
    nonisolated private static func detectTitleCardWithVision(at url: URL) -> Bool {
        let sourceOptions: [CFString: Any] = [
            kCGImageSourceShouldCache: false,
        ]
        guard let source = CGImageSourceCreateWithURL(url as CFURL, sourceOptions as CFDictionary) else {
            return false
        }
        let thumbOptions: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceShouldCacheImmediately: false,
            kCGImageSourceThumbnailMaxPixelSize: 512,
        ]
        guard let cgImage = CGImageSourceCreateThumbnailAtIndex(source, 0, thumbOptions as CFDictionary)
                ?? CGImageSourceCreateImageAtIndex(source, 0, nil) else {
            return false
        }
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .fast
        request.usesLanguageCorrection = false
        let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
        do {
            try handler.perform([request])
        } catch {
            return false
        }
        guard let observations = request.results, !observations.isEmpty else {
            return false
        }
        var totalArea: CGFloat = 0
        for obs in observations where obs.confidence >= 0.4 {
            let box = obs.boundingBox
            totalArea += max(0, box.width) * max(0, box.height)
        }
        return totalArea >= 0.03
    }

    private func hydrateFromDisk(dir: URL) {
        hydratePendingMutations(from: dir)
        let imagesDir = dir.appendingPathComponent("images", isDirectory: true)
        let multiCacheURL = dir.appendingPathComponent("today-cache.json")
        if let rawCache = try? Data(contentsOf: multiCacheURL),
           let savedCache = try? JSONDecoder().decode(PersistedTodayCache.self, from: rawCache),
           !savedCache.editions.isEmpty {
            if !savedCache.editionSummaries.isEmpty {
                setEditionSummaries(savedCache.editionSummaries)
            }
            for rawEd in savedCache.editions where !rawEd.day.isEmpty {
                let resolved = overlayPendingEdition(rawEd)
                setCachedEdition(resolved, for: resolved.day)
                hydrateCachedImages(for: resolved.reading.items, in: imagesDir)
            }
            let primaryDay = !savedCache.latestDay.isEmpty ? savedCache.latestDay : (savedCache.editions.first?.day ?? "")
            if let primary = editionCache[primaryDay] ?? savedCache.editions.first.map(overlayPendingEdition) {
                currentEdition = primary
                selectedDay = primary.day
                if !primary.availableDays.isEmpty {
                    availableDays = primary.availableDays
                } else if !editionSummaries.isEmpty {
                    availableDays = editionSummaries.map(\.day)
                }
                feed = primary.reading
                items = primary.reading.items
                todos = primary.todos
                isTodosGenerating = false
                hasLoaded = !primary.reading.items.isEmpty || !primary.todos.isEmpty || (primary.briefingMarkdown?.isEmpty == false)
                return
            }
        }
        let editionURL = dir.appendingPathComponent("today-edition.json")
        if let rawEd = try? Data(contentsOf: editionURL),
           let savedEd = try? JSONDecoder().decode(TodayEdition.self, from: rawEd) {
            let resolvedEd = overlayPendingEdition(savedEd)
            hydrateCachedImages(for: resolvedEd.reading.items, in: imagesDir)
            currentEdition = resolvedEd
            if !resolvedEd.day.isEmpty {
                selectedDay = resolvedEd.day
                setCachedEdition(resolvedEd, for: resolvedEd.day)
            }
            if !resolvedEd.editionSummaries.isEmpty {
                setEditionSummaries(resolvedEd.editionSummaries)
            }
            availableDays = resolvedEd.availableDays
            feed = resolvedEd.reading
            items = resolvedEd.reading.items
            todos = resolvedEd.todos
            isTodosGenerating = false
            hasLoaded = !resolvedEd.reading.items.isEmpty || !resolvedEd.todos.isEmpty || (resolvedEd.briefingMarkdown?.isEmpty == false)
            return
        }
        let feedURL = dir.appendingPathComponent("feed.json")
        guard let raw = try? Data(contentsOf: feedURL),
              let saved = try? JSONDecoder().decode(InterestReadingFeed.self, from: raw) else {
            return
        }
        let visibleItems = overlayPendingReading(saved.items)
        hydrateCachedImages(for: visibleItems, in: imagesDir)
        feed = InterestReadingFeed(
            day: saved.day,
            status: saved.status,
            generatedAt: saved.generatedAt,
            items: visibleItems,
            generating: false
        )
        items = visibleItems
        hasLoaded = !visibleItems.isEmpty
    }

    private func hydratePendingMutations(from dir: URL) {
        let outboxURL = dir.appendingPathComponent("pending-mutations.json")
        guard let raw = try? Data(contentsOf: outboxURL),
              let envelope = try? JSONDecoder().decode(PendingMutationsEnvelope.self, from: raw) else {
            return
        }
        var maxSeq = max(UInt64(1), envelope.nextSequence)
        for todo in envelope.todos {
            if let existing = pendingTodoMutations[todo.todoId], existing.sequence > todo.sequence {
                continue
            }
            pendingTodoMutations[todo.todoId] = todo
            maxSeq = max(maxSeq, todo.sequence &+ 1)
        }
        for reading in envelope.reading {
            pendingReadingFeedback[reading.itemId] = reading
            if reading.opened { locallyOpenedIDs.insert(reading.itemId) }
            if reading.dismissed { locallyDismissedIDs.insert(reading.itemId) }
            maxSeq = max(maxSeq, reading.sequence &+ 1)
        }
        mutationSequence = maxSeq
        if !pendingTodoMutations.isEmpty {
            hasDeferredTodoSync = true
        }
        updatePendingSyncMetrics()
    }

    private func hydrateCachedImages(for readingItems: [InterestReadingItem], in imagesDir: URL) {
        for item in readingItems {
            guard let fn = item.imageFile, !fn.isEmpty else { continue }
            let path = imagesDir.appendingPathComponent(fn)
            if FileManager.default.fileExists(atPath: path.path) {
                localImageURLs[fn] = path
                let flagPath = path.appendingPathExtension("tc")
                if let savedFlag = try? String(contentsOf: flagPath, encoding: .utf8) {
                    let isTC = (savedFlag.trimmingCharacters(in: .whitespacesAndNewlines) == "1")
                    publishCoverImageState(filename: fn, fileURL: path, isTitleCard: isTC)
                } else {
                    publishCoverImageState(filename: fn, fileURL: path, isTitleCard: false)
                }
            }
        }
    }

    /// Writes the compact pending-mutation outbox immediately (no debounce delay) so offline
    /// confirmations, checkmarks, and dismissals survive immediate app suspension or termination.
    private func persistOutboxToDisk() {
        guard let dir = scopeDirectory else { return }
        let outboxURL = dir.appendingPathComponent("pending-mutations.json")
        let todosSnapshot = Array(pendingTodoMutations.values).sorted { $0.sequence < $1.sequence }
        let readingSnapshot = Array(pendingReadingFeedback.values).sorted { $0.sequence < $1.sequence }
        let nextSeq = mutationSequence
        let queue = diskQueue
        if todosSnapshot.isEmpty && readingSnapshot.isEmpty {
            queue.async {
                try? FileManager.default.removeItem(at: outboxURL)
            }
            return
        }
        let envelope = PendingMutationsEnvelope(
            version: 1,
            nextSequence: nextSeq,
            todos: todosSnapshot,
            reading: readingSnapshot
        )
        guard let encoded = try? JSONEncoder().encode(envelope) else { return }
        queue.async {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            #if os(iOS)
            try? encoded.write(to: outboxURL, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
            #else
            try? encoded.write(to: outboxURL, options: .atomic)
            #endif
        }
    }

    private func persistFeedToDisk(immediate: Bool = false) {
        guard let dir = scopeDirectory else { return }
        let owner = revision
        let snapshot = InterestReadingFeed(
            day: feed.day,
            status: items.isEmpty && feed.status == "ready" ? "empty" : feed.status,
            generatedAt: feed.generatedAt,
            items: items,
            generating: false
        )
        let resolvedAvailableDays = availableDays.isEmpty ? (currentEdition?.availableDays ?? []) : availableDays
        let editionSnap: TodayEdition? = {
            guard isViewingLatestDay, let cur = currentEdition else { return nil }
            return TodayEdition(
                day: cur.day,
                briefingMarkdown: cur.briefingMarkdown,
                briefingGeneratedAt: cur.briefingGeneratedAt,
                todosUpdatedAt: cur.todosUpdatedAt,
                updatedAt: cur.updatedAt,
                reading: snapshot,
                todos: todos,
                todosGenerating: false,
                availableDays: resolvedAvailableDays,
                editionSummaries: editionSummaries
            )
        }()
        let multiCacheSnap: PersistedTodayCache? = {
            var merged = editionCache
            if let editionSnap, !editionSnap.day.isEmpty {
                merged[editionSnap.day] = editionSnap
            }
            let recentEditions = merged.values
                .filter { !$0.day.isEmpty }
                .sorted { $0.day > $1.day }
                .prefix(Self.maxPersistedEditions)
                .map { ed in
                    TodayEdition(
                        day: ed.day,
                        briefingMarkdown: ed.briefingMarkdown,
                        briefingGeneratedAt: ed.briefingGeneratedAt,
                        todosUpdatedAt: ed.todosUpdatedAt,
                        updatedAt: ed.updatedAt,
                        reading: InterestReadingFeed(
                            day: ed.reading.day,
                            status: ed.reading.status,
                            generatedAt: ed.reading.generatedAt,
                            items: ed.reading.items,
                            generating: false
                        ),
                        todos: ed.todos,
                        todosGenerating: false,
                        availableDays: resolvedAvailableDays.isEmpty ? ed.availableDays : resolvedAvailableDays
                    )
                }
            guard !recentEditions.isEmpty else { return nil }
            let latestDay = resolvedAvailableDays.first ?? editionSnap?.day ?? recentEditions.first?.day ?? ""
            return PersistedTodayCache(
                version: 1,
                latestDay: latestDay,
                editionSummaries: editionSummaries,
                editions: recentEditions
            )
        }()
        let queue = diskQueue
        let writeBlock: @Sendable () -> Void = {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            let encoder = JSONEncoder()
            #if os(iOS)
            let writeOptions: Data.WritingOptions = [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
            #else
            let writeOptions: Data.WritingOptions = .atomic
            #endif
            let feedURL = dir.appendingPathComponent("feed.json")
            if let data = try? encoder.encode(snapshot) {
                try? data.write(to: feedURL, options: writeOptions)
            }
            if let editionSnap {
                let editionURL = dir.appendingPathComponent("today-edition.json")
                if let data = try? encoder.encode(editionSnap) {
                    try? data.write(to: editionURL, options: writeOptions)
                }
            }
            if let multiCacheSnap {
                let cacheURL = dir.appendingPathComponent("today-cache.json")
                if let data = try? encoder.encode(multiCacheSnap) {
                    try? data.write(to: cacheURL, options: writeOptions)
                }
            }
        }
        persistTask?.cancel()
        persistTask = nil
        if immediate {
            queue.async(execute: writeBlock)
            return
        }
        persistTask = Task(priority: .utility) { @MainActor [weak self] in
            try? await Task.sleep(for: .milliseconds(120))
            guard let self, !Task.isCancelled, self.revision == owner else { return }
            queue.async(execute: writeBlock)
        }
    }
}
