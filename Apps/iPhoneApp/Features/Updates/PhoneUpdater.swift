import Foundation
import Observation
import OSLog
import UIKit

enum PhoneManifestFetchResult: Sendable, Equatable {
    case notModified
    case payload(Data, etag: String?)
}

enum PhoneManifestFetchError: Error, Sendable {
    case httpStatus(Int)
    case emptyPayload
}

/// Manages quiet in-app update checking against `https://momoagent.im/versions.json`.
///
/// Design invariants:
/// - Background foreground checks are throttled (6h cooldown), use `ETag` / `304 Not Modified`,
///   and fail silently without disrupting chat or surfacing network errors.
/// - Dismissal distinguishes session deferral ("稍后再说") from persisted skip ("忽略此版本",
///   keyed by `version+build`), so a user is never nagged twice about the same build.
/// - Opening TestFlight tries `itms-beta://` first and falls back to the HTTPS universal link.
@MainActor @Observable
final class PhoneUpdater {
    enum Status: Equatable {
        case idle
        case checking(userInitiated: Bool)
        case upToDate
        case available(PhoneAvailableUpdate)
        case failed(String)
    }

    static let defaultManifestURL = URL(string: "https://momoagent.im/versions.json")!

    private enum DefaultsKey {
        static let lastCheckedAt = "momo.ios.updater.lastCheckedAt"
        static let ignoredReleaseID = "momo.ios.updater.ignoredReleaseID"
        static let cachedETag = "momo.ios.updater.cachedETag"
        static let cachedPayload = "momo.ios.updater.cachedPayload"
    }

    let currentVersion: PhoneAppVersion
    let distribution: PhoneInstallDistribution
    var automaticChecksEnabled: Bool

    private(set) var status: Status = .idle
    private(set) var lastCheckedAt: Date?
    private(set) var ignoredReleaseID: String?
    private(set) var deferredReleaseID: String?

    @ObservationIgnored private let manifestURL: URL
    @ObservationIgnored private let defaults: UserDefaults
    @ObservationIgnored private let now: @Sendable () -> Date
    @ObservationIgnored private let fetchManifest: @Sendable (URL, String?) async throws -> PhoneManifestFetchResult
    @ObservationIgnored private let openURL: @MainActor (URL) async -> Bool
    @ObservationIgnored private let minimumCheckInterval: TimeInterval
    @ObservationIgnored private var checkTask: Task<Void, Never>?
    @ObservationIgnored private var checkPromotedToUserInitiated = false
    @ObservationIgnored private var lastKnownAvailable: PhoneAvailableUpdate?
    @ObservationIgnored private let logger = Logger(subsystem: "com.momoagent.ios", category: "PhoneUpdater")

    init(
        currentVersion: PhoneAppVersion = .current(),
        distribution: PhoneInstallDistribution = .detect(),
        manifestURL: URL = PhoneUpdater.defaultManifestURL,
        defaults: UserDefaults = .standard,
        automaticChecksEnabled: Bool = true,
        minimumCheckInterval: TimeInterval = PhoneUpdateSchedulePolicy.automaticCheckInterval,
        now: @escaping @Sendable () -> Date = Date.init,
        fetchManifest: (@Sendable (URL, String?) async throws -> PhoneManifestFetchResult)? = nil,
        openURL: (@MainActor (URL) async -> Bool)? = nil
    ) {
        self.currentVersion = currentVersion
        self.distribution = distribution
        self.manifestURL = manifestURL
        self.defaults = defaults
        self.automaticChecksEnabled = automaticChecksEnabled
        self.minimumCheckInterval = minimumCheckInterval
        self.now = now
        self.fetchManifest = fetchManifest ?? Self.liveFetchManifest
        self.openURL = openURL ?? { url in
            await UIApplication.shared.open(url)
        }

        if let timestamp = defaults.object(forKey: DefaultsKey.lastCheckedAt) as? Double, timestamp > 0 {
            self.lastCheckedAt = Date(timeIntervalSince1970: timestamp)
        }
        self.ignoredReleaseID = defaults.string(forKey: DefaultsKey.ignoredReleaseID)

        restoreCachedAvailability()
    }

    var promptState: PhoneUpdatePromptState {
        PhoneUpdatePromptState.evaluate(
            current: currentVersion,
            candidate: availableUpdate,
            distribution: distribution,
            ignoredReleaseID: ignoredReleaseID,
            deferredReleaseID: deferredReleaseID
        )
    }

    var availableUpdate: PhoneAvailableUpdate? {
        if case .available(let update) = status {
            return update
        }
        return lastKnownAvailable
    }

    var bannerUpdate: PhoneAvailableUpdate? {
        promptState.shouldShowBanner ? promptState.availableUpdate : nil
    }

    var hasUnignoredUpdate: Bool {
        promptState.shouldShowBadge
    }

    var isCurrentAvailableIgnored: Bool {
        promptState.isIgnored
    }

    var isChecking: Bool {
        if case .checking = status { return true }
        return false
    }

    var isCheckingManually: Bool {
        if case .checking(let userInitiated) = status { return userInitiated }
        return false
    }

    var manualFailureMessage: String? {
        if case .failed(let message) = status { return message }
        return nil
    }

    @discardableResult
    func checkOnForegroundIfNeeded() -> Task<Void, Never>? {
        guard automaticChecksEnabled else { return nil }
        guard PhoneUpdateSchedulePolicy.shouldRunAutomaticCheck(
            lastCheckedAt: lastCheckedAt,
            now: now(),
            minimumInterval: minimumCheckInterval
        ) else {
            return nil
        }
        return checkForUpdates(userInitiated: false)
    }

    @discardableResult
    func checkForUpdates(userInitiated: Bool) -> Task<Void, Never> {
        if let existing = checkTask {
            if userInitiated {
                checkPromotedToUserInitiated = true
                status = .checking(userInitiated: true)
            }
            return existing
        }

        checkPromotedToUserInitiated = userInitiated
        let previousAvailable = lastKnownAvailable
        status = .checking(userInitiated: userInitiated)

        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                self.checkTask = nil
                self.checkPromotedToUserInitiated = false
            }

            let manifestURL = self.manifestURL
            let cachedETag = self.defaults.string(forKey: DefaultsKey.cachedETag)
            let fetcher = self.fetchManifest

            do {
                let result = try await fetcher(manifestURL, cachedETag)
                let data: Data
                switch result {
                case .payload(let freshData, let etag):
                    data = freshData
                    self.defaults.set(freshData, forKey: DefaultsKey.cachedPayload)
                    if let etag, !etag.isEmpty {
                        self.defaults.set(etag, forKey: DefaultsKey.cachedETag)
                    }
                case .notModified:
                    if let cached = self.defaults.data(forKey: DefaultsKey.cachedPayload) {
                        data = cached
                    } else {
                        // Cache was cleared while ETag remained; refetch unconditionally once.
                        let retry = try await fetcher(manifestURL, nil)
                        guard case .payload(let freshData, let etag) = retry else {
                            throw PhoneManifestFetchError.emptyPayload
                        }
                        data = freshData
                        self.defaults.set(freshData, forKey: DefaultsKey.cachedPayload)
                        if let etag, !etag.isEmpty {
                            self.defaults.set(etag, forKey: DefaultsKey.cachedETag)
                        }
                    }
                }

                let parsed = try PhoneUpdateManifestParser.parse(data)
                let checkedAt = self.now()
                self.lastCheckedAt = checkedAt
                self.defaults.set(checkedAt.timeIntervalSince1970, forKey: DefaultsKey.lastCheckedAt)
                self.applyParsedManifest(parsed)
            } catch is CancellationError {
                self.restoreStatusAfterSilentAbort(previousAvailable: previousAvailable)
            } catch {
                self.logger.notice("iPhone update check failed: \(error.localizedDescription, privacy: .public)")
                if self.checkPromotedToUserInitiated {
                    self.status = .failed(Self.friendlyErrorMessage(for: error))
                } else {
                    self.restoreStatusAfterSilentAbort(previousAvailable: previousAvailable)
                }
            }
        }
        checkTask = task
        return task
    }

    /// Dismisses the top banner for the remainder of the current launch session ("稍后再说").
    /// The Settings badge remains visible so the user can update whenever convenient.
    func deferCurrentUpdate() {
        guard let update = availableUpdate else { return }
        deferredReleaseID = update.releaseIdentifier
    }

    /// Persistently skips the currently available `version + build` ("忽略此版本").
    /// Hides both the top banner and the Settings badge until a newer release ships.
    func ignoreCurrentUpdate() {
        guard let update = availableUpdate else { return }
        let releaseID = update.releaseIdentifier
        ignoredReleaseID = releaseID
        deferredReleaseID = releaseID
        defaults.set(releaseID, forKey: DefaultsKey.ignoredReleaseID)
    }

    /// Restores notifications/badge for a previously ignored version (invoked from update detail sheet).
    func restoreIgnoredUpdate() {
        ignoredReleaseID = nil
        deferredReleaseID = nil
        defaults.removeObject(forKey: DefaultsKey.ignoredReleaseID)
    }

    @discardableResult
    func openUpdate(_ update: PhoneAvailableUpdate) async -> Bool {
        for url in update.preferredOpenURLs() {
            if await openURL(url) {
                return true
            }
        }
        return false
    }

    private func restoreCachedAvailability() {
        guard let cached = defaults.data(forKey: DefaultsKey.cachedPayload) else { return }
        guard let parsed = try? PhoneUpdateManifestParser.parse(cached) else {
            defaults.removeObject(forKey: DefaultsKey.cachedPayload)
            defaults.removeObject(forKey: DefaultsKey.cachedETag)
            return
        }
        if distribution.accepts(channel: parsed.channel), parsed.version > currentVersion {
            lastKnownAvailable = parsed
            status = .available(parsed)
        } else {
            // The user has already updated past the cached release; clear obsolete state.
            lastKnownAvailable = nil
            clearObsoleteIgnoredRelease(ifMatchingOrOlderThan: parsed.releaseIdentifier)
        }
    }

    private func applyParsedManifest(_ candidate: PhoneAvailableUpdate) {
        if distribution.accepts(channel: candidate.channel), candidate.version > currentVersion {
            lastKnownAvailable = candidate
            status = .available(candidate)
            if let ignoredReleaseID, ignoredReleaseID != candidate.releaseIdentifier {
                // A newer build arrived after a previously ignored release; clear stale skip key.
                self.ignoredReleaseID = nil
                defaults.removeObject(forKey: DefaultsKey.ignoredReleaseID)
            }
            if let deferredReleaseID, deferredReleaseID != candidate.releaseIdentifier {
                self.deferredReleaseID = nil
            }
        } else {
            lastKnownAvailable = nil
            status = .upToDate
            if ignoredReleaseID != nil {
                ignoredReleaseID = nil
                defaults.removeObject(forKey: DefaultsKey.ignoredReleaseID)
            }
            deferredReleaseID = nil
        }
    }

    private func clearObsoleteIgnoredRelease(ifMatchingOrOlderThan releaseID: String) {
        if ignoredReleaseID == releaseID {
            ignoredReleaseID = nil
            defaults.removeObject(forKey: DefaultsKey.ignoredReleaseID)
        }
    }

    private func restoreStatusAfterSilentAbort(previousAvailable: PhoneAvailableUpdate?) {
        if let previousAvailable {
            lastKnownAvailable = previousAvailable
            status = .available(previousAvailable)
        } else {
            status = .idle
        }
    }

    private static func friendlyErrorMessage(for error: Error) -> String {
        if let urlError = error as? URLError {
            switch urlError.code {
            case .notConnectedToInternet, .networkConnectionLost, .dataNotAllowed:
                return String(localized: "当前网络不可用，请检查网络连接后重试。")
            case .timedOut:
                return String(localized: "连接更新服务超时，请稍后再试。")
            default:
                return String(localized: "暂时无法连接更新服务，请稍后再试。")
            }
        }
        if error is PhoneUpdateManifestError {
            return String(localized: "更新信息格式异常，请稍后再试。")
        }
        return String(localized: "暂时无法检查更新，请稍后再试。")
    }

    private static let liveSession: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 12
        config.timeoutIntervalForResource = 18
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.waitsForConnectivity = false
        return URLSession(configuration: config)
    }()

    private static func liveFetchManifest(url: URL, etag: String?) async throws -> PhoneManifestFetchResult {
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("MoMoAgent-iOS/\(PhoneAppVersion.current().marketingVersion.description)", forHTTPHeaderField: "User-Agent")
        if let etag, !etag.isEmpty {
            request.setValue(etag, forHTTPHeaderField: "If-None-Match")
        }

        let (data, response) = try await liveSession.data(for: request)
        guard let http = response as? HTTPURLResponse else {
            throw PhoneManifestFetchError.emptyPayload
        }
        if http.statusCode == 304 {
            return .notModified
        }
        guard (200..<300).contains(http.statusCode) else {
            throw PhoneManifestFetchError.httpStatus(http.statusCode)
        }
        guard !data.isEmpty else {
            throw PhoneManifestFetchError.emptyPayload
        }
        return .payload(data, etag: http.value(forHTTPHeaderField: "ETag"))
    }
}
