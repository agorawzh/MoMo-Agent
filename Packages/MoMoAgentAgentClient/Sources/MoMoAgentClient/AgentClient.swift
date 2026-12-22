import Foundation

/// Hot-swappable Mac Backend route endpoint (LAN / Tailscale / E2EE Relay).
/// All feature stores share `AgentClient` instances backed by this single router so route
/// failover or promotion atomically updates `baseURL` + `transport` in-place with zero
/// store destruction or disk re-decode.
public final class RoutedBackendEndpoint: @unchecked Sendable {
    public struct Route: Sendable {
        public let baseURL: URL
        public let transport: (any AgentTransport)?

        public init(baseURL: URL, transport: (any AgentTransport)?) throws {
            try AgentClient.validateEndpoint(baseURL, transport: transport)
            self.baseURL = baseURL
            self.transport = transport
        }
    }

    private let lock = NSLock()
    private var current: Route

    public init(baseURL: URL, transport: (any AgentTransport)? = nil) throws {
        self.current = try Route(baseURL: baseURL, transport: transport)
    }

    public var route: Route {
        lock.withLock { current }
    }

    public var baseURL: URL { route.baseURL }
    public var transport: (any AgentTransport)? { route.transport }

    /// Atomically swaps `(baseURL, transport)` for every bound `AgentClient`.
    public func update(baseURL: URL, transport: (any AgentTransport)?) throws {
        let next = try Route(baseURL: baseURL, transport: transport)
        lock.withLock { current = next }
    }
}

/// Transport only. The caller persists operation/session IDs before submitting.
/// Cancelling a local Task detaches that request; stopping remote work is explicit.
public struct AgentClient: Sendable {
    private let endpoint: RoutedBackendEndpoint
    private let credential: String
    private let assistantID: UUID
    private let managedSession: ManagedURLSession
    private var session: URLSession { managedSession.session }

    /// True when the active transport supports multi-megabyte batch payloads (Tailscale / direct HTTPS),
    /// false when bounded by Relay's 512 KB per-frame cap.
    public var supportsLargePayloads: Bool {
        !(endpoint.transport is RelayTransport)
    }

    static func validateEndpoint(_ baseURL: URL, transport: (any AgentTransport)?) throws {
        let host = baseURL.host?.lowercased() ?? ""
        let loopback = ["localhost", "127.0.0.1", "[::1]", "::1"].contains(host)
        let privateRoute = transport?.requiresExclusiveRouting == true && TailnetEndpoint.accepts(baseURL)
        guard baseURL.scheme == "https" || (baseURL.scheme == "http" && loopback) || privateRoute,
              !host.isEmpty, baseURL.user == nil, baseURL.password == nil,
              baseURL.query == nil, baseURL.fragment == nil else {
            throw AgentClientError.invalidEndpoint
        }
    }

    public init(
        endpoint: RoutedBackendEndpoint,
        credential: String,
        assistantID: UUID,
        configuration: URLSessionConfiguration? = nil
    ) throws {
        guard !credential.isEmpty,
              !credential.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains) else {
            throw AgentClientError.invalidCredential
        }
        self.endpoint = endpoint
        self.credential = credential
        self.assistantID = assistantID
        self.managedSession = ManagedURLSession(configuration: configuration)
    }

    public init(
        baseURL: URL,
        credential: String,
        assistantID: UUID,
        configuration: URLSessionConfiguration? = nil,
        transport: (any AgentTransport)? = nil
    ) throws {
        let routed = try RoutedBackendEndpoint(baseURL: baseURL, transport: transport)
        try self.init(endpoint: routed, credential: credential, assistantID: assistantID, configuration: configuration)
    }

    public func capabilities() async throws -> AgentCapabilities {
        try JSONDecoder().decode(AgentCapabilities.self, from: await request(path: ["v1", "capabilities"]))
    }

    public func modelQuota(refresh: Bool = false) async throws -> ModelQuotaSnapshot {
        let query = refresh ? [URLQueryItem(name: "refresh", value: "1")] : []
        let data = try await request(
            path: ["momo", "v1", "model", "quota"],
            method: "GET",
            query: query,
            timeout: 15
        )
        return try JSONDecoder().decode(ModelQuotaSnapshot.self, from: data)
    }

    public func uploadDiagnostics(_ payload: DiagnosticsUploadPayload) async throws -> DiagnosticsUploadResult {
        let body = try JSONEncoder().encode(payload)
        let data = try await request(
            path: ["momo", "v1", "diagnostics", "upload"],
            method: "POST",
            body: body,
            timeout: 45
        )
        return try JSONDecoder().decode(DiagnosticsUploadResult.self, from: data)
    }

    public func exportDiagnostics(_ payload: DiagnosticsUploadPayload) async throws -> DiagnosticsExportResult {
        let body = try JSONEncoder().encode(payload)
        let data = try await request(
            path: ["momo", "v1", "diagnostics", "export"],
            method: "POST",
            body: body,
            timeout: 30
        )
        return try JSONDecoder().decode(DiagnosticsExportResult.self, from: data)
    }

    public func desktopFrames() -> AsyncThrowingStream<DesktopPicture, Error> {
        AsyncThrowingStream(bufferingPolicy: .bufferingNewest(1)) { continuation in
            let worker = Task {
                do {
                    let activeRoute = endpoint.route
                    var request = try makeRequest(baseURL: activeRoute.baseURL, path: ["desktop", "v1", "frames"])
                    request.setValue("multipart/x-mixed-replace", forHTTPHeaderField: "Accept")
                    let stream: AgentByteStream
                    if let routed = try await activeRoute.transport?.open(request) { stream = routed }
                    else {
                        guard activeRoute.transport?.requiresExclusiveRouting != true else { throw URLError(.notConnectedToInternet) }
                        stream = try await AgentHTTPStream.open(request, configuration: session.configuration)
                    }
                    defer { stream.cancel() }
                    guard stream.status == 200 else { throw AgentClientError.http(status: stream.status, code: nil, message: nil, retryAfter: nil) }
                    guard stream.contentType == "multipart/x-mixed-replace" else { throw AgentClientError.invalidResponse }
                    var parser = DesktopJPEGParser()
                    for try await chunk in stream.chunks {
                        try Task.checkCancellation()
                        for picture in try parser.append(chunk) { continuation.yield(picture) }
                    }
                    throw URLError(.networkConnectionLost)
                } catch { continuation.finish(throwing: error) }
            }
            continuation.onTermination = { _ in worker.cancel() }
        }
    }

    func warmSubmission() async throws {
        let activeRoute = endpoint.route
        var request = try makeRequest(baseURL: activeRoute.baseURL, path: ["v1", "capabilities"])
        request.networkServiceType = .responsiveData
        request.timeoutInterval = 5
        if let stream = try await activeRoute.transport?.open(request) {
            var size = 0
            for try await chunk in stream.chunks {
                try Task.checkCancellation(); size += chunk.count
                guard size <= 256 * 1024 else { throw AgentClientError.responseTooLarge }
            }
        } else {
            guard activeRoute.transport?.requiresExclusiveRouting != true else { throw URLError(.notConnectedToInternet) }
            _ = try await session.data(for: request, delegate: NoRedirects.shared)
        }
    }

    public func submit(input: String, sessionID: String, operationID: UUID) async throws -> AgentRun {
        guard !input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              !sessionID.isEmpty else { throw AgentClientError.invalidInput }
        let encoder = JSONEncoder(); encoder.outputFormatting = .sortedKeys
        let body = try encoder.encode(Submission(input: input, sessionID: sessionID))
        return try JSONDecoder().decode(AgentRun.self, from: await request(
            path: ["v1", "runs"], method: "POST", body: body, operationID: operationID
        ))
    }

    public func run(id: String) async throws -> AgentRun {
        try JSONDecoder().decode(AgentRun.self, from: await request(path: ["v1", "runs", id]))
    }

    /// Acknowledges the request only. Poll the run to confirm a terminal state.
    public func requestStop(runID: String) async throws {
        _ = try await request(path: ["v1", "runs", runID, "stop"], method: "POST", body: Data("{}".utf8))
    }

    public static let maxAttachmentDownloadBytes = 50 * 1024 * 1024
    public static let maxAttachmentUploadBytes = 50 * 1024 * 1024

    public struct UploadedAttachmentReceipt: Codable, Sendable, Equatable {
        public let assetSHA256: String
        public let byteCount: Int
        public let mediaType: String

        enum CodingKeys: String, CodingKey {
            case assetSHA256 = "asset_sha256"
            case byteCount = "byte_count"
            case mediaType = "media_type"
        }
    }

    public func uploadConversationAttachment(
        _ data: Data,
        mediaType: String,
        filename: String,
        operationID: UUID,
        timeout: TimeInterval? = nil
    ) async throws -> UploadedAttachmentReceipt {
        guard !data.isEmpty, data.count <= Self.maxAttachmentUploadBytes,
              !mediaType.isEmpty, !mediaType.unicodeScalars.contains(where: { $0.value < 32 }) else {
            throw AgentClientError.invalidInput
        }
        let resolvedTimeout = timeout ?? min(300, max(60, 30 + TimeInterval(data.count) / (64 * 1024)))
        let safeFilename = filename
            .replacingOccurrences(of: "\r", with: "")
            .replacingOccurrences(of: "\n", with: "")
            .addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? "attachment"
        let response = try await rawRequest(
            path: ["momo", "v1", "conversation", "attachments"],
            method: "POST",
            body: data,
            contentType: mediaType,
            extraHeaders: [
                "Idempotency-Key": operationID.uuidString.lowercased(),
                "X-MoMo-Filename": String(safeFilename.prefix(256)),
            ],
            timeout: resolvedTimeout,
            bypassDataChannel: true
        )
        let receipt = try JSONDecoder().decode(UploadedAttachmentReceipt.self, from: response)
        guard receipt.assetSHA256.range(of: "^[a-f0-9]{64}$", options: .regularExpression) != nil,
              receipt.byteCount == data.count else {
            throw AgentClientError.invalidResponse
        }
        return receipt
    }

    public func conversationAttachment(sha256: String, timeout: TimeInterval = 180) async throws -> Data {
        guard sha256.range(of: "^[a-f0-9]{64}$", options: .regularExpression) != nil else {
            throw AgentClientError.invalidInput
        }
        return try await request(
            path: ["momo", "v1", "conversation", "attachments", sha256],
            timeout: timeout,
            maxResponseBytes: Self.maxAttachmentDownloadBytes,
            bypassDataChannel: true
        )
    }

    func request(
        path: [String], method: String = "GET", body: Data? = nil, operationID: UUID? = nil,
        query: [URLQueryItem] = [], timeout: TimeInterval? = nil, extraHeaders: [String: String] = [:],
        maxResponseBytes: Int = 8 * 1024 * 1024,
        bypassDataChannel: Bool = false
    ) async throws -> Data {
        let activeRoute = endpoint.route
        var request = try makeRequest(baseURL: activeRoute.baseURL, path: path, method: method, body: body, operationID: operationID, query: query)
        for (key, value) in extraHeaders {
            request.setValue(value, forHTTPHeaderField: key)
        }
        if let timeout { request.timeoutInterval = timeout }
        let useTransport: Bool
        if let activeTransport = activeRoute.transport {
            useTransport = activeTransport.requiresExclusiveRouting || !bypassDataChannel
        } else {
            useTransport = false
        }
        let data: Data
        let status: Int
        let retryAfter: String?
        if useTransport, let stream = try await activeRoute.transport?.open(request) {
            var received = Data()
            for try await chunk in stream.chunks {
                try Task.checkCancellation()
                guard received.count + chunk.count <= maxResponseBytes else { throw AgentClientError.responseTooLarge }
                received.append(chunk)
            }
            data = received; status = stream.status; retryAfter = stream.retryAfter
        } else {
            guard activeRoute.transport?.requiresExclusiveRouting != true else { throw URLError(.notConnectedToInternet) }
            defer { _ = managedSession }
            let result = try await session.data(for: request, delegate: NoRedirects.shared)
            guard let response = result.1 as? HTTPURLResponse else { throw AgentClientError.invalidResponse }
            guard result.0.count <= maxResponseBytes else { throw AgentClientError.responseTooLarge }
            data = result.0; status = response.statusCode; retryAfter = response.value(forHTTPHeaderField: "Retry-After")
        }
        guard (200..<300).contains(status) else {
            let failure = try? JSONDecoder().decode(FailureEnvelope.self, from: data)
            throw AgentClientError.http(status: status, code: failure?.error.code,
                                        message: failure?.error.message, retryAfter: Self.retryDelay(retryAfter))
        }
        return data
    }

    /// Sends a request with custom Content-Type / extra headers. For binary payloads (>24 KB) or when
    /// `bypassDataChannel` is true, avoids the 32 KB WebRTC DataChannel limit by going directly over
    /// Tailscale/LAN/Relay HTTPS (still using `transport` if it provides exclusive Tailnet routing).
    func rawRequest(
        path: [String],
        method: String = "GET",
        body: Data? = nil,
        contentType: String = "application/json",
        extraHeaders: [String: String] = [:],
        query: [URLQueryItem] = [],
        timeout: TimeInterval = 90,
        bypassDataChannel: Bool = false
    ) async throws -> Data {
        let activeRoute = endpoint.route
        var req = try makeRequest(baseURL: activeRoute.baseURL, path: path, method: method, body: body, query: query)
        req.timeoutInterval = timeout
        req.setValue(contentType, forHTTPHeaderField: "Content-Type")
        for (k, v) in extraHeaders {
            req.setValue(v, forHTTPHeaderField: k)
        }
        let useTransport: Bool
        if let activeTransport = activeRoute.transport {
            if activeTransport.requiresExclusiveRouting {
                useTransport = true
            } else {
                useTransport = !bypassDataChannel && (body?.count ?? 0) <= 24 * 1024
            }
        } else {
            useTransport = false
        }
        let data: Data
        let status: Int
        let retryAfter: String?
        if useTransport, let stream = try await activeRoute.transport?.open(req) {
            var received = Data()
            for try await chunk in stream.chunks {
                try Task.checkCancellation()
                guard received.count + chunk.count <= 8 * 1024 * 1024 else { throw AgentClientError.responseTooLarge }
                received.append(chunk)
            }
            data = received; status = stream.status; retryAfter = stream.retryAfter
        } else {
            guard activeRoute.transport?.requiresExclusiveRouting != true else { throw URLError(.notConnectedToInternet) }
            defer { _ = managedSession }
            let result = try await session.data(for: req, delegate: NoRedirects.shared)
            guard let response = result.1 as? HTTPURLResponse else { throw AgentClientError.invalidResponse }
            data = result.0; status = response.statusCode; retryAfter = response.value(forHTTPHeaderField: "Retry-After")
        }
        guard (200..<300).contains(status) else {
            let failure = try? JSONDecoder().decode(FailureEnvelope.self, from: data)
            throw AgentClientError.http(status: status, code: failure?.error.code,
                                        message: failure?.error.message, retryAfter: Self.retryDelay(retryAfter))
        }
        return data
    }

    public func authorizedURLRequest(path: [String], query: [URLQueryItem] = []) throws -> URLRequest {
        try makeRequest(baseURL: endpoint.baseURL, path: path, method: "GET", query: query)
    }

    struct SubmissionFeed: Sendable {
        let receipt: AgentRun
        let events: AsyncThrowingStream<AgentRunEvent, Error>
    }

    func submitMessageFeed(input: String, operationID: UUID, targetRunID: String?, generation: Int?, workID: String?, attachments: [AgentAttachment]? = nil) async throws -> SubmissionFeed {
        let activeRoute = endpoint.route
        let body = try messageBody(input: input, operationID: operationID, targetRunID: targetRunID, generation: generation, workID: workID, attachments: attachments)
        let request = try makeRequest(baseURL: activeRoute.baseURL, path: ["momo", "v1", "conversation", "messages"], method: "POST", body: body)
        let feed = events(for: request, transport: activeRoute.transport)
        // Consume only the receipt. The same bounded feed retains subsequent frames,
        // including a reply coalesced with the receipt in one network read.
        for try await event in feed {
            guard event.event == "run.accepted", let receipt = event.receipt,
                  !receipt.runID.isEmpty, receipt.runID == event.runID else { throw AgentClientError.invalidResponse }
            return SubmissionFeed(receipt: receipt, events: feed)
        }
        throw AgentClientError.invalidResponse
    }

    public func observe(runID: String, after sequence: Int?, receive: @Sendable (AgentRunEvent) async throws -> Void) async throws {
        let activeRoute = endpoint.route
        var request = try makeRequest(baseURL: activeRoute.baseURL, path: ["v1", "runs", runID, "events"])
        if let sequence { request.setValue(String(sequence), forHTTPHeaderField: "Last-Event-ID") }
        for try await event in events(for: request, transport: activeRoute.transport) {
            guard event.runID == runID else { throw AgentClientError.invalidResponse }
            try await receive(event)
        }
    }

    func conversationEvents(after cursor: Int, includeDomains: Bool = false, idleTimeout: TimeInterval = 45) throws -> AsyncThrowingStream<ConversationEvent, Error> {
        let activeRoute = endpoint.route
        var query = [URLQueryItem(name: "after", value: String(cursor))]
        if includeDomains { query.append(.init(name: "domains", value: "1")) }
        var request = try makeRequest(baseURL: activeRoute.baseURL, path: ["momo", "v1", "conversation", "subscribe"], query: query)
        request.networkServiceType = .responsiveData
        request.timeoutInterval = idleTimeout
        return decodedEvents(for: request, transport: activeRoute.transport, idleTimeout: idleTimeout, frameLimit: 8 * 1024 * 1024)
    }

    private func events(for request: URLRequest, transport: (any AgentTransport)?) -> AsyncThrowingStream<AgentRunEvent, Error> {
        decodedEvents(for: request, transport: transport)
    }

    private func decodedEvents<Event: Decodable & Sendable>(for original: URLRequest, transport: (any AgentTransport)?, idleTimeout: TimeInterval = 45, frameLimit: Int = 512 * 1024) -> AsyncThrowingStream<Event, Error> {
        var request = original
        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
        let eventRequest = request
        return AsyncThrowingStream(bufferingPolicy: .bufferingOldest(128)) { continuation in
            let worker = Task {
                do {
                    let activity = StreamActivity()
                    try await withThrowingTaskGroup(of: Void.self) { group in
                        group.addTask {
                            var parser = SSEFrameParser(maximumBytes: frameLimit)
                            func consume(_ byte: UInt8) throws {
                                try Task.checkCancellation()
                                if let data = try parser.append(byte) {
                                    let event = try JSONDecoder().decode(Event.self, from: data)
                                    if case .dropped = continuation.yield(event) { throw AgentClientError.responseTooLarge }
                                }
                            }
                            if let stream = try await transport?.open(eventRequest) {
                                guard stream.status == 200 else { throw AgentClientError.http(status: stream.status, code: nil, message: nil, retryAfter: Self.retryDelay(stream.retryAfter)) }
                                guard stream.contentType == "text/event-stream" else { throw AgentClientError.invalidResponse }
                                for try await chunk in stream.chunks {
                                    activity.touch()
                                    for byte in chunk { try consume(byte) }
                                }
                            } else {
                                guard transport?.requiresExclusiveRouting != true else { throw URLError(.notConnectedToInternet) }
                                defer { _ = managedSession }
                                let (bytes, response) = try await session.bytes(for: eventRequest, delegate: NoRedirects.shared)
                                guard let response = response as? HTTPURLResponse else { throw AgentClientError.invalidResponse }
                                guard response.statusCode == 200 else {
                                    throw AgentClientError.http(status: response.statusCode, code: nil, message: nil, retryAfter: Self.retryDelay(response.value(forHTTPHeaderField: "Retry-After")))
                                }
                                guard response.mimeType == "text/event-stream" else { throw AgentClientError.invalidResponse }
                                for try await byte in bytes {
                                    if byte == 10 { activity.touch() }
                                    try consume(byte)
                                }
                            }
                        }
                    group.addTask {
                        while !Task.isCancelled {
                            let remaining = idleTimeout - activity.idle
                            if remaining <= 0 { throw URLError(.timedOut) }
                            try await Task.sleep(for: .seconds(max(1.0, remaining)))
                            if activity.idle >= idleTimeout { throw URLError(.timedOut) }
                        }
                    }
                    defer { group.cancelAll() }
                    try await group.next()
                    }
                    continuation.finish()
                } catch { continuation.finish(throwing: error) }
            }
            continuation.onTermination = { _ in worker.cancel() }
        }
    }

    public static func retryDelay(_ value: String?, now: Date = Date()) -> TimeInterval? {
        guard let value else { return nil }
        if let seconds = Double(value), seconds.isFinite { return min(3600, max(0, seconds)) }
        let format = DateFormatter(); format.locale = Locale(identifier: "en_US_POSIX")
        format.timeZone = TimeZone(secondsFromGMT: 0); format.dateFormat = "EEE, dd MMM yyyy HH:mm:ss z"
        return format.date(from: value).map { min(3600, max(0, $0.timeIntervalSince(now))) }
    }

    private func makeRequest(baseURL: URL, path: [String], method: String = "GET", body: Data? = nil,
                             operationID: UUID? = nil, query: [URLQueryItem] = []) throws -> URLRequest {
        let safe = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_"))
        guard path.allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." }) else {
            throw AgentClientError.invalidInput
        }
        let suffix = path.map { $0.addingPercentEncoding(withAllowedCharacters: safe)! }.joined(separator: "/")
        let prefix = baseURL.absoluteString.hasSuffix("/") ? baseURL.absoluteString : baseURL.absoluteString + "/"
        guard let url = URL(string: prefix + suffix) else { throw AgentClientError.invalidEndpoint }
        var components = URLComponents(url: url, resolvingAgainstBaseURL: false)!
        if !query.isEmpty { components.queryItems = query }
        guard let endpoint = components.url else { throw AgentClientError.invalidEndpoint }
        var request = URLRequest(url: endpoint)
        request.httpMethod = method
        request.httpBody = body
        if method == "POST" && (path == ["momo", "v1", "conversation", "messages"] || path == ["v1", "runs"]) || path.last == "events" {
            request.networkServiceType = .responsiveData
        }
        request.timeoutInterval = 30
        if path.first == "desktop" {
            request.timeoutInterval = path.starts(with: ["desktop", "v2"]) ? 12 : 8
            request.networkServiceType = path.last == "frames" || path.last == "frame" ? .responsiveAV : .responsiveData
        }
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.setValue("Bearer \(credential)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("momo:\(assistantID.uuidString.lowercased())", forHTTPHeaderField: "X-MoMo-Session-Key")
        if let operationID {
            request.setValue(operationID.uuidString.lowercased(), forHTTPHeaderField: "Idempotency-Key")
        }
        return request
    }
}

private struct Submission: Encodable {
    let input: String
    let sessionID: String
    enum CodingKeys: String, CodingKey { case input; case sessionID = "session_id" }
}

private struct FailureEnvelope: Decodable {
    struct Failure: Decodable { let code: String?; let message: String? }
    let error: Failure
}

final class ManagedURLSession: Sendable {
    static let sharedEphemeral = URLSession(configuration: .ephemeral)
    let session: URLSession
    private let ownsSession: Bool

    init(configuration: URLSessionConfiguration?) {
        if let configuration {
            self.session = URLSession(configuration: configuration)
            self.ownsSession = true
        } else {
            self.session = Self.sharedEphemeral
            self.ownsSession = false
        }
    }

    deinit {
        if ownsSession {
            session.finishTasksAndInvalidate()
        }
    }
}

final class NoRedirects: NSObject, URLSessionTaskDelegate, Sendable {
    static let shared = NoRedirects()
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

private final class StreamActivity: @unchecked Sendable {
    private let lock = NSLock()
    private var last = ContinuousClock.now
    func touch() { lock.withLock { last = ContinuousClock.now } }
    var idle: TimeInterval {
        let elapsed = lock.withLock { last.duration(to: ContinuousClock.now) }
        return Double(elapsed.components.seconds) + Double(elapsed.components.attoseconds) / 1e18
    }
}
