import Foundation

public struct DiagnosticsUploadPayload: Encodable, Equatable, Sendable {
    public let note: String?
    public let platform: String
    public let clientVersion: String?
    public let clientBuild: String?
    public let clientDiagnostics: [String: String]?

    public init(
        note: String? = nil,
        platform: String,
        clientVersion: String? = nil,
        clientBuild: String? = nil,
        clientDiagnostics: [String: String]? = nil
    ) {
        let trimmedNote = note?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.note = (trimmedNote?.isEmpty == false) ? String(trimmedNote!.prefix(280)) : nil
        self.platform = platform
        self.clientVersion = clientVersion
        self.clientBuild = clientBuild
        self.clientDiagnostics = (clientDiagnostics?.isEmpty == false) ? clientDiagnostics : nil
    }

    enum CodingKeys: String, CodingKey {
        case note
        case platform
        case clientVersion = "client_version"
        case clientBuild = "client_build"
        case clientDiagnostics = "client_diagnostics"
    }
}

public struct DiagnosticsUploadResult: Codable, Equatable, Sendable {
    public let ok: Bool
    public let bundleID: String
    public let uploadedAt: String
    public let expiresAt: String
    public let sizeBytes: Int
    public let sha256: String
    public let includedFiles: [String]
    public let gateway: String

    public init(
        ok: Bool,
        bundleID: String,
        uploadedAt: String,
        expiresAt: String,
        sizeBytes: Int,
        sha256: String,
        includedFiles: [String],
        gateway: String
    ) {
        self.ok = ok
        self.bundleID = bundleID
        self.uploadedAt = uploadedAt
        self.expiresAt = expiresAt
        self.sizeBytes = sizeBytes
        self.sha256 = sha256
        self.includedFiles = includedFiles
        self.gateway = gateway
    }

    enum CodingKeys: String, CodingKey {
        case ok
        case bundleID = "bundle_id"
        case uploadedAt = "uploaded_at"
        case expiresAt = "expires_at"
        case sizeBytes = "size_bytes"
        case sha256
        case includedFiles = "included_files"
        case gateway
    }

    public var formattedSize: String {
        ByteCountFormatter.string(fromByteCount: Int64(max(0, sizeBytes)), countStyle: .file)
    }
}

public struct DiagnosticsExportResult: Codable, Equatable, Sendable {
    public let ok: Bool
    public let path: String
    public let filename: String
    public let sizeBytes: Int
    public let sha256: String
    public let includedFiles: [String]

    public init(
        ok: Bool,
        path: String,
        filename: String,
        sizeBytes: Int,
        sha256: String,
        includedFiles: [String]
    ) {
        self.ok = ok
        self.path = path
        self.filename = filename
        self.sizeBytes = sizeBytes
        self.sha256 = sha256
        self.includedFiles = includedFiles
    }

    enum CodingKeys: String, CodingKey {
        case ok
        case path
        case filename
        case sizeBytes = "size_bytes"
        case sha256
        case includedFiles = "included_files"
    }

    public var formattedSize: String {
        ByteCountFormatter.string(fromByteCount: Int64(max(0, sizeBytes)), countStyle: .file)
    }
}
