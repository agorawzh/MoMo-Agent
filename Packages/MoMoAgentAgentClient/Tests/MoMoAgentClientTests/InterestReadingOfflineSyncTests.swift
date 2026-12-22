import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers
import XCTest
@testable import MoMoAgentClient

final class InterestReadingOfflineSyncTests: XCTestCase, @unchecked Sendable {
    @MainActor
    func testOfflineTodoToggleConfirmDismissPersistAcrossRelaunchAndFlushOnReconnect() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let transport = TodaySyncMockTransport(initialTodos: [
            TodayTodoItem(id: "t1", day: "2026-12-03", category: .work, title: "确认发布节奏", status: .suggested, completed: false),
            TodayTodoItem(id: "t2", day: "2026-12-03", category: .work, title: "复盘测试报告", status: .confirmed, completed: false),
            TodayTodoItem(id: "t3", day: "2026-12-03", category: .life, title: "买咖啡豆", status: .suggested, completed: false),
        ])
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-offline-test")
        await store.refresh(minimumInterval: 0)
        XCTAssertEqual(store.todos.count, 3)

        // Go completely offline (like subway / airplane mode / Mac sleeping).
        await transport.setOffline(true)

        let t1 = try XCTUnwrap(store.todos.first { $0.id == "t1" })
        let t2 = try XCTUnwrap(store.todos.first { $0.id == "t2" })
        let t3 = try XCTUnwrap(store.todos.first { $0.id == "t3" })

        store.confirmTodo(t1)
        store.toggleTodo(t2)
        store.dismissTodo(t3)

        // Optimistic updates apply synchronously with zero error banner.
        XCTAssertEqual(store.todos.first { $0.id == "t1" }?.status, .confirmed)
        XCTAssertEqual(store.todos.first { $0.id == "t2" }?.completed, true)
        XCTAssertNil(store.todos.first { $0.id == "t3" })
        XCTAssertTrue(store.hasPendingMutations)
        XCTAssertEqual(store.pendingMutationCount, 3)

        let flushedOffline = await store.flushPendingMutations()
        XCTAssertFalse(flushedOffline)
        XCTAssertNil(store.error, "Offline todo mutations must not surface an error banner")
        XCTAssertTrue(store.hasDeferredTodoSync)
        await store.waitForPendingDiskWrites()

        // Simulate app termination and cold relaunch while STILL offline.
        let relaunched = InterestReadingStore(directory: dir)
        relaunched.configure(client: client, scope: "workspace-offline-test")
        XCTAssertEqual(relaunched.todos.first { $0.id == "t1" }?.status, .confirmed)
        XCTAssertEqual(relaunched.todos.first { $0.id == "t2" }?.completed, true)
        XCTAssertNil(relaunched.todos.first { $0.id == "t3" })
        XCTAssertTrue(relaunched.hasPendingMutations)
        XCTAssertTrue(relaunched.hasDeferredTodoSync)

        // Mac reconnects: flush pushes queued mutations before refreshing.
        await transport.setOffline(false)
        let flushedOnline = await relaunched.flushPendingMutations()
        XCTAssertTrue(flushedOnline)
        XCTAssertFalse(relaunched.hasPendingMutations)
        XCTAssertFalse(relaunched.hasDeferredTodoSync)

        let serverTodos = await transport.currentTodos()
        XCTAssertEqual(serverTodos.first { $0.id == "t1" }?.status, .confirmed)
        XCTAssertEqual(serverTodos.first { $0.id == "t2" }?.completed, true)
        XCTAssertNil(serverTodos.first { $0.id == "t3" })

        // Subsequent pull from Mac preserves all synced mutations.
        await relaunched.refresh(minimumInterval: 0)
        XCTAssertEqual(relaunched.todos.first { $0.id == "t1" }?.status, .confirmed)
        XCTAssertEqual(relaunched.todos.first { $0.id == "t2" }?.completed, true)
        XCTAssertNil(relaunched.todos.first { $0.id == "t3" })
    }

    @MainActor
    func testRapidDoubleTapDuringWeakNetworkConvergesWithoutSnapBack() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let transport = TodaySyncMockTransport(initialTodos: [
            TodayTodoItem(id: "t1", day: "2026-12-03", category: .work, title: "发周报", status: .confirmed, completed: false),
        ])
        let gate = AsyncStream<Void>.makeStream()
        let firstPostStarted = expectation(description: "First toggle request started")
        await transport.holdFirstToggle(stream: gate.stream) {
            firstPostStarted.fulfill()
        }

        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-race-test")
        await store.refresh(minimumInterval: 0)

        let t1 = try XCTUnwrap(store.todos.first { $0.id == "t1" })
        // First tap: check off -> starts POST #1 (completed=true) and holds at gate.
        store.toggleTodo(t1)
        XCTAssertEqual(store.todos.first { $0.id == "t1" }?.completed, true)
        await fulfillment(of: [firstPostStarted], timeout: 5)

        // Second tap while POST #1 is still in flight: uncheck -> must NOT snap back when POST #1 finishes.
        store.toggleTodo(t1)
        XCTAssertEqual(store.todos.first { $0.id == "t1" }?.completed, false)

        // Release POST #1; flush loop must ignore stale completed=true reply and send POST #2 (completed=false).
        gate.continuation.finish()
        let flushed = await store.flushPendingMutations()
        XCTAssertTrue(flushed)
        XCTAssertFalse(store.hasPendingMutations)
        XCTAssertEqual(store.todos.first { $0.id == "t1" }?.completed, false)

        let serverState = await transport.currentTodos()
        XCTAssertEqual(serverState.first { $0.id == "t1" }?.completed, false)
        let toggleValues = await transport.recordedToggleValues()
        XCTAssertEqual(toggleValues, [true, false])
    }

    @MainActor
    func testRefreshWithinMinimumIntervalStillFlushesPendingMutations() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let transport = TodaySyncMockTransport(initialTodos: [
            TodayTodoItem(id: "t1", day: "2026-12-03", category: .life, title: "取快递", status: .confirmed, completed: false),
        ])
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-throttle-test")
        await store.refresh(minimumInterval: 0)

        await transport.setOffline(true)
        let t1 = try XCTUnwrap(store.todos.first { $0.id == "t1" })
        store.toggleTodo(t1)
        _ = await store.flushPendingMutations()
        XCTAssertTrue(store.hasPendingMutations)

        // Reconnect immediately (within 60s refresh throttle): refresh(minimumInterval: 60) must still flush!
        await transport.setOffline(false)
        await store.refresh(minimumInterval: 60)
        XCTAssertFalse(store.hasPendingMutations)
        let serverTodos = await transport.currentTodos()
        XCTAssertEqual(serverTodos.first { $0.id == "t1" }?.completed, true)
    }

    @MainActor
    func testPermanent404DropsStaleMutationWithoutBlockingRemainingQueue() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let transport = TodaySyncMockTransport(initialTodos: [
            TodayTodoItem(id: "t_gone", day: "2026-12-03", category: .work, title: "已重建移除的待办", status: .confirmed, completed: false),
            TodayTodoItem(id: "t_keep", day: "2026-12-03", category: .work, title: "保留的待办", status: .confirmed, completed: false),
        ])
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-404-test")
        await store.refresh(minimumInterval: 0)

        await transport.setOffline(true)
        let gone = try XCTUnwrap(store.todos.first { $0.id == "t_gone" })
        let keep = try XCTUnwrap(store.todos.first { $0.id == "t_keep" })
        store.toggleTodo(gone)
        store.toggleTodo(keep)
        _ = await store.flushPendingMutations()
        XCTAssertEqual(store.pendingMutationCount, 2)

        // While offline, Mac regenerated todos so t_gone no longer exists on server.
        await transport.removeServerTodo(id: "t_gone")
        await transport.setOffline(false)

        let flushed = await store.flushPendingMutations()
        XCTAssertTrue(flushed)
        XCTAssertFalse(store.hasPendingMutations)
        let serverTodos = await transport.currentTodos()
        XCTAssertEqual(serverTodos.first { $0.id == "t_keep" }?.completed, true)
    }

    @MainActor
    func testInvalidatePreservesPendingMutationsAndReconfigureFlushes() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let transport = TodaySyncMockTransport(initialTodos: [
            TodayTodoItem(id: "t1", day: "2026-12-03", category: .work, title: "同步离线待办", status: .confirmed, completed: false),
        ])
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-invalidate-test")
        await store.refresh(minimumInterval: 0)

        // Client disconnected / invalidated while user is offline.
        store.invalidate()
        XCTAssertFalse(store.isConfigured)

        let t1 = try XCTUnwrap(store.todos.first { $0.id == "t1" })
        store.toggleTodo(t1)
        XCTAssertEqual(store.todos.first { $0.id == "t1" }?.completed, true)
        XCTAssertTrue(store.hasPendingMutations)
        XCTAssertTrue(store.hasDeferredTodoSync)

        // Re-attaching client for the same scope preserves and flushes queued mutations.
        store.configure(client: client, scope: "workspace-invalidate-test")
        let flushed = await store.flushPendingMutations()
        XCTAssertTrue(flushed)
        XCTAssertFalse(store.hasPendingMutations)
        let serverTodos = await transport.currentTodos()
        XCTAssertEqual(serverTodos.first { $0.id == "t1" }?.completed, true)
    }

    @MainActor
    func testStaleServerEditionOverlayProtectsLocalPendingMutations() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let transport = TodaySyncMockTransport(initialTodos: [
            TodayTodoItem(id: "t1", day: "2026-12-03", category: .work, title: "写发布说明", status: .confirmed, completed: false),
            TodayTodoItem(id: "t2", day: "2026-12-03", category: .life, title: "整理桌面", status: .confirmed, completed: false),
        ])
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-overlay-test")
        await store.refresh(minimumInterval: 0)

        // Hold mutation POSTs offline while still allowing edition GET to simulate a stale pull racing an unsent write.
        await transport.setMutationsOffline(true)
        let t1 = try XCTUnwrap(store.todos.first { $0.id == "t1" })
        let t2 = try XCTUnwrap(store.todos.first { $0.id == "t2" })
        store.toggleTodo(t1)
        store.dismissTodo(t2)
        _ = await store.flushPendingMutations()

        // Selecting/refreshing day returns stale server todos (t1 completed=false, t2 still present),
        // yet local overlay must keep t1 completed=true and t2 dismissed!
        await store.selectDay("2026-12-03")
        XCTAssertEqual(store.todos.first { $0.id == "t1" }?.completed, true)
        XCTAssertNil(store.todos.first { $0.id == "t2" })
        XCTAssertTrue(store.hasPendingMutations)
    }

    @MainActor
    func testTodayTodoItemDecodesLegacyAndRolloverPayloadsAndAgingThreshold() throws {
        let legacyJSON = Data("""
        {
          "id": "td_legacy",
          "day": "2026-12-03",
          "category": "work",
          "title": "旧版服务端待办",
          "detail": "",
          "due": "",
          "source": "昨日录音",
          "status": "suggested",
          "completed": false,
          "origin": "auto"
        }
        """.utf8)
        let legacy = try JSONDecoder().decode(TodayTodoItem.self, from: legacyJSON)
        XCTAssertEqual(legacy.originDay, "2026-12-03")
        XCTAssertEqual(legacy.carriedDays, 0)
        XCTAssertEqual(legacy.completionHint, "")
        XCTAssertFalse(legacy.isCarriedOver)
        XCTAssertFalse(legacy.isAgingBacklog)
        XCTAssertNil(legacy.carriedLabel)

        let day1 = TodayTodoItem(id: "d1", day: "2026-12-03", category: .work, title: "昨日待办", origin: "manual", originDay: "2026-12-02", carriedDays: 1)
        XCTAssertEqual(day1.carriedLabel, "昨日")
        XCTAssertFalse(day1.isAgingBacklog)

        let day3 = TodayTodoItem(id: "d3", day: "2026-12-03", category: .work, title: "三天前待办", origin: "manual", originDay: "2026-11-30", carriedDays: 3)
        XCTAssertEqual(day3.carriedLabel, "3天前")
        XCTAssertFalse(day3.isAgingBacklog)

        let day4 = TodayTodoItem(id: "d4", day: "2026-12-03", category: .work, title: "四天前待办", origin: "manual", originDay: "2026-11-29", carriedDays: 4, completionHint: "录音中似已完成")
        XCTAssertEqual(day4.carriedLabel, "4天前")
        XCTAssertFalse(day4.isAgingBacklog)
        XCTAssertEqual(day4.completionHint, "录音中似已完成")

        let completedOld = TodayTodoItem(id: "d5", day: "2026-12-03", category: .work, title: "已完成的旧项", completed: true, origin: "manual", originDay: "2026-11-28", carriedDays: 5, completionHint: "录音中似已完成")
        XCTAssertFalse(completedOld.isAgingBacklog)
        XCTAssertEqual(completedOld.completionHint, "")
    }

    @MainActor
    func testOfflineRenewTodoAndCrossDayRolledOverMutationConvergeCleanly() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let transport = TodaySyncMockTransport(initialTodos: [
            TodayTodoItem(id: "t_aging", day: "2026-12-03", category: .work, title: "整理季度规划", status: .confirmed, completed: false, origin: "manual", originDay: "2026-11-28", carriedDays: 5, completionHint: "录音中似已完成"),
            TodayTodoItem(id: "t_roll", day: "2026-12-02", category: .life, title: "给猫驱虫", status: .confirmed, completed: false, origin: "manual", originDay: "2026-12-02", carriedDays: 0),
        ])
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-rollover-test")
        await store.refresh(minimumInterval: 0)

        // Multi-day carried todos stay directly in active Work/Life sections without collapsing.
        XCTAssertTrue(store.agingBacklogTodos.isEmpty)
        XCTAssertEqual(store.activeWorkTodos.map(\.id), ["t_aging"])

        // Go offline: renew carried todo and toggle t_roll while cached under day=2026-12-02.
        await transport.setMutationsOffline(true)
        let aging = try XCTUnwrap(store.activeWorkTodos.first { $0.id == "t_aging" })
        let roll = try XCTUnwrap(store.todos.first { $0.id == "t_roll" })
        store.renewTodo(aging)
        store.toggleTodo(roll)

        XCTAssertTrue(store.agingBacklogTodos.isEmpty)
        XCTAssertEqual(store.activeWorkTodos.map(\.id), ["t_aging"])
        XCTAssertEqual(store.activeWorkTodos.first?.carriedDays, 0)
        XCTAssertEqual(store.activeWorkTodos.first?.completionHint, "")
        XCTAssertEqual(store.todos.first { $0.id == "t_roll" }?.completed, true)
        _ = await store.flushPendingMutations()
        await store.waitForPendingDiskWrites()

        // Simulate Mac rolling t_roll forward to day=2026-12-03 before iPhone flushes its offline checkmark.
        await transport.rollOverServerTodo(id: "t_roll", toDay: "2026-12-03", carriedDays: 1)

        // Even before POST succeeds, fetching the rolled-over edition must preserve local overlay by todoId!
        await store.selectDay("2026-12-03")
        XCTAssertEqual(store.todos.first { $0.id == "t_roll" }?.completed, true)
        XCTAssertEqual(store.todos.first { $0.id == "t_aging" }?.carriedDays, 0)

        // Relaunch while mutations are still offline, then reconnect and flush.
        let relaunched = InterestReadingStore(directory: dir)
        relaunched.configure(client: client, scope: "workspace-rollover-test")
        XCTAssertEqual(relaunched.todos.first { $0.id == "t_aging" }?.carriedDays, 0)
        XCTAssertEqual(relaunched.todos.first { $0.id == "t_roll" }?.completed, true)

        await transport.setMutationsOffline(false)
        let flushed = await relaunched.flushPendingMutations()
        XCTAssertTrue(flushed)
        XCTAssertFalse(relaunched.hasPendingMutations)

        let serverTodos = await transport.currentTodos()
        let serverAging = try XCTUnwrap(serverTodos.first { $0.id == "t_aging" })
        let serverRoll = try XCTUnwrap(serverTodos.first { $0.id == "t_roll" })
        XCTAssertEqual(serverAging.carriedDays, 0)
        XCTAssertEqual(serverAging.originDay, "2026-11-28")
        XCTAssertEqual(serverAging.completionHint, "")
        XCTAssertEqual(serverRoll.day, "2026-12-03")
        XCTAssertTrue(serverRoll.completed)
    }

    @MainActor
    func testSingleRTTRefreshSkipsEditionsCallCoalescesSelectDayAndPersistsMultiDayCache() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let transport = TodaySyncMockTransport(
            initialTodos: [
                TodayTodoItem(id: "t1", day: "2026-12-03", category: .work, title: "推进今日重点", status: .confirmed, completed: false),
            ],
            embedSummariesInEdition: true,
            availableDays: ["2026-12-03", "2026-12-02"]
        )
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-perf-test")

        // Single-RTT refresh: must fetch /edition ONCE and NEVER hit /editions when edition_summaries are embedded.
        await store.refresh(minimumInterval: 0)
        XCTAssertEqual(store.day, "2026-12-03")
        XCTAssertEqual(store.editionSummaries.map(\.day), ["2026-12-03", "2026-12-02"])
        let requestsAfterRefresh = await transport.recordedRequests()
        XCTAssertEqual(requestsAfterRefresh.filter { $0.path == "/momo/v1/briefing/edition" }.count, 1)
        XCTAssertEqual(requestsAfterRefresh.filter { $0.path == "/momo/v1/briefing/editions" }.count, 0)

        // Immediate selectDay for the already-fresh latest day must NOT issue a duplicate /edition request.
        await store.selectDay("2026-12-03")
        let requestsAfterFreshSelect = await transport.recordedRequests()
        XCTAssertEqual(requestsAfterFreshSelect.filter { $0.path == "/momo/v1/briefing/edition" }.count, 1)

        // Concurrent selectDay calls for an uncached past day must coalesce into a single HTTP request.
        await transport.setEditionDelayMilliseconds(80)
        async let s1: Void = store.selectDay("2026-12-02")
        async let s2: Void = store.selectDay("2026-12-02")
        _ = await (s1, s2)
        await transport.setEditionDelayMilliseconds(0)

        let dec02Requests = await transport.recordedRequests().filter { $0.path == "/momo/v1/briefing/edition" && $0.dayQuery == "2026-12-02" }
        XCTAssertEqual(dec02Requests.count, 1, "Concurrent selectDay requests for the same day must coalesce")
        await store.waitForPendingDiskWrites()

        // Cold relaunch while completely offline must hydrate BOTH today and yesterday + editionSummaries at 0ms.
        await transport.setOffline(true)
        let relaunched = InterestReadingStore(directory: dir)
        relaunched.configure(client: client, scope: "workspace-perf-test")
        XCTAssertEqual(relaunched.day, "2026-12-03")
        XCTAssertEqual(relaunched.editionSummaries.map(\.day), ["2026-12-03", "2026-12-02"])
        XCTAssertNotNil(relaunched.cachedEdition(for: "2026-12-03"))
        XCTAssertNotNil(relaunched.cachedEdition(for: "2026-12-02"))

        // Verify background adjacent-day prefetch sends X-MoMo-Prefetch=1 header so transport isolates it off `.interactive`.
        await transport.setOffline(false)
        await transport.setAvailableDays(["2026-12-03", "2026-12-02", "2026-12-01"])
        await relaunched.selectDay("2026-12-02")
        try? await Task.sleep(for: .milliseconds(750))
        let prefetchRequests = await transport.recordedRequests().filter { $0.prefetchHeader == "1" }
        XCTAssertFalse(prefetchRequests.isEmpty, "Background adjacent-day prefetch must tag X-MoMo-Prefetch=1")
    }

    @MainActor
    func testCoverImagePrefetchRetriesTransientFailureAndResumesOnReconnectAndThrottledRefresh() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let jpegData = makeTestJPEGData()
        let item = InterestReadingItem(
            id: "ir_cover_1",
            day: "2026-12-04",
            title: "Clean Editorial Photo",
            source: "Yamaha Music",
            url: "https://example.org/guitar",
            hook: "真实摄影封面应在瞬时超时后自动重试恢复",
            reason: "测试封面图下载重试与重连补拉。",
            imageFile: "0123456789abcdef01234567.jpg",
            imageIsTitleCard: false
        )
        let transport = TodaySyncMockTransport(
            initialTodos: [],
            initialReadingItems: [item],
            imageBytesByFilename: ["0123456789abcdef01234567.jpg": jpegData],
            availableDays: ["2026-12-04"]
        )
        // First attempt times out transiently, second attempt within prefetchImages succeeds.
        await transport.setImageFailuresRemaining(filename: "0123456789abcdef01234567.jpg", count: 1)

        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.imageRetryDelay = .milliseconds(25)
        store.configure(client: client, scope: "workspace-cover-retry-test")
        await store.refresh(minimumInterval: 0)

        for _ in 0..<40 {
            if store.coverImageURL(for: item) != nil { break }
            try? await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertNotNil(store.coverImageURL(for: item), "Transient cover download timeout must auto-retry and resolve")

        // Now verify full failure recovers on throttled refresh(minimumInterval: 60) and same-scope configure reconnect.
        let dir2 = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir2) }
        let transport2 = TodaySyncMockTransport(
            initialTodos: [],
            initialReadingItems: [item],
            imageBytesByFilename: ["0123456789abcdef01234567.jpg": jpegData],
            availableDays: ["2026-12-04"]
        )
        await transport2.setImageFailuresRemaining(filename: "0123456789abcdef01234567.jpg", count: 2)
        let client2 = try makeClient(transport: transport2)
        let store2 = InterestReadingStore(directory: dir2)
        store2.imageRetryDelay = .milliseconds(15)
        store2.configure(client: client2, scope: "workspace-cover-resume-test")
        await store2.refresh(minimumInterval: 0)
        try? await Task.sleep(for: .milliseconds(120))
        XCTAssertNil(store2.coverImageURL(for: item), "Both initial attempts failed transiently")

        // Throttled refresh(minimumInterval: 60) skips edition fetch but MUST still trigger missing cover prefetch.
        await store2.refresh(minimumInterval: 60)
        for _ in 0..<40 {
            if store2.coverImageURL(for: item) != nil { break }
            try? await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertNotNil(store2.coverImageURL(for: item), "Throttled refresh must retry missing cover images")
    }

    @MainActor
    func testMarkStaleBypassesMinimumIntervalToReflectMoMoTodoEditsImmediately() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let initial = TodayTodoItem(
            id: "td_initial_1",
            day: "2026-12-08",
            category: .work,
            title: "既有工作待办",
            status: .confirmed,
            completed: false,
            origin: "manual"
        )
        let transport = TodaySyncMockTransport(
            initialTodos: [initial],
            embedSummariesInEdition: true,
            availableDays: ["2026-12-08"]
        )
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-stale-test")

        await store.refresh(minimumInterval: 0)
        XCTAssertEqual(store.todos.map(\.id), ["td_initial_1"])

        // Server-side MoMo agent adds a new todo and completes the first one.
        let completedFirst = TodayTodoItem(
            id: "td_initial_1",
            day: "2026-12-08",
            category: .work,
            title: "既有工作待办",
            status: .confirmed,
            completed: true,
            origin: "manual"
        )
        let agentAdded = TodayTodoItem(
            id: "tda_momo_2",
            day: "2026-12-08",
            category: .life,
            title: "晚上去取顺丰快递",
            source: "MoMo",
            status: .confirmed,
            completed: false,
            origin: "momo"
        )
        await transport.setServerTodos([completedFirst, agentAdded])

        // Without markStale(), throttled refresh skips network round-trip.
        await store.refresh(minimumInterval: 60)
        XCTAssertEqual(store.todos.map(\.id), ["td_initial_1"])
        XCTAssertFalse(store.todos[0].completed)

        // After markStale() (fired on run settled / assistant reply), throttled refresh fetches immediately.
        store.markStale()
        await store.refresh(minimumInterval: 60)
        XCTAssertEqual(Set(store.todos.map(\.id)), Set(["td_initial_1", "tda_momo_2"]))
        XCTAssertEqual(store.todos.first(where: { $0.id == "td_initial_1" })?.completed, true)
    }

    @MainActor
    func testNoOpRefreshSkipsRedundantObservableMutationsAndMaintainsSummaryIndex() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let todo = TodayTodoItem(
            id: "td_noop_1",
            day: "2026-12-08",
            category: .work,
            title: "保持冷静",
            status: .confirmed,
            completed: false,
            origin: "manual"
        )
        let transport = TodaySyncMockTransport(
            initialTodos: [todo],
            embedSummariesInEdition: true,
            availableDays: ["2026-12-08", "2026-12-07", "2026-12-06"]
        )
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-noop-diff-test")

        await store.refresh(minimumInterval: 0)
        await store.waitForPendingDiskWrites()
        XCTAssertEqual(store.availableDays, ["2026-12-08", "2026-12-07", "2026-12-06"])
        XCTAssertEqual(store.editionSummaryByDay.count, 3)
        XCTAssertEqual(store.editionSummaryByDay["2026-12-07"]?.day, "2026-12-07")

        // Verify disk rehydration populates editionSummaryByDay in O(1).
        let rehydrated = InterestReadingStore(directory: dir)
        rehydrated.configure(client: client, scope: "workspace-noop-diff-test")
        XCTAssertEqual(rehydrated.editionSummaryByDay.count, 3)
        XCTAssertEqual(rehydrated.editionSummaryByDay["2026-12-08"]?.day, "2026-12-08")

        // An identical server response must not re-fire @Observable mutations on content/days/summaries.
        final class InvalidationFlag: @unchecked Sendable {
            private let lock = NSLock()
            private var value = false
            func mark() { lock.withLock { value = true } }
            var triggered: Bool { lock.withLock { value } }
        }
        let invalidated = InvalidationFlag()
        withObservationTracking {
            _ = store.currentEdition
            _ = store.availableDays
            _ = store.editionSummaries
            _ = store.editionSummaryByDay
            _ = store.todos
            _ = store.items
            _ = store.feed
            _ = store.selectedDay
            _ = store.error
        } onChange: {
            invalidated.mark()
        }

        await store.refresh(minimumInterval: 0)
        XCTAssertFalse(invalidated.triggered, "No-op Today refresh must not trigger redundant @Observable invalidations")
    }

    @MainActor
    func testPerDayAndPerImageObservationIsolationAndScrollDeferral() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let jpegData = makeTestJPEGData()
        let itemA = InterestReadingItem(
            id: "ir_iso_a",
            day: "2026-12-08",
            title: "文章 A",
            source: "Source A",
            url: "https://example.com/a",
            hook: "Hook A",
            reason: "Reason A",
            topicSlug: "tech",
            imageFile: "iso-a.jpg"
        )
        let itemB = InterestReadingItem(
            id: "ir_iso_b",
            day: "2026-12-08",
            title: "文章 B",
            source: "Source B",
            url: "https://example.com/b",
            hook: "Hook B",
            reason: "Reason B",
            topicSlug: "tech",
            imageFile: "iso-b.jpg"
        )
        let transport = TodaySyncMockTransport(
            initialTodos: [],
            initialReadingItems: [itemA, itemB],
            imageBytesByFilename: ["iso-a.jpg": jpegData, "iso-b.jpg": jpegData],
            embedSummariesInEdition: true,
            availableDays: ["2026-12-08", "2026-12-07"]
        )
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "workspace-slot-isolation")

        // While vertical scrolling is active, image Vision classification pauses cleanly until scroll settles.
        store.setVerticalScrolling(true)
        await store.refresh(minimumInterval: 0)
        try? await Task.sleep(for: .milliseconds(120))
        XCTAssertNil(store.coverImageURL(for: itemA), "Cover Vision/publish must wait while vertical scrolling is active")

        // Track Today's EditionSlot only: prefetching 2026-12-07 must NEVER invalidate 2026-12-08's slot.
        final class Flag: @unchecked Sendable {
            private let lock = NSLock()
            private var hit = false
            func mark() { lock.withLock { hit = true } }
            var value: Bool { lock.withLock { hit } }
        }
        let todayEditionInvalidated = Flag()
        withObservationTracking {
            _ = store.cachedEdition(for: "2026-12-08")
        } onChange: {
            todayEditionInvalidated.mark()
        }

        store.setVerticalScrolling(false)
        for _ in 0..<60 {
            if store.coverImageURL(for: itemA) != nil && store.coverImageURL(for: itemB) != nil { break }
            try? await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertNotNil(store.coverImageURL(for: itemA), "Cover A must resolve once vertical scrolling settles")
        XCTAssertNotNil(store.coverImageURL(for: itemB), "Cover B must resolve once vertical scrolling settles")

        // Trigger selecting/fetching neighbor day 2026-12-07 and confirm 2026-12-08's EditionSlot was not invalidated.
        await store.selectDay("2026-12-07")
        XCTAssertNotNil(store.cachedEdition(for: "2026-12-07"))
        XCTAssertFalse(todayEditionInvalidated.value, "Mutating 2026-12-07 EditionSlot must never invalidate 2026-12-08 EditionSlot")
    }

    @MainActor
    func testTodayTodosStayOnLatestDayWhileViewingOlderDay() async throws {
        let dir = temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: dir) }

        let initial = [
            TodayTodoItem(id: "t1", day: "2026-12-03", category: .work, title: "今日待办一", completed: false),
            TodayTodoItem(id: "t2", day: "2026-12-03", category: .life, title: "今日待办二", completed: false),
        ]
        let transport = TodaySyncMockTransport(
            initialTodos: initial,
            embedSummariesInEdition: true,
            availableDays: ["2026-12-03", "2026-12-02"]
        )
        let client = try makeClient(transport: transport)
        let store = InterestReadingStore(directory: dir)
        store.configure(client: client, scope: "ws-latest-todos")
        await store.refresh(minimumInterval: 0)

        let latestDay = store.latestDay
        let initialTodayIDs = store.todayTodos.map(\.id)
        XCTAssertEqual(latestDay, "2026-12-03")
        XCTAssertEqual(initialTodayIDs, ["t1", "t2"])

        // Browse an older day in Today Magazine; `todos` reflects the older day while `todayTodos` remains on latest day.
        await store.selectDay("2026-12-02")
        let selectedOlderDay = store.selectedDay
        let olderDayTodos = store.todos
        let latestWhileViewingOlder = store.todayTodos.map(\.id)
        XCTAssertEqual(selectedOlderDay, "2026-12-02")
        XCTAssertTrue(olderDayTodos.isEmpty)
        XCTAssertEqual(latestWhileViewingOlder, ["t1", "t2"])

        // Toggle a today todo from the notch while Today Magazine stays on the historical day.
        let maybeFirstToday = store.todayTodos.first(where: { $0.id == "t1" })
        let firstToday = try XCTUnwrap(maybeFirstToday)
        store.toggleTodo(firstToday)
        let selectedAfterToggle = store.selectedDay
        let toggledCompleted = store.todayTodos.first(where: { $0.id == "t1" })?.completed
        XCTAssertEqual(selectedAfterToggle, "2026-12-02")
        XCTAssertEqual(toggledCompleted, true)
        _ = await store.flushPendingMutations()

        // Server adds a new todo on today; refreshLatestTodos updates `todayTodos` without hijacking `selectedDay`.
        await transport.setServerTodos([
            TodayTodoItem(id: "t1", day: "2026-12-03", category: .work, title: "今日待办一", completed: true),
            TodayTodoItem(id: "t2", day: "2026-12-03", category: .life, title: "今日待办二", completed: false),
            TodayTodoItem(id: "t3", day: "2026-12-03", category: .work, title: "新增今日待办", completed: false),
        ])
        await store.refreshLatestTodos(minimumInterval: 0)
        let selectedAfterRefresh = store.selectedDay
        let refreshedTodayIDs = Set(store.todayTodos.map(\.id))
        XCTAssertEqual(selectedAfterRefresh, "2026-12-02")
        XCTAssertEqual(refreshedTodayIDs, Set(["t1", "t2", "t3"]))

        // Jumping back to latest day aligns selectedDay with today.
        await store.selectLatestDay()
        let selectedAfterJump = store.selectedDay
        let jumpedTodoIDs = Set(store.todos.map(\.id))
        XCTAssertEqual(selectedAfterJump, "2026-12-03")
        XCTAssertEqual(jumpedTodoIDs, Set(["t1", "t2", "t3"]))
    }

    // MARK: - Helpers

    private func makeTestJPEGData() -> Data {
        let width = 32
        let height = 20
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        var pixels = [UInt8](repeating: 140, count: width * height * 4)
        for i in stride(from: 0, to: pixels.count, by: 4) {
            pixels[i] = 90
            pixels[i + 1] = 140
            pixels[i + 2] = 180
            pixels[i + 3] = 255
        }
        let ctx = CGContext(
            data: &pixels,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: width * 4,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        )!
        let cgImage = ctx.makeImage()!
        let mutableData = NSMutableData()
        let dest = CGImageDestinationCreateWithData(mutableData, UTType.jpeg.identifier as CFString, 1, nil)!
        CGImageDestinationAddImage(dest, cgImage, nil)
        CGImageDestinationFinalize(dest)
        return mutableData as Data
    }

    private func temporaryDirectory() -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("momo-today-offline-tests-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    private func makeClient(transport: TodaySyncMockTransport) throws -> AgentClient {
        try AgentClient(
            baseURL: XCTUnwrap(URL(string: "https://mac.local")),
            credential: "test-token",
            assistantID: UUID(),
            transport: transport
        )
    }
}

private actor TodaySyncMockTransport: AgentTransport {
    struct RecordedRequest: Sendable {
        let path: String
        let dayQuery: String?
        let prefetchHeader: String?
    }

    nonisolated var requiresExclusiveRouting: Bool { true }

    private var offline = false
    private var mutationsOffline = false
    private var todos: [TodayTodoItem]
    private var readingItems: [InterestReadingItem]
    private var imageBytesByFilename: [String: Data]
    private var imageFailuresRemaining: [String: Int] = [:]
    private var toggleValues: [Bool] = []
    private var firstToggleBarrier: (stream: AsyncStream<Void>, started: @Sendable () -> Void)?
    private var toggleCount = 0
    private let embedSummariesInEdition: Bool
    private var availableDays: [String]
    private var editionDelayMs: UInt64 = 0
    private var requestsLog: [RecordedRequest] = []

    init(
        initialTodos: [TodayTodoItem],
        initialReadingItems: [InterestReadingItem] = [],
        imageBytesByFilename: [String: Data] = [:],
        embedSummariesInEdition: Bool = false,
        availableDays: [String] = ["2026-12-03"]
    ) {
        self.todos = initialTodos
        self.readingItems = initialReadingItems
        self.imageBytesByFilename = imageBytesByFilename
        self.embedSummariesInEdition = embedSummariesInEdition
        self.availableDays = availableDays
    }

    func setImageFailuresRemaining(filename: String, count: Int) {
        imageFailuresRemaining[filename] = count
    }

    func setOffline(_ value: Bool) {
        offline = value
    }

    func setMutationsOffline(_ value: Bool) {
        mutationsOffline = value
    }

    func setAvailableDays(_ days: [String]) {
        availableDays = days
    }

    func setEditionDelayMilliseconds(_ ms: UInt64) {
        editionDelayMs = ms
    }

    func recordedRequests() -> [RecordedRequest] {
        requestsLog
    }

    func removeServerTodo(id: String) {
        todos.removeAll { $0.id == id }
    }

    func setServerTodos(_ items: [TodayTodoItem]) {
        todos = items
    }

    func rollOverServerTodo(id: String, toDay: String, carriedDays: Int) {
        if let idx = todos.firstIndex(where: { $0.id == id }) {
            todos[idx].day = toDay
            todos[idx].carriedDays = carriedDays
        }
    }

    func holdFirstToggle(stream: AsyncStream<Void>, started: @escaping @Sendable () -> Void) {
        firstToggleBarrier = (stream, started)
    }

    func currentTodos() -> [TodayTodoItem] {
        todos
    }

    func recordedToggleValues() -> [Bool] {
        toggleValues
    }

    func open(_ request: URLRequest) async throws -> AgentByteStream? {
        if offline {
            throw URLError(.notConnectedToInternet)
        }
        guard let url = request.url else {
            return jsonStream(status: 400, object: ["error": "missing url"])
        }
        let path = url.path
        let dayQuery = URLComponents(url: url, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "day" })?.value
        requestsLog.append(
            RecordedRequest(
                path: path,
                dayQuery: dayQuery,
                prefetchHeader: request.value(forHTTPHeaderField: "X-MoMo-Prefetch")
            )
        )
        if mutationsOffline && path.contains("/todos/") {
            throw URLError(.timedOut)
        }
        let bodyDict = (request.httpBody.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) ?? [:]

        switch path {
        case "/momo/v1/briefing/edition":
            if editionDelayMs > 0 {
                try? await Task.sleep(for: .milliseconds(editionDelayMs))
            }
            let targetDay = dayQuery ?? (availableDays.first ?? "2026-12-03")
            let summaries: [TodayEditionSummary] = embedSummariesInEdition
                ? availableDays.map { d in
                    TodayEditionSummary(day: d, hasBriefing: true, readingCount: 0, preview: "摘要 \(d)", generatedAt: 1_764_720_000)
                }
                : []
            let readingForDay = targetDay == (availableDays.first ?? "2026-12-03") ? readingItems : []
            let edition = TodayEdition(
                day: targetDay,
                briefingMarkdown: "## 今日脉络\n- 正常推进 (\(targetDay))",
                briefingGeneratedAt: 1_764_720_000,
                todosUpdatedAt: 1_764_720_000,
                updatedAt: 1_764_720_000,
                reading: InterestReadingFeed(
                    day: targetDay,
                    status: readingForDay.isEmpty ? "empty" : "ready",
                    generatedAt: 1_764_720_000,
                    items: readingForDay,
                    generating: false
                ),
                todos: targetDay == (availableDays.first ?? "2026-12-03") ? todos : [],
                todosGenerating: false,
                availableDays: availableDays,
                editionSummaries: summaries
            )
            return try encodableStream(status: 200, value: edition)

        case "/momo/v1/briefing/editions":
            return jsonStream(status: 200, object: ["editions": []])

        case "/momo/v1/briefing/todos/confirm":
            let id = bodyDict["id"] as? String ?? ""
            guard let idx = todos.firstIndex(where: { $0.id == id }) else {
                return jsonStream(status: 404, object: ["error": ["code": "not_found", "message": "Todo not found"]])
            }
            todos[idx].status = .confirmed
            return try encodableStream(status: 200, value: TodoItemEnvelope(item: todos[idx]))

        case "/momo/v1/briefing/todos/delegate":
            let id = bodyDict["id"] as? String ?? ""
            guard let idx = todos.firstIndex(where: { $0.id == id }) else {
                return jsonStream(status: 404, object: ["error": ["code": "not_found", "message": "Todo not found"]])
            }
            todos[idx].status = .confirmed
            return try encodableStream(status: 200, value: TodoItemEnvelope(item: todos[idx]))

        case "/momo/v1/briefing/todos/toggle":
            toggleCount += 1
            let id = bodyDict["id"] as? String ?? ""
            let completed = bodyDict["completed"] as? Bool ?? true
            toggleValues.append(completed)
            if toggleCount == 1, let barrier = firstToggleBarrier {
                firstToggleBarrier = nil
                barrier.started()
                for await _ in barrier.stream {}
            }
            guard let idx = todos.firstIndex(where: { $0.id == id }) else {
                return jsonStream(status: 404, object: ["error": ["code": "not_found", "message": "Todo not found"]])
            }
            todos[idx].completed = completed
            if completed {
                todos[idx].status = .confirmed
                todos[idx].completionHint = ""
            }
            return try encodableStream(status: 200, value: TodoItemEnvelope(item: todos[idx]))

        case "/momo/v1/briefing/todos/renew":
            let id = bodyDict["id"] as? String ?? ""
            let day = bodyDict["day"] as? String ?? "2026-12-03"
            guard let idx = todos.firstIndex(where: { $0.id == id }) else {
                return jsonStream(status: 404, object: ["error": ["code": "not_found", "message": "Todo not found"]])
            }
            todos[idx].day = day
            todos[idx].carriedDays = 0
            todos[idx].completionHint = ""
            todos[idx].status = .confirmed
            return try encodableStream(status: 200, value: TodoItemEnvelope(item: todos[idx]))

        case "/momo/v1/briefing/todos/dismiss":
            let id = bodyDict["id"] as? String ?? ""
            todos.removeAll { $0.id == id }
            return jsonStream(status: 200, object: ["ok": true])

        default:
            if path.hasPrefix("/momo/v1/briefing/reading/image/") {
                let filename = String(path.dropFirst("/momo/v1/briefing/reading/image/".count))
                if let remaining = imageFailuresRemaining[filename], remaining > 0 {
                    imageFailuresRemaining[filename] = remaining - 1
                    throw URLError(.timedOut)
                }
                if let imageData = imageBytesByFilename[filename] {
                    return byteStream(status: 200, data: imageData, contentType: "image/jpeg")
                }
                return jsonStream(status: 404, object: ["error": ["code": "not_found", "message": "Image not found"]])
            }
            return jsonStream(status: 404, object: ["error": ["code": "not_found", "message": path]])
        }
    }

    private struct TodoItemEnvelope: Encodable {
        let item: TodayTodoItem
    }

    private func encodableStream<T: Encodable>(status: Int, value: T) throws -> AgentByteStream {
        let data = try JSONEncoder().encode(value)
        return byteStream(status: status, data: data)
    }

    private func jsonStream(status: Int, object: Any) -> AgentByteStream {
        let data = (try? JSONSerialization.data(withJSONObject: object)) ?? Data("{}".utf8)
        return byteStream(status: status, data: data)
    }

    private func byteStream(status: Int, data: Data, contentType: String = "application/json") -> AgentByteStream {
        let stream = AsyncThrowingStream<Data, Error> { continuation in
            continuation.yield(data)
            continuation.finish()
        }
        return AgentByteStream(status: status, contentType: contentType, chunks: stream)
    }
}
