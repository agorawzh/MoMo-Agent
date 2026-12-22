import CryptoKit
import Foundation
import Network

/// Native Apple `URLSessionWebSocketTask` outbound E2EE relay host for macOS.
///
/// Replaces Python `aiohttp` (`trust_env=False`) on macOS so Mac-side relay tunnels
/// automatically obey macOS System Proxies (HTTP/HTTPS/SOCKS5/PAC), Clash/Surge TUN + Fake-IP,
/// system TLS roots, and instant `NWPathMonitor` / wake recovery — while staying 100%
/// wire-compatible with `Deploy/relay/server.go`, `Deploy/relay/cloudflare/worker.js`,
/// `alma-relay`, `relay-kit`, and `RelayTransport.swift`.
public actor NativeRelayHost {
    public struct Configuration: Sendable, Equatable {
        public let endpoint: URL
        public let code: String
        public let registrationKey: String
        public let localPort: Int
        public let allowInsecureLoopback: Bool

        public init(
            endpoint: URL,
            code: String,
            registrationKey: String = "",
            localPort: Int,
            allowInsecureLoopback: Bool = false
        ) throws {
            let isLoopback = allowInsecureLoopback && endpoint.scheme == "http" && endpoint.host == "127.0.0.1"
            guard endpoint.scheme == "https" || isLoopback,
                  endpoint.host != nil,
                  endpoint.user == nil, endpoint.password == nil,
                  endpoint.query == nil, endpoint.fragment == nil,
                  endpoint.path.isEmpty || endpoint.path == "/",
                  code.range(of: "^[A-Za-z0-9_-]{43}$", options: .regularExpression) != nil,
                  Data(relayBase64URL: code)?.count == 32,
                  registrationKey.count <= 4096,
                  !registrationKey.unicodeScalars.contains(where: { $0.value < 32 }),
                  (1...65535).contains(localPort) else {
                throw RelayError.invalidConfiguration
            }
            self.endpoint = endpoint
            self.code = code
            self.registrationKey = registrationKey
            self.localPort = localPort
            self.allowInsecureLoopback = allowInsecureLoopback
        }
    }

    public struct Snapshot: Sendable, Equatable {
        public let state: String // "stopped", "starting", "connected", "reconnecting", "needs_setup"
        public let endpoint: String?
        public let configuredEndpoint: String
        public let error: String?
        public let reconnectCount: Int
        public let connectedSince: Double?
        public let activeRooms: Int

        public init(
            state: String,
            endpoint: String?,
            configuredEndpoint: String,
            error: String?,
            reconnectCount: Int,
            connectedSince: Double?,
            activeRooms: Int
        ) {
            self.state = state
            self.endpoint = endpoint
            self.configuredEndpoint = configuredEndpoint
            self.error = error
            self.reconnectCount = reconnectCount
            self.connectedSince = connectedSince
            self.activeRooms = activeRooms
        }
    }

    static let stabilityResetSeconds: Double = 30.0
    static let initialRetryDelay: Double = 1.0
    static let maxRetryDelay: Double = 60.0
    static let idleRoomSeconds: Double = 180.0
    static let handshakeTimeoutSeconds: Double = 15.0
    static let controlSendTimeoutSeconds: Double = 10.0
    static let pruneIntervalSeconds: Double = 5.0
    static let pingIntervalSeconds: Double = 15.0
    static let pingTimeoutSeconds: Double = 8.0
    static let maxRooms = 64
    static let maxTasksPerRoom = 32
    static let maxPendingUploadsPerRoom = 8
    static let maxSingleFrameBodyBytes = 512 * 1024
    static let maxRequestBodyBytes = 8 * 1024 * 1024
    static let maxAttachmentRequestBodyBytes = 50 * 1024 * 1024
    static let maxRequestChunkBytes = 64 * 1024
    static let responseChunkSize = 32_768
    static let maxMessageBytes = 1024 * 1024
    static let permanentCloseCodes: Set<Int> = [4000, 4002, 4003, 4401]
    static let allowedMethods: Set<String> = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]

    static func maxRequestBodyBytes(method: String, path: String) -> Int {
        if method.uppercased() == "POST" && path == "/momo/v1/conversation/attachments" {
            return maxAttachmentRequestBodyBytes
        }
        return maxRequestBodyBytes
    }

    static let allowedRequestHeaders: Set<String> = [
        "authorization", "content-type", "accept", "last-event-id", "idempotency-key",
        "range", "x-momo-chunk-meta", "x-momo-filename", "x-momo-device-kind",
    ]
    static let allowedResponseHeaders: Set<String> = [
        "content-type", "retry-after", "cache-control",
        "accept-ranges", "content-range", "x-momo-chunk-recorded-at",
    ]

    private struct OuterFrame: Codable, Sendable {
        var t: String
        var id: String? = nil
        var path: String? = nil
        var tokenHash: String? = nil
        var name: String? = nil
        var key: String? = nil
        var s: String? = nil
        var b: String? = nil
        var status: Int? = nil
        var headers: [String: String]? = nil
        var code: Int? = nil
        var message: String? = nil
    }

    private struct PendingUpload {
        let id: String
        let method: String
        let path: String
        let headers: [String: String]
        let limit: Int
        var byteCount: Int = 0
        var body = Data()
        var fileURL: URL? = nil
        var fileHandle: FileHandle? = nil

        mutating func cleanup() {
            try? fileHandle?.close()
            fileHandle = nil
            if let url = fileURL {
                fileURL = nil
                try? FileManager.default.removeItem(at: url)
            }
        }
    }

    private struct TrackedTask {
        let token: UUID
        let task: Task<Void, Never>
    }

    private final class RoomState: @unchecked Sendable {
        var cipher: RelayResponderCipher
        var tasks: [String: TrackedTask] = [:]
        var uploads: [String: PendingUpload] = [:]
        let createdAt: ContinuousClock.Instant
        var lastActiveAt: ContinuousClock.Instant
        var sending = false
        var sendWaiters: [CheckedContinuation<Void, Never>] = []
        var closed = false

        init(code: String, now: ContinuousClock.Instant = .now) {
            self.cipher = RelayResponderCipher(code: code)
            self.createdAt = now
            self.lastActiveAt = now
        }
    }

    private final class ActiveConnection: @unchecked Sendable {
        let generation = UUID()
        let session: URLSession
        let socket: URLSessionWebSocketTask
        let delegate: RelayWebSocketDelegate
        var rooms: [String: RoomState] = [:]
        var socketSending = false
        var socketSendWaiters: [CheckedContinuation<Void, Never>] = []
        var closed = false

        init(session: URLSession, socket: URLSessionWebSocketTask, delegate: RelayWebSocketDelegate) {
            self.session = session
            self.socket = socket
            self.delegate = delegate
        }
    }

    public let configuration: Configuration
    private let onStateChange: (@Sendable (Snapshot) -> Void)?
    private var loopbackBridge: LoopbackHTTPBridge?

    private var snapshot: Snapshot
    private var runTask: Task<Void, Never>?
    private var activeConnection: ActiveConnection?
    private var wakePending = false
    private var sleepWaiter: CheckedContinuation<Void, Never>?
    private var stopped = true

    public init(
        configuration: Configuration,
        onStateChange: (@Sendable (Snapshot) -> Void)? = nil
    ) {
        self.configuration = configuration
        self.onStateChange = onStateChange
        self.snapshot = Snapshot(
            state: "stopped",
            endpoint: nil,
            configuredEndpoint: configuration.endpoint.absoluteString,
            error: nil,
            reconnectCount: 0,
            connectedSince: nil,
            activeRooms: 0
        )
    }

    public func currentSnapshot() -> Snapshot {
        snapshot
    }

    public func start() {
        guard runTask == nil else { return }
        stopped = false
        wakePending = false
        if loopbackBridge == nil {
            loopbackBridge = LoopbackHTTPBridge(localPort: configuration.localPort)
        }
        updateSnapshot(
            state: "starting",
            endpoint: nil,
            error: nil,
            reconnectCount: 0,
            connectedSince: nil,
            activeRooms: 0
        )
        runTask = Task { [weak self] in
            await self?.runLoop()
        }
    }

    public func stop() async {
        stopped = true
        wakePending = false
        if let waiter = sleepWaiter {
            sleepWaiter = nil
            waiter.resume()
        }
        if let conn = activeConnection {
            abortConnection(conn)
        }
        let task = runTask
        runTask = nil
        task?.cancel()
        await task?.value
        loopbackBridge?.invalidateAndCancel()
        loopbackBridge = nil
        updateSnapshot(
            state: "stopped",
            endpoint: nil,
            error: nil,
            reconnectCount: snapshot.reconnectCount,
            connectedSince: nil,
            activeRooms: 0
        )
    }

    /// Forces immediate reconnect after host sleep/wake or `NWPathMonitor` route/VPN change.
    public func wake() {
        guard !stopped else { return }
        wakePending = true
        if let waiter = sleepWaiter {
            sleepWaiter = nil
            waiter.resume()
        }
        if let conn = activeConnection {
            abortConnection(conn)
        }
    }

    private func updateSnapshot(
        state: String,
        endpoint: String?,
        error: String?,
        reconnectCount: Int,
        connectedSince: Double?,
        activeRooms: Int
    ) {
        let next = Snapshot(
            state: state,
            endpoint: endpoint,
            configuredEndpoint: configuration.endpoint.absoluteString,
            error: error,
            reconnectCount: reconnectCount,
            connectedSince: connectedSince,
            activeRooms: activeRooms
        )
        guard next != snapshot else { return }
        snapshot = next
        onStateChange?(next)
    }

    private func updateActiveRooms(_ count: Int) {
        guard snapshot.activeRooms != count else { return }
        updateSnapshot(
            state: snapshot.state,
            endpoint: snapshot.endpoint,
            error: snapshot.error,
            reconnectCount: snapshot.reconnectCount,
            connectedSince: snapshot.connectedSince,
            activeRooms: count
        )
    }

    static func nextRetryDelay(currentDelay: Double, connectedDuration: Double) -> (sleep: Double, next: Double) {
        let base = connectedDuration >= stabilityResetSeconds ? initialRetryDelay : currentDelay
        let jitter = Double.random(in: 0.75...1.25)
        let sleepSeconds = base * jitter
        let nextDelay = min(base * 2.0, maxRetryDelay)
        return (sleepSeconds, nextDelay)
    }

    private func makeAgentWebSocket(tokenHash: String) -> ActiveConnection {
        var components = URLComponents(url: configuration.endpoint, resolvingAgainstBaseURL: false)!
        components.scheme = configuration.endpoint.scheme == "https" ? "wss" : "ws"
        components.path = "/agent"
        components.queryItems = [URLQueryItem(name: "th", value: tokenHash)]

        // Use Apple's native ephemeral URLSession WITHOUT stripping proxy settings so macOS
        // System HTTP/HTTPS/SOCKS5/PAC proxies and Clash/Surge TUN + Fake-IP all work transparently.
        let config = URLSessionConfiguration.ephemeral
        config.httpCookieStorage = nil
        config.urlCache = nil
        config.timeoutIntervalForRequest = Self.handshakeTimeoutSeconds
        let delegate = RelayWebSocketDelegate()
        let session = URLSession(configuration: config, delegate: delegate, delegateQueue: nil)
        let socket = session.webSocketTask(with: components.url!)
        socket.maximumMessageSize = Self.maxMessageBytes
        return ActiveConnection(session: session, socket: socket, delegate: delegate)
    }

    private func resolveCloseCode(for conn: ActiveConnection) async -> Int {
        if let observed = conn.delegate.observedCloseCode {
            return observed
        }
        let raw = conn.socket.closeCode.rawValue
        if raw != 0 {
            return raw
        }
        // `URLSessionWebSocketDelegate.didCloseWith` runs asynchronously on the delegate queue
        // and may race `socket.receive()` throwing; wait briefly before tearing down the session.
        if let awaited = await conn.delegate.awaitCloseCode(timeout: .milliseconds(250)) {
            return awaited
        }
        return conn.socket.closeCode.rawValue
    }

    private func runLoop() async {
        defer { runTask = nil }
        let tokenHash = RelayResponderCipher.tokenHash(code: configuration.code)
        var delay = Self.initialRetryDelay

        while !Task.isCancelled && !stopped {
            wakePending = false
            var connectedAt: ContinuousClock.Instant?
            let conn = makeAgentWebSocket(tokenHash: tokenHash)
            activeConnection = conn
            var permanentFailureMessage: String?

            do {
                conn.socket.resume()
                try await sendOuterFrame(
                    OuterFrame(
                        t: "register",
                        tokenHash: tokenHash,
                        name: "MoMo Agent",
                        key: configuration.registrationKey
                    ),
                    on: conn
                )
                let regMsg = try await receiveWithTimeout(conn: conn, seconds: Self.handshakeTimeoutSeconds)
                guard case .string(let regText) = regMsg,
                      let regFrame = try? JSONDecoder().decode(OuterFrame.self, from: Data(regText.utf8)),
                      regFrame.t == "registered" else {
                    permanentFailureMessage = "中继拒绝连接，请检查地址与注册密钥。"
                    throw RelayError.authentication
                }

                connectedAt = .now
                updateSnapshot(
                    state: "connected",
                    endpoint: configuration.endpoint.absoluteString,
                    error: nil,
                    reconnectCount: snapshot.reconnectCount,
                    connectedSince: Date().timeIntervalSince1970,
                    activeRooms: 0
                )

                try await serveConnection(conn)
            } catch {
                if !stopped && !wakePending && permanentFailureMessage == nil {
                    let closeCode = await resolveCloseCode(for: conn)
                    let httpStatus = (conn.socket.response as? HTTPURLResponse)?.statusCode
                    if Self.permanentCloseCodes.contains(closeCode) || httpStatus == 401 || httpStatus == 403 {
                        if connectedAt == nil {
                            permanentFailureMessage = "中继拒绝连接，请检查地址与注册密钥。"
                        } else {
                            permanentFailureMessage = "中继身份被替换或拒绝，请检查配置后重新连接。"
                        }
                    }
                }
            }

            await teardownConnection(conn)
            if activeConnection?.generation == conn.generation {
                activeConnection = nil
            }

            if Task.isCancelled || stopped { return }

            if let permanentFailureMessage {
                updateSnapshot(
                    state: "needs_setup",
                    endpoint: nil,
                    error: permanentFailureMessage,
                    reconnectCount: snapshot.reconnectCount,
                    connectedSince: nil,
                    activeRooms: 0
                )
                return
            }

            let connectedDuration: Double
            if let connectedAt {
                let d = connectedAt.duration(to: .now)
                connectedDuration = Double(d.components.seconds) + Double(d.components.attoseconds) / 1e18
            } else {
                connectedDuration = 0
            }

            let sleepSeconds: Double
            if wakePending {
                delay = Self.initialRetryDelay
                sleepSeconds = 0.05
            } else {
                let backoff = Self.nextRetryDelay(currentDelay: delay, connectedDuration: connectedDuration)
                sleepSeconds = backoff.sleep
                delay = backoff.next
            }

            updateSnapshot(
                state: "reconnecting",
                endpoint: configuration.endpoint.absoluteString,
                error: "中继连接中断，正在重试。",
                reconnectCount: snapshot.reconnectCount + 1,
                connectedSince: nil,
                activeRooms: 0
            )

            await sleepInterruptible(seconds: sleepSeconds)
            if wakePending {
                delay = Self.initialRetryDelay
            }
        }
    }

    private func sleepInterruptible(seconds: Double) async {
        guard !stopped, !Task.isCancelled else { return }
        if wakePending {
            try? await Task.sleep(for: .milliseconds(50))
            return
        }
        let timer = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(seconds)) } catch { return }
            await self?.resumeSleepWaiter()
        }
        defer { timer.cancel() }
        await withTaskCancellationHandler {
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                if self.stopped || self.wakePending || Task.isCancelled {
                    cont.resume()
                } else {
                    self.sleepWaiter = cont
                }
            }
        } onCancel: {
            Task { [weak self] in
                await self?.resumeSleepWaiter()
            }
        }
    }

    private func resumeSleepWaiter() {
        if let waiter = sleepWaiter {
            sleepWaiter = nil
            waiter.resume()
        }
    }

    private func serveConnection(_ conn: ActiveConnection) async throws {
        let pruneTask = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(Self.pruneIntervalSeconds)) } catch { return }
                await self?.pruneExpiredRooms(on: conn)
            }
        }
        let pingTask = Task { [weak self] in
            var consecutiveMisses = 0
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(Self.pingIntervalSeconds)) } catch { return }
                guard let self else { return }
                let ok = await Self.sendPingWithTimeout(socket: conn.socket, seconds: Self.pingTimeoutSeconds)
                if ok {
                    consecutiveMisses = 0
                } else {
                    consecutiveMisses += 1
                    if consecutiveMisses >= 2 {
                        await self.abortConnection(conn)
                        return
                    }
                }
            }
        }
        defer {
            pruneTask.cancel()
            pingTask.cancel()
        }

        while !Task.isCancelled && !conn.closed {
            let message = try await conn.socket.receive()
            guard !conn.closed else { return }
            guard case .string(let text) = message else { continue }
            guard let frame = try? JSONDecoder().decode(OuterFrame.self, from: Data(text.utf8)) else {
                throw RelayError.protocolFailure
            }
            guard let roomID = frame.id, !roomID.isEmpty, roomID.count <= 128 else { continue }

            switch frame.t {
            case "wopen":
                if frame.path != "/__alma_e2e__" || conn.rooms[roomID] != nil || conn.rooms.count >= Self.maxRooms {
                    try await sendOuterFrame(OuterFrame(t: "werr", id: roomID, message: "E2E required"), on: conn)
                    continue
                }
                conn.rooms[roomID] = RoomState(code: configuration.code)
                updateActiveRooms(conn.rooms.count)
                try await sendOuterFrame(OuterFrame(t: "wopened", id: roomID), on: conn)

            case "wclose":
                await closeRoom(roomID, on: conn)

            case "hreq":
                // Never allow a relay to bypass E2EE and inject plaintext HTTP frames.
                try await sendOuterFrame(OuterFrame(t: "hres", id: roomID, status: 403, headers: [:]), on: conn)
                try await sendOuterFrame(OuterFrame(t: "hend", id: roomID), on: conn)

            case "wmsg":
                guard let room = conn.rooms[roomID] else { continue }
                room.lastActiveAt = .now
                do {
                    if let handshakeText = frame.s, !handshakeText.isEmpty {
                        guard handshakeText.utf8.count <= 2048 else { throw RelayError.protocolFailure }
                        let inner = try JSONDecoder().decode(RelayFrame.self, from: Data(handshakeText.utf8))
                        if let reply = try room.cipher.handshake(inner) {
                            let encoded = String(decoding: try JSONEncoder().encode(reply), as: UTF8.self)
                            try await sendOuterFrame(OuterFrame(t: "wmsg", id: roomID, s: encoded), on: conn)
                        }
                    } else if let b64 = frame.b, !b64.isEmpty, let wire = Data(base64Encoded: b64) {
                        let inner = try room.cipher.open(wire)
                        guard let requestID = inner.id, !requestID.isEmpty, requestID.count <= 128 else {
                            throw RelayError.protocolFailure
                        }
                        try handleInnerFrame(inner, requestID: requestID, roomID: roomID, room: room, on: conn)
                    } else {
                        throw RelayError.protocolFailure
                    }
                } catch {
                    await closeRoom(roomID, on: conn)
                    try? await sendOuterFrame(OuterFrame(t: "wclose", id: roomID, code: 1008), on: conn)
                }

            default:
                continue
            }
        }
    }

    private func handleInnerFrame(
        _ inner: RelayFrame,
        requestID: String,
        roomID: String,
        room: RoomState,
        on conn: ActiveConnection
    ) throws {
        switch inner.t {
        case "hcancel":
            if var removed = room.uploads.removeValue(forKey: requestID) {
                removed.cleanup()
            }
            if let entry = room.tasks.removeValue(forKey: requestID) {
                entry.task.cancel()
            }

        case "hreq":
            guard room.tasks[requestID] == nil,
                  room.uploads[requestID] == nil,
                  room.tasks.count < Self.maxTasksPerRoom else {
                throw RelayError.protocolFailure
            }
            let body: Data
            if let encoded = inner.b, !encoded.isEmpty {
                guard let decoded = Data(base64Encoded: encoded),
                      decoded.count <= Self.maxSingleFrameBodyBytes else {
                    throw RelayError.requestTooLarge
                }
                body = decoded
            } else {
                body = Data()
            }
            let method = inner.method ?? "GET"
            let path = inner.path ?? ""
            let headers = inner.headers ?? [:]
            spawnForwardTask(
                requestID: requestID,
                method: method,
                path: path,
                headers: headers,
                body: body,
                roomID: roomID,
                room: room,
                on: conn
            )

        case "hreq_start":
            guard room.tasks[requestID] == nil,
                  room.uploads[requestID] == nil,
                  room.uploads.count < Self.maxPendingUploadsPerRoom,
                  room.tasks.count < Self.maxTasksPerRoom,
                  let method = inner.method,
                  let path = inner.path else {
                throw RelayError.protocolFailure
            }
            let limit = Self.maxRequestBodyBytes(method: method, path: path)
            var upload = PendingUpload(
                id: requestID,
                method: method,
                path: path,
                headers: inner.headers ?? [:],
                limit: limit
            )
            if limit > Self.maxRequestBodyBytes {
                let url = FileManager.default.temporaryDirectory
                    .appendingPathComponent("momo-relay-upload-\(UUID().uuidString.lowercased()).bin", isDirectory: false)
                guard FileManager.default.createFile(atPath: url.path, contents: nil, attributes: [.posixPermissions: 0o600]),
                      let handle = try? FileHandle(forWritingTo: url) else {
                    try? FileManager.default.removeItem(at: url)
                    throw RelayError.unavailable
                }
                upload.fileURL = url
                upload.fileHandle = handle
            }
            room.uploads[requestID] = upload

        case "hreq_chunk":
            guard var upload = room.uploads[requestID],
                  let encoded = inner.b,
                  let rawChunk = Data(base64Encoded: encoded),
                  rawChunk.count <= Self.maxRequestChunkBytes,
                  upload.byteCount + rawChunk.count <= upload.limit else {
                throw RelayError.requestTooLarge
            }
            upload.byteCount += rawChunk.count
            if let handle = upload.fileHandle {
                try handle.write(contentsOf: rawChunk)
            } else {
                upload.body.append(rawChunk)
            }
            room.uploads[requestID] = upload

        case "hreq_end":
            guard var upload = room.uploads.removeValue(forKey: requestID) else {
                throw RelayError.protocolFailure
            }
            guard room.tasks[requestID] == nil,
                  room.tasks.count < Self.maxTasksPerRoom else {
                upload.cleanup()
                throw RelayError.protocolFailure
            }
            try? upload.fileHandle?.close()
            upload.fileHandle = nil
            spawnForwardTask(
                requestID: requestID,
                method: upload.method,
                path: upload.path,
                headers: upload.headers,
                body: upload.body,
                bodyFileURL: upload.fileURL,
                bodyByteCount: upload.byteCount,
                roomID: roomID,
                room: room,
                on: conn
            )

        default:
            throw RelayError.protocolFailure
        }
    }

    private func spawnForwardTask(
        requestID: String,
        method: String,
        path: String,
        headers: [String: String],
        body: Data,
        bodyFileURL: URL? = nil,
        bodyByteCount: Int? = nil,
        roomID: String,
        room: RoomState,
        on conn: ActiveConnection
    ) {
        let token = UUID()
        let task = Task { [weak self] in
            guard let self else {
                if let bodyFileURL { try? FileManager.default.removeItem(at: bodyFileURL) }
                return
            }
            await self.forwardToLoopback(
                requestID: requestID,
                method: method,
                path: path,
                headers: headers,
                body: body,
                bodyFileURL: bodyFileURL,
                bodyByteCount: bodyByteCount ?? body.count,
                roomID: roomID,
                room: room,
                on: conn
            )
            await self.finishRequestTask(requestID: requestID, token: token, roomID: roomID, on: conn)
        }
        room.tasks[requestID] = TrackedTask(token: token, task: task)
    }

    private func finishRequestTask(requestID: String, token: UUID, roomID: String, on conn: ActiveConnection) {
        guard let room = conn.rooms[roomID] else { return }
        if room.tasks[requestID]?.token == token {
            room.tasks.removeValue(forKey: requestID)
        }
        room.lastActiveAt = .now
    }

    static func isValidLocalPath(_ path: String) -> Bool {
        guard !path.isEmpty,
              path.count <= 8192,
              path.hasPrefix("/"),
              !path.hasPrefix("//"),
              !path.contains("#"),
              !path.contains("\\"),
              !path.unicodeScalars.contains(where: { $0.value < 32 }) else {
            return false
        }
        return true
    }

    private func forwardToLoopback(
        requestID: String,
        method: String,
        path: String,
        headers: [String: String],
        body: Data,
        bodyFileURL: URL?,
        bodyByteCount: Int,
        roomID: String,
        room: RoomState,
        on conn: ActiveConnection
    ) async {
        defer {
            if let bodyFileURL {
                try? FileManager.default.removeItem(at: bodyFileURL)
            }
        }
        do {
            let normalizedMethod = method.uppercased()
            let bodyLimit = Self.maxRequestBodyBytes(method: normalizedMethod, path: path)
            guard Self.allowedMethods.contains(normalizedMethod),
                  Self.isValidLocalPath(path),
                  bodyByteCount <= bodyLimit,
                  let targetURL = URL(string: "http://127.0.0.1:\(configuration.localPort)\(path)"),
                  targetURL.host == "127.0.0.1",
                  targetURL.port == configuration.localPort,
                  let bridge = loopbackBridge else {
                throw RelayError.protocolFailure
            }
            var request = URLRequest(url: targetURL)
            request.httpMethod = normalizedMethod
            let isAttachmentRoute = path == "/momo/v1/conversation/attachments"
                || path.hasPrefix("/momo/v1/conversation/attachments/")
            request.timeoutInterval = isAttachmentRoute ? 300 : 125
            for (k, v) in headers {
                if Self.allowedRequestHeaders.contains(k.lowercased()),
                   !v.unicodeScalars.contains(where: { $0.value < 32 }) {
                    request.setValue(v, forHTTPHeaderField: k)
                }
            }
            request.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
            if let bodyFileURL {
                guard let stream = InputStream(url: bodyFileURL) else {
                    throw RelayError.unavailable
                }
                request.httpBodyStream = stream
                request.setValue(String(bodyByteCount), forHTTPHeaderField: "Content-Length")
            } else if !body.isEmpty || ["POST", "PUT", "PATCH"].contains(normalizedMethod) {
                request.httpBody = body
            }

            let responseStream = try await bridge.open(request)
            defer { responseStream.cancel() }

            try Task.checkCancellation()
            try await sendSealed(
                RelayFrame(t: "hres", id: requestID, headers: responseStream.headers, status: responseStream.status),
                roomID: roomID,
                room: room,
                on: conn
            )
            for try await chunk in responseStream.chunks {
                try Task.checkCancellation()
                try await sendSealed(
                    RelayFrame(t: "hchunk", id: requestID, b: chunk.base64EncodedString()),
                    roomID: roomID,
                    room: room,
                    on: conn
                )
            }
            try Task.checkCancellation()
            try await sendSealed(RelayFrame(t: "hend", id: requestID), roomID: roomID, room: room, on: conn)
        } catch is CancellationError {
            return
        } catch {
            // Do not leak URLs, credentials, headers, or internal loopback errors back over the relay.
            try? await sendSealed(
                RelayFrame(t: "herr", id: requestID, message: "Request failed"),
                roomID: roomID,
                room: room,
                on: conn
            )
        }
    }

    private func sendSealed(
        _ frame: RelayFrame,
        roomID: String,
        room: RoomState,
        on conn: ActiveConnection
    ) async throws {
        await acquireRoomLock(room)
        defer { releaseRoomLock(room) }
        guard !room.closed, !conn.closed else { throw CancellationError() }
        let wire = try room.cipher.seal(frame)
        let outer = OuterFrame(t: "wmsg", id: roomID, b: wire.base64EncodedString())
        try await sendOuterFrame(outer, on: conn)
        room.lastActiveAt = .now
    }

    private func sendOuterFrame(_ frame: OuterFrame, on conn: ActiveConnection) async throws {
        await acquireSocketLock(conn)
        defer { releaseSocketLock(conn) }
        guard !conn.closed else { throw CancellationError() }
        let encoded = String(decoding: try JSONEncoder().encode(frame), as: UTF8.self)
        let deadline = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(Self.controlSendTimeoutSeconds)) } catch { return }
            await self?.abortConnection(conn)
        }
        defer { deadline.cancel() }
        do {
            try await conn.socket.send(.string(encoded))
        } catch {
            abortConnection(conn)
            throw error
        }
    }

    private func receiveWithTimeout(conn: ActiveConnection, seconds: Double) async throws -> URLSessionWebSocketTask.Message {
        let deadline = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(seconds)) } catch { return }
            await self?.abortConnection(conn)
        }
        defer { deadline.cancel() }
        return try await conn.socket.receive()
    }

    private func acquireRoomLock(_ room: RoomState) async {
        while room.sending {
            await withCheckedContinuation { cont in
                room.sendWaiters.append(cont)
            }
        }
        room.sending = true
    }

    private func releaseRoomLock(_ room: RoomState) {
        room.sending = false
        if !room.sendWaiters.isEmpty {
            let next = room.sendWaiters.removeFirst()
            next.resume()
        }
    }

    private func acquireSocketLock(_ conn: ActiveConnection) async {
        while conn.socketSending {
            await withCheckedContinuation { cont in
                conn.socketSendWaiters.append(cont)
            }
        }
        conn.socketSending = true
    }

    private func releaseSocketLock(_ conn: ActiveConnection) {
        conn.socketSending = false
        if !conn.socketSendWaiters.isEmpty {
            let next = conn.socketSendWaiters.removeFirst()
            next.resume()
        }
    }

    private func pruneExpiredRooms(on conn: ActiveConnection) async {
        guard !conn.closed else { return }
        let now = ContinuousClock.now
        for (roomID, room) in Array(conn.rooms) {
            let unreadyExpired = !room.cipher.isReady
                && room.createdAt.duration(to: now) > .seconds(Self.handshakeTimeoutSeconds)
            let idleExpired = room.cipher.isReady
                && room.tasks.isEmpty
                && room.uploads.isEmpty
                && room.lastActiveAt.duration(to: now) > .seconds(Self.idleRoomSeconds)
            if unreadyExpired || idleExpired {
                await closeRoom(roomID, on: conn)
                do {
                    try await sendOuterFrame(
                        OuterFrame(t: "wclose", id: roomID, code: unreadyExpired ? 1008 : 1000),
                        on: conn
                    )
                } catch {
                    abortConnection(conn)
                    return
                }
            }
        }
    }

    private func closeRoom(_ roomID: String, on conn: ActiveConnection) async {
        guard let room = conn.rooms.removeValue(forKey: roomID) else { return }
        room.closed = true
        for var upload in room.uploads.values {
            upload.cleanup()
        }
        room.uploads.removeAll()
        let waiters = room.sendWaiters
        room.sendWaiters.removeAll()
        for waiter in waiters { waiter.resume() }
        let entries = Array(room.tasks.values)
        room.tasks.removeAll()
        for entry in entries { entry.task.cancel() }
        for entry in entries { await entry.task.value }
        updateActiveRooms(conn.rooms.count)
    }

    private func abortConnection(_ conn: ActiveConnection) {
        guard !conn.closed else { return }
        conn.closed = true
        let waiters = conn.socketSendWaiters
        conn.socketSendWaiters.removeAll()
        for waiter in waiters { waiter.resume() }
        conn.socket.cancel(with: .goingAway, reason: nil)
        conn.session.invalidateAndCancel()
    }

    private func teardownConnection(_ conn: ActiveConnection) async {
        abortConnection(conn)
        for roomID in Array(conn.rooms.keys) {
            await closeRoom(roomID, on: conn)
        }
        updateActiveRooms(0)
    }

    private static func sendPingWithTimeout(socket: URLSessionWebSocketTask, seconds: Double) async -> Bool {
        final class PingRaceState: @unchecked Sendable {
            private let lock = NSLock()
            private var resumed = false
            private var resolvedValue = false
            private var continuation: CheckedContinuation<Bool, Never>?
            private var timeoutTask: Task<Void, Never>?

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

private final class RelayWebSocketDelegate: NSObject, URLSessionWebSocketDelegate, URLSessionTaskDelegate, @unchecked Sendable {
    private let lock = NSLock()
    private var closeCodeValue: Int?
    private var finished = false
    private var waiters: [UUID: CheckedContinuation<Int?, Never>] = [:]

    var observedCloseCode: Int? {
        lock.withLock { closeCodeValue }
    }

    func awaitCloseCode(timeout: Duration) async -> Int? {
        let id = UUID()
        let timer = Task { [weak self] in
            do { try await Task.sleep(for: timeout) } catch { return }
            self?.cancelWaiter(id)
        }
        defer { timer.cancel() }
        return await withTaskCancellationHandler {
            await withCheckedContinuation { (continuation: CheckedContinuation<Int?, Never>) in
                let immediate: (resolved: Bool, code: Int?) = lock.withLock {
                    if let closeCodeValue { return (true, closeCodeValue) }
                    if finished { return (true, nil) }
                    waiters[id] = continuation
                    return (false, nil)
                }
                if immediate.resolved {
                    continuation.resume(returning: immediate.code)
                }
            }
        } onCancel: {
            self.cancelWaiter(id)
        }
    }

    private func cancelWaiter(_ id: UUID) {
        let cont: CheckedContinuation<Int?, Never>? = lock.withLock { waiters.removeValue(forKey: id) }
        cont?.resume(returning: observedCloseCode)
    }

    private func notifyWaiters(code: Int?, markFinished: Bool) {
        let toResume: [CheckedContinuation<Int?, Never>] = lock.withLock {
            if let code { closeCodeValue = code }
            if markFinished { finished = true }
            let list = Array(waiters.values)
            waiters.removeAll()
            return list
        }
        let resolved = observedCloseCode
        for cont in toResume {
            cont.resume(returning: resolved)
        }
    }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
        reason: Data?
    ) {
        notifyWaiters(code: closeCode.rawValue, markFinished: true)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        let raw = (task as? URLSessionWebSocketTask)?.closeCode.rawValue ?? 0
        notifyWaiters(code: raw != 0 ? raw : nil, markFinished: true)
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

private struct LoopbackHTTPStream: Sendable {
    let status: Int
    let headers: [String: String]
    let chunks: AsyncThrowingStream<Data, Error>
    let cancel: @Sendable () -> Void
}

/// Dedicated proxy-bypassing loopback HTTP/SSE streamer for `http://127.0.0.1:<port>` with
/// explicit `URLSessionDataTask.suspend()`/`resume()` backpressure and zero task-ID leaks.
private final class LoopbackHTTPBridge: Sendable {
    private static let highWaterBytes = 256 * 1024
    private static let lowWaterBytes = 64 * 1024
    private static let highWaterChunks = 16
    private static let lowWaterChunks = 4

    private final class Entry: @unchecked Sendable {
        let task: URLSessionDataTask
        var headerContinuation: CheckedContinuation<LoopbackHTTPStream, Error>?
        var consumerContinuation: CheckedContinuation<Data?, Error>?
        var queue: [Data] = []
        var queuedBytes = 0
        var taskSuspended = false
        var eof = false
        var terminalError: Error?
        var completed = false

        init(task: URLSessionDataTask) {
            self.task = task
        }
    }

    private final class Delegate: NSObject, URLSessionDataDelegate, @unchecked Sendable {
        private let lock = NSLock()
        private var entries: [Int: Entry] = [:]

        func preRegister(taskID: Int, entry: Entry) {
            lock.withLock { entries[taskID] = entry }
        }

        /// Attaches `continuation` and returns `true` if `task.resume()` should be called.
        func attachHeaderAndStart(taskID: Int, continuation: CheckedContinuation<LoopbackHTTPStream, Error>) -> Bool {
            lock.withLock {
                guard let entry = entries[taskID], !entry.completed else {
                    return false
                }
                entry.headerContinuation = continuation
                return true
            }
        }

        func nextChunk(taskID: Int) async throws -> Data? {
            try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Data?, Error>) in
                    var immediateResult: Result<Data?, Error>?
                    var taskToResume: URLSessionDataTask?
                    lock.withLock {
                        guard let entry = entries[taskID] else {
                            immediateResult = Task.isCancelled ? .failure(CancellationError()) : .success(nil)
                            return
                        }
                        if !entry.queue.isEmpty {
                            let chunk = entry.queue.removeFirst()
                            entry.queuedBytes -= chunk.count
                            if entry.taskSuspended
                                && entry.queuedBytes <= LoopbackHTTPBridge.lowWaterBytes
                                && entry.queue.count <= LoopbackHTTPBridge.lowWaterChunks
                                && !entry.completed && !entry.eof {
                                entry.taskSuspended = false
                                taskToResume = entry.task
                            }
                            if entry.queue.isEmpty && (entry.eof || entry.completed) && entry.terminalError == nil {
                                // Keep entry until next pull returns nil cleanly.
                            }
                            immediateResult = .success(chunk)
                        } else if let err = entry.terminalError {
                            entries.removeValue(forKey: taskID)
                            immediateResult = .failure(err)
                        } else if entry.eof || entry.completed {
                            entries.removeValue(forKey: taskID)
                            immediateResult = .success(nil)
                        } else {
                            entry.consumerContinuation = continuation
                        }
                    }
                    taskToResume?.resume()
                    if let immediateResult {
                        continuation.resume(with: immediateResult)
                    }
                }
            } onCancel: {
                self.cancel(taskID: taskID)
            }
        }

        func cancel(taskID: Int) {
            var headerCont: CheckedContinuation<LoopbackHTTPStream, Error>?
            var consumerCont: CheckedContinuation<Data?, Error>?
            var taskToCancel: URLSessionDataTask?
            lock.withLock {
                guard let entry = entries.removeValue(forKey: taskID) else { return }
                entry.completed = true
                entry.terminalError = CancellationError()
                entry.queue.removeAll()
                entry.queuedBytes = 0
                headerCont = entry.headerContinuation
                entry.headerContinuation = nil
                consumerCont = entry.consumerContinuation
                entry.consumerContinuation = nil
                taskToCancel = entry.task
            }
            taskToCancel?.cancel()
            headerCont?.resume(throwing: CancellationError())
            consumerCont?.resume(throwing: CancellationError())
        }

        func cancelAll() {
            var toFinish: [(URLSessionDataTask, CheckedContinuation<LoopbackHTTPStream, Error>?, CheckedContinuation<Data?, Error>?)] = []
            lock.withLock {
                for entry in entries.values {
                    entry.completed = true
                    entry.terminalError = CancellationError()
                    entry.queue.removeAll()
                    entry.queuedBytes = 0
                    let h = entry.headerContinuation; entry.headerContinuation = nil
                    let c = entry.consumerContinuation; entry.consumerContinuation = nil
                    toFinish.append((entry.task, h, c))
                }
                entries.removeAll()
            }
            for (task, h, c) in toFinish {
                task.cancel()
                h?.resume(throwing: CancellationError())
                c?.resume(throwing: CancellationError())
            }
        }

        func urlSession(
            _ session: URLSession,
            task: URLSessionTask,
            willPerformHTTPRedirection response: HTTPURLResponse,
            newRequest request: URLRequest,
            completionHandler: @escaping (URLRequest?) -> Void
        ) {
            completionHandler(nil)
        }

        func urlSession(
            _ session: URLSession,
            dataTask: URLSessionDataTask,
            didReceive response: URLResponse,
            completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
        ) {
            let taskID = dataTask.taskIdentifier
            guard let http = response as? HTTPURLResponse else {
                completionHandler(.cancel)
                return
            }
            var filtered: [String: String] = [:]
            for (rawKey, rawValue) in http.allHeaderFields {
                let key = String(describing: rawKey).lowercased()
                if NativeRelayHost.allowedResponseHeaders.contains(key) {
                    filtered[key] = String(describing: rawValue)
                }
            }
            let headerCont: CheckedContinuation<LoopbackHTTPStream, Error>? = lock.withLock {
                guard let entry = entries[taskID], !entry.completed, let cont = entry.headerContinuation else {
                    return nil
                }
                entry.headerContinuation = nil
                return cont
            }
            guard let headerCont else {
                completionHandler(.cancel)
                return
            }
            let cancel: @Sendable () -> Void = { [weak self] in
                self?.cancel(taskID: taskID)
            }
            let chunks = AsyncThrowingStream<Data, Error>(unfolding: { [weak self] in
                guard let self else { return nil }
                return try await self.nextChunk(taskID: taskID)
            })
            let stream = LoopbackHTTPStream(
                status: http.statusCode,
                headers: filtered,
                chunks: chunks,
                cancel: cancel
            )
            headerCont.resume(returning: stream)
            completionHandler(.allow)
        }

        func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
            guard !data.isEmpty else { return }
            let taskID = dataTask.taskIdentifier
            var slices: [Data] = []
            var offset = data.startIndex
            while offset < data.endIndex {
                let end = data.index(offset, offsetBy: NativeRelayHost.responseChunkSize, limitedBy: data.endIndex) ?? data.endIndex
                slices.append(Data(data[offset..<end]))
                offset = end
            }

            var deliverNow: (CheckedContinuation<Data?, Error>, Data)?
            var shouldSuspend = false
            lock.withLock {
                guard let entry = entries[taskID], !entry.completed else { return }
                var startIdx = 0
                if let consumer = entry.consumerContinuation, !slices.isEmpty {
                    entry.consumerContinuation = nil
                    deliverNow = (consumer, slices[0])
                    startIdx = 1
                }
                for idx in startIdx..<slices.count {
                    let slice = slices[idx]
                    entry.queue.append(slice)
                    entry.queuedBytes += slice.count
                }
                if !entry.taskSuspended && (entry.queuedBytes >= LoopbackHTTPBridge.highWaterBytes || entry.queue.count >= LoopbackHTTPBridge.highWaterChunks) {
                    entry.taskSuspended = true
                    shouldSuspend = true
                }
            }
            if shouldSuspend {
                dataTask.suspend()
            }
            if let (consumer, firstChunk) = deliverNow {
                consumer.resume(returning: firstChunk)
            }
        }

        func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
            let taskID = task.taskIdentifier
            let finalError: Error? = {
                if let urlError = error as? URLError, urlError.code == .cancelled {
                    return CancellationError()
                }
                return error
            }()

            var headerCont: CheckedContinuation<LoopbackHTTPStream, Error>?
            var consumerCont: CheckedContinuation<Data?, Error>?
            lock.withLock {
                guard let entry = entries[taskID] else { return }
                entry.eof = true
                if let finalError {
                    entry.terminalError = finalError
                }
                if let h = entry.headerContinuation {
                    entry.headerContinuation = nil
                    headerCont = h
                    entry.completed = true
                    entries.removeValue(forKey: taskID)
                } else if let c = entry.consumerContinuation {
                    entry.consumerContinuation = nil
                    consumerCont = c
                    if entry.queue.isEmpty {
                        entries.removeValue(forKey: taskID)
                    }
                } else if entry.queue.isEmpty && finalError == nil {
                    // Leave entry briefly so nextChunk returns nil cleanly, or if never pulled, cancel() cleans it.
                }
            }
            if let headerCont {
                headerCont.resume(throwing: finalError ?? RelayError.unavailable)
            } else if let consumerCont {
                if let finalError {
                    consumerCont.resume(throwing: finalError)
                } else {
                    consumerCont.resume(returning: nil)
                }
            }
        }
    }

    private let delegate: Delegate
    private let session: URLSession

    init(localPort: Int) {
        _ = localPort
        let config = URLSessionConfiguration.ephemeral
        // Loopback traffic must NEVER traverse system HTTP/PAC/SOCKS proxies.
        config.connectionProxyDictionary = [:]
        config.proxyConfigurations = []
        config.urlCache = nil
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.timeoutIntervalForRequest = 300
        config.timeoutIntervalForResource = 0
        config.httpMaximumConnectionsPerHost = 64
        let delegate = Delegate()
        self.delegate = delegate
        self.session = URLSession(configuration: config, delegate: delegate, delegateQueue: nil)
    }

    func open(_ request: URLRequest) async throws -> LoopbackHTTPStream {
        try Task.checkCancellation()
        let task = session.dataTask(with: request)
        let taskID = task.taskIdentifier
        let delegate = self.delegate
        delegate.preRegister(taskID: taskID, entry: Entry(task: task))
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<LoopbackHTTPStream, Error>) in
                if Task.isCancelled {
                    delegate.cancel(taskID: taskID)
                    continuation.resume(throwing: CancellationError())
                    return
                }
                if delegate.attachHeaderAndStart(taskID: taskID, continuation: continuation) {
                    task.resume()
                } else {
                    task.cancel()
                    continuation.resume(throwing: CancellationError())
                }
            }
        } onCancel: {
            delegate.cancel(taskID: taskID)
        }
    }

    func invalidateAndCancel() {
        delegate.cancelAll()
        session.invalidateAndCancel()
    }
}
