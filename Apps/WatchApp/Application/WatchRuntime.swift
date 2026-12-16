import Foundation
import Darwin
import Observation
import os
import WatchKit
import MoMoContracts
import MoMoLink
import MoMoRecording

enum WatchRuntimeError: Error { case busy, noActiveSession, unexpectedControlMessage }
typealias WatchBackgroundDrainResult = LinkBackgroundDrainResult

enum WatchArchiveState: Equatable {
    case idle, ledger, encodedAudio, capture, ready, failed
    var isRecovering: Bool { self == .ledger || self == .encodedAudio || self == .capture }
    var description: String {
        switch self {
        case .idle: String(localized: "准备读取录音资料")
        case .ledger: String(localized: "检查已保存的片段")
        case .encodedAudio: String(localized: "恢复上次未保存的录音")
        case .capture: String(localized: "恢复录音记录")
        case .ready: String(localized: "录音资料已就绪")
        case .failed: String(localized: "录音资料恢复失败")
        }
    }
}

enum WatchSynchronizationState {
    case waitingForConnection, receiverConfirmation, waitingForBatch, transferring, awaitingConfirmation, retrying, retained, caughtUp
    var description: String {
        switch self {
        case .waitingForConnection: String(localized: "同步等待连接 iPhone")
        case .receiverConfirmation: String(localized: "等待确认手机资料库")
        case .waitingForBatch: String(localized: "录音已保存，等待分批同步")
        case .transferring: String(localized: "系统正在传送")
        case .awaitingConfirmation: String(localized: "等待手机接收确认")
        case .retrying: String(localized: "稍后自动重试")
        case .retained: String(localized: "暂时无法同步")
        case .caughtUp: String(localized: "没有待确认片段")
        }
    }
}

@MainActor @Observable
final class WatchRuntime {
    let captureMeter = CaptureMeter()
    private(set) var captureState = CaptureState() {
        didSet {
            if captureActivity != captureState.activity { captureActivity = captureState.activity }
            if captureIntent != captureState.intent { captureIntent = captureState.intent }
        }
    }
    // Phase-only projections keep frame counters from invalidating the entire recording screen.
    private(set) var captureActivity = CaptureActivity.idle
    private(set) var captureIntent = CaptureIntent.stopped
    private(set) var sessionID: UUID?
    private(set) var epochID: UUID?
    private(set) var pendingChunkCount = 0 {
        didSet {
            if pendingChunkCount == 0 {
                pendingAudioSubmissionTimes.removeAll()
                invalidAudioBlockSources.removeAll()
                hasAdmittedAudio = false
                hasActionableAudio = false
                audioBatchRetryDelay = nil
            }
        }
    }
    private(set) var pendingDuration: TimeInterval = 0
    private(set) var queuedFileCount = 0
    private(set) var synchronizationState = WatchSynchronizationState.waitingForConnection
    private(set) var phoneStatus: StatusSnapshot?
    private(set) var failure: String?
    private(set) var syncFailure: String?
    private(set) var archiveFailure: String?
    private(set) var archiveState = WatchArchiveState.idle
    private(set) var captureReady = false
    private(set) var requiresStartTap = true
    var ready: Bool { archiveState == .ready }
    var isRecoveringArchive: Bool { archiveState.isRecovering }
    var isFinalizingCapture: Bool { finalizing || startupFailureCleanup }
    private(set) var pendingReceiver: ReceiverIdentity?
    private(set) var inputLevel: Float = 0
    private(set) var diagnostic: CaptureDiagnostic?
    private(set) var continuityStatus: WatchContinuityStatus = .inactive
    var continuityActive: Bool { continuityStatus == .active }
    private(set) var continuityEnabled = true
    var elapsedSeconds: Double { completedSeconds + (epochID == nil ? 0 : Double(observedFrames) / 16_000) }
    private var observedFrames: Int64 {
        max(captureState.capturedFrames, progressDelivery?.latest?.frames ?? 0)
    }
    private var observedSampleUptime: TimeInterval? {
        if let progress = progressDelivery?.latest, progress.frames > 0 { return progress.uptime }
        return captureState.lastSampleUptime
    }
    @ObservationIgnored private let store: RecordingStore
    @ObservationIgnored private let encoderDirectory: URL
    @ObservationIgnored private let sourceDeviceID: UUID
    @ObservationIgnored private let sourceBuild: String
    @ObservationIgnored private let controls: ControlInbox
    @ObservationIgnored private let transport: WatchConnectivityTransport
    @ObservationIgnored private let capacityReader: CaptureCapacityReader
    @ObservationIgnored private let archiveRecovery: @Sendable (RecordingStore) async throws -> RecordingRecoveryReport
    @ObservationIgnored private var inputSampleRate: Double?
    @ObservationIgnored private var engine = AudioCaptureEngine()
    @ObservationIgnored private let audioSession: WatchAudioSession
    @ObservationIgnored private let continuitySession: any WatchContinuityManaging
    @ObservationIgnored private let usesInjectedContinuitySession: Bool
    @ObservationIgnored private let interruptionHoldTimeout: Duration
    @ObservationIgnored private let isBatteryLowForContinuity: @MainActor () -> Bool
    @ObservationIgnored nonisolated(unsafe) private var interruptionHoldTask: Task<Void, Never>?
    @ObservationIgnored private var interruptionHoldTaskID: UUID?
    @ObservationIgnored private var interruptionHoldDeadline: ContinuousClock.Instant?
    @ObservationIgnored private var interruptionHoldExpired = false
    @ObservationIgnored private var startup: Task<Void, any Error>?
    @ObservationIgnored private var startupGeneration: UInt64?
    @ObservationIgnored private let diagnosticRunID = UUID()
    @ObservationIgnored private var diagnosticSequence: UInt64 = 0
    @ObservationIgnored private var progressDelivery: CaptureProgressDelivery?
    @ObservationIgnored private var levelDelivery: CaptureLevelDelivery?
    @ObservationIgnored private var levelConsumer: Task<Void, Never>?
    @ObservationIgnored private var presentationActive = false
    @ObservationIgnored private var presentationBeganAt: TimeInterval?
    @ObservationIgnored private var presentationSeconds: TimeInterval = 0
    @ObservationIgnored private let energyLog: CaptureEnergyLog
    @ObservationIgnored private var lastEnergySampleAt: TimeInterval = -.infinity
    @ObservationIgnored private var energyCounters = CaptureEnergyCounters()
    @ObservationIgnored private var progressConsumer: Task<Void, Never>?
    private var encoderProgressObservedAt: TimeInterval? { progressDelivery?.lastReceivedAt }
    @ObservationIgnored private var audioInterruptionActive = false
    @ObservationIgnored private let captureRecovery = CaptureRecoveryScheduler()
    @ObservationIgnored private var resumingGeneration: UInt64?
    @ObservationIgnored private var worker: Task<Int64, any Error>?
    @ObservationIgnored private var watchdog: Task<Void, Never>?
    private var finalizing = false
    private var startupFailureCleanup = false
    @ObservationIgnored private var reconciling = false
    @ObservationIgnored private var reconcileAgain = false
    @ObservationIgnored private var connectivityGrant = false
    @ObservationIgnored private var grantID: UUID?
    @ObservationIgnored private var lastActiveDrainID: UUID?
    @ObservationIgnored private var grantControlsRemaining = 0
    @ObservationIgnored private var grantSubmitted = false
    @ObservationIgnored private var grantCleaned = false
    @ObservationIgnored private var grantLeaseChecked = false
    @ObservationIgnored private var grantReconciliationAttempted = false
    @ObservationIgnored private var grantLocalWorkChecked = false
    @ObservationIgnored private var grantStatusPublished = false
    @ObservationIgnored private var grantStatusAttempted = false
    @ObservationIgnored private var statusBindingGeneration: UInt64 = 0
    @ObservationIgnored private var fileCursorLoaded = false
    @ObservationIgnored private var pendingLocalSyncWork = false
    @ObservationIgnored private var linkActivated = false
    @ObservationIgnored private var synchronizationTask: Task<Void, Never>?
    @ObservationIgnored private let logger = Logger(subsystem: "com.momoagent.ios.watchkitapp", category: "ArchiveRecovery")
    @ObservationIgnored private var completedSeconds: Double = 0
    @ObservationIgnored private var deferredInterruptionResume: UInt64?
    @ObservationIgnored private var resetEngineAfterFinalization = false
    @ObservationIgnored private var controlCursors: [RecordingControlKind: Int64] = [:]
    @ObservationIgnored private var controlReceivers: [UUID: (deviceID: UUID, libraryInstanceID: UUID)] = [:]
    @ObservationIgnored private var fileCursor: Int64 = 0
    @ObservationIgnored private var audioBlockCursor: Int64 = 0
    @ObservationIgnored private var needsPostActivationWrap = false
    @ObservationIgnored private var interruptedEpochsRecovered = false
    @ObservationIgnored private var flushAudioBatch = false
    @ObservationIgnored private var waitingForAudioBatch = false
    @ObservationIgnored private var audioBatchRetryDelay: TimeInterval?
    @ObservationIgnored private var hasAdmittedAudio = false
    private(set) var hasActionableAudio = false
    @ObservationIgnored private var lastManualBacklogRetryAt: TimeInterval = -.infinity
    @ObservationIgnored private var invalidAudioBlockSources: Set<UUID> = []
    @ObservationIgnored private let localSyncClient = LocalSyncClient()
    @ObservationIgnored private var localBulkSyncTask: Task<Void, Never>?
    @ObservationIgnored private var localSyncInFlightChunkIDs: Set<UUID> = []
    @ObservationIgnored private var localSyncRetryAt: TimeInterval = 0
    @ObservationIgnored private var localSyncBackoff = LinkRetryBackoff()
    @ObservationIgnored private var lastObservedLocalSyncEndpoint: LocalSyncEndpoint?
    private static let reconciliationGraceInterval: TimeInterval = 90
    private static let storageCompactionInterval: TimeInterval = 3_600
    @ObservationIgnored private var reconciliationRequested = true
    @ObservationIgnored private var lastReconciliationRoundAt: TimeInterval = -.infinity
    @ObservationIgnored private var lastAdmittedAudioBatchPosition: Int64?
    @ObservationIgnored private var pendingAudioSubmissionTimes: [UUID: TimeInterval] = [:]
    @ObservationIgnored private var firstPendingReceiptAppliedAt: TimeInterval?
    @ObservationIgnored private var waitingForReceiptBatch = false
    @ObservationIgnored private var receiptBatchRetryDelay: TimeInterval?
    @ObservationIgnored private var hasUndeliveredLocalReceipts = false
    @ObservationIgnored private var lastStorageCompactionAt: TimeInterval = -.infinity
    @ObservationIgnored private var inboxSyncFailure: String?
    @ObservationIgnored private var transportSyncFailure: String?
    @ObservationIgnored private var pendingReceiverControl: ControlMessage?
    @ObservationIgnored private var sealedSeconds: TimeInterval = 0
    @ObservationIgnored private var pendingBytes: Int64 = 0
    @ObservationIgnored private var statusBudget = StatusPublicationBudget()
    @ObservationIgnored private var statusDirty = false
    @ObservationIgnored private var publishingStatus = false
    @ObservationIgnored private var statusPublicationRequested = false
    @ObservationIgnored private var statusPublicationTask: Task<Void, Never>?
    @ObservationIgnored private var queuedStatusForce = false
    @ObservationIgnored private var lastPublishedStatusSnapshot: StatusSnapshot?
    @ObservationIgnored private var lastPassiveRecordingStatusAt: TimeInterval = -.infinity
    @ObservationIgnored private var currentArchiveIssueSignature: Set<String> = []
    @ObservationIgnored var statusPublisher: (StatusSnapshot) async throws -> Void
    @ObservationIgnored private var phoneStatuses = ReceiverStatusCache()
    @ObservationIgnored var onBackgroundRetryNeeded: () -> Void = {}
    @ObservationIgnored private let recoverySleep: @Sendable (Duration) async throws -> Void
    @ObservationIgnored private var recoveryTask: Task<Void, Never>?
    @ObservationIgnored private var recoveryTaskID: UUID?
    @ObservationIgnored private var recoveryBackoff = LinkRetryBackoff()
    @ObservationIgnored private var replayReconciliationRequest = false
    @ObservationIgnored var widgetPublisher: (@Sendable (WatchWidgetSnapshot) async -> Void)?
    @ObservationIgnored private var lastWidgetSnapshot: WatchWidgetSnapshot?
    @ObservationIgnored private var lastWidgetPublication: TimeInterval = -.infinity
    @ObservationIgnored private var widgetRevision: UInt64 = 0
    @ObservationIgnored private var widgetHasQueueObservation = false
    @ObservationIgnored nonisolated(unsafe) private var powerObservationTasks: [Task<Void, Never>] = []
    @ObservationIgnored private let foregroundMaintenance: (@Sendable () -> Bool)?
    @ObservationIgnored private var fileProtectionRepaired = false
    @ObservationIgnored nonisolated(unsafe) private var foregroundMaintenanceTask: Task<Void, Never>?
    @ObservationIgnored private var foregroundMaintenanceTaskID: UUID?
    #if DEBUG && targetEnvironment(simulator)
    @ObservationIgnored private var simulatorTestCapture = false

    func configureSimulatorTestCapture() {
        precondition(!ready && !isRecoveringArchive && sessionID == nil)
        simulatorTestCapture = true
        setPresentationActive(true)
    }
    #endif

    private var shouldUseContinuitySession: Bool {
        guard continuityEnabled else { return false }
        #if DEBUG && targetEnvironment(simulator)
        return usesInjectedContinuitySession || !simulatorTestCapture
        #else
        return true
        #endif
    }

    private var shouldActivateContinuitySession: Bool {
        shouldUseContinuitySession && !isBatteryLowForContinuity()
    }

    private var isInterruptedHoldEligible: Bool {
        !requiresStartTap && captureState.intent == .recording
            && captureState.activity == .interrupted && !interruptionHoldExpired
    }

    private var shouldEnforceLowBatteryContinuityCutoff: Bool {
        !presentationActive && (shouldUseContinuitySession || continuityActive) && isBatteryLowForContinuity()
    }

    init(store: RecordingStore, encoderDirectory: URL, sourceDeviceID: UUID, sourceBuild: String,
         controls: ControlInbox, transport: WatchConnectivityTransport, capacityReader: CaptureCapacityReader = .live,
         audioSession: WatchAudioSession = WatchAudioSession(),
         continuitySession: (any WatchContinuityManaging)? = nil,
         interruptionHoldTimeout: Duration = .seconds(3_600),
         isBatteryLowForContinuity: (@MainActor () -> Bool)? = nil,
         archiveRecovery: @escaping @Sendable (RecordingStore) async throws -> RecordingRecoveryReport = { try await $0.recover() },
         recoverySleep: @escaping @Sendable (Duration) async throws -> Void = { try await Task.sleep(for: $0) },
         foregroundMaintenance: (@Sendable () -> Bool)? = nil) {
        self.store = store; self.encoderDirectory = encoderDirectory; self.sourceDeviceID = sourceDeviceID
        self.sourceBuild = sourceBuild; self.controls = controls; self.transport = transport
        self.capacityReader = capacityReader
        energyLog = CaptureEnergyLog(url: encoderDirectory.deletingLastPathComponent().appendingPathComponent("energy-diagnostic.json"))
        WKInterfaceDevice.current().isBatteryMonitoringEnabled = true
        self.audioSession = audioSession
        self.usesInjectedContinuitySession = continuitySession != nil
        self.continuitySession = continuitySession ?? WatchContinuitySession()
        self.interruptionHoldTimeout = interruptionHoldTimeout
        self.isBatteryLowForContinuity = isBatteryLowForContinuity ?? {
            let device = WKInterfaceDevice.current()
            return device.batteryState == .unplugged && device.batteryLevel >= 0 && device.batteryLevel <= 0.10
        }
        self.statusPublisher = { snapshot in _ = try transport.updateStatus(snapshot) }
        self.archiveRecovery = archiveRecovery
        self.recoverySleep = recoverySleep
        self.foregroundMaintenance = foregroundMaintenance
        self.continuityEnabled = Self.loadContinuityEnabled(at: Self.continuityPreferencesURL(for: encoderDirectory))
        self.continuityStatus = self.continuitySession.status
        captureMeter.setVisible(false)
        audioSession.onEvent = { [weak self] event in await self?.handleAudioEvent(event) }
        self.continuitySession.onUpdate = { [weak self] in
            guard let self else { return }
            self.continuityStatus = self.continuitySession.status
        }
        let names: [Notification.Name] = [
            Notification.Name("WKInterfaceDeviceBatteryStateDidChangeNotification"),
            .NSProcessInfoPowerStateDidChange
        ]
        powerObservationTasks = names.map { name in
            Task { @MainActor [weak self] in
                for await _ in NotificationCenter.default.notifications(named: name) {
                    guard let self else { continue }
                    if self.isInterruptedHoldEligible, self.shouldEnforceLowBatteryContinuityCutoff {
                        await self.expireInterruptionHold(lowBattery: true)
                    }
                    guard self.captureReady, self.linkActivated, self.transport.isReachable, !self.connectivityGrant else { continue }
                    self.statusDirty = true
                    self.requestStatusPublication()
                }
            }
        }
    }

    deinit {
        for task in powerObservationTasks { task.cancel() }
        foregroundMaintenanceTask?.cancel()
        interruptionHoldTask?.cancel()
    }

    func bootstrap() async {
        guard !ready, !isRecoveringArchive else { return }
        archiveState = .capture
        archiveFailure = nil
        do {
            if !captureReady {
                failure = nil
                // A recording belongs to one process lifetime; old audio still recovers and synchronizes.
                _ = try await store.recoverInterruptedEpochs()
                interruptedEpochsRecovered = true
                let diagnostics = try await store.captureDiagnostics()
                diagnostic = diagnostics.first { $0.code != .finalized } ?? diagnostics.first
                captureReady = true
                publishWidgetStatus()
            }
            let queue = try await store.queueSummary(sessionID: sessionID)
            pendingChunkCount = queue.pendingChunkCount
            pendingDuration = queue.pendingDuration
            pendingBytes = queue.pendingBytes
            sealedSeconds = queue.sealedDuration
            widgetHasQueueObservation = true
            // Capture truth is available before the slower historical audio validation.
            activateConnectivity()
            requestStatusPublication(force: true)
            archiveState = .ledger
            let report = try await archiveRecovery(store)
            archiveState = .encodedAudio
            let spool = try await CaptureSpool.recover(directory: encoderDirectory, store: store, excludingOpenEpochs: true)
            archiveState = .capture
            for deletion in try await store.pendingDeletions() where deletion.libraryInstanceID != nil { try await applyDeletion(deletion) }
            if let session = sessionID {
                let epoch = epochID
                let generation = captureState.generation
                let duration = try await store.sealedDuration(sessionID: session, excludingEpochID: epoch)
                if sessionID == session, epochID == epoch, captureState.generation == generation { completedSeconds = duration }
            }
            let currentIssues = computeArchiveIssueSignature(report: report, spool: spool)
            currentArchiveIssueSignature = currentIssues
            let acknowledged = pruneAcknowledgedArchiveIssues(validatingAgainst: currentIssues)
            if !currentIssues.subtracting(acknowledged).isEmpty {
                archiveFailure = String(localized: "上次录音有未完成或损坏的片段，请在手机检查。")
            }
            archiveState = .ready
            publishWidgetStatus()
            activateConnectivity()
            requestReconciliation(flushAudio: true)
            scheduleForegroundMaintenanceIfNeeded()
            #if DEBUG && targetEnvironment(simulator)
            if simulatorTestCapture, ProcessInfo.processInfo.environment["MOMO_WATCH_TEST_SYNC_FAILURE"] == "1" {
                transportSyncFailure = String(localized: "连接暂时中断，原音已保留。")
                refreshSyncFailure()
            }
            #endif
        } catch is CancellationError { archiveState = .idle }
        catch {
            let stage = archiveState.description, native = error as NSError
            logger.error("Archive recovery failed at \(stage, privacy: .public): \(native.domain, privacy: .public) / \(native.code)")
            archiveState = .failed
            if captureReady { archiveFailure = String(localized: "\(stage)未完成：\(error.localizedDescription)") }
            else { failure = String(localized: "\(stage)未完成：\(error.localizedDescription)") }
            publishWidgetStatus()
        }
    }

    /// Cold launches and stale controls open the recorder for confirmation instead of replaying old actions.
    func performWidgetRequest(_ request: WatchWidgetRequest) async throws -> Bool {
        guard request.action != .open else { return true }
        guard captureReady else { return false }
        if (request.action == .start || request.action == .resume),
           request.runtimeID == diagnosticRunID,
           request.sessionID == sessionID,
           request.generation.map({ $0 <= captureState.generation }) ?? true,
           captureState.intent == .recording,
           (captureState.activity == .starting || captureState.activity == .recording) {
            return true
        }
        guard request.matches(runtimeID: diagnosticRunID, generation: captureState.generation, sessionID: sessionID) else {
            return false
        }
        switch request.action {
        case .open: break
        case .start:
            guard requiresStartTap, captureState.activity != .starting, captureState.activity != .recording else { return false }
            try await start()
        case .pause:
            return false
        case .resume:
            guard captureState.intent != .stopped,
                  captureState.activity != .recording, captureState.activity != .starting else { return false }
            try await resume()
        }
        return true
    }

    func setPresentationActive(_ active: Bool) {
        guard active != presentationActive else { return }
        let now = ProcessInfo.processInfo.systemUptime
        if let began = presentationBeganAt { presentationSeconds += max(0, now - began) }
        presentationBeganAt = active ? now : nil
        presentationActive = active
        if !active { cancelForegroundMaintenance() }
        captureMeter.setVisible(active)
        progressDelivery?.setPresentationActive(active)
    }

    func foreground() async {
        if connectivityGrant { endConnectivityGrant() }
        transport.allowControlReplay()
        transport.allowAudioBlockReplay()
        localSyncRetryAt = 0
        localSyncBackoff.reset()
        controlCursors.removeAll()
        resetAutomaticRecovery()
        statusDirty = true
        if captureReady, !requiresStartTap, captureState.intent == .recording {
            interruptionHoldExpired = false
            cancelInterruptionHoldTimeout()
            if shouldActivateContinuitySession {
                await continuitySession.ensureActive()
            } else if continuityActive {
                await continuitySession.stop()
            }
        }
        let gateInterrupted = audioInterruptionActive || audioSession.microphoneGate.interruptionActive
        if captureReady, !requiresStartTap, captureState.intent == .recording,
           (captureState.activity == .interrupted || captureState.activity == .failed || gateInterrupted) {
            audioInterruptionActive = false
            captureRecovery.cancel(resetBudget: true)
            if captureState.activity == .failed { captureState.interrupt() }
            if finalizing || startupFailureCleanup || startup != nil || worker != nil {
                deferredInterruptionResume = captureState.generation
            } else if captureState.activity == .interrupted {
                await recoverCapture(generation: captureState.generation, recoverInterruptedSession: gateInterrupted, preferImmediate: true)
            }
        }
        await resumeSynchronization()
        if ready { scheduleForegroundMaintenanceIfNeeded() }
    }

    private func scheduleForegroundMaintenanceIfNeeded() {
        guard !connectivityGrant, presentationActive, !fileProtectionRepaired,
              foregroundMaintenanceTask == nil, let maintenance = foregroundMaintenance else { return }
        let id = UUID()
        foregroundMaintenanceTaskID = id
        foregroundMaintenanceTask = Task.detached(priority: .utility) { [weak self] in
            let completed = maintenance()
            let cancelled = Task.isCancelled
            await MainActor.run {
                guard let self, self.foregroundMaintenanceTaskID == id else { return }
                if completed && !cancelled {
                    self.fileProtectionRepaired = true
                }
                self.foregroundMaintenanceTask = nil
                self.foregroundMaintenanceTaskID = nil
            }
        }
    }

    func cancelForegroundMaintenance() {
        foregroundMaintenanceTask?.cancel()
        foregroundMaintenanceTask = nil
        foregroundMaintenanceTaskID = nil
    }

    func retryRecordingBacklog() async {
        let now = ProcessInfo.processInfo.systemUptime
        guard hasActionableAudio, pendingReceiver == nil,
              now - lastManualBacklogRetryAt >= 10 else { return }
        lastManualBacklogRetryAt = now
        await resumeSynchronization()
    }

    /// Reconcile durable receipts first; completed transfers also retry after a bounded acknowledgement wait.
    func resumeSynchronization(flushAudio: Bool = true) async {
        flushAudioBatch = flushAudioBatch || flushAudio
        if flushAudio {
            replayReconciliationRequest = true
            reconciliationRequested = true
        }
        beginBackgroundConnectivity()
        if flushAudio, !connectivityGrant { transport.requestPeerStatus() }
        if captureReady || connectivityGrant { await reconcile() } else { await bootstrap() }
    }

    private func resetAutomaticRecovery() {
        recoveryTask?.cancel()
        recoveryTask = nil
        recoveryTaskID = nil
        recoveryBackoff.reset()
    }

    private func scheduleAutomaticRecovery() {
        // A delegate can preserve an Inbox message just after a cold grant expires.
        // Request another OS opportunity even when historical capture recovery has not run.
        if pendingLocalSyncWork, !captureReady, !connectivityGrant { onBackgroundRetryNeeded() }
        if connectivityGrant {
            if statusDirty || pendingLocalSyncWork || (pendingChunkCount > 0 && !waitingForAudioBatch) || transport.hasRetryableControls { onBackgroundRetryNeeded() }
            return
        }
        let peerAvailable = linkActivated && transport.peerState == .available
        let interactive = presentationActive || statusBudget.isPeerViewing(now: ProcessInfo.processInfo.systemUptime)
        let outstandingFiles = hasAdmittedAudio && peerAvailable ? transport.outstandingFileCount : 0
        let fileBacklogRecheckDelay = WatchTransportPolicy.fileBacklogRecheckDelay(
            hasActionableAudio: hasActionableAudio, hasAdmittedAudio: hasAdmittedAudio,
            outstandingFileCount: outstandingFiles, peerAvailable: peerAvailable, interactive: interactive)
        let canSubmitFiles = hasAdmittedAudio && peerAvailable
            && (transport.canAdmitMoreFiles
                || (outstandingFiles < pendingChunkCount && transport.canTransferAudioBlocks)
                || shouldTriggerLocalBulkSync())
        let hasActiveWork = statusDirty || pendingLocalSyncWork || canSubmitFiles || transport.hasRetryableControls
        let deferredDelays = [peerAvailable ? audioBatchRetryDelay : nil,
                              waitingForReceiptBatch ? receiptBatchRetryDelay : nil, fileBacklogRecheckDelay]
            .compactMap { $0 }.filter { $0 > 0 }
        let hasDeferredRetry = (hasAdmittedAudio && peerAvailable && transport.hasRetryableFiles) || !deferredDelays.isEmpty
        guard captureReady, hasActiveWork || hasDeferredRetry, pendingReceiver == nil else {
            resetAutomaticRecovery()
            return
        }
        if hasActiveWork || fileBacklogRecheckDelay != nil {
            onBackgroundRetryNeeded()
        }
        guard recoveryTask == nil else { return }
        let id = UUID()
        var delay: Double
        if !hasActiveWork, let earliestDeferred = deferredDelays.min() {
            delay = max(1, earliestDeferred.rounded(.up))
        } else {
            delay = Double(recoveryBackoff.nextDelay())
            if let hint = transport.nextRetryDelay(), hint > 0 {
                delay = min(delay, max(1, hint.rounded(.up)))
            }
            if let earliestDeferred = deferredDelays.min() {
                delay = min(delay, max(1, earliestDeferred.rounded(.up)))
            }
        }
        recoveryTaskID = id
        recoveryTask = Task { @MainActor [weak self, recoverySleep] in
            do { try await recoverySleep(.seconds(delay)) }
            catch is CancellationError { return }
            catch {
                guard let self, self.recoveryTaskID == id else { return }
                self.recoveryTask = nil; self.recoveryTaskID = nil
                self.reportBackgroundFailure(error.localizedDescription)
                return
            }
            guard !Task.isCancelled, let self, self.recoveryTaskID == id else { return }
            self.recoveryTask = nil; self.recoveryTaskID = nil
            await self.resumeSynchronization(flushAudio: false)
        }
    }

    var isInConnectivityGrant: Bool { connectivityGrant }
    var requiresConstrainedConnectivityGrant: Bool {
        !presentationActive && captureState.activity != .recording && startup == nil && worker == nil
    }

    func beginBackgroundConnectivity() {
        if transport.activation == .failed || transport.activation == .inactive { activateConnectivity() }
    }

    func beginConnectivityGrant() {
        cancelForegroundMaintenance()
        energyCounters.connectivityGrants += 1
        connectivityGrant = true
        flushAudioBatch = true
        grantID = UUID()
        grantControlsRemaining = 4
        grantSubmitted = false
        grantCleaned = false
        grantLeaseChecked = false
        grantReconciliationAttempted = false
        grantLocalWorkChecked = false
        grantStatusPublished = false
        grantStatusAttempted = false
        beginBackgroundConnectivity()
    }

    func endConnectivityGrant() {
        guard connectivityGrant else { return }
        connectivityGrant = false
        grantID = nil
        if !grantLocalWorkChecked || !grantStatusPublished || statusDirty || pendingLocalSyncWork || (pendingChunkCount > 0 && !waitingForAudioBatch) || transport.hasRetryableControls {
            onBackgroundRetryNeeded()
        }
    }

    private func activateConnectivity() {
        #if DEBUG && targetEnvironment(simulator)
        if simulatorTestCapture { return }
        #endif
        guard transport.activation == .inactive || transport.activation == .failed else { return }
        transport.activate()
    }

    func drainBackgroundConnectivity() async -> WatchBackgroundDrainResult {
        guard !Task.isCancelled else { return .failed }
        // A WC wake has a tiny CPU grant. The already-open ledger owns sealed files;
        // historical capture/audio recovery belongs to the active recording UI.
        // Poll only the OS completion flags after the first pass. WC events reconcile new work.
        if !connectivityGrant || !grantReconciliationAttempted { await reconcile() }
        // Inbox preservation is synchronous in the WC delegate. Failed business processing
        // stays in that durable inbox and will be retried; it does not lose incoming data.
        return LinkBackgroundDrain.result(activation: transport.activation,
            hasPendingContent: transport.hasPendingContent,
            processing: reconciling || publishingStatus || (connectivityGrant && (!grantLocalWorkChecked || !linkActivated || !grantStatusAttempted)))
    }

    func drainActiveConnectivity(for drainID: UUID) async -> WatchBackgroundDrainResult {
        guard !Task.isCancelled else { return .failed }
        // Link events and the recovery timer handle new work between OS completion checks.
        if lastActiveDrainID != drainID, captureReady, !reconciling {
            lastActiveDrainID = drainID
            if pendingLocalSyncWork || !linkActivated { await reconcile() }
        }
        return LinkBackgroundDrain.result(activation: transport.activation,
            hasPendingContent: transport.hasPendingContent,
            processing: reconciling || publishingStatus)
    }

    func reportBackgroundFailure(_ message: String) {
        transportSyncFailure = String(localized: "后台同步未完成：\(message)")
        refreshSyncFailure()
    }

    func dismissFailure() {
        if archiveFailure != nil, !currentArchiveIssueSignature.isEmpty {
            acknowledgeArchiveIssues(currentArchiveIssueSignature)
        }
        failure = nil
        inboxSyncFailure = nil
        transportSyncFailure = nil
        syncFailure = nil
        archiveFailure = nil
    }

    private var acknowledgedArchiveIssuesURL: URL {
        encoderDirectory.deletingLastPathComponent().appendingPathComponent("acknowledged-archive-issues.json")
    }

    private func computeArchiveIssueSignature(report: RecordingRecoveryReport, spool: CaptureSpoolRecovery) -> Set<String> {
        var signature = Set<String>()
        for id in report.damaged { signature.insert("ledger.damaged:\(id.uuidString)") }
        for id in report.missing { signature.insert("ledger.missing:\(id.uuidString)") }
        for item in report.unfinished {
            if item.hasPrefix("CaptureRepair/") {
                let container = encoderDirectory.deletingLastPathComponent().appendingPathComponent(item)
                for leaf in relativeLeafPaths(in: container) {
                    signature.insert("ledger.repair:\(item)/\(leaf)")
                }
            } else {
                signature.insert("ledger.unfinished:\(item)")
            }
        }
        for damaged in spool.damagedFiles { signature.insert("spool.damaged:\(damaged)") }
        let repairRoot = encoderDirectory.appendingPathComponent("Repair")
        let repairLeaves = spool.incompleteFiles.isEmpty ? [] : relativeLeafPaths(in: repairRoot)
        for leaf in repairLeaves {
            signature.insert("spool.repair:\(leaf)")
        }
        for incomplete in spool.incompleteFiles {
            if incomplete == "Repair" {
                if repairLeaves.isEmpty {
                    signature.insert("spool.repair:Repair")
                }
            } else {
                let matchedInRepair = repairLeaves.contains {
                    $0.contains("/\(incomplete)@") || $0.hasPrefix("\(incomplete)@")
                }
                if !matchedInRepair {
                    signature.insert("spool.incomplete:\(incomplete)")
                }
            }
        }
        return signature
    }

    private func relativeLeafPaths(in root: URL) -> [String] {
        var rootStat = stat()
        guard lstat(root.path, &rootStat) == 0 else { return [] }
        if (rootStat.st_mode & mode_t(S_IFMT)) != mode_t(S_IFDIR) {
            return [root.lastPathComponent]
        }
        guard let children = try? FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: nil) else {
            return []
        }
        var results: [String] = []
        for child in children.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }) {
            var childStat = stat()
            guard lstat(child.path, &childStat) == 0 else { continue }
            if (childStat.st_mode & mode_t(S_IFMT)) == mode_t(S_IFDIR) {
                let nested = relativeLeafPaths(in: child)
                if nested.isEmpty {
                    results.append(child.lastPathComponent)
                } else {
                    results += nested.map { "\(child.lastPathComponent)/\($0)" }
                }
            } else {
                let mtime = Int64(childStat.st_mtimespec.tv_sec)
                results.append("\(child.lastPathComponent)@\(childStat.st_size):\(mtime)")
            }
        }
        return results
    }

    private func loadAcknowledgedArchiveIssues() -> Set<String> {
        guard FileManager.default.fileExists(atPath: acknowledgedArchiveIssuesURL.path),
              let data = try? Data(contentsOf: acknowledgedArchiveIssuesURL),
              data.count <= 262_144,
              let decoded = try? JSONDecoder().decode([String].self, from: data) else {
            return []
        }
        return Set(decoded)
    }

    private func pruneAcknowledgedArchiveIssues(validatingAgainst current: Set<String>) -> Set<String> {
        let saved = loadAcknowledgedArchiveIssues()
        let active = saved.intersection(current)
        if active != saved {
            if active.isEmpty {
                try? FileManager.default.removeItem(at: acknowledgedArchiveIssuesURL)
            } else {
                saveAcknowledgedArchiveIssues(active)
            }
        }
        return active
    }

    private func acknowledgeArchiveIssues(_ issues: Set<String>) {
        saveAcknowledgedArchiveIssues(loadAcknowledgedArchiveIssues().union(issues))
    }

    private func writeProtectedJSON(_ data: Data, to url: URL, label: String) {
        do {
            try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
            #if os(iOS) || os(watchOS)
            try FileManager.default.setAttributes(
                [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication],
                ofItemAtPath: url.path
            )
            #endif
        } catch {
            logger.warning("Failed to persist \(label, privacy: .public): \(error.localizedDescription, privacy: .public)")
        }
    }

    private func saveAcknowledgedArchiveIssues(_ issues: Set<String>) {
        let sorted = Array(issues).sorted()
        guard let data = try? JSONEncoder().encode(sorted) else { return }
        writeProtectedJSON(data, to: acknowledgedArchiveIssuesURL, label: "acknowledged-archive-issues")
    }

    private static func continuityPreferencesURL(for encoderDirectory: URL) -> URL {
        encoderDirectory.deletingLastPathComponent().appendingPathComponent("continuity-preferences.json")
    }

    private struct ContinuityPreferences: Codable {
        let enabled: Bool
    }

    private static func loadContinuityEnabled(at url: URL) -> Bool {
        guard FileManager.default.fileExists(atPath: url.path),
              let data = try? Data(contentsOf: url),
              data.count <= 4_096,
              let decoded = try? JSONDecoder().decode(ContinuityPreferences.self, from: data) else {
            return true
        }
        return decoded.enabled
    }

    private func saveContinuityEnabled(_ enabled: Bool) {
        guard let data = try? JSONEncoder().encode(ContinuityPreferences(enabled: enabled)) else { return }
        writeProtectedJSON(data, to: Self.continuityPreferencesURL(for: encoderDirectory), label: "continuity-preferences")
    }

    func setContinuityEnabled(_ enabled: Bool) async {
        guard continuityEnabled != enabled else { return }
        continuityEnabled = enabled
        saveContinuityEnabled(enabled)
        if !enabled {
            cancelInterruptionHoldTimeout()
            await continuitySession.stop()
            return
        }
        guard captureReady, !requiresStartTap, captureState.intent == .recording else { return }
        if captureState.activity == .interrupted {
            guard !interruptionHoldExpired else { return }
            if shouldEnforceLowBatteryContinuityCutoff {
                await expireInterruptionHold(lowBattery: true)
                return
            }
            if shouldActivateContinuitySession {
                await continuitySession.ensureActive()
            }
            await armInterruptionHoldIfNeeded()
        } else if (captureState.activity == .recording || captureState.activity == .starting),
                  shouldActivateContinuitySession {
            await continuitySession.ensureActive()
        }
    }

    private func cancelInterruptionHoldTimeout() {
        interruptionHoldTask?.cancel()
        interruptionHoldTask = nil
        interruptionHoldTaskID = nil
        interruptionHoldDeadline = nil
    }

    private func armInterruptionHoldIfNeeded() async {
        guard isInterruptedHoldEligible else { return }
        if shouldEnforceLowBatteryContinuityCutoff {
            await expireInterruptionHold(lowBattery: true)
            return
        }
        if interruptionHoldDeadline == nil {
            interruptionHoldDeadline = ContinuousClock.now + interruptionHoldTimeout
        }
        guard interruptionHoldTask == nil, let deadline = interruptionHoldDeadline else { return }
        let taskID = UUID()
        interruptionHoldTaskID = taskID
        interruptionHoldTask = Task { @MainActor [weak self] in
            defer {
                if let self, self.interruptionHoldTaskID == taskID {
                    self.interruptionHoldTask = nil
                    self.interruptionHoldTaskID = nil
                }
            }
            while !Task.isCancelled {
                guard let self, self.interruptionHoldTaskID == taskID, self.isInterruptedHoldEligible else { return }
                if self.shouldEnforceLowBatteryContinuityCutoff {
                    await self.expireInterruptionHold(lowBattery: true, fromTaskID: taskID)
                    return
                }
                let now = ContinuousClock.now
                if now >= deadline {
                    await self.expireInterruptionHold(lowBattery: false, fromTaskID: taskID)
                    return
                }
                let remaining = now.duration(to: deadline)
                let slice = remaining < .seconds(60) ? remaining : .seconds(60)
                do { try await Task.sleep(for: slice) }
                catch { return }
            }
        }
    }

    private func expireInterruptionHold(lowBattery: Bool, fromTaskID: UUID? = nil) async {
        guard isInterruptedHoldEligible else { return }
        interruptionHoldExpired = true
        let taskToCancel = (fromTaskID == nil || interruptionHoldTaskID != fromTaskID) ? interruptionHoldTask : nil
        interruptionHoldTask = nil
        interruptionHoldTaskID = nil
        interruptionHoldDeadline = nil
        taskToCancel?.cancel()
        captureRecovery.cancel()
        deferredInterruptionResume = nil
        await continuitySession.stop()
        failure = lowBattery
            ? String(localized: "手表电量较低，已暂停后台续录等待。打开 MoMo Agent 可继续录音。")
            : String(localized: "录音中断已超过 1 小时，已停止后台等待。打开 MoMo Agent 可继续录音。")
        requestStatusPublication(force: true)
        publishWidgetStatus()
    }

    private func refreshSyncFailure() {
        syncFailure = inboxSyncFailure ?? transportSyncFailure
    }

    func captureDiagnosticHistory(sessionID: UUID) async throws -> [CaptureDiagnostic] {
        try await store.captureDiagnostics().filter { $0.sessionID == sessionID }
    }

    func start() async throws {
        guard captureReady, startup == nil, worker == nil, !finalizing, !startupFailureCleanup else { throw WatchRuntimeError.busy }
        if sessionID != nil, captureState.intent != .stopped { try await resume(); return }
        sessionID = UUID(); completedSeconds = 0; sealedSeconds = 0
        captureMeter.reset()
        try await launchActiveCapture(resuming: false)
    }

    func resume() async throws {
        guard captureReady, startup == nil, worker == nil, !finalizing, !startupFailureCleanup else { throw WatchRuntimeError.busy }
        guard sessionID != nil, captureState.intent != .stopped else { throw WatchRuntimeError.noActiveSession }
        try await launchActiveCapture(resuming: true)
    }

    private func launchActiveCapture(resuming: Bool) async throws {
        captureRecovery.cancel(resetBudget: true)
        interruptionHoldExpired = false
        cancelInterruptionHoldTimeout()
        audioInterruptionActive = false
        requiresStartTap = false
        do {
            try await launchEpoch(resuming: resuming)
        } catch {
            if captureState.intent != .recording || captureState.activity == .failed {
                cancelInterruptionHoldTimeout()
                await continuitySession.stop()
            }
            throw error
        }
        // Start location continuity AFTER launchEpoch succeeds so microphone and location
        // permission alerts never collide on first launch, and failed starts never prompt.
        if shouldActivateContinuitySession, captureState.intent == .recording,
           (captureState.activity == .recording || captureState.activity == .starting) {
            await continuitySession.ensureActive()
        }
    }

    func stop() async throws {
        guard let sessionID else { throw WatchRuntimeError.noActiveSession }
        let event = makeDiagnostic(.stopped, trigger: .user)
        captureState.stop()
        captureRecovery.cancel()
        interruptionHoldExpired = false
        cancelInterruptionHoldTimeout()
        requiresStartTap = true
        deferredInterruptionResume = nil
        inputLevel = 0
        var firstError: (any Error)?
        do { try await saveDiagnostic(event) } catch { firstError = error }
        do { try await store.saveIntent(.stopped, sessionID: sessionID) } catch { if firstError == nil { firstError = error } }
        do { if !finalizing { try await finishEpoch(reason: .stopped) } } catch { if firstError == nil { firstError = error } }
        await continuitySession.stop()
        if let firstError { throw firstError }
    }

    func confirmReceiverChange() async throws {
        guard let identity = pendingReceiver else { return }
        localBulkSyncTask?.cancel()
        localBulkSyncTask = nil
        localSyncInFlightChunkIDs.removeAll()
        localSyncClient.closeConnections()
        localSyncRetryAt = 0
        localSyncBackoff.reset()
        lastObservedLocalSyncEndpoint = nil
        transport.cancelAudioBlockTransfer()
        try transport.resetPeerControlState()
        try await store.replaceReceiverAfterUserConfirmation(deviceID: identity.receiverDeviceID, libraryInstanceID: identity.libraryInstanceID)
        try controls.remove(pendingReceiverControl ?? .receiverIdentity(identity))
        pendingReceiver = nil
        pendingReceiverControl = nil
        controlReceivers.removeAll()
        phoneStatus = nil
        acceptPhoneStatus(deviceID: identity.receiverDeviceID, libraryInstanceID: identity.libraryInstanceID)
        statusDirty = true
        transport.allowFileReplay()
        controlCursors.removeAll()
        fileCursor = 0
        fileCursorLoaded = true
        audioBlockCursor = 0
        lastAdmittedAudioBatchPosition = nil
        pendingAudioSubmissionTimes.removeAll()
        needsPostActivationWrap = false
        try await store.saveFileTransferPosition(0)
        reconciliationRequested = true
        await reconcile()
    }

    func handleLinkEvent(_ event: LinkEvent) async {
        switch event {
        case .statusRefreshRequested:
            requestStatusPublication(force: true)
            return
        case .activationChanged(let activation):
            linkActivated = activation == .activated
            if linkActivated {
                controlCursors.removeAll()
                needsPostActivationWrap = true
                reconciliationRequested = true
                statusDirty = true
                requestStatusPublication(force: true)
                transport.requestPeerStatus(viewing: false, passive: true)
            }
        case .failed(let error):
            energyCounters.transferFailures += 1
            if !WatchConnectivityTransport.isTransientChannelFailure(error) {
                transportSyncFailure = String(localized: "传输失败：\(error.diagnosticDescription)")
                refreshSyncFailure()
            }
        case .fileTransportFinished(_, let error):
            energyCounters.fileCompletions += 1
            if let error {
                energyCounters.transferFailures += 1
                if !WatchConnectivityTransport.isTransientChannelFailure(error) {
                    transportSyncFailure = String(localized: "传输未完成：\(error.diagnosticDescription)")
                    refreshSyncFailure()
                }
            } else {
                transportSyncFailure = nil
                refreshSyncFailure()
            }
        case .audioBlockSourceInvalid(let chunkID):
            pendingAudioSubmissionTimes.removeValue(forKey: chunkID)
            invalidAudioBlockSources.insert(chunkID)
            if let chunk = try? await store.chunk(id: chunkID) {
                _ = try? await store.originalAvailableForTransferRetry(chunk.envelope, maximumValidationBytes: Int64.max)
            }
        case .controlTransportFinished(let message, let error):
            energyCounters.controlCompletions += 1
            if error != nil { energyCounters.transferFailures += 1 }
            do {
                if try transport.controlDeliveryIsConfirmed(message), let receiver = controlReceivers[message.messageID] {
                    try await store.markControlPreserved(message, receiverDeviceID: receiver.deviceID,
                        libraryInstanceID: receiver.libraryInstanceID)
                    controlReceivers.removeValue(forKey: message.messageID)
                }
            } catch {
                transportSyncFailure = String(localized: "同步收件证明尚未保存：\(error.localizedDescription)")
                refreshSyncFailure()
            }
            if let error {
                if !WatchConnectivityTransport.isTransientChannelFailure(error) {
                    transportSyncFailure = String(localized: "同步指令暂未送达，将自动重试：\(error.diagnosticDescription)")
                    refreshSyncFailure()
                }
            } else {
                transportSyncFailure = nil
                refreshSyncFailure()
            }
        case .controlPreserved, .filePreserved, .audioBlockCommitted:
            if case .audioBlockCommitted = event {
                transportSyncFailure = nil
                refreshSyncFailure()
            }
            pendingLocalSyncWork = true
            scheduleAutomaticRecovery()
        case .controlSubmissionChanged: break
        case .selectedWatchChanged, .selectedWatchStatusReceived, .selectedWatchStatusFailed: return // iPhone-local selection events.
        case .statusReceived(let snapshot, _):
            guard case .phone = snapshot.payload else { return }
            var unlockedAudioBlockRecovery = false
            do {
                if let receiver = try await store.boundReceiver() {
                    phoneStatuses.bind(deviceID: receiver.deviceID, libraryInstanceID: receiver.libraryInstanceID)
                }
                if let pendingReceiver {
                    phoneStatuses.expectReceiver(deviceID: pendingReceiver.receiverDeviceID, libraryInstanceID: pendingReceiver.libraryInstanceID)
                }
                let hadAudioBlockSupport: Bool = {
                    guard case .phone(let payload) = phoneStatus?.payload else { return false }
                    return payload.audioBlockVersion == AudioBlock.version
                }()
                try phoneStatuses.receive(snapshot)
                phoneStatus = phoneStatuses.boundStatus
                if case .phone(let currentPayload) = phoneStatus?.payload,
                   currentPayload.localSync != lastObservedLocalSyncEndpoint {
                    lastObservedLocalSyncEndpoint = currentPayload.localSync
                    localSyncRetryAt = 0
                    localSyncBackoff.reset()
                }
                let hasAudioBlockSupport: Bool = {
                    guard case .phone(let payload) = phoneStatus?.payload else { return false }
                    return payload.audioBlockVersion == AudioBlock.version
                }()
                unlockedAudioBlockRecovery = !hadAudioBlockSupport && hasAudioBlockSupport
                    && !connectivityGrant && pendingReceiver == nil
                    && transport.isReachable && (transport.outstandingFileCount > 0 || pendingChunkCount > 0)
                if !connectivityGrant, pendingReceiver == nil {
                    startLocalBulkSyncIfPossible()
                    if !unlockedAudioBlockRecovery,
                       localBulkSyncTask == nil, !waitingForAudioBatch, pendingChunkCount > 0 {
                        try await submitAudioBlockCopy()
                    }
                }
            } catch {
                transportSyncFailure = String(localized: "无法核对手机状态：\(error.localizedDescription)")
                refreshSyncFailure()
                return
            }
            if !unlockedAudioBlockRecovery {
                return // Replaceable observations never trigger a response or another reconciliation pass.
            }
        }
        await reconcile()
    }

    private func launchEpoch(resuming: Bool = false, trigger: CaptureDiagnosticTrigger = .user,
                             recoverInterruptedSession: Bool = false) async throws {
        guard let sessionID else { throw WatchRuntimeError.noActiveSession }
        if connectivityGrant { endConnectivityGrant() }
        let generation = captureState.start()
        let epoch = UUID()
        epochID = nil; failure = nil; inputSampleRate = nil
        progressDelivery = nil
        levelDelivery?.finish(); levelDelivery = nil
        levelConsumer?.cancel(); levelConsumer = nil
        resumingGeneration = resuming ? generation : nil
        let task = Task { @MainActor [self] in
            try await remember(resuming ? .resumeRequested : .startRequested, trigger: trigger)
            _ = try await store.checkCaptureCapacity(reader: capacityReader)
            try checkGeneration(generation)
            try await store.saveIntent(.recording, sessionID: sessionID)
            try checkGeneration(generation)
            try await store.beginEpoch(sessionID: sessionID, epochID: epoch, sourceDeviceID: sourceDeviceID)
            epochID = epoch
            try checkGeneration(generation)
            try await audioSession.activate(recoverInterruptedSession: trigger == .user || recoverInterruptedSession)
            try checkGeneration(generation)
            let gate = audioSession.microphoneGate
            let levelGate = captureMeter.deliveryGate
            let levels = CaptureLevelDelivery()
            let input = try engine.start(inputAllowed: { gate.allowsInput() },
                levelDeliveryAllowed: { levelGate.isEnabled }, onLevel: { rms, uptime in
                levels.send(rms: rms, at: uptime)
            })
            levelDelivery = levels
            levelConsumer = Task { @MainActor [weak self] in
                for await _ in levels.notifications {
                    guard let sample = levels.takeLatest(),
                          let self, self.captureState.generation == generation,
                          self.captureState.intent == .recording, gate.allowsInput() else { continue }
                    self.captureMeter.record(rms: sample.rms, at: sample.uptime)
                }
            }
            inputSampleRate = input.sampleRate
            let directory = encoderDirectory.appendingPathComponent(sessionID.uuidString).appendingPathComponent(epoch.uuidString)
            let store = self.store; let device = sourceDeviceID; let build = sourceBuild
            let capacityReader = self.capacityReader
            #if DEBUG && targetEnvironment(simulator)
            let sourceKind: SourceKind = simulatorTestCapture ? .fixture : .watch
            #else
            let sourceKind: SourceKind = .watch
            #endif
            let delivery = CaptureProgressDelivery(presentationActive: presentationActive)
            progressDelivery = delivery
            let consumer = Task { @MainActor [weak self] in
                for await _ in delivery.updates {
                    guard let update = delivery.take() else { continue }
                    await self?.received(update.progress, generation: generation, hasSealedChunk: update.hasSealedChunk)
                }
            }
            progressConsumer = consumer
            let worker = Task.detached(priority: .userInitiated) {
                defer { delivery.finish() }
                return try await CaptureEncoder.run(input: input, directory: directory, sessionID: sessionID,
                                             epochID: epoch, sourceDeviceID: device, sourceBuild: build,
                                             sourceKind: sourceKind, store: store, capacityReader: capacityReader, progress: { progress in
                    _ = delivery.receive(progress)
                })
            }
            self.worker = worker
            Task { @MainActor [weak self] in
                let result = await worker.result
                await consumer.value
                await self?.workerFinished(result, generation: generation)
            }
            startWatchdog(generation: generation)
            try await remember(.started, trigger: trigger)
        }
        startup = task
        startupGeneration = generation
        do {
            try await task.value
            if startupGeneration == generation { startup = nil; startupGeneration = nil }
        }
        catch {
            let ownsFailedAttempt = captureState.generation == generation
            // Hold admission across every diagnostic/cleanup await, including automatic recovery failures.
            if ownsFailedAttempt { startupFailureCleanup = true }
            defer { if ownsFailedAttempt { startupFailureCleanup = false } }
            if startupGeneration == generation { startup = nil; startupGeneration = nil }
            if captureState.generation == generation, audioSession.microphoneGate.interruptionActive {
                // The synchronous gate can observe a call before its ordered MainActor event arrives.
                // Preserve recording intent so the later interruption-ended event can recover it.
                let event = makeDiagnostic(.systemInterruption, trigger: .audioSession)
                captureState.interrupt()
                var firstError: (any Error)?
                do { try await saveDiagnostic(event) } catch { firstError = error }
                do { try await finishEpoch(reason: .interrupted, allowInputRouteChange: true) }
                catch { if firstError == nil { firstError = error } }
                if let firstError {
                    cancelInterruptionHoldTimeout()
                    await continuitySession.stop()
                    failure = String(localized: "录音中断清理失败：\(firstError.localizedDescription)")
                    throw firstError
                }
                if ownsFailedAttempt { startupFailureCleanup = false }
                await armInterruptionHoldIfNeeded()
                if !interruptionHoldExpired, deferredInterruptionResume == captureState.generation {
                    deferredInterruptionResume = nil
                    await recoverCapture(generation: captureState.generation,
                                         recoverInterruptedSession: audioSession.microphoneGate.interruptionActive,
                                         preferImmediate: true)
                }
                throw CancellationError()
            }
            if captureState.generation == generation {
                let event = makeDiagnostic(resuming ? .resumeFailed : .startupFailed, trigger: trigger,
                                           safeError: safeCaptureError(error, starting: true))
                captureState.fail()
                var diagnosticError: (any Error)?
                do { try await saveDiagnostic(event) } catch { diagnosticError = error }
                do { try await finishAfterFailure(error, starting: true) }
                catch { failure = String(localized: "录音启动及清理失败：\(error.localizedDescription)"); throw error }
                if let diagnosticError { failure = String(localized: "采集诊断未保存：\(diagnosticError.localizedDescription)"); throw diagnosticError }
                failure = String(localized: "无法开始录音：\(error.localizedDescription)")
            }
            throw error
        }
    }

    private func checkGeneration(_ generation: UInt64) throws {
        guard captureState.generation == generation, captureState.intent == .recording else { throw CancellationError() }
    }

    private func received(_ progress: CaptureProgress, generation: UInt64, hasSealedChunk: Bool) async {
        energyCounters.progressDeliveries += 1
        defer { recordEnergyIfDue() }
        let previousActivity = captureState.activity
        let delta = progress.frames - captureState.capturedFrames
        if captureState.receivedSamples(frames: delta, uptime: progress.uptime, generation: generation) {
            if previousActivity == .starting {
                interruptionHoldExpired = false
                cancelInterruptionHoldTimeout()
                do {
                    try await remember(.firstSamples, trigger: .engine)
                    if resumingGeneration == generation {
                        resumingGeneration = nil
                        try await remember(.resumeSucceeded, trigger: .recovery)
                    }
                } catch { failure = String(localized: "采集诊断未保存：\(error.localizedDescription)") }
            }
            guard captureState.generation == generation, captureState.intent == .recording,
                  captureState.activity == .recording else { return }
            inputLevel = progress.normalizedLevel
        }
        if hasSealedChunk {
            // Preserve the 5-minute unattended battery batching window; admitAudioBatch() still
            // flushes immediately when screen-active, peer-viewed, charging, marked, or stopped.
            requestReconciliation(flushAudio: false)
        }
        else { requestStatusPublication(force: previousActivity != captureState.activity) }
    }

    private func finishEpoch(reason: CaptureEndReason, deletingSession: UUID? = nil,
                             allowInputRouteChange: Bool = false,
                             allowRecoverableStreamEnd: Bool = false) async throws {
        guard !finalizing else { throw WatchRuntimeError.busy }
        finalizing = true
        let beganFinalizing = ProcessInfo.processInfo.systemUptime
        let ending = makeDiagnostic(.finalized, trigger: .lifecycle)
        inputLevel = 0
        defer {
            if resetEngineAfterFinalization { engine = AudioCaptureEngine(); resetEngineAfterFinalization = false }
            finalizing = false
            recordEnergyIfDue(force: true)
        }
        watchdog?.cancel(); watchdog = nil
        if let startup {
            let generation = startupGeneration
            _ = await startup.result
            if startupGeneration == generation { self.startup = nil; startupGeneration = nil }
        }
        engine.stop()
        levelDelivery?.finish(); levelDelivery = nil
        levelConsumer?.cancel(); levelConsumer = nil
        let result = await worker?.result
        await progressConsumer?.value
        progressConsumer = nil
        worker = nil
        var encodingError: (any Error)?
        var inputRouteEnded = false
        var recoverableStreamEnded = false
        var frames: Int64 = 0
        if let result {
            switch result {
            case .success(let count):
                frames = count
                if allowRecoverableStreamEnd { recoverableStreamEnded = true }
            case .failure(let error):
                if allowInputRouteChange, error as? AudioCaptureError == .unexpectedInputRoute {
                    inputRouteEnded = true
                    break
                }
                if allowRecoverableStreamEnd,
                   let captureError = error as? AudioCaptureError,
                   [.discontinuousInput, .bufferOverflow, .notRunning].contains(captureError) {
                    recoverableStreamEnded = true
                    break
                }
                if let deletingSession, case RecordingError.deletedSession(let id) = error, id == deletingSession { break }
                encodingError = error
            }
        }
        var persistenceError: (any Error)?
        if let capacityError = encodingError as? CaptureCapacityError,
           diagnostic?.epochID != epochID || (diagnostic?.code != .lowSpace && diagnostic?.code != .capacityUnavailable) {
            // Pause/stop can win the generation race before workerFinished observes the same refusal.
            do { try await rememberFailure(capacityError, starting: false) }
            catch { persistenceError = error }
        }
        do {
            if let sessionID, let epochID {
                if encodingError != nil || inputRouteEnded || recoverableStreamEnded {
                    try await store.recordEpochInterruption(sessionID: sessionID, epochID: epochID,
                        sourceDeviceID: sourceDeviceID, lastObservedFrame: max(observedFrames, frames),
                        reason: encodingError == nil ? reason : .failed)
                } else {
                    try await store.recordEpochEnded(CaptureEpochEnded(sessionID: sessionID, epochID: epochID,
                        sourceDeviceID: sourceDeviceID, endFrame: frames, reason: reason))
                }
                completedSeconds = try await store.sealedDuration(sessionID: sessionID)
            }
            epochID = nil
        } catch { if persistenceError == nil { persistenceError = error } }
        let keepAudioSessionActive = (reason == .interrupted || reason == .failed)
            && captureState.intent == .recording && !requiresStartTap
        if keepAudioSessionActive {
            audioSession.microphoneGate.deactivate()
        } else {
            interruptionHoldExpired = false
            cancelInterruptionHoldTimeout()
            await continuitySession.stop()
            do { try await audioSession.deactivate() }
            catch {
                try await saveDiagnostic(completing: ending, code: .cleanupFailed,
                                         duration: ProcessInfo.processInfo.systemUptime - beganFinalizing,
                                         error: safeCaptureError(error, starting: false))
                if let persistenceError { failure = String(localized: "录音结束记录未保存：\(persistenceError.localizedDescription)；音频会话关闭失败：\(error.localizedDescription)") }
                throw error
            }
        }
        let endError = persistenceError ?? encodingError
        // Refusing a new chunk for capacity is the stop reason, not a failed cleanup.
        let cleanupError = persistenceError ?? (encodingError is CaptureCapacityError ? nil : encodingError)
        try await saveDiagnostic(completing: ending, code: cleanupError == nil ? .finalized : .cleanupFailed,
                                 duration: ProcessInfo.processInfo.systemUptime - beganFinalizing,
                                 error: cleanupError.map { safeCaptureError($0, starting: false) })
        if let endError { throw endError }
        requestReconciliation(flushAudio: true)
    }

    private func workerFinished(_ result: Result<Int64, any Error>, generation: UInt64) async {
        guard captureState.generation == generation, !finalizing else { return }
        if case .failure(let error) = result, error as? AudioCaptureError == .unexpectedInputRoute {
            // An actual system interruption closes the same gate. Wait for its end in that case.
            let builtIn = audioSession.microphoneGate.builtInMicrophoneSelected
            await captureDisrupted(code: builtIn ? .systemInterruption : .routeChanged,
                                   trigger: .engine, recover: !builtIn, allowInputRouteChange: true)
            return
        }
        if !requiresStartTap, captureState.intent == .recording,
           (captureState.activity == .recording || captureState.activity == .starting) {
            switch result {
            case .failure(let error) where error as? AudioCaptureError == .discontinuousInput:
                await captureDisrupted(code: .discontinuousInput, trigger: .worker, recover: true,
                                       replaceEngine: true, allowRecoverableStreamEnd: true)
                return
            case .failure(let error) where error as? AudioCaptureError == .bufferOverflow:
                await captureDisrupted(code: .inputOverflow, trigger: .worker, recover: true,
                                       replaceEngine: true, allowRecoverableStreamEnd: true)
                return
            case .failure(let error) where error as? AudioCaptureError == .notRunning:
                await captureDisrupted(code: .inputEnded, trigger: .worker, recover: true,
                                       replaceEngine: true, allowRecoverableStreamEnd: true)
                return
            case .success:
                await captureDisrupted(code: .inputEnded, trigger: .worker, recover: true,
                                       replaceEngine: true, allowRecoverableStreamEnd: true)
                return
            default:
                break
            }
        }
        let error: any Error
        switch result {
        case .failure(let failure): error = failure
        case .success:
            do { try await remember(.inputEnded, trigger: .worker) }
            catch { failure = String(localized: "采集诊断未保存：\(error.localizedDescription)") }
            error = AudioCaptureError.notRunning
        }
        captureState.fail()
        interruptionHoldExpired = false
        cancelInterruptionHoldTimeout()
        await continuitySession.stop()
        do { try await finishAfterFailure(error, starting: false) }
        catch {
            cancelInterruptionHoldTimeout()
            await continuitySession.stop()
            failure = String(localized: "录音已停止：\(error.localizedDescription)")
            return
        }
        if deferredInterruptionResume == captureState.generation, !requiresStartTap,
           captureState.intent == .recording, captureState.activity == .interrupted {
            deferredInterruptionResume = nil
            await recoverCapture(generation: captureState.generation,
                                 recoverInterruptedSession: audioSession.microphoneGate.interruptionActive,
                                 preferImmediate: true)
            return
        }
        if captureState.activity != .recording {
            cancelInterruptionHoldTimeout()
            await continuitySession.stop()
        }
        failure = String(localized: "录音已停止：\(error.localizedDescription)")
    }

    private func startWatchdog(generation: UInt64) {
        let started = ProcessInfo.processInfo.systemUptime
        watchdog = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(5)) } catch { return }
                guard let self, self.captureState.generation == generation else { return }
                let now = ProcessInfo.processInfo.systemUptime
                let tap = self.engine.healthSnapshot
                if now - (tap.lastTapUptime ?? started) > 5 {
                    await self.captureDisrupted(code: .inputStalled, trigger: .watchdog, recover: true)
                    return
                }
                if now - (self.encoderProgressObservedAt ?? started) > 5 {
                    // A live tap with no consumer progress is an encoder/storage failure, not a microphone interruption.
                    await self.captureDisrupted(code: .encoderStalled, trigger: .watchdog, recover: false)
                    return
                }
            }
        }
    }

    func handleAudioEvent(_ event: WatchAudioEvent) async {
        switch event {
        case .interruptionBegan:
            captureRecovery.cancel()
            deferredInterruptionResume = nil
            audioInterruptionActive = true
            await captureDisrupted(code: .systemInterruption, trigger: .audioSession, recover: false,
                                   allowInputRouteChange: true)
        case .interruptionEnded(let shouldResume):
            audioInterruptionActive = false
            guard !requiresStartTap, captureState.intent == .recording, captureState.activity == .interrupted else { return }
            // The tap can begin finalization before this ordered notification reaches MainActor.
            // Keep the request even while diagnostic persistence is suspended before finalizing=true.
            if !interruptionHoldExpired {
                deferredInterruptionResume = captureState.generation
            }
            do { try await remember(.systemInterruption, trigger: .audioSession, shouldResume: shouldResume) }
            catch { failure = String(localized: "采集诊断未保存：\(error.localizedDescription)"); return }
            guard !interruptionHoldExpired else { return }
            // shouldResume is a playback hint, not the user's continuous-recording intent.
            // Only an ended interruption may get here; setActive still owns admission.
            if finalizing || startupFailureCleanup || startup != nil || worker != nil { return }
            deferredInterruptionResume = nil
            await recoverCapture(generation: captureState.generation, preferImmediate: true)
        case .routeChanged(let reason, let builtIn):
            // Activation/deactivation and headphone OUTPUT changes also emit notifications.
            // A still-valid built-in input must not cancel the first start or pause a live recording.
            guard !builtIn, !audioSession.microphoneGate.builtInMicrophoneSelected else { return }
            await captureDisrupted(code: .routeChanged, trigger: .audioSession, recover: true,
                                   routeChangeReason: reason, allowInputRouteChange: true)
        case .mediaServicesReset:
            audioInterruptionActive = false
            if finalizing {
                resetEngineAfterFinalization = true
                if !requiresStartTap, captureState.intent == .recording {
                    deferredInterruptionResume = captureState.generation
                }
                return
            }
            if !requiresStartTap, captureState.activity == .interrupted {
                await recoverCapture(generation: captureState.generation)
                return
            }
            guard captureState.intent == .recording else { engine = AudioCaptureEngine(); return }
            await captureDisrupted(code: .mediaServicesReset, trigger: .audioSession, recover: true,
                                   replaceEngine: true, allowInputRouteChange: true)
        }
    }

    private func captureDisrupted(code: CaptureDiagnosticCode, trigger: CaptureDiagnosticTrigger, recover: Bool,
                                  routeChangeReason: UInt? = nil, replaceEngine: Bool = false,
                                  allowInputRouteChange: Bool = false,
                                  allowRecoverableStreamEnd: Bool = false) async {
        guard captureState.intent == .recording, !finalizing,
              captureState.activity == .recording || captureState.activity == .starting else { return }
        let event = makeDiagnostic(code, trigger: trigger, routeChangeReason: routeChangeReason)
        captureState.interrupt()
        let generation = captureState.generation
        var firstError: (any Error)?
        do { try await saveDiagnostic(event) } catch { firstError = error }
        guard captureState.generation == generation, captureState.intent == .recording else { return }
        do {
            do {
                try await finishEpoch(reason: .interrupted,
                                      allowInputRouteChange: allowInputRouteChange,
                                      allowRecoverableStreamEnd: allowRecoverableStreamEnd)
            }
            catch { if firstError == nil { firstError = error } }
            if let firstError { throw firstError }
            if replaceEngine { engine = AudioCaptureEngine() }
            if code == .encoderStalled {
                cancelInterruptionHoldTimeout()
                await continuitySession.stop()
            } else {
                await armInterruptionHoldIfNeeded()
            }
            let deferred = deferredInterruptionResume == generation
            deferredInterruptionResume = nil
            if !interruptionHoldExpired, (recover || deferred), !audioInterruptionActive {
                await recoverCapture(generation: generation,
                                     recoverInterruptedSession: deferred && audioSession.microphoneGate.interruptionActive,
                                     preferImmediate: deferred)
            } else if !interruptionHoldExpired, !audioInterruptionActive {
                failure = code == .encoderStalled ? String(localized: "录音处理未能继续，已保留封口原音。请重试录音。") : String(localized: "录音已中断，请继续录音。")
            }
        } catch {
            deferredInterruptionResume = nil
            cancelInterruptionHoldTimeout()
            await continuitySession.stop()
            failure = String(localized: "录音中断：\(error.localizedDescription)")
        }
    }

    private func recoverCapture(generation: UInt64, recoverInterruptedSession: Bool = false,
                                preferImmediate: Bool = false) async {
        guard isInterruptedHoldEligible, captureState.generation == generation,
              !audioInterruptionActive, (recoverInterruptedSession || !audioSession.microphoneGate.interruptionActive),
              !finalizing, !startupFailureCleanup, startup == nil, worker == nil else { return }
        if shouldEnforceLowBatteryContinuityCutoff {
            await expireInterruptionHold(lowBattery: true)
            return
        }
        await captureRecovery.request(preferImmediate: preferImmediate) { [weak self] in
            guard let self, self.isInterruptedHoldEligible,
                  self.captureState.generation == generation,
                  !self.audioInterruptionActive, (recoverInterruptedSession || !self.audioSession.microphoneGate.interruptionActive),
                  !self.finalizing, !self.startupFailureCleanup, self.startup == nil, self.worker == nil else { return }
            if self.shouldEnforceLowBatteryContinuityCutoff {
                await self.expireInterruptionHold(lowBattery: true)
                return
            }
            if self.shouldActivateContinuitySession { await self.continuitySession.ensureActive() }
            guard self.isInterruptedHoldEligible,
                  self.captureState.generation == generation,
                  !self.audioInterruptionActive, (recoverInterruptedSession || !self.audioSession.microphoneGate.interruptionActive),
                  !self.finalizing, !self.startupFailureCleanup, self.startup == nil, self.worker == nil else { return }
            self.engine = AudioCaptureEngine()
            do {
                try await self.launchEpoch(resuming: true, trigger: .recovery,
                                           recoverInterruptedSession: recoverInterruptedSession)
            }
            catch is CancellationError {
                if !self.interruptionHoldExpired, recoverInterruptedSession, !self.requiresStartTap,
                   self.captureState.intent == .recording, self.captureState.activity == .interrupted,
                   self.audioSession.microphoneGate.interruptionActive {
                    self.failure = String(localized: "麦克风暂时被占用，稍后自动恢复。")
                    self.requestStatusPublication(force: true)
                    await self.armInterruptionHoldIfNeeded()
                    await self.recoverCapture(generation: self.captureState.generation, recoverInterruptedSession: true)
                }
                return
            }
            catch {
                self.failure = String(localized: "未能恢复手表麦克风：\(error.localizedDescription)")
                // Retry only the OS's explicit priority refusal, after normal epoch cleanup.
                // Storage, permission and encoder errors keep their original failure semantics.
                if !self.interruptionHoldExpired, WatchAudioSession.microphoneIsOccupied(error), !self.requiresStartTap,
                   self.captureState.intent == .recording, self.captureState.activity == .failed {
                    self.captureState.interrupt()
                    self.failure = String(localized: "麦克风暂时被占用，稍后自动恢复。")
                    self.requestStatusPublication(force: true)
                    await self.armInterruptionHoldIfNeeded()
                    await self.recoverCapture(generation: self.captureState.generation,
                                              recoverInterruptedSession: recoverInterruptedSession)
                } else {
                    self.cancelInterruptionHoldTimeout()
                    await self.continuitySession.stop()
                }
            }
        }
    }

    private func makeDiagnostic(_ code: CaptureDiagnosticCode, trigger: CaptureDiagnosticTrigger,
                                routeChangeReason: UInt? = nil, shouldResume: Bool? = nil,
                                safeError: CaptureDiagnosticSafeError? = nil) -> CaptureDiagnostic? {
        guard let sessionID else { return nil }
        diagnosticSequence += 1
        return CaptureDiagnostic(code: code, sessionID: sessionID, epochID: epochID,
            observedFrames: observedFrames, inputSampleRate: inputSampleRate,
            lastSampleUptime: observedSampleUptime,
            context: CaptureDiagnosticContext(runID: diagnosticRunID, sequence: diagnosticSequence,
                sourceBuild: sourceBuild, uptime: ProcessInfo.processInfo.systemUptime,
                intent: captureState.intent, activity: captureState.activity, generation: captureState.generation,
                trigger: trigger, routeChangeReason: routeChangeReason, shouldResume: shouldResume,
                builtInMicrophoneSelected: audioSession.microphoneGate.builtInMicrophoneSelected,
                tap: engine.healthSnapshot, encoderProgressObservedAtUptime: encoderProgressObservedAt,
                safeError: safeError))
    }

    private func saveDiagnostic(_ event: CaptureDiagnostic?) async throws {
        guard let event else { return }
        // Successful cleanup is history, not a replacement for the reason capture stopped.
        if event.code != .finalized { diagnostic = event }
        try await store.recordDiagnostic(event)
        requestStatusPublication(force: true)
    }

    private func saveDiagnostic(completing event: CaptureDiagnostic?, code: CaptureDiagnosticCode,
                                duration: TimeInterval, error: CaptureDiagnosticSafeError?) async throws {
        guard let event, let c = event.context else { return }
        let completed = CaptureDiagnostic(code: code, sessionID: event.sessionID, epochID: event.epochID,
            observedFrames: event.observedFrames, inputSampleRate: event.inputSampleRate,
            lastSampleUptime: event.lastSampleUptime,
            context: CaptureDiagnosticContext(runID: c.runID, sequence: c.sequence, sourceBuild: c.sourceBuild,
                uptime: c.uptime, intent: c.intent, activity: c.activity, generation: c.generation, trigger: c.trigger,
                builtInMicrophoneSelected: c.builtInMicrophoneSelected, tap: c.tap,
                encoderProgressObservedAtUptime: c.encoderProgressObservedAtUptime,
                finalizationDuration: duration, safeError: error))
        try await saveDiagnostic(completed)
    }

    private func remember(_ code: CaptureDiagnosticCode, trigger: CaptureDiagnosticTrigger = .user,
                          shouldResume: Bool? = nil, safeError: CaptureDiagnosticSafeError? = nil) async throws {
        try await saveDiagnostic(makeDiagnostic(code, trigger: trigger, shouldResume: shouldResume, safeError: safeError))
    }

    private func safeCaptureError(_ error: any Error, starting: Bool) -> CaptureDiagnosticSafeError {
        let family: CaptureDiagnosticErrorFamily
        if error is CaptureCapacityError { family = .capacity }
        else if let session = error as? WatchAudioSessionError {
            family = session == .permissionDenied ? .permission : .audioInput
        } else if error is AudioCaptureError { family = .audioInput }
        else { family = starting ? .audioSession : .encoder }
        return CaptureDiagnosticSafeError(error: error, family: family)
    }

    private func rememberFailure(_ error: any Error, starting: Bool) async throws {
        guard let sessionID else { return }
        engine.stop()
        if let capacityError = error as? CaptureCapacityError {
            if captureState.intent != .stopped { captureState.pause() }
            captureState.fail()
            captureRecovery.cancel()
            deferredInterruptionResume = nil
            inputLevel = 0
            let snapshot: CaptureCapacitySnapshot?
            if case .insufficient(let value) = capacityError { snapshot = value } else { snapshot = nil }
            let event = CaptureDiagnostic(code: snapshot == nil ? .capacityUnavailable : .lowSpace,
                sessionID: sessionID, epochID: epochID, observedFrames: observedFrames,
                inputSampleRate: inputSampleRate, lastSampleUptime: observedSampleUptime, capacity: snapshot,
                context: makeDiagnostic(snapshot == nil ? .capacityUnavailable : .lowSpace, trigger: .worker,
                                        safeError: safeCaptureError(error, starting: starting))?.context)
            diagnostic = event
            try await store.recordCapacityStop(event)
            requestStatusPublication(force: true)
        } else {
            let code: CaptureDiagnosticCode
            switch error {
            case AudioCaptureError.bufferOverflow: code = .inputOverflow
            case AudioCaptureError.discontinuousInput: code = .discontinuousInput
            default: code = starting ? .startupFailed : .writerFailed
            }
            try await remember(code, trigger: starting ? .engine : .worker, safeError: safeCaptureError(error, starting: starting))
        }
    }

    private func finishAfterFailure(_ error: any Error, starting: Bool) async throws {
        var firstFailure: (any Error)?
        do { try await rememberFailure(error, starting: starting) }
        catch { firstFailure = error }
        do { try await finishEpoch(reason: .failed) }
        catch { if firstFailure == nil { firstFailure = error } }
        if let firstFailure { throw firstFailure }
    }

    private func requestReconciliation(flushAudio: Bool = false) {
        flushAudioBatch = flushAudioBatch || flushAudio
        guard synchronizationTask == nil else { reconcileAgain = true; return }
        synchronizationTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.synchronizationTask = nil }
            await self.reconcile()
        }
    }

    private func reconcile() async {
        // The ledger is ready before historical audio validation. Its durable outbox can sync immediately.
        guard captureReady || connectivityGrant, !Task.isCancelled else { return }
        guard !reconciling else { reconcileAgain = true; return }
        let startingGrant = grantID
        if connectivityGrant { grantReconciliationAttempted = true }
        var checkedLocalWork = false
        reconciling = true
        defer {
            reconciling = false
            // Expiration can interrupt an actor call after it has created a durable outbox item.
            // A later grant must finish this local check even if no transport retry exists yet.
            if !checkedLocalWork { pendingLocalSyncWork = true }
            if connectivityGrant, grantID == startingGrant, checkedLocalWork { grantLocalWorkChecked = true }
            scheduleAutomaticRecovery()
            updateSynchronizationState()
        }
        repeat {
            reconcileAgain = false
            energyCounters.reconciliationPasses += 1
            checkedLocalWork = false
            do {
                var nextSyncFailure: String?
                if connectivityGrant, !captureReady, !interruptedEpochsRecovered {
                    _ = try await store.recoverInterruptedEpochs()
                    interruptedEpochsRecovered = true
                }
                let batch: ControlInboxBatch
                if connectivityGrant {
                    batch = grantControlsRemaining > 0 ? try controls.loadBackgroundPage(limit: grantControlsRemaining)
                        : ControlInboxBatch(messages: [], failures: [])
                    grantControlsRemaining -= batch.messages.count + batch.failures.count
                } else { batch = try controls.loadBackgroundPage(limit: 32) }
                if !batch.messages.isEmpty || !batch.failures.isEmpty { pendingLocalSyncWork = true }
                if batch.hasMore { reconcileAgain = true }
                if let issue = batch.failures.first { nextSyncFailure = String(localized: "收到的同步指令无法读取：\(issue)") }
                let pending = batch.messages.sorted { Self.controlPriority($0) < Self.controlPriority($1) }
                for control in pending {
                    guard !Task.isCancelled else { return }
                    guard grantID == startingGrant else { return }
                    do {
                        switch control {
                        case .receiverIdentity(let identity):
                            do { try await store.bindReceiver(deviceID: identity.receiverDeviceID, libraryInstanceID: identity.libraryInstanceID) }
                            catch RecordingError.receiverMismatch {
                                transport.cancelAudioBlockTransfer()
                                pendingReceiver = identity; pendingReceiverControl = control
                                phoneStatuses.expectReceiver(deviceID: identity.receiverDeviceID, libraryInstanceID: identity.libraryInstanceID)
                                continue
                            }
                            acceptPhoneStatus(deviceID: identity.receiverDeviceID, libraryInstanceID: identity.libraryInstanceID)
                            // The first identity must refresh cached status even when no recording timer is running.
                            statusDirty = true
                        case .receipt(let receipt):
                            guard try await store.boundReceiver() != nil, pendingReceiver == nil else { continue }
                            try await ingestReceivedReceipts([receipt])
                        case .receiptBatch(let batch):
                            guard try await store.boundReceiver() != nil, pendingReceiver == nil else { continue }
                            try await ingestReceivedReceipts(batch.items)
                        case .deleteSession(let deletion):
                            // Delayed legacy/foreign commands cannot inherit authority from a new binding.
                            guard deletion.libraryInstanceID != nil else {
                                reconciliationRequested = true
                                try controls.remove(control)
                                continue
                            }
                            do { try await applyDeletion(deletion) }
                            catch RecordingError.receiverMismatch { try controls.remove(control); continue }
                        case .reconcileResponse(let response):
                            guard try await store.boundReceiver() != nil, pendingReceiver == nil else { continue }
                            do {
                                let outcome = try await store.applyReconciliationResponse(response, pruneHistory: !connectivityGrant)
                                if !outcome.retryChunkIDs.isEmpty {
                                    transport.allowFileReplay(chunkIDs: outcome.retryChunkIDs)
                                }
                                for deletion in outcome.deletions { try await applyDeletion(deletion) }
                                for applied in outcome.receiptApplications {
                                    pendingAudioSubmissionTimes.removeValue(forKey: applied.receipt.chunkID)
                                    try transport.confirmFileDelivery(applied.receipt)
                                }
                                for chunkID in outcome.conflictingChunkIDs { pendingAudioSubmissionTimes.removeValue(forKey: chunkID) }
                                for chunkID in outcome.unavailableChunkIDs { pendingAudioSubmissionTimes.removeValue(forKey: chunkID) }
                                if !outcome.unconfirmedReceiptApplications.isEmpty {
                                    for applied in outcome.unconfirmedReceiptApplications {
                                        try transport.allowControlReplay(.receiptApplied(applied))
                                    }
                                    if let packed = try? ControlMessage.packReceiptsApplied(outcome.unconfirmedReceiptApplications) {
                                        try transport.allowControlReplay(packed)
                                    }
                                    controlCursors.removeValue(forKey: .receipt)
                                }
                                if !outcome.conflictingChunkIDs.isEmpty { nextSyncFailure = String(localized: "部分片段与手机资料冲突，手表原音已保留。") }
                                else if !outcome.unavailableChunkIDs.isEmpty { nextSyncFailure = String(localized: "对账发现部分原音已不可用，请在手机检查。") }
                            } catch RecordingReconciliationError.unknownRequest,
                                    RecordingReconciliationError.responseMismatch,
                                    RecordingError.missingChunk,
                                    RecordingError.deletedSession {
                                reconciliationRequested = true
                            }
                        case .receiptApplied, .receiptAppliedBatch, .deleteApplied, .epochEnded, .epochInterrupted, .captureMark, .reconcileRequest:
                            throw WatchRuntimeError.unexpectedControlMessage
                        }
                        try controls.remove(control)
                    } catch {
                        nextSyncFailure = String(localized: "收到的录音同步指令尚未完成：\(error.localizedDescription)")
                    }
                }
                // An old SDK transfer can outlive its durable receipt and an app restart.
                // Free those copies before admitting newer audio; never use status/transport success as proof.
                if transport.activation == .activated {
                    for envelope in try transport.outstandingFileEnvelopes() {
                        if let receipt = try await store.confirmedReceipt(chunkID: envelope.manifest.chunkID) {
                            try transport.confirmFileDelivery(receipt)
                        }
                    }
                    if !connectivityGrant || !grantLeaseChecked {
                        if connectivityGrant { grantLeaseChecked = true }
                        let maximumBytes: Int64 = connectivityGrant ? 1_048_576 : 64 * 1_048_576
                        let boundReceiver = try await store.boundReceiver()
                        let audioBlockRecoveryAvailable: Bool = {
                            guard !connectivityGrant,
                                  let receiver = boundReceiver, let status = phoneStatus,
                                  status.sourceDeviceID == receiver.deviceID,
                                  case .phone(let payload) = status.payload,
                                  payload.libraryInstanceID == receiver.libraryInstanceID else { return false }
                            return payload.audioBlockVersion == AudioBlock.version
                        }()
                        let interactiveFastPath = audioBlockRecoveryAvailable
                            && (presentationActive || statusBudget.isPeerViewing(now: ProcessInfo.processInfo.systemUptime))
                        let maxRetirements = connectivityGrant ? 1 : LinkSubmissionState.maximumOutstandingFiles
                        var retirements = 0
                        let candidates = try transport.stalledFileAttempts(
                            maximumValidationBytes: maximumBytes,
                            allowAudioBlockRecovery: audioBlockRecoveryAvailable,
                            allowInteractiveFastPath: interactiveFastPath)
                        for (attempt, envelope) in candidates {
                            let valid = try await store.originalAvailableForTransferRetry(envelope,
                                maximumValidationBytes: maximumBytes)
                            guard grantID == startingGrant else { return }
                            // Its SDK copy may be the last healthy copy. Keep it and inspect the next original.
                            guard valid else { continue }
                            try transport.retireStalledFileAttempt(
                                attempt,
                                allowAudioBlockRecovery: audioBlockRecoveryAvailable,
                                allowInteractiveFastPath: interactiveFastPath)
                            retirements += 1
                            if retirements == maxRetirements { break }
                        }
                    }
                }
                // A processed response can outlive a failed platform stop; its durable deletion remains pending.
                guard grantID == startingGrant else { return }
                if connectivityGrant {
                    // No archive-wide JSON decoding, hashing, historical pruning, or bulk file removal under a WC grant.
                    if !grantCleaned {
                        let cleaned = try await store.cleanupAcknowledgedChunks(limit: 1, pruneHistory: false)
                        if !cleaned.isEmpty { grantCleaned = true }
                    }
                    let pendingSummary = try await store.pendingByteSummary()
                    pendingChunkCount = pendingSummary.pendingChunkCount
                    pendingBytes = pendingSummary.pendingBytes
                } else {
                    for deletion in try await store.pendingDeletions() where deletion.libraryInstanceID != nil { try await applyDeletion(deletion) }
                    _ = try await store.cleanupAcknowledgedChunks()
                    let compactionUptime = ProcessInfo.processInfo.systemUptime
                    if archiveState == .ready, localBulkSyncTask == nil,
                       worker == nil, startup == nil, !finalizing,
                       captureState.activity != .recording, captureState.activity != .starting,
                       compactionUptime - lastStorageCompactionAt >= Self.storageCompactionInterval {
                        lastStorageCompactionAt = compactionUptime
                        if (try? await store.compactStorageIfNeeded()) == true {
                            fileCursorLoaded = false
                            fileCursor = 0
                            audioBlockCursor = 0
                            controlCursors.removeAll()
                            lastAdmittedAudioBatchPosition = nil
                        }
                    }
                    let summary = try await store.queueSummary(sessionID: sessionID)
                    if summary.pendingChunkCount < pendingChunkCount { resetAutomaticRecovery() }
                    pendingChunkCount = summary.pendingChunkCount
                    pendingDuration = summary.pendingDuration
                    pendingBytes = summary.pendingBytes
                    sealedSeconds = summary.sealedDuration
                    widgetHasQueueObservation = true
                }
                guard !Task.isCancelled else { return }
                let hasInboxPendingBefore = try controls.hasPending()
                let hasOtherControlsBefore = try await store.hasPendingControlMessages(afterSavedPositions: true, excludingReceipt: true)
                let hasReceiptControlsBefore = try await store.hasPendingReceiptControls(afterSavedPosition: true)
                hasUndeliveredLocalReceipts = try await store.hasPendingReceiptControls(afterSavedPosition: false)
                if !linkActivated || pendingReceiver != nil {
                    waitingForReceiptBatch = false
                    receiptBatchRetryDelay = nil
                }
                pendingLocalSyncWork = hasInboxPendingBefore || hasOtherControlsBefore || (hasReceiptControlsBefore && !waitingForReceiptBatch)
                checkedLocalWork = true
                guard grantID == startingGrant else { return }
                if linkActivated, pendingReceiver == nil, !connectivityGrant || !grantSubmitted {
                    if connectivityGrant { grantSubmitted = true }
                    if !connectivityGrant, transport.isReachable, phoneStatus == nil, pendingChunkCount > 0 {
                        transport.requestPeerStatus(viewing: false, passive: true)
                    }
                    // Single-channel discipline: launch Wi-Fi bulk sync BEFORE handing chunks to BLE
                    // WCSession.transferFile so both channels never race on the same chunks and cancel each other.
                    if !connectivityGrant {
                        startLocalBulkSyncIfPossible()
                    }
                    var fileSubmissionError: Error?
                    if localBulkSyncTask == nil {
                        do {
                            try await submitFileBatch(maximumScanned: connectivityGrant ? 32 : 512)
                        } catch {
                            fileSubmissionError = error
                        }
                    }
                    guard grantID == startingGrant else { return }
                    try await submitControlBatch(maximumCount: connectivityGrant ? 4 : LinkControlBudget.maximumCount)
                    guard grantID == startingGrant else { return }
                    let hasInboxPendingAfter = try controls.hasPending()
                    let hasOtherControlsAfter = try await store.hasPendingControlMessages(afterSavedPositions: true, excludingReceipt: true)
                    let hasReceiptControlsAfter = try await store.hasPendingReceiptControls(afterSavedPosition: true)
                    hasUndeliveredLocalReceipts = try await store.hasPendingReceiptControls(afterSavedPosition: false)
                    pendingLocalSyncWork = hasInboxPendingAfter || hasOtherControlsAfter || (hasReceiptControlsAfter && !waitingForReceiptBatch)
                    if !connectivityGrant, localBulkSyncTask == nil, !waitingForAudioBatch {
                        try await submitAudioBlockCopy()
                    }
                    if let fileSubmissionError { throw fileSubmissionError }
                }
                if pendingChunkCount == 0, !pendingLocalSyncWork, !transport.hasRetryableControls, !transport.hasRetryableFiles {
                    transportSyncFailure = nil
                }
                inboxSyncFailure = nextSyncFailure
                refreshSyncFailure()
                await publishStatus()
            } catch is CancellationError { return }
            catch {
                if connectivityGrant { grantStatusAttempted = true }
                inboxSyncFailure = String(localized: "录音同步未完成：\(error.localizedDescription)")
                refreshSyncFailure()
            }
        } while reconcileAgain && (!connectivityGrant || grantControlsRemaining > 0 || (linkActivated && (!grantSubmitted || !grantStatusAttempted))) && grantID == startingGrant
    }

    private func updateSynchronizationState() {
        queuedFileCount = transport.outstandingFileCount
            + (transport.hasActiveAudioBlockTransfer ? 1 : 0)
            + localSyncInFlightChunkIDs.count
        if pendingReceiver != nil { synchronizationState = .receiverConfirmation }
        else if !linkActivated || transport.peerState != .available { synchronizationState = .waitingForConnection }
        else if queuedFileCount > 0 { synchronizationState = .transferring }
        else if syncFailure != nil || transport.hasRetryableControls || transport.hasRetryableFiles { synchronizationState = .retrying }
        else if audioBatchRetryDelay != nil { synchronizationState = .waitingForBatch }
        else if pendingChunkCount > 0 { synchronizationState = hasActionableAudio ? .awaitingConfirmation : .retained }
        else { synchronizationState = .caughtUp }
    }

    private func ingestReceivedReceipts(_ receipts: [Receipt]) async throws {
        var appliedItems: [ReceiptApplied] = []
        for receipt in receipts {
            guard try await store.chunk(id: receipt.chunkID) != nil else { continue }
            do {
                let applied = try await store.applyReceipt(receipt)
                pendingAudioSubmissionTimes.removeValue(forKey: receipt.chunkID)
                invalidAudioBlockSources.remove(receipt.chunkID)
                try transport.confirmFileDelivery(applied.receipt)
                try transport.allowControlReplay(.receiptApplied(applied))
                appliedItems.append(applied)
            } catch RecordingError.receiptMismatch {
                reconciliationRequested = true
            } catch RecordingError.missingChunk, RecordingError.deletedSession, RecordingError.receiverMismatch {
                continue
            }
        }
        if !appliedItems.isEmpty {
            if let packed = try? ControlMessage.packReceiptsApplied(appliedItems) {
                try transport.allowControlReplay(packed)
            }
            controlCursors.removeValue(forKey: .receipt)
        }
    }

    private func submitControlBatch(maximumCount: Int = LinkControlBudget.maximumCount) async throws {
        waitingForReceiptBatch = false
        receiptBatchRetryDelay = nil
        guard maximumCount > 0 else { return }
        let startingGrant = grantID
        var budget = LinkControlBudget()
        let receiver = try await store.boundReceiver()
        var channelDeferred = false
        var sentInteractiveControl = false
        let admittedThrough = try await admitAudioBatch()
        let startingRound = try await store.reconciliationRoundIsComplete()
        let nowUptime = ProcessInfo.processInfo.systemUptime
        let interactive = presentationActive || statusBudget.isPeerViewing(now: nowUptime)
        let timing = WatchTransportPolicy.reconciliationTiming(
            interactive: interactive,
            baseGraceInterval: Self.reconciliationGraceInterval
        )
        let allPendingInFlightOnBLE = !interactive && transport.outstandingFileCount >= pendingChunkCount
        if hasAdmittedAudio, !allPendingInFlightOnBLE,
           timing.isDue(now: nowUptime, lastRoundAt: lastReconciliationRoundAt,
                        oldestSubmissionAt: pendingAudioSubmissionTimes.values.min()) {
            reconciliationRequested = true
            replayReconciliationRequest = true
            if !startingRound {
                lastReconciliationRoundAt = nowUptime
            }
        }
        // Only reconcile unresolved local chunks that have been admitted for transfer;
        // never re-audit already-removed history or race freshly submitted files before their receipt returns.
        let canStartOrContinueReconciliation = pendingChunkCount > 0
            && !waitingForAudioBatch
            && (!startingRound || reconciliationRequested)
        if canStartOrContinueReconciliation, let request = try await store.nextReconciliationRequest(
            sourceDeviceID: sourceDeviceID,
            beginNewRound: reconciliationRequested,
            through: admittedThrough) {
            guard grantID == startingGrant else { return }
            if startingRound {
                reconciliationRequested = false
                lastReconciliationRoundAt = nowUptime
            }
            let message = ControlMessage.reconcileRequest(request)
            if replayReconciliationRequest {
                try transport.allowControlReplay(message)
            }
            let routes = try transport.transferControlRoutes(
                message,
                allowInteractive: WatchTransportPolicy.shouldAllowInteractiveControl(interactive: interactive)
            )
            if routes.interactive == .submitted { sentInteractiveControl = true }
            if routes.background == .deferred && routes.interactive != .submitted && routes.interactive != .alreadySubmitted {
                channelDeferred = true
            } else {
                replayReconciliationRequest = false
                if routes.background == .submitted || routes.interactive == .submitted {
                    _ = try budget.include(message)
                }
            }
        } else if canStartOrContinueReconciliation && reconciliationRequested && !startingRound {
            // Skipping deleted tail rows can finish the old round without starting the requested fresh one.
            reconcileAgain = true
        } else {
            reconciliationRequested = false
        }
        guard !channelDeferred, budget.count < maximumCount else { return }
        let rewindDueRetries = transport.hasDueControlRetries
        if rewindDueRetries { controlCursors.removeAll() }
        let batteryState = WKInterfaceDevice.current().batteryState
        let isChargingOrFull = batteryState == .charging || batteryState == .full
        // Prioritize deletions and capture boundaries ahead of batched receipt acknowledgements.
        for kind in [RecordingControlKind.deletion, .capture, .receipt] {
            try Task.checkCancellation()
            let position: Int64
            if rewindDueRetries { position = 0 }
            else if let saved = controlCursors[kind] { position = saved }
            else { position = try await store.controlPosition(kind: kind) }
            if kind == .receipt {
                let entries = try await store.controlBatch(
                    kind: .receipt,
                    after: position,
                    limit: ReceiptBatchLimits.maximumItems)
                guard grantID == startingGrant else { return }
                if entries.isEmpty {
                    firstPendingReceiptAppliedAt = nil
                    continue
                }
                let appliedItems = entries.compactMap { entry -> ReceiptApplied? in
                    guard case .receiptApplied(let applied) = entry.message else { return nil }
                    return applied
                }
                guard !appliedItems.isEmpty, let lastSequence = entries.last?.sequence else { continue }
                let oldestPendingAt = firstPendingReceiptAppliedAt ?? nowUptime
                if firstPendingReceiptAppliedAt == nil { firstPendingReceiptAppliedAt = oldestPendingAt }
                let oldestAge = max(0, nowUptime - oldestPendingAt)
                if WatchTransportPolicy.shouldDeferReceiptAppliedBatch(
                    interactive: interactive,
                    connectivityGrant: connectivityGrant,
                    isChargingOrFull: isChargingOrFull,
                    isRecording: captureState.activity == .recording,
                    itemCount: appliedItems.count,
                    oldestAge: oldestAge
                ) {
                    waitingForReceiptBatch = true
                    receiptBatchRetryDelay = max(1, (300 - oldestAge).rounded(.up))
                    continue
                }
                let allowInteractive = WatchTransportPolicy.shouldAllowInteractiveReceiptBatch(
                    interactive: interactive,
                    connectivityGrant: connectivityGrant,
                    isReachable: transport.isReachable
                ) && !sentInteractiveControl && transport.interactiveOutstandingControlCount == 0
                if !allowInteractive, transport.outstandingControlBytes > 6 * 1024 {
                    continue
                }
                let packed = try ControlMessage.packReceiptsApplied(appliedItems)
                let routes = try transport.transferControlRoutes(packed, allowInteractive: allowInteractive)
                if routes.interactive == .submitted { sentInteractiveControl = true }
                if routes.interactive == .submitted || routes.interactive == .alreadySubmitted, let receiver {
                    controlReceivers[packed.messageID] = receiver
                }
                if routes.background == .deferred && routes.interactive != .submitted && routes.interactive != .alreadySubmitted {
                    channelDeferred = true
                    break
                }
                let accepted = routes.background == .submitted || routes.interactive == .submitted
                    || routes.background == .alreadySubmitted || routes.interactive == .alreadySubmitted
                guard accepted else { continue }
                controlCursors[.receipt] = lastSequence
                try await store.saveControlPosition(lastSequence, kind: .receipt)
                if routes.background == .submitted || routes.interactive == .submitted {
                    firstPendingReceiptAppliedAt = nil
                    if !connectivityGrant, entries.count == ReceiptBatchLimits.maximumItems {
                        reconcileAgain = true
                    }
                    guard try budget.include(packed) else { break }
                }
                continue
            }
            let count = connectivityGrant ? 1 : min(8, maximumCount - budget.count)
            guard count > 0 else { break }
            let entries = try await store.controlBatch(kind: kind, after: position, limit: count)
            guard grantID == startingGrant else { return }
            if entries.isEmpty {
                continue
            }
            var nextCursor = position
            var submittedInKind = false
            var exhaustedEntries = true
            for entry in entries {
                guard grantID == startingGrant else { return }
                let routes = try transport.transferControlRoutes(entry.message, allowInteractive: true)
                if routes.interactive == .submitted { sentInteractiveControl = true }
                if routes.interactive == .submitted || routes.interactive == .alreadySubmitted, let receiver {
                    controlReceivers[entry.message.messageID] = receiver
                }
                if routes.background == .deferred && routes.interactive != .submitted && routes.interactive != .alreadySubmitted {
                    channelDeferred = true
                    exhaustedEntries = false
                    break
                }
                if routes.background == .submitted || routes.interactive == .submitted {
                    guard try budget.include(entry.message) else {
                        exhaustedEntries = false
                        break
                    }
                    submittedInKind = true
                }
                nextCursor = entry.sequence
            }
            if nextCursor != position {
                controlCursors[kind] = nextCursor
                try await store.saveControlPosition(nextCursor, kind: kind)
            }
            if channelDeferred { break }
            if !connectivityGrant, entries.count == count, exhaustedEntries, submittedInKind {
                reconcileAgain = true
            }
        }
    }

    private func admitAudioBatch() async throws -> Int64 {
        let batteryState = WKInterfaceDevice.current().batteryState
        let isChargingOrFull = batteryState == .charging || batteryState == .full
        let interactive = presentationActive || statusBudget.isPeerViewing(now: ProcessInfo.processInfo.systemUptime)
        // Unattended background recording on battery keeps the 5-minute batching window intact
        // instead of waking Bluetooth every 60s merely because the paired iPhone is reachable.
        let interactiveFlush = !connectivityGrant && (interactive || isChargingOrFull)
        let flush = flushAudioBatch || interactiveFlush
        flushAudioBatch = false
        do {
            let end = try await store.audioTransferBatchEnd(force: flush)
            let previous = lastAdmittedAudioBatchPosition
            lastAdmittedAudioBatchPosition = end
            let ready = try await store.pendingChunkBatch(after: 0, through: end, limit: 1)
            if ready.isEmpty {
                // Every admitted chunk is confirmed or removed; clear any lingering submission timestamps
                // so the next admitted batch receives a full grace window even if a newer chunk sealed first.
                pendingAudioSubmissionTimes.removeAll()
            } else if let previous, end > previous {
                let now = ProcessInfo.processInfo.systemUptime
                for entry in try await store.pendingChunkPage(after: previous, through: end, limit: connectivityGrant ? 16 : 64) {
                    let id = entry.chunk.envelope.manifest.chunkID
                    if pendingAudioSubmissionTimes[id] == nil {
                        pendingAudioSubmissionTimes[id] = now
                    }
                }
            }
            let delay = pendingChunkCount > 0 && ready.isEmpty ? try await store.nextAudioBatchDelay() : nil
            hasAdmittedAudio = pendingChunkCount > 0 && !ready.isEmpty
            audioBatchRetryDelay = delay
            hasActionableAudio = hasAdmittedAudio || delay != nil
            // A retained conflict can count as pending but cannot enter an audio transfer batch.
            waitingForAudioBatch = pendingChunkCount > 0 && !hasAdmittedAudio
            return end
        }
        catch { flushAudioBatch = flushAudioBatch || flush; throw error }
    }

    private func submitFileBatch(maximumScanned: Int = 512) async throws {
        let startingGrant = grantID
        let admittedThrough = try await admitAudioBatch()
        if !fileCursorLoaded {
            fileCursor = try await store.fileTransferPosition()
            fileCursorLoaded = true
        }
        try transport.refreshFileQueue()
        guard !transport.isFileChannelCoolingDown, transport.canAdmitMoreFiles else { return }
        let pageSize = connectivityGrant ? 16 : 32
        let startingCursor = fileCursor
        guard let outcome = try await scanFileBatch(
            after: startingCursor,
            maximumScanned: maximumScanned,
            pageSize: pageSize,
            hasDueRetries: {
                let due = transport.hasDueFileRetries || needsPostActivationWrap
                needsPostActivationWrap = false
                return due
            },
            sequenceOf: \.sequence,
            loadPage: { cursor in
                let entries = try await store.pendingChunkPage(after: cursor, through: admittedThrough, limit: pageSize)
                return grantID == startingGrant ? entries : nil
            },
            submit: { [self] entry in
                guard self.grantID == startingGrant else { return nil }
                let id = entry.chunk.envelope.manifest.chunkID
                if self.transport.activeAudioBlockChunk == id || self.localSyncInFlightChunkIDs.contains(id) {
                    return .alreadySubmitted
                }
                let result = try self.transport.transferFileResult(
                    at: entry.chunk.audioURL,
                    envelope: entry.chunk.envelope,
                    refreshQueue: false)
                if result == .submitted {
                    self.noteFreshAudioSubmission(chunkID: id)
                }
                return result
            }
        ) else { return }
        fileCursor = outcome.cursor
        if fileCursor != startingCursor {
            try await store.saveFileTransferPosition(fileCursor)
        }
        if outcome.scanned == maximumScanned, !outcome.deferred,
           outcome.submittedAny || (!outcome.wrapped && transport.outstandingFileCount < LinkSubmissionState.bulkMaximumOutstandingFiles) {
            reconcileAgain = true
        }
    }

    private func submitAudioBlockCopy() async throws {
        guard localBulkSyncTask == nil,
              localSyncInFlightChunkIDs.isEmpty,
              transport.canTransferAudioBlocks,
              let receiver = try await store.boundReceiver(),
              let status = phoneStatus, status.sourceDeviceID == receiver.deviceID,
              case .phone(let payload) = status.payload, payload.libraryInstanceID == receiver.libraryInstanceID,
              payload.audioBlockVersion == AudioBlock.version else { return }
        var orderedCandidates: [(id: UUID, sequence: Int64?)] = []
        var seen = Set<UUID>()
        func appendCandidate(_ id: UUID, sequence: Int64? = nil) {
            if !invalidAudioBlockSources.contains(id), seen.insert(id).inserted {
                orderedCandidates.append((id, sequence))
            }
        }
        if let resumable = transport.resumableAudioBlockChunk {
            appendCandidate(resumable)
        }
        // Only rescue chunks whose background transferFile actually stalled (never race freshly queued files).
        for id in try transport.audioBlockRecoveryCandidates() {
            appendCandidate(id)
        }
        if orderedCandidates.count < LinkSubmissionState.maximumOutstandingFiles {
            let admittedThrough = try await admitAudioBatch()
            var cursor = audioBlockCursor
            var wrapped = cursor == 0
            var pages = 0
            let pageSize = 32
            while pages < 8, orderedCandidates.count < LinkSubmissionState.maximumOutstandingFiles {
                pages += 1
                let batch = try await store.pendingChunkPage(
                    after: cursor,
                    through: admittedThrough,
                    limit: pageSize)
                if batch.isEmpty {
                    if !wrapped {
                        cursor = 0
                        wrapped = true
                        continue
                    }
                    break
                }
                for entry in batch {
                    cursor = entry.sequence
                    let id = entry.chunk.envelope.manifest.chunkID
                    guard !localSyncInFlightChunkIDs.contains(id),
                          !invalidAudioBlockSources.contains(id) else { continue }
                    if !transport.hasOutstandingFileTransfer(chunkID: id) && !transport.isAwaitingFileReceipt(chunkID: id) {
                        appendCandidate(id, sequence: entry.sequence)
                    }
                    if orderedCandidates.count >= LinkSubmissionState.maximumOutstandingFiles { break }
                }
                if batch.count < pageSize {
                    if !wrapped, orderedCandidates.isEmpty {
                        cursor = 0
                        wrapped = true
                        continue
                    }
                    break
                }
            }
        }
        for candidate in orderedCandidates {
            guard let chunk = try await store.chunk(id: candidate.id), chunk.state == .ready else { continue }
            guard try await store.originalAvailableForTransferRetry(
                chunk.envelope,
                maximumValidationBytes: AudioBlock.maximumFileBytes) else {
                invalidAudioBlockSources.insert(candidate.id)
                continue
            }
            if try transport.transferAudioBlocks(at: chunk.audioURL, envelope: chunk.envelope,
                receiverDeviceID: receiver.deviceID, libraryInstanceID: receiver.libraryInstanceID,
                binaryFraming: payload.binaryAudioBlocks == true) {
                noteFreshAudioSubmission(chunkID: candidate.id)
                if let sequence = candidate.sequence { audioBlockCursor = sequence }
                return
            }
        }
    }

    /// Track per-chunk submission uptime so confirmed older chunks immediately release the
    /// 90-second reconciliation grace anchor for newer chunks without starving lost receipts.
    private func noteFreshAudioSubmission(chunkID: UUID) {
        pendingAudioSubmissionTimes[chunkID] = ProcessInfo.processInfo.systemUptime
    }

    private func shouldTriggerLocalBulkSync() -> Bool {
        guard !connectivityGrant,
              pendingReceiver == nil,
              localBulkSyncTask == nil,
              ProcessInfo.processInfo.systemUptime >= localSyncRetryAt,
              let status = phoneStatus,
              case .phone(let payload) = status.payload,
              payload.localSync != nil else {
            return false
        }
        let interactive = presentationActive || statusBudget.isPeerViewing(now: ProcessInfo.processInfo.systemUptime)
        return WatchTransportPolicy.shouldTriggerLocalBulkSync(
            interactive: interactive,
            pendingChunkCount: pendingChunkCount,
            outstandingBLEFileCount: transport.outstandingFileCount,
            invalidLocalSyncChunkCount: invalidAudioBlockSources.count,
            phonePendingReceiptCount: payload.pendingReceiptCount,
            hasLocalPendingReceipts: hasUndeliveredLocalReceipts
        )
    }

    private func startLocalBulkSyncIfPossible() {
        guard shouldTriggerLocalBulkSync(),
              let status = phoneStatus,
              case .phone(let payload) = status.payload,
              let endpoint = payload.localSync else {
            return
        }
        let expectedDeviceID = status.sourceDeviceID
        localBulkSyncTask = Task { @MainActor [weak self] in
            guard let self else { return }
            var needsReconcileFollowUp = false
            defer {
                self.localSyncInFlightChunkIDs.removeAll()
                self.localBulkSyncTask = nil
                self.updateSynchronizationState()
                if needsReconcileFollowUp {
                    self.requestReconciliation()
                }
            }
            needsReconcileFollowUp = await self.runLocalBulkSync(
                endpoint: endpoint,
                expectedDeviceID: expectedDeviceID,
                expectedLibraryID: payload.libraryInstanceID
            )
        }
    }

    private func runLocalBulkSync(
        endpoint: LocalSyncEndpoint,
        expectedDeviceID: UUID,
        expectedLibraryID: UUID
    ) async -> Bool {
        let client = localSyncClient
        // Always release requiredInterfaceType=.wifi sockets when bulk sync ends so watchOS powers down Wi-Fi.
        defer { client.closeConnections() }
        guard let bound = try? await store.boundReceiver(),
              bound.deviceID == expectedDeviceID,
              bound.libraryInstanceID == expectedLibraryID else {
            localSyncRetryAt = ProcessInfo.processInfo.systemUptime + localSyncBackoff.nextDelay()
            return pendingChunkCount > 0 || pendingLocalSyncWork
        }
        do {
            guard try await store.hasLocalSyncPayload(excluding: invalidAudioBlockSources) else {
                localSyncRetryAt = ProcessInfo.processInfo.systemUptime + localSyncBackoff.nextDelay()
                return pendingChunkCount > 0 || pendingLocalSyncWork
            }
        } catch is CancellationError { return false }
        catch {
            // A failed preflight must still let the sender try audio and receipts independently.
            logger.error("Local sync queue check failed: \(error.localizedDescription, privacy: .private)")
        }
        guard !Task.isCancelled, !connectivityGrant, pendingReceiver == nil else { return false }
        guard let route = await client.probe(
            endpoint: endpoint,
            expectedReceiverDeviceID: expectedDeviceID,
            expectedLibraryInstanceID: expectedLibraryID
        ) else {
            localSyncRetryAt = ProcessInfo.processInfo.systemUptime + localSyncBackoff.nextDelay()
            if pendingChunkCount > 0, transport.isReachable {
                transport.requestPeerStatus(viewing: false, passive: true)
            }
            return pendingChunkCount > 0 || pendingLocalSyncWork
        }
        logger.notice("Local bulk sync connected via \(route.transport.rawValue, privacy: .public)")
        localSyncRetryAt = 0
        localSyncBackoff.reset()
        var cursor: Int64 = 0
        var encounteredNetworkError = false

        // Reconcile metadata first so chunks already stored on the phone clear without re-uploading audio.
        await reconcileLocalBulk(route: route, receiver: bound, networkFailed: &encounteredNetworkError)

        while !encounteredNetworkError, !Task.isCancelled, !connectivityGrant, pendingReceiver == nil {
            let admittedThrough: Int64
            do {
                admittedThrough = try await store.audioTransferBatchEnd(force: true)
            } catch {
                break
            }
            let page: [RecordingChunkEntry]
            do {
                page = try await store.pendingChunkPage(after: cursor, through: admittedThrough, limit: 16)
            } catch {
                break
            }
            guard let last = page.last else { break }
            cursor = last.sequence
            await uploadLocalBulkPage(page, route: route, receiver: bound, networkFailed: &encounteredNetworkError)
            if encounteredNetworkError { break }
        }

        if !encounteredNetworkError, !Task.isCancelled {
            await flushLocalReceiptsApplied(route: route, receiver: bound)
        }
        if encounteredNetworkError {
            localSyncRetryAt = ProcessInfo.processInfo.systemUptime + localSyncBackoff.nextDelay()
        }
        return true
    }

    private func reconcileLocalBulk(
        route: LocalSyncRoute,
        receiver: (deviceID: UUID, libraryInstanceID: UUID),
        networkFailed: inout Bool
    ) async {
        guard pendingChunkCount > 0 else { return }
        let client = localSyncClient
        guard let admittedThrough = try? await store.audioTransferBatchEnd(force: true) else { return }
        var beginFreshRound = true
        var reconciledAny = false
        for _ in 0..<256 {
            guard !Task.isCancelled, !connectivityGrant, pendingReceiver == nil else { break }
            let request: ReconcileRequest?
            do {
                request = try await store.nextReconciliationRequest(
                    sourceDeviceID: sourceDeviceID,
                    beginNewRound: beginFreshRound,
                    through: admittedThrough)
                beginFreshRound = false
            } catch {
                break
            }
            guard let request else { break }
            let response: ReconcileResponse
            do {
                response = try await client.reconcile(route: route, request: request)
            } catch LocalSyncError.rejected {
                // Older phone builds without /v1/reconcile fall back cleanly to chunk upload.
                return
            } catch {
                networkFailed = true
                return
            }
            do {
                let outcome = try await store.applyReconciliationResponse(response)
                if !outcome.retryChunkIDs.isEmpty {
                    transport.allowFileReplay(chunkIDs: outcome.retryChunkIDs)
                }
                for deletion in outcome.deletions { try? await applyDeletion(deletion) }
                for applied in outcome.receiptApplications {
                    pendingAudioSubmissionTimes.removeValue(forKey: applied.receipt.chunkID)
                    invalidAudioBlockSources.remove(applied.receipt.chunkID)
                    try? transport.confirmFileDelivery(applied.receipt)
                }
                for chunkID in outcome.conflictingChunkIDs { pendingAudioSubmissionTimes.removeValue(forKey: chunkID) }
                for chunkID in outcome.unavailableChunkIDs { pendingAudioSubmissionTimes.removeValue(forKey: chunkID) }
                if !outcome.receiptApplications.isEmpty {
                    reconciledAny = true
                    if (try? await client.sendReceiptsApplied(route: route, items: outcome.receiptApplications)) != nil {
                        for item in outcome.receiptApplications {
                            try? await store.markControlPreserved(
                                .receiptApplied(item),
                                receiverDeviceID: receiver.deviceID,
                                libraryInstanceID: receiver.libraryInstanceID)
                        }
                        firstPendingReceiptAppliedAt = nil
                    }
                }
                if outcome.ignored { break }
            } catch {
                reconciliationRequested = true
                break
            }
        }
        if reconciledAny {
            _ = try? await store.cleanupAcknowledgedChunks()
            if let summary = try? await store.queueSummary(sessionID: sessionID) {
                if summary.pendingChunkCount < pendingChunkCount { resetAutomaticRecovery() }
                pendingChunkCount = summary.pendingChunkCount
                pendingDuration = summary.pendingDuration
                pendingBytes = summary.pendingBytes
                sealedSeconds = summary.sealedDuration
                widgetHasQueueObservation = true
                statusDirty = true
                requestStatusPublication()
            }
        }
    }

    private func uploadLocalBulkPage(
        _ page: [RecordingChunkEntry],
        route: LocalSyncRoute,
        receiver: (deviceID: UUID, libraryInstanceID: UUID),
        networkFailed: inout Bool
    ) async {
        let client = localSyncClient
        var appliedItems: [ReceiptApplied] = []
        for entry in page {
            guard !Task.isCancelled, !connectivityGrant, pendingReceiver == nil else { break }
            let chunk = entry.chunk
            let chunkID = chunk.envelope.manifest.chunkID
            guard !invalidAudioBlockSources.contains(chunkID) else { continue }

            // Reserve only the active upload. Other files can use WatchConnectivity.
            localSyncInFlightChunkIDs.insert(chunkID)
            updateSynchronizationState()
            defer { localSyncInFlightChunkIDs.remove(chunkID) }
            let receipt: Receipt
            do {
                receipt = try await client.uploadChunk(route: route, envelope: chunk.envelope, audioURL: chunk.audioURL)
            } catch LocalSyncError.invalidSource {
                invalidAudioBlockSources.insert(chunkID)
                _ = try? await store.originalAvailableForTransferRetry(chunk.envelope, maximumValidationBytes: Int64.max)
                continue
            } catch {
                networkFailed = true
                break
            }
            do {
                let applied = try await store.applyReceipt(receipt)
                pendingAudioSubmissionTimes.removeValue(forKey: chunkID)
                invalidAudioBlockSources.remove(chunkID)
                try? transport.confirmFileDelivery(applied.receipt)
                appliedItems.append(applied)
            } catch {
                reconciliationRequested = true
            }
        }
        updateSynchronizationState()

        if !appliedItems.isEmpty {
            if !networkFailed, !Task.isCancelled, !connectivityGrant,
               (try? await client.sendReceiptsApplied(route: route, items: appliedItems)) != nil {
                for item in appliedItems {
                    try? await store.markControlPreserved(
                        .receiptApplied(item),
                        receiverDeviceID: receiver.deviceID,
                        libraryInstanceID: receiver.libraryInstanceID)
                }
                firstPendingReceiptAppliedAt = nil
            }
            _ = try? await store.cleanupAcknowledgedChunks()
            if let summary = try? await store.queueSummary(sessionID: sessionID) {
                if summary.pendingChunkCount < pendingChunkCount { resetAutomaticRecovery() }
                pendingChunkCount = summary.pendingChunkCount
                pendingDuration = summary.pendingDuration
                pendingBytes = summary.pendingBytes
                sealedSeconds = summary.sealedDuration
                widgetHasQueueObservation = true
                statusDirty = true
                requestStatusPublication()
            }
        }
    }

    private func flushLocalReceiptsApplied(
        route: LocalSyncRoute,
        receiver: (deviceID: UUID, libraryInstanceID: UUID)
    ) async {
        let client = localSyncClient
        var cursor: Int64 = 0
        for _ in 0..<128 {
            guard !Task.isCancelled else { return }
            guard let entries = try? await store.controlBatch(kind: .receipt, after: cursor, limit: 32),
                  !entries.isEmpty else {
                return
            }
            var batch: [ReceiptApplied] = []
            for entry in entries {
                cursor = entry.sequence
                if case .receiptApplied(let applied) = entry.message {
                    batch.append(applied)
                }
            }
            guard !batch.isEmpty else { continue }
            guard (try? await client.sendReceiptsApplied(route: route, items: batch)) != nil else {
                return
            }
            for item in batch {
                try? await store.markControlPreserved(
                    .receiptApplied(item),
                    receiverDeviceID: receiver.deviceID,
                    libraryInstanceID: receiver.libraryInstanceID)
            }
            firstPendingReceiptAppliedAt = nil
        }
    }

    /// Replaceable observations cannot backpressure the encoder or diagnostic persistence.
    private func requestStatusPublication(force: Bool = false) {
        guard !connectivityGrant else { return }
        publishWidgetStatus() // Local complications must remain independent of phone delivery/backoff.
        if publishingStatus {
            if force { statusPublicationRequested = true }
            return
        }
        queuedStatusForce = queuedStatusForce || force
        guard captureReady, linkActivated,
              statusBudget.isDue(now: ProcessInfo.processInfo.systemUptime, urgent: queuedStatusForce || statusDirty),
              statusPublicationTask == nil else { return }
        statusPublicationTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.statusPublicationTask = nil }
            repeat {
                let force = self.queuedStatusForce
                self.queuedStatusForce = false
                await self.publishStatus(force: force)
            } while self.queuedStatusForce && !Task.isCancelled
        }
    }

    private func publishStatus(force: Bool = false) async {
        if connectivityGrant { guard !grantStatusAttempted else { return } }
        else { publishWidgetStatus() }
        let now = ProcessInfo.processInfo.systemUptime
        guard captureReady || connectivityGrant, linkActivated else { return }
        if publishingStatus {
            if force || connectivityGrant { statusPublicationRequested = true }
            return
        }
        statusDirty = statusDirty || force
        guard statusBudget.isDue(now: now, urgent: connectivityGrant || statusDirty) else {
            if connectivityGrant { grantStatusAttempted = true }
            return
        }
        publishingStatus = true
        defer { publishingStatus = false }
        var currentForce = force
        repeat {
            let loopUptime = ProcessInfo.processInfo.systemUptime
            let shouldRefresh = currentForce || statusDirty || connectivityGrant
                || statusBudget.isPeerViewing(now: loopUptime) || statusPublicationRequested
            currentForce = false
            statusPublicationRequested = false
            statusDirty = false
            if !shouldRefresh, !presentationActive, epochID != nil,
               let previous = lastPublishedStatusSnapshot,
               case .watch(let prevStatus) = previous.payload,
               prevStatus.sessionID == sessionID,
               prevStatus.epochID == epochID,
               prevStatus.activity == observedCaptureActivity,
               (waitingForAudioBatch || (prevStatus.pendingChunkCount == pendingChunkCount && prevStatus.pendingBytes == pendingBytes)),
               prevStatus.batteryState == Self.currentWatchBatteryStateString(),
               loopUptime - lastPassiveRecordingStatusAt < 300 {
                statusBudget.beganAttempt(now: loopUptime)
                statusBudget.succeeded()
                continue
            }
            statusBudget.beganAttempt(now: loopUptime)
            do {
                let startingGrant = grantID
                let bindingGeneration = statusBindingGeneration
                if connectivityGrant { grantStatusAttempted = true }
                let snapshot = try await statusSnapshot(refreshObservation: shouldRefresh || epochID != nil)
                guard startingGrant == grantID, !Task.isCancelled else { return }
                if !shouldRefresh, snapshot == lastPublishedStatusSnapshot {
                    statusBudget.succeeded()
                    continue
                }
                energyCounters.statusPublications += 1
                try await statusPublisher(snapshot)
                lastPublishedStatusSnapshot = snapshot
                if epochID != nil { lastPassiveRecordingStatusAt = loopUptime }
                if connectivityGrant, startingGrant == grantID, bindingGeneration == statusBindingGeneration { grantStatusPublished = true }
                statusBudget.succeeded()
            } catch {
                statusDirty = true
                statusBudget.failed(now: ProcessInfo.processInfo.systemUptime)
                let failure = TransportFailure(error)
                if !WatchConnectivityTransport.isTransientChannelFailure(failure) {
                    transportSyncFailure = String(localized: "状态摘要尚未同步：\(error.localizedDescription)")
                    refreshSyncFailure()
                }
                scheduleAutomaticRecovery()
            }
        } while statusPublicationRequested && statusBudget.isDue(now: ProcessInfo.processInfo.systemUptime, urgent: true) && (!connectivityGrant || !grantStatusAttempted) && linkActivated && !Task.isCancelled
    }

    func requestedStatusSnapshot(viewing: Bool = false) async throws -> StatusSnapshot {
        energyCounters.statusRequests += 1
        let beganViewing = statusBudget.peerRequestedStatus(now: ProcessInfo.processInfo.systemUptime, viewing: viewing)
        if beganViewing || (viewing && waitingForAudioBatch) {
            requestReconciliation(flushAudio: true)
        }
        return try await statusSnapshot(refreshObservation: true)
    }

    func statusSnapshot(refreshObservation: Bool = true) async throws -> StatusSnapshot {
        if !captureReady { return try await store.coldStatus(sourceDeviceID: sourceDeviceID, sourceBuild: sourceBuild) }
        let receiver = try await store.boundReceiver()
        let sampledAtUptime = ProcessInfo.processInfo.systemUptime
        let sampleUptime = observedSampleUptime
        let sampled = epochID != nil && sampleUptime != nil
        let device = WKInterfaceDevice.current()
        if !device.isBatteryMonitoringEnabled { device.isBatteryMonitoringEnabled = true }
        let rawBattery = device.batteryLevel
        let batteryLevel: Double? = rawBattery >= 0 ? min(1.0, Double(rawBattery)) : nil
        let batteryState = Self.currentWatchBatteryStateString(device.batteryState)
        let lowPowerMode = ProcessInfo.processInfo.isLowPowerModeEnabled
        let thermalState = min(3, max(0, ProcessInfo.processInfo.thermalState.rawValue))
        let freeStorageBytes = Self.currentWatchFreeStorageBytes(near: encoderDirectory)
        let payload = try WatchCaptureStatus(receiverLibraryInstanceID: receiver?.libraryInstanceID,
            sessionID: sessionID, epochID: epochID, activity: observedCaptureActivity,
            capturedDuration: sessionID == nil ? 0 : max(elapsedSeconds, sealedSeconds),
            sealedDuration: sessionID == nil ? 0 : sealedSeconds, pendingChunkCount: pendingChunkCount, pendingBytes: pendingBytes,
            lastSampleFrame: sampled ? observedFrames : nil, timebaseHz: sampled ? 16_000 : nil,
            lastSampleAge: sampled ? sampleUptime.map { max(0, sampledAtUptime - $0) } : nil,
            audioBatchVersion: 1,
            batteryLevel: batteryLevel, batteryState: batteryState,
            lowPowerMode: lowPowerMode, thermalState: thermalState,
            freeStorageBytes: freeStorageBytes)
        return try await store.saveStatus(sourceDeviceID: sourceDeviceID, sourceBuild: sourceBuild, payload: payload,
            refreshObservation: refreshObservation)
    }

    private static func currentWatchBatteryStateString(_ state: WKInterfaceDeviceBatteryState = WKInterfaceDevice.current().batteryState) -> String {
        switch state {
        case .unknown: return "unknown"
        case .unplugged: return "unplugged"
        case .charging: return "charging"
        case .full: return "full"
        @unknown default: return "unknown"
        }
    }

    private static func currentWatchFreeStorageBytes(near url: URL) -> Int64? {
        let probeURL = FileManager.default.fileExists(atPath: url.path) ? url : URL(fileURLWithPath: NSHomeDirectory(), isDirectory: true)
        if let available = try? probeURL.resourceValues(forKeys: [.volumeAvailableCapacityKey]).volumeAvailableCapacity, available >= 0 {
            return Int64(available)
        }
        if let attrs = try? FileManager.default.attributesOfFileSystem(forPath: probeURL.path),
           let free = attrs[.systemFreeSize] as? NSNumber, free.int64Value >= 0 {
            return free.int64Value
        }
        return nil
    }

    private var observedCaptureActivity: WatchCaptureActivity {
        if !captureReady { return archiveState == .failed ? .failed : .preparing }
        if sessionID == nil { return .idle }
        if requiresStartTap, epochID == nil, captureState.activity == .interrupted { return .idle }
        return switch captureState.activity {
            case .idle: .idle
            case .starting: .preparing
            case .recording: .recording
            case .interrupted: .interrupted
            case .stopped: captureState.intent == .paused ? .paused : .stopped
            case .failed: .failed
        }
    }

    private func publishWidgetStatus() {
        guard let widgetPublisher else { return }
        let uptime = ProcessInfo.processInfo.systemUptime, date = Date()
        let sampleAt = epochID == nil ? nil : observedSampleUptime.map { date.addingTimeInterval(-max(0, uptime - $0)) }
        let snapshot = WatchWidgetSnapshot(runtimeID: diagnosticRunID, generation: captureState.generation,
            observedAt: date, sessionID: sessionID, activity: observedCaptureActivity,
            capturedDuration: sessionID == nil ? 0 : max(elapsedSeconds, sealedSeconds),
            pendingChunkCount: widgetHasQueueObservation ? pendingChunkCount : nil,
            lastSampleAt: sampleAt, revision: widgetRevision + 1)
        // Heartbeats reuse capture callbacks; no widget timer, waveform, or phone connection is needed.
        let elapsed = uptime - lastWidgetPublication
        let captureChanged = lastWidgetSnapshot.map({ !snapshot.hasSameCaptureState(as: $0) }) ?? true
        let queueChanged = lastWidgetSnapshot?.pendingChunkCount != snapshot.pendingChunkCount
        let queueInterval: TimeInterval = presentationActive ? 10 : 120
        let queueDue = queueChanged && (lastWidgetSnapshot?.pendingChunkCount == nil || elapsed >= queueInterval || snapshot.pendingChunkCount == 0)
        guard captureChanged || queueDue || elapsed >= 120 else { return }
        widgetRevision += 1
        lastWidgetSnapshot = snapshot
        lastWidgetPublication = uptime
        // Snapshot I/O must not hold up the encoder's progress callback or its bounded PCM queue.
        Task { await widgetPublisher(snapshot) }
    }

    private func recordEnergyIfDue(force: Bool = false) {
        let now = ProcessInfo.processInfo.systemUptime
        guard force || now - lastEnergySampleAt >= CaptureEnergyLog.interval else { return }
        lastEnergySampleAt = now
        var usage = rusage()
        let cpu: Double? = getrusage(RUSAGE_SELF, &usage) == 0
            ? Double(usage.ru_utime.tv_sec) + Double(usage.ru_stime.tv_sec)
                + Double(usage.ru_utime.tv_usec + usage.ru_stime.tv_usec) / 1_000_000 : nil
        let device = WKInterfaceDevice.current(), tap = engine.healthSnapshot
        let battery = device.batteryLevel
        let sample = CaptureEnergySample(runID: diagnosticRunID, build: sourceBuild, uptime: now,
            cpuSeconds: cpu, batteryLevel: battery >= 0 ? battery : nil,
            batteryState: device.batteryState.rawValue, thermalState: ProcessInfo.processInfo.thermalState.rawValue,
            presentationSeconds: presentationSeconds + (presentationBeganAt.map { max(0, now - $0) } ?? 0),
            activity: captureState.activity, generation: captureState.generation,
            capturedFrames: observedFrames, tapBlocks: tap.receivedBlocks, droppedBlocks: tap.droppedBlocks,
            pendingChunks: pendingChunkCount, outstandingFiles: transport.outstandingFileCount, counters: energyCounters)
        let log = energyLog, logger = logger
        Task(priority: .utility) {
            do { try await log.append(sample) }
            catch { logger.error("Energy diagnostic write failed: \(error.localizedDescription, privacy: .public)") }
        }
    }

    private func acceptPhoneStatus(deviceID: UUID, libraryInstanceID: UUID) {
        statusBindingGeneration &+= 1
        grantStatusPublished = false
        grantStatusAttempted = false
        phoneStatuses.bind(deviceID: deviceID, libraryInstanceID: libraryInstanceID)
        phoneStatus = phoneStatuses.boundStatus
    }

    private static func controlPriority(_ message: ControlMessage) -> Int {
        switch message {
        case .deleteSession: 0
        case .receiverIdentity: 1
        default: 2
        }
    }

    private func applyDeletion(_ deletion: DeleteSession) async throws {
        try await store.validateDeletionReceiver(deletion)
        try await store.prepareDeletion(deletion, deviceID: sourceDeviceID)
        for chunkID in Array(pendingAudioSubmissionTimes.keys) {
            if let chunk = try? await store.chunk(id: chunkID),
               chunk.envelope.manifest.sessionID == deletion.sessionID || chunk.state != .ready {
                pendingAudioSubmissionTimes.removeValue(forKey: chunkID)
            }
        }
        for chunkID in Array(invalidAudioBlockSources) {
            if let chunk = try? await store.chunk(id: chunkID),
               chunk.envelope.manifest.sessionID == deletion.sessionID || chunk.state != .ready {
                invalidAudioBlockSources.remove(chunkID)
            }
        }
        try transport.cancelTransfers(sessionID: deletion.sessionID)
        if sessionID == deletion.sessionID {
            captureState.stop()
            captureRecovery.cancel()
            try await finishEpoch(reason: .stopped, deletingSession: deletion.sessionID)
            sessionID = nil
        }
        // The deletion and capture stop are durable; bulk file cleanup can wait for foreground recovery.
        guard !connectivityGrant else { return }
        let scratch = encoderDirectory.appendingPathComponent(deletion.sessionID.uuidString)
        if FileManager.default.fileExists(atPath: scratch.path) { try FileManager.default.removeItem(at: scratch) }
        try CaptureSpool.removeConfirmedRepairFiles(sessionID: deletion.sessionID, directory: encoderDirectory)
        _ = try await store.completeDeletionAfterCaptureStopped(deletionID: deletion.deletionID)
        // Earlier deletion rows can finish after later rows; replay their stable IDs safely.
        controlCursors[.deletion] = 0
        try await store.saveControlPosition(0, kind: .deletion)
    }
}

/// Pure transport-selection and control-pacing rules for Watch battery efficiency:
/// - Reserves Wi-Fi (`localSync`) wakeups for multi-chunk backlogs rather than single steady-state chunks.
/// - Keeps unattended reconciliation and `receiptApplied` acknowledgements on background `transferUserInfo`
///   to avoid interactive `WCError 7007/7012` storms when iPhone reachability flaps.
enum WatchTransportPolicy {
    struct ReconciliationTiming: Equatable, Sendable {
        let roundInterval: TimeInterval
        let graceInterval: TimeInterval

        func isDue(now: TimeInterval, lastRoundAt: TimeInterval, oldestSubmissionAt: TimeInterval?) -> Bool {
            now - lastRoundAt >= roundInterval
                && (oldestSubmissionAt.map { now - $0 >= graceInterval } ?? true)
        }
    }

    static func shouldTriggerLocalBulkSync(
        interactive: Bool,
        pendingChunkCount: Int,
        outstandingBLEFileCount: Int = 0,
        invalidLocalSyncChunkCount: Int = 0,
        phonePendingReceiptCount: Int,
        hasLocalPendingReceipts: Bool = true
    ) -> Bool {
        let eligibleChunks = max(0, pendingChunkCount - max(0, invalidLocalSyncChunkCount))
        let audioBacklog = interactive ? eligibleChunks : max(0, eligibleChunks - max(0, outstandingBLEFileCount))
        let receiptBacklog = hasLocalPendingReceipts ? phonePendingReceiptCount : 0
        if interactive {
            return audioBacklog >= 3 || receiptBacklog >= 16
        }
        return audioBacklog >= 6 || receiptBacklog >= 32
    }

    static func fileBacklogRecheckDelay(hasActionableAudio: Bool, hasAdmittedAudio: Bool,
                                       outstandingFileCount: Int, peerAvailable: Bool, interactive: Bool) -> TimeInterval? {
        guard hasActionableAudio else { return nil }
        // A disconnected peer can become available without a submission event.
        guard peerAvailable else { return 300 }
        // A full WC queue can stall without emitting another callback. Recheck without shortening the lease.
        guard hasAdmittedAudio, outstandingFileCount > 0 else { return nil }
        return interactive ? FileAttemptLedger.interactiveStallLease : 300
    }

    static func reconciliationTiming(
        interactive: Bool,
        baseGraceInterval: TimeInterval = 90
    ) -> ReconciliationTiming {
        if interactive {
            return ReconciliationTiming(roundInterval: 90, graceInterval: baseGraceInterval)
        }
        return ReconciliationTiming(roundInterval: 300, graceInterval: max(baseGraceInterval, 300))
    }

    static func shouldAllowInteractiveControl(interactive: Bool) -> Bool {
        interactive
    }

    /// Once a receipt-applied batch has matured (5+ items or 300s old, or interactive/stopped/charging),
    /// allow one interactive confirmation attempt when reachable so `markControlPreserved` marks
    /// `receipts.delivered = 1` and populates `control_deliveries` for 24h ledger pruning (falling back
    /// cleanly to `transferUserInfo` via `interactiveControls` backoff when unreachable or failing).
    static func shouldAllowInteractiveReceiptBatch(
        interactive: Bool,
        connectivityGrant: Bool,
        isReachable: Bool
    ) -> Bool {
        !connectivityGrant && (interactive || isReachable)
    }

    static func shouldDeferReceiptAppliedBatch(
        interactive: Bool,
        connectivityGrant: Bool,
        isChargingOrFull: Bool,
        isRecording: Bool,
        itemCount: Int,
        oldestAge: TimeInterval
    ) -> Bool {
        guard !interactive, !connectivityGrant, !isChargingOrFull, isRecording else { return false }
        return itemCount < 5 && oldestAge < 300
    }
}
