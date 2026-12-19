import Foundation

enum LiveVoiceMode: String, Codable, Sendable {
    case convai, dive
}

struct LiveVoiceInvitation: Decodable, Identifiable, Sendable {
    let id: UUID
    let reason: String
    let expiresAt: TimeInterval
}

/// Short-lived client credentials. The app certificate belongs on the session server.
struct LiveVoiceCredentials: Codable {
    let appID: String
    let channel: String
    let uid: UInt
    let agentUID: UInt
    let token: String
    let expiresAt: TimeInterval
    var retainAudio: Bool?
    var windowProof: String?
    var mode: LiveVoiceMode?
    var diveAvailable: Bool?

    func checkMode(_ requested: LiveVoiceMode) throws {
        guard mode == requested else { throw Problem.modeMismatch }
        if requested == .dive, windowProof?.isEmpty != false { throw Problem.diveUnavailable }
    }

    static let retainAudioPreference = "liveVoice.retainDiagnosticAudio"

    enum Problem: LocalizedError {
        case missing, invalid, expired, modeMismatch, diveUnavailable

        var errorDescription: String? {
            switch self {
            case .missing: String(localized: "请导入本次通话的入会凭据。")
            case .invalid: String(localized: "入会凭据无效，请重新导入。")
            case .expired: String(localized: "入会凭据已过期，请导入新的凭据。")
            case .modeMismatch: String(localized: "语音网关未确认通话模式，请更新网关。")
            case .diveUnavailable: String(localized: "暂时无法进入 Dive 模式，请检查 Mac 连接。")
            }
        }
    }

    private static func location() throws -> URL {
        var directory = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                                     appropriateFor: nil, create: true)
            .appendingPathComponent("MoMoAgent/LiveVoice", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
            attributes: [.protectionKey: FileProtectionType.complete])
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try directory.setResourceValues(values)
        return directory.appendingPathComponent("channel.json")
    }

    enum Configuration {
        case session(LiveVoiceAccess)
        case room(LiveVoiceCredentials)
    }

    static func load() throws -> Configuration {
        let file = try location()
        guard FileManager.default.fileExists(atPath: file.path) else { throw Problem.missing }
        return try configuration(Data(contentsOf: file))
    }

    private static func configuration(_ data: Data) throws -> Configuration {
        guard data.count <= 16_384 else { throw Problem.invalid }
        if let access = try? JSONDecoder().decode(LiveVoiceAccess.self, from: data) {
            guard access.isValid else { throw Problem.invalid }
            return .session(access)
        }
        return .room(try decode(data))
    }

    static func importFile(_ url: URL) throws {
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        let values = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        guard values.isRegularFile == true, let size = values.fileSize, size <= 16_384 else { throw Problem.invalid }
        let data = try Data(contentsOf: url)
        _ = try configuration(data)
        try data.write(to: location(), options: [.atomic, .completeFileProtection])
    }

    static func decode(_ data: Data, now: Date = Date()) throws -> Self {
        guard data.count <= 16_384, let value = try? JSONDecoder().decode(Self.self, from: data),
              value.appID.utf8.count == 32, value.appID.allSatisfy(\.isHexDigit),
              !value.channel.isEmpty, value.channel.utf8.count < 64, !value.token.isEmpty,
              value.uid > 0, value.agentUID > 0, value.uid != value.agentUID,
              value.uid <= UInt32.max, value.agentUID <= UInt32.max else { throw Problem.invalid }
        guard value.expiresAt > now.timeIntervalSince1970 else { throw Problem.expired }
        return value
    }
}

/// Device-scoped permission to start and stop voice calls on the user's gateway.
struct LiveVoiceAccess: Codable, Sendable {
    let sessionURL: URL
    let deviceToken: String
    var isValid: Bool {
        sessionURL.scheme?.lowercased() == "https" && sessionURL.host?.isEmpty == false &&
            sessionURL.user == nil && sessionURL.password == nil && sessionURL.query == nil &&
            sessionURL.fragment == nil && !deviceToken.isEmpty
    }

    private final class Transport: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask,
                        willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }

    private func request(_ action: String, body: [String: Any], id: UUID? = nil) async throws -> Data {
        var req = URLRequest(url: sessionURL.appendingPathComponent(action))
        req.httpMethod = "POST"
        req.timeoutInterval = action == "incoming" ? 30 : (action == "observation" ? 3 : 22)
        req.cachePolicy = .reloadIgnoringLocalCacheData
        req.setValue("Bearer " + deviceToken, forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if let id { req.setValue(id.uuidString.lowercased(), forHTTPHeaderField: "Idempotency-Key") }
        req.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, response) = try await URLSession.shared.data(for: req, delegate: Transport())
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        if http.statusCode == 401 || http.statusCode == 403 { throw LiveVoiceCredentials.Problem.invalid }
        if http.statusCode == 410 {
            throw NSError(domain: "MoMoLiveVoice", code: 410,
                          userInfo: [NSLocalizedDescriptionKey: String(localized: "这通来电已结束。")])
        }
        guard http.statusCode == 200 else {
            throw NSError(domain: "MoMoLiveVoice", code: http.statusCode, userInfo: [NSLocalizedDescriptionKey:
                http.statusCode == 503 ? String(localized: "暂时连不到 Mac，请检查连接后重试。") :
                String(localized: "语音连接失败（\(http.statusCode)），请重试。")])
        }
        return data
    }

    func waitForInvitation() async throws -> LiveVoiceInvitation? {
        struct Reply: Decodable { let invitation: LiveVoiceInvitation? }
        let data = try await request("incoming", body: ["action": "wait"])
        return try JSONDecoder().decode(Reply.self, from: data).invitation
    }

    func ignore(_ invitation: UUID) async throws {
        _ = try await request("incoming", body: ["action": "ignore", "id": invitation.uuidString.lowercased()])
    }

    func start(_ id: UUID, retainAudio: Bool, invitationID: UUID? = nil,
               mode: LiveVoiceMode) async throws -> LiveVoiceCredentials {
        var body: [String: Any] = ["call_id": id.uuidString.lowercased(), "retain_audio": retainAudio,
                                   "mode": mode.rawValue]
        if let invitationID { body["invitation_id"] = invitationID.uuidString.lowercased() }
        let credentials = try await LiveVoiceCredentials.decode(request("start", body: body, id: id))
        try credentials.checkMode(mode)
        return credentials
    }

    func stop(_ id: UUID) async throws -> Bool {
        struct Reply: Decodable { let stopped: Bool; let desktopClosed: Bool? }
        let data = try await request("stop", body: ["call_id": id.uuidString.lowercased()], id: id)
        let result = try JSONDecoder().decode(Reply.self, from: data)
        guard result.stopped else { throw URLError(.badServerResponse) }
        return result.desktopClosed == true
    }

    func observation(_ id: UUID, revision: UUID, proof: String, event: String) async throws {
        _ = try await request("observation", body: [
            "call_id": id.uuidString.lowercased(), "revision": revision.uuidString.lowercased(),
            "proof": proof, "event": event
        ])
    }
}
