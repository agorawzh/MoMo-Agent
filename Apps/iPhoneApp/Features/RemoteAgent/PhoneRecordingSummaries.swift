import Foundation
import Observation
import MoMoAgentClient
import MoMoArchive
import MoMoContracts

/// A phone outbox/cache only. Accepted jobs run to completion on Mac without a phone connection.
@MainActor @Observable
final class PhoneRecordingSummaries {
    private(set) var failure: String?
    @ObservationIgnored var onChanged: (() -> Void)?
    @ObservationIgnored var onAuthenticationRequired: ((Error) -> Void)?
    @ObservationIgnored var onLinkFailure: ((Error) -> Void)?
    @ObservationIgnored private let archive: ArchiveStore
    @ObservationIgnored private let client: AgentClient
    @ObservationIgnored private let file: URL
    @ObservationIgnored private let expectedLibraryID: UUID
    @ObservationIgnored private let expectedConnection: AgentConnection
    @ObservationIgnored private let diskWriter = SummaryDiskWriter()
    @ObservationIgnored private var persistGeneration: UInt64 = 0
    private var saved: State
    @ObservationIgnored private var hydrated = true
    @ObservationIgnored private var hydrateTask: Task<Void, Error>?
    @ObservationIgnored private var hydrationError: Error?
    @ObservationIgnored private var polling: Task<Void, Never>?
    @ObservationIgnored private var inFlight: Task<Void, Never>?
    @ObservationIgnored private var active = false
    @ObservationIgnored private var lastValidatedToken: ArchiveStore.TimelineRevisionToken?
    @ObservationIgnored private var lastValidatedRevisions: Set<String> = []
    @ObservationIgnored private var idlePollStreak = 0
    @ObservationIgnored private var pollAfter: [String: Date] = [:]
    @ObservationIgnored private var lastHoldRead: [String: Date] = [:]
    nonisolated private static let terminalStates: Set<String> = ["done", "needs_review", "superseded"]

    nonisolated private static func isTerminal(_ state: String?) -> Bool {
        guard let state else { return false }
        return terminalStates.contains(state)
    }

    private struct Item: Codable, Sendable {
        let windowID: TimelineWindowID
        var window: TimelineWindow?
        var receipt: RemoteSummaryReceipt?
        var userRequested: Bool
        let strippedLegacyWindow: Bool

        init(window: TimelineWindow, receipt: RemoteSummaryReceipt? = nil) {
            self.windowID = window.id
            self.window = PhoneRecordingSummaries.isTerminal(receipt?.state) ? nil : window
            self.receipt = receipt
            self.userRequested = true
            self.strippedLegacyWindow = false
        }

        private enum CodingKeys: String, CodingKey {
            case windowID, window, receipt, userRequested
        }

        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            let decodedReceipt = try container.decodeIfPresent(RemoteSummaryReceipt.self, forKey: .receipt)
            let decodedWindow = try container.decodeIfPresent(TimelineWindow.self, forKey: .window)
            if let explicitID = try container.decodeIfPresent(TimelineWindowID.self, forKey: .windowID) {
                self.windowID = explicitID
            } else if let decodedWindow {
                self.windowID = decodedWindow.id
            } else {
                throw DecodingError.keyNotFound(
                    CodingKeys.windowID,
                    DecodingError.Context(codingPath: container.codingPath, debugDescription: "Missing windowID and window")
                )
            }
            self.userRequested = try container.decodeIfPresent(Bool.self, forKey: .userRequested) ?? false
            self.receipt = decodedReceipt
            let terminal = PhoneRecordingSummaries.isTerminal(decodedReceipt?.state)
            self.window = terminal ? nil : decodedWindow
            self.strippedLegacyWindow = terminal && decodedWindow != nil
        }
    }
    private struct State: Codable, Sendable {
        let libraryID: UUID
        let connection: AgentConnection
        var items: [String: Item] = [:]
    }
    private actor SummaryDiskWriter {
        func write(_ state: State, to url: URL) throws {
            let data = try JSONEncoder().encode(state)
            try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        }
    }
    private var hasActiveItems: Bool {
        saved.items.values.contains { $0.window != nil && !Self.isTerminal($0.receipt?.state) }
    }
    init(directory: URL, archive: ArchiveStore, connection: AgentConnection, client: AgentClient, deferDiskLoad: Bool = false) throws {
        self.archive = archive; self.client = client
        self.expectedLibraryID = archive.libraryInstanceID
        self.expectedConnection = connection
        file = directory.appendingPathComponent("recording-summaries.json")
        if FileManager.default.fileExists(atPath: file.path) {
            if deferDiskLoad {
                saved = State(libraryID: archive.libraryInstanceID, connection: connection)
                hydrated = false
                startDeferredHydration()
            } else {
                let rawData = try Data(contentsOf: file)
                saved = try JSONDecoder().decode(State.self, from: rawData)
                guard saved.libraryID == archive.libraryInstanceID, saved.connection.hasSameIdentity(as: connection) else {
                    throw PhoneContextSync.SyncError.identity
                }
                // Compact legacy multi-MB files ONLY when terminal items actually had TimelineWindow payloads stripped.
                if saved.items.values.contains(where: \.strippedLegacyWindow) {
                    let compacted = saved
                    let writer = diskWriter
                    let targetFile = file
                    Task.detached(priority: .utility) {
                        try? await writer.write(compacted, to: targetFile)
                    }
                }
            }
        } else { saved = State(libraryID: archive.libraryInstanceID, connection: connection) }
    }

    private func startDeferredHydration() {
        guard !hydrated, hydrateTask == nil else { return }
        let targetFile = file
        let expectedLibraryID = self.expectedLibraryID
        let expectedConnection = self.expectedConnection
        let writer = diskWriter
        hydrateTask = Task { [weak self] in
            do {
                let decoded = try await Task.detached(priority: .utility) { () throws -> State in
                    let rawData = try Data(contentsOf: targetFile)
                    let state = try JSONDecoder().decode(State.self, from: rawData)
                    guard state.libraryID == expectedLibraryID,
                          state.connection.hasSameIdentity(as: expectedConnection) else {
                        throw PhoneContextSync.SyncError.identity
                    }
                    if state.items.values.contains(where: \.strippedLegacyWindow) {
                        try? await writer.write(state, to: targetFile)
                    }
                    return state
                }.value
                guard let self else { return }
                var merged = decoded
                for (revision, item) in self.saved.items {
                    merged.items[revision] = item
                }
                self.saved = merged
                self.hydrated = true
                self.hydrationError = nil
                self.hydrateTask = nil
                self.onChanged?()
                if self.active, self.hasActiveItems {
                    self.refresh()
                }
            } catch {
                guard let self else { return }
                self.hydrateTask = nil
                if case PhoneContextSync.SyncError.identity = error {
                    self.hydrationError = error
                } else if error is DecodingError {
                    self.hydrationError = error
                }
                self.failure = String(localized: "录音总结缓存暂时无法读取，原数据已保留。")
                throw error
            }
        }
    }

    func ensureHydrated() async throws {
        if hydrated { return }
        if let hydrationError { throw hydrationError }
        if hydrateTask == nil { startDeferredHydration() }
        if let hydrateTask {
            try await hydrateTask.value
        }
        if let hydrationError { throw hydrationError }
    }

    func waitingMessage(for revision: String) -> String? {
        guard let receipt = saved.items[revision]?.receipt, !Self.isTerminal(receipt.state) else { return nil }
        switch receipt.error {
        case "quota": return String(localized: "模型额度已用完，恢复后会继续生成总结。")
        case "auth": return String(localized: "模型授权已失效，在 Mac 上重新验证后会继续生成总结。")
        case "rate_limit", "unavailable": return String(localized: "模型服务暂时不可用，稍后会继续生成总结。")
        default: return nil
        }
    }

    func cachedSummaries(for revisions: [String]) -> [String: String] {
        var result: [String: String] = [:]
        for revision in revisions {
            if let receipt = saved.items[revision]?.receipt,
               receipt.state == "done",
               let text = receipt.text, !text.isEmpty {
                result[revision] = text
            }
        }
        return result
    }

    func loadCompletedSummaries(for windows: [TimelineWindow]) async throws {
        try await ensureHydrated()
        let completed = Set(saved.items.compactMap { $0.value.receipt?.state == "done" ? $0.key : nil })
        let missing = await Task.detached(priority: .utility) {
            windows.compactMap { window -> (TimelineWindow, String, String)? in
                guard window.canSummarize else { return nil }
                let revision = window.summaryRevision
                guard !completed.contains(revision) else { return nil }
                return (window, revision, ContentHash.sha256(Data(window.text.utf8)))
            }
        }.value
        guard !missing.isEmpty else { return }
        for start in stride(from: 0, to: missing.count, by: 256) {
            try Task.checkCancellation()
            let batch = missing[start..<min(start + 256, missing.count)]
            let revisions = Dictionary(batch.map { ($0.1, $0.2) }, uniquingKeysWith: { first, _ in first })
            let results = try await client.completedRecordingSummaries(libraryID: saved.libraryID, revisions: revisions)
            try Task.checkCancellation()
            guard !results.isEmpty else { continue }
            var updated = saved
            for (window, revision, fingerprint) in batch {
                guard let match = results[fingerprint], !match.text.isEmpty else { continue }
                let receipt = RemoteSummaryReceipt(id: match.id, revision: revision, text: match.text)
                updated.items[revision] = Item(window: window, receipt: receipt)
            }
            try await commitAsync(updated)
            onChanged?()
        }
    }

    func summaries(for windows: [TimelineWindow]) async throws -> [String: String] {
        try await ensureHydrated()
        let eligible = windows.filter(\.canSummarize)
        guard !eligible.isEmpty else { return [:] }
        let valid = try await archive.validTimelineSummaryRevisions(eligible)
        let revisionsByWindow: [(window: TimelineWindow, revision: String)] = await Task.detached(priority: .utility) {
            eligible.map { ($0, $0.summaryRevision) }
        }.value
        var updated = saved
        var changed = false
        for (window, revision) in revisionsByWindow where valid.contains(revision) {
            if updated.items[revision] == nil {
                // Coalesce superseded windows before admission; already accepted jobs stay on Mac.
                updated.items = updated.items.filter { $0.value.windowID != window.id }
                updated.items[revision] = Item(window: window)
                changed = true
            } else if updated.items[revision]?.userRequested == false, updated.items[revision]?.receipt?.state != "done" {
                // Opening an old queued window gives this revision explicit priority.
                updated.items[revision] = Item(window: window)
                changed = true
            }
        }
        if changed {
            idlePollStreak = 0
            lastValidatedToken = nil
            try await commitAsync(updated)
        }
        if active { refresh() }
        return saved.items.reduce(into: [:]) { result, entry in
            if valid.contains(entry.key), let receipt = entry.value.receipt,
               receipt.state == "done", let text = receipt.text, !text.isEmpty { result[entry.key] = text }
        }
    }

    func foreground() {
        active = true
        idlePollStreak = 0
        guard polling == nil else { return }
        polling = Task { [weak self] in
            while !Task.isCancelled {
                self?.refresh()
                let streak = self?.idlePollStreak ?? 0
                let delaySeconds: Int = switch streak {
                case 0: 5
                case 1: 10
                case 2: 20
                default: 30
                }
                do { try await Task.sleep(for: .seconds(delaySeconds)) } catch { return }
            }
        }
    }
    func background() {
        active = false; polling?.cancel(); polling = nil
        inFlight?.cancel() // Detaches only. Never cancels a Mac run.
        idlePollStreak = 0
    }
    func requestRefresh() {
        idlePollStreak = 0
        let cutoff = Date().addingTimeInterval(-45)
        pollAfter = pollAfter.filter { (lastHoldRead[$0.key] ?? .distantPast) > cutoff }
        refresh()
    }

    private func refresh() {
        guard inFlight == nil, hydrated, hasActiveItems else { return }
        inFlight = Task { [weak self] in
            guard let self else { return }
            defer { inFlight = nil }
            do {
                let progressed = try await synchronize()
                failure = nil
                idlePollStreak = progressed ? 0 : min(idlePollStreak + 1, 3)
            }
            catch is CancellationError { }
            catch {
                idlePollStreak = min(idlePollStreak + 1, 3)
                if case AgentClientError.http(401, _, _, _) = error {
                    background(); onAuthenticationRequired?(error)
                } else {
                    onLinkFailure?(error)
                }
                failure = String(localized: "录音总结尚未完成，连接 Mac 后会继续。")
            }
        }
    }
    private func synchronize() async throws -> Bool {
        try await ensureHydrated()
        var pendingWindows: [String: TimelineWindow] = [:]
        for (revision, item) in saved.items where !Self.isTerminal(item.receipt?.state) {
            if let window = item.window, pollAfter[revision, default: .distantPast] <= Date() {
                pendingWindows[revision] = window
            }
        }
        guard !pendingWindows.isEmpty else { return false }
        let pendingKeys = Set(pendingWindows.keys)
        let validatedToken = try await archive.timelineRevisionToken()
        let valid: Set<String>
        if lastValidatedToken == validatedToken, pendingKeys.isSubset(of: lastValidatedRevisions) {
            valid = lastValidatedRevisions
        } else {
            valid = try await archive.validTimelineSummaryRevisions(Array(pendingWindows.values))
            lastValidatedToken = validatedToken
            lastValidatedRevisions = valid
        }
        var updated = saved
        var dirty = false
        var madeProgress = false
        for revision in pendingWindows.keys where !valid.contains(revision) {
            updated.items[revision] = nil
            dirty = true
            madeProgress = true
        }
        if dirty { try await commitAsync(updated); dirty = false }
        let orderedRevisions = pendingWindows.keys.filter { valid.contains($0) && saved.items[$0] != nil }.sorted { lhs, rhs in
            let lStart = saved.items[lhs]?.windowID.start ?? .distantPast
            let rStart = saved.items[rhs]?.windowID.start ?? .distantPast
            return lStart == rStart ? lhs < rhs : lStart > rStart
        }
        var firstError: Error?
        var anyCompleted = false
        for revision in orderedRevisions {
            try Task.checkCancellation()
            guard let item = saved.items[revision],
                  let window = item.window,
                  !Self.isTerminal(item.receipt?.state) else { continue }
            do {
                let receipt: RemoteSummaryReceipt
                if let id = item.receipt?.id {
                    do {
                        receipt = try await client.recordingSummary(id: id)
                    } catch let AgentClientError.http(status, _, _, _) where status == 404 || status == 409 {
                        receipt = try await client.summarizeRecording(libraryID: saved.libraryID, windowID: window.id.key, revision: revision, text: window.text, userRequested: item.userRequested)
                    }
                } else {
                    receipt = try await client.summarizeRecording(libraryID: saved.libraryID, windowID: window.id.key, revision: revision, text: window.text, userRequested: item.userRequested)
                }
                guard receipt.revision == revision, item.receipt == nil || item.receipt?.id == receipt.id,
                      ["pending", "running", "waiting_provider", "done", "needs_review", "superseded"].contains(receipt.state),
                      receipt.state != "done" || receipt.text?.isEmpty == false else { throw AgentClientError.invalidResponse }
                if let deadline = receipt.retry_at {
                    lastHoldRead[revision] = Date()
                    pollAfter[revision] = max(Date().addingTimeInterval(45), min(Date().addingTimeInterval(300), Date(timeIntervalSince1970: deadline)))
                } else if ["quota", "auth", "rate_limit", "unavailable"].contains(receipt.error ?? "") {
                    lastHoldRead[revision] = Date()
                    pollAfter[revision] = Date().addingTimeInterval(60)
                } else {
                    lastHoldRead[revision] = nil
                    pollAfter[revision] = nil
                }
                // Re-validate against SQLite ONLY when archive.sqlite actually mutated while the
                // network request was in flight, avoiding N redundant full timelineDay rebuilds.
                let tokenAfter = try await archive.timelineRevisionToken()
                if tokenAfter != validatedToken {
                    let current = try await archive.validTimelineSummaryRevisions([window])
                    lastValidatedToken = nil
                    guard current.contains(revision), saved.items[revision] != nil else { continue }
                } else {
                    guard saved.items[revision] != nil else { continue }
                }
                if saved.items[revision]?.receipt != receipt {
                    saved.items[revision]?.receipt = receipt
                    if Self.isTerminal(receipt.state) {
                        saved.items[revision]?.window = nil
                    }
                    dirty = true
                    madeProgress = true
                    if receipt.state == "done" { anyCompleted = true }
                }
            } catch is CancellationError {
                if dirty { try? await commitAsync(saved) }
                throw CancellationError()
            } catch {
                if case AgentClientError.http(401, _, _, _) = error {
                    if dirty { try? await commitAsync(saved) }
                    throw error
                }
                if firstError == nil { firstError = error }
            }
        }
        if dirty { try await commitAsync(saved) }
        if anyCompleted { onChanged?() }
        if let firstError { throw firstError }
        return madeProgress
    }
    private func commitAsync(_ state: State) async throws {
        let previous = saved
        persistGeneration &+= 1
        let gen = persistGeneration
        saved = state
        do {
            try await diskWriter.write(state, to: file)
        } catch {
            if persistGeneration == gen {
                saved = previous
            }
            throw error
        }
    }
}
