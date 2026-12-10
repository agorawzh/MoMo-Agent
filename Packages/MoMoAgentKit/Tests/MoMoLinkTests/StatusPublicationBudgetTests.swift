import Testing
@testable import MoMoLink

struct StatusPublicationBudgetTests {
    @Test func enteringAViewingPeriodCanFlushAudioButRepeatedStatusPollsDoNot() {
        var budget = StatusPublicationBudget()
        let first = budget.peerRequestedStatus(now: 0, viewing: true)
        #expect(first)
        for now in stride(from: 5.0, through: 100.0, by: 5) {
            let repeated = budget.peerRequestedStatus(now: now, viewing: true)
            #expect(!repeated)
        }
        let reopened = budget.peerRequestedStatus(now: 116, viewing: true)
        #expect(reopened)
    }

    @Test func backgroundStatusRequestsRefreshObservationWithoutOpeningOrExtendingViewing() {
        var budget = StatusPublicationBudget()
        let passive = budget.peerRequestedStatus(now: 0)
        #expect(!passive)
        #expect(!budget.isDue(now: 5, urgent: false))
        #expect(budget.isDue(now: 60, urgent: false))
        let viewing = budget.peerRequestedStatus(now: 70, viewing: true)
        #expect(viewing)
        let background = budget.peerRequestedStatus(now: 80)
        #expect(!background)
        #expect(!budget.isDue(now: 85, urgent: false))
        #expect(budget.isDue(now: 140, urgent: false))
        let reopened = budget.peerRequestedStatus(now: 141, viewing: true)
        #expect(reopened)
    }
    @Test func passiveRecordingUsesSixtyPublicationsPerHourAndTransitionsAreImmediate() {
        var budget = StatusPublicationBudget()
        var attempts = 0
        for tick in 0..<18_000 {
            let now = Double(tick) / 5
            if budget.isDue(now: now, urgent: false) {
                budget.beganAttempt(now: now); budget.succeeded(); attempts += 1
            }
        }
        #expect(attempts == 60)
        #expect(budget.isDue(now: 3_599.9, urgent: true))
    }

    @Test func failingPublisherCannotRetryOnEveryCaptureOrForcedCallback() {
        var budget = StatusPublicationBudget()
        var attempts: [Double] = []
        for tick in 0..<3_000 {
            let now = Double(tick) / 5
            if budget.isDue(now: now, urgent: true) {
                budget.beganAttempt(now: now); budget.failed(now: now); attempts.append(now)
            }
        }
        #expect(attempts == [0, 30, 90, 210, 450])
        budget.peerRequestedStatus(now: 500)
        #expect(!budget.isDue(now: 501, urgent: true), "A status request must not clear delivery backoff.")
        budget.succeeded()
        #expect(budget.isDue(now: 501, urgent: true))
    }

    @Test func viewingLeaseExpiresWithoutNeedingADisconnectMessage() {
        var budget = StatusPublicationBudget()
        budget.peerRequestedStatus(now: 0, viewing: true)
        #expect(!budget.isDue(now: 4.9, urgent: false))
        #expect(budget.isDue(now: 5, urgent: false))
        budget.beganAttempt(now: 5); budget.succeeded()
        budget.peerRequestedStatus(now: 10, viewing: true)
        #expect(budget.isDue(now: 15, urgent: false))
        budget.beganAttempt(now: 15); budget.succeeded()
        #expect(!budget.isDue(now: 25, urgent: false))
        #expect(!budget.isPeerViewing(now: 25))
        #expect(budget.isPeerViewing(now: 24.9))
        #expect(budget.isDue(now: 75, urgent: false))
    }

    @Test func statusRequestBudgetPacesViewingActiveBadgeAndPassiveIndependently() {
        var budget = StatusRequestBudget()
        let p0 = budget.shouldRequest(kind: .passive, now: 0)
        let p1 = budget.shouldRequest(kind: .passive, now: 59.9)
        let p2 = budget.shouldRequest(kind: .passive, now: 60)
        #expect(p0)
        #expect(!p1)
        #expect(p2)

        // Active badge refresh deduplicates rapid 2s bursts while staying below the 6s view cadence,
        // and updates passive timestamp so passive does not double-fire.
        let a0 = budget.shouldRequest(kind: .activeBadge, now: 70)
        let a1 = budget.shouldRequest(kind: .activeBadge, now: 71.9)
        let p3 = budget.shouldRequest(kind: .passive, now: 120)
        let a2 = budget.shouldRequest(kind: .activeBadge, now: 72)
        #expect(a0)
        #expect(!a1)
        #expect(!p3)
        #expect(a2)

        // Explicit viewing popover still responds at 5s intervals.
        let v0 = budget.shouldRequest(kind: .viewing, now: 80)
        let v1 = budget.shouldRequest(kind: .viewing, now: 84.9)
        let v2 = budget.shouldRequest(kind: .viewing, now: 85)
        #expect(v0)
        #expect(!v1)
        #expect(v2)
    }

    @Test func reachabilityFlapsStaySilentOncePeerStatusIsKnownAndIdle() {
        var budget = StatusRequestBudget()
        // Cold start before first peer status requests status, pushes phone status, and wakes reconcile.
        let cold = budget.reachabilityRestored(
            now: 0,
            hasReceivedPeerStatus: false,
            phoneStatusSignature: "lib-1|1|true|false|192.168.1.2:9000",
            hasPendingInteractiveWork: false
        )
        #expect(cold == .init(pushPhoneStatus: true, requestPeerStatus: true, notifySubmissionChanged: true))

        // Repeated BLE reachability flaps while idle & peer status already known must emit zero wakeups.
        let flap = budget.reachabilityRestored(
            now: 30,
            hasReceivedPeerStatus: true,
            phoneStatusSignature: "lib-1|1|true|false|192.168.1.2:9000",
            hasPendingInteractiveWork: false
        )
        #expect(flap == .init(pushPhoneStatus: false, requestPeerStatus: false, notifySubmissionChanged: false))

        // Endpoint change pushes the updated phone status without triggering a reverse status request.
        let endpointChanged = budget.reachabilityRestored(
            now: 45,
            hasReceivedPeerStatus: true,
            phoneStatusSignature: "lib-1|1|true|false|192.168.1.9:9001",
            hasPendingInteractiveWork: false
        )
        #expect(endpointChanged == .init(pushPhoneStatus: true, requestPeerStatus: false, notifySubmissionChanged: false))

        // Pending retryable work wakes reconcile without spamming status_request.
        let retryable = budget.reachabilityRestored(
            now: 60,
            hasReceivedPeerStatus: true,
            phoneStatusSignature: "lib-1|1|true|false|192.168.1.9:9001",
            hasPendingInteractiveWork: true
        )
        #expect(retryable == .init(pushPhoneStatus: false, requestPeerStatus: false, notifySubmissionChanged: true))

        // After 120s interactive cooldown, identical phone status may refresh once if reachable again.
        let refreshed = budget.reachabilityRestored(
            now: 170,
            hasReceivedPeerStatus: true,
            phoneStatusSignature: "lib-1|1|true|false|192.168.1.9:9001",
            hasPendingInteractiveWork: false
        )
        #expect(refreshed == .init(pushPhoneStatus: true, requestPeerStatus: false, notifySubmissionChanged: false))

        // Resetting peer clears cached phone signature so re-binding pushes immediately.
        budget.resetPeer()
        let rebound = budget.reachabilityRestored(
            now: 175,
            hasReceivedPeerStatus: false,
            phoneStatusSignature: "lib-1|1|true|false|192.168.1.9:9001",
            hasPendingInteractiveWork: false
        )
        #expect(rebound.pushPhoneStatus)
    }

    @Test func pendingReceiptBucketsAlignWithLocalBulkSyncThresholds() {
        #expect(StatusRequestBudget.pendingReceiptBucket(for: 0) == "0")
        #expect(StatusRequestBudget.pendingReceiptBucket(for: 1) == "1-15")
        #expect(StatusRequestBudget.pendingReceiptBucket(for: 15) == "1-15")
        #expect(StatusRequestBudget.pendingReceiptBucket(for: 16) == "16-31")
        #expect(StatusRequestBudget.pendingReceiptBucket(for: 31) == "16-31")
        #expect(StatusRequestBudget.pendingReceiptBucket(for: 32) == "32+")
    }
}
