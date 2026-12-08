import Foundation

/// Short-lived client credentials. The app certificate belongs on the session server.
struct LiveVoiceCredentials: Codable {
    let appID: String
    let channel: String
    let uid: UInt
    let agentUID: UInt
    let token: String
    let expiresAt: TimeInterval

    enum Problem: LocalizedError {
        case missing, invalid, expired

        var errorDescription: String? {
            switch self {
            case .missing: String(localized: "请导入本次通话的入会凭据。")
            case .invalid: String(localized: "入会凭据无效，请重新导入。")
            case .expired: String(localized: "入会凭据已过期，请导入新的凭据。")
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

    static func load() throws -> Self {
        let file = try location()
        guard FileManager.default.fileExists(atPath: file.path) else { throw Problem.missing }
        return try decode(Data(contentsOf: file))
    }

    static func importFile(_ url: URL) throws {
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        let values = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        guard values.isRegularFile == true, let size = values.fileSize, size <= 16_384 else { throw Problem.invalid }
        let credentials = try decode(Data(contentsOf: url))
        try JSONEncoder().encode(credentials).write(to: location(), options: [.atomic, .completeFileProtection])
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
