import Foundation

public struct RemoteSummaryReceipt: Codable, Sendable, Equatable {
    public let id: String
    public let revision: String
    public let state: String
    public let text: String?
    public let error: String?
    public let retry_at: TimeInterval?

    public init(id: String, revision: String, text: String) {
        self.id = id
        self.revision = revision
        self.state = "done"
        self.text = text
        self.error = nil
        self.retry_at = nil
    }
}

public struct CompletedRecordingSummary: Decodable, Sendable {
    public let id: String
    public let text: String
}

extension AgentClient {
    /// Queue on the paired Mac. A repeated source revision returns the same durable job.
    public func summarizeRecording(libraryID: UUID, windowID: String, revision: String, text: String, userRequested: Bool = true) async throws -> RemoteSummaryReceipt {
        struct Input: Encodable { let library_id: String; let window_id: String; let revision: String; let text: String; let user_requested: Bool }
        let body = try JSONEncoder().encode(Input(library_id: libraryID.uuidString.lowercased(), window_id: windowID, revision: revision, text: text, user_requested: userRequested))
        return try JSONDecoder().decode(RemoteSummaryReceipt.self, from: await request(path: ["v1", "summaries"], method: "POST", body: body))
    }

    public func completedRecordingSummaries(libraryID: UUID, revisions: [String: String]) async throws -> [String: CompletedRecordingSummary] {
        struct Input: Encodable { let library_id: String; let revisions: [String: String] }
        let body = try JSONEncoder().encode(Input(library_id: libraryID.uuidString.lowercased(), revisions: revisions))
        let data = try await request(path: ["v1", "summaries", "lookup"], method: "POST", body: body, operationID: UUID(), timeout: 15)
        return try JSONDecoder().decode([String: CompletedRecordingSummary].self, from: data)
    }

    public func recordingSummary(id: String) async throws -> RemoteSummaryReceipt {
        try JSONDecoder().decode(RemoteSummaryReceipt.self, from: await request(path: ["v1", "summaries"], query: [.init(name: "id", value: id)]))
    }
}
