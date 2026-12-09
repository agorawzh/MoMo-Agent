import Foundation

/// Coalesces recovery requests without dropping the request that arrives during the cooldown.
/// The owner must recheck recording intent, generation and audio availability inside the operation.
@MainActor
public final class CaptureRecoveryScheduler {
    private let minimumInterval: TimeInterval
    private let immediateMinimumInterval: TimeInterval
    private var nextAttempt: TimeInterval = 0
    private var nextImmediateAttempt: TimeInterval = 0
    private var pending: Task<Void, Never>?
    private var pendingDeadline: TimeInterval?
    private var requestID: UUID?

    public init(minimumInterval: TimeInterval = 30, immediateMinimumInterval: TimeInterval = 2) {
        precondition(minimumInterval.isFinite && minimumInterval >= 0)
        precondition(immediateMinimumInterval.isFinite && immediateMinimumInterval >= 0)
        self.minimumInterval = minimumInterval
        self.immediateMinimumInterval = min(immediateMinimumInterval, minimumInterval)
    }

    deinit { pending?.cancel() }

    public func cancel(resetBudget: Bool = false) {
        pending?.cancel()
        pending = nil
        pendingDeadline = nil
        requestID = nil
        if resetBudget {
            nextAttempt = 0
            nextImmediateAttempt = 0
        }
    }

    public func request(preferImmediate: Bool = false, _ operation: @escaping @MainActor @Sendable () async -> Void) async {
        let now = ProcessInfo.processInfo.systemUptime
        let targetAttempt = preferImmediate ? nextImmediateAttempt : nextAttempt
        let delay = max(0, targetAttempt - now)
        if delay == 0 {
            pending?.cancel()
            pending = nil
            pendingDeadline = nil
            requestID = nil
            nextAttempt = now + minimumInterval
            nextImmediateAttempt = now + immediateMinimumInterval
            await operation()
            return
        }
        let deadline = now + delay
        if let existingDeadline = pendingDeadline, pending != nil, existingDeadline <= deadline {
            return
        }
        pending?.cancel()
        let id = UUID()
        requestID = id
        pendingDeadline = deadline
        pending = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: .seconds(delay)) }
            catch { return } // Task.sleep throws only when this request is cancelled.
            guard !Task.isCancelled, let self, self.requestID == id else { return }
            self.pending = nil
            self.pendingDeadline = nil
            self.requestID = nil
            let firedAt = ProcessInfo.processInfo.systemUptime
            self.nextAttempt = firedAt + self.minimumInterval
            self.nextImmediateAttempt = firedAt + self.immediateMinimumInterval
            await operation()
        }
    }
}
