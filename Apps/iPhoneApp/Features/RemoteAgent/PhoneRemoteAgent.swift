import AVFoundation
import Foundation
import Network
import Observation
import Security
import UIKit
import MoMoAgentClient
import MoMoAgentRTC
import MoMoArchive

@MainActor @Observable
final class PhoneRemoteAgent {
    private(set) var context: PhoneContextSync?
    let lifeIllustrations: LifeIllustrationStore
    let interestReading: InterestReadingStore
    var transcriptionFingerprint: String? {
        didSet { context?.configurationFingerprint = transcriptionFingerprint }
    }
    @ObservationIgnored var onSummariesChanged: (() -> Void)?

    func cachedRecordingSummaries(_ revisions: [String]) -> [String: String] {
        context?.recordingSummaries?.cachedSummaries(for: revisions) ?? [:]
    }

    func summarizeRecordings(_ windows: [TimelineWindow]) async throws -> [String: String] {
        guard let summaries = context?.recordingSummaries else { return [:] }
        return try await summaries.summaries(for: windows)
    }
    private(set) var deviceTelemetry: PhoneDeviceTelemetrySync?
    private(set) var health: PhoneHealthSync?
    private(set) var sources: PhoneSourcesSync?
    private(set) var sourcesFailure: String?
    private(set) var network: AgentRTCTransport?
    @ObservationIgnored private var relayTransport: RelayTransport?
    @ObservationIgnored private var mainEndpoint: RoutedBackendEndpoint?
    @ObservationIgnored private var dataEndpoint: RoutedBackendEndpoint?
    @ObservationIgnored private var routeCatalog: ConnectionRouteCatalog?
    @ObservationIgnored private var pendingBetterRoute: ConnectionRoute?
    @ObservationIgnored private var latestWatchStatus: WatchStatusObservation?

    func updateWatchStatus(_ observation: WatchStatusObservation?) {
        latestWatchStatus = observation
        deviceTelemetry?.updateWatchStatus(observation, expectedLibraryID: archive.libraryInstanceID)
    }
    @ObservationIgnored private let archive: ArchiveStore
    @ObservationIgnored private let deviceID: UUID
    private(set) var store: RemoteTaskStore?
    private(set) var desktopClient: AgentClient?
    private(set) var backendDataClient: AgentClient?
    private(set) var speechStatus: MacSpeechStatusProbe?
    private(set) var cachedVoiceprintProfiles: [VoiceprintProfile] = []
    private(set) var hasLoadedVoiceprintProfiles = false
    private(set) var desktopClientID = UUID()
    @ObservationIgnored private var voiceprintRefreshTask: Task<[VoiceprintProfile], Error>?
    @ObservationIgnored private var voiceprintCacheFile: URL { directory.appendingPathComponent("voiceprints-cache.json") }
    @ObservationIgnored private let voiceprintCacheWriter = VoiceprintCacheWriter()
    @ObservationIgnored private var voiceprintCacheGeneration: UInt64 = 0

    private actor VoiceprintCacheWriter {
        private var latestGeneration: UInt64 = 0
        func write(_ profiles: [VoiceprintProfile], generation: UInt64, to url: URL) {
            guard generation >= latestGeneration else { return }
            latestGeneration = generation
            guard let encoded = try? JSONEncoder().encode(profiles) else { return }
            try? encoded.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        }
    }
    @ObservationIgnored var hasPendingAudioUpload: (@MainActor () -> Bool)?
    @ObservationIgnored var onAudioRelayCycle: (@MainActor () async throws -> Void)?
    @ObservationIgnored var onAudioRelayCancel: (@MainActor () -> Void)?
    @ObservationIgnored var onConnectionConfirmed: (@MainActor () -> Void)?
    @ObservationIgnored var onRemoteTranscriptsInvalidated: (@MainActor () -> Void)?
    private(set) var connection: AgentConnection?
    private(set) var learnedPreferencesRefreshToken = 0
    var failure: String?
    @ObservationIgnored private(set) var readingPosition: ChatReadingPosition?
    var connecting: Bool { pairingInProgress || connectionManager.state == .checking }
    private(set) var pairingInProgress = false
    let notifications = PhoneNotifications()
    let pairing: PhonePairing
    let tailnet: EmbeddedTailnet
    enum SetupStep: String, Codable { case welcome, connect, completed, deferred }
    private(set) var setupStep = SetupStep.welcome
    @ObservationIgnored private let directory: URL
    @ObservationIgnored private var active = false
    @ObservationIgnored private var backgroundInboxReads = 0
    @ObservationIgnored private var ancillaryStarted = false
    @ObservationIgnored private var ancillaryStartTask: Task<Void, Never>?
    @ObservationIgnored private var ancillaryContentRefresh: Task<Void, Never>?
    @ObservationIgnored private var hasCompletedInitialColdAncillary = false
    @ObservationIgnored var isChatTabPreferredForColdStart = false
    @ObservationIgnored private var contentRefresh: Task<Void, Never>?
    @ObservationIgnored private var notificationOpeningUntil: ContinuousClock.Instant?
    @ObservationIgnored private var needsRelayForegroundReset = false
    @ObservationIgnored private var notificationSilentSocketWatchdog: Task<Void, Never>?
    @ObservationIgnored private var lastComposePrewarmAt: ContinuousClock.Instant?
    @ObservationIgnored private var lastKeyboardDiagUploadAt: ContinuousClock.Instant?
    @ObservationIgnored private var lastKeyboardDiagSignature: String?
    @ObservationIgnored private var keyboardDiagUploadTask: Task<Void, Never>?
    @ObservationIgnored private(set) lazy var connectionManager: PhoneMacConnectionManager = PhoneMacConnectionManager(
        canProbe: { [weak self] manual in
            guard let self, let store = self.store, self.desktopClient != nil, !self.pairingInProgress else { return false }
            return manual || store.canContactServer
        },
        probe: { [weak self] trigger in
            guard let self else { throw CancellationError() }
            try await self.probeMac(trigger)
        },
        onFailure: { [weak self] error in self?.macProbeFailed(error) },
        onRestored: { [weak self] in self?.startConnectedServices() },
        onProbeConfirmed: { [weak self] in
            self?.store?.retryPendingNotificationCatchUp(queueIfInFlight: false)
        },
        onPathUpdate: { [weak self] path in
            await self?.handleNetworkPathUpdate(path)
        },
        checkHostFresh: { [weak self] in
            guard let self else { return false }
            return await self.probeHostOnFreshConnection()
        },
        onSilentSocketDetected: { [weak self] in
            await self?.handleSilentSocketDetected()
        },
        checkBetterRoute: { [weak self] in
            guard let self else { return false }
            return await self.preflightBetterRoute()
        },
        diagnosticContext: { [weak self] in
            guard let self else { return (nil, false, nil) }
            return (self.tailnet.state, self.tailnet.hasPacHealthError, self.tailnet.controlPlaneWarning)
        }
    )
    @ObservationIgnored lazy var contextDelivery: PhoneContextDelivery = makeContextDelivery()

    private func makeContextDelivery() -> PhoneContextDelivery {
        PhoneContextDelivery(
            needsDelivery: { [weak self] in
                guard let self, self.store?.canContactServer != false else { return false }
                return self.store?.hasPendingOutboxDelivery == true
                    || self.hasPendingAudioUpload?() == true
                    || self.context?.needsDelivery == true
                    || self.context?.needsIllustrationRefresh == true
                    || self.interestReading.hasPendingMutations
            }, deliver: { [weak self] in
                guard let self else { throw CancellationError() }
                let isColdBackgroundWake = !self.active && self.store?.isObserving != true && !self.replyContinuation.isActive
                if self.connection?.network == "tailscale" {
                    let armedFreshBreakDERP = await self.tailnet.ensureForegroundReady(
                        peer: self.connection?.baseURL.host,
                        breakDERP: isColdBackgroundWake
                    )
                    if isColdBackgroundWake && armedFreshBreakDERP {
                        self.store?.noteTransportRecovery()
                    }
                } else if self.connection?.network == "relay" {
                    if isColdBackgroundWake && self.needsRelayForegroundReset {
                        self.needsRelayForegroundReset = false
                        self.store?.noteTransportRecovery()
                        await self.relayTransport?.resetConnection()
                    }
                } else {
                    self.network?.resume()
                }
                if let store = self.store, store.hasPendingOutboxDelivery {
                    try await store.deliverPendingInBackground()
                }
                guard let context = self.context else { return }
                do {
                    try await self.onAudioRelayCycle?()
                } catch {
                    if case AgentClientError.http(401, _, _, _) = error { self.store?.recordConnectionFailure(error) }
                    throw error
                }
                if context.needsDelivery { try await context.synchronize(includeMemories: false) }
                if self.interestReading.hasPendingMutations {
                    do {
                        try await self.interestReading.synchronizePendingMutations()
                    } catch {
                        if case AgentClientError.http(401, _, _, _) = error { self.store?.recordConnectionFailure(error) }
                        throw error
                    }
                }
                let sourceRevision = context.sourceChangeRevision
                do {
                    try context.requestIllustrationRefresh()
                    try await self.lifeIllustrations.synchronize()
                    try context.didRefreshIllustrations(enabled: self.lifeIllustrations.settings.enabled, sourceRevision: sourceRevision)
                } catch {
                    if case AgentClientError.http(401, _, _, _) = error { self.store?.recordConnectionFailure(error) }
                    throw error
                }
                await self.piggybackSituationalContextAfterDelivery()
            }, prepare: { [weak self] in
                guard let self else { return }
                if self.connection?.network == "tailscale" {
                    self.tailnet.prepareForForeground(peer: self.connection?.baseURL.host)
                } else { self.network?.resume() }
            }, suspend: { [weak self] in self?.suspendTransportIfIdle() },
            cancel: { [weak self] in
                guard let self else { return }
                self.onAudioRelayCancel?()
                self.context?.cancelSynchronization()
                self.lifeIllustrations.cancelSynchronization()
                if !self.active {
                    self.store?.cancelBackgroundOutboxDelivery()
                }
            },
            schedule: { [weak self] pending in
                guard let self else { return }
                let urgent = self.store?.hasPendingOutboxDelivery == true
                    || self.hasPendingAudioUpload?() == true
                    || self.context?.needsDelivery == true
                    || self.lifeIllustrations.error != nil
                    || self.context?.hasUnfinishedIllustrationDownload == true
                    || self.lifeIllustrations.settings.pendingCount > 0
                    || self.interestReading.hasPendingMutations
                PhoneContextDeliveryScheduler.schedule(pending: pending, minimumDelay: urgent ? 5 * 60 : 15 * 60)
            })
    }
    @ObservationIgnored private lazy var replyContinuation = PhoneReplyContinuation(
        pending: { [weak self] in
            self?.store.map { $0.hasActiveTask || $0.waitingForReply || $0.hasPendingOutboxDelivery } ?? false
        },
        suspend: { [weak self] in
            self?.suspendTransportIfIdle()
        })

    init(directory: URL, archive: ArchiveStore, deviceID: UUID) throws {
        self.archive = archive; self.deviceID = deviceID
        self.directory = directory
        lifeIllustrations = LifeIllustrationStore(directory: directory.appendingPathComponent("life-illustrations"))
        interestReading = InterestReadingStore(directory: directory.appendingPathComponent("interest-reading"))
        tailnet = EmbeddedTailnet(directory: directory.appendingPathComponent("tailscale"), device: "phone")
        tailnet.usesExternalPathMonitor = true
        let protection: [FileAttributeKey: Any] = [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication]
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true, attributes: protection)
        try? FileManager.default.setAttributes(protection, ofItemAtPath: directory.path)
        let vpCacheURL = directory.appendingPathComponent("voiceprints-cache.json")
        if let rawCache = try? Data(contentsOf: vpCacheURL),
           let decoded = try? JSONDecoder().decode([VoiceprintProfile].self, from: rawCache) {
            cachedVoiceprintProfiles = decoded
            hasLoadedVoiceprintProfiles = !decoded.isEmpty
        }
        pairing = try PhonePairing(directory: directory)
        notifications.agent = self
        let setupFile = directory.appendingPathComponent("onboarding.json")
        if FileManager.default.fileExists(atPath: setupFile.path) {
            setupStep = try JSONDecoder().decode(SetupStep.self, from: Data(contentsOf: setupFile))
            try? FileManager.default.setAttributes(protection, ofItemAtPath: setupFile.path)
        } else if FileManager.default.fileExists(atPath: directory.appendingPathComponent("connection.json").path) {
            setupStep = .completed
        }
        let file = directory.appendingPathComponent("connection.json")
        if FileManager.default.fileExists(atPath: file.path) {
            // Invalid configuration is not permission to forget the journal or use a local Agent.
            connection = try JSONDecoder().decode(AgentConnection.self, from: Data(contentsOf: file))
            try? FileManager.default.setAttributes(protection, ofItemAtPath: file.path)
            do {
                if let connection {
                    let key = try Self.readKey(connection.instanceID)
                    let restored = try makeTransportServices(connection, key: key, existingStore: nil)
                    let s = restored.services
                    store = restored.tasks; context = s.sync; deviceTelemetry = s.telemetry; health = s.health; sources = s.sources; network = s.network; relayTransport = s.relay; mainEndpoint = s.mainEndpoint; dataEndpoint = s.dataEndpoint; desktopClient = s.desktop; backendDataClient = s.dataClient; speechStatus = s.speechStatus
                    routeCatalog = ConnectionRouteCatalog(primary: connection.primaryRoute, alternates: connection.alternateRoutes ?? [])
                    connectionManager.activeRouteKind = connection.primaryRoute.kind
                    if !restored.tasks.canContactServer { connectionManager.reset(authenticationRequired: true) }
                    if let pending = pairing.pending, pending.invitation.canReuseCredential(from: connection), pending.credential == key {
                        try? pairing.clear()
                        if setupStep == .connect { advanceSetup(.completed) }
                    }
                }
            } catch { failure = error.localizedDescription }
        }
    }

    @discardableResult
    func connect(configuration: String, credential: String, requestConfiguration: URLSessionConfiguration = .ephemeral) async -> Bool {
        guard !pairingInProgress else { return false }
        connectionManager.reset()
        pairingInProgress = true
        defer { pairingInProgress = false }
        var reusableProbeRelay: RelayTransport?
        do {
            let decoded = try JSONDecoder().decode(AgentConnection.self, from: Data(configuration.utf8))
            guard connection == nil || connection?.hasSameIdentity(as: decoded) == true else { throw ConnectionError.identityChanged }
            let proposed: AgentConnection
            if let existing = connection {
                var mergedAlternates: [ConnectionRoute] = decoded.alternateRoutes ?? []
                for previousRoute in existing.allRoutes where previousRoute.id != decoded.primaryRoute.id {
                    if !mergedAlternates.contains(where: { $0.id == previousRoute.id }) {
                        mergedAlternates.append(previousRoute)
                    }
                }
                if mergedAlternates.count > 4 {
                    mergedAlternates = Array(mergedAlternates.prefix(4))
                }
                proposed = AgentConnection(
                    workspaceID: decoded.workspaceID,
                    assistantID: decoded.assistantID,
                    instanceID: decoded.instanceID,
                    baseURL: decoded.baseURL,
                    dataURL: decoded.dataURL,
                    network: decoded.network,
                    relayCode: decoded.relayCode,
                    alternateRoutes: mergedAlternates.isEmpty ? nil : mergedAlternates
                )
            } else {
                proposed = decoded
            }
            let key = credential.trimmingCharacters(in: .whitespacesAndNewlines)
            let route = try transport(for: proposed)
            reusableProbeRelay = route as? RelayTransport
            let client = try AgentClient(baseURL: proposed.baseURL, credential: key, assistantID: proposed.assistantID, configuration: requestConfiguration, transport: route)
            let capabilities = try await client.capabilities()
            guard capabilities.features.runSubmission == true,
                  capabilities.features.runsIdempotency?.durable == true else { throw ConnectionError.unsupported }
            guard let dataURL = proposed.dataURL else { throw ConnectionError.unsupported }
            let contextClient = try AgentClient(baseURL: dataURL, credential: key, assistantID: proposed.assistantID, configuration: requestConfiguration, transport: route)
            let status = try await contextClient.contextStatus()
            guard status.workspaceId == proposed.workspaceID, status.sourceSync,
                  status.memoryWriter == "SuperAgent" else { throw ConnectionError.identityChanged }
            // Commit Keychain + connection.json BEFORE replacing in-memory stores so a storage
            // error never leaves `lifeIllustrations` / `interestReading` / `connectionManager` wedged.
            let previousKey = try? Self.readKey(proposed.instanceID)
            let connectionFile = directory.appendingPathComponent("connection.json")
            let previousConnectionData = try? Data(contentsOf: connectionFile)
            try Self.writeKey(key, id: proposed.instanceID)
            do {
                try JSONEncoder().encode(proposed).write(
                    to: connectionFile,
                    options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
                )
            } catch {
                if let previousKey { try? Self.writeKey(previousKey, id: proposed.instanceID) }
                else { Self.deleteKey(id: proposed.instanceID) }
                throw error
            }
            // Stop and synchronously flush the previous journal BEFORE opening the replacement store
            // so pending drafts/tasks are never lost or raced across an `await`.
            let previousStore = store
            let previousConnection = connection
            contentRefresh?.cancel()
            ancillaryStartTask?.cancel(); ancillaryStartTask = nil
            ancillaryContentRefresh?.cancel(); ancillaryContentRefresh = nil
            onAudioRelayCancel?()
            connectionManager.reset(clearHistory: true)
            ancillaryStarted = false
            contextDelivery.expire()
            lifeIllustrations.stopPolling()
            lifeIllustrations.cancelSynchronization()
            previousStore?.background(); context?.background(); deviceTelemetry?.background(); health?.background(); sources?.background(); network?.suspend()
            var built: (tasks: RemoteTaskStore, services: TransportServices)?
            do {
                // Transfer ownership of the already-authenticated transport (e.g. warmed E2EE Relay WebSocket)
                // into makeTransportServices so pairing does not waste a second 3-4 RTT ECDH handshake.
                reusableProbeRelay = nil
                let result = try makeTransportServices(proposed, key: key, existingStore: nil, reusedTransport: route, configuration: requestConfiguration)
                built = result
                if previousConnection?.network != proposed.network || previousConnection?.baseURL != proposed.baseURL {
                    try result.services.sync.allowSourceDeliveryRetry()
                }
            } catch {
                if let built {
                    built.tasks.retire()
                    built.services.network?.suspend()
                    if let relay = built.services.relay { Task { await relay.suspend() } }
                }
                if let previousKey { try? Self.writeKey(previousKey, id: proposed.instanceID) }
                else { Self.deleteKey(id: proposed.instanceID) }
                if let previousConnectionData {
                    try? previousConnectionData.write(to: connectionFile, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
                } else {
                    try? FileManager.default.removeItem(at: connectionFile)
                }
                if let previousConnection {
                    if let desktopClient {
                        interestReading.configure(client: desktopClient, scope: previousConnection.workspaceID.uuidString)
                    }
                    if let dataClient = backendDataClient {
                        lifeIllustrations.configure(client: dataClient, scope: previousConnection.workspaceID.uuidString)
                    }
                } else {
                    interestReading.invalidate()
                    lifeIllustrations.invalidateSupport()
                }
                if active, previousStore?.canContactServer == true {
                    previousStore?.foreground(); context?.foreground()
                    pairingInProgress = false
                    connectionManager.request(.foreground)
                }
                throw error
            }
            guard let restored = built else { return false }
            let s = restored.services
            previousStore?.retire()
            let previousRelay = relayTransport
            Task { await previousRelay?.suspend() }
            connection = proposed; store = restored.tasks; context = s.sync; deviceTelemetry = s.telemetry; health = s.health; sources = s.sources; network = s.network; relayTransport = s.relay; mainEndpoint = s.mainEndpoint; dataEndpoint = s.dataEndpoint; desktopClient = s.desktop; backendDataClient = s.dataClient; speechStatus = s.speechStatus; failure = nil
            needsRelayForegroundReset = false
            pendingBetterRoute = nil
            routeCatalog = ConnectionRouteCatalog(primary: proposed.primaryRoute, alternates: proposed.alternateRoutes ?? [])
            connectionManager.activeRouteKind = proposed.primaryRoute.kind
            desktopClientID = UUID()
            notifications.start()
            pairingInProgress = false
            if active { connectionManager.request(.foreground) }
            onSummariesChanged?()
            sourcesChanged()
            return true
        } catch {
            if let relay = reusableProbeRelay { await relay.suspend() }
            failure = AgentTransportFailure.isTransient(error) ? String(localized: "暂时无法连接 Mac，请重试，无需重新扫码。") : error.localizedDescription
            return false
        }
    }

    func advanceSetup(_ step: SetupStep) {
        do {
            try JSONEncoder().encode(step).write(
                to: directory.appendingPathComponent("onboarding.json"),
                options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
            )
            setupStep = step
        } catch { failure = error.localizedDescription }
    }

    func pairingCredential(for invitation: PairingInvitation) throws -> String? {
        // A QR is untrusted: never send a saved secret to a different origin.
        guard let connection, invitation.canReuseCredential(from: connection) else { return nil }
        return try Self.readKey(connection.instanceID)
    }

    func reconnect() async {
        let restored = connectionManager.restorationCount
        guard let store, let task = connectionManager.request(.manual) else { return }
        await task.value
        guard !Task.isCancelled, self.store === store, connectionManager.state == .ready else { return }
        if restored == connectionManager.restorationCount { refreshConnectedContent() }
        do {
            try context?.allowSourceDeliveryRetry()
            contextDelivery.request()
        } catch { failure = error.localizedDescription }
    }

    private func setFailure(_ value: String?) {
        if failure != value { failure = value }
    }

    private func macProbeFailed(_ error: Error) {
        tailnet.diagnostics.recordLink("recovery", "failed", details: connectionManager.traceIDs, error: error)
        store?.recordConnectionFailure(error)
        setFailure(AgentTransportFailure.isTransient(error)
            ? String(localized: "暂时无法连接 Mac，正在自动重连…") : error.localizedDescription)
    }

    private struct PairIdentityResponse: Decodable {
        let application: String?
        let instanceID: UUID?

        enum CodingKeys: String, CodingKey {
            case application
            case instanceID = "instance_id"
        }
    }

    private func probeMac(_ trigger: PhoneMacConnectionManager.Trigger) async throws {
        guard let connection, let store, let client = desktopClient else { throw CancellationError() }
        let sync = context
        setFailure(nil)
        var trace = connectionManager.traceIDs
        trace["trigger"] = trigger.rawValue
        tailnet.diagnostics.recordLink("recovery", "started", details: trace)

        // When a higher-priority route passed identity preflight, verify authenticated capabilities
        // on the candidate route and promote atomically (with 5-min cooldown fallback on failure).
        if trigger == .betterRoute, let candidate = pendingBetterRoute {
            pendingBetterRoute = nil
            if candidate.id != connection.primaryRoute.id, candidate.kind < connection.primaryRoute.kind {
                let candidateCold = candidate.network == "tailscale" && tailnet.state != "Running"
                let candidateTimeout = connectionManager.probeTimeout(for: .betterRoute, tailnetCold: candidateCold)
                if await promoteToBetterRoute(candidate, from: connection, timeout: candidateTimeout) {
                    return
                }
            }
        }

        if connection.network == "tailscale" {
            // A single data request or passive liveness check can run against the live session before waking the tunnel.
            if trigger != .requestFailure && trigger != .liveness {
                let shouldBreakDERP = trigger == .longForeground || trigger == .manual
                let armedFreshBreakDERP = await tailnet.ensureForegroundReady(
                    peer: connection.baseURL.host,
                    breakDERP: trigger == .longForeground || trigger == .manual,
                    forceWake: trigger == .manual
                )
                if shouldBreakDERP && armedFreshBreakDERP {
                    store.markCurrentSubscriptionStale()
                    store.noteTransportRecovery()
                }
            }
            try Task.checkCancellation()
        } else if connection.network == "relay" {
            if (trigger == .longForeground && needsRelayForegroundReset) || trigger == .manual {
                needsRelayForegroundReset = false
                store.markCurrentSubscriptionStale()
                store.noteTransportRecovery()
                await relayTransport?.resetConnection()
                try Task.checkCancellation()
            }
        } else {
            network?.resume()
        }
        guard self.store === store else { throw CancellationError() }
        if active, store.canContactServer { store.foreground() }
        let tailnetCold = connection.network == "tailscale" && tailnet.state != "Running"
        let timeout = connectionManager.probeTimeout(for: trigger, tailnetCold: tailnetCold)
        let confirmationsBeforeProbe = connectionManager.confirmations
        let capabilities: AgentCapabilities
        do {
            capabilities = try await Self.probeCapabilities(client, timeout: timeout)
        } catch {
            // If parallel live traffic already confirmed the connection `.ready` while this probe
            // was in flight, do not penalize the healthy tunnel or fail over to an alternate route.
            if connectionManager.confirmations != confirmationsBeforeProbe && connectionManager.state == .ready {
                throw error
            }
            let effectiveError: Error = (!Task.isCancelled && AgentTransportFailure.isCancelled(error))
                ? URLError(.networkConnectionLost) : error
            if connection.network == "tailscale", !Task.isCancelled,
               AgentTransportFailure.isSocketOrLinkFailure(effectiveError) {
                tailnet.recordProbeFailure(effectiveError, lane: .interactive)
            } else if connection.network == "relay", !Task.isCancelled,
                      AgentTransportFailure.isSocketOrLinkFailure(effectiveError) {
                needsRelayForegroundReset = false
                store.markCurrentSubscriptionStale()
                store.noteTransportRecovery()
                await relayTransport?.resetConnection()
            }
            if !Task.isCancelled,
               trigger != .liveness,
               AgentTransportFailure.isTransient(effectiveError),
               (routeCatalog?.routes.count ?? 0) > 1,
               await failoverToAlternateRoute(from: connection, trigger: trigger) {
                return
            }
            throw effectiveError
        }
        try Task.checkCancellation()
        guard self.store === store else { throw CancellationError() }
        applyConnectionMetadata(capabilities.momoConnection)
        if !store.canContactServer {
            store.resumeAfterCredentialVerification()
            sync?.resumeAfterCredentialVerification()
            if active { store.foreground(); sync?.foreground() }
        }
    }

    private func applyConnectionMetadata(_ meta: AgentCapabilities.ConnectionMetadata?) {
        guard let meta else { return }
        connectionManager.recordHostStall(meta.lastStall)
        if connectionManager.recordRuntimeEpoch(meta.runtimeEpoch) {
            store?.markCurrentSubscriptionStale()
            tailnet.diagnostics.recordLink("recovery", "runtime-epoch-changed", details: connectionManager.traceIDs)
        }
        let reported = meta.directEndpoints ?? []
        if (!reported.isEmpty || meta.backupRelayEnabled != nil),
           let current = connection,
           routeCatalog?.learn(
               reported,
               reconcile: true,
               backupRelayEnabled: meta.backupRelayEnabled,
               preserving: current.primaryRoute.id
           ) == true,
           let catalog = routeCatalog {
            let alternates = catalog.routes.filter { $0.id != current.primaryRoute.id }
            let updatedAlternates = alternates.isEmpty ? nil : Array(alternates.prefix(4))
            if updatedAlternates != current.alternateRoutes {
                let updated = AgentConnection(
                    workspaceID: current.workspaceID,
                    assistantID: current.assistantID,
                    instanceID: current.instanceID,
                    baseURL: current.baseURL,
                    dataURL: current.dataURL,
                    network: current.network,
                    relayCode: current.relayCode,
                    alternateRoutes: updatedAlternates
                )
                connection = updated
                try? JSONEncoder().encode(updated).write(
                    to: directory.appendingPathComponent("connection.json"),
                    options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
                )
            }
        }
    }

    private func probeHostOnFreshConnection() async -> Bool {
        guard let connection, let client = desktopClient else { return false }
        do {
            let req = try client.authorizedURLRequest(path: ["v1", "capabilities"])
            if connection.network == "tailscale" {
                if tailnet.usesDirectInMemoryStream {
                    let stream = try await tailnet.openDirectByteStream(
                        req,
                        lane: .interactive,
                        freshProbe: true,
                        timeoutMs: 4_000
                    )
                    stream.cancel()
                    return stream.status == 200
                }
                let (session, bridged) = try await tailnet.makeFreshProbeRequest(req)
                defer { session.invalidateAndCancel() }
                let (_, response) = try await session.data(for: bridged)
                return (response as? HTTPURLResponse)?.statusCode == 200
            } else if connection.network == "relay", let relayTransport {
                guard let stream = try await relayTransport.probeFresh(req, timeoutSeconds: 4) else { return false }
                stream.cancel()
                return stream.status == 200
            } else if connection.network == nil {
                let cfg = URLSessionConfiguration.ephemeral
                cfg.timeoutIntervalForRequest = 3
                let session = URLSession(configuration: cfg)
                defer { session.invalidateAndCancel() }
                let (_, response) = try await session.data(for: req)
                return (response as? HTTPURLResponse)?.statusCode == 200
            }
            return false
        } catch {
            return false
        }
    }

    private func handleNetworkPathUpdate(_ path: NWPath) async {
        routeCatalog?.resetSilentBackoff()
        let routeChanged = tailnet.handleNetworkPathUpdate(path)
        if routeChanged {
            store?.markCurrentSubscriptionStale()
            store?.noteTransportRecovery()
            needsRelayForegroundReset = false
            if let relay = relayTransport {
                await relay.handleNetworkPathChange(shouldReset: true)
            }
        }
    }

    private func handleSilentSocketDetected() async {
        store?.markCurrentSubscriptionStale()
        store?.noteTransportRecovery()
        tailnet.diagnostics.recordLink("recovery", "silent-socket-detected", details: connectionManager.traceIDs)
        if connection?.network == "tailscale" {
            await tailnet.rotatePoolsForSilentSocket(peer: connection?.baseURL.host)
        } else if let relayTransport {
            await relayTransport.resetConnection()
        } else {
            network?.suspend()
            network?.resume()
        }
    }

    private func probeRouteIdentity(_ candidate: ConnectionRoute, expectedInstanceID: UUID) async -> Bool {
        var req = URLRequest(url: candidate.baseURL.appendingPathComponent("pair/identity"))
        req.timeoutInterval = 3.0
        req.cachePolicy = .reloadIgnoringLocalCacheData
        if candidate.network == "tailscale" {
            // Wake or start the embedded Tailscale node before probing so Relay -> Tailscale
            // promotion works even after a cold launch or background suspension on Relay.
            await tailnet.ensureForegroundReady(peer: candidate.baseURL.host)
            if tailnet.usesDirectInMemoryStream {
                do {
                    let stream = try await tailnet.openDirectByteStream(
                        req,
                        lane: .interactive,
                        freshProbe: true,
                        timeoutMs: 4_000
                    )
                    defer { stream.cancel() }
                    guard stream.status == 200 else { return false }
                    let body = await Self.collectStreamData(stream, limit: 16 * 1024)
                    let matched = Self.matchesPairedIdentityData(body, expected: expectedInstanceID)
                    if matched { tailnet.recordDirectProbeSuccess() }
                    return matched
                } catch {
                    // Record probe failure so a half-open Tailscale DERP socket while active on
                    // Backup Relay escalates cleanly to `wake(breakDERP: true)` on the next preflight.
                    if !Task.isCancelled, !AgentTransportFailure.isCancelled(error),
                       AgentTransportFailure.isSocketOrLinkFailure(error) {
                        tailnet.recordProbeFailure(error, lane: .interactive)
                    }
                    return false
                }
            }
            do {
                let (session, bridged) = try await tailnet.makeFreshProbeRequest(req)
                defer { session.invalidateAndCancel() }
                let (data, response) = try await session.data(for: bridged)
                let matched = Self.matchesPairedIdentity(data: data, response: response, expected: expectedInstanceID)
                if matched { tailnet.recordDirectProbeSuccess() }
                return matched
            } catch {
                if !Task.isCancelled, !AgentTransportFailure.isCancelled(error),
                   AgentTransportFailure.isSocketOrLinkFailure(error) {
                    tailnet.recordProbeFailure(error, lane: .interactive)
                }
                return false
            }
        } else if candidate.network == "relay" {
            guard let code = candidate.relayCode,
                  let tempRelay = try? RelayTransport(endpoint: candidate.baseURL, code: code),
                  let stream = try? await tempRelay.probeFresh(req, timeoutSeconds: 4) else {
                return false
            }
            defer {
                stream.cancel()
                Task { await tempRelay.suspend() }
            }
            guard stream.status == 200 else { return false }
            let body = await Self.collectStreamData(stream, limit: 16 * 1024)
            return Self.matchesPairedIdentityData(body, expected: expectedInstanceID)
        } else {
            guard candidate.keepsItsHost else { return false }
            let cfg = URLSessionConfiguration.ephemeral
            cfg.timeoutIntervalForRequest = 2.5
            let session = URLSession(configuration: cfg)
            defer { session.invalidateAndCancel() }
            guard let (data, response) = try? await session.data(for: req) else { return false }
            return Self.matchesPairedIdentity(data: data, response: response, expected: expectedInstanceID)
        }
    }

    private nonisolated static func collectStreamData(_ stream: AgentByteStream, limit: Int) async -> Data {
        var collected = Data()
        do {
            for try await chunk in stream.chunks {
                if collected.count + chunk.count > limit { break }
                collected.append(chunk)
            }
        } catch {}
        return collected
    }

    private func preflightBetterRoute() async -> Bool {
        guard let connection, var catalog = routeCatalog else { return false }
        let candidates = catalog.eligibleBetterRoutes(than: connection.primaryRoute.id)
        guard !candidates.isEmpty else { return false }
        for candidate in candidates {
            guard candidate.keepsItsHost || candidate.network == "relay" else { continue }
            let matchedIdentity = await probeRouteIdentity(candidate, expectedInstanceID: connection.instanceID)
            if matchedIdentity {
                catalog.markRouteResponsive(candidate.id)
                routeCatalog = catalog
                pendingBetterRoute = candidate
                return true
            } else {
                catalog.markRouteSilent(candidate.id)
                routeCatalog = catalog
            }
        }
        return false
    }

    /// Actively races alternate routes (e.g. E2EE WSS Relay or HTTPS LAN) when the primary route
    /// fails during recovery so the phone fails over seamlessly instead of sitting on a dead path.
    private func failoverToAlternateRoute(
        from currentConnection: AgentConnection,
        trigger: PhoneMacConnectionManager.Trigger
    ) async -> Bool {
        guard !pairingInProgress else { return false }
        let alternates: [ConnectionRoute]
        if let catalog = routeCatalog {
            alternates = catalog.eligibleFailoverRoutes(
                excluding: currentConnection.primaryRoute.id,
                includeSilent: trigger == .manual
            )
        } else {
            alternates = currentConnection.allRoutes.filter { route in
                route.id != currentConnection.primaryRoute.id && (route.keepsItsHost || route.network == "relay")
            }
        }
        guard !alternates.isEmpty else { return false }

        let chosen: ConnectionRoute
        if alternates.count == 1 {
            chosen = alternates[0]
        } else {
            let expectedID = currentConnection.instanceID
            final class AnsweredBox: @unchecked Sendable {
                private let lock = NSLock()
                private var ids = Set<String>()
                func record(_ id: String) { lock.withLock { _ = ids.insert(id) } }
                func contains(_ id: String) -> Bool { lock.withLock { ids.contains(id) } }
            }
            let answered = AnsweredBox()
            guard let winner = await ConnectionRouteRacer.selectRoute(
                from: alternates,
                headStart: .milliseconds(500),
                check: { [weak self] candidate in
                    guard let self else { return .silent }
                    let ok = await self.probeRouteIdentity(candidate, expectedInstanceID: expectedID)
                    if ok {
                        answered.record(candidate.id)
                        return .answered
                    }
                    return .silent
                }
            ), answered.contains(winner.id) else {
                return false
            }
            chosen = winner
        }

        return await switchRoute(
            to: chosen,
            from: currentConnection,
            timeout: .seconds(6),
            reason: "failover-route-switched",
            markBetterRouteCooldownOnFailure: false
        )
    }

    private nonisolated static func matchesPairedIdentityData(_ data: Data, expected: UUID) -> Bool {
        guard let identity = try? JSONDecoder().decode(PairIdentityResponse.self, from: data) else {
            return false
        }
        return identity.application == "MoMoAgent" && identity.instanceID == expected
    }

    private nonisolated static func matchesPairedIdentity(data: Data, response: URLResponse, expected: UUID) -> Bool {
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { return false }
        return matchesPairedIdentityData(data, expected: expected)
    }

    private func promoteToBetterRoute(
        _ candidate: ConnectionRoute,
        from currentConnection: AgentConnection,
        timeout: Duration
    ) async -> Bool {
        await switchRoute(
            to: candidate,
            from: currentConnection,
            timeout: timeout,
            reason: "better-route-promoted",
            markBetterRouteCooldownOnFailure: true
        )
    }

    private func switchRoute(
        to candidate: ConnectionRoute,
        from currentConnection: AgentConnection,
        timeout: Duration,
        reason: String,
        markBetterRouteCooldownOnFailure: Bool
    ) async -> Bool {
        let originalStore = self.store
        guard !pairingInProgress, originalStore != nil else { return false }
        var candidateTransport: (any AgentTransport)?
        do {
            let key = try Self.readKey(currentConnection.instanceID)
            var alternates = routeCatalog?.routes ?? currentConnection.allRoutes
            if !alternates.contains(where: { $0.id == currentConnection.primaryRoute.id }) {
                alternates.append(currentConnection.primaryRoute)
            }
            alternates.removeAll { $0.id == candidate.id }
            let promoted = AgentConnection(
                workspaceID: currentConnection.workspaceID,
                assistantID: currentConnection.assistantID,
                instanceID: currentConnection.instanceID,
                baseURL: candidate.baseURL,
                dataURL: candidate.dataURL ?? candidate.baseURL.appendingPathComponent("context"),
                network: candidate.network,
                relayCode: candidate.relayCode,
                alternateRoutes: alternates.isEmpty ? nil : alternates
            )
            if promoted.network == "tailscale" {
                await tailnet.ensureForegroundReady(peer: promoted.baseURL.host)
                try Task.checkCancellation()
            }
            let routeTransport = try transport(for: promoted)
            candidateTransport = routeTransport
            let probeClient = try AgentClient(
                baseURL: promoted.baseURL,
                credential: key,
                assistantID: promoted.assistantID,
                configuration: .ephemeral,
                transport: routeTransport
            )
            let capabilities = try await Self.probeCapabilities(probeClient, timeout: timeout)
            try Task.checkCancellation()
            guard capabilities.features.runSubmission == true else { throw ConnectionError.unsupported }
            guard !Task.isCancelled, !pairingInProgress,
                  let existingStore = self.store, existingStore === originalStore,
                  let mainEndpoint = self.mainEndpoint,
                  let existingMainClient = self.desktopClient else {
                if let relay = candidateTransport as? RelayTransport {
                    await relay.suspend()
                    candidateTransport = nil
                }
                return false
            }
            contentRefresh?.cancel()
            ancillaryStartTask?.cancel(); ancillaryStartTask = nil
            ancillaryContentRefresh?.cancel(); ancillaryContentRefresh = nil
            onAudioRelayCancel?()
            contextDelivery.expire()
            let newNetwork = promoted.network == nil ? try AgentRTCTransport(connection: promoted, credential: key) : nil
            let reused = candidateTransport
            candidateTransport = nil
            let explicitTransport: (any AgentTransport)?
            do {
                explicitTransport = try reused ?? transport(for: promoted)
            } catch {
                newNetwork?.suspend()
                if let relay = reused as? RelayTransport { Task { await relay.suspend() } }
                throw error
            }
            let newRelay = explicitTransport as? RelayTransport
            let newRoute = explicitTransport ?? newNetwork
            let previousMain = mainEndpoint.route
            let previousData = dataEndpoint?.route
            do {
                // Hot-swap (baseURL, transport) atomically in-place across ALL bound stores
                // (chat, memories, recording summaries, illustrations, Today, health, telemetry,
                // sources, speech/audio, connectors, voiceprints) with ZERO store reconstruction
                // and ZERO MainActor disk re-decode.
                try mainEndpoint.update(baseURL: promoted.baseURL, transport: newRoute)
                if let dataEndpoint, let promotedDataURL = promoted.dataURL {
                    try dataEndpoint.update(baseURL: promotedDataURL, transport: newRoute)
                }
                try existingStore.rebindConnection(promoted, client: existingMainClient)
            } catch {
                try? mainEndpoint.update(baseURL: previousMain.baseURL, transport: previousMain.transport)
                if let dataEndpoint, let previousData {
                    try? dataEndpoint.update(baseURL: previousData.baseURL, transport: previousData.transport)
                }
                newNetwork?.suspend()
                if let newRelay { Task { await newRelay.suspend() } }
                throw error
            }
            if currentConnection.network == "relay" && promoted.network != "relay" {
                try? context?.allowSourceDeliveryRetry()
            }
            try? JSONEncoder().encode(promoted).write(
                to: directory.appendingPathComponent("connection.json"),
                options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
            )
            let previousNetwork = network
            let previousRelay = relayTransport
            previousNetwork?.suspend()
            Task { await previousRelay?.suspend() }
            connection = promoted
            network = newNetwork
            relayTransport = newRelay
            needsRelayForegroundReset = false
            setFailure(nil)
            let baseCatalog = routeCatalog ?? ConnectionRouteCatalog(primary: promoted.primaryRoute, alternates: promoted.alternateRoutes ?? [])
            routeCatalog = baseCatalog.promoting(promoted.primaryRoute)
            connectionManager.activeRouteKind = promoted.primaryRoute.kind
            applyConnectionMetadata(capabilities.momoConnection)
            if active, existingStore.canContactServer {
                existingStore.foreground()
                if ancillaryStarted {
                    contextDelivery.request()
                }
            }
            connectionManager.markRoutePromoted()
            var details = connectionManager.traceIDs
            details["route"] = promoted.primaryRoute.kind.displayName
            tailnet.diagnostics.recordLink("recovery", reason, details: details)
            onSummariesChanged?()
            return true
        } catch {
            if let relay = candidateTransport as? RelayTransport {
                await relay.suspend()
            }
            if !Task.isCancelled {
                if markBetterRouteCooldownOnFailure {
                    routeCatalog?.markBetterRouteFailed(candidate.id)
                } else {
                    routeCatalog?.markRouteSilent(candidate.id)
                }
                var details = connectionManager.traceIDs
                details["candidate"] = candidate.kind.displayName
                let failEvent = markBetterRouteCooldownOnFailure ? "better-route-failed" : "failover-route-failed"
                tailnet.diagnostics.recordLink("recovery", failEvent, details: details, error: error)
            }
            return false
        }
    }

    private func handleResourceInvalidated(_ domain: ConversationDomainResource) {
        guard active, store?.canContactServer != false else { return }
        switch domain {
        case .illustrations:
            lifeIllustrations.requestRefresh(minimumInterval: 0)
        case .memories:
            learnedPreferencesRefreshToken &+= 1
            Task { [weak self] in await self?.context?.refreshMemories(minimumInterval: 0) }
        case .chatFeedback:
            // Per-message reaction/choice sync is handled inside RemoteTaskStore via incremental
            // /conversation/feedback without amplifying /memories/learned-preferences over DERP (§5).
            break
        case .scheduledTasks:
            break
        case .summaries:
            context?.recordingSummaries?.requestRefresh()
        case .today:
            Task { [weak self] in await self?.interestReading.refresh(minimumInterval: 0) }
        case .transcripts:
            onRemoteTranscriptsInvalidated?()
        case .voiceprints:
            Task { [weak self] in _ = try? await self?.refreshVoiceprintProfiles(compact: true, timeout: 15) }
        }
    }

    private func connectionConfirmed(_ confirmedStore: RemoteTaskStore) {
        guard store === confirmedStore else { return }
        connectionManager.confirmed()
    }

    private func startConnectedServices() {
        setFailure(nil)
        tailnet.diagnostics.recordLink("recovery", "authenticated", details: connectionManager.traceIDs)
        notifications.foreground()
        store?.retryPendingNotificationCatchUp(queueIfInFlight: true, supersedeInFlight: true)
        refreshChatContent()
        onConnectionConfirmed?()
        if isChatTabPreferredForColdStart && !hasCompletedInitialColdAncillary {
            scheduleDeferredAncillaryStart()
        } else {
            startAncillaryConnectedServicesNow()
        }
    }

    func ensureAncillaryServicesStarted() {
        isChatTabPreferredForColdStart = false
        guard active, connectionManager.state == .ready else { return }
        if !ancillaryStarted {
            ancillaryStartTask?.cancel()
            ancillaryStartTask = nil
            startAncillaryConnectedServicesNow()
        }
    }

    func waitForColdLaunchQuietWindowIfNeeded() async {
        guard isChatTabPreferredForColdStart, !hasCompletedInitialColdAncillary, !ancillaryStarted else { return }
        for _ in 0..<15 {
            if !isChatTabPreferredForColdStart || hasCompletedInitialColdAncillary || ancillaryStarted { return }
            do { try await Task.sleep(for: .milliseconds(100)) } catch { return }
        }
    }

    private func scheduleDeferredAncillaryStart() {
        guard !ancillaryStarted, ancillaryStartTask == nil else { return }
        ancillaryStartTask = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: .milliseconds(1500)) } catch { return }
            guard let self, !Task.isCancelled, self.active, self.connectionManager.state == .ready else { return }
            self.ancillaryStartTask = nil
            self.startAncillaryConnectedServicesNow()
        }
    }

    private func startAncillaryConnectedServicesNow() {
        hasCompletedInitialColdAncillary = true
        if !ancillaryStarted {
            ancillaryStarted = true
            if active, store?.canContactServer == true {
                context?.foreground()
            }
            deviceTelemetry?.foreground(); health?.foreground(); sources?.foreground()
            lifeIllustrations.startPolling()
            contextDelivery.request()
        }
        refreshAncillaryConnectedContent()
        uploadKeyboardDiagnosticsIfNeeded()
        // Pre-warm the compact voiceprint roster silently in the background so opening the
        // speaker picker renders immediately with zero blank loading spinner.
        Task { [weak self] in
            _ = try? await self?.refreshVoiceprintProfiles(compact: true, timeout: 15)
        }
        // Pre-warm user-defined scheduled tasks once the link is settled so opening the
        // Tasks sheet renders immediately without waiting on a cold fetch.
        if let taskStore = store, !taskStore.scheduledTasksLoaded, taskStore.canContactServer {
            Task { @MainActor [weak taskStore] in
                _ = try? await taskStore?.refreshScheduledTasks()
            }
        }
    }

    @discardableResult
    func refreshVoiceprintProfiles(compact: Bool = true, timeout: TimeInterval = 15) async throws -> [VoiceprintProfile] {
        guard let client = backendDataClient else { return cachedVoiceprintProfiles }
        if let existing = voiceprintRefreshTask {
            return try await existing.value
        }
        let task = Task<[VoiceprintProfile], Error> {
            try await client.voiceprintProfiles(compact: compact, timeout: timeout)
        }
        voiceprintRefreshTask = task
        defer { voiceprintRefreshTask = nil }
        let fresh = try await task.value
        storeVoiceprintProfilesCache(fresh)
        return fresh
    }

    func upsertCachedVoiceprintProfile(_ profile: VoiceprintProfile) {
        var updated = cachedVoiceprintProfiles
        if let idx = updated.firstIndex(where: { $0.id == profile.id }) {
            updated[idx] = profile
        } else {
            updated.append(profile)
        }
        storeVoiceprintProfilesCache(updated)
    }

    func applyOptimisticVoiceprintProfile(name: String, isOwner: Bool) {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        if isOwner {
            guard !cachedVoiceprintProfiles.contains(where: \.isOwner) else { return }
        } else if cachedVoiceprintProfiles.contains(where: { $0.name.caseInsensitiveCompare(trimmed) == .orderedSame }) {
            return
        }
        let placeholder = VoiceprintProfile(
            id: "optimistic-\(UUID().uuidString.lowercased())",
            name: trimmed,
            isOwner: isOwner
        )
        var updated = cachedVoiceprintProfiles
        if isOwner { updated.insert(placeholder, at: 0) } else { updated.append(placeholder) }
        storeVoiceprintProfilesCache(updated)
    }

    func removeCachedVoiceprintProfile(id: String) {
        var updated = cachedVoiceprintProfiles
        updated.removeAll { $0.id == id }
        storeVoiceprintProfilesCache(updated)
    }

    private func storeVoiceprintProfilesCache(_ profiles: [VoiceprintProfile]) {
        cachedVoiceprintProfiles = profiles
        hasLoadedVoiceprintProfiles = true
        voiceprintCacheGeneration &+= 1
        let generation = voiceprintCacheGeneration
        let targetURL = voiceprintCacheFile
        let writer = voiceprintCacheWriter
        Task.detached(priority: .utility) {
            await writer.write(profiles, generation: generation, to: targetURL)
        }
    }

    private func refreshChatContent() {
        contentRefresh?.cancel()
        contentRefresh = Task { [weak store] in
            guard let store, !Task.isCancelled else { return }
            await store.retryConnection(ifNeeded: true)
        }
    }

    private func refreshAncillaryConnectedContent() {
        ancillaryContentRefresh?.cancel()
        ancillaryContentRefresh = Task { [weak sync = context, weak reading = interestReading] in
            guard !Task.isCancelled else { return }
            async let memories: Void = sync?.refreshMemories() ?? ()
            async let interest: Void = reading?.refresh(minimumInterval: 60) ?? ()
            await memories; await interest
        }
    }

    private func refreshConnectedContent() {
        refreshChatContent()
        refreshAncillaryConnectedContent()
        uploadKeyboardDiagnosticsIfNeeded()
    }

    private func hasBackgroundBudget(minimumSeconds: TimeInterval) -> Bool {
        guard UIApplication.shared.applicationState == .background else { return true }
        return UIApplication.shared.backgroundTimeRemaining >= minimumSeconds
    }

    private func piggybackSituationalContextAfterDelivery() async {
        guard !Task.isCancelled, store?.canContactServer != false else { return }
        if hasBackgroundBudget(minimumSeconds: 4),
           let telemetry = deviceTelemetry,
           telemetry.shouldRefreshOpportunistically(minimumInterval: 5 * 60) {
            await telemetry.refresh()
        }
        guard !Task.isCancelled, store?.canContactServer != false else { return }
        if hasBackgroundBudget(minimumSeconds: 8),
           let health,
           health.shouldRefreshOpportunistically(minimumInterval: 15 * 60) {
            await health.refresh(skipIfUnchanged: true)
        }
        guard !Task.isCancelled, store?.canContactServer != false else { return }
        if hasBackgroundBudget(minimumSeconds: 8), let sources {
            await sources.refreshOpportunistically(minimumInterval: 15 * 60)
        }
    }

    private nonisolated static func probeCapabilities(_ client: AgentClient, timeout: Duration) async throws -> AgentCapabilities {
        try await withThrowingTaskGroup(of: AgentCapabilities.self) { group in
            group.addTask { try await client.capabilities() }
            group.addTask {
                try await Task.sleep(for: timeout)
                throw URLError(.timedOut)
            }
            let result = try await group.next()
            group.cancelAll()
            guard let result else { throw URLError(.timedOut) }
            return result
        }
    }

    private func prewarmActiveRoute(for connection: AgentConnection, includeTailscale: Bool = true) {
        switch connection.network {
        case "tailscale":
            if includeTailscale {
                tailnet.prewarm(peer: connection.baseURL.host)
            }
        case "relay":
            relayTransport?.prewarm()
        case nil:
            network?.resume()
        default:
            break
        }
    }

    func prewarmForLaunch() {
        guard let connection, store?.canContactServer != false else { return }
        prewarmActiveRoute(for: connection)
    }

    var needsStaleRelayResetForNotificationOpen: Bool {
        !active && connection?.network == "relay" && needsRelayForegroundReset && relayTransport != nil
    }

    /// Prepares the active transport for an incoming notification tap before catch-up starts so
    /// background wakes break half-open Tailscale DERP/h2c lanes on Pass 1 and avoid being torn
    /// down by a finishing background fetch before `scenePhase == .active` arrives.
    func prepareForNotificationOpen() {
        guard let connection, store?.canContactServer != false else { return }
        if active {
            connectionManager.wakeIfBackedOff()
            return
        }
        notificationOpeningUntil = .now.advanced(by: .seconds(5))
        switch connection.network {
        case "tailscale":
            if tailnet.node != nil {
                store?.markCurrentSubscriptionStale()
            }
            if tailnet.prepareForNotificationWake(peer: connection.baseURL.host) {
                store?.noteTransportRecovery()
            }
        case "relay":
            if !needsRelayForegroundReset {
                relayTransport?.prewarm()
            }
        case nil:
            network?.resume()
        default:
            break
        }
    }

    func resetStaleRelayForNotificationOpenIfNeeded() async {
        guard needsStaleRelayResetForNotificationOpen, let relay = relayTransport else { return }
        needsRelayForegroundReset = false
        store?.markCurrentSubscriptionStale()
        store?.noteTransportRecovery()
        await relay.resetConnection()
        relay.prewarm()
    }

    /// Detects a silently dead foreground `.ready` socket (or a warm non-`breakDERP` `.foreground`
    /// probe that raced ahead of `didReceive`) when a tapped notification's snapshot gets zero
    /// response within 2.5s, triggering `PhoneMacConnectionManager`'s fresh-probe check.
    func armNotificationSilentSocketWatchdog() {
        notificationSilentSocketWatchdog?.cancel()
        notificationSilentSocketWatchdog = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: .milliseconds(2_500)) } catch { return }
            guard let self, !Task.isCancelled else { return }
            self.notificationSilentSocketWatchdog = nil
            let canDetectSilentSocket = self.connectionManager.state == .ready
                || (self.connectionManager.state == .checking
                    && self.connectionManager.lastTrigger == .foreground
                    && (self.connection?.network != "tailscale" || self.tailnet.state == "Running"))
            guard self.active, canDetectSilentSocket,
                  self.store?.hasActiveNotificationCatchUp == true else { return }
            self.connectionManager.reportUnansweredRequest()
        }
    }

    /// Proactively warms the active transport when the user focuses the composer so the
    /// Tailnet peer or E2EE Relay session is hot before they tap Send (debounced to 10s).
    func prewarmForCompose() {
        guard active, let connection, store?.canContactServer != false else { return }
        let now = ContinuousClock.now
        if let last = lastComposePrewarmAt, last.duration(to: now) < .seconds(10) { return }
        lastComposePrewarmAt = now
        prewarmActiveRoute(for: connection)
        connectionManager.wakeIfBackedOff()
    }

    /// Opportunistically ships the privacy-safe rolling `keyboard-diag.log` tail to the paired Mac
    /// off MainActor (debounced to 30s, never during active typing) so TestFlight IME issues can be
    /// diagnosed remotely without requiring a USB cable or user-facing debug switches.
    func uploadKeyboardDiagnosticsIfNeeded() {
        guard active,
              connectionManager.state == .ready,
              let client = backendDataClient,
              keyboardDiagUploadTask == nil else { return }
        let now = ContinuousClock.now
        if let last = lastKeyboardDiagUploadAt, last.duration(to: now) < .seconds(30) { return }
        let previousSignature = lastKeyboardDiagSignature
        let info = Bundle.main.infoDictionary
        let appVersion = (info?["CFBundleShortVersionString"] as? String) ?? ""
        let build = (info?["CFBundleVersion"] as? String) ?? ""
        let osVersion = UIDevice.current.systemVersion
        let deviceModel = Self.hardwareModelIdentifier()
        keyboardDiagUploadTask = Task.detached(priority: .utility) { [weak self] in
            defer {
                Task { @MainActor [weak self] in
                    self?.keyboardDiagUploadTask = nil
                }
            }
            guard let tail = await KeyboardDiagnosticsLog.readTailOffMain() else { return }
            let signature = "\(tail.byteCount):\(tail.text.suffix(120))"
            guard signature != previousSignature else { return }
            do {
                try await client.uploadKeyboardDiagnostics(
                    log: tail.text,
                    appVersion: appVersion,
                    build: build,
                    osVersion: osVersion,
                    deviceModel: deviceModel
                )
                await MainActor.run { [weak self] in
                    self?.lastKeyboardDiagUploadAt = .now
                    self?.lastKeyboardDiagSignature = signature
                }
            } catch {
                // Best-effort diagnostics upload; never surface errors in chat UI.
            }
        }
    }

    private nonisolated static func hardwareModelIdentifier() -> String {
        var systemInfo = utsname()
        uname(&systemInfo)
        return withUnsafePointer(to: &systemInfo.machine) {
            $0.withMemoryRebound(to: CChar.self, capacity: 1) { String(cString: $0) }
        }
    }

    func foreground() {
        guard !active else { return }
        active = true
        notificationOpeningUntil = nil
        ancillaryStarted = false
        if store?.isObserving == true {
            // `PhoneReplyContinuation` or `contextDelivery` kept the previous observation alive
            // across backgrounding; mark that pre-sleep stream stale so it resyncs once foreground
            // reachability is confirmed (unless it already reconnected and received a fresh `ready`).
            store?.markCurrentSubscriptionStale()
        }
        replyContinuation.foreground()
        let wasLongSuspension = connectionManager.foreground()
        if wasLongSuspension, let connection, connection.network == "tailscale" {
            if tailnet.prepareForLongForegroundWake(peer: connection.baseURL.host) {
                store?.noteTransportRecovery()
            }
        }
        if let store, store.canContactServer {
            if let connection {
                prewarmActiveRoute(for: connection, includeTailscale: false)
            }
            // Start SSE and outbox delivery in parallel with probeMac() instead of waiting
            // sequentially behind ensureForegroundReady() + GET /v1/capabilities.
            store.foreground()
            store.retryPendingNotificationCatchUp(queueIfInFlight: false)
            if store.eventCursor != nil {
                // Cold observation already starts with a snapshot; a warm resume otherwise relies on SSE replay.
                Task { [weak self] in
                    guard let self, active, self.store === store else { return }
                    await store.catchUpInbox()
                }
            }
        }
        onSummariesChanged?()
    }
    func leavingForeground() {
        let wasOffline = connectionManager.isOffline
        active = false
        notificationOpeningUntil = nil
        notificationSilentSocketWatchdog?.cancel(); notificationSilentSocketWatchdog = nil
        if relayTransport != nil {
            needsRelayForegroundReset = true
        }
        contentRefresh?.cancel()
        ancillaryStartTask?.cancel(); ancillaryStartTask = nil
        ancillaryContentRefresh?.cancel(); ancillaryContentRefresh = nil
        connectionManager.background()
        ancillaryStarted = false
        context?.stopPolling(); deviceTelemetry?.background(); health?.background(); sources?.background(); notifications.background()
        lifeIllustrations.stopPolling()
        tailnet.diagnostics.flushAsync()
        replyContinuation.leavingForeground()
        if lifeIllustrations.settings.enabled || lifeIllustrations.isRefreshing {
            do { try context?.requestIllustrationRefresh() }
            catch { failure = String(localized: "同步进度暂时无法保存，已有图片仍保留在手机。") }
        }
        if wasOffline {
            // Avoid launching an immediate background delivery pass when the device is already offline;
            // schedule a deferred OS background task that wakes once connectivity returns.
            let pending = store?.hasPendingOutboxDelivery == true
                || hasPendingAudioUpload?() == true
                || context?.needsDelivery == true
                || context?.needsIllustrationRefresh == true
                || interestReading.hasPendingMutations
            if pending {
                PhoneContextDeliveryScheduler.schedule(pending: true, minimumDelay: 5 * 60)
            }
            suspendTransportIfIdle()
        } else {
            contextDelivery.request()
        }
    }
    func background() {
        if connection != nil { PhoneInboxRefresh.schedule() }
        replyContinuation.background()
    }

    func refreshInboxInBackground() async throws -> Bool {
        guard !active else { return false }
        guard let store, store.canContactServer else { throw URLError(.resourceUnavailable) }
        guard !store.isObserving else { return false }
        backgroundInboxReads += 1
        defer {
            backgroundInboxReads -= 1
            suspendTransportIfIdle()
        }
        if connection?.network == "tailscale" {
            if await tailnet.ensureForegroundReady(peer: connection?.baseURL.host, breakDERP: true) {
                store.noteTransportRecovery()
            }
        } else if connection?.network == "relay" {
            if needsRelayForegroundReset {
                needsRelayForegroundReset = false
                store.noteTransportRecovery()
                await relayTransport?.resetConnection()
            }
        } else {
            network?.resume()
        }
        let refreshed = try await store.refreshInboxInBackground()
        if store.hasPendingOutboxDelivery {
            let delivered = (try? await store.deliverPendingInBackground()) ?? false
            return refreshed || delivered
        }
        return refreshed
    }

    private func suspendTransportIfIdle() {
        let openingFromNotification = notificationOpeningUntil.map { .now < $0 } ?? false
        guard !active, !openingFromNotification, backgroundInboxReads == 0, !replyContinuation.isActive, !contextDelivery.isActive else { return }
        context?.background(); store?.background(); network?.suspend()
        if let relay = relayTransport {
            needsRelayForegroundReset = false
            Task { await relay.suspend() }
        }
        lifeIllustrations.cancelSynchronization()
        tailnet.suspendSessions()
    }

    func sourcesChanged() {
        guard store?.canContactServer != false, let context else { return }
        do { try context.markSourcesChanged() }
        catch {
            failure = String(localized: "同步进度暂时无法保存，录音原文仍保留在手机。")
            return
        }
        if !active || ancillaryStarted { contextDelivery.request() }
    }

    func rememberReadingPosition(_ position: ChatReadingPosition) {
        guard position.isValid, position.sessionID == connection?.assistantID else { return }
        readingPosition = position
        let visible = Set(position.visibleMessageIDs ?? [])
        notifications.rendered(messageIDs: visible, failedRunIDs: Set(visible.filter { $0.hasPrefix("run-status-") }.map { String($0.dropFirst(11)) }))
    }

    private(set) var recordingReferenceFailure: String?

    func selectSources(_ sources: [SourceReference], title: String, libraryID: UUID? = nil) {
        guard let store, !sources.isEmpty else { return }
        let grouped = Dictionary(grouping: sources, by: \.sessionID)
        var sessions: [AgentAttachment.RecordingReference.Session] = []
        for (id, references) in grouped.sorted(by: { $0.key.uuidString < $1.key.uuidString }) {
            guard let first = references.first,
                  references.allSatisfy({ $0.transcriptVersion == first.transcriptVersion && $0.generation == first.generation }) else {
                recordingReferenceFailure = PhoneContextSync.SyncError.sourceChanged.localizedDescription
                return
            }
            sessions.append(.init(sessionID: id, version: first.transcriptVersion, generation: first.generation,
                                  spanIDs: Set(references.map(\.spanID)).sorted { $0.uuidString < $1.uuidString }))
        }
        let reference = AgentAttachment.RecordingReference(libraryID: libraryID ?? archive.libraryInstanceID, sessions: sessions)
        let attachment = AgentAttachment(name: title, kind: .document, mediaType: "application/vnd.momo.recording-reference",
                                         byteCount: 0, recording: reference)
        let oldHeader = String(localized: "请根据这些录音稿帮我梳理要做的事：\n")
        let oldDraft = store.draft
        let generated = oldDraft.hasPrefix(oldHeader) && oldDraft.dropFirst(oldHeader.count)
            .split(separator: "\n", omittingEmptySubsequences: false)
            .allSatisfy { line in
                guard let url = URL(string: String(line)) else { return false }
                return RecordingSourceURL.source(for: url) != nil
            }
        do {
            try store.setRecordingAttachment(attachment, replacingDraft: generated ? "" : nil)
            recordingReferenceFailure = nil
        } catch is AttachmentError {
            recordingReferenceFailure = String(localized: "无法添加录音引用，请检查附件数量或重新选择较短的录音。")
        } catch {
            recordingReferenceFailure = error.localizedDescription
        }
    }

    private func transport(for connection: AgentConnection) throws -> (any AgentTransport)? {
        if connection.network == "relay" {
            guard let code = connection.relayCode else { throw ConnectionError.unsupported }
            return try RelayTransport(endpoint: connection.baseURL, code: code)
        }
        guard connection.network == nil || connection.network == "tailscale" else { throw ConnectionError.unsupported }
        return connection.network == "tailscale" ? EmbeddedTailnetTransport(network: tailnet, endpoint: connection.baseURL) : nil
    }

    /// Routes iPhone short dictation to Mac's CoreML MOSS engine (`POST /context/v1/speech/dictate`).
    /// Encodes to compact 16 kHz AAC (.m4a, ~4 KB/s) so clips up to 120s stay well below Relay's 512 KB cap.
    func dictateAudio(samples: [Float]) async throws -> String {
        guard let client = backendDataClient else {
            throw ChatVoiceFailure.unavailable
        }
        guard !samples.isEmpty else {
            throw ChatVoiceFailure.empty
        }
        let (audioBytes, filename): (Data, String)
        if let aac = Self.encodeAAC(samples: samples, sampleRate: 16_000) {
            audioBytes = aac
            filename = "dictate.m4a"
        } else {
            audioBytes = Self.encodePCM16WAV(samples: samples, sampleRate: 16_000)
            filename = "dictate.wav"
        }
        let response = try await client.dictateAudio(audioBytes, filename: filename)
        return response.text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private nonisolated static func encodeAAC(samples: [Float], sampleRate: Double) -> Data? {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("dictate-\(UUID().uuidString).m4a")
        defer { try? FileManager.default.removeItem(at: url) }
        guard let pcmFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate, channels: 1, interleaved: false),
              let buffer = AVAudioPCMBuffer(pcmFormat: pcmFormat, frameCapacity: AVAudioFrameCount(samples.count)),
              let ch = buffer.floatChannelData?[0] else { return nil }
        buffer.frameLength = AVAudioFrameCount(samples.count)
        samples.withUnsafeBufferPointer { src in
            if let base = src.baseAddress {
                ch.update(from: base, count: samples.count)
            }
        }
        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatMPEG4AAC,
            AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: 1,
            AVEncoderBitRateKey: 32_000,
        ]
        do {
            do {
                let file = try AVAudioFile(forWriting: url, settings: settings, commonFormat: .pcmFormatFloat32, interleaved: false)
                try file.write(from: buffer)
            }
            let data = try Data(contentsOf: url)
            return data.isEmpty ? nil : data
        } catch {
            return nil
        }
    }

    private nonisolated static func encodePCM16WAV(samples: [Float], sampleRate: UInt32) -> Data {
        let numChannels: UInt16 = 1
        let bitsPerSample: UInt16 = 16
        let byteRate: UInt32 = sampleRate * UInt32(numChannels) * UInt32(bitsPerSample / 8)
        let blockAlign: UInt16 = numChannels * (bitsPerSample / 8)
        let dataSize: UInt32 = UInt32(samples.count * 2)
        let chunkSize: UInt32 = 36 + dataSize

        var data = Data(capacity: Int(44 + dataSize))
        func appendLE<T: FixedWidthInteger>(_ v: T) {
            var le = v.littleEndian
            withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
        }
        data.append(contentsOf: "RIFF".utf8)
        appendLE(chunkSize)
        data.append(contentsOf: "WAVE".utf8)
        data.append(contentsOf: "fmt ".utf8)
        appendLE(UInt32(16))
        appendLE(UInt16(1))
        appendLE(numChannels)
        appendLE(sampleRate)
        appendLE(byteRate)
        appendLE(blockAlign)
        appendLE(bitsPerSample)
        data.append(contentsOf: "data".utf8)
        appendLE(dataSize)
        for s in samples {
            let clamped = max(-1.0, min(1.0, s))
            let sample16 = Int16((clamped * 32767.0).rounded())
            appendLE(sample16)
        }
        return data
    }

    private struct TransportServices {
        let sync: PhoneContextSync
        let telemetry: PhoneDeviceTelemetrySync?
        let health: PhoneHealthSync?
        let sources: PhoneSourcesSync?
        let network: AgentRTCTransport?
        let relay: RelayTransport?
        let mainEndpoint: RoutedBackendEndpoint
        let dataEndpoint: RoutedBackendEndpoint?
        let desktop: AgentClient
        let dataClient: AgentClient?
        let speechStatus: MacSpeechStatusProbe?
    }

    private func makeTransportServices(
        _ connection: AgentConnection,
        key: String,
        existingStore: RemoteTaskStore? = nil,
        reusedTransport: (any AgentTransport)? = nil,
        configuration: URLSessionConfiguration = .ephemeral
    ) throws -> (tasks: RemoteTaskStore, services: TransportServices) {
        let network = connection.network == nil ? try AgentRTCTransport(connection: connection, credential: key) : nil
        let explicitTransport = try reusedTransport ?? transport(for: connection)
        let relay = explicitTransport as? RelayTransport
        let route = explicitTransport ?? network
        do {
            let mainEndpoint = try RoutedBackendEndpoint(baseURL: connection.baseURL, transport: route)
            let client = try AgentClient(endpoint: mainEndpoint, credential: key, assistantID: connection.assistantID, configuration: configuration)
            let dataEndpoint: RoutedBackendEndpoint?
            let sharedDataClient: AgentClient?
            if let dataURL = connection.dataURL {
                let endpoint = try RoutedBackendEndpoint(baseURL: dataURL, transport: route)
                dataEndpoint = endpoint
                sharedDataClient = try AgentClient(endpoint: endpoint, credential: key, assistantID: connection.assistantID, configuration: configuration)
            } else {
                dataEndpoint = nil
                sharedDataClient = nil
            }
            let tasks: RemoteTaskStore
            if let existingStore {
                tasks = existingStore
            } else {
                let opened = try Self.openTaskStore(file: directory.appendingPathComponent("tasks.json"), connection: connection, client: client)
                opened.onRunSettled = { [weak self, weak reading = interestReading] in
                    reading?.markStale()
                    Task { await self?.context?.refreshMemories() }
                }
                opened.onAssistantMessage = { [weak reading = interestReading] in
                    reading?.markStale()
                }
                opened.onConnectionDiagnostic = { [weak self, weak opened] operation, state, error, retryAt in
                    guard let self, let opened, self.store === opened else { return }
                    self.tailnet.diagnostics.recordChat(operation, state: state, error: error, retryAt: retryAt)
                    if state == .retrying, let error {
                        self.connectionManager.requestFailed(error)
                    }
                }
                opened.onAuthenticationRequired = { [weak self, weak opened] in
                    guard let self, let opened, self.store === opened else { return }
                    self.contentRefresh?.cancel()
                    self.ancillaryStartTask?.cancel(); self.ancillaryStartTask = nil
                    self.ancillaryContentRefresh?.cancel(); self.ancillaryContentRefresh = nil
                    self.connectionManager.reset(authenticationRequired: true)
                    self.ancillaryStarted = false
                    self.context?.background(); self.deviceTelemetry?.background(); self.health?.background(); self.sources?.background(); self.network?.suspend(); self.notifications.background()
                    self.lifeIllustrations.stopPolling()
                    self.lifeIllustrations.invalidateSupport()
                    self.interestReading.invalidate()
                }
                opened.onConnectionRestored = { [weak self, weak opened] in
                    guard let opened else { return }
                    self?.connectionConfirmed(opened)
                }
                opened.prepareSubmission = { [weak self] task in
                    guard let sync = self?.context else { return }
                    try await sync.prepareSubmission(input: task.input, attachments: task.attachments ?? [])
                }
                opened.onResourceInvalidated = { [weak self] domain in
                    self?.handleResourceInvalidated(domain)
                }
                opened.onNotificationCatchUpLinkFailure = { [weak self, weak opened] error in
                    guard let self, let opened, self.store === opened, self.active else { return }
                    self.connectionManager.requestFailed(error)
                }
                tasks = opened
            }
            interestReading.configure(client: client, scope: connection.workspaceID.uuidString)
            let sync = try PhoneContextSync(directory: directory, archive: archive, deviceID: deviceID, connection: connection, key: key, configuration: configuration, transport: route, sharedClient: sharedDataClient, deferHeavyDiskLoad: true)
            sync.configurationFingerprint = transcriptionFingerprint
            let telemetry = try? PhoneDeviceTelemetrySync(
                directory: directory,
                deviceID: deviceID,
                connection: connection,
                key: key,
                transport: route,
                expectedLibraryID: archive.libraryInstanceID,
                initialWatchStatus: latestWatchStatus,
                sharedClient: sharedDataClient
            )
            let health = try? PhoneHealthSync(directory: directory, deviceID: deviceID, connection: connection, key: key, transport: route, sharedClient: sharedDataClient)
            let sources: PhoneSourcesSync?
            do {
                sources = try PhoneSourcesSync(directory: directory, deviceID: deviceID, connection: connection, key: key,
                                              transport: route, reader: PhoneSourcesReader(directory: directory), sharedClient: sharedDataClient)
                if sourcesFailure != nil { sourcesFailure = nil }
            } catch {
                // A protected/unreadable source file must not disable chat or discard source consent/data.
                sources = nil; sourcesFailure = String(localized: "资料来源暂时无法读取，请解锁后重新打开 App。")
            }
            sync.onConnectionConfirmed = { [weak self, weak tasks] in
                guard let tasks else { return }
                self?.connectionConfirmed(tasks)
            }
            sync.onAuthenticationRequired = { [weak tasks] error in tasks?.recordConnectionFailure(error) }
            sync.onLinkFailure = { [weak self, weak tasks] error in
                guard let self, let tasks, self.store === tasks else { return }
                self.connectionManager.requestFailed(error)
            }
            sync.recordingSummaries?.onAuthenticationRequired = { [weak tasks] error in tasks?.recordConnectionFailure(error) }
            sync.recordingSummaries?.onLinkFailure = { [weak self, weak tasks] error in
                guard let self, let tasks, self.store === tasks else { return }
                self.connectionManager.requestFailed(error)
            }
            sync.recordingSummaries?.onChanged = { [weak self] in self?.onSummariesChanged?() }
            telemetry?.onAuthenticationRequired = { [weak tasks] error in tasks?.recordConnectionFailure(error) }
            telemetry?.onLinkFailure = { [weak self, weak tasks] error in
                guard let self, let tasks, self.store === tasks else { return }
                self.connectionManager.requestFailed(error)
            }
            health?.onAuthenticationRequired = { [weak tasks] error in tasks?.recordConnectionFailure(error) }
            health?.onLinkFailure = { [weak self, weak tasks] error in
                guard let self, let tasks, self.store === tasks else { return }
                self.connectionManager.requestFailed(error)
            }
            sources?.onAuthenticationRequired = { [weak tasks] error in tasks?.recordConnectionFailure(error) }
            sources?.onLinkFailure = { [weak self, weak tasks] error in
                guard let self, let tasks, self.store === tasks else { return }
                self.connectionManager.requestFailed(error)
            }
            lifeIllustrations.onAuthenticationRequired = { [weak tasks] error in tasks?.recordConnectionFailure(error) }
            lifeIllustrations.onLinkFailure = { [weak self, weak tasks] error in
                guard let self, let tasks, self.store === tasks else { return }
                self.connectionManager.requestFailed(error)
            }
            interestReading.onAuthenticationRequired = { [weak tasks] error in tasks?.recordConnectionFailure(error) }
            interestReading.onLinkFailure = { [weak self, weak tasks] error in
                guard let self, let tasks, self.store === tasks else { return }
                self.connectionManager.requestFailed(error)
            }
            let speechStatus: MacSpeechStatusProbe?
            if let sharedDataClient {
                lifeIllustrations.configure(client: sharedDataClient, scope: connection.workspaceID.uuidString)
                speechStatus = MacSpeechStatusProbe(client: sharedDataClient, onResult: { [weak self, weak tasks] error in
                    guard let self, let tasks, self.store === tasks else { return }
                    if let error {
                        if case AgentClientError.http(401, _, _, _) = error { tasks.recordConnectionFailure(error) }
                        else { self.connectionManager.requestFailed(error) }
                    } else {
                        self.connectionConfirmed(tasks)
                    }
                })
            } else {
                speechStatus = nil
            }
            let services = TransportServices(
                sync: sync,
                telemetry: telemetry,
                health: health,
                sources: sources,
                network: network,
                relay: relay,
                mainEndpoint: mainEndpoint,
                dataEndpoint: dataEndpoint,
                desktop: client,
                dataClient: sharedDataClient,
                speechStatus: speechStatus
            )
            return (tasks, services)
        } catch {
            network?.suspend()
            if let relay { Task { await relay.suspend() } }
            throw error
        }
    }

    private static func openTaskStore(file: URL, connection: AgentConnection, client: AgentClient) throws -> RemoteTaskStore {
        do {
            return try RemoteTaskStore(file: file, connection: connection, client: client)
        } catch {
            struct Header: Decodable { let connection: AgentConnection }
            if let raw = try? Data(contentsOf: file),
               let header = try? JSONDecoder().decode(Header.self, from: raw),
               !header.connection.hasSameIdentity(as: connection) {
                throw error
            }
            let backup = file.deletingLastPathComponent().appendingPathComponent(file.deletingPathExtension().lastPathComponent + ".corrupted.json")
            try? FileManager.default.removeItem(at: backup)
            try? FileManager.default.moveItem(at: file, to: backup)
            return try RemoteTaskStore(file: file, connection: connection, client: client)
        }
    }

    private static func query(_ id: UUID, service: String = "MoMoAgent.MacConnection") -> [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: service,
         kSecAttrAccount as String: id.uuidString]
    }

    private static func readKey(_ id: UUID) throws -> String {
        for service in ["MoMoAgent.MacConnection", "WatchMyLife.MacConnection"] {
            var request = query(id, service: service); request[kSecReturnData as String] = true
            var result: CFTypeRef?
            if SecItemCopyMatching(request as CFDictionary, &result) == errSecSuccess,
               let data = result as? Data, let key = String(data: data, encoding: .utf8) {
                if service != "MoMoAgent.MacConnection" { try? writeKey(key, id: id) }
                return key
            }
        }
        throw ConnectionError.credentialUnavailable
    }

    private static func writeKey(_ key: String, id: UUID) throws {
        let request = query(id), value = Data(key.utf8)
        let status = SecItemUpdate(request as CFDictionary, [kSecValueData as String: value] as CFDictionary)
        if status == errSecItemNotFound {
            var item = request; item[kSecValueData as String] = value
            item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
            guard SecItemAdd(item as CFDictionary, nil) == errSecSuccess else { throw ConnectionError.credentialUnavailable }
        } else if status != errSecSuccess { throw ConnectionError.credentialUnavailable }
    }

    private static func deleteKey(id: UUID) {
        SecItemDelete(query(id) as CFDictionary)
    }

    enum ConnectionError: Error, LocalizedError {
        case identityChanged, credentialUnavailable, unsupported
        var errorDescription: String? {
            switch self {
            case .identityChanged: String(localized: "这份任务记录属于原来的 Mac。当前版本不支持直接更换执行身份，请保留原连接核对任务。")
            case .credentialUnavailable: String(localized: "无法读取或保存 Mac 连接密钥，请重新连接。")
            case .unsupported: String(localized: "这台 Mac 尚未提供持久任务能力，请更新 Mac 运行程序。")
            }
        }
    }
}

@Observable @MainActor
final class MacSpeechStatusProbe {
    enum State: Equatable {
        case checking
        case connected(MacTranscriptionStatus)
        case failed(String)
    }

    let client: AgentClient
    private(set) var state = State.checking
    private(set) var lastResponseAt: Date?
    @ObservationIgnored private var freshUntil: ContinuousClock.Instant?
    @ObservationIgnored private var pending: Task<MacTranscriptionStatus, Error>?

    private let onResult: (Error?) -> Void

    init(client: AgentClient, onResult: @escaping (Error?) -> Void = { _ in }) {
        self.client = client
        self.onResult = onResult
    }

    func refresh(force: Bool = false) async throws -> MacTranscriptionStatus {
        try Task.checkCancellation()
        if let pending { return try await pending.value }
        if !force, let freshUntil, .now < freshUntil, case .connected(let value) = state { return value }
        if case .failed = state { state = .checking }
        let request = Task {
            do {
                let response = try await client.transcriptionStatus()
                try Task.checkCancellation()
                lastResponseAt = Date()
                freshUntil = .now.advanced(by: .seconds(5))
                state = .connected(response)
                pending = nil
                onResult(nil)
                return response
            } catch {
                try Task.checkCancellation()
                pending = nil
                if (error as? URLError)?.code == .timedOut {
                    state = .failed(String(localized: "连接超时，请重试。"))
                } else if AgentTransportFailure.isSocketOrLinkFailure(error) {
                    state = .failed(String(localized: "无法连接服务。请检查网络或代理后重试。"))
                } else {
                    state = .failed(error.localizedDescription)
                }
                onResult(error)
                throw error
            }
        }
        pending = request
        return try await request.value
    }

    func updateSettings(_ settings: MacSpeechSettings) async throws -> MacSpeechSettings {
        let saved = try await client.updateSpeechSettings(settings)
        onResult(nil)
        pending?.cancel()
        pending = nil
        freshUntil = nil
        if case .connected(var response) = state {
            response.settings = saved
            state = .connected(response)
        }
        return saved
    }
}
