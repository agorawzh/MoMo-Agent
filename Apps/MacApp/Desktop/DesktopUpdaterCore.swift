import CryptoKit
import Foundation

/// Semantic version (`major.minor.patch`, optional prerelease) used for MoMo Mac release comparison.
struct DesktopSemVer: Equatable, Comparable, Hashable, Sendable, CustomStringConvertible {
    let major: Int
    let minor: Int
    let patch: Int
    let prerelease: String?

    init(major: Int, minor: Int, patch: Int, prerelease: String? = nil) {
        self.major = major
        self.minor = minor
        self.patch = patch
        self.prerelease = prerelease?.isEmpty == true ? nil : prerelease
    }

    init?(parsing raw: String) {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let withoutPrefix = trimmed.hasPrefix("v") || trimmed.hasPrefix("V")
            ? String(trimmed.dropFirst())
            : trimmed
        let buildSplit = withoutPrefix.split(separator: "+", maxSplits: 1, omittingEmptySubsequences: false)
        let coreAndPre = String(buildSplit[0])
        let preSplit = coreAndPre.split(separator: "-", maxSplits: 1, omittingEmptySubsequences: false)
        let numericParts = preSplit[0].split(separator: ".", omittingEmptySubsequences: false)
        guard numericParts.count >= 2, numericParts.count <= 3,
              let major = Int(numericParts[0]), major >= 0,
              let minor = Int(numericParts[1]), minor >= 0 else {
            return nil
        }
        let patch: Int
        if numericParts.count == 3 {
            guard let parsedPatch = Int(numericParts[2]), parsedPatch >= 0 else { return nil }
            patch = parsedPatch
        } else {
            patch = 0
        }
        let pre = preSplit.count > 1 ? String(preSplit[1]) : nil
        self.init(major: major, minor: minor, patch: patch, prerelease: pre)
    }

    var description: String {
        if let prerelease {
            return "\(major).\(minor).\(patch)-\(prerelease)"
        }
        return "\(major).\(minor).\(patch)"
    }

    static func < (lhs: DesktopSemVer, rhs: DesktopSemVer) -> Bool {
        if lhs.major != rhs.major { return lhs.major < rhs.major }
        if lhs.minor != rhs.minor { return lhs.minor < rhs.minor }
        if lhs.patch != rhs.patch { return lhs.patch < rhs.patch }
        switch (lhs.prerelease, rhs.prerelease) {
        case (nil, nil):
            return false
        case (_?, nil):
            return true
        case (nil, _?):
            return false
        case (let left?, let right?):
            return left.localizedStandardCompare(right) == .orderedAscending
        }
    }
}

/// Three-mode automatic update preference modeled after Orca (`off` / `notify` / `auto`).
enum DesktopAutomaticUpdateMode: String, CaseIterable, Identifiable, Sendable {
    case off
    case notify
    case auto

    var id: Self { self }

    var shortLabel: String {
        switch self {
        case .off:
            return String(localized: "关闭")
        case .notify:
            return String(localized: "仅提醒")
        case .auto:
            return String(localized: "自动下载")
        }
    }

    var modeDescription: String {
        switch self {
        case .off:
            return String(localized: "不自动后台检查，随时可手动检查更新。")
        case .notify:
            return String(localized: "后台自动检查更新，有新版本时提醒你下载。")
        case .auto:
            return String(localized: "后台自动下载并校验新版本，就绪后提示重启安装（不会中断进行中的任务）。")
        }
    }
}

/// Canonical ModelScope dataset mirror for MoMo Agent macOS releases (China CDN acceleration).
enum DesktopReleaseMirror {
    static let repositoryID = "asdjlkasjdasd/MoMo-Agent-Releases"
    static let baseURL = URL(string: "https://www.modelscope.cn/datasets/asdjlkasjdasd/MoMo-Agent-Releases/resolve/master")!
    static let latestManifestURL = baseURL.appendingPathComponent("latest.json")

    static func zipURL(tagName: String, assetName: String) -> URL? {
        guard isSafePathSegment(tagName), isSafePathSegment(assetName) else { return nil }
        return baseURL
            .appendingPathComponent(tagName, isDirectory: true)
            .appendingPathComponent(assetName, isDirectory: false)
    }

    static func isAllowedMirrorURL(_ url: URL) -> Bool {
        guard url.scheme?.lowercased() == "https",
              let host = url.host?.lowercased() else { return false }
        return host == "www.modelscope.cn" || host == "modelscope.cn"
    }

    private static func isSafePathSegment(_ raw: String) -> Bool {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, trimmed == raw, trimmed != ".", trimmed != ".." else { return false }
        return !trimmed.contains("/") && !trimmed.contains("\\") && !trimmed.contains("..")
            && !trimmed.contains("?") && !trimmed.contains("#")
    }
}

/// Parsed metadata for an installable macOS release from GitHub Releases or the ModelScope mirror manifest.
struct DesktopReleaseInfo: Equatable, Sendable {
    let version: DesktopSemVer
    let tagName: String
    let title: String
    let summaryLines: [String]
    let releaseURL: URL
    let downloadURL: URL
    let mirrorDownloadURLs: [URL]
    let assetName: String
    let assetSizeBytes: Int64?
    let expectedSHA256: String?
    let publishedAt: Date?

    init(
        version: DesktopSemVer,
        tagName: String,
        title: String,
        summaryLines: [String],
        releaseURL: URL,
        downloadURL: URL,
        mirrorDownloadURLs: [URL] = [],
        assetName: String,
        assetSizeBytes: Int64?,
        expectedSHA256: String?,
        publishedAt: Date?
    ) {
        self.version = version
        self.tagName = tagName
        self.title = title
        self.summaryLines = summaryLines
        self.releaseURL = releaseURL
        self.downloadURL = downloadURL
        self.mirrorDownloadURLs = mirrorDownloadURLs
        self.assetName = assetName
        self.assetSizeBytes = assetSizeBytes
        self.expectedSHA256 = expectedSHA256
        self.publishedAt = publishedAt
    }

    /// Mirror-first download candidates with automatic fallback to the canonical GitHub Release URL.
    var orderedDownloadURLs: [URL] {
        var seen = Set<String>()
        var result: [URL] = []
        for candidate in mirrorDownloadURLs + [downloadURL] {
            if seen.insert(candidate.absoluteString).inserted {
                result.append(candidate)
            }
        }
        return result
    }
}

enum DesktopReleaseParseError: Error, Equatable, LocalizedError {
    case invalidJSON
    case draftOrPrerelease
    case invalidVersion(String)
    case missingZipAsset
    case invalidReleaseURL

    var errorDescription: String? {
        switch self {
        case .invalidJSON:
            return String(localized: "无法解析更新服务器返回的数据。")
        case .draftOrPrerelease:
            return String(localized: "当前没有可用的正式版本更新。")
        case .invalidVersion(let raw):
            return String(localized: "版本号格式无法识别：\(raw)")
        case .missingZipAsset:
            return String(localized: "该版本尚未上传 macOS 自动更新安装包（.zip）。")
        case .invalidReleaseURL:
            return String(localized: "更新地址无效。")
        }
    }
}

enum DesktopReleaseParser {
    private struct GitHubAsset: Decodable {
        let name: String
        let browserDownloadURL: String
        let size: Int64?
        let digest: String?

        enum CodingKeys: String, CodingKey {
            case name
            case browserDownloadURL = "browser_download_url"
            case size
            case digest
        }
    }

    private struct GitHubRelease: Decodable {
        let tagName: String
        let name: String?
        let body: String?
        let htmlURL: String
        let draft: Bool?
        let prerelease: Bool?
        let publishedAt: String?
        let assets: [GitHubAsset]

        enum CodingKeys: String, CodingKey {
            case tagName = "tag_name"
            case name
            case body
            case htmlURL = "html_url"
            case draft
            case prerelease
            case publishedAt = "published_at"
            case assets
        }
    }

    static func parseGitHubRelease(_ data: Data) throws -> DesktopReleaseInfo {
        let release: GitHubRelease
        do {
            release = try JSONDecoder().decode(GitHubRelease.self, from: data)
        } catch {
            throw DesktopReleaseParseError.invalidJSON
        }
        if release.draft == true || release.prerelease == true {
            throw DesktopReleaseParseError.draftOrPrerelease
        }
        guard let version = DesktopSemVer(parsing: release.tagName) else {
            throw DesktopReleaseParseError.invalidVersion(release.tagName)
        }
        guard let releaseURL = URL(string: release.htmlURL) else {
            throw DesktopReleaseParseError.invalidReleaseURL
        }
        let zipAsset = release.assets.first(where: {
            let lower = $0.name.lowercased()
            return lower.hasSuffix(".zip") && (lower.contains("mac") || lower.contains("apple-silicon") || lower.contains("arm64"))
        }) ?? release.assets.first(where: { $0.name.lowercased().hasSuffix(".zip") })
        guard let asset = zipAsset, let downloadURL = URL(string: asset.browserDownloadURL) else {
            throw DesktopReleaseParseError.missingZipAsset
        }

        let body = release.body ?? ""
        let expectedSHA256 = extractAssetDigest(asset.digest) ?? extractZipSHA256(from: body, assetName: asset.name)
        let title = (release.name?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap { $0.isEmpty ? nil : $0 }
            ?? "MoMo Agent v\(version)"
        let publishedAt = release.publishedAt.flatMap { ISO8601DateFormatter().date(from: $0) }
        let mirrorURLs = [DesktopReleaseMirror.zipURL(tagName: release.tagName, assetName: asset.name)].compactMap { $0 }
        return DesktopReleaseInfo(
            version: version,
            tagName: release.tagName,
            title: title,
            summaryLines: extractSummaryLines(from: body),
            releaseURL: releaseURL,
            downloadURL: downloadURL,
            mirrorDownloadURLs: mirrorURLs,
            assetName: asset.name,
            assetSizeBytes: asset.size,
            expectedSHA256: expectedSHA256,
            publishedAt: publishedAt
        )
    }

    private struct MirrorArtifact: Decodable {
        let filename: String
        let size: Int64?
        let sha256: String
        let mirrorUrl: String
        let githubUrl: String
    }

    private struct MirrorManifest: Decodable {
        let version: String
        let tag: String
        let releaseDate: String?
        let releasesUrl: String
        let zip: MirrorArtifact
    }

    static func parseMirrorManifest(_ data: Data) throws -> DesktopReleaseInfo {
        let manifest: MirrorManifest
        do {
            manifest = try JSONDecoder().decode(MirrorManifest.self, from: data)
        } catch {
            throw DesktopReleaseParseError.invalidJSON
        }
        guard let version = DesktopSemVer(parsing: manifest.version) ?? DesktopSemVer(parsing: manifest.tag) else {
            throw DesktopReleaseParseError.invalidVersion(manifest.tag)
        }
        guard let releaseURL = URL(string: manifest.releasesUrl),
              releaseURL.scheme?.lowercased() == "https",
              let githubURL = URL(string: manifest.zip.githubUrl),
              githubURL.scheme?.lowercased() == "https",
              githubURL.host?.lowercased() == "github.com",
              let mirrorURL = URL(string: manifest.zip.mirrorUrl),
              DesktopReleaseMirror.isAllowedMirrorURL(mirrorURL),
              isHexSHA256(manifest.zip.sha256) else {
            throw DesktopReleaseParseError.invalidReleaseURL
        }
        let publishedAt: Date?
        if let rawDate = manifest.releaseDate {
            let formatter = DateFormatter()
            formatter.calendar = Calendar(identifier: .gregorian)
            formatter.locale = Locale(identifier: "en_US_POSIX")
            formatter.timeZone = TimeZone(secondsFromGMT: 0)
            formatter.dateFormat = "yyyy-MM-dd"
            publishedAt = formatter.date(from: rawDate)
        } else {
            publishedAt = nil
        }
        return DesktopReleaseInfo(
            version: version,
            tagName: manifest.tag,
            title: "MoMo Agent v\(version)",
            summaryLines: [],
            releaseURL: releaseURL,
            downloadURL: githubURL,
            mirrorDownloadURLs: [mirrorURL],
            assetName: manifest.zip.filename,
            assetSizeBytes: manifest.zip.size,
            expectedSHA256: manifest.zip.sha256.lowercased(),
            publishedAt: publishedAt
        )
    }

    static func extractAssetDigest(_ digest: String?) -> String? {
        guard let digest = digest?.trimmingCharacters(in: .whitespacesAndNewlines), !digest.isEmpty else {
            return nil
        }
        let raw = digest.lowercased().hasPrefix("sha256:")
            ? String(digest.dropFirst("sha256:".count))
            : digest
        return isHexSHA256(raw) ? raw.lowercased() : nil
    }

    static func extractZipSHA256(from releaseBody: String, assetName: String? = nil) -> String? {
        let patterns: [String] = [
            assetName.map { NSRegularExpression.escapedPattern(for: $0) + #"[\s\S]{0,160}?SHA-256:\s*`?([0-9a-fA-F]{64})`?"# },
            #"\.zip`?[\s\S]{0,160}?SHA-256:\s*`?([0-9a-fA-F]{64})`?"#,
        ].compactMap { $0 }

        for pattern in patterns {
            guard let regex = try? NSRegularExpression(pattern: pattern, options: [.caseInsensitive]) else { continue }
            let range = NSRange(releaseBody.startIndex..<releaseBody.endIndex, in: releaseBody)
            if let match = regex.firstMatch(in: releaseBody, options: [], range: range),
               match.numberOfRanges > 1,
               let shaRange = Range(match.range(at: 1), in: releaseBody) {
                let candidate = String(releaseBody[shaRange]).lowercased()
                if isHexSHA256(candidate) {
                    return candidate
                }
            }
        }
        return nil
    }

    static func extractSummaryLines(from body: String, maxLines: Int = 3) -> [String] {
        var result: [String] = []
        var skippingChecksums = false
        for rawLine in body.components(separatedBy: .newlines) {
            let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if line.isEmpty { continue }
            if line.hasPrefix("##") {
                if line.localizedCaseInsensitiveContains("checksum") {
                    skippingChecksums = true
                } else {
                    skippingChecksums = false
                }
                continue
            }
            if skippingChecksums { continue }
            if line.hasPrefix("👉") || line.localizedCaseInsensitiveContains("SHA-256:") || line.hasPrefix("- Commit:") {
                continue
            }
            let cleaned: String
            if line.hasPrefix("- ") || line.hasPrefix("* ") || line.hasPrefix("• ") {
                cleaned = String(line.dropFirst(2)).trimmingCharacters(in: .whitespacesAndNewlines)
            } else {
                cleaned = line
            }
            guard !cleaned.isEmpty else { continue }
            result.append(cleaned)
            if result.count >= maxLines { break }
        }
        return result
    }

    static func sha256Hex(ofFile url: URL) throws -> String {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        while true {
            let chunk = try handle.read(upToCount: 1_048_576) ?? Data()
            if chunk.isEmpty { break }
            hasher.update(data: chunk)
        }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    private static func isHexSHA256(_ value: String) -> Bool {
        guard value.count == 64 else { return false }
        return value.unicodeScalars.allSatisfy { scalar in
            (scalar.value >= 48 && scalar.value <= 57) ||
            (scalar.value >= 65 && scalar.value <= 70) ||
            (scalar.value >= 97 && scalar.value <= 102)
        }
    }
}

enum DesktopUpdateFailurePhase: Equatable, Sendable {
    case check
    case download
    case install
}

/// Unified typed updater state machine modeled after Orca's `UpdateStatus`.
enum DesktopUpdateStatus: Equatable, Sendable {
    case idle
    case checking(userInitiated: Bool)
    case upToDate(userInitiated: Bool)
    case available(release: DesktopReleaseInfo, automaticDownload: Bool)
    case downloading(release: DesktopReleaseInfo, fraction: Double, receivedBytes: Int64, totalBytes: Int64?)
    case verifying(release: DesktopReleaseInfo)
    case readyToInstall(release: DesktopReleaseInfo, stagedAppPath: String, heldForActiveWork: Bool)
    case installing(version: String)
    case failed(
        phase: DesktopUpdateFailurePhase,
        version: String?,
        message: String,
        retryable: Bool,
        userInitiated: Bool
    )

    var versionString: String? {
        switch self {
        case .available(let release, _),
             .downloading(let release, _, _, _),
             .verifying(let release),
             .readyToInstall(let release, _, _):
            return release.version.description
        case .installing(let version):
            return version
        case .failed(_, let version, _, _, _):
            return version
        case .idle, .checking, .upToDate:
            return nil
        }
    }

    var releaseInfo: DesktopReleaseInfo? {
        switch self {
        case .available(let release, _),
             .downloading(let release, _, _, _),
             .verifying(let release),
             .readyToInstall(let release, _, _):
            return release
        case .idle, .checking, .upToDate, .installing, .failed:
            return nil
        }
    }
}

/// Pure view-model for the Settings status row, modeled after Orca's `update-status-row-model.ts`.
struct DesktopUpdateRowModel: Equatable, Sendable {
    enum Tone: Equatable, Sendable {
        case normal
        case accent
        case destructive
    }

    enum ActionKind: Equatable, Sendable {
        case check
        case download
        case restart
        case retryCheck
        case retryDownload
        case retryInstall
        case none
    }

    let statusText: String
    let tone: Tone
    let primaryAction: ActionKind
    let primaryBusy: Bool
    let showSecondaryRefresh: Bool
    let releaseNotesURL: URL?
    let detailText: String?
    let showManualDownloadLink: Bool

    static func build(status: DesktopUpdateStatus, fallbackReleaseURL: URL) -> DesktopUpdateRowModel {
        switch status {
        case .idle:
            return DesktopUpdateRowModel(
                statusText: String(localized: "随时可检查最新版本"),
                tone: .normal,
                primaryAction: .check,
                primaryBusy: false,
                showSecondaryRefresh: false,
                releaseNotesURL: nil,
                detailText: nil,
                showManualDownloadLink: false
            )
        case .checking:
            return DesktopUpdateRowModel(
                statusText: String(localized: "正在检查更新…"),
                tone: .normal,
                primaryAction: .check,
                primaryBusy: true,
                showSecondaryRefresh: false,
                releaseNotesURL: nil,
                detailText: nil,
                showManualDownloadLink: false
            )
        case .upToDate:
            return DesktopUpdateRowModel(
                statusText: String(localized: "已是最新版本"),
                tone: .normal,
                primaryAction: .check,
                primaryBusy: false,
                showSecondaryRefresh: false,
                releaseNotesURL: nil,
                detailText: nil,
                showManualDownloadLink: false
            )
        case .available(let release, _):
            return DesktopUpdateRowModel(
                statusText: String(localized: "有可用更新 v\(release.version.description)"),
                tone: .accent,
                primaryAction: .download,
                primaryBusy: false,
                showSecondaryRefresh: true,
                releaseNotesURL: release.releaseURL,
                detailText: nil,
                showManualDownloadLink: false
            )
        case .downloading(let release, let fraction, _, _):
            let pct = Int((min(max(fraction, 0), 1) * 100).rounded())
            return DesktopUpdateRowModel(
                statusText: String(localized: "正在下载 v\(release.version.description) · \(pct)%"),
                tone: .accent,
                primaryAction: .none,
                primaryBusy: true,
                showSecondaryRefresh: false,
                releaseNotesURL: release.releaseURL,
                detailText: nil,
                showManualDownloadLink: false
            )
        case .verifying(let release):
            return DesktopUpdateRowModel(
                statusText: String(localized: "正在校验 v\(release.version.description) 签名与完整性…"),
                tone: .accent,
                primaryAction: .none,
                primaryBusy: true,
                showSecondaryRefresh: false,
                releaseNotesURL: release.releaseURL,
                detailText: nil,
                showManualDownloadLink: false
            )
        case .readyToInstall(let release, _, let heldForActiveWork):
            let text = heldForActiveWork
                ? String(localized: "v\(release.version.description) 已就绪 · 当前有进行中任务，已暂缓重启")
                : String(localized: "v\(release.version.description) 已就绪，重启即可完成更新")
            return DesktopUpdateRowModel(
                statusText: text,
                tone: .accent,
                primaryAction: .restart,
                primaryBusy: false,
                showSecondaryRefresh: true,
                releaseNotesURL: release.releaseURL,
                detailText: nil,
                showManualDownloadLink: false
            )
        case .installing(let version):
            return DesktopUpdateRowModel(
                statusText: String(localized: "正在安装 v\(version) 并重启…"),
                tone: .accent,
                primaryAction: .restart,
                primaryBusy: true,
                showSecondaryRefresh: false,
                releaseNotesURL: nil,
                detailText: nil,
                showManualDownloadLink: false
            )
        case .failed(let phase, let version, let message, let retryable, _):
            let statusText: String
            let action: ActionKind
            switch phase {
            case .check:
                statusText = String(localized: "检查更新失败")
                action = retryable ? .retryCheck : .check
            case .download:
                statusText = version.map { String(localized: "下载 v\($0) 失败") } ?? String(localized: "下载更新失败")
                action = retryable ? .retryDownload : .check
            case .install:
                statusText = version.map { String(localized: "安装 v\($0) 失败") } ?? String(localized: "安装更新失败")
                action = retryable ? .retryInstall : .check
            }
            return DesktopUpdateRowModel(
                statusText: statusText,
                tone: .destructive,
                primaryAction: action,
                primaryBusy: false,
                showSecondaryRefresh: action != .check && action != .retryCheck,
                releaseNotesURL: fallbackReleaseURL,
                detailText: message,
                showManualDownloadLink: phase != .check || !retryable
            )
        }
    }
}

/// Orca-aligned background check cadence and exponential retry backoff.
enum DesktopUpdateSchedulePolicy {
    static let initialLaunchDelay: TimeInterval = 15
    static let checkInterval: TimeInterval = 24 * 60 * 60
    static let baseRetryInterval: TimeInterval = 60 * 60
    static let maxRetryInterval: TimeInterval = 6 * 60 * 60

    static func nextCheckDelay(
        now: Date,
        lastSuccessfulCheckAt: Date?,
        consecutiveFailures: Int
    ) -> TimeInterval {
        if consecutiveFailures > 0 {
            let exponent = min(consecutiveFailures - 1, 8)
            let backoff = baseRetryInterval * pow(2.0, Double(exponent))
            return min(backoff, maxRetryInterval)
        }
        guard let lastSuccessfulCheckAt else {
            return initialLaunchDelay
        }
        let elapsed = now.timeIntervalSince(lastSuccessfulCheckAt)
        if elapsed >= checkInterval {
            return initialLaunchDelay
        }
        return max(initialLaunchDelay, checkInterval - elapsed)
    }
}

/// Validates whether the running app bundle can be atomically replaced in-place.
enum DesktopInstallTargetValidation: Equatable, Sendable {
    case installable(targetBundleURL: URL)
    case unsupported(reason: String)
}

enum DesktopInstallTargetValidator {
    static func validate(
        bundleURL: URL,
        isVolumeReadOnly: Bool,
        isParentWritable: Bool,
        isBundleWritable: Bool
    ) -> DesktopInstallTargetValidation {
        let standardized = bundleURL.standardizedFileURL
        guard standardized.pathExtension == "app" else {
            return .unsupported(reason: String(localized: "当前不是标准 macOS .app 应用包，请前往下载页手动更新。"))
        }
        if isVolumeReadOnly || standardized.path.hasPrefix("/Volumes/") {
            return .unsupported(reason: String(localized: "当前正从只读磁盘映像运行，请先将 MoMo Agent 拖入「应用程序」文件夹后再使用应用内自动更新。"))
        }
        if standardized.path.contains("/DerivedData/") || standardized.path.contains("/Build/Products/") {
            return .unsupported(reason: String(localized: "当前为本地开发构建目录，不支持原地覆盖安装，请前往发布页手动下载正式版。"))
        }
        guard isParentWritable && isBundleWritable else {
            return .unsupported(reason: String(localized: "当前安装目录没有写入权限，请前往下载页手动下载安装包覆盖更新。"))
        }
        return .installable(targetBundleURL: standardized)
    }

    static func validateRunningBundle(_ bundleURL: URL = Bundle.main.bundleURL) -> DesktopInstallTargetValidation {
        let standardized = bundleURL.standardizedFileURL
        let fm = FileManager.default
        let volumeReadOnly = (try? standardized.resourceValues(forKeys: [.volumeIsReadOnlyKey]).volumeIsReadOnly) ?? false
        let parentWritable = fm.isWritableFile(atPath: standardized.deletingLastPathComponent().path)
        let bundleWritable = fm.isWritableFile(atPath: standardized.path)
        return validate(
            bundleURL: standardized,
            isVolumeReadOnly: volumeReadOnly,
            isParentWritable: parentWritable,
            isBundleWritable: bundleWritable
        )
    }

    static func shellQuote(_ value: String) -> String {
        "'" + value.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }

    /// Generates a self-deleting POSIX shell script that waits for the parent PID to exit,
    /// swaps the staged `.app` into place atomically with rollback protection, and relaunches it.
    static func makeAtomicSwapScript(
        parentPID: Int32,
        targetAppURL: URL,
        stagedAppURL: URL,
        cleanupDirectoryURL: URL?,
        scriptURL: URL
    ) -> String {
        let target = shellQuote(targetAppURL.path)
        let staged = shellQuote(stagedAppURL.path)
        let backup = shellQuote(
            targetAppURL.deletingLastPathComponent()
                .appendingPathComponent(".\(targetAppURL.lastPathComponent).backup.\(parentPID)").path
        )
        let cleanup = cleanupDirectoryURL.map { shellQuote($0.path) } ?? "''"
        let selfPath = shellQuote(scriptURL.path)
        return """
        #!/bin/sh
        set -eu
        PARENT_PID=\(parentPID)
        TARGET=\(target)
        STAGED=\(staged)
        BACKUP=\(backup)
        CLEANUP=\(cleanup)
        SELF_SCRIPT=\(selfPath)

        trap 'rm -f "$SELF_SCRIPT"' EXIT

        # Wait up to 20s for MoMo Agent and its child processes to release the bundle cleanly.
        i=0
        while kill -0 "$PARENT_PID" 2>/dev/null; do
          i=$((i + 1))
          if [ "$i" -ge 100 ]; then
            break
          fi
          sleep 0.2
        done
        sleep 0.3

        if [ ! -d "$STAGED" ]; then
          exit 1
        fi

        rm -rf "$BACKUP"
        mv "$TARGET" "$BACKUP"
        if ! mv "$STAGED" "$TARGET"; then
          mv "$BACKUP" "$TARGET" || true
          exit 1
        fi

        /usr/bin/xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null || true
        rm -rf "$BACKUP"
        if [ -n "$CLEANUP" ] && [ -d "$CLEANUP" ]; then
          rm -rf "$CLEANUP"
        fi
        /usr/bin/open -n "$TARGET" || /usr/bin/open "$TARGET"
        """
    }
}
