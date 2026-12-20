import CoreGraphics
import Foundation

/// Check both the local receipt ticket and the model-supplied screenshot identifier.
@MainActor final class LiveSessionState {
    struct Ticket: Equatable, Sendable {
        fileprivate var revision = 0
        fileprivate var observation = 0
    }
    private(set) var ticket = Ticket()
    private(set) var needsObservation = false
    private(set) var verifying = false
    private var results: [String: String] = [:]
    private(set) var cancelled = Set<String>()
    var awaitingSpeech = false
    var activeCall: String?
    func cancel(_ ids: [String]) -> Bool {
        cancelled.formUnion(ids)
        return activeCall.map(ids.contains) ?? false
    }
    var batch: Task<BatchResult, Never>?
    private var preview: (target: CGDirectDisplayID, origin: CGDirectDisplayID)?

    private var pendingCorrection: Ticket?
    func sentCorrection() { pendingCorrection = ticket }
    func consumeCorrectionInterrupt() -> Bool {
        defer { pendingCorrection = nil }
        return pendingCorrection == ticket && batch == nil
    }
    func receivedReply() { pendingCorrection = nil }

    func interrupt() {
        pendingCorrection = nil
        ticket.revision += 1
        needsObservation = true
        verifying = false
        batch?.cancel()
    }

    func observed() {
        ticket.observation += 1
        needsObservation = false
    }

    func sameIntent(_ issued: Ticket) -> Bool { issued.revision == ticket.revision }
    func accepts(_ issued: Ticket) -> Bool { issued == ticket && !needsObservation }

    func accepts(_ issued: Ticket, observationID: String, frame: Frame) -> Bool {
        accepts(issued) && observationID == frame.observationID
    }

    static func keepsReviewOpen(_ transcript: String) -> Bool {
        let words = transcript.lowercased().trimmingCharacters(in: .whitespacesAndNewlines.union(.punctuationCharacters))
        return ["", "嗯", "好", "好的", "ok", "okay", "yes", "确认", "是的", "批准", "approve", "send it"].contains(words)
    }

    static func shouldPauseText(voice: Bool, hasCorrection: Bool) -> Bool {
        !voice && !hasCorrection
    }

    func preview(_ target: CGDirectDisplayID, pointer: CGDirectDisplayID) {
        preview = (target, pointer)
    }

    func display(pointer: CGDirectDisplayID) -> CGDirectDisplayID {
        if let preview, pointer == preview.origin { return preview.target }
        preview = nil
        return pointer
    }

    /// Only consecutive, successful done calls complete a task. Any intervening
    /// command, failed action or interruption requires another fresh check.
    func verified(done: Bool, acted: Bool = false) -> Bool {
        let complete = done && verifying && !acted
        verifying = done && !complete
        return complete
    }

    func previous(_ id: String) -> String? { results[id] }
    func remember(_ id: String, _ result: String) {
        // Retain IDs through voice task boundaries. Avoid retaining frames or long command text.
        results[id] = String(result.prefix(1024))
    }
    var full: Bool { results.count + cancelled.count >= 4096 }
}
