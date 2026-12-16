import Foundation

@main
enum DesktopUpdaterChecks {
    static func main() throws {
        // 1. SemVer parsing & strict ordering
        let v39 = DesktopSemVer(parsing: "v0.8.39")!
        let v40 = DesktopSemVer(parsing: "0.8.40")!
        let v40Beta = DesktopSemVer(parsing: "v0.8.40-beta.1")!
        let v100 = DesktopSemVer(parsing: "1.0")!
        precondition(v39 < v40)
        precondition(v40Beta < v40)
        precondition(v39 < v40Beta)
        precondition(v40 < v100)
        precondition(v40.description == "0.8.40")
        precondition(DesktopSemVer(parsing: "not-a-version") == nil)
        precondition(DesktopSemVer(parsing: "v0.8.40+build.166") == v40)

        // 2. GitHub Releases parser: matches release.yml body format & digest extraction
        let zipSHA = "4a721938cdae18a8268ea4714c30b47996b1970dc91cb0d33f08495115f41626"
        let dmgSHA = "bf0799973d91cd6d6c42f2ee5787ae92f8cb4d2dbca04b330256fa1ceb65a020"
        let releasePayload: [String: Any] = [
            "tag_name": "v0.8.40",
            "name": "MoMo Agent v0.8.40",
            "html_url": "https://github.com/Miri-Labs/MoMo-Agent/releases/tag/v0.8.40",
            "draft": false,
            "prerelease": false,
            "published_at": "2026-12-14T08:00:00Z",
            "body": """
            ## MoMo Agent v0.8.40 (macOS Apple Silicon — Developer ID Signed & Apple Notarized)

            - 修复任务回执丢失与会话堆积问题
            - 新增 Mac 端自动更新与手动检查更新入口

            👉 Website Download Page: [momoagent.im/download](https://momoagent.im/download/)

            ## Checksums

            - `MoMo-Agent-Mac-Apple-Silicon-0.8.40.dmg` (234.4 MiB)
              - SHA-256: `\(dmgSHA)`
            - `MoMo-Agent-Mac-Apple-Silicon-0.8.40.zip` (255.7 MiB)
              - SHA-256: `\(zipSHA)`
            - Commit: `abcdef123456`
            """,
            "assets": [
                [
                    "name": "MoMo-Agent-Mac-Apple-Silicon-0.8.40.dmg",
                    "browser_download_url": "https://github.com/Miri-Labs/MoMo-Agent/releases/download/v0.8.40/MoMo-Agent-Mac-Apple-Silicon-0.8.40.dmg",
                    "size": 245_786_214,
                ],
                [
                    "name": "MoMo-Agent-Mac-Apple-Silicon-0.8.40.zip",
                    "browser_download_url": "https://github.com/Miri-Labs/MoMo-Agent/releases/download/v0.8.40/MoMo-Agent-Mac-Apple-Silicon-0.8.40.zip",
                    "size": 268_120_883,
                ],
            ],
        ]
        let releaseData = try JSONSerialization.data(withJSONObject: releasePayload)
        let parsed = try DesktopReleaseParser.parseGitHubRelease(releaseData)
        precondition(parsed.version == v40)
        precondition(parsed.assetName == "MoMo-Agent-Mac-Apple-Silicon-0.8.40.zip")
        precondition(parsed.expectedSHA256 == zipSHA, "Expected zip SHA, not dmg SHA: \(String(describing: parsed.expectedSHA256))")
        precondition(parsed.summaryLines == ["修复任务回执丢失与会话堆积问题", "新增 Mac 端自动更新与手动检查更新入口"])
        precondition(
            parsed.orderedDownloadURLs.map(\.absoluteString) == [
                "https://www.modelscope.cn/datasets/asdjlkasjdasd/MoMo-Agent-Releases/resolve/master/v0.8.40/MoMo-Agent-Mac-Apple-Silicon-0.8.40.zip",
                "https://github.com/Miri-Labs/MoMo-Agent/releases/download/v0.8.40/MoMo-Agent-Mac-Apple-Silicon-0.8.40.zip",
            ],
            "Expected ModelScope mirror first with GitHub fallback: \(parsed.orderedDownloadURLs)"
        )
        precondition(DesktopReleaseMirror.zipURL(tagName: "../v0.8.40", assetName: "app.zip") == nil)
        precondition(DesktopReleaseMirror.zipURL(tagName: "v0.8.40", assetName: "a/b.zip") == nil)

        // ModelScope latest.json fallback manifest parsing & host/SHA-256 validation
        let mirrorManifestPayload: [String: Any] = [
            "schemaVersion": 1,
            "version": "0.8.42",
            "tag": "v0.8.42",
            "releaseDate": "2026-12-15",
            "releasesUrl": "https://github.com/Miri-Labs/MoMo-Agent/releases/tag/v0.8.42",
            "zip": [
                "filename": "MoMo-Agent-Mac-Apple-Silicon-0.8.42.zip",
                "size": 268_509_000,
                "sha256": zipSHA,
                "mirrorUrl": "https://www.modelscope.cn/datasets/asdjlkasjdasd/MoMo-Agent-Releases/resolve/master/v0.8.42/MoMo-Agent-Mac-Apple-Silicon-0.8.42.zip",
                "githubUrl": "https://github.com/Miri-Labs/MoMo-Agent/releases/download/v0.8.42/MoMo-Agent-Mac-Apple-Silicon-0.8.42.zip",
            ],
        ]
        let parsedMirror = try DesktopReleaseParser.parseMirrorManifest(try JSONSerialization.data(withJSONObject: mirrorManifestPayload))
        precondition(parsedMirror.version == DesktopSemVer(parsing: "0.8.42")!)
        precondition(parsedMirror.expectedSHA256 == zipSHA)
        precondition(parsedMirror.orderedDownloadURLs.first?.host == "www.modelscope.cn")
        precondition(parsedMirror.orderedDownloadURLs.last?.host == "github.com")

        var badHostManifest = mirrorManifestPayload
        badHostManifest["zip"] = [
            "filename": "MoMo-Agent-Mac-Apple-Silicon-0.8.42.zip",
            "sha256": zipSHA,
            "mirrorUrl": "https://evil.example.com/app.zip",
            "githubUrl": "https://github.com/Miri-Labs/MoMo-Agent/releases/download/v0.8.42/MoMo-Agent-Mac-Apple-Silicon-0.8.42.zip",
        ]
        var threwBadMirror = false
        do {
            _ = try DesktopReleaseParser.parseMirrorManifest(try JSONSerialization.data(withJSONObject: badHostManifest))
        } catch DesktopReleaseParseError.invalidReleaseURL {
            threwBadMirror = true
        }
        precondition(threwBadMirror, "Disallowed mirror host must be rejected")

        // Asset digest field takes precedence over markdown body
        let apiDigestSHA = String(repeating: "a", count: 64)
        var withDigest = releasePayload
        withDigest["assets"] = [
            [
                "name": "MoMo-Agent-Mac-Apple-Silicon-0.8.40.zip",
                "browser_download_url": "https://github.com/Miri-Labs/MoMo-Agent/releases/download/v0.8.40/MoMo-Agent-Mac-Apple-Silicon-0.8.40.zip",
                "size": 268_120_883,
                "digest": "sha256:\(apiDigestSHA)",
            ],
        ]
        let parsedDigest = try DesktopReleaseParser.parseGitHubRelease(try JSONSerialization.data(withJSONObject: withDigest))
        precondition(parsedDigest.expectedSHA256 == apiDigestSHA)

        // Draft releases must be rejected
        var draftPayload = releasePayload
        draftPayload["draft"] = true
        var threwDraft = false
        do {
            _ = try DesktopReleaseParser.parseGitHubRelease(try JSONSerialization.data(withJSONObject: draftPayload))
        } catch DesktopReleaseParseError.draftOrPrerelease {
            threwDraft = true
        }
        precondition(threwDraft)

        // 3. Schedule policy (Orca 24h cadence + exponential 1h->2h->4h->6h backoff)
        let now = Date(timeIntervalSince1970: 1_765_700_000)
        precondition(DesktopUpdateSchedulePolicy.nextCheckDelay(now: now, lastSuccessfulCheckAt: nil, consecutiveFailures: 0) == 15)
        precondition(DesktopUpdateSchedulePolicy.nextCheckDelay(now: now, lastSuccessfulCheckAt: now.addingTimeInterval(-3600), consecutiveFailures: 0) == 23 * 3600)
        precondition(DesktopUpdateSchedulePolicy.nextCheckDelay(now: now, lastSuccessfulCheckAt: now.addingTimeInterval(-90_000), consecutiveFailures: 0) == 15)
        precondition(DesktopUpdateSchedulePolicy.nextCheckDelay(now: now, lastSuccessfulCheckAt: now, consecutiveFailures: 1) == 3600)
        precondition(DesktopUpdateSchedulePolicy.nextCheckDelay(now: now, lastSuccessfulCheckAt: now, consecutiveFailures: 2) == 7200)
        precondition(DesktopUpdateSchedulePolicy.nextCheckDelay(now: now, lastSuccessfulCheckAt: now, consecutiveFailures: 3) == 14400)
        precondition(DesktopUpdateSchedulePolicy.nextCheckDelay(now: now, lastSuccessfulCheckAt: now, consecutiveFailures: 4) == 21600)
        precondition(DesktopUpdateSchedulePolicy.nextCheckDelay(now: now, lastSuccessfulCheckAt: now, consecutiveFailures: 10) == 21600)

        // 4. Row view-model state transitions
        let fallback = URL(string: "https://github.com/Miri-Labs/MoMo-Agent/releases/latest")!
        let idleRow = DesktopUpdateRowModel.build(status: .idle, fallbackReleaseURL: fallback)
        precondition(idleRow.primaryAction == .check && !idleRow.primaryBusy && !idleRow.showSecondaryRefresh)
        let checkingRow = DesktopUpdateRowModel.build(status: .checking(userInitiated: true), fallbackReleaseURL: fallback)
        precondition(checkingRow.primaryAction == .check && checkingRow.primaryBusy)
        let availRow = DesktopUpdateRowModel.build(status: .available(release: parsed, automaticDownload: false), fallbackReleaseURL: fallback)
        precondition(availRow.primaryAction == .download && availRow.showSecondaryRefresh && availRow.releaseNotesURL == parsed.releaseURL)
        let dlRow = DesktopUpdateRowModel.build(status: .downloading(release: parsed, fraction: 0.64, receivedBytes: 100, totalBytes: 200), fallbackReleaseURL: fallback)
        precondition(dlRow.primaryAction == .none && dlRow.primaryBusy && dlRow.statusText.contains("64%"))
        let readyHeld = DesktopUpdateRowModel.build(status: .readyToInstall(release: parsed, stagedAppPath: "/tmp/MoMo Agent.app", heldForActiveWork: true), fallbackReleaseURL: fallback)
        precondition(readyHeld.primaryAction == .restart && readyHeld.showSecondaryRefresh && readyHeld.statusText.contains("暂缓重启"))
        let errDownload = DesktopUpdateRowModel.build(status: .failed(phase: .download, version: "0.8.40", message: "network timeout", retryable: true, userInitiated: true), fallbackReleaseURL: fallback)
        precondition(errDownload.primaryAction == .retryDownload && errDownload.tone == .destructive && errDownload.detailText == "network timeout" && errDownload.showManualDownloadLink)

        // 5. Install target validation & atomic swap script safety
        let dmgCheck = DesktopInstallTargetValidator.validate(
            bundleURL: URL(fileURLWithPath: "/Volumes/MoMo Agent/MoMo Agent.app"),
            isVolumeReadOnly: true,
            isParentWritable: false,
            isBundleWritable: false
        )
        if case .unsupported(let reason) = dmgCheck {
            precondition(reason.contains("只读"))
        } else {
            preconditionFailure("DMG install must be rejected")
        }
        let appCheck = DesktopInstallTargetValidator.validate(
            bundleURL: URL(fileURLWithPath: "/Applications/MoMo Agent.app"),
            isVolumeReadOnly: false,
            isParentWritable: true,
            isBundleWritable: true
        )
        precondition(appCheck == .installable(targetBundleURL: URL(fileURLWithPath: "/Applications/MoMo Agent.app")))

        let script = DesktopInstallTargetValidator.makeAtomicSwapScript(
            parentPID: 4242,
            targetAppURL: URL(fileURLWithPath: "/Applications/MoMo Agent.app"),
            stagedAppURL: URL(fileURLWithPath: "/tmp/stage/MoMo Agent.app"),
            cleanupDirectoryURL: URL(fileURLWithPath: "/tmp/stage"),
            scriptURL: URL(fileURLWithPath: "/tmp/swap.sh")
        )
        precondition(script.contains("PARENT_PID=4242"))
        precondition(script.contains("mv \"$BACKUP\" \"$TARGET\""))
        precondition(script.contains("/usr/bin/open -n \"$TARGET\""))

        // 6. Streaming SHA-256 verification
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("momo-sha-\(UUID().uuidString).bin")
        defer { try? FileManager.default.removeItem(at: tmp) }
        try Data("momo-updater-check".utf8).write(to: tmp)
        let actualHash = try DesktopReleaseParser.sha256Hex(ofFile: tmp)
        precondition(actualHash.count == 64)

        print("DesktopUpdater checks passed: SemVer, GitHub release/SHA-256 parser, Orca backoff schedule, row view-model, install validation & atomic swap script")
    }
}
