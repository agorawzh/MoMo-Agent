import CryptoKit
import Foundation
import Observation

public struct RemoteTask: Codable, Sendable, Identifiable, Equatable {
    public enum DeliveryFailure: String, Codable, Sendable {
        case macUpgradeRequired, recordingReferenceChanged
    }

    public let id: UUID
    public let sessionID: String
    public let input: String
    public let createdAt: Date
    public fileprivate(set) var firstAttemptAt: Date?
    public fileprivate(set) var deliveryStartedAt: Date?
    public fileprivate(set) var sourcesPreparedAt: Date?
    public fileprivate(set) var admittedAt: Date?
    public fileprivate(set) var firstTextReceivedAt: Date?
    public fileprivate(set) var firstCommittedTextAt: Date?
    public fileprivate(set) var replayBefore: Date?
    public fileprivate(set) var run: AgentRun?
    public fileprivate(set) var needsReview: Bool = false
    public fileprivate(set) var stopRequested: Bool = false
    public fileprivate(set) var lastError: String?
    public fileprivate(set) var deliveryFailure: DeliveryFailure? = nil
    public fileprivate(set) var retryableDeliveryError: Bool?
    public fileprivate(set) var lastConfirmedAt: Date?
    public fileprivate(set) var reply: RemoteReply?
    public fileprivate(set) var backgroundMessageIDs: [Int]?
    public fileprivate(set) var replyReceivedAt: [Date]?
    public fileprivate(set) var targetWorkID: String?
    public fileprivate(set) var steeringRecovered: Bool?
    public fileprivate(set) var targetRunID: String?
    public fileprivate(set) var targetGeneration: Int?
    public fileprivate(set) var finishedAt: Date?
    public fileprivate(set) var attachments: [AgentAttachment]? = nil
    /// Highest shared-conversation server `seq` known on this device when the task was enqueued,
    /// anchoring failed deliveries in their original timeline slot even when clocks skew.
    public fileprivate(set) var afterMessageSeq: Int? = nil

    public var isFinished: Bool { run?.isTerminal == true }
    public var isPending: Bool { !isFinished && steeringRecovered != true }
    public var deliveryFailed: Bool { steeringRecovered != true && (run == nil || run?.status == "not_applied") && (needsReview || (lastError != nil && retryableDeliveryError != true)) }
    public var isAwaitingReply: Bool {
        guard isPending, !needsReview, !stopRequested, lastError == nil,
              run.map({ ["started", "queued", "running"].contains($0.status) }) ?? true,
              run?.pendingControls?.isEmpty != false, run?.output?.isEmpty != false,
              reply?.messages.isEmpty != false else { return false }
        return true
    }
}

/// Owns durable delivery and snapshots. Window/process lifetime never owns the Mac run.
@MainActor @Observable
public final class RemoteTaskStore {
    public private(set) var tasks: [RemoteTask] { didSet { tasksRevision &+= 1; syncIsEmpty() } }
    public private(set) var draft: String { didSet { syncHasDraftContent() } }
    public private(set) var draftAttachments: [AgentAttachment] = [] { didSet { syncHasDraftContent() } }
    public private(set) var hasDraftContent = false
    public private(set) var isEmpty = true
    /// Incremented only when `draft` changes from an external source (send clear, todo prefill,
    /// supplement restore, voice append, or disk load) so iOS `NativeComposerTextView` never
    /// triggers SwiftUI `updateUIView` loops while the user is typing.
    public private(set) var draftExternalRevision: UInt64 = 0
    /// Incremented by `prefillDraftAndFocus(_:)` so any active composer host focuses once without
    /// duplicating view-local focus tokens or `Task.sleep` hacks.
    public private(set) var composerFocusRevision: UInt64 = 0
    private enum FailureSource { case storage, control, delivery, adoption, discovery, synchronization }
    private var failures: [FailureSource: String] = [:] {
        didSet { syncInteractionFailure() }
    }
    public var failure: String? {
        let sources: [FailureSource] = connectionState == .ready ? [.storage, .control, .delivery, .adoption, .discovery, .synchronization] : [.storage, .control, .delivery]
        return sources.compactMap { failures[$0] }.first
    }
    /// Background reconciliation remains diagnostic state, not a chat banner.
    /// Stored separately and updated only on value changes so discovery/sync failures during
    /// connection recovery never invalidate chat or composer views.
    public private(set) var interactionFailure: String?
    private func syncInteractionFailure() {
        let next = [FailureSource.storage, .control].compactMap { failures[$0] }.first
        if interactionFailure != next {
            interactionFailure = next
        }
    }
    public enum ConnectionState: String, Sendable { case ready, retrying, authenticationRequired, unavailable }
    public private(set) var connectionState: ConnectionState = .ready
    /// Incremented whenever the live connection transitions into a confirmed ready state
    /// (including foreground reconnects where `connectionState` stayed `.ready`).
    public private(set) var connectionReadyRevision: UInt64 = 0
    public private(set) var nextConnectionAttempt: Date?
    @ObservationIgnored public var onAuthenticationRequired: (() -> Void)?
    @ObservationIgnored public var onRunSettled: (() -> Void)?
    @ObservationIgnored public var onAssistantMessage: (() -> Void)?
    @ObservationIgnored public var onConnectionRestored: (() -> Void)?
    @ObservationIgnored public var onConnectionDiagnostic: ((StaticString, ConnectionState, Error?, Date?) -> Void)?
    @ObservationIgnored private var connectionFailures = 0
    @ObservationIgnored private var connectionConfirmation: UInt64 = 0
    @ObservationIgnored private var absorbedInitialStreamSocketFailure = false
    @ObservationIgnored private var confirmedInCurrentForeground = false
    @ObservationIgnored private var serverRetryNotBefore: Date?
    private var serverIsThrottling: Bool { serverRetryNotBefore.map { now() < $0 } ?? false }
    @ObservationIgnored private var lifetime = UUID()
    public private(set) var lastSeenMessageSequence: Int?
    public private(set) var initialMessagesSynced = false
    @ObservationIgnored private var replayHead: Int?
    @ObservationIgnored private var visibleReadSeq = 0
    public var acknowledgedReadSequence: Int { visibleReadSeq }
    @ObservationIgnored private var pendingReadSeq = 0
    @ObservationIgnored private var sendingReadReceipt = false
    public var canContactServer: Bool { connectionState != .authenticationRequired }
    public var connectionMessage: String? {
        switch connectionState {
        case .ready: nil
        case .retrying: "正在连接 Mac"
        case .authenticationRequired: "配对已失效"
        case .unavailable: "暂时无法同步"
        }
    }

    public private(set) var isRefreshing = false
    public private(set) var conversation: SharedConversation?
    public private(set) var messages: [ConversationMessage] = [] { didSet { displayMessagesRevision &+= 1; syncIsEmpty() } }
    public private(set) var sharedRuns: [AgentRun] = [] { didSet { displayMessagesRevision &+= 1 } }
    @ObservationIgnored public private(set) var displayMessagesRevision: UInt64 = 0
    @ObservationIgnored private var tasksRevision: UInt64 = 0
    @ObservationIgnored private var backgroundWorkRevision: UInt64 = 0
    @ObservationIgnored private var cachedDisplayMessages: (revision: UInt64, items: [ConversationMessage])?
    @ObservationIgnored private var cachedTaskActivity: (tasksRev: UInt64, displayRev: UInt64, workRev: UInt64, waitingForReply: Bool, hasActiveTask: Bool)?
    public private(set) var sharedRunReplies: [String: RemoteReply] = [:]
    public private(set) var messageFeedback: [String: String] = [:]
    public private(set) var choiceStates: [String: ChatChoiceState] = [:]
    public private(set) var feedbackSyncEpoch: Int = 0
    @ObservationIgnored public private(set) var feedbackServerTs: Double? = nil
    public var supportsChatFeedback: Bool {
        conversation?.capabilities.chatFeedback == true
    }
    @ObservationIgnored private var chatFeedbackCapabilityProbed = false
    @ObservationIgnored private var feedbackRefreshTask: Task<Void, Never>?
    @ObservationIgnored private var feedbackRefreshPending = false
    @ObservationIgnored private var feedbackMutationCounter: UInt64 = 0
    @ObservationIgnored private var pendingFeedbackMutations: [String: UInt64] = [:]
    @ObservationIgnored private var pendingChoiceMutations: [String: UInt64] = [:]
    @ObservationIgnored private var cachedLearnedPreferences: (value: LearnedPreferencesResponse, fetchedAt: Date)?
    @ObservationIgnored private var learnedPreferencesGeneration: UInt64 = 0
    public private(set) var backgroundWork: [ConversationWork] = [] { didSet { backgroundWorkRevision &+= 1 } }
    public private(set) var workOverview: ConversationWorkOverview?
    public private(set) var scheduledTasks: [ScheduledTask] = []
    public private(set) var scheduledTasksLoaded = false
    public private(set) var providerNotice: ProviderServiceNotice?
    private var dismissedProviderNoticeIDs: [String] = UserDefaults.standard.stringArray(forKey: "MoMoDismissedProviderNoticeIDs") ?? []
    public var activeProviderNotice: ProviderServiceNotice? {
        guard let notice = providerNotice, !dismissedProviderNoticeIDs.contains(notice.id) else { return nil }
        return notice
    }
    public func dismissProviderNotice(_ id: String? = nil) {
        guard let targetID = id ?? providerNotice?.id else { return }
        if !dismissedProviderNoticeIDs.contains(targetID) {
            dismissedProviderNoticeIDs.append(targetID)
            if dismissedProviderNoticeIDs.count > 32 {
                dismissedProviderNoticeIDs = Array(dismissedProviderNoticeIDs.suffix(32))
            }
            UserDefaults.standard.set(dismissedProviderNoticeIDs, forKey: "MoMoDismissedProviderNoticeIDs")
        }
    }
    public func clearProviderNotice() {
        providerNotice = nil
    }
    public private(set) var messageCursor = 0
    public private(set) var steeringTarget: AgentRun?
    private var controlsInFlight: Set<String> = []
    private struct Cancellation: Codable, Sendable { let operationID: UUID; let generation: Int; var targetRunID: String? = nil }
    private var pendingCancellations: [String: Cancellation] = [:]
    private var pendingReports: [String: UUID] = [:]
    private var recoveredSupplements: Set<String> = []
    @ObservationIgnored private var adoptedLegacy = false
    @ObservationIgnored private var refreshConversationOnRecovery = false
    @ObservationIgnored private var adoptingLegacy = false
    public func isControlInFlight(_ key: String) -> Bool { controlsInFlight.contains(key) }
    public func title(for run: AgentRun) -> String {
        run.title ?? messages.first(where: { $0.runID == run.runID && $0.role == "user" })?.content ?? "任务"
    }
    public func canSteer(_ run: AgentRun) -> Bool {
        run.status == "running" && run.pendingControls?.isEmpty != false && run.waitReason == nil &&
        run.cancelRequested != true && run.executionGeneration != nil && run.workID != nil
    }
    @discardableResult public func restoreAsNewMessage(_ task: RemoteTask) -> Bool {
        guard draft.isEmpty, draftAttachments.isEmpty,
              let current = tasks.first(where: { $0.id == task.id }), current.deliveryFailed else { return false }
        let oldTarget = steeringTarget
        var updated = tasks
        var dirtyIDs: [UUID] = []
        if let index = updated.firstIndex(where: { $0.id == task.id }) {
            updated[index].steeringRecovered = true
            updated[index].needsReview = false
            dirtyIDs.append(updated[index].id)
        }
        let attachments = (current.attachments ?? []).filter {
            current.deliveryFailure != .recordingReferenceChanged || $0.recording == nil
        }
        do {
            try persistOutbox(tasks: updated, draft: current.input, draftAttachments: attachments, steeringTarget: nil, dirtyTaskIDs: dirtyIDs)
            steeringTarget = nil
            tasks = updated; draft = current.input; draftAttachments = attachments; draftExternalRevision &+= 1
            return true
        }
        catch { steeringTarget = oldTarget; failures[.storage] = error.localizedDescription; return false }
    }
    @discardableResult public func reselectRecording(id: UUID) throws -> Bool {
        guard let task = tasks.first(where: { $0.id == id }),
              task.deliveryFailure == .recordingReferenceChanged, task.deliveryFailed else { return false }
        guard draft.isEmpty, draftAttachments.isEmpty else { throw StoreError.draftOccupied }
        return restoreAsNewMessage(task)
    }

    public var rejectedSharedSupplements: [ConversationMessage] {
        messages.filter { message in message.deliveryState == "not_applied" && !recoveredSupplements.contains(message.id) &&
            !tasks.contains(where: { $0.id == message.operationID && $0.steeringRecovered == true }) }
    }
    @discardableResult public func restoreAsNewMessage(_ message: ConversationMessage) -> Bool {
        guard draft.isEmpty, let current = rejectedSharedSupplements.first(where: { $0.id == message.id }) else { return false }
        let oldTarget = steeringTarget
        steeringTarget = nil; recoveredSupplements.insert(current.id)
        var updated = tasks
        if let index = updated.firstIndex(where: { $0.id == current.operationID }) { updated[index].steeringRecovered = true; updated[index].needsReview = false }
        do { try persist(tasks: updated, draft: current.content); tasks = updated; draft = current.content; draftExternalRevision &+= 1; return true }
        catch { recoveredSupplements.remove(current.id); steeringTarget = oldTarget; return false }
    }
    public var firstUnreadMessageID: String? {
        guard let lastSeenMessageSequence else { return nil }
        return messages.first { $0.seq > lastSeenMessageSequence && $0.sourceSession == nil && $0.role == "assistant" }?.id
    }

    public var chatEntryReady: Bool {
        lastSeenMessageSequence != nil && initialMessagesSynced
    }

    /// Server facts rendered as system notices, never persisted as model messages or cursors.
    public var displayMessages: [ConversationMessage] {
        _ = messages.count
        _ = sharedRuns.count
        if let cached = cachedDisplayMessages, cached.revision == displayMessagesRevision {
            return cached.items
        }
        let ordered = messages.sorted {
            if ($0.sourceSession == nil) != ($1.sourceSession == nil) { return $0.sourceSession != nil }
            return $0.seq < $1.seq
        }
        let failures = sharedRuns.filter { ["failed", "cancelled", "interrupted"].contains($0.status) }
        let byRun = Dictionary(failures.map { ($0.runID, $0) }, uniquingKeysWith: { _, last in last })
        var lastMessage: [String: String] = [:]
        for row in ordered { if let run = row.runID { lastMessage[run] = row.id } }
        func notice(_ run: AgentRun, after row: ConversationMessage?) -> ConversationMessage {
            let text = run.status == "failed" ? "这次请求未完成。" + (run.error.map { "\n" + $0 } ?? "") : "已停止。"
            return ConversationMessage(id: "run-status-" + run.runID, seq: row?.seq ?? 0, role: "system", content: text,
                createdAt: row?.createdAt ?? 0, operationID: nil, runID: run.runID, sourceSession: row?.sourceSession)
        }
        var result: [ConversationMessage] = []
        result.reserveCapacity(ordered.count + failures.count)
        for row in ordered {
            result.append(row)
            if row.deliveryState == "not_applied" {
                result.append(ConversationMessage(id: "delivery-" + row.id, seq: row.seq, role: "system", content: "这条补充未应用。", createdAt: row.createdAt, operationID: nil, runID: nil))
            }
            if let id = row.runID, lastMessage[id] == row.id, let run = byRun[id] { result.append(notice(run, after: row)) }
        }
        cachedDisplayMessages = (displayMessagesRevision, result)
        return result
    }
    private var sharedSessionID: String { "momo-main-" + connection.assistantID.uuidString.lowercased() }
    @ObservationIgnored public private(set) var connection: AgentConnection
    @ObservationIgnored private var client: AgentClient
    @ObservationIgnored private let file: URL
    @ObservationIgnored private let sessionID: String
    @ObservationIgnored private var observing: Task<Void, Never>?
    public var isObserving: Bool { observing != nil }
    @ObservationIgnored private var observationID: UUID?
    @ObservationIgnored private var eventTasks: [UUID: Task<Void, Never>] = [:]
    @ObservationIgnored private var subscription: ConversationSubscription?
    private static let knownRunStatuses: Set<String> = [
        "started", "queued", "running", "steering", "stopping",
        "waiting_for_approval", "waiting_for_input", "waiting_for_computer",
        "not_applied", "completed", "failed", "cancelled", "interrupted"
    ]
    public static let persistedHotTailLimit = 50
    public static let historyPageSize = 50

    private var supportsCursorPagination: Bool {
        conversation?.capabilities.conversationEvents == true
    }

    public enum NotificationCatchUpOutcome: Equatable, Sendable {
        case satisfied
        case exhausted
        case needsRetry
    }

    private enum InboxReadLane {
        case passive
        case notification
    }

    private enum OlderPageResult {
        case loaded
        case reachedBeginning
        case failed
    }

    @ObservationIgnored private var loadingOlderMessages: Task<OlderPageResult, Never>?
    @ObservationIgnored private var loadingOlderMessagesID: UUID?
    @ObservationIgnored private var loadingOlderMessagesForNotification = false
    @ObservationIgnored private var catchingUpInbox: Task<Bool, Never>?
    @ObservationIgnored private var catchingUpInboxID: UUID?
    @ObservationIgnored private var catchingUpNotificationInbox: Task<Bool, Never>?
    private enum PendingNotificationTarget: Equatable {
        case message(String)
        case latestSnapshot
    }
    @ObservationIgnored private var catchingUpNotificationInboxID: UUID?
    @ObservationIgnored private var pendingNotificationTarget: PendingNotificationTarget?
    @ObservationIgnored private var pendingNotificationSettled: ((NotificationCatchUpOutcome) -> Void)?
    @ObservationIgnored private var notificationCatchUp: Task<Void, Never>?
    @ObservationIgnored private var notificationCatchUpID: UUID?
    @ObservationIgnored private var notificationRetryTimer: Task<Void, Never>?
    @ObservationIgnored private var notificationRetryAttempt = 0
    @ObservationIgnored private static let notificationRetryDelays: [Duration] = [
        .milliseconds(600), .milliseconds(1_500), .seconds(3), .seconds(6)
    ]
    @ObservationIgnored private var retryNotificationAfterRead = false
    @ObservationIgnored private var inNotificationSnapshotConfirmation = false
    @ObservationIgnored private var transportRecoveryGeneration: UInt64 = 0
    @ObservationIgnored private var activeNotificationCatchUpGeneration: UInt64 = 0
    @ObservationIgnored private var subscriptionReadyEpoch: UInt64 = 0
    @ObservationIgnored private var staleSubscriptionEpoch: UInt64?
    public var hasPendingNotificationCatchUp: Bool {
        pendingNotificationTarget != nil
    }
    public var hasActiveNotificationCatchUp: Bool {
        notificationCatchUp != nil || catchingUpNotificationInbox != nil || loadingOlderMessagesForNotification
    }
    @ObservationIgnored private var snapshotRunHistory: Task<Void, Never>?
    @ObservationIgnored private var snapshotRunsBefore: Int?
    public private(set) var eventCursor: Int?
    private var olderMessagesBefore: Int?
    public var hasOlderMessages: Bool { olderMessagesBefore != nil }
    public private(set) var isLoadingOlderMessages = false
    public private(set) var olderMessagesError: String?
    @ObservationIgnored private var warming: Task<Void, Never>?
    @ObservationIgnored private var eventTaskIDs: [UUID: UUID] = [:]
    @ObservationIgnored private var inFlightSubmissions: Set<UUID> = []
    @ObservationIgnored private var freshUserTaskIDs: Set<UUID> = []
    @ObservationIgnored private var serialSubmissionInFlight = false
    @ObservationIgnored private var cachedCapabilities: (value: AgentCapabilities, until: Date)?
    @ObservationIgnored private var loadingCapabilities: Task<AgentCapabilities, Error>?
    @ObservationIgnored private var draftSaveWorkItem: DispatchWorkItem?
    @ObservationIgnored private var draftDirty = false
    @ObservationIgnored private var draftRevision: UInt64 = 0
    @ObservationIgnored private var outboxRevision: UInt64 = 0
    @ObservationIgnored private var dirtyTaskRevisions: [UUID: UInt64] = [:]
    @ObservationIgnored private var dirtyMessageRevisions: [String: UInt64] = [:]
    @ObservationIgnored private var dirtySharedRunsOutboxRev: UInt64 = 0
    @ObservationIgnored private var outboxCursorBlockedGeneration: UInt64 = 0
    @ObservationIgnored private var lastCommittedJournalGeneration: UInt64 = 0
    @ObservationIgnored private var checkpointSaveTask: Task<Void, Never>?
    @ObservationIgnored private var journalDirty = false
    @ObservationIgnored private var persistGeneration: UInt64 = 0
    @ObservationIgnored private let journalWriter: JournalWriter
    @ObservationIgnored private let draftWriter: DraftWriter
    @ObservationIgnored private let outboxWriter: OutboxWriter
    @ObservationIgnored private var pendingMessagePosts: [UUID: Task<AgentRun, Error>] = [:]
    @ObservationIgnored private var pendingAttachmentUploads: [UUID: (generation: UInt64, task: Task<AgentClient.UploadedAttachmentReceipt, Error>)] = [:]
    @ObservationIgnored public var prepareSubmission: ((RemoteTask) async throws -> Void)?
    /// Invoked when the Mac SSE stream pushes an ephemeral domain invalidation (`resource.changed`)
    /// so illustrations, memories, summaries, Today, transcripts, and voiceprints refresh immediately.
    @ObservationIgnored public var onResourceInvalidated: ((ConversationDomainResource) -> Void)?
    /// Invoked when a targeted notification catch-up hits a transient socket/link error so the
    /// transport supervisor can trigger silent-socket checks or alternate-route failover without
    /// putting chat outbox sends into global backoff.
    @ObservationIgnored public var onNotificationCatchUpLinkFailure: ((Error) -> Void)?
    @ObservationIgnored private let now: () -> Date
    #if DEBUG
    @ObservationIgnored public var journalWriteCount: Int { journalWriter.writeCount }
    @ObservationIgnored public var draftSidecarWriteCount: Int { draftWriter.writeCount }
    @ObservationIgnored public var outboxSidecarWriteCount: Int { outboxWriter.writeCount }
    #endif

    private struct OutboxSidecar: Codable, Sendable {
        let revision: UInt64
        let draft: String
        let draftRevision: UInt64
        let draftAttachments: [AgentAttachment]
        let steeringTarget: AgentRun?
        let tasks: [RemoteTask]
        var deltaMessages: [ConversationMessage] = []
        var hasEventCursor: Bool = false
        var eventCursor: Int? = nil
        var hasMessageCursor: Bool = false
        var messageCursor: Int? = nil
        var sharedRuns: [AgentRun]? = nil
    }

    /// Tiny write-ahead sidecar (`tasks.json.outbox`) for crash-before-wire durability on
    /// client-authored outbox mutations and live SSE delta commits. Holds only the 1-N dirty
    /// tasks/messages since the last full `tasks.json` consolidation (~500 B vs multi-MB
    /// `tasks.json`) on its own `ioLock` so `@MainActor` send/submit/SSE paths never stall
    /// encoding 900+ historical messages or priority-inverting behind `.utility` `JournalWriter` fsyncs.
    private final class OutboxWriter: @unchecked Sendable {
        let file: URL
        private let journalFile: URL
        private let stateLock = NSLock()
        private let ioLock = NSLock()
        private let ioQueue = DispatchQueue(label: "app.momoagent.outbox-writer", qos: .utility)
        private var latestCommittedRevision: UInt64 = 0
        private var staged: OutboxSidecar?
        private var drainScheduled = false
        private var invalidated = false
        #if DEBUG
        private var writes = 0
        var writeCount: Int { stateLock.withLock { writes } }
        #endif

        init(journalFile: URL) {
            self.journalFile = journalFile
            self.file = journalFile.appendingPathExtension("outbox")
        }

        func seedCommittedRevision(_ revision: UInt64) {
            stateLock.withLock {
                if revision > latestCommittedRevision { latestCommittedRevision = revision }
            }
        }

        func stage(_ sidecar: OutboxSidecar) {
            stateLock.withLock {
                guard !invalidated else { return }
                if sidecar.revision > latestCommittedRevision, (staged?.revision ?? 0) < sidecar.revision {
                    staged = sidecar
                }
            }
        }

        func scheduleBackgroundDrain(onResult: @escaping @Sendable (Error?) -> Void) {
            let shouldStart = stateLock.withLock { () -> Bool in
                guard !invalidated, !drainScheduled else { return false }
                drainScheduled = true
                return true
            }
            guard shouldStart else { return }
            ioQueue.async { [weak self] in
                guard let self else { return }
                self.drainLoop(onResult: onResult)
            }
        }

        private func drainLoop(onResult: @escaping @Sendable (Error?) -> Void) {
            while true {
                let next: OutboxSidecar? = stateLock.withLock {
                    guard !invalidated, let s = staged, s.revision > latestCommittedRevision else {
                        staged = nil
                        drainScheduled = false
                        return nil
                    }
                    return s
                }
                guard let next else { return }
                do {
                    try writeSidecar(next)
                    onResult(nil)
                } catch {
                    stateLock.withLock { drainScheduled = false }
                    onResult(error)
                    return
                }
            }
        }

        func writeOffMain(_ sidecar: OutboxSidecar) async throws {
            stage(sidecar)
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                ioQueue.async { [weak self] in
                    guard let self else {
                        continuation.resume()
                        return
                    }
                    do {
                        try self.writeSidecar(sidecar)
                        continuation.resume()
                    } catch {
                        continuation.resume(throwing: error)
                    }
                }
            }
        }

        func flushStagedIfNeeded() throws {
            let pending: OutboxSidecar? = stateLock.withLock {
                guard !invalidated, let s = staged, s.revision > latestCommittedRevision else {
                    staged = nil
                    return nil
                }
                return s
            }
            guard let pending else { return }
            try writeSidecar(pending)
        }

        func writeSync(_ sidecar: OutboxSidecar) throws {
            stage(sidecar)
            try writeSidecar(sidecar)
        }

        private func writeSidecar(_ sidecar: OutboxSidecar) throws {
            var isDirectory: ObjCBool = false
            guard FileManager.default.fileExists(atPath: journalFile.path, isDirectory: &isDirectory),
                  !isDirectory.boolValue else {
                throw CocoaError(.fileWriteUnknown)
            }
            let data = try JSONEncoder().encode(sidecar)
            try ioLock.withLock {
                let shouldWrite = stateLock.withLock { !invalidated && sidecar.revision > latestCommittedRevision }
                guard shouldWrite else { return }
                try data.write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
                stateLock.withLock {
                    if sidecar.revision > latestCommittedRevision {
                        latestCommittedRevision = sidecar.revision
                    }
                    if let current = staged, current.revision <= sidecar.revision {
                        staged = nil
                    }
                    #if DEBUG
                    writes += 1
                    #endif
                }
            }
        }

        func clearSyncIfNotNewer(than revision: UInt64) {
            let shouldRemove = stateLock.withLock { () -> Bool in
                if revision > latestCommittedRevision { latestCommittedRevision = revision }
                if let current = staged, current.revision <= revision { staged = nil }
                return !invalidated && latestCommittedRevision <= revision && (staged?.revision ?? 0) <= revision
            }
            guard shouldRemove else { return }
            ioLock.withLock {
                let stillClean = stateLock.withLock { !invalidated && latestCommittedRevision <= revision && (staged?.revision ?? 0) <= revision }
                guard stillClean else { return }
                try? FileManager.default.removeItem(at: file)
            }
        }

        func clearIfNotNewer(than revision: UInt64) {
            let shouldScheduleRemove = stateLock.withLock { () -> Bool in
                if revision > latestCommittedRevision { latestCommittedRevision = revision }
                if let current = staged, current.revision <= revision { staged = nil }
                return !invalidated && latestCommittedRevision <= revision && (staged?.revision ?? 0) <= revision
            }
            guard shouldScheduleRemove else { return }
            ioQueue.async { [weak self] in
                guard let self else { return }
                self.ioLock.withLock {
                    let stillClean = self.stateLock.withLock { !self.invalidated && self.latestCommittedRevision <= revision && (self.staged?.revision ?? 0) <= revision }
                    guard stillClean else { return }
                    try? FileManager.default.removeItem(at: self.file)
                }
            }
        }

        func invalidate() {
            stateLock.withLock {
                invalidated = true
                staged = nil
            }
        }
    }

    private struct DraftSidecar: Codable, Sendable {
        let draft: String
        let revision: UInt64
    }

    private final class DraftWriter: @unchecked Sendable {
        let file: URL
        private let stateLock = NSLock()
        private let ioLock = NSLock()
        private let ioQueue = DispatchQueue(label: "app.momoagent.draft-writer", qos: .utility)
        private var latestCommittedRevision: UInt64 = 0
        private var staged: DraftSidecar?
        private var drainScheduled = false
        private var invalidated = false
        #if DEBUG
        private var writes = 0
        var writeCount: Int { stateLock.withLock { writes } }
        #endif

        init(journalFile: URL) {
            self.file = journalFile.appendingPathExtension("draft")
        }

        func seedCommittedRevision(_ revision: UInt64) {
            stateLock.withLock {
                if revision > latestCommittedRevision { latestCommittedRevision = revision }
            }
        }

        func stage(_ draft: String, revision: UInt64) {
            stateLock.withLock {
                guard !invalidated else { return }
                if revision > latestCommittedRevision, (staged?.revision ?? 0) < revision {
                    staged = DraftSidecar(draft: draft, revision: revision)
                }
            }
        }

        func scheduleBackgroundDrain(onResult: @escaping @Sendable (Error?) -> Void) {
            let shouldStart = stateLock.withLock { () -> Bool in
                guard !invalidated, !drainScheduled else { return false }
                drainScheduled = true
                return true
            }
            guard shouldStart else { return }
            ioQueue.async { [weak self] in
                guard let self else { return }
                self.drainLoop(onResult: onResult)
            }
        }

        private func drainLoop(onResult: @escaping @Sendable (Error?) -> Void) {
            while true {
                let next: DraftSidecar? = stateLock.withLock {
                    guard !invalidated, let s = staged, s.revision > latestCommittedRevision else {
                        staged = nil
                        drainScheduled = false
                        return nil
                    }
                    return s
                }
                guard let next else { return }
                do {
                    try writeSidecar(next)
                    onResult(nil)
                } catch {
                    stateLock.withLock { drainScheduled = false }
                    onResult(error)
                    return
                }
            }
        }

        func writeSync(_ draft: String, revision: UInt64) throws {
            let sidecar = DraftSidecar(draft: draft, revision: revision)
            stage(draft, revision: revision)
            try writeSidecar(sidecar)
        }

        func flushStagedIfNeeded() throws {
            let pending: DraftSidecar? = stateLock.withLock {
                guard !invalidated, let s = staged, s.revision > latestCommittedRevision else {
                    staged = nil
                    return nil
                }
                return s
            }
            guard let pending else { return }
            try writeSidecar(pending)
        }

        func clearIfNotNewer(than revision: UInt64) {
            let shouldScheduleRemove = stateLock.withLock { () -> Bool in
                if revision > latestCommittedRevision { latestCommittedRevision = revision }
                if let s = staged, s.revision <= revision {
                    staged = nil
                }
                return !invalidated && staged == nil
            }
            guard shouldScheduleRemove else { return }
            ioQueue.async { [weak self] in
                guard let self else { return }
                self.ioLock.withLock {
                    let stillClean = self.stateLock.withLock { !self.invalidated && self.staged == nil && self.latestCommittedRevision <= revision }
                    guard stillClean else { return }
                    try? FileManager.default.removeItem(at: self.file)
                }
            }
        }

        func invalidate() {
            stateLock.withLock {
                invalidated = true
                staged = nil
                drainScheduled = false
            }
        }

        private func writeSidecar(_ sidecar: DraftSidecar) throws {
            let data = try JSONEncoder().encode(sidecar)
            try ioLock.withLock {
                let shouldWrite = stateLock.withLock { !invalidated && sidecar.revision > latestCommittedRevision }
                guard shouldWrite else { return }
                try data.write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
                stateLock.withLock {
                    if sidecar.revision > latestCommittedRevision {
                        latestCommittedRevision = sidecar.revision
                    }
                    if let s = staged, s.revision <= sidecar.revision {
                        staged = nil
                    }
                    #if DEBUG
                    writes += 1
                    #endif
                }
            }
        }
    }

    private final class JournalWriter: @unchecked Sendable {
        private let file: URL
        /// Protects only tiny in-memory staging fields (<1us); NEVER held across JSON encoding or disk I/O
        /// so `@MainActor` `stage()` can never priority-invert behind `.utility` flash fsyncs.
        private let stateLock = NSLock()
        /// Serializes disk writes off the main actor.
        private let ioLock = NSLock()
        private let ioQueue = DispatchQueue(label: "app.momoagent.journal-writer", qos: .utility)
        private var latestGeneration: UInt64 = 0
        private var staged: (doc: Document, generation: UInt64)?
        private var drainScheduled = false
        private var invalidated = false
        #if DEBUG
        private var writes = 0
        var writeCount: Int { stateLock.withLock { writes } }
        #endif

        init(file: URL) { self.file = file }

        func stage(_ doc: Document, generation: UInt64) {
            stateLock.withLock {
                guard !invalidated else { return }
                if generation > latestGeneration, (staged?.generation ?? 0) < generation {
                    staged = (doc, generation)
                }
            }
        }

        func scheduleBackgroundDrain(onResult: @escaping @Sendable (UInt64, UInt64, UInt64, Error?) -> Void) {
            let shouldStart = stateLock.withLock { () -> Bool in
                guard !invalidated, !drainScheduled else { return false }
                drainScheduled = true
                return true
            }
            guard shouldStart else { return }
            ioQueue.async { [weak self] in
                guard let self else { return }
                self.drainLoop(onResult: onResult)
            }
        }

        private func drainLoop(onResult: @escaping @Sendable (UInt64, UInt64, UInt64, Error?) -> Void) {
            while true {
                let next: (doc: Document, generation: UInt64)? = stateLock.withLock {
                    guard !invalidated, let s = staged, s.generation > latestGeneration else {
                        staged = nil
                        drainScheduled = false
                        return nil
                    }
                    // Keep `staged` intact until `writeData` commits `latestGeneration` so a synchronous
                    // `flushStagedIfNeeded()` during app backgrounding never returns before disk write completes.
                    return s
                }
                guard let next else { return }
                let committedDraftRev = next.doc.draftRevision ?? 0
                let committedOutboxRev = next.doc.outboxRevision ?? 0
                do {
                    let data = try JSONEncoder().encode(next.doc)
                    try writeData(data, generation: next.generation)
                    onResult(next.generation, committedDraftRev, committedOutboxRev, nil)
                } catch {
                    stateLock.withLock { drainScheduled = false }
                    onResult(next.generation, committedDraftRev, committedOutboxRev, error)
                    return
                }
            }
        }

        func flushStagedIfNeeded() throws {
            let pending: (doc: Document, generation: UInt64)? = stateLock.withLock {
                guard !invalidated, let s = staged, s.generation > latestGeneration else {
                    staged = nil
                    return nil
                }
                return s
            }
            guard let pending else { return }
            let data = try JSONEncoder().encode(pending.doc)
            try writeData(data, generation: pending.generation)
        }

        func invalidate() {
            stateLock.withLock {
                invalidated = true
                staged = nil
                drainScheduled = false
            }
        }

        func writeData(_ data: Data, generation: UInt64) throws {
            try ioLock.withLock {
                let shouldWrite = stateLock.withLock { !invalidated && generation > latestGeneration }
                guard shouldWrite else { return }
                try data.write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
                stateLock.withLock {
                    if generation > latestGeneration {
                        latestGeneration = generation
                    }
                    if let s = staged, s.generation <= generation {
                        staged = nil
                    }
                    #if DEBUG
                    writes += 1
                    #endif
                }
            }
        }
    }

    private struct Document: Codable, Sendable {
        var schemaVersion = 2
        let connection: AgentConnection
        let sessionID: String
        let draft: String
        var draftRevision: UInt64? = nil
        var outboxRevision: UInt64? = nil
        var draftAttachments: [AgentAttachment]? = nil
        let tasks: [RemoteTask]
        var conversation: SharedConversation? = nil
        var messages: [ConversationMessage]? = nil
        var lastSeenMessageSequence: Int? = nil
        var messageCursor: Int? = nil
        var eventCursor: Int? = nil
        var olderMessagesBefore: Int? = nil
        var snapshotRunsBefore: Int? = nil
        var sharedRuns: [AgentRun]? = nil
        var backgroundWork: [ConversationWork]? = nil
        var workOverview: ConversationWorkOverview? = nil
        var steeringTarget: AgentRun? = nil
        var pendingCancellations: [String: Cancellation]? = nil
        var pendingReports: [String: UUID]? = nil
        var recoveredSupplements: Set<String>? = nil
        var messageFeedback: [String: String]? = nil
        var choiceStates: [String: ChatChoiceState]? = nil
        var feedbackServerTs: Double? = nil
    }

    public init(file: URL, connection: AgentConnection, client: AgentClient, now: @escaping () -> Date = Date.init) throws {
        self.file = file
        self.journalWriter = JournalWriter(file: file)
        self.draftWriter = DraftWriter(journalFile: file)
        self.outboxWriter = OutboxWriter(journalFile: file)
        self.connection = connection; self.client = client; self.now = now
        if FileManager.default.fileExists(atPath: file.path) {
            var raw = try Data(contentsOf: file)
            let migratedLegacyPrefix: Bool
            if let text = String(data: raw, encoding: .utf8),
               text.contains("\"wml-") || text.contains("\"run_wml_") || text.contains("\"wml_completion_") || text.contains("\"mcp__wml_computer__") || text.contains("watchmylife://source/") {
                let migrated = text
                    .replacingOccurrences(of: "\"wml-", with: "\"momo-")
                    .replacingOccurrences(of: "\"run_wml_", with: "\"run_momo_")
                    .replacingOccurrences(of: "\"wml_completion_", with: "\"momo_completion_")
                    .replacingOccurrences(of: "\"mcp__wml_computer__", with: "\"mcp__momo_computer__")
                    .replacingOccurrences(of: "watchmylife://source/", with: "momoagent://source/")
                raw = Data(migrated.utf8)
                migratedLegacyPrefix = true
            } else {
                migratedLegacyPrefix = false
            }
            let saved = try JSONDecoder().decode(Document.self, from: raw)
            guard [1, 2].contains(saved.schemaVersion), saved.connection.hasSameIdentity(as: connection),
                  !saved.sessionID.isEmpty, Set(saved.tasks.map(\.id)).count == saved.tasks.count,
                  saved.tasks.allSatisfy({ $0.sessionID == saved.sessionID || $0.sessionID == "momo-main-" + connection.assistantID.uuidString.lowercased() }) else {
                throw StoreError.invalidJournal
            }
            var resolvedTasks = saved.tasks
            var resolvedDraft = saved.draft
            var resolvedDraftRev = saved.draftRevision ?? 0
            var resolvedDraftAttachments = saved.draftAttachments ?? []
            var resolvedSteeringTarget = saved.steeringTarget
            var resolvedMessages = saved.messages ?? []
            var resolvedMessageCursor = saved.messageCursor ?? 0
            var resolvedEventCursor = saved.eventCursor
            var resolvedSharedRuns = saved.sharedRuns ?? []
            var resolvedOutboxRev = saved.outboxRevision ?? 0
            var restoredDirtyTasks: [UUID: UInt64] = [:]
            var restoredDirtyMessages: [String: UInt64] = [:]
            var restoredDirtySharedRunsRev: UInt64 = 0
            var needsConsolidation = false
            if FileManager.default.fileExists(atPath: outboxWriter.file.path),
               let outboxData = try? Data(contentsOf: outboxWriter.file),
               let outbox = try? JSONDecoder().decode(OutboxSidecar.self, from: outboxData),
               outbox.revision > resolvedOutboxRev {
                let allowedMainSession = "momo-main-" + connection.assistantID.uuidString.lowercased()
                let validOutboxTasks = outbox.tasks.allSatisfy { $0.sessionID == saved.sessionID || $0.sessionID == allowedMainSession }
                if validOutboxTasks {
                    var indexByID = Dictionary(resolvedTasks.enumerated().map { ($0.element.id, $0.offset) }, uniquingKeysWith: { first, _ in first })
                    for task in outbox.tasks {
                        if let existingIndex = indexByID[task.id] {
                            resolvedTasks[existingIndex] = task
                        } else {
                            indexByID[task.id] = resolvedTasks.count
                            resolvedTasks.append(task)
                        }
                        restoredDirtyTasks[task.id] = outbox.revision
                    }
                    if !outbox.deltaMessages.isEmpty {
                        var msgIndexByID = Dictionary(resolvedMessages.enumerated().map { ($0.element.id, $0.offset) }, uniquingKeysWith: { first, _ in first })
                        for msg in outbox.deltaMessages {
                            if let existingIndex = msgIndexByID[msg.id] {
                                resolvedMessages[existingIndex] = msg
                            } else {
                                msgIndexByID[msg.id] = resolvedMessages.count
                                resolvedMessages.append(msg)
                            }
                            restoredDirtyMessages[msg.id] = outbox.revision
                        }
                        resolvedMessages.sort { $0.seq < $1.seq }
                    }
                    if outbox.hasEventCursor {
                        resolvedEventCursor = outbox.eventCursor
                    }
                    if outbox.hasMessageCursor, let cursor = outbox.messageCursor {
                        resolvedMessageCursor = max(resolvedMessageCursor, cursor)
                    }
                    if let runs = outbox.sharedRuns {
                        resolvedSharedRuns = runs
                        restoredDirtySharedRunsRev = outbox.revision
                    }
                    if outbox.draftRevision >= resolvedDraftRev {
                        resolvedDraft = outbox.draft
                        resolvedDraftRev = outbox.draftRevision
                        resolvedDraftAttachments = outbox.draftAttachments
                        resolvedSteeringTarget = outbox.steeringTarget
                    }
                    resolvedOutboxRev = outbox.revision
                    needsConsolidation = true
                }
            }
            if FileManager.default.fileExists(atPath: draftWriter.file.path),
               let sidecarData = try? Data(contentsOf: draftWriter.file),
               let sidecar = try? JSONDecoder().decode(DraftSidecar.self, from: sidecarData),
               sidecar.revision > resolvedDraftRev {
                resolvedDraft = sidecar.draft
                resolvedDraftRev = sidecar.revision
            }
            sessionID = saved.sessionID; tasks = resolvedTasks; draft = resolvedDraft
            draftRevision = resolvedDraftRev
            draftWriter.seedCommittedRevision(resolvedDraftRev)
            outboxRevision = resolvedOutboxRev
            outboxWriter.seedCommittedRevision(resolvedOutboxRev)
            dirtyTaskRevisions = restoredDirtyTasks
            dirtyMessageRevisions = restoredDirtyMessages
            dirtySharedRunsOutboxRev = restoredDirtySharedRunsRev
            if needsConsolidation { journalDirty = true }
            // Journals from the first recording-reference release saved only this error text.
            for index in tasks.indices where tasks[index].deliveryFailure == nil && tasks[index].needsReview &&
                tasks[index].firstAttemptAt == nil && tasks[index].lastError == "Mac 端尚不支持录音引用，请更新 Mac 上的 MoMo Agent 后重试。" {
                tasks[index].deliveryFailure = .macUpgradeRequired
            }
            // Heal stale `needsReview` flags left by older SSE paths where `applyLiveRun`
            // marked `not_applied` without clearing `needsReview` on subsequent known statuses.
            var healedLegacyNeedsReview = false
            for index in tasks.indices where tasks[index].needsReview &&
                tasks[index].isFinished && tasks[index].run?.status != "not_applied" {
                tasks[index].needsReview = false
                healedLegacyNeedsReview = true
            }
            if healedLegacyNeedsReview { journalDirty = true }
            draftAttachments = resolvedDraftAttachments
            steeringTarget = (resolvedDraft.isEmpty && resolvedDraftAttachments.isEmpty) ? nil : resolvedSteeringTarget
            pendingCancellations = saved.pendingCancellations ?? [:]
            pendingReports = saved.pendingReports ?? [:]
            var resolvedRecoveredSupplements = saved.recoveredSupplements ?? []
            var resolvedOlderBefore = saved.olderMessagesBefore
            let resolvedBackgroundWork = saved.backgroundWork ?? []
            var compactedOnInit = healedLegacyNeedsReview
            if saved.conversation?.capabilities.conversationEvents == true {
                if resolvedMessages.count > Self.persistedHotTailLimit {
                    let trimmed = Self.trimToHotTail(
                        messages: resolvedMessages,
                        tasks: tasks,
                        recoveredSupplements: &resolvedRecoveredSupplements,
                        existingOlderBefore: resolvedOlderBefore,
                        limit: Self.persistedHotTailLimit
                    )
                    if trimmed.messages.count < resolvedMessages.count {
                        resolvedMessages = trimmed.messages
                        tasks = trimmed.tasks
                        resolvedOlderBefore = trimmed.olderMessagesBefore
                        compactedOnInit = true
                        journalDirty = true
                    }
                }
                let prunedRuns = Self.pruneSharedRuns(
                    resolvedSharedRuns,
                    messages: resolvedMessages,
                    tasks: tasks,
                    backgroundWork: resolvedBackgroundWork,
                    steeringTarget: steeringTarget,
                    pendingCancellations: pendingCancellations
                )
                if prunedRuns.count < resolvedSharedRuns.count {
                    resolvedSharedRuns = prunedRuns
                    compactedOnInit = true
                    journalDirty = true
                }
            }
            recoveredSupplements = resolvedRecoveredSupplements
            conversation = saved.conversation; messages = resolvedMessages; messageCursor = resolvedMessageCursor
            lastSeenMessageSequence = saved.lastSeenMessageSequence
            eventCursor = resolvedEventCursor; olderMessagesBefore = resolvedOlderBefore
            snapshotRunsBefore = saved.snapshotRunsBefore
            sharedRuns = resolvedSharedRuns; backgroundWork = resolvedBackgroundWork
            workOverview = saved.workOverview
            messageFeedback = saved.messageFeedback ?? [:]
            choiceStates = saved.choiceStates ?? [:]
            feedbackServerTs = saved.feedbackServerTs
            guard eventCursor.map({ $0 >= 0 }) ?? true else { throw StoreError.invalidJournal }
            if migratedLegacyPrefix { try persist(tasks: tasks, draft: draft) }
            else if compactedOnInit { scheduleCheckpointSave() }
            // The composer no longer has a task-selection mode. Preserve the draft,
            // but never restore an invisible destination from an older app version.
        } else {
            sessionID = "momo-" + UUID().uuidString.lowercased(); tasks = []; draft = ""
            try FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
            try persist(tasks: [], draft: "")
        }
        syncHasDraftContent()
        syncIsEmpty()
    }

    private func syncIsEmpty() {
        let next = tasks.isEmpty && messages.isEmpty
        if isEmpty != next { isEmpty = next }
    }

    private func syncHasDraftContent() {
        let next = !draftAttachments.isEmpty || draft.contains(where: { !$0.isWhitespace && !$0.isNewline })
        if hasDraftContent != next { hasDraftContent = next }
    }

    public var hasPendingTask: Bool { tasks.contains(where: \.isPending) }
    public var waitingForReply: Bool { resolveTaskActivity().waitingForReply }
    public var hasActiveTask: Bool { resolveTaskActivity().hasActiveTask }

    private func resolveTaskActivity() -> (waitingForReply: Bool, hasActiveTask: Bool) {
        // Register @Observable dependencies on every read even when hitting the revision cache.
        _ = tasks.count
        _ = messages.count
        _ = sharedRuns.count
        _ = backgroundWork.count
        if let cached = cachedTaskActivity,
           cached.tasksRev == tasksRevision,
           cached.displayRev == displayMessagesRevision,
           cached.workRev == backgroundWorkRevision {
            return (cached.waitingForReply, cached.hasActiveTask)
        }

        // Single linear O(M + T + R + W) pass replaces the former O(T*M + R*M) nested scans.
        var firstRunIDByOperationID: [UUID: String] = [:]
        var operationIDsInMessages: Set<UUID> = []
        var runIDsInMessages: Set<String> = []
        var assistantRunIDs: Set<String> = []
        var lastUserSeqByRunID: [String: Int] = [:]
        var lastAssistantSeq = 0
        for msg in messages {
            if let opID = msg.operationID {
                operationIDsInMessages.insert(opID)
                if firstRunIDByOperationID[opID] == nil, let rid = msg.runID {
                    firstRunIDByOperationID[opID] = rid
                }
            }
            if let rid = msg.runID {
                runIDsInMessages.insert(rid)
                if msg.role == "assistant" {
                    assistantRunIDs.insert(rid)
                } else if msg.role == "user" {
                    lastUserSeqByRunID[rid] = msg.seq
                }
            }
            if msg.role == "assistant" {
                lastAssistantSeq = msg.seq
            }
        }

        var sharedRunsByID: [String: AgentRun] = [:]
        sharedRunsByID.reserveCapacity(sharedRuns.count)
        for run in sharedRuns where sharedRunsByID[run.runID] == nil {
            sharedRunsByID[run.runID] = run
        }

        var liveWorkIDs: Set<String> = []
        var liveOriginRunIDs: Set<String> = []
        for work in backgroundWork where work.isPending && !(work.state == "cancelled" && work.reportState == "cancelled") {
            if let wid = work.workID { liveWorkIDs.insert(wid) }
            if let origin = work.originRunID { liveOriginRunIDs.insert(origin) }
        }

        func isSuperseded(_ run: AgentRun) -> Bool {
            guard run.pendingControls?.isEmpty != false,
                  !["computer", "computer_human"].contains(run.waitReason ?? "") else { return false }
            if let wid = run.workID, liveWorkIDs.contains(wid) { return false }
            if liveOriginRunIDs.contains(run.runID) { return false }
            if let userSeq = lastUserSeqByRunID[run.runID] {
                return lastAssistantSeq > userSeq
            }
            return false
        }

        var taskRunIDs: Set<String> = []
        taskRunIDs.reserveCapacity(tasks.count)
        var waiting = false
        var active = false

        for task in tasks {
            if let rid = task.run?.runID {
                taskRunIDs.insert(rid)
            }
            if !active,
               task.isPending, !task.needsReview, task.lastError == nil, task.run?.pendingControls?.isEmpty != false {
                if let run = task.run {
                    if !isSuperseded(run) { active = true }
                } else {
                    active = true
                }
            }
            if !waiting,
               !task.needsReview, !task.stopRequested, task.lastError == nil, task.steeringRecovered != true {
                if let runID = task.run?.runID ?? firstRunIDByOperationID[task.id],
                   !assistantRunIDs.contains(runID) {
                    let run = task.run?.isTerminal == true ? task.run : (sharedRunsByID[runID] ?? task.run)
                    if run?.pendingControls?.isEmpty != false {
                        let usesSharedMessages = operationIDsInMessages.contains(task.id) || runIDsInMessages.contains(runID)
                        if usesSharedMessages {
                            if run?.status == "completed" {
                                if task.run?.status != "completed" || task.run?.output?.isEmpty == false || task.reply?.messages.isEmpty == false {
                                    waiting = true
                                }
                            } else if run.map({ ["started", "queued", "running"].contains($0.status) }) ?? true {
                                waiting = true
                            }
                        } else if task.isAwaitingReply && (run.map({ ["started", "queued", "running"].contains($0.status) }) ?? true) {
                            waiting = true
                        }
                    }
                }
            }
        }

        if !waiting || !active {
            for run in sharedRuns {
                guard ["queued", "running"].contains(run.status),
                      run.pendingControls?.isEmpty != false,
                      !isSuperseded(run) else { continue }
                active = true
                if !waiting && !taskRunIDs.contains(run.runID) && !assistantRunIDs.contains(run.runID) {
                    waiting = true
                }
                if waiting && active { break }
            }
        }

        cachedTaskActivity = (tasksRevision, displayMessagesRevision, backgroundWorkRevision, waiting, active)
        return (waiting, active)
    }

    public func isSupersededHistoricalRun(_ run: AgentRun) -> Bool {
        guard run.pendingControls?.isEmpty != false,
              !["computer", "computer_human"].contains(run.waitReason ?? "") else { return false }
        let hasLiveWork = backgroundWork.contains { work in
            work.isPending && !(work.state == "cancelled" && work.reportState == "cancelled")
                && ((run.workID != nil && work.workID == run.workID) || work.originRunID == run.runID)
        }
        if hasLiveWork { return false }
        if let userMsg = messages.last(where: { $0.role == "user" && $0.runID == run.runID }) {
            let lastAssistantSeq = messages.last(where: { $0.role == "assistant" })?.seq ?? 0
            return lastAssistantSeq > userMsg.seq
        }
        return false
    }
    public var interruptedTask: RemoteTask? {
        tasks.first { $0.run != nil && !$0.isFinished && $0.lastError != nil }
    }

    public func setSteeringTarget(_ run: AgentRun?) {
        do {
            try persistOutbox(tasks: tasks, draft: draft, steeringTarget: run)
            steeringTarget = run
        } catch { failures[.storage] = error.localizedDescription }
    }

    public func setDraft(_ text: String, fromUserTyping: Bool = false) {
        guard draft != text || draftDirty else { return }
        if draft != text {
            draftRevision &+= 1
        }
        draft = text
        if !fromUserTyping {
            draftExternalRevision &+= 1
        }
        draftDirty = true
        draftSaveWorkItem?.cancel()
        let workItem = DispatchWorkItem { [weak self] in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.draftSaveWorkItem = nil
                guard self.draftDirty else { return }
                self.persistDraftInBackground()
            }
        }
        draftSaveWorkItem = workItem
        DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(300), execute: workItem)
    }

    /// Prefill the chat composer draft from another UI surface (e.g. scheduled tasks or Today todos)
    /// and request composer focus through the single store-owned revision seam.
    public func prefillDraftAndFocus(_ text: String) {
        setDraft(text, fromUserTyping: false)
        composerFocusRevision &+= 1
    }

    private func persistDraftInBackground() {
        let currentDraft = draft
        let rev = draftRevision
        draftSaveWorkItem?.cancel(); draftSaveWorkItem = nil; draftDirty = false
        draftWriter.stage(currentDraft, revision: rev)
        draftWriter.scheduleBackgroundDrain { [weak self] error in
            Task { @MainActor [weak self] in
                if let error {
                    self?.failures[.storage] = error.localizedDescription
                } else if self?.failures[.storage] != nil {
                    self?.failures[.storage] = nil
                }
            }
        }
    }

    public func flushDraft() {
        draftSaveWorkItem?.cancel()
        draftSaveWorkItem = nil
        do {
            if draftDirty {
                try draftWriter.writeSync(draft, revision: draftRevision)
                draftDirty = false
            } else {
                try draftWriter.flushStagedIfNeeded()
            }
            if failures[.storage] != nil { failures[.storage] = nil }
        } catch {
            failures[.storage] = error.localizedDescription
        }
    }

    private func scheduleCheckpointSave() {
        journalDirty = true
        guard checkpointSaveTask == nil else { return }
        checkpointSaveTask = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: .milliseconds(1500)) } catch { return }
            guard let self else { return }
            self.checkpointSaveTask = nil
            guard self.journalDirty else { return }
            self.persistInBackground()
        }
    }

    private func flushPendingPersistence() {
        draftSaveWorkItem?.cancel()
        draftSaveWorkItem = nil
        checkpointSaveTask?.cancel()
        checkpointSaveTask = nil
        do {
            if journalDirty {
                try persist(tasks: tasks, draft: draft)
            } else {
                try journalWriter.flushStagedIfNeeded()
                try outboxWriter.flushStagedIfNeeded()
                if draftDirty {
                    try draftWriter.writeSync(draft, revision: draftRevision)
                    draftDirty = false
                } else {
                    try draftWriter.flushStagedIfNeeded()
                }
            }
        } catch {
            failures[.storage] = error.localizedDescription
        }
    }

    public func addAttachments(_ additions: [AgentAttachment]) throws {
        let combined = draftAttachments + additions
        try AgentAttachment.validate(combined)
        try persistOutbox(tasks: tasks, draft: draft, draftAttachments: combined)
        draftAttachments = combined
        failures[.storage] = nil
    }

    /// Crash-durable off-MainActor attachment persistence so base64 JSON encoding and atomic
    /// flash writes for 1–4 MB photo attachments never block UI/IME responsiveness.
    public func addAttachmentsAsync(_ additions: [AgentAttachment]) async throws {
        let startingAttachments = draftAttachments
        let combined = startingAttachments + additions
        try AgentAttachment.validate(combined)
        let generation = lifetime
        let previousOutboxRev = outboxRevision
        outboxRevision &+= 1
        let nextOutboxRev = outboxRevision
        let dirtyTasks = tasks.filter { dirtyTaskRevisions[$0.id] != nil }
        let dirtyMessages = messages.filter { dirtyMessageRevisions[$0.id] != nil }
        let cursorSafeToAdvance = lastCommittedJournalGeneration >= outboxCursorBlockedGeneration
        let sidecar = OutboxSidecar(
            revision: nextOutboxRev,
            draft: draft,
            draftRevision: draftRevision,
            draftAttachments: combined,
            steeringTarget: (draft.isEmpty && combined.isEmpty) ? nil : steeringTarget,
            tasks: dirtyTasks,
            deltaMessages: dirtyMessages,
            hasEventCursor: cursorSafeToAdvance && !dirtyMessages.isEmpty,
            eventCursor: cursorSafeToAdvance ? eventCursor : nil,
            hasMessageCursor: cursorSafeToAdvance && !dirtyMessages.isEmpty,
            messageCursor: cursorSafeToAdvance ? messageCursor : nil,
            sharedRuns: dirtySharedRunsOutboxRev > 0 ? sharedRuns : nil
        )
        do {
            try await outboxWriter.writeOffMain(sidecar)
            guard lifetime == generation else { return }
            draftWriter.clearIfNotNewer(than: sidecar.draftRevision)
            if draftRevision == sidecar.draftRevision {
                draftSaveWorkItem?.cancel(); draftSaveWorkItem = nil; draftDirty = false
            }
            let merged = draftAttachments == startingAttachments ? combined : (draftAttachments + additions)
            if merged != combined {
                try AgentAttachment.validate(merged)
            }
            draftAttachments = merged
            if outboxRevision != nextOutboxRev || merged != combined {
                try persistOutbox(tasks: tasks, draft: draft, draftAttachments: merged, asyncOffMain: true)
            }
            failures[.storage] = nil
            scheduleCheckpointSave()
        } catch {
            if lifetime == generation {
                if outboxRevision == nextOutboxRev {
                    outboxRevision = previousOutboxRev
                }
                failures[.storage] = error.localizedDescription
            }
            throw error
        }
    }

    public func setRecordingAttachment(_ attachment: AgentAttachment, replacingDraft: String? = nil) throws {
        guard attachment.recording != nil else { throw AttachmentError.invalid }
        let updated = draftAttachments.filter { $0.recording == nil } + [attachment]
        let text = replacingDraft ?? draft
        try AgentAttachment.validate(updated)
        try persistOutbox(tasks: tasks, draft: text, draftAttachments: updated)
        draft = text
        draftExternalRevision &+= 1
        draftAttachments = updated
    }

    public func removeAttachment(_ id: UUID) {
        let updated = draftAttachments.filter { $0.id != id }
        do {
            try persistOutbox(tasks: tasks, draft: draft, draftAttachments: updated)
            draftAttachments = updated
        } catch { failures[.storage] = error.localizedDescription }
    }

    @ObservationIgnored private var cachedWorkAttachments: [UUID: AgentAttachment] = [:]

    public func attachment(id: UUID) -> AgentAttachment? {
        if let item = draftAttachments.first(where: { $0.id == id }) { return item }
        for task in tasks {
            if let item = task.attachments?.first(where: { $0.id == id }) { return item }
        }
        for message in messages {
            if let item = message.attachments?.first(where: { $0.id == id }) { return item }
        }
        return cachedWorkAttachments[id]
    }

    public func resolveAttachment(_ attachment: AgentAttachment) async throws -> AgentAttachment {
        guard attachment.needsRemotePayload, let digest = attachment.assetSHA256 else {
            return attachment
        }
        guard digest.range(of: "^[a-f0-9]{64}$", options: .regularExpression) != nil else {
            throw AgentClientError.invalidInput
        }
        if let cached = await Self.readCachedAttachment(sha256: digest) {
            return attachment.withResolvedPayload(cached)
        }
        let client = self.client
        let fetched = try await request {
            try await client.conversationAttachment(sha256: digest)
        }
        guard Self.sha256Hex(fetched) == digest else {
            throw AgentClientError.invalidResponse
        }
        await Self.writeCachedAttachment(fetched, sha256: digest)
        return attachment.withResolvedPayload(fetched)
    }

    private nonisolated static func sha256Hex(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private nonisolated static func attachmentCacheDirectory() -> URL? {
        guard let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first else {
            return nil
        }
        return caches
            .appendingPathComponent("MoMoAgent", isDirectory: true)
            .appendingPathComponent("conversation-attachments-v1", isDirectory: true)
    }

    private nonisolated static func readCachedAttachment(sha256: String) async -> Data? {
        await Task.detached(priority: .utility) {
            guard let dir = attachmentCacheDirectory() else { return nil }
            let file = dir.appendingPathComponent(sha256, isDirectory: false)
            guard let data = try? Data(contentsOf: file, options: .mappedIfSafe),
                  !data.isEmpty,
                  data.count <= AgentClient.maxAttachmentDownloadBytes,
                  sha256Hex(data) == sha256 else {
                try? FileManager.default.removeItem(at: file)
                return nil
            }
            return data
        }.value
    }

    private nonisolated static func writeCachedAttachment(_ data: Data, sha256: String) async {
        await Task.detached(priority: .utility) {
            guard let dir = attachmentCacheDirectory() else { return }
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            var values = URLResourceValues()
            values.isExcludedFromBackup = true
            var mutableDir = dir
            try? mutableDir.setResourceValues(values)
            let file = dir.appendingPathComponent(sha256, isDirectory: false)
            try? data.write(to: file, options: .atomic)
        }.value
    }

    @discardableResult public func enqueue() throws -> UUID {
        try enqueueMessage(draft, attachments: draftAttachments, consumingDraft: true)
    }

    @discardableResult public func enqueueIndependentMessage(_ text: String) throws -> UUID {
        try enqueueMessage(text, attachments: [], consumingDraft: false)
    }

    private func enqueueMessage(_ text: String, attachments: [AgentAttachment], consumingDraft: Bool) throws -> UUID {
        let hasText = !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        guard (hasText || !attachments.isEmpty), text.utf8.count <= 16_384 else { throw StoreError.invalidSubmission }
        if !attachments.isEmpty { try AgentAttachment.validate(attachments) }
        let maxSharedSeq = messages.lazy.filter { $0.sourceSession == nil }.map(\.seq).max()
        let anchorSeq: Int? = if let maxSharedSeq {
            max(messageCursor, maxSharedSeq)
        } else if messageCursor > 0 {
            messageCursor
        } else if initialMessagesSynced {
            0
        } else {
            nil
        }
        var task = RemoteTask(id: UUID(), sessionID: sharedSessionID, input: text, createdAt: now(),
                              attachments: attachments.isEmpty ? nil : attachments,
                              afterMessageSeq: anchorSeq)
        if consumingDraft && attachments.isEmpty {
            task.targetWorkID = steeringTarget?.workID
            task.targetRunID = steeringTarget?.runID; task.targetGeneration = steeringTarget?.executionGeneration
        }
        let updated = tasks + [task]
        // Commit intent and immutable payload to tiny crash-before-wire outbox sidecar (<1ms)
        // before the first network request or clearing input, never blocking MainActor on multi-MB tasks.json.
        try persistOutbox(
            tasks: updated,
            draft: consumingDraft ? "" : draft,
            draftAttachments: consumingDraft ? [] : draftAttachments,
            steeringTarget: consumingDraft ? nil : steeringTarget,
            dirtyTaskIDs: [task.id]
        )
        tasks = updated
        if consumingDraft {
            draft = ""; draftAttachments = []; steeringTarget = nil; draftExternalRevision &+= 1
        }
        if connectionState == .ready, canSubmitConcurrently(task) {
            freshUserTaskIDs.insert(task.id)
        }
        return task.id
    }

    public func foreground() {
        guard observing == nil, canContactServer else { return }
        initialMessagesSynced = false; replayHead = nil
        confirmedInCurrentForeground = false
        absorbedInitialStreamSocketFailure = false
        if !serverIsThrottling {
            connectionFailures = 0
            nextConnectionAttempt = nil
            if connectionState == .retrying { connectionState = .ready }
        }
        if connectionState == .unavailable {
            connectionState = .retrying
            nextConnectionAttempt = nil
        }
        let id = UUID(); observationID = id
        observing = Task { [weak self] in
            // Upgrade older journals on entry. The durable shared inbox contract is
            // bound to the verified server identity, not a 60-second send preflight.
            await self?.discoverConversation(refreshContract: self?.lastSeenMessageSequence == nil || self?.conversation?.capabilities.messageIdempotency == nil || self?.conversation?.capabilities.conversationEvents == nil || self?.conversation?.capabilities.domainEvents == nil || (self?.chatFeedbackCapabilityProbed == false && self?.conversation?.capabilities.chatFeedback == nil))
            // The live subscription opens the interactive route. A separate short-lived
            // preflight can time out and retire that same pool while the stream connects.
            if let self, !Task.isCancelled, !self.serverIsThrottling, let conversation = self.conversation,
               conversation.capabilities.conversationEvents != true {
                self.warming = Task { [client = self.client] in try? await client.warmSubmission() }
            }
            if self?.conversation?.capabilities.messageIdempotency == nil {
                _ = try? await self?.submissionCapabilities()
            }
            var firstIteration = true
            while !Task.isCancelled {
                guard let self else { return }
                self.startConversationSubscription(respectBackoff: !firstIteration)
                firstIteration = false
                await self.refresh()
                do { try await Task.sleep(for: .seconds(2)) } catch { break }
            }
            if self?.observationID == id { self?.observing = nil }
        }
    }

    private static func isSettledForInboxCatchUp(_ run: AgentRun) -> Bool {
        run.isTerminal || run.status == "waiting_for_input"
    }

    private func settlePendingNotification(_ outcome: NotificationCatchUpOutcome) {
        let callback = pendingNotificationSettled
        pendingNotificationTarget = nil
        pendingNotificationSettled = nil
        retryNotificationAfterRead = false
        notificationRetryTimer?.cancel()
        notificationRetryTimer = nil
        notificationRetryAttempt = 0
        callback?(outcome)
    }

    private func clearPendingNotificationIfSatisfied() {
        guard case .message(let id) = pendingNotificationTarget, notificationMessageIsReady(id) else { return }
        settlePendingNotification(.satisfied)
    }

    private func cancelActiveNotificationCatchUpWork() {
        notificationRetryTimer?.cancel()
        notificationRetryTimer = nil
        notificationCatchUp?.cancel()
        notificationCatchUp = nil
        notificationCatchUpID = nil
        // A snapshot or older-page read started for an earlier tap or pre-recovery link
        // may predate the reply we need now or remain wedged on a half-open socket.
        catchingUpNotificationInbox?.cancel()
        catchingUpNotificationInbox = nil
        catchingUpNotificationInboxID = nil
        if loadingOlderMessagesForNotification {
            loadingOlderMessages?.cancel()
            loadingOlderMessages = nil
            loadingOlderMessagesID = nil
            isLoadingOlderMessages = false
            loadingOlderMessagesForNotification = false
        }
        retryNotificationAfterRead = false
    }

    private func schedulePendingNotificationRetry(generation: UUID, target: PendingNotificationTarget) {
        guard notificationRetryTimer == nil,
              notificationRetryAttempt < Self.notificationRetryDelays.count,
              canContactServer, !serverIsThrottling else { return }
        let delay = Self.notificationRetryDelays[notificationRetryAttempt]
        notificationRetryAttempt += 1
        notificationRetryTimer = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: delay) } catch { return }
            guard let self, !Task.isCancelled, self.lifetime == generation,
                  self.pendingNotificationTarget == target else { return }
            self.notificationRetryTimer = nil
            self.retryPendingNotificationCatchUp(queueIfInFlight: false)
        }
    }

    /// True when at least one local outbox message has not yet been admitted by the Mac
    /// and remains eligible for automatic delivery (not permanently failed or needing review).
    public var hasPendingOutboxDelivery: Bool {
        tasks.contains { Self.isEligibleForOutboxDelivery($0) }
    }

    private static func isEligibleForOutboxDelivery(_ task: RemoteTask) -> Bool {
        task.run == nil
            && task.steeringRecovered != true
            && !task.needsReview
            && (!task.deliveryFailed || task.backgroundMessageIDs != nil)
            && (task.backgroundMessageIDs == nil || task.firstAttemptAt != nil)
    }

    /// Cancels any in-flight background attachment uploads when an OS background task grant expires.
    public func cancelBackgroundOutboxDelivery() {
        guard observing == nil else { return }
        cancelPendingAttachmentUploads()
    }

    private func cancelPendingAttachmentUploads(onlyBeforeGeneration generation: UInt64? = nil) {
        if let generation {
            for (taskID, entry) in pendingAttachmentUploads where entry.generation < generation {
                entry.task.cancel()
                pendingAttachmentUploads.removeValue(forKey: taskID)
            }
        } else {
            for entry in pendingAttachmentUploads.values { entry.task.cancel() }
            pendingAttachmentUploads.removeAll()
        }
    }

    /// Advances the transport recovery generation when a transport reset, silent-socket rotation,
    /// or route switch occurs so `supersedeInFlight: true` only cancels snapshots started before
    /// that recovery instead of aborting a healthy post-recovery snapshot mid-flight.
    /// Also cancels any pre-recovery attachment uploads wedged on the old socket so outbox delivery
    /// resumes promptly on the recovered link.
    public func noteTransportRecovery() {
        transportRecoveryGeneration &+= 1
        cancelPendingAttachmentUploads(onlyBeforeGeneration: transportRecoveryGeneration)
    }

    /// Marks any currently active SSE subscription as predating a transport/server boundary so
    /// `retryConnection(ifNeeded: true)` replaces it once reachability is confirmed, while leaving
    /// a brand-new post-recovery stream that already received `ready` untouched.
    public func markCurrentSubscriptionStale() {
        guard subscription != nil || observing != nil else { return }
        staleSubscriptionEpoch = subscriptionReadyEpoch
    }

    /// Keeps the latest tap pending across a failed read, suspension, or same-Mac route change.
    public func requestNotificationCatchUp(
        throughMessageID id: String,
        onSettled: ((NotificationCatchUpOutcome) -> Void)? = nil
    ) {
        let target = PendingNotificationTarget.message(id)
        if pendingNotificationTarget != target {
            cancelActiveNotificationCatchUpWork()
            pendingNotificationTarget = target
            pendingNotificationSettled = onSettled
            notificationRetryAttempt = 0
        } else {
            if let onSettled { pendingNotificationSettled = onSettled }
            notificationRetryAttempt = 0
            if notificationCatchUp != nil { return }
        }
        retryPendingNotificationCatchUp(queueIfInFlight: false)
    }

    /// Fetches an authoritative `/conversation/snapshot` on the `.notification` lane for non-`final`
    /// push taps (`failed` / `needs_input`) so updated run states and pending controls always sync
    /// with bounded timeout, link-failure escalation, and automatic retry.
    public func requestNotificationSnapshotCatchUp(
        onSettled: ((NotificationCatchUpOutcome) -> Void)? = nil
    ) {
        cancelActiveNotificationCatchUpWork()
        pendingNotificationTarget = .latestSnapshot
        pendingNotificationSettled = onSettled
        notificationRetryAttempt = 0
        retryPendingNotificationCatchUp(queueIfInFlight: false)
    }

    /// Triggered by foreground entry and verified connection recovery, not a polling loop.
    /// Pass `supersedeInFlight: true` when the connection supervisor just proved a fresh/recovered
    /// route so a pre-wake or stale-socket snapshot is replaced immediately instead of timing out.
    public func retryPendingNotificationCatchUp(
        queueIfInFlight: Bool = true,
        supersedeInFlight: Bool = false
    ) {
        guard let target = pendingNotificationTarget else { return }
        if case .message(let id) = target, notificationMessageIsReady(id) {
            cancelActiveNotificationCatchUpWork()
            settlePendingNotification(.satisfied)
            return
        }
        guard canContactServer, !serverIsThrottling else { return }
        notificationRetryTimer?.cancel()
        notificationRetryTimer = nil
        if hasActiveNotificationCatchUp {
            let catchUpPredatesRecovery = transportRecoveryGeneration == 0
                || activeNotificationCatchUpGeneration < transportRecoveryGeneration
            if supersedeInFlight, !inNotificationSnapshotConfirmation, catchUpPredatesRecovery {
                cancelActiveNotificationCatchUpWork()
            } else {
                if queueIfInFlight { retryNotificationAfterRead = true }
                return
            }
        }
        let generation = lifetime
        let taskID = UUID()
        notificationCatchUpID = taskID
        activeNotificationCatchUpGeneration = transportRecoveryGeneration
        notificationCatchUp = Task { [weak self] in
            defer {
                if let self, self.lifetime == generation, self.notificationCatchUpID == taskID {
                    self.notificationCatchUp = nil
                    self.notificationCatchUpID = nil
                }
            }
            guard let self, !Task.isCancelled else { return }
            repeat {
                retryNotificationAfterRead = false
                let outcome: NotificationCatchUpOutcome
                switch target {
                case .message(let id):
                    if notificationMessageIsReady(id) {
                        outcome = .satisfied
                    } else {
                        outcome = await performNotificationCatchUp(throughMessageID: id)
                    }
                case .latestSnapshot:
                    outcome = await readInbox(lane: .notification) ? .satisfied : .needsRetry
                }
                guard !Task.isCancelled, lifetime == generation, pendingNotificationTarget == target else { return }
                switch outcome {
                case .satisfied, .exhausted:
                    settlePendingNotification(outcome)
                    return
                case .needsRetry:
                    if !retryNotificationAfterRead {
                        schedulePendingNotificationRetry(generation: generation, target: target)
                    }
                }
            } while retryNotificationAfterRead && canContactServer && !serverIsThrottling
        }
    }

    private func notificationMessageIsReady(_ id: String) -> Bool {
        guard let row = messages.first(where: { $0.id == id }) else { return false }
        guard let runID = row.runID else { return true }
        return !sharedRuns.contains { $0.runID == runID && !Self.isSettledForInboxCatchUp($0) }
            && !tasks.contains { $0.run?.runID == runID && $0.run.map { !Self.isSettledForInboxCatchUp($0) } == true }
    }

    /// A best-effort read for phone resume and notification taps, independent of outbox delivery.
    public func catchUpInbox(throughMessageID: String? = nil) async {
        if let throughMessageID {
            _ = await performNotificationCatchUp(throughMessageID: throughMessageID)
        } else {
            guard !Task.isCancelled, canContactServer, !serverIsThrottling else { return }
            _ = await readInbox(lane: .passive)
        }
    }

    private func performNotificationCatchUp(throughMessageID id: String) async -> NotificationCatchUpOutcome {
        guard !Task.isCancelled, canContactServer, !serverIsThrottling else { return .needsRetry }
        let generation = lifetime
        if let catchingUpNotificationInbox {
            _ = await catchingUpNotificationInbox.value
            guard generation == lifetime, !Task.isCancelled, canContactServer, !serverIsThrottling else {
                return .needsRetry
            }
            // An earlier targeted read may have started before this reply was committed.
            if notificationMessageIsReady(id) { return .satisfied }
        }
        guard await readInbox(lane: .notification) else { return .needsRetry }
        guard generation == lifetime, !Task.isCancelled else { return .needsRetry }
        // Authoritative snapshot succeeded after this tap: if the target row is now present
        // (even if its run later reopened to running/started), consider the tap satisfied.
        if messages.contains(where: { $0.id == id }) { return .satisfied }
        // A delayed notification may be older than the snapshot tail. Bound work for stale IDs.
        for _ in 0..<3 {
            guard generation == lifetime, !Task.isCancelled else { return .needsRetry }
            guard olderMessagesBefore != nil else { return .exhausted }
            switch await loadOlderPageInternal(limit: 100, forNotification: true) {
            case .loaded:
                if messages.contains(where: { $0.id == id }) { return .satisfied }
            case .reachedBeginning:
                return messages.contains(where: { $0.id == id }) ? .satisfied : .exhausted
            case .failed:
                return .needsRetry
            }
        }
        return messages.contains(where: { $0.id == id }) ? .satisfied : .exhausted
    }

    private var hasUnsettledInboxRuns: Bool {
        sharedRuns.contains { !Self.isSettledForInboxCatchUp($0) } || tasks.contains { task in
            if let run = task.run { return !Self.isSettledForInboxCatchUp(run) }
            return !task.isFinished && task.firstAttemptAt != nil
        }
    }

    private func snapshotContainsUnappliedTail(_ snapshot: ConversationSnapshot) -> Bool {
        let knownIDs = Set(messages.lazy.map(\.id))
        if snapshot.messages.data.contains(where: { !knownIDs.contains($0.id) }) {
            return true
        }
        if case .message(let targetID) = pendingNotificationTarget,
           !notificationMessageIsReady(targetID),
           snapshot.messages.data.contains(where: { $0.id == targetID }) {
            return true
        }
        return false
    }

    private func readInboxSnapshot(lane: InboxReadLane) async throws -> Bool {
        let timeout: TimeInterval? = lane == .notification ? 10 : nil
        let snapshot = try await request(source: "inboxCatchUp", bestEffort: true) {
            try await client.conversationSnapshot(timeout: timeout)
        }
        guard canContactServer, !serverIsThrottling else { return false }
        let previousConfirmationGuard = inNotificationSnapshotConfirmation
        if lane == .notification { inNotificationSnapshotConfirmation = true }
        defer { inNotificationSnapshotConfirmation = previousConfirmationGuard }
        if (eventCursor.map({ snapshot.cursor > $0 }) ?? true) || snapshotContainsUnappliedTail(snapshot) {
            // A concurrent cold subscription may have started replay while this read was in flight.
            try applyConversationSnapshot(snapshot, preservingReplay: eventCursor != nil || messageCursor != 0)
        } else {
            guard snapshot.conversationID == conversation?.conversationID, snapshot.cursor >= 0 else {
                throw StoreError.invalidResponse
            }
            liveConnectionConfirmed()
        }
        return true
    }

    private func readInbox(lane: InboxReadLane) async -> Bool {
        // A tap must not wait for an older passive page to complete. Passive callers can
        // share a targeted read already in flight, but never the reverse.
        if let existing = (lane == .notification) ? catchingUpNotificationInbox : (catchingUpInbox ?? catchingUpNotificationInbox) {
            return await existing.value
        }
        let generation = lifetime
        let readID = UUID()
        let task = Task { [weak self] in
            guard let self else { return false }
            defer {
                if lifetime == generation {
                    switch lane {
                    case .notification:
                        if catchingUpNotificationInboxID == readID {
                            catchingUpNotificationInbox = nil
                            catchingUpNotificationInboxID = nil
                        }
                    case .passive:
                        if catchingUpInboxID == readID {
                            catchingUpInbox = nil
                            catchingUpInboxID = nil
                        }
                    }
                }
            }
            await discoverConversation(
                bestEffort: true,
                timeout: lane == .notification ? 10 : nil,
                onBestEffortLinkFailure: lane == .notification ? { [weak self] error in
                    self?.onNotificationCatchUpLinkFailure?(error)
                } : nil
            )
            guard !Task.isCancelled, canContactServer, !serverIsThrottling, conversation != nil else { return false }
            do {
                let emptyInbox = eventCursor == nil && messageCursor == 0
                if supportsCursorPagination, lane == .notification || emptyInbox || hasUnsettledInboxRuns {
                    return try await readInboxSnapshot(lane: lane)
                }
                // Bound the extra foreground traffic; SSE still handles a longer backlog.
                for _ in 0..<3 {
                    guard !Task.isCancelled, canContactServer, !serverIsThrottling else { return false }
                    let after = messageCursor
                    let page = try await request(source: "inboxCatchUp", bestEffort: true) { try await client.conversationMessages(after: after) }
                    guard canContactServer, !serverIsThrottling else { return false }
                    try Self.validateMessagePage(page, after: after)
                    // SSE may have exposed a partial reply or controls since this page was requested.
                    if supportsCursorPagination, !page.data.isEmpty, hasUnsettledInboxRuns {
                        return try await readInboxSnapshot(lane: lane)
                    }
                    if messageCursor != after {
                        if messageCursor > after, messageCursor < page.nextCursor || page.hasMore { continue }
                        return true
                    }
                    if !page.data.isEmpty {
                        let previous = messages
                        do { try mergeConversationMessages(page.data, fromHistory: true) }
                        catch { messages = previous; messageCursor = after; throw error }
                        mergeEmbeddedFeedback(from: page)
                        let saved = persistInBackground()
                        outboxCursorBlockedGeneration = max(outboxCursorBlockedGeneration, saved)
                        clearPendingNotificationIfSatisfied()
                    }
                    failures[.synchronization] = nil
                    markConnectionReady()
                    if !page.hasMore { return true }
                }
                return true
            } catch {
                // Best effort: keep cached rows and let the existing connection/replay logic recover.
                if error is StoreError { failures[.synchronization] = connectionErrorDescription(error) }
                let isTransientNotificationFailure: Bool = {
                    if case AgentClientError.http(let status, _, _, let retryAfter) = error {
                        return retryAfter == nil && [408, 500, 502, 503, 504].contains(status)
                    }
                    if case AgentClientError.invalidResponse = error { return true }
                    return AgentTransportFailure.isSocketOrLinkFailure(error)
                }()
                if lane == .notification, !Task.isCancelled, !AgentTransportFailure.isCancelled(error),
                   isTransientNotificationFailure {
                    onNotificationCatchUpLinkFailure?(error)
                }
                return false
            }
        }
        switch lane {
        case .notification:
            catchingUpNotificationInboxID = readID
            catchingUpNotificationInbox = task
        case .passive:
            catchingUpInboxID = readID
            catchingUpInbox = task
        }
        return await task.value
    }

    /// A system wake reads one snapshot. Foreground observation owns streaming and the outbox.
    @discardableResult public func refreshInboxInBackground() async throws -> Bool {
        guard observing == nil else { return false }
        guard canContactServer, !serverIsThrottling else { throw URLError(.resourceUnavailable) }
        await discoverConversation(bestEffort: true, timeout: 12)
        try Task.checkCancellation()
        guard observing == nil else { return false }
        guard conversation != nil else { throw URLError(.resourceUnavailable) }
        let previous = eventCursor
        let snapshot = try await request(source: "backgroundInboxRefresh", bestEffort: true) {
            try await client.conversationSnapshot(timeout: 12)
        }
        guard observing == nil, previous == eventCursor else { return false }
        try applyConversationSnapshot(snapshot, persistImmediately: true)
        return eventCursor != previous
    }

    /// Drains pending local outbox messages during a bounded OS background wake (`PhoneContextDelivery`
    /// or `PhoneInboxRefresh`) without starting a foreground SSE subscription or putting foreground
    /// connection state into backoff on transient wake failures.
    @discardableResult public func deliverPendingInBackground() async throws -> Bool {
        guard observing == nil else { return false }
        guard hasPendingOutboxDelivery else { return false }
        guard inFlightSubmissions.isEmpty && !serialSubmissionInFlight else { return false }
        guard canContactServer, !serverIsThrottling else { throw URLError(.resourceUnavailable) }
        let previousConnectionState = connectionState
        let previousConnectionFailures = connectionFailures
        let previousNextAttempt = nextConnectionAttempt
        if conversation == nil {
            await discoverConversation(bestEffort: true, timeout: 12)
            try Task.checkCancellation()
        }
        guard observing == nil else { return false }
        guard inFlightSubmissions.isEmpty && !serialSubmissionInFlight else { return false }
        guard canContactServer, !serverIsThrottling else { throw URLError(.resourceUnavailable) }
        // Background wakes own their own OS retry schedule; never inherit a stale foreground
        // backoff deadline or poison foreground `connectionState` on a transient wake failure.
        if nextConnectionAttempt != nil, !serverIsThrottling {
            nextConnectionAttempt = nil
        }
        let pendingBefore = Set(tasks.filter { Self.isEligibleForOutboxDelivery($0) }.map(\.id))
        guard !pendingBefore.isEmpty else { return false }
        await deliverPending(userInitiated: false)
        try Task.checkCancellation()
        if observing == nil && !serverIsThrottling && connectionState == .retrying {
            connectionState = previousConnectionState
            connectionFailures = previousConnectionFailures
            nextConnectionAttempt = previousNextAttempt
        }
        if connectionState == .authenticationRequired {
            throw URLError(.userAuthenticationRequired)
        }
        guard observing == nil else { return false }
        if !inFlightSubmissions.isEmpty || serialSubmissionInFlight {
            return false
        }
        let stillPending = tasks.filter {
            pendingBefore.contains($0.id) && Self.isEligibleForOutboxDelivery($0)
        }
        if !stillPending.isEmpty {
            throw URLError(.networkConnectionLost)
        }
        return true
    }

    public func background() {
        flushPendingPersistence()
        stopActiveNetworkTasks(cancelInFlightPost: false)
        // No remote stop: an interrupted HTTP response is reconciled with the same identity.
    }

    private func stopActiveNetworkTasks(cancelInFlightPost: Bool) {
        absorbedInitialStreamSocketFailure = false
        confirmedInCurrentForeground = false
        subscription?.stop(); subscription = nil
        staleSubscriptionEpoch = nil
        loadingOlderMessages?.cancel(); loadingOlderMessages = nil
        loadingOlderMessagesID = nil
        loadingOlderMessagesForNotification = false
        catchingUpInbox?.cancel(); catchingUpInbox = nil; catchingUpInboxID = nil
        catchingUpNotificationInbox?.cancel(); catchingUpNotificationInbox = nil; catchingUpNotificationInboxID = nil
        notificationRetryTimer?.cancel(); notificationRetryTimer = nil
        notificationCatchUp?.cancel(); notificationCatchUp = nil; notificationCatchUpID = nil
        retryNotificationAfterRead = false
        snapshotRunHistory?.cancel(); snapshotRunHistory = nil
        feedbackRefreshTask?.cancel(); feedbackRefreshTask = nil
        feedbackRefreshPending = false
        isLoadingOlderMessages = false
        warming?.cancel(); warming = nil
        lifetime = UUID()
        observationID = nil
        observing?.cancel(); observing = nil
        loadingCapabilities?.cancel()
        loadingCapabilities = nil
        // Attachment uploads are content-addressed idempotent transfers that cannot survive
        // transport suspension or route rebinding; always cancel them so `serialSubmissionInFlight`
        // is never left wedged across background/foreground or route failover.
        cancelPendingAttachmentUploads()
        if cancelInFlightPost {
            for post in pendingMessagePosts.values { post.cancel() }
        }
        freshUserTaskIDs.removeAll()
        eventTaskIDs.removeAll()
        for task in eventTasks.values { task.cancel() }
        eventTasks.removeAll()
    }

    /// Rebinds the transport connection and HTTP client in-place when failing over or promoting
    /// routes (e.g. Tailscale <-> Relay) for the same paired Mac identity, preserving store object
    /// identity, in-memory draft/attachments/messages, and UI responder state with zero main-thread
    /// disk re-decode.
    public func rebindConnection(_ updated: AgentConnection, client updatedClient: AgentClient) throws {
        guard connection.hasSameIdentity(as: updated) else { throw StoreError.invalidJournal }
        let wasObserving = observing != nil
        let hadActiveNotificationCatchUp = notificationCatchUp != nil || catchingUpNotificationInbox != nil || notificationRetryTimer != nil
        stopActiveNetworkTasks(cancelInFlightPost: true)
        noteTransportRecovery()
        notificationRetryAttempt = 0
        connection = updated
        client = updatedClient
        cachedCapabilities = nil
        if failures[.discovery] != nil { failures[.discovery] = nil }
        if failures[.synchronization] != nil { failures[.synchronization] = nil }
        if !serverIsThrottling {
            connectionFailures = 0
            nextConnectionAttempt = nil
            if connectionState == .retrying || connectionState == .unavailable {
                connectionState = .ready
            }
        }
        scheduleCheckpointSave()
        if wasObserving, canContactServer {
            foreground()
        }
        if (wasObserving || hadActiveNotificationCatchUp), canContactServer {
            retryPendingNotificationCatchUp(queueIfInFlight: false)
        }
    }

    /// Permanently flushes and retires this store before replacing it on the same journal file,
    /// ensuring no detached `.utility` write from this instance can ever overwrite the new store.
    public func retire() {
        background()
        pendingNotificationTarget = nil
        pendingNotificationSettled = nil
        notificationRetryAttempt = 0
        journalWriter.invalidate()
        draftWriter.invalidate()
        outboxWriter.invalidate()
    }

    /// Only the paired client's successful authenticated probe may reopen this gate.
    public func resumeAfterCredentialVerification() {
        guard connectionState == .authenticationRequired else { return }
        background()
        connectionState = .retrying; nextConnectionAttempt = nil
    }

    public func retryConnection(ifNeeded: Bool = false) async {
        guard canContactServer, !serverIsThrottling else { return }
        let subscriptionIsStale = staleSubscriptionEpoch.map { subscriptionReadyEpoch <= $0 } ?? false
        // Path changes can arrive during the handshake or while the peer is sending.
        if ifNeeded, !subscriptionIsStale, connectionState != .unavailable,
           let subscription, subscription.isRunning, !subscription.isBackingOff {
            nextConnectionAttempt = nil
            await refresh()
            return
        }
        staleSubscriptionEpoch = nil
        subscription?.stop(); subscription = nil
        if connectionState == .unavailable { connectionState = .retrying }
        startConversationSubscription()
        nextConnectionAttempt = nil
        await refresh()
    }

    public func refresh(userInitiated: Bool = false) async {
        if serverIsThrottling { return }
        if userInitiated, canContactServer {
            absorbedInitialStreamSocketFailure = true
            if connectionState == .unavailable {
                connectionState = .retrying
                nextConnectionAttempt = nil
                startConversationSubscription()
            } else if connectionState == .retrying {
                // A deliberate send can retry a recovered link, but cannot bypass server throttling.
                nextConnectionAttempt = nil
            }
        }
        guard canContactServer, connectionState != .unavailable,
              nextConnectionAttempt.map({ now() >= $0 }) ?? true else { return }
        nextConnectionAttempt = nil
        // Keep recovery visible until a response actually confirms connectivity.
        // Delivery has its own lane: a slow status/SSE read never holds the next message.
        await discoverConversation(refreshContract: !userInitiated && refreshConversationOnRecovery)
        guard connectionState != .authenticationRequired, connectionState != .unavailable,
              (userInitiated || nextConnectionAttempt == nil) else { return }
        // Only a legacy outbox needs adoption before its original submission.
        // Importing old history must never hold a newly composed shared message.
        let hasLegacySubmission = tasks.contains(where: { $0.sessionID == sessionID && $0.run == nil })
        if hasLegacySubmission {
            await adoptLegacyConversationIfNeeded()
        }
        guard canContactServer else { return }
        await deliverPending(userInitiated: userInitiated)
        await deliverCancellations()
        await deliverReports()
        guard canContactServer else { return }
        if conversation?.capabilities.conversationEvents == true, let subscription, subscription.isRunning {
            if connectionState == .retrying, nextConnectionAttempt == nil {
                if subscription.isBackingOff {
                    subscription.wakeIfBackingOff()
                } else if subscription.isConnected, !isRefreshing {
                    isRefreshing = true
                    defer { isRefreshing = false }
                    let before = eventCursor
                    if let snapshot = try? await request(source: "recoveryProbe", { try await client.conversationSnapshot() }),
                       eventCursor == before {
                        try? applyConversationSnapshot(snapshot)
                    }
                }
            }
            return
        }
        guard !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }
        if !hasLegacySubmission { await adoptLegacyConversationIfNeeded() }
        for id in tasks.filter({ $0.run != nil && !$0.isFinished && !$0.needsReview && !$0.deliveryFailed }).map(\.id) {
            guard !Task.isCancelled else { return }
            await reconcile(id)
        }
        await receiveSharedMessages()
    }

    private func adoptLegacyConversationIfNeeded() async {
        guard !adoptingLegacy else { return }
        adoptingLegacy = true
        defer { adoptingLegacy = false }
        if conversation != nil && !tasks.contains(where: { $0.sessionID == sessionID }) { adoptedLegacy = true }
        if conversation != nil && !adoptedLegacy && !tasks.contains(where: { $0.sessionID == sessionID && $0.firstAttemptAt != nil && $0.run == nil }) {
            do {
                let consumptions = tasks.compactMap { task -> LegacyConsumption? in
                    guard task.sessionID == sessionID, let ids = task.backgroundMessageIDs, let run = task.run else { return nil }
                    return LegacyConsumption(runID: run.runID, messageIDs: ids)
                }
                adoptedLegacy = try await request { try await client.adoptLegacyConversation(sessionID: sessionID, consumptions: consumptions) }
                failures[.adoption] = nil
            }
            catch { failures[.adoption] = error.localizedDescription }
        }
    }

    public func checkAgain(id: UUID) async {
        guard let task = tasks.first(where: { $0.id == id }), !task.isFinished else { return }
        // A review state without a run ID must not silently turn into another admission.
        let awaitingUpgrade = task.firstAttemptAt == nil &&
            task.deliveryFailure == .macUpgradeRequired
        guard !task.needsReview || task.run != nil || awaitingUpgrade else { return }
        if task.run == nil {
            do {
                try update(id) {
                    $0.lastError = nil
                    $0.retryableDeliveryError = nil
                    if awaitingUpgrade {
                        $0.needsReview = false
                        $0.deliveryFailure = nil
                    }
                }
            }
            catch { failures[.storage] = error.localizedDescription; return }
            await deliverPending()
        }
        guard !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }
        await reconcile(id)
    }

    public func requestStop(id: UUID) async {
        guard !isRefreshing, let task = tasks.first(where: { $0.id == id }),
              let run = task.run, !run.isTerminal else { return }
        if run.workID != nil { await stopSharedRun(run); return }
        isRefreshing = true
        defer { isRefreshing = false }
        do {
            try update(id) { $0.stopRequested = true }
            try await request { try await client.requestStop(runID: run.runID) }
            // An acknowledgement is not evidence of termination.
            await reconcile(id)
        } catch { record(error, id: id) }
    }

    private func discoverConversation(
        refreshContract: Bool = false,
        bestEffort: Bool = false,
        timeout: TimeInterval? = nil,
        onBestEffortLinkFailure: ((Error) -> Void)? = nil
    ) async {
        guard conversation == nil || refreshContract else { return }
        do {
            let found = try await request(bestEffort: bestEffort) { try await client.conversation(timeout: timeout) }
            guard found.assistantID == connection.assistantID, found.instanceID == connection.instanceID,
                  found.sessionID == sharedSessionID else { throw StoreError.invalidResponse }
            guard found.capabilities.sharedConversation, found.capabilities.serverOwnedCompletion else { throw StoreError.unsupportedServer }
            failures[.discovery] = nil
            refreshConversationOnRecovery = false
            markConnectionReady()
            if let confirmed = found.readThrough {
                visibleReadSeq = max(visibleReadSeq, confirmed)
            }
            // Older journals without a server receipt have no reliable unread boundary.
            lastSeenMessageSequence = max(lastSeenMessageSequence ?? found.readThrough ?? messageCursor, visibleReadSeq)
            conversation = found
            chatFeedbackCapabilityProbed = true
            do { try persist(tasks: tasks, draft: draft) } catch { conversation = nil }
        } catch {
            // Legacy journals remain readable and reconcile their original run identities.
            // They never create a hidden completion turn on the client's behalf.
            if bestEffort {
                if !Task.isCancelled, !AgentTransportFailure.isCancelled(error),
                   AgentTransportFailure.isSocketOrLinkFailure(error) {
                    onBestEffortLinkFailure?(error)
                }
                return
            }
            if AgentTransportFailure.isCancelled(error) { return }
            refreshConversationOnRecovery = conversation != nil
            if case AgentClientError.http(let status, _, _, _) = error, [404, 405, 501].contains(status) {
                markUnavailable(error, operation: #function)
                failures[.discovery] = StoreError.unsupportedServer.localizedDescription
            } else {
                if case StoreError.unsupportedServer = error { markUnavailable(error, operation: #function) }
                failures[.discovery] = connectionErrorDescription(error)
            }
        }
    }

    private static func validateMessagePage(_ page: ConversationPage, after cursor: Int) throws {
        guard page.data.allSatisfy({ $0.seq > cursor }),
              zip(page.data, page.data.dropFirst()).allSatisfy({ $0.seq < $1.seq }),
              page.nextCursor == (page.data.last?.seq ?? cursor),
              !page.hasMore || !page.data.isEmpty else { throw StoreError.invalidResponse }
    }

    private func receiveSharedMessages() async {
        guard conversation != nil else { return }
        do {
            while !Task.isCancelled {
                let after = messageCursor
                let page = try await request { try await client.conversationMessages(after: after) }
                // Another read (or SSE) may have already advanced this cursor.
                if messageCursor != after { continue }
                try Self.validateMessagePage(page, after: after)
                if page.data.isEmpty { initialMessagesSynced = true; break }
                let oldMessages = messages, oldCursor = messageCursor
                let known = Set(messages.map(\.id))
                messages += page.data.filter { !known.contains($0.id) }
                messages.sort { $0.seq < $1.seq }; messageCursor = page.nextCursor
                mergeEmbeddedFeedback(from: page)
                do { try persist(tasks: tasks, draft: draft) }
                catch { messages = oldMessages; messageCursor = oldCursor; return }
                if !page.hasMore { initialMessagesSynced = true; break }
            }
            var runs: [AgentRun] = []; var cursor = 0; var states: [String: String] = [:]
            var latestWork: [ConversationWork] = []
            var latestNotice: ProviderServiceNotice?
            while !Task.isCancelled {
                let snapshot = try await request { try await client.conversationRunSnapshot(after: cursor) }
                if cursor == 0 { latestNotice = snapshot.providerNotice }
                runs += snapshot.data; latestWork = snapshot.backgroundWork ?? []
                states.merge(snapshot.messageStates ?? [:]) { _, latest in latest }
                if snapshot.hasMore != true { break }
                guard let next = snapshot.nextCursor, next > cursor else { throw StoreError.invalidResponse }
                cursor = next
            }
            try Task.checkCancellation()
            let previous = messages, previousRuns = sharedRuns, previousReplies = sharedRunReplies
            let previousWork = backgroundWork, revision = displayMessagesRevision
            if sharedRuns != runs { sharedRuns = runs }
            applyLiveWork(latestWork, states: states, notice: latestNotice)
            pruneSharedRunReplies()
            let changed = revision != displayMessagesRevision || previousWork != backgroundWork || previousReplies != sharedRunReplies
            // An unchanged poll must still recover a missing journal or retry a failed write.
            if changed || failures[.storage] != nil || (try? file.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) != true {
                do { try persist(tasks: tasks, draft: draft) }
                catch {
                    messages = previous; sharedRuns = previousRuns; sharedRunReplies = previousReplies
                    backgroundWork = previousWork
                    return
                }
            }
            failures[.synchronization] = nil
            if refreshConversationOnRecovery { failures[.discovery] = nil }
            markConnectionReady()
        } catch {
            if error is CancellationError || (error as? URLError)?.code == .cancelled { return }
            failures[.synchronization] = connectionErrorDescription(error)
        }
    }

    public func respond(run: AgentRun, control: AgentControl, answer: String) async {
        guard controlsInFlight.insert(run.runID).inserted else { return }
        defer { controlsInFlight.remove(run.runID) }
        do {
            let current = try await request { try await client.run(id: run.runID) }
            guard let generation = run.executionGeneration, generation == current.executionGeneration,
                  current.pendingControls?.contains(control) == true else { throw StoreError.invalidResponse }
            try await request { try await client.respond(runID: run.runID, control: control, generation: generation, answer: answer) }
            failures[.control] = nil
            await refresh()
        } catch { recordControlFailure(error); if canContactServer { await receiveSharedMessages() } }
    }

    public func stopSharedRun(_ run: AgentRun) async {
        guard controlsInFlight.insert(run.runID).inserted else { return }
        defer { controlsInFlight.remove(run.runID) }
        if let work = run.workID {
            await cancel(id: work, generation: run.executionGeneration ?? 0, targetRunID: run.runID)
        } else {
            do { try await request { try await client.requestStop(runID: run.runID) }; failures[.control] = nil; await refresh() }
            catch { recordControlFailure(error) }
        }
    }
    public func cancelBackgroundWork(_ work: ConversationWork) async {
        guard let generation = work.executionGeneration, controlsInFlight.insert(work.id).inserted else { return }
        defer { controlsInFlight.remove(work.id) }
        await cancel(id: work.id, generation: generation)
    }
    public func cancelBackgroundWorkByID(_ id: String, generation: Int = 1) async {
        guard controlsInFlight.insert(id).inserted else { return }
        defer { controlsInFlight.remove(id) }
        await cancel(id: id, generation: generation)
    }
    /// The paired Mac owns the default used when it admits a new chat task.
    public func chatMode(setting mode: ChatMode? = nil) async throws -> ChatMode {
        struct Preference: Codable { let mode: ChatMode }
        let body = try mode.map { try JSONEncoder().encode(Preference(mode: $0)) }
        let data = try await client.request(path: ["momo", "v1", "conversation", "mode"],
                                            method: mode == nil ? "GET" : "POST", body: body)
        return try JSONDecoder().decode(Preference.self, from: data).mode
    }

    /// Queries the Mac gateway for the active model provider's quota/balance snapshot.
    public func fetchModelQuota(refresh: Bool = false) async throws -> ModelQuotaSnapshot {
        try await client.modelQuota(refresh: refresh)
    }

    /// Triggers the paired Mac gateway to build and upload a redacted diagnostics `.zip` bundle.
    public func uploadDiagnostics(_ payload: DiagnosticsUploadPayload) async throws -> DiagnosticsUploadResult {
        try await client.uploadDiagnostics(payload)
    }

    /// Returns a privacy-safe summary of local outbox state (counts, ages, and transport flags only;
    /// never user text or attachment filenames) for inclusion in `logs/client-diagnostics.json`.
    public func outboxDiagnosticsSummary(now currentDate: Date? = nil) -> [String: String] {
        let referenceDate = currentDate ?? now()
        var pendingCount = 0
        var retryingCount = 0
        var failedCount = 0
        var needsReviewCount = 0
        var pendingAttachmentsRemaining = 0
        var pendingAttachmentsTotal = 0
        var oldestPendingCreatedAt: Date?
        for task in tasks {
            if task.needsReview { needsReviewCount += 1 }
            if task.deliveryFailed { failedCount += 1 }
            if Self.isEligibleForOutboxDelivery(task) {
                pendingCount += 1
                if task.lastError != nil && task.retryableDeliveryError == true {
                    retryingCount += 1
                }
                if let attachments = task.attachments, !attachments.isEmpty {
                    pendingAttachmentsTotal += attachments.count
                    pendingAttachmentsRemaining += attachments.filter { $0.data != nil && $0.assetSHA256 == nil }.count
                }
                if oldestPendingCreatedAt.map({ task.createdAt < $0 }) ?? true {
                    oldestPendingCreatedAt = task.createdAt
                }
            }
        }
        var summary: [String: String] = [
            "outbox_total_tasks": String(tasks.count),
            "outbox_pending_count": String(pendingCount),
            "outbox_retrying_count": String(retryingCount),
            "outbox_failed_count": String(failedCount),
            "outbox_needs_review_count": String(needsReviewCount),
            "outbox_pending_attachments": "\(pendingAttachmentsRemaining)/\(pendingAttachmentsTotal)",
            "outbox_in_flight_count": String(inFlightSubmissions.count),
            "outbox_serial_in_flight": serialSubmissionInFlight ? "true" : "false",
            "outbox_pending_uploads": String(pendingAttachmentUploads.count),
            "outbox_store_connection_state": connectionState.rawValue,
            "outbox_has_backoff": nextConnectionAttempt != nil ? "true" : "false",
        ]
        if let oldestPendingCreatedAt {
            let ageSeconds = max(0, Int(referenceDate.timeIntervalSince(oldestPendingCreatedAt)))
            summary["outbox_oldest_pending_age_s"] = String(ageSeconds)
        }
        return summary
    }

    /// Triggers the Mac gateway to export a redacted diagnostics `.zip` locally.
    public func exportDiagnostics(_ payload: DiagnosticsUploadPayload) async throws -> DiagnosticsExportResult {
        try await client.exportDiagnostics(payload)
    }

    public func fetchWorkOverview(limit: Int = 15) async throws -> ConversationWorkOverview {
        guard canContactServer else { throw CancellationError() }
        return try await client.workOverview(limit: limit)
    }
    public func refreshWorkOverview() async throws {
        let generation = lifetime
        let overview = try await fetchWorkOverview()
        try Task.checkCancellation()
        guard generation == lifetime else { throw CancellationError() }
        if overview != workOverview {
            workOverview = overview
            scheduleCheckpointSave()
        }
    }

    public func fetchWorkDetail(id: String) async throws -> ConversationWorkDetail {
        guard canContactServer else { throw CancellationError() }
        let detail = try await client.workDetail(id: id)
        for item in detail.attachments { cachedWorkAttachments[item.id] = item }
        return detail
    }

    @discardableResult
    public func setMessageFeedback(messageID: String, reaction: String?, operationID: UUID = UUID()) async -> Bool {
        let trimmedID = messageID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedID.isEmpty else { return false }
        if conversation != nil && !supportsChatFeedback {
            feedbackSyncEpoch &+= 1
            return false
        }
        let trimmedReaction = reaction?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let normalized: String?
        if trimmedReaction.isEmpty {
            normalized = nil
        } else if let valid = ChatMessageReaction.normalize(trimmedReaction) {
            normalized = valid
        } else {
            feedbackSyncEpoch &+= 1
            return false
        }
        let previous = messageFeedback[trimmedID]
        feedbackMutationCounter &+= 1
        let token = feedbackMutationCounter
        pendingFeedbackMutations[trimmedID] = token
        if let normalized {
            messageFeedback[trimmedID] = normalized
        } else {
            messageFeedback.removeValue(forKey: trimmedID)
        }
        do {
            let response = try await request(source: "messageFeedback") {
                try await client.setMessageFeedback(messageID: trimmedID, reaction: normalized, operationID: operationID)
            }
            if pendingFeedbackMutations[trimmedID] == token {
                pendingFeedbackMutations.removeValue(forKey: trimmedID)
                if let confirmed = response.reaction, !confirmed.isEmpty {
                    messageFeedback[trimmedID] = confirmed
                } else {
                    messageFeedback.removeValue(forKey: trimmedID)
                }
                feedbackSyncEpoch &+= 1
                scheduleCheckpointSave()
            }
            return true
        } catch {
            if pendingFeedbackMutations[trimmedID] == token {
                pendingFeedbackMutations.removeValue(forKey: trimmedID)
                if let previous {
                    messageFeedback[trimmedID] = previous
                } else {
                    messageFeedback.removeValue(forKey: trimmedID)
                }
                feedbackSyncEpoch &+= 1
            }
            return false
        }
    }

    @discardableResult
    public func respondToChoice(
        _ decision: ChatChoiceDecisionRequest,
        operationID: UUID = UUID()
    ) async -> ChoiceRespondResponse? {
        guard !decision.messageID.isEmpty, !decision.cardKey.isEmpty else { return nil }
        let stateKey = "\(decision.messageID):\(decision.cardKey)"
        let previous = choiceStates[stateKey]
        let optimisticStatus = decision.disposition == "proceed" ? "submitted" : "declined"
        let optimistic = ChatChoiceState(
            messageID: decision.messageID,
            cardKey: decision.cardKey,
            cardID: decision.cardID.isEmpty ? (previous?.cardID ?? "") : decision.cardID,
            cardKind: decision.cardKind.isEmpty ? (previous?.cardKind ?? "choice") : decision.cardKind,
            cardTopic: decision.cardTopic.isEmpty ? (previous?.cardTopic ?? "") : decision.cardTopic,
            cardTitle: decision.cardTitle.isEmpty ? (previous?.cardTitle ?? "") : decision.cardTitle,
            disposition: decision.updateReason ? (previous?.disposition ?? decision.disposition) : decision.disposition,
            status: decision.updateReason ? (previous?.status ?? optimisticStatus) : optimisticStatus,
            selectedOptionIDs: decision.updateReason ? (previous?.selectedOptionIDs ?? decision.selectedOptionIDs) : decision.selectedOptionIDs,
            selectedLabels: decision.updateReason ? (previous?.selectedLabels ?? decision.selectedLabels) : decision.selectedLabels,
            unselectedLabels: decision.updateReason ? (previous?.unselectedLabels ?? decision.unselectedLabels) : decision.unselectedLabels,
            reason: decision.updateReason ? decision.reason : (decision.disposition == "proceed" ? "" : decision.reason),
            replyMessageID: previous?.replyMessageID,
            operationID: operationID.uuidString.lowercased(),
            updatedAt: now().timeIntervalSince1970
        )

        // Seamless downgrade when connected to an older Mac server without `capabilities.chat_feedback`.
        if conversation != nil && !supportsChatFeedback {
            let reply = decision.replyText.trimmingCharacters(in: .whitespacesAndNewlines)
            if decision.disposition == "proceed", decision.sendReply, !reply.isEmpty {
                do {
                    try enqueueIndependentMessage(reply)
                    choiceStates[stateKey] = optimistic
                    feedbackSyncEpoch &+= 1
                    scheduleCheckpointSave()
                    if conversation == nil {
                        await discoverConversation()
                    }
                    await deliverPending(userInitiated: true)
                    return ChoiceRespondResponse(
                        ok: true,
                        idempotent: false,
                        changed: true,
                        alreadyDecided: false,
                        choiceState: optimistic,
                        run: nil
                    )
                } catch {
                    feedbackSyncEpoch &+= 1
                    return nil
                }
            }
            if !decision.updateReason {
                choiceStates[stateKey] = optimistic
                scheduleCheckpointSave()
            }
            feedbackSyncEpoch &+= 1
            return nil
        }

        feedbackMutationCounter &+= 1
        let token = feedbackMutationCounter
        pendingChoiceMutations[stateKey] = token
        choiceStates[stateKey] = optimistic
        do {
            let response = try await request(source: "choiceRespond") {
                try await client.respondToChoice(decision, operationID: operationID)
            }
            if pendingChoiceMutations[stateKey] == token {
                pendingChoiceMutations.removeValue(forKey: stateKey)
                if let authoritative = response.choiceState {
                    choiceStates[stateKey] = authoritative
                }
                feedbackSyncEpoch &+= 1
            }
            if let run = response.run, !run.runID.isEmpty {
                _ = try? applyLiveRun(run)
                if subscription == nil {
                    await receiveSharedMessages()
                }
            }
            scheduleCheckpointSave()
            return response
        } catch {
            // Only fall back to quickReply on an unstructured legacy route-missing 404 before
            // server chat_feedback support is confirmed. A structured `not_found` (e.g. missing
            // message ID) on a capable server is a domain error, not a missing route.
            if case AgentClientError.http(status: 404, let code, _, _) = error,
               !supportsChatFeedback,
               code != "not_found",
               decision.disposition == "proceed", decision.sendReply {
                let reply = decision.replyText.trimmingCharacters(in: .whitespacesAndNewlines)
                if !reply.isEmpty, (try? enqueueIndependentMessage(reply)) != nil {
                    if pendingChoiceMutations[stateKey] == token {
                        pendingChoiceMutations.removeValue(forKey: stateKey)
                        choiceStates[stateKey] = optimistic
                        feedbackSyncEpoch &+= 1
                    }
                    scheduleCheckpointSave()
                    if conversation == nil {
                        await discoverConversation()
                    }
                    await deliverPending(userInitiated: true)
                    return ChoiceRespondResponse(
                        ok: true,
                        idempotent: false,
                        changed: true,
                        alreadyDecided: false,
                        choiceState: optimistic,
                        run: nil
                    )
                }
            }
            if pendingChoiceMutations[stateKey] == token {
                pendingChoiceMutations.removeValue(forKey: stateKey)
                if let previous {
                    choiceStates[stateKey] = previous
                } else {
                    choiceStates.removeValue(forKey: stateKey)
                }
                feedbackSyncEpoch &+= 1
            }
            return nil
        }
    }

    public func refreshConversationFeedbackIncremental() async {
        guard canContactServer, !serverIsThrottling else { return }
        let generation = lifetime
        var changed = false
        let initialTs = feedbackServerTs
        do {
            for _ in 0..<10 {
                let cursorBefore = feedbackServerTs
                let snap = try await request(source: "feedbackSync", bestEffort: true) {
                    try await client.fetchConversationFeedback(afterTs: cursorBefore)
                }
                guard generation == lifetime else { return }
                for (mid, reaction) in snap.messageFeedback where pendingFeedbackMutations[mid] == nil {
                    if messageFeedback[mid] != reaction {
                        messageFeedback[mid] = reaction
                        changed = true
                    }
                }
                for clearedID in snap.clearedMessageIDs where pendingFeedbackMutations[clearedID] == nil {
                    if messageFeedback.removeValue(forKey: clearedID) != nil {
                        changed = true
                    }
                }
                for (key, state) in snap.choiceStates where pendingChoiceMutations[key] == nil {
                    if choiceStates[key] != state {
                        choiceStates[key] = state
                        changed = true
                    }
                }
                if let ts = snap.serverTs {
                    feedbackServerTs = max(feedbackServerTs ?? 0, ts)
                }
                guard snap.hasMore,
                      let nextTs = snap.serverTs,
                      nextTs > (cursorBefore ?? -1) else {
                    break
                }
            }
            if changed || feedbackServerTs != initialTs {
                scheduleCheckpointSave()
            }
        } catch {
            // Best-effort sync; next snapshot or invalidation reconciles cleanly.
        }
    }

    private func scheduleIncrementalFeedbackRefresh() {
        if feedbackRefreshTask != nil {
            feedbackRefreshPending = true
            return
        }
        let generation = lifetime
        feedbackRefreshTask = Task { @MainActor [weak self] in
            defer {
                if let self, self.lifetime == generation {
                    self.feedbackRefreshTask = nil
                    self.feedbackRefreshPending = false
                }
            }
            guard let self else { return }
            repeat {
                self.feedbackRefreshPending = false
                await self.refreshConversationFeedbackIncremental()
            } while self.feedbackRefreshPending && !Task.isCancelled && self.lifetime == generation
        }
    }

    private func mergeEmbeddedFeedback(from page: ConversationPage) {
        if let incomingFeedback = page.messageFeedback {
            for (mid, reaction) in incomingFeedback where pendingFeedbackMutations[mid] == nil {
                if messageFeedback[mid] != reaction {
                    messageFeedback[mid] = reaction
                }
            }
        }
        if let incomingChoices = page.choiceStates {
            for (key, state) in incomingChoices where pendingChoiceMutations[key] == nil {
                if choiceStates[key] != state {
                    choiceStates[key] = state
                }
            }
        }
    }

    private func applySnapshotFeedback(
        messageFeedback incomingFeedback: [String: String]?,
        choiceStates incomingChoices: [String: ChatChoiceState]?,
        pageMessageIDs: Set<String>
    ) {
        if let incomingFeedback {
            var nextFeedback = messageFeedback
            for id in pageMessageIDs where pendingFeedbackMutations[id] == nil {
                if let reaction = incomingFeedback[id] {
                    nextFeedback[id] = reaction
                } else {
                    nextFeedback.removeValue(forKey: id)
                }
            }
            for (id, reaction) in incomingFeedback where pendingFeedbackMutations[id] == nil {
                nextFeedback[id] = reaction
            }
            if nextFeedback != messageFeedback {
                messageFeedback = nextFeedback
            }
        }
        if let incomingChoices {
            var nextChoices = choiceStates
            for (key, state) in incomingChoices where pendingChoiceMutations[key] == nil {
                nextChoices[key] = state
            }
            if nextChoices != choiceStates {
                choiceStates = nextChoices
            }
        }
    }

    public func invalidateLearnedPreferencesCache() {
        learnedPreferencesGeneration &+= 1
        cachedLearnedPreferences = nil
    }

    public func fetchLearnedPreferences(minimumInterval: TimeInterval = 0) async throws -> LearnedPreferencesResponse {
        if minimumInterval > 0,
           let cached = cachedLearnedPreferences,
           now().timeIntervalSince(cached.fetchedAt) < minimumInterval {
            return cached.value
        }
        let generation = learnedPreferencesGeneration
        let fetched = try await request(source: "learnedPreferences") {
            try await client.fetchLearnedPreferences()
        }
        if learnedPreferencesGeneration == generation {
            cachedLearnedPreferences = (fetched, now())
        }
        return fetched
    }

    public func decideLearnedPreferenceProposal(
        proposalID: String,
        action: String,
        operationID: UUID = UUID()
    ) async throws -> LearnedPreferenceDecideResponse {
        let response = try await request(source: "learnedPreferencesDecide") {
            try await client.decideLearnedPreferenceProposal(proposalID: proposalID, action: action, operationID: operationID)
        }
        invalidateLearnedPreferencesCache()
        return response
    }

    public func editLearnedPreference(
        ruleID: String,
        ruleText: String,
        operationID: UUID = UUID()
    ) async throws -> LearnedPreferenceEditResponse {
        let response = try await request(source: "learnedPreferencesEdit") {
            try await client.editLearnedPreference(ruleID: ruleID, ruleText: ruleText, operationID: operationID)
        }
        invalidateLearnedPreferencesCache()
        return response
    }

    public func revokeLearnedPreference(
        ruleID: String,
        restore: Bool = false,
        operationID: UUID = UUID()
    ) async throws -> LearnedPreferenceRevokeResponse {
        let response = try await request(source: "learnedPreferencesRevoke") {
            try await client.revokeLearnedPreference(ruleID: ruleID, restore: restore, operationID: operationID)
        }
        invalidateLearnedPreferencesCache()
        return response
    }

    public func refreshScheduledTasks() async throws {
        guard canContactServer else { throw CancellationError() }
        let generation = lifetime
        let fetched = try await client.scheduledTasks()
        try Task.checkCancellation()
        guard generation == lifetime else { throw CancellationError() }
        scheduledTasks = fetched
        scheduledTasksLoaded = true
    }

    public func toggleScheduledTask(_ task: ScheduledTask, enabled: Bool) async throws {
        guard canContactServer else { throw CancellationError() }
        let generation = lifetime
        let previousEnabled = scheduledTasks.first(where: { $0.id == task.id })?.enabled ?? task.enabled
        if let idx = scheduledTasks.firstIndex(where: { $0.id == task.id }) {
            scheduledTasks[idx].enabled = enabled
        }
        do {
            let updated = try await client.toggleScheduledTask(id: task.id, enabled: enabled)
            guard generation == lifetime else { throw CancellationError() }
            if let idx = scheduledTasks.firstIndex(where: { $0.id == updated.id }) {
                scheduledTasks[idx] = updated
            } else {
                scheduledTasks.append(updated)
            }
        } catch {
            if generation == lifetime, let idx = scheduledTasks.firstIndex(where: { $0.id == task.id }) {
                scheduledTasks[idx].enabled = previousEnabled
            }
            throw error
        }
    }

    public func deleteScheduledTask(id: String) async throws {
        guard canContactServer else { throw CancellationError() }
        let generation = lifetime
        try await client.deleteScheduledTask(id: id)
        guard generation == lifetime else { throw CancellationError() }
        scheduledTasks.removeAll { $0.id == id }
    }

    public func runScheduledTaskNow(id: String) async throws -> ScheduledTaskRunReceipt {
        guard canContactServer else { throw CancellationError() }
        let generation = lifetime
        let receipt = try await client.runScheduledTask(id: id)
        guard generation == lifetime else { throw CancellationError() }
        if let idx = scheduledTasks.firstIndex(where: { $0.id == id }) {
            scheduledTasks[idx].lastRunStatus = ScheduledTask.RunStatus.running.rawValue
        }
        Task { @MainActor [weak self] in
            guard let self, self.lifetime == generation else { return }
            _ = try? await self.refreshWorkOverview()
            _ = try? await self.refreshScheduledTasks()
        }
        return receipt
    }
    private func cancel(id: String, generation: Int, targetRunID: String? = nil) async {
        if pendingCancellations[id] == nil { pendingCancellations[id] = Cancellation(operationID: UUID(), generation: generation, targetRunID: targetRunID) }
        do { try persist(tasks: tasks, draft: draft); try await sendCancellation(id); await receiveSharedMessages() }
        catch { recordControlFailure(error) }
    }
    private func sendCancellation(_ id: String) async throws {
        guard let value = pendingCancellations[id] else { return }
        do { try await request { try await client.cancelWork(id: id, operationID: value.operationID, generation: value.generation, targetRunID: value.targetRunID) } }
        catch {
            if case AgentClientError.http(let status, _, _, _) = error, [400, 404, 409].contains(status) {
                pendingCancellations.removeValue(forKey: id)
                try persist(tasks: tasks, draft: draft)
            }
            throw error
        }
        pendingCancellations.removeValue(forKey: id)
        try persist(tasks: tasks, draft: draft)
        failures[.control] = nil
    }
    private func deliverCancellations() async {
        for id in Array(pendingCancellations.keys) {
            guard canContactServer, nextConnectionAttempt == nil else { return }
            do { try await sendCancellation(id) }
            catch { recordControlFailure(error) }
        }
    }

    public func retryReport(_ work: ConversationWork) async {
        guard work.reportRetryAvailable == true, controlsInFlight.insert(work.id).inserted else { return }
        defer { controlsInFlight.remove(work.id) }
        if pendingReports[work.id] == nil { pendingReports[work.id] = UUID() }
        do { try persist(tasks: tasks, draft: draft); try await sendReport(work.id); await receiveSharedMessages() }
        catch { recordControlFailure(error) }
    }
    private func sendReport(_ id: String) async throws {
        guard let operation = pendingReports[id] else { return }
        do { try await request { try await client.retryReport(id: id, operationID: operation) } }
        catch {
            if case AgentClientError.http(let status, _, _, _) = error, [400, 404, 409].contains(status) {
                pendingReports.removeValue(forKey: id); try persist(tasks: tasks, draft: draft)
            }
            throw error
        }
        pendingReports.removeValue(forKey: id); try persist(tasks: tasks, draft: draft); failures[.control] = nil
    }
    private func deliverReports() async {
        for id in Array(pendingReports.keys) {
            guard canContactServer, nextConnectionAttempt == nil else { return }
            do { try await sendReport(id) } catch { recordControlFailure(error) }
        }
    }

    public func resolveUnknown(_ run: AgentRun) async {
        guard controlsInFlight.insert(run.runID).inserted else { return }
        defer { controlsInFlight.remove(run.runID) }
        do { try await request { try await client.resolveUnknown(run: run) }; failures[.control] = nil; await refresh() }
        catch { recordControlFailure(error) }
    }

    public func markVisibleMessagesRead(through sequence: Int) async -> Bool {
        guard conversation != nil, messages.contains(where: { $0.seq == sequence && $0.sourceSession == nil }) else { return false }
        if let lastSeenMessageSequence, sequence > lastSeenMessageSequence {
            self.lastSeenMessageSequence = sequence
            scheduleCheckpointSave()
        }
        guard canContactServer, lastSeenMessageSequence != nil, sequence > visibleReadSeq else { return false }
        pendingReadSeq = max(pendingReadSeq, sequence)
        guard !sendingReadReceipt else { return false }
        sendingReadReceipt = true
        defer { sendingReadReceipt = false }
        do {
            while pendingReadSeq > visibleReadSeq {
                let through = pendingReadSeq
                try await request { try await client.markConversationRead(through: through) }
                visibleReadSeq = max(visibleReadSeq, through)
            }
            return true
        } catch { return false }
    }

    private func reconcile(_ id: UUID) async {
        guard let original = tasks.first(where: { $0.id == id }) else { return }
        guard let run = original.run else { return }
        do {
            let snapshot = try await request { try await client.run(id: run.runID) }
            guard snapshot.runID == run.runID else { throw StoreError.invalidResponse }
            guard !snapshot.runID.isEmpty, snapshot.sessionID == original.sessionID else { throw StoreError.invalidResponse }
            try update(id) {
                $0.run = snapshot; $0.lastConfirmedAt = now(); $0.lastError = nil
                $0.needsReview = !["started", "queued", "running", "steering", "stopping", "waiting_for_approval", "waiting_for_input", "waiting_for_computer", "not_applied", "completed", "failed", "cancelled", "interrupted"].contains(snapshot.status)
                if snapshot.status == "not_applied" { $0.needsReview = true; $0.lastError = "补充未送达，可改为新消息。" }
                else if $0.needsReview { $0.lastError = StoreError.unknownOutcome.localizedDescription }
            }
            failures[.delivery] = nil
            observeReplyIfNeeded(id)
        } catch { record(error, id: id) }
    }

    private func canSubmitConcurrently(_ task: RemoteTask) -> Bool {
        task.sessionID == sharedSessionID
            && task.targetRunID == nil
            && task.targetWorkID == nil
            && (task.attachments?.isEmpty ?? true)
            && task.backgroundMessageIDs == nil
    }

    private func deliverPending(userInitiated: Bool = false) async {
        guard canContactServer, !serverIsThrottling else { return }
        if nextConnectionAttempt != nil {
            freshUserTaskIDs.removeAll()
            return
        }
        // Background & reconnect sweeps stay single-lane so offline backlogs drain in strict FIFO order.
        // Freshly enqueued plain-text user sends bypass already-in-flight independent submissions via
        // `inFlightSubmissions` so a hung socket or attachment upload never head-of-line blocks chat.
        if !userInitiated && (!inFlightSubmissions.isEmpty || serialSubmissionInFlight) { return }
        var attempted: Set<UUID> = []
        while let next = tasks.first(where: { task in
            let laneBusy = !inFlightSubmissions.isEmpty || serialSubmissionInFlight
            let allowedWhileBusy = userInitiated && canSubmitConcurrently(task) && freshUserTaskIDs.contains(task.id)
            return Self.isEligibleForOutboxDelivery(task)
                && !inFlightSubmissions.contains(task.id)
                && !attempted.contains(task.id)
                && (!laneBusy || allowedWhileBusy)
                && (canSubmitConcurrently(task) || !serialSubmissionInFlight)
        }) {
            guard !Task.isCancelled, canContactServer, !serverIsThrottling else { return }
            if nextConnectionAttempt != nil {
                freshUserTaskIDs.removeAll()
                return
            }
            attempted.insert(next.id)
            freshUserTaskIDs.remove(next.id)
            let isConcurrent = canSubmitConcurrently(next)
            inFlightSubmissions.insert(next.id)
            if !isConcurrent { serialSubmissionInFlight = true }
            defer {
                inFlightSubmissions.remove(next.id)
                if !isConcurrent { serialSubmissionInFlight = false }
            }
            await submit(next.id)
        }
    }

    private func submit(_ id: UUID, repairConnection: Bool = true) async {
        guard let original = tasks.first(where: { $0.id == id }), original.run == nil, !original.needsReview else { return }
        // New messages require the server-owned identity. A failed discovery must
        // never silently bypass its durable inbox through the legacy /v1/runs door.
        guard original.sessionID != sharedSessionID || conversation != nil else { return }
        do {
            if original.retryableDeliveryError == true, original.lastError != nil {
                try? update(id, persistImmediately: false) {
                    $0.lastError = nil
                    $0.retryableDeliveryError = nil
                }
            }
            if original.firstAttemptAt == nil {
                if original.attachments?.contains(where: { $0.recording != nil }) == true {
                    if conversation?.capabilities.recordingReferences != true {
                        await discoverConversation(refreshContract: true)
                    }
                    guard conversation?.capabilities.recordingReferences == true else {
                        guard connectionState == .ready, !refreshConversationOnRecovery else { return }
                        throw StoreError.unsupportedRecordingReferences
                    }
                }
                // Diagnostic timestamps piggyback on the crash-critical `firstAttemptAt`/`replayBefore`
                // persist right below instead of synchronously re-encoding tasks.json twice on MainActor.
                try update(id, persistImmediately: false) { $0.deliveryStartedAt = now() }
                if original.backgroundMessageIDs == nil { try await prepareSubmission?(original) }
                try Task.checkCancellation()
                try update(id, persistImmediately: false) { $0.sourcesPreparedAt = now() }
                let guarantee: AgentCapabilities.Features.Idempotency?
                if original.sessionID == sharedSessionID, let shared = conversation?.capabilities.messageIdempotency {
                    guarantee = shared
                } else {
                    // Older servers and legacy runs retain their original API contract.
                    let capabilities = try await submissionCapabilities()
                    guard capabilities.features.runSubmission == true else { throw StoreError.unsupportedServer }
                    guarantee = capabilities.features.runsIdempotency
                }
                guard let guarantee, guarantee.supported == true, guarantee.durable == true,
                      let retention = guarantee.retentionSeconds, retention > 120 else {
                    throw StoreError.unsupportedServer
                }
                let start = now()
                try update(id) {
                    $0.firstAttemptAt = start
                    // A conservative bound: never replay after the server may have forgotten the key.
                    $0.replayBefore = start.addingTimeInterval(TimeInterval(retention - 60))
                }
            }
            guard let current = tasks.first(where: { $0.id == id }),
                  let deadline = current.replayBefore, now() < deadline else {
                try update(id) { $0.needsReview = true; $0.lastError = StoreError.expiredReceipt.localizedDescription }
                if original.backgroundMessageIDs != nil { failures[.delivery] = StoreError.expiredReceipt.localizedDescription }
                return
            }
            var submissionAttachments = current.attachments
            if original.sessionID == sharedSessionID,
               let pendingAttachments = submissionAttachments,
               pendingAttachments.contains(where: { $0.data != nil && $0.assetSHA256 == nil }) {
                let inlineImageTotal = pendingAttachments
                    .filter { $0.kind == .image && $0.assetSHA256 == nil }
                    .reduce(0) { $0 + ($1.data?.count ?? 0) }
                let requiresBinary = pendingAttachments.contains(where: { item in
                    guard let raw = item.data, item.assetSHA256 == nil else { return false }
                    if item.kind != .image { return true }
                    return raw.count > AgentAttachment.maxInlineLegacyImageBytes
                        || !["image/jpeg", "image/png"].contains(item.mediaType.lowercased())
                }) || inlineImageTotal > AgentAttachment.maxInlineLegacyTotalImageBytes
                var supportsBinary = conversation?.capabilities.binaryAttachmentUpload == true
                if requiresBinary && !supportsBinary {
                    await discoverConversation(refreshContract: true)
                    supportsBinary = conversation?.capabilities.binaryAttachmentUpload == true
                }
                if requiresBinary && !supportsBinary {
                    guard connectionState == .ready, !refreshConversationOnRecovery else { return }
                    throw StoreError.unsupportedBinaryAttachmentUpload
                }
                if supportsBinary {
                    var resolvedList = pendingAttachments
                    for index in resolvedList.indices {
                        let item = resolvedList[index]
                        guard let raw = item.data, item.assetSHA256 == nil else { continue }
                        let expectedDigest = Self.sha256Hex(raw)
                        let uploadGeneration = transportRecoveryGeneration
                        let uploadTask = Task { [client] in
                            try await client.uploadConversationAttachment(
                                raw,
                                mediaType: item.mediaType,
                                filename: item.name,
                                operationID: item.id
                            )
                        }
                        pendingAttachmentUploads[id] = (generation: uploadGeneration, task: uploadTask)
                        defer {
                            if pendingAttachmentUploads[id]?.task == uploadTask {
                                pendingAttachmentUploads.removeValue(forKey: id)
                            }
                        }
                        let receipt = try await request {
                            try await withTaskCancellationHandler {
                                try await uploadTask.value
                            } onCancel: {
                                uploadTask.cancel()
                            }
                        }
                        guard receipt.assetSHA256 == expectedDigest else {
                            throw StoreError.invalidResponse
                        }
                        await Self.writeCachedAttachment(raw, sha256: receipt.assetSHA256)
                        let updated = item.withUploadedAsset(sha256: receipt.assetSHA256)
                        resolvedList[index] = updated
                        try update(id) { task in
                            task.lastError = nil
                            task.retryableDeliveryError = nil
                            if var current = task.attachments,
                               let matchIndex = current.firstIndex(where: { $0.id == item.id }) {
                                current[matchIndex] = updated
                                task.attachments = current
                            } else {
                                task.attachments = resolvedList
                            }
                        }
                        submissionAttachments = resolvedList
                    }
                }
            }
            let receipt: AgentRun
            var events: AsyncThrowingStream<AgentRunEvent, Error>?
            if conversation?.capabilities.conversationEvents != true && conversation?.capabilities.messageStreaming == true && original.sessionID == sharedSessionID {
                let feed = try await request { try await client.submitMessageFeed(input: original.input, operationID: id, targetRunID: original.targetRunID, generation: original.targetGeneration, workID: original.targetWorkID, attachments: submissionAttachments) }
                receipt = feed.receipt; events = feed.events
            } else if conversation != nil && original.sessionID == sharedSessionID {
                let attachmentsForPost = submissionAttachments
                let post = Task { [client] in
                    try await client.submitMessage(input: original.input, operationID: id, targetRunID: original.targetRunID,
                        generation: original.targetGeneration, workID: original.targetWorkID, attachments: attachmentsForPost)
                }
                pendingMessagePosts[id] = post
                defer { pendingMessagePosts.removeValue(forKey: id) }
                receipt = try await request {
                    try await withTaskCancellationHandler { try await post.value } onCancel: { post.cancel() }
                }
            } else {
                receipt = try await request { try await client.submit(input: original.input, sessionID: original.sessionID, operationID: id) }
            }
            guard !receipt.runID.isEmpty, receipt.sessionID == nil || receipt.sessionID == original.sessionID else {
                throw StoreError.invalidResponse
            }
            markConnectionReady()
            // Upstream POST returns a small admission receipt (started, no session_id).
            // Persist its run ID before GET, so a lost status response never causes a second POST.
            try update(id) {
                // A pushed state may beat the POST response. Never overwrite it with an older receipt.
                if $0.lastConfirmedAt == nil { $0.run = receipt }
                $0.lastError = nil; $0.admittedAt = $0.admittedAt ?? now()
                if receipt.status == "not_applied" { $0.needsReview = true; $0.lastError = "补充未送达，可改为新消息。" }
            }
            observeReplyIfNeeded(id, events: events)
            // A schema 1 outbox may create its original session only on this POST.
            if original.sessionID == sessionID { await adoptLegacyConversationIfNeeded() }
        } catch {
            // The persistent stream may confirm admission before the POST response is lost.
            if (Self.isTransientConnectionFailure(error) || AgentTransportFailure.isCancelled(error)),
               tasks.first(where: { $0.id == id })?.run != nil { return }
            // Do not immediately fire a duplicate parallel upload when a large attachment POST timed out
            // (its bytes may still be landing over slow DERP and SSE will confirm admission); let the
            // durable outbox reconcile cleanly instead of saturating DERP with concurrent copies.
            let timedOutLargeAttachment = (error as? URLError)?.code == .timedOut
                && original.attachments?.contains(where: { $0.data != nil || ($0.text?.utf8.count ?? 0) > 32 * 1024 }) == true
            // Repair a stale transport without waiting for the periodic outbox sweep.
            // Only the durable owner replays this identical operation, at most once.
            if repairConnection, !timedOutLargeAttachment, Self.isRepairableSocketFailure(error),
               tasks.first(where: { $0.id == id })?.firstAttemptAt != nil {
                nextConnectionAttempt = nil
                await submit(id, repairConnection: false)
                return
            }
            record(error, id: id)
        }
    }

    private func submissionCapabilities() async throws -> AgentCapabilities {
        if let cachedCapabilities, now() < cachedCapabilities.until { return cachedCapabilities.value }
        if let loadingCapabilities { return try await loadingCapabilities.value }
        let task = Task { try await request { try await client.capabilities() } }
        loadingCapabilities = task
        defer { loadingCapabilities = nil }
        let value = try await task.value
        try Task.checkCancellation()
        cachedCapabilities = (value, now().addingTimeInterval(60))
        return value
    }

    nonisolated private static func shouldPersistImmediately(_ event: AgentRunEvent, existingFirstText: Date?) -> Bool {
        if ["message.committed", "message.interim", "run.completed", "run.failed", "run.cancelled", "run.interrupted", "replay.truncated"].contains(event.event) {
            return true
        }
        if existingFirstText == nil, event.event == "message.delta", event.delta?.isEmpty == false {
            return true
        }
        return false
    }

    private func pruneSharedRunReplies() {
        guard !sharedRunReplies.isEmpty else { return }
        let localRunIDs = Set(tasks.compactMap { $0.run?.runID })
        let activeSharedRunIDs = Set(sharedRuns.lazy.filter { !$0.isTerminal }.map(\.runID))
        for runID in Array(sharedRunReplies.keys) {
            if localRunIDs.contains(runID) || !activeSharedRunIDs.contains(runID) {
                sharedRunReplies.removeValue(forKey: runID)
            }
        }
    }

    private func stripConfirmedAttachmentPayloads(_ source: [RemoteTask]) -> [RemoteTask] {
        guard source.contains(where: { $0.attachments?.contains(where: { $0.data != nil }) == true }) else { return source }
        let confirmedOperations = Set(messages.compactMap(\.operationID))
        let confirmedUserRuns = Set(messages.lazy.filter { $0.role == "user" }.compactMap(\.runID))
        var updated = source
        for index in updated.indices {
            guard let run = updated[index].run, run.status != "not_applied",
                  let attachments = updated[index].attachments,
                  attachments.contains(where: { $0.data != nil }) else { continue }
            let serverConfirmed = confirmedOperations.contains(updated[index].id)
                || confirmedUserRuns.contains(run.runID)
                || run.isTerminal
                || conversation == nil
            if serverConfirmed {
                updated[index].attachments = attachments.map { $0.strippingRawPayload() }
            }
        }
        return updated
    }

    private func observeReplyIfNeeded(_ id: UUID, events: AsyncThrowingStream<AgentRunEvent, Error>? = nil) {
        guard conversation?.capabilities.conversationEvents != true,
              observing != nil, eventTasks[id] == nil, let task = tasks.first(where: { $0.id == id }),
              !task.isFinished, !task.needsReview, task.reply?.streamUnavailable != true, let runID = task.run?.runID else { return }
        let observation = UUID(); eventTaskIDs[id] = observation
        eventTasks[id] = Task { [weak self, client] in
            defer { if self?.eventTaskIDs[id] == observation { self?.eventTasks[id] = nil; self?.eventTaskIDs[id] = nil } }
            do {
                if let events {
                    for try await event in events {
                        try Task.checkCancellation()
                        let immediate = Self.shouldPersistImmediately(event, existingFirstText: self?.tasks.first(where: { $0.id == id })?.firstTextReceivedAt)
                        try self?.receive(event, for: id, persistImmediately: immediate)
                        if !immediate { self?.scheduleCheckpointSave() }
                    }
                } else {
                    try await client.observe(runID: runID, after: task.reply?.sequence) { [weak self] event in
                        let immediate = Self.shouldPersistImmediately(event, existingFirstText: await self?.tasks.first(where: { $0.id == id })?.firstTextReceivedAt)
                        try await self?.receive(event, for: id, persistImmediately: immediate)
                        if !immediate { await self?.scheduleCheckpointSave() }
                    }
                }
                if let self, self.draftDirty || self.journalDirty {
                    self.persistInBackground(tasksChanged: self.journalDirty)
                }
            } catch {
                guard !Task.isCancelled else { return }
                if let self, self.draftDirty || self.journalDirty {
                    self.persistInBackground(tasksChanged: self.journalDirty)
                }
                if case AgentClientError.http(401, _, _, _) = error { self?.recordConnectionFailure(error); return }
                // Events are ephemeral on gateway restart; status remains authoritative.
                if case AgentClientError.http(let status, _, _, _) = error, status == 404 {
                    do { try self?.update(id) { if $0.reply == nil { $0.reply = RemoteReply() }; $0.reply?.streamUnavailable = true } }
                    catch { self?.failures[.storage] = error.localizedDescription }
                }
            }
        }
    }

    private func receive(_ event: AgentRunEvent, for id: UUID, persistImmediately: Bool = true) throws {
        try Task.checkCancellation()
        guard let task = tasks.first(where: { $0.id == id }), task.run?.runID == event.runID else { throw StoreError.invalidResponse }
        if event.event == "message.committed" {
            guard conversation != nil, let message = event.message, message.role == "assistant",
                  message.runID == event.runID, message.seq > 0, !message.id.isEmpty,
                  !message.content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { throw StoreError.invalidResponse }
            let previous = messages
            var incoming = [message]
            if let input = event.input {
                guard input.role == "user", input.runID == event.runID, input.operationID == task.id,
                      input.content == task.input, input.seq > 0, input.seq < message.seq, !input.id.isEmpty else { throw StoreError.invalidResponse }
                incoming.insert(input, at: 0)
            } else if !messages.contains(where: { $0.role == "user" && $0.runID == event.runID }) {
                // Older servers do not include the canonical input. Let cursor sync
                // deliver both rows instead of briefly hiding the local user bubble.
                return
            }
            for row in incoming {
                if let existing = messages.first(where: { $0.id == row.id }) {
                    guard existing.seq == row.seq, existing.role == row.role, existing.content == row.content else { throw StoreError.invalidResponse }
                } else {
                    guard !messages.contains(where: { $0.seq == row.seq }) else { throw StoreError.invalidResponse }
                }
            }
            let known = Set(messages.map(\.id))
            let added = incoming.filter { !known.contains($0.id) }
            messages += added; messages.sort { $0.seq < $1.seq }
            // This event can overtake another device's messages. Only contiguous
            // cursor reads advance messageCursor; stable IDs dedupe the later replay.
            do {
                try update(id, persistImmediately: persistImmediately, dirtyMessageIDs: incoming.map(\.id)) {
                    if $0.firstCommittedTextAt == nil { $0.firstCommittedTextAt = now() }
                }
            }
            catch { messages = previous; throw error }
        }
        var reply = task.reply ?? RemoteReply()
        reply.apply(event)
        if reply != task.reply {
            try update(id, persistImmediately: persistImmediately) {
                $0.reply = reply
                if $0.firstTextReceivedAt == nil, event.event == "message.delta", event.delta?.isEmpty == false {
                    $0.firstTextReceivedAt = now()
                }
            }
        }
    }

    private func record(_ error: Error, id: UUID) {
        if error is CancellationError || (error as? URLError)?.code == .cancelled { return }
        do {
            try update(id) {
                $0.lastError = error.localizedDescription
                $0.retryableDeliveryError = Self.isTransientConnectionFailure(error)
                switch error {
                case StoreError.unsupportedRecordingReferences, StoreError.unsupportedBinaryAttachmentUpload:
                    $0.deliveryFailure = .macUpgradeRequired
                    $0.needsReview = true
                case StoreError.recordingReferenceChanged, AgentClientError.http(409, "recording_reference_changed", _, _):
                    $0.deliveryFailure = .recordingReferenceChanged
                    $0.lastError = StoreError.recordingReferenceChanged.localizedDescription
                    $0.needsReview = true
                case AgentClientError.http(let status, _, _, _) where [400, 403, 404, 409, 410, 413, 422].contains(status):
                    $0.needsReview = true
                case is StoreError:
                    $0.needsReview = true
                default: break
                }
            }
            if tasks.first(where: { $0.id == id }).map({ $0.backgroundMessageIDs != nil && $0.needsReview }) == true {
                failures[.delivery] = error.localizedDescription
            }
        } catch { failures[.storage] = error.localizedDescription }
    }

    private func startConversationSubscription(respectBackoff: Bool = false) {
        if subscription?.isRunning == false { subscription = nil }
        if respectBackoff, let deadline = nextConnectionAttempt, now() < deadline { return }
        guard subscription == nil, !serverIsThrottling, conversation?.capabilities.conversationEvents == true,
              canContactServer, connectionState != .unavailable, let owner = observationID else { return }
        let includeDomains = conversation?.capabilities.domainEvents == true
        subscription = ConversationSubscription(client: client, includeDomains: includeDomains, cursor: { [weak self] in self?.eventCursor },
            snapshot: { [weak self] value in
                guard let self, self.observationID == owner, self.canContactServer else { throw CancellationError() }
                try self.applyConversationSnapshot(value)
            }, event: { [weak self] value in
                guard let self, self.observationID == owner, self.canContactServer else { throw CancellationError() }
                try self.applyConversationEvent(value)
            }, failed: { [weak self] error in
                guard let self, self.observationID == owner else { return }
                // Never synchronously block MainActor encoding multi-MB tasks.json mid-typing when
                // the stream disconnects; flushPendingPersistence() stays reserved for background()/retire().
                if self.journalDirty {
                    self.persistInBackground(tasksChanged: true)
                } else if self.draftDirty {
                    self.persistDraftInBackground()
                }
                if !self.confirmedInCurrentForeground, !self.absorbedInitialStreamSocketFailure,
                   self.connectionState == .ready, AgentTransportFailure.isTransient(error) {
                    self.absorbedInitialStreamSocketFailure = true
                    self.onConnectionDiagnostic?("conversationSubscription", .ready, error, nil)
                    self.failures[.synchronization] = self.connectionErrorDescription(error)
                    return
                }
                self.recordConnectionFailure(error, operation: "conversationSubscription")
                self.failures[.synchronization] = self.connectionErrorDescription(error)
                if error is StoreError || error is DecodingError {
                    self.markUnavailable(error, operation: "conversationSubscription")
                }
            })
    }

    private func mergeConversationMessages(_ incoming: [ConversationMessage], fromHistory: Bool) throws {
        guard !incoming.isEmpty else { return }
        // Index once per page instead of scanning the whole transcript for every row.
        let indexByID = Dictionary(messages.enumerated().map { ($0.element.id, $0.offset) },
                                   uniquingKeysWith: { first, _ in first })
        let sequences = Set(messages.lazy.map(\.seq))
        for message in incoming {
            guard message.seq > 0, !message.id.isEmpty, ["user", "assistant"].contains(message.role) else { throw StoreError.invalidResponse }
            if let index = indexByID[message.id] {
                let saved = messages[index]
                guard saved.seq == message.seq, saved.role == message.role else { throw StoreError.invalidResponse }
                if saved.content != message.content {
                    // Dream rewrites the same briefing row. A replayed creation event can still contain its old text.
                    guard message.role == "assistant", message.sourceKey?.hasPrefix("dream-briefing:") == true,
                          saved.sourceKey?.hasPrefix("dream-briefing:") != false,
                          saved.createdAt == message.createdAt, saved.runID == nil, message.runID == nil,
                          saved.operationID == nil, message.operationID == nil else { throw StoreError.invalidResponse }
                    if fromHistory { messages[index] = message }
                    continue
                }
                if saved.runID != message.runID || saved.operationID != message.operationID
                    || (message.deliveryState != nil && saved.deliveryState != message.deliveryState)
                    || (message.attachments != nil && saved.attachments != message.attachments) {
                    var updated = message
                    updated.deliveryState = message.deliveryState ?? saved.deliveryState
                    messages[index] = updated
                }
            } else {
                guard !sequences.contains(message.seq) else { throw StoreError.invalidResponse }
            }
        }
        let additions = incoming.filter { indexByID[$0.id] == nil }
        if !additions.isEmpty { messages = (messages + additions).sorted { $0.seq < $1.seq } }
        messageCursor = max(messageCursor, incoming.map(\.seq).max() ?? 0)
    }

    @discardableResult
    private func applyLiveRun(_ run: AgentRun) throws -> UUID? {
        guard !run.runID.isEmpty else { throw StoreError.invalidResponse }
        if !run.isTerminal,
           let saved = sharedRuns.first(where: { $0.runID == run.runID })
                ?? tasks.first(where: { $0.run?.runID == run.runID })?.run,
           saved.isTerminal, (run.executionGeneration ?? 0) <= (saved.executionGeneration ?? 0) {
            // A terminal run learned from the inbox can be ahead of the stream replay.
            return nil
        }
        if let index = sharedRuns.firstIndex(where: { $0.runID == run.runID }) {
            if sharedRuns[index] != run { sharedRuns[index] = run }
        } else { sharedRuns.append(run) }
        let operation = messages.first(where: { $0.runID == run.runID && $0.role == "user" })?.operationID
        if let index = tasks.firstIndex(where: { $0.run?.runID == run.runID || $0.id == operation }) {
            tasks[index].run = run; tasks[index].admittedAt = tasks[index].admittedAt ?? now()
            tasks[index].lastConfirmedAt = now(); tasks[index].lastError = nil
            if run.isTerminal { tasks[index].finishedAt = tasks[index].finishedAt ?? now() }
            tasks[index].needsReview = !Self.knownRunStatuses.contains(run.status) || run.status == "not_applied"
            sharedRunReplies.removeValue(forKey: run.runID)
            return tasks[index].id
        } else if run.isTerminal {
            sharedRunReplies.removeValue(forKey: run.runID)
        }
        return nil
    }

    private func finishConfirmedPost() {
        for (operation, post) in pendingMessagePosts {
            if tasks.contains(where: { $0.id == operation && $0.run != nil && $0.lastConfirmedAt != nil }) {
                // The durable event/snapshot is also an acknowledgement. Release the in-flight
                // POST immediately if its HTTP response is stuck in transit.
                post.cancel()
            }
        }
    }

    private func applyLiveWork(_ work: [ConversationWork], states: [String: String], notice: ProviderServiceNotice? = nil) {
        if backgroundWork != work { backgroundWork = work }
        if providerNotice != notice { providerNotice = notice }
        for index in messages.indices {
            if let state = states[messages[index].id], messages[index].deliveryState != state { messages[index].deliveryState = state }
        }
    }

    private func markConnectionReady(operation: StaticString = #function) {
        let restored = connectionState != .ready || !confirmedInCurrentForeground
        if restored {
            onConnectionDiagnostic?(operation, .ready, nil, nil)
        }
        confirmedInCurrentForeground = true
        connectionState = .ready; connectionFailures = 0; nextConnectionAttempt = nil
        if restored {
            connectionReadyRevision &+= 1
            onConnectionRestored?()
        }
    }

    private func liveConnectionConfirmed() {
        connectionConfirmation &+= 1
        markConnectionReady()
        failures[.synchronization] = nil
        if olderMessagesError != nil { olderMessagesError = nil }
        if pendingNotificationTarget != nil, notificationCatchUp == nil {
            notificationRetryAttempt = 0
            retryPendingNotificationCatchUp(queueIfInFlight: false)
        }
    }

    private func applyConversationSnapshot(_ value: ConversationSnapshot, persistImmediately: Bool = false, preservingReplay: Bool = false) throws {
        guard value.conversationID == conversation?.conversationID, value.cursor >= 0 else { throw StoreError.invalidResponse }
        let oldMessages = messages, oldRuns = sharedRuns, oldTasks = tasks, oldWork = backgroundWork
        let oldReplies = sharedRunReplies, oldRecovered = recoveredSupplements
        let oldCursor = eventCursor, oldMessageCursor = messageCursor, oldBefore = olderMessagesBefore
        let oldRunsBefore = snapshotRunsBefore
        let oldMessageFeedback = messageFeedback, oldChoiceStates = choiceStates, oldFeedbackServerTs = feedbackServerTs
        var needsRetainedFeedbackDelta = false
        do {
            let snapshotMin = value.messages.data.map(\.seq).min()
            let localBridgesSnapshot = !oldMessages.isEmpty && snapshotMin != nil && oldMessageCursor >= snapshotMin! - 1
            if value.messages.hasMore, let snapshotMin, !localBridgesSnapshot {
                // Disconnected gap (or cold fresh client): keep a single contiguous tail window
                // and let on-demand `loadOlderPage()` fetch intermediate pages when scrolling up.
                let droppedOps = Set(oldMessages.compactMap(\.operationID))
                let droppedRuns = Set(oldMessages.compactMap(\.runID))
                let newOps = Set(value.messages.data.compactMap(\.operationID))
                let newRuns = Set(value.messages.data.compactMap(\.runID))
                let steeringRecoveredOps = Set(tasks.lazy.filter { $0.steeringRecovered == true }.map(\.id))
                if !steeringRecoveredOps.isEmpty {
                    for row in oldMessages where row.operationID.map({ steeringRecoveredOps.contains($0) }) == true {
                        recoveredSupplements.insert(row.id)
                    }
                }
                tasks = tasks.filter { task in
                    guard task.isFinished && !task.deliveryFailed else { return true }
                    let confirmedInDropped = droppedOps.contains(task.id)
                        || (task.run.map { droppedRuns.contains($0.runID) } ?? false)
                    let stillInNew = newOps.contains(task.id)
                        || (task.run.map { newRuns.contains($0.runID) } ?? false)
                    return !(confirmedInDropped && !stillInNew)
                }
                messages = []
                try mergeConversationMessages(value.messages.data, fromHistory: true)
                olderMessagesBefore = snapshotMin
            } else {
                try mergeConversationMessages(value.messages.data, fromHistory: true)
                if value.messages.hasMore, let snapshotMin {
                    let hasEarlierThanSnapshot = oldMessages.first.map { $0.seq < snapshotMin } ?? false
                    if oldBefore == nil && localBridgesSnapshot && hasEarlierThanSnapshot {
                        olderMessagesBefore = nil
                    } else if let oldBefore, localBridgesSnapshot && oldBefore < snapshotMin {
                        olderMessagesBefore = oldBefore
                    } else {
                        olderMessagesBefore = snapshotMin
                    }
                } else {
                    olderMessagesBefore = nil
                }
            }
            guard value.runs.allSatisfy({ !$0.runID.isEmpty }) else { throw StoreError.invalidResponse }
            // A long snapshot can page in thousands of completed runs; filter those the
            // hot journal would immediately prune before doing per-run task reconciliation.
            let runs = supportsCursorPagination ? Self.pruneSharedRuns(
                value.runs, messages: messages, tasks: tasks,
                backgroundWork: preservingReplay ? backgroundWork : value.backgroundWork,
                steeringTarget: steeringTarget, pendingCancellations: pendingCancellations
            ) : value.runs
            if preservingReplay {
                // Settle terminal and waiting_for_input runs alongside their final rows, while
                // letting SSE deliver live work and in-flight deltas for actively streaming runs.
                for run in runs where Self.isSettledForInboxCatchUp(run) {
                    try applyLiveRun(run)
                }
            } else {
                sharedRuns.removeAll { !$0.isTerminal }
                for run in runs { try applyLiveRun(run) }
                applyLiveWork(value.backgroundWork, states: value.messageStates, notice: value.providerNotice)
            }
            for run in runs where run.status == "waiting_for_input" {
                if messages.contains(where: { $0.runID == run.runID && $0.role == "assistant" }) {
                    sharedRunReplies.removeValue(forKey: run.runID)
                    if let index = tasks.firstIndex(where: { $0.run?.runID == run.runID }) {
                        tasks[index].reply?.clearPartial()
                    }
                }
            }
            if supportsCursorPagination {
                let prunedRuns = Self.pruneSharedRuns(
                    sharedRuns,
                    messages: messages,
                    tasks: tasks,
                    backgroundWork: backgroundWork,
                    steeringTarget: steeringTarget,
                    pendingCancellations: pendingCancellations
                )
                if prunedRuns.count < sharedRuns.count {
                    sharedRuns = prunedRuns
                }
            }
            // A new event namespace must not compare against old per-run sequence numbers.
            if eventCursor == nil && !preservingReplay {
                for index in tasks.indices where tasks[index].isPending { tasks[index].reply = nil }
                sharedRunReplies.removeAll()
            } else {
                pruneSharedRunReplies()
            }
            tasks = stripConfirmedAttachmentPayloads(tasks)
            let snapshotFeedback = value.messageFeedback ?? value.messages.messageFeedback
            let snapshotChoices = value.choiceStates ?? value.messages.choiceStates
            let snapshotPageIDs = Set(value.messages.data.map(\.id))
            applySnapshotFeedback(
                messageFeedback: snapshotFeedback,
                choiceStates: snapshotChoices,
                pageMessageIDs: snapshotPageIDs
            )
            // Keep persisted watermark when retained local messages extend past the snapshot window
            // so an incremental delta sync can replay remote clears/updates on those older messages.
            let hasRetainedOutsideSnapshot = messages.contains { !snapshotPageIDs.contains($0.id) }
            if let ts = value.feedbackServerTs {
                if let priorTs = oldFeedbackServerTs, priorTs >= 0, hasRetainedOutsideSnapshot, ts > priorTs {
                    needsRetainedFeedbackDelta = true
                } else {
                    feedbackServerTs = max(feedbackServerTs ?? 0, ts)
                }
            }
            if !preservingReplay { eventCursor = value.cursor }
            snapshotRunsBefore = value.runsBefore
            if persistImmediately {
                try persist(tasks: tasks, draft: draft)
            } else {
                // Prevent subsequent tiny outbox sidecars from stamping this snapshot's eventCursor
                // onto disk before JournalWriter finishes persisting the full snapshot to tasks.json.
                let snapshotGen = persistInBackground(tasksChanged: true)
                outboxCursorBlockedGeneration = max(outboxCursorBlockedGeneration, snapshotGen)
            }
        } catch {
            messages = oldMessages; sharedRuns = oldRuns; tasks = oldTasks; backgroundWork = oldWork
            sharedRunReplies = oldReplies; recoveredSupplements = oldRecovered
            eventCursor = oldCursor; messageCursor = oldMessageCursor; olderMessagesBefore = oldBefore
            snapshotRunsBefore = oldRunsBefore
            messageFeedback = oldMessageFeedback; choiceStates = oldChoiceStates; feedbackServerTs = oldFeedbackServerTs
            throw error
        }
        finishConfirmedPost()
        if !preservingReplay { initialMessagesSynced = true }
        clearPendingNotificationIfSatisfied()
        liveConnectionConfirmed()
        if needsRetainedFeedbackDelta {
            scheduleIncrementalFeedbackRefresh()
        }
        snapshotRunHistory?.cancel(); snapshotRunHistory = nil
        if subscription?.isConnected == true { loadSnapshotRunHistory() }
    }

    private func loadSnapshotRunHistory() {
        // Resume interrupted history independently of the durable SSE cursor.
        guard snapshotRunHistory == nil, let before = snapshotRunsBefore,
              let conversationID = conversation?.conversationID, let anchor = eventCursor else { return }
        snapshotRunHistory = Task(priority: .utility) { [weak self, client] in
            defer { if !Task.isCancelled { self?.snapshotRunHistory = nil } }
            var next: Int? = before
            while let cursor = next, !Task.isCancelled {
                guard let page = try? await client.conversationSnapshot(runsBefore: cursor),
                      !Task.isCancelled, page.conversationID == conversationID, page.cursor >= anchor,
                      page.runs.allSatisfy({ !$0.runID.isEmpty }),
                      let self, self.conversation?.conversationID == conversationID else { return }
                self.applySnapshotRunHistory(page)
                next = page.runsBefore
                self.snapshotRunsBefore = next
                self.scheduleCheckpointSave()
            }
        }
    }

    private func applySnapshotRunHistory(_ page: ConversationSnapshot) {
        let existing = Set(sharedRuns.map(\.runID))
        let relevant = Self.pruneSharedRuns(page.runs, messages: messages, tasks: tasks, backgroundWork: backgroundWork,
            steeringTarget: steeringTarget, pendingCancellations: pendingCancellations, recentTerminalLimit: 0)
        var changed = false
        for run in relevant where !existing.contains(run.runID) {
            _ = try? applyLiveRun(run)
            changed = true
        }
        for index in messages.indices where messages[index].deliveryState == nil || messages[index].deliveryState == "pending" {
            if let state = page.messageStates[messages[index].id], state != messages[index].deliveryState {
                messages[index].deliveryState = state
                changed = true
            }
        }
        if changed {
            finishConfirmedPost()
            clearPendingNotificationIfSatisfied()
        }
    }

    private func applyConversationEvent(_ value: ConversationEvent) throws {
        guard value.conversationID == conversation?.conversationID else { throw StoreError.invalidResponse }
        if value.kind == "ready" {
            subscriptionReadyEpoch &+= 1
            if let staleEpoch = staleSubscriptionEpoch, subscriptionReadyEpoch > staleEpoch {
                staleSubscriptionEpoch = nil
            }
            replayHead = value.headCursor
            initialMessagesSynced = (eventCursor ?? 0) >= (value.headCursor ?? 0)
            liveConnectionConfirmed()
            loadSnapshotRunHistory()
            return
        }
        if value.kind == "heartbeat" { liveConnectionConfirmed(); return }
        if value.kind == "resource.changed" {
            liveConnectionConfirmed()
            if let raw = value.resource, let resource = ConversationDomainResource(rawValue: raw) {
                if resource == .chatFeedback {
                    scheduleIncrementalFeedbackRefresh()
                } else if resource == .memories {
                    invalidateLearnedPreferencesCache()
                } else if resource == .scheduledTasks, canContactServer {
                    Task { @MainActor [weak self] in
                        _ = try? await self?.refreshScheduledTasks()
                    }
                }
                onResourceInvalidated?(resource)
            }
            return
        }
        guard let cursor = value.cursor, cursor > 0 else { throw StoreError.invalidResponse }
        if cursor <= (eventCursor ?? 0) { return }
        let oldMessages = messages, oldRuns = sharedRuns, oldTasks = tasks, oldWork = backgroundWork
        let oldReplies = sharedRunReplies
        let oldCursor = eventCursor, oldMessageCursor = messageCursor
        var shouldPersist = true
        var mutatedTaskID: UUID? = nil
        var mutatedMessageIDs: [String] = []
        var includeSharedRuns = false
        do {
            switch value.kind {
            case "message.created":
                guard let message = value.message else { throw StoreError.invalidResponse }
                try mergeConversationMessages([message], fromHistory: false)
                mutatedMessageIDs.append(message.id)
                if message.role == "assistant", let index = tasks.firstIndex(where: { $0.run?.runID == message.runID }), tasks[index].firstCommittedTextAt == nil {
                    tasks[index].firstCommittedTextAt = now()
                    mutatedTaskID = tasks[index].id
                }
                tasks = stripConfirmedAttachmentPayloads(tasks)
            case "run.updated":
                guard let run = value.run else { throw StoreError.invalidResponse }
                mutatedTaskID = try applyLiveRun(run)
                includeSharedRuns = true
                tasks = stripConfirmedAttachmentPayloads(tasks)
            case "work.updated":
                guard let work = value.backgroundWork, let states = value.messageStates else { throw StoreError.invalidResponse }
                applyLiveWork(work, states: states, notice: value.providerNotice)
                shouldPersist = false
            case "run.event":
                guard let event = value.runEvent, event.seq == cursor else { throw StoreError.invalidResponse }
                if let task = tasks.first(where: { $0.run?.runID == event.runID }) {
                    sharedRunReplies.removeValue(forKey: event.runID)
                    shouldPersist = Self.shouldPersistImmediately(event, existingFirstText: task.firstTextReceivedAt)
                    if shouldPersist {
                        mutatedTaskID = task.id
                        if event.event == "message.committed" {
                            if let input = event.input { mutatedMessageIDs.append(input.id) }
                            if let msg = event.message { mutatedMessageIDs.append(msg.id) }
                        }
                    }
                    try receive(event, for: task.id, persistImmediately: false)
                } else {
                    if sharedRuns.first(where: { $0.runID == event.runID })?.isTerminal != true {
                        var reply = sharedRunReplies[event.runID] ?? RemoteReply()
                        reply.apply(event)
                        if ["run.completed", "run.failed", "run.cancelled", "run.interrupted"].contains(event.event) {
                            sharedRunReplies.removeValue(forKey: event.runID)
                        } else if reply != sharedRunReplies[event.runID] {
                            sharedRunReplies[event.runID] = reply
                        }
                    }
                    shouldPersist = false
                }
            default: throw StoreError.invalidResponse
            }
            eventCursor = cursor
            if shouldPersist {
                let dirtyTaskIDs = mutatedTaskID.map { [$0] } ?? []
                let hasBinaryAttachments = draftAttachments.contains { $0.data != nil || $0.preview != nil }
                    || tasks.contains { task in
                        (dirtyTaskRevisions[task.id] != nil || dirtyTaskIDs.contains(task.id))
                            && (task.attachments?.contains { $0.data != nil || $0.preview != nil } == true)
                    }
                try persistOutbox(
                    tasks: tasks,
                    draft: draft,
                    dirtyTaskIDs: dirtyTaskIDs,
                    dirtyMessageIDs: mutatedMessageIDs,
                    includeCursors: true,
                    includeSharedRuns: includeSharedRuns,
                    asyncOffMain: hasBinaryAttachments
                )
            } else {
                // Non-persisted events (work.updated, streaming deltas) advance eventCursor in memory
                // without landing in OutboxSidecar; block outbox cursor advancement until the next
                // full tasks.json consolidation commits this state cleanly.
                outboxCursorBlockedGeneration = max(outboxCursorBlockedGeneration, persistGeneration &+ 1)
                scheduleCheckpointSave()
            }
            if value.kind == "run.updated" { finishConfirmedPost() }
            if value.kind == "run.updated", let run = value.run, run.isTerminal,
               oldRuns.first(where: { $0.runID == run.runID })?.isTerminal != true {
                onRunSettled?()
            }
            if value.kind == "message.created", let message = value.message, message.role == "assistant",
               initialMessagesSynced {
                onAssistantMessage?()
            }
        } catch {
            messages = oldMessages; sharedRuns = oldRuns; tasks = oldTasks; backgroundWork = oldWork
            sharedRunReplies = oldReplies
            eventCursor = oldCursor; messageCursor = oldMessageCursor
            throw error
        }
        if let replayHead, cursor >= replayHead { initialMessagesSynced = true }
        clearPendingNotificationIfSatisfied()
        liveConnectionConfirmed()
    }

    /// Loads one older history page from Mac (`GET /momo/v1/conversation/messages?before=...&limit=...`)
    /// on demand when the user scrolls near the top of the transcript.
    /// Does not persist older pages into `tasks.json`, keeping cold launch permanently O(hot-tail).
    @discardableResult
    public func loadOlderPage(limit: Int = RemoteTaskStore.historyPageSize) async -> Bool {
        await loadOlderPageInternal(limit: limit, forNotification: false) == .loaded
    }

    private func loadOlderPageInternal(limit: Int, forNotification: Bool) async -> OlderPageResult {
        if let activeTask = loadingOlderMessages {
            return await activeTask.value
        }
        guard let before = olderMessagesBefore else { return .reachedBeginning }
        guard canContactServer, connectionState != .unavailable, !serverIsThrottling else {
            olderMessagesError = serverIsThrottling ? "请求过于频繁，请稍后重试" : "当前离线，联网后可加载更早消息"
            return .failed
        }
        let generation = lifetime
        let loadID = UUID()
        isLoadingOlderMessages = true
        olderMessagesError = nil
        loadingOlderMessagesID = loadID
        loadingOlderMessagesForNotification = forNotification
        let task = Task<OlderPageResult, Never> { [weak self, client] in
            defer {
                if let self, self.lifetime == generation, self.loadingOlderMessagesID == loadID {
                    self.isLoadingOlderMessages = false
                    self.loadingOlderMessages = nil
                    self.loadingOlderMessagesID = nil
                    self.loadingOlderMessagesForNotification = false
                }
            }
            do {
                let clampedLimit = max(1, min(100, limit))
                let page = try await client.conversationMessages(before: before, limit: clampedLimit)
                guard let self, self.lifetime == generation else { return .failed }
                if self.olderMessagesBefore != before {
                    return self.olderMessagesBefore == nil ? .reachedBeginning : .failed
                }
                try Task.checkCancellation()
                guard page.data.allSatisfy({ $0.seq < before }),
                      !page.hasMore || (page.nextCursor < before && !page.data.isEmpty) else {
                    throw StoreError.invalidResponse
                }
                try self.mergeConversationMessages(page.data, fromHistory: true)
                self.mergeEmbeddedFeedback(from: page)
                self.olderMessagesBefore = page.hasMore ? page.nextCursor : nil
                self.olderMessagesError = nil
                return page.data.isEmpty ? .reachedBeginning : .loaded
            } catch {
                guard let self, self.lifetime == generation, !AgentTransportFailure.isCancelled(error) else { return .failed }
                if case AgentClientError.http(401, _, _, _) = error {
                    self.recordConnectionFailure(error, operation: "loadOlderPage")
                } else if !AgentTransportFailure.isTransient(error) {
                    self.recordConnectionFailure(error, operation: "loadOlderPage")
                }
                self.olderMessagesError = self.connectionErrorDescription(error)
                return .failed
            }
        }
        loadingOlderMessages = task
        return await task.value
    }

    private static func trimToHotTail(
        messages: [ConversationMessage],
        tasks: [RemoteTask],
        recoveredSupplements: inout Set<String>,
        existingOlderBefore: Int?,
        limit: Int
    ) -> (messages: [ConversationMessage], tasks: [RemoteTask], olderMessagesBefore: Int?) {
        guard limit > 0, messages.count > limit else {
            return (messages, tasks, existingOlderBefore)
        }
        var tailStart = messages.count - limit
        while tailStart > 0,
              messages[tailStart].role == "assistant",
              messages[tailStart - 1].role == "assistant",
              let runID = messages[tailStart].runID,
              runID == messages[tailStart - 1].runID {
            tailStart -= 1
        }
        // Only unfinished or delivery-failed tasks (including `not_applied` and `run == nil`
        // `needsReview` items) may pull the hot tail backwards. A terminal non-`not_applied`
        // task must never pin hundreds of historical messages on disk.
        let retainedTaskOps = Set(tasks.lazy.filter { !$0.isFinished || $0.deliveryFailed }.map(\.id))
        let retainedTaskRuns = Set(tasks.lazy.filter { !$0.isFinished || $0.deliveryFailed }.compactMap { $0.run?.runID })
        if !retainedTaskOps.isEmpty || !retainedTaskRuns.isEmpty,
           let earliestRetained = messages[..<tailStart].firstIndex(where: { row in
               (row.operationID.map { retainedTaskOps.contains($0) } ?? false)
                   || (row.runID.map { retainedTaskRuns.contains($0) } ?? false)
           }) {
            tailStart = earliestRetained
            while tailStart > 0,
                  messages[tailStart].role == "assistant",
                  messages[tailStart - 1].role == "assistant",
                  let runID = messages[tailStart].runID,
                  runID == messages[tailStart - 1].runID {
                tailStart -= 1
            }
        }
        guard tailStart > 0 else {
            return (messages, tasks, existingOlderBefore)
        }
        let dropped = messages[..<tailStart]
        let kept = Array(messages[tailStart...])
        let droppedOps = Set(dropped.compactMap(\.operationID))
        let droppedRuns = Set(dropped.compactMap(\.runID))
        let keptOps = Set(kept.compactMap(\.operationID))
        let keptRuns = Set(kept.compactMap(\.runID))
        let steeringRecoveredOps = Set(tasks.lazy.filter { $0.steeringRecovered == true }.map(\.id))
        if !steeringRecoveredOps.isEmpty {
            for row in dropped where row.operationID.map({ steeringRecoveredOps.contains($0) }) == true {
                recoveredSupplements.insert(row.id)
            }
        }
        let compactedTasks = tasks.filter { task in
            guard task.isFinished && !task.deliveryFailed else { return true }
            let confirmedInDropped = droppedOps.contains(task.id)
                || (task.run.map { droppedRuns.contains($0.runID) } ?? false)
            let stillInKept = keptOps.contains(task.id)
                || (task.run.map { keptRuns.contains($0.runID) } ?? false)
            return !(confirmedInDropped && !stillInKept)
        }
        let nextBefore = kept.first?.seq ?? existingOlderBefore
        return (kept, compactedTasks, nextBefore)
    }

    private static func pruneSharedRuns(
        _ runs: [AgentRun],
        messages: [ConversationMessage],
        tasks: [RemoteTask],
        backgroundWork: [ConversationWork],
        steeringTarget: AgentRun?,
        pendingCancellations: [String: Cancellation],
        recentTerminalLimit: Int = 16
    ) -> [AgentRun] {
        guard !runs.isEmpty else { return runs }
        var referenced = Set<String>()
        referenced.reserveCapacity(messages.count + tasks.count + backgroundWork.count + 4)
        for row in messages {
            if let runID = row.runID { referenced.insert(runID) }
        }
        for task in tasks {
            if let runID = task.run?.runID { referenced.insert(runID) }
            if let targetRunID = task.targetRunID { referenced.insert(targetRunID) }
        }
        for work in backgroundWork {
            if let originRunID = work.originRunID { referenced.insert(originRunID) }
        }
        if let steeringRunID = steeringTarget?.runID {
            referenced.insert(steeringRunID)
        }
        for (key, cancellation) in pendingCancellations {
            referenced.insert(key)
            if let targetRunID = cancellation.targetRunID {
                referenced.insert(targetRunID)
            }
        }
        var keptTerminalSuffix = Set<String>()
        if recentTerminalLimit > 0 {
            for run in runs.reversed() where run.isTerminal {
                if keptTerminalSuffix.count >= recentTerminalLimit { break }
                keptTerminalSuffix.insert(run.runID)
            }
        }
        return runs.filter { run in
            !run.isTerminal || referenced.contains(run.runID) || keptTerminalSuffix.contains(run.runID)
        }
    }

    private func update(_ id: UUID, persistImmediately: Bool = true, dirtyMessageIDs: [String] = [], change: (inout RemoteTask) -> Void) throws {
        var updated = tasks
        guard let index = updated.firstIndex(where: { $0.id == id }) else { throw StoreError.invalidJournal }
        change(&updated[index])
        var timestamps = updated[index].replyReceivedAt ?? []
        while timestamps.count < (updated[index].reply?.messages.count ?? 0) { timestamps.append(now()) }
        updated[index].replyReceivedAt = timestamps
        if updated[index].run?.isTerminal == true, updated[index].finishedAt == nil { updated[index].finishedAt = now() }
        updated = stripConfirmedAttachmentPayloads(updated)
        if persistImmediately {
            try persistOutbox(tasks: updated, draft: draft, dirtyTaskIDs: [id], dirtyMessageIDs: dirtyMessageIDs)
        }
        tasks = updated
    }

    private func makeSnapshotDocument(tasks: [RemoteTask], draft: String, draftAttachments: [AgentAttachment]? = nil, tasksChanged: Bool = true) -> (Document, [RemoteTask], UInt64, UInt64, UInt64) {
        let currentAttachments = draftAttachments ?? self.draftAttachments
        let sanitizedTasks = tasksChanged ? stripConfirmedAttachmentPayloads(tasks) : tasks
        if draft != self.draft {
            draftRevision &+= 1
        }
        let docDraftRev = draftRevision
        let docOutboxRev = outboxRevision
        persistGeneration &+= 1
        let gen = persistGeneration
        let persistedMessages: [ConversationMessage]
        let persistedTasks: [RemoteTask]
        let persistedOlderBefore: Int?
        var persistedRecoveredSupplements = recoveredSupplements
        if supportsCursorPagination && messages.count > Self.persistedHotTailLimit {
            let trimmed = Self.trimToHotTail(
                messages: messages,
                tasks: sanitizedTasks,
                recoveredSupplements: &persistedRecoveredSupplements,
                existingOlderBefore: olderMessagesBefore,
                limit: Self.persistedHotTailLimit
            )
            persistedMessages = trimmed.messages
            persistedTasks = trimmed.tasks
            persistedOlderBefore = trimmed.olderMessagesBefore
        } else {
            persistedMessages = messages
            persistedTasks = sanitizedTasks
            persistedOlderBefore = olderMessagesBefore
        }
        let effectiveSteering = (draft.isEmpty && currentAttachments.isEmpty) ? nil : steeringTarget
        let persistedSharedRuns = supportsCursorPagination
            ? Self.pruneSharedRuns(
                sharedRuns,
                messages: persistedMessages,
                tasks: persistedTasks,
                backgroundWork: backgroundWork,
                steeringTarget: effectiveSteering,
                pendingCancellations: pendingCancellations
            )
            : sharedRuns
        let persistedMessageIDs = Set(persistedMessages.map(\.id))
        let persistedFeedback = messageFeedback.filter { persistedMessageIDs.contains($0.key) }
        let persistedChoices = choiceStates.filter { persistedMessageIDs.contains($0.value.messageID) }
        let doc = Document(
            connection: connection,
            sessionID: sessionID,
            draft: draft,
            draftRevision: docDraftRev,
            outboxRevision: docOutboxRev,
            draftAttachments: currentAttachments.isEmpty ? nil : currentAttachments,
            tasks: persistedTasks,
            conversation: conversation,
            messages: persistedMessages,
            lastSeenMessageSequence: lastSeenMessageSequence,
            messageCursor: messageCursor,
            eventCursor: eventCursor,
            olderMessagesBefore: persistedOlderBefore,
            snapshotRunsBefore: snapshotRunsBefore,
            sharedRuns: persistedSharedRuns,
            backgroundWork: backgroundWork,
            workOverview: workOverview,
            steeringTarget: effectiveSteering,
            pendingCancellations: pendingCancellations,
            pendingReports: pendingReports,
            recoveredSupplements: persistedRecoveredSupplements,
            messageFeedback: persistedFeedback.isEmpty ? nil : persistedFeedback,
            choiceStates: persistedChoices.isEmpty ? nil : persistedChoices,
            feedbackServerTs: feedbackServerTs
        )
        return (doc, sanitizedTasks, gen, docDraftRev, docOutboxRev)
    }

    private func persistOutbox(
        tasks: [RemoteTask],
        draft: String,
        draftAttachments: [AgentAttachment]? = nil,
        steeringTarget: AgentRun?? = nil,
        dirtyTaskIDs: [UUID] = [],
        dirtyMessageIDs: [String] = [],
        includeCursors: Bool = false,
        includeSharedRuns: Bool = false,
        asyncOffMain: Bool = false
    ) throws {
        let currentAttachments = draftAttachments ?? self.draftAttachments
        let nextSteering: AgentRun? = {
            if draft.isEmpty && currentAttachments.isEmpty { return nil }
            if let explicit = steeringTarget { return explicit }
            return self.steeringTarget
        }()
        let previousOutboxRev = outboxRevision
        let previousDraftRev = draftRevision
        let previousDirtyTasks = dirtyTaskRevisions
        let previousDirtyMessages = dirtyMessageRevisions
        let previousDirtySharedRunsRev = dirtySharedRunsOutboxRev

        outboxRevision &+= 1
        if draft != self.draft {
            draftRevision &+= 1
        }
        let nextOutboxRev = outboxRevision
        let nextDraftRev = draftRevision
        for id in dirtyTaskIDs {
            dirtyTaskRevisions[id] = nextOutboxRev
        }
        for id in dirtyMessageIDs {
            dirtyMessageRevisions[id] = nextOutboxRev
        }
        if includeSharedRuns {
            dirtySharedRunsOutboxRev = nextOutboxRev
        }
        let dirtyTasks = tasks.filter { dirtyTaskRevisions[$0.id] != nil }
        let dirtyMessages = messages.filter { dirtyMessageRevisions[$0.id] != nil }
        // Never advance persisted cursors in OutboxSidecar while an unconsolidated foreground
        // snapshot or non-immediate SSE event sits ahead of tasks.json, guaranteeing zero history gaps on crash.
        let cursorSafeToAdvance = lastCommittedJournalGeneration >= outboxCursorBlockedGeneration
        let sidecar = OutboxSidecar(
            revision: nextOutboxRev,
            draft: draft,
            draftRevision: nextDraftRev,
            draftAttachments: currentAttachments,
            steeringTarget: nextSteering,
            tasks: dirtyTasks,
            deltaMessages: dirtyMessages,
            hasEventCursor: cursorSafeToAdvance && (includeCursors || !dirtyMessages.isEmpty),
            eventCursor: cursorSafeToAdvance ? eventCursor : nil,
            hasMessageCursor: cursorSafeToAdvance && (includeCursors || !dirtyMessages.isEmpty),
            messageCursor: cursorSafeToAdvance ? messageCursor : nil,
            sharedRuns: dirtySharedRunsOutboxRev > 0 ? sharedRuns : nil
        )
        if asyncOffMain {
            outboxWriter.stage(sidecar)
            draftWriter.clearIfNotNewer(than: nextDraftRev)
            draftSaveWorkItem?.cancel(); draftSaveWorkItem = nil; draftDirty = false
            outboxWriter.scheduleBackgroundDrain { [weak self] error in
                Task { @MainActor [weak self] in
                    if let error {
                        self?.failures[.storage] = error.localizedDescription
                    } else if self?.failures[.storage] != nil {
                        self?.failures[.storage] = nil
                    }
                }
            }
            scheduleCheckpointSave()
            return
        }
        do {
            try outboxWriter.writeSync(sidecar)
            draftWriter.clearIfNotNewer(than: nextDraftRev)
            draftSaveWorkItem?.cancel(); draftSaveWorkItem = nil; draftDirty = false
            failures[.storage] = nil
            scheduleCheckpointSave()
        } catch {
            outboxRevision = previousOutboxRev
            draftRevision = previousDraftRev
            dirtyTaskRevisions = previousDirtyTasks
            dirtyMessageRevisions = previousDirtyMessages
            dirtySharedRunsOutboxRev = previousDirtySharedRunsRev
            failures[.storage] = error.localizedDescription
            throw error
        }
    }

    @discardableResult
    private func persistInBackground(tasksChanged: Bool = true) -> UInt64 {
        let (doc, sanitizedTasks, gen, _, _) = makeSnapshotDocument(tasks: tasks, draft: draft, tasksChanged: tasksChanged)
        if tasksChanged && sanitizedTasks != self.tasks {
            self.tasks = sanitizedTasks
        }
        journalWriter.stage(doc, generation: gen)
        draftSaveWorkItem?.cancel(); draftSaveWorkItem = nil; draftDirty = false
        checkpointSaveTask?.cancel(); checkpointSaveTask = nil; journalDirty = false
        let draftWriter = self.draftWriter
        let outboxWriter = self.outboxWriter
        journalWriter.scheduleBackgroundDrain { [weak self] committedGen, committedDraftRev, committedOutboxRev, error in
            if error == nil {
                draftWriter.clearIfNotNewer(than: committedDraftRev)
                outboxWriter.clearIfNotNewer(than: committedOutboxRev)
            }
            Task { @MainActor [weak self] in
                if let error {
                    self?.failures[.storage] = error.localizedDescription
                } else {
                    if let self {
                        if committedGen > self.lastCommittedJournalGeneration {
                            self.lastCommittedJournalGeneration = committedGen
                        }
                        self.dirtyTaskRevisions = self.dirtyTaskRevisions.filter { $0.value > committedOutboxRev }
                        self.dirtyMessageRevisions = self.dirtyMessageRevisions.filter { $0.value > committedOutboxRev }
                        if self.dirtySharedRunsOutboxRev <= committedOutboxRev {
                            self.dirtySharedRunsOutboxRev = 0
                        }
                        if self.failures[.storage] != nil {
                            self.failures[.storage] = nil
                        }
                    }
                }
            }
        }
        return gen
    }

    private func persist(tasks: [RemoteTask], draft: String, draftAttachments: [AgentAttachment]? = nil) throws {
        do {
            let (doc, sanitizedTasks, gen, docDraftRev, docOutboxRev) = makeSnapshotDocument(tasks: tasks, draft: draft, draftAttachments: draftAttachments)
            let data = try JSONEncoder().encode(doc)
            try journalWriter.writeData(data, generation: gen)
            if gen > lastCommittedJournalGeneration {
                lastCommittedJournalGeneration = gen
            }
            draftWriter.clearIfNotNewer(than: docDraftRev)
            outboxWriter.clearSyncIfNotNewer(than: docOutboxRev)
            dirtyTaskRevisions = dirtyTaskRevisions.filter { $0.value > docOutboxRev }
            dirtyMessageRevisions = dirtyMessageRevisions.filter { $0.value > docOutboxRev }
            if dirtySharedRunsOutboxRev <= docOutboxRev {
                dirtySharedRunsOutboxRev = 0
            }
            if sanitizedTasks != self.tasks, tasks == self.tasks {
                self.tasks = sanitizedTasks
            }
            draftSaveWorkItem?.cancel(); draftSaveWorkItem = nil; draftDirty = false
            checkpointSaveTask?.cancel(); checkpointSaveTask = nil; journalDirty = false
            failures[.storage] = nil
        } catch { failures[.storage] = error.localizedDescription; throw error }
    }

    private func request<T>(source: StaticString = #function, bestEffort: Bool = false, _ operation: () async throws -> T) async throws -> T {
        guard canContactServer else { throw CancellationError() }
        let generation = lifetime
        let confirmation = connectionConfirmation
        do {
            let value = try await operation()
            guard generation == lifetime else { throw CancellationError() }
            try Task.checkCancellation()
            connectionConfirmation &+= 1
            return value
        } catch {
            guard generation == lifetime else { throw CancellationError() }
            if bestEffort {
                // Passive reads must not put the outbox or live stream into link backoff.
                // Still enforce an explicit server throttle, pairing revocation or incompatible protocol.
                if case AgentClientError.http(let status, _, _, let retryAfter) = error,
                   [401, 403, 405, 426, 429, 501].contains(status) || (retryAfter ?? 0) > 0 {
                    recordConnectionFailure(error, operation: source)
                }
                throw error
            }
            // When the live SSE stream is actively connected in this foreground session,
            // a single slow RPC timeout (e.g. large attachment POST or read receipt) must
            // retry per-operation without flipping global chat connectionState to "disconnected".
            let liveStreamHealthy = subscription?.isConnected == true && confirmedInCurrentForeground
            let isSingleRequestTimeout: Bool = {
                if (error as? URLError)?.code == .timedOut { return true }
                if case AgentClientError.http(408, _, _, _) = error { return true }
                return false
            }()
            if !(liveStreamHealthy && isSingleRequestTimeout),
               (!AgentTransportFailure.isSocketOrLinkFailure(error) || confirmation == connectionConfirmation) {
                recordConnectionFailure(error, operation: source)
            }
            throw error
        }
    }

    private func recordControlFailure(_ error: Error) {
        guard !AgentTransportFailure.isCancelled(error) else { return }
        if AgentTransportFailure.isTransient(error) {
            recordConnectionFailure(error)
            return
        }
        guard connectionState == .ready else { return }
        failures[.control] = error.localizedDescription
    }

    private static func isRepairableSocketFailure(_ error: Error) -> Bool {
        if let transportError = error as? URLError {
            return [URLError.badURL, .timedOut, .cannotConnectToHost, .networkConnectionLost, .notConnectedToInternet].contains(transportError.code)
        }
        if case AgentClientError.http(408, _, _, _) = error {
            return true
        }
        return AgentTransportFailure.isSocketOrLinkFailure(error)
    }

    private static func isTransientConnectionFailure(_ error: Error) -> Bool {
        AgentTransportFailure.isTransient(error)
    }

    private func markUnavailable(_ error: Error, operation: StaticString) {
        if connectionState != .unavailable {
            onConnectionDiagnostic?(operation, .unavailable, error, nil)
        }
        connectionState = .unavailable
    }

    public func recordConnectionFailure(_ error: Error, operation: StaticString = #function) {
        if AgentTransportFailure.isCancelled(error) { return }
        if AgentTransportFailure.isConfigurationFailure(error) {
            markUnavailable(error, operation: operation)
            return
        }
        var delay: TimeInterval?; var transient = AgentTransportFailure.isSocketOrLinkFailure(error); var serverLimited = false
        if case AgentClientError.invalidResponse = error { transient = true }
        if case AgentClientError.http(let status, _, _, let retryAfter) = error {
            if status == 401 {
                lifetime = UUID()
                connectionState = .authenticationRequired; nextConnectionAttempt = nil
                onConnectionDiagnostic?(operation, .authenticationRequired, error, nil)
                onAuthenticationRequired?()
                return
            }
            delay = retryAfter
            serverLimited = status == 429 || (retryAfter ?? 0) > 0
            transient = serverLimited || status == 408 || (500...599).contains(status) && status != 501
            if [403, 405, 426, 501].contains(status) { markUnavailable(error, operation: operation); return }
        }
        if transient {
            // Concurrent failures from the stream and polling share one retry window.
            // Only a server throttle can extend a retry that is already scheduled.
            if !serverLimited, let deadline = nextConnectionAttempt, now() < deadline { return }
            connectionFailures += 1; connectionState = .retrying
            let backoff = min(30, pow(2, Double(min(connectionFailures, 5)))) * Double.random(in: 0.5...1)
            nextConnectionAttempt = now().addingTimeInterval(max(delay ?? 0, backoff))
            if serverLimited, let deadline = nextConnectionAttempt {
                serverRetryNotBefore = max(serverRetryNotBefore ?? deadline, deadline)
            }
            onConnectionDiagnostic?(operation, .retrying, error, nextConnectionAttempt)
        }
    }

    private func connectionErrorDescription(_ error: Error) -> String {
        if AgentTransportFailure.isTransient(error) { return "暂时无法连接 Mac，正在重试。" }
        return error.localizedDescription
    }

    public enum StoreError: Error, LocalizedError {
        case invalidJournal, invalidSubmission, unsupportedServer, unsupportedRecordingReferences, unsupportedBinaryAttachmentUpload, recordingReferenceChanged, draftOccupied, invalidResponse, expiredReceipt, unknownOutcome
        public var errorDescription: String? {
            switch self {
            case .invalidJournal: "任务记录无法读取或属于另一台 Mac，原文件已保留。"
            case .invalidSubmission: "请输入不超过 16 KB 的文字。"
            case .unsupportedServer: "Mac 尚不支持持久任务投递，请检查运行版本。"
            case .unsupportedRecordingReferences: "Mac 端尚不支持录音引用，请更新 Mac 上的 MoMo Agent 后重试。"
            case .unsupportedBinaryAttachmentUpload: "Mac 端尚不支持高清原图独立上传，请更新 Mac 上的 MoMo Agent 后重试。"
            case .recordingReferenceChanged: "引用的录音已变化或被删除"
            case .draftOccupied: "请先处理当前聊天草稿，再重新选择录音。"
            case .invalidResponse: "Mac 返回的任务身份不一致，需要核对原任务。"
            case .expiredReceipt: "接收回执已超过安全重试时间，请在 Mac 核对原任务；不会自动重新执行。"
            case .unknownOutcome: "Mac 尚不能确认任务结果；请核对原任务，不会自动重新执行。"
            }
        }
    }
}

public enum ChatMode: String, Codable, Sendable {
    case standard, creator
}
