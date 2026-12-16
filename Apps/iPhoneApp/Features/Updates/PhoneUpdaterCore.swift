import Foundation

/// Semantic version (`major.minor.patch`, optional prerelease) used for iPhone update comparison.
struct PhoneSemVer: Equatable, Comparable, Hashable, Sendable, CustomStringConvertible {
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
        let prerelease = preSplit.count > 1 ? String(preSplit[1]) : nil
        if let prerelease, prerelease.isEmpty {
            return nil
        }
        self.init(major: major, minor: minor, patch: patch, prerelease: prerelease)
    }

    var description: String {
        if let prerelease {
            return "\(major).\(minor).\(patch)-\(prerelease)"
        }
        return "\(major).\(minor).\(patch)"
    }

    static func < (lhs: PhoneSemVer, rhs: PhoneSemVer) -> Bool {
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
        case (let l?, let r?):
            return comparePrerelease(l, r)
        }
    }

    private static func comparePrerelease(_ lhs: String, _ rhs: String) -> Bool {
        let lParts = lhs.split(separator: ".", omittingEmptySubsequences: false)
        let rParts = rhs.split(separator: ".", omittingEmptySubsequences: false)
        for index in 0..<min(lParts.count, rParts.count) {
            let l = String(lParts[index])
            let r = String(rParts[index])
            if l == r { continue }
            switch (Int(l), Int(r)) {
            case (let li?, let ri?):
                return li < ri
            case (_?, nil):
                return true
            case (nil, _?):
                return false
            case (nil, nil):
                return l < r
            }
        }
        return lParts.count < rParts.count
    }
}

/// Pair of iOS marketing version (`CFBundleShortVersionString`) and integer build (`CFBundleVersion`).
///
/// Ordering compares `marketingVersion` first and breaks ties using `build`, so same-version
/// TestFlight hotfix builds (e.g. `0.8.39 (166)` over `0.8.39 (165)`) are detected accurately.
struct PhoneAppVersion: Equatable, Comparable, Hashable, Sendable, CustomStringConvertible {
    let marketingVersion: PhoneSemVer
    let build: Int

    init(marketingVersion: PhoneSemVer, build: Int) {
        self.marketingVersion = marketingVersion
        self.build = max(0, build)
    }

    init?(versionString: String, buildString: String) {
        guard let semVer = PhoneSemVer(parsing: versionString) else { return nil }
        let trimmedBuild = buildString.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let parsedBuild = Int(trimmedBuild), parsedBuild > 0 else { return nil }
        self.init(marketingVersion: semVer, build: parsedBuild)
    }

    static func current(bundle: Bundle = .main) -> PhoneAppVersion {
        let rawVersion = (bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "0.0.0"
        let rawBuild = (bundle.object(forInfoDictionaryKey: "CFBundleVersion") as? String) ?? "0"
        let semVer = PhoneSemVer(parsing: rawVersion) ?? PhoneSemVer(major: 0, minor: 0, patch: 0)
        let build = Int(rawBuild.trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        return PhoneAppVersion(marketingVersion: semVer, build: max(0, build))
    }

    /// Stable persistence key (`version+build`) used for "ignore this version" and session deferral.
    var releaseIdentifier: String {
        "\(marketingVersion.description)+\(build)"
    }

    var description: String {
        fullDisplayLabel
    }

    var fullDisplayLabel: String {
        if build > 0 {
            return "v\(marketingVersion.description) (\(build))"
        }
        return "v\(marketingVersion.description)"
    }

    /// Concise display label; appends build number when marketing versions match so users see why a build is newer.
    func displayLabel(relativeTo current: PhoneAppVersion? = nil) -> String {
        if let current, current.marketingVersion == marketingVersion, build > 0 {
            return "v\(marketingVersion.description) (\(build))"
        }
        return "v\(marketingVersion.description)"
    }

    static func < (lhs: PhoneAppVersion, rhs: PhoneAppVersion) -> Bool {
        if lhs.marketingVersion != rhs.marketingVersion {
            return lhs.marketingVersion < rhs.marketingVersion
        }
        return lhs.build < rhs.build
    }
}

enum PhoneUpdateChannel: String, Codable, Equatable, Hashable, Sendable {
    case testflight
    case appstore
}

enum PhoneInstallDistribution: Equatable, Sendable {
    case developmentOrTestFlight
    case appStoreProduction

    static func detect(bundle: Bundle = .main) -> PhoneInstallDistribution {
        #if DEBUG
        return .developmentOrTestFlight
        #else
        if bundle.appStoreReceiptURL?.lastPathComponent == "sandboxReceipt" {
            return .developmentOrTestFlight
        }
        return .appStoreProduction
        #endif
    }

    /// Never prompt App Store production installs with TestFlight beta links.
    func accepts(channel: PhoneUpdateChannel) -> Bool {
        switch self {
        case .developmentOrTestFlight:
            return true
        case .appStoreProduction:
            return channel == .appstore
        }
    }
}

struct PhoneAvailableUpdate: Equatable, Sendable {
    let version: PhoneAppVersion
    let channel: PhoneUpdateChannel
    let minSupportedVersion: PhoneSemVer?
    let updateURL: URL
    let notesZh: String?
    let notesEn: String?
    let publishedAt: Date?

    var releaseIdentifier: String {
        version.releaseIdentifier
    }

    func isBelowMinimumSupported(current: PhoneAppVersion) -> Bool {
        guard let minSupportedVersion else { return false }
        return current.marketingVersion < minSupportedVersion
    }

    func localizedNotes(preferredLanguages: [String] = Locale.preferredLanguages) -> String? {
        let prefersChinese = preferredLanguages.first?.lowercased().hasPrefix("zh") ?? true
        if prefersChinese {
            return notesZh ?? notesEn
        }
        return notesEn ?? notesZh
    }

    /// Single concise highlight line suitable for a compact banner subtitle.
    func summaryLine(preferredLanguages: [String] = Locale.preferredLanguages) -> String? {
        guard let raw = localizedNotes(preferredLanguages: preferredLanguages) else { return nil }
        let lines = raw
            .split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        guard !lines.isEmpty else { return nil }

        let meaningful = lines.first { line in
            let lower = line.lowercased()
            if lower.hasPrefix("momo agent v") || lower.hasPrefix("momo v") {
                return false
            }
            if lower.contains("欢迎通过 testflight") || lower.contains("send feedback with a screenshot") {
                return false
            }
            return true
        } ?? lines.first

        guard var selected = meaningful else { return nil }
        for prefix in ["• ", "- ", "* ", "· "] {
            if selected.hasPrefix(prefix) {
                selected = String(selected.dropFirst(prefix.count)).trimmingCharacters(in: .whitespaces)
                break
            }
        }
        return selected.isEmpty ? nil : selected
    }

    /// Ordered candidate URLs to hand to `UIApplication.shared.open(_:)`.
    ///
    /// For TestFlight links, tries `itms-beta://` first to jump straight into the TestFlight app
    /// without a Safari detour, falling back to the standard HTTPS universal link if TestFlight
    /// is not installed or unavailable.
    func preferredOpenURLs() -> [URL] {
        guard channel == .testflight,
              updateURL.host?.lowercased() == "testflight.apple.com",
              var components = URLComponents(url: updateURL, resolvingAgainstBaseURL: false) else {
            return [updateURL]
        }
        components.scheme = "itms-beta"
        if let direct = components.url {
            return [direct, updateURL]
        }
        return [updateURL]
    }
}

enum PhoneUpdateManifestError: Error, Equatable, Sendable {
    case invalidJSON
    case unsupportedSchemaVersion(Int)
    case missingIOSManifest
    case invalidVersion(String)
    case invalidBuild
    case unsupportedChannel(String)
    case invalidUpdateURL(String)
}

enum PhoneUpdateManifestParser {
    static let allowedHosts: Set<String> = [
        "testflight.apple.com",
        "apps.apple.com",
        "momoagent.im",
        "github.com",
    ]

    private struct ManifestDTO: Decodable {
        let schemaVersion: Int
        let ios: IOSDTO?
    }

    private struct IOSDTO: Decodable {
        let channel: String?
        let latestVersion: String
        let latestBuild: Int
        let minSupportedVersion: String?
        let url: String
        let notes: [String: String]?
        let publishedAt: String?
    }

    static func parse(_ data: Data) throws -> PhoneAvailableUpdate {
        let dto: ManifestDTO
        do {
            dto = try JSONDecoder().decode(ManifestDTO.self, from: data)
        } catch {
            throw PhoneUpdateManifestError.invalidJSON
        }
        guard dto.schemaVersion == 1 else {
            throw PhoneUpdateManifestError.unsupportedSchemaVersion(dto.schemaVersion)
        }
        guard let ios = dto.ios else {
            throw PhoneUpdateManifestError.missingIOSManifest
        }
        guard let semVer = PhoneSemVer(parsing: ios.latestVersion) else {
            throw PhoneUpdateManifestError.invalidVersion(ios.latestVersion)
        }
        guard ios.latestBuild > 0 else {
            throw PhoneUpdateManifestError.invalidBuild
        }
        let rawChannel = (ios.channel ?? PhoneUpdateChannel.testflight.rawValue)
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        guard let channel = PhoneUpdateChannel(rawValue: rawChannel) else {
            throw PhoneUpdateManifestError.unsupportedChannel(rawChannel)
        }
        guard let updateURL = validatedUpdateURL(ios.url) else {
            throw PhoneUpdateManifestError.invalidUpdateURL(ios.url)
        }

        let minSupported: PhoneSemVer?
        if let rawMin = ios.minSupportedVersion?.trimmingCharacters(in: .whitespacesAndNewlines),
           !rawMin.isEmpty {
            guard let parsedMin = PhoneSemVer(parsing: rawMin) else {
                throw PhoneUpdateManifestError.invalidVersion(rawMin)
            }
            minSupported = parsedMin
        } else {
            minSupported = nil
        }

        let notesZh = cleanNote(ios.notes?["zh-Hans"] ?? ios.notes?["zh-CN"] ?? ios.notes?["zh"])
        let notesEn = cleanNote(ios.notes?["en"] ?? ios.notes?["en-US"])
        let publishedAt = parseISODate(ios.publishedAt)

        return PhoneAvailableUpdate(
            version: PhoneAppVersion(marketingVersion: semVer, build: ios.latestBuild),
            channel: channel,
            minSupportedVersion: minSupported,
            updateURL: updateURL,
            notesZh: notesZh,
            notesEn: notesEn,
            publishedAt: publishedAt
        )
    }

    static func validatedUpdateURL(_ raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let url = URL(string: trimmed),
              url.scheme?.lowercased() == "https",
              let host = url.host?.lowercased(),
              allowedHosts.contains(host) else {
            return nil
        }
        return url
    }

    private static func cleanNote(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let cleaned = raw
            .replacingOccurrences(of: "\r\n", with: "\n")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return cleaned.isEmpty ? nil : cleaned
    }

    private static func parseISODate(_ raw: String?) -> Date? {
        guard let raw else { return nil }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = fractional.date(from: trimmed) {
            return date
        }
        let standard = ISO8601DateFormatter()
        standard.formatOptions = [.withInternetDateTime]
        return standard.date(from: trimmed)
    }
}

/// Pure UI visibility policy derived from current app version, candidate release, and user dismissal state.
struct PhoneUpdatePromptState: Equatable, Sendable {
    let availableUpdate: PhoneAvailableUpdate?
    let isIgnored: Bool
    let isDeferred: Bool
    let isBelowMinimumSupported: Bool

    var isUpdateAvailable: Bool { availableUpdate != nil }
    var shouldShowBanner: Bool { isUpdateAvailable && !isIgnored && !isDeferred }
    var shouldShowBadge: Bool { isUpdateAvailable && !isIgnored }

    static func evaluate(
        current: PhoneAppVersion,
        candidate: PhoneAvailableUpdate?,
        distribution: PhoneInstallDistribution,
        ignoredReleaseID: String?,
        deferredReleaseID: String?
    ) -> PhoneUpdatePromptState {
        guard let candidate,
              distribution.accepts(channel: candidate.channel),
              candidate.version > current else {
            return PhoneUpdatePromptState(
                availableUpdate: nil,
                isIgnored: false,
                isDeferred: false,
                isBelowMinimumSupported: false
            )
        }
        let belowMin = candidate.isBelowMinimumSupported(current: current)
        let ignored = !belowMin && ignoredReleaseID == candidate.releaseIdentifier
        let deferred = deferredReleaseID == candidate.releaseIdentifier
        return PhoneUpdatePromptState(
            availableUpdate: candidate,
            isIgnored: ignored,
            isDeferred: deferred,
            isBelowMinimumSupported: belowMin
        )
    }
}

enum PhoneUpdateSchedulePolicy {
    static let automaticCheckInterval: TimeInterval = 6 * 60 * 60

    static func shouldRunAutomaticCheck(
        lastCheckedAt: Date?,
        now: Date,
        minimumInterval: TimeInterval = automaticCheckInterval
    ) -> Bool {
        guard let lastCheckedAt else { return true }
        let elapsed = now.timeIntervalSince(lastCheckedAt)
        if elapsed < 0 { return true }
        return elapsed >= minimumInterval
    }
}
