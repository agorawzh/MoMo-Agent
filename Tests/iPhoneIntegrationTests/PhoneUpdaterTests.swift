import Foundation
import Testing
@testable import MoMoAgent

private func makeManifestData(
    version: String = "0.8.40",
    build: Int = 166,
    channel: String = "testflight",
    url: String = "https://testflight.apple.com/join/CyXeY2MP",
    minSupportedVersion: String? = nil,
    notesZh: String? = "MoMo Agent v0.8.40（Build 166）测试更新：\n• 新增应用内轻量更新提示\n• 欢迎通过 TestFlight 截屏或邮件反馈问题",
    notesEn: String? = "MoMo Agent v0.8.40 (Build 166):\n- Added unobtrusive in-app update banner\n- Send feedback with a screenshot in TestFlight or by email.",
    schemaVersion: Int = 1
) throws -> Data {
    var notes: [String: String] = [:]
    if let notesZh { notes["zh-Hans"] = notesZh }
    if let notesEn { notes["en"] = notesEn }

    var ios: [String: Any] = [
        "channel": channel,
        "latestVersion": version,
        "latestBuild": build,
        "url": url,
        "notes": notes,
        "publishedAt": "2026-12-14T09:00:00Z",
    ]
    if let minSupportedVersion {
        ios["minSupportedVersion"] = minSupportedVersion
    }

    let root: [String: Any] = [
        "schemaVersion": schemaVersion,
        "updatedAt": "2026-12-14T09:00:00Z",
        "ios": ios,
    ]
    return try JSONSerialization.data(withJSONObject: root)
}

@Suite("PhoneUpdaterTests")
struct PhoneUpdaterTests {
    @Test func appVersionComparisonHandlesSameMarketingVersionDifferentBuild() throws {
    let v39_165 = try #require(PhoneAppVersion(versionString: "0.8.39", buildString: "165"))
    let v39_166 = try #require(PhoneAppVersion(versionString: "0.8.39", buildString: "166"))
    let v40_160 = try #require(PhoneAppVersion(versionString: "0.8.40", buildString: "160"))
    let v40Beta = try #require(PhoneAppVersion(versionString: "0.8.40-beta.1", buildString: "200"))

    #expect(v39_165 < v39_166)
    #expect(v39_166 < v40_160)
    #expect(v40Beta < v40_160)
    #expect(v39_166.releaseIdentifier == "0.8.39+166")
    #expect(v39_166.displayLabel(relativeTo: v39_165) == "v0.8.39 (166)")
    #expect(v40_160.displayLabel(relativeTo: v39_165) == "v0.8.40")
}

@Test func manifestParserValidatesSchemaURLAndExtractsSummaryLine() throws {
    let data = try makeManifestData()
    let update = try PhoneUpdateManifestParser.parse(data)

    #expect(update.version.marketingVersion.description == "0.8.40")
    #expect(update.version.build == 166)
    #expect(update.channel == .testflight)
    #expect(update.releaseIdentifier == "0.8.40+166")
    #expect(update.summaryLine(preferredLanguages: ["zh-Hans-CN"]) == "新增应用内轻量更新提示")
    #expect(update.summaryLine(preferredLanguages: ["en-US"]) == "Added unobtrusive in-app update banner")

    let urls = update.preferredOpenURLs()
    #expect(urls.map(\.absoluteString) == [
        "itms-beta://testflight.apple.com/join/CyXeY2MP",
        "https://testflight.apple.com/join/CyXeY2MP",
    ])

    let badHostData = try makeManifestData(url: "https://evil.example.com/app")
    #expect(throws: PhoneUpdateManifestError.invalidUpdateURL("https://evil.example.com/app")) {
        _ = try PhoneUpdateManifestParser.parse(badHostData)
    }

    let badSchemaData = try makeManifestData(schemaVersion: 2)
    #expect(throws: PhoneUpdateManifestError.unsupportedSchemaVersion(2)) {
        _ = try PhoneUpdateManifestParser.parse(badSchemaData)
    }
}

@Test func appStoreDistributionIgnoresTestFlightManifests() throws {
    let current = try #require(PhoneAppVersion(versionString: "0.8.39", buildString: "165"))
    let tfUpdate = try PhoneUpdateManifestParser.parse(try makeManifestData(channel: "testflight"))
    let appStoreUpdate = try PhoneUpdateManifestParser.parse(
        try makeManifestData(channel: "appstore", url: "https://apps.apple.com/app/id6845394740")
    )

    let rejectedState = PhoneUpdatePromptState.evaluate(
        current: current,
        candidate: tfUpdate,
        distribution: .appStoreProduction,
        ignoredReleaseID: nil,
        deferredReleaseID: nil
    )
    #expect(!rejectedState.isUpdateAvailable)
    #expect(!rejectedState.shouldShowBanner)
    #expect(!rejectedState.shouldShowBadge)

    let acceptedState = PhoneUpdatePromptState.evaluate(
        current: current,
        candidate: appStoreUpdate,
        distribution: .appStoreProduction,
        ignoredReleaseID: nil,
        deferredReleaseID: nil
    )
    #expect(acceptedState.isUpdateAvailable)
    #expect(acceptedState.shouldShowBanner)
    #expect(acceptedState.shouldShowBadge)
}

@MainActor
@Test func deferAndIgnoreByVersionAndBuildBehaveWithoutNagging() async throws {
    let suite = "MoMoAgent.phone-updater-test.\(UUID())"
    let defaults = try #require(UserDefaults(suiteName: suite))
    defer { defaults.removePersistentDomain(forName: suite) }

    let current = try #require(PhoneAppVersion(versionString: "0.8.39", buildString: "165"))
    let payload166 = try makeManifestData(version: "0.8.40", build: 166)
    let payload167 = try makeManifestData(version: "0.8.40", build: 167)

    let updater = PhoneUpdater(
        currentVersion: current,
        distribution: .developmentOrTestFlight,
        defaults: defaults,
        fetchManifest: { _, _ in .payload(payload166, etag: "\"etag-166\"") }
    )

    await updater.checkForUpdates(userInitiated: false).value
    #expect(updater.bannerUpdate?.releaseIdentifier == "0.8.40+166")
    #expect(updater.hasUnignoredUpdate == true)

    // 1. "稍后再说" hides banner for this launch session while keeping Settings badge.
    updater.deferCurrentUpdate()
    #expect(updater.bannerUpdate == nil)
    #expect(updater.hasUnignoredUpdate == true)
    #expect(updater.isCurrentAvailableIgnored == false)

    // Next launch restores cached available update and shows banner again since it was only deferred.
    let relaunchedAfterDefer = PhoneUpdater(
        currentVersion: current,
        distribution: .developmentOrTestFlight,
        defaults: defaults,
        fetchManifest: { _, _ in .notModified }
    )
    #expect(relaunchedAfterDefer.bannerUpdate?.releaseIdentifier == "0.8.40+166")
    #expect(relaunchedAfterDefer.hasUnignoredUpdate == true)

    // 2. "忽略此版本" persists version+build and suppresses both banner and Settings red dot.
    relaunchedAfterDefer.ignoreCurrentUpdate()
    #expect(relaunchedAfterDefer.bannerUpdate == nil)
    #expect(relaunchedAfterDefer.hasUnignoredUpdate == false)
    #expect(relaunchedAfterDefer.isCurrentAvailableIgnored == true)

    // Relaunch still suppresses 0.8.40+166 (even after 304 Not Modified recheck).
    let relaunchedAfterIgnore = PhoneUpdater(
        currentVersion: current,
        distribution: .developmentOrTestFlight,
        defaults: defaults,
        fetchManifest: { _, etag in
            #expect(etag == "\"etag-166\"")
            return .notModified
        }
    )
    #expect(relaunchedAfterIgnore.bannerUpdate == nil)
    #expect(relaunchedAfterIgnore.hasUnignoredUpdate == false)
    await relaunchedAfterIgnore.checkForUpdates(userInitiated: false).value
    #expect(relaunchedAfterIgnore.bannerUpdate == nil)
    #expect(relaunchedAfterIgnore.hasUnignoredUpdate == false)

    // 3. A newer build (0.8.40+167) supersedes the skipped 0.8.40+166 and re-enables banner & badge.
    let nextBuildUpdater = PhoneUpdater(
        currentVersion: current,
        distribution: .developmentOrTestFlight,
        defaults: defaults,
        fetchManifest: { _, _ in .payload(payload167, etag: "\"etag-167\"") }
    )
    await nextBuildUpdater.checkForUpdates(userInitiated: false).value
    #expect(nextBuildUpdater.bannerUpdate?.releaseIdentifier == "0.8.40+167")
    #expect(nextBuildUpdater.hasUnignoredUpdate == true)
    #expect(nextBuildUpdater.isCurrentAvailableIgnored == false)
}

@MainActor
@Test func automaticFailureIsSilentWhileManualFailureIsSurfacedAndURLFallsBack() async throws {
    let suite = "MoMoAgent.phone-updater-errors.\(UUID())"
    let defaults = try #require(UserDefaults(suiteName: suite))
    defer { defaults.removePersistentDomain(forName: suite) }

    let current = try #require(PhoneAppVersion(versionString: "0.8.39", buildString: "165"))
    let updater = PhoneUpdater(
        currentVersion: current,
        distribution: .developmentOrTestFlight,
        defaults: defaults,
        fetchManifest: { _, _ in throw URLError(.notConnectedToInternet) }
    )

    // Background automatic check fails silently.
    await updater.checkForUpdates(userInitiated: false).value
    #expect(updater.status == .idle)
    #expect(updater.manualFailureMessage == nil)

    // User-initiated check surfaces friendly error text.
    await updater.checkForUpdates(userInitiated: true).value
    #expect(updater.manualFailureMessage != nil)

    // Opening TestFlight link tries itms-beta:// first, then falls back to https://.
    var opened: [String] = []
    let update = try PhoneUpdateManifestParser.parse(try makeManifestData())
    let openerUpdater = PhoneUpdater(
        currentVersion: current,
        distribution: .developmentOrTestFlight,
        defaults: defaults,
        openURL: { url in
            opened.append(url.absoluteString)
            return url.scheme == "https"
        }
    )
    let ok = await openerUpdater.openUpdate(update)
    #expect(ok == true)
    #expect(opened == [
        "itms-beta://testflight.apple.com/join/CyXeY2MP",
        "https://testflight.apple.com/join/CyXeY2MP",
    ])
}

private final class LockedTestBox<Value>: @unchecked Sendable {
    private let lock = NSLock()
    private var storage: Value

    init(_ initial: Value) {
        storage = initial
    }

    var value: Value {
        get { lock.withLock { storage } }
        set { lock.withLock { storage = newValue } }
    }

    @discardableResult
    func modify<Result>(_ body: (inout Value) -> Result) -> Result {
        lock.withLock { body(&storage) }
    }
}

@MainActor
@Test func foregroundCooldownAndUpgradedBundleCleanupWorkCorrectly() async throws {
    let suite = "MoMoAgent.phone-updater-cooldown.\(UUID())"
    let defaults = try #require(UserDefaults(suiteName: suite))
    defer { defaults.removePersistentDomain(forName: suite) }

    let fetchCount = LockedTestBox(0)
    let fakeNow = LockedTestBox(Date(timeIntervalSince1970: 1_765_700_000))
    let payload166 = try makeManifestData(version: "0.8.40", build: 166)

    let updater = PhoneUpdater(
        currentVersion: try #require(PhoneAppVersion(versionString: "0.8.39", buildString: "165")),
        distribution: .developmentOrTestFlight,
        defaults: defaults,
        minimumCheckInterval: 3600,
        now: { fakeNow.value },
        fetchManifest: { _, _ in
            fetchCount.modify { $0 += 1 }
            return .payload(payload166, etag: "\"etag-166\"")
        }
    )

    // First foreground triggers check.
    let firstTask = try #require(updater.checkOnForegroundIfNeeded())
    await firstTask.value
    #expect(fetchCount.value == 1)

    // Within cooldown: does not refetch.
    fakeNow.value = fakeNow.value.addingTimeInterval(600)
    #expect(updater.checkOnForegroundIfNeeded() == nil)
    #expect(fetchCount.value == 1)

    // After cooldown: refetches.
    fakeNow.value = fakeNow.value.addingTimeInterval(3600)
    let secondTask = try #require(updater.checkOnForegroundIfNeeded())
    await secondTask.value
    #expect(fetchCount.value == 2)

    // Once user upgrades to 0.8.40 (166), cached availability is automatically cleared on launch.
    let upgraded = PhoneUpdater(
        currentVersion: try #require(PhoneAppVersion(versionString: "0.8.40", buildString: "166")),
        distribution: .developmentOrTestFlight,
        defaults: defaults,
        fetchManifest: { _, _ in .notModified }
    )
    #expect(upgraded.availableUpdate == nil)
    #expect(upgraded.bannerUpdate == nil)
    #expect(upgraded.hasUnignoredUpdate == false)
}
}
