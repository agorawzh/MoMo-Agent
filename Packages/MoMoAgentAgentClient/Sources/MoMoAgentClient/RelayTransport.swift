import Foundation

/// Exclusive encrypted transport backed by a persistent multiplexed E2E WebSocket session.
/// A relay failure must never send credentials via plain HTTPS.
///
/// Upgraded from one-socket-per-request (3-4 RTT ECDH handshake on every call) to an Orca/T3-style
/// persistent multiplexed room with:
/// - Single P-256 ECDH + AES-256-GCM handshake shared across up to 24 concurrent requests/SSE streams
/// - Strict FIFO counter-serialized sealing so Swift actor reentrancy can never reorder AES-GCM nonces
/// - Per-stream `hcancel` without tearing down sibling streams
/// - Active WebSocket ping liveness & generation fencing (`active -> fenced -> closed`)
public struct RelayTransport: AgentTransport, Sendable {
    public static let maxRequestBodyBytes = 8 * 1024 * 1024
    public static let maxAttachmentRequestBodyBytes = 50 * 1024 * 1024
    static let singleFrameBodyLimit = 256 * 1024
    static let requestChunkSize = 48 * 1024

    static func maxRequestBodyBytes(for request: URLRequest) -> Int {
        let method = (request.httpMethod ?? "GET").uppercased()
        if method == "POST", request.url?.path == "/momo/v1/conversation/attachments" {
            return maxAttachmentRequestBodyBytes
        }
        return maxRequestBodyBytes
    }

    public var requiresExclusiveRouting: Bool { true }
    private let endpoint: URL
    private let code: String
    private let pool: RelaySessionPool

    public init(endpoint: URL, code: String) throws {
        try self.init(endpoint: endpoint, code: code, allowInsecureLoopback: false)
    }

    init(endpoint: URL, code: String, allowInsecureLoopback: Bool) throws {
        let loopback = allowInsecureLoopback && endpoint.scheme == "http" && endpoint.host == "127.0.0.1"
        guard endpoint.scheme == "https" || loopback, endpoint.host != nil,
              endpoint.user == nil, endpoint.password == nil, endpoint.query == nil, endpoint.fragment == nil,
              endpoint.path.isEmpty || endpoint.path == "/",
              code.range(of: "^[A-Za-z0-9_-]{43}$", options: .regularExpression) != nil,
              Data(relayBase64URL: code)?.count == 32 else { throw RelayError.invalidConfiguration }
        self.endpoint = endpoint
        self.code = code
        self.pool = RelaySessionPool(endpoint: endpoint, code: code)
    }

    public func open(_ request: URLRequest) async throws -> AgentByteStream? {
        try validateRequest(request)
        return try await pool.open(request)
    }

    /// Opens an isolated fresh E2E relay exchange with a bounded handshake/header timeout
    /// so `PhoneMacConnectionManager` can run dual-path silent-socket detection on Relay links too.
    public func probeFresh(_ request: URLRequest, timeoutSeconds: Double = 4) async throws -> AgentByteStream? {
        try validateRequest(request)
        return try await pool.probeFresh(request, timeoutSeconds: timeoutSeconds)
    }

    /// Explicitly suspends and closes the persistent relay socket (e.g., on app backgrounding or logout).
    public func suspend() async {
        await pool.suspend()
    }

    /// Proactively establishes the persistent E2E WebSocket session ahead of the first request
    /// (e.g., on launch, foreground return, or composer focus) so sending skips the 3-4 RTT ECDH handshake.
    public func prewarm() {
        Task { await pool.prewarm() }
    }

    var hasWarmSession: Bool {
        get async { await pool.hasWarmSession }
    }

    /// Probes the relay connection liveness or forces a fresh generation when a zombie socket is detected.
    public func resetConnection() async {
        await pool.suspend()
    }

    /// Immediately fences any active or connecting WebSocket when `NWPathMonitor` detects a
    /// primary interface switch (Wi-Fi <-> 5G) or VPN/TUN toggle so requests reconnect in <300ms
    /// instead of waiting 20-31s for two missed WebSocket pings.
    public func handleNetworkPathChange(shouldReset: Bool) async {
        guard shouldReset else { return }
        await pool.suspend()
    }

    private func validateRequest(_ request: URLRequest) throws {
        guard let url = request.url, url.scheme == endpoint.scheme, url.host == endpoint.host,
              url.port == endpoint.port, url.user == nil, url.password == nil, url.fragment == nil,
              request.httpBodyStream == nil else { throw RelayError.invalidConfiguration }
        guard (request.httpBody?.count ?? 0) <= Self.maxRequestBodyBytes(for: request) else {
            throw RelayError.requestTooLarge
        }
    }

    struct LazyRequestFrames: Sequence, IteratorProtocol, Sendable {
        private let id: String
        private let method: String
        private let path: String
        private let headers: [String: String]
        private let body: Data?
        private var stage: Int = 0
        private var offset: Data.Index

        init(request: URLRequest, id: String) {
            let url = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)!
            self.id = id
            self.method = request.httpMethod ?? "GET"
            self.path = url.percentEncodedPath + (url.percentEncodedQuery.map { "?" + $0 } ?? "")
            self.headers = request.allHTTPHeaderFields ?? [:]
            self.body = request.httpBody
            self.offset = request.httpBody?.startIndex ?? 0
        }

        mutating func next() -> RelayFrame? {
            if let body, body.count > RelayTransport.singleFrameBodyLimit {
                switch stage {
                case 0:
                    stage = 1
                    return RelayFrame(t: "hreq_start", id: id, method: method, path: path, headers: headers)
                case 1:
                    if offset < body.endIndex {
                        let end = body.index(offset, offsetBy: RelayTransport.requestChunkSize, limitedBy: body.endIndex) ?? body.endIndex
                        let encoded = body[offset..<end].base64EncodedString()
                        offset = end
                        return RelayFrame(t: "hreq_chunk", id: id, b: encoded)
                    }
                    stage = 2
                    return RelayFrame(t: "hreq_end", id: id)
                default:
                    return nil
                }
            }
            guard stage == 0 else { return nil }
            stage = 2
            return RelayFrame(
                t: "hreq",
                id: id,
                method: method,
                path: path,
                headers: headers,
                b: body?.base64EncodedString()
            )
        }
    }

    static func lazyRequestFrames(for request: URLRequest, id: String) -> LazyRequestFrames {
        LazyRequestFrames(request: request, id: id)
    }

    static func buildRequestFrames(for request: URLRequest, id: String) -> [RelayFrame] {
        let url = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)!
        let path = url.percentEncodedPath + (url.percentEncodedQuery.map { "?" + $0 } ?? "")
        let method = request.httpMethod ?? "GET"
        let headers = request.allHTTPHeaderFields ?? [:]
        guard let body = request.httpBody, body.count > singleFrameBodyLimit else {
            return [RelayFrame(
                t: "hreq",
                id: id,
                method: method,
                path: path,
                headers: headers,
                b: request.httpBody?.base64EncodedString()
            )]
        }
        var frames: [RelayFrame] = []
        frames.reserveCapacity(2 + (body.count + requestChunkSize - 1) / requestChunkSize)
        frames.append(RelayFrame(t: "hreq_start", id: id, method: method, path: path, headers: headers))
        var offset = body.startIndex
        while offset < body.endIndex {
            let end = body.index(offset, offsetBy: requestChunkSize, limitedBy: body.endIndex) ?? body.endIndex
            frames.append(RelayFrame(t: "hreq_chunk", id: id, b: body[offset..<end].base64EncodedString()))
            offset = end
        }
        frames.append(RelayFrame(t: "hreq_end", id: id))
        return frames
    }
}

/// Orca-style traffic-aware, 2-strike WebSocket liveness policy:
/// - Skips unnecessary control pings while inbound encrypted frames already prove the socket is alive.
/// - Requires two consecutive missed pings (with a quick 3s confirmation re-probe after miss #1)
///   so a single cellular jitter or Mac GC pause never reaps all multiplexed streams at once.
struct RelayPingPolicy: Sendable, Equatable {
    let intervalSeconds: Double
    let quickRetrySeconds: Double
    let pingTimeoutSeconds: Double
    let maxConsecutiveMisses: Int
    let trafficSuppressRatio: Double

    static let `default` = RelayPingPolicy(
        intervalSeconds: 20,
        quickRetrySeconds: 3,
        pingTimeoutSeconds: 8,
        maxConsecutiveMisses: 2,
        trafficSuppressRatio: 0.75
    )

    var trafficFreshWindow: Duration {
        .seconds(intervalSeconds * trafficSuppressRatio)
    }

    enum PingAction: Sendable, Equatable {
        case skipDueToRecentTraffic
        case sendPing
    }

    enum MissOutcome: Sendable, Equatable {
        case retryQuickly(after: Duration)
        case fenceSession
    }

    func action(lastInboundAt: ContinuousClock.Instant, now: ContinuousClock.Instant = .now) -> PingAction {
        if lastInboundAt.duration(to: now) < trafficFreshWindow {
            return .skipDueToRecentTraffic
        }
        return .sendPing
    }

    func evaluateMiss(
        consecutiveMisses: inout Int,
        lastInboundAt: ContinuousClock.Instant,
        pingStartedAt: ContinuousClock.Instant
    ) -> MissOutcome {
        if lastInboundAt > pingStartedAt {
            // Encrypted data arrived from Mac while the control ping was in flight.
            consecutiveMisses = 0
            return .retryQuickly(after: .seconds(intervalSeconds))
        }
        consecutiveMisses += 1
        if consecutiveMisses >= maxConsecutiveMisses {
            return .fenceSession
        }
        return .retryQuickly(after: .seconds(quickRetrySeconds))
    }
}

private actor RelaySessionPool {
    private static let maxConcurrentStreams = 24
    private static let handshakeTimeoutSeconds: Double = 15
    private static let idleCloseSeconds: Double = 90

    private final class PendingRequest {
        var header: CheckedContinuation<AgentByteStream, Error>?
        let stream: AsyncThrowingStream<Data, Error>
        let continuation: AsyncThrowingStream<Data, Error>.Continuation
        var receivedHead = false
        var sentAnyFrame = false
        var senderTask: Task<Void, Never>?
        var headerDeadline: Task<Void, Never>?
        var idleDeadline: Task<Void, Never>?

        init() {
            // 1792 * 32 KiB = 56 MiB covers 50 MiB raw attachment downloads with headroom above 8 MiB RPCs.
            (stream, continuation) = AsyncThrowingStream<Data, Error>.makeStream(bufferingPolicy: .bufferingOldest(1792))
        }
    }

    // Strictly isolated to `RelaySessionPool`'s actor executor; `@unchecked Sendable`
    // allows returning it from an actor-bound `connecting` Task.
    private final class ActiveSession: @unchecked Sendable {
        let generation = UUID()
        let session: URLSession
        let socket: URLSessionWebSocketTask
        var cipher: RelayCipher
        var pending: [String: PendingRequest] = [:]
        var readerTask: Task<Void, Never>?
        var pingTask: Task<Void, Never>?
        var idleTimer: Task<Void, Never>?
        var lastInboundAt: ContinuousClock.Instant = .now
        var consecutivePingMisses = 0
        var sending = false
        var sendWaiters: [CheckedContinuation<Void, Never>] = []
        var fenced = false

        init(session: URLSession, socket: URLSessionWebSocketTask, cipher: RelayCipher) {
            self.session = session
            self.socket = socket
            self.cipher = cipher
        }
    }

    private let endpoint: URL
    private let code: String
    private var active: ActiveSession?
    private var connecting: Task<Void, Never>?
    private var connectingID: UUID?
    private var connectWaiters: [UUID: CheckedContinuation<ActiveSession, Error>] = [:]
    /// Monotonic fence incremented on `suspend()` so an in-flight handshake can never install an orphaned socket.
    private var poolGeneration: UInt64 = 0

    init(endpoint: URL, code: String) {
        self.endpoint = endpoint
        self.code = code
    }

    func suspend() {
        poolGeneration &+= 1
        connecting?.cancel()
        connecting = nil
        connectingID = nil
        resumeAllConnectWaiters(with: .failure(CancellationError()))
        if let current = active {
            fence(current, error: CancellationError())
        }
    }

    var hasWarmSession: Bool {
        if let current = active, !current.fenced { return true }
        return false
    }

    func prewarm() async {
        if let current = active, !current.fenced { return }
        if connecting != nil { return }
        do {
            let conn = try await ensureSession()
            scheduleIdleCloseIfEmpty(conn)
        } catch {
            // Best-effort prewarm; real requests surface errors through normal recovery.
        }
    }

    private func resumeAllConnectWaiters(with result: Result<ActiveSession, Error>) {
        guard !connectWaiters.isEmpty else { return }
        let waiters = Array(connectWaiters.values)
        connectWaiters.removeAll()
        for waiter in waiters {
            waiter.resume(with: result)
        }
    }

    private func cancelConnectWaiter(_ id: UUID) {
        if let waiter = connectWaiters.removeValue(forKey: id) {
            waiter.resume(throwing: CancellationError())
        }
    }

    func probeFresh(_ request: URLRequest, timeoutSeconds: Double = 4) async throws -> AgentByteStream {
        try Task.checkCancellation()
        let bounded = max(1.0, min(timeoutSeconds, Self.handshakeTimeoutSeconds))
        let (session, socket) = makeWebSocket()
        let exchange = DedicatedRelayExchange(session: session, socket: socket, code: code)
        let deadline = Task {
            try await Task.sleep(for: .seconds(bounded))
            socket.cancel(with: .goingAway, reason: nil)
            session.invalidateAndCancel()
        }
        defer { deadline.cancel() }
        return try await withTaskCancellationHandler {
            try await exchange.open(request, handshakeTimeout: bounded, headerTimeout: bounded)
        } onCancel: {
            deadline.cancel()
            socket.cancel(with: .goingAway, reason: nil)
            session.invalidateAndCancel()
        }
    }

    func open(_ request: URLRequest) async throws -> AgentByteStream {
        try Task.checkCancellation()
        let method = (request.httpMethod ?? "GET").uppercased()
        let canRetryFreshSocket = ["GET", "HEAD"].contains(method)
            || request.value(forHTTPHeaderField: "Idempotency-Key") != nil

        var usedExisting = active != nil
        var attemptedSession: ActiveSession?
        do {
            let conn = try await ensureSession()
            attemptedSession = conn
            if conn.pending.count >= Self.maxConcurrentStreams {
                // Overflow into a dedicated isolated exchange so bursts never stall control traffic.
                return try await openDedicated(request)
            }
            return try await dispatch(request, on: conn)
        } catch {
            guard usedExisting, canRetryFreshSocket, !Task.isCancelled,
                  !(error is RelayError && (error as? RelayError) == .authentication),
                  !(error is RelayError && (error as? RelayError) == .invalidConfiguration) else {
                throw error
            }
            // Fence a timed-out or broken persistent socket BEFORE retrying so the retry
            // genuinely establishes a fresh WebSocket instead of re-entering the same zombie room.
            if let failed = attemptedSession, !failed.fenced {
                let isTimeout = (error as? URLError)?.code == .timedOut
                if isTimeout || AgentTransportFailure.isSocketOrLinkFailure(error) || (error as? RelayError) == .unavailable {
                    fence(failed, error: error)
                }
            }
            usedExisting = false
            let fresh = try await ensureSession()
            if fresh.pending.count >= Self.maxConcurrentStreams {
                return try await openDedicated(request)
            }
            return try await dispatch(request, on: fresh)
        }
    }

    private func ensureSession() async throws -> ActiveSession {
        try Task.checkCancellation()
        if let current = active, !current.fenced {
            current.idleTimer?.cancel()
            current.idleTimer = nil
            return current
        }
        let expectedGeneration = poolGeneration
        if connecting == nil {
            let connectID = UUID()
            connectingID = connectID
            let task = Task<Void, Never> {
                do {
                    let established = try await self.establishSession()
                    self.completeConnecting(expectedGeneration: expectedGeneration, connectID: connectID, result: .success(established))
                } catch {
                    self.completeConnecting(expectedGeneration: expectedGeneration, connectID: connectID, result: .failure(error))
                }
            }
            connecting = task
        }
        let waiterID = UUID()
        let established: ActiveSession = try await withTaskCancellationHandler {
            try await self.waitForConnect(waiterID: waiterID, expectedGeneration: expectedGeneration)
        } onCancel: {
            Task { await self.cancelConnectWaiter(waiterID) }
        }
        try Task.checkCancellation()
        guard self.poolGeneration == expectedGeneration, !established.fenced else {
            throw CancellationError()
        }
        return established
    }

    private func waitForConnect(waiterID: UUID, expectedGeneration: UInt64) async throws -> ActiveSession {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<ActiveSession, Error>) in
            if Task.isCancelled || self.poolGeneration != expectedGeneration {
                continuation.resume(throwing: CancellationError())
                return
            }
            if let current = self.active, !current.fenced {
                current.idleTimer?.cancel()
                current.idleTimer = nil
                continuation.resume(returning: current)
                return
            }
            if self.connecting == nil {
                continuation.resume(throwing: CancellationError())
                return
            }
            self.connectWaiters[waiterID] = continuation
        }
    }

    private func completeConnecting(expectedGeneration: UInt64, connectID: UUID, result: Result<ActiveSession, Error>) {
        // Guard BOTH poolGeneration and connectingID before mutating `connecting`, `active`, or
        // `connectWaiters` so a cancelled older handshake can never clobber a newer attempt.
        guard self.poolGeneration == expectedGeneration, self.connectingID == connectID else {
            if case .success(let established) = result {
                fence(established, error: CancellationError())
            }
            return
        }
        connecting = nil
        connectingID = nil
        switch result {
        case .success(let established):
            if let existing = active, existing !== established {
                fence(existing, error: CancellationError())
            }
            active = established
            startBackgroundLoops(for: established)
            resumeAllConnectWaiters(with: .success(established))
        case .failure(let error):
            resumeAllConnectWaiters(with: .failure(error))
        }
    }

    private func makeWebSocket() -> (URLSession, URLSessionWebSocketTask) {
        var components = URLComponents(url: endpoint, resolvingAgainstBaseURL: false)!
        components.scheme = endpoint.scheme == "https" ? "wss" : "ws"
        components.path = "/c/\(RelayCipher.routingToken(code: code))/__alma_e2e__"
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = Self.handshakeTimeoutSeconds
        configuration.httpCookieStorage = nil
        configuration.urlCache = nil
        let session = URLSession(configuration: configuration, delegate: NoRedirects.shared, delegateQueue: nil)
        let socket = session.webSocketTask(with: components.url!)
        socket.maximumMessageSize = 1024 * 1024
        return (session, socket)
    }

    private func establishSession() async throws -> ActiveSession {
        try Task.checkCancellation()
        let (session, socket) = makeWebSocket()
        var cipher = RelayCipher(code: code)
        let handshakeDeadline = Task {
            try await Task.sleep(for: .seconds(Self.handshakeTimeoutSeconds))
            socket.cancel(with: .goingAway, reason: nil)
            session.invalidateAndCancel()
        }
        defer { handshakeDeadline.cancel() }
        do {
            return try await withTaskCancellationHandler {
                socket.resume()
                try await socket.send(.string(String(decoding: JSONEncoder().encode(cipher.hello()), as: UTF8.self)))
                let replyMsg = try await socket.receive()
                guard case .string(let hello) = replyMsg, hello.utf8.count <= 2048 else {
                    throw RelayError.authentication
                }
                let confirmation = try cipher.accept(JSONDecoder().decode(RelayFrame.self, from: Data(hello.utf8)))
                try await socket.send(.string(String(decoding: JSONEncoder().encode(confirmation), as: UTF8.self)))
                return ActiveSession(session: session, socket: socket, cipher: cipher)
            } onCancel: {
                handshakeDeadline.cancel()
                socket.cancel(with: .goingAway, reason: nil)
                session.invalidateAndCancel()
            }
        } catch {
            socket.cancel(with: .goingAway, reason: nil)
            session.invalidateAndCancel()
            throw error
        }
    }

    private func startBackgroundLoops(for conn: ActiveSession) {
        let generation = conn.generation
        conn.readerTask = Task { [weak self] in
            await self?.readLoop(conn: conn, generation: generation)
        }
        conn.pingTask = Task { [weak self] in
            await self?.pingLoop(conn: conn, generation: generation)
        }
    }

    private func acquireSendLock(on conn: ActiveSession) async {
        while conn.sending {
            await withCheckedContinuation { continuation in
                conn.sendWaiters.append(continuation)
            }
        }
        conn.sending = true
    }

    private func releaseSendLock(on conn: ActiveSession) {
        conn.sending = false
        if !conn.sendWaiters.isEmpty {
            let next = conn.sendWaiters.removeFirst()
            next.resume()
        }
    }

    @discardableResult
    private func sendSealed(
        _ frame: RelayFrame,
        on conn: ActiveSession,
        requirePendingID: String? = nil
    ) async throws -> Bool {
        await acquireSendLock(on: conn)
        defer { releaseSendLock(on: conn) }
        guard !conn.fenced else { throw RelayError.unavailable }
        if let reqID = requirePendingID {
            // Checked atomically under sendLock so no hreq_start/hreq_chunk/hreq_end
            // can ever be sealed and transmitted after removeRequest queued hcancel.
            guard let item = conn.pending[reqID] else { return false }
            item.sentAnyFrame = true
        }
        let wire = try conn.cipher.seal(frame)
        try await conn.socket.send(.data(wire))
        return true
    }

    private func dispatch(_ request: URLRequest, on conn: ActiveSession) async throws -> AgentByteStream {
        try Task.checkCancellation()
        guard !conn.fenced else { throw RelayError.unavailable }
        conn.idleTimer?.cancel()
        conn.idleTimer = nil

        let id = UUID().uuidString
        let headerTimeout = min(max(request.timeoutInterval, 5), 300)
        let generation = conn.generation

        return try await withTaskCancellationHandler {
            try Task.checkCancellation()
            return try await withCheckedThrowingContinuation { continuation in
                let item = PendingRequest()
                item.header = continuation
                item.headerDeadline = Task { [weak self] in
                    do { try await Task.sleep(for: .seconds(headerTimeout)) } catch { return }
                    await self?.timeoutRequest(id: id, generation: generation)
                }
                conn.pending[id] = item
                item.senderTask = Task { [weak self] in
                    guard let self else { return }
                    do {
                        for frame in RelayTransport.lazyRequestFrames(for: request, id: id) {
                            if Task.isCancelled { return }
                            let sent = try await self.sendSealed(frame, on: conn, requirePendingID: id)
                            if !sent { return }
                        }
                    } catch {
                        if !Task.isCancelled {
                            await self.fenceIfCurrent(generation: generation, error: error)
                        }
                    }
                }
            }
        } onCancel: {
            Task { [weak self] in
                await self?.cancelRequest(id: id, generation: generation)
            }
        }
    }

    private func readLoop(conn: ActiveSession, generation: UUID) async {
        do {
            while !Task.isCancelled && !conn.fenced {
                let message = try await conn.socket.receive()
                guard !conn.fenced else { return }
                conn.lastInboundAt = .now
                conn.consecutivePingMisses = 0
                guard case .data(let data) = message else {
                    throw RelayError.protocolFailure
                }
                let frame = try conn.cipher.open(data)
                guard let id = frame.id else { throw RelayError.protocolFailure }
                guard let item = conn.pending[id] else {
                    // Late chunks for a cancelled request are expected and safely ignored.
                    continue
                }
                switch frame.t {
                case "hres":
                    guard !item.receivedHead, let status = frame.status, (100...599).contains(status) else {
                        throw RelayError.protocolFailure
                    }
                    item.receivedHead = true
                    item.headerDeadline?.cancel()
                    item.headerDeadline = nil
                    armBodyIdleTimeout(item: item, id: id, generation: generation)
                    let headers = (frame.headers ?? [:]).reduce(into: [String: String]()) {
                        $0[$1.key.lowercased()] = $1.value
                    }
                    let cancel: @Sendable () -> Void = { [weak self] in
                        Task { await self?.cancelRequest(id: id, generation: generation) }
                    }
                    item.continuation.onTermination = { _ in cancel() }
                    let byteStream = AgentByteStream(
                        status: status,
                        contentType: headers["content-type"]?.components(separatedBy: ";").first,
                        retryAfter: headers["retry-after"],
                        chunks: item.stream,
                        cancel: cancel
                    )
                    let waiter = item.header
                    item.header = nil
                    waiter?.resume(returning: byteStream)

                case "hchunk":
                    guard item.receivedHead, let encoded = frame.b,
                          let chunk = Data(base64Encoded: encoded), chunk.count <= 32768 else {
                        throw RelayError.protocolFailure
                    }
                    armBodyIdleTimeout(item: item, id: id, generation: generation)
                    if case .dropped = item.continuation.yield(chunk) {
                        removeRequest(id: id, on: conn, error: AgentClientError.responseTooLarge, sendCancel: true)
                    }

                case "hend":
                    guard item.receivedHead else { throw RelayError.protocolFailure }
                    conn.pending.removeValue(forKey: id)
                    item.headerDeadline?.cancel()
                    item.idleDeadline?.cancel()
                    item.continuation.finish()
                    scheduleIdleCloseIfEmpty(conn)

                case "herr":
                    removeRequest(id: id, on: conn, error: RelayError.unavailable, sendCancel: false)

                default:
                    throw RelayError.protocolFailure
                }
            }
        } catch {
            fenceIfCurrent(generation: generation, error: error)
        }
    }

    private func pingLoop(conn: ActiveSession, generation: UUID) async {
        let policy = RelayPingPolicy.default
        var nextWait: Duration = .seconds(policy.intervalSeconds)
        while !Task.isCancelled && !conn.fenced {
            do {
                try await Task.sleep(for: nextWait)
            } catch {
                return
            }
            guard !conn.fenced else { return }
            if policy.action(lastInboundAt: conn.lastInboundAt) == .skipDueToRecentTraffic {
                conn.consecutivePingMisses = 0
                nextWait = .seconds(policy.intervalSeconds)
                continue
            }
            let pingStartedAt = ContinuousClock.now
            let ok = await sendPingWithTimeout(socket: conn.socket, seconds: policy.pingTimeoutSeconds)
            guard !conn.fenced else { return }
            if ok {
                conn.consecutivePingMisses = 0
                conn.lastInboundAt = .now
                nextWait = .seconds(policy.intervalSeconds)
            } else {
                switch policy.evaluateMiss(
                    consecutiveMisses: &conn.consecutivePingMisses,
                    lastInboundAt: conn.lastInboundAt,
                    pingStartedAt: pingStartedAt
                ) {
                case .retryQuickly(let delay):
                    nextWait = delay
                case .fenceSession:
                    fenceIfCurrent(generation: generation, error: RelayError.unavailable)
                    return
                }
            }
        }
    }

    private func armBodyIdleTimeout(item: PendingRequest, id: String, generation: UUID) {
        item.idleDeadline?.cancel()
        item.idleDeadline = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(75)) } catch { return }
            await self?.timeoutRequest(id: id, generation: generation)
        }
    }

    private func timeoutRequest(id: String, generation: UUID) {
        guard let conn = active, conn.generation == generation else { return }
        removeRequest(id: id, on: conn, error: URLError(.timedOut), sendCancel: true)
    }

    private func cancelRequest(id: String, generation: UUID) {
        guard let conn = active, conn.generation == generation else { return }
        removeRequest(id: id, on: conn, error: CancellationError(), sendCancel: true)
    }

    private func removeRequest(id: String, on conn: ActiveSession, error: Error, sendCancel: Bool) {
        guard let item = conn.pending.removeValue(forKey: id) else { return }
        item.senderTask?.cancel()
        item.senderTask = nil
        item.headerDeadline?.cancel()
        item.idleDeadline?.cancel()
        if let header = item.header {
            item.header = nil
            header.resume(throwing: error)
        } else {
            item.continuation.finish(throwing: error)
        }
        if sendCancel && item.sentAnyFrame && !conn.fenced {
            let gen = conn.generation
            Task { [weak self] in
                guard let self else { return }
                do {
                    try await self.sendSealed(RelayFrame(t: "hcancel", id: id), on: conn)
                } catch {
                    await self.fenceIfCurrent(generation: gen, error: error)
                }
            }
        }
        scheduleIdleCloseIfEmpty(conn)
    }

    private func scheduleIdleCloseIfEmpty(_ conn: ActiveSession) {
        guard conn.pending.isEmpty, !conn.fenced else { return }
        conn.idleTimer?.cancel()
        let generation = conn.generation
        conn.idleTimer = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(Self.idleCloseSeconds)) } catch { return }
            await self?.closeIfStillIdle(generation: generation)
        }
    }

    private func closeIfStillIdle(generation: UUID) {
        guard let conn = active, conn.generation == generation, conn.pending.isEmpty else { return }
        fence(conn, error: CancellationError())
    }

    private func fenceIfCurrent(generation: UUID, error: Error) {
        guard let conn = active, conn.generation == generation else { return }
        fence(conn, error: error)
    }

    private func fence(_ conn: ActiveSession, error: Error) {
        guard !conn.fenced else { return }
        conn.fenced = true
        if active?.generation == conn.generation { active = nil }
        conn.readerTask?.cancel(); conn.readerTask = nil
        conn.pingTask?.cancel(); conn.pingTask = nil
        conn.idleTimer?.cancel(); conn.idleTimer = nil
        let waiters = conn.sendWaiters
        conn.sendWaiters.removeAll()
        for waiter in waiters { waiter.resume() }
        let items = conn.pending
        conn.pending.removeAll()
        for item in items.values {
            item.senderTask?.cancel()
            item.senderTask = nil
            item.headerDeadline?.cancel()
            item.idleDeadline?.cancel()
            if let header = item.header {
                item.header = nil
                header.resume(throwing: error)
            } else {
                item.continuation.finish(throwing: error)
            }
        }
        conn.socket.cancel(with: .goingAway, reason: nil)
        conn.session.invalidateAndCancel()
    }

    private func openDedicated(_ request: URLRequest) async throws -> AgentByteStream {
        let (session, socket) = makeWebSocket()
        let exchange = DedicatedRelayExchange(session: session, socket: socket, code: code)
        return try await withTaskCancellationHandler {
            try await exchange.open(request)
        } onCancel: {
            socket.cancel(with: .goingAway, reason: nil)
            session.invalidateAndCancel()
        }
    }

    private func receiveWithTimeout(
        socket: URLSessionWebSocketTask,
        seconds: Double
    ) async throws -> URLSessionWebSocketTask.Message {
        let deadline = Task {
            try await Task.sleep(for: .seconds(seconds))
            socket.cancel(with: .goingAway, reason: nil)
        }
        defer { deadline.cancel() }
        return try await socket.receive()
    }

    private func sendPingWithTimeout(socket: URLSessionWebSocketTask, seconds: Double) async -> Bool {
        // Use a one-shot lock-protected continuation instead of withTaskGroup so a blackholed
        // TCP socket (where sendPing never invokes its completion handler until OS TCP timeout)
        // returns `false` promptly after `seconds` instead of deadlocking pingLoop.
        final class PingRaceState: @unchecked Sendable {
            private let lock = NSLock()
            private var resumed = false
            private var resolvedValue = false
            private var continuation: CheckedContinuation<Bool, Never>?
            private var timeoutTask: Task<Void, Never>?

            /// Returns `true` if attached cleanly (caller should invoke `socket.sendPing`),
            /// or `false` if already finished/cancelled (resumes `continuation` immediately here).
            func attach(continuation: CheckedContinuation<Bool, Never>, timeoutTask: Task<Void, Never>) -> Bool {
                lock.lock()
                if resumed {
                    let value = resolvedValue
                    lock.unlock()
                    timeoutTask.cancel()
                    continuation.resume(returning: value)
                    return false
                }
                self.continuation = continuation
                self.timeoutTask = timeoutTask
                lock.unlock()
                return true
            }

            func finish(_ value: Bool) {
                lock.lock()
                guard !resumed else {
                    lock.unlock()
                    return
                }
                resumed = true
                resolvedValue = value
                let cont = continuation
                let timer = timeoutTask
                continuation = nil
                timeoutTask = nil
                lock.unlock()
                timer?.cancel()
                cont?.resume(returning: value)
            }
        }

        let state = PingRaceState()
        return await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                let timer = Task {
                    do { try await Task.sleep(for: .seconds(seconds)) } catch { return }
                    state.finish(false)
                }
                if state.attach(continuation: continuation, timeoutTask: timer) {
                    socket.sendPing { error in
                        state.finish(error == nil)
                    }
                }
            }
        } onCancel: {
            state.finish(false)
        }
    }
}

/// Overflow single-request exchange used only when the persistent room reaches 24 concurrent streams.
private actor DedicatedRelayExchange {
    let session: URLSession
    let socket: URLSessionWebSocketTask
    var cipher: RelayCipher
    let id = UUID().uuidString

    init(session: URLSession, socket: URLSessionWebSocketTask, code: String) {
        self.session = session; self.socket = socket; self.cipher = RelayCipher(code: code)
    }

    func receive(timeout: Double) async throws -> URLSessionWebSocketTask.Message {
        let socket = socket
        let deadline = Task {
            try await Task.sleep(for: .seconds(timeout))
            socket.cancel(with: .goingAway, reason: nil)
        }
        defer { deadline.cancel() }
        return try await socket.receive()
    }

    func open(
        _ request: URLRequest,
        handshakeTimeout: Double = 15,
        headerTimeout: Double? = nil
    ) async throws -> AgentByteStream {
        do {
            try Task.checkCancellation()
            socket.resume()
            try await socket.send(.string(String(decoding: JSONEncoder().encode(cipher.hello()), as: UTF8.self)))
            guard case .string(let hello) = try await receive(timeout: handshakeTimeout), hello.utf8.count <= 2048 else { throw RelayError.authentication }
            let confirmation = try cipher.accept(JSONDecoder().decode(RelayFrame.self, from: Data(hello.utf8)))
            try await socket.send(.string(String(decoding: JSONEncoder().encode(confirmation), as: UTF8.self)))
            for frame in RelayTransport.lazyRequestFrames(for: request, id: id) {
                try Task.checkCancellation()
                try await socket.send(.data(cipher.seal(frame)))
            }
            let resolvedHeaderTimeout = headerTimeout ?? min(max(request.timeoutInterval, 5), 300)
            guard case .data(let data) = try await receive(timeout: resolvedHeaderTimeout) else { throw RelayError.protocolFailure }
            let head = try cipher.open(data)
            if head.t == "herr" { throw RelayError.unavailable }
            guard head.t == "hres", head.id == id, let status = head.status, (100...599).contains(status) else { throw RelayError.protocolFailure }
            let (stream, continuation) = AsyncThrowingStream<Data, Error>.makeStream(bufferingPolicy: .bufferingOldest(1792))
            let worker = Task { await self.readBody(continuation) }
            let session = session, socket = socket
            let cancel: @Sendable () -> Void = {
                worker.cancel()
                socket.cancel(with: .goingAway, reason: nil)
                session.invalidateAndCancel()
            }
            continuation.onTermination = { _ in cancel() }
            let headers = (head.headers ?? [:]).reduce(into: [String: String]()) { $0[$1.key.lowercased()] = $1.value }
            return AgentByteStream(status: status, contentType: headers["content-type"]?.components(separatedBy: ";").first,
                                   retryAfter: headers["retry-after"], chunks: stream, cancel: cancel)
        } catch {
            close()
            throw error
        }
    }

    func readBody(_ continuation: AsyncThrowingStream<Data, Error>.Continuation) async {
        defer { close() }
        do {
            while true {
                try Task.checkCancellation()
                guard case .data(let data) = try await receive(timeout: 75) else { throw RelayError.protocolFailure }
                let frame = try cipher.open(data)
                guard frame.id == id else { throw RelayError.protocolFailure }
                switch frame.t {
                case "hchunk":
                    guard let encoded = frame.b, let chunk = Data(base64Encoded: encoded), chunk.count <= 32768 else { throw RelayError.protocolFailure }
                    if case .dropped = continuation.yield(chunk) { throw AgentClientError.responseTooLarge }
                case "hend": continuation.finish(); return
                case "herr": throw RelayError.unavailable
                default: throw RelayError.protocolFailure
                }
            }
        } catch { continuation.finish(throwing: error) }
    }

    func close() {
        socket.cancel(with: .goingAway, reason: nil)
        session.invalidateAndCancel()
    }
}
