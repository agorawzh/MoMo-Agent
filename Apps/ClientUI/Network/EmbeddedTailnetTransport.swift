import Foundation
import MoMoAgentClient

enum TailnetLane: String, CaseIterable {
    case interactive, attachments, events, playback, stickers, bulk, context
    case desktopControl = "desktop-control"
    case desktopMedia = "desktop-media"

    init(request: URLRequest, url: URL) {
        let path = url.path
        if path.hasPrefix("/desktop/") {
            self = ["frame", "frames"].contains(url.lastPathComponent) ? .desktopMedia : .desktopControl
        } else if path == "/momo/v1/conversation/subscribe" || (path.hasPrefix("/v1/runs/") && path.hasSuffix("/events")) {
            self = .events
        } else if path == "/momo/v1/conversation/attachments"
                    || path.hasPrefix("/momo/v1/conversation/attachments/")
                    || (path == "/momo/v1/conversation/messages" && (request.httpBody?.count ?? 0) > 32 * 1024) {
            // Isolate large photo/file chat uploads and binary attachment downloads onto their own h2c lane
            // so they neither head-of-line block lightweight interactive RPCs/probes nor get killed when
            // `.interactive` probes reset or stall behind multi-MB `.bulk` audio chunk uploads over DERP.
            self = .attachments
        } else if path.hasPrefix("/context/v1/life-illustrations/")
                    || path.hasPrefix("/momo/v1/briefing/reading/image/")
                    || request.value(forHTTPHeaderField: "X-MoMo-Prefetch") == "1" {
            self = .stickers
        } else if path == "/context/v1/audio/clip" || path == "/context/v1/audio/stream"
                    || (path.hasPrefix("/context/v1/voiceprints/profiles/") && path.hasSuffix("/audio")) {
            self = .playback
        } else if path == "/context/v1/audio/chunks" || path.hasPrefix("/context/v1/audio/chunks/")
                    || path == "/context/v1/speech/dictate"
                    || (path.hasPrefix("/context/v1/voiceprints/profiles/") && path.contains("/samples"))
                    || (request.networkServiceType != .responsiveData && (request.httpBody?.count ?? 0) > 64 * 1024) {
            self = .bulk
        } else if path.hasPrefix("/context/v1/voiceprints/")
                    || path == "/context/v1/transcription/status"
                    || path == "/context/v1/transcription/retranscribe"
                    || path == "/context/v1/speech/settings" {
            // Isolate lightweight user-interactive speaker labeling and speech controls from
            // multi-MB background transcript/memory syncs on `.context`.
            self = .interactive
        } else if path.hasPrefix("/context/") {
            self = .context
        } else {
            self = .interactive
        }
    }
}

struct EmbeddedTailnetTransport: AgentTransport {
    let network: EmbeddedTailnet
    let endpoint: URL
    let requiresExclusiveRouting = true

    func open(_ request: URLRequest) async throws -> AgentByteStream? {
        guard TailnetEndpoint.isOrigin(endpoint), let url = request.url, TailnetEndpoint.accepts(url),
              url.host == endpoint.host, url.port == endpoint.port else { throw TailnetError.invalidEndpoint }
        let lane = TailnetLane(request: request, url: url)
        // Single-retry-owner principle (T3 Code): retry at most once locally ONLY for instant
        // 0-byte pre-connect loopback/ATS/cold-proxy faults; sustained recovery belongs to
        // PhoneMacConnectionManager so retries never multiply across layers.
        let retryBackoffs: [Duration] = [.milliseconds(200)]
        var attempt = 0
        while true {
            let attemptStarted = ContinuousClock.now
            do {
                return try await openOnce(request, url: url, lane: lane)
            } catch {
                let elapsed = attemptStarted.duration(to: .now)
                guard attempt < retryBackoffs.count,
                      Self.canRetryBeforeResponse(request, after: error, elapsed: elapsed) else {
                    throw Self.remapResidualPolicyBypass(error)
                }
                let delay = retryBackoffs[attempt]
                attempt += 1
                try await Task.sleep(for: delay)
            }
        }
    }

    private static func remapResidualPolicyBypass(_ error: Error) -> Error {
        // Endpoint has already passed TailnetEndpoint.accepts (http://100.64.0.0/10:8767).
        // Any residual -1022 means CFNetwork bypassed the local SOCKS5 proxy during a VPN/path
        // transition; surface a transient TailnetError so callers retry cleanly instead of
        // permanently disabling the connection or showing raw English ATS messages.
        let nsError = error as NSError
        if nsError.domain == NSURLErrorDomain,
           URLError.Code(rawValue: nsError.code) == .appTransportSecurityRequiresSecureConnection {
            return TailnetError.unavailable
        }
        return error
    }

    private func openOnce(_ request: URLRequest, url: URL, lane: TailnetLane) async throws -> AgentByteStream {
        let desktop = lane == .desktopControl || lane == .desktopMedia
        var tagged = request
        let diagnostics = network.diagnostics
        if !desktop, TailnetDiagnostics.category(url) != nil {
            tagged.setValue(UUID().uuidString, forHTTPHeaderField: TailnetDiagnostics.attemptHeader)
            diagnostics.recordAttempt(tagged, event: "start", lane: lane)
        }
        let request = tagged
        if await network.usesDirectInMemoryStream {
            return try await network.openDirectByteStream(request, lane: lane)
        }
        let session: URLSession
        do {
            session = try await network.connectedSession(peer: endpoint.host, lane: lane)
        } catch {
            diagnostics.recordFailure(error, request: request, stage: "session-setup")
            throw error
        }
        do {
            if url.path == "/desktop/v1/frames" {
                let bridged = try await network.bridgeRequest(for: request, using: session)
                return try await AgentHTTPStream.open(bridged, configuration: session.configuration) { metrics in
                    diagnostics.record(metrics, request: request)
                }
            }
            if desktop {
                let response = try await TailnetChunkStream.read(request, session: session, network: network, limit: 3 * 1024 * 1024)
                return AgentByteStream(status: response.status, contentType: response.contentType, retryAfter: response.retryAfter,
                                       chunks: AsyncThrowingStream { continuation in
                    continuation.yield(response.data); continuation.finish()
                })
            }
            return try await TailnetChunkStream.open(request, session: session, network: network)
        } catch {
            if !AgentTransportFailure.isCancelled(error), !(error is AgentClientError) {
                await network.failedRequest(error, session: session)
            }
            throw error
        }
    }

    private static func canRetryBeforeResponse(_ request: URLRequest, after error: Error, elapsed: Duration = .zero) -> Bool {
        guard !AgentTransportFailure.isCancelled(error), !(error is AgentClientError), request.httpBodyStream == nil else { return false }
        let nsError = error as NSError
        if nsError.domain == NSURLErrorDomain,
           URLError.Code(rawValue: nsError.code) == .appTransportSecurityRequiresSecureConnection {
            // Local CFNetwork pre-flight rejection before any socket connect; 0 bytes left the device.
            return true
        }
        let method = (request.httpMethod ?? "GET").uppercased()
        let idempotent = ["GET", "HEAD"].contains(method) || request.value(forHTTPHeaderField: "Idempotency-Key") != nil
        guard idempotent else { return false }
        if nsError.domain == NSURLErrorDomain {
            let code = URLError.Code(rawValue: nsError.code)
            if (code == .timedOut || code == .networkConnectionLost), (request.httpBody?.count ?? 0) > 32 * 1024 {
                // The peer may already have received the body. Let the upload queue own the next attempt.
                return false
            }
            if code == .timedOut, elapsed >= .seconds(2) {
                // Avoid doubling genuine multi-second timeouts locally; let PhoneMacConnectionManager own sustained retries.
                return false
            }
            return [.badURL, .timedOut, .cannotConnectToHost, .networkConnectionLost, .notConnectedToInternet].contains(code)
        }
        return AgentTransportFailure.isSocketOrLinkFailure(error)
    }
}

final class TailnetChunkStream: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    private static let maximumBufferedBytes = 56 * 1024 * 1024

    private let lock = NSLock()
    private let originalRequest: URLRequest
    private let diagnostics: TailnetDiagnostics
    private let onResponseHeaders: @Sendable () -> Void
    private let onTransportFailure: @Sendable (Error) -> Void
    private var head: CheckedContinuation<AgentByteStream, Error>?
    private var task: URLSessionDataTask?
    private var pendingChunks: [Data] = []
    private var headIndex = 0
    private var bufferedBytes = 0
    private var consumer: CheckedContinuation<Data?, Error>?
    private var completion: Result<Void, Error>?
    private var cancelled = false

    private init(
        originalRequest: URLRequest,
        diagnostics: TailnetDiagnostics,
        onResponseHeaders: @escaping @Sendable () -> Void,
        onTransportFailure: @escaping @Sendable (Error) -> Void
    ) {
        self.originalRequest = originalRequest
        self.diagnostics = diagnostics
        self.onResponseHeaders = onResponseHeaders
        self.onTransportFailure = onTransportFailure
    }

    static func read(
        _ request: URLRequest, session: URLSession, network: EmbeddedTailnet, limit: Int
    ) async throws -> (data: Data, status: Int, contentType: String?, retryAfter: String?) {
        let stream = try await open(request, session: session, network: network)
        defer { stream.cancel() }
        var data = Data()
        for try await chunk in stream.chunks {
            guard chunk.count <= limit - data.count else { throw AgentClientError.responseTooLarge }
            data.append(chunk)
        }
        return (data, stream.status, stream.contentType, stream.retryAfter)
    }

    @MainActor static func open(_ request: URLRequest, session: URLSession, network: EmbeddedTailnet) async throws -> AgentByteStream {
        let owner = TailnetChunkStream(
            originalRequest: request,
            diagnostics: network.diagnostics,
            onResponseHeaders: {
                Task { @MainActor in network.recordSessionSuccess(session) }
            },
            onTransportFailure: { error in
                guard !AgentTransportFailure.isCancelled(error), !(error is AgentClientError) else { return }
                Task { @MainActor in network.failedRequest(error, session: session) }
            }
        )
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                owner.lock.withLock {
                    if owner.cancelled {
                        continuation.resume(throwing: CancellationError())
                        return
                    }
                    let task: URLSessionDataTask
                    do { task = try network.dataTask(for: request, using: session) }
                    catch {
                        continuation.resume(throwing: error)
                        return
                    }
                    owner.head = continuation
                    task.delegate = owner
                    owner.task = task
                    task.resume()
                }
            }
        } onCancel: {
            owner.cancelConsumer()
        }
    }

    private func nextChunk() async throws -> Data? {
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                var immediate: Result<Data?, Error>?
                lock.withLock {
                    if cancelled {
                        immediate = .failure(CancellationError())
                    } else if headIndex < pendingChunks.count {
                        let chunk = pendingChunks[headIndex]
                        pendingChunks[headIndex] = Data()
                        headIndex += 1
                        bufferedBytes -= chunk.count
                        if headIndex == pendingChunks.count {
                            pendingChunks.removeAll(keepingCapacity: true)
                            headIndex = 0
                        }
                        immediate = .success(chunk)
                    } else if let completion {
                        switch completion {
                        case .success: immediate = .success(nil)
                        case .failure(let error): immediate = .failure(error)
                        }
                    } else {
                        consumer = continuation
                    }
                }
                if let immediate {
                    continuation.resume(with: immediate)
                }
            }
        } onCancel: {
            self.cancelConsumer()
        }
    }

    private func cancelConsumer() {
        let (head, consumer, task) = lock.withLock { () -> (CheckedContinuation<AgentByteStream, Error>?, CheckedContinuation<Data?, Error>?, URLSessionDataTask?) in
            cancelled = true
            if completion == nil { completion = .failure(CancellationError()) }
            pendingChunks.removeAll()
            headIndex = 0
            bufferedBytes = 0
            let current = (self.head, self.consumer, self.task)
            self.head = nil
            self.consumer = nil
            self.task = nil
            return current
        }
        task?.cancel()
        head?.resume(throwing: CancellationError())
        consumer?.resume(throwing: CancellationError())
    }

    private func failOverflow() {
        let (consumer, task) = lock.withLock { () -> (CheckedContinuation<Data?, Error>?, URLSessionDataTask?) in
            cancelled = true
            completion = .failure(AgentClientError.responseTooLarge)
            pendingChunks.removeAll()
            headIndex = 0
            bufferedBytes = 0
            let current = (self.consumer, self.task)
            self.consumer = nil
            self.task = nil
            return current
        }
        task?.cancel()
        consumer?.resume(throwing: AgentClientError.responseTooLarge)
    }

    func urlSession(
        _ session: URLSession,
        dataTask: URLSessionDataTask,
        didReceive response: URLResponse,
        completionHandler: @escaping @Sendable (URLSession.ResponseDisposition) -> Void
    ) {
        let head = lock.withLock { () -> CheckedContinuation<AgentByteStream, Error>? in
            let current = self.head
            self.head = nil
            return current
        }
        guard let response = response as? HTTPURLResponse else {
            lock.withLock { completion = .failure(AgentClientError.invalidResponse); task = nil }
            head?.resume(throwing: AgentClientError.invalidResponse)
            completionHandler(.cancel)
            return
        }
        let lifetime = TailnetStreamLifetime { self.cancelConsumer() }
        onResponseHeaders()
        diagnostics.recordAttempt(originalRequest, event: "response-headers", http: response.statusCode)
        let chunks = AsyncThrowingStream<Data, Error>(unfolding: {
            _ = lifetime
            return try await self.nextChunk()
        })
        head?.resume(returning: AgentByteStream(
            status: response.statusCode,
            contentType: response.mimeType,
            retryAfter: response.value(forHTTPHeaderField: "Retry-After"),
            chunks: chunks,
            cancel: { self.cancelConsumer() }
        ))
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard !data.isEmpty else { return }
        var waiter: CheckedContinuation<Data?, Error>?
        var overflowed = false
        lock.withLock {
            guard !cancelled, completion == nil else { return }
            if let current = consumer {
                consumer = nil
                waiter = current
            } else if bufferedBytes + data.count > Self.maximumBufferedBytes {
                overflowed = true
            } else {
                pendingChunks.append(data)
                bufferedBytes += data.count
            }
        }
        if let waiter {
            waiter.resume(returning: data)
        } else if overflowed {
            failOverflow()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        var headWaiter: CheckedContinuation<AgentByteStream, Error>?
        var chunkWaiter: CheckedContinuation<Data?, Error>?
        var reportTransportError: Error?
        lock.withLock {
            self.task = nil
            let wasCancelled = cancelled
            if let error {
                if !wasCancelled {
                    completion = .failure(error)
                    reportTransportError = error
                }
            } else if completion == nil {
                completion = .success(())
            }
            headWaiter = head
            head = nil
            if headIndex >= pendingChunks.count {
                chunkWaiter = consumer
                consumer = nil
            }
        }
        if let error = reportTransportError {
            diagnostics.recordFailure(error, request: originalRequest)
            // When `headWaiter != nil`, resuming it throws into `openOnce`'s `catch` block,
            // which already invokes `network.failedRequest(error, session: session)`. Only report
            // post-header stream failures here so a single pre-header timeout is never double-counted.
            if headWaiter == nil {
                onTransportFailure(error)
            }
        }
        if let headWaiter {
            headWaiter.resume(throwing: error ?? URLError(.networkConnectionLost))
        }
        if let chunkWaiter {
            if let error = reportTransportError {
                chunkWaiter.resume(throwing: error)
            } else {
                chunkWaiter.resume(returning: nil)
            }
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didFinishCollecting metrics: URLSessionTaskMetrics) {
        diagnostics.record(metrics, request: originalRequest)
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

private final class TailnetStreamLifetime: Sendable {
    private let onDeinit: @Sendable () -> Void
    init(_ onDeinit: @escaping @Sendable () -> Void) { self.onDeinit = onDeinit }
    deinit { onDeinit() }
}
