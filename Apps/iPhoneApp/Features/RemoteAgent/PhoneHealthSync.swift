import CryptoKit
import Foundation
import Observation
import MoMoAgentClient

@MainActor @Observable
final class PhoneHealthSync {
    private struct State: Codable, Sendable {
        let workspaceID: UUID
        var enabled = false
        var revision: Int64 = 0
        var pending: HealthSnapshot?
        var lastSynced: Date?
        var hasReadableData = false
        var lastSyncedDigest: String? = nil
    }
    private actor HealthDiskWriter {
        func write(_ state: State, to url: URL) throws {
            let data = try JSONEncoder().encode(state)
            try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        }

        func contentDigest(
            state: String,
            timezone: String,
            observations: [HealthSnapshot.Observation],
            sleepSessions: [HealthSnapshot.SleepSession],
            workouts: [HealthSnapshot.WorkoutSummary],
            activitySummaries: [HealthSnapshot.ActivityRingSummary]
        ) -> String {
            struct NormalizedObservation: Encodable {
                let metric: String
                let unit: String
                let roundedValue: Int64
                let startMillis: Int64
                let sourceBundle: String
            }
            struct Payload: Encodable {
                let state: String
                let timezone: String
                let observations: [NormalizedObservation]
                let sleepSessions: [HealthSnapshot.SleepSession]
                let workouts: [HealthSnapshot.WorkoutSummary]
                let activitySummaries: [HealthSnapshot.ActivityRingSummary]
            }
            let normalizedObs = observations.map { obs in
                NormalizedObservation(
                    metric: obs.metric,
                    unit: obs.unit,
                    roundedValue: Int64((obs.value * 1000.0).rounded()),
                    startMillis: Int64((obs.start * 1000.0).rounded()),
                    sourceBundle: obs.sourceBundle
                )
            }
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys]
            let payload = Payload(
                state: state,
                timezone: timezone,
                observations: normalizedObs,
                sleepSessions: sleepSessions,
                workouts: workouts,
                activitySummaries: activitySummaries
            )
            let data = (try? encoder.encode(payload)) ?? Data()
            return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        }
    }
    @ObservationIgnored private let file: URL
    @ObservationIgnored private let deviceID: UUID
    @ObservationIgnored private let client: AgentClient
    @ObservationIgnored private let reader: any PhoneHealthReading
    @ObservationIgnored private let diskWriter = HealthDiskWriter()
    @ObservationIgnored private var polling: Task<Void, Never>?
    @ObservationIgnored var onAuthenticationRequired: ((Error) -> Void)?
    @ObservationIgnored var onLinkFailure: ((Error) -> Void)?
    private var state: State
    private(set) var isSyncing = false
    private(set) var failure: String?
    var enabled: Bool { state.enabled }
    var lastSynced: Date? { state.lastSynced }
    var deletionPending: Bool { state.pending?.state == "disabled" }
    var hasReadableData: Bool { state.hasReadableData }
    var available: Bool { reader.available }

    init(directory: URL, deviceID: UUID, connection: AgentConnection, key: String, transport: (any AgentTransport)?, reader: any PhoneHealthReading = PhoneHealthReader(), sharedClient: AgentClient? = nil) throws {
        file = directory.appendingPathComponent("health.json"); self.deviceID = deviceID; self.reader = reader
        if let sharedClient {
            client = sharedClient
        } else {
            guard let endpoint = connection.dataURL else { throw AgentClientError.invalidEndpoint }
            client = try AgentClient(baseURL: endpoint, credential: key, assistantID: connection.assistantID, transport: transport)
        }
        if FileManager.default.fileExists(atPath: file.path) {
            state = try JSONDecoder().decode(State.self, from: Data(contentsOf: file))
            guard state.workspaceID == connection.workspaceID else { throw AgentClientError.invalidInput }
        } else { state = State(workspaceID: connection.workspaceID) }
    }

    func foreground() {
        guard polling == nil else { return }
        polling = Task(priority: .utility) { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                let recentlySynced = self.state.pending == nil
                    && self.state.lastSynced.map { Date().timeIntervalSince($0) < 60 } == true
                if !recentlySynced {
                    await self.refresh(skipIfUnchanged: true)
                }
                do { try await Task.sleep(for: .seconds(300)) } catch { return }
            }
        }
    }
    func background() { polling?.cancel(); polling = nil }

    func enable() async {
        guard !isSyncing, available else { return }
        isSyncing = true
        do {
            try await reader.authorize()
            var next = state; next.enabled = true; try await commit(next)
            failure = nil
        } catch { failure = String(localized: "健康授权未完成，请重试。") }
        isSyncing = false
        if enabled { await refresh() }
    }

    func reauthorize() async {
        guard !isSyncing, available else { return }
        isSyncing = true
        do {
            try await reader.authorize()
            if !state.enabled {
                var next = state; next.enabled = true; try await commit(next)
            }
            failure = nil
        } catch { failure = String(localized: "健康授权未完成，请重试。") }
        isSyncing = false
        if enabled { await refresh() }
    }

    func shouldRefreshOpportunistically(minimumInterval: TimeInterval = 15 * 60) -> Bool {
        if state.pending != nil { return true }
        guard state.enabled else { return false }
        guard let lastSynced = state.lastSynced else { return true }
        return Date().timeIntervalSince(lastSynced) >= minimumInterval
    }

    func disable() async {
        guard !isSyncing else { return }
        isSyncing = true
        defer { isSyncing = false }
        do {
            var next = state; next.enabled = false; next.revision += 1; next.hasReadableData = false
            next.lastSyncedDigest = nil
            next.pending = snapshot(revision: next.revision, state: "disabled", observations: [])
            try await commit(next)
            do {
                try await deliverPending()
            } catch let AgentClientError.http(code, _, _, _) where code == 409 {
                var bumped = state
                bumped.revision = max(bumped.revision + 1, Int64(Date().timeIntervalSince1970))
                bumped.pending = snapshot(revision: bumped.revision, state: "disabled", observations: [])
                try await commit(bumped)
                try await deliverPending()
            }
            failure = nil
        } catch { failure = enabled ? String(localized: "无法保存设置，尚未停用，请重试。") : String(localized: "已停止采集，连接 Mac 后将移除健康副本。") }
    }

    func refresh(skipIfUnchanged: Bool = false) async {
        guard !isSyncing, state.enabled || state.pending != nil else { return }
        isSyncing = true
        defer { isSyncing = false }
        do {
            try Task.checkCancellation()
            if !state.enabled {
                do {
                    try await deliverPending()
                } catch let AgentClientError.http(code, _, _, _) where code == 409 {
                    var bumped = state
                    bumped.revision = max(bumped.revision + 1, Int64(Date().timeIntervalSince1970))
                    bumped.pending = snapshot(revision: bumped.revision, state: "disabled", observations: [])
                    try await commit(bumped)
                    try await deliverPending()
                }
            } else if state.pending != nil {
                do {
                    try await deliverPending() // Lost ACK retries the exact same version before reading newer data.
                } catch let AgentClientError.http(code, _, _, _) where code == 400 || code == 409 || code == 413 || code == 422 {
                    // Drop poisoned or superseded pending snapshot so a single rejected payload never wedges sync forever.
                    var recovered = state
                    recovered.pending = nil
                    recovered.lastSyncedDigest = nil
                    if code == 409 {
                        recovered.revision = max(recovered.revision + 1, Int64(Date().timeIntervalSince1970))
                    }
                    try await commit(recovered)
                }
            }
            if state.enabled {
                let now = Date(), calendar = Calendar.current
                let start = calendar.date(byAdding: .day, value: -6, to: calendar.startOfDay(for: now))!
                let result: PhoneHealthReadResult
                var status = "enabled"
                do { result = try await reader.readSnapshot(now: now, start: start, calendar: calendar) }
                catch is CancellationError { throw CancellationError() }
                catch { result = PhoneHealthReadResult(); status = "temporarily_unavailable" }
                try Task.checkCancellation()
                let digest = await diskWriter.contentDigest(
                    state: status,
                    timezone: calendar.timeZone.identifier,
                    observations: result.observations,
                    sleepSessions: result.sleepSessions,
                    workouts: result.workouts,
                    activitySummaries: result.activitySummaries
                )
                try Task.checkCancellation()
                if skipIfUnchanged,
                   state.pending == nil,
                   state.lastSynced != nil,
                   state.lastSyncedDigest == digest {
                    failure = status == "temporarily_unavailable" ? String(localized: "暂时无法读取健康数据，请解锁手机后重试。") : nil
                    return
                }
                var next = state; next.revision += 1
                next.pending = .init(
                    device: deviceID,
                    revision: next.revision,
                    state: status,
                    observedAt: now,
                    windowStart: start,
                    timezone: calendar.timeZone.identifier,
                    observations: result.observations,
                    sleepSessions: result.sleepSessions,
                    workouts: result.workouts,
                    activitySummaries: result.activitySummaries
                )
                try await commit(next)
                do {
                    try await deliverPending(digest: digest)
                } catch let AgentClientError.http(code, _, _, _) where code == 409 {
                    var bumped = state
                    bumped.revision = max(bumped.revision + 1, Int64(Date().timeIntervalSince1970))
                    bumped.pending = .init(
                        device: deviceID,
                        revision: bumped.revision,
                        state: status,
                        observedAt: now,
                        windowStart: start,
                        timezone: calendar.timeZone.identifier,
                        observations: result.observations,
                        sleepSessions: result.sleepSessions,
                        workouts: result.workouts,
                        activitySummaries: result.activitySummaries
                    )
                    try await commit(bumped)
                    try await deliverPending(digest: digest)
                }
                failure = status == "temporarily_unavailable" ? String(localized: "暂时无法读取健康数据，请解锁手机后重试。") : nil
            } else { failure = nil }
        } catch is CancellationError { }
        catch {
            if case AgentClientError.http(401, _, _, _) = error {
                background()
                onAuthenticationRequired?(error)
            } else if case AgentClientError.http(let code, _, _, _) = error, (400..<500).contains(code) {
                // 4xx proves the Mac link is reachable; do not trigger transport failover on client validation errors.
            } else {
                onLinkFailure?(error)
            }
            failure = deletionPending ? String(localized: "连接 Mac 后将移除健康副本。") : String(localized: "尚未同步到 Mac，连接后自动重试。")
        }
    }

    private func snapshot(revision: Int64, state: String, observations: [HealthSnapshot.Observation]) -> HealthSnapshot {
        let now = Date()
        return .init(device: deviceID, revision: revision, state: state, observedAt: now, windowStart: now,
                     timezone: TimeZone.current.identifier, observations: observations)
    }
    private func deliverPending(digest: String? = nil) async throws {
        guard let pending = state.pending else { return }
        try await client.syncHealth(pending)
        let resolvedDigest: String?
        if let digest {
            resolvedDigest = digest
        } else if pending.state == "disabled" {
            resolvedDigest = nil
        } else {
            resolvedDigest = await diskWriter.contentDigest(
                state: pending.state,
                timezone: pending.timezone,
                observations: pending.observations,
                sleepSessions: pending.sleepSessions,
                workouts: pending.workouts,
                activitySummaries: pending.activitySummaries
            )
        }
        var next = state; next.pending = nil; next.lastSynced = Date()
        next.hasReadableData = !pending.observations.isEmpty
            || !pending.sleepSessions.isEmpty
            || !pending.workouts.isEmpty
            || !pending.activitySummaries.isEmpty
        next.lastSyncedDigest = resolvedDigest
        try await commit(next)
    }
    private func commit(_ next: State) async throws {
        try await diskWriter.write(next, to: file)
        state = next
    }
}
