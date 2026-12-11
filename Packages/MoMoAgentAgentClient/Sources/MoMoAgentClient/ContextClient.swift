import Foundation
import CryptoKit

public struct SourceEnvelope: Codable, Sendable, Equatable {
    public struct PendingTranscriptionRange: Codable, Sendable, Equatable {
        public let start: Double
        public let end: Double
        public init(start: Double, end: Double) { self.start = start; self.end = end }
    }
    public struct Span: Codable, Sendable, Equatable {
        public let id: String
        public let text: String
        public let recordedAt: Double
        public let isOwner: Bool?
        public let timezoneOffset: Int?
        public let endAt: Double?
        public init(id: UUID, text: String, recordedAt: Date, isOwner: Bool? = nil, timezoneOffset: Int? = nil, endAt: Date? = nil) {
            self.id = id.uuidString.lowercased()
            self.text = text
            self.recordedAt = recordedAt.timeIntervalSince1970
            self.isOwner = isOwner
            self.timezoneOffset = timezoneOffset
            self.endAt = endAt?.timeIntervalSince1970
        }
    }
    public let libraryId: String
    public let sessionId: String
    public let deviceId: String
    public let generation: Int64
    public let version: Int64
    public let deleted: Bool
    public let recordedAt: Double
    public let spans: [Span]
    public let textSha256: String
    public var pendingTranscriptionRanges: [PendingTranscriptionRange]?
    public var sourceID: String { libraryId + "/" + sessionId }
    public init(library: UUID, session: UUID, device: UUID, generation: Int64, version: Int64,
                deleted: Bool = false, recordedAt: Date, spans: [Span], pendingTranscriptionRanges: [PendingTranscriptionRange]? = nil) {
        libraryId = library.uuidString.lowercased(); sessionId = session.uuidString.lowercased()
        deviceId = device.uuidString.lowercased(); self.generation = generation; self.version = version
        self.deleted = deleted; self.recordedAt = recordedAt.timeIntervalSince1970; self.spans = spans
        textSha256 = SHA256.hash(data: Data(spans.map(\.text).joined(separator: "\n").utf8)).map { String(format: "%02x", $0) }.joined()
        self.pendingTranscriptionRanges = pendingTranscriptionRanges
    }
    public func tombstone() -> SourceEnvelope {
        SourceEnvelope(library: UUID(uuidString: libraryId)!, session: UUID(uuidString: sessionId)!,
                       device: UUID(uuidString: deviceId)!, generation: generation + 1, version: 0, deleted: true,
                       recordedAt: Date(timeIntervalSince1970: recordedAt), spans: [], pendingTranscriptionRanges: [])
    }
}

public struct SourceReceipt: Codable, Sendable {
    public let sourceId: String
    public let sourceRevision: String
    public let revision: Int64
}
public struct SpeakerRelabelInstruction: Codable, Sendable, Identifiable, Equatable {
    public let id: String
    public let sourceId: String
    public let sessionId: String
    public let spanIds: [String]
    public let newSpeaker: String
    public let isOwner: Bool
    public let scope: String
    public let reason: String
}
public struct SpeakerExclusionInstruction: Codable, Sendable {
    public let id: String
    public let speaker: String
    public let sessionId: String?
    public let spanIds: [String]
    public let recordedFrom: Double?
}
public struct DreamTriggerReceipt: Codable, Sendable {
    public let jobId: String
    public let state: String
    public let enqueued: Bool
}
public struct ContextStatus: Codable, Sendable {
    public let workspaceId: UUID
    public let revision: Int64?
    public let memoriesWatermark: String?
    public let sourcesWatermark: String?
    public let sourceSync: Bool
    public let memoryWriter: String
    public let memoryPending: Int?
    public let memoryNeedsReview: Int?
    public let memoryReview: MemoryReviewStatus?
    public let speakerRelabels: [SpeakerRelabelInstruction]?
    public let speakerExclusions: [SpeakerExclusionInstruction]?
    public let retireUnknownSpeaker: Bool?
}
public struct MemoryReviewStatus: Codable, Sendable, Equatable {
    public struct Dream: Codable, Sendable, Equatable { public let at: Double }
    public let enabled: Bool
    public let running: Bool
    public var providerBlocked: Bool? = nil
    public let lastUpdated: Double?
    public let pending: Int
    public let needsReview: Int
    public let dream: Dream?
}
public struct ContextMemory: Codable, Sendable, Identifiable, Equatable {
    public struct Evidence: Codable, Sendable, Equatable {
        public let sourceId: String
        public let sourceRevision: String
        public let quote: String
        public let recordedAt: Double?
    }
    public let id: String
    public let text: String
    public let kind: String
    public let basis: String
    public let status: String
    public let revision: Int64
    public let evidence: [Evidence]
    public var path: String? = nil
}
public struct MemoryPage: Codable, Sendable {
    public let baseRevision: Int64?
    public let removedIds: [String]?
    public let workspaceId: UUID?
    public let revision: Int64
    public let items: [ContextMemory]
    public let nextCursor: String?
}
public struct ForgetMemory: Codable, Sendable {
    public let id: String
    public let operationId: UUID
    public let baseRevision: Int64
    public init(memory: ContextMemory) { id = memory.id; operationId = UUID(); baseRevision = memory.revision }
}

extension AgentClient {
    public func contextStatus() async throws -> ContextStatus {
        try decodeContext(await request(path: ["v1", "status"]))
    }
    public func syncSource(_ source: SourceEnvelope) async throws -> SourceReceipt {
        try decodeContext(await request(path: ["v1", "sources"], method: "POST", body: encodeContext(source)))
    }
    public func memories(after: String? = nil, revision: Int64? = nil, sinceRevision: Int64? = nil, limit: Int = 100) async throws -> MemoryPage {
        var query = [URLQueryItem(name: "limit", value: String(limit))]
        if let after { query.append(URLQueryItem(name: "after", value: after)) }
        if let revision { query.append(URLQueryItem(name: "revision", value: String(revision))) }
        if let sinceRevision { query.append(URLQueryItem(name: "since_revision", value: String(sinceRevision))) }
        return try decodeContext(await request(path: ["v1", "memories"], query: query))
    }
    /// A nil item list means the cached revision is still current. Older Macs return a full page.
    public func notebookChanges(workspace: UUID, cached: [ContextMemory], since revision: Int64?, pageSize: Int)
        async throws -> (items: [ContextMemory]?, revision: Int64) {
        var base = revision
        var verifiedLegacyIdentity = false
        for attempt in 0..<4 {
            var items: [ContextMemory] = []
            var removed = Set<String>()
            var cursor: String?
            var seen = Set<String>()
            var readingRevision: Int64?
            var isDelta = false
            do {
                repeat {
                    try Task.checkCancellation()
                    let page = try await memories(after: cursor, revision: readingRevision, sinceRevision: base, limit: pageSize)
                    if let id = page.workspaceId {
                        guard id == workspace else { throw AgentClientError.invalidResponse }
                    } else if !verifiedLegacyIdentity {
                        let status = try await contextStatus()
                        guard status.workspaceId == workspace, status.sourceSync, status.memoryWriter == "SuperAgent" else {
                            throw AgentClientError.invalidResponse
                        }
                        verifiedLegacyIdentity = true
                    }
                    if let readingRevision, readingRevision != page.revision { throw AgentClientError.invalidResponse }
                    if cursor != nil && isDelta != (page.baseRevision != nil) {
                        // The host evicted the base between pages. Restart with a full snapshot.
                        base = nil
                        throw AgentClientError.http(status: 409, code: "revision_conflict", message: nil)
                    }
                    guard page.baseRevision == nil || page.baseRevision == base else { throw AgentClientError.invalidResponse }
                    isDelta = page.baseRevision != nil
                    readingRevision = page.revision
                    items += page.items
                    removed.formUnion(page.removedIds ?? [])
                    cursor = page.nextCursor
                    if let cursor, !seen.insert(cursor).inserted { throw AgentClientError.invalidResponse }
                } while cursor != nil
                guard let current = readingRevision else { throw AgentClientError.invalidResponse }
                if isDelta {
                    if current == base && items.isEmpty && removed.isEmpty { return (nil, current) }
                    removed.formUnion(items.map(\.id))
                    items += cached.filter { !removed.contains($0.id) }
                    items.sort { $0.id < $1.id }
                }
                return (items, current)
            } catch AgentClientError.http(409, "revision_conflict", _, _) where attempt < 3 {
                try await Task.sleep(for: .milliseconds(150))
            }
        }
        throw AgentClientError.invalidResponse
    }

    public func forget(_ mutation: ForgetMemory) async throws {
        _ = try await request(path: ["v1", "memories", "forget"], method: "POST", body: encodeContext(mutation))
    }
    public func triggerDream() async throws -> DreamTriggerReceipt {
        struct Empty: Encodable {}
        return try decodeContext(await request(path: ["v1", "memories", "dream"], method: "POST", body: encodeContext(Empty())))
    }
    public func acknowledgeSpeakerRelabels(ids: [String]) async throws {
        struct Input: Encodable { let ids: [String] }
        _ = try await request(path: ["v1", "speakers", "ack"], method: "POST", body: encodeContext(Input(ids: ids)))
    }
    private func decodeContext<T: Decodable>(_ data: Data) throws -> T {
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(T.self, from: data)
    }
    private func encodeContext<T: Encodable>(_ value: T) throws -> Data {
        let encoder = JSONEncoder(); encoder.keyEncodingStrategy = .convertToSnakeCase; encoder.outputFormatting = .sortedKeys
        return try encoder.encode(value)
    }
}

public struct ContextSourceWindow: Decodable, Sendable, Identifiable, Equatable {
    public let id: String
    public let sourceId: String
    public let sourceRevision: String
    public let recordedAt: Double?
    public let endAt: Double?
    public let offset: Int
    public let end: Int
    public let totalCharacters: Int
    public let summary: String?
    public let preview: String?
    public let naturalDay: String?
    public let timezoneOffset: Int?
    public let dateEvidence: String?

    public init(
        id: String,
        sourceId: String,
        sourceRevision: String,
        recordedAt: Double?,
        endAt: Double?,
        offset: Int,
        end: Int,
        totalCharacters: Int,
        summary: String?,
        preview: String?,
        naturalDay: String? = nil, timezoneOffset: Int? = nil, dateEvidence: String? = nil
    ) {
        self.id = id
        self.sourceId = sourceId
        self.sourceRevision = sourceRevision
        self.recordedAt = recordedAt
        self.endAt = endAt
        self.offset = offset
        self.end = end
        self.totalCharacters = totalCharacters
        self.summary = summary
        self.preview = preview
        self.naturalDay = naturalDay
        self.timezoneOffset = timezoneOffset
        self.dateEvidence = dateEvidence
    }
}
public struct ContextSource: Decodable, Sendable, Identifiable, Equatable {
    public struct Organization: Decodable, Sendable, Equatable { public let state: String; public let error: String? }
    public let id: String
    public let revision: String
    public let recordedAt: Double?
    public let totalCharacters: Int
    public let summary: String?
    public let preview: String?
    public let organization: Organization?
    public let windows: [ContextSourceWindow]?
}
public struct SourcePage: Decodable, Sendable {
    public let items: [ContextSource]
    public let nextCursor: String?
}
public struct RecordingSearchMatch: Decodable, Identifiable, Sendable {
    public let sourceId: String
    public let sourceRevision: String
    public let spanId: String
    public let sourceOffset: Int
    public let sourceEnd: Int
    public let text: String
    public let recordedAt: Double?
    public let speaker: String?
    public var id: String { sourceId + "/" + spanId }

    public var citationURL: URL? {
        let ids = sourceId.split(separator: "/")
        let revision = sourceRevision.split(separator: ":")
        guard ids.count == 2, revision.count == 4, revision[3] == "0",
              let session = UUID(uuidString: String(ids[1])), let span = UUID(uuidString: spanId),
              let version = Int64(revision[1]), let generation = Int64(revision[0]) else { return nil }
        return URL(string: "momoagent://source/\(session)/\(span)?version=\(version)&generation=\(generation)")
    }
}

public struct SourceTextSpan: Codable, Sendable, Identifiable, Equatable {
    public let timezoneOffset: Int?
    public let endAt: Double?
    public let id: String
    public let recordedAt: Double?
    public let text: String?
    public let citationUrl: String?
    public let speaker: String?
    public let isOwner: Bool?
    public let clusterKey: String?
    public let voiceProfileId: String?
}
public struct SourceTextPage: Decodable, Sendable {
    public let sourceRevision: String
    public let text: String
    public let offset: Int
    public let end: Int
    public let totalCharacters: Int
    public let nextOffset: Int?
    public let spans: [SourceTextSpan]?
}
extension AgentClient {
    public func readSearchMatch(_ hit: RecordingSearchMatch) async throws -> String {
        let query = [URLQueryItem(name: "source_id", value: hit.sourceId),
                     URLQueryItem(name: "revision", value: hit.sourceRevision),
                     URLQueryItem(name: "offset", value: String(hit.sourceOffset)),
                     URLQueryItem(name: "limit", value: "1")]
        let page: SourceTextPage = try decodeContext(await request(path: ["v1", "source"], query: query))
        guard page.sourceRevision == hit.sourceRevision,
              let text = page.spans?.first(where: { $0.id == hit.spanId })?.text else { throw RecordingCitationError.changed }
        return text
    }

    public func searchRecordings(_ query: String) async throws -> [RecordingSearchMatch] {
        struct Results: Decodable { let matches: [RecordingSearchMatch] }
        let body = try JSONEncoder().encode(["query": query])
        let response: Results = try decodeContext(await request(path: ["v1", "recordings", "search"], method: "POST", body: body))
        return response.matches
    }

    public func sources(
        after: String? = nil,
        summarize: Bool = false,
        limit: Int? = nil,
        metadataOnly: Bool = false,
        order: String? = nil,
        timeout: TimeInterval? = nil
    ) async throws -> SourcePage {
        var query: [URLQueryItem] = []
        if let limit { query.append(URLQueryItem(name: "limit", value: String(limit))) }
        if let after { query.append(URLQueryItem(name: "after", value: after)) }
        if summarize { query.append(URLQueryItem(name: "summarize", value: "1")) }
        if metadataOnly { query.append(URLQueryItem(name: "metadata_only", value: "1")) }
        if let order, !order.isEmpty { query.append(URLQueryItem(name: "order", value: order)) }
        return try decodeContext(await request(path: ["v1", "sources"], query: query, timeout: timeout))
    }
    public func sourceText(
        _ source: ContextSource,
        offset: Int = 0,
        limit: Int? = nil,
        compact: Bool = false,
        timeout: TimeInterval? = nil
    ) async throws -> SourceTextPage {
        var query = [
            URLQueryItem(name: "source_id", value: source.id),
            URLQueryItem(name: "revision", value: source.revision),
            URLQueryItem(name: "offset", value: String(offset))
        ]
        if let limit { query.append(URLQueryItem(name: "limit", value: String(limit))) }
        if compact { query.append(URLQueryItem(name: "compact", value: "1")) }
        return try decodeContext(await request(path: ["v1", "source"], query: query, timeout: timeout))
    }
}
