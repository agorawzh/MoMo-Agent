import Foundation

struct ConversationSnapshot: Decodable, Sendable {
    let conversationID: String
    let cursor: Int
    let messages: ConversationPage
    let runs: [AgentRun]
    let runsBefore: Int?
    let backgroundWork: [ConversationWork]
    let messageStates: [String: String]
    let providerNotice: ProviderServiceNotice?
    let messageFeedback: [String: String]?
    let choiceStates: [String: ChatChoiceState]?
    let feedbackServerTs: Double?
    enum CodingKeys: String, CodingKey {
        case cursor, messages, runs
        case runsBefore = "runs_before"
        case conversationID = "conversation_id", backgroundWork = "background_work", messageStates = "message_states"
        case providerNotice = "provider_notice"
        case messageFeedback = "message_feedback"
        case choiceStates = "choice_states"
        case feedbackServerTs = "feedback_server_ts"
    }
}

struct ConversationEvent: Decodable, Sendable {
    let conversationID: String
    let cursor: Int?
    let headCursor: Int?
    let kind: String
    let message: ConversationMessage?
    let run: AgentRun?
    let runEvent: AgentRunEvent?
    let backgroundWork: [ConversationWork]?
    let messageStates: [String: String]?
    let providerNotice: ProviderServiceNotice?
    let resource: String?
    enum CodingKeys: String, CodingKey {
        case headCursor = "head_cursor"
        case cursor, kind, message, run, resource
        case conversationID = "conversation_id", runEvent = "run_event"
        case backgroundWork = "background_work", messageStates = "message_states"
        case providerNotice = "provider_notice"
    }
}

extension AgentClient {
    func conversationSnapshot(runsBefore: Int? = nil, timeout: TimeInterval? = nil) async throws -> ConversationSnapshot {
        let query = runsBefore.map { [URLQueryItem(name: "runs_before", value: String($0))] } ?? []
        let page = try JSONDecoder().decode(ConversationSnapshot.self, from: await request(
            path: ["momo", "v1", "conversation", "snapshot"], query: query, timeout: timeout))
        if let next = page.runsBefore {
            guard next > 0, runsBefore.map({ next < $0 }) ?? true else { throw AgentClientError.invalidResponse }
        }
        return page
    }
}

/// One foreground subscription for the conversation, regardless of its number of runs.
@MainActor final class ConversationSubscription {
    private var worker: Task<Void, Never>?
    private var backoffSleep: Task<Void, Never>?
    private(set) var isRunning = true
    private(set) var isBackingOff = false
    private(set) var isConnected = false
    init(client: AgentClient, includeDomains: Bool = false, cursor: @escaping @MainActor () -> Int?,
         snapshot: @escaping @MainActor (ConversationSnapshot) throws -> Void,
         event: @escaping @MainActor (ConversationEvent) throws -> Void,
         failed: @escaping @MainActor (Error) -> Void) {
        worker = Task { [weak self] in
            defer {
                self?.isRunning = false
                self?.isBackingOff = false
                self?.isConnected = false
                self?.backoffSleep = nil
            }
            var backoff: TimeInterval = 0.25
            var needsSnapshot = cursor() == nil
            while !Task.isCancelled {
                self?.isBackingOff = false
                self?.isConnected = false
                var failure: Error?
                var attemptedStream = false
                do {
                    if needsSnapshot {
                        let before = cursor()
                        let value = try await client.conversationSnapshot()
                        try Task.checkCancellation()
                        // A notification read may have initialized the inbox while this request was in flight.
                        if cursor() == before { try snapshot(value) }
                        needsSnapshot = false
                    }
                    guard let after = cursor() else { throw RemoteTaskStore.StoreError.invalidResponse }
                    attemptedStream = true
                    for try await value in try client.conversationEvents(after: after, includeDomains: includeDomains) {
                        try Task.checkCancellation(); try event(value)
                        self?.isConnected = true
                        if value.kind != "ready" { backoff = 0.25 }
                    }
                    failure = URLError(.networkConnectionLost)
                } catch { failure = error }
                self?.isConnected = false
                guard !Task.isCancelled, var failure else { return }
                var snapshotRecovered = false
                if attemptedStream && Self.canUseSnapshot(after: failure) {
                    // Losing the stream alone does not establish whether the Mac is reachable.
                    do {
                        let before = cursor()
                        let value = try await client.conversationSnapshot()
                        try Task.checkCancellation()
                        if cursor() == before { try snapshot(value) }
                        snapshotRecovered = true
                    } catch {
                        guard !Task.isCancelled else { return }
                        failure = error
                    }
                }
                if !snapshotRecovered { failed(failure) }
                var delay = backoff * Double.random(in: 0.5...1)
                if case AgentClientError.http(let status, _, _, let retryAfter) = failure {
                    if status == 409 { needsSnapshot = true }
                    else if (400..<500).contains(status) && ![408, 429].contains(status) { return }
                    delay = max(delay, retryAfter ?? 0)
                } else if case AgentClientError.responseTooLarge = failure {
                    // A slow consumer resumes from its applied cursor after bounded overflow.
                } else if case AgentClientError.invalidResponse = failure {
                    // Transient proxy/tunnel HTML responses retry with backoff instead of locking out SSE.
                } else if !AgentTransportFailure.isTransient(failure) { return }
                self?.isBackingOff = true
                let sleepSeconds = delay
                let sleeper = Task<Void, Never> {
                    try? await Task.sleep(for: .seconds(sleepSeconds))
                }
                self?.backoffSleep = sleeper
                await sleeper.value
                self?.backoffSleep = nil
                guard !Task.isCancelled else { return }
                backoff = min(30, backoff * 2)
            }
        }
    }

    func wakeIfBackingOff() {
        guard isRunning, isBackingOff else { return }
        backoffSleep?.cancel()
        backoffSleep = nil
    }
    private static func canUseSnapshot(after error: Error) -> Bool {
        if case AgentClientError.http(let status, _, _, let retryAfter) = error {
            return retryAfter == nil && [408, 500, 502, 503, 504].contains(status)
        }
        if case AgentClientError.invalidResponse = error { return true }
        return AgentTransportFailure.isSocketOrLinkFailure(error)
    }

    func stop() {
        backoffSleep?.cancel(); backoffSleep = nil
        worker?.cancel(); worker = nil
        isRunning = false
    }
    deinit {
        backoffSleep?.cancel()
        worker?.cancel()
    }
}
