import Foundation
import XCTest
@testable import MoMoAgentClient

final class ConnectionArchitectureTests: XCTestCase {
    func testRouteCatalogOrdersByPriorityAndRejectsCleartextLearnedLAN() {
        let relay = ConnectionRoute(
            baseURL: URL(string: "https://relay.example")!,
            dataURL: URL(string: "https://relay.example/context")!,
            network: "relay",
            relayCode: Data(repeating: 7, count: 32).relayBase64URL
        )
        let tailnet = ConnectionRoute(
            baseURL: URL(string: "http://100.64.0.2:8767")!,
            dataURL: URL(string: "http://100.64.0.2:8767/context")!,
            network: "tailscale"
        )
        let lanHTTPS = ConnectionRoute(
            baseURL: URL(string: "https://192.168.1.10:8443")!,
            dataURL: URL(string: "https://192.168.1.10:8443/context")!
        )

        var catalog = ConnectionRouteCatalog(primary: relay, alternates: [tailnet])
        XCTAssertEqual(catalog.routes.map(\.kind), [.tailnet, .relay])

        // Learning a plain HTTP LAN endpoint must be rejected (cannot prove host identity).
        let changedPlain = catalog.learn([
            ReportedDirectEndpoint(baseURL: URL(string: "http://192.168.1.10:8767")!)
        ])
        XCTAssertFalse(changedPlain)
        XCTAssertEqual(catalog.routes.count, 2)

        // Learning an HTTPS LAN endpoint is accepted and ranked ahead of Tailnet & Relay.
        let changedHTTPS = catalog.learn([
            ReportedDirectEndpoint(baseURL: lanHTTPS.baseURL, dataURL: lanHTTPS.dataURL)
        ])
        XCTAssertTrue(changedHTTPS)
        XCTAssertEqual(catalog.routes.map(\.kind), [.lan, .tailnet, .relay])

        // Learning a valid HTTPS backup E2EE relay route is accepted; HTTP or missing relay_code is rejected.
        let backupCode = Data(repeating: 11, count: 32).relayBase64URL
        XCTAssertFalse(catalog.learn([
            ReportedDirectEndpoint(baseURL: URL(string: "http://relay-bad.example")!, network: "relay", relayCode: backupCode),
            ReportedDirectEndpoint(baseURL: URL(string: "https://relay-nocode.example")!, network: "relay", relayCode: nil),
        ]))
        XCTAssertTrue(catalog.learn([
            ReportedDirectEndpoint(
                baseURL: URL(string: "https://backup-relay.example")!,
                dataURL: URL(string: "https://backup-relay.example/context")!,
                network: "relay",
                relayCode: backupCode
            )
        ]))
        XCTAssertTrue(catalog.routes.contains { $0.baseURL.host == "backup-relay.example" && $0.relayCode == backupCode })

        // Silent backoff and better-route cooldown suppress flaky routes until reset.
        let now = ContinuousClock.now
        XCTAssertEqual(catalog.eligibleBetterRoutes(than: relay.id, now: now).map(\.kind), [.lan, .tailnet])
        catalog.markRouteSilent(lanHTTPS.id, now: now)
        XCTAssertEqual(catalog.eligibleBetterRoutes(than: relay.id, now: now).map(\.kind), [.tailnet])
        catalog.markBetterRouteFailed(tailnet.id, now: now)
        XCTAssertTrue(catalog.eligibleBetterRoutes(than: relay.id, now: now).isEmpty)

        catalog.resetSilentBackoff()
        // LAN silent backoff clears on network change, while tailnet's 5-min connect failure cooldown holds.
        XCTAssertEqual(catalog.eligibleBetterRoutes(than: relay.id, now: now).map(\.kind), [.lan])
    }

    func testRouteRacerPrefersDirectWithinHeadStartAndFallsBackWhenDirectStalls() async {
        let lan = ConnectionRoute(baseURL: URL(string: "https://192.168.1.10:8443")!)
        let relay = ConnectionRoute(
            baseURL: URL(string: "https://relay.example")!,
            network: "relay",
            relayCode: Data(repeating: 9, count: 32).relayBase64URL
        )

        // Case 1: LAN answers inside headStart even though Relay answered slightly sooner -> LAN wins.
        let directWin = await ConnectionRouteRacer.selectRoute(
            from: [lan, relay],
            headStart: .milliseconds(250)
        ) { route in
            if route.kind == .lan {
                try? await Task.sleep(for: .milliseconds(60))
            }
            return .answered
        }
        XCTAssertEqual(directWin?.id, lan.id)

        // Case 2: LAN hangs past headStart while Relay answers quickly -> Relay wins without waiting for LAN.
        let start = ContinuousClock.now
        let relayWin = await ConnectionRouteRacer.selectRoute(
            from: [lan, relay],
            headStart: .milliseconds(120)
        ) { route in
            if route.kind == .lan {
                try? await Task.sleep(for: .seconds(5))
                return .silent
            }
            try? await Task.sleep(for: .milliseconds(20))
            return .answered
        }
        let elapsed = start.duration(to: .now)
        XCTAssertEqual(relayWin?.id, relay.id)
        XCTAssertLessThan(elapsed, .seconds(1))
    }

    func testConnectionDiagnosisPinpointsEachHopAndFormatsHostStall() {
        let offline = ConnectionDiagnosisEngine.diagnose(
            isOffline: true, isAuthRequired: false, routeKind: .tailnet, error: nil, attempts: 0
        )
        XCTAssertEqual(offline?.failedHop, .device)

        let pac = ConnectionDiagnosisEngine.diagnose(
            isOffline: false, isAuthRequired: false, routeKind: .tailnet,
            error: URLError(.cannotConnectToHost), attempts: 1, tailnetState: "Starting", pacError: true
        )
        XCTAssertEqual(pac?.failedHop, .localProxy)

        let server503 = ConnectionDiagnosisEngine.diagnose(
            isOffline: false, isAuthRequired: false, routeKind: .tailnet,
            error: AgentClientError.http(status: 503, code: nil, message: nil), attempts: 2, tailnetState: "Running"
        )
        XCTAssertEqual(server503?.failedHop, .server)
        XCTAssertTrue(server503?.plainTextReport.contains("HTTP 状态: 503") == true)

        let stall = HostEventLoopStall(durationMs: 4200, loadAverage: 14.5, cpuCount: 10, recordedAt: 1000)
        XCTAssertEqual(stall.noticeTitle, "Mac 刚才卡顿了约 4 秒")
        XCTAssertTrue(stall.noticeDetail.contains("CPU 过载"))
    }

    func testCapabilitiesConnectionMetadataDecodesRuntimeEpoch() throws {
        let payload = """
        {
          "features": { "run_submission": true },
          "momo_connection": {
            "runtime_epoch": "0123456789abcdef",
            "direct_endpoints": [
              { "base_url": "http://100.64.0.2:8767", "data_url": "http://100.64.0.2:8767/context", "network": "tailscale" }
            ]
          }
        }
        """
        let caps = try JSONDecoder().decode(AgentCapabilities.self, from: Data(payload.utf8))
        XCTAssertEqual(caps.momoConnection?.runtimeEpoch, "0123456789abcdef")
        XCTAssertEqual(caps.momoConnection?.directEndpoints?.count, 1)

        // Backward compatibility when older Mac servers omit runtime_epoch.
        let legacyPayload = """
        {
          "features": { "run_submission": true },
          "momo_connection": {}
        }
        """
        let legacy = try JSONDecoder().decode(AgentCapabilities.self, from: Data(legacyPayload.utf8))
        XCTAssertNil(legacy.momoConnection?.runtimeEpoch)
    }

    func testRelayProtocolFailureIsTransientAndRouteCatalogReconcilesAndPreservesBackoffOnPromote() {
        // CONN-03: transient relay protocol drops must retry automatically instead of stranding `.unavailable`.
        XCTAssertTrue(AgentTransportFailure.isTransient(RelayError.protocolFailure))
        XCTAssertTrue(AgentTransportFailure.isTransient(RelayError.unavailable))
        XCTAssertFalse(AgentTransportFailure.isTransient(RelayError.authentication))
        XCTAssertFalse(AgentTransportFailure.isTransient(RelayError.invalidConfiguration))

        // CONN-07: authoritative reconcile removes disabled backup relay while preserving active primary,
        // eligibleFailoverRoutes respects silent backoff, and promoting preserves backoff history.
        let tailnet = ConnectionRoute(
            baseURL: URL(string: "http://100.64.0.2:8767")!,
            dataURL: URL(string: "http://100.64.0.2:8767/context")!,
            network: "tailscale"
        )
        let backupCode = Data(repeating: 17, count: 32).relayBase64URL
        let backupRelay = ConnectionRoute(
            baseURL: URL(string: "https://backup-relay.example")!,
            dataURL: URL(string: "https://backup-relay.example/context")!,
            network: "relay",
            relayCode: backupCode
        )
        let lanHTTPS = ConnectionRoute(
            baseURL: URL(string: "https://192.168.1.50:8443")!,
            dataURL: URL(string: "https://192.168.1.50:8443/context")!
        )

        var catalog = ConnectionRouteCatalog(primary: tailnet, alternates: [backupRelay, lanHTTPS])
        let now = ContinuousClock.now
        catalog.markRouteSilent(lanHTTPS.id, now: now)
        // Automatic failover skips silent routes; manual failover includes them.
        XCTAssertEqual(catalog.eligibleFailoverRoutes(excluding: tailnet.id, includeSilent: false, now: now).map(\.id), [backupRelay.id])
        XCTAssertEqual(catalog.eligibleFailoverRoutes(excluding: tailnet.id, includeSilent: true, now: now).count, 2)

        // Promoting backupRelay preserves lanHTTPS's silent backoff instead of wiping history.
        let promoted = catalog.promoting(backupRelay)
        XCTAssertEqual(promoted.eligibleBetterRoutes(than: backupRelay.id, now: now).map(\.id), [tailnet.id])

        // REG-02: Reconciling while Mac Tailscale is transiently starting (only backupRelay reported)
        // MUST preserve existing tailnet route so Relay -> Tailscale promotion stays intact!
        var preservedTailnet = ConnectionRouteCatalog(primary: backupRelay, alternates: [tailnet])
        let wipedTailnet = preservedTailnet.learn([
            ReportedDirectEndpoint(baseURL: backupRelay.baseURL, dataURL: backupRelay.dataURL, network: "relay", relayCode: backupCode)
        ], reconcile: true, backupRelayEnabled: true, preserving: backupRelay.id)
        XCTAssertFalse(wipedTailnet)
        XCTAssertEqual(Set(preservedTailnet.routes.map(\.id)), Set([tailnet.id, backupRelay.id]))

        // Reconciling when Mac explicitly disables backupRelay prunes backupRelay while preserving primary tailnet.
        var reconciled = ConnectionRouteCatalog(primary: tailnet, alternates: [backupRelay])
        let changed = reconciled.learn([
            ReportedDirectEndpoint(baseURL: tailnet.baseURL, dataURL: tailnet.dataURL, network: "tailscale")
        ], reconcile: true, backupRelayEnabled: false, preserving: tailnet.id)
        XCTAssertTrue(changed)
        XCTAssertEqual(reconciled.routes.map(\.id), [tailnet.id])

        // Reconciling when Mac reports a replacement Tailscale IP swaps out the stale IP while keeping backupRelay.
        let newTailnet = ConnectionRoute(
            baseURL: URL(string: "http://100.64.0.99:8767")!,
            dataURL: URL(string: "http://100.64.0.99:8767/context")!,
            network: "tailscale"
        )
        let rotatedIP = preservedTailnet.learn([
            ReportedDirectEndpoint(baseURL: newTailnet.baseURL, dataURL: newTailnet.dataURL, network: "tailscale")
        ], reconcile: true, backupRelayEnabled: true, preserving: backupRelay.id)
        XCTAssertTrue(rotatedIP)
        XCTAssertEqual(Set(preservedTailnet.routes.map(\.id)), Set([newTailnet.id, backupRelay.id]))

        // CONN-12: control-plane warning while BackendState == Running pins diagnosis to `.transport`.
        let cpDiag = ConnectionDiagnosisEngine.diagnose(
            isOffline: false,
            isAuthRequired: false,
            routeKind: .tailnet,
            error: URLError(.timedOut),
            attempts: 1,
            tailnetState: "Running",
            pacError: false,
            controlPlaneWarning: "Tailscale 控制面暂时离线，正在自动恢复"
        )
        XCTAssertEqual(cpDiag?.failedHop, .transport)
        XCTAssertTrue(cpDiag?.headline.contains("控制面") == true)
        XCTAssertTrue(cpDiag?.plainTextReport.contains("控制面状态: 离线恢复中") == true)
    }

    func testRoutedBackendEndpointHotSwapsRouteAtomicallyAcrossSharedClients() async throws {
        actor RecordingTransport: AgentTransport {
            let requiresExclusiveRouting = true
            let label: String
            var seenURLs: [String] = []
            init(label: String) { self.label = label }
            func open(_ request: URLRequest) async throws -> AgentByteStream? {
                seenURLs.append(request.url?.absoluteString ?? "")
                let payload = Data("{\"features\":{\"run_submission\":true}}".utf8)
                return AgentByteStream(status: 200, contentType: "application/json", chunks: AsyncThrowingStream {
                    $0.yield(payload); $0.finish()
                })
            }
        }

        let transportA = RecordingTransport(label: "tailnet")
        let transportB = RecordingTransport(label: "relay-like")
        let endpoint = try RoutedBackendEndpoint(baseURL: URL(string: "http://100.64.0.2:8767")!, transport: transportA)
        let client1 = try AgentClient(endpoint: endpoint, credential: "fixture", assistantID: UUID())
        let client2 = try AgentClient(endpoint: endpoint, credential: "fixture", assistantID: UUID())
        XCTAssertTrue(client1.supportsLargePayloads)

        _ = try await client1.capabilities()
        let seenA1 = await transportA.seenURLs
        XCTAssertEqual(seenA1, ["http://100.64.0.2:8767/v1/capabilities"])

        // Hot-swap route in-place: BOTH pre-existing clients immediately route to the new URL + transport.
        try endpoint.update(baseURL: URL(string: "https://relay.example.invalid")!, transport: transportB)
        _ = try await client1.capabilities()
        _ = try await client2.capabilities()
        let seenB = await transportB.seenURLs
        XCTAssertEqual(seenB, [
            "https://relay.example.invalid/v1/capabilities",
            "https://relay.example.invalid/v1/capabilities",
        ])

        // Swapping to an actual RelayTransport dynamically updates supportsLargePayloads to false.
        let relayCode = Data(repeating: 9, count: 32).relayBase64URL
        let realRelay = try RelayTransport(endpoint: URL(string: "https://relay.example.invalid")!, code: relayCode)
        try endpoint.update(baseURL: URL(string: "https://relay.example.invalid")!, transport: realRelay)
        XCTAssertFalse(client1.supportsLargePayloads)
        XCTAssertFalse(client2.supportsLargePayloads)
    }
}
