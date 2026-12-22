import XCTest
import MoMoAgentClient
@testable import MoMoAgent

@MainActor
final class PhoneMacConnectionManagerTests: XCTestCase {
    func testConcurrentTriggersJoinOneProbeAndLateTimeoutPreservesConfirmedLink() async throws {
        var starts: [PhoneMacConnectionManager.Trigger] = []
        var reply: CheckedContinuation<Void, Error>?
        let started = expectation(description: "one host probe")
        started.assertForOverFulfill = true
        var restorations = 0
        let manager = PhoneMacConnectionManager(canProbe: { _ in true }, probe: { trigger in
            starts.append(trigger)
            try await withCheckedThrowingContinuation { reply = $0; started.fulfill() }
        }, onFailure: { _ in XCTFail("A newer authenticated response wins") }, onRestored: { restorations += 1 })

        manager.foreground(monitor: nil)
        let task = try XCTUnwrap(manager.request(.manual))
        await fulfillment(of: [started], timeout: 2)
        // Initial path snapshot and duplicate triggers on the same interface join the single in-flight probe.
        manager.pathChanged(signature: "wifi", satisfied: true)
        manager.pathChanged(signature: "wifi", satisfied: true)
        manager.request(.requestFailure)
        manager.confirmed()
        manager.confirmed()
        reply?.resume(throwing: URLError(.timedOut))
        await task.value
        XCTAssertEqual(starts, [.foreground])
        XCTAssertEqual(restorations, 1)
        XCTAssertEqual(manager.state, .ready)
        XCTAssertNotNil(manager.lastConfirmedAt)
        manager.background()
    }

    func testOfflineAndAuthenticationWaitForTheRightRecoverySignal() async throws {
        var allowed = false
        var starts: [PhoneMacConnectionManager.Trigger] = []
        var failures = 0
        let manager = PhoneMacConnectionManager(canProbe: { _ in true }, probe: { trigger in
            starts.append(trigger)
            if !allowed { throw AgentClientError.http(status: 401, code: nil, message: nil) }
        }, onFailure: { _ in failures += 1 }, onRestored: {})

        manager.foreground(monitor: nil)
        let initial = try XCTUnwrap(manager.request(.manual))
        await initial.value
        XCTAssertEqual(manager.state, .authenticationRequired)
        manager.pathChanged(signature: "no-network", satisfied: false)
        manager.pathChanged(signature: "wifi", satisfied: true)
        XCTAssertNil(manager.request(.requestFailure))
        allowed = true
        let manual = try XCTUnwrap(manager.request(.manual))
        await manual.value
        XCTAssertEqual(manager.state, .ready)
        manager.pathChanged(signature: "no-network", satisfied: false)
        XCTAssertEqual(manager.state, .waitingForNetwork)
        XCTAssertFalse(manager.permitsTransfers)
        XCTAssertNil(manager.request(.requestFailure))
        manager.pathChanged(signature: "cellular", satisfied: true)
        let recovery = try XCTUnwrap(manager.request(.networkPath))
        await recovery.value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertTrue(manager.permitsTransfers)
        XCTAssertEqual(starts, [.foreground, .manual, .networkPath])
        XCTAssertEqual(failures, 1)
        manager.background()
    }

    func testTransientFailureSchedulesOneRetryAndServiceErrorsStayLocal() async throws {
        var starts: [PhoneMacConnectionManager.Trigger] = []
        let restored = expectation(description: "bounded retry succeeds")
        let manager = PhoneMacConnectionManager(canProbe: { _ in true }, probe: { trigger in
            starts.append(trigger)
            if trigger == .foreground { throw URLError(.networkConnectionLost) }
        }, onFailure: { _ in }, onRestored: { restored.fulfill() })
        manager.foreground(monitor: nil)
        let first = try XCTUnwrap(manager.request(.requestFailure))
        await first.value
        XCTAssertEqual(manager.state, .retrying)
        XCTAssertNil(manager.request(.requestFailure))
        await fulfillment(of: [restored], timeout: 4)
        manager.requestFailed(URLError(.networkConnectionLost))
        manager.requestFailed(AgentClientError.http(status: 503, code: nil, message: nil))
        XCTAssertEqual(manager.state, .ready)
        XCTAssertEqual(starts, [.foreground, .retry])
        manager.background()
    }

    func testReplyFromDisconnectedPathCannotReleaseUploads() async throws {
        var reply: CheckedContinuation<Void, Never>?
        let started = expectation(description: "Wi-Fi request in flight")
        var starts: [PhoneMacConnectionManager.Trigger] = []
        var restorations = 0
        let manager = PhoneMacConnectionManager(canProbe: { _ in true }, probe: { trigger in
            starts.append(trigger)
            if trigger == .foreground {
                await withCheckedContinuation { reply = $0; started.fulfill() }
            }
        }, onFailure: { _ in XCTFail("Unexpected failure") }, onRestored: { restorations += 1 })
        defer { manager.background() }
        manager.pathChanged(signature: "wifi", satisfied: true)
        manager.foreground(monitor: nil)
        let old = try XCTUnwrap(manager.request(.manual))
        await fulfillment(of: [started], timeout: 2)
        manager.pathChanged(signature: "offline", satisfied: false)
        reply?.resume()
        await old.value
        XCTAssertEqual(manager.state, .waitingForNetwork)
        XCTAssertFalse(manager.permitsTransfers)
        XCTAssertEqual(restorations, 0)
        manager.pathChanged(signature: "cellular", satisfied: true)
        let fresh = try XCTUnwrap(manager.request(.networkPath))
        await fresh.value
        XCTAssertEqual(starts, [.foreground, .networkPath])
        XCTAssertEqual(restorations, 1)
        XCTAssertEqual(manager.state, .ready)
    }

    func testStaleUnauthorizedResponseRechecksCurrentPathWithoutExpiringPairing() async throws {
        let started = expectation(description: "first path probe")
        let restored = expectation(description: "second path authenticated")
        var reply: CheckedContinuation<Void, Error>?
        var starts: [PhoneMacConnectionManager.Trigger] = []
        let manager = PhoneMacConnectionManager(canProbe: { _ in true }, probe: { trigger in
            starts.append(trigger)
            if trigger == .foreground {
                try await withCheckedThrowingContinuation { reply = $0; started.fulfill() }
            }
        }, onFailure: { _ in XCTFail("An obsolete response must not invalidate this pairing") },
           onRestored: { restored.fulfill() })
        defer { manager.background() }
        manager.foreground(monitor: nil)
        await fulfillment(of: [started], timeout: 2)
        manager.pathChanged(signature: "wifi", satisfied: true)
        // Switching to cellular cancels the hanging Wi-Fi probe and immediately starts a fresh networkPath probe.
        manager.pathChanged(signature: "cellular", satisfied: true)
        await fulfillment(of: [restored], timeout: 2)
        // Late 401 from the cancelled Wi-Fi probe must be completely ignored without expiring pairing.
        reply?.resume(throwing: AgentClientError.http(status: 401, code: nil, message: nil))
        await Task.yield()
        XCTAssertEqual(starts, [.foreground, .networkPath])
        XCTAssertEqual(manager.state, .ready)
    }

    func testServerRetryAfterSurvivesNetworkAndForegroundChanges() async throws {
        let restored = expectation(description: "retry after server deadline")
        var starts: [ContinuousClock.Instant] = []
        let manager = PhoneMacConnectionManager(canProbe: { _ in true }, probe: { _ in
            starts.append(.now)
            if starts.count == 1 {
                throw AgentClientError.http(status: 503, code: nil, message: nil, retryAfter: 2)
            }
        }, onFailure: { _ in }, onRestored: { restored.fulfill() })
        defer { manager.background() }
        manager.foreground(monitor: nil)
        let first = try XCTUnwrap(manager.request(.requestFailure))
        await first.value
        manager.pathChanged(signature: "offline", satisfied: false)
        manager.pathChanged(signature: "cellular", satisfied: true)
        manager.background()
        manager.foreground(monitor: nil)
        await fulfillment(of: [restored], timeout: 5)
        XCTAssertEqual(starts.count, 2)
        XCTAssertGreaterThanOrEqual(starts[0].duration(to: try XCTUnwrap(starts.last)), .seconds(2))
    }

    func testBackgroundDiscardsReplyFromPreviousGeneration() async throws {
        var reply: CheckedContinuation<Void, Never>?
        let started = expectation(description: "old connection started")
        let manager = PhoneMacConnectionManager(canProbe: { _ in true }, probe: { _ in
            await withCheckedContinuation { reply = $0; started.fulfill() }
        }, onFailure: { _ in XCTFail("Stale failure") }, onRestored: { XCTFail("Stale restoration") })
        manager.foreground(monitor: nil)
        let old = try XCTUnwrap(manager.request(.manual))
        await fulfillment(of: [started], timeout: 2)
        manager.background()
        reply?.resume()
        await old.value
        XCTAssertEqual(manager.state, .idle)
        XCTAssertNil(manager.lastConfirmedAt)
    }

    func testRequestFailureProbeReturningToReadyNotifiesRestoredSoTransfersResume() async throws {
        var restorations = 0
        var shouldFail = false
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { _ in
                if shouldFail { throw URLError(.networkConnectionLost) }
            },
            onFailure: { _ in },
            onRestored: { restorations += 1 }
        )
        defer { manager.background() }
        manager.foreground(monitor: nil)
        let initial = try XCTUnwrap(manager.request(.manual))
        await initial.value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertEqual(restorations, 1)

        // T3 non-disruptive live probe: a transient `.requestFailure` while `.ready` probes in place
        // without abruptly shutting off foreground transfers if the session is still alive.
        let liveCheck = try XCTUnwrap(manager.request(.requestFailure))
        XCTAssertTrue(manager.permitsTransfers)
        XCTAssertTrue(manager.isProbingLiveSession)
        await liveCheck.value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertFalse(manager.isProbingLiveSession)
        XCTAssertTrue(manager.permitsTransfers)

        // If a probe actually fails into `.retrying`, recovering back to `.ready` must notify `onRestored`.
        shouldFail = true
        let failed = try XCTUnwrap(manager.request(.requestFailure))
        await failed.value
        XCTAssertEqual(manager.state, .retrying)
        XCTAssertFalse(manager.permitsTransfers)
        XCTAssertNotNil(manager.diagnosis)

        shouldFail = false
        let recovered = try XCTUnwrap(manager.request(.manual))
        await recovered.value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertTrue(manager.permitsTransfers)
        XCTAssertNil(manager.diagnosis)
        XCTAssertEqual(restorations, 2)
    }

    func testLongBackgroundSuspensionUsesLongForegroundFastProbeAndSilentSocketRotatesPool() async throws {
        var triggers: [PhoneMacConnectionManager.Trigger] = []
        var silentSocketRotations = 0
        let rotated = expectation(description: "silent socket rotated and re-probed")
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { trigger in
                triggers.append(trigger)
                if trigger == .silentSocket { rotated.fulfill() }
            },
            onFailure: { _ in XCTFail("Unexpected probe failure") },
            onRestored: {},
            checkHostFresh: { true },
            onSilentSocketDetected: { silentSocketRotations += 1 }
        )
        manager.longSuspensionThreshold = .milliseconds(30)
        defer { manager.background() }

        manager.foreground(monitor: nil)
        await (try XCTUnwrap(manager.request(.manual))).value
        XCTAssertEqual(triggers, [.foreground])

        // Simulate a long suspension (> threshold) so foreground uses `.longForeground`:
        // Tailscale/DERP gets a DERP-safe budget (6s warm / 15s cold), while nearby LAN stays fast (1.5s).
        manager.background()
        try await Task.sleep(for: .milliseconds(60))
        manager.foreground(monitor: nil)
        await (try XCTUnwrap(manager.request(.manual))).value
        XCTAssertEqual(triggers, [.foreground, .longForeground])
        XCTAssertEqual(manager.probeTimeout(for: .longForeground), .seconds(6))
        XCTAssertEqual(manager.probeTimeout(for: .longForeground, tailnetCold: true), .seconds(15))
        XCTAssertEqual(manager.probeTimeout(for: .silentSocket), .seconds(6))
        manager.activeRouteKind = .lan
        XCTAssertEqual(manager.probeTimeout(for: .longForeground), .milliseconds(1_500))
        XCTAssertEqual(manager.probeTimeout(for: .silentSocket), .milliseconds(1_500))
        manager.activeRouteKind = .tailnet

        // Reporting an unanswered request triggers the dual-path checkHostFresh -> rotates zombie pool.
        manager.reportUnansweredRequest()
        await fulfillment(of: [rotated], timeout: 3)
        XCTAssertEqual(silentSocketRotations, 1)
        XCTAssertEqual(triggers.last, .silentSocket)
    }

    func testBackoffResetsOnlyAfterMinimumStabilityWindowAndHostStallIsRecorded() async throws {
        var probeCount = 0
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { _ in
                probeCount += 1
                if probeCount == 1 { throw URLError(.timedOut) }
            },
            onFailure: { _ in },
            onRestored: {}
        )
        manager.backoffResetAfter = .milliseconds(150)
        defer { manager.background() }

        manager.foreground(monitor: nil)
        let first = try XCTUnwrap(manager.request(.requestFailure))
        await first.value
        XCTAssertEqual(manager.state, .retrying)
        XCTAssertEqual(manager.retryAttempts, 1)

        // Confirming immediately does NOT zero out retryAttempts until stability window elapses.
        manager.confirmed()
        XCTAssertEqual(manager.state, .ready)
        XCTAssertEqual(manager.retryAttempts, 1)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertEqual(manager.retryAttempts, 0)

        let stall = HostEventLoopStall(durationMs: 3500, loadAverage: 9.0, cpuCount: 8, recordedAt: 100)
        manager.recordHostStall(stall)
        XCTAssertEqual(manager.lastHostStall, stall)
        manager.dismissHostStall()
        XCTAssertNil(manager.lastHostStall)
    }

    func testBackgroundDisablesForegroundTransfersAndSeparatesBackgroundDelivery() async throws {
        var shouldFailAuth = false
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { _ in
                if shouldFailAuth { throw AgentClientError.http(status: 401, code: nil, message: nil) }
            },
            onFailure: { _ in },
            onRestored: {}
        )
        manager.foreground(monitor: nil)
        let ready = try XCTUnwrap(manager.request(.manual))
        await ready.value
        XCTAssertTrue(manager.permitsForegroundTransfers)
        XCTAssertTrue(manager.permitsBackgroundDelivery)

        // Going to background immediately shuts off foreground transfer polling while keeping background delivery gated separately.
        manager.background()
        XCTAssertFalse(manager.permitsForegroundTransfers)
        XCTAssertFalse(manager.permitsTransfers)
        XCTAssertTrue(manager.permitsBackgroundDelivery)

        // When authentication expires, both foreground and background delivery gates close.
        shouldFailAuth = true
        manager.foreground(monitor: nil)
        let failed = try XCTUnwrap(manager.request(.manual))
        await failed.value
        XCTAssertEqual(manager.state, .authenticationRequired)
        XCTAssertFalse(manager.permitsForegroundTransfers)
        XCTAssertFalse(manager.permitsBackgroundDelivery)
        manager.background()
        XCTAssertFalse(manager.permitsBackgroundDelivery)
    }

    func testForegroundLivenessLeaseToleratesSingleTransientMissAndDegradesOnSecondMiss() async throws {
        var livenessCalls = 0
        var failures = 0
        let firstConfirmSucceeded = expectation(description: "second liveness call rescued link after first transient miss")
        let degradedOnSecondMiss = expectation(description: "two consecutive liveness misses degraded link to retrying")
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { trigger in
                guard trigger == .liveness else { return }
                livenessCalls += 1
                switch livenessCalls {
                case 1:
                    // Miss #1: single transient jitter must NOT drop `.ready` or call `onFailure`.
                    throw URLError(.timedOut)
                case 2:
                    // Quick confirmation succeeds: link stays `.ready` with zero disruption.
                    firstConfirmSucceeded.fulfill()
                default:
                    // Sustained drop: two consecutive misses degrade to `.retrying`.
                    throw URLError(.networkConnectionLost)
                }
            },
            onFailure: { _ in
                failures += 1
                if failures == 1 { degradedOnSecondMiss.fulfill() }
            },
            onRestored: {}
        )
        manager.livenessInterval = .milliseconds(50)
        manager.livenessRetryDelay = .milliseconds(35)
        defer { manager.background() }

        manager.foreground(monitor: nil)
        await (try XCTUnwrap(manager.request(.manual))).value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertTrue(manager.permitsForegroundTransfers)

        await fulfillment(of: [firstConfirmSucceeded], timeout: 3)
        XCTAssertEqual(failures, 0, "A single transient liveness timeout must not fire onFailure")
        XCTAssertEqual(manager.state, .ready)
        XCTAssertTrue(manager.permitsForegroundTransfers)

        await fulfillment(of: [degradedOnSecondMiss], timeout: 3)
        XCTAssertEqual(failures, 1)
        XCTAssertEqual(manager.state, .retrying)
        XCTAssertFalse(manager.permitsForegroundTransfers)
        XCTAssertGreaterThanOrEqual(livenessCalls, 4)
    }

    func testRuntimeEpochChangeTriggersStateResyncWhileReady() async throws {
        var currentEpoch = "epoch-aaaa1111"
        var restorations = 0
        var managerRef: PhoneMacConnectionManager?
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { _ in
                managerRef?.recordRuntimeEpoch(currentEpoch)
            },
            onFailure: { _ in XCTFail("Unexpected failure") },
            onRestored: { restorations += 1 }
        )
        managerRef = manager
        manager.livenessInterval = nil
        defer { manager.background() }

        manager.foreground(monitor: nil)
        await (try XCTUnwrap(manager.request(.manual))).value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertEqual(manager.lastRuntimeEpoch, "epoch-aaaa1111")
        XCTAssertEqual(restorations, 1)

        // Same epoch during a live probe must not trigger redundant full restoration.
        await (try XCTUnwrap(manager.request(.liveness))).value
        XCTAssertEqual(restorations, 1)

        // Mac daemon restarted with a new runtime_epoch -> live probe triggers onRestored() resync!
        currentEpoch = "epoch-bbbb2222"
        await (try XCTUnwrap(manager.request(.liveness))).value
        XCTAssertEqual(manager.lastRuntimeEpoch, "epoch-bbbb2222")
        XCTAssertEqual(restorations, 2)
        XCTAssertEqual(manager.state, .ready)
    }

    func testSilentRecoveryGraceWindowHidesRedBannerOnFirstAutoRetry() async throws {
        var shouldFail = true
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { _ in
                if shouldFail { throw URLError(.timedOut) }
            },
            onFailure: { _ in },
            onRestored: {}
        )
        manager.livenessInterval = nil
        defer { manager.background() }

        manager.foreground(monitor: nil)
        // 1st automatic failure: calm silent-recovery grace state (no alarming red error flash).
        await (try XCTUnwrap(manager.request(.foreground))).value
        XCTAssertEqual(manager.state, .retrying)
        XCTAssertEqual(manager.retryAttempts, 1)
        XCTAssertTrue(manager.isSilentRecovering)

        // 2nd consecutive automatic failure: surface full error/diagnosis UI.
        await (try XCTUnwrap(manager.request(.retry))).value
        XCTAssertEqual(manager.retryAttempts, 2)
        XCTAssertFalse(manager.isSilentRecovering)

        // Explicit manual retry failure: always show immediate feedback (never silently hidden).
        manager.reset(clearHistory: true)
        manager.foreground(monitor: nil)
        await (try XCTUnwrap(manager.request(.manual))).value
        XCTAssertEqual(manager.retryAttempts, 1)
        XCTAssertFalse(manager.isSilentRecovering)

        // Recovery clears silent-recovery flag cleanly.
        shouldFail = false
        await (try XCTUnwrap(manager.request(.foreground))).value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertFalse(manager.isSilentRecovering)
    }

    func testInternalTransportCancellationRetriesInsteadOfStrandingIdle() async throws {
        // CONN-01: When the supervisor did NOT cancel its own Task, an internal transport
        // CancellationError / URLError(.cancelled) must schedule a retry instead of stranding `.idle`.
        var calls = 0
        let recovered = expectation(description: "retry recovered after internal cancellation")
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { _ in
                calls += 1
                if calls == 1 { throw CancellationError() }
            },
            onFailure: { _ in },
            onRestored: { recovered.fulfill() }
        )
        manager.livenessInterval = nil
        defer { manager.background() }

        manager.foreground(monitor: nil)
        let initial = try XCTUnwrap(manager.request(.manual))
        await initial.value
        XCTAssertEqual(manager.state, .retrying, "Uncancelled probe hitting internal CancellationError must enter .retrying, never .idle")
        await fulfillment(of: [recovered], timeout: 5)
        XCTAssertEqual(manager.state, .ready)
        XCTAssertEqual(calls, 2)
    }

    func testPathChangeArmsBetterRouteCheckAfterConfirmationAndSilentGraceStaysCalmWhileChecking() async throws {
        // CONN-05 + CONN-11 + CONN-13:
        var betterRouteChecked = 0
        var promotedTriggers: [PhoneMacConnectionManager.Trigger] = []
        let promoted = expectation(description: "better route promoted immediately after networkPath confirmation")
        var retryGate: CheckedContinuation<Void, Never>?
        let retryStarted = expectation(description: "first automatic retry entered .checking")

        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { trigger in
                if trigger == .foreground {
                    throw URLError(.timedOut)
                }
                if trigger == .retry {
                    await withCheckedContinuation { cont in
                        retryGate = cont
                        retryStarted.fulfill()
                    }
                    return
                }
                if trigger == .betterRoute {
                    promotedTriggers.append(trigger)
                    promoted.fulfill()
                }
            },
            onFailure: { _ in },
            onRestored: {},
            checkBetterRoute: {
                betterRouteChecked += 1
                return betterRouteChecked == 1
            }
        )
        manager.livenessInterval = nil
        manager.betterRouteInterval = .seconds(3600)
        manager.activeRouteKind = .relay
        defer { manager.background() }

        // CONN-13: betterRoute timeout scales up when tailnet is cold.
        XCTAssertEqual(manager.probeTimeout(for: .betterRoute, tailnetCold: true), .seconds(12))
        XCTAssertEqual(manager.probeTimeout(for: .betterRoute, tailnetCold: false), .seconds(5))

        manager.foreground(monitor: nil)
        // First foreground attempt fails -> retrying (attempt 1) -> silent grace is true.
        let first = try XCTUnwrap(manager.request(.foreground))
        await first.value
        XCTAssertEqual(manager.state, .retrying)
        XCTAssertTrue(manager.isSilentRecovering)

        // CONN-11: While the 1st automatic retry is actively `.checking`, isSilentRecovering stays true (no banner flicker).
        let retryTask = try XCTUnwrap(manager.request(.retry))
        await fulfillment(of: [retryStarted], timeout: 2)
        XCTAssertEqual(manager.state, .checking)
        XCTAssertTrue(manager.isSilentRecovering)
        retryGate?.resume()
        await retryTask.value
        XCTAssertEqual(manager.state, .ready)

        // CONN-05: Switching from cellular -> wifi on Relay arms immediate better-route promotion once networkPath confirms!
        manager.pathChanged(signature: "true:cellular:pdp_ip0", satisfied: true)
        manager.pathChanged(signature: "true:wifi:en0", satisfied: true)
        await fulfillment(of: [promoted], timeout: 3)
        XCTAssertEqual(betterRouteChecked, 1)
        XCTAssertEqual(promotedTriggers, [.betterRoute])
    }

    func testManualRetryFromAuthRequiredRestoresAuthRequiredOnTransientFailure() async throws {
        // CONN-14: When pairing expired (`canProbe(false) == false`) and a manual probe hits a transient
        // network error, state must return to `.authenticationRequired` instead of stranding in `.retrying`.
        var canContactServer = false
        let manager = PhoneMacConnectionManager(
            canProbe: { manual in manual || canContactServer },
            probe: { _ in throw URLError(.timedOut) },
            onFailure: { _ in },
            onRestored: {}
        )
        manager.livenessInterval = nil
        defer { manager.background() }

        manager.reset(authenticationRequired: true)
        manager.foreground(monitor: nil)
        XCTAssertEqual(manager.state, .authenticationRequired)

        let manual = try XCTUnwrap(manager.request(.manual))
        await manual.value
        XCTAssertEqual(manager.state, .authenticationRequired, "Must not strand in .retrying when automatic retry is gated off")
        canContactServer = true
    }

    func testForegroundRetryBackoffStaysBoundedAndUserActionWakesFromBackoff() async throws {
        var starts: [PhoneMacConnectionManager.Trigger] = []
        var shouldFail = true
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { trigger in
                starts.append(trigger)
                if shouldFail { throw URLError(.timedOut) }
            },
            onFailure: { _ in },
            onRestored: {}
        )
        manager.livenessInterval = nil
        manager.maxRetryBackoff = PhoneMacConnectionManager.defaultMaxRetryBackoff
        defer { manager.background() }

        // Bounded foreground retry backoff: 1.5 -> 3 -> 6 -> 12 -> 20s (never drifting to 120s).
        XCTAssertEqual(manager.retryBackoffCeiling(forFailures: 0), 1.5, accuracy: 0.001)
        XCTAssertEqual(manager.retryBackoffCeiling(forFailures: 3), 12.0, accuracy: 0.001)
        XCTAssertEqual(manager.retryBackoffCeiling(forFailures: 4), 20.0, accuracy: 0.001)
        XCTAssertEqual(manager.retryBackoffCeiling(forFailures: 7), 20.0, accuracy: 0.001)

        // When backed off in `.retrying`, an explicit user action (`wakeIfBackedOff`) breaks out immediately.
        manager.foreground(monitor: nil)
        await (try XCTUnwrap(manager.request(.foreground))).value
        XCTAssertEqual(manager.state, .retrying)

        shouldFail = false
        let woken = try XCTUnwrap(manager.wakeIfBackedOff())
        await woken.value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertEqual(starts, [.foreground, .manual])

        // Already `.ready`: wakeIfBackedOff is a no-op.
        XCTAssertNil(manager.wakeIfBackedOff())
    }

    func testVPNPathSignatureTriggersRecoveryAndAwaitsAsyncPrePathResetBeforeProbing() async throws {
        // Wi-Fi Assist secondary cellular stays ignored (only primary interface + active .other VPN interfaces enter signature).
        let wifiOnly = PhoneMacConnectionManager.formatPrimaryPathSignature(
            satisfied: true, primaryType: "wifi", primaryNames: ["en0"], vpnNames: []
        )
        let wifiWithVPN = PhoneMacConnectionManager.formatPrimaryPathSignature(
            satisfied: true, primaryType: "wifi", primaryNames: ["en0"], vpnNames: ["utun4"]
        )
        let wifiWithNewVPN = PhoneMacConnectionManager.formatPrimaryPathSignature(
            satisfied: true, primaryType: "wifi", primaryNames: ["en0"], vpnNames: ["utun5"]
        )
        let pureOther = PhoneMacConnectionManager.formatPrimaryPathSignature(
            satisfied: true, primaryType: "other", primaryNames: ["utun4"], vpnNames: ["utun4"]
        )
        XCTAssertEqual(wifiOnly, "true:wifi:en0")
        XCTAssertEqual(wifiWithVPN, "true:wifi:en0|vpn:utun4")
        XCTAssertEqual(wifiWithNewVPN, "true:wifi:en0|vpn:utun5")
        XCTAssertEqual(pureOther, "true:other:utun4")
        XCTAssertEqual(
            PhoneMacConnectionManager.formatPrimaryPathSignature(satisfied: false, primaryType: "wifi", primaryNames: ["en0"], vpnNames: ["utun4"]),
            "false:none"
        )

        var timeline: [String] = []
        var betterRouteChecked = 0
        var allowPromotion = false
        let firstNetworkProbeDone = expectation(description: "first networkPath probe completed after burst")
        let promoted = expectation(description: "better route checked after VPN toggle off")
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { trigger in
                timeline.append("probe:\(trigger.rawValue)")
                if trigger == .networkPath && !allowPromotion {
                    firstNetworkProbeDone.fulfill()
                }
                if trigger == .betterRoute {
                    promoted.fulfill()
                }
            },
            onFailure: { _ in XCTFail("Unexpected probe failure") },
            onRestored: {},
            checkBetterRoute: {
                guard allowPromotion else { return false }
                betterRouteChecked += 1
                return true
            }
        )
        manager.livenessInterval = nil
        manager.betterRouteInterval = .seconds(3600)
        manager.activeRouteKind = .relay
        defer { manager.background() }

        manager.foreground(monitor: nil)
        await (try XCTUnwrap(manager.request(.foreground))).value
        manager.pathChanged(signature: wifiOnly, satisfied: true)
        timeline.removeAll()

        // Rapid VPN burst (utun4 -> utun5): async transport resets run in FIFO order, and `.networkPath`
        // probe starts ONLY AFTER the final reset finishes (never racing with RelaySessionPool.suspend()).
        var releaseFirstReset: CheckedContinuation<Void, Never>?
        let firstResetStarted = expectation(description: "first pre-path reset started")
        let task1 = manager.enqueuePathUpdate(signature: wifiWithVPN, satisfied: true) {
            timeline.append("reset:utun4:start")
            firstResetStarted.fulfill()
            await withCheckedContinuation { releaseFirstReset = $0 }
            timeline.append("reset:utun4:done")
        }
        await fulfillment(of: [firstResetStarted], timeout: 2)

        let task2 = manager.enqueuePathUpdate(signature: wifiWithNewVPN, satisfied: true) {
            timeline.append("reset:utun5:start")
            try? await Task.sleep(for: .milliseconds(20))
            timeline.append("reset:utun5:done")
        }

        releaseFirstReset?.resume()
        await task1.value
        await task2.value
        await fulfillment(of: [firstNetworkProbeDone], timeout: 2)

        XCTAssertEqual(timeline, [
            "reset:utun4:start",
            "reset:utun4:done",
            "reset:utun5:start",
            "reset:utun5:done",
            "probe:networkPath",
        ])

        // Turning VPN off with a duplicate burst (wifiOnly -> wifiOnly) still fires `.networkPath` once
        // after both resets finish and arms immediate better-route promotion.
        timeline.removeAll()
        allowPromotion = true
        var releaseOffReset: CheckedContinuation<Void, Never>?
        let offResetStarted = expectation(description: "vpn off reset started")
        let offTask1 = manager.enqueuePathUpdate(signature: wifiOnly, satisfied: true) {
            timeline.append("reset:off1:start")
            offResetStarted.fulfill()
            await withCheckedContinuation { releaseOffReset = $0 }
            timeline.append("reset:off1:done")
        }
        await fulfillment(of: [offResetStarted], timeout: 2)
        let offTask2 = manager.enqueuePathUpdate(signature: wifiOnly, satisfied: true) {
            timeline.append("reset:off2")
        }
        releaseOffReset?.resume()
        await offTask1.value
        await offTask2.value
        await fulfillment(of: [promoted], timeout: 3)
        XCTAssertEqual(betterRouteChecked, 1)
        XCTAssertEqual(timeline, [
            "reset:off1:start",
            "reset:off1:done",
            "reset:off2",
            "probe:networkPath",
            "probe:betterRoute",
        ])
    }

    func testRecoveryBannerShowsOnlyActionableOutagesInBackendMode() {
        // Calm initial connecting & first silent retry stay completely invisible in Mac-as-Backend mode.
        let initialConnecting = RemoteTaskRecoveryView.ConnectionStatus(
            isConnecting: true,
            suppressCalmConnectingBanner: true,
            isWaitingForNetwork: false,
            isRetrying: false,
            isUnavailable: false,
            isAuthenticationRequired: false,
            isSilentRecovering: false
        )
        XCTAssertFalse(initialConnecting.showsActionableBanner)

        let silentRetry = RemoteTaskRecoveryView.ConnectionStatus(
            isConnecting: false,
            suppressCalmConnectingBanner: true,
            isWaitingForNetwork: false,
            isRetrying: true,
            isUnavailable: false,
            isAuthenticationRequired: false,
            isSilentRecovering: true
        )
        XCTAssertFalse(silentRetry.showsActionableBanner)

        // Background auto-retry stays silent in Mac-as-Backend chat (no "正在恢复同步" banner churn).
        let retrying = RemoteTaskRecoveryView.ConnectionStatus(
            isConnecting: false,
            suppressCalmConnectingBanner: true,
            isWaitingForNetwork: false,
            isRetrying: true,
            isUnavailable: false,
            isAuthenticationRequired: false,
            isSilentRecovering: false
        )
        XCTAssertFalse(retrying.showsActionableBanner)

        // Definite outages (offline network, unavailable, 401 auth) DO surface cleanly.
        let offline = RemoteTaskRecoveryView.ConnectionStatus(
            isConnecting: false,
            suppressCalmConnectingBanner: true,
            isWaitingForNetwork: true,
            isRetrying: false,
            isUnavailable: false,
            isAuthenticationRequired: false
        )
        XCTAssertTrue(offline.showsActionableBanner)

        let unavailable = RemoteTaskRecoveryView.ConnectionStatus(
            isConnecting: false,
            suppressCalmConnectingBanner: true,
            isWaitingForNetwork: false,
            isRetrying: false,
            isUnavailable: true,
            isAuthenticationRequired: false
        )
        XCTAssertTrue(unavailable.showsActionableBanner)

        let authExpired = RemoteTaskRecoveryView.ConnectionStatus(
            isConnecting: false,
            suppressCalmConnectingBanner: true,
            isWaitingForNetwork: false,
            isRetrying: false,
            isUnavailable: false,
            isAuthenticationRequired: true
        )
        XCTAssertTrue(authExpired.showsActionableBanner)

        // Mac Desktop (connectionStatus == nil) and iPhone both stay silent during .retrying
        // while always surfacing store-level definite outages (.unavailable / .authenticationRequired).
        XCTAssertFalse(RemoteTaskRecoveryView.shouldShowBanner(storeConnectionState: .retrying, connectionStatus: nil))
        XCTAssertTrue(RemoteTaskRecoveryView.shouldShowBanner(storeConnectionState: .unavailable, connectionStatus: nil))
        XCTAssertTrue(RemoteTaskRecoveryView.shouldShowBanner(storeConnectionState: .authenticationRequired, connectionStatus: nil))
        XCTAssertFalse(RemoteTaskRecoveryView.shouldShowBanner(storeConnectionState: .ready, connectionStatus: initialConnecting))
        XCTAssertFalse(RemoteTaskRecoveryView.shouldShowBanner(storeConnectionState: .retrying, connectionStatus: silentRetry))
        XCTAssertFalse(RemoteTaskRecoveryView.shouldShowBanner(storeConnectionState: .retrying, connectionStatus: retrying))
        XCTAssertTrue(RemoteTaskRecoveryView.shouldShowBanner(storeConnectionState: .unavailable, connectionStatus: initialConnecting))
        XCTAssertTrue(RemoteTaskRecoveryView.shouldShowBanner(storeConnectionState: .authenticationRequired, connectionStatus: initialConnecting))
    }

    func testRequestFailureProbeConfirmedWhileReadyInvokesOnProbeConfirmedCallback() async throws {
        var restoredCount = 0
        var probeConfirmedCount = 0
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { _ in },
            onFailure: { _ in XCTFail("Unexpected probe failure") },
            onRestored: { restoredCount += 1 },
            onProbeConfirmed: { probeConfirmedCount += 1 }
        )
        defer { manager.background() }
        manager.foreground(monitor: nil)
        let initial = try XCTUnwrap(manager.request(.manual))
        await initial.value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertEqual(restoredCount, 1)
        XCTAssertEqual(probeConfirmedCount, 0)

        let reqFailureProbe = try XCTUnwrap(manager.request(.requestFailure))
        await reqFailureProbe.value
        XCTAssertEqual(manager.state, .ready)
        XCTAssertEqual(restoredCount, 1, "Non-disruptive requestFailure probe while ready must preserve live session")
        XCTAssertEqual(probeConfirmedCount, 1, "Confirmed requestFailure probe while ready must notify onProbeConfirmed so pending notification catch-up retries")
    }

    func testReportUnansweredRequestDetectsSilentSocketDuringWarmForegroundCheckingProbe() async throws {
        var starts: [PhoneMacConnectionManager.Trigger] = []
        var foregroundReply: CheckedContinuation<Void, Error>?
        var silentDetections = 0
        let foregroundStarted = expectation(description: "warm foreground probe started")
        let restored = expectation(description: "silent socket recovery completed")
        let manager = PhoneMacConnectionManager(
            canProbe: { _ in true },
            probe: { trigger in
                starts.append(trigger)
                if trigger == .foreground {
                    try await withCheckedThrowingContinuation {
                        foregroundReply = $0
                        foregroundStarted.fulfill()
                    }
                }
            },
            onFailure: { _ in XCTFail("Silent socket recovery should replace hung foreground probe cleanly") },
            onRestored: { restored.fulfill() },
            checkHostFresh: { true },
            onSilentSocketDetected: { silentDetections += 1 }
        )
        defer {
            foregroundReply?.resume(throwing: CancellationError())
            manager.background()
        }
        manager.foreground(monitor: nil)
        await fulfillment(of: [foregroundStarted], timeout: 2)
        XCTAssertEqual(manager.state, .checking)
        XCTAssertEqual(manager.lastTrigger, .foreground)

        manager.reportUnansweredRequest()
        await fulfillment(of: [restored], timeout: 3)
        XCTAssertEqual(silentDetections, 1, "Watchdog must trigger silent-socket check even when a warm non-breakDERP .foreground probe is hanging in .checking")
        XCTAssertEqual(starts, [.foreground, .silentSocket])
        XCTAssertEqual(manager.state, .ready)
    }
}
