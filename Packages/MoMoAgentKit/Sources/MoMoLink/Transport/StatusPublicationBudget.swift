import Foundation

/// Replaceable status has its own budget; capture and durable receipts never wait for it.
public struct StatusPublicationBudget: Sendable {
    public static let passiveInterval: TimeInterval = 60
    public static let viewingInterval: TimeInterval = 5
    private var lastAttempt: TimeInterval = -.infinity
    private var retryAt: TimeInterval = -.infinity
    private var backoff = LinkRetryBackoff()
    private var viewingUntil: TimeInterval = -.infinity

    public init() {}

    @discardableResult public mutating func peerRequestedStatus(now: TimeInterval, viewing: Bool = false) -> Bool {
        let beganViewing = viewing && now >= viewingUntil
        if viewing { viewingUntil = now + 15 }
        lastAttempt = now
        return beganViewing
    }

    public func isPeerViewing(now: TimeInterval) -> Bool {
        now < viewingUntil
    }

    public func isDue(now: TimeInterval, urgent: Bool) -> Bool {
        guard now >= retryAt else { return false }
        let interval = now < viewingUntil ? Self.viewingInterval : Self.passiveInterval
        return urgent || now - lastAttempt >= interval
    }

    public mutating func beganAttempt(now: TimeInterval) { lastAttempt = now }
    public mutating func succeeded() { retryAt = -.infinity; backoff.reset() }
    public mutating func failed(now: TimeInterval) { retryAt = now + backoff.nextDelay() }
}

/// Coordinates outbound `status_request` rate limits and BLE reachability-flap suppression so
/// transient WatchConnectivity reachability churn never wakes the peer radio or triggers empty reconciliations.
public struct StatusRequestBudget: Sendable {
    public enum RequestKind: Sendable {
        case viewing
        case activeBadge
        case passive
    }

    public struct ReachabilityActions: Equatable, Sendable {
        public let pushPhoneStatus: Bool
        public let requestPeerStatus: Bool
        public let notifySubmissionChanged: Bool
    }

    public static let viewingInterval: TimeInterval = 5
    /// Deduplicates rapid view/tab bursts while keeping enough margin below the 6s active-badge poll
    /// and 10s `WatchStatusPresentation.hasRecentSamples` freshness window to avoid yellow-dot flashes.
    public static let activeBadgeInterval: TimeInterval = 2
    public static let passiveInterval: TimeInterval = 60
    public static let interactivePhonePushCooldown: TimeInterval = 120

    public static func pendingReceiptBucket(for count: Int) -> String {
        switch count {
        case ...0: return "0"
        case 1...15: return "1-15"
        case 16...31: return "16-31"
        default: return "32+"
        }
    }

    private var lastViewingAt: TimeInterval = -.infinity
    private var lastActiveAt: TimeInterval = -.infinity
    private var lastPassiveAt: TimeInterval = -.infinity
    private var lastPushedPhoneSignature: String?
    private var lastPushedPhoneAt: TimeInterval = -.infinity

    public init() {}

    public mutating func shouldRequest(kind: RequestKind, now: TimeInterval) -> Bool {
        switch kind {
        case .viewing:
            guard now - lastViewingAt >= Self.viewingInterval else { return false }
            lastViewingAt = now
            lastActiveAt = now
            lastPassiveAt = now
            return true
        case .activeBadge:
            guard now - lastActiveAt >= Self.activeBadgeInterval else { return false }
            lastActiveAt = now
            lastPassiveAt = now
            return true
        case .passive:
            guard now - lastPassiveAt >= Self.passiveInterval else { return false }
            lastPassiveAt = now
            return true
        }
    }

    public mutating func shouldPushInteractivePhoneStatus(signature: String, now: TimeInterval) -> Bool {
        if signature != lastPushedPhoneSignature || now - lastPushedPhoneAt >= Self.interactivePhonePushCooldown {
            lastPushedPhoneSignature = signature
            lastPushedPhoneAt = now
            return true
        }
        return false
    }

    public mutating func noteInteractivePhoneStatusPushed(signature: String, now: TimeInterval) {
        lastPushedPhoneSignature = signature
        lastPushedPhoneAt = now
    }

    public mutating func reachabilityRestored(
        now: TimeInterval,
        hasReceivedPeerStatus: Bool,
        phoneStatusSignature: String?,
        hasPendingInteractiveWork: Bool
    ) -> ReachabilityActions {
        let pushPhoneStatus: Bool
        if let signature = phoneStatusSignature {
            pushPhoneStatus = shouldPushInteractivePhoneStatus(signature: signature, now: now)
        } else {
            pushPhoneStatus = false
        }
        let requestPeerStatus = !hasReceivedPeerStatus && shouldRequest(kind: .passive, now: now)
        let notifySubmissionChanged = hasPendingInteractiveWork || !hasReceivedPeerStatus
        return ReachabilityActions(
            pushPhoneStatus: pushPhoneStatus,
            requestPeerStatus: requestPeerStatus,
            notifySubmissionChanged: notifySubmissionChanged
        )
    }

    public mutating func resetPeer() {
        lastPushedPhoneSignature = nil
        lastPushedPhoneAt = -.infinity
    }
}
