"""Exercise the real EmbeddedTailnet lifecycle with a deterministic, offline SDK double."""
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import json
import os
import subprocess
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[2]
SDK = r'''
import Foundation
import Network
public let kDefaultControlURL = "https://fixture.invalid"
public enum TailscaleError: Error {
    case badInterfaceHandle, listenerClosed, invalidTimeout, connectionClosed
    case readFailed, shortWrite, invalidProxyAddress, invalidControlURL
    case cannotFetchIps(String? = nil)
    case posixError(POSIXError, String? = nil)
    case unknownPosixError(Int32, String? = nil)
    case internalError(String? = nil)
}
public struct Configuration: Sendable {
    public init(hostName: String, path: String, authKey: String?, controlURL: String, ephemeral: Bool) {}
}
public enum Probe {
    private static let lock = NSLock()
    nonisolated(unsafe) private static var created = 0
    nonisolated(unsafe) private static var live = 0
    nonisolated(unsafe) private static var maximum = 0
    nonisolated(unsafe) private static var closing = false
    nonisolated(unsafe) private static var healthyProxy = true
    nonisolated(unsafe) private static var failEnsureProxy = false
    nonisolated(unsafe) private static var bridgeVersion = 1
    nonisolated(unsafe) private static var bridgeOverride: String?
    nonisolated(unsafe) private static var wakeHistory: [Bool] = []
    nonisolated(unsafe) private static var wakeDelay: Duration?
    nonisolated(unsafe) private static var failStatusJSON = false
    nonisolated(unsafe) private static var loginState = "Running"
    nonisolated(unsafe) private static var loginDelay: Duration?
    nonisolated(unsafe) private static var loginStarted: ContinuousClock.Instant?
    nonisolated(unsafe) private static var loginRequests = 0
    nonisolated(unsafe) private static var upCalls = 0
    nonisolated(unsafe) private static var statusCallCount = 0
    nonisolated(unsafe) private static var resumeRunningOnUp = false
    nonisolated(unsafe) private static var mappedPeers: [String] = []
    nonisolated(unsafe) private static var directStreamOpens: [(peer: String, path: String, lane: String, resetLane: Bool)] = []
    nonisolated(unsafe) private static var directFailNext = 0
    nonisolated(unsafe) private static var directFailError: Error = URLError(.timedOut)
    nonisolated(unsafe) private static var laneResets: [String] = []
    nonisolated(unsafe) private static var configuredCrashLogPaths: [String] = []
    public static var crashLogPaths: [String] { lock.withLock { configuredCrashLogPaths } }
    public static func resetCrashLogPaths() { lock.withLock { configuredCrashLogPaths.removeAll() } }
    static func recordCrashLogPath(_ path: String) { lock.withLock { configuredCrashLogPaths.append(path) } }
    public static func resetDirectStats(failNext: Int = 0, error: Error = URLError(.timedOut)) {
        lock.withLock {
            directStreamOpens.removeAll()
            directFailNext = failNext
            directFailError = error
            laneResets.removeAll()
        }
    }
    public static var directOpens: [(peer: String, path: String, lane: String, resetLane: Bool)] {
        lock.withLock { directStreamOpens }
    }
    public static var recordedLaneResets: [String] { lock.withLock { laneResets } }
    static func recordDirectOpen(peer: String, path: String, lane: String, resetLane: Bool) -> Error? {
        lock.withLock {
            directStreamOpens.append((peer, path, lane, resetLane))
            if directFailNext > 0 {
                directFailNext -= 1
                return directFailError
            }
            return nil
        }
    }
    static func recordLaneReset(_ lane: String) {
        lock.withLock { laneResets.append(lane) }
    }
    public static func setBridgeOverride(_ address: String?) {
        lock.withLock { bridgeOverride = address }
    }
    public static func rebindBridgeNext() {
        lock.withLock { bridgeVersion += 1 }
    }
    public static func setFailEnsureProxy(_ value: Bool) {
        lock.withLock { failEnsureProxy = value }
    }
    public static var wakes: [Bool] { lock.withLock { wakeHistory } }
    public static func resetWakes() { lock.withLock { wakeHistory.removeAll() } }
    public static func setWakeDelay(_ delay: Duration?) { lock.withLock { wakeDelay = delay } }
    public static var currentWakeDelay: Duration? { lock.withLock { wakeDelay } }
    public static func setFailStatusJSON(_ value: Bool) { lock.withLock { failStatusJSON = value } }
    public static var shouldFailStatusJSON: Bool { lock.withLock { failStatusJSON } }
    static func recordWake(_ breakDERP: Bool) { lock.withLock { wakeHistory.append(breakDERP) } }
    public static func configureLogin(state: String = "NeedsLogin", delay: Duration? = nil) {
        lock.withLock { loginState = state; loginDelay = delay; loginStarted = nil; loginRequests = 0 }
    }
    nonisolated(unsafe) private static var healthLines: [String] = []
    public static func configureState(_ state: String, resumeOnUp: Bool = false, peers: [String] = [], health: [String] = []) {
        lock.withLock { loginState = state; resumeRunningOnUp = resumeOnUp; mappedPeers = peers; healthLines = health }
    }
    public static func setMappedPeers(_ peers: [String]) {
        lock.withLock { mappedPeers = peers }
    }
    nonisolated(unsafe) private static var selfRelayCode: String?
    public static func setSelfRelay(_ relay: String?) {
        lock.withLock { selfRelayCode = relay }
    }
    public static var ups: Int { lock.withLock { upCalls } }
    public static var statusCalls: Int { lock.withLock { statusCallCount } }
    public static func resetStatusCalls() { lock.withLock { statusCallCount = 0 } }
    static func recordStatusCall() { lock.withLock { statusCallCount += 1 } }
    static func recordUp() {
        lock.withLock {
            upCalls += 1
            if resumeRunningOnUp { loginState = "Running" }
        }
    }
    public static func requestLogin() { lock.withLock { loginRequests += 1; loginStarted = .now } }
    public static var requests: Int { lock.withLock { loginRequests } }
    public static var status: Data {
        lock.withLock {
            var peerMap: [String: Any] = [:]
            for (index, ip) in mappedPeers.enumerated() {
                peerMap["peer-\(index)"] = ["InNetworkMap": true, "TailscaleIPs": [ip]]
            }
            var object: [String: Any] = ["BackendState": loginState, "TailscaleIPs": ["100.64.0.1"], "Peer": peerMap]
            if !healthLines.isEmpty {
                object["Health"] = healthLines
            }
            if let relay = selfRelayCode {
                object["Self"] = ["Relay": relay, "Online": true]
            }
            if let delay = loginDelay, let start = loginStarted, start.duration(to: .now) >= delay {
                object["AuthURL"] = "https://login.tailscale.com/a/fixture"
            }
            return try! JSONSerialization.data(withJSONObject: object)
        }
    }
    public static func useHealthyProxy(_ value: Bool) { lock.withLock { healthyProxy = value; failEnsureProxy = !value } }
    public static var proxyAddress: String {
        lock.withLock {
            if let override = bridgeOverride { return override }
            return healthyProxy ? "127.0.0.1:\(41000 + bridgeVersion)" : "127.0.0.1:9"
        }
    }
    public static var shouldFailEnsureProxy: Bool { lock.withLock { failEnsureProxy } }
    public static var counts: (Int, Int, Int, Bool) { lock.withLock { (created, live, maximum, closing) } }
    static func opened() { lock.withLock { created += 1; live += 1; maximum = max(maximum, live) } }
    static func beginClose() { lock.withLock { closing = true } }
    static func closed() { lock.withLock { live -= 1; closing = false } }
}
public actor TailscaleNode {
    public struct ClientProxyConfig: Sendable, Equatable {
        public let address: String
        public let token: String
        public init(address: String, token: String) {
            self.address = address
            self.token = token
        }
    }
    public nonisolated static func configureProxy(mode: String, address: String = "") throws {}
    @discardableResult
    public nonisolated static func configureCrashLog(path: String) -> Bool {
        Probe.recordCrashLogPath(path)
        return true
    }
    private var closed = false
    public static func create(config: Configuration, logger: String?) async throws -> TailscaleNode {
        try TailscaleNode(config: config, logger: logger)
    }
    public init(config: Configuration, logger: String?) throws { Probe.opened() }
    public func up() async throws { Probe.recordUp() }
    public func close() async throws {
        guard !closed else { return }; closed = true; Probe.beginClose()
        try await Task.sleep(for: .milliseconds(30)); Probe.closed()
    }
    public func logout() async throws {}
    public func statusJSON() throws -> Data {
        Probe.recordStatusCall()
        if Probe.shouldFailStatusJSON {
            throw TailscaleError.internalError("transient status read")
        }
        return Probe.status
    }
    public func ensureClientProxy(forceRebind: Bool = false) async throws -> ClientProxyConfig {
        try await Task.sleep(for: .milliseconds(10))
        if closed || Probe.shouldFailEnsureProxy {
            throw URLError(.cannotConnectToHost)
        }
        if forceRebind { Probe.rebindBridgeNext() }
        return ClientProxyConfig(address: Probe.proxyAddress, token: "0123456789abcdef0123456789abcdef")
    }
    public func wake(breakDERP: Bool = false) async {
        if let delay = Probe.currentWakeDelay {
            try? await Task.sleep(for: delay)
        }
        Probe.recordWake(breakDERP)
    }
    public func ping(peer: String, kind: String, timeoutMs: Int32 = 3000) async throws -> Data {
        let proxyAddr = ProcessInfo.processInfo.environment["MOMO_TEST_PROXY"]!
        let encodedPeer = peer.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? peer
        var request = URLRequest(url: URL(string: "http://\(proxyAddr)/localapi/v0/ping?ip=\(encodedPeer)&type=\(kind)")!)
        request.httpMethod = "POST"
        request.timeoutInterval = max(0.2, Double(timeoutMs) / 1000.0)
        let (data, _) = try await URLSession.shared.data(for: request)
        return data
    }
    public func startLoginInteractiveInMemory() async throws {
        Probe.requestLogin()
    }
    public struct DirectHTTPMetadata: Decodable, Sendable {
        public let status: Int
        public let contentType: String?
        public let retryAfter: String?
        public let proto: String?
        public init(status: Int, contentType: String?, retryAfter: String?, proto: String? = nil) {
            self.status = status
            self.contentType = contentType
            self.retryAfter = retryAfter
            self.proto = proto
        }
    }
    public final class DirectHTTPStream: @unchecked Sendable {
        public let metadata: DirectHTTPMetadata
        private let lock = NSLock()
        private var chunks: [Data]
        private var closed = false
        public init(metadata: DirectHTTPMetadata, chunks: [Data]) {
            self.metadata = metadata
            self.chunks = chunks
        }
        public func close() {
            lock.withLock { closed = true; chunks.removeAll() }
        }
        public func readChunk(maxBytes: Int = 65536) async throws -> Data? {
            lock.withLock {
                if closed || chunks.isEmpty { return nil }
                return chunks.removeFirst()
            }
        }
    }
    public func openDirectStream(
        peer: String,
        method: String,
        path: String,
        headers: [String: String],
        body: Data?,
        lane: String,
        resetLane: Bool = false,
        timeoutMs: Int32 = 95_000,
        bodyIdleTimeoutMs: Int32 = 0
    ) async throws -> DirectHTTPStream {
        if let err = Probe.recordDirectOpen(peer: peer, path: path, lane: lane, resetLane: resetLane) {
            throw err
        }
        return DirectHTTPStream(
            metadata: DirectHTTPMetadata(status: 200, contentType: "application/json", retryAfter: nil, proto: "HTTP/2.0"),
            chunks: [Data("{\"ok\":true,\"direct\":true}".utf8)]
        )
    }
    public func resetLane(_ lane: String? = nil) async {
        Probe.recordLaneReset(lane ?? "*")
    }
}
public struct LocalAPIClient {
    public init(localNode: TailscaleNode, logger: String?) {}
    public func startLoginInteractive() async throws { Probe.requestLogin() }
}
'''
HARNESS = r'''
import Foundation
import Network
import TailscaleKit
import MoMoAgentClient
final class PolicyFailureProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() { client?.urlProtocol(self, didFailWithError: URLError(.appTransportSecurityRequiresSecureConnection)) }
    override func stopLoading() {}
}
@main struct RecoveryTests {
    @MainActor static func main() async throws {
        verifyAccessHealthLease()
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        try verifyDiagnosticsSanitization(directory: directory)
        let network = EmbeddedTailnet(directory: directory, device: "fixture")
        network.recoveryRestartInterval = .zero // Independent legacy repair cases do not wait a minute each.
        try await verifyConcurrentPoolsAndRecovery(network)
        try await verifyLoginLifecycle(network)
        try await verifyProxySettings(network, directory: directory)
        try await verifyRebuildRateLimit(directory: directory)
        try await verifyZombieRecoverySuite()
        try await testDirectInMemoryFFI()
        try await verifyLongForegroundBreakDERPCoalescing()
        print("PASS: zombie Stopped recovery, wedged node recycle, missing-peer recovery, repeated remote timeouts, peer warmup, direct FFI stream & lane reset")
    }

    @MainActor private static func verifyAccessHealthLease() {
        // Use the access service's 15-second deadline and the desktop refresh cadence.
        let healthURL = URL(string: "http://100.64.0.2:8767")!
        let start = ContinuousClock.now
        var health = EmbeddedAccessHealth()
        precondition(!health.recentlyVerified(healthURL, now: start))
        var probes = 0
        for seconds in stride(from: 0, through: 90, by: 3) {
            let now = start.advanced(by: .seconds(seconds))
            if let last = health.lastReport { precondition(last.duration(to: now) < .seconds(15)) }
            if health.needsProbe(healthURL, now: now) {
                probes += 1
                health.confirm(healthURL, now: now)
                health.lastReport = now
            } else if health.needsReport(now: now) {
                health.lastReport = now
            }
        }
        precondition(probes == 4)
        let justAfterFailure = start.advanced(by: .seconds(121))
        precondition(health.recentlyVerified(healthURL, now: justAfterFailure))
        precondition(!health.recentlyVerified(URL(string: "http://100.64.0.3:8767")!, now: justAfterFailure))
        precondition(!health.recentlyVerified(healthURL, now: start.advanced(by: .seconds(150))))
        print("PASS: verified endpoint lease, periodic identity check and bounded ATS recovery")
    }

    @MainActor private static func verifyDiagnosticsSanitization(directory: URL) throws {
        let peer: [String: Any] = ["Active": true, "Online": true, "TailscaleIPs": ["100.64.0.2"],
            "CurAddr": "192.168.1.2:41641", "Relay": "fixture-region", "HostName": "private-name"]
        let direct = TailnetDiagnostics.routeSummary(["Peer": ["private-key": peer]], target: "100.64.0.2")
        precondition(direct == [["route": "direct", "online": "yes"]], "Home DERP is not proof of relay traffic")
        var relayed = peer; relayed["CurAddr"] = ""
        precondition(TailnetDiagnostics.routeSummary(["Peer": ["key": relayed]], target: "100.64.0.2").first?["route"] == "derp")
        relayed["PeerRelay"] = "private-peer"
        precondition(TailnetDiagnostics.routeSummary(["Peer": ["key": relayed]], target: nil).first?["route"] == "peer-relay")
        relayed["Active"] = false
        precondition(TailnetDiagnostics.routeSummary(["Peer": ["key": relayed]], target: nil).isEmpty)
        precondition(TailnetDiagnostics.routeSummary(["Peer": ["key": relayed]], target: "100.64.0.2").first?["route"] == "idle")
        precondition(TailnetDiagnostics.routeSummary(["Peer": ["key": peer]], target: "100.64.0.3").isEmpty)
        let safe = String(data: try JSONSerialization.data(withJSONObject: direct), encoding: .utf8)!
        precondition(!safe.contains("private") && !safe.contains("192.168") && !safe.contains("100.64"))
        precondition(TailnetDiagnostics.category(URL(string: "http://100.64.0.2/v1/runs/private-id/events?token=secret")) == "events")
        precondition(TailnetDiagnostics.category(URL(string: "http://100.64.0.2/context/v1/audio/chunks")) == "audio-upload")
        precondition(TailnetDiagnostics.category(URL(string: "http://100.64.0.2/context/v1/audio/chunks/batch")) == "audio-upload-batch")
        precondition(TailnetDiagnostics.category(URL(string: "http://100.64.0.2/context/v1/audio/stream")) == "audio-stream")
        precondition(TailnetDiagnostics.category(URL(string: "http://100.64.0.2/private/path")) == nil)
        let diagnosticsDir = directory.appendingPathComponent("incident")
        try FileManager.default.createDirectory(at: diagnosticsDir, withIntermediateDirectories: true)
        let log = diagnosticsDir.appendingPathComponent("network-timing.json")
        try Data(#"{"schema":1,"requests":[{"category":"messages"}],"routes":[]}"#.utf8).write(to: log)
        let failure = AgentClientError.http(status: 503, code: "private-code", message: "private-message")
        let recorder = TailnetDiagnostics(directory: diagnosticsDir)
        recorder.observePeer("100.64.0.2")
        for candidate in [peer, relayed, relayed] {
            recorder.recordStatus(try JSONSerialization.data(withJSONObject: [
                "BackendState": "Running", "Peer": ["private-key": candidate],
                "Health": ["coordination server at private-host"]]))
        }
        let socket = NSError(domain: NSPOSIXErrorDomain, code: 61, userInfo: [NSLocalizedDescriptionKey: "private-address"])
        let wrapped = NSError(domain: NSURLErrorDomain, code: -1000,
                              userInfo: [NSUnderlyingErrorKey: socket, "_kCFStreamErrorDomainKey": 4])
        var failed = URLRequest(url: URL(string: "http://100.64.0.2/v1/capabilities?private-query")!)
        let attempt = UUID().uuidString
        failed.setValue(attempt, forHTTPHeaderField: TailnetDiagnostics.attemptHeader)
        recorder.recordFailure(wrapped, request: failed)
        recorder.recordChat("conversationSubscription", state: .retrying, error: failure, retryAt: Date())
        recorder.recordLink("localProxy", "reachable")
        recorder.recordChat("conversationSubscription", state: .retrying, error: failure, retryAt: Date())
        recorder.flush()
        let reopened = TailnetDiagnostics(directory: diagnosticsDir)
        reopened.recordChat("liveConnectionConfirmed", state: .ready, error: nil, retryAt: nil)
        reopened.recordChat("liveConnectionConfirmed", state: .ready, error: nil, retryAt: nil)
        reopened.flush()
        let recorded = try Data(contentsOf: log)
        let saved = try JSONSerialization.jsonObject(with: recorded) as! [String: Any]
        let incidents = saved["chat"] as! [[String: Any]]
        precondition(incidents.count == 2 && incidents[0]["code"] as? Int == 503)
        precondition(incidents[0]["count"] as? Int == 2 && incidents[1]["state"] as? String == "ready")
        precondition((saved["requests"] as? [[String: Any]])?.first?["category"] as? String == "messages")
        let routes = saved["routes"] as! [[String: Any]]
        precondition(routes.count == 2 && routes[1]["health"] as? [String] == ["coordination-server"])
        let firstEvidence = incidents[0]["evidence"] as! [String: Any]
        let requestFailure = firstEvidence["lastRequestFailure"] as! [String: Any]
        let chain = requestFailure["causes"] as! [[String: String]]
        precondition(chain.map { $0["code"] } == ["-1000", "61"] && chain[0]["_kCFStreamErrorDomainKey"] == "4")
        precondition(requestFailure["attempt"] as? String == attempt)
        let pathAtOnset = firstEvidence["link"] as! [String: Any]
        precondition(pathAtOnset["localProxy"] == nil && incidents[0]["lastEvidence"] != nil)
        precondition(!String(decoding: recorded, as: UTF8.self).contains("100.64.0.2"))
        precondition(!String(decoding: recorded, as: UTF8.self).contains("private-"))
    }

    @MainActor private static func verifyConcurrentPoolsAndRecovery(_ network: EmbeddedTailnet) async throws {
        async let a = network.connectedSession()
        async let b = network.connectedSession()
        let (first, same) = try await (a, b)
        precondition(first === same, "Concurrent readers must share one cached session")
        async let chatA = network.connectedSession(lane: .interactive)
        async let chatB = network.connectedSession(lane: .interactive)
        let (chat, sameChat) = try await (chatA, chatB)
        precondition(chat === sameChat && chat !== first, "Chat reuses its own pool independently of sync")
        precondition(Probe.counts.0 == 1)
        var current = first
        for code in [URLError.badURL, .timedOut, .cannotConnectToHost, .networkConnectionLost, .notConnectedToInternet] {
            network.failedRequest(URLError(code), session: current)
            async let c = network.connectedSession()
            async let d = network.connectedSession()
            let (recovered, duplicate) = try await (c, d)
            precondition(recovered === duplicate && recovered !== current)
            precondition(Probe.counts.2 == 1, "Never open a node while its predecessor is closing")
            network.failedRequest(URLError(.badURL), session: current)
            let unchanged = try await network.connectedSession()
            precondition(unchanged === recovered, "An old in-flight error cannot invalidate the replacement")
            current = recovered
        }
        network.failedRequest(URLError(.cancelled), session: current)
        let uncancelled = try await network.connectedSession()
        precondition(uncancelled === current, "Reader cancellation is not a broken node")
        Probe.useHealthyProxy(true)
        let nodesBefore = Probe.counts.0
        network.failedRequest(URLError(.timedOut), session: current)
        let slowPeer = try await network.connectedSession()
        precondition(Probe.counts.0 == nodesBefore, "A slow peer must not restart the healthy local node")
        current = slowPeer
        let otherPool = try await network.connectedSession(lane: .interactive)
        network.failedRequest(URLError(.badURL), session: current)
        let repairedPool = try await network.connectedSession()
        let preservedPool = try await network.connectedSession(lane: .interactive)
        do {
            let stale = URLRequest(url: URL(string: "http://100.64.0.2:8767/")!)
            _ = try await TailnetChunkStream.open(stale, session: current, network: network)
            preconditionFailure("A late request must not start on a retired pool")
        } catch let error as URLError where error.code == .networkConnectionLost {}
        precondition(repairedPool !== current, "A healthy probe must not retain a failed URLSession pool")
        precondition(preservedPool === otherPool && Probe.counts.0 == nodesBefore, "Repair only the failed pool, not the node or active chat")
        let control = try await network.connectedSession(lane: .desktopControl)
        let media = try await network.connectedSession(lane: .desktopMedia)
        precondition(control !== media && control !== preservedPool && media !== repairedPool)
        network.failedRequest(URLError(.badURL), session: media)
        let newMedia = try await network.connectedSession(lane: .desktopMedia)
        let preservedControl = try await network.connectedSession(lane: .desktopControl)
        precondition(newMedia !== media && preservedControl === control)
        current = repairedPool
        // Foreground listener rebind: iOS reclaims 127.0.0.1 listener while suspended.
        // Go client bridge rebinds to a new 127.0.0.1 port in <1ms; EmbeddedTailnet must rotate
        // cached URLSessions and wake magicsock WITHOUT restarting TailscaleNode!
        let nodesBeforeRebind = Probe.counts.0
        Probe.resetWakes()
        Probe.rebindBridgeNext()
        network.prepareForForeground()
        let resumed = try await network.connectedSession()
        precondition(resumed !== current, "Foreground listener rebind must replace cached URLSessions pointing at the old port")
        precondition(Probe.counts.0 == nodesBeforeRebind, "Loopback listener rebind must NOT cold-restart TailscaleNode")
        precondition(!Probe.wakes.isEmpty, "Foreground resume must trigger node.wake()")
        // Interactive single-timeout resilience: one .timedOut on interactiveSession preserves the live pool;
        // recordSessionSuccess resets the streak; 2 consecutive .timedOut rotate interactiveSession.
        let liveChat = try await network.connectedSession(lane: .interactive)
        network.failedRequest(URLError(.timedOut), session: liveChat)
        let afterSingleTimeout = try await network.connectedSession(lane: .interactive)
        precondition(afterSingleTimeout === liveChat, "Single interactive timeout must NOT nuke active SSE/chat session pool")
        network.recordSessionSuccess(liveChat)
        network.failedRequest(URLError(.timedOut), session: liveChat)
        let afterResetTimeout = try await network.connectedSession(lane: .interactive)
        precondition(afterResetTimeout === liveChat, "Response headers must reset consecutive interactive timeout counter")
        network.failedRequest(URLError(.timedOut), session: liveChat)
        let afterSecondTimeout = try await network.connectedSession(lane: .interactive)
        precondition(afterSecondTimeout !== liveChat, "Two consecutive interactive timeouts must rotate interactiveSession")
        let closing = Task { await network.close() }
        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        while !Probe.counts.3 {
            precondition(ContinuousClock.now < deadline, "Close never started")
            await Task.yield()
        }
        let restarted = try await network.connectedSession()
        await closing.value
        precondition(restarted !== resumed && Probe.counts.2 == 1)
        await network.close()
        precondition(Probe.counts.1 == 0)
        print("PASS: concurrent pools, automatic recovery, healthy-proxy badURL repair, peer timeouts, stale errors, cancellation and resume")
    }

    @MainActor private static func verifyLoginLifecycle(_ network: EmbeddedTailnet) async throws {
        Probe.configureLogin(delay: .seconds(5))
        let delayed = try await network.loginURL()
        precondition(delayed?.host == "login.tailscale.com", "Login must survive the old 4.5-second deadline")
        let reused = try await network.loginURL()
        precondition(reused == delayed && Probe.requests == 1, "Reopening login must reuse the issued URL")
        await network.close()

        Probe.configureLogin()
        do { _ = try await network.loginURL(timeout: .milliseconds(100)); preconditionFailure("Expected timeout") }
        catch TailnetError.loginTimedOut { }
        await network.close()

        Probe.configureLogin(state: "Running")
        let loggedIn = try await network.loginURL()
        precondition(loggedIn == nil && Probe.requests == 0, "A logged-in node must not request another login")
        await network.close()

        Probe.configureLogin(state: "NeedsMachineAuth")
        do { _ = try await network.loginURL(); preconditionFailure("Expected approval requirement") }
        catch TailnetError.approvalRequired { }
        precondition(Probe.requests == 0)
        await network.close()

        Probe.configureLogin()
        let cancelled = Task { try await network.loginURL() }
        while Probe.requests == 0 { await Task.yield() }
        cancelled.cancel()
        do { _ = try await cancelled.value; preconditionFailure("Expected cancellation") }
        catch is CancellationError { }
        await network.close()

        Probe.configureLogin()
        let stale = Task { try await network.loginURL() }
        while Probe.requests == 0 { await Task.yield() }
        await network.close()
        Probe.configureLogin(state: "Running")
        try await network.start()
        do { _ = try await stale.value; preconditionFailure("Old login must not consume replacement node status") }
        catch is CancellationError { }
        await network.close()
        print("PASS: delayed login, URL reuse, timeout, existing login, machine approval, cancellation and replaced node")
    }

    @MainActor private static func verifyProxySettings(_ network: EmbeddedTailnet, directory: URL) async throws {
        Probe.configureLogin(state: "Running")
        try await network.start()
        let oldNode = network.node
        let name = try String(contentsOf: directory.appendingPathComponent("node-name"), encoding: .utf8)
        let policy = TailnetProxySettings(mode: .manual, address: " http://127.0.0.1:7890/ ")
        try await network.updateProxy(policy)
        precondition(network.node == nil)
        try await network.start()
        precondition(network.node !== oldNode)
        let restoredName = try String(contentsOf: directory.appendingPathComponent("node-name"), encoding: .utf8)
        let restoredPolicy = try TailnetProxySettings.read(from: directory)
        precondition(restoredName == name)
        precondition(restoredPolicy.address == "http://127.0.0.1:7890")
        let currentNode = network.node
        do {
            try await network.updateProxy(TailnetProxySettings(mode: .manual, address: "http://secret@proxy:80"))
            preconditionFailure("Invalid proxy must not replace working configuration")
        } catch TailnetProxySettings.ValidationError.invalidAddress {}
        precondition(network.node === currentNode)
        try await network.updateProxy(TailnetProxySettings())
        try await network.start()
        precondition(network.proxySettings.mode == .auto)
        await network.close()
        try Data("broken".utf8).write(to: directory.appendingPathComponent("connection-proxy.json"))
        let corrupt = EmbeddedTailnet(directory: directory, device: "fixture")
        precondition(corrupt.proxySettingsError != nil)
        do { try await corrupt.start(); preconditionFailure("Corrupt settings must not silently select direct") }
        catch TailnetError.unavailable {}
        try await corrupt.updateProxy(TailnetProxySettings())
        try await corrupt.start(); await corrupt.close()
        print("PASS: proxy persistence, validation, node-only restart, identity retention and corrupt-setting recovery")
    }

    @MainActor private static func verifyRebuildRateLimit(directory: URL) async throws {
        Probe.useHealthyProxy(true)
        Probe.configureState("Running")
        let bounded = EmbeddedTailnet(directory: directory.appendingPathComponent("bounded"), device: "fixture")
        _ = try await bounded.connectedSession()
        await bounded.restartForRecovery()
        let afterRestart = try await bounded.connectedSession()
        let nodeCount = Probe.counts.0
        await bounded.restartForRecovery()
        let afterRejectedRestart = try await bounded.connectedSession()
        precondition(afterRestart === afterRejectedRestart && Probe.counts.0 == nodeCount,
                     "Repeated repair requests must share a node rebuild budget")
        bounded.suspendSessions()
        bounded.sessionProtocolClasses = [PolicyFailureProtocol.self]
        _ = try await bounded.connectedSession()
        precondition(Probe.counts.0 == nodeCount, "ATS rejection must not mark the node for reconstruction")
        bounded.sessionProtocolClasses = nil
        await bounded.close()
        print("PASS: rebuild rate limit and policy failures preserve the node")
    }

    @MainActor private static func verifyZombieRecoverySuite() async throws {
        // Regression 1: Zombie "Stopped" node after background wakeup with healthy localapi proxy
        // must re-invoke node.up() and recover in-place without trapping connectedSession forever.
        let recoveryDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: recoveryDir) }
        let zombieNet = EmbeddedTailnet(directory: recoveryDir, device: "fixture")
        zombieNet.startupTimeout = .milliseconds(350)
        zombieNet.peerMapTimeout = .milliseconds(300)
        defer { zombieNet.sessionProtocolClasses = nil }
        try await verifyZombieAndPeerMapRecovery(zombieNet)
        let endpoint = URL(string: "http://100.118.16.18:8767")!
        let transport = try await verifyPeerWarmupAndTransportLanes(zombieNet, recoveryDir: recoveryDir, endpoint: endpoint)
        try await verifyDirectBridgeAndATSRecovery(zombieNet, transport: transport, endpoint: endpoint)
        try await verifyInteractiveTimeoutAndProbeEscalation(zombieNet, transport: transport, endpoint: endpoint)
        await zombieNet.close()
    }

    @MainActor private static func verifyZombieAndPeerMapRecovery(_ zombieNet: EmbeddedTailnet) async throws {
        Probe.useHealthyProxy(true)
        Probe.configureState("Running", resumeOnUp: false, peers: ["100.118.16.18"])
        _ = try await zombieNet.connectedSession(peer: "100.118.16.18")
        let createdBeforeZombie = Probe.counts.0
        let upsBeforeZombie = Probe.ups
        zombieNet.suspendSessions()
        Probe.configureState("Stopped", resumeOnUp: true, peers: ["100.118.16.18"])
        zombieNet.prepareForForeground()
        let recoveredFromStopped = try await zombieNet.connectedSession(peer: "100.118.16.18")
        precondition(zombieNet.state == "Running", "Stopped node must re-up to Running")
        precondition(Probe.ups > upsBeforeZombie, "Stopped node must re-run up()")
        precondition(Probe.counts.0 == createdBeforeZombie, "Recoverable Stopped node re-ups in place")
        _ = recoveredFromStopped

        // Regression 2: A wedged node stuck in "Stopped" past startupTimeout marks needsRestart
        // so the immediate next retry recycles the node instead of looping forever.
        zombieNet.suspendSessions()
        Probe.configureState("Stopped", resumeOnUp: false, peers: ["100.118.16.18"])
        zombieNet.prepareForForeground()
        do {
            _ = try await zombieNet.connectedSession(peer: "100.118.16.18")
            preconditionFailure("Expected timeout while node refuses to leave Stopped")
        } catch let error as URLError where error.code == .notConnectedToInternet {}
        Probe.configureState("Running", resumeOnUp: true, peers: ["100.118.16.18"])
        _ = try await zombieNet.connectedSession(peer: "100.118.16.18")
        precondition(Probe.counts.0 == createdBeforeZombie + 1, "Wedged Stopped node must recycle on next attempt")

        // An unmapped peer cannot be dialed. Its return must reuse the healthy node and existing chat pool.
        Probe.setMappedPeers([])
        zombieNet.prepareForForeground()
        let delayedPeerTask = Task {
            try await Task.sleep(for: .milliseconds(80))
            Probe.setMappedPeers(["100.118.16.18"])
        }
        _ = try await zombieNet.connectedSession(peer: "100.118.16.18")
        try await delayedPeerTask.value
        Probe.setMappedPeers([])
        zombieNet.prepareForForeground()
        let beforePeerTimeoutNodes = Probe.counts.0
        let originalChat = try await zombieNet.connectedSession(lane: .interactive)
        for _ in 0..<3 {
            do {
                _ = try await zombieNet.connectedSession(peer: "100.118.16.18")
                preconditionFailure("Expected peer map timeout")
            } catch let error as URLError where error.code == .notConnectedToInternet {}
        }
        Probe.setMappedPeers(["100.118.16.18"])
        let resumedChat = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        precondition(resumedChat === originalChat && Probe.counts.0 == beforePeerTimeoutNodes,
                     "Waiting for the Mac to reappear must preserve the healthy node and chat pool")

        // Independent failures can accumulate while the Mac is offline, even though LocalAPI still works.
        var failedPool = try await zombieNet.connectedSession(peer: "100.118.16.18")
        for _ in 0..<8 {
            zombieNet.failedRequest(URLError(.timedOut), session: failedPool)
            let replacement = try await zombieNet.connectedSession(peer: "100.118.16.18")
            precondition(replacement !== failedPool, "A failed pool should be renewed")
            failedPool = replacement
        }
        let chatAfterFailures = try await zombieNet.connectedSession(lane: .interactive)
        precondition(chatAfterFailures === originalChat && Probe.counts.0 == beforePeerTimeoutNodes,
                     "Repeated remote timeouts must not restart a healthy local node")
    }

    @MainActor private static func verifyPeerWarmupAndTransportLanes(
        _ zombieNet: EmbeddedTailnet,
        recoveryDir: URL,
        endpoint: URL
    ) async throws -> EmbeddedTailnetTransport {
        // Regression 5: Peer warmup triggers disco + TSMP LocalAPI pings and retries cold TSMP once.
        let proxyAddr = ProcessInfo.processInfo.environment["MOMO_TEST_PROXY"]!
        zombieNet.suspendSessions()
        _ = try await URLSession.shared.data(from: URL(string: "http://\(proxyAddr)/reset-pings?fail_first_tsmp=1")!)
        zombieNet.sessionProtocolClasses = [TransientPeerProtocol.self]
        TransientPeerProtocol.reset(failures: 0)
        let session = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        let reply = try await TailnetChunkStream.read(URLRequest(url: endpoint), session: session, network: zombieNet, limit: 1024)
        precondition(reply.status == 200)
        precondition(TransientPeerProtocol.lastLane == "interactive", "Interactive pool must route over interactive h2c lane")
        func pings() async throws -> [String: Int] {
            let (data, _) = try await URLSession.shared.data(from: URL(string: "http://\(proxyAddr)/pings")!)
            return try JSONDecoder().decode([String: Int].self, from: data)
        }
        // The fixture holds TSMP until real chat has completed.
        let pending = try await pings()
        precondition(pending["expired"] == 0, "Real HTTP waited for peer discovery")
        _ = try await URLSession.shared.data(from: URL(string: "http://\(proxyAddr)/release-pings")!)
        let pingDeadline = ContinuousClock.now.advanced(by: .seconds(3))
        var pingPayload = try await pings()
        while pingPayload["tsmp"] != 2, ContinuousClock.now < pingDeadline {
            try await Task.sleep(for: .milliseconds(20))
            pingPayload = try await pings()
        }
        let tsmpCount = pingPayload["tsmp"] ?? 0
        let discoCount = pingPayload["disco"] ?? 0
        precondition(tsmpCount == 2 && discoCount >= 1, "Cold peer warmup must run disco and retry TSMP once on initial error")
        _ = try await zombieNet.connectedSession(peer: "100.118.16.18")
        let (cachedPingRaw, _) = try await URLSession.shared.data(from: URL(string: "http://\(proxyAddr)/pings")!)
        let cachedPingPayload = try JSONSerialization.jsonObject(with: cachedPingRaw) as! [String: Any]
        precondition((cachedPingPayload["tsmp"] as? Int) == 2, "Steady-state session reuse must not re-ping")

        // Regression 6: EmbeddedTailnetTransport transparently retries safe pre-header socket failures (-1000 badURL) once.
        zombieNet.suspendSessions()
        let transport = EmbeddedTailnetTransport(network: zombieNet, endpoint: endpoint)
        TransientPeerProtocol.reset(failures: 1)
        var getReq = URLRequest(url: endpoint.appendingPathComponent("momo/v1/conversation/works"))
        getReq.httpMethod = "GET"
        let getStream = try await transport.open(getReq)!
        var body = Data()
        for try await chunk in getStream.chunks { body.append(chunk) }
        precondition(getStream.status == 200 && TransientPeerProtocol.attempts == 2,
                     "GET must transparently recover from one pre-header failure")
        precondition(TransientPeerProtocol.lastLane == "interactive", "Lightweight UI/conversation GET must route over interactive h2c lane")
        zombieNet.diagnostics.recordChat("fixture", state: .retrying, error: URLError(.badURL), retryAt: nil)
        zombieNet.diagnostics.flush()
        let incidentLog = try Data(contentsOf: recoveryDir.appendingPathComponent("network-timing.json"))
        let end = try JSONSerialization.jsonObject(with: incidentLog) as! [String: Any]
        let link = end["link"] as! [[String: Any]]
        for (stage, outcome) in [("localProxy", "reachable"), ("peerMap", "timed-out"),
                                 ("peerMap", "mapped"), ("TSMP", "peer-error"), ("TSMP", "reachable")] {
            precondition(link.contains { $0["stage"] as? String == stage && $0["outcome"] as? String == outcome })
        }
        let attempts = (end["requests"] as! [[String: Any]]).filter { $0["category"] as? String == "work-overview" }
        let ids = attempts.filter { $0["event"] as? String == "start" }.compactMap { $0["attempt"] as? String }
        precondition(ids.count == 2 && Set(ids).count == 2)
        precondition(attempts.filter { $0["event"] as? String == "start" }.allSatisfy { $0["lane"] as? String == "interactive" })
        precondition(attempts.contains { $0["event"] as? String == "failure" && $0["attempt"] as? String == ids[0] })
        precondition(attempts.contains { $0["status"] as? Int == 200 && $0["attempt"] as? String == ids[1] })
        print("PASS: missing peer, LocalAPI, ping failure/recovery, distinct HTTP attempts and headers persisted")

        TransientPeerProtocol.reset(failures: 1)
        var unsafePost = URLRequest(url: endpoint.appendingPathComponent("momo/v1/custom"))
        unsafePost.httpMethod = "POST"
        unsafePost.httpBody = Data("{}".utf8)
        do {
            _ = try await transport.open(unsafePost)
            preconditionFailure("Non-idempotent POST without Idempotency-Key must not auto-retry")
        } catch let error as URLError where error.code == .badURL {}
        precondition(TransientPeerProtocol.attempts == 1, "Non-idempotent POST attempted only once")

        // Large idempotent audio upload: MUST still transparently retry fast pre-header dial failure,
        // but MUST NOT blindly repeat a slow .timedOut 3x inside transport (let caller downshift batch size).
        TransientPeerProtocol.reset(failures: 1, code: .badURL)
        var largeAudioPost = URLRequest(url: endpoint.appendingPathComponent("context/v1/audio/chunks/batch"))
        largeAudioPost.httpMethod = "POST"
        largeAudioPost.setValue("batch-test-key", forHTTPHeaderField: "Idempotency-Key")
        largeAudioPost.httpBody = Data(repeating: 0x41, count: 128 * 1024)
        let audioRecovered = try await transport.open(largeAudioPost)!
        for try await _ in audioRecovered.chunks {}
        precondition(audioRecovered.status == 200 && TransientPeerProtocol.attempts == 2,
                     "Large idempotent audio upload must still recover from fast pre-header cutoff")
        precondition(TransientPeerProtocol.lastLane == "bulk", "Audio chunk batch upload must route over bulk h2c lane")

        for (path, lane) in [
            ("momo/v1/conversation/subscribe", "events"), ("v1/runs/fixture/events", "events"),
            ("momo/v1/conversation/messages", "interactive"), ("context/v1/audio/clip", "playback"),
            ("context/v1/audio/stream", "playback"), ("context/v1/life-illustrations/manifest", "stickers"),
            ("context/v1/life-illustrations/assets/sample", "stickers"), ("context/v1/audio/chunks/batch-status", "bulk"),
            ("desktop/v1/frame", "desktop-media"), ("desktop/v1/status", "desktop-control")
        ] {
            TransientPeerProtocol.reset(failures: 0)
            var request = URLRequest(url: endpoint.appendingPathComponent(path))
            request.networkServiceType = .responsiveData
            let stream = try await transport.open(request)!
            for try await _ in stream.chunks {}
            precondition(TransientPeerProtocol.lastLane == lane, "Wrong bridge lane for \(path)")
        }
        let eventsPool = try await zombieNet.connectedSession(lane: .events)
        let playbackPool = try await zombieNet.connectedSession(lane: .playback)
        let stickerPool = try await zombieNet.connectedSession(lane: .stickers)
        zombieNet.failedRequest(URLError(.timedOut), session: stickerPool)
        let sameEvents = try await zombieNet.connectedSession(lane: .events)
        let samePlayback = try await zombieNet.connectedSession(lane: .playback)
        let newStickers = try await zombieNet.connectedSession(lane: .stickers)
        precondition(sameEvents === eventsPool && samePlayback === playbackPool && newStickers !== stickerPool)

        // Verify bulk pool failure isolates from live interactive lane: rotating bulk must NOT wake/rebind magicsock!
        let liveInteractiveBeforeBulkReset = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        let bulkBeforeReset = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .bulk)
        Probe.resetWakes()
        zombieNet.failedRequest(URLError(.networkConnectionLost), session: bulkBeforeReset)
        let liveInteractiveAfterBulkReset = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        let bulkAfterReset = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .bulk)
        precondition(liveInteractiveAfterBulkReset === liveInteractiveBeforeBulkReset,
                     "Bulk upload reset must never invalidate the healthy interactive pool")
        precondition(bulkAfterReset !== bulkBeforeReset,
                     "Bulk upload reset must rotate the bulk pool")
        precondition(Probe.wakes.isEmpty,
                     "Bulk upload reset while interactive lane is live must NOT trigger magicsock wake/rebind")

        for code in [URLError.Code.timedOut, .networkConnectionLost] {
            TransientPeerProtocol.reset(failures: 3, code: code)
            do {
                _ = try await transport.open(largeAudioPost)
                preconditionFailure("An interrupted large upload must return control to the queue")
            } catch let error as URLError where error.code == code {}
            precondition(TransientPeerProtocol.attempts == 1)
        }
        return transport
    }

    @MainActor private static func verifyDirectBridgeAndATSRecovery(
        _ zombieNet: EmbeddedTailnet,
        transport: EmbeddedTailnetTransport,
        endpoint: URL
    ) async throws {
        // Regression 7: Direct 127.0.0.1 client bridge uses connectionProxyDictionary == [:] and
        // proxyConfigurations == [] (completely immune to system VPN/PAC proxies and ATS -1022),
        // and any synthetic -1022 still renews the pool cleanly and remaps to transient TailnetError.unavailable.
        let nodesBeforeATS = Probe.counts.0
        let poisonedCandidate = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .context)
        precondition(poisonedCandidate.configuration.connectionProxyDictionary?.isEmpty == true,
                     "Direct 127.0.0.1 client bridge session must set connectionProxyDictionary = [:] to bypass system VPN/PAC proxies")
        precondition(poisonedCandidate.configuration.proxyConfigurations.isEmpty,
                     "Direct 127.0.0.1 client bridge session must not use CFNetwork SOCKS5 proxyConfigurations")
        TransientPeerProtocol.reset(failures: 1, code: .appTransportSecurityRequiresSecureConnection)
        var memReq = URLRequest(url: endpoint.appendingPathComponent("context/v1/memories"))
        memReq.httpMethod = "GET"
        let memStream = try await transport.open(memReq)!
        var memBody = Data()
        for try await chunk in memStream.chunks { memBody.append(chunk) }
        let renewedAfterATS = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .context)
        precondition(memStream.status == 200 && TransientPeerProtocol.attempts == 2,
                     "Memories GET must transparently recover from a single -1022 failure")
        precondition(TransientPeerProtocol.lastLane == "context",
                     "Memories GET must route on the context lane, isolated from chat and uploads")
        precondition(renewedAfterATS !== poisonedCandidate && Probe.counts.0 == nodesBeforeATS,
                     "-1022 must renew the URLSession pool without rebuilding the TailscaleNode")

        // Verify live CFNetwork direct loopback routing: connectedSession connects directly to
        // 127.0.0.1:<bridgePort> with X-MoMo-Local-Proxy-Auth, X-MoMo-Tailnet-Peer, and X-MoMo-Lane!
        let bridgeListener = try NWListener(using: .tcp, on: .any)
        final class BridgeCapture: @unchecked Sendable {
            let lock = NSLock()
            var received = ""
        }
        let bridgeCapture = BridgeCapture()
        bridgeListener.newConnectionHandler = { conn in
            conn.start(queue: DispatchQueue(label: "test.bridge.conn"))
            conn.receive(minimumIncompleteLength: 1, maximumLength: 4096) { data, _, _, _ in
                if let data, let text = String(data: data, encoding: .utf8) {
                    bridgeCapture.lock.withLock { bridgeCapture.received += text }
                }
                let reply = Data("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}".utf8)
                conn.send(content: reply, completion: .contentProcessed { _ in conn.cancel() })
            }
        }
        await withCheckedContinuation { (ready: CheckedContinuation<Void, Never>) in
            final class ReadyGate: @unchecked Sendable {
                let lock = NSLock()
                var resumed = false
            }
            let gate = ReadyGate()
            bridgeListener.stateUpdateHandler = { st in
                if case .ready = st {
                    let shouldResume = gate.lock.withLock {
                        defer { gate.resumed = true }
                        return !gate.resumed
                    }
                    if shouldResume { ready.resume() }
                }
            }
            bridgeListener.start(queue: DispatchQueue(label: "test.bridge"))
        }
        let bridgePort = bridgeListener.port!
        zombieNet.sessionProtocolClasses = nil
        Probe.setBridgeOverride("127.0.0.1:\(bridgePort)")
        zombieNet.failedRequest(URLError(.networkConnectionLost), session: renewedAfterATS)
        let realBridgeSession = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        precondition(realBridgeSession.configuration.connectionProxyDictionary?.isEmpty == true)
        precondition(realBridgeSession.configuration.proxyConfigurations.isEmpty)
        var liveProbeReq = URLRequest(url: endpoint.appendingPathComponent("healthz"))
        liveProbeReq.timeoutInterval = 2.0
        let liveReply = try await TailnetChunkStream.read(liveProbeReq, session: realBridgeSession, network: zombieNet, limit: 1024)
        precondition(liveReply.status == 200, "Real CFNetwork direct loopback bridge request must return 200 OK")
        bridgeListener.cancel()
        let rawHTTP = bridgeCapture.lock.withLock { bridgeCapture.received }
        precondition(rawHTTP.contains("GET /healthz HTTP/1.1"), "Bridge request must preserve path")
        precondition(rawHTTP.contains("X-MoMo-Local-Proxy-Auth: 0123456789abcdef0123456789abcdef"), "Bridge must include auth token")
        precondition(rawHTTP.contains("X-MoMo-Tailnet-Peer: 100.118.16.18:8767"), "Bridge must include validated peer header")
        precondition(rawHTTP.contains("X-MoMo-Lane: interactive"), "Interactive session must send interactive lane header")
        Probe.setBridgeOverride(nil)
        zombieNet.sessionProtocolClasses = [TransientPeerProtocol.self]
        zombieNet.failedRequest(URLError(.networkConnectionLost), session: realBridgeSession)

        TransientPeerProtocol.reset(failures: 5, code: .appTransportSecurityRequiresSecureConnection)
        do {
            _ = try await transport.open(memReq)
            preconditionFailure("Expected persistent -1022 to fail with TailnetError.unavailable")
        } catch TailnetError.unavailable {
            precondition(AgentTransportFailure.isTransient(TailnetError.unavailable),
                         "Remapped TailnetError.unavailable must be treated as transient")
        }
    }

    @MainActor private static func verifyInteractiveTimeoutAndProbeEscalation(
        _ zombieNet: EmbeddedTailnet,
        transport: EmbeddedTailnetTransport,
        endpoint: URL
    ) async throws {
        var memReq = URLRequest(url: endpoint.appendingPathComponent("context/v1/memories"))
        memReq.httpMethod = "GET"
        // Regression 8: Two cold pre-response failures recover transparently on attempt 3, and a single
        // pre-header interactive timeout must be counted ONCE (never double-counted by both
        // TailnetChunkStream.didCompleteWithError and EmbeddedTailnetTransport.openOnce).
        zombieNet.sessionProtocolClasses = [TransientPeerProtocol.self]
        let interactiveBeforeSingleTimeout = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        var nonIdempotentPost = URLRequest(url: endpoint.appendingPathComponent("momo/v1/conversation/messages"))
        nonIdempotentPost.httpMethod = "POST"
        nonIdempotentPost.httpBody = Data("{}".utf8)
        TransientPeerProtocol.reset(failures: 1, code: .timedOut)
        do {
            _ = try await transport.open(nonIdempotentPost)
            preconditionFailure("Expected single non-idempotent pre-header timeout to throw")
        } catch let error as URLError where error.code == .timedOut {}
        let interactiveAfterSingleTimeout = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        precondition(interactiveAfterSingleTimeout === interactiveBeforeSingleTimeout,
                     "Single interactive pre-header timeout must NOT be double-counted into pool rotation")
        // A second consecutive interactive timeout DOES rotate the session.
        TransientPeerProtocol.reset(failures: 1, code: .timedOut)
        do {
            _ = try await transport.open(nonIdempotentPost)
            preconditionFailure("Expected second consecutive timeout to throw")
        } catch let error as URLError where error.code == .timedOut {}
        let interactiveAfterTwoTimeouts = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        precondition(interactiveAfterTwoTimeouts !== interactiveBeforeSingleTimeout,
                     "Two consecutive interactive timeouts must rotate the interactive session")

        TransientPeerProtocol.reset(failures: 1, code: .cannotConnectToHost)
        let twoRetryStream = try await transport.open(memReq)!
        for try await _ in twoRetryStream.chunks {}
        precondition(twoRetryStream.status == 200 && TransientPeerProtocol.attempts == 2,
                     "Cold tunnel wakeup must survive transient pre-response failure via single-retry-owner policy")

        // Regression 10: Fresh probes use dedicated unpooled `probe` lane, failed lanes emit one-shot
        // `X-MoMo-Reset-Lane: 1`, repeated probe timeouts escalate to `breakDERP`, and Mac system wake breaks DERP.
        let freshProbeURLReq = URLRequest(url: endpoint.appendingPathComponent("v1/capabilities"))
        let (freshSession, freshBridged) = try await zombieNet.makeFreshProbeRequest(freshProbeURLReq)
        freshSession.invalidateAndCancel()
        precondition(freshBridged.value(forHTTPHeaderField: "X-MoMo-Lane") == "probe",
                     "Fresh probe must route on unpooled `probe` lane, never shared `interactive` pool")

        let ctxSession = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .context)
        zombieNet.failedRequest(URLError(.networkConnectionLost), session: ctxSession)
        let renewedCtx = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .context)
        let resetBridged = try zombieNet.bridgeRequest(for: memReq, using: renewedCtx)
        precondition(resetBridged.value(forHTTPHeaderField: "X-MoMo-Reset-Lane") == "1",
                     "First request after lane failure must emit X-MoMo-Reset-Lane: 1")
        let subsequentBridged = try zombieNet.bridgeRequest(for: memReq, using: renewedCtx)
        precondition(subsequentBridged.value(forHTTPHeaderField: "X-MoMo-Reset-Lane") == nil,
                     "X-MoMo-Reset-Lane must be one-shot per reset")

        Probe.resetWakes()
        zombieNet.recordProbeFailure(URLError(.timedOut), lane: .interactive)
        await zombieNet.ensureForegroundReady(peer: "100.118.16.18")
        precondition(Probe.wakes == [false], "First probe timeout wakes with rebind+restun")
        zombieNet.recordProbeFailure(URLError(.timedOut), lane: .interactive)
        await zombieNet.ensureForegroundReady(peer: "100.118.16.18")
        precondition(Probe.wakes == [false, true], "Second consecutive probe timeout must escalate to breakDERP")
        let recoveredInteractive = try await zombieNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
        zombieNet.recordSessionSuccess(recoveredInteractive)
        Probe.resetWakes()
        zombieNet.recordProbeFailure(URLError(.timedOut), lane: .interactive)
        await zombieNet.ensureForegroundReady(peer: "100.118.16.18")
        precondition(Probe.wakes == [false], "Successful session response must reset probe failure escalation")

        Probe.resetWakes()
        zombieNet.prepareForSystemWake()
        try await Task.sleep(for: .milliseconds(80))
        precondition(Probe.wakes == [true], "Host system wake must immediately break stale DERP connections")

        await zombieNet.restartForRecovery()
        _ = try await zombieNet.connectedSession(peer: "100.118.16.18")
        Probe.configureState("Stopped", resumeOnUp: false, peers: ["100.118.16.18"])
        zombieNet.prepareForForeground()
        do {
            _ = try await zombieNet.connectedSession(peer: "100.118.16.18")
            preconditionFailure("Expected startup timeout while Stopped inside cooldown")
        } catch let error as URLError where error.code == .notConnectedToInternet {}
        // Node now recovers to Running within the 60s rebuild cooldown: connectedSession MUST succeed immediately!
        Probe.configureState("Running", resumeOnUp: true, peers: ["100.118.16.18"])
        let recoveredWithinCooldown = try await zombieNet.connectedSession(peer: "100.118.16.18")
        precondition(zombieNet.state == "Running", "Node recovering within 60s cooldown must not stay bricked by needsRestart")
        _ = recoveredWithinCooldown

        // Regression 9: If the underlying TailscaleNode bridge becomes completely unrecoverable
        // (ensureClientProxy throws) INSIDE the 60s recoveryRestartInterval window, ensureForegroundReady
        // MUST immediately rebuild the dead node instead of waiting 60s!
        let nodesBeforeDeadBridge = Probe.counts.0
        let oldNodeObj = zombieNet.node
        zombieNet.localProxyRebuildInterval = .milliseconds(50)
        zombieNet.sessionProtocolClasses = nil
        Probe.setFailEnsureProxy(true)
        await zombieNet.ensureForegroundReady(peer: "100.118.16.18")
        precondition(Probe.counts.0 == nodesBeforeDeadBridge + 1 && zombieNet.node !== oldNodeObj,
                     "Unrecoverable dead node bridge must rebuild immediately even inside 60s cooldown")
        Probe.setFailEnsureProxy(false)
    }

    @MainActor static func testDirectInMemoryFFI() async throws {
        // Regression: Direct in-memory FFI transport bypasses loopback 127.0.0.1 completely,
        // never triggers loopback proxy rebuilds, supports unpooled freshProbe ("probe" lane),
        // and invokes per-lane Go resetLane on transient failure.
        let directDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directDir) }
        Probe.useHealthyProxy(false) // Even with unavailable loopback proxy, direct FFI MUST succeed!
        Probe.configureState("Running", peers: ["100.118.16.18"])
        Probe.resetDirectStats(failNext: 1, error: URLError(.networkConnectionLost))
        let directNet = EmbeddedTailnet(directory: directDir, device: "fixture")
        precondition(directNet.usesDirectInMemoryStream, "Production mode (no URLProtocol) must use direct in-memory FFI")
        let directTransport = EmbeddedTailnetTransport(
            network: directNet,
            endpoint: URL(string: "http://100.118.16.18:8767")!
        )
        var directReq = URLRequest(url: URL(string: "http://100.118.16.18:8767/v1/capabilities")!)
        directReq.httpMethod = "GET"
        guard let directStream = try await directTransport.open(directReq) else {
            preconditionFailure("Expected EmbeddedTailnetTransport to handle tailnet host over direct FFI")
        }
        precondition(directStream.status == 200)
        var directBody = Data()
        for try await chunk in directStream.chunks { directBody.append(chunk) }
        precondition(String(decoding: directBody, as: UTF8.self).contains("\"direct\":true"))
        let opens = Probe.directOpens
        precondition(opens.count == 2 && opens[0].lane == "interactive" && !opens[0].resetLane && opens[1].resetLane,
                     "Expected first attempt on interactive lane and automatic retry with resetLane=true; got \(opens)")
        precondition(Probe.recordedLaneResets.isEmpty,
                     "failedDirectRequest must rely on one-shot resetLane instead of launching a racing async resetLane")
        // Verify transient TailscaleError maps to transient TailnetError.unavailable (CONN-03).
        Probe.resetDirectStats(failNext: 3, error: TailscaleError.badInterfaceHandle)
        do {
            _ = try await directTransport.open(directReq)
            preconditionFailure("Expected TailscaleError.badInterfaceHandle to fail")
        } catch let error as TailnetError {
            precondition(error == .unavailable && AgentTransportFailure.isTransient(error),
                         "Transient TailscaleError must map to transient TailnetError.unavailable")
        }
        Probe.resetDirectStats(failNext: 0)
        // Verify statusJSON failure inside checkProxyIfNeeded does NOT mark localProxyDead and bypass cooldown (P1-4).
        await directNet.restartForRecovery()
        try await directNet.start()
        let nodesBeforeStatusFail = Probe.counts.0
        Probe.setFailStatusJSON(true)
        await directNet.ensureForegroundReady(peer: "100.118.16.18")
        precondition(Probe.counts.0 == nodesBeforeStatusFail,
                     "statusJSON failure must NOT bypass recovery cooldown via localProxyDead")
        Probe.setFailStatusJSON(false)
        // Verify checkProxyIfNeeded drains escalated breakDERP wake arriving while a soft wake is in flight (CONN-06).
        Probe.resetWakes()
        Probe.setWakeDelay(.milliseconds(60))
        let softWake = Task { _ = await directNet.ensureForegroundReady(peer: "100.118.16.18") }
        try await Task.sleep(for: .milliseconds(15))
        directNet.prepareForSystemWake()
        await softWake.value
        try await Task.sleep(for: .milliseconds(120))
        Probe.setWakeDelay(nil)
        precondition(Probe.wakes.contains(true),
                     "Escalated breakDERP wake arriving during an in-flight soft wake must not be dropped; got \(Probe.wakes)")
        // Verify freshProbe routes to unpooled "probe" lane.
        let freshStream = try await directNet.openDirectByteStream(directReq, lane: .interactive, freshProbe: true, timeoutMs: 3_000)
        precondition(freshStream.status == 200)
        freshStream.cancel()
        precondition(Probe.directOpens.last?.lane == "probe", "freshProbe must use unpooled 'probe' lane")
        // Verify probing the node's own Tailscale IP (100.64.0.1, NOT in mappedPeers) skips peerMap cleanly!
        var selfReq = URLRequest(url: URL(string: "http://100.64.0.1:8767/pair/identity")!)
        selfReq.httpMethod = "GET"
        let selfStream = try await directNet.openDirectByteStream(selfReq, lane: .interactive, freshProbe: true, timeoutMs: 2_000)
        precondition(selfStream.status == 200)
        selfStream.cancel()
        // Verify recordProbeFailure queues one-shot resetLane (zero racing async reset), and
        // async rotatePoolsForSilentSocket awaits resetLane("*") before returning (REM-P1-2).
        Probe.resetDirectStats(failNext: 0)
        directNet.recordProbeFailure(URLError(.timedOut), lane: .interactive)
        precondition(Probe.recordedLaneResets.isEmpty, "recordProbeFailure must not fire an unawaited racing resetLane")
        let afterProbeFailStream = try await directNet.openDirectByteStream(directReq, lane: .interactive)
        afterProbeFailStream.cancel()
        precondition(Probe.directOpens.last?.resetLane == true, "Next dial after recordProbeFailure must carry resetLane=true")
        await directNet.rotatePoolsForSilentSocket(peer: "100.118.16.18")
        precondition(Probe.recordedLaneResets.contains("*"), "rotatePoolsForSilentSocket must await node.resetLane(nil) before returning")
        // Verify REM-P1-3: cancelled caller waiting on checkProxyIfNeeded returns promptly without blocking on slow wake().
        Probe.setWakeDelay(.milliseconds(400))
        directNet.prepareForSystemWake()
        try await Task.sleep(for: .milliseconds(20))
        let cancelStart = ContinuousClock.now
        let cancelledCaller = Task { _ = await directNet.ensureForegroundReady(peer: "100.118.16.18") }
        try await Task.sleep(for: .milliseconds(25))
        cancelledCaller.cancel()
        await cancelledCaller.value
        let cancelElapsed = cancelStart.duration(to: .now)
        precondition(cancelElapsed < .milliseconds(200), "Cancelled caller must return promptly from checkProxyIfNeeded; took \(cancelElapsed)")
        Probe.setWakeDelay(nil)
        // Verify long foreground suspension recovery breaks half-open DERP (which resets all Go h2c lanes
        // atomically via bridge.resetUpstream()) without arming a redundant racing resetLane=true on the dial,
        // while a short (breakDERP: false) wake after suspendSessions still carries one-shot resetLane=true.
        Probe.resetWakes()
        Probe.resetDirectStats(failNext: 0)
        directNet.suspendSessions()
        await directNet.ensureForegroundReady(peer: "100.118.16.18", breakDERP: true)
        precondition(Probe.wakes.contains(true), "Long suspension ensureForegroundReady(breakDERP: true) must break half-open DERP")
        let afterLongSuspendStream = try await directNet.openDirectByteStream(directReq, lane: .interactive)
        afterLongSuspendStream.cancel()
        precondition(Probe.directOpens.last?.resetLane == false,
                     "node.wake(breakDERP: true) already resets Go h2c lanes atomically; dial must not pass racing resetLane=true")
        Probe.resetWakes()
        Probe.resetDirectStats(failNext: 0)
        directNet.suspendSessions()
        await directNet.ensureForegroundReady(peer: "100.118.16.18", breakDERP: false)
        precondition(Probe.wakes == [false], "Short suspension ensureForegroundReady(breakDERP: false) must rebind+restun without breaking DERP")
        let afterShortSuspendStream = try await directNet.openDirectByteStream(directReq, lane: .interactive)
        afterShortSuspendStream.cancel()
        precondition(Probe.directOpens.last?.resetLane == true,
                     "First direct dial after suspendSessions + breakDERP=false must reset stale Go h2c lane")
        // Verify uncancelled internal CancellationError from Go FFI remaps to networkConnectionLost and resets lane.
        Probe.resetDirectStats(failNext: 1, error: CancellationError())
        do {
            _ = try await directNet.openDirectByteStream(directReq, lane: .interactive)
            preconditionFailure("Expected internal CancellationError to throw remapped URLError(.networkConnectionLost)")
        } catch let error as URLError where error.code == .networkConnectionLost {
        }
        let postInternalCancelStream = try await directNet.openDirectByteStream(directReq, lane: .interactive)
        postInternalCancelStream.cancel()
        precondition(Probe.directOpens.last?.resetLane == true,
                     "Uncancelled internal CancellationError must arm resetLane on next dial")
        try await verifyCoalescedReadinessPolling(directNet)
        try await verifyHomeDERPBrownoutRecovery(directNet)
        verifyLargeChatAttachmentLaneIsolation()
        try await verifyGoCrashLogSanitizationAndHarvest()
        try await verifyNotificationTapWakeCoalescing()
        try await verifyNotificationTapConcurrentLaneReset()
        await directNet.close()
        Probe.useHealthyProxy(true)
    }

    @MainActor private static func verifyCoalescedReadinessPolling(_ directNet: EmbeddedTailnet) async throws {
        // Verify single-flight readiness polling coalesces concurrent pre-connection callers
        // into one shared statusJSON() loop instead of N independent 200ms storms.
        Probe.useHealthyProxy(true)
        Probe.setMappedPeers([])
        directNet.suspendSessions()
        try await directNet.start()
        Probe.resetStatusCalls()
        let revealPeerTask = Task {
            try await Task.sleep(for: .milliseconds(260))
            Probe.setMappedPeers(["100.118.16.18"])
        }
        let waiters = (0..<5).map { _ in
            Task { @MainActor in
                _ = try await directNet.connectedSession(peer: "100.118.16.18", lane: .interactive)
            }
        }
        for waiter in waiters {
            try await waiter.value
        }
        try await revealPeerTask.value
        let coalescedCalls = Probe.statusCalls
        precondition(coalescedCalls <= 5, "5 concurrent peerMap waiters must share one readiness poller; got \(coalescedCalls) statusJSON calls")
        print("PASS: concurrent peerMap readiness polling coalesced (\(coalescedCalls) statusJSON calls for 5 waiters)")
    }

    @MainActor private static func verifyHomeDERPBrownoutRecovery(_ directNet: EmbeddedTailnet) async throws {
        // 1. Pure state machine tests: transient single failure, partial brownout one-shot + no-thrash,
        //    recovery re-arm, offline suppression, and whole-region backoff.
        let t0 = ContinuousClock.now
        var policy = HomeDERPHealthPolicy(
            consecutiveFailureThreshold: 2,
            partialWakeCooldown: .seconds(90),
            wholeRegionBackoff: [.seconds(90), .seconds(300)]
        )
        let e1 = policy.recordProbe(
            region: "hkg",
            hostReachability: ["derp20b.tailscale.com": true, "derp20c.tailscale.com": false],
            hasExternalConnectivity: true,
            now: t0
        )
        precondition(!e1.shouldWakeBreakDERP, "Single transient DERP timeout must not trigger wake")
        let e2 = policy.recordProbe(
            region: "hkg",
            hostReachability: ["derp20b.tailscale.com": true, "derp20c.tailscale.com": false],
            hasExternalConnectivity: true,
            now: t0.advanced(by: .seconds(45))
        )
        precondition(e2.shouldWakeBreakDERP && e2.reason == "partial-brownout" && e2.failedHosts == ["derp20c.tailscale.com"],
                     "Two consecutive failures on derp20c must trigger partial-brownout wake; got \(e2)")
        let e3 = policy.recordProbe(
            region: "hkg",
            hostReachability: ["derp20b.tailscale.com": true, "derp20c.tailscale.com": false],
            hasExternalConnectivity: true,
            now: t0.advanced(by: .seconds(200))
        )
        precondition(!e3.shouldWakeBreakDERP && e3.reason == "already-handled",
                     "Already-handled degraded node must not thrash breakDERP; got \(e3)")
        // Recovery clears handled state so a later brownout triggers recovery again.
        let e4 = policy.recordProbe(
            region: "hkg",
            hostReachability: ["derp20b.tailscale.com": true, "derp20c.tailscale.com": true],
            hasExternalConnectivity: true,
            now: t0.advanced(by: .seconds(250))
        )
        precondition(!e4.shouldWakeBreakDERP && e4.reason == "healthy")
        _ = policy.recordProbe(
            region: "hkg",
            hostReachability: ["derp20b.tailscale.com": true, "derp20c.tailscale.com": false],
            hasExternalConnectivity: true,
            now: t0.advanced(by: .seconds(300))
        )
        let e6 = policy.recordProbe(
            region: "hkg",
            hostReachability: ["derp20b.tailscale.com": true, "derp20c.tailscale.com": false],
            hasExternalConnectivity: true,
            now: t0.advanced(by: .seconds(345))
        )
        precondition(e6.shouldWakeBreakDERP && e6.reason == "partial-brownout",
                     "Recovered host degrading again must trigger fresh recovery")
        // Whole-region outage while completely offline must never thrash.
        var offlinePolicy = HomeDERPHealthPolicy()
        _ = offlinePolicy.recordProbe(region: "hkg", hostReachability: ["derp20b.tailscale.com": false, "derp20c.tailscale.com": false], hasExternalConnectivity: false, now: t0)
        let off2 = offlinePolicy.recordProbe(region: "hkg", hostReachability: ["derp20b.tailscale.com": false, "derp20c.tailscale.com": false], hasExternalConnectivity: false, now: t0.advanced(by: .seconds(45)))
        precondition(!off2.shouldWakeBreakDERP && off2.reason == "offline")
        // Same whole-region direct outage WITH system proxy / external connectivity MUST trigger region-outage wake.
        let onlineOutage = offlinePolicy.recordProbe(region: "hkg", hostReachability: ["derp20b.tailscale.com": false, "derp20c.tailscale.com": false], hasExternalConnectivity: true, now: t0.advanced(by: .seconds(90)))
        precondition(onlineOutage.shouldWakeBreakDERP && onlineOutage.reason == "region-outage")
        let cooledDown = offlinePolicy.recordProbe(region: "hkg", hostReachability: ["derp20b.tailscale.com": false, "derp20c.tailscale.com": false], hasExternalConnectivity: true, now: t0.advanced(by: .seconds(120)))
        precondition(!cooledDown.shouldWakeBreakDERP && cooledDown.reason == "cooldown")

        // 2. Live EmbeddedTailnet integration: Self.Relay="hkg", Health=[], derp20c silent brownout.
        //    Also assert .auto mode does NOT force bypassProxy=true (preventing false brownouts on HTTP/PAC proxies).
        Probe.configureState("Running", peers: [])
        Probe.setSelfRelay("hkg")
        defer { Probe.setSelfRelay(nil) }
        directNet.enableHomeDERPMonitor = false
        directNet.homeDERPMapLoader = { ["hkg": ["derp20b.tailscale.com", "derp20c.tailscale.com"]] }
        final class BypassRecorder: @unchecked Sendable {
            private let lock = NSLock()
            private var values: [Bool] = []
            func record(_ v: Bool) { lock.withLock { values.append(v) } }
            var snapshot: [Bool] { lock.withLock { values } }
        }
        let bypassRecorder = BypassRecorder()
        directNet.homeDERPHostProber = { host, bypass in
            bypassRecorder.record(bypass)
            return host != "derp20c.tailscale.com"
        }
        await directNet.refreshStatus()
        Probe.resetWakes()
        await directNet.checkHomeDERPHealthOnce()
        precondition(bypassRecorder.snapshot.allSatisfy { $0 == false },
                     ".auto mode must probe DERP via effective OS proxy/TUN stack (bypassProxy == false), got \(bypassRecorder.snapshot)")
        precondition(Probe.wakes.isEmpty, "1st failed Home DERP probe must not break DERP")
        await directNet.checkHomeDERPHealthOnce()
        precondition(Probe.wakes == [true], "2nd consecutive Home DERP brownout probe must call wake(breakDERP: true); got \(Probe.wakes)")
        await directNet.checkHomeDERPHealthOnce()
        precondition(Probe.wakes == [true], "3rd probe on already-handled brownout must not thrash wake(breakDERP: true); got \(Probe.wakes)")

        // 3. NetworkPathChangeEvaluator: VPN/TUN toggles trigger reset while Wi-Fi Assist cellular churn does not.
        let assist = NetworkPathChangeEvaluator.evaluate(
            previousSignature: "satisfied:wifi:en0",
            previousPrimary: "wifi",
            previousVPNInterfaces: [],
            signature: "satisfied:cellular:pdp_ip0,wifi:en0",
            primaryInterface: "wifi",
            vpnInterfaces: [],
            satisfied: true
        )
        precondition(assist.signatureChanged && !assist.shouldBreakDERPAndReset,
                     "Secondary cellular toggle alongside active Wi-Fi must not break DERP")
        let tunEnabled = NetworkPathChangeEvaluator.evaluate(
            previousSignature: "satisfied:wifi:en0",
            previousPrimary: "wifi",
            previousVPNInterfaces: [],
            signature: "satisfied:other:utun1500,wifi:en0",
            primaryInterface: "wifi",
            vpnInterfaces: ["utun1500"],
            satisfied: true
        )
        precondition(tunEnabled.vpnChanged && tunEnabled.shouldBreakDERPAndReset,
                     "Enabling Clash/Surge/Shadowrocket TUN (utun) must trigger DERP/cache reset")
        let tunDisabled = NetworkPathChangeEvaluator.evaluate(
            previousSignature: "satisfied:other:utun1500,wifi:en0",
            previousPrimary: "wifi",
            previousVPNInterfaces: ["utun1500"],
            signature: "satisfied:wifi:en0",
            primaryInterface: "wifi",
            vpnInterfaces: [],
            satisfied: true
        )
        precondition(tunDisabled.vpnChanged && tunDisabled.shouldBreakDERPAndReset,
                     "Disabling TUN (utun) must trigger DERP/cache reset")

        // 4. Startup NoState coordination-server stall surfaces controlPlaneWarning & wakes node.
        Probe.configureState("NoState", peers: [], health: ["cannot connect to coordination server", "not logged in"])
        Probe.resetWakes()
        await directNet.refreshStatus()
        await directNet.refreshStatus()
        await directNet.refreshStatus()
        try? await Task.sleep(for: .milliseconds(50))
        precondition(!directNet.controlPlaneHealthy && directNet.controlPlaneWarning != nil,
                     "Prolonged NoState coordination-server stall must mark controlPlaneHealthy=false")
        precondition(Probe.wakes.contains(true),
                     "Prolonged NoState coordination-server stall must trigger wake(breakDERP: true); got \(Probe.wakes)")
        Probe.configureState("NeedsLogin", peers: [], health: ["not logged in"])
        await directNet.refreshStatus()
        precondition(directNet.controlPlaneHealthy && directNet.controlPlaneWarning == nil,
                     "Clean NeedsLogin must clear control-plane warning")
        Probe.configureState("Running", peers: [], health: [])
        await directNet.refreshStatus()

        print("PASS: Mac Home DERP silent brownout, VPN/TUN path-change detection, and NoState stall self-healing verified")
    }

    @MainActor private static func verifyLargeChatAttachmentLaneIsolation() {
        // 5. Verify large photo/file chat POSTs isolate onto `.attachments` while plain text stays `.interactive`.
        let msgURL = URL(string: "http://100.118.16.18:8767/momo/v1/conversation/messages")!
        var smallChat = URLRequest(url: msgURL)
        smallChat.httpMethod = "POST"
        smallChat.networkServiceType = .responsiveData
        smallChat.httpBody = Data("{\"content\":\"hi\"}".utf8)
        precondition(TailnetLane(request: smallChat, url: msgURL) == .interactive,
                     "Small plain-text chat message must stay on .interactive lane")

        var photoChat = URLRequest(url: msgURL)
        photoChat.httpMethod = "POST"
        photoChat.networkServiceType = .responsiveData
        photoChat.httpBody = Data(repeating: 0x41, count: 40 * 1024)
        precondition(TailnetLane(request: photoChat, url: msgURL) == .attachments,
                     "Large >32 KB chat message attachment must route onto dedicated .attachments lane")

        let audioURL = URL(string: "http://100.118.16.18:8767/context/v1/audio/chunks")!
        var audioPost = URLRequest(url: audioURL)
        audioPost.httpMethod = "POST"
        audioPost.httpBody = Data(repeating: 0x42, count: 64 * 1024)
        precondition(TailnetLane(request: audioPost, url: audioURL) == .bulk,
                     "Audio chunk upload must stay on .bulk lane")
        print("PASS: Large chat attachment lane isolation (.attachments vs .interactive vs .bulk) verified")
    }

    @MainActor private static func verifyGoCrashLogSanitizationAndHarvest() async throws {
        // 6. Verify Go crash log privacy sanitizer and EmbeddedTailnet startup harvest + configureCrashLog.
        let watchdogCrash = """
        panic: ipnlocal: watchdog timeout

        goroutine 42 [running]:
        tailscale.com/ipn/ipnlocal.(*LocalBackend).reportDeadlock(0x14000123400)
        \t/Users/runner/go/pkg/mod/tailscale.com@v1.104.1/ipn/ipnlocal/watchdog.go:146 +0x124
        created by time.goFunc in goroutine 17
        \t/usr/local/go/src/time/sleep.go:215 +0x38
        """
        let summary = TailnetDiagnostics.summarizeGoCrashLog(watchdogCrash)
        precondition(summary?["headline"] == "panic: ipnlocal: watchdog timeout", "Unexpected crash headline: \(String(describing: summary))")
        precondition(summary?["topFrames"] == "tailscale.com/ipn/ipnlocal.(*LocalBackend).reportDeadlock@ipnlocal/watchdog.go:146",
                     "Unexpected crash topFrames: \(String(describing: summary))")
        precondition(summary?["createdBy"] == "time.goFunc@time/sleep.go:215",
                     "Unexpected crash createdBy: \(String(describing: summary))")

        let sensitiveCrash = """
        panic: dial tcp 100.118.16.18:8767 [2001:db8::1]:443 https://secret.example/x?k=1 Bearer eyJhbGciOiJIUzI1NiJ9.secret tskey-auth-k123456-abcdef alice@example.com /Users/alice/private.txt 0x14000deadbeef

        goroutine 9 [running]:
        main.handleRequest(0x14000cafe, {0x14000beef, 0x20})
        \t/Users/alice/secret_main.go:42 +0x10
        """
        let redacted = TailnetDiagnostics.summarizeGoCrashLog(sensitiveCrash)
        let redactedAll = (redacted ?? [:]).values.joined(separator: " ")
        for forbidden in ["100.118.16.18", "2001:db8::1", "secret.example", "eyJhbGciOiJIUzI1NiJ9", "tskey-auth", "alice@example.com", "alice", "0x14000deadbeef", "0x14000cafe"] {
            precondition(!redactedAll.contains(forbidden), "Go crash summary leaked sensitive token \(forbidden): \(redactedAll)")
        }
        precondition(redacted?["topFrames"] == "main.handleRequest@secret_main.go:42",
                     "Redacted frame should keep only symbol and file:line, got \(String(describing: redacted))")

        let crashDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: crashDir) }
        try FileManager.default.createDirectory(at: crashDir, withIntermediateDirectories: true)
        let crashFile = crashDir.appendingPathComponent("tailscale-go-crash.log")
        try Data(watchdogCrash.utf8).write(to: crashFile)
        Probe.resetCrashLogPaths()
        let crashNet = EmbeddedTailnet(directory: crashDir, device: "crash-fixture")
        try await crashNet.start()
        crashNet.diagnostics.flush()
        precondition(Probe.crashLogPaths.contains(crashFile.path),
                     "EmbeddedTailnet.start must configure Go crash output path before creating TailscaleNode")
        precondition(!FileManager.default.fileExists(atPath: crashFile.path),
                     "Harvested previous Go crash log must be removed to avoid duplicate reporting")
        let crashDiagData = try Data(contentsOf: crashDir.appendingPathComponent("network-timing.json"))
        let crashDiagJSON = try JSONSerialization.jsonObject(with: crashDiagData) as! [String: Any]
        let crashLinks = crashDiagJSON["link"] as! [[String: Any]]
        let goCrashEntry = crashLinks.first { ($0["stage"] as? String) == "goRuntime" && ($0["outcome"] as? String) == "previous-crash" }
        precondition(goCrashEntry != nil, "Previous Go crash summary must be persisted to TailnetDiagnostics")
        await crashNet.close()
        print("PASS: Go crash log privacy sanitization and startup harvest verified")
    }

    @MainActor private static func verifyNotificationTapWakeCoalescing() async throws {
        // 7. Verify notification-tap wake breaks half-open DERP on Pass 1, resets lanes, and coalesces
        //    with the immediately-following foreground ensureForegroundReady(breakDERP: true) without
        //    running a second destructive break-derp-conns that would tear down the snapshot stream.
        let notifDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: notifDir) }
        try FileManager.default.createDirectory(at: notifDir, withIntermediateDirectories: true)
        Probe.configureState("Running", peers: ["100.118.16.18"], health: [])
        let notifNet = EmbeddedTailnet(directory: notifDir, device: "notif-wake")
        try await notifNet.start()
        notifNet.suspendSessions()
        Probe.resetWakes()
        Probe.resetDirectStats()
        Probe.setWakeDelay(.milliseconds(120))
        notifNet.prepareForNotificationWake(peer: "100.118.16.18")
        let snapReq = URLRequest(url: URL(string: "http://100.118.16.18:8767/momo/v1/conversation/snapshot")!)
        let snapTask = Task { try await notifNet.openDirectByteStream(snapReq, lane: .interactive) }
        try await Task.sleep(for: .milliseconds(25))
        // Simulate scenePhase == .active arriving while Pass 1 (breakDERP: true) is in flight.
        let coalescedInFlight = await notifNet.ensureForegroundReady(peer: "100.118.16.18", breakDERP: true)
        let snapStream = try await snapTask.value
        snapStream.cancel()
        precondition(!coalescedInFlight, "Coalesced ensureForegroundReady must report it did not arm a fresh breakDERP wake")
        precondition(Probe.wakes == [true], "Notification wake + concurrent foreground check must coalesce into a single breakDERP=true wake; got \(Probe.wakes)")
        precondition(Probe.directOpens.count == 1 && Probe.directOpens[0].resetLane == false,
                     "node.wake(breakDERP: true) already resets Go upstream lanes via bridge.resetUpstream(), so follow-up direct open must not pass redundant resetLane=true; got \(Probe.directOpens)")
        // Immediate follow-up ensureForegroundReady within the 3s coalescing window must also avoid a duplicate breakDERP.
        let coalescedRecent = await notifNet.ensureForegroundReady(peer: "100.118.16.18", breakDERP: true)
        precondition(!coalescedRecent && Probe.wakes == [true], "Immediate follow-up ensureForegroundReady must reuse the just-completed breakDERP wake; got \(Probe.wakes)")
        // Explicit manual reconnect (`forceWake: true`) must still run a fresh breakDERP wake.
        let manualArmed = await notifNet.ensureForegroundReady(peer: "100.118.16.18", breakDERP: true, forceWake: true)
        precondition(manualArmed && Probe.wakes == [true, true], "Manual forceWake must still execute a fresh breakDERP wake; got \(Probe.wakes)")
        Probe.setWakeDelay(nil)
        await notifNet.close()
        print("PASS: Notification-tap Tailnet wake coalescing and Pass-1 breakDERP verified")
    }

    @MainActor private static func verifyNotificationTapConcurrentLaneReset() async throws {
        // 8. Verify notification-tap concurrent .interactive dials (/snapshot + /capabilities) do NOT race
        //    on Go lane.reset() after node.wake(breakDERP: true) already called bridge.resetUpstream(),
        //    do NOT run duplicate statusJSON() calls, and coalesce ensureForegroundReady(breakDERP: true)
        //    across Lock Screen / FaceID delays (>1s, within 3s window).
        let raceDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: raceDir) }
        try FileManager.default.createDirectory(at: raceDir, withIntermediateDirectories: true)
        Probe.configureState("Running", peers: ["100.118.16.18"], health: [])
        let raceNet = EmbeddedTailnet(directory: raceDir, device: "notif-race")
        try await raceNet.start()
        raceNet.suspendSessions()
        Probe.resetWakes()
        Probe.resetDirectStats()
        Probe.resetStatusCalls()
        Probe.setWakeDelay(.milliseconds(80))
        raceNet.prepareForNotificationWake(peer: "100.118.16.18")
        let reqSnap = URLRequest(url: URL(string: "http://100.118.16.18:8767/momo/v1/conversation/snapshot")!)
        let reqCap = URLRequest(url: URL(string: "http://100.118.16.18:8767/v1/capabilities")!)
        async let s1 = raceNet.openDirectByteStream(reqSnap, lane: .interactive)
        async let s2 = raceNet.openDirectByteStream(reqCap, lane: .interactive)
        let (opened1, opened2) = try await (s1, s2)
        opened1.cancel()
        opened2.cancel()
        precondition(Probe.wakes == [true], "Concurrent notification wake dials must share one breakDERP wake; got \(Probe.wakes)")
        precondition(Probe.directOpens.count == 2 && Probe.directOpens.allSatisfy { !$0.resetLane },
                     "After node.wake(breakDERP: true) resets Go upstream lanes atomically, concurrent .interactive dials must not pass resetLane=true and kill each other; got \(Probe.directOpens)")
        precondition(Probe.statusCalls <= 1,
                     "start() must not execute a redundant second synchronous statusJSON() immediately after checkProxyIfNeeded(); got \(Probe.statusCalls)")
        // Simulate Lock Screen / FaceID notification tap where scenePhase == .active arrives 1.2s after Pass-1 wake.
        try await Task.sleep(for: .milliseconds(1_200))
        await raceNet.ensureForegroundReady(peer: "100.118.16.18", breakDERP: true)
        precondition(Probe.wakes == [true],
                     "Lock-screen ensureForegroundReady(breakDERP: true) within 3s of Pass-1 wake must coalesce instead of breaking the freshly connecting DERP socket; got \(Probe.wakes)")
        Probe.setWakeDelay(nil)
        await raceNet.close()
        print("PASS: Notification-tap concurrent lane reset race, duplicate statusJSON, and 3s breakDERP coalescing verified")
    }

    @MainActor private static func verifyLongForegroundBreakDERPCoalescing() async throws {
        // Verify prepareForLongForegroundWake arms breakDERP synchronously before attachment uploads start
        // so both immediate (proxyCheck == nil) and in-flight longForeground ensureForegroundReady(breakDERP: true)
        // calls coalesce with armedFreshBreakDERP == false instead of double-recovering or killing uploads.
        let fgDir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: fgDir) }
        try FileManager.default.createDirectory(at: fgDir, withIntermediateDirectories: true)
        Probe.configureState("Running", peers: ["100.118.16.18"], health: [])
        let fgNet = EmbeddedTailnet(directory: fgDir, device: "long-fg-wake")
        try await fgNet.start()

        // Case A: probeMac(.longForeground) runs ensureForegroundReady(breakDERP: true) immediately while proxyCheck == nil.
        fgNet.suspendSessions()
        Probe.resetWakes()
        Probe.resetDirectStats()
        Probe.setWakeDelay(.milliseconds(60))
        let armedImmediate = fgNet.prepareForLongForegroundWake(peer: "100.118.16.18")
        precondition(armedImmediate, "prepareForLongForegroundWake must arm fresh breakDERP after suspension")
        let immediateReArmed = await fgNet.ensureForegroundReady(peer: "100.118.16.18", breakDERP: true)
        precondition(!immediateReArmed, "Immediate ensureForegroundReady(breakDERP: true) while proxyCheck == nil must coalesce with already-armed wakeBreakDERP instead of returning true")
        precondition(Probe.wakes == [true], "Immediate longForeground probe must execute exactly one breakDERP=true wake; got \(Probe.wakes)")

        // Case B: .attachments dial starts checkProxyIfNeeded() first, then concurrent ensureForegroundReady arrives in-flight.
        fgNet.suspendSessions()
        Probe.resetWakes()
        Probe.resetDirectStats()
        Probe.setWakeDelay(.milliseconds(100))
        let armedLongFG = fgNet.prepareForLongForegroundWake(peer: "100.118.16.18")
        precondition(armedLongFG, "prepareForLongForegroundWake must arm fresh breakDERP after suspension")
        let attReq = URLRequest(url: URL(string: "http://100.118.16.18:8767/momo/v1/conversation/attachments")!)
        let attTask = Task { try await fgNet.openDirectByteStream(attReq, lane: .attachments) }
        try await Task.sleep(for: .milliseconds(25))
        let longFGReArmed = await fgNet.ensureForegroundReady(peer: "100.118.16.18", breakDERP: true)
        let attStream = try await attTask.value
        attStream.cancel()
        precondition(!longFGReArmed, "Concurrent longForeground probe must coalesce with prepareForLongForegroundWake instead of firing a second breakDERP")
        precondition(Probe.wakes == [true], "Long foreground wake + attachment upload must execute exactly one breakDERP=true wake; got \(Probe.wakes)")
        Probe.setWakeDelay(nil)
        await fgNet.close()
        print("PASS: Long-foreground breakDERP coalescing (immediate + in-flight before .attachments upload) verified")
    }
}

final class TransientPeerProtocol: URLProtocol, @unchecked Sendable {
    private static let lock = NSLock()
    nonisolated(unsafe) private static var remainingFailures = 0
    nonisolated(unsafe) private static var seenAttempts = 0
    nonisolated(unsafe) private static var failureCode: URLError.Code = .badURL
    nonisolated(unsafe) private static var observedLane: String?
    static func reset(failures: Int, code: URLError.Code = .badURL) {
        lock.withLock { remainingFailures = failures; seenAttempts = 0; failureCode = code; observedLane = nil }
    }
    static var attempts: Int { lock.withLock { seenAttempts } }
    static var lastLane: String? { lock.withLock { observedLane } }
    override class func canInit(with request: URLRequest) -> Bool {
        request.url?.host == "127.0.0.1" && request.value(forHTTPHeaderField: "X-MoMo-Tailnet-Peer") == "100.118.16.18:8767"
    }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        precondition(request.value(forHTTPHeaderField: "X-MoMo-Local-Proxy-Auth") == "0123456789abcdef0123456789abcdef")
        let lane = request.value(forHTTPHeaderField: "X-MoMo-Lane")
        let failureToEmit = Self.lock.withLock { () -> URLError.Code? in
            Self.seenAttempts += 1
            Self.observedLane = lane
            if Self.remainingFailures > 0 {
                Self.remainingFailures -= 1
                return Self.failureCode
            }
            return nil
        }
        if let code = failureToEmit {
            client?.urlProtocol(self, didFailWithError: URLError(code))
            return
        }
        let data = Data("{\"ok\":true}".utf8)
        let response = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1",
                                       headerFields: ["Content-Type": "application/json"])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}
'''


def run(*args):
    subprocess.run(args, check=True, cwd=ROOT)


class HealthyProxy(BaseHTTPRequestHandler):
    lock = threading.Lock()
    pings = {"disco": 0, "tsmp": 0, "expired": 0}
    release_ping = threading.Event()
    release_ping.set()
    fail_first_tsmp = False

    def _reply(self, payload):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/reset-pings":
            qs = parse_qs(parsed.query)
            with self.lock:
                self.pings["disco"] = 0
                self.pings["tsmp"] = 0
                HealthyProxy.fail_first_tsmp = qs.get("fail_first_tsmp") == ["1"]
                self.pings["expired"] = 0
                self.release_ping.clear()
            self._reply({"ok": True})
            return
        if parsed.path == "/release-pings":
            self.release_ping.set()
            self._reply({})
            return
        if parsed.path == "/pings":
            with self.lock:
                snapshot = dict(self.pings)
            self._reply(snapshot)
            return
        self._reply({})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/localapi/v0/ping":
            qs = parse_qs(parsed.query)
            kind = (qs.get("type") or [""])[0]
            err = ""
            if kind == "TSMP" and not self.release_ping.wait(timeout=1.5):
                with self.lock:
                    self.pings["expired"] += 1
            with self.lock:
                if kind == "disco":
                    self.pings["disco"] += 1
                elif kind == "TSMP":
                    self.pings["tsmp"] += 1
                    if HealthyProxy.fail_first_tsmp:
                        HealthyProxy.fail_first_tsmp = False
                        err = "derp waking"
            self._reply({"Err": err})
            return
        self._reply({})

    def log_message(self, *_args): pass


with tempfile.TemporaryDirectory(prefix="momo-tailnet-recovery-") as temporary:
    root = Path(temporary)
    (root / "TailscaleKit.swift").write_text(SDK)
    (root / "RecoveryTests.swift").write_text(HARNESS)
    run("xcrun", "swiftc", "-swift-version", "6", "-emit-library", "-emit-module", "-module-name", "TailscaleKit",
        str(root / "TailscaleKit.swift"), "-emit-module-path", str(root / "TailscaleKit.swiftmodule"), "-o", str(root / "libTailscaleKit.dylib"))
    run("xcrun", "swiftc", "-swift-version", "6", "-emit-library", "-emit-module", "-module-name", "MoMoAgentClient",
        *sorted((ROOT / "Packages/MoMoAgentAgentClient/Sources/MoMoAgentClient").glob("*.swift")),
        "-emit-module-path", str(root / "MoMoAgentClient.swiftmodule"), "-o", str(root / "libMoMoAgentClient.dylib"))
    run("xcrun", "swiftc", "-swift-version", "6", "-parse-as-library", "-I", str(root), "-L", str(root),
        "-lTailscaleKit", "-lMoMoAgentClient", "-Xlinker", "-rpath", "-Xlinker", str(root),
        str(ROOT / "Apps/MacApp/Desktop/EmbeddedAccessHealth.swift"),
        str(ROOT / "Apps/ClientUI/Network/TailnetDiagnostics.swift"),
        str(ROOT / "Apps/ClientUI/Network/TailnetProxySettings.swift"),
        str(ROOT / "Apps/ClientUI/Network/EmbeddedTailnet.swift"),
        str(ROOT / "Apps/ClientUI/Network/EmbeddedTailnetTransport.swift"),
        str(root / "RecoveryTests.swift"), "-o", str(root / "test"))
    with ThreadingHTTPServer(("127.0.0.1", 0), HealthyProxy) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        try:
            subprocess.run([str(root / "test")], check=True, cwd=ROOT,
                           env={**os.environ, "MOMO_TEST_PROXY": f"127.0.0.1:{server.server_port}"})
        finally:
            server.shutdown(); worker.join()
