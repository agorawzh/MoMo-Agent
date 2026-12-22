import Foundation
import OSLog
import MoMoAgentClient

/// Bounded, local timing evidence. Never stores addresses, credentials or message content.
final class TailnetDiagnostics: @unchecked Sendable {
    private let queue = DispatchQueue(label: "app.momoagent.tailnet-diagnostics", qos: .utility)
    private let file: URL
    private var target: String?
    private var routes: [[String: Any]] = []
    private var requests: [[String: Any]] = []
    private var chat: [[String: Any]] = []
    private var needsRestore = true
    private var link: [[String: Any]] = []
    private var latest: [String: [String: Any]] = [:]
    private var lastFailure: [String: Any]?
    private var scheduled = false
    private var dirty = false

    init(directory: URL) {
        file = directory.appendingPathComponent("network-timing.json")
        queue.async { self.restore() }
    }

    private func restore() {
        guard needsRestore else { return }
        let data: Data
        do { data = try Data(contentsOf: file) }
        catch CocoaError.fileReadNoSuchFile { needsRestore = false; return }
        catch { return } // The previous history may still be protected before the first unlock.
        needsRestore = false
        guard let saved = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            Logger(subsystem: "app.momoagent", category: "network").error("Cannot decode previous network diagnostics")
            return
        }
        routes = Array(((saved["routes"] as? [[String: Any]] ?? []) + routes).suffix(48))
        link = Array(((saved["link"] as? [[String: Any]] ?? []) + link).suffix(160))
        requests = Array(((saved["requests"] as? [[String: Any]] ?? []) + requests).suffix(96))
        chat = Array(((saved["chat"] as? [[String: Any]] ?? []) + chat).suffix(128))
    }

    // Only caller-owned stage names, outcomes and allowlisted fields belong here.
    func recordLink(_ stage: String, _ outcome: String, details: [String: String] = [:], error: Error? = nil) {
        let causes = error.map(Self.causes)
        let at = Date().timeIntervalSince1970
        queue.async {
            var entry: [String: Any] = ["stage": stage, "outcome": outcome]
            if !details.isEmpty { entry["details"] = details }
            entry["causes"] = causes
            if var previous = self.latest[stage] {
                previous.removeValue(forKey: "at")
                if NSDictionary(dictionary: previous).isEqual(to: entry) { return }
            }
            entry["at"] = at
            self.latest[stage] = entry
            self.link.append(entry)
            self.link = Array(self.link.suffix(160))
            self.dirty = true
            self.scheduleWrite()
        }
    }

    // CFNetwork often wraps a POSIX or CFStream failure in a generic URL error.
    private static func causes(_ error: Error) -> [[String: String]] {
        var result: [[String: String]] = []
        var current: NSError? = error as NSError
        let domains = [NSURLErrorDomain, NSPOSIXErrorDomain, NSCocoaErrorDomain,
                       NSOSStatusErrorDomain, "kCFErrorDomainCFNetwork", "kCFErrorDomainNetwork"]
        while let item = current, result.count < 5 {
            var row = ["domain": domains.contains(item.domain) ? item.domain : "other", "code": String(item.code)]
            for key in ["_kCFStreamErrorDomainKey", "_kCFStreamErrorCodeKey"] {
                if let value = item.userInfo[key] as? NSNumber { row[key] = value.stringValue }
            }
            result.append(row)
            current = item.userInfo[NSUnderlyingErrorKey] as? NSError
        }
        return result
    }

    func recordChat(_ operation: StaticString, state: RemoteTaskStore.ConnectionState, error: Error?, retryAt: Date?) {
        let at = Date().timeIntervalSince1970
        let operationName = operation.description
        let stateRaw = state.rawValue
        let retryTimestamp = retryAt?.timeIntervalSince1970
        let errorKind: String?
        let errorCode: Int?
        let errorDomain: String?
        let errorCauses: [[String: String]]?
        if let error {
            let nsError = error as NSError
            if case AgentClientError.http(let status, _, _, _) = error {
                errorKind = "HTTP"
                errorCode = status
                errorDomain = nil
                errorCauses = nil
            } else {
                errorKind = String(reflecting: type(of: error))
                errorCode = nsError.code
                errorCauses = Self.causes(error)
                if [NSURLErrorDomain, NSPOSIXErrorDomain, NSCocoaErrorDomain, "kCFErrorDomainCFNetwork"].contains(nsError.domain) {
                    errorDomain = nsError.domain
                } else {
                    errorDomain = nil
                }
            }
        } else {
            errorKind = nil
            errorCode = nil
            errorDomain = nil
            errorCauses = nil
        }
        queue.async {
            // A confirmed response closes an incident, including one from a previous app launch.
            if errorKind == nil, !self.needsRestore, self.chat.last?["error"] == nil { return }
            var entry: [String: Any] = ["at": at, "operation": operationName, "state": stateRaw]
            if let errorKind {
                entry["error"] = errorKind
                entry["code"] = errorCode
                entry["causes"] = errorCauses
                entry["domain"] = errorDomain
            }
            // Keep the onset even if the request/route rings wrap during a long outage.
            var evidence: [String: Any] = ["link": self.latest]
            evidence["route"] = self.routes.last
            evidence["lastRequestFailure"] = self.lastFailure
            entry["evidence"] = evidence
            entry["retryAt"] = retryTimestamp
            if let last = self.chat.last, errorKind != nil,
               last["state"] as? String == stateRaw, last["operation"] as? String == operationName,
               last["error"] as? String == errorKind, last["code"] as? Int == errorCode,
               last["domain"] as? String == errorDomain {
                entry["lastAt"] = entry["at"]
                entry["lastEvidence"] = entry["evidence"]
                entry["evidence"] = last["evidence"]
                entry["at"] = last["at"]
                entry["count"] = (last["count"] as? Int ?? 1) + 1
                self.chat.removeLast()
            }
            self.chat.append(entry)
            self.chat = Array(self.chat.suffix(128))
            self.dirty = true
            self.scheduleWrite()
        }
    }

    func flushAsync() {
        queue.async {
            guard self.dirty || self.scheduled else { return }
            self.scheduled = false
            self.write()
        }
    }

    func flush() {
        queue.sync {
            guard self.dirty || self.scheduled else { return }
            self.scheduled = false
            self.write()
        }
    }

    func observePeer(_ host: String?) { queue.async { self.target = host } }

    func recordStatus(_ data: Data) {
        queue.async {
            guard let status = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
            let summary = Self.routeSummary(status, target: self.target)
            let state = status["BackendState"] as? String ?? ""
            let healthLines = status["Health"] as? [String] ?? []
            self.recordParsedStatusLocked(backendState: state, healthLines: healthLines, summary: summary, hasTarget: self.target != nil)
        }
    }

    func recordParsedStatus(backendState: String, healthLines: [String], summary: [[String: String]], hasTarget: Bool) {
        let at = Date().timeIntervalSince1970
        queue.async {
            self.recordParsedStatusLocked(backendState: backendState, healthLines: healthLines, summary: summary, hasTarget: hasTarget, at: at)
        }
    }

    private func recordParsedStatusLocked(backendState: String, healthLines: [String], summary: [[String: String]], hasTarget: Bool, at: TimeInterval = Date().timeIntervalSince1970) {
        let states = ["Running", "NeedsLogin", "NeedsMachineAuth", "Starting", "Stopped", "NoState", "InUseOtherUser"]
        let health = healthLines.map { warning -> String in
            let text = warning.lowercased()
            if text.contains("coordination server") { return "coordination-server" }
            if text.contains("relay") || text.contains("derp") { return "relay" }
            if text.contains("logged out") { return "logged-out" }
            return "other"
        }
        var observation: [String: Any] = ["backend": states.contains(backendState) ? backendState : "unknown",
            "scope": hasTarget ? "pairedPeer" : "activePeers", "peers": summary,
            "health": Array(Set(health)).sorted()]
        if var previous = self.routes.last {
            previous.removeValue(forKey: "at")
            if NSDictionary(dictionary: previous).isEqual(to: observation) { return }
        }
        observation["at"] = at
        self.routes.append(observation)
        self.routes = Array(self.routes.suffix(48))
        self.dirty = true
        self.scheduleWrite()
    }

    static func routeSummary(_ status: [String: Any], target: String?) -> [[String: String]] {
        let peers = (status["Peer"] as? [String: [String: Any]] ?? [:]).values
        return peers.compactMap { peer -> [String: String]? in
            if let target {
                guard (peer["TailscaleIPs"] as? [String] ?? []).contains(target) else { return nil }
            } else if peer["Active"] as? Bool != true { return nil }
            let active = peer["Active"] as? Bool == true
            let direct = peer["CurAddr"] as? String ?? ""
            let relay = peer["PeerRelay"] as? String ?? ""
            let derp = peer["Relay"] as? String ?? ""
            // Relay is the peer's home DERP even when traffic is direct. Match status CLI precedence.
            let route = !active ? "idle" : !direct.isEmpty ? "direct" : !relay.isEmpty ? "peer-relay" : !derp.isEmpty ? "derp" : "unknown"
            var summary = ["route": route, "online": peer["Online"] as? Bool == true ? "yes" : "no"]
            if let mapped = peer["InNetworkMap"] as? Bool { summary["mapped"] = mapped ? "yes" : "no" }
            return summary
        }.sorted { lhs, rhs in
            let keys = ["route", "online", "mapped"]
            return keys.map { lhs[$0] ?? "" }.lexicographicallyPrecedes(keys.map { rhs[$0] ?? "" })
        }
    }

    static func category(_ url: URL?) -> String? {
        guard let path = url?.path else { return nil }
        switch path {
        case "/momo/v1/conversation/messages": return "messages"
        case "/momo/v1/conversation/attachments": return "conversation-attachment"
        case "/momo/v1/conversation/works": return "work-overview"
        case "/momo/v1/scheduled-tasks": return "scheduled-tasks"
        case "/momo/v1/conversation/runs": return "runs"
        case "/momo/v1/conversation/read": return "read"
        case "/momo/v1/conversation/subscribe": return "conversation-events"
        case "/momo/v1/conversation/snapshot": return "conversation-snapshot"
        case "/momo/v1/conversation/feedback": return "conversation-feedback"
        case "/momo/v1/conversation/choices/respond": return "choice-respond"
        case "/momo/v1/conversation": return "conversation"
        case "/momo/v1/memories/learned-preferences": return "learned-preferences"
        case "/momo/v1/memories/learned-preferences/decide": return "learned-preferences-decide"
        case "/momo/v1/memories/learned-preferences/edit": return "learned-preferences-edit"
        case "/momo/v1/memories/learned-preferences/revoke": return "learned-preferences-revoke"
        case "/momo/v1/briefing/reading": return "interest-reading"
        case "/momo/v1/briefing/editions": return "today-editions"
        case "/momo/v1/briefing/edition": return "today-edition"
        case "/momo/v1/model/quota": return "model-quota"
        case "/momo/v1/diagnostics/upload": return "diagnostics-upload"
        case "/v1/capabilities": return "capabilities"
        case "/pair/identity": return "identity"
        case "/context/v1/audio/chunks": return "audio-upload"
        case "/context/v1/audio/chunks/batch": return "audio-upload-batch"
        case "/context/v1/audio/chunks/batch-status": return "audio-status"
        case "/context/v1/audio/clip": return "audio-clip"
        case "/context/v1/life-illustrations/manifest": return "sticker-manifest"
        case "/context/v1/audio/stream": return "audio-stream"
        case "/context/v1/transcription/status": return "transcription-status"
        case "/context/v1/voiceprints/profiles": return "voiceprint-profiles"
        case "/context/v1/voiceprints/guests": return "voiceprint-guests"
        case "/context/v1/voiceprints/guests/claim": return "voiceprint-guest-claim"
        case "/context/v1/voiceprints/guests/dismiss": return "voiceprint-guest-dismiss"
        case "/context/v1/summaries": return "recording-summaries"
        case "/context/v1/summaries/lookup": return "recording-summaries"
        case "/context/v1/sources": return "sources"
        case "/context/v1/source": return "source-text"
        case "/context/v1/memories": return "memories"
        case "/context/v1/health": return "health"
        case "/context/v1/phone-sources": return "phone-sources"
        case "/context/v1/device-telemetry": return "device-telemetry"
        case "/context/v1/keyboard-diag": return "keyboard-diag"
        default:
            if path.hasPrefix("/momo/v1/scheduled-tasks/") { return "scheduled-tasks-action" }
            if path.hasPrefix("/momo/v1/briefing/reading/image/") { return "interest-reading-image" }
            if path.hasPrefix("/momo/v1/conversation/attachments/") { return "conversation-attachment" }
            if path.hasPrefix("/desktop/") {
                return ["frame", "frames", "status"].contains(url?.lastPathComponent ?? "") ? "desktop-" + (url?.lastPathComponent ?? "") : "desktop-control"
            }
            if path.hasPrefix("/pair/requests") { return "pairing" }
            if path.hasPrefix("/v1/runs/"), path.hasSuffix("/events") { return "events" }
            return nil
        }
    }

    /// Extracts a strictly privacy-safe summary (sanitized headline + top Go symbol/file:line frames)
    /// from a Go `runtime/debug.SetCrashOutput` dump. Never retains IPs, URLs, tokens, paths, or args.
    static func summarizeGoCrashLog(_ raw: String, byteCount: Int? = nil) -> [String: String]? {
        let lines = raw.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline).map(String.init)
        guard let headlineIndex = lines.firstIndex(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }) else {
            return nil
        }
        let headline = sanitizeGoCrashHeadline(lines[headlineIndex])
        guard !headline.isEmpty else { return nil }

        var frames: [String] = []
        var createdBy: String?
        var inCrashingGoroutine = false
        var idx = headlineIndex + 1
        while idx < lines.count {
            let line = lines[idx]
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if !inCrashingGoroutine {
                if trimmed.hasPrefix("goroutine ") {
                    inCrashingGoroutine = true
                }
                idx += 1
                continue
            }
            if trimmed.isEmpty {
                break
            }
            if trimmed.hasPrefix("created by ") {
                let rawCreator = String(trimmed.dropFirst("created by ".count))
                let creatorSymbol = sanitizeGoFrameSymbol(rawCreator.components(separatedBy: " in goroutine ").first ?? rawCreator)
                var creatorLoc = ""
                if idx + 1 < lines.count, lines[idx + 1].hasPrefix("\t") || lines[idx + 1].hasPrefix(" ") {
                    creatorLoc = sanitizeGoFrameLocation(lines[idx + 1])
                    idx += 1
                }
                if !creatorSymbol.isEmpty {
                    createdBy = creatorLoc.isEmpty ? creatorSymbol : "\(creatorSymbol)@\(creatorLoc)"
                }
                break
            }
            if !line.hasPrefix("\t") && !line.hasPrefix(" ") && frames.count < 6 {
                let symbol = sanitizeGoFrameSymbol(trimmed)
                var loc = ""
                if idx + 1 < lines.count, lines[idx + 1].hasPrefix("\t") || lines[idx + 1].hasPrefix(" ") {
                    loc = sanitizeGoFrameLocation(lines[idx + 1])
                    idx += 1
                }
                if !symbol.isEmpty {
                    frames.append(loc.isEmpty ? symbol : "\(symbol)@\(loc)")
                }
            }
            idx += 1
        }

        var summary: [String: String] = ["headline": headline]
        if !frames.isEmpty {
            summary["topFrames"] = String(frames.joined(separator: " <- ").prefix(512))
        }
        if let createdBy, !createdBy.isEmpty {
            summary["createdBy"] = String(createdBy.prefix(160))
        }
        let totalBytes = byteCount ?? raw.utf8.count
        if totalBytes > 0 {
            summary["bytes"] = String(totalBytes)
        }
        return summary
    }

    private static func sanitizeGoCrashHeadline(_ raw: String) -> String {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return "" }
        let patterns: [(String, String)] = [
            (#"(?i)\b(?:https?|wss?)://\S+"#, "<url>"),
            (#"(?i)\bbearer\s+\S+"#, "Bearer <redacted>"),
            (#"\btskey-[A-Za-z0-9-]+"#, "<key>"),
            (#"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"#, "<email>"),
            (#"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"#, "<ip>"),
            (#"(?<![A-Za-z0-9_])\[?(?:(?:[0-9A-Fa-f]{1,4}:){2,7}[0-9A-Fa-f]{0,4}|::(?:[0-9A-Fa-f]{1,4}:){0,6}[0-9A-Fa-f]{1,4})\]?(?::\d+)?"#, "<ip>"),
            (#"/(?:Users|home|private/var|var)/[^\s:]+"#, "<path>"),
            (#"\b0x[0-9A-Fa-f]{4,}\b"#, "<hex>"),
            (#"(?<![A-Za-z0-9_./])[A-Za-z0-9_-]{32,}(?![A-Za-z0-9_./])"#, "<token>")
        ]
        for (pattern, replacement) in patterns {
            if let regex = try? NSRegularExpression(pattern: pattern) {
                let range = NSRange(text.startIndex..., in: text)
                text = regex.stringByReplacingMatches(in: text, range: range, withTemplate: replacement)
            }
        }
        let asciiClean = String(text.unicodeScalars.filter { $0.value >= 0x20 && $0.value < 0x7F })
        return String(asciiClean.prefix(140)).trimmingCharacters(in: .whitespaces)
    }

    private static func sanitizeGoFrameSymbol(_ raw: String) -> String {
        var text = raw.trimmingCharacters(in: .whitespaces)
        if text.hasSuffix(")") {
            var depth = 0
            var openIndex: String.Index?
            for idx in text.indices.reversed() {
                let ch = text[idx]
                if ch == ")" {
                    depth += 1
                } else if ch == "(" {
                    depth -= 1
                    if depth == 0 {
                        openIndex = idx
                        break
                    }
                }
            }
            if let openIndex {
                text = String(text[..<openIndex])
            }
        }
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./*()-[]")
        let cleaned = String(text.unicodeScalars.filter { allowed.contains($0) })
        return String(cleaned.prefix(120))
    }

    private static func sanitizeGoFrameLocation(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespaces)
        guard let pathToken = trimmed.split(separator: " ", maxSplits: 1).first else { return "" }
        var parts = pathToken.split(separator: "/").map(String.init)
        if parts.count >= 2 && (parts[0] == "Users" || parts[0] == "home") {
            parts.removeFirst(2)
        }
        let tail = parts.suffix(2).joined(separator: "/")
        guard let colonIdx = tail.lastIndex(of: ":") else { return "" }
        let filePart = String(tail[..<colonIdx])
        let linePart = String(tail[tail.index(after: colonIdx)...])
        guard !linePart.isEmpty, linePart.allSatisfy(\.isNumber) else { return "" }
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_./-")
        let cleanFile = String(filePart.unicodeScalars.filter { allowed.contains($0) })
        guard cleanFile.hasSuffix(".go") || cleanFile.hasSuffix(".s") || cleanFile.hasSuffix(".c") else { return "" }
        return "\(cleanFile):\(linePart)"
    }

    func recordVideo(_ stage: String, statistics: [String: String] = [:]) {
        // Counters only: no pixels, SDP, network addresses or input contents.
        queue.async {
            self.requests.append(["at": Date().timeIntervalSince1970, "category": "desktop-video",
                                  "event": stage, "statistics": statistics])
            self.requests = Array(self.requests.suffix(96)); self.dirty = true; self.scheduleWrite()
        }
    }

    static let attemptHeader = "X-MoMo-Connection-Attempt"

    func recordAttempt(_ request: URLRequest, event: String, http: Int? = nil, lane: TailnetLane? = nil) {
        guard let category = Self.category(request.url),
              let attempt = request.value(forHTTPHeaderField: Self.attemptHeader) else { return }
        let at = Date().timeIntervalSince1970
        queue.async {
            var entry: [String: Any] = ["at": at, "category": category, "attempt": attempt, "event": event]
            entry["status"] = http
            entry["lane"] = lane?.rawValue
            self.requests.append(entry)
            self.requests = Array(self.requests.suffix(96))
            self.dirty = true
            self.scheduleWrite()
        }
    }

    func recordFailure(_ error: Error, request: URLRequest?, stage: String = "request") {
        guard let category = Self.category(request?.url) else { return }
        let causes = Self.causes(error)
        let code = (error as NSError).code
        let attempt = request?.value(forHTTPHeaderField: Self.attemptHeader)
        queue.async {
            var entry: [String: Any] = ["at": Date().timeIntervalSince1970, "category": category,
                "event": "failure", "stage": stage, "errorDomain": causes[0]["domain"]!, "errorCode": code, "causes": causes]
            entry["attempt"] = attempt
            self.lastFailure = entry
            self.requests.append(entry)
            self.requests = Array(self.requests.suffix(96))
            self.dirty = true
            self.scheduleWrite()
        }
    }

    func record(_ metrics: URLSessionTaskMetrics, request: URLRequest?) {
        guard let category = Self.category(request?.url) else { return }
        func elapsed(_ start: Date?, _ end: Date?) -> Double? {
            guard let start, let end else { return nil }
            return max(0, end.timeIntervalSince(start) * 1_000)
        }
        let transactions: [[String: Any]] = metrics.transactionMetrics.map { transaction in
            var values: [String: Any] = [
                "reused": transaction.isReusedConnection, "proxy": transaction.isProxyConnection,
                "protocol": transaction.networkProtocolName ?? "unknown"
            ]
            values["fetchStartMs"] = elapsed(metrics.taskInterval.start, transaction.fetchStartDate)
            values["connectMs"] = elapsed(transaction.connectStartDate, transaction.connectEndDate)
            values["requestStartMs"] = elapsed(metrics.taskInterval.start, transaction.requestStartDate)
            values["requestSendMs"] = elapsed(transaction.requestStartDate, transaction.requestEndDate)
            values["responseWaitMs"] = elapsed(transaction.requestEndDate, transaction.responseStartDate)
            values["headersMs"] = elapsed(metrics.taskInterval.start, transaction.responseStartDate)
            values["bodyMs"] = elapsed(transaction.responseStartDate, transaction.responseEndDate)
            values["bodyBytes"] = transaction.countOfResponseBodyBytesReceived
            values["status"] = (transaction.response as? HTTPURLResponse)?.statusCode
            return values
        }
        // Encode before crossing the queue; Foundation's heterogeneous dictionary is not Sendable.
        var sample: [String: Any] = [
            "at": metrics.taskInterval.start.timeIntervalSince1970,
            "category": category, "method": request?.httpMethod == "POST" ? "POST" : "GET",
            "totalMs": metrics.taskInterval.duration * 1_000, "transactions": transactions
        ]
        sample["attempt"] = request?.value(forHTTPHeaderField: Self.attemptHeader)
        guard let data = try? JSONSerialization.data(withJSONObject: sample) else { return }
        queue.async {
            guard let sample = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
            self.requests.append(sample); self.requests = Array(self.requests.suffix(96))
            self.dirty = true
            self.scheduleWrite()
        }
    }

    private func scheduleWrite() {
        guard !scheduled else { return }
        scheduled = true
        queue.asyncAfter(deadline: .now() + 30) {
            self.scheduled = false
            self.write()
        }
    }

    private func write() {
        restore()
        guard !needsRestore else { return }
        do {
            let data = try JSONSerialization.data(withJSONObject: [
                "schema": 3, "updatedAt": Date().timeIntervalSince1970,
                "routes": routes, "requests": requests, "chat": chat, "link": link
            ], options: [.sortedKeys])
            let manager = FileManager.default
            try manager.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true,
                                        attributes: [.posixPermissions: 0o700])
            try data.write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
            try manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
            dirty = false
        } catch {
            Logger(subsystem: "app.momoagent", category: "network").error("Cannot save network diagnostics: \(error as NSError, privacy: .private)")
        }
    }
}
