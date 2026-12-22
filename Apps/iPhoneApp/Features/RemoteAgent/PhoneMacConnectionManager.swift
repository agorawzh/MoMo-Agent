import Foundation
import Network
import Observation
import MoMoAgentClient

/// Single transport retry owner modeled after T3 Code's `EnvironmentSupervisor` and Orca's
/// generation-fenced control continuity:
/// - Distinguishes short foreground returns from long suspensions (`1.5s` fast probe timeout).
/// - Probes live `.ready` sessions non-disruptively without cutting foreground transfers unless probe fails.
/// - Detects iOS-killed silent/half-open sockets via dual-path fresh-host comparison.
/// - Requires a 30s continuous stability window before resetting exponential backoff (prevents flapping storms).
/// - Produces structured hop-by-hop `ConnectionDiagnosis` and surfaces recent Mac host stalls.
@MainActor @Observable
final class PhoneMacConnectionManager {
    enum State {
        case idle, checking, ready, retrying, waitingForNetwork, authenticationRequired, unavailable

        var label: String {
            switch self {
            case .idle: String(localized: "已配对")
            case .checking: String(localized: "正在检查连接")
            case .ready: String(localized: "已连接")
            case .retrying: String(localized: "正在重连")
            case .waitingForNetwork: String(localized: "等待网络")
            case .authenticationRequired: String(localized: "需要重新配对")
            case .unavailable: String(localized: "暂不可用")
            }
        }
    }

    enum Trigger: String {
        case foreground
        case longForeground
        case networkPath
        case manual
        case retry
        case requestFailure
        case silentSocket
        case betterRoute
        case liveness
    }

    static let defaultLongSuspensionThreshold: Duration = .seconds(30)
    static let defaultBackoffResetAfter: Duration = .seconds(30)
    static let defaultMaxRetryBackoff: TimeInterval = 20.0
    static let defaultBetterRouteInterval: Duration = .seconds(60)
    static let defaultLivenessInterval: Duration = .seconds(35)
    static let defaultLivenessRetryDelay: Duration = .seconds(3)

    private(set) var state = State.idle
    /// True while verifying an already-`.ready` session in the background without halting transfers.
    private(set) var isProbingLiveSession = false
    /// Structured hop-by-hop failure diagnosis for UI presentation & bug reports.
    private(set) var diagnosis: ConnectionDiagnosis?
    /// Recent Mac event-loop freeze reported by the server over `/v1/capabilities`.
    private(set) var lastHostStall: HostEventLoopStall?
    /// Latest Mac server process epoch (`momo_connection.runtime_epoch`) for Orca stale-handle detection.
    private(set) var lastRuntimeEpoch: String?
    /// Current active route kind (updated by `PhoneRemoteAgent` as routes are selected or promoted).
    var activeRouteKind: ConnectionRouteKind = .tailnet
    /// Explicit foreground transfer gate: requires an active foreground session confirmed `.ready`.
    var permitsForegroundTransfers: Bool { active && state == .ready }
    /// Explicit background delivery gate: allowed for OS-scheduled background passes unless pairing expired.
    var permitsBackgroundDelivery: Bool { state != .authenticationRequired }
    /// Backward-compatible alias for foreground transfer checks (`permitsForegroundTransfers`).
    var permitsTransfers: Bool { permitsForegroundTransfers }
    var isOffline: Bool { pathSatisfied == false || state == .waitingForNetwork }
    private(set) var lastConfirmedAt: Date?
    private(set) var restorationCount: UInt64 = 0
    private(set) var retryAttempts = 0
    private(set) var lastAttemptWasManual = false
    private(set) var lastTrigger: Trigger?
    /// True during the first automatic background retry (including its `.checking` probe) so brief
    /// Mac restarts or mobile NAT hiccups recover quietly without flashing an alarming error banner.
    var isSilentRecovering: Bool {
        guard !lastAttemptWasManual else { return false }
        if state == .retrying {
            return retryAttempts <= 1
        }
        if state == .checking {
            return lastTrigger == .retry && retryAttempts <= 1
        }
        return false
    }
    var traceIDs: [String: String] { ["attempt": attemptID.uuidString, "generation": generation.uuidString] }

    @ObservationIgnored var longSuspensionThreshold: Duration = defaultLongSuspensionThreshold
    @ObservationIgnored var backoffResetAfter: Duration = defaultBackoffResetAfter
    @ObservationIgnored var maxRetryBackoff: TimeInterval = defaultMaxRetryBackoff
    @ObservationIgnored var betterRouteInterval: Duration = defaultBetterRouteInterval
    @ObservationIgnored var livenessInterval: Duration? = defaultLivenessInterval
    @ObservationIgnored var livenessRetryDelay: Duration = defaultLivenessRetryDelay

    @ObservationIgnored private var attemptID = UUID()
    @ObservationIgnored private var active = false
    @ObservationIgnored private var generation = UUID()
    @ObservationIgnored private var lastProof: ContinuousClock.Instant?
    @ObservationIgnored private var backgroundedAt: ContinuousClock.Instant?
    @ObservationIgnored private(set) var confirmations: UInt64 = 0
    @ObservationIgnored private var pendingImmediateBetterRouteCheck = false
    @ObservationIgnored private var attempt: Task<Void, Never>?
    @ObservationIgnored private var timer: Task<Void, Never>?
    @ObservationIgnored private var stabilityTimer: Task<Void, Never>?
    @ObservationIgnored private var silentCheckTask: Task<Void, Never>?
    @ObservationIgnored private var betterRouteTask: Task<Void, Never>?
    @ObservationIgnored private var livenessTask: Task<Void, Never>?
    @ObservationIgnored private var livenessRetryTask: Task<Void, Never>?
    @ObservationIgnored private var consecutiveLivenessMisses = 0
    @ObservationIgnored private var serverRetryAt: ContinuousClock.Instant?
    @ObservationIgnored private var pathRevision: UInt64 = 0
    @ObservationIgnored private var failures = 0
    @ObservationIgnored private var needsRestoreNotification = true
    @ObservationIgnored private var pathSignature: String?
    @ObservationIgnored private var pathSatisfied: Bool?
    @ObservationIgnored private var pathSessionID = UUID()
    @ObservationIgnored private var pathUpdateSequence: UInt64 = 0
    @ObservationIgnored private var pathUpdateTask: Task<Void, Never>?
    @ObservationIgnored private var pendingPathProbe = false
    @ObservationIgnored private var monitor: NWPathMonitor?
    @ObservationIgnored private var lastError: Error?

    private let canProbe: (Bool) -> Bool
    private let probe: (Trigger) async throws -> Void
    private let onFailure: (Error) -> Void
    private let onRestored: () -> Void
    private let onProbeConfirmed: (() -> Void)?
    private let onPathUpdate: ((NWPath) async -> Void)?
    private let checkHostFresh: (() async -> Bool)?
    private let onSilentSocketDetected: (() async -> Void)?
    private let checkBetterRoute: (() async -> Bool)?
    private let diagnosticContext: (() -> (tailnetState: String?, pacError: Bool, controlPlaneWarning: String?))?

    init(
        canProbe: @escaping (Bool) -> Bool,
        probe: @escaping (Trigger) async throws -> Void,
        onFailure: @escaping (Error) -> Void,
        onRestored: @escaping () -> Void,
        onProbeConfirmed: (() -> Void)? = nil,
        onPathUpdate: ((NWPath) async -> Void)? = nil,
        checkHostFresh: (() async -> Bool)? = nil,
        onSilentSocketDetected: (() async -> Void)? = nil,
        checkBetterRoute: (() async -> Bool)? = nil,
        diagnosticContext: (() -> (tailnetState: String?, pacError: Bool, controlPlaneWarning: String?))? = nil
    ) {
        self.canProbe = canProbe
        self.probe = probe
        self.onFailure = onFailure
        self.onRestored = onRestored
        self.onProbeConfirmed = onProbeConfirmed
        self.onPathUpdate = onPathUpdate
        self.checkHostFresh = checkHostFresh
        self.onSilentSocketDetected = onSilentSocketDetected
        self.checkBetterRoute = checkBetterRoute
        self.diagnosticContext = diagnosticContext
    }

    /// Suggested probe timeout tailored to trigger + route kind (T3 Code `probeTimeoutFor`).
    /// Nearby routes fail fast (1.5s–3s); remote Tailscale/DERP and Relay routes allow enough
    /// budget for magicsock wake + DERP RTT + TCP/h2c handshake instead of false-timing out.
    func probeTimeout(for trigger: Trigger, tailnetCold: Bool = false) -> Duration {
        switch trigger {
        case .longForeground:
            if activeRouteKind.isNearby { return .milliseconds(1_500) }
            return tailnetCold ? .seconds(15) : .seconds(6)
        case .silentSocket:
            if activeRouteKind.isNearby { return .milliseconds(1_500) }
            return tailnetCold ? .seconds(12) : .seconds(6)
        case .manual:
            return activeRouteKind.isNearby ? .seconds(3) : .seconds(10)
        case .betterRoute:
            if activeRouteKind.isNearby { return .seconds(3) }
            return tailnetCold ? .seconds(12) : .seconds(5)
        case .liveness:
            return activeRouteKind.isNearby ? .seconds(3) : .seconds(8)
        case .foreground, .networkPath, .retry, .requestFailure:
            if activeRouteKind.isNearby { return .seconds(3) }
            return tailnetCold ? .seconds(25) : .seconds(12)
        }
    }

    @discardableResult
    func foreground(monitor: NWPathMonitor? = NWPathMonitor()) -> Bool {
        guard !active else { return false }
        active = true
        pathSessionID = UUID()
        let wasLongSuspension: Bool
        if let backgroundedAt {
            wasLongSuspension = backgroundedAt.duration(to: .now) >= longSuspensionThreshold
        } else {
            wasLongSuspension = false
        }
        backgroundedAt = nil
        request(wasLongSuspension ? .longForeground : .foreground)
        startBetterRouteLoopIfNeeded()
        guard let monitor else { return wasLongSuspension }
        self.monitor = monitor
        monitor.pathUpdateHandler = { [weak self, weak monitor] path in
            let satisfied = path.status == .satisfied
            let signature = Self.primaryPathSignature(for: path)
            DispatchQueue.main.async { [weak self, weak monitor] in
                MainActor.assumeIsolated {
                    guard let self, let monitor, self.monitor === monitor else { return }
                    self.enqueuePathUpdate(signature: signature, satisfied: satisfied, monitor: monitor) { [weak self] in
                        await self?.onPathUpdate?(path)
                    }
                }
            }
        }
        monitor.start(queue: DispatchQueue(label: "com.momoagent.remote.path"))
        return wasLongSuspension
    }

    /// Serializes `NWPathMonitor` updates on `@MainActor` so async transport resets (`onPathUpdate`, e.g.
    /// fencing `RelaySessionPool`) always finish BEFORE `pathChanged` launches the `.networkPath` probe,
    /// while coalescing bursty transitions without dropping intermediate offline/VPN flaps.
    @discardableResult
    func enqueuePathUpdate(
        signature: String,
        satisfied: Bool,
        monitor: NWPathMonitor? = nil,
        prePathUpdate: (() async -> Void)? = nil
    ) -> Task<Void, Never> {
        let previousTask = pathUpdateTask
        let sessionID = pathSessionID
        pathUpdateSequence &+= 1
        let sequence = pathUpdateSequence
        let task = Task { @MainActor [weak self] in
            await previousTask?.value
            guard let self, !Task.isCancelled, self.active, self.pathSessionID == sessionID else { return }
            defer {
                if self.pathUpdateSequence == sequence {
                    self.pathUpdateTask = nil
                }
            }
            if let monitor, self.monitor !== monitor { return }
            if let prePathUpdate {
                await prePathUpdate()
            }
            guard !Task.isCancelled, self.active, self.pathSessionID == sessionID else { return }
            if let monitor, self.monitor !== monitor { return }
            let isLatest = self.pathUpdateSequence == sequence
            self.pathChanged(signature: signature, satisfied: satisfied, startProbe: isLatest)
        }
        pathUpdateTask = task
        return task
    }

    /// Computes a path signature anchored to the primary active interface (wired > wifi > cellular > other)
    /// plus active VPN/TUN (`.other`, e.g. `utun*`) interfaces so iOS Wi-Fi Assist / multipath secondary
    /// cellular toggles stay ignored while real interface switches and VPN/TUN toggles re-probe immediately.
    private nonisolated static func primaryPathSignature(for path: NWPath) -> String {
        guard path.status == .satisfied else { return "false:none" }
        let orderedTypes: [(NWInterface.InterfaceType, String)] = [
            (.wiredEthernet, "wired"),
            (.wifi, "wifi"),
            (.cellular, "cellular"),
            (.other, "other"),
        ]
        let vpnNames = path.availableInterfaces
            .filter { $0.type == .other && path.usesInterfaceType(.other) }
            .map(\.name)
            .sorted()
        for (type, label) in orderedTypes where path.usesInterfaceType(type) {
            let names = path.availableInterfaces
                .filter { $0.type == type }
                .map(\.name)
                .sorted()
            return formatPrimaryPathSignature(
                satisfied: true,
                primaryType: label,
                primaryNames: names,
                vpnNames: type == .other ? [] : vpnNames
            )
        }
        return formatPrimaryPathSignature(satisfied: true, primaryType: nil, primaryNames: [], vpnNames: vpnNames)
    }

    nonisolated static func formatPrimaryPathSignature(
        satisfied: Bool,
        primaryType: String?,
        primaryNames: [String],
        vpnNames: [String]
    ) -> String {
        guard satisfied else { return "false:none" }
        let sortedVPN = vpnNames.sorted()
        let vpnSuffix = sortedVPN.isEmpty ? "" : "|vpn:\(sortedVPN.joined(separator: ","))"
        guard let primaryType else {
            return "true:other\(vpnSuffix)"
        }
        let sortedPrimary = primaryNames.sorted().joined(separator: ",")
        if primaryType == "other" {
            return "true:other:\(sortedPrimary)"
        }
        return "true:\(primaryType):\(sortedPrimary)\(vpnSuffix)"
    }

    func background() {
        active = false
        backgroundedAt = .now
        pathSessionID = UUID()
        pathUpdateSequence &+= 1
        pathUpdateTask?.cancel()
        pathUpdateTask = nil
        pendingPathProbe = false
        monitor?.cancel()
        monitor = nil
        pathSignature = nil
        pathSatisfied = nil
        reset(authenticationRequired: state == .authenticationRequired, preserveServerRetry: true)
    }

    func reset(authenticationRequired: Bool = false, clearHistory: Bool = false, preserveServerRetry: Bool = false) {
        generation = UUID()
        if !preserveServerRetry { serverRetryAt = nil }
        attempt?.cancel()
        attempt = nil
        isProbingLiveSession = false
        cancelTimer()
        cancelStabilityTimer()
        cancelLivenessTasks()
        silentCheckTask?.cancel(); silentCheckTask = nil
        betterRouteTask?.cancel(); betterRouteTask = nil
        failures = 0
        retryAttempts = 0
        lastAttemptWasManual = false
        lastTrigger = nil
        pendingImmediateBetterRouteCheck = false
        pendingPathProbe = false
        consecutiveLivenessMisses = 0
        needsRestoreNotification = true
        lastProof = nil
        lastError = nil
        if clearHistory {
            lastConfirmedAt = nil
            lastHostStall = nil
            lastRuntimeEpoch = nil
        }
        state = authenticationRequired ? .authenticationRequired : .idle
        updateDiagnosis()
    }

    func recordHostStall(_ stall: HostEventLoopStall?) {
        guard let stall else { return }
        if lastHostStall?.recordedAt != stall.recordedAt || lastHostStall?.durationMs != stall.durationMs {
            lastHostStall = stall
        }
    }

    func dismissHostStall() {
        lastHostStall = nil
    }

    /// Tracks the Mac server's per-process `runtime_epoch` (Orca stale-handle guard).
    /// Returns `true` when the epoch changes so `confirmed()` fires `onRestored()` and resyncs
    /// SSE subscriptions, active tasks, and voiceprints automatically after a Mac daemon restart.
    @discardableResult
    func recordRuntimeEpoch(_ epoch: String?) -> Bool {
        guard let epoch, !epoch.isEmpty else { return false }
        if let previous = lastRuntimeEpoch, previous != epoch {
            lastRuntimeEpoch = epoch
            needsRestoreNotification = true
            return true
        }
        lastRuntimeEpoch = epoch
        return false
    }

    /// Arms a post-confirmation restoration pass after swapping to a newly promoted route.
    func markRoutePromoted() {
        needsRestoreNotification = true
    }

    func pathChanged(signature: String, satisfied: Bool, startProbe: Bool = true) {
        let previous = pathSignature
        pathSignature = signature
        pathSatisfied = satisfied
        if previous == signature {
            if satisfied && startProbe && pendingPathProbe {
                pendingPathProbe = false
                request(.networkPath)
            }
            return
        }
        if previous != nil || !satisfied {
            pathRevision &+= 1
            lastProof = nil
        }
        if !satisfied {
            pendingPathProbe = false
            cancelTimer()
            cancelStabilityTimer()
            cancelLivenessTasks()
            consecutiveLivenessMisses = 0
            cancelInFlightAttempt()
            if canProbe(false), state != .authenticationRequired {
                state = .waitingForNetwork
                needsRestoreNotification = true
            }
            updateDiagnosis()
        } else if previous != nil {
            // Cancel any probe still hanging on the previous/dead interface so recovery probes
            // immediately on the new primary interface instead of waiting for a 12-25s timeout.
            cancelInFlightAttempt()
            needsRestoreNotification = true
            if activeRouteKind > .lan {
                pendingImmediateBetterRouteCheck = true
            }
            if startProbe {
                pendingPathProbe = false
                request(.networkPath)
            } else {
                pendingPathProbe = true
            }
        }
    }

    private func cancelInFlightAttempt() {
        attempt?.cancel()
        attempt = nil
        isProbingLiveSession = false
        attemptID = UUID()
    }

    func requestFailed(_ error: Error) {
        guard AgentTransportFailure.isSocketOrLinkFailure(error) else { return }
        if pathSatisfied == false {
            if canProbe(false), state != .authenticationRequired {
                state = .waitingForNetwork
                updateDiagnosis()
            }
            return
        }
        if state == .ready, let lastProof, lastProof.duration(to: .now) < .seconds(2) { return }
        // If we appear `.ready` and a request hit a timeout/socket error, also run T3's dual-path
        // silent-socket check so a dead pooled socket is replaced immediately rather than waiting out retries.
        if state == .ready, (error as? URLError)?.code == .timedOut {
            scheduleSilentSocketCheck()
        }
        request(.requestFailure)
    }

    private var permitsSilentSocketCheck: Bool {
        state == .ready || (state == .checking && lastTrigger == .foreground)
    }

    /// Call when a live request has been waiting with zero inbound frames past the silent threshold.
    /// Probes the host over a fresh connection; if the host answers while the live session or a
    /// non-`breakDERP` warm `.foreground` probe stays silent, rotates stale pools immediately instead
    /// of waiting for 12-45s idle/PING timeouts.
    func reportUnansweredRequest() {
        guard active, permitsSilentSocketCheck else { return }
        scheduleSilentSocketCheck()
    }

    /// T3 Code user-action wakeup: when the user sends a message or triggers an explicit remote
    /// action while foreground auto-retry is sleeping in backoff (or `.unavailable`), wake
    /// immediately with a fresh `.manual` probe instead of waiting out the backoff timer.
    /// Still respects explicit server `Retry-After` deadlines.
    @discardableResult
    func wakeIfBackedOff() -> Task<Void, Never>? {
        guard active, attempt == nil, pathSatisfied != false else { return nil }
        guard state == .retrying || state == .unavailable else { return nil }
        if let serverRetryAt, serverRetryAt > .now { return nil }
        return request(.manual)
    }

    /// Bounded foreground exponential backoff ceiling (1.5s -> 3s -> 6s -> 12s -> 20s).
    /// Background timers are cancelled on `background()`, so capping foreground backoff at 20s
    /// avoids multi-minute stalls when the user returns or the link recovers (T3 Code fix).
    func retryBackoffCeiling(forFailures count: Int) -> TimeInterval {
        min(maxRetryBackoff, 1.5 * pow(2.0, Double(min(max(count, 0), 7))))
    }

    private func scheduleSilentSocketCheck() {
        guard silentCheckTask == nil, let checkHostFresh, active, permitsSilentSocketCheck else { return }
        let gen = self.generation
        let seenConfirmations = self.confirmations
        silentCheckTask = Task { [weak self] in
            defer { self?.silentCheckTask = nil }
            do { try await Task.sleep(for: .milliseconds(500)) } catch { return }
            guard let self, self.generation == gen, self.active, self.permitsSilentSocketCheck,
                  self.confirmations == seenConfirmations else { return }
            let hostAnswered = await checkHostFresh()
            guard !Task.isCancelled, self.generation == gen, self.active,
                  self.confirmations == seenConfirmations else { return }
            if hostAnswered {
                // Fresh connection reached Mac while the pooled session stayed silent -> zombie socket!
                await self.onSilentSocketDetected?()
                guard !Task.isCancelled, self.generation == gen, self.active else { return }
                self.cancelInFlightAttempt()
                self.request(.silentSocket)
            }
        }
    }

    @discardableResult
    func request(_ trigger: Trigger) -> Task<Void, Never>? {
        guard active || trigger == .manual, canProbe(trigger == .manual) else { return nil }
        if let attempt { return attempt }
        guard state != .authenticationRequired || trigger == .manual else { return nil }
        if trigger == .requestFailure, state == .retrying { return nil }
        guard pathSatisfied != false || trigger == .manual else { return nil }
        if let serverRetryAt, serverRetryAt > .now, trigger != .manual {
            state = pathSatisfied == false ? .waitingForNetwork : .retrying
            updateDiagnosis()
            if pathSatisfied != false { schedule(at: serverRetryAt, generation: generation) }
            return nil
        }
        cancelTimer()
        let wasAuthRequired = (state == .authenticationRequired)
        lastTrigger = trigger
        lastAttemptWasManual = (trigger == .manual)
        if trigger == .manual {
            failures = 0
            retryAttempts = 0
            serverRetryAt = nil
        }
        let generation = self.generation
        let seen = confirmations
        let revision = pathRevision
        let thisAttemptID = UUID()
        attemptID = thisAttemptID

        // T3 Code / Orca non-disruptive probing:
        // When the session is ALREADY `.ready` and we receive a transient `.requestFailure`,
        // `.betterRoute`, or `.liveness` signal, probe the live session WITHOUT dropping
        // `permitsForegroundTransfers` to false mid-flight; only transition to `.retrying`/`.unavailable`
        // if the probe actually fails (and for `.liveness`, only after 2 consecutive transient misses).
        let preserveLiveReady = (state == .ready)
            && (trigger == .requestFailure || trigger == .betterRoute || trigger == .liveness)
        if preserveLiveReady {
            isProbingLiveSession = true
        } else {
            // Entering `.checking` sets `permitsTransfers = false`; ensure `confirmed()` notifies listeners
            // (e.g. `AudioUploadCoordinator`) once the probe succeeds so paused transfers always resume.
            needsRestoreNotification = true
            isProbingLiveSession = false
            state = .checking
        }

        let task = Task { [weak self] in
            guard let self else { return }
            do {
                try await self.probe(trigger)
                try Task.checkCancellation()
                guard self.generation == generation, self.attemptID == thisAttemptID else { return }
                guard self.acceptsReply(from: revision) else { return }
                self.isProbingLiveSession = false
                self.confirmed()
                self.attempt = nil
            } catch {
                guard self.generation == generation, self.attemptID == thisAttemptID, !Task.isCancelled else { return }
                guard self.acceptsReply(from: revision) else { return }
                self.attempt = nil
                self.isProbingLiveSession = false
                if AgentTransportFailure.isTransient(error), self.confirmations != seen { return }
                // Since `!Task.isCancelled` and generation/attemptID still match, a CancellationError
                // or URLError(.cancelled) came from internal transport/pool churn, never from the
                // supervisor cancelling this probe. Treat it as a transient link interruption instead
                // of stranding the supervisor in `.idle` with no retry timer.
                let effectiveError: Error
                if AgentTransportFailure.isCancelled(error) {
                    if self.confirmations != seen { return }
                    effectiveError = URLError(.networkConnectionLost)
                } else {
                    effectiveError = error
                }
                if case AgentClientError.http(401, _, _, _) = effectiveError {
                    self.lastError = effectiveError
                    self.reset(authenticationRequired: true)
                    self.onFailure(effectiveError)
                    return
                }
                let transient = AgentTransportFailure.isTransient(effectiveError)
                // Orca 2-strike heartbeat tolerance: absorb a single transient liveness timeout
                // while `.ready` and schedule a quick confirmation probe before declaring link loss.
                if trigger == .liveness, transient, self.state == .ready, self.consecutiveLivenessMisses < 1 {
                    self.consecutiveLivenessMisses += 1
                    if (effectiveError as? URLError)?.code == .timedOut {
                        self.scheduleSilentSocketCheck()
                    }
                    self.scheduleLivenessConfirmation(generation: generation)
                    return
                }
                self.consecutiveLivenessMisses = 0
                self.cancelLivenessTasks()
                self.lastError = effectiveError
                self.cancelStabilityTimer()
                self.needsRestoreNotification = true
                let canAutoRetry = self.generation == generation && transient && self.active && self.canProbe(false)
                if wasAuthRequired && !canAutoRetry {
                    self.state = .authenticationRequired
                    self.updateDiagnosis()
                    self.onFailure(effectiveError)
                    return
                }
                self.state = transient ? .retrying : .unavailable
                self.updateDiagnosis()
                self.onFailure(effectiveError)
                guard canAutoRetry else { return }
                self.scheduleRetry(effectiveError, generation: generation)
            }
        }
        attempt = task
        return task
    }

    private func acceptsReply(from revision: UInt64) -> Bool {
        guard pathSatisfied != false else {
            attempt = nil
            isProbingLiveSession = false
            if state != .authenticationRequired {
                state = .waitingForNetwork
                updateDiagnosis()
            }
            return false
        }
        guard revision == pathRevision else {
            attempt = nil
            isProbingLiveSession = false
            if lastProof == nil { request(.networkPath) }
            return false
        }
        return true
    }

    func confirmed() {
        guard active || attempt != nil, pathSatisfied != false, canProbe(false), state != .authenticationRequired else { return }
        serverRetryAt = nil
        confirmations &+= 1
        cancelTimer()
        silentCheckTask?.cancel(); silentCheckTask = nil
        livenessRetryTask?.cancel(); livenessRetryTask = nil
        consecutiveLivenessMisses = 0
        isProbingLiveSession = false
        lastTrigger = nil
        lastError = nil
        state = .ready
        diagnosis = nil
        lastConfirmedAt = Date()
        lastProof = .now
        armStabilityBackoffReset()
        startBetterRouteLoopIfNeeded()
        startLivenessLoopIfNeeded()
        if pendingImmediateBetterRouteCheck {
            pendingImmediateBetterRouteCheck = false
            triggerBetterRouteCheckNow()
        }
        if active, needsRestoreNotification {
            needsRestoreNotification = false
            restorationCount &+= 1
            onRestored()
        } else if active {
            onProbeConfirmed?()
        }
    }

    /// T3 Code `BACKOFF_RESET_AFTER_MS`: only clear `failures` after the connection has remained
    /// continuously `.ready` for `backoffResetAfter` (default 30s) so flapping links back off cleanly.
    private func armStabilityBackoffReset() {
        guard failures > 0, stabilityTimer == nil else { return }
        let gen = self.generation
        let delay = self.backoffResetAfter
        stabilityTimer = Task { [weak self] in
            do { try await Task.sleep(for: delay) } catch { return }
            guard let self, self.generation == gen, self.state == .ready else { return }
            self.failures = 0
            self.retryAttempts = 0
            self.stabilityTimer = nil
        }
    }

    private func cancelStabilityTimer() {
        stabilityTimer?.cancel()
        stabilityTimer = nil
    }

    /// Orca foreground liveness lease: while idle in foreground `.ready`, sends a lightweight
    /// non-disruptive heartbeat only when no real app traffic has confirmed the link within
    /// `livenessInterval` (default 35s), catching silent carrier/NAT drops before the user taps.
    private func startLivenessLoopIfNeeded() {
        guard active, let interval = livenessInterval, livenessTask == nil else { return }
        let gen = self.generation
        livenessTask = Task { [weak self] in
            while !Task.isCancelled {
                let sleepFor: Duration? = {
                    guard let self, self.generation == gen, self.active else { return nil }
                    guard let lastProof = self.lastProof else { return interval }
                    let elapsed = lastProof.duration(to: .now)
                    return elapsed < interval ? max(interval - elapsed, .milliseconds(10)) : interval
                }()
                guard let sleepFor else { return }
                do { try await Task.sleep(for: sleepFor) } catch { return }
                let probeTask: Task<Void, Never>? = {
                    guard let self, self.generation == gen, self.active else { return nil }
                    guard self.state == .ready, self.attempt == nil, self.livenessRetryTask == nil else { return nil }
                    if let lastProof = self.lastProof, lastProof.duration(to: .now) < interval {
                        return nil
                    }
                    return self.request(.liveness)
                }()
                if let probeTask {
                    await probeTask.value
                } else if self == nil {
                    return
                }
            }
        }
    }

    private func scheduleLivenessConfirmation(generation: UUID) {
        livenessRetryTask?.cancel()
        let delay = livenessRetryDelay
        livenessRetryTask = Task { [weak self] in
            do { try await Task.sleep(for: delay) } catch { return }
            guard let self, self.generation == generation, self.active, self.state == .ready else { return }
            self.livenessRetryTask = nil
            self.request(.liveness)
        }
    }

    private func cancelLivenessTasks() {
        livenessTask?.cancel()
        livenessTask = nil
        livenessRetryTask?.cancel()
        livenessRetryTask = nil
    }

    private func startBetterRouteLoopIfNeeded() {
        guard active, checkBetterRoute != nil, betterRouteTask == nil else { return }
        let gen = self.generation
        let interval = self.betterRouteInterval
        betterRouteTask = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: interval) } catch { return }
                guard let self, self.generation == gen, self.active else { return }
                guard self.state == .ready, self.activeRouteKind > .lan else { continue }
                if let promoted = await self.checkBetterRoute?(), promoted {
                    if let inFlight = self.attempt {
                        await inFlight.value
                        guard !Task.isCancelled, self.generation == gen, self.active, self.state == .ready else { continue }
                    }
                    self.request(.betterRoute)
                }
            }
        }
    }

    private func triggerBetterRouteCheckNow() {
        guard active, state == .ready, activeRouteKind > .lan, let checkBetterRoute else { return }
        let gen = self.generation
        Task { [weak self] in
            guard let self, self.generation == gen, self.active else { return }
            if await checkBetterRoute() {
                guard self.generation == gen, self.active else { return }
                if let inFlight = self.attempt {
                    await inFlight.value
                    guard !Task.isCancelled, self.generation == gen, self.active, self.state == .ready else { return }
                }
                self.request(.betterRoute)
            }
        }
    }

    private func scheduleRetry(_ error: Error, generation: UUID) {
        guard timer == nil, pathSatisfied != false else { return }
        // Jittered exponential backoff capped at maxRetryBackoff (default 20s: 1.5s -> 3s -> 6s -> 12s -> 20s).
        let ceiling = retryBackoffCeiling(forFailures: failures)
        failures += 1
        retryAttempts += 1
        var delay = Double.random(in: ceiling * 0.75...ceiling)
        if case AgentClientError.http(_, _, _, let retryAfter) = error, let retryAfter {
            serverRetryAt = .now.advanced(by: .seconds(retryAfter))
            delay = max(delay, retryAfter)
        }
        updateDiagnosis()
        schedule(at: .now.advanced(by: .seconds(delay)), generation: generation)
    }

    private func schedule(at deadline: ContinuousClock.Instant, generation: UUID) {
        guard timer == nil else { return }
        timer = Task { [weak self] in
            do { try await Task.sleep(until: deadline, clock: .continuous) } catch { return }
            guard let self, self.generation == generation else { return }
            self.timer = nil
            self.request(.retry)
        }
    }

    private func cancelTimer() {
        timer?.cancel()
        timer = nil
    }

    private func updateDiagnosis() {
        let ctx = diagnosticContext?()
        diagnosis = ConnectionDiagnosisEngine.diagnose(
            isOffline: isOffline,
            isAuthRequired: state == .authenticationRequired,
            routeKind: activeRouteKind,
            error: lastError,
            attempts: retryAttempts,
            tailnetState: ctx?.tailnetState,
            pacError: ctx?.pacError ?? false,
            controlPlaneWarning: ctx?.controlPlaneWarning
        )
    }
}
