import BackgroundTasks
import Observation
import os
import UIKit
import UserNotifications
import MoMoAgentClient
import MoMoArchive
import MoMoContracts
import MoMoLink

@MainActor
final class PhoneAppDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    let bootstrap = PhoneBootstrap()

    func application(_ application: UIApplication, didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        UNUserNotificationCenter.current().delegate = self
        PhoneContextDeliveryScheduler.register(bootstrap: bootstrap)
        PhoneInboxRefresh.register(bootstrap: bootstrap)
        // WatchConnectivity can launch the process without creating a SwiftUI scene.
        bootstrap.launch()
        if bootstrap.runtime?.remoteAgent.connection != nil { PhoneInboxRefresh.schedule() }
        bootstrap.runtime?.remoteAgent.notifications.start()
        if application.applicationState != .background {
            bootstrap.runtime?.remoteAgent.prewarmForLaunch()
        }
        return true
    }
    // Use explicit completion-handler delegate signatures instead of Swift 6 `nonisolated async`
    // Objective-C bridging thunks so UIKit's completion callbacks always execute on the main actor
    // (avoiding `_dispatch_assert_queue_fail` / `EXC_BREAKPOINT` crashes when tapping notifications).
    nonisolated func application(
        _ application: UIApplication,
        didReceiveRemoteNotification userInfo: [AnyHashable: Any],
        fetchCompletionHandler completionHandler: @escaping (UIBackgroundFetchResult) -> Void
    ) {
        let target = (userInfo["momo"] as? [AnyHashable: Any]).flatMap(AgentNotificationTarget.parse)
        nonisolated(unsafe) let finish = completionHandler
        Task { @MainActor in
            guard let target else {
                finish(.noData)
                return
            }
            bootstrap.initialize()
            guard let agent = bootstrap.runtime?.remoteAgent, let connection = agent.connection,
                  target.matches(connection) else {
                finish(.noData)
                return
            }
            let result = await PhoneInboxRefresh.fetch(agent)
            finish(result)
        }
    }

    func application(_ application: UIApplication, didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        bootstrap.initialize(); bootstrap.runtime?.remoteAgent.notifications.registered(deviceToken)
    }
    func application(_ application: UIApplication, didFailToRegisterForRemoteNotificationsWithError error: Error) {
        bootstrap.runtime?.remoteAgent.notifications.registrationFailed()
    }
    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        let target = (notification.request.content.userInfo["momo"] as? [AnyHashable: Any])
            .flatMap(AgentNotificationTarget.parse)
        nonisolated(unsafe) let finish = completionHandler
        Task { @MainActor in
            guard let target,
                  let connection = bootstrap.runtime?.remoteAgent.connection,
                  target.matches(connection) else {
                finish([])
                return
            }
            let options: UNNotificationPresentationOptions =
                bootstrap.runtime?.remoteAgent.notifications.shouldSuppress(target) == true
                ? [] : [.banner, .sound, .list]
            finish(options)
        }
    }
    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let target: AgentNotificationTarget? = response.actionIdentifier == UNNotificationDefaultActionIdentifier
            ? (response.notification.request.content.userInfo["momo"] as? [AnyHashable: Any])
                .flatMap(AgentNotificationTarget.parse)
            : nil
        nonisolated(unsafe) let finish = completionHandler
        Task { @MainActor in
            if let target {
                bootstrap.initialize()
                bootstrap.runtime?.remoteAgent.notifications.open(target)
            }
            finish()
        }
    }
}

@MainActor enum PhoneInboxRefresh {
    static let identifier = (Bundle.main.bundleIdentifier ?? "com.momoagent.ios") + ".chat.refresh"
    private static let log = Logger(subsystem: "com.momoagent.ios", category: "InboxRefresh")

    static func register(bootstrap: PhoneBootstrap) {
        let registered = BGTaskScheduler.shared.register(forTaskWithIdentifier: identifier, using: .main) { grant in
            let work = Task { @MainActor in
                bootstrap.initialize()
                guard let agent = bootstrap.runtime?.remoteAgent, agent.connection != nil else {
                    if bootstrap.runtime == nil { schedule() }
                    grant.setTaskCompleted(success: bootstrap.runtime != nil)
                    return
                }
                schedule()
                let result = await fetch(agent)
                log.info("Scheduled chat refresh finished (fetch result \(result.rawValue))")
                grant.setTaskCompleted(success: result != .failed)
            }
            grant.expirationHandler = { @Sendable in work.cancel() }
        }
        if !registered { log.error("Could not register chat background refresh") }
    }

    static func schedule() {
        Task {
            let scheduler = BGTaskScheduler.shared
            let requests = await scheduler.pendingTaskRequests()
            guard !requests.contains(where: { $0.identifier == identifier }) else { return }
            let request = BGAppRefreshTaskRequest(identifier: identifier)
            request.earliestBeginDate = Date(timeIntervalSinceNow: 15 * 60)
            do { try scheduler.submit(request) }
            catch { log.debug("Chat refresh scheduling unavailable: \(error.localizedDescription, privacy: .public)") }
        }
    }

    static func fetch(_ agent: PhoneRemoteAgent) async -> UIBackgroundFetchResult {
        do {
            return try await withThrowingTaskGroup(of: Bool.self) { group in
                group.addTask { try await agent.refreshInboxInBackground() }
                group.addTask {
                    try await Task.sleep(for: .seconds(22))
                    throw URLError(.timedOut)
                }
                defer { group.cancelAll() }
                let changed = try await group.next()
                return changed == true ? .newData : .noData
            }
        } catch { return .failed }
    }
}

@MainActor @Observable
final class PhoneBootstrap {
    private(set) var runtime: PhoneRuntime?
    private(set) var failure: String?
    @ObservationIgnored private let makeRuntime: @MainActor () throws -> PhoneRuntime
    init(makeRuntime: @escaping @MainActor () throws -> PhoneRuntime = {
        try PhoneComposition.make()
    }) {
        self.makeRuntime = makeRuntime
    }

    func launch() {
        initialize()
        guard let runtime else { return }
        runtime.activateTransportIfNeeded()
        PhoneConnectivityTask.run { await runtime.start(backgroundOnly: true) }
    }

    func initialize() {
        guard runtime == nil else { return }
        do {
            runtime = try makeRuntime()
            failure = nil
        } catch { failure = error.localizedDescription }
    }
}

/// Thread-safe background task token acquired synchronously on WCSessionDelegate or MainActor callbacks.
final class PhoneConnectivityGrant: Sendable {
    private struct State {
        var identifier: UIBackgroundTaskIdentifier = .invalid
        var workTask: Task<Void, Never>?
        var finished = false
    }
    private let state = OSAllocatedUnfairLock(initialState: State())
    private let onExpire: (@Sendable () -> Void)?

    init(name: String = "Receive Watch recordings", onExpire: (@Sendable () -> Void)? = nil) {
        self.onExpire = onExpire
        let id = UIApplication.shared.beginBackgroundTask(withName: name) { [weak self] in
            self?.expire()
        }
        let finishImmediately = state.withLock { state -> Bool in
            if state.finished || id == .invalid {
                state.finished = true
                return true
            }
            state.identifier = id
            return false
        }
        if finishImmediately, id != .invalid {
            UIApplication.shared.endBackgroundTask(id)
        }
    }

    var isFinished: Bool {
        state.withLock { $0.finished }
    }

    func attach(_ task: Task<Void, Never>) {
        let cancelImmediately = state.withLock { state -> Bool in
            if state.finished { return true }
            state.workTask = task
            return false
        }
        if cancelImmediately { task.cancel() }
    }

    func finish() {
        let id = state.withLock { state -> UIBackgroundTaskIdentifier in
            state.finished = true
            state.workTask = nil
            let current = state.identifier
            state.identifier = .invalid
            return current
        }
        if id != .invalid {
            UIApplication.shared.endBackgroundTask(id)
        }
    }

    private func expire() {
        let (task, id) = state.withLock { state -> (Task<Void, Never>?, UIBackgroundTaskIdentifier) in
            state.finished = true
            let work = state.workTask
            state.workTask = nil
            let current = state.identifier
            state.identifier = .invalid
            return (work, current)
        }
        task?.cancel()
        if id != .invalid {
            UIApplication.shared.endBackgroundTask(id)
        }
        onExpire?()
    }
}

/// Finish durable inbox processing before suspension; the OS still controls transfer scheduling.
enum PhoneConnectivityTask {
    nonisolated static func beginSync() -> PhoneConnectivityGrant {
        PhoneConnectivityGrant()
    }

    @MainActor
    static func beginHoldWindow(onExpire: (@Sendable () -> Void)? = nil) -> (@Sendable () -> Void)? {
        if UIApplication.shared.applicationState == .background,
           UIApplication.shared.backgroundTimeRemaining < 8 {
            return nil
        }
        let grant = PhoneConnectivityGrant(name: "Hold Watch LocalSync Window", onExpire: onExpire)
        guard !grant.isFinished else { return nil }
        return { grant.finish() }
    }

    @MainActor
    static func run(_ operation: @escaping @MainActor () async -> Void) {
        let grant = PhoneConnectivityGrant()
        let task = Task { @MainActor in
            defer { grant.finish() }
            await operation()
        }
        grant.attach(task)
    }

    nonisolated static func receiveAudioBlock(_ block: AudioBlock, archive: ArchiveStore) async throws -> AudioBlockReply {
        let grant = PhoneConnectivityGrant()
        defer { grant.finish() }
        do {
            return try await archive.receiveAudioBlock(block)
        } catch ArchiveReconciliationError.receiverMismatch, ArchiveError.staleSource {
            throw AudioBlockTransferError.rejected
        } catch ArchiveError.sessionDeleted {
            throw AudioBlockTransferError.rejected
        }
    }
}
