import AppKit
import Foundation
import Observation

/// Native macOS automatic and manual updater for MoMo Agent, modeled after Orca's
/// 3-mode scheduling, silent background verification, active-work deferral, and atomic swap flow.
@MainActor @Observable
final class DesktopUpdater {
    static let latestReleaseAPIURL = URL(string: "https://api.github.com/repos/Miri-Labs/MoMo-Agent/releases/latest")!
    static let latestReleaseWebURL = URL(string: "https://github.com/Miri-Labs/MoMo-Agent/releases/latest")!
    static let websiteDownloadURL = URL(string: "https://momoagent.im/download/")!

    private enum DefaultsKey {
        static let mode = "momo.updater.automaticMode"
        static let lastCheckedAt = "momo.updater.lastCheckedAt"
        static let dismissedVersion = "momo.updater.dismissedVersion"
        static let cachedETag = "momo.updater.githubETag"
        static let cachedPayload = "momo.updater.githubPayload"
    }

    var automaticMode: DesktopAutomaticUpdateMode {
        didSet {
            guard oldValue != automaticMode else { return }
            UserDefaults.standard.set(automaticMode.rawValue, forKey: DefaultsKey.mode)
            if automaticMode == .off {
                schedulerTask?.cancel()
                schedulerTask = nil
            } else {
                rescheduleBackgroundChecks()
                if automaticMode == .auto,
                   case .available(let release, _) = status {
                    startDownload(release: release, automatic: true)
                }
            }
        }
    }

    private(set) var status: DesktopUpdateStatus = .idle
    private(set) var lastCheckedAt: Date?
    var dismissedVersion: String? {
        didSet {
            UserDefaults.standard.set(dismissedVersion, forKey: DefaultsKey.dismissedVersion)
        }
    }
    var isCardCollapsed = false
    private var autoDismissedUpToDate = false

    let currentVersionString: String
    let currentBuildString: String
    let currentSemVer: DesktopSemVer?

    @ObservationIgnored private var hasActiveWorkProvider: (() -> Bool)?
    @ObservationIgnored private var isPreviewMode = false
    @ObservationIgnored private var schedulerTask: Task<Void, Never>?
    @ObservationIgnored private var checkTask: Task<Void, Never>?
    @ObservationIgnored private var downloadTask: Task<Void, Never>?
    @ObservationIgnored private var activeDownloadHandle: DesktopDownloadHandle?
    @ObservationIgnored private var autoDismissTask: Task<Void, Never>?
    @ObservationIgnored private var checkPromotedToUserInitiated = false
    @ObservationIgnored private var consecutiveCheckFailures = 0
    @ObservationIgnored private var lastKnownRelease: DesktopReleaseInfo?
    @ObservationIgnored private var lastStagedAppPath: String?
    @ObservationIgnored private let apiSession: URLSession

    init(bundle: Bundle = .main) {
        let short = (bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? "0.0.0"
        let build = (bundle.object(forInfoDictionaryKey: "CFBundleVersion") as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        self.currentVersionString = short
        self.currentBuildString = build
        self.currentSemVer = DesktopSemVer(parsing: short)

        let rawMode = UserDefaults.standard.string(forKey: DefaultsKey.mode)
        self.automaticMode = rawMode.flatMap(DesktopAutomaticUpdateMode.init(rawValue:)) ?? .auto
        if let ts = UserDefaults.standard.object(forKey: DefaultsKey.lastCheckedAt) as? Double, ts > 0 {
            self.lastCheckedAt = Date(timeIntervalSince1970: ts)
        }
        self.dismissedVersion = UserDefaults.standard.string(forKey: DefaultsKey.dismissedVersion)

        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 20
        config.timeoutIntervalForResource = 30
        self.apiSession = URLSession(configuration: config)
    }

    var formattedCurrentVersion: String {
        currentBuildString.isEmpty ? "v\(currentVersionString)" : "v\(currentVersionString) (\(currentBuildString))"
    }

    var rowModel: DesktopUpdateRowModel {
        DesktopUpdateRowModel.build(
            status: status,
            fallbackReleaseURL: lastKnownRelease?.releaseURL ?? Self.latestReleaseWebURL
        )
    }

    /// True when the app-wide bottom-right Orca-style floating update card should be visible.
    var isFloatingCardVisible: Bool {
        guard !isCardCollapsed else { return false }
        switch status {
        case .idle:
            return false
        case .checking(let userInitiated):
            return userInitiated
        case .upToDate(let userInitiated):
            return userInitiated && !autoDismissedUpToDate
        case .available(let release, _):
            return dismissedVersion != release.version.description
        case .downloading, .verifying, .readyToInstall, .installing:
            return true
        case .failed(let phase, _, _, _, let userInitiated):
            return userInitiated || phase != .check
        }
    }

    /// True when an active update notice/progress was collapsed or dismissed into the sidebar rail badge.
    var hasCollapsedOrPendingSidebarBadge: Bool {
        switch status {
        case .available(let release, _):
            return isCardCollapsed || dismissedVersion == release.version.description
        case .downloading, .verifying, .readyToInstall:
            return isCardCollapsed
        case .failed(let phase, _, _, _, _):
            return isCardCollapsed && phase != .check
        default:
            return false
        }
    }

    var sidebarBadgeTooltip: String {
        switch status {
        case .available(let release, _):
            return String(localized: "发现新版本 v\(release.version.description)，点击查看")
        case .downloading(let release, let fraction, _, _):
            let pct = Int((min(max(fraction, 0), 1) * 100).rounded())
            return String(localized: "正在下载 v\(release.version.description) (\(pct)%)")
        case .verifying(let release):
            return String(localized: "正在校验 v\(release.version.description)")
        case .readyToInstall(let release, _, _):
            return String(localized: "v\(release.version.description) 已就绪，点击重启更新")
        default:
            return String(localized: "应用更新")
        }
    }

    func start(isPreview: Bool, hasActiveWork: @escaping () -> Bool) {
        self.isPreviewMode = isPreview
        self.hasActiveWorkProvider = hasActiveWork
        guard !isPreview else { return }
        cleanupStaleUpdateCaches()
        if automaticMode != .off {
            rescheduleBackgroundChecks()
        }
    }

    func stop() {
        schedulerTask?.cancel()
        schedulerTask = nil
        checkTask?.cancel()
        checkTask = nil
        downloadTask?.cancel()
        downloadTask = nil
        activeDownloadHandle?.cancel()
        activeDownloadHandle = nil
        autoDismissTask?.cancel()
        autoDismissTask = nil
        apiSession.invalidateAndCancel()
    }

    func expandFloatingCard() {
        isCardCollapsed = false
        if case .available(let release, _) = status, dismissedVersion == release.version.description {
            dismissedVersion = nil
        }
    }

    func collapseFloatingCard() {
        isCardCollapsed = true
    }

    func dismissCurrentOffer() {
        switch status {
        case .available(let release, _):
            dismissedVersion = release.version.description
        case .upToDate:
            autoDismissedUpToDate = true
        case .failed:
            isCardCollapsed = true
        default:
            isCardCollapsed = true
        }
    }

    func openReleaseNotes() {
        let url = status.releaseInfo?.releaseURL ?? lastKnownRelease?.releaseURL ?? Self.latestReleaseWebURL
        NSWorkspace.shared.open(url)
    }

    func openManualDownloadPage() {
        let url = status.releaseInfo?.releaseURL ?? lastKnownRelease?.releaseURL ?? Self.websiteDownloadURL
        NSWorkspace.shared.open(url)
    }

    /// Manually or automatically checks GitHub Releases for a newer macOS release.
    func checkForUpdates(userInitiated: Bool) {
        if case .downloading = status {
            if userInitiated { isCardCollapsed = false }
            return
        }
        if case .verifying = status {
            if userInitiated { isCardCollapsed = false }
            return
        }
        if case .installing = status { return }

        if checkTask != nil {
            if userInitiated {
                checkPromotedToUserInitiated = true
                isCardCollapsed = false
                autoDismissedUpToDate = false
                status = .checking(userInitiated: true)
            }
            return
        }

        if userInitiated {
            isCardCollapsed = false
            autoDismissedUpToDate = false
            autoDismissTask?.cancel()
        }
        checkPromotedToUserInitiated = userInitiated
        status = .checking(userInitiated: userInitiated)

        checkTask = Task { [weak self] in
            guard let self else { return }
            defer {
                self.checkTask = nil
                self.rescheduleBackgroundChecks()
            }
            do {
                let release = try await self.fetchLatestRelease()
                guard !Task.isCancelled else { return }
                let now = Date()
                self.lastCheckedAt = now
                UserDefaults.standard.set(now.timeIntervalSince1970, forKey: DefaultsKey.lastCheckedAt)
                self.consecutiveCheckFailures = 0

                let effectiveUserInitiated = self.checkPromotedToUserInitiated
                if let current = self.currentSemVer, release.version <= current {
                    self.status = .upToDate(userInitiated: effectiveUserInitiated)
                    if effectiveUserInitiated {
                        self.scheduleUpToDateAutoDismiss()
                    }
                    return
                }

                self.lastKnownRelease = release
                if effectiveUserInitiated && self.dismissedVersion == release.version.description {
                    self.dismissedVersion = nil
                }

                // Reuse already verified staged bundle if this exact version is ready on disk.
                if let existingStaged = self.existingVerifiedStagedApp(for: release) {
                    self.lastStagedAppPath = existingStaged.path
                    self.status = .readyToInstall(
                        release: release,
                        stagedAppPath: existingStaged.path,
                        heldForActiveWork: self.hasActiveWorkProvider?() == true
                    )
                    return
                }

                let shouldAutoDownload = !effectiveUserInitiated && self.automaticMode == .auto
                self.status = .available(release: release, automaticDownload: shouldAutoDownload)
                if shouldAutoDownload {
                    self.startDownload(release: release, automatic: true)
                }
            } catch is CancellationError {
                return
            } catch {
                self.consecutiveCheckFailures += 1
                let effectiveUserInitiated = self.checkPromotedToUserInitiated
                self.status = .failed(
                    phase: .check,
                    version: nil,
                    message: error.localizedDescription,
                    retryable: true,
                    userInitiated: effectiveUserInitiated
                )
            }
        }
    }

    func downloadAvailableUpdate() {
        let target: DesktopReleaseInfo?
        switch status {
        case .available(let release, _):
            target = release
        case .failed(.download, _, _, _, _):
            target = lastKnownRelease
        default:
            target = lastKnownRelease
        }
        guard let release = target else {
            checkForUpdates(userInitiated: true)
            return
        }
        isCardCollapsed = false
        startDownload(release: release, automatic: false)
    }

    func cancelDownload() {
        downloadTask?.cancel()
        downloadTask = nil
        activeDownloadHandle?.cancel()
        activeDownloadHandle = nil
        if let release = lastKnownRelease {
            status = .available(release: release, automaticDownload: false)
        } else {
            status = .idle
        }
    }

    /// Gracefully shuts down MoMo child processes, swaps the verified `.app` bundle atomically, and relaunches.
    func restartAndInstall(beforeQuit: () -> Void) {
        let release: DesktopReleaseInfo
        let stagedPath: String
        switch status {
        case .readyToInstall(let rel, let path, _):
            release = rel
            stagedPath = path
        case .failed(.install, _, _, _, _):
            guard let rel = lastKnownRelease, let path = lastStagedAppPath else {
                checkForUpdates(userInitiated: true)
                return
            }
            release = rel
            stagedPath = path
        default:
            return
        }

        let stagedURL = URL(fileURLWithPath: stagedPath)
        guard FileManager.default.fileExists(atPath: stagedURL.path) else {
            lastStagedAppPath = nil
            status = .failed(
                phase: .download,
                version: release.version.description,
                message: String(localized: "已下载的更新文件不存在，请重新下载。"),
                retryable: true,
                userInitiated: true
            )
            return
        }

        switch DesktopInstallTargetValidator.validateRunningBundle() {
        case .unsupported(let reason):
            status = .failed(
                phase: .install,
                version: release.version.description,
                message: reason,
                retryable: false,
                userInitiated: true
            )
            return
        case .installable(let targetAppURL):
            status = .installing(version: release.version.description)
            let scriptURL = FileManager.default.temporaryDirectory
                .appendingPathComponent("momo-updater-\(UUID().uuidString).sh")
            let cleanupDir = stagedURL.deletingLastPathComponent()
            let script = DesktopInstallTargetValidator.makeAtomicSwapScript(
                parentPID: ProcessInfo.processInfo.processIdentifier,
                targetAppURL: targetAppURL,
                stagedAppURL: stagedURL,
                cleanupDirectoryURL: cleanupDir,
                scriptURL: scriptURL
            )
            do {
                try script.write(to: scriptURL, atomically: true, encoding: .utf8)
                try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: scriptURL.path)
            } catch {
                status = .failed(
                    phase: .install,
                    version: release.version.description,
                    message: String(localized: "无法准备安装脚本：\(error.localizedDescription)"),
                    retryable: true,
                    userInitiated: true
                )
                return
            }

            // Stop all child runtimes before spawning the swap helper so nothing holds bundle files open.
            beforeQuit()

            do {
                let helper = Process()
                helper.executableURL = URL(fileURLWithPath: "/usr/bin/nohup")
                helper.arguments = ["/bin/sh", scriptURL.path]
                helper.standardInput = FileHandle.nullDevice
                helper.standardOutput = FileHandle.nullDevice
                helper.standardError = FileHandle.nullDevice
                try helper.run()
            } catch {
                try? FileManager.default.removeItem(at: scriptURL)
                status = .failed(
                    phase: .install,
                    version: release.version.description,
                    message: String(localized: "无法启动更新安装程序：\(error.localizedDescription)"),
                    retryable: true,
                    userInitiated: true
                )
                return
            }

            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(150)) {
                NSApplication.shared.terminate(nil)
            }
        }
    }

    /// Invokes the primary action mapped by `rowModel` from Settings or the Floating Card.
    func performPrimaryAction(beforeQuit: () -> Void) {
        switch rowModel.primaryAction {
        case .check, .retryCheck:
            checkForUpdates(userInitiated: true)
        case .download, .retryDownload:
            downloadAvailableUpdate()
        case .restart, .retryInstall:
            restartAndInstall(beforeQuit: beforeQuit)
        case .none:
            break
        }
    }

    // MARK: - Private Download, Verification & Scheduling

    private func startDownload(release: DesktopReleaseInfo, automatic: Bool) {
        guard downloadTask == nil else { return }

        // On manual download, fail fast if the running app is on a read-only DMG or dev build directory
        // so the user doesn't waste 250 MiB downloading a package that cannot install in place.
        if case .unsupported(let reason) = DesktopInstallTargetValidator.validateRunningBundle() {
            if !automatic {
                status = .failed(
                    phase: .install,
                    version: release.version.description,
                    message: reason,
                    retryable: false,
                    userInitiated: true
                )
            }
            return
        }

        lastKnownRelease = release
        status = .downloading(
            release: release,
            fraction: 0,
            receivedBytes: 0,
            totalBytes: release.assetSizeBytes
        )

        let expectedBundleID = Bundle.main.bundleIdentifier
        let runningBundleURL = Bundle.main.bundleURL

        downloadTask = Task { [weak self] in
            guard let self else { return }
            defer {
                self.downloadTask = nil
                self.activeDownloadHandle = nil
            }
            do {
                let stageRoot = Self.updatesCacheDirectory.appendingPathComponent(release.version.description, isDirectory: true)
                let fm = FileManager.default
                let zipURL = stageRoot.appendingPathComponent(release.assetName)
                let candidates = release.orderedDownloadURLs
                var stagedAppURL: URL?
                var lastError: Error?

                for (index, candidateURL) in candidates.enumerated() {
                    guard !Task.isCancelled else { return }
                    if index > 0 {
                        self.status = .downloading(
                            release: release,
                            fraction: 0,
                            receivedBytes: 0,
                            totalBytes: release.assetSizeBytes
                        )
                    }
                    try? fm.removeItem(at: stageRoot)
                    try fm.createDirectory(at: stageRoot, withIntermediateDirectories: true)

                    let handle = DesktopDownloadHandle()
                    self.activeDownloadHandle = handle
                    do {
                        try await handle.download(from: candidateURL, to: zipURL) { [weak self] written, expected in
                            Task { @MainActor [weak self] in
                                guard let self, case .downloading(let current, _, _, _) = self.status,
                                      current.version == release.version else { return }
                                let total = expected > 0 ? expected : release.assetSizeBytes
                                let fraction: Double
                                if let total, total > 0 {
                                    fraction = min(max(Double(written) / Double(total), 0), 1)
                                } else {
                                    fraction = 0
                                }
                                self.status = .downloading(
                                    release: release,
                                    fraction: fraction,
                                    receivedBytes: written,
                                    totalBytes: total
                                )
                            }
                        }
                        guard !Task.isCancelled else { return }

                        self.status = .verifying(release: release)
                        stagedAppURL = try await Task.detached(priority: .userInitiated) {
                            try Self.verifyAndExtract(
                                zipURL: zipURL,
                                stageRoot: stageRoot,
                                release: release,
                                expectedBundleID: expectedBundleID,
                                runningBundleURL: runningBundleURL
                            )
                        }.value
                        break
                    } catch is CancellationError {
                        throw CancellationError()
                    } catch {
                        lastError = error
                        try? fm.removeItem(at: stageRoot)
                        if index + 1 < candidates.count {
                            continue
                        }
                    }
                }
                guard !Task.isCancelled else { return }
                guard let stagedAppURL else {
                    throw lastError ?? DesktopError.message(String(localized: "下载安装包失败，请稍后重试。"))
                }

                self.lastStagedAppPath = stagedAppURL.path
                let activeWork = self.hasActiveWorkProvider?() == true
                self.status = .readyToInstall(
                    release: release,
                    stagedAppPath: stagedAppURL.path,
                    heldForActiveWork: automatic && activeWork
                )
            } catch is CancellationError {
                return
            } catch {
                self.status = .failed(
                    phase: .download,
                    version: release.version.description,
                    message: error.localizedDescription,
                    retryable: true,
                    userInitiated: !automatic
                )
            }
        }
    }

    private func fetchLatestRelease() async throws -> DesktopReleaseInfo {
        do {
            return try await fetchLatestReleaseFromGitHub()
        } catch is CancellationError {
            throw CancellationError()
        } catch let githubError {
            if let mirrorRelease = try? await fetchLatestReleaseFromMirror() {
                return mirrorRelease
            }
            throw githubError
        }
    }

    private func fetchLatestReleaseFromGitHub() async throws -> DesktopReleaseInfo {
        var request = URLRequest(url: Self.latestReleaseAPIURL)
        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        request.setValue("MoMo-Agent/\(currentVersionString)", forHTTPHeaderField: "User-Agent")
        if let etag = UserDefaults.standard.string(forKey: DefaultsKey.cachedETag), !etag.isEmpty,
           UserDefaults.standard.data(forKey: DefaultsKey.cachedPayload) != nil {
            request.setValue(etag, forHTTPHeaderField: "If-None-Match")
        }

        let (data, response) = try await apiSession.data(for: request)
        guard let http = response as? HTTPURLResponse else {
            throw DesktopError.message(String(localized: "更新服务器未返回有效响应。"))
        }
        if http.statusCode == 304,
           let cached = UserDefaults.standard.data(forKey: DefaultsKey.cachedPayload) {
            return try DesktopReleaseParser.parseGitHubRelease(cached)
        }
        if http.statusCode == 403 || http.statusCode == 429 {
            throw DesktopError.message(String(localized: "GitHub API 访问频率受限，请稍后重试或前往官网下载。"))
        }
        guard (200..<300).contains(http.statusCode) else {
            throw DesktopError.message(String(localized: "检查更新失败（HTTP \(http.statusCode)）。"))
        }
        let info = try DesktopReleaseParser.parseGitHubRelease(data)
        if let etag = http.value(forHTTPHeaderField: "ETag"), !etag.isEmpty {
            UserDefaults.standard.set(etag, forKey: DefaultsKey.cachedETag)
            UserDefaults.standard.set(data, forKey: DefaultsKey.cachedPayload)
        }
        return info
    }

    private func fetchLatestReleaseFromMirror() async throws -> DesktopReleaseInfo {
        var request = URLRequest(url: DesktopReleaseMirror.latestManifestURL)
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("MoMo-Agent/\(currentVersionString)", forHTTPHeaderField: "User-Agent")
        let (data, response) = try await apiSession.data(for: request)
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
            throw DesktopError.message(String(localized: "镜像更新清单暂不可用。"))
        }
        return try DesktopReleaseParser.parseMirrorManifest(data)
    }

    private func rescheduleBackgroundChecks() {
        schedulerTask?.cancel()
        schedulerTask = nil
        guard !isPreviewMode, automaticMode != .off else { return }
        let delay = DesktopUpdateSchedulePolicy.nextCheckDelay(
            now: Date(),
            lastSuccessfulCheckAt: lastCheckedAt,
            consecutiveFailures: consecutiveCheckFailures
        )
        schedulerTask = Task { [weak self] in
            do {
                try await Task.sleep(for: .seconds(delay))
            } catch {
                return
            }
            guard let self, !Task.isCancelled, self.automaticMode != .off else { return }
            self.checkForUpdates(userInitiated: false)
        }
    }

    private func scheduleUpToDateAutoDismiss() {
        autoDismissTask?.cancel()
        autoDismissTask = Task { [weak self] in
            do {
                try await Task.sleep(for: .seconds(3))
            } catch {
                return
            }
            guard let self, !Task.isCancelled else { return }
            if case .upToDate(true) = self.status {
                self.autoDismissedUpToDate = true
            }
        }
    }

    private func existingVerifiedStagedApp(for release: DesktopReleaseInfo) -> URL? {
        let stageRoot = Self.updatesCacheDirectory.appendingPathComponent(release.version.description, isDirectory: true)
        let marker = stageRoot.appendingPathComponent("verified.json")
        guard let data = try? Data(contentsOf: marker),
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: String],
              obj["version"] == release.version.description,
              let appPath = obj["app_path"],
              FileManager.default.fileExists(atPath: appPath) else {
            return nil
        }
        return URL(fileURLWithPath: appPath)
    }

    private func cleanupStaleUpdateCaches() {
        let fm = FileManager.default
        guard let items = try? fm.contentsOfDirectory(
            at: Self.updatesCacheDirectory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else { return }
        for item in items {
            if let version = DesktopSemVer(parsing: item.lastPathComponent),
               let current = currentSemVer,
               version <= current {
                try? fm.removeItem(at: item)
            }
        }
    }

    private static var updatesCacheDirectory: URL {
        let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
        return caches.appendingPathComponent("MoMoAgent/Updates", isDirectory: true)
    }

    nonisolated private static func verifyAndExtract(
        zipURL: URL,
        stageRoot: URL,
        release: DesktopReleaseInfo,
        expectedBundleID: String?,
        runningBundleURL: URL
    ) throws -> URL {
        if let expectedSHA = release.expectedSHA256 {
            let actualSHA = try DesktopReleaseParser.sha256Hex(ofFile: zipURL)
            guard actualSHA.lowercased() == expectedSHA.lowercased() else {
                throw DesktopError.message(String(localized: "安装包 SHA-256 校验失败，已中止安装。"))
            }
        }

        let extractDir = stageRoot.appendingPathComponent("extracted", isDirectory: true)
        let fm = FileManager.default
        try? fm.removeItem(at: extractDir)
        try fm.createDirectory(at: extractDir, withIntermediateDirectories: true)

        try runCheckedProcess(
            "/usr/bin/ditto",
            arguments: ["-x", "-k", zipURL.path, extractDir.path],
            failurePrefix: String(localized: "解压安装包失败")
        )

        let contents = try fm.contentsOfDirectory(at: extractDir, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles])
        guard let appURL = contents.first(where: { $0.pathExtension == "app" }) else {
            throw DesktopError.message(String(localized: "解压后的安装包中未找到 MoMo Agent.app。"))
        }

        let plistURL = appURL.appendingPathComponent("Contents/Info.plist")
        guard let plistData = try? Data(contentsOf: plistURL),
              let plist = (try? PropertyListSerialization.propertyList(from: plistData, format: nil)) as? [String: Any] else {
            throw DesktopError.message(String(localized: "无法读取新版本应用元数据。"))
        }

        if let stagedVersionRaw = plist["CFBundleShortVersionString"] as? String,
           let stagedVer = DesktopSemVer(parsing: stagedVersionRaw),
           stagedVer != release.version {
            throw DesktopError.message(String(localized: "安装包版本（v\(stagedVer.description)）与发布声明（v\(release.version.description)）不一致。"))
        }

        if let expectedBundleID, !expectedBundleID.isEmpty,
           let stagedBundleID = plist["CFBundleIdentifier"] as? String,
           stagedBundleID != expectedBundleID {
            throw DesktopError.message(String(localized: "安装包标识（\(stagedBundleID)）与当前应用不匹配，已拒绝替换。"))
        }

        // Verify signature integrity; enforce matching Developer ID TeamIdentifier and Gatekeeper when current app is signed.
        try runCheckedProcess(
            "/usr/bin/codesign",
            arguments: ["--verify", "--deep", "--strict", appURL.path],
            failurePrefix: String(localized: "新版本代码签名校验失败")
        )

        if let currentTeam = readCodeSignTeamIdentifier(of: runningBundleURL) {
            let stagedTeam = readCodeSignTeamIdentifier(of: appURL)
            guard stagedTeam == currentTeam else {
                throw DesktopError.message(String(localized: "新版本签名团队与当前应用不一致，已拒绝安装。"))
            }
            try runCheckedProcess(
                "/usr/sbin/spctl",
                arguments: ["--assess", "--type", "execute", appURL.path],
                failurePrefix: String(localized: "新版本未通过 macOS 公证校验")
            )
        }

        // Move verified .app up to stageRoot and remove the large zip archive.
        let finalStagedApp = stageRoot.appendingPathComponent(appURL.lastPathComponent)
        try? fm.removeItem(at: finalStagedApp)
        try fm.moveItem(at: appURL, to: finalStagedApp)
        try? fm.removeItem(at: extractDir)
        try? fm.removeItem(at: zipURL)

        let marker: [String: String] = [
            "version": release.version.description,
            "app_path": finalStagedApp.path,
        ]
        if let markerData = try? JSONSerialization.data(withJSONObject: marker) {
            try? markerData.write(to: stageRoot.appendingPathComponent("verified.json"), options: .atomic)
        }
        return finalStagedApp
    }

    nonisolated private static func runCheckedProcess(
        _ executablePath: String,
        arguments: [String],
        failurePrefix: String
    ) throws {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executablePath)
        process.arguments = arguments
        let stderr = Pipe()
        process.standardOutput = FileHandle.nullDevice
        process.standardError = stderr
        try process.run()
        process.waitUntilExit()
        if process.terminationStatus != 0 {
            let errText = String(data: stderr.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let detail = errText.isEmpty ? "exit \(process.terminationStatus)" : String(errText.prefix(220))
            throw DesktopError.message("\(failurePrefix)：\(detail)")
        }
    }

    nonisolated private static func readCodeSignTeamIdentifier(of appURL: URL) -> String? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/codesign")
        process.arguments = ["-dv", "--verbose=4", appURL.path]
        let stderr = Pipe()
        process.standardOutput = FileHandle.nullDevice
        process.standardError = stderr
        do {
            try process.run()
            process.waitUntilExit()
        } catch {
            return nil
        }
        guard process.terminationStatus == 0 else { return nil }
        let output = String(data: stderr.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
        for line in output.components(separatedBy: .newlines) {
            if line.hasPrefix("TeamIdentifier=") {
                let team = String(line.dropFirst("TeamIdentifier=".count)).trimmingCharacters(in: .whitespacesAndNewlines)
                if !team.isEmpty && team != "not set" {
                    return team
                }
            }
        }
        return nil
    }
}

/// Streaming `URLSessionDownloadDelegate` wrapper with progress callbacks and clean cancellation.
private final class DesktopDownloadHandle: NSObject, URLSessionDownloadDelegate, @unchecked Sendable {
    private let lock = NSLock()
    private var session: URLSession?
    private var task: URLSessionDownloadTask?
    private var destinationURL: URL?
    private var continuation: CheckedContinuation<Void, Error>?
    private var onProgress: (@Sendable (Int64, Int64) -> Void)?
    private var lastProgressEmit = Date.distantPast
    private var finished = false

    func download(
        from sourceURL: URL,
        to destinationURL: URL,
        onProgress: @escaping @Sendable (Int64, Int64) -> Void
    ) async throws {
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
                let config = URLSessionConfiguration.ephemeral
                config.timeoutIntervalForRequest = 30
                config.timeoutIntervalForResource = 1800
                let session = URLSession(configuration: config, delegate: self, delegateQueue: nil)
                let task = session.downloadTask(with: sourceURL)
                lock.withLock {
                    self.session = session
                    self.task = task
                    self.destinationURL = destinationURL
                    self.continuation = cont
                    self.onProgress = onProgress
                    self.finished = false
                }
                task.resume()
            }
        } onCancel: {
            self.cancel()
        }
    }

    func cancel() {
        let (task, session, cont): (URLSessionDownloadTask?, URLSession?, CheckedContinuation<Void, Error>?) = lock.withLock {
            let t = self.task
            let s = self.session
            let c = self.finished ? nil : self.continuation
            self.finished = true
            self.continuation = nil
            self.task = nil
            self.session = nil
            return (t, s, c)
        }
        task?.cancel()
        session?.invalidateAndCancel()
        cont?.resume(throwing: CancellationError())
    }

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didWriteData bytesWritten: Int64,
        totalBytesWritten: Int64,
        totalBytesExpectedToWrite: Int64
    ) {
        let callback: (@Sendable (Int64, Int64) -> Void)? = lock.withLock {
            let now = Date()
            if now.timeIntervalSince(lastProgressEmit) < 0.12 && totalBytesWritten != totalBytesExpectedToWrite {
                return nil
            }
            lastProgressEmit = now
            return onProgress
        }
        callback?(totalBytesWritten, totalBytesExpectedToWrite)
    }

    func urlSession(
        _ session: URLSession,
        downloadTask: URLSessionDownloadTask,
        didFinishDownloadingTo location: URL
    ) {
        if let http = downloadTask.response as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
            finish(with: .failure(DesktopError.message(String(localized: "下载安装包失败（HTTP \(http.statusCode)）。"))))
            return
        }
        guard let dest = lock.withLock({ destinationURL }) else {
            finish(with: .failure(CancellationError()))
            return
        }
        do {
            let fm = FileManager.default
            try? fm.removeItem(at: dest)
            try fm.moveItem(at: location, to: dest)
            finish(with: .success(()))
        } catch {
            finish(with: .failure(error))
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let error else { return }
        if (error as NSError).code == NSURLErrorCancelled {
            finish(with: .failure(CancellationError()))
        } else {
            finish(with: .failure(error))
        }
    }

    private func finish(with result: Result<Void, Error>) {
        let (session, cont): (URLSession?, CheckedContinuation<Void, Error>?) = lock.withLock {
            guard !finished else { return (nil, nil) }
            finished = true
            let s = self.session
            let c = self.continuation
            self.session = nil
            self.task = nil
            self.continuation = nil
            return (s, c)
        }
        session?.finishTasksAndInvalidate()
        switch result {
        case .success:
            cont?.resume()
        case .failure(let error):
            cont?.resume(throwing: error)
        }
    }
}
