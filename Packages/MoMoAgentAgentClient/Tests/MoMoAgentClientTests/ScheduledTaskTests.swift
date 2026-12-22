import Foundation
import XCTest
@testable import MoMoAgentClient

final class ScheduledTaskTests: XCTestCase {
    private final class StubTransport: AgentTransport, @unchecked Sendable {
        var handler: @Sendable (URLRequest) -> (Int, Data)
        var captured: [URLRequest] = []
        private let lock = NSLock()

        init(handler: @escaping @Sendable (URLRequest) -> (Int, Data)) {
            self.handler = handler
        }

        func open(_ request: URLRequest) async throws -> AgentByteStream? {
            lock.withLock { captured.append(request) }
            let (status, body) = handler(request)
            return AgentByteStream(
                status: status,
                contentType: "application/json",
                retryAfter: nil,
                chunks: AsyncThrowingStream { continuation in
                    continuation.yield(body)
                    continuation.finish()
                },
                cancel: {}
            )
        }
    }

    func testDecodesFullAndMinimalScheduledTaskAndTypedRunStatus() throws {
        let fullJSON = """
        {
          "id": "st_abc123",
          "title": "晚间承诺与思考复盘",
          "prompt": "结合今天的录音整理答应别人的事",
          "schedule_kind": "daily",
          "time": "22:00",
          "weekdays": [],
          "once_date": null,
          "enabled": true,
          "next_run_at": 1700090000.0,
          "created_at": 1700000000.0,
          "updated_at": 1700000000.0,
          "last_run_at": 1700003600.0,
          "last_run_status": "completed",
          "last_run_summary": "已整理 2 项承诺",
          "schedule_label": "每天 22:00"
        }
        """
        let full = try JSONDecoder().decode(ScheduledTask.self, from: Data(fullJSON.utf8))
        XCTAssertEqual(full.id, "st_abc123")
        XCTAssertEqual(full.time, "22:00")
        XCTAssertEqual(full.scheduleLabel, "每天 22:00")
        XCTAssertEqual(full.runStatus, .completed)
        XCTAssertFalse(full.isRunning)
        XCTAssertTrue(full.enabled)

        XCTAssertEqual(ScheduledTask.RunStatus(rawStatus: "cancelled"), .cancelled)
        XCTAssertEqual(ScheduledTask.RunStatus(rawStatus: "RUNNING"), .running)
        XCTAssertEqual(ScheduledTask.RunStatus(rawStatus: "weird"), .unknown)

        let minimalJSON = """
        {
          "id": "st_min",
          "title": "极简任务",
          "prompt": "写一封信"
        }
        """
        let minimal = try JSONDecoder().decode(ScheduledTask.self, from: Data(minimalJSON.utf8))
        XCTAssertEqual(minimal.id, "st_min")
        XCTAssertEqual(minimal.time, "22:00")
        XCTAssertEqual(minimal.scheduleLabel, "22:00")
        XCTAssertNil(minimal.runStatus)
        XCTAssertTrue(minimal.enabled)
    }

    func testAgentClientScheduledTaskEndpoints() async throws {
        let taskJSON = """
        {"id":"st_1","title":"睡前来信","prompt":"写一封信","schedule_kind":"daily","time":"23:00","enabled":true,"schedule_label":"每天 23:00"}
        """
        let pausedJSON = """
        {"id":"st_1","title":"睡前来信","prompt":"写一封信","schedule_kind":"daily","time":"23:00","enabled":false,"schedule_label":"每天 23:00"}
        """
        let transport = StubTransport { req in
            let path = req.url?.path ?? ""
            if path == "/momo/v1/scheduled-tasks" {
                return (200, Data("{\"tasks\":[\(taskJSON)]}".utf8))
            }
            if path == "/momo/v1/scheduled-tasks/st_1/toggle" {
                return (200, Data("{\"task\":\(pausedJSON)}".utf8))
            }
            if path == "/momo/v1/scheduled-tasks/st_1/run" {
                return (202, Data("{\"ok\":true,\"run\":{\"run_id\":\"sched-st_1-manual-1\",\"task_id\":\"st_1\",\"state\":\"running\",\"started_at\":1700000000.0}}".utf8))
            }
            if path == "/momo/v1/scheduled-tasks/st_1/delete" {
                return (200, Data("{\"ok\":true,\"deleted\":\"st_1\"}".utf8))
            }
            return (404, Data("{\"error\":{\"code\":\"not_found\",\"message\":\"nope\"}}".utf8))
        }

        let client = try AgentClient(
            baseURL: URL(string: "http://127.0.0.1:8788")!,
            credential: "secret",
            assistantID: UUID(uuidString: "00000000-0000-0000-0000-000000000001")!,
            transport: transport
        )

        let list = try await client.scheduledTasks()
        XCTAssertEqual(list.count, 1)
        XCTAssertEqual(list[0].id, "st_1")

        let toggled = try await client.toggleScheduledTask(id: "st_1", enabled: false)
        XCTAssertFalse(toggled.enabled)

        let receipt = try await client.runScheduledTask(id: "st_1")
        XCTAssertEqual(receipt.runID, "sched-st_1-manual-1")
        XCTAssertEqual(receipt.state, "running")

        try await client.deleteScheduledTask(id: "st_1")

        XCTAssertEqual(transport.captured.map { $0.url?.path }, [
            "/momo/v1/scheduled-tasks",
            "/momo/v1/scheduled-tasks/st_1/toggle",
            "/momo/v1/scheduled-tasks/st_1/run",
            "/momo/v1/scheduled-tasks/st_1/delete",
        ])
        XCTAssertEqual(transport.captured.map(\.timeoutInterval), [12, 15, 15, 15])
    }

    @MainActor
    func testStoreToggleRollbackAndPrefillFocusSeam() async throws {
        let task1 = """
        {"id":"st_1","title":"晚间复盘","prompt":"p1","enabled":true,"schedule_label":"每天 22:00"}
        """
        let task2 = """
        {"id":"st_2","title":"睡前来信","prompt":"p2","enabled":true,"schedule_label":"每天 23:00"}
        """
        let transport = StubTransport { req in
            let path = req.url?.path ?? ""
            if path == "/momo/v1/scheduled-tasks" {
                return (200, Data("{\"tasks\":[\(task1),\(task2)]}".utf8))
            }
            if path == "/momo/v1/scheduled-tasks/st_1/toggle" {
                return (500, Data("{\"error\":{\"code\":\"internal\",\"message\":\"boom\"}}".utf8))
            }
            return (404, Data("{}".utf8))
        }

        let assistantID = UUID(uuidString: "00000000-0000-0000-0000-000000000001")!
        let url = URL(string: "http://127.0.0.1:8788")!
        let client = try AgentClient(baseURL: url, credential: "secret", assistantID: assistantID, transport: transport)
        let conn = AgentConnection(workspaceID: UUID(), assistantID: assistantID, instanceID: UUID(), baseURL: url)
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("momo-sched-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: tmp) }
        let store = try RemoteTaskStore(file: tmp, connection: conn, client: client)

        // Single focus seam updates draft and always bumps composerFocusRevision even on repeated prefill
        let initialFocus = store.composerFocusRevision
        let initialDraftRev = store.draftExternalRevision
        store.prefillDraftAndFocus("帮我建一个定时任务：每天 22:00，")
        XCTAssertEqual(store.draft, "帮我建一个定时任务：每天 22:00，")
        XCTAssertEqual(store.draftExternalRevision, initialDraftRev + 1)
        XCTAssertEqual(store.composerFocusRevision, initialFocus + 1)
        store.prefillDraftAndFocus("帮我建一个定时任务：每天 22:00，")
        XCTAssertEqual(store.composerFocusRevision, initialFocus + 2)

        try await store.refreshScheduledTasks()
        XCTAssertEqual(store.scheduledTasks.count, 2)
        XCTAssertTrue(store.scheduledTasks[0].enabled)

        do {
            try await store.toggleScheduledTask(store.scheduledTasks[0], enabled: false)
            XCTFail("Expected toggle to fail with HTTP 500")
        } catch {
            XCTAssertTrue(store.scheduledTasks.first(where: { $0.id == "st_1" })?.enabled == true)
            XCTAssertTrue(store.scheduledTasks.first(where: { $0.id == "st_2" })?.enabled == true)
        }
    }

    func testDomainResourceDecodesScheduledTasks() {
        XCTAssertEqual(ConversationDomainResource(rawValue: "scheduled_tasks"), .scheduledTasks)
    }

    @MainActor
    func testConnectionReadyRevisionIncrementsOnlyOnReconnectConfirmation() async throws {
        let workspaceID = UUID()
        let assistantID = UUID()
        let instanceID = UUID()
        let sessionID = "momo-main-\(assistantID.uuidString.lowercased())"
        let convJSON = """
        {
          "conversation_id": "shared",
          "assistant_id": "\(assistantID.uuidString)",
          "instance_id": "\(instanceID.uuidString)",
          "session_id": "\(sessionID)",
          "capabilities": {
            "shared_conversation": true,
            "server_owned_completion": true,
            "durable_steering": true,
            "independent_chat_while_waiting": false,
            "system_push": false
          }
        }
        """
        let snapJSON = """
        {
          "conversation_id": "shared",
          "cursor": 0,
          "messages": { "data": [], "next_cursor": 0, "has_more": false },
          "runs": [],
          "background_work": [],
          "message_states": {}
        }
        """
        let transport = StubTransport { req in
            let path = req.url?.path ?? ""
            if path == "/momo/v1/conversation" {
                return (200, Data(convJSON.utf8))
            }
            if path == "/momo/v1/conversation/snapshot" {
                return (200, Data(snapJSON.utf8))
            }
            if path == "/momo/v1/conversation/messages" {
                return (200, Data("{\"data\":[],\"next_cursor\":0,\"has_more\":false}".utf8))
            }
            if path == "/momo/v1/conversation/runs" {
                return (200, Data("{\"data\":[]}".utf8))
            }
            return (404, Data("{}".utf8))
        }
        let url = URL(string: "http://127.0.0.1:8788")!
        let client = try AgentClient(baseURL: url, credential: "secret", assistantID: assistantID, transport: transport)
        let conn = AgentConnection(workspaceID: workspaceID, assistantID: assistantID, instanceID: instanceID, baseURL: url)
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("momo-conn-rev-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: tmp) }
        let store = try RemoteTaskStore(file: tmp, connection: conn, client: client)

        XCTAssertEqual(store.connectionReadyRevision, 0)
        await store.refresh()
        XCTAssertEqual(store.connectionState, .ready)
        XCTAssertEqual(store.connectionReadyRevision, 1)

        // Repeated steady-state refresh in the same foreground must not spuriously bump the revision.
        await store.refresh()
        XCTAssertEqual(store.connectionReadyRevision, 1)

        // After a transient link failure, recovering back to `.ready` must bump the revision.
        store.recordConnectionFailure(URLError(.timedOut))
        XCTAssertEqual(store.connectionState, .retrying)
        await store.refresh(userInitiated: true)
        XCTAssertEqual(store.connectionState, .ready)
        XCTAssertEqual(store.connectionReadyRevision, 2)
    }
}
