import Foundation
import Network
import MoMoAgentClient

/// Owns macOS-native `NativeRelayHost` (`URLSessionWebSocketTask` + `CryptoKit`) instances for
/// both primary and backup encrypted relays, serializing reconcile/shutdown transitions,
/// gating stale callbacks by host generation, and reacting to wake + `NWPathMonitor` changes.
@MainActor
final class DesktopRelayCoordinator {
    struct DesiredConfig: Decodable, Equatable, Sendable {
        struct Target: Decodable, Equatable, Sendable {
            let endpoint: String
            let code: String
            let registrationKey: String

            enum CodingKeys: String, CodingKey {
                case endpoint, code
                case registrationKey = "registration_key"
            }
        }

        let enabled: Bool
        let nativeRelay: Bool
        let accessPort: Int
        let primary: Target?
        let backup: Target?

        enum CodingKeys: String, CodingKey {
            case enabled
            case nativeRelay = "native_relay"
            case accessPort = "access_port"
            case primary, backup
        }
    }

    struct ReportedStates: Equatable, Sendable {
        let primary: String?
        let backup: String?
    }

    private struct ActiveHost {
        let id: UUID
        let config: NativeRelayHost.Configuration
        let host: NativeRelayHost
    }

    private struct PendingReconcile {
        let desired: DesiredConfig
        let reportedStates: ReportedStates
        let report: @MainActor (String, NativeRelayHost.Snapshot) -> Void
    }

    private var hosts: [String: ActiveHost] = [:]
    private var pathMonitor: NWPathMonitor?
    private var lastPathSignature: String?
    private var lastPrimaryInterface: String?
    private var lastVPNInterfaces: [String]?
    private var reconcileRunning = false
    private var pendingReconcile: PendingReconcile?
    private var shutDown = false

    var hasActiveHosts: Bool { !hosts.isEmpty }

    /// Synchronously fences future reconciles before asynchronous shutdown teardown begins.
    func markShuttingDown() {
        shutDown = true
        pendingReconcile = nil
    }

    func reconcile(
        _ desired: DesiredConfig,
        reportedStates: ReportedStates,
        report: @escaping @MainActor (String, NativeRelayHost.Snapshot) -> Void
    ) async {
        guard !shutDown else { return }
        pendingReconcile = PendingReconcile(
            desired: desired,
            reportedStates: reportedStates,
            report: report
        )
        guard !reconcileRunning else { return }
        reconcileRunning = true
        defer { reconcileRunning = false }

        while !shutDown, let next = pendingReconcile {
            pendingReconcile = nil
            await applyReconcile(next)
        }
        if shutDown {
            await stopAllLocked()
        }
    }

    private func applyReconcile(_ item: PendingReconcile) async {
        guard !shutDown, item.desired.enabled, item.desired.nativeRelay else {
            await stopAllLocked()
            return
        }
        await reconcileRole(
            "primary",
            target: item.desired.primary,
            reportedState: item.reportedStates.primary,
            accessPort: item.desired.accessPort,
            report: item.report
        )
        guard !shutDown else { return }
        await reconcileRole(
            "backup",
            target: item.desired.backup,
            reportedState: item.reportedStates.backup,
            accessPort: item.desired.accessPort,
            report: item.report
        )
        syncPathMonitor()
    }

    private func reconcileRole(
        _ role: String,
        target: DesiredConfig.Target?,
        reportedState: String?,
        accessPort: Int,
        report: @escaping @MainActor (String, NativeRelayHost.Snapshot) -> Void
    ) async {
        guard !shutDown,
              let target,
              let url = URL(string: target.endpoint),
              let config = try? NativeRelayHost.Configuration(
                  endpoint: url,
                  code: target.code,
                  registrationKey: target.registrationKey,
                  localPort: accessPort
              ) else {
            if let existing = hosts.removeValue(forKey: role) {
                await existing.host.stop()
            }
            return
        }

        if let existing = hosts[role], existing.config == config {
            let snap = await existing.host.currentSnapshot()
            guard !shutDown, hosts[role]?.id == existing.id else { return }
            // If the user explicitly re-saved/restarted after a permanent `needs_setup` stop,
            // Python resets its reported state to `"starting"` — restart the native host cleanly.
            if (snap.state == "needs_setup" || snap.state == "stopped") && reportedState == "starting" {
                await existing.host.stop()
                guard !shutDown, hosts[role]?.id == existing.id else { return }
                await existing.host.start()
            } else if reportedState != snap.state {
                // Self-heal after an `access_server.py` restart or transient status POST drop.
                report(role, snap)
            }
            return
        }

        if let previous = hosts.removeValue(forKey: role) {
            await previous.host.stop()
        }
        guard !shutDown else { return }

        let hostID = UUID()
        let host = NativeRelayHost(configuration: config) { [weak self] snapshot in
            Task { @MainActor [weak self] in
                guard let self, !self.shutDown, self.hosts[role]?.id == hostID else { return }
                report(role, snapshot)
            }
        }
        hosts[role] = ActiveHost(id: hostID, config: config, host: host)
        await host.start()
    }

    func wakeAll() {
        guard !shutDown else { return }
        for entry in hosts.values {
            let host = entry.host
            Task { await host.wake() }
        }
    }

    func stopAll() async {
        markShuttingDown()
        guard !reconcileRunning else { return }
        await stopAllLocked()
    }

    private func stopAllLocked() async {
        stopPathMonitor()
        let existing = hosts
        hosts.removeAll()
        for entry in existing.values {
            await entry.host.stop()
        }
    }

    private func syncPathMonitor() {
        if hosts.isEmpty || shutDown {
            stopPathMonitor()
            return
        }
        guard pathMonitor == nil else { return }
        let monitor = NWPathMonitor()
        pathMonitor = monitor
        monitor.pathUpdateHandler = { [weak self] path in
            Task { @MainActor [weak self] in
                self?.handlePathUpdate(path)
            }
        }
        monitor.start(queue: DispatchQueue(label: "com.momoagent.relay.path"))
    }

    private func stopPathMonitor() {
        pathMonitor?.cancel()
        pathMonitor = nil
        lastPathSignature = nil
        lastPrimaryInterface = nil
        lastVPNInterfaces = nil
    }

    private func handlePathUpdate(_ path: NWPath) {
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
        lastPathSignature = signature
        lastPrimaryInterface = primaryInterface
        lastVPNInterfaces = vpnInterfaces
        guard decision.signatureChanged, decision.shouldBreakDERPAndReset, path.status == .satisfied else { return }
        wakeAll()
    }
}
