import Foundation
import Observation
import Network
import TailscaleKit
import MoMoAgentClient

/// One application node. Login state persists separately from MoMo device authorization.
@MainActor @Observable
final class EmbeddedTailnet {
    private(set) var state = "stopped"
    private(set) var message: String?
    private(set) var authURL: URL?
    private(set) var address: String?
    private(set) var generation = UUID()
    private(set) var node: TailscaleNode?
    private(set) var proxySettings = TailnetProxySettings()
    private(set) var proxySettingsError: String?
    private(set) var controlPlaneHealthy = true
    private(set) var controlPlaneWarning: String?
    @ObservationIgnored private var consecutiveControlPlaneIssues = 0
    @ObservationIgnored private var lastControlPlaneWakeAt: ContinuousClock.Instant?
    @ObservationIgnored private var currentSelfRelay: String?
    @ObservationIgnored private var homeDERPMonitorTask: Task<Void, Never>?
    @ObservationIgnored private var homeDERPPolicy = HomeDERPHealthPolicy()
    @ObservationIgnored private var cachedDERPMap: (regions: [String: [String]], fetchedAt: ContinuousClock.Instant)?
    #if os(macOS)
    @ObservationIgnored var enableHomeDERPMonitor = true
    #else
    @ObservationIgnored var enableHomeDERPMonitor = false
    #endif
    @ObservationIgnored var homeDERPInitialDelay: Duration = .seconds(15)
    @ObservationIgnored var homeDERPCheckInterval: Duration = .seconds(45)
    @ObservationIgnored var homeDERPMapLoader: (@Sendable () async -> [String: [String]])?
    @ObservationIgnored var homeDERPHostProber: (@Sendable (String, Bool) async -> Bool)?
    @ObservationIgnored private let directory: URL
    @ObservationIgnored private let hostname: String
    @ObservationIgnored private let controlURL: String
    @ObservationIgnored let diagnostics: TailnetDiagnostics
    @ObservationIgnored private var startup: Task<TailscaleNode, Error>?
    @ObservationIgnored private var mappedAddresses = Set<String>()
    @ObservationIgnored private var watch: Task<Void, Never>?
    @ObservationIgnored private var up: Task<Void, Never>?
    @ObservationIgnored private var sessions: [TailnetLane: URLSession] = [:]
    @ObservationIgnored private var pendingLaneResets = Set<TailnetLane>()
    @ObservationIgnored private var clientProxy: TailscaleNode.ClientProxyConfig?
    @ObservationIgnored private var interactiveConsecutiveTimeouts = 0
    @ObservationIgnored private var consecutiveProbeTimeouts = 0
    @ObservationIgnored private var closing: Task<Void, Never>?
    /// Explicit finite recovery intent replacing 7 scattered boolean flags.
    private struct RecoveryState {
        enum WakeLevel: Int, Comparable {
            case none = 0
            case rebindAndRestun = 1
            case breakDERP = 2
            static func < (lhs: Self, rhs: Self) -> Bool { lhs.rawValue < rhs.rawValue }
        }
        enum RestartReason {
            case none
            case recovery
            case localProxyDead
        }
        var proxyCheckNeeded = false
        var wakeLevel: WakeLevel = .none
        var peerWarmupNeeded = true
        var restartReason: RestartReason = .none

        mutating func requestWake(_ level: WakeLevel) {
            if level > wakeLevel { wakeLevel = level }
            proxyCheckNeeded = true
        }
        mutating func requestRestart(_ reason: RestartReason) {
            // `localProxyDead` always takes precedence over cooldown-gated `recovery`.
            if reason == .localProxyDead || restartReason == .none {
                restartReason = reason
            }
        }
        mutating func reset() {
            proxyCheckNeeded = false
            wakeLevel = .none
            peerWarmupNeeded = true
            restartReason = .none
        }
    }
    @ObservationIgnored private var recovery = RecoveryState()
    private var needsRestart: Bool {
        get { recovery.restartReason != .none }
        set {
            if newValue { recovery.requestRestart(.recovery) }
            else { recovery.restartReason = .none }
        }
    }
    private var localProxyDead: Bool {
        get { recovery.restartReason == .localProxyDead }
        set {
            if newValue { recovery.requestRestart(.localProxyDead) }
            else if recovery.restartReason == .localProxyDead { recovery.restartReason = .none }
        }
    }
    private var needsProxyCheck: Bool {
        get { recovery.proxyCheckNeeded }
        set { recovery.proxyCheckNeeded = newValue }
    }
    private var needsWake: Bool {
        get { recovery.wakeLevel != .none }
        set {
            if newValue { recovery.requestWake(.rebindAndRestun) }
            else { recovery.wakeLevel = .none }
        }
    }
    private var wakeBreakDERP: Bool {
        get { recovery.wakeLevel == .breakDERP }
        set {
            if newValue { recovery.requestWake(.breakDERP) }
            else if recovery.wakeLevel == .breakDERP { recovery.wakeLevel = .rebindAndRestun }
        }
    }
    private var needsPeerWarmup: Bool {
        get { recovery.peerWarmupNeeded }
        set { recovery.peerWarmupNeeded = newValue }
    }
    @ObservationIgnored private var proxyCheck: Task<Void, Never>?
    @ObservationIgnored private var proxyCheckID: UUID?
    @ObservationIgnored private var activeProxyCheckWakeLevel: RecoveryState.WakeLevel = .none
    @ObservationIgnored private var lastBreakDERPCompletedAt: ContinuousClock.Instant?
    @ObservationIgnored private var lastProxyCheckRefreshedStatus = false
    @ObservationIgnored private var pathSnapshotStaleFromSuspension = false
    @ObservationIgnored private var proxyCheckWaiters: [UUID: CheckedContinuation<Void, Never>] = [:]
    @ObservationIgnored private var statusRefreshTask: Task<Void, Never>?
    @ObservationIgnored private var observedTargetPeer: String?
    @ObservationIgnored private var readinessPollTask: Task<Void, Never>?
    @ObservationIgnored private var readinessPollID: UUID?
    @ObservationIgnored private var readinessWaiters: [UUID: CheckedContinuation<Void, Never>] = [:]
    @ObservationIgnored private var sessionGeneration = UUID()
    @ObservationIgnored private var lastRecoveryRestart: ContinuousClock.Instant?
    @ObservationIgnored private var lastLocalProxyRebuild: ContinuousClock.Instant?
    var hasPacHealthError: Bool { lastHealthPacError }

    var usesDirectInMemoryStream: Bool { sessionProtocolClasses == nil }

    /// Immediately rotates stale pooled sessions and wakes magicsock when the supervisor proves
    /// a pooled connection is silently half-open (iOS suspended socket kill) while Mac answers fresh probes.
    func rotatePoolsForSilentSocket(peer: String?) async {
        diagnostics.recordLink("silentSocket", "rotating-pools")
        if !usesDirectInMemoryStream {
            pendingLaneResets = Set(TailnetLane.allCases)
        } else {
            pendingLaneResets.removeAll()
        }
        invalidateCachedSessions(finishTasks: false, cancelProxyCheck: false)
        guard let currentNode = node else { return }
        recovery.requestWake(.rebindAndRestun)
        recovery.peerWarmupNeeded = true
        lastPeerWarmupAt = nil
        lastBreakDERPCompletedAt = nil
        let attempt = generation
        // Await the Go lane reset BEFORE returning so the immediately-following `.silentSocket`
        // recovery probe never races with a late `resetLane(nil)` wiping its newly-opened h2c pool.
        await currentNode.resetLane(nil)
        guard !Task.isCancelled, self.generation == attempt else { return }
        await self.checkProxyIfNeeded()
        if let peer, TailnetEndpoint.isAddress(peer), self.state == "Running",
           let liveNode = self.node, self.mappedAddresses.contains(peer) {
            self.startPeerWarmupIfNeeded(peer, node: liveNode)
        }
    }

    /// Creates a brand-new ephemeral URLSession + bridged request routed over the bridge's unpooled
    /// `probe` lane so `PhoneMacConnectionManager`'s silent-socket detector always tests a genuinely
    /// fresh TCP/h2c dial instead of piling onto a dead pooled `interactive` connection.
    func makeFreshProbeRequest(_ request: URLRequest) async throws -> (URLSession, URLRequest) {
        guard let node, state == "Running" else { throw TailnetError.unavailable }
        let (configuration, bridge) = try await Self.makeTailnetSessionConfiguration(node, protocolClasses: sessionProtocolClasses)
        configuration.timeoutIntervalForRequest = 5
        configuration.httpMaximumConnectionsPerHost = 2
        guard let originalURL = request.url, TailnetEndpoint.accepts(originalURL),
              let peerHost = originalURL.host, let peerPort = originalURL.port else {
            throw TailnetError.invalidEndpoint
        }
        let parts = bridge.address.split(separator: ":", maxSplits: 1)
        guard parts.count == 2, let bridgePort = Int(parts[1]),
              var components = URLComponents(url: originalURL, resolvingAgainstBaseURL: false) else {
            throw URLError(.cannotConnectToHost)
        }
        components.scheme = "http"
        components.host = String(parts[0])
        components.port = bridgePort
        guard let bridgedURL = components.url else { throw TailnetError.invalidEndpoint }
        var bridged = request
        bridged.url = bridgedURL
        bridged.timeoutInterval = 5
        bridged.setValue(bridge.token, forHTTPHeaderField: "X-MoMo-Local-Proxy-Auth")
        bridged.setValue("\(peerHost):\(peerPort)", forHTTPHeaderField: "X-MoMo-Tailnet-Peer")
        bridged.setValue("probe", forHTTPHeaderField: "X-MoMo-Lane")
        let session = URLSession(configuration: configuration, delegate: TailnetNoRedirects(diagnostics: diagnostics), delegateQueue: nil)
        return (session, bridged)
    }
    @ObservationIgnored private var lastPeerWarmupAt: ContinuousClock.Instant?
    @ObservationIgnored private var peerWarmup: Task<Void, Never>?
    @ObservationIgnored private var peerWarmupID: UUID?
    @ObservationIgnored private var peerWarmupWaiters: [UUID: CheckedContinuation<Void, Never>] = [:]
    @ObservationIgnored private var signingOut = false
    @ObservationIgnored private var signedOut = false
    @ObservationIgnored private var isSuspended = false
    @ObservationIgnored private var pathMonitor: NWPathMonitor?
    @ObservationIgnored private var lastPathSignature: String?
    @ObservationIgnored private var lastPrimaryInterface: String?
    @ObservationIgnored private var lastVPNInterfaces: [String]?
    @ObservationIgnored var startupTimeout: Duration = .seconds(15)
    @ObservationIgnored var peerMapTimeout: Duration = .seconds(12)
    @ObservationIgnored var peerWarmupTimeout: Duration = .seconds(4)
    @ObservationIgnored var recoveryRestartInterval: Duration = .seconds(60)
    @ObservationIgnored var localProxyRebuildInterval: Duration = .milliseconds(500)
    @ObservationIgnored var sessionProtocolClasses: [AnyClass]?
    /// When true (iPhone app), `PhoneMacConnectionManager` owns the single foreground `NWPathMonitor`
    /// and forwards updates via `handleNetworkPathUpdate(_:)` to avoid duplicate monitors and ordering races.
    @ObservationIgnored var usesExternalPathMonitor = false

    private static let startupStates: Set<String> = ["starting", "Starting", "NoState", "Stopped", "stopped"]

    init(directory: URL, device: String, controlURL: String = kDefaultControlURL) {
        self.directory = directory
        self.controlURL = controlURL
        do { proxySettings = try TailnetProxySettings.read(from: directory) }
        catch { proxySettingsError = String(localized: "无法读取网络代理设置，请在设置中重新保存。") }
        diagnostics = TailnetDiagnostics(directory: directory)
        hostname = "momo-" + device + "-" + String(directory.lastPathComponent.lowercased().filter { $0.isLetter || $0.isNumber }.suffix(8))
    }

    private var canRebuildForRecoveryNow: Bool {
        guard let lastRecoveryRestart else { return true }
        return lastRecoveryRestart.duration(to: .now) >= recoveryRestartInterval
    }

    private var canRebuildDeadLocalProxyNow: Bool {
        guard let lastLocalProxyRebuild else { return true }
        return lastLocalProxyRebuild.duration(to: .now) >= localProxyRebuildInterval
    }

    private func rebuildDeadLocalProxy() async throws {
        if let lastLocalProxyRebuild, lastLocalProxyRebuild.duration(to: .now) < localProxyRebuildInterval {
            let remaining = localProxyRebuildInterval - lastLocalProxyRebuild.duration(to: .now)
            if remaining > .zero { try await Task.sleep(for: remaining) }
        }
        lastLocalProxyRebuild = .now
        await close()
    }

    func start() async throws {
        guard proxySettingsError == nil else { throw TailnetError.unavailable }
        isSuspended = false
        let checkedProxy = needsProxyCheck
        let refreshedInProxyCheck = await checkProxyIfNeeded()
        if let closing { await closing.value }
        try Task.checkCancellation()
        guard !signingOut, !signedOut else { throw TailnetError.loginRequired }
        if localProxyDead {
            try await rebuildDeadLocalProxy()
            return try await start()
        }
        if needsRestart, (node == nil || canRebuildForRecoveryNow) {
            try await rebuildForRecovery()
            return try await start()
        }
        if let existing = node {
            let attempt = generation
            let recoveringWithinCooldown = needsRestart
            if (checkedProxy && !refreshedInProxyCheck) || state != "Running" || recoveringWithinCooldown {
                await refreshStatus(ignoreFailedRestartGate: recoveringWithinCooldown)
                try Task.checkCancellation()
                guard attempt == generation else { throw CancellationError() }
                if localProxyDead {
                    try await rebuildDeadLocalProxy()
                    return try await start()
                }
                if state == "Running" {
                    if consecutiveProbeTimeouts < 4 { needsRestart = false }
                } else if needsRestart {
                    if canRebuildForRecoveryNow {
                        try await rebuildForRecovery()
                        return try await start()
                    }
                    if state == "failed" { throw TailnetError.unavailable }
                }
            }
            if Self.startupStates.contains(state) {
                ensureNodeUp(existing, attempt: attempt)
            }
            return
        }
        let attempt = generation
        let task: Task<TailscaleNode, Error>
        if let startup { task = startup }
        else {
            state = "starting"; message = nil
            diagnostics.recordLink("node", "starting", details: ["proxyMode": proxySettings.mode.rawValue])
            let directory = directory, hostname = hostname, controlURL = controlURL, proxySettings = proxySettings, diagnostics = diagnostics
            task = Task.detached {
                try TailscaleNode.configureProxy(mode: proxySettings.mode.rawValue, address: proxySettings.address)
                try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                var protected = directory
                var values = URLResourceValues(); values.isExcludedFromBackup = true
                try protected.setResourceValues(values)
                let crashLogURL = directory.appendingPathComponent("tailscale-go-crash.log")
                Self.harvestPreviousGoCrashLog(at: crashLogURL, diagnostics: diagnostics)
                _ = TailscaleNode.configureCrashLog(path: crashLogURL.path)
                let nameFile = directory.appendingPathComponent("node-name")
                let name: String
                if FileManager.default.fileExists(atPath: nameFile.path) { name = try String(contentsOf: nameFile, encoding: .utf8) }
                else {
                    name = hostname + "-" + UUID().uuidString.prefix(6).lowercased()
                    try Data(name.utf8).write(to: nameFile, options: .atomic)
                    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: nameFile.path)
                }
                let config = Configuration(hostName: name, path: directory.path, authKey: nil,
                    controlURL: controlURL, ephemeral: false)
                return try await TailscaleNode.create(config: config, logger: nil)
            }
            startup = task
        }
        do {
            let created = try await task.value
            // close() owns cleanup of any startup it supersedes.
            guard attempt == generation else { throw CancellationError() }
            if node != nil { return }
            node = created; startup = nil
            diagnostics.recordLink("node", "created")
            ensureNodeUp(created, attempt: attempt)
            ensureWatchRunning(attempt: attempt)
            ensureHomeDERPMonitorRunning(attempt: attempt)
            startPathMonitor(attempt: attempt)
            await refreshStatus()
        } catch {
            if attempt == generation {
                diagnostics.recordLink("node", "creation-failed", error: error)
                startup = nil; state = "failed"; message = String(localized: "无法启动 Tailscale，请重试。")
            }
            throw Self.mapTailscaleError(error)
        }
    }

    private nonisolated static func harvestPreviousGoCrashLog(at url: URL, diagnostics: TailnetDiagnostics) {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return }
        let rawData: Data
        let totalSize: Int
        do {
            let attrs = try FileManager.default.attributesOfItem(atPath: url.path)
            totalSize = (attrs[.size] as? NSNumber)?.intValue ?? 0
            rawData = (try handle.read(upToCount: 64 * 1024)) ?? Data()
            try? handle.close()
        } catch {
            try? handle.close()
            return
        }
        guard !rawData.isEmpty else { return }
        if let text = String(data: rawData, encoding: .utf8) ?? String(data: rawData, encoding: .isoLatin1),
           let summary = TailnetDiagnostics.summarizeGoCrashLog(text, byteCount: max(totalSize, rawData.count)) {
            diagnostics.recordLink("goRuntime", "previous-crash", details: summary)
            diagnostics.flushAsync()
        }
        try? FileManager.default.removeItem(at: url)
    }

    private nonisolated static func mapTailscaleError(_ error: Error) -> Error {
        guard let tsError = error as? TailscaleError else { return error }
        switch tsError {
        case .invalidProxyAddress, .invalidControlURL, .invalidTimeout:
            return error
        case .badInterfaceHandle, .listenerClosed, .connectionClosed, .readFailed,
             .shortWrite, .cannotFetchIps, .posixError, .unknownPosixError, .internalError:
            return TailnetError.unavailable
        @unknown default:
            return TailnetError.unavailable
        }
    }

    private func ensureNodeUp(_ target: TailscaleNode, attempt: UUID) {
        guard up == nil, !signingOut, !signedOut, generation == attempt else { return }
        up = Task { [weak self] in
            defer {
                if let self, self.generation == attempt {
                    self.up = nil
                }
            }
            do { try await target.up() }
            catch {
                guard !Task.isCancelled, let self, self.generation == attempt else { return }
                self.diagnostics.recordLink("node", "up-failed", error: error)
                self.needsRestart = true
                self.state = "failed"
                self.message = String(localized: "Tailscale 暂未连接，请重试。")
            }
        }
    }

    func updateProxy(_ settings: TailnetProxySettings) async throws {
        let validated = try settings.validated()
        try validated.save(to: directory)
        proxySettings = validated; proxySettingsError = nil
        // Close only the network node; its saved identity and device pairing stay.
        // The Mac service refresh starts it again if remote access is enabled.
        await close()
    }

    private struct ParsedTailnetStatus: Sendable {
        let backendState: String
        let address: String?
        let authURL: URL?
        let mappedAddresses: Set<String>
        let pacError: Bool
        let controlPlaneIssue: Bool
        let controlPlaneReachabilityIssue: Bool
        let healthLines: [String]
        let routeSummary: [[String: String]]
        let hasTarget: Bool
        let selfRelay: String?
    }

    nonisolated private static func parseStatusJSON(_ data: Data, targetPeer: String?) throws -> ParsedTailnetStatus {
        let status = try JSONSerialization.jsonObject(with: data) as? [String: Any] ?? [:]
        let peers = status["Peer"] as? [String: [String: Any]]
        let mapped = Set((peers ?? [:]).values.filter { $0["InNetworkMap"] as? Bool == true }
            .flatMap { $0["TailscaleIPs"] as? [String] ?? [] })
        let backendState = status["BackendState"] as? String ?? "starting"
        let resolvedAddress = (status["TailscaleIPs"] as? [String] ?? []).first(where: TailnetEndpoint.isAddress)
        let selfNode = status["Self"] as? [String: Any]
        let rawRelay = (selfNode?["Relay"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let selfRelay = (rawRelay?.isEmpty == false) ? rawRelay : nil
        let health = status["Health"] as? [String] ?? []
        let hasPacError = health.contains { $0.localizedCaseInsensitiveContains("PAC") }
        let hasControlPlaneReachabilityIssue = health.contains { line in
            let lower = line.lowercased()
            return lower.contains("coordination server")
                || lower.contains("cannot connect to any derp")
                || lower.contains("no derp")
        }
        let hasControlPlaneIssue = hasControlPlaneReachabilityIssue || health.contains { line in
            let lower = line.lowercased()
            return lower.contains("not logged in") || lower.contains("logged out")
        }
        let resolvedAuthURL: URL?
        if let raw = status["AuthURL"] as? String, let url = URL(string: raw),
           url.scheme == "https", url.host == "login.tailscale.com" {
            resolvedAuthURL = url
        } else {
            resolvedAuthURL = nil
        }
        let routeSummary = TailnetDiagnostics.routeSummary(status, target: targetPeer)
        return ParsedTailnetStatus(
            backendState: backendState,
            address: resolvedAddress,
            authURL: resolvedAuthURL,
            mappedAddresses: mapped,
            pacError: hasPacError,
            controlPlaneIssue: hasControlPlaneIssue,
            controlPlaneReachabilityIssue: hasControlPlaneReachabilityIssue,
            healthLines: health,
            routeSummary: routeSummary,
            hasTarget: targetPeer != nil,
            selfRelay: selfRelay
        )
    }

    @ObservationIgnored private var lastHealthPacError = false

    private func applyControlPlaneHealth(_ parsed: ParsedTailnetStatus, node: TailscaleNode) {
        let isRunningIssue = parsed.backendState == "Running" && parsed.controlPlaneIssue
        // Recover prolonged NoState/Starting stalls caused by coordination-server unreachability
        // (e.g. proxy/TUN changes during startup), without misclassifying clean NeedsLogin nodes.
        let isStartupReachabilityStall = Self.startupStates.contains(parsed.backendState)
            && parsed.controlPlaneReachabilityIssue
        if isRunningIssue || isStartupReachabilityStall {
            consecutiveControlPlaneIssues += 1
            let threshold = isRunningIssue ? 2 : 3
            if consecutiveControlPlaneIssues >= threshold {
                if controlPlaneHealthy { controlPlaneHealthy = false }
                let warning = String(localized: "Tailscale 控制面暂时离线，正在自动恢复（若开启了代理请检查代理状态）。")
                if controlPlaneWarning != warning { controlPlaneWarning = warning }
                let canWakeNow = lastControlPlaneWakeAt.map { $0.duration(to: .now) >= .seconds(30) } ?? true
                if canWakeNow {
                    lastControlPlaneWakeAt = .now
                    diagnostics.recordLink(
                        "controlPlane",
                        isStartupReachabilityStall ? "startup-auto-wake-break-derp" : "auto-wake-break-derp"
                    )
                    Task { await node.wake(breakDERP: true) }
                }
            }
        } else {
            consecutiveControlPlaneIssues = 0
            if !controlPlaneHealthy { controlPlaneHealthy = true }
            if controlPlaneWarning != nil { controlPlaneWarning = nil }
        }
    }

    func refreshStatus(ignoreFailedRestartGate: Bool = false) async {
        guard let node, ignoreFailedRestartGate || !(needsRestart && state == "failed") else { return }
        if let inFlight = statusRefreshTask {
            await inFlight.value
            return
        }
        let attempt = generation
        let targetPeer = observedTargetPeer
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let data = try await node.statusJSON()
                let parsed = try await Task.detached(priority: .utility) {
                    try Self.parseStatusJSON(data, targetPeer: targetPeer)
                }.value
                guard attempt == self.generation else { return }
                self.mappedAddresses = parsed.mappedAddresses
                self.currentSelfRelay = parsed.selfRelay
                self.lastHealthPacError = parsed.pacError
                self.diagnostics.recordParsedStatus(
                    backendState: parsed.backendState,
                    healthLines: parsed.healthLines,
                    summary: parsed.routeSummary,
                    hasTarget: parsed.hasTarget
                )
                if self.state != parsed.backendState { self.state = parsed.backendState }
                if self.address != parsed.address { self.address = parsed.address }
                if self.authURL != parsed.authURL { self.authURL = parsed.authURL }
                self.applyControlPlaneHealth(parsed, node: node)
                if self.state == "Running", !self.needsRestart, self.message != nil { self.message = nil }
                if self.state == "NeedsMachineAuth" {
                    let approvalMessage = String(localized: "请在 Tailscale 管理页面允许这台设备加入。")
                    if self.message != approvalMessage { self.message = approvalMessage }
                }
            } catch {
                if !Task.isCancelled, attempt == self.generation {
                    self.diagnostics.recordLink("node", "status-failed", error: error)
                    if self.state != "failed" { self.state = "failed" }
                    let failedMessage = String(localized: "无法读取连接状态，请重试。")
                    if self.message != failedMessage { self.message = failedMessage }
                    self.needsRestart = true
                }
            }
        }
        statusRefreshTask = task
        await task.value
        if statusRefreshTask == task {
            statusRefreshTask = nil
        }
    }

    private func resumeAllReadinessWaiters() {
        guard !readinessWaiters.isEmpty else { return }
        let waiters = Array(readinessWaiters.values)
        readinessWaiters.removeAll()
        for waiter in waiters { waiter.resume() }
    }

    private func cancelReadinessWaiter(_ id: UUID) {
        if let waiter = readinessWaiters.removeValue(forKey: id) {
            waiter.resume()
        }
    }

    private func startReadinessPollIfNeeded(attempt: UUID) {
        guard readinessPollTask == nil, generation == attempt else { return }
        let pollID = UUID()
        readinessPollID = pollID
        let intervals: [Duration] = [.milliseconds(200), .milliseconds(350), .milliseconds(500)]
        readinessPollTask = Task { @MainActor [weak self] in
            defer {
                if let self, self.readinessPollID == pollID {
                    self.readinessPollTask = nil
                    self.readinessPollID = nil
                    self.resumeAllReadinessWaiters()
                }
            }
            var step = 0
            while !Task.isCancelled {
                guard let self, self.generation == attempt, !self.readinessWaiters.isEmpty else { return }
                let delay = intervals[min(step, intervals.count - 1)]
                step += 1
                do { try await Task.sleep(for: delay) } catch { return }
                guard !Task.isCancelled, self.generation == attempt else { return }
                if self.readinessWaiters.isEmpty { return }
                await self.refreshStatus()
                guard !Task.isCancelled, self.generation == attempt else { return }
                self.resumeAllReadinessWaiters()
                await Task.yield()
            }
        }
    }

    private func awaitNextStatusPoll(maxWait: Duration, attempt: UUID) async throws {
        guard maxWait > .zero else { return }
        try Task.checkCancellation()
        let waiterID = UUID()
        let deadlineTimer = Task { @MainActor [weak self] in
            try? await Task.sleep(for: maxWait)
            self?.cancelReadinessWaiter(waiterID)
        }
        defer { deadlineTimer.cancel() }
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                if Task.isCancelled || self.generation != attempt {
                    continuation.resume()
                } else {
                    self.readinessWaiters[waiterID] = continuation
                    self.startReadinessPollIfNeeded(attempt: attempt)
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.cancelReadinessWaiter(waiterID)
            }
        }
        try Task.checkCancellation()
    }

    /// Triggers Tailscale's `/localapi/v0/login-interactive` directly over tsnet's in-memory
    /// LocalClient so iOS VPN/PAC proxies or reclaimed loopback sockets can never wedge `loginURL()`.
    private static func requestLoginInteractive(_ node: TailscaleNode) async -> Bool {
        do {
            try await node.startLoginInteractiveInMemory()
            return true
        } catch {
            return false
        }
    }

    func loginURL(timeout: Duration = .seconds(30)) async throws -> URL? {
        guard !signingOut else { throw TailnetError.unavailable }
        signedOut = false
        try await start()
        let attempt = generation
        try Task.checkCancellation()
        guard let node else { throw TailnetError.unavailable }
        await refreshStatus()
        for _ in 0..<12 where Self.startupStates.contains(state) && authURL == nil {
            ensureNodeUp(node, attempt: attempt)
            try Task.checkCancellation()
            try await Task.sleep(for: .milliseconds(250))
            await refreshStatus()
        }
        try Task.checkCancellation()
        guard generation == attempt else { throw CancellationError() }
        if state == "Running" { return nil }
        if state == "NeedsMachineAuth" { throw TailnetError.approvalRequired }
        // Reopening the sheet must reuse an already issued login URL.
        if let authURL { return authURL }
        // Fire login-interactive asynchronously so a slow/proxied loopback call NEVER blocks
        // statusJSON() polling (which uses tsnet's in-memory LocalClient and receives AuthURL immediately).
        let interactiveTrigger = Task {
            let sent = await Self.requestLoginInteractive(node)
            if !sent, !Task.isCancelled {
                try? await LocalAPIClient(localNode: node, logger: nil).startLoginInteractive()
            }
        }
        defer { interactiveTrigger.cancel() }
        let deadline = ContinuousClock.now.advanced(by: timeout)
        while ContinuousClock.now < deadline {
            try Task.checkCancellation()
            guard generation == attempt else { throw CancellationError() }
            await refreshStatus()
            try Task.checkCancellation()
            guard generation == attempt else { throw CancellationError() }
            if state == "Running" { return nil }
            if state == "NeedsMachineAuth" { throw TailnetError.approvalRequired }
            if state == "failed" { throw TailnetError.unavailable }
            if let authURL { return authURL }
            if lastHealthPacError {
                message = String(localized: "系统 PAC 代理脚本无法加载或连接失败，请检查代理配置，或点右上角 ··· 使用「加密中继」。")
            }
            let remaining = ContinuousClock.now.duration(to: deadline)
            if remaining > .zero { try await Task.sleep(for: min(.milliseconds(300), remaining)) }
        }
        throw TailnetError.loginTimedOut
    }

    private func ensureReadyNode(peer: String?, awaitWarmup: Bool, maxWait: Duration? = nil) async throws -> TailscaleNode {
        let overallDeadline = maxWait.map { ContinuousClock.now.advanced(by: $0) }
        try await start()
        ensureWatchRunning(attempt: generation)
        let attempt = generation
        let sessionAttempt = sessionGeneration
        if Self.startupStates.contains(state) {
            if let node { ensureNodeUp(node, attempt: attempt) }
            let defaultDeadline = ContinuousClock.now.advanced(by: startupTimeout)
            let startupDeadline = overallDeadline.map { min($0, defaultDeadline) } ?? defaultDeadline
            while Self.startupStates.contains(state), ContinuousClock.now < startupDeadline {
                if let node { ensureNodeUp(node, attempt: attempt) }
                let remaining = ContinuousClock.now.duration(to: startupDeadline)
                guard remaining > .zero else { break }
                try await awaitNextStatusPoll(maxWait: remaining, attempt: attempt)
                guard attempt == generation else { throw CancellationError() }
            }
        }
        guard attempt == generation else { throw CancellationError() }
        guard state == "Running", let node else {
            if state == "NeedsLogin" { throw TailnetError.loginRequired }
            if state == "NeedsMachineAuth" { throw TailnetError.approvalRequired }
            // A node wedged in Stopped/Starting/NoState/failed after startup wait
            // must be recycled on the next attempt instead of trapping reconnect forever.
            if maxWait == nil {
                needsRestart = true
            }
            diagnostics.recordLink("startupWait", "node-unavailable")
            throw URLError(.notConnectedToInternet)
        }
        let isSelfAddress = peer != nil && peer == address
        if let peer, !isSelfAddress {
            observedTargetPeer = peer
            diagnostics.observePeer(peer)
        }
        // Running describes the local node. Its first netmap can still omit the
        // paired Mac. Dialing then can select a route outside the peer tunnel.
        // Skip peerMap and peer warmup when probing this node's own Tailscale IP (e.g. Mac self-check).
        if let peer, !isSelfAddress, !mappedAddresses.contains(peer) {
            await refreshStatus()
            guard attempt == generation else { throw CancellationError() }
            if !mappedAddresses.contains(peer) {
                diagnostics.recordLink("peerMap", "waiting")
                let defaultDeadline = ContinuousClock.now.advanced(by: peerMapTimeout)
                let deadline = overallDeadline.map { min($0, defaultDeadline) } ?? defaultDeadline
                while !mappedAddresses.contains(peer) {
                    guard attempt == generation else { throw CancellationError() }
                    guard state == "Running", ContinuousClock.now < deadline else {
                        // A missing remote peer is not evidence that the local listener failed.
                        needsProxyCheck = true
                        diagnostics.recordLink("peerMap", state == "Running" ? "timed-out" : "node-not-running")
                        throw URLError(.notConnectedToInternet)
                    }
                    let remaining = ContinuousClock.now.duration(to: deadline)
                    guard remaining > .zero else { continue }
                    try await awaitNextStatusPoll(maxWait: remaining, attempt: attempt)
                }
                guard attempt == generation else { throw CancellationError() }
            }
        }
        if let peer, !isSelfAddress {
            diagnostics.recordLink("peerMap", "mapped")
            startPeerWarmupIfNeeded(peer, node: node)
            if awaitWarmup {
                try await awaitPeerWarmupIfRunning(maxWait: .milliseconds(350))
                guard attempt == generation, sessionAttempt == sessionGeneration else { throw CancellationError() }
            }
        }
        return node
    }

    /// Opens an in-memory Go FFI stream directly over `tsnet.Server.Dial` + h2c/h1 lane pools,
    /// completely bypassing `URLSession`, `CFNetwork`, and `127.0.0.1` loopback sockets.
    func openDirectByteStream(
        _ request: URLRequest,
        lane: TailnetLane,
        freshProbe: Bool = false,
        timeoutMs: Int32? = nil
    ) async throws -> AgentByteStream {
        guard let originalURL = request.url, TailnetEndpoint.accepts(originalURL),
              let peerHost = originalURL.host, let peerPort = originalURL.port,
              let components = URLComponents(url: originalURL, resolvingAgainstBaseURL: false) else {
            throw TailnetError.invalidEndpoint
        }
        let resolvedTimeout: Int32 = {
            if let timeoutMs { return max(500, timeoutMs) }
            if freshProbe { return 5_000 }
            let sec = request.timeoutInterval > 0 ? request.timeoutInterval : 95
            return Int32(max(1_000, min(300_000, sec * 1_000)))
        }()
        let node: TailscaleNode
        if freshProbe {
            // Fresh probes must fail fast instead of triggering unbounded `start()` / `checkProxyIfNeeded()`.
            guard let existing = self.node, state == "Running" else { throw TailnetError.unavailable }
            let isSelfAddress = peerHost == address
            if !isSelfAddress && !mappedAddresses.contains(peerHost) {
                throw URLError(.notConnectedToInternet)
            }
            node = existing
        } else {
            node = try await ensureReadyNode(peer: peerHost, awaitWarmup: false)
        }
        let rawPath = components.percentEncodedPath.isEmpty ? "/" : components.percentEncodedPath
        let fullPath = components.percentEncodedQuery.map { "\(rawPath)?\($0)" } ?? rawPath
        let shouldReset = !freshProbe && (pendingLaneResets.remove(lane) != nil)
        let bodyIdleTimeoutMs: Int32 = freshProbe ? resolvedTimeout : (lane == .events ? 0 : 95_000)
        let directStream: TailscaleNode.DirectHTTPStream
        do {
            directStream = try await node.openDirectStream(
                peer: "\(peerHost):\(peerPort)",
                method: (request.httpMethod ?? "GET").uppercased(),
                path: fullPath,
                headers: request.allHTTPHeaderFields ?? [:],
                body: request.httpBody,
                lane: freshProbe ? "probe" : lane.rawValue,
                resetLane: shouldReset,
                timeoutMs: resolvedTimeout,
                bodyIdleTimeoutMs: bodyIdleTimeoutMs
            )
        } catch {
            var mapped = Self.mapTailscaleError(error)
            // When Swift's task is NOT cancelled, a CancellationError / URLError(.cancelled) came from
            // Go's internal http2/tsnet dial layer (e.g. a wedged node aborting at 10s), never from
            // caller cancellation. Remap it to link loss so lane reset, wake, and node-rebuild escalation engage.
            if !Task.isCancelled && AgentTransportFailure.isCancelled(mapped) {
                mapped = URLError(.networkConnectionLost)
            }
            if !AgentTransportFailure.isCancelled(mapped) {
                diagnostics.recordFailure(mapped, request: request)
                if !freshProbe { failedDirectRequest(mapped, lane: lane) }
            }
            throw mapped
        }
        if !freshProbe {
            recordDirectSuccess(lane: lane)
            diagnostics.recordAttempt(request, event: "response-headers", http: directStream.metadata.status)
        }
        let diag = diagnostics
        let chunks = Self.makeDirectChunkStream(
            directStream: directStream,
            request: request,
            freshProbe: freshProbe,
            diagnostics: diag,
            onFailure: { [weak self] mapped in
                await self?.failedDirectRequest(mapped, lane: lane)
            }
        )
        return AgentByteStream(
            status: directStream.metadata.status,
            contentType: directStream.metadata.contentType,
            retryAfter: directStream.metadata.retryAfter,
            chunks: chunks,
            cancel: { directStream.close() }
        )
    }

    /// Constructed strictly `nonisolated` so `AsyncThrowingStream`'s unfolding closure reads chunks
    /// directly off `@MainActor` without bouncing to the Main Thread on every 64 KiB body/SSE frame.
    private nonisolated static func makeDirectChunkStream(
        directStream: TailscaleNode.DirectHTTPStream,
        request: URLRequest,
        freshProbe: Bool,
        diagnostics: TailnetDiagnostics,
        onFailure: @escaping @Sendable (Error) async -> Void
    ) -> AsyncThrowingStream<Data, Error> {
        AsyncThrowingStream<Data, Error>(unfolding: {
            do {
                let chunk = try await directStream.readChunk(maxBytes: 65_536)
                if chunk == nil {
                    directStream.close()
                }
                return chunk
            } catch {
                directStream.close()
                let mapped = Self.mapTailscaleError(error)
                if !AgentTransportFailure.isCancelled(mapped) {
                    diagnostics.recordFailure(mapped, request: request, stage: "body-read")
                    if !freshProbe {
                        await onFailure(mapped)
                    }
                }
                throw mapped
            }
        })
    }

    func recordDirectProbeSuccess() {
        consecutiveProbeTimeouts = 0
    }

    private func recordDirectSuccess(lane: TailnetLane) {
        consecutiveProbeTimeouts = 0
        if lane == .interactive {
            interactiveConsecutiveTimeouts = 0
        }
    }

    private func failedDirectRequest(_ error: Error, lane: TailnetLane) {
        guard !AgentTransportFailure.isCancelled(error) else { return }
        let nsError = error as NSError
        let urlCode: URLError.Code? = nsError.domain == NSURLErrorDomain ? URLError.Code(rawValue: nsError.code) : nil
        let isTimeout = urlCode == .timedOut
        if lane == .interactive, isTimeout {
            interactiveConsecutiveTimeouts += 1
            if interactiveConsecutiveTimeouts < 2 {
                diagnostics.recordLink("interactivePool", "single-timeout-preserved", error: error)
                return
            }
            interactiveConsecutiveTimeouts = 0
            diagnostics.recordLink("interactivePool", "rotated-after-repeated-timeouts", error: error)
        }
        // Queue a one-shot lane reset consumed atomically by the next `openDirectByteStream`
        // (never also launch a racing async `resetLane` that can wipe the newly-opened retry).
        pendingLaneResets.insert(lane)
        if lane == .interactive {
            interactiveConsecutiveTimeouts = 0
            needsProxyCheck = true
            needsPeerWarmup = true
            needsWake = true
        }
    }

    func connectedSession(peer: String? = nil, lane: TailnetLane = .bulk) async throws -> URLSession {
        let node = try await ensureReadyNode(peer: peer, awaitWarmup: true)
        let attempt = generation
        let sessionAttempt = sessionGeneration
        if let cached = sessions[lane], clientProxy != nil { return cached }
        let configuration: URLSessionConfiguration
        let bridge: TailscaleNode.ClientProxyConfig
        do {
            (configuration, bridge) = try await Self.makeTailnetSessionConfiguration(node, protocolClasses: sessionProtocolClasses)
        } catch {
            let mapped = Self.mapTailscaleError(error)
            if !Task.isCancelled, !AgentTransportFailure.isCancelled(mapped), attempt == generation {
                localProxyDead = true
                needsRestart = true
            }
            throw mapped
        }
        guard attempt == generation, sessionAttempt == sessionGeneration else { throw CancellationError() }
        if let previous = clientProxy, previous != bridge {
            invalidateCachedSessions(finishTasks: false, cancelProxyCheck: false)
        }
        clientProxy = bridge
        // History and uploads must not occupy the chat connection pool.
        if let cached = sessions[lane] { return cached }
        configuration.timeoutIntervalForRequest = 95
        configuration.httpMaximumConnectionsPerHost = 12
        let created = URLSession(configuration: configuration, delegate: TailnetNoRedirects(diagnostics: diagnostics), delegateQueue: nil)
        sessions[lane] = created
        return created
    }

    private func ensureWatchRunning(attempt: UUID) {
        guard watch == nil, node != nil else { return }
        watch = Task { [weak self] in
            while !Task.isCancelled {
                guard let self, self.generation == attempt else { return }
                if self.readinessPollTask == nil && self.proxyCheck == nil && !self.needsProxyCheck {
                    await self.refreshStatus()
                }
                let interval: Duration = self.state == "Running" ? .seconds(6) : .seconds(2)
                do { try await Task.sleep(for: interval) } catch { return }
            }
        }
    }

    private func ensureHomeDERPMonitorRunning(attempt: UUID) {
        guard enableHomeDERPMonitor, homeDERPMonitorTask == nil, node != nil else { return }
        homeDERPMonitorTask = Task(priority: .utility) { [weak self] in
            guard let self else { return }
            if self.homeDERPInitialDelay > .zero {
                do { try await Task.sleep(for: self.homeDERPInitialDelay) } catch { return }
            }
            while !Task.isCancelled {
                guard self.generation == attempt else { return }
                await self.checkHomeDERPHealthOnce(attempt: attempt)
                guard !Task.isCancelled, self.generation == attempt else { return }
                let delay = max(.milliseconds(200), self.homeDERPCheckInterval)
                do { try await Task.sleep(for: delay) } catch { return }
            }
        }
    }

    /// Detects silent Home DERP packet-loss brownouts where the long-lived DERP TCP socket stays
    /// `ESTABLISHED` with `Status.Health == []` (so `applyControlPlaneHealth` never triggers),
    /// and invokes `node.wake(breakDERP: true)` to clear `autoDirectCache` and rotate to a healthy path.
    func checkHomeDERPHealthOnce(attempt: UUID? = nil) async {
        let expectedGen = attempt ?? generation
        guard generation == expectedGen,
              state == "Running",
              controlPlaneHealthy,
              let node,
              let region = currentSelfRelay, !region.isEmpty else {
            return
        }
        let regions = await loadDERPRegions(attempt: expectedGen)
        guard !Task.isCancelled, generation == expectedGen,
              let rawHosts = regions[region], !rawHosts.isEmpty else {
            return
        }
        let hosts = Array(rawHosts.prefix(4))
        let settings = proxySettings
        // Only bypass the OS proxy stack when the user explicitly chose `.direct` mode.
        // In `.auto` and `.system` modes, obey the effective OS proxy/TUN routing table so
        // healthy DERP connections riding a system HTTP/PAC/SOCKS5 proxy are never falsely
        // killed as silent brownouts.
        let primaryBypassProxy = (settings.mode == .direct)
        let prober = homeDERPHostProber ?? { host, bypassProxy in
            await Self.probeDERPHost(host, bypassProxy: bypassProxy, proxySettings: settings)
        }
        let results: [String: Bool] = await withTaskGroup(of: (String, Bool).self) { group in
            for host in hosts {
                group.addTask {
                    let ok = await prober(host, primaryBypassProxy)
                    return (host, ok)
                }
            }
            var map: [String: Bool] = [:]
            for await (host, ok) in group {
                map[host] = ok
            }
            return map
        }
        guard !Task.isCancelled, generation == expectedGen, self.node === node else { return }

        var hasExternalConnectivity = results.values.contains(true)
        if !hasExternalConnectivity {
            // Confirm host still has external network before breaking DERP so an offline Mac
            // never thrashes its Tailscale sockets.
            let controlHost = URL(string: controlURL)?.host ?? "controlplane.tailscale.com"
            hasExternalConnectivity = await prober(controlHost, primaryBypassProxy)
        }
        guard !Task.isCancelled, generation == expectedGen, self.node === node else { return }

        let evaluation = homeDERPPolicy.recordProbe(
            region: region,
            hostReachability: results,
            hasExternalConnectivity: hasExternalConnectivity
        )
        guard evaluation.shouldWakeBreakDERP else { return }
        diagnostics.recordLink(
            "homeDERP",
            "brownout-break-derp",
            details: [
                "region": region,
                "reason": evaluation.reason,
                "failed": evaluation.failedHosts.joined(separator: ","),
                "total": String(hosts.count)
            ]
        )
        await node.wake(breakDERP: true)
    }

    private func loadDERPRegions(attempt: UUID) async -> [String: [String]] {
        if let cached = cachedDERPMap, cached.fetchedAt.duration(to: .now) < .seconds(6 * 3600) {
            return cached.regions
        }
        let loader = homeDERPMapLoader ?? { [controlURL, proxySettings] in
            await Self.fetchDERPMap(controlURL: controlURL, proxySettings: proxySettings)
        }
        let fetched = await loader()
        guard !Task.isCancelled, generation == attempt, !fetched.isEmpty else {
            return cachedDERPMap?.regions ?? [:]
        }
        cachedDERPMap = (fetched, .now)
        return fetched
    }

    nonisolated private static func makeExternalProbeSession(
        bypassProxy: Bool,
        proxySettings: TailnetProxySettings,
        timeout: TimeInterval
    ) -> URLSession {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = timeout
        config.timeoutIntervalForResource = timeout + 0.5
        config.waitsForConnectivity = false
        config.urlCache = nil
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        if bypassProxy {
            config.connectionProxyDictionary = [:]
            config.proxyConfigurations = []
        } else if proxySettings.mode == .manual,
                  let comps = URLComponents(string: proxySettings.address),
                  let host = comps.host, let port = comps.port {
            #if os(macOS)
            config.connectionProxyDictionary = [
                kCFNetworkProxiesHTTPEnable as String: true,
                kCFNetworkProxiesHTTPProxy as String: host,
                kCFNetworkProxiesHTTPPort as String: port,
                kCFNetworkProxiesHTTPSEnable as String: true,
                kCFNetworkProxiesHTTPSProxy as String: host,
                kCFNetworkProxiesHTTPSPort as String: port
            ]
            #endif
        }
        return URLSession(configuration: config)
    }

    nonisolated private static func fetchDERPMap(
        controlURL: String,
        proxySettings: TailnetProxySettings
    ) async -> [String: [String]] {
        let base = URL(string: controlURL) ?? URL(string: kDefaultControlURL)!
        let url = base.appendingPathComponent("derpmap/default")
        let session = makeExternalProbeSession(
            bypassProxy: proxySettings.mode == .direct,
            proxySettings: proxySettings,
            timeout: 5
        )
        defer { session.invalidateAndCancel() }
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.timeoutInterval = 5
        guard let (data, response) = try? await session.data(for: request),
              let http = response as? HTTPURLResponse,
              (200..<300).contains(http.statusCode),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let regions = json["Regions"] as? [String: [String: Any]] else {
            return [:]
        }
        var parsed: [String: [String]] = [:]
        for region in regions.values {
            guard let code = (region["RegionCode"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
                  !code.isEmpty,
                  let nodes = region["Nodes"] as? [[String: Any]] else { continue }
            let hosts = nodes.compactMap { node -> String? in
                let host = (node["HostName"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
                return (host?.isEmpty == false) ? host : nil
            }
            if !hosts.isEmpty {
                parsed[code] = hosts
            }
        }
        return parsed
    }

    nonisolated private static func probeDERPHost(
        _ host: String,
        bypassProxy: Bool,
        proxySettings: TailnetProxySettings
    ) async -> Bool {
        guard !host.isEmpty, let url = URL(string: "https://\(host)/generate_204") else { return false }
        let session = makeExternalProbeSession(
            bypassProxy: bypassProxy,
            proxySettings: proxySettings,
            timeout: 2.5
        )
        defer { session.invalidateAndCancel() }
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.timeoutInterval = 2.5
        guard let (_, response) = try? await session.data(for: request),
              let http = response as? HTTPURLResponse else {
            return false
        }
        // DERP returns 204; controlplane root/generate_204 may return 200-404 while proving TLS + TCP health.
        return (200..<500).contains(http.statusCode)
    }

    private func startPathMonitor(attempt: UUID) {
        guard !usesExternalPathMonitor, pathMonitor == nil else { return }
        let monitor = NWPathMonitor()
        pathMonitor = monitor
        monitor.pathUpdateHandler = { [weak self] path in
            Task { @MainActor [weak self] in
                guard let self, self.generation == attempt else { return }
                self.handleNetworkPathUpdate(path)
            }
        }
        monitor.start(queue: DispatchQueue(label: "com.momoagent.tailnet.path"))
    }

    @discardableResult
    func handleNetworkPathUpdate(_ path: NWPath) -> Bool {
        let attempt = generation
        let interfaces = path.availableInterfaces.filter { path.usesInterfaceType($0.type) }
            .map { "\($0.type):\($0.name)" }.sorted().joined(separator: ",")
        let signature = "\(path.status):\(interfaces)"
        let primaryInterface: String
        if path.status != .satisfied { primaryInterface = "none" }
        else if path.usesInterfaceType(.wiredEthernet) { primaryInterface = "wired" }
        else if path.usesInterfaceType(.wifi) { primaryInterface = "wifi" }
        else if path.usesInterfaceType(.cellular) { primaryInterface = "cellular" }
        else { primaryInterface = "other" }
        let vpnInterfaces: [String] = path.status == .satisfied
            ? path.availableInterfaces
                .filter { $0.type == .other && path.usesInterfaceType(.other) }
                .map(\.name)
                .sorted()
            : []
        let decision = NetworkPathChangeEvaluator.evaluate(
            previousSignature: lastPathSignature,
            previousPrimary: lastPrimaryInterface,
            previousVPNInterfaces: lastVPNInterfaces,
            signature: signature,
            primaryInterface: primaryInterface,
            vpnInterfaces: vpnInterfaces,
            satisfied: path.status == .satisfied
        )
        self.lastPathSignature = signature
        self.lastPrimaryInterface = primaryInterface
        self.lastVPNInterfaces = vpnInterfaces
        let types = [NWInterface.InterfaceType.wifi, .cellular, .wiredEthernet, .loopback, .other]
            .filter { path.usesInterfaceType($0) }.map { String(describing: $0) }
        var details = [
            "interfaces": types.joined(separator: ","), "expensive": String(path.isExpensive),
            "constrained": String(path.isConstrained)
        ]
        if !vpnInterfaces.isEmpty { details["vpn"] = vpnInterfaces.joined(separator: ",") }
        if path.status == .unsatisfied { details["reason"] = String(describing: path.unsatisfiedReason) }
        self.diagnostics.recordLink("networkPath", String(describing: path.status), details: details)
        guard decision.signatureChanged else {
            if !self.isSuspended { self.pathSnapshotStaleFromSuspension = false }
            return false
        }
        let wasStaleFromSuspension = self.pathSnapshotStaleFromSuspension
        if !self.isSuspended {
            self.pathSnapshotStaleFromSuspension = false
        }
        if path.status == .unsatisfied {
            self.invalidateCachedSessions(finishTasks: false)
        }
        if self.node != nil, decision.shouldBreakDERPAndReset {
            let coveredByPostSuspensionBreakDERP = wasStaleFromSuspension && path.status == .satisfied
                && ((self.proxyCheck != nil && self.activeProxyCheckWakeLevel >= .breakDERP)
                    || self.wakeBreakDERP
                    || (self.lastBreakDERPCompletedAt.map { $0.duration(to: .now) < .seconds(3) } ?? false))
            if coveredByPostSuspensionBreakDERP {
                self.diagnostics.recordLink("networkPath", "coalesced-post-suspension-break-derp")
                return false
            }
            // Break DERP sockets and flush proxy/PAC caches when the primary interface switches,
            // a VPN/TUN (`utun*`) interface appears or disappears, or connectivity drops — while
            // still ignoring benign iOS Wi-Fi Assist secondary cellular toggles.
            self.homeDERPPolicy.reset()
            self.needsProxyCheck = true
            self.needsWake = true
            self.wakeBreakDERP = true
            self.needsPeerWarmup = true
            self.lastPeerWarmupAt = nil
            self.lastBreakDERPCompletedAt = nil
            if path.status == .satisfied && !self.isSuspended {
                // Keep healthy 127.0.0.1 loopback URLSessions alive so WireGuard magicsock roams
                // seamlessly across Wi-Fi/Cellular/VPN changes without dropping active SSE streams;
                // rebind/restun/break-derp-conns and verify the local bridge in the background.
                Task { @MainActor [weak self] in
                    guard let self, self.generation == attempt, !self.isSuspended else { return }
                    await self.checkProxyIfNeeded()
                }
            }
        }
        return decision.shouldBreakDERPAndReset
    }

    private func invalidateCachedSessions(finishTasks: Bool, cancelProxyCheck: Bool = true) {
        sessionGeneration = UUID()
        interactiveConsecutiveTimeouts = 0
        if cancelProxyCheck {
            proxyCheck?.cancel(); proxyCheck = nil; proxyCheckID = nil
            activeProxyCheckWakeLevel = .none
            resumeAllProxyCheckWaiters()
        }
        let existing = sessions.values
        sessions.removeAll()
        for item in existing {
            if finishTasks { item.finishTasksAndInvalidate() }
            else { item.invalidateAndCancel() }
        }
    }

    private func resumeAllPeerWarmupWaiters() {
        guard !peerWarmupWaiters.isEmpty else { return }
        let waiters = Array(peerWarmupWaiters.values)
        peerWarmupWaiters.removeAll()
        for waiter in waiters { waiter.resume() }
    }

    private func cancelPeerWarmupWaiter(_ id: UUID) {
        if let waiter = peerWarmupWaiters.removeValue(forKey: id) {
            waiter.resume()
        }
    }

    private func awaitPeerWarmupIfRunning(maxWait: Duration) async throws {
        guard peerWarmup != nil else { return }
        let budget = min(peerWarmupTimeout, maxWait)
        guard budget > .zero else { return }
        try Task.checkCancellation()
        let waiterID = UUID()
        let deadlineTimer = Task { @MainActor [weak self] in
            try? await Task.sleep(for: budget)
            self?.cancelPeerWarmupWaiter(waiterID)
        }
        defer { deadlineTimer.cancel() }
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                if self.peerWarmup == nil || Task.isCancelled {
                    continuation.resume()
                } else {
                    self.peerWarmupWaiters[waiterID] = continuation
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.cancelPeerWarmupWaiter(waiterID)
            }
        }
        try Task.checkCancellation()
    }

    func suspendSessions() {
        isSuspended = true
        lastBreakDERPCompletedAt = nil
        pathSnapshotStaleFromSuspension = true
        diagnostics.recordLink("activity", "suspended")
        watch?.cancel(); watch = nil
        statusRefreshTask?.cancel(); statusRefreshTask = nil
        readinessPollTask?.cancel(); readinessPollTask = nil; readinessPollID = nil
        resumeAllReadinessWaiters()
        peerWarmup?.cancel(); peerWarmup = nil; peerWarmupID = nil
        resumeAllPeerWarmupWaiters()
        if usesDirectInMemoryStream {
            pendingLaneResets = Set(TailnetLane.allCases)
        }
        invalidateCachedSessions(finishTasks: false)
        if node != nil {
            needsProxyCheck = true
            needsWake = true
            needsPeerWarmup = true
            lastPeerWarmupAt = nil
        }
    }

    func prewarm(peer: String?) {
        guard !signingOut, !signedOut, proxySettingsError == nil else { return }
        Task { [weak self] in
            guard let self else { return }
            if self.usesDirectInMemoryStream {
                _ = try? await self.ensureReadyNode(peer: peer, awaitWarmup: false)
            } else {
                _ = try? await self.connectedSession(peer: peer, lane: .interactive)
            }
        }
    }

    /// Arms a fresh DERP + Go h2c lane reset before a notification-tap snapshot opens so the
    /// first request never races ahead on a half-open background socket or a `breakDERP: false` prewarm.
    @discardableResult
    func prepareForNotificationWake(peer: String?) -> Bool {
        prepareBreakDERPWake(peer: peer, activity: "notification-wake")
    }

    /// Arms a fresh DERP + Go h2c lane reset synchronously when returning from a long suspension
    /// before `RemoteTaskStore.foreground()` starts outbox/attachment uploads, so uploads share the
    /// single `breakDERP` wake instead of being killed mid-body by a racing `longForeground` probe.
    @discardableResult
    func prepareForLongForegroundWake(peer: String?) -> Bool {
        prepareBreakDERPWake(peer: peer, activity: "long-foreground-wake")
    }

    private func prepareBreakDERPWake(peer: String?, activity: String) -> Bool {
        guard !signingOut, !signedOut, proxySettingsError == nil else { return false }
        guard let existing = node else {
            prewarm(peer: peer)
            return false
        }
        isSuspended = false
        diagnostics.recordLink("activity", activity)
        let checkLoopbackBridge = !usesDirectInMemoryStream || clientProxy != nil
        let coveredByInFlightBreakDERP = proxyCheck != nil && activeProxyCheckWakeLevel >= .breakDERP
        let coveredByRecentBreakDERP = !checkLoopbackBridge
            && !needsProxyCheck && !localProxyDead && !needsRestart
            && (lastBreakDERPCompletedAt.map { $0.duration(to: .now) < .seconds(3) } ?? false)
        var armedFreshBreakDERP = false
        if !coveredByInFlightBreakDERP && !coveredByRecentBreakDERP {
            if !usesDirectInMemoryStream {
                pendingLaneResets = Set(TailnetLane.allCases)
            } else {
                // `node.wake(breakDERP: true)` invokes Go `bridge.resetUpstream()` atomically before
                // resuming waiters, so clearing per-lane resets avoids concurrent `.interactive` dials
                // racing `lane.reset()` against each other.
                pendingLaneResets.removeAll()
            }
            recovery.requestWake(.breakDERP)
            recovery.peerWarmupNeeded = true
            lastPeerWarmupAt = nil
            armedFreshBreakDERP = true
        }
        if Self.startupStates.contains(state) {
            ensureNodeUp(existing, attempt: generation)
        }
        ensureWatchRunning(attempt: generation)
        return armedFreshBreakDERP
    }

    /// Verify and rebind any iOS-reclaimed local bridge listener (in <1ms without restarting tsnet)
    /// and wake magicsock before foreground chat/context streams open.
    /// Pass `breakDERP: true` after long iOS background suspensions or manual reconnects so half-open
    /// DERP TCP sockets and stale Go h2c pools are replaced on the first probe instead of timing out twice.
    /// Returns `true` when this call armed a fresh `breakDERP` wake (as opposed to coalescing with one).
    @discardableResult
    func ensureForegroundReady(peer: String? = nil, breakDERP: Bool = false, forceWake: Bool = false) async -> Bool {
        isSuspended = false
        diagnostics.recordLink("activity", breakDERP ? "long-foreground-check" : "foreground-check")
        guard !signingOut, !signedOut, proxySettingsError == nil else { return false }
        var armedFreshBreakDERP = false
        if let existing = node {
            let checkLoopbackBridge = !usesDirectInMemoryStream || clientProxy != nil
            let requestedWake: RecoveryState.WakeLevel = breakDERP ? .breakDERP : .rebindAndRestun
            let coveredByInFlightWake = !forceWake && proxyCheck != nil && activeProxyCheckWakeLevel >= requestedWake
            let coveredByPendingArmedWake = !forceWake && needsProxyCheck && needsWake && (!breakDERP || wakeBreakDERP)
            let coveredByRecentBreakDERP = !forceWake && !checkLoopbackBridge
                && !needsProxyCheck && !localProxyDead && !needsRestart
                && (lastBreakDERPCompletedAt.map { $0.duration(to: .now) < .seconds(3) } ?? false)
            if !coveredByInFlightWake && !coveredByPendingArmedWake && !coveredByRecentBreakDERP {
                if breakDERP {
                    if !usesDirectInMemoryStream {
                        pendingLaneResets = Set(TailnetLane.allCases)
                    } else {
                        pendingLaneResets.removeAll()
                    }
                    armedFreshBreakDERP = true
                }
                needsProxyCheck = true
                needsWake = true
                if breakDERP {
                    wakeBreakDERP = true
                }
                needsPeerWarmup = true
                lastPeerWarmupAt = nil
            }
            if Self.startupStates.contains(state) {
                ensureNodeUp(existing, attempt: generation)
            }
            ensureWatchRunning(attempt: generation)
            _ = await checkProxyIfNeeded()
            if localProxyDead || (needsRestart && canRebuildForRecoveryNow) {
                try? await start()
            }
            if let peer, TailnetEndpoint.isAddress(peer), state == "Running",
               let currentNode = node, mappedAddresses.contains(peer) {
                startPeerWarmupIfNeeded(peer, node: currentNode)
            }
        } else {
            try? await start()
            if let peer, TailnetEndpoint.isAddress(peer), state == "Running",
               let currentNode = node, mappedAddresses.contains(peer) {
                startPeerWarmupIfNeeded(peer, node: currentNode)
            }
        }
        return armedFreshBreakDERP
    }

    func prepareForForeground(peer: String? = nil) {
        isSuspended = false
        diagnostics.recordLink("activity", "foreground-check")
        // iOS can reclaim the loopback listener while suspended even if LocalAPI says Running;
        // ensureClientProxy rebinds only the local listener in <1ms while keeping tsnet warm.
        if let existing = node {
            needsProxyCheck = true
            needsWake = true
            needsPeerWarmup = true
            lastPeerWarmupAt = nil
            if Self.startupStates.contains(state) {
                ensureNodeUp(existing, attempt: generation)
            }
            ensureWatchRunning(attempt: generation)
            if let peer, TailnetEndpoint.isAddress(peer) {
                let attempt = generation
                Task { [weak self] in
                    guard let self, self.generation == attempt else { return }
                    await self.checkProxyIfNeeded()
                    guard self.generation == attempt, self.state == "Running",
                          let currentNode = self.node, self.mappedAddresses.contains(peer) else { return }
                    self.startPeerWarmupIfNeeded(peer, node: currentNode)
                }
            }
        }
    }

    /// Called after host system sleep/wake (e.g. macOS `didWakeNotification`) where existing
    /// DERP TCP sockets through proxies/NAT are frequently half-open even though interfaces stay up.
    func prepareForSystemWake() {
        isSuspended = false
        diagnostics.recordLink("activity", "system-wake")
        if !usesDirectInMemoryStream {
            pendingLaneResets = Set(TailnetLane.allCases)
        } else {
            pendingLaneResets.removeAll()
        }
        invalidateCachedSessions(finishTasks: false, cancelProxyCheck: false)
        guard let existing = node else { return }
        homeDERPPolicy.reset()
        recovery.requestWake(.breakDERP)
        recovery.peerWarmupNeeded = true
        lastPeerWarmupAt = nil
        lastBreakDERPCompletedAt = nil
        if Self.startupStates.contains(state) {
            ensureNodeUp(existing, attempt: generation)
        }
        ensureWatchRunning(attempt: generation)
        let attempt = generation
        Task { @MainActor [weak self] in
            guard let self, self.generation == attempt else { return }
            await self.checkProxyIfNeeded()
        }
    }

    func restartForRecovery() async {
        guard !signingOut, !signedOut else { return }
        try? await rebuildForRecovery()
    }

    private func rebuildForRecovery() async throws {
        if let lastRecoveryRestart, lastRecoveryRestart.duration(to: .now) < recoveryRestartInterval { throw TailnetError.unavailable }
        lastRecoveryRestart = .now
        await close()
    }

    func recordSessionSuccess(_ pool: URLSession) {
        consecutiveProbeTimeouts = 0
        if pool === sessions[.interactive] {
            interactiveConsecutiveTimeouts = 0
        }
    }

    /// Invoked when a supervisor probe (e.g. `probeCapabilities`) times out or hits a link failure,
    /// since task-group timeout cancellation causes `EmbeddedTailnetTransport` to see `CancellationError`
    /// and skip `failedRequest`. Escalates deterministically: lane reset -> break DERP -> node rebuild.
    func recordProbeFailure(_ error: Error, lane: TailnetLane = .interactive) {
        consecutiveProbeTimeouts += 1
        if let dead = sessions.removeValue(forKey: lane) {
            dead.finishTasksAndInvalidate()
        }
        let resetAllLanes = consecutiveProbeTimeouts >= 2
        // Queue one-shot lane resets consumed atomically by the next dial (never spawn an unawaited
        // async `resetLane` that can race against and wipe the immediately-following recovery probe).
        if resetAllLanes {
            pendingLaneResets = Set(TailnetLane.allCases)
        } else {
            pendingLaneResets.insert(lane)
        }
        if lane == .interactive { interactiveConsecutiveTimeouts = 0 }
        recovery.requestWake(.rebindAndRestun)
        recovery.peerWarmupNeeded = true
        lastPeerWarmupAt = nil
        lastBreakDERPCompletedAt = nil
        let outcome: String
        if resetAllLanes {
            recovery.requestWake(.breakDERP)
            invalidateCachedSessions(finishTasks: false, cancelProxyCheck: false)
            if consecutiveProbeTimeouts >= 4, canRebuildForRecoveryNow {
                recovery.requestRestart(.recovery)
                outcome = "escalated-node-rebuild"
            } else {
                outcome = "escalated-break-derp"
            }
        } else {
            outcome = "lane-reset"
        }
        diagnostics.recordLink(
            "probeFailure",
            outcome,
            details: ["lane": lane.rawValue, "count": String(consecutiveProbeTimeouts)],
            error: error
        )
    }

    func bridgeRequest(for request: URLRequest, using pool: URLSession) throws -> URLRequest {
        guard let lane = sessions.first(where: { $0.value === pool })?.key, let bridge = clientProxy else { throw URLError(.networkConnectionLost) }
        guard let originalURL = request.url, TailnetEndpoint.accepts(originalURL),
              let peerHost = originalURL.host, let peerPort = originalURL.port else {
            throw TailnetError.invalidEndpoint
        }
        let parts = bridge.address.split(separator: ":", maxSplits: 1)
        guard parts.count == 2, let bridgePort = Int(parts[1]) else {
            throw URLError(.cannotConnectToHost)
        }
        guard var components = URLComponents(url: originalURL, resolvingAgainstBaseURL: false) else {
            throw TailnetError.invalidEndpoint
        }
        components.scheme = "http"
        components.host = String(parts[0])
        components.port = bridgePort
        guard let bridgedURL = components.url else { throw TailnetError.invalidEndpoint }
        var bridged = request
        bridged.url = bridgedURL
        bridged.setValue(bridge.token, forHTTPHeaderField: "X-MoMo-Local-Proxy-Auth")
        bridged.setValue("\(peerHost):\(peerPort)", forHTTPHeaderField: "X-MoMo-Tailnet-Peer")
        bridged.setValue(lane.rawValue, forHTTPHeaderField: "X-MoMo-Lane")
        if pendingLaneResets.remove(lane) != nil {
            bridged.setValue("1", forHTTPHeaderField: "X-MoMo-Reset-Lane")
        }
        return bridged
    }

    func dataTask(for request: URLRequest, using pool: URLSession) throws -> URLSessionDataTask {
        // Foundation raises an Objective-C exception if a task is created after invalidation.
        // Check ownership, rewrite to the local h2c bridge, and create the task on the same actor that retires pools.
        let bridged = try bridgeRequest(for: request, using: pool)
        return pool.dataTask(with: bridged)
    }

    private static func makeTailnetSessionConfiguration(_ node: TailscaleNode, protocolClasses: [AnyClass]? = nil) async throws -> (URLSessionConfiguration, TailscaleNode.ClientProxyConfig) {
        // Use .ephemeral with direct loopback connectionProxyDictionary = [:] and proxyConfigurations = []
        // to the node's rebindable 127.0.0.1 HTTP-to-h2c bridge. Loopback 127.0.0.1 is exempt from ATS
        // and completely bypasses system VPN/PAC proxies and CFNetwork SOCKS5 -1000 errors.
        let bridge = try await node.ensureClientProxy(forceRebind: false)
        let configuration = URLSessionConfiguration.ephemeral
        Self.isolateTailnetProxyConfiguration(configuration)
        if let protocolClasses {
            configuration.protocolClasses = protocolClasses
        }
        return (configuration, bridge)
    }

    private static func isolateTailnetProxyConfiguration(_ configuration: URLSessionConfiguration) {
        configuration.connectionProxyDictionary = [:]
        configuration.proxyConfigurations = []
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.urlCredentialStorage = nil
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
    }

    func failedRequest(_ error: Error, session failedSession: URLSession) {
        guard let lane = sessions.first(where: { $0.value === failedSession })?.key else { return }
        guard !AgentTransportFailure.isCancelled(error) else { return }
        let nsError = error as NSError
        let urlCode: URLError.Code? = nsError.domain == NSURLErrorDomain ? URLError.Code(rawValue: nsError.code) : nil
        let isTimeout = urlCode == .timedOut
        let shouldInvalidate: Bool
        if let code = urlCode {
            shouldInvalidate = [
                .badURL, .timedOut, .cannotConnectToHost, .networkConnectionLost,
                .notConnectedToInternet, .appTransportSecurityRequiresSecureConnection
            ].contains(code)
        } else {
            shouldInvalidate = AgentTransportFailure.isSocketOrLinkFailure(error)
        }
        guard shouldInvalidate else { return }
        if lane == .interactive, isTimeout {
            interactiveConsecutiveTimeouts += 1
            if interactiveConsecutiveTimeouts < 2 {
                // Do not nuke the live interactive SSE/chat pool on a single slow RPC timeout.
                diagnostics.recordLink("interactivePool", "single-timeout-preserved", error: error)
                return
            }
            interactiveConsecutiveTimeouts = 0
            diagnostics.recordLink("interactivePool", "rotated-after-repeated-timeouts", error: error)
        }
        sessions.removeValue(forKey: lane)
        pendingLaneResets.insert(lane)
        if lane == .interactive { interactiveConsecutiveTimeouts = 0 }
        failedSession.finishTasksAndInvalidate()
        // A single lane losing its stream does not imply a change to the shared network path.
        needsProxyCheck = true
        if !sessions.isEmpty, isTimeout || urlCode == .networkConnectionLost {
            diagnostics.recordLink("lanePool", "rotated-isolated", details: ["lane": lane.rawValue], error: error)
            return
        }
        if !isTimeout || lane == .interactive {
            needsPeerWarmup = true
            if urlCode == .cannotConnectToHost || urlCode == .networkConnectionLost || urlCode == .notConnectedToInternet || isTimeout {
                needsWake = true
            }
        }
    }

    private enum PeerPingOutcome: Sendable {
        case reachable
        case retryableFailure
        case unsupported
    }

    private func startPeerWarmupIfNeeded(_ peer: String, node: TailscaleNode) {
        guard peerWarmup == nil, needsPeerWarmup, TailnetEndpoint.isAddress(peer) else { return }
        if let last = lastPeerWarmupAt, last.duration(to: .now) < .seconds(5) {
            needsPeerWarmup = false
            return
        }
        needsPeerWarmup = false
        lastPeerWarmupAt = .now
        let timeout = peerWarmupTimeout
        let diagnostics = self.diagnostics
        let warmupID = UUID()
        peerWarmupID = warmupID
        // The mapped peer can accept HTTP while discovery looks for a faster route.
        peerWarmup = Task { [weak self] in
            defer {
                if let self, self.peerWarmupID == warmupID {
                    self.peerWarmup = nil
                    self.peerWarmupID = nil
                    self.resumeAllPeerWarmupWaiters()
                }
            }
            do {
                try Task.checkCancellation()
                @Sendable func ping(_ kind: String, limit: TimeInterval) async -> PeerPingOutcome {
                    let timeoutMs = Int32(max(200, min(15_000, Int(limit * 1000))))
                    let data: Data
                    do {
                        data = try await node.ping(peer: peer, kind: kind, timeoutMs: timeoutMs)
                    } catch {
                        if !Task.isCancelled { diagnostics.recordLink(kind, "probe-request-failed", error: error) }
                        return .unsupported
                    }
                    guard let payload = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                        diagnostics.recordLink(kind, "invalid-response")
                        return .unsupported
                    }
                    let err = payload["Err"] as? String ?? ""
                    let route: String
                    if (payload["DERPRegionID"] as? Int ?? 0) > 0 { route = "derp" }
                    else if !(payload["Endpoint"] as? String ?? "").isEmpty { route = "direct" }
                    else { route = "unknown" }
                    diagnostics.recordLink(kind, err.isEmpty ? "reachable" : "peer-error",
                                           details: err.isEmpty ? ["route": route] : [:])
                    return err.isEmpty ? .reachable : .retryableFailure
                }
                let seconds = max(0.2, Double(timeout.components.seconds) + Double(timeout.components.attoseconds) / 1e18)
                // Wake magicsock DERP + direct UDP discovery and confirm WireGuard tunnel readiness
                // via tsnet's in-memory LocalClient.
                await withTaskGroup(of: Bool.self) { group in
                    group.addTask {
                        _ = await ping("disco", limit: min(2.5, seconds))
                        return false
                    }
                    group.addTask {
                        switch await ping("TSMP", limit: max(0.2, seconds * 0.65)) {
                        case .reachable, .unsupported:
                            return true
                        case .retryableFailure:
                            guard !Task.isCancelled else { return true }
                            try? await Task.sleep(for: .milliseconds(200))
                            guard !Task.isCancelled else { return true }
                            _ = await ping("TSMP", limit: max(0.2, seconds * 0.45))
                            return true
                        }
                    }
                    group.addTask {
                        do { try await Task.sleep(for: timeout) }
                        catch { return false }
                        diagnostics.recordLink("peerWarmup", "deadline")
                        return true
                    }
                    while let finished = await group.next() {
                        if finished {
                            group.cancelAll()
                            break
                        }
                    }
                }
            } catch {
                if !Task.isCancelled { diagnostics.recordLink("peerWarmup", "setup-failed", error: error) }
            }
        }
    }

    private func resumeAllProxyCheckWaiters() {
        guard !proxyCheckWaiters.isEmpty else { return }
        let waiters = Array(proxyCheckWaiters.values)
        proxyCheckWaiters.removeAll()
        for waiter in waiters { waiter.resume() }
    }

    private func cancelProxyCheckWaiter(_ id: UUID) {
        if let waiter = proxyCheckWaiters.removeValue(forKey: id) {
            waiter.resume()
        }
    }

    private func awaitCurrentProxyCheck() async {
        guard proxyCheck != nil, !Task.isCancelled else { return }
        let waiterID = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                if self.proxyCheck == nil || Task.isCancelled {
                    continuation.resume()
                } else {
                    self.proxyCheckWaiters[waiterID] = continuation
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                self?.cancelProxyCheckWaiter(waiterID)
            }
        }
    }

    @discardableResult
    private func checkProxyIfNeeded() async -> Bool {
        var passes = 0
        var refreshedStatus = false
        while passes < 3 {
            if proxyCheck != nil {
                await awaitCurrentProxyCheck()
                if lastProxyCheckRefreshedStatus { refreshedStatus = true }
                if Task.isCancelled || !needsProxyCheck || node == nil || localProxyDead { return refreshedStatus }
                passes += 1
                continue
            }
            guard needsProxyCheck, let node else { return refreshedStatus }
            passes += 1
            needsProxyCheck = false
            let shouldWake = needsWake
            let breakDERP = wakeBreakDERP
            needsWake = false
            wakeBreakDERP = false
            let attempt = generation
            let checkID = UUID()
            proxyCheckID = checkID
            lastProxyCheckRefreshedStatus = false
            activeProxyCheckWakeLevel = shouldWake ? (breakDERP ? .breakDERP : .rebindAndRestun) : .none
            let checkLoopbackBridge = !usesDirectInMemoryStream || clientProxy != nil
            let task = Task { [weak self] in
                defer {
                    if let self, self.generation == attempt, self.proxyCheckID == checkID {
                        self.proxyCheck = nil
                        self.proxyCheckID = nil
                        self.activeProxyCheckWakeLevel = .none
                        self.resumeAllProxyCheckWaiters()
                    }
                }
                if checkLoopbackBridge {
                    do {
                        let bridge = try await node.ensureClientProxy(forceRebind: false)
                        guard !Task.isCancelled, let self, self.generation == attempt, self.proxyCheckID == checkID else {
                            if let self, self.generation == attempt, self.proxyCheckID == checkID {
                                self.needsProxyCheck = true
                                if shouldWake { self.needsWake = true }
                                if breakDERP { self.wakeBreakDERP = true }
                            }
                            return
                        }
                        let rebound = self.clientProxy != nil && self.clientProxy != bridge
                        self.clientProxy = bridge
                        self.localProxyDead = false
                        if rebound {
                            self.invalidateCachedSessions(finishTasks: false, cancelProxyCheck: false)
                            self.diagnostics.recordLink("localProxy", "rebound")
                        } else {
                            self.diagnostics.recordLink("localProxy", "reachable")
                        }
                    } catch {
                        if !Task.isCancelled, !AgentTransportFailure.isCancelled(error),
                           let self, self.generation == attempt, self.proxyCheckID == checkID {
                            self.diagnostics.recordLink("localProxy", "restart-required", error: error)
                            self.localProxyDead = true
                            self.needsRestart = true
                        } else if let self, self.generation == attempt, self.proxyCheckID == checkID {
                            self.needsProxyCheck = true
                            if shouldWake { self.needsWake = true }
                            if breakDERP { self.wakeBreakDERP = true }
                        }
                        return
                    }
                } else {
                    guard !Task.isCancelled, let self, self.generation == attempt, self.proxyCheckID == checkID else {
                        if let self, self.generation == attempt, self.proxyCheckID == checkID {
                            self.needsProxyCheck = true
                            if shouldWake { self.needsWake = true }
                            if breakDERP { self.wakeBreakDERP = true }
                        }
                        return
                    }
                    self.localProxyDead = false
                }
                if shouldWake {
                    await node.wake(breakDERP: breakDERP)
                    guard !Task.isCancelled, let self, self.generation == attempt, self.proxyCheckID == checkID else {
                        if let self, self.generation == attempt, self.proxyCheckID == checkID {
                            self.needsProxyCheck = true
                            if shouldWake { self.needsWake = true }
                            if breakDERP { self.wakeBreakDERP = true }
                        }
                        return
                    }
                    if breakDERP {
                        self.lastBreakDERPCompletedAt = .now
                        if self.usesDirectInMemoryStream {
                            // Go `TsnetMoMoWake(..., breakDERP=1)` already called `bridge.resetUpstream()`
                            // synchronously before returning; clear pending per-lane resets so concurrent
                            // waiters do not race `lane.reset()` against each other after unblocking.
                            self.pendingLaneResets.removeAll()
                        }
                    }
                    self.diagnostics.recordLink("nodeWake", breakDERP ? "rebind-restun-break-derp" : "rebind-restun")
                }
                do {
                    let targetPeer = self?.observedTargetPeer
                    let data = try await node.statusJSON()
                    guard !Task.isCancelled, let self, self.generation == attempt, self.proxyCheckID == checkID else { return }
                    let parsed = try await Task.detached(priority: .utility) {
                        try Self.parseStatusJSON(data, targetPeer: targetPeer)
                    }.value
                    guard !Task.isCancelled, self.generation == attempt, self.proxyCheckID == checkID else { return }
                    self.mappedAddresses = parsed.mappedAddresses
                    self.currentSelfRelay = parsed.selfRelay
                    self.lastHealthPacError = parsed.pacError
                    self.lastProxyCheckRefreshedStatus = true
                    self.diagnostics.recordParsedStatus(
                        backendState: parsed.backendState,
                        healthLines: parsed.healthLines,
                        summary: parsed.routeSummary,
                        hasTarget: parsed.hasTarget
                    )
                    if self.state != parsed.backendState { self.state = parsed.backendState }
                    if self.address != parsed.address { self.address = parsed.address }
                    if self.authURL != parsed.authURL { self.authURL = parsed.authURL }
                    self.applyControlPlaneHealth(parsed, node: node)
                    if parsed.backendState == "Running" {
                        if self.consecutiveProbeTimeouts < 4 {
                            self.needsRestart = false
                        }
                        if self.message != nil { self.message = nil }
                    } else if Self.startupStates.contains(parsed.backendState) {
                        self.ensureNodeUp(node, attempt: attempt)
                    }
                } catch {
                    if !Task.isCancelled, !AgentTransportFailure.isCancelled(error),
                       let self, self.generation == attempt, self.proxyCheckID == checkID {
                        // A statusJSON failure never implies a dead loopback listener;
                        // gate any node recycle behind the normal recovery cooldown.
                        self.diagnostics.recordLink("node", "status-check-failed", error: error)
                        self.needsRestart = true
                    } else if let self, self.generation == attempt, self.proxyCheckID == checkID {
                        self.needsProxyCheck = true
                        if shouldWake { self.needsWake = true }
                        if breakDERP { self.wakeBreakDERP = true }
                    }
                }
            }
            proxyCheck = task
            await awaitCurrentProxyCheck()
            if lastProxyCheckRefreshedStatus { refreshedStatus = true }
            if Task.isCancelled || generation != attempt || !needsProxyCheck || self.node == nil || localProxyDead {
                return refreshedStatus
            }
        }
        return refreshedStatus
    }

    func close() async {
        if let closing { await closing.value; return }
        diagnostics.recordLink("node", "closing")
        generation = UUID(); watch?.cancel(); watch = nil; up?.cancel(); up = nil
        homeDERPMonitorTask?.cancel(); homeDERPMonitorTask = nil
        homeDERPPolicy.reset(); currentSelfRelay = nil
        pathMonitor?.cancel(); pathMonitor = nil; lastPathSignature = nil; lastPrimaryInterface = nil; lastVPNInterfaces = nil
        needsRestart = false; localProxyDead = false; needsProxyCheck = false
        needsWake = false; wakeBreakDERP = false; clientProxy = nil; interactiveConsecutiveTimeouts = 0
        consecutiveProbeTimeouts = 0; pendingLaneResets.removeAll()
        consecutiveControlPlaneIssues = 0; lastControlPlaneWakeAt = nil; controlPlaneHealthy = true; controlPlaneWarning = nil
        peerWarmup?.cancel(); peerWarmup = nil; peerWarmupID = nil; needsPeerWarmup = true; lastPeerWarmupAt = nil
        resumeAllPeerWarmupWaiters()
        proxyCheck?.cancel(); proxyCheck = nil; proxyCheckID = nil
        activeProxyCheckWakeLevel = .none
        lastBreakDERPCompletedAt = nil
        lastProxyCheckRefreshedStatus = false
        pathSnapshotStaleFromSuspension = false
        resumeAllProxyCheckWaiters()
        statusRefreshTask?.cancel(); statusRefreshTask = nil
        readinessPollTask?.cancel(); readinessPollTask = nil; readinessPollID = nil
        resumeAllReadinessWaiters()
        observedTargetPeer = nil
        isSuspended = false
        invalidateCachedSessions(finishTasks: false)
        let pending = startup
        let old = node; node = nil; startup = nil
        state = "stopped"; authURL = nil; address = nil; mappedAddresses.removeAll()
        let cleanup = Task {
            if let old { try? await old.close() }
            else if let pending, let created = try? await pending.value { try? await created.close() }
        }
        closing = cleanup
        await cleanup.value
        if closing == cleanup { closing = nil }
    }

    func logout() async throws {
        guard !signingOut else { return }
        try await start()
        signingOut = true
        defer { signingOut = false }
        invalidateCachedSessions(finishTasks: false)
        if let node { try await node.logout() }
        signedOut = true
        await close(); message = nil
    }

}

/// Deterministic path-change classifier for `NWPathMonitor`: triggers socket/cache resets on
/// primary interface switches, VPN/TUN (`.other`) interface toggles, or `.unsatisfied` drops,
/// while ignoring benign secondary cellular toggles alongside active Wi-Fi (iOS Wi-Fi Assist).
struct NetworkPathChangeEvaluator: Sendable {
    struct Decision: Equatable, Sendable {
        let signatureChanged: Bool
        let primaryChanged: Bool
        let vpnChanged: Bool
        let shouldBreakDERPAndReset: Bool
    }

    static func evaluate(
        previousSignature: String?,
        previousPrimary: String?,
        previousVPNInterfaces: [String]?,
        signature: String,
        primaryInterface: String,
        vpnInterfaces: [String],
        satisfied: Bool
    ) -> Decision {
        guard let previousSignature, previousSignature != signature else {
            return Decision(signatureChanged: false, primaryChanged: false, vpnChanged: false, shouldBreakDERPAndReset: false)
        }
        let primaryChanged = previousPrimary != nil && previousPrimary != primaryInterface
        let vpnChanged = previousVPNInterfaces != nil && previousVPNInterfaces != vpnInterfaces
        return Decision(
            signatureChanged: true,
            primaryChanged: primaryChanged,
            vpnChanged: vpnChanged,
            shouldBreakDERPAndReset: primaryChanged || vpnChanged || !satisfied
        )
    }
}

/// Deterministic anti-thrashing state machine for detecting silent Home DERP packet-loss brownouts
/// when `tsnet`'s TCP socket stays `ESTABLISHED` with empty `Status.Health`.
struct HomeDERPHealthPolicy: Sendable {
    struct Evaluation: Equatable, Sendable {
        let shouldWakeBreakDERP: Bool
        let reason: String
        let failedHosts: [String]
    }

    private(set) var trackedRegion: String?
    private var hostFailureStreaks: [String: Int] = [:]
    private var handledDegradedHosts: Set<String> = []
    private var lastWakeAt: ContinuousClock.Instant?
    private var wholeRegionWakeCount = 0

    let consecutiveFailureThreshold: Int
    let partialWakeCooldown: Duration
    let wholeRegionBackoff: [Duration]

    init(
        consecutiveFailureThreshold: Int = 2,
        partialWakeCooldown: Duration = .seconds(90),
        wholeRegionBackoff: [Duration] = [.seconds(90), .seconds(300), .seconds(600)]
    ) {
        self.consecutiveFailureThreshold = max(1, consecutiveFailureThreshold)
        self.partialWakeCooldown = partialWakeCooldown
        self.wholeRegionBackoff = wholeRegionBackoff
    }

    mutating func reset() {
        trackedRegion = nil
        hostFailureStreaks.removeAll()
        handledDegradedHosts.removeAll()
        wholeRegionWakeCount = 0
    }

    mutating func recordProbe(
        region: String,
        hostReachability: [String: Bool],
        hasExternalConnectivity: Bool,
        now: ContinuousClock.Instant = .now
    ) -> Evaluation {
        let normalizedRegion = region.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !normalizedRegion.isEmpty, !hostReachability.isEmpty else {
            return Evaluation(shouldWakeBreakDERP: false, reason: "empty", failedHosts: [])
        }
        if trackedRegion != normalizedRegion {
            trackedRegion = normalizedRegion
            hostFailureStreaks.removeAll()
            handledDegradedHosts.removeAll()
            wholeRegionWakeCount = 0
        }

        var confirmedFailed: Set<String> = []
        for (host, ok) in hostReachability {
            if ok {
                hostFailureStreaks[host] = 0
                handledDegradedHosts.remove(host)
            } else {
                let streak = (hostFailureStreaks[host] ?? 0) + 1
                hostFailureStreaks[host] = streak
                if streak >= consecutiveFailureThreshold {
                    confirmedFailed.insert(host)
                }
            }
        }
        if confirmedFailed.isEmpty {
            wholeRegionWakeCount = 0
            return Evaluation(shouldWakeBreakDERP: false, reason: "healthy", failedHosts: [])
        }

        let sortedFailed = confirmedFailed.sorted()
        let isWholeRegionOutage = confirmedFailed.count == hostReachability.count
        if isWholeRegionOutage {
            guard hasExternalConnectivity else {
                return Evaluation(shouldWakeBreakDERP: false, reason: "offline", failedHosts: sortedFailed)
            }
            let backoffIndex = min(wholeRegionWakeCount, max(0, wholeRegionBackoff.count - 1))
            let requiredCooldown = wholeRegionBackoff.isEmpty ? partialWakeCooldown : wholeRegionBackoff[backoffIndex]
            if let lastWakeAt, lastWakeAt.duration(to: now) < requiredCooldown {
                return Evaluation(shouldWakeBreakDERP: false, reason: "cooldown", failedHosts: sortedFailed)
            }
            lastWakeAt = now
            wholeRegionWakeCount += 1
            handledDegradedHosts.formUnion(confirmedFailed)
            return Evaluation(shouldWakeBreakDERP: true, reason: "region-outage", failedHosts: sortedFailed)
        }

        let newlyDegraded = confirmedFailed.subtracting(handledDegradedHosts)
        guard !newlyDegraded.isEmpty else {
            return Evaluation(shouldWakeBreakDERP: false, reason: "already-handled", failedHosts: sortedFailed)
        }
        if let lastWakeAt, lastWakeAt.duration(to: now) < partialWakeCooldown {
            return Evaluation(shouldWakeBreakDERP: false, reason: "cooldown", failedHosts: sortedFailed)
        }
        lastWakeAt = now
        wholeRegionWakeCount = 0
        handledDegradedHosts.formUnion(confirmedFailed)
        return Evaluation(shouldWakeBreakDERP: true, reason: "partial-brownout", failedHosts: sortedFailed)
    }
}

enum TailnetError: LocalizedError, TransientTransportError {
    case unavailable, loginRequired, loginUnavailable, loginTimedOut, approvalRequired, invalidEndpoint
    var isTransientTransportFailure: Bool {
        switch self {
        case .unavailable, .loginTimedOut: true
        case .loginRequired, .loginUnavailable, .approvalRequired, .invalidEndpoint: false
        }
    }
    var errorDescription: String? {
        switch self {
        case .unavailable: String(localized: "连接暂不可用，请重试。")
        case .loginRequired: String(localized: "请先在 MoMo Agent 中登录 Tailscale。")
        case .loginUnavailable: String(localized: "无法打开登录窗口，请重试。")
        case .loginTimedOut: String(localized: "连接 Tailscale 超时，请稍后重试。")
        case .approvalRequired: String(localized: "请在 Tailscale 管理页面允许这台设备加入。")
        case .invalidEndpoint: String(localized: "连接地址已失效，请在 Mac 重新扫码配对。")
        }
    }
}

private final class TailnetNoRedirects: NSObject, URLSessionTaskDelegate {
    private let diagnostics: TailnetDiagnostics?
    init(diagnostics: TailnetDiagnostics? = nil) { self.diagnostics = diagnostics }
    func urlSession(_ session: URLSession, task: URLSessionTask, didFinishCollecting metrics: URLSessionTaskMetrics) {
        diagnostics?.record(metrics, request: task.originalRequest)
    }
    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error { diagnostics?.recordFailure(error, request: task.originalRequest) }
    }
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
}
