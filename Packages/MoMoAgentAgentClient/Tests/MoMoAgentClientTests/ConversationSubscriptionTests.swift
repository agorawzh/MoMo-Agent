import CryptoKit
import Foundation
import XCTest
@testable import MoMoAgentClient

@MainActor final class ConversationSubscriptionTests: XCTestCase {
    private func fixture(now: @escaping () -> Date = Date.init) throws -> (LiveWire, RemoteTaskStore, URL, AgentClient) {
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(), baseURL: URL(string: "https://live.invalid")!)
        let wire = LiveWire(connection)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "paired", assistantID: connection.assistantID, transport: wire)
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let file = folder.appendingPathComponent("tasks.json")
        addTeardownBlock { try? FileManager.default.removeItem(at: folder) }
        return (wire, try RemoteTaskStore(file: file, connection: connection, client: client, now: now), file, client)
    }
    func eventually(_ condition: () async -> Bool) async throws {
        let end = ContinuousClock.now.advanced(by: .seconds(3))
        while !(await condition()), ContinuousClock.now < end { try await Task.sleep(for: .milliseconds(2)) }
        let satisfied = await condition(); XCTAssertTrue(satisfied)
    }
    func testSnapshotContinuesRunHistoryButSubscribesFromFirstPage() async throws {
        let (wire, store, _, _) = try fixture()
        let root = await wire.root
        await wire.pushRun(["run_id": "old-active", "session_id": root, "status": "running"])
        await wire.pushRun(["run_id": "older", "session_id": root, "status": "completed"])
        await wire.pushRun(["run_id": "newest", "session_id": root, "status": "running"])
        await wire.appendMessage("first page", run: "older")
        await wire.paginateSnapshot()
        await wire.holdSnapshots([2])
        await wire.commitDuringSnapshot()
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.snapshots == 2 }
        try await eventually { store.messages.last?.content == "between snapshot and subscribe" }
        let subscriptions = await wire.subscriptions
        XCTAssertEqual(subscriptions, [4])
        XCTAssertEqual(store.messages.map(\.content), ["first page", "between snapshot and subscribe"])
        XCTAssertEqual(store.eventCursor, 5, "Neither opening chat nor SSE may wait for run history")
        await wire.pushRun(["run_id": "old-active", "session_id": root, "status": "completed"])
        try await eventually { store.eventCursor == 6 }
        await wire.holdSnapshots([])
        try await eventually { store.sharedRuns.contains { $0.runID == "older" } }
        XCTAssertEqual(store.sharedRuns.first { $0.runID == "old-active" }?.status, "completed")
        XCTAssertEqual(store.eventCursor, 6)
    }

    func testBackgroundSnapshotResumesHistoryAfterReopenWithoutMovingSSEAnchor() async throws {
        let (wire, store, file, client) = try fixture()
        let root = await wire.root
        await wire.pushRun(["run_id": "older", "session_id": root, "status": "completed"])
        await wire.appendMessage("delivery", run: "older")
        await wire.paginateSnapshot()
        _ = try await store.refreshInboxInBackground()
        let reads = await wire.snapshots
        XCTAssertEqual(reads, 1)
        await wire.appendMessage("after snapshot")
        let reopened = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        reopened.foreground()
        defer { reopened.background() }
        try await eventually { reopened.eventCursor == 3 }
        try await eventually { reopened.sharedRuns.contains { $0.runID == "older" } }
        let subscriptions = await wire.subscriptions
        XCTAssertEqual(subscriptions, [2])
        XCTAssertEqual(reopened.messages.map(\.content), ["delivery", "after snapshot"])
    }

    func testSnapshotRejectsNonAdvancingRunContinuation() async throws {
        let (wire, _, _, client) = try fixture()
        await wire.paginateSnapshot(repeatCursor: true)
        let first = try await client.conversationSnapshot()
        do {
            _ = try await client.conversationSnapshot(runsBefore: try XCTUnwrap(first.runsBefore))
            XCTFail("A repeated continuation must not loop or acknowledge a partial snapshot")
        } catch AgentClientError.invalidResponse {}
        let reads = await wire.snapshots
        XCTAssertEqual(reads, 2)
    }

    func testBackgroundRefreshPersistsUnreadReplyWithoutSendingDraftOrStartingSubscription() async throws {
        let (wire, store, file, client) = try fixture()
        store.setDraft("未发送的草稿")
        await wire.appendMessage("手机挂起后 Mac 发来的消息")
        let changed = try await store.refreshInboxInBackground()
        XCTAssertTrue(changed)
        let repeated = try await store.refreshInboxInBackground()
        XCTAssertFalse(repeated)
        let restored = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        XCTAssertEqual(restored.messages.map(\.content), ["手机挂起后 Mac 发来的消息"])
        XCTAssertEqual(restored.draft, "未发送的草稿")
        XCTAssertEqual(restored.acknowledgedReadSequence, 0)
        let requests = await wire.requests
        XCTAssertTrue(requests.allSatisfy { $0.httpMethod == "GET" })
        let subscriptions = await wire.subscriptions
        XCTAssertTrue(subscriptions.isEmpty)
        restored.foreground()
        defer { restored.background() }
        try await eventually { await wire.streams.count == 1 }
        await wire.appendMessage("还有一条")
        try await eventually { restored.messages.count == 2 }
    }

    func testInboxCatchUpFillsCachedChatBeforeLiveHandshakeAndDedupesReplay() async throws {
        let (wire, store, file, client) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let cursor = try XCTUnwrap(store.eventCursor)
        store.setDraft("keep this draft")
        await wire.appendMessage("notification reply")
        await wire.setHoldSubscriptionHandshake(true)
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.subscriptions == [cursor] }

        XCTAssertEqual(store.messages.map(\.content), ["cached"])
        await store.catchUpInbox()
        let openStreams = await wire.streams.count
        XCTAssertEqual(openStreams, 0)
        XCTAssertEqual(store.messages.map(\.content), ["cached", "notification reply"])
        XCTAssertEqual(store.eventCursor, cursor, "Message catch-up must not consume SSE replay")
        XCTAssertEqual(store.acknowledgedReadSequence, 0)

        await wire.setHoldSubscriptionHandshake(false)
        try await eventually { (store.eventCursor ?? 0) > cursor }
        XCTAssertEqual(store.messages.map(\.content), ["cached", "notification reply"])
        store.background()
        let restored = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        XCTAssertEqual(restored.messages.map(\.content), ["cached", "notification reply"])
        XCTAssertEqual(restored.draft, "keep this draft")
        let requests = await wire.requests
        XCTAssertFalse(requests.contains { $0.httpMethod == "POST" })
    }

    func testNotificationCatchUpDoesNotWaitForAStalledForegroundPage() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let cursor = try XCTUnwrap(store.eventCursor)
        await wire.setHoldInboxPage(true)
        await wire.setHoldSubscriptionHandshake(true)
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.subscriptions == [cursor] }
        let foregroundRead = Task { await store.catchUpInbox() }
        try await eventually { await wire.inboxPageIsHeld }
        await wire.appendMessage("tap target")
        let lastMessageID = await wire.lastMessageID()
        let target = try XCTUnwrap(lastMessageID)
        XCTAssertEqual(store.messages.map(\.content), ["cached"])

        let tap = Task { await store.catchUpInbox(throughMessageID: target) }
        // Leave both the stale foreground page and live handshake blocked.
        try await eventually { store.messages.last?.id == target }
        XCTAssertEqual(store.messages.map(\.content), ["cached", "tap target"])
        await wire.setHoldInboxPage(false)
        await foregroundRead.value
        await tap.value
        XCTAssertEqual(store.messages.filter { $0.id == target }.count, 1)
        XCTAssertEqual(store.eventCursor, cursor)
        let streams = await wire.streams
        XCTAssertTrue(streams.isEmpty)
        let reads = await wire.requests.compactMap { request in
            request.httpMethod == "GET" ? request.url?.lastPathComponent : nil
        }.filter { ["messages", "snapshot"].contains($0) }
        XCTAssertEqual(reads, ["snapshot", "messages", "snapshot"])
    }

    func testLatestNotificationDoesNotWaitForSupersededTapSnapshot() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let cursor = store.eventCursor
        await wire.holdSnapshots([2])
        await wire.appendMessage("first tap")
        let firstID = await wire.lastMessageID()
        store.requestNotificationCatchUp(throughMessageID: try XCTUnwrap(firstID))
        defer { store.background() }
        try await eventually { await wire.snapshots == 2 }

        await wire.appendMessage("newest tap")
        let latestID = await wire.lastMessageID()
        let latest = try XCTUnwrap(latestID)
        store.requestNotificationCatchUp(throughMessageID: latest)

        // Never release the old wire response: only the new tap can fetch the latest reply.
        try await eventually { store.messages.last?.id == latest }
        XCTAssertEqual(store.messages.map(\.content), ["cached", "first tap", "newest tap"])
        XCTAssertEqual(store.eventCursor, cursor)
        let snapshots = await wire.snapshots
        XCTAssertEqual(snapshots, 3)
    }

    func testColdNotificationPreservesReplayWhenSubscriptionSnapshotWins() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        await wire.holdSnapshots([1, 2])
        await wire.setHoldSubscriptionHandshake(true)
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.snapshots == 1 }
        await wire.appendMessage("tapped reply")
        let lastID = await wire.lastMessageID()
        let target = try XCTUnwrap(lastID)
        let root = await wire.root
        await wire.pushRun(["run_id": "other", "session_id": root, "status": "running"])
        await wire.pushRunEvent(["event": "message.delta", "run_id": "other", "delta": "still streaming"])
        let tap = Task { await store.catchUpInbox(throughMessageID: target) }
        try await eventually { await wire.snapshots == 2 }

        await wire.holdSnapshots([2])
        try await eventually { await wire.subscriptions == [1] }
        await wire.holdSnapshots([])
        await tap.value
        XCTAssertEqual(store.messages.last?.id, target)
        XCTAssertEqual(store.eventCursor, 1)
        await wire.setHoldSubscriptionHandshake(false)
        try await eventually { store.sharedRunReplies["other"]?.partial == "still streaming" }
        XCTAssertEqual(store.messages.filter { $0.id == target }.count, 1)
    }

    func testNotificationFindsOlderTargetOutsideColdSnapshot() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.seed(100)
        await wire.appendMessage("tapped reply")
        let target = await wire.lastMessageID()
        await wire.seed(51)

        await store.catchUpInbox(throughMessageID: try XCTUnwrap(target))

        XCTAssertEqual(store.messages.first { $0.id == target }?.content, "tapped reply")
        XCTAssertEqual(store.messageCursor, 152)
        XCTAssertEqual(store.eventCursor, 152)
        XCTAssertTrue(store.hasOlderMessages)
        let historyReads = await wire.requests.filter { $0.url?.query?.contains("before=") == true }
        XCTAssertEqual(historyReads.count, 1)
    }

    func testNotificationReachesTargetBeyondForegroundPageBudget() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let cursor = try XCTUnwrap(store.eventCursor)
        await wire.seed(301)
        await wire.appendMessage("tapped reply")
        let target = await wire.lastMessageID()
        await wire.appendMessage("newer reply")

        await store.catchUpInbox(throughMessageID: try XCTUnwrap(target))

        XCTAssertEqual(store.messages.first { $0.id == target }?.content, "tapped reply")
        XCTAssertEqual(store.messages.last?.content, "newer reply")
        XCTAssertEqual(store.eventCursor, cursor)
    }

    func testNotificationSettlesRunWhileForegroundPageIsStalled() async throws {
        let (wire, store, _, _) = try fixture()
        try await store.refreshInboxInBackground()
        let root = await wire.root
        let run = "other-device"
        await wire.appendMessage("question", role: "user", run: run)
        await wire.pushRun(["run_id": run, "session_id": root, "status": "waiting_for_approval",
                            "pending_controls": [["prompt_id": "old", "kind": "approval", "choices": ["once", "deny"]]]])
        await wire.pushRunEvent(["event": "message.delta", "run_id": run, "delta": "partial"])
        await wire.pauseReplayHere()
        await wire.appendMessage("final", run: run)
        let target = await wire.lastMessageID()
        await wire.pushRun(["run_id": run, "session_id": root, "status": "completed"])
        await wire.setHoldInboxPage(true)
        let foregroundRead = Task { await store.catchUpInbox() }
        try await eventually { await wire.inboxPageIsHeld }
        store.foreground()
        defer { store.background() }
        try await eventually { store.sharedRunReplies[run]?.partial == "partial" }
        XCTAssertEqual(store.sharedRuns.first?.pendingControls?.first?.promptID, "old")
        let cursor = store.eventCursor

        let targetID = try XCTUnwrap(target)
        let tap = Task { await store.catchUpInbox(throughMessageID: targetID) }
        try await eventually { store.messages.contains { $0.id == targetID } }
        await wire.setHoldInboxPage(false)
        await foregroundRead.value
        await tap.value

        XCTAssertEqual(store.messages.map(\.content), ["question", "final"])
        XCTAssertEqual(store.sharedRuns.first?.status, "completed")
        XCTAssertNil(store.sharedRuns.first?.pendingControls)
        XCTAssertNil(store.sharedRunReplies[run])
        XCTAssertEqual(store.eventCursor, cursor)
    }

    func testInboxCatchUpKeepsCacheOfflineAndCanRetry() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        await wire.appendMessage("reply while offline")
        await wire.setLinkDown(true)
        await store.catchUpInbox()
        XCTAssertEqual(store.messages.map(\.content), ["cached"])

        await wire.setLinkDown(false)
        await store.catchUpInbox()
        XCTAssertEqual(store.messages.map(\.content), ["cached", "reply while offline"])
    }

    func testNotificationRetriesTargetAfterOfflineTapWithoutWaitingForLiveReplay() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let cursor = store.eventCursor
        await wire.appendMessage("tapped while offline")
        let target = await wire.lastMessageID()
        await wire.seed(60)
        let requestsBeforeTap = await wire.requests.count
        await wire.setLinkDown(true)
        store.requestNotificationCatchUp(throughMessageID: try XCTUnwrap(target))
        try await eventually { await wire.requests.count > requestsBeforeTap }
        XCTAssertEqual(store.messages.map(\.content), ["cached"])
        XCTAssertEqual(store.connectionState, .ready)
        XCTAssertNil(store.nextConnectionAttempt)

        await wire.setLinkDown(false)
        store.retryPendingNotificationCatchUp()
        try await eventually { store.messages.contains { $0.id == target } }
        XCTAssertEqual(store.messages.filter { $0.id == target }.count, 1)
        XCTAssertEqual(store.eventCursor, cursor)
        let requests = await wire.requests
        XCTAssertEqual(requests.filter { $0.url?.query?.contains("before=") == true }.count, 1)
        XCTAssertTrue(requests.allSatisfy { $0.httpMethod == "GET" })
    }

    func testNotificationRetriesWhenRouteRebindCancelsItsFirstSnapshot() async throws {
        let (wire, store, _, client) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let cursor = try XCTUnwrap(store.eventCursor)
        await wire.appendMessage("tapped reply")
        let target = await wire.lastMessageID()
        await wire.setHoldSubscriptionHandshake(true)
        await wire.holdSnapshots([2])
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.subscriptions == [cursor] }
        store.requestNotificationCatchUp(throughMessageID: try XCTUnwrap(target))
        try await eventually { await wire.snapshots == 2 }
        XCTAssertEqual(store.messages.map(\.content), ["cached"])

        try store.rebindConnection(store.connection, client: client)
        try await eventually { store.messages.contains { $0.id == target } }
        let snapshots = await wire.snapshots
        let streams = await wire.streams
        XCTAssertEqual(snapshots, 3)
        XCTAssertTrue(streams.isEmpty)
        XCTAssertEqual(store.eventCursor, cursor)
        XCTAssertEqual(store.messages.filter { $0.id == target }.count, 1)
    }

    func testNotificationSettlesWaitingForInputQuestionWithoutRefetchLoop() async throws {
        let (wire, store, _, _) = try fixture()
        try await store.refreshInboxInBackground()
        let root = await wire.root
        let run = "clarify-run"
        await wire.appendMessage("book flight", role: "user", run: run)
        await wire.pushRun(["run_id": run, "session_id": root, "status": "running", "execution_generation": 1])
        await wire.pushRunEvent(["event": "message.delta", "run_id": run, "delta": "drafting question..."])
        await wire.pauseReplayHere()
        await wire.appendMessage("Which date do you prefer?", run: run)
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.pushRun(["run_id": run, "session_id": root, "status": "waiting_for_input", "wait_reason": "clarify", "execution_generation": 1])

        store.foreground()
        defer { store.background() }
        try await eventually { store.sharedRunReplies[run]?.partial == "drafting question..." }
        let cursor = store.eventCursor

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { outcomes == [.satisfied] }

        XCTAssertTrue(store.messages.contains { $0.id == target })
        XCTAssertEqual(store.sharedRuns.first(where: { $0.runID == run })?.status, "waiting_for_input")
        XCTAssertNil(store.sharedRunReplies[run], "Committed question must clear stale streaming partial")
        XCTAssertEqual(store.eventCursor, cursor)

        let snapshotsAfterSettle = await wire.snapshots
        store.retryPendingNotificationCatchUp()
        try await Task.sleep(for: .milliseconds(30))
        let snapshotsAfterRetry = await wire.snapshots
        XCTAssertEqual(snapshotsAfterRetry, snapshotsAfterSettle, "Settled waiting_for_input tap must not re-fetch snapshots")
    }

    func testNotificationSettlesFailedRunAndBlocksStaleRunningReplay() async throws {
        let (wire, store, _, _) = try fixture()
        try await store.refreshInboxInBackground()
        let root = await wire.root
        let run = "failed-run"
        await wire.appendMessage("do risky task", role: "user", run: run)
        await wire.pushRun(["run_id": run, "session_id": root, "status": "running", "execution_generation": 1])
        await wire.pushRunEvent(["event": "message.delta", "run_id": run, "delta": "working..."])
        await wire.pauseReplayHere()
        await wire.pushRun(["run_id": run, "session_id": root, "status": "running", "execution_generation": 1])
        await wire.appendMessage("Task failed durably.", run: run)
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.pushRun(["run_id": run, "session_id": root, "status": "failed", "error": "boom", "execution_generation": 1])

        store.foreground()
        defer { store.background() }
        try await eventually { store.sharedRunReplies[run]?.partial == "working..." }

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { outcomes == [.satisfied] }

        XCTAssertEqual(store.sharedRuns.first(where: { $0.runID == run })?.status, "failed")
        XCTAssertNil(store.sharedRunReplies[run])

        // Replaying an older non-terminal run update from the same generation must not revert failed -> running.
        await wire.pushRun(["run_id": run, "session_id": root, "status": "running", "execution_generation": 1])
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertEqual(store.sharedRuns.first(where: { $0.runID == run })?.status, "failed")

        let snapshotsAfterSettle = await wire.snapshots
        store.retryPendingNotificationCatchUp()
        try await Task.sleep(for: .milliseconds(30))
        let snapshotsAfterRetry = await wire.snapshots
        XCTAssertEqual(snapshotsAfterRetry, snapshotsAfterSettle)
    }

    func testNotificationClearsPendingForReopenedRunAfterAuthoritativeSnapshot() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let root = await wire.root
        let run = "reopened-run"
        await wire.appendMessage("Original clarifying question?", run: run)
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        // User answered on Mac so the same run_id is active again when tapping the older question push.
        await wire.pushRun(["run_id": run, "session_id": root, "status": "started", "execution_generation": 2])

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { outcomes == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target })

        let snapshotsAfterSettle = await wire.snapshots
        store.retryPendingNotificationCatchUp()
        try await Task.sleep(for: .milliseconds(30))
        let snapshotsAfterRetry = await wire.snapshots
        XCTAssertEqual(snapshotsAfterRetry, snapshotsAfterSettle, "Authoritative snapshot landing the tapped message must stop retry loops even when its run reopened")
    }

    func testStaleAndMissingNotificationIDsExhaustCleanlyWithoutRepeatFetches() async throws {
        let (wire, store, _, client) = try fixture()
        await wire.appendMessage("very old notification")
        let rawStaleID = await wire.lastMessageID()
        let staleID = try XCTUnwrap(rawStaleID)
        await wire.seed(410)

        var staleOutcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: staleID) { staleOutcomes.append($0) }
        try await eventually { staleOutcomes == [.exhausted] }

        let snapshotsAfterExhaust = await wire.snapshots
        let beforeReadsAfterExhaust = await wire.requests.filter { $0.url?.query?.contains("before=") == true }.count
        let messageCountAfterExhaust = store.messages.count
        XCTAssertEqual(snapshotsAfterExhaust, 1)
        XCTAssertEqual(beforeReadsAfterExhaust, 3, "Stale notification lookback must stop at 3 pages")

        // Subsequent foreground/reconnect/rebind retries must not trigger more snapshots or unbounded memory growth.
        store.retryPendingNotificationCatchUp()
        try store.rebindConnection(store.connection, client: client)
        try await Task.sleep(for: .milliseconds(30))
        let snapshotsLater = await wire.snapshots
        let beforeReadsLater = await wire.requests.filter { $0.url?.query?.contains("before=") == true }.count
        XCTAssertEqual(snapshotsLater, snapshotsAfterExhaust)
        XCTAssertEqual(beforeReadsLater, beforeReadsAfterExhaust)
        XCTAssertEqual(store.messages.count, messageCountAfterExhaust)

        // Missing ID on a short history exhausts immediately with zero before= pages.
        let (shortWire, shortStore, _, _) = try fixture()
        await shortWire.seed(10)
        var missingOutcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        shortStore.requestNotificationCatchUp(throughMessageID: "deleted-message-id") { missingOutcomes.append($0) }
        try await eventually { missingOutcomes == [.exhausted] }
        let shortSnapshots = await shortWire.snapshots
        let shortBeforeReads = await shortWire.requests.filter { $0.url?.query?.contains("before=") == true }.count
        XCTAssertEqual(shortSnapshots, 1)
        XCTAssertEqual(shortBeforeReads, 0)
        shortStore.retryPendingNotificationCatchUp()
        try await Task.sleep(for: .milliseconds(20))
        let shortSnapshotsLater = await shortWire.snapshots
        XCTAssertEqual(shortSnapshotsLater, 1)
    }

    func testNotificationRebindBeforeObservingRestartsInFlightCatchUp() async throws {
        let (wire, store, _, client) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        await wire.appendMessage("tapped before observing")
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.holdSnapshots([2])

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { await wire.snapshots == 2 }

        // Rebind while observing == nil (e.g. cold/inactive wake route promotion).
        try store.rebindConnection(store.connection, client: client)
        try await eventually { outcomes == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target })
        let snapshots = await wire.snapshots
        XCTAssertEqual(snapshots, 3)
    }

    func testNotificationSnapshotAtCurrentCursorRestoresConnectionForOlderPage() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.seed(39)
        await wire.appendMessage("older tapped reply")
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.seed(110)
        try await store.refreshInboxInBackground()
        XCTAssertFalse(store.messages.contains { $0.id == target })

        // Force unavailable state while eventCursor already matches the latest server cursor.
        store.recordConnectionFailure(AgentClientError.http(status: 501, code: nil, message: nil))
        XCTAssertEqual(store.connectionState, .unavailable)

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { outcomes == [.satisfied] }
        XCTAssertEqual(store.connectionState, .ready)
        XCTAssertTrue(store.messages.contains { $0.id == target })
    }

    func testPassiveSSESettlingPendingNotificationClearsItAndHeartbeatRetriesTransientFailure() async throws {
        // 1. Passive SSE delivery after an offline tap clears pending notification without extra snapshot.
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        await wire.appendMessage("arrived via sse")
        let rawSSETarget = await wire.lastMessageID()
        let sseTarget = try XCTUnwrap(rawSSETarget)
        let requestsBeforeTap = await wire.requests.count
        await wire.setLinkDown(true)
        var sseOutcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: sseTarget) { sseOutcomes.append($0) }
        try await eventually { await wire.requests.count > requestsBeforeTap }
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertTrue(sseOutcomes.isEmpty)

        await wire.setLinkDown(false)
        store.foreground()
        defer { store.background() }
        try await eventually { sseOutcomes == [.satisfied] }
        let snapshotsAfterSSE = await wire.snapshots
        store.retryPendingNotificationCatchUp()
        try await Task.sleep(for: .milliseconds(30))
        let snapshotsAfterRetry = await wire.snapshots
        XCTAssertEqual(snapshotsAfterRetry, snapshotsAfterSSE)

        // 2. Transient socket error while foreground .ready retries automatically on liveConnectionConfirmed (heartbeat).
        let (wire2, store2, _, _) = try fixture()
        await wire2.appendMessage("cached")
        try await store2.refreshInboxInBackground()
        store2.foreground()
        defer { store2.background() }
        try await eventually { await wire2.streams.count == 1 && store2.connectionState == .ready }
        await wire2.appendMessage("missed during socket blip", broadcast: false)
        let rawRetryTarget = await wire2.lastMessageID()
        let retryTarget = try XCTUnwrap(rawRetryTarget)
        await wire2.failNextSnapshot(with: .networkConnectionLost)

        var retryOutcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store2.requestNotificationCatchUp(throughMessageID: retryTarget) { retryOutcomes.append($0) }
        try await eventually { await wire2.snapshots == 2 }
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertTrue(retryOutcomes.isEmpty)
        XCTAssertEqual(store2.connectionState, .ready)

        await wire2.heartbeat()
        try await eventually { retryOutcomes == [.satisfied] }
        XCTAssertTrue(store2.messages.contains { $0.id == retryTarget })
    }

    func testSupersededNotificationTapCancelsInFlightNotificationOlderPage() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("old tap target")
        let rawOldTarget = await wire.lastMessageID()
        let oldTarget = try XCTUnwrap(rawOldTarget)
        await wire.seed(60)
        await wire.setHoldBeforePage(true)

        store.requestNotificationCatchUp(throughMessageID: oldTarget)
        try await eventually { await wire.beforePageIsHeld }

        await wire.appendMessage("fresh tap target")
        let rawFreshTarget = await wire.lastMessageID()
        let freshTarget = try XCTUnwrap(rawFreshTarget)
        var freshOutcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: freshTarget) { freshOutcomes.append($0) }

        // Never release the stalled before= page from the superseded tap.
        try await eventually { freshOutcomes == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == freshTarget })
        await wire.setHoldBeforePage(false)
    }

    func testCachedBriefingNotificationSettlesImmediatelyWithoutNetworkRequest() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("Morning briefing summary", sourceKey: "dream-briefing:2026-12-14")
        let rawBriefingID = await wire.lastMessageID()
        let briefingID = try XCTUnwrap(rawBriefingID)
        try await store.refreshInboxInBackground()
        let requestsBefore = await wire.requests.count

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: briefingID) { outcomes.append($0) }
        XCTAssertEqual(outcomes, [.satisfied])
        let requestsAfter = await wire.requests.count
        XCTAssertEqual(requestsAfter, requestsBefore)
    }

    func testNotificationSupersedeCancelsHungPreWakeSnapshotOnConnectionRecovery() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        await wire.appendMessage("tapped reply after long suspension")
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.holdSnapshots([2])

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { await wire.snapshots == 2 }
        XCTAssertTrue(store.hasActiveNotificationCatchUp)
        XCTAssertFalse(store.messages.contains { $0.id == target })

        // Supervisor proved the link ready after breaking DERP / resetting Relay: supersede
        // the hung pre-wake snapshot #2 immediately without waiting for its timeout.
        store.retryPendingNotificationCatchUp(queueIfInFlight: true, supersedeInFlight: true)
        try await eventually { outcomes == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target })
        XCTAssertFalse(store.hasActiveNotificationCatchUp)
        let snapshots = await wire.snapshots
        XCTAssertEqual(snapshots, 3)
        await wire.holdSnapshots([])
    }

    func testNotificationSupersedeDuringOwnSnapshotConfirmationDoesNotCancelOlderPageLookup() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("older tapped reply")
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.seed(70)

        var restoredCallbacks = 0
        store.onConnectionRestored = { [weak store] in
            restoredCallbacks += 1
            // Mirrors PhoneRemoteAgent.startConnectedServices(): must never cancel the
            // very notification catch-up whose snapshot just confirmed the connection.
            store?.retryPendingNotificationCatchUp(queueIfInFlight: true, supersedeInFlight: true)
        }

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { outcomes == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target })
        XCTAssertGreaterThanOrEqual(restoredCallbacks, 1)
        let snapshots = await wire.snapshots
        XCTAssertEqual(snapshots, 1, "Self-confirmation from readInboxSnapshot must not trigger a redundant second snapshot")
    }

    func testNotificationLinkFailureNotifiesSupervisorWithBoundedTimeoutWithoutBackingOffOutbox() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        await wire.appendMessage("tapped on silent foreground link")
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.failNextSnapshot(with: .timedOut)

        var reportedFailures: [Error] = []
        store.onNotificationCatchUpLinkFailure = { reportedFailures.append($0) }

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { reportedFailures.count == 1 }
        XCTAssertEqual((reportedFailures.first as? URLError)?.code, .timedOut)
        XCTAssertTrue(outcomes.isEmpty)
        XCTAssertEqual(store.connectionState, .ready)
        XCTAssertNil(store.nextConnectionAttempt)

        let lastSnapshotReq = await wire.requests.last(where: { $0.url?.path == "/momo/v1/conversation/snapshot" })
        XCTAssertEqual(lastSnapshotReq?.timeoutInterval, 10)
    }

    func testNotificationAppliesMissingTailMessageEvenWhenSnapshotCursorMatchesEventCursor() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let target = await wire.appendMessageWithoutCursorAdvance("same-cursor tail reply")

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { outcomes == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target && $0.content == "same-cursor tail reply" })
    }

    func testNotificationCatchUpAutoRetriesAfterTransientHTTP503WithoutWaitingForHeartbeat() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.streams.count == 1 && store.connectionState == .ready }

        await wire.appendMessage("reply after transient 503", broadcast: false)
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.rejectNextSnapshot(status: 503)

        var reportedFailures: [Error] = []
        store.onNotificationCatchUpLinkFailure = { reportedFailures.append($0) }

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { outcomes == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target && $0.content == "reply after transient 503" })
        XCTAssertEqual(reportedFailures.count, 1, "Transient HTTP 503 on notification snapshot must notify supervisor")
    }

    func testNotificationCatchUpAutoRetriesAfterTransientSocketFailureWithoutHeartbeat() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        await wire.appendMessage("reply after transient socket blip", broadcast: false)
        let rawTarget = await wire.lastMessageID()
        let target = try XCTUnwrap(rawTarget)
        await wire.failNextSnapshot(with: .networkConnectionLost)

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target) { outcomes.append($0) }
        try await eventually { await wire.snapshots == 2 }
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertTrue(outcomes.isEmpty, "Initial transient failure should not settle immediately before bounded retry")

        // Without any external heartbeat or manual retryPendingNotificationCatchUp(), bounded retry must self-heal.
        try await eventually { outcomes == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target && $0.content == "reply after transient socket blip" })
    }

    func testNotificationSupersedePreservesPostRecoverySnapshotWhileSupersedingPreRecoverySnapshot() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        await wire.appendMessage("post-recovery reply")
        let rawTarget1 = await wire.lastMessageID()
        let target1 = try XCTUnwrap(rawTarget1)
        await wire.holdSnapshots([2])

        // Transport recovery happened BEFORE snapshot #2 started: recovery confirmation must NOT abort it.
        store.noteTransportRecovery()
        var outcomes1: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target1) { outcomes1.append($0) }
        try await eventually { await wire.snapshots == 2 }
        store.retryPendingNotificationCatchUp(queueIfInFlight: true, supersedeInFlight: true)
        try await Task.sleep(for: .milliseconds(30))
        let snapshotsWhileHeld = await wire.snapshots
        XCTAssertEqual(snapshotsWhileHeld, 2, "Healthy post-recovery snapshot must not be cancelled and duplicated when SSE/capabilities confirms first")
        await wire.holdSnapshots([])
        try await eventually { outcomes1 == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target1 })

        // Now start snapshot #3, then perform a NEW transport recovery (e.g. silent-socket rotation):
        // recovery confirmation MUST immediately supersede the pre-recovery hung snapshot #3.
        await wire.appendMessage("after silent socket rotation")
        let rawTarget2 = await wire.lastMessageID()
        let target2 = try XCTUnwrap(rawTarget2)
        await wire.holdSnapshots([3])
        var outcomes2: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationCatchUp(throughMessageID: target2) { outcomes2.append($0) }
        try await eventually { await wire.snapshots == 3 }
        store.noteTransportRecovery()
        store.retryPendingNotificationCatchUp(queueIfInFlight: true, supersedeInFlight: true)
        try await eventually { outcomes2 == [.satisfied] }
        XCTAssertTrue(store.messages.contains { $0.id == target2 })
        let finalSnapshots = await wire.snapshots
        XCTAssertEqual(finalSnapshots, 4)
        await wire.holdSnapshots([])
    }

    func testMarkCurrentSubscriptionStalePreservesFreshPostRecoverySSEAndReplacesStalePreRecoverySSE() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()

        // Calling markCurrentSubscriptionStale before store.foreground() must NOT kill the brand-new SSE #1.
        store.markCurrentSubscriptionStale()
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.streams.count == 1 && store.connectionState == .ready }
        await store.retryConnection(ifNeeded: true)
        try await Task.sleep(for: .milliseconds(30))
        let subsAfterFresh = await wire.subscriptions.count
        let detachedAfterFresh = await wire.detached
        XCTAssertEqual(subsAfterFresh, 1, "Fresh post-recovery SSE #1 that already received ready must not be killed by retryConnection(ifNeeded: true)")
        XCTAssertEqual(detachedAfterFresh, 0)

        // Marking an ALREADY-connected old SSE stale (e.g. kept alive across backgrounding or Mac runtimeEpoch change)
        // MUST replace it on retryConnection(ifNeeded: true).
        store.markCurrentSubscriptionStale()
        await store.retryConnection(ifNeeded: true)
        try await eventually {
            let subs = await wire.subscriptions.count
            let detached = await wire.detached
            return subs == 2 && detached >= 1
        }
    }

    func testNotificationSnapshotCatchUpFetchesRunsForNonFinalNotificationEvenWithoutUnsettledLocalRuns() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        let root = await wire.root
        await wire.pushRun(["run_id": "failed-bg-run", "session_id": root, "status": "failed", "error": "tool failed", "execution_generation": 1])
        await wire.pushRun(["run_id": "control-bg-run", "session_id": root, "status": "waiting_for_input", "execution_generation": 1, "pending_controls": [["prompt_id": "p1", "kind": "approval", "title": "Allow?"]]])
        let snapshotsBefore = await wire.snapshots

        var outcomes: [RemoteTaskStore.NotificationCatchUpOutcome] = []
        store.requestNotificationSnapshotCatchUp { outcomes.append($0) }
        try await eventually { outcomes == [.satisfied] }
        let snapshotsAfter = await wire.snapshots
        XCTAssertEqual(snapshotsAfter, snapshotsBefore + 1, "Non-final notification catch-up must fetch /conversation/snapshot even when local store has no unsettled runs")
        XCTAssertTrue(store.sharedRuns.contains { $0.runID == "failed-bg-run" && $0.status == "failed" })
        XCTAssertTrue(store.sharedRuns.contains { $0.runID == "control-bg-run" && $0.status == "waiting_for_input" })
    }

    func testBackgroundInboxRefreshFailureDoesNotBackOffForegroundConnection() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.appendMessage("cached")
        try await store.refreshInboxInBackground()
        await wire.failNextSnapshot(with: .networkConnectionLost)

        do {
            _ = try await store.refreshInboxInBackground()
            XCTFail("Expected background refresh failure")
        } catch {
            XCTAssertEqual((error as? URLError)?.code, .networkConnectionLost)
        }
        XCTAssertEqual(store.connectionState, .ready)
        XCTAssertNil(store.nextConnectionAttempt)
    }

    func testCatchUpSocketFailureDoesNotBackOffPendingSends() async throws {
        let (wire, store, _, _) = try fixture()
        try await store.refreshInboxInBackground()
        XCTAssertEqual(store.connectionState, .ready)
        await wire.failNextInboxRead(with: .networkConnectionLost)

        await store.catchUpInbox()

        XCTAssertEqual(store.connectionState, .ready)
        XCTAssertNil(store.nextConnectionAttempt)
        store.setDraft("send despite catch-up failure")
        let id = try store.enqueue()
        await store.refresh()
        XCTAssertNotNil(store.tasks.first(where: { $0.id == id })?.admittedAt)
    }

    func testNotificationCatchUpSettlesStreamingReplyBeforeLiveHandshake() async throws {
        let (wire, store, file, client) = try fixture()
        await wire.keepPostStreaming()
        store.foreground()
        try await eventually { await wire.streams.count == 1 }
        store.setDraft("start while open")
        let id = try store.enqueue()
        await store.refresh(userInitiated: true)
        let run = try XCTUnwrap(store.tasks.first(where: { $0.id == id })?.run)
        try await eventually { store.tasks.first(where: { $0.id == id })?.reply?.partial == "first token" }
        store.background()
        try await eventually { await wire.streams.isEmpty }
        let restored = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        let cursor = try XCTUnwrap(restored.eventCursor)
        XCTAssertEqual(restored.tasks.first(where: { $0.id == id })?.reply?.partial, "first token")

        let root = await wire.root
        await wire.pushRun(["run_id": run.runID, "session_id": root, "status": "running"])
        await wire.pushRunEvent(["event": "message.delta", "run_id": run.runID, "delta": "old partial"])
        await wire.appendMessage("final reply", run: run.runID)
        await wire.pushRun(["run_id": run.runID, "session_id": root, "status": "completed"])
        await wire.pushRun(["run_id": "other-run", "session_id": root, "status": "running"])
        await wire.pushRunEvent(["event": "message.delta", "run_id": "other-run", "delta": "keep this live text"])
        await wire.setHoldSubscriptionHandshake(true)
        restored.foreground()
        defer { restored.background() }
        try await eventually { await wire.subscriptions == [0, cursor] }

        await restored.catchUpInbox()

        let openStreams = await wire.streams.count
        XCTAssertEqual(openStreams, 0)
        XCTAssertEqual(restored.messages.last?.content, "final reply")
        XCTAssertTrue(restored.tasks.first(where: { $0.id == id })?.run?.isTerminal == true)
        XCTAssertTrue(restored.sharedRuns.first(where: { $0.runID == run.runID })?.isTerminal == true,
                      "Both run sources that gate the live bubble must be terminal")
        XCTAssertNil(restored.sharedRunReplies[run.runID])
        XCTAssertEqual(restored.eventCursor, cursor)

        await wire.setHoldSubscriptionHandshake(false)
        try await eventually { restored.sharedRunReplies["other-run"]?.partial == "keep this live text" }
        await wire.appendMessage("after reconnect")
        try await eventually { restored.messages.last?.content == "after reconnect" }
        XCTAssertEqual(restored.messages.filter { $0.content == "final reply" }.count, 1)
        XCTAssertTrue(restored.tasks.first(where: { $0.id == id })?.run?.isTerminal == true)
    }

    func testColdNotificationCatchUpUsesLatestSnapshotWithoutStartingLiveStream() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.seed(301)
        await wire.appendMessage("notification reply")
        let target = await wire.lastMessageID()

        store.requestNotificationCatchUp(throughMessageID: try XCTUnwrap(target))
        try await eventually { store.messages.last?.id == target }

        XCTAssertEqual(store.messages.last?.content, "notification reply")
        XCTAssertTrue(store.hasOlderMessages)
        let snapshots = await wire.snapshots, subscriptions = await wire.subscriptions
        XCTAssertEqual(snapshots, 1)
        XCTAssertTrue(subscriptions.isEmpty)
    }

    func testMultipleMessagesShareSubscriptionAndLateReceiptCannotRegressPushedCompletion() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        for text in ["one", "two"] {
            store.setDraft(text); _ = try store.enqueue(); await store.refresh(userInitiated: true)
        }
        try await eventually { store.messages.count == 4 && store.tasks.allSatisfy { $0.run?.isTerminal == true } }
        XCTAssertEqual(store.tasks.map { $0.run?.status }, ["completed", "completed"])
        XCTAssertTrue(store.tasks.allSatisfy { $0.firstTextReceivedAt != nil })
        XCTAssertFalse(store.waitingForReply)
        await store.refresh(); await store.refresh()
        let requests = await wire.requests, subscriptions = await wire.subscriptions
        XCTAssertEqual(subscriptions.count, 1)
        XCTAssertFalse(requests.contains { $0.url?.path == "/v1/capabilities" && $0.timeoutInterval == 5 })
        XCTAssertEqual(requests.filter { $0.url?.path == "/momo/v1/conversation/messages" && $0.httpMethod == "POST" }.count, 2)
        XCTAssertFalse(requests.contains { $0.url?.path.hasPrefix("/v1/runs/") == true })
        XCTAssertFalse(requests.contains { $0.url?.path == "/momo/v1/conversation/runs" })
        XCTAssertTrue(requests.filter { $0.httpMethod == "POST" }.allSatisfy { $0.value(forHTTPHeaderField: "Accept") != "text/event-stream" })
    }
    func testPushedAdmissionReleasesOutboxWhilePostResponseIsHeld() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        await wire.delayPostResponses()
        for text in ["first", "second"] {
            store.setDraft(text)
            _ = try store.enqueue()
        }
        let delivery = Task { await store.refresh(userInitiated: true) }
        defer { delivery.cancel() }
        try await eventually { store.tasks.count == 2 && store.tasks.allSatisfy { $0.admittedAt != nil } }
        await delivery.value
        let posts = await wire.requests.filter { $0.httpMethod == "POST" && $0.url?.path.hasSuffix("/messages") == true }
        XCTAssertEqual(posts.count, 2)
    }

    func testBackgroundResumeUsesPersistedCursorAndDedupesReplayedMessage() async throws {
        let (wire, store, file, client) = try fixture()
        store.foreground(); try await eventually { await wire.subscriptions.count == 1 }
        await wire.appendMessage("from Mac")
        try await eventually { store.messages.count == 1 }
        let cursor = try XCTUnwrap(store.eventCursor)
        store.background()
        await wire.appendMessage("finished while phone asleep")
        let restored = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        restored.foreground(); defer { restored.background() }
        try await eventually { restored.messages.count == 2 }
        await wire.repeatLast()
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertEqual(restored.messages.count, 2)
        let after = await wire.subscriptions, snapshots = await wire.snapshots
        XCTAssertEqual(after, [0, cursor]); XCTAssertEqual(snapshots, 1)
    }
    func testLostPostReceiptCannotUndoAdmissionAlreadyReceivedOnSubscription() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.losePostReceipt()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        store.setDraft("accepted over live stream"); _ = try store.enqueue()
        await store.refresh(userInitiated: true)
        XCTAssertEqual(store.connectionState, .ready)
        try await eventually { store.tasks.last?.run?.isTerminal == true }
        XCTAssertEqual(store.tasks.last?.run?.status, "completed")
        XCTAssertNil(store.tasks.last?.lastError)
        XCTAssertFalse(store.tasks.last!.deliveryFailed)
        XCTAssertEqual(store.messages.count, 2)
        await store.refresh()
        let posts = await wire.requests.filter { $0.httpMethod == "POST" }
        XCTAssertEqual(posts.count, 1)
    }
    func testPathNotificationsPreserveOpeningAndReceivingSubscription() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.delaySubscriptionHandshake()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        await store.retryConnection(ifNeeded: true)
        try await eventually { await wire.streams.count == 1 }
        await wire.appendMessage("before path change")
        try await eventually { store.messages.count == 1 }
        for _ in 0..<3 { await store.retryConnection(ifNeeded: true) }
        await wire.appendMessage("after path change")
        try await eventually { store.messages.count == 2 }
        let subscriptions = await wire.subscriptions
        let closed = await wire.detached
        XCTAssertEqual(subscriptions.count, 1)
        XCTAssertEqual(closed, 0)
    }

    func testEndedSubscriptionAutomaticallyReplacedWithoutSendingAnotherMessage() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.failSubscriptionOnce()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        await wire.appendMessage("completed while subscription was unavailable")
        try await eventually { await wire.subscriptions.count == 2 }
        try await eventually { store.messages.count == 1 }
        let subscriptions = await wire.subscriptions
        XCTAssertEqual(subscriptions, [0, 0])
        XCTAssertEqual(store.messages.first?.content, "completed while subscription was unavailable")
    }

    func testEstablishedStreamDropChecksSnapshotBeforeReportingMacOffline() async throws {
        let (wire, store, _, _) = try fixture()
        var states: [RemoteTaskStore.ConnectionState] = []
        store.onConnectionDiagnostic = { _, state, _, _ in states.append(state) }
        store.foreground(); defer { store.background() }
        try await eventually { await wire.streams.count == 1 && store.connectionState == .ready }
        await wire.appendMessage("before interruption")
        try await eventually { store.messages.count == 1 }
        let before = await wire.snapshots
        await wire.disconnect()
        try await eventually { await wire.subscriptions.count >= 2 }
        let after = await wire.snapshots
        XCTAssertEqual(after, before + 1)
        XCTAssertFalse(states.contains(.retrying))
        await wire.appendMessage("after reconnect")
        try await eventually { store.messages.count == 2 }
        await wire.setLinkDown(true)
        await wire.disconnect()
        try await eventually { store.connectionState == .retrying }
    }

    func testRepeatedStreamFailuresCatchUpOverHTTPAndResumeWithoutResending() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.rejectSubscription(502)
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        await wire.appendMessage("arrived during outage")
        try await eventually { store.messages.count == 1 && store.connectionState == .ready }
        store.setDraft("send during outage")
        _ = try store.enqueue()
        await store.refresh(userInitiated: true)
        try await eventually { store.messages.last?.content == "finished" && store.tasks.last?.run?.status == "completed" }
        await wire.rejectSubscription(nil)
        try await eventually { await wire.streams.count == 1 }
        await wire.appendMessage("back on stream")
        try await eventually { store.messages.count == 4 }
        let requests = await wire.requests
        XCTAssertEqual(requests.filter { $0.url?.path == "/momo/v1/conversation/messages" && $0.httpMethod == "POST" }.count, 1)
        XCTAssertEqual(Set(store.messages.map(\.id)).count, 4)
    }

    func testSameStoreResumesBackgroundCompletionAndColdReopenKeepsCanonicalReply() async throws {
        let (wire, store, file, client) = try fixture()
        store.foreground(); try await eventually { await wire.subscriptions.count == 1 }
        store.background()
        await wire.appendMessage("finished after suspension", run: "accepted-run")
        store.foreground(); defer { store.background() }
        try await eventually { store.messages.count == 1 }
        await wire.repeatLast()
        let reopened = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        XCTAssertEqual(reopened.messages.map(\.id), store.messages.map(\.id))
        XCTAssertEqual(reopened.eventCursor, store.eventCursor)
        XCTAssertEqual(reopened.messages.count, 1)
    }
    func testTransientSendFailureStaysPendingAndAutomaticallyUsesSameOperation() async throws {
        var clock = Date()
        let (wire, store, _, _) = try fixture(now: { clock })
        await wire.rejectPostOnce()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        store.setDraft("recover without red failure"); let id = try store.enqueue()
        await store.refresh(userInitiated: true)
        XCTAssertEqual(store.connectionState, .retrying)
        XCTAssertFalse(store.tasks.last!.deliveryFailed)
        XCTAssertNil(store.tasks.last?.run)
        XCTAssertFalse(store.waitingForReply, "No admission means no read receipt or typing")
        clock = try XCTUnwrap(store.nextConnectionAttempt).addingTimeInterval(1)
        await store.refresh()
        try await eventually { store.tasks.last?.run?.status == "completed" }
        XCTAssertEqual(store.tasks.last?.id, id)
        let posts = await wire.requests.filter { $0.httpMethod == "POST" }
        XCTAssertEqual(posts.count, 2)
        XCTAssertEqual(posts.first?.httpBody, posts.last?.httpBody)
    }
    func testTransportRecoveryImmediatelyReplaysOnlyTheDurableOperation() async throws {
        for code in [URLError.badURL, .networkConnectionLost, .notConnectedToInternet] {
        let (wire, store, _, _) = try fixture()
        await wire.failPostOnce(code)
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        store.setDraft("repair the pool"); let id = try store.enqueue()
        await store.refresh(userInitiated: true)
        XCTAssertEqual(store.connectionState, .ready)
        XCTAssertEqual(store.tasks.last?.id, id)
        try await eventually { store.tasks.last?.run?.isTerminal == true }
        XCTAssertEqual(store.tasks.last?.run?.status, "completed")
        XCTAssertFalse(store.tasks.last!.deliveryFailed)
        let posts = await wire.requests.filter { $0.httpMethod == "POST" }
        XCTAssertEqual(posts.count, 2)
        XCTAssertEqual(posts.first?.httpBody, posts.last?.httpBody)
        }
    }
    func testMissedCommitBetweenSnapshotAndSubscribeAndOlderPagesLoadOnDemand() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.seed(205)
        await wire.commitDuringSnapshot()
        store.foreground(); defer { store.background() }
        // Cold connect fetches ONLY the latest tail page (50) + missed live commit (seq 206),
        // never eagerly draining all older pages in the background.
        try await eventually { store.messages.count == 51 && store.messageCursor == 206 }
        XCTAssertTrue(store.hasOlderMessages)
        XCTAssertEqual(store.messages.last?.content, "between snapshot and subscribe")
        let eagerBefore = await wire.requests.filter {
            $0.url?.path == "/momo/v1/conversation/messages" && $0.url?.query?.contains("before=") == true
        }.count
        XCTAssertEqual(eagerBefore, 0, "Connect must not eagerly download older history pages")

        // Scrolling up loads older pages lazily one page (50) at a time until complete.
        var pages = 0
        while store.hasOlderMessages {
            let loaded = await store.loadOlderPage()
            XCTAssertTrue(loaded)
            pages += 1
            XCTAssertLessThanOrEqual(pages, 5)
        }
        XCTAssertEqual(store.messages.count, 206)
        XCTAssertEqual(Set(store.messages.map(\.id)).count, 206)
        XCTAssertEqual(store.messages.first?.seq, 1)
        XCTAssertEqual(store.messages.last?.seq, 206)
        XCTAssertFalse(store.hasOlderMessages)
    }
    func testDisconnectCatchesUpWithoutResubmittingAndForeignGenerationCannotWrite() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        await wire.disconnect()
        await wire.appendMessage("offline result")
        try await eventually { store.messages.count == 1 }
        // HTTP catch-up can finish before the replacement stream opens.
        try await eventually { await wire.streams.count == 1 }
        let cursor = store.eventCursor
        await wire.foreignEvent()
        try await eventually { store.connectionState == .unavailable }
        XCTAssertEqual(store.eventCursor, cursor); XCTAssertEqual(store.messages.count, 1)
        XCTAssertEqual(store.connectionState, .unavailable)
        await store.retryConnection()
        try await eventually { store.connectionState == .ready }
        await wire.appendMessage("after explicit recovery")
        try await eventually { store.messages.count == 2 }
        let requests = await wire.requests
        XCTAssertFalse(requests.contains { $0.httpMethod == "POST" })
    }
    func testReconnectingLegacyJournalAcceptsRevisedDreamBriefingOnly() async throws {
        for briefing in [true, false] {
            let (wire, store, file, client) = try fixture()
            await wire.appendMessage("current text", sourceKey: briefing ? "dream-briefing:updated" : nil)
            store.foreground()
            try await eventually { store.messages.count == 1 }
            store.background()
            var saved = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any])
            var rows = try XCTUnwrap(saved["messages"] as? [[String: Any]])
            rows[0]["content"] = "previous text"
            rows[0].removeValue(forKey: "source_key")
            saved["messages"] = rows
            saved.removeValue(forKey: "eventCursor")
            try JSONSerialization.data(withJSONObject: saved).write(to: file)
            let restored = try RemoteTaskStore(file: file, connection: store.connection, client: client)
            restored.foreground()
            defer { restored.background() }
            if briefing {
                try await eventually { restored.messages.first?.content == "current text" && restored.connectionState == .ready }
                XCTAssertEqual(restored.messages.map(\.id), store.messages.map(\.id))
                let reopened = try RemoteTaskStore(file: file, connection: store.connection, client: client)
                XCTAssertEqual(reopened.messages, restored.messages)
            } else {
                try await eventually { restored.connectionState == .unavailable }
                XCTAssertEqual(restored.messages.first?.content, "previous text")
            }
        }
    }

    func testSnapshotRecoveryReplacesDisconnectedGapWithContiguousTailAndLoadsOlderOnDemand() async throws {
        let (wire, store, file, client) = try fixture()
        await wire.seed(5)
        store.foreground()
        try await eventually { store.messages.count == 5 }
        store.background()
        var saved = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as! [String: Any]
        saved.removeValue(forKey: "eventCursor")
        try JSONSerialization.data(withJSONObject: saved).write(to: file)
        await wire.seed(200)
        let restored = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        restored.foreground(); defer { restored.background() }
        // Disconnected 200-message gap drops the stale [1..5] island so there is never a silent hole,
        // presenting the fresh contiguous 50-message tail [156..205] immediately with zero eager backfill.
        try await eventually { restored.messages.count == 50 && restored.messageCursor == 205 }
        XCTAssertEqual(restored.messages.first?.seq, 156)
        XCTAssertEqual(restored.messages.last?.seq, 205)
        XCTAssertTrue(restored.hasOlderMessages)
        let snapshots = await wire.snapshots
        XCTAssertEqual(snapshots, 2)

        while restored.hasOlderMessages {
            _ = await restored.loadOlderPage()
        }
        XCTAssertEqual(restored.messages.count, 205)
        XCTAssertEqual(Set(restored.messages.map(\.seq)).count, 205)
        XCTAssertEqual(restored.messages.first?.seq, 1)
    }

    func testHotTailPersistenceStaysCompactAndReconnectPreservesLoadedHistoryWithoutRefetching() async throws {
        let (wire, store, file, client) = try fixture()
        await wire.seed(205)
        store.foreground()
        try await eventually { store.messages.count == 50 && store.hasOlderMessages }
        while store.hasOlderMessages {
            _ = await store.loadOlderPage()
        }
        XCTAssertEqual(store.messages.count, 205)
        XCTAssertFalse(store.hasOlderMessages)
        let beforeRequestsInitial = await wire.requests.filter {
            $0.url?.path == "/momo/v1/conversation/messages" && $0.url?.query?.contains("before=") == true
        }.count
        XCTAssertEqual(beforeRequestsInitial, 4)

        // Persisting after scrolling through 205 messages keeps tasks.json bounded to the 50-message hot tail.
        store.background()
        let savedDoc = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as! [String: Any]
        let savedMessages = try XCTUnwrap(savedDoc["messages"] as? [[String: Any]])
        XCTAssertEqual(savedMessages.count, RemoteTaskStore.persistedHotTailLimit)
        XCTAssertEqual(savedDoc["olderMessagesBefore"] as? Int, 156)

        // Cold reopen starts instantaneously at the hot 50-message tail with zero eager before= requests.
        var saved = savedDoc
        saved.removeValue(forKey: "eventCursor")
        try JSONSerialization.data(withJSONObject: saved).write(to: file)
        let restored = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        XCTAssertEqual(restored.messages.count, RemoteTaskStore.persistedHotTailLimit)
        XCTAssertTrue(restored.hasOlderMessages)
        restored.foreground(); defer { restored.background() }
        try await eventually { await wire.snapshots == 2 && restored.connectionState == .ready }
        try await Task.sleep(for: .milliseconds(80))
        let beforeRequestsAfter = await wire.requests.filter {
            $0.url?.path == "/momo/v1/conversation/messages" && $0.url?.query?.contains("before=") == true
        }.count
        XCTAssertEqual(beforeRequestsAfter, beforeRequestsInitial,
                       "Reconnect snapshot must not trigger eager before= downloads")
        XCTAssertEqual(restored.messages.count, RemoteTaskStore.persistedHotTailLimit)
    }

    func testHotTailCompactionHealsStaleCompletedNeedsReviewAndPrunesOldSharedRuns() async throws {
        let (_, store, file, client) = try fixture()
        store.foreground()
        try await eventually { store.conversation != nil }
        store.background()
        let baseDoc = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as! [String: Any]
        let nowTs = Date().timeIntervalSince1970
        let assistantID = store.connection.assistantID.uuidString.lowercased()
        let oldTaskID = UUID()
        let oldNotAppliedTaskID = UUID()

        var messages: [[String: Any]] = []
        var runs: [[String: Any]] = []
        for idx in 1...60 {
            let runID = "run-\(idx)"
            messages.append([
                "id": "u-\(idx)", "seq": idx * 2 - 1, "role": "user",
                "content": "问题 \(idx)", "created_at": nowTs - Double(200 - idx),
                "operation_id": idx == 1 ? oldTaskID.uuidString : UUID().uuidString,
                "run_id": runID
            ])
            messages.append([
                "id": "a-\(idx)", "seq": idx * 2, "role": "assistant",
                "content": "回复 \(idx)", "created_at": nowTs - Double(199 - idx),
                "run_id": runID
            ])
            runs.append([
                "run_id": runID, "session_id": "momo-main-\(assistantID)",
                "status": "completed", "created_at": nowTs - Double(200 - idx)
            ])
        }
        // Extra unreferenced ancient terminal sharedRuns (mirrors long-lived production journals).
        for idx in 1...40 {
            runs.insert([
                "run_id": "ancient-run-\(idx)", "session_id": "momo-main-\(assistantID)",
                "status": "completed", "created_at": nowTs - Double(1000 - idx)
            ], at: 0)
        }
        // Ancient completed task at seq=1 carrying stale `needsReview: true` (from pre-fix applyLiveRun).
        let staleCompletedTask: [String: Any] = [
            "id": oldTaskID.uuidString,
            "sessionID": "momo-main-\(assistantID)",
            "input": "问题 1",
            "createdAt": nowTs - 199,
            "needsReview": true,
            "stopRequested": false,
            "run": [
                "run_id": "run-1",
                "session_id": "momo-main-\(assistantID)",
                "status": "completed",
                "created_at": nowTs - 199
            ]
        ]
        // Genuine unresolved delivery failure (run == nil, needsReview == true) must still be preserved.
        let genuineFailedTask: [String: Any] = [
            "id": oldNotAppliedTaskID.uuidString,
            "sessionID": "momo-main-\(assistantID)",
            "input": "未送达消息",
            "createdAt": nowTs - 5,
            "needsReview": true,
            "stopRequested": false
        ]

        var bloated = baseDoc
        bloated["messages"] = messages
        bloated["messageCursor"] = 120
        bloated["eventCursor"] = 120
        bloated["tasks"] = [staleCompletedTask, genuineFailedTask]
        bloated["sharedRuns"] = runs
        try JSONSerialization.data(withJSONObject: bloated).write(to: file)

        let reopened = try RemoteTaskStore(file: file, connection: store.connection, client: client)
        XCTAssertEqual(reopened.messages.count, RemoteTaskStore.persistedHotTailLimit,
                       "Ancient completed task with stale needsReview must not pin 120 messages in hot tail")
        XCTAssertEqual(reopened.messages.first?.seq, 71)
        XCTAssertTrue(reopened.hasOlderMessages)
        XCTAssertFalse(reopened.tasks.contains(where: { $0.id == oldTaskID }),
                       "Stale completed task outside hot tail must be healed and compacted")
        XCTAssertTrue(reopened.tasks.contains(where: { $0.id == oldNotAppliedTaskID && $0.needsReview && $0.deliveryFailed }),
                      "Genuine delivery-failed task must remain preserved")
        XCTAssertLessThanOrEqual(reopened.sharedRuns.count, 30,
                                 "Unreferenced ancient terminal sharedRuns must be pruned on init")
        XCTAssertFalse(reopened.sharedRuns.contains(where: { $0.runID == "ancient-run-1" }))

        // Background persist writes the compacted hot tail + pruned sharedRuns durably to tasks.json.
        reopened.background()
        let savedDoc = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as! [String: Any]
        let savedMessages = try XCTUnwrap(savedDoc["messages"] as? [[String: Any]])
        let savedRuns = try XCTUnwrap(savedDoc["sharedRuns"] as? [[String: Any]])
        XCTAssertEqual(savedMessages.count, RemoteTaskStore.persistedHotTailLimit)
        XCTAssertEqual(savedDoc["olderMessagesBefore"] as? Int, 71)
        XCTAssertLessThanOrEqual(savedRuns.count, 30)
    }
    func testIdleStreamTimesOutAndCancelsTransport() async throws {
        let (wire, _, _, client) = try fixture()
        do {
            for try await _ in try client.conversationEvents(after: 0, idleTimeout: 0.02) {}
            XCTFail("Half-open stream must time out")
        } catch URLError.timedOut { }
        try await eventually { await wire.detached > 0 }
    }
    func testUnauthorizedSubscriptionStopsWithoutNetworkFallback() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.rejectSubscription(401)
        store.foreground(); defer { store.background() }
        try await eventually { store.connectionState == .authenticationRequired }
        let count = await wire.subscriptions.count
        try await Task.sleep(for: .milliseconds(300))
        let later = await wire.subscriptions.count
        XCTAssertEqual(count, later)
    }
    func testLongCanonicalReplyUsesTheSameLimitAsSnapshotInsteadOfSilentlyDroppingIt() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        let text = String(repeating: "long reply ", count: 55_000)
        await wire.appendMessage(text)
        try await eventually { store.messages.count == 1 }
        XCTAssertEqual(store.messages.first?.content, text)
    }
    func testFailedPersistenceCannotAdvanceAppliedCursor() async throws {
        let (wire, store, file, _) = try fixture()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        let cursor = store.eventCursor
        try FileManager.default.removeItem(at: file)
        try FileManager.default.createDirectory(at: file, withIntermediateDirectories: false)
        await wire.appendMessage("must replay after storage recovers")
        try await eventually { store.interactionFailure != nil }
        XCTAssertEqual(store.eventCursor, cursor)
        XCTAssertTrue(store.messages.isEmpty)
    }
    func testRetryAfterIsHonoredAndHeartbeatDoesNotAdvanceCursor() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.throttleOnce()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        try await eventually { store.connectionState == .retrying }
        await store.retryConnection(ifNeeded: true)
        await store.retryConnection()
        try await Task.sleep(for: .milliseconds(100))
        let early = await wire.subscriptions.count; XCTAssertEqual(early, 1)
        try await eventually { await wire.subscriptions.count == 2 }
        let cursor = store.eventCursor
        await wire.heartbeat()
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertEqual(store.eventCursor, cursor)
    }

    func testCrossDeviceRunEventsPopulateSharedRunRepliesUntilTerminal() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        let runID = "run-mac-peer"
        let root = await wire.root
        await wire.appendMessage("Run from Mac", role: "user", run: runID)
        await wire.pushRun(["run_id": runID, "session_id": root, "status": "running"])
        await wire.pushRunEvent(["event": "tool.started", "run_id": runID, "tool": "terminal", "title": "ls"])
        await wire.pushRunEvent(["event": "message.delta", "run_id": runID, "delta": "Hello from "])
        await wire.pushRunEvent(["event": "message.delta", "run_id": runID, "delta": "Mac"])
        try await eventually { store.sharedRunReplies[runID]?.partial == "Hello from Mac" }
        XCTAssertEqual(store.sharedRunReplies[runID]?.tools?.count, 1)

        await wire.appendMessage("Hello from Mac", role: "assistant", run: runID)
        await wire.pushRun(["run_id": runID, "session_id": root, "status": "completed"])
        try await eventually { store.sharedRunReplies[runID] == nil && store.messages.count == 2 }
    }

    func testInvalidResponseOnSubscriptionStreamRetriesInsteadOfPermanentUnavailable() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.sendBadSubscriptionContentTypeOnce()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        XCTAssertNotEqual(store.connectionState, .unavailable)
        try await eventually { await wire.subscriptions.count == 2 && store.connectionState == .ready }
        await wire.appendMessage("recovered after proxy html")
        try await eventually { store.messages.last?.content == "recovered after proxy html" }
    }

    func testStreamingDeltasCoalesceJournalWritesUntilStructuralEventOrBackground() async throws {
        let (wire, store, file, _) = try fixture()
        await wire.keepPostStreaming()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        store.setDraft("stream tokens")
        let taskID = try store.enqueue()
        await store.refresh(userInitiated: true)
        let runID = try XCTUnwrap(store.tasks.first(where: { $0.id == taskID })?.run?.runID)
        try await eventually { store.tasks.first(where: { $0.id == taskID })?.firstTextReceivedAt != nil }

        let diskAfterFirstToken = try Data(contentsOf: file)
        for index in 1...12 {
            await wire.pushRunEvent(["event": "message.delta", "run_id": runID, "delta": " tok\(index)"])
        }
        try await eventually { store.tasks.first(where: { $0.id == taskID })?.reply?.partial.hasSuffix("tok12") == true }
        let diskDuringBurst = try Data(contentsOf: file)
        XCTAssertEqual(diskAfterFirstToken, diskDuringBurst, "Subsequent streaming deltas should coalesce rather than rewrite journal per token")

        store.background()
        let diskAfterBackground = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as! [String: Any]
        let savedTasks = diskAfterBackground["tasks"] as! [[String: Any]]
        let savedReply = savedTasks.first?["reply"] as? [String: Any]
        XCTAssertEqual((savedReply?["partial"] as? String)?.hasSuffix("tok12"), true)
    }

    func testConfirmedAttachmentStripsRawDataFromJournalWhileKeepingPreviewAndMetadata() async throws {
        var clock = Date()
        let (wire, store, file, _) = try fixture(now: { clock })
        await wire.rejectPostOnce()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }

        let rawPayload = Data(repeating: 0xAB, count: 65_536)
        let preview = Data([0x89, 0x50, 0x4E, 0x47])
        let attachment = AgentAttachment(name: "photo.jpg", kind: .image, mediaType: "image/jpeg",
                                         byteCount: rawPayload.count, data: rawPayload, preview: preview)
        try store.addAttachments([attachment])
        store.setDraft("describe photo")
        let taskID = try store.enqueue()
        await store.refresh(userInitiated: true)

        XCTAssertNil(store.tasks.first(where: { $0.id == taskID })?.run)
        XCTAssertEqual(store.tasks.first(where: { $0.id == taskID })?.attachments?.first?.data?.count, 65_536,
                       "Unconfirmed submission must retain raw attachment data for retry")

        clock = try XCTUnwrap(store.nextConnectionAttempt).addingTimeInterval(1)
        await store.refresh()
        try await eventually { store.tasks.first(where: { $0.id == taskID })?.run?.status == "completed" }

        let stripped = try XCTUnwrap(store.tasks.first(where: { $0.id == taskID })?.attachments?.first)
        XCTAssertNil(stripped.data)
        XCTAssertEqual(stripped.preview, preview)
        XCTAssertEqual(stripped.byteCount, 65_536)
        XCTAssertEqual(stripped.name, "photo.jpg")
        let journalBytes = try Data(contentsOf: file).count
        XCTAssertLessThan(journalBytes, 16_384)
    }

    func testForegroundClearsStaleBackgroundRetryingAndAbsorbsSingleInitialSocketWarmupFailure() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground()
        try await eventually { await wire.subscriptions.count == 1 && store.connectionState == .ready }
        await wire.appendMessage("initial message")
        try await eventually { store.messages.count == 1 }

        // Simulate iOS dropping the SSE socket right as the app transitions to background.
        store.recordConnectionFailure(URLError(.networkConnectionLost))
        XCTAssertEqual(store.connectionState, .retrying)
        XCTAssertNotNil(store.nextConnectionAttempt)
        store.background()

        // Reopen with one transient SOCKS5/DERP warmup socket error (-1000 badURL) on the first stream attempt.
        await wire.failSocketOnceOnSubscribe(.badURL)
        store.foreground()
        XCTAssertEqual(store.connectionState, .ready, "Stale background retrying state must not flash on first-screen reopen")
        XCTAssertNil(store.nextConnectionAttempt)
        try await eventually { await wire.subscriptions.count == 3 && store.connectionState == .ready }
        await wire.appendMessage("after smooth foreground reopen")
        try await eventually { store.messages.count == 2 }
        XCTAssertEqual(store.connectionState, .ready)
        store.background()

        // If the peer genuinely remains unreachable across consecutive attempts, recovery UI must surface.
        await wire.setLinkDown(true)
        store.foreground(); defer { store.background() }
        try await eventually { store.connectionState == .retrying }
    }

    func testProviderNoticeArrivesOverLiveStreamAndHonorsDismissal() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.subscriptions.count == 1 }
        XCTAssertNil(store.activeProviderNotice)

        let noticeID = "pnotice-" + UUID().uuidString.lowercased()
        await wire.pushProviderNotice([
            "id": noticeID,
            "kind": "quota",
            "provider": "openai-codex",
            "provider_label": "Codex",
            "title": "Codex 当前额度已用完",
            "message": "可在设置中切换到其他模型服务继续使用。",
            "short_error": "Codex 当前额度已用完。",
            "created_at": 1762070400.0,
        ])
        try await eventually { store.activeProviderNotice?.id == noticeID }
        XCTAssertEqual(store.activeProviderNotice?.title, "Codex 当前额度已用完")

        store.dismissProviderNotice(noticeID)
        XCTAssertNil(store.activeProviderNotice)
        XCTAssertEqual(store.providerNotice?.id, noticeID)

        // Same notice ID pushed again on retry does not re-pop the alert.
        await wire.pushProviderNotice([
            "id": noticeID,
            "kind": "quota",
            "provider": "openai-codex",
            "provider_label": "Codex",
            "title": "Codex 当前额度已用完",
            "message": "可在设置中切换到其他模型服务继续使用。",
            "created_at": 1762070400.0,
            "updated_at": 1762070405.0,
        ])
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertNil(store.activeProviderNotice)

        // Server clearing notice clears providerNotice completely.
        await wire.pushProviderNotice(nil)
        try await eventually { store.providerNotice == nil }
    }

    func testSideFailureDuringLiveStreamClearsRetryingViaSnapshotWithoutWaitingForHeartbeat() async throws {
        var clock = Date(timeIntervalSince1970: 1_762_070_400)
        let (wire, store, _, _) = try fixture(now: { clock })
        store.foreground(); defer { store.background() }
        try await eventually { await wire.streams.count == 1 && store.connectionState == .ready }
        await wire.appendMessage("initial live message")
        try await eventually { store.messages.count == 1 }

        // Simulate an external/side probe (e.g. cold-launch capability check) recording a transient timeout
        // while the SSE stream remains open between 15s heartbeats.
        store.recordConnectionFailure(URLError(.timedOut))
        XCTAssertEqual(store.connectionState, .retrying)
        let snapshotsBefore = await wire.snapshots

        clock = (store.nextConnectionAttempt ?? clock).addingTimeInterval(0.05)
        await store.refresh()
        XCTAssertEqual(store.connectionState, .ready)
        let snapshotsAfter = await wire.snapshots
        XCTAssertEqual(snapshotsAfter, snapshotsBefore + 1)
    }

    func testRefreshWakesBackingOffSubscriptionImmediatelyOnceRetryWindowOpens() async throws {
        var clock = Date(timeIntervalSince1970: 1_762_070_400)
        let (wire, store, _, _) = try fixture(now: { clock })
        await wire.throttleOnce(retryAfter: "20")
        store.foreground(); defer { store.background() }
        try await eventually { store.connectionState == .retrying }
        let initialSubs = await wire.subscriptions.count
        XCTAssertEqual(initialSubs, 1)

        // Advance past the store's retry window and verify refresh() wakes the 20s sleeping subscription immediately.
        clock = clock.addingTimeInterval(21)
        await store.refresh()
        try await eventually { store.connectionState == .ready }
        let recoveredSubs = await wire.subscriptions.count
        XCTAssertGreaterThanOrEqual(recoveredSubs, 2)
    }

    func testSubmitMessageSetsIdempotencyKeyAndScalesTimeoutForAttachments() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.streams.count == 1 && store.connectionState == .ready }

        store.setDraft("hello plain text")
        _ = try store.enqueue()
        await store.refresh(userInitiated: true)
        try await eventually {
            await wire.requests.contains { $0.url?.path == "/momo/v1/conversation/messages" && $0.httpMethod == "POST" }
        }
        let plainReq = await wire.requests.last { $0.url?.path == "/momo/v1/conversation/messages" && $0.httpMethod == "POST" }
        let plainPost = try XCTUnwrap(plainReq)
        let plainTaskID = try XCTUnwrap(store.tasks.last?.id)
        XCTAssertEqual(plainPost.value(forHTTPHeaderField: "Idempotency-Key"), plainTaskID.uuidString.lowercased())
        XCTAssertEqual(plainPost.timeoutInterval, 30)

        let attachment = AgentAttachment(
            name: "photo.jpg",
            kind: .image,
            mediaType: "image/jpeg",
            byteCount: 120 * 1024,
            data: Data(repeating: 0xAB, count: 120 * 1024)
        )
        try store.addAttachments([attachment])
        store.setDraft("see attached")
        _ = try store.enqueue()
        await store.refresh(userInitiated: true)
        try await eventually {
            await wire.requests.filter { $0.url?.path == "/momo/v1/conversation/messages" && $0.httpMethod == "POST" }.count == 2
        }
        let photoReq = await wire.requests.last { $0.url?.path == "/momo/v1/conversation/messages" && $0.httpMethod == "POST" }
        let photoPost = try XCTUnwrap(photoReq)
        let photoTaskID = try XCTUnwrap(store.tasks.last?.id)
        XCTAssertEqual(photoPost.value(forHTTPHeaderField: "Idempotency-Key"), photoTaskID.uuidString.lowercased())
        XCTAssertGreaterThanOrEqual(photoPost.timeoutInterval, 60)
        XCTAssertLessThanOrEqual(photoPost.timeoutInterval, 90)
    }

    func testSinglePostTimeoutDuringHealthyLiveStreamDoesNotFlipConnectionToRetryingAndAvoidsLargeDoublePost() async throws {
        let (wire, store, _, _) = try fixture()
        store.foreground(); defer { store.background() }
        try await eventually { await wire.streams.count == 1 && store.connectionState == .ready }

        // Fail the large attachment POST with .timedOut while SSE stream stays live.
        await wire.failPostOnce(.timedOut)
        let attachment = AgentAttachment(
            name: "photo.jpg",
            kind: .image,
            mediaType: "image/jpeg",
            byteCount: 120 * 1024,
            data: Data(repeating: 0xCD, count: 120 * 1024)
        )
        try store.addAttachments([attachment])
        store.setDraft("large photo")
        _ = try store.enqueue()
        await store.refresh(userInitiated: true)

        try await eventually {
            store.tasks.last?.retryableDeliveryError == true
        }
        // Global connection state must stay .ready because the live SSE stream is healthy.
        XCTAssertEqual(store.connectionState, .ready)
        // Must NOT immediately fire a second parallel 120 KB upload on .timedOut.
        let postCount = await wire.requests.filter { $0.url?.path == "/momo/v1/conversation/messages" && $0.httpMethod == "POST" }.count
        XCTAssertEqual(postCount, 1)
    }

    func testRebindConnectionCancelsHungAttachmentUploadAndRecoversOutboxImmediately() async throws {
        let (wire1, store, _, _) = try fixture()
        await wire1.enableBinaryAttachmentUpload()
        await wire1.setHoldAttachmentUploads(true)
        try await store.refreshInboxInBackground()

        let img1 = AgentAttachment(name: "p1.png", kind: .image, mediaType: "image/png", byteCount: 64, data: Data(repeating: 0x11, count: 64))
        let img2 = AgentAttachment(name: "p2.png", kind: .image, mediaType: "image/png", byteCount: 64, data: Data(repeating: 0x22, count: 64))
        try store.addAttachments([img1, img2])
        store.setDraft("两张图")
        let taskID = try store.enqueue()

        let stuckRefresh = Task { await store.refresh(userInitiated: true) }
        try await eventually { await wire1.attachmentUploadAttempts == 1 }

        // Fail over to a new route/client for the same paired Mac while attachment #1 is wedged on wire1.
        let connection2 = AgentConnection(
            workspaceID: store.connection.workspaceID,
            assistantID: store.connection.assistantID,
            instanceID: store.connection.instanceID,
            baseURL: URL(string: "https://relay-rebound.invalid")!,
            network: "relay",
            relayCode: "ABCDEFGH"
        )
        let wire2 = LiveWire(connection2)
        await wire2.enableBinaryAttachmentUpload()
        let client2 = try AgentClient(baseURL: connection2.baseURL, credential: "paired", assistantID: connection2.assistantID, transport: wire2)
        try store.rebindConnection(connection2, client: client2)

        // The hung upload on wire1 MUST be cancelled promptly so serialSubmissionInFlight is released.
        try await eventually { await wire1.cancelledAttachmentUploads == 1 }
        if await wire1.cancelledAttachmentUploads == 1 {
            await stuckRefresh.value
        } else {
            await wire1.setHoldAttachmentUploads(false)
            stuckRefresh.cancel()
        }

        await store.refresh()
        XCTAssertNotNil(store.tasks.first(where: { $0.id == taskID })?.admittedAt,
                        "Rebinding must release serialSubmissionInFlight so outbox uploads immediately on the new route")
        let wire2Uploads = await wire2.attachmentUploadAttempts
        XCTAssertEqual(wire2Uploads, 2)
    }

    func testBackgroundAndNoteTransportRecoveryCancelHungAttachmentUpload() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.enableBinaryAttachmentUpload()
        await wire.setHoldAttachmentUploads(true)
        try await store.refreshInboxInBackground()

        let img = AgentAttachment(name: "stuck.png", kind: .image, mediaType: "image/png", byteCount: 64, data: Data(repeating: 0x33, count: 64))
        try store.addAttachments([img])
        store.setDraft("发张图")
        let taskID = try store.enqueue()

        // 1) background() must cancel a wedged attachment upload instead of stranding serialSubmissionInFlight.
        let firstAttempt = Task { await store.refresh(userInitiated: true) }
        try await eventually { await wire.attachmentUploadAttempts == 1 }
        store.background()
        try await eventually { await wire.cancelledAttachmentUploads == 1 }
        if await wire.cancelledAttachmentUploads == 1 {
            await firstAttempt.value
        } else {
            await wire.setHoldAttachmentUploads(false)
            firstAttempt.cancel()
            return
        }

        // 2) noteTransportRecovery() must also cancel a pre-recovery wedged attachment upload so reconnect retries cleanly.
        let secondAttempt = Task { await store.refresh(userInitiated: true) }
        try await eventually { await wire.attachmentUploadAttempts == 2 }
        store.noteTransportRecovery()
        try await eventually { await wire.cancelledAttachmentUploads == 2 }
        if await wire.cancelledAttachmentUploads == 2 {
            await secondAttempt.value
        } else {
            await wire.setHoldAttachmentUploads(false)
            secondAttempt.cancel()
            return
        }

        // Release hold and verify immediate clean delivery.
        await wire.setHoldAttachmentUploads(false)
        await store.refresh()
        XCTAssertNotNil(store.tasks.first(where: { $0.id == taskID })?.admittedAt)
    }

    func testIsolatedAttachment408WhileLiveSSEHealthyKeepsConnectionReadyAndRetriesOnce() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.enableBinaryAttachmentUpload()
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.streams.count == 1 && store.connectionState == .ready }

        // First attachment succeeds; second hits HTTP 408 once (server receive-body reset) then succeeds on immediate retry.
        await wire.enqueueAttachmentStatuses([200, 408, 200])
        let img1 = AgentAttachment(name: "a.png", kind: .image, mediaType: "image/png", byteCount: 64, data: Data(repeating: 0x41, count: 64))
        let img2 = AgentAttachment(name: "b.png", kind: .image, mediaType: "image/png", byteCount: 64, data: Data(repeating: 0x42, count: 64))
        try store.addAttachments([img1, img2])
        store.setDraft("2张图测试408")
        let taskID = try store.enqueue()
        await store.refresh(userInitiated: true)

        XCTAssertEqual(store.connectionState, .ready, "Isolated attachment 408 while live SSE is healthy must not flip global connection to .retrying")
        XCTAssertNil(store.nextConnectionAttempt, "Isolated attachment 408 while live SSE is healthy must not install global backoff")
        XCTAssertNotNil(store.tasks.first(where: { $0.id == taskID })?.admittedAt,
                        "Idempotent attachment upload should retry once immediately after 408 and admit the message")
        let uploads = await wire.attachmentUploadAttempts
        XCTAssertEqual(uploads, 3)
    }

    func testInvalidResponseOnAttachmentDoesNotPermanentlyStrandTask() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.enableBinaryAttachmentUpload()
        try await store.refreshInboxInBackground()

        // Fail attachment upload with AgentClientError.invalidResponse (truncated HTTP response during disconnect).
        await wire.enqueueAttachmentErrors([AgentClientError.invalidResponse])
        let img = AgentAttachment(name: "truncated.png", kind: .image, mediaType: "image/png", byteCount: 64, data: Data(repeating: 0x55, count: 64))
        try store.addAttachments([img])
        store.setDraft("断联响应截断")
        let taskID = try store.enqueue()
        await store.refresh(userInitiated: true)

        let afterFailure = try XCTUnwrap(store.tasks.first(where: { $0.id == taskID }))
        XCTAssertFalse(afterFailure.deliveryFailed, "Transient invalidResponse on disconnect must not permanently mark deliveryFailed")
        XCTAssertEqual(afterFailure.retryableDeliveryError, true)
        XCTAssertTrue(store.hasPendingOutboxDelivery)

        // Once network recovers, normal deliverPending sweep must automatically send it without manual retry.
        await store.retryConnection()
        XCTAssertNotNil(store.tasks.first(where: { $0.id == taskID })?.admittedAt)
        let uploadsAfterRecovery = await wire.attachmentUploadAttempts
        XCTAssertEqual(uploadsAfterRecovery, 2)
    }

    func testBackgroundOutboxDeliveryDrainsRetryingMessageAndReportsPrivacySafeDiagnostics() async throws {
        var clock = Date(timeIntervalSince1970: 1_700_000_000)
        let (wire, store, _, _) = try fixture(now: { clock })
        await wire.enableBinaryAttachmentUpload()
        try await store.refreshInboxInBackground()

        // First attachment uploads; second fails twice with 408 so the task sits pending with retryableDeliveryError == true.
        await wire.enqueueAttachmentStatuses([200, 408, 408])
        let img1 = AgentAttachment(name: "secret-photo-1.png", kind: .image, mediaType: "image/png", byteCount: 64, data: Data(repeating: 0x61, count: 64))
        let img2 = AgentAttachment(name: "secret-photo-2.png", kind: .image, mediaType: "image/png", byteCount: 64, data: Data(repeating: 0x62, count: 64))
        try store.addAttachments([img1, img2])
        store.setDraft("私密内容不应该出现在诊断日志里")
        let taskID = try store.enqueue()
        await store.refresh(userInitiated: true)

        XCTAssertTrue(store.hasPendingOutboxDelivery, "A retrying outbox task must remain eligible for background delivery and PhoneReplyContinuation")
        XCTAssertEqual(store.tasks.first(where: { $0.id == taskID })?.retryableDeliveryError, true)

        // Diagnostics summary reports exact aggregate counts and age with ZERO user text or attachment filenames.
        clock = clock.addingTimeInterval(120)
        let diag = store.outboxDiagnosticsSummary()
        XCTAssertEqual(diag["outbox_pending_count"], "1")
        XCTAssertEqual(diag["outbox_retrying_count"], "1")
        XCTAssertEqual(diag["outbox_failed_count"], "0")
        XCTAssertEqual(diag["outbox_pending_attachments"], "1/2")
        XCTAssertEqual(diag["outbox_oldest_pending_age_s"], "120")
        let diagJoined = diag.map { "\($0.key)=\($0.value)" }.joined(separator: "\n")
        XCTAssertFalse(diagJoined.contains("私密内容"))
        XCTAssertFalse(diagJoined.contains("secret-photo"))

        // Background delivery fails transiently -> throws so BGTask reschedules, while keeping foreground connectionState clean.
        await wire.enqueueAttachmentStatuses([408, 408])
        do {
            _ = try await store.deliverPendingInBackground()
            XCTFail("Expected background delivery to signal transient failure for OS rescheduling")
        } catch {
            XCTAssertEqual((error as? URLError)?.code, .networkConnectionLost)
        }
        XCTAssertTrue(store.hasPendingOutboxDelivery)

        // Next background wake succeeds -> uploads only the remaining attachment #2 and admits the message.
        let delivered = try await store.deliverPendingInBackground()
        XCTAssertTrue(delivered)
        XCTAssertFalse(store.hasPendingOutboxDelivery)
        let admittedTask = try XCTUnwrap(store.tasks.first(where: { $0.id == taskID }))
        XCTAssertNotNil(admittedTask.admittedAt)
        XCTAssertNil(admittedTask.lastError)
        // Upload attempts: #1 ok (1), #2 408+408 (3), bg wake #2 408+408 (5), final bg wake #2 ok (6).
        let totalUploads = await wire.attachmentUploadAttempts
        XCTAssertEqual(totalUploads, 6)
    }

    func testNineAttachmentsUploadAndAdmitEndToEnd() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.enableBinaryAttachmentUpload()
        try await store.refreshInboxInBackground()

        XCTAssertEqual(AgentAttachment.maxAttachmentCount, 9)
        let attachments = (1...9).map { idx in
            AgentAttachment(
                name: "grid-\(idx).png",
                kind: .image,
                mediaType: "image/png",
                byteCount: 32,
                data: Data(repeating: UInt8(idx), count: 32)
            )
        }
        try store.addAttachments(attachments)
        store.setDraft("九宫格发图")
        let taskID = try store.enqueue()
        await store.refresh(userInitiated: true)

        XCTAssertNotNil(store.tasks.first(where: { $0.id == taskID })?.admittedAt)
        let totalUploads = await wire.attachmentUploadAttempts
        XCTAssertEqual(totalUploads, 9)
    }

    func testDeliverPendingInBackgroundSkipsCleanlyWhenObservingOrMultiItemSerialUploadInFlight() async throws {
        let (wire, store, _, _) = try fixture()
        await wire.enableBinaryAttachmentUpload()
        await wire.setHoldAttachmentUploads(true)
        store.foreground()
        defer { store.background() }
        try await eventually { await wire.streams.count == 1 && store.connectionState == .ready }

        // Enqueue 2 attachment tasks: M1 starts uploading serially while M2 waits queued behind it.
        let img1 = AgentAttachment(name: "m1.png", kind: .image, mediaType: "image/png", byteCount: 32, data: Data(repeating: 0x11, count: 32))
        let img2 = AgentAttachment(name: "m2.png", kind: .image, mediaType: "image/png", byteCount: 32, data: Data(repeating: 0x22, count: 32))
        try store.addAttachments([img1])
        store.setDraft("第一条图")
        _ = try store.enqueue()
        let firstUpload = Task { await store.refresh(userInitiated: true) }
        try await eventually { await wire.attachmentUploadAttempts == 1 }

        try store.addAttachments([img2])
        store.setDraft("第二条图")
        _ = try store.enqueue()

        // While foreground observation + M1 upload are active, deliverPendingInBackground() must
        // return false cleanly instead of throwing networkConnectionLost and aborting PhoneContextDelivery.
        let bgDeliveredWhileObserving = try await store.deliverPendingInBackground()
        XCTAssertFalse(bgDeliveredWhileObserving)
        XCTAssertEqual(store.connectionState, .ready)

        await wire.setHoldAttachmentUploads(false)
        await firstUpload.value
    }
}

private actor LiveWire: AgentTransport {
    nonisolated let requiresExclusiveRouting = true
    let connection: AgentConnection
    var root: String { "momo-main-" + connection.assistantID.uuidString.lowercased() }
    var conversationID: String { "conversation-" + connection.assistantID.uuidString.lowercased() }
    var requests: [URLRequest] = [], subscriptions: [Int] = []
    var messages: [[String: Any]] = [], events: [[String: Any]] = []
    var runs: [[String: Any]] = []
    var streams: [UUID: AsyncThrowingStream<Data, Error>.Continuation] = [:]
    var snapshots = 0, detached = 0
    private var heldSnapshots: Set<Int> = []
    private var pagedSnapshot = false, repeatedRunCursor = false
    func paginateSnapshot(repeatCursor: Bool = false) { pagedSnapshot = true; repeatedRunCursor = repeatCursor }
    func holdSnapshots(_ numbers: Set<Int>) { heldSnapshots = numbers }
    var betweenSnapshot = false, rejection: Int?, throttle: String?
    var lostReceipt = false, postError: URLError.Code?
    var postRejection: Int?
    var delayedHandshake = false
    func delaySubscriptionHandshake() { delayedHandshake = true }
    private var holdSubscriptionHandshake = false
    private var replayThrough: Int?
    func pauseReplayHere() { replayThrough = events.count }
    func setHoldSubscriptionHandshake(_ hold: Bool) { holdSubscriptionHandshake = hold }
    var failedSubscription = false
    var socketSubscribeFailure: URLError.Code?
    private var holdInboxPage = false
    private(set) var inboxPageIsHeld = false
    func setHoldInboxPage(_ hold: Bool) { holdInboxPage = hold }
    private var holdBeforePage = false
    private(set) var beforePageIsHeld = false
    func setHoldBeforePage(_ hold: Bool) { holdBeforePage = hold }
    func lastMessageID() -> String? { messages.last?["id"] as? String }
    private var inboxReadFailure: URLError.Code?
    func failNextInboxRead(with code: URLError.Code) { inboxReadFailure = code }
    private var snapshotFailure: URLError.Code?
    func failNextSnapshot(with code: URLError.Code) { snapshotFailure = code }
    private var snapshotStatusFailure: Int?
    func rejectNextSnapshot(status: Int) { snapshotStatusFailure = status }
    var linkDown = false
    var badSubscriptionContentType = false
    private var delayResponses = false
    func delayPostResponses() { delayResponses = true }
    var holdCompletion = false
    var binaryAttachmentUploadEnabled = false
    var holdAttachmentUploads = false
    var attachmentUploadAttempts = 0
    var cancelledAttachmentUploads = 0
    var attachmentStatuses: [Int] = []
    var attachmentErrors: [Error] = []
    func enableBinaryAttachmentUpload() { binaryAttachmentUploadEnabled = true }
    func setHoldAttachmentUploads(_ hold: Bool) { holdAttachmentUploads = hold }
    func enqueueAttachmentStatuses(_ statuses: [Int]) { attachmentStatuses.append(contentsOf: statuses) }
    func enqueueAttachmentErrors(_ errors: [Error]) { attachmentErrors.append(contentsOf: errors) }
    enum InterruptedTransport: Error { case closed }
    func failSubscriptionOnce() { failedSubscription = true }
    func failSocketOnceOnSubscribe(_ code: URLError.Code) { socketSubscribeFailure = code }
    func setLinkDown(_ value: Bool) { linkDown = value }
    func sendBadSubscriptionContentTypeOnce() { badSubscriptionContentType = true }
    func keepPostStreaming() { holdCompletion = true }
    func pushRun(_ run: [String: Any]) {
        if let id = run["run_id"] as? String, let index = runs.firstIndex(where: { ($0["run_id"] as? String) == id }) {
            runs[index] = run
        } else {
            runs.append(run)
        }
        emit("run.updated", ["run": run])
    }
    func pushRunEvent(_ event: [String: Any]) { emit("run.event", ["run_event": event]) }
    func pushProviderNotice(_ notice: [String: Any]?) {
        var payload: [String: Any] = ["background_work": [], "message_states": [:]]
        payload["provider_notice"] = notice ?? NSNull()
        emit("work.updated", payload)
    }
    init(_ connection: AgentConnection) { self.connection = connection }
    func commitDuringSnapshot() { betweenSnapshot = true }
    func rejectSubscription(_ code: Int?) { rejection = code }
    func throttleOnce(retryAfter: String = "0.3") { throttle = retryAfter }
    func losePostReceipt() { lostReceipt = true }
    func failPostOnce(_ code: URLError.Code = .networkConnectionLost) { postError = code }
    func rejectPostOnce() { postRejection = 503 }
    func heartbeat() { for stream in streams.values { stream.yield(frame(["conversation_id":conversationID,"kind":"heartbeat"])) } }
    func seed(_ count: Int) async { for n in 0..<count { appendMessage("history \(n)") } }
    func appendMessage(_ content: String, role: String = "assistant", run: String? = nil, operation: String? = nil, sourceKey: String? = nil, broadcast: Bool = true) {
        var message: [String: Any] = ["id":UUID().uuidString, "seq":messages.count+1, "role":role, "content":content, "created_at":1]
        message["source_key"] = sourceKey
        message["run_id"] = run; message["operation_id"] = operation
        messages.append(message); emit("message.created", ["message":message], broadcast: broadcast)
    }
    func appendMessageWithoutCursorAdvance(_ content: String) -> String {
        let id = UUID().uuidString
        let message: [String: Any] = ["id": id, "seq": messages.count + 1, "role": "assistant", "content": content, "created_at": 1]
        messages.append(message)
        return id
    }
    func emit(_ kind: String, _ payload: [String: Any], broadcast: Bool = true) {
        var value = payload; value["kind"] = kind; value["conversation_id"] = conversationID; value["cursor"] = events.count + 1
        if var event = value["run_event"] as? [String: Any] { event["seq"] = events.count + 1; value["run_event"] = event }
        events.append(value)
        if broadcast {
            for stream in streams.values { stream.yield(frame(value)) }
        }
    }
    func repeatLast() { if let last = events.last { for stream in streams.values { stream.yield(frame(last)) } } }
    func foreignEvent() {
        let bad: [String: Any] = ["conversation_id":"other", "kind":"message.created", "cursor":events.count+1]
        for stream in streams.values { stream.yield(frame(bad)) }
    }
    func disconnect() { for stream in streams.values { stream.finish(throwing: URLError(.networkConnectionLost)) }; streams.removeAll() }
    func remove(_ id: UUID) { streams.removeValue(forKey: id); detached += 1 }
    func frame(_ value: [String: Any]) -> Data { Data("data: ".utf8) + (try! JSONSerialization.data(withJSONObject: value)) + Data("\n\n".utf8) }
    func json(_ value: [String: Any], status: Int = 200) throws -> AgentByteStream {
        let data = try JSONSerialization.data(withJSONObject: value)
        return AgentByteStream(status: status, contentType: "application/json", chunks: AsyncThrowingStream { $0.yield(data); $0.finish() })
    }
    func open(_ request: URLRequest) async throws -> AgentByteStream? {
        requests.append(request)
        if linkDown { throw URLError(.badURL) }
        let path = request.url!.path
        if path == "/momo/v1/conversation" {
            var caps: [String: Any] = [
                "shared_conversation": true, "server_owned_completion": true, "durable_steering": true,
                "independent_chat_while_waiting": true, "system_push": false, "conversation_events": true,
                "message_idempotency": ["supported": true, "durable": true, "retention_seconds": 86400]
            ]
            if binaryAttachmentUploadEnabled { caps["binary_attachment_upload"] = true }
            return try json(["conversation_id": conversationID, "session_id": root,
                             "assistant_id": connection.assistantID.uuidString,
                             "instance_id": connection.instanceID.uuidString,
                             "capabilities": caps])
        }
        if path == "/momo/v1/conversation/attachments", request.httpMethod == "POST" {
            attachmentUploadAttempts += 1
            if holdAttachmentUploads {
                while holdAttachmentUploads {
                    do { try await Task.sleep(for: .milliseconds(5)) }
                    catch {
                        cancelledAttachmentUploads += 1
                        throw error
                    }
                }
            }
            if !attachmentErrors.isEmpty {
                let err = attachmentErrors.removeFirst()
                throw err
            }
            if !attachmentStatuses.isEmpty {
                let status = attachmentStatuses.removeFirst()
                if status != 200 {
                    return try json(["error": "request_timeout"], status: status)
                }
            }
            let body = request.httpBody ?? Data()
            let digest = SHA256.hash(data: body).map { String(format: "%02x", $0) }.joined()
            return try json(["asset_sha256": digest, "byte_count": body.count, "media_type": request.value(forHTTPHeaderField: "Content-Type") ?? "application/octet-stream"])
        }
        if path == "/momo/v1/conversation/snapshot" {
            snapshots += 1
            if let code = snapshotFailure { snapshotFailure = nil; throw URLError(code) }
            if let status = snapshotStatusFailure { snapshotStatusFailure = nil; return try json(["error": "temporary"], status: status) }
            let number = snapshots
            let continuation = request.url?.query == "runs_before=2"
            let tail = continuation ? [] : Array(messages.suffix(50))
            let pageRuns = !pagedSnapshot ? runs : continuation ? Array(runs.prefix(2)) : runs.filter { ($0["run_id"] as? String) != "older" }
            var page: [String: Any] = ["conversation_id":conversationID,"cursor":events.count,
                "messages":["data":tail,"next_cursor":tail.first?["seq"] ?? 0,"has_more":!continuation && messages.count>50],
                "runs":pageRuns,"background_work":[],"message_states":[:]]
            if pagedSnapshot && (!continuation || repeatedRunCursor) { page["runs_before"] = 2 }
            let result = try json(page)
            if betweenSnapshot { betweenSnapshot = false; appendMessage("between snapshot and subscribe") }
            while heldSnapshots.contains(number) { try await Task.sleep(for: .milliseconds(5)) }
            return result
        }
        if path == "/momo/v1/conversation/subscribe" {
            let after = Int(URLComponents(url: request.url!, resolvingAgainstBaseURL: false)!.queryItems!.first!.value!)!
            subscriptions.append(after)
            while holdSubscriptionHandshake { try await Task.sleep(for: .milliseconds(5)) }
            if delayedHandshake { try await Task.sleep(for: .milliseconds(100)) }
            if let code = socketSubscribeFailure { socketSubscribeFailure = nil; throw URLError(code) }
            if failedSubscription { failedSubscription = false; throw InterruptedTransport.closed }
            if badSubscriptionContentType {
                badSubscriptionContentType = false
                let html = Data("<html>splash</html>".utf8)
                return AgentByteStream(status: 200, contentType: "text/html", chunks: AsyncThrowingStream { $0.yield(html); $0.finish() })
            }
            if let retryAfter = throttle {
                throttle = nil
                return AgentByteStream(status:429,contentType:"application/json",retryAfter:retryAfter,chunks:AsyncThrowingStream { $0.finish() })
            }
            if let rejection { return try json([:], status: rejection) }
            let id = UUID(), (stream, c) = AsyncThrowingStream<Data, Error>.makeStream()
            streams[id] = c; c.onTermination = { _ in Task { await self.remove(id) } }
            c.yield(frame(["conversation_id":conversationID,"kind":"ready"]))
            for event in events.prefix(replayThrough ?? events.count) where (event["cursor"] as! Int) > after { c.yield(frame(event)) }
            return AgentByteStream(status:200,contentType:"text/event-stream",chunks:stream)
        }
        if path == "/momo/v1/conversation/messages", request.httpMethod == "POST" {
            if let status = postRejection { postRejection = nil; return try json([:], status: status) }
            if let code = postError { postError = nil; throw URLError(code) }
            let body = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
            let operation = body["operation_id"] as! String, run = "run_" + operation
            let receipt: [String: Any] = ["run_id":run,"session_id":root,"status":"queued"]
            appendMessage(body["content"] as! String, role:"user",run:run,operation:operation)
            emit("run.updated",["run":receipt])
            emit("run.event",["run_event":["event":"message.delta","run_id":run,"delta":"first token"]])
            if !holdCompletion {
                appendMessage("finished",run:run)
                var terminal = receipt; terminal["status"] = "completed"; runs.append(terminal)
                emit("run.updated",["run":terminal])
            } else {
                runs.append(receipt)
            }
            try await Task.sleep(for:.milliseconds(30))
            if lostReceipt { throw URLError(.networkConnectionLost) }
            if delayResponses { try await Task.sleep(for: .seconds(30)) }
            return try json(receipt)
        }
        if path == "/momo/v1/conversation/messages", request.httpMethod == "GET" {
            if let code = inboxReadFailure { inboxReadFailure = nil; throw URLError(code) }
            let query = URLComponents(url: request.url!, resolvingAgainstBaseURL:false)!.queryItems!
            let limit = max(1, min(100, query.first(where: { $0.name == "limit" })?.value.flatMap(Int.init) ?? 100))
            if let after = query.first(where: { $0.name == "after" })?.value.flatMap(Int.init) {
                let all = messages.filter { ($0["seq"] as! Int) > after }, page = Array(all.prefix(limit))
                let response = try json(["data":page,"next_cursor":page.last?["seq"] ?? after,"has_more":all.count>limit])
                if holdInboxPage {
                    inboxPageIsHeld = true
                    defer { inboxPageIsHeld = false }
                    while holdInboxPage { try await Task.sleep(for: .milliseconds(5)) }
                }
                return response
            }
            let before = Int(query.first(where: { $0.name == "before" })!.value!)!
            let all = messages.filter { ($0["seq"] as! Int) < before }, page = Array(all.suffix(limit))
            let response = try json(["data":page,"next_cursor":page.first?["seq"] ?? before,"has_more":all.count>limit])
            if holdBeforePage {
                beforePageIsHeld = true
                defer { beforePageIsHeld = false }
                while holdBeforePage { try await Task.sleep(for: .milliseconds(5)) }
            }
            return response
        }
        if path == "/momo/v1/conversation/runs" { return try json(["data":runs, "background_work":[], "message_states":[:]]) }
        if path == "/v1/capabilities" { return try json(["features":["run_submission":true]]) }
        throw AgentClientError.http(status: 404, code: nil, message: path, retryAfter: nil)
    }
}
