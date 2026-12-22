import Foundation
import os
import MoMoLink
import MoMoRecording

@MainActor
enum WatchComposition {
    static func make() throws -> WatchRuntime {
        #if DEBUG && targetEnvironment(simulator)
        if let value = ProcessInfo.processInfo.environment["MOMO_WATCH_TEST_RUN_ID"] {
            guard let runID = UUID(uuidString: value) else { throw WatchCompositionError.invalidTestIdentity }
            let defaults = UserDefaults.standard
            if defaults.string(forKey: "momo.watch.lastTestRunID") != runID.uuidString {
                defaults.set(runID.uuidString, forKey: "momo.watch.lastTestRunID")
                defaults.removeObject(forKey: "momo.watch.faceModeEnabled")
                defaults.removeObject(forKey: "momo.watch.faceStyle")
            }
            return try makeSimulatorTest(runID: runID).runtime
        }
        #endif
        let appSupport = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                                     appropriateFor: nil, create: true)
        let support = appSupport.appendingPathComponent("MoMoAgent", isDirectory: true)
        let runtime = try make(support: support)
        do {
            let publisher = WatchWidgetPublisher(store: try .shared())
            runtime.widgetPublisher = { snapshot in await publisher.publish(snapshot) }
        } catch {
            Logger(subsystem: "com.momoagent.ios.watchkitapp", category: "Widget")
                .error("Widget shared container unavailable: \(error.localizedDescription, privacy: .public)")
        }
        return runtime
    }

    private static func make(support: URL,
        archiveRecovery: @escaping @Sendable (RecordingStore) async throws -> RecordingRecoveryReport = { try await $0.recover() },
        recoverySleep: @escaping @Sendable (Duration) async throws -> Void = { try await Task.sleep(for: $0) }) throws -> WatchRuntime {
        let directoryProtection: [FileAttributeKey: Any] = [
            .protectionKey: FileProtectionType.completeUntilFirstUserAuthentication
        ]
        try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true, attributes: directoryProtection)
        Self.applyProtection(to: support)
        let encoderDirectory = support.appendingPathComponent("Encoding", isDirectory: true)
        try FileManager.default.createDirectory(at: encoderDirectory, withIntermediateDirectories: true, attributes: directoryProtection)
        Self.applyProtection(to: encoderDirectory)

        let identityURL = support.appendingPathComponent("device-id")
        let deviceID: UUID
        if FileManager.default.fileExists(atPath: identityURL.path) {
            guard let saved = UUID(uuidString: try String(contentsOf: identityURL, encoding: .utf8)) else {
                throw WatchCompositionError.invalidIdentity
            }
            Self.applyProtection(to: identityURL)
            deviceID = saved
        } else {
            deviceID = UUID()
            try Data(deviceID.uuidString.utf8).write(
                to: identityURL,
                options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
            )
            Self.applyProtection(to: identityURL)
        }
        let store = try RecordingStore(rootURL: support)
        let controls = try ControlInbox(directory: support.appendingPathComponent("ControlInbox", isDirectory: true))
        let events = WatchLinkEvents()
        let sourceBuild = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? "development"
        let diagnosticsURL = support.appendingPathComponent("file-queue-diagnostic.json")
        if FileManager.default.fileExists(atPath: diagnosticsURL.path) {
            Self.applyProtection(to: diagnosticsURL)
        }
        let transport = try WatchConnectivityTransport(
            preserveFile: { _, _ in throw WatchCompositionError.unexpectedAudioFile },
            preserveControl: { try controls.preserve($0) },
            event: { event in Task { @MainActor in await events.runtime?.handleLinkEvent(event) } },
            diagnosticsURL: diagnosticsURL,
            statusReplyProvider: { viewing in
                guard let runtime = await events.runtime else { throw WatchCompositionError.runtimeUnavailable }
                return try await runtime.requestedStatusSnapshot(viewing: viewing)
            }
        )
        let runtime = WatchRuntime(store: store,
                                   encoderDirectory: encoderDirectory,
                                   sourceDeviceID: deviceID,
                                   sourceBuild: sourceBuild,
                                   controls: controls, transport: transport, archiveRecovery: archiveRecovery, recoverySleep: recoverySleep,
                                   foregroundMaintenance: {
                                       Self.repairProtectionTreeIfNeeded(at: support) != .incomplete
                                   })
        events.runtime = runtime
        return runtime
    }

    enum ProtectionRepairOutcome: Equatable, Sendable {
        case repaired
        case alreadyRepaired
        case incomplete
    }

    nonisolated static let protectionRepairMarkerName = ".protection-repaired-v1"

    nonisolated static func protectionRepairMarkerURL(in directory: URL) -> URL {
        directory.appendingPathComponent(protectionRepairMarkerName)
    }

    /// One-time foreground-only migration so legacy files inherit `completeUntilFirstUserAuthentication`.
    /// Never runs during cold WatchConnectivity background launches (2.00s CPU watchdog allowance).
    @discardableResult
    nonisolated static func repairProtectionTreeIfNeeded(at directory: URL) -> ProtectionRepairOutcome {
        let markerURL = protectionRepairMarkerURL(in: directory)
        if FileManager.default.fileExists(atPath: markerURL.path) {
            return .alreadyRepaired
        }
        let skippedErrors = repairProtectionTree(at: directory)
        guard !Task.isCancelled, skippedErrors == 0 else { return .incomplete }
        do {
            try Data("v1\n".utf8).write(
                to: markerURL,
                options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
            )
            guard setProtectionAttribute(on: markerURL) == 0 else { return .incomplete }
            return .repaired
        } catch {
            return .incomplete
        }
    }

    nonisolated private static func isMissingFileError(_ error: Error) -> Bool {
        if let cocoa = error as? CocoaError,
           cocoa.code == .fileNoSuchFile || cocoa.code == .fileReadNoSuchFile {
            return true
        }
        let nsError = error as NSError
        if nsError.domain == NSPOSIXErrorDomain, nsError.code == Int(ENOENT) {
            return true
        }
        if let underlying = nsError.userInfo[NSUnderlyingErrorKey] as? NSError,
           underlying.domain == NSPOSIXErrorDomain, underlying.code == Int(ENOENT) {
            return true
        }
        return false
    }

    @discardableResult
    nonisolated private static func setProtectionAttribute(on url: URL) -> Int {
        do {
            try FileManager.default.setAttributes(
                [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication],
                ofItemAtPath: url.path
            )
            return 0
        } catch where isMissingFileError(error) {
            return 0
        } catch {
            return 1
        }
    }

    @discardableResult
    nonisolated private static func applyProtection(to url: URL) -> Int {
        let values: URLResourceValues
        do {
            values = try url.resourceValues(forKeys: [.isSymbolicLinkKey, .fileProtectionKey])
        } catch where isMissingFileError(error) {
            return 0
        } catch {
            return 1
        }
        guard values.isSymbolicLink != true else { return 0 }
        if values.fileProtection == .completeUntilFirstUserAuthentication { return 0 }
        return setProtectionAttribute(on: url)
    }

    @discardableResult
    nonisolated static func repairProtectionTree(at directory: URL) -> Int {
        guard !Task.isCancelled else { return 1 }
        let values: URLResourceValues
        do {
            values = try directory.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey, .fileProtectionKey])
        } catch where isMissingFileError(error) {
            return 0
        } catch {
            return 1
        }
        guard values.isSymbolicLink != true, values.isDirectory == true else { return 0 }
        var skippedErrors = 0
        if values.fileProtection != .completeUntilFirstUserAuthentication {
            skippedErrors += setProtectionAttribute(on: directory)
        }
        let children: [URL]
        do {
            children = try FileManager.default.contentsOfDirectory(
                at: directory,
                includingPropertiesForKeys: [.isDirectoryKey, .isSymbolicLinkKey, .fileProtectionKey]
            )
        } catch where isMissingFileError(error) {
            return skippedErrors
        } catch {
            return skippedErrors + 1
        }
        for child in children {
            guard !Task.isCancelled else { return skippedErrors + 1 }
            let childValues: URLResourceValues
            do {
                childValues = try child.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey, .fileProtectionKey])
            } catch where isMissingFileError(error) {
                continue
            } catch {
                skippedErrors += 1
                continue
            }
            guard childValues.isSymbolicLink != true else { continue }
            if childValues.isDirectory == true {
                skippedErrors += repairProtectionTree(at: child)
            } else if childValues.fileProtection != .completeUntilFirstUserAuthentication {
                skippedErrors += setProtectionAttribute(on: child)
            }
        }
        return skippedErrors
    }

    #if DEBUG && targetEnvironment(simulator)
    /// The simulator uses its real input device; only storage, provenance and WC delivery are isolated.
    static func makeSimulatorTest(runID: UUID,
        archiveRecovery: @escaping @Sendable (RecordingStore) async throws -> RecordingRecoveryReport = { try await $0.recover() },
        recoverySleep: @escaping @Sendable (Duration) async throws -> Void = { try await Task.sleep(for: $0) }) throws -> (runtime: WatchRuntime, rootURL: URL) {
        var support = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                                   appropriateFor: nil, create: true)
        for component in ["MoMoAgentSimulatorTests", runID.uuidString] {
            support.appendPathComponent(component, isDirectory: true)
            if FileManager.default.fileExists(atPath: support.path) {
                let values = try support.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
                guard values.isDirectory == true, values.isSymbolicLink != true else {
                    throw WatchCompositionError.invalidTestDirectory
                }
                Self.applyProtection(to: support)
            } else {
                try FileManager.default.createDirectory(
                    at: support,
                    withIntermediateDirectories: false,
                    attributes: [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication]
                )
                Self.applyProtection(to: support)
            }
        }
        let runtime = try make(support: support, archiveRecovery: archiveRecovery, recoverySleep: recoverySleep)
        runtime.configureSimulatorTestCapture()
        return (runtime, support)
    }
    #endif
}

@MainActor private final class WatchLinkEvents {
    weak var runtime: WatchRuntime?
}

enum WatchCompositionError: Error {
    case invalidIdentity, unexpectedAudioFile, runtimeUnavailable
    #if DEBUG && targetEnvironment(simulator)
    case invalidTestIdentity, invalidTestDirectory
    #endif
}
