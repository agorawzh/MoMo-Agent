import Foundation
import Observation
import MoMoAgentClient
import MoMoArchive

/// Phone delivers original transcripts. The Mac owns memory; the phone only caches its current view.
@MainActor @Observable
final class PhoneContextSync {
    var configurationFingerprint: String?
    let recordingSummaries: PhoneRecordingSummaries?
    private(set) var summaryStorageFailure: String?
    private(set) var memories: [ContextMemory] = []
    private(set) var cachedFallbackBriefing: DreamBriefingDocument?
    @ObservationIgnored private var notebookRevision: Int64?
    private(set) var lastSynced: Date?
    private(set) var failure: String?
    private(set) var sourceDeliveryFailure: String?
    private(set) var isSyncing = false
    private(set) var isUploadingSources = false
    private(set) var memoryPending = 0
    private(set) var memoryNeedsReview = 0
    private(set) var memoryReview: MemoryReviewStatus?
    private(set) var isDreamRequesting = false
    var pendingSources: Int { state.sources.values.filter { $0.receipt == nil }.count }
    var needsDelivery: Bool {
        let hasPending = sourcesHydrated
            ? state.sources.values.contains { $0.receipt == nil && $0.deliveryFailure == nil }
            : (pendingSourcesHint ?? false)
        return stateNeedsPersistence || (state.lastSourcesSent == nil && state.examinedChangeRevision == nil)
            || hasPending
            || ((state.sourceChangeRevision ?? 0) != (state.deliveredChangeRevision ?? 0)
                && state.sourceChangeRevision != state.examinedChangeRevision)
    }
    var lastSourcesSent: Date? { state.lastSourcesSent }
    var sourceChangeRevision: Int64 { state.sourceChangeRevision ?? 0 }
    var needsIllustrationRefresh: Bool { state.illustrationRefreshPending == true }
    var hasUnfinishedIllustrationDownload: Bool { state.illustrationDownloadIncomplete == true }
    var hasLegacyChanges: Bool { !state.forget.isEmpty }
    @ObservationIgnored var onAuthenticationRequired: ((Error) -> Void)?
    @ObservationIgnored var onConnectionConfirmed: (() -> Void)?
    @ObservationIgnored var onLinkFailure: ((Error) -> Void)?
    @ObservationIgnored private var authenticationRequired = false
    @ObservationIgnored private let archive: ArchiveStore
    @ObservationIgnored private let deviceID: UUID
    @ObservationIgnored private let client: AgentClient
    @ObservationIgnored private let file: URL
    @ObservationIgnored private let metaFile: URL
    @ObservationIgnored private let memoryFile: URL
    @ObservationIgnored private let diskWriter = ContextDiskWriter()
    @ObservationIgnored private let memoryWriter = MemoryCacheWriter()
    @ObservationIgnored private var hasPersistedStateFile = false
    @ObservationIgnored private var statePersistGeneration: UInt64 = 0
    @ObservationIgnored private var state: State
    @ObservationIgnored private var hasLoadedMetaOverride = false
    @ObservationIgnored private var preHydrationSourceRevisionIncrements: Int64 = 0
    @ObservationIgnored private var preHydrationExaminedCleared = false
    @ObservationIgnored private var preHydrationIllustrationOverride: (refreshPending: Bool?, downloadIncomplete: Bool?)?
    @ObservationIgnored private var sourcesHydrated = true
    @ObservationIgnored private var sourcesHydrateTask: Task<Void, Error>?
    @ObservationIgnored private var sourcesHydrationError: Error?
    @ObservationIgnored private var pendingClearSourceDeliveryFailures = false
    @ObservationIgnored private var pendingSourcesHint: Bool?
    @ObservationIgnored private var memoriesHydrated = true
    @ObservationIgnored private var memoriesHydrateTask: Task<Void, Never>?
    @ObservationIgnored private var hasLiveMemories = false
    @ObservationIgnored private var inFlight: Task<Void, Error>?
    @ObservationIgnored private var syncRequested = false
    @ObservationIgnored private var sourceGeneration = UUID()
    @ObservationIgnored private var memoryGeneration = UUID()
    @ObservationIgnored private var memoryTask: Task<Void, Error>?
    @ObservationIgnored private var reviewTask: Task<Void, Never>?
    @ObservationIgnored private var reviewGeneration = UUID()
    @ObservationIgnored private var memoryRetry: (until: Date, error: Error)?
    @ObservationIgnored private var sourceRetry: (until: Date, error: Error)?
    @ObservationIgnored private var reviewRetry: (until: Date, error: Error)?
    @ObservationIgnored private var consecutiveTransientMemoryFailures = 0
    @ObservationIgnored private var stateNeedsPersistence = false
    @ObservationIgnored private var polling: Task<Void, Never>?
    @ObservationIgnored private var lastLiveMemorySyncAt = Date.distantPast
    @ObservationIgnored private var lastReviewStatusAt = Date.distantPast

    private struct Source: Codable, Sendable {
        var envelope: SourceEnvelope
        var receipt: SourceReceipt?
        var coverage: CoverageStamp?
        var deliveryFailure: String?
    }
    private struct CoverageStamp: Codable, Equatable, Sendable {
        let chunks: Int
        let transcriptionState: String
        let audioState: String
        let fingerprint: String?
    }
    private struct State: Codable, Sendable {
        let libraryID: UUID
        let connection: AgentConnection
        var sources: [String: Source] = [:]
        var forget: [ForgetMemory] = []
        var memories: [ContextMemory] = []
        var lastSynced: Date?
        var lastSourcesSent: Date?
        var sourceChangeRevision: Int64?
        var deliveredChangeRevision: Int64?
        var illustrationRefreshPending: Bool?
        var illustrationDownloadIncomplete: Bool?
        var memoryBackend: String?
        var examinedChangeRevision: Int64?
    }
    /// Small sidecar file for fast sync-revision and illustration-refresh metadata so updating a
    /// revision or flag never re-encodes the multi-MB historical transcript `context.json` on MainActor.
    private struct Meta: Codable, Sendable {
        let libraryID: UUID
        let instanceID: UUID
        let workspaceID: UUID
        var lastSourcesSent: Date?
        var sourceChangeRevision: Int64?
        var deliveredChangeRevision: Int64?
        var examinedChangeRevision: Int64?
        var illustrationRefreshPending: Bool?
        var illustrationDownloadIncomplete: Bool?
        var hasPendingSources: Bool? = nil
    }
    private struct MemoryCache: Codable, Sendable {
        let libraryID: UUID
        let instanceID: UUID
        let workspaceID: UUID?
        let memories: [ContextMemory]
        let revision: Int64?
        let lastSynced: Date?
    }
    private actor ContextDiskWriter {
        private var latestGeneration: UInt64 = 0
        func write(_ state: State, generation: UInt64 = 0, to url: URL) throws {
            if generation > 0 {
                guard generation >= latestGeneration else { return }
                latestGeneration = generation
            }
            let data = try JSONEncoder().encode(state)
            try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        }
    }
    private actor MemoryCacheWriter {
        func write(_ cache: MemoryCache, to url: URL) throws {
            let data = try JSONEncoder().encode(cache)
            try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        }
    }
    init(directory: URL, archive: ArchiveStore, deviceID: UUID, connection: AgentConnection, key: String, configuration: URLSessionConfiguration = .ephemeral, transport: (any AgentTransport)? = nil, sharedClient: AgentClient? = nil, deferHeavyDiskLoad: Bool = false) throws {
        if let sharedClient {
            client = sharedClient
        } else {
            guard let endpoint = connection.dataURL else { throw SyncError.unavailable }
            client = try AgentClient(baseURL: endpoint, credential: key, assistantID: connection.assistantID, configuration: configuration, transport: transport)
        }
        self.archive = archive; self.deviceID = deviceID; file = directory.appendingPathComponent("context.json")
        metaFile = directory.appendingPathComponent("context-meta.json")
        memoryFile = directory.appendingPathComponent("memories-cache.json")
        var loadedMeta: Meta?
        if FileManager.default.fileExists(atPath: metaFile.path) {
            let meta = try JSONDecoder().decode(Meta.self, from: Data(contentsOf: metaFile))
            guard meta.libraryID == archive.libraryInstanceID,
                  meta.instanceID == connection.instanceID,
                  meta.workspaceID == connection.workspaceID else { throw SyncError.identity }
            loadedMeta = meta
        }
        if deferHeavyDiskLoad {
            var initialState = State(libraryID: archive.libraryInstanceID, connection: connection)
            if let meta = loadedMeta {
                Self.applyMeta(meta, into: &initialState)
                hasLoadedMetaOverride = true
                pendingSourcesHint = meta.hasPendingSources
            }
            state = initialState
            if FileManager.default.fileExists(atPath: file.path) {
                hasPersistedStateFile = true
                sourcesHydrated = false
            }
            let shouldHydrateMemories = FileManager.default.fileExists(atPath: memoryFile.path)
            if shouldHydrateMemories {
                memoriesHydrated = false
            }
            do { recordingSummaries = try PhoneRecordingSummaries(directory: directory, archive: archive, connection: connection, client: client, deferDiskLoad: true) }
            catch {
                recordingSummaries = nil
                summaryStorageFailure = String(localized: "录音总结缓存暂时无法读取，原数据已保留。")
            }
            if shouldHydrateMemories {
                startDeferredMemoriesHydration()
            }
            return
        }
        if FileManager.default.fileExists(atPath: file.path) {
            state = try JSONDecoder().decode(State.self, from: Data(contentsOf: file))
            guard state.libraryID == archive.libraryInstanceID, state.connection.hasSameIdentity(as: connection) else { throw SyncError.identity }
            hasPersistedStateFile = true
        } else { state = State(libraryID: archive.libraryInstanceID, connection: connection) }
        if let meta = loadedMeta {
            Self.applyMeta(meta, into: &state)
            hasLoadedMetaOverride = true
        }
        // Migrate the marker used by older phone builds for the same Mac notebook.
        if state.memoryBackend == "Hermes" { state.memoryBackend = "SuperAgent" }
        var resolvedMemories = state.memoryBackend == "SuperAgent" ? state.memories : []
        lastSynced = state.memoryBackend == "SuperAgent" ? state.lastSynced : nil
        if FileManager.default.fileExists(atPath: memoryFile.path) {
            do {
                let cached = try JSONDecoder().decode(MemoryCache.self, from: Data(contentsOf: memoryFile))
                guard cached.libraryID == state.libraryID, cached.instanceID == connection.instanceID else { throw SyncError.identity }
                if let workspace = cached.workspaceID {
                    guard workspace == connection.workspaceID else { throw SyncError.identity }
                    resolvedMemories = cached.memories; lastSynced = cached.lastSynced; notebookRevision = cached.revision
                } else {
                    // Unverified caches from the split-cache build must be refreshed before display.
                    failure = String(localized: "笔记需要重新同步。")
                }
            } catch SyncError.identity { throw SyncError.identity }
            catch {
                failure = String(localized: "笔记缓存暂时无法读取，原数据已保留。")
            }
        }
        sourceDeliveryFailure = state.sources.values.compactMap(\.deliveryFailure).first
        do { recordingSummaries = try PhoneRecordingSummaries(directory: directory, archive: archive, connection: connection, client: client) }
        catch {
            recordingSummaries = nil
            summaryStorageFailure = String(localized: "录音总结缓存暂时无法读取，原数据已保留。")
        }
        setMemories(resolvedMemories)
    }

    private static func applyMeta(_ meta: Meta, into target: inout State) {
        target.lastSourcesSent = meta.lastSourcesSent
        target.sourceChangeRevision = meta.sourceChangeRevision
        target.deliveredChangeRevision = meta.deliveredChangeRevision
        target.examinedChangeRevision = meta.examinedChangeRevision
        target.illustrationRefreshPending = meta.illustrationRefreshPending
        target.illustrationDownloadIncomplete = meta.illustrationDownloadIncomplete
    }

    private func startDeferredMemoriesHydration() {
        guard !memoriesHydrated, memoriesHydrateTask == nil else { return }
        let targetFile = memoryFile
        let expectedLibraryID = state.libraryID
        let expectedConnection = state.connection
        memoriesHydrateTask = Task { [weak self] in
            enum CacheOutcome: Sendable {
                case loaded(MemoryCache, DreamBriefingDocument?)
                case unverifiedWorkspace
                case identityMismatch
                case unreadable
            }
            let outcome = await Task.detached(priority: .utility) { () -> CacheOutcome in
                do {
                    let cached = try JSONDecoder().decode(MemoryCache.self, from: Data(contentsOf: targetFile))
                    guard cached.libraryID == expectedLibraryID,
                          cached.instanceID == expectedConnection.instanceID else {
                        return .identityMismatch
                    }
                    if let workspace = cached.workspaceID {
                        guard workspace == expectedConnection.workspaceID else { return .identityMismatch }
                        let fallback = DreamBriefingDocument.resolve(from: cached.memories)
                        return .loaded(cached, fallback)
                    }
                    return .unverifiedWorkspace
                } catch {
                    return .unreadable
                }
            }.value
            guard let self else { return }
            self.memoriesHydrated = true
            self.memoriesHydrateTask = nil
            switch outcome {
            case .loaded(let cached, let fallback):
                guard !self.hasLiveMemories else { return }
                self.setMemories(cached.memories, precomputedFallback: fallback)
                self.lastSynced = cached.lastSynced
                self.notebookRevision = cached.revision
            case .unverifiedWorkspace:
                if !self.hasLiveMemories {
                    self.failure = String(localized: "笔记需要重新同步。")
                }
            case .identityMismatch:
                self.authenticationRequired = true
                self.background()
                self.failure = SyncError.identity.localizedDescription
            case .unreadable:
                if !self.hasLiveMemories {
                    self.failure = String(localized: "笔记缓存暂时无法读取，原数据已保留。")
                }
            }
        }
    }

    func ensureMemoriesHydrated() async {
        if memoriesHydrated { return }
        if let memoriesHydrateTask {
            await memoriesHydrateTask.value
        }
    }

    func ensureSourcesHydrated() async throws {
        if sourcesHydrated { return }
        if let sourcesHydrationError { throw sourcesHydrationError }
        if let existing = sourcesHydrateTask {
            try await existing.value
            return
        }
        let targetFile = file
        let expectedLibraryID = state.libraryID
        let expectedConnection = state.connection
        let task = Task<Void, Error> { [weak self] in
            do {
                let decoded = try await Task.detached(priority: .utility) { () throws -> State in
                    let raw = try Data(contentsOf: targetFile)
                    let loaded = try JSONDecoder().decode(State.self, from: raw)
                    guard loaded.libraryID == expectedLibraryID,
                          loaded.connection.hasSameIdentity(as: expectedConnection) else {
                        throw SyncError.identity
                    }
                    return loaded
                }.value
                guard let self else { return }
                var merged = decoded
                if merged.memoryBackend == "Hermes" { merged.memoryBackend = "SuperAgent" }
                if self.hasLoadedMetaOverride {
                    merged.lastSourcesSent = self.state.lastSourcesSent
                    merged.sourceChangeRevision = self.state.sourceChangeRevision
                    merged.deliveredChangeRevision = self.state.deliveredChangeRevision
                    merged.examinedChangeRevision = self.state.examinedChangeRevision
                    merged.illustrationRefreshPending = self.state.illustrationRefreshPending
                    merged.illustrationDownloadIncomplete = self.state.illustrationDownloadIncomplete
                } else {
                    if self.preHydrationSourceRevisionIncrements > 0 {
                        merged.sourceChangeRevision = (merged.sourceChangeRevision ?? 0) + self.preHydrationSourceRevisionIncrements
                    }
                    if self.preHydrationExaminedCleared {
                        merged.examinedChangeRevision = nil
                    }
                    if let override = self.preHydrationIllustrationOverride {
                        merged.illustrationRefreshPending = override.refreshPending
                        merged.illustrationDownloadIncomplete = override.downloadIncomplete
                    }
                }
                self.preHydrationSourceRevisionIncrements = 0
                self.preHydrationExaminedCleared = false
                self.preHydrationIllustrationOverride = nil
                for (id, source) in self.state.sources {
                    merged.sources[id] = source
                }
                var shouldPersistClearedFailures = false
                if self.pendingClearSourceDeliveryFailures {
                    self.pendingClearSourceDeliveryFailures = false
                    for id in merged.sources.keys where merged.sources[id]?.deliveryFailure != nil {
                        merged.sources[id]?.deliveryFailure = nil
                        shouldPersistClearedFailures = true
                    }
                }
                self.state = merged
                self.sourcesHydrated = true
                self.pendingSourcesHint = nil
                self.sourcesHydrationError = nil
                self.sourcesHydrateTask = nil
                self.sourceDeliveryFailure = merged.sources.values.compactMap(\.deliveryFailure).first
                if !self.hasLiveMemories, self.memories.isEmpty,
                   !FileManager.default.fileExists(atPath: self.memoryFile.path),
                   merged.memoryBackend == "SuperAgent", !merged.memories.isEmpty {
                    let legacyMemories = merged.memories
                    let fallback = await Task.detached(priority: .utility) {
                        DreamBriefingDocument.resolve(from: legacyMemories)
                    }.value
                    if !self.hasLiveMemories, self.memories.isEmpty {
                        self.setMemories(legacyMemories, precomputedFallback: fallback)
                        self.lastSynced = merged.lastSynced
                    }
                }
                if shouldPersistClearedFailures {
                    try? await self.commitAsync(self.state)
                }
                try? self.commitMeta(self.state)
            } catch {
                guard let self else { throw error }
                self.sourcesHydrateTask = nil
                if case SyncError.identity = error {
                    self.sourcesHydrationError = error
                    self.authenticationRequired = true
                    self.background()
                    self.failure = SyncError.identity.localizedDescription
                } else if error is DecodingError {
                    self.sourcesHydrationError = error
                }
                throw error
            }
        }
        sourcesHydrateTask = task
        try await task.value
    }
    var sources: [SourceReference] {
        state.sources.values.filter { !$0.envelope.deleted }.flatMap { source in
            source.envelope.spans.compactMap { span in
                guard let session = UUID(uuidString: source.envelope.sessionId), let id = UUID(uuidString: span.id) else { return nil }
                return SourceReference(sessionID: session, spanID: id, transcriptVersion: source.envelope.version, generation: source.envelope.generation)
            }
        }
    }
    private var isMemoryReviewActive: Bool {
        memoryPending > 0
            || memoryReview?.running == true
            || (memoryReview?.pending ?? 0) > 0
    }

    private var foregroundPollInterval: Duration {
        if memoryReview?.providerBlocked == true && !isMemoryReviewActive { return .seconds(45) }
        if memories.isEmpty || consecutiveTransientMemoryFailures > 0 || isMemoryReviewActive {
            return .seconds(10)
        }
        return .seconds(45)
    }

    func foreground() {
        guard polling == nil, !authenticationRequired else { return }
        recordingSummaries?.foreground()
        polling = Task(priority: .utility) { [weak self] in
            while !Task.isCancelled {
                await self?.refreshMemories(minimumInterval: 10)
                let interval = self?.foregroundPollInterval ?? .seconds(45)
                do { try await Task.sleep(for: interval) } catch { return }
            }
        }
    }
    func stopPolling() {
        polling?.cancel(); polling = nil; recordingSummaries?.background()
        cancelMemoryRefresh()
    }
    func background() { stopPolling(); cancelSynchronization() }
    func refresh() async {
        do { try await synchronize() }
        catch { if AgentTransportFailure.isCancelled(error) { return } }
    }
    func markSourcesChanged() throws {
        var updated = state
        updated.sourceChangeRevision = (updated.sourceChangeRevision ?? 0) + 1
        updated.illustrationRefreshPending = true
        updated.illustrationDownloadIncomplete = true
        if !sourcesHydrated && !hasLoadedMetaOverride {
            preHydrationSourceRevisionIncrements += 1
            preHydrationIllustrationOverride = (true, true)
            state = updated
            return
        }
        try commitMeta(updated)
    }
    func requestIllustrationRefresh() throws {
        var updated = state; updated.illustrationRefreshPending = true
        updated.illustrationDownloadIncomplete = true
        if !sourcesHydrated && !hasLoadedMetaOverride {
            preHydrationIllustrationOverride = (true, true)
            state = updated
            return
        }
        try commitMeta(updated)
    }
    func didRefreshIllustrations(enabled: Bool, sourceRevision: Int64) throws {
        var updated = state
        // Keep observing future Mac results while generation is enabled, including work not admitted yet.
        updated.illustrationRefreshPending = enabled || sourceRevision != sourceChangeRevision
        updated.illustrationDownloadIncomplete = sourceRevision != sourceChangeRevision
        if !sourcesHydrated && !hasLoadedMetaOverride {
            preHydrationIllustrationOverride = (updated.illustrationRefreshPending, updated.illustrationDownloadIncomplete)
            state = updated
            return
        }
        try commitMeta(updated)
    }
    func cancelSynchronization() {
        sourceGeneration = UUID(); inFlight?.cancel(); inFlight = nil; isUploadingSources = false
    }

    private func cancelMemoryRefresh() {
        memoryGeneration = UUID(); memoryTask?.cancel(); memoryTask = nil; isSyncing = false
        reviewGeneration = UUID(); reviewTask?.cancel(); reviewTask = nil
    }

    func refreshMemories(minimumInterval: TimeInterval = 0) async {
        do { try await synchronizeMemories(minimumInterval: minimumInterval) } catch { }
    }

    func resumeAfterCredentialVerification() { authenticationRequired = false }

    private func synchronizeMemories(minimumInterval: TimeInterval = 0) async throws {
        try Task.checkCancellation()
        await ensureMemoriesHydrated()
        try Task.checkCancellation()
        guard !authenticationRequired else { throw CancellationError() }
        if let memoryTask, !memoryTask.isCancelled { return try await memoryTask.value }
        if let memoryRetry, memoryRetry.until > Date() { throw memoryRetry.error }
        if minimumInterval > 0,
           !memories.isEmpty,
           Date().timeIntervalSince(lastLiveMemorySyncAt) < minimumInterval {
            return
        }
        startMemoryReview(force: minimumInterval == 0)
        let owner = UUID(); memoryGeneration = owner; isSyncing = true
        let task = Task {
            try await downloadMemories(owner: owner)
            try Task.checkCancellation()
            guard memoryGeneration == owner else { throw CancellationError() }
            consecutiveTransientMemoryFailures = 0
            failure = nil; memoryRetry = nil
        }
        memoryTask = task
        defer { if memoryGeneration == owner { memoryTask = nil; isSyncing = false } }
        do { try await task.value }
        catch {
            guard memoryGeneration == owner, !AgentTransportFailure.isCancelled(error) else { throw error }
            memoryRetry = Self.retryWindow(error)
            recordAuthenticationFailure(error)
            if case AgentClientError.http(409, "revision_conflict", _, _) = error {
                failure = String(localized: "记忆正在后台更新，稍后自动刷新。")
            } else if AgentTransportFailure.isTransient(error) {
                consecutiveTransientMemoryFailures += 1
                // Keep cached memories quiet during a single transient network blip; the foreground
                // poller drops to 10s recovery automatically without flashing a disconnect banner.
                if memories.isEmpty || consecutiveTransientMemoryFailures >= 2 {
                    failure = String(localized: "笔记暂未刷新，稍后自动重试。")
                }
            } else {
                consecutiveTransientMemoryFailures = 0
                failure = error.localizedDescription
            }
            throw error
        }
    }

    private func startMemoryReview(force: Bool = true) {
        guard reviewTask == nil else { return }
        if let reviewRetry, reviewRetry.until > Date() { return }
        if !force, !isMemoryReviewActive, Date().timeIntervalSince(lastReviewStatusAt) < 45 {
            return
        }
        let owner = UUID(); reviewGeneration = owner
        reviewTask = Task(priority: .utility) { [weak self] in
            guard let self else { return }
            defer { if self.reviewGeneration == owner { self.reviewTask = nil } }
            await self.refreshMemoryReview(owner: owner)
        }
    }

    private func refreshMemoryReview(owner: UUID) async {
        do {
            let status = try await client.contextStatus()
            try Task.checkCancellation()
            guard reviewGeneration == owner else { return }
            try validate(status)
            onConnectionConfirmed?()
            memoryPending = status.memoryPending ?? 0; memoryNeedsReview = status.memoryNeedsReview ?? 0
            memoryReview = status.memoryReview
            lastReviewStatusAt = Date()
            reviewRetry = nil
        } catch {
            if reviewGeneration == owner, !AgentTransportFailure.isCancelled(error) {
                reviewRetry = Self.retryWindow(error)
                recordAuthenticationFailure(error)
            }
        }
    }

    private static func retryWindow(_ error: Error) -> (until: Date, error: Error)? {
        guard case AgentClientError.http(_, _, _, let delay?) = error, delay > 0 else { return nil }
        return (Date().addingTimeInterval(delay), error)
    }

    private func validate(_ status: ContextStatus) throws {
        guard status.workspaceId == state.connection.workspaceID, status.sourceSync,
              status.memoryWriter == "SuperAgent" else { throw SyncError.identity }
    }

    private func recordAuthenticationFailure(_ error: Error) {
        if case AgentClientError.http(401, _, _, _) = error {
            authenticationRequired = true; background(); onAuthenticationRequired?(error)
        } else {
            onLinkFailure?(error)
        }
    }

    func synchronize(includeMemories: Bool = true) async throws {
        if includeMemories {
            async let memories: Result<Void, Error> = capture { try await self.synchronizeMemories() }
            async let sources: Result<Void, Error> = capture { try await self.synchronizeSources() }
            let results = await (memories, sources)
            try results.0.get(); try results.1.get()
        } else { try await synchronizeSources() }
    }

    private func capture(_ operation: () async throws -> Void) async -> Result<Void, Error> {
        do { try await operation(); return .success(()) } catch { return .failure(error) }
    }

    func allowSourceDeliveryRetry() throws {
        var updated = state
        updated.examinedChangeRevision = nil
        if !sourcesHydrated {
            pendingClearSourceDeliveryFailures = true
            pendingSourcesHint = true
            sourceDeliveryFailure = nil
            if !hasLoadedMetaOverride {
                preHydrationExaminedCleared = true
                state = updated
                return
            }
            try commitMeta(updated)
            return
        }
        let hadSourceFailures = state.sources.values.contains { $0.deliveryFailure != nil }
        if hadSourceFailures {
            for id in updated.sources.keys { updated.sources[id]?.deliveryFailure = nil }
            try commitMeta(updated)
            stateNeedsPersistence = true
            statePersistGeneration &+= 1
            let gen = statePersistGeneration
            let snapshot = state
            let writer = diskWriter
            let stateFile = file
            Task.detached(priority: .utility) {
                try? await writer.write(snapshot, generation: gen, to: stateFile)
            }
        } else {
            try commitMeta(updated)
        }
    }

    private func synchronizeSources() async throws {
        try Task.checkCancellation()
        guard !authenticationRequired else { throw CancellationError() }
        if let sourceRetry, sourceRetry.until > Date() { throw sourceRetry.error }
        syncRequested = true
        if let inFlight, !inFlight.isCancelled { return try await inFlight.value }
        let owner = UUID(); sourceGeneration = owner; isUploadingSources = true
        let task = Task {
            repeat {
                try Task.checkCancellation()
                syncRequested = false
                try await synchronizeArchive()
                try Task.checkCancellation()
                guard sourceGeneration == owner else { throw CancellationError() }
                sourceDeliveryFailure = state.sources.values.compactMap(\.deliveryFailure).first
                sourceRetry = nil
            } while syncRequested && !Task.isCancelled
        }
        inFlight = task
        defer { if sourceGeneration == owner { inFlight = nil; isUploadingSources = false } }
        do { try await task.value }
        catch {
            guard sourceGeneration == owner, !AgentTransportFailure.isCancelled(error) else { throw error }
            sourceDeliveryFailure = sourceFailureMessage(error)
            sourceRetry = Self.retryWindow(error)
            recordAuthenticationFailure(error)
            throw error
        }
    }
    func forget(_ memory: ContextMemory) async {
        do {
            try await client.forget(ForgetMemory(memory: memory))
            try Task.checkCancellation()
            cancelMemoryRefresh()
            try await synchronizeMemories()
            failure = nil
        } catch {
            guard !AgentTransportFailure.isCancelled(error) else { return }
            recordAuthenticationFailure(error)
            if case AgentClientError.http(409, "revision_conflict", _, _) = error {
                try? await synchronizeMemories()
                failure = String(localized: "该条记忆刚刚已更新，列表已刷新，请核对后再操作。")
                return
            }
            failure = AgentTransportFailure.isTransient(error)
                ? String(localized: "暂时无法连接 Mac，请稍后重试。")
                : error.localizedDescription
        }
    }

    func triggerDream() async {
        guard !isDreamRequesting else { return }
        isDreamRequesting = true
        defer { isDreamRequesting = false }
        do {
            _ = try await client.triggerDream()
            await refreshMemories()
        } catch {
            guard !AgentTransportFailure.isCancelled(error) else { return }
            recordAuthenticationFailure(error)
            if case AgentClientError.http(409, "revision_conflict", _, _) = error {
                await refreshMemories()
                failure = String(localized: "记忆正在后台整理中，稍后自动刷新。")
                return
            }
            failure = AgentTransportFailure.isTransient(error)
                ? String(localized: "暂时无法连接 Mac，请稍后重试。")
                : error.localizedDescription
        }
    }
    func prepareSubmission(input: String, attachments: [AgentAttachment] = []) async throws {
        // Plain text messages without recording attachments or source links skip the archive query
        // and regex scan entirely so sending stays off the local SQLite hot path.
        let hasRecordingAttachments = attachments.contains(where: { $0.recording != nil })
        let hasSourceLinks = input.contains("momoagent://source/")
        guard hasRecordingAttachments || hasSourceLinks else { return }
        try await ensureSourcesHydrated()
        let macOwnedSessions = (try? await archive.macAuthoritativeSessionIDs()) ?? []
        for reference in attachments.compactMap(\.recording) {
            let allMacOwned = !reference.sessions.isEmpty && reference.sessions.allSatisfy { macOwnedSessions.contains($0.sessionID) }
            guard reference.libraryID == archive.libraryInstanceID || allMacOwned else { throw RemoteTaskStore.StoreError.recordingReferenceChanged }
            for selection in reference.sessions {
                // Mac already owns authoritative transcripts for Mac-transcribed sessions.
                if macOwnedSessions.contains(selection.sessionID) { continue }
                let source: Source
                do {
                    let summary = try await archive.recordingSummary(sessionID: selection.sessionID)
                    source = try await stage(summary)
                } catch ArchiveError.sessionDeleted, ArchiveError.missingRecording, ArchiveError.missingTranscript {
                    throw RemoteTaskStore.StoreError.recordingReferenceChanged
                }
                let available = Set(source.envelope.spans.map(\.id))
                guard source.envelope.generation == selection.generation,
                      source.envelope.version >= selection.version,
                      selection.spanIDs.allSatisfy({ available.contains($0.uuidString.lowercased()) }) else {
                    throw RemoteTaskStore.StoreError.recordingReferenceChanged
                }
                if source.receipt == nil {
                    do { try await deliver(source) }
                    catch AgentClientError.http(409, "revision_conflict", _, _) {
                        throw RemoteTaskStore.StoreError.recordingReferenceChanged
                    }
                }
            }
        }
        guard hasSourceLinks else { return }
        let expression = try NSRegularExpression(pattern: "momoagent://source/[^\\s)\\]>]+")
        var syncedInlineSessions: Set<UUID> = []
        for match in expression.matches(in: input, range: NSRange(input.startIndex..., in: input)) {
            guard let range = Range(match.range, in: input),
                  let url = URLComponents(string: String(input[range])) else { continue }
            let parts = url.path.split(separator: "/")
            guard let firstPart = parts.first, let session = UUID(uuidString: String(firstPart)) else { continue }
            guard syncedInlineSessions.insert(session).inserted else { continue }
            if macOwnedSessions.contains(session) { continue }
            do {
                let recording = try await archive.recordingSummary(sessionID: session)
                let source = try await stage(recording)
                if source.receipt == nil {
                    try await deliver(source)
                }
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                if AgentTransportFailure.isCancelled(error) { throw CancellationError() }
                // Inline `momoagent://source/...` links in free-form text (Today todos, quoted replies,
                // memory excerpts) are best-effort sync hints, never strict recording attachments:
                // missing query params, Mac-owned/deleted sessions, or updated transcripts must never
                // block sending the user's message.
                continue
            }
        }
    }

    /// Sends a deletion tombstone to Mac for a deleted Mac-authoritative recording so Mac removes it too.
    /// Increments `generation` (matching `SourceEnvelope.tombstone()`) so explicit user deletion always
    /// supersedes any concurrent speaker-relabel version bumps on Mac.
    func tombstoneMacSession(_ sessionID: UUID, generation: Int64, version: Int64, recordedAt: Date, libraryID: UUID? = nil) async {
        let nextGen = max(1, generation) + 1
        let tombstone = SourceEnvelope(
            library: libraryID ?? archive.libraryInstanceID,
            session: sessionID,
            device: deviceID,
            generation: nextGen,
            version: 0,
            deleted: true,
            recordedAt: recordedAt,
            spans: [],
            pendingTranscriptionRanges: []
        )
        _ = try? await client.syncSource(tombstone)
    }
    private func stage(_ recording: RecordingSummary, allowEmptyInitial: Bool = true, checkpoint: Bool = true, forceRebuild: Bool = false) async throws -> Source {
        let id = recording.sessionID.uuidString.lowercased()
        let coverage = CoverageStamp(chunks: recording.chunkCount, transcriptionState: recording.transcriptionState.rawValue,
            audioState: recording.audioState.rawValue, fingerprint: configurationFingerprint)
        if !forceRebuild, let saved = state.sources[id], !saved.envelope.deleted, saved.coverage == coverage,
           saved.envelope.generation == recording.generation, saved.envelope.version == recording.transcriptVersion,
           saved.envelope.spans.allSatisfy({ $0.timezoneOffset != nil && $0.endAt != nil }),
           saved.envelope.pendingTranscriptionRanges?.isEmpty == true { return saved }
        let pending = try await archive.pendingTranscriptionIntervals(sessionID: recording.sessionID, configurationFingerprint: configurationFingerprint)
            .map { SourceEnvelope.PendingTranscriptionRange(start: $0.start.timeIntervalSince1970, end: $0.end.timeIntervalSince1970) }
        if !forceRebuild, var saved = state.sources[id], !saved.envelope.deleted,
           saved.envelope.generation == recording.generation, saved.envelope.version == recording.transcriptVersion,
           saved.envelope.spans.allSatisfy({ $0.timezoneOffset != nil && $0.endAt != nil }) {
            if saved.envelope.pendingTranscriptionRanges != pending || saved.coverage != coverage {
                if saved.envelope.pendingTranscriptionRanges != pending { saved.receipt = nil }
                saved.deliveryFailure = nil
                saved.envelope.pendingTranscriptionRanges = pending
                saved.coverage = coverage
                var updated = state; updated.sources[id] = saved; try await commitAsync(updated, persist: checkpoint)
            }
            return saved
        }
        if recording.transcriptVersion == 0, !pending.isEmpty {
            let source = Source(envelope: SourceEnvelope(library: archive.libraryInstanceID, session: recording.sessionID,
                device: deviceID, generation: recording.generation, version: 0, recordedAt: recording.recordedAt,
                spans: [], pendingTranscriptionRanges: pending), coverage: coverage)
            var updated = state; updated.sources[id] = source; try await commitAsync(updated, persist: checkpoint)
            return source
        }
        let snapshot = try await archive.transcriptSnapshot(sessionID: recording.sessionID)
        let document = snapshot.document
        if !allowEmptyInitial, state.sources[id] == nil, document.spans.isEmpty, pending.isEmpty {
            throw ArchiveError.missingTranscript(recording.sessionID)
        }
        let spans = try document.spans.map { span -> SourceEnvelope.Span in
            guard let location = snapshot.locations[span.id] else { throw SyncError.missingSourceTime }
            let text = span.speaker.map { "[\($0)] \(span.text)" } ?? span.text
            let resolvedOwner = span.attribution.flatMap { $0.personID != nil ? $0.isUser : nil }
            return .init(id: span.id, text: text, recordedAt: location.recordedAt, isOwner: resolvedOwner,
                timezoneOffset: location.timezoneOffset, endAt: location.audioSource.map {
                    $0.wallClockAnchor.addingTimeInterval(Double($0.frames.end) / $0.timebaseHz)
                })
        }
        let source = Source(envelope: SourceEnvelope(library: archive.libraryInstanceID, session: recording.sessionID, device: deviceID,
            generation: document.generation, version: document.version, recordedAt: recording.recordedAt, spans: spans,
            pendingTranscriptionRanges: pending), coverage: coverage)
        if let newer = state.sources[id], newer.envelope.generation > document.generation ||
            (newer.envelope.generation == document.generation && newer.envelope.version > document.version) { return newer }
        if let saved = state.sources[id], saved.envelope == source.envelope { return saved }
        var updated = state; updated.sources[id] = source; try await commitAsync(updated, persist: checkpoint)
        return source
    }
    private func deliver(_ source: Source, checkpoint: Bool = true) async throws {
        let receipt = try await client.syncSource(source.envelope)
        let expected = "\(source.envelope.generation):\(source.envelope.version):\(source.envelope.textSha256):\(source.envelope.deleted ? 1 : 0)"
        guard receipt.sourceId == source.envelope.sourceID, receipt.sourceRevision == expected else { throw SyncError.identity }
        var updated = state
        if updated.sources[source.envelope.sessionId]?.envelope == source.envelope {
            updated.sources[source.envelope.sessionId]?.receipt = receipt
            updated.sources[source.envelope.sessionId]?.deliveryFailure = nil
            try await commitAsync(updated, persist: checkpoint)
        }
    }
    private func sourceFailureMessage(_ error: Error) -> String {
        AgentTransportFailure.isTransient(error)
            ? String(localized: "录音资料暂未上传，请稍后重试。") : error.localizedDescription
    }

    private func synchronizeArchive() async throws {
        try await ensureSourcesHydrated()
        let status = try await client.contextStatus()
        try Task.checkCancellation(); try validate(status)
        if let error = await applySpeakerCorrections(status) { throw error }
        try await uploadSources()
    }
    private func speakerSources(session: String?, spans: [String]) async throws -> [SourceReference] {
        guard let session, let sessionID = UUID(uuidString: session), !spans.isEmpty else { throw SyncError.identity }
        let summary = try await archive.recordingSummary(sessionID: sessionID)
        return try spans.map {
            guard let id = UUID(uuidString: $0) else { throw SyncError.identity }
            return SourceReference(sessionID: sessionID, spanID: id, transcriptVersion: summary.transcriptVersion, generation: summary.generation)
        }
    }

    private func applySpeakerCorrections(_ status: ContextStatus) async -> Error? {
        var ackIDs: [String] = []
        var firstError: Error?
        for item in status.speakerExclusions ?? [] {
            do {
                if let from = item.recordedFrom {
                    try await archive.excludeSpeaker(named: item.speaker, from: Date(timeIntervalSince1970: from))
                } else {
                    let refs = try await speakerSources(session: item.sessionId, spans: item.spanIds)
                    try await archive.excludeSpeaker(named: item.speaker, sources: refs, deliveryID: item.id)
                }
                ackIDs.append(item.id)
            } catch { firstError = firstError ?? error }
        }
        if status.retireUnknownSpeaker == true {
            do { try await archive.retireLegacyUnknownSpeaker() }
            catch { firstError = firstError ?? error }
        }
        for item in status.speakerRelabels ?? [] {
            guard item.isOwner || item.newSpeaker != "身份待确认" else { continue }
            do {
                let refs = try await speakerSources(session: item.sessionId, spans: item.spanIds)
                let feedback: SpeakerFeedback = item.isOwner ? .owner : .person(item.newSpeaker)
                let scope: SpeakerFeedbackScope = item.scope == "cluster" ? .cluster : .selection
                try await archive.correctSpeakers(refs, feedback: feedback, scope: scope, deferGlobalRematch: true, deliveryID: item.id)
                ackIDs.append(item.id)
            } catch { firstError = firstError ?? error }
        }
        if !ackIDs.isEmpty {
            do {
                try await archive.projectPendingDocuments(includeUnchanged: false)
                try await client.acknowledgeSpeakerRelabels(ids: ackIDs)
            } catch { firstError = firstError ?? error }
        }
        return firstError
    }
    private func uploadSources() async throws {
        let changeRevision = state.sourceChangeRevision
        let macOwnedSessions = (try? await archive.macAuthoritativeSessionIDs()) ?? []
        var cursor: String?
        var firstError: Error?
        var hadDeferredProjection = false
        var deferredIDs = Set<String>()
        repeat {
            try Task.checkCancellation()
            let page = try await archive.recordingsPage(limit: 100, cursor: cursor)
            for recording in page.items {
                if macOwnedSessions.contains(recording.sessionID) { continue }
                // In Mac-as-Backend mode, never stage empty untranscribed stubs (prevents pre-upload race with Mac).
                if recording.transcriptVersion == 0 { continue }
                do { _ = try await stage(recording, allowEmptyInitial: false, checkpoint: false) }
                catch ArchiveError.missingTranscript, ArchiveError.sessionDeleted { continue }
                catch ArchiveError.projectionConflict {
                    hadDeferredProjection = true
                    deferredIDs.insert(recording.sessionID.uuidString.lowercased())
                    continue
                }
                catch is CancellationError { throw CancellationError() }
                catch { if firstError == nil { firstError = error } }
            }
            try await checkpointSources()
            cursor = page.nextCursor
        } while cursor != nil
        for id in Array(state.sources.keys).sorted() {
            guard let source = state.sources[id], !source.envelope.deleted, let sessionID = UUID(uuidString: id) else { continue }
            do { _ = try await archive.recordingSummary(sessionID: sessionID) }
            catch ArchiveError.sessionDeleted {
                guard state.sources[id]?.envelope == source.envelope else { continue }
                var updated = state; updated.sources[id] = Source(envelope: source.envelope.tombstone())
                try await commitAsync(updated, persist: false)
            }
            catch is CancellationError { throw CancellationError() }
            catch { if firstError == nil { firstError = error } }
        }
        try await checkpointSources()
        let pendingIDs = state.sources.keys.sorted {
            let lhs = state.sources[$0]?.envelope.recordedAt ?? 0
            let rhs = state.sources[$1]?.envelope.recordedAt ?? 0
            return lhs == rhs ? $0 < $1 : lhs > rhs
        }
        var delivered = 0
        for id in pendingIDs where !deferredIDs.contains(id) {
            try Task.checkCancellation()
            guard let source = state.sources[id], source.receipt == nil, source.deliveryFailure == nil else { continue }
            do {
                try await deliver(source, checkpoint: false)
                delivered += 1
                if delivered % 10 == 0 { try await checkpointSources() }
            }
            catch let AgentClientError.http(409, "revision_conflict", message, _) {
                if try await recoverRevisionConflict(id: id, staleSource: source, message: message) {
                    delivered += 1
                    if delivered % 10 == 0 { try await checkpointSources() }
                    continue
                }
                hadDeferredProjection = true
            }
            catch is CancellationError { throw CancellationError() }
            catch {
                if AgentTransportFailure.isCancelled(error) { throw error }
                if case AgentClientError.http(401, _, _, _) = error { try await checkpointSources(); throw error }
                if AgentTransportFailure.isTransient(error) || AgentTransportFailure.isConfigurationFailure(error) {
                    try await checkpointSources(); throw error
                }
                if Self.isOversizedSource(error), state.sources[id]?.envelope == source.envelope {
                    var updated = state; updated.sources[id]?.deliveryFailure = error.localizedDescription
                    try await commitAsync(updated, persist: false)
                    delivered += 1
                    if delivered % 10 == 0 { try await checkpointSources() }
                    continue
                }
                if firstError == nil { firstError = error }
            }
        }
        try await checkpointSources()
        if let firstError { throw firstError }
        if !hadDeferredProjection {
            var updated = state
            updated.examinedChangeRevision = changeRevision ?? 0
            if !updated.sources.values.contains(where: { $0.receipt == nil }) {
                updated.lastSourcesSent = Date()
                updated.deliveredChangeRevision = changeRevision
            }
            if !hasPersistedStateFile {
                try await commitAsync(updated)
            }
            try commitMeta(updated)
        }
    }
    private static func isOversizedSource(_ error: Error) -> Bool {
        if case RelayError.requestTooLarge = error { return true }
        if case AgentClientError.http(413, _, _, _) = error { return true }
        return false
    }

    private func recoverRevisionConflict(id: String, staleSource: Source, message: String?) async throws -> Bool {
        guard let sessionID = UUID(uuidString: id) else { return false }
        if staleSource.envelope.deleted, message?.localizedStandardContains("deleted") == true {
            var updated = state
            updated.sources.removeValue(forKey: id)
            try await commitAsync(updated, persist: false)
            return true
        }
        do {
            let summary = try await archive.recordingSummary(sessionID: sessionID)
            let fresh = try await stage(summary, allowEmptyInitial: false, checkpoint: false, forceRebuild: true)
            if fresh.envelope != staleSource.envelope {
                try await deliver(fresh, checkpoint: false)
                return true
            }
            // If Mac already holds a strictly newer revision from this phone (e.g. lost receipt before state save),
            // drop the stale local entry so the next archive update re-stages cleanly.
            if message?.localizedStandardContains("stale or deleted") == true {
                var updated = state
                updated.sources.removeValue(forKey: id)
                try await commitAsync(updated, persist: false)
                return true
            }
            return false
        } catch ArchiveError.sessionDeleted {
            if message?.localizedStandardContains("deleted") == true {
                var updated = state
                updated.sources.removeValue(forKey: id)
                try await commitAsync(updated, persist: false)
                return true
            }
            let tombstone = Source(envelope: staleSource.envelope.tombstone())
            var updated = state; updated.sources[id] = tombstone
            try await commitAsync(updated, persist: false)
            try await deliver(tombstone, checkpoint: false)
            return true
        } catch ArchiveError.missingTranscript, ArchiveError.projectionConflict {
            return false
        }
    }

    private func checkpointSources() async throws {
        if stateNeedsPersistence { try await commitAsync(state) }
    }

    private func downloadMemories(owner: UUID) async throws {
        let (snapshot, revision) = try await client.notebookChanges(
            workspace: state.connection.workspaceID, cached: memories, since: notebookRevision, pageSize: 25)
        try Task.checkCancellation()
        guard memoryGeneration == owner else { throw CancellationError() }
        let syncedAt = Date()
        guard let items = snapshot else {
            lastSynced = syncedAt
            lastLiveMemorySyncAt = syncedAt
            return
        }
        let cached = MemoryCache(libraryID: state.libraryID, instanceID: state.connection.instanceID,
                                 workspaceID: state.connection.workspaceID,
                                 memories: items, revision: revision, lastSynced: syncedAt)
        try await memoryWriter.write(cached, to: memoryFile)
        let resolvedFallback = await Task.detached(priority: .utility) {
            DreamBriefingDocument.resolve(from: items)
        }.value
        try Task.checkCancellation()
        guard memoryGeneration == owner else { throw CancellationError() }
        setMemories(items, precomputedFallback: resolvedFallback)
        hasLiveMemories = true
        notebookRevision = revision
        lastSynced = cached.lastSynced
        lastLiveMemorySyncAt = syncedAt
    }

    private func setMemories(_ items: [ContextMemory], precomputedFallback: DreamBriefingDocument?? = nil) {
        if memories != items {
            memories = items
            let resolved = precomputedFallback ?? DreamBriefingDocument.resolve(from: items)
            if cachedFallbackBriefing != resolved {
                cachedFallbackBriefing = resolved
            }
        } else if cachedFallbackBriefing == nil, !items.isEmpty {
            let resolved = precomputedFallback ?? DreamBriefingDocument.resolve(from: items)
            if resolved != nil {
                cachedFallbackBriefing = resolved
            }
        }
    }

    private func commitMeta(_ updated: State) throws {
        try Task.checkCancellation()
        let hasPending: Bool? = sourcesHydrated
            ? updated.sources.values.contains { $0.receipt == nil && $0.deliveryFailure == nil }
            : pendingSourcesHint
        let meta = Meta(
            libraryID: updated.libraryID,
            instanceID: updated.connection.instanceID,
            workspaceID: updated.connection.workspaceID,
            lastSourcesSent: updated.lastSourcesSent,
            sourceChangeRevision: updated.sourceChangeRevision,
            deliveredChangeRevision: updated.deliveredChangeRevision,
            examinedChangeRevision: updated.examinedChangeRevision,
            illustrationRefreshPending: updated.illustrationRefreshPending,
            illustrationDownloadIncomplete: updated.illustrationDownloadIncomplete,
            hasPendingSources: hasPending
        )
        try JSONEncoder().encode(meta).write(to: metaFile, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        hasLoadedMetaOverride = true
        state = updated
    }

    private func commitAsync(_ updated: State, persist: Bool = true) async throws {
        try Task.checkCancellation()
        state = updated
        if !persist {
            stateNeedsPersistence = true
            return
        }
        statePersistGeneration &+= 1
        let gen = statePersistGeneration
        stateNeedsPersistence = false
        let snapshot = updated
        do {
            // Keep the legacy notebook checkpoint for rollback; new reads use memoryFile.
            try await diskWriter.write(snapshot, generation: gen, to: file)
            hasPersistedStateFile = true
            if FileManager.default.fileExists(atPath: metaFile.path) || hasLoadedMetaOverride {
                try? commitMeta(state)
            }
        } catch {
            if statePersistGeneration == gen {
                stateNeedsPersistence = true
            }
            throw error
        }
    }
    enum SyncError: LocalizedError {
        case unavailable, identity, missingSourceTime, sourceChanged, invalidPagination
        var errorDescription: String? {
            switch self {
            case .unavailable: String(localized: "Mac 连接缺少资料同步地址，请更新连接信息。")
            case .identity: String(localized: "资料同步身份不一致，已保留本机资料并停止发送。")
            case .missingSourceTime: String(localized: "录音片段缺少原始时间，尚未同步。")
            case .sourceChanged: String(localized: "引用的录音稿已变化，请从转录页重新选择，任务尚未发送。")
            case .invalidPagination: String(localized: "Mac 返回了重复的记忆分页，原缓存已保留。")
            }
        }
    }
}
