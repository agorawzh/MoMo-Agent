import CryptoKit
import Foundation
import XCTest
@testable import MoMoAgentClient

@MainActor
final class RemoteTaskStoreTests: XCTestCase {
    private func setup(now: @escaping () -> Date = Date.init) throws -> (URL, AgentConnection, AgentClient, RemoteTaskStore) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let file = root.appendingPathComponent("tasks.json")
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://fixture.invalid")!)
        DeliveryProtocol.configure(connection)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [DeliveryProtocol.self]
        let client = try AgentClient(baseURL: connection.baseURL, credential: "synthetic", assistantID: connection.assistantID,
                                     configuration: configuration)
        return (file, connection, client, try RemoteTaskStore(file: file, connection: connection, client: client, now: now))
    }

    func testLostReceiptReplaysIdenticalOperationAfterProcessReconstruction() async throws {
        let state = DeliveryScenario(receiptsToLose: 2)
        DeliveryProtocol.install(state)
        let (file, connection, client, first) = try setup()
        first.setDraft("Write a synthetic receipt")
        let operation = try first.enqueue()
        await first.refresh()
        XCTAssertNil(first.tasks.first?.run)
        XCTAssertNotNil(first.tasks.first?.firstAttemptAt)
        XCTAssertFalse(first.tasks[0].deliveryFailed, "A lost receipt must not flash a failed delivery")
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertFalse(reopened.tasks[0].deliveryFailed, "Pending recovery survives process reconstruction")
        await reopened.refresh()
        XCTAssertEqual(reopened.tasks.first?.id, operation)
        XCTAssertFalse(reopened.tasks[0].deliveryFailed)
        XCTAssertEqual(state.submissions.count, 3, "One immediate retry, then recovery replays only the original operation")
        await reopened.checkAgain(id: operation)
        XCTAssertEqual(reopened.tasks.first?.run?.runID, "run-one")
        let requests = state.requests.filter { $0.httpMethod == "POST" }
        XCTAssertEqual(requests.count, 3)
        XCTAssertEqual(requests[0].value(forHTTPHeaderField: "Idempotency-Key"), requests[1].value(forHTTPHeaderField: "Idempotency-Key"))
        XCTAssertEqual(state.submissions[0], state.submissions[1])
        XCTAssertEqual(state.submissions[0], state.submissions[2])
    }

    func testAcceptedTaskIsRecoveredByGetAndBackgroundNeverStopsIt() async throws {
        let state = DeliveryScenario(); DeliveryProtocol.install(state)
        let (file, connection, client, first) = try setup()
        first.setDraft("Keep running on Mac"); try first.enqueue(); await first.refresh()
        first.background()
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        await reopened.refresh()
        XCTAssertEqual(reopened.tasks.first?.run?.output, "actual-result")
        XCTAssertTrue(reopened.tasks.first?.isFinished == true)
        XCTAssertEqual(state.requests.filter { $0.httpMethod == "POST" }.count, 1)
        XCTAssertFalse(state.requests.contains { $0.url!.path.hasSuffix("/stop") })
    }

    func testLostStatusIsVisibleAndRecoveryOnlyReadsTheAcceptedRun() async throws {
        let state = DeliveryScenario(loseFirstStatus: true); DeliveryProtocol.install(state)
        let (_, _, _, store) = try setup()
        store.setDraft("Recover the existing result"); let id = try store.enqueue()
        await store.refresh()
        XCTAssertEqual(store.interruptedTask?.id, id)
        XCTAssertFalse(store.hasActiveTask, "A disconnected status read must not keep the avatar working")
        XCTAssertFalse(store.tasks[0].deliveryFailed, "The Mac already accepted this message")
        await store.checkAgain(id: id)
        XCTAssertNil(store.interruptedTask)
        XCTAssertEqual(store.tasks[0].run?.output, "actual-result")
        XCTAssertTrue(store.tasks[0].isFinished)
        XCTAssertEqual(state.submissions.count, 1)
        XCTAssertFalse(state.requests.contains { $0.url!.path.hasSuffix("/stop") })
    }

    func testExpiredAmbiguousSubmissionCannotExecuteAgain() async throws {
        let state = DeliveryScenario(receiptsToLose: 2); DeliveryProtocol.install(state)
        let date = Date(timeIntervalSince1970: 1_000_000)
        let (file, connection, client, first) = try setup(now: { date })
        first.setDraft("An external side effect"); try first.enqueue(); await first.refresh()
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client,
                                          now: { date.addingTimeInterval(86_401) })
        await reopened.refresh()
        await reopened.checkAgain(id: reopened.tasks[0].id)
        XCTAssertTrue(reopened.tasks[0].needsReview)
        XCTAssertEqual(state.submissions.count, 2, "Both attempts precede expiry; no new admission after expiry")
    }

    func testUnknownRunNeverBecomesSuccessOrResubmission() async throws {
        let state = DeliveryScenario(status: "unknown"); DeliveryProtocol.install(state)
        let (_, _, _, store) = try setup()
        store.setDraft("Check original work"); try store.enqueue(); await store.refresh(); await store.refresh()
        XCTAssertTrue(store.tasks[0].needsReview)
        XCTAssertFalse(store.tasks[0].isFinished)
        await store.checkAgain(id: store.tasks[0].id)
        XCTAssertEqual(state.submissions.count, 1)
    }

    func testMissingAcceptedRunIsNotResubmitted() async throws {
        let state = DeliveryScenario(missingRun: true); DeliveryProtocol.install(state)
        let (_, _, _, store) = try setup()
        store.setDraft("Do not duplicate"); try store.enqueue(); await store.refresh(); await store.refresh()
        XCTAssertTrue(store.tasks[0].needsReview)
        XCTAssertFalse(store.tasks[0].isFinished)
        await store.checkAgain(id: store.tasks[0].id)
        XCTAssertEqual(state.submissions.count, 1)
    }

    func testSourcesMustBeAcknowledgedBeforeTaskAdmission() async throws {
        let state = DeliveryScenario(); DeliveryProtocol.install(state)
        let (_, _, _, store) = try setup()
        store.prepareSubmission = { task in
            XCTAssertEqual(task.input, "Use the recording")
            throw URLError(.notConnectedToInternet)
        }
        store.setDraft("Use the recording"); try store.enqueue(); await store.refresh()
        XCTAssertNil(store.tasks[0].firstAttemptAt)
        XCTAssertTrue(state.submissions.isEmpty)
        store.prepareSubmission = { _ in }; await store.checkAgain(id: store.tasks[0].id)
        XCTAssertEqual(state.submissions.count, 1)
    }

    func testRecordingReferenceSurvivesDraftAndOutboxAndCanBeRemoved() async throws {
        let state = DeliveryScenario(supportsRecordingReferences: true)
        DeliveryProtocol.install(state)
        let (file, connection, client, store) = try setup()
        let spanIDs = (0..<500).map { _ in UUID() }
        let reference = AgentAttachment.RecordingReference(libraryID: UUID(), sessions: [
            .init(sessionID: UUID(), version: 1, generation: 0, spanIDs: spanIDs)
        ])
        let attachment = AgentAttachment(name: "录音 · 17:21–18:59", kind: .document,
                                         mediaType: "application/vnd.momo.recording-reference", byteCount: 0, recording: reference)
        store.setDraft("请总结这段录音")
        try store.setRecordingAttachment(attachment)
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopened.draft, "请总结这段录音")
        XCTAssertEqual(reopened.draftAttachments, [attachment])
        let operation = try reopened.enqueue()
        let outbox = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(outbox.tasks.first?.attachments, [attachment])
        XCTAssertTrue(outbox.draftAttachments.isEmpty)
        await outbox.refresh()
        let first = try XCTUnwrap(state.submissions.first)
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: first) as? [String: Any])
        XCTAssertEqual(body["content"] as? String, "请总结这段录音")
        XCTAssertEqual(body["operation_id"] as? String, operation.uuidString.lowercased())
        let files = try XCTUnwrap(body["attachments"] as? [[String: Any]])
        let encoded = try JSONSerialization.data(withJSONObject: try XCTUnwrap(files.first?["recording"]))
        XCTAssertEqual(try JSONDecoder().decode(AgentAttachment.RecordingReference.self, from: encoded), reference)

        try outbox.setRecordingAttachment(attachment)
        outbox.removeAttachment(attachment.id)
        outbox.setDraft("只发送这个问题")
        try outbox.enqueue()
        await outbox.refresh()
        XCTAssertEqual(state.submissions.count, 2)
        let second = try XCTUnwrap(JSONSerialization.jsonObject(with: try XCTUnwrap(state.submissions.last)) as? [String: Any])
        XCTAssertEqual(second["content"] as? String, "只发送这个问题")
        XCTAssertNil(second["attachments"])
    }

    private func recordingAttachment() -> AgentAttachment {
        AgentAttachment(name: "录音引用", kind: .document, mediaType: "application/vnd.momo.recording-reference",
                        byteCount: 0, recording: .init(libraryID: UUID(), sessions: [
                            .init(sessionID: UUID(), version: 1, generation: 0, spanIDs: [UUID()])
                        ]))
    }

    func testIndependentMessagesLeaveAttachmentOnlyDraftIntact() async throws {
        let state = DeliveryScenario(supportsRecordingReferences: true)
        DeliveryProtocol.install(state)
        let (file, connection, client, store) = try setup()
        let attachment = recordingAttachment()
        try store.setRecordingAttachment(attachment)
        for prompt in ["打开简报", "更新记忆"] { try store.enqueueIndependentMessage(prompt) }
        XCTAssertThrowsError(try store.enqueueIndependentMessage(String(repeating: "字", count: 6_000)))
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopened.draft, "")
        XCTAssertEqual(reopened.draftAttachments, [attachment])
        await reopened.refresh()
        let shortcuts = try state.submissions.map { try XCTUnwrap(JSONSerialization.jsonObject(with: $0) as? [String: Any]) }
        XCTAssertEqual(shortcuts.compactMap { $0["content"] as? String }, ["打开简报", "更新记忆"])
        XCTAssertTrue(shortcuts.allSatisfy { $0["attachments"] == nil && $0["intent"] as? String == "new" })
        let chat = try reopened.enqueue()
        XCTAssertEqual(reopened.tasks.last?.id, chat)
        XCTAssertEqual(reopened.tasks.last?.attachments, [attachment])
        XCTAssertTrue(reopened.draftAttachments.isEmpty)
    }

    func testStaleRecordingFromLocalPreparationOrGatewayStopsRetryAndRestoresOtherAttachments() async throws {
        for gatewayRejects in [false, true] {
            let state = DeliveryScenario(supportsRecordingReferences: true, rejectsRecordingReference: gatewayRejects)
            DeliveryProtocol.install(state)
            let (file, connection, client, store) = try setup()
            let recording = recordingAttachment()
            let note = AgentAttachment(name: "note.txt", kind: .document, mediaType: "text/plain", byteCount: 4, text: "note")
            store.setDraft("这段录音说了什么？")
            try store.addAttachments([note])
            try store.setRecordingAttachment(recording)
            let id = try store.enqueue()
            var preparations = 0
            store.prepareSubmission = { _ in
                preparations += 1
                if !gatewayRejects { throw RemoteTaskStore.StoreError.recordingReferenceChanged }
            }
            for _ in 0..<3 { await store.refresh() }
            XCTAssertEqual(preparations, 1)
            let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
            XCTAssertEqual(reopened.tasks.first?.deliveryFailure, .recordingReferenceChanged)
            XCTAssertEqual(reopened.tasks.first?.deliveryFailed, true)
            await reopened.refresh()
            await reopened.checkAgain(id: id)
            XCTAssertEqual(state.submissions.count, gatewayRejects ? 1 : 0)

            reopened.setDraft("另一条草稿")
            XCTAssertThrowsError(try reopened.reselectRecording(id: id))
            XCTAssertEqual(reopened.draft, "另一条草稿")
            reopened.setDraft("")
            XCTAssertTrue(try reopened.reselectRecording(id: id))
            XCTAssertEqual(reopened.draft, "这段录音说了什么？")
            XCTAssertEqual(reopened.draftAttachments, [note])
            XCTAssertFalse(try reopened.reselectRecording(id: id))
            try reopened.setRecordingAttachment(recordingAttachment())
            XCTAssertNotEqual(try reopened.enqueue(), id)
        }
    }

    func testRecordingReferenceWaitsForMacUpgradeWithoutSubmittingOrUploading() async throws {
        let oldMac = DeliveryScenario()
        DeliveryProtocol.install(oldMac)
        let (file, connection, client, store) = try setup()
        let attachment = recordingAttachment()
        var prepared = false
        store.prepareSubmission = { _ in prepared = true }
        try store.setRecordingAttachment(attachment)
        let id = try store.enqueue()
        await store.refresh()
        XCTAssertFalse(prepared)
        XCTAssertTrue(oldMac.submissions.isEmpty)
        XCTAssertEqual(store.tasks.first?.lastError, RemoteTaskStore.StoreError.unsupportedRecordingReferences.localizedDescription)
        XCTAssertNil(store.tasks.first?.firstAttemptAt)

        let upgradedMac = DeliveryScenario(supportsRecordingReferences: true)
        DeliveryProtocol.install(upgradedMac)
        DeliveryProtocol.configure(connection)
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopened.tasks.first?.deliveryFailure, .macUpgradeRequired)
        reopened.prepareSubmission = { _ in prepared = true }
        await reopened.checkAgain(id: id)
        await reopened.refresh()
        XCTAssertTrue(prepared)
        XCTAssertEqual(upgradedMac.submissions.count, 1)
        let body = try XCTUnwrap(JSONSerialization.jsonObject(with: try XCTUnwrap(upgradedMac.submissions.first)) as? [String: Any])
        XCTAssertEqual(body["operation_id"] as? String, id.uuidString.lowercased())
    }

    func testCorruptOrDifferentIdentityJournalIsPreserved() throws {
        let (file, connection, client, store) = try setup()
        store.setDraft("Keep this draft")
        let original = try Data(contentsOf: file)
        let other = AgentConnection(workspaceID: connection.workspaceID, assistantID: connection.assistantID,
                                    instanceID: UUID(), baseURL: connection.baseURL)
        XCTAssertThrowsError(try RemoteTaskStore(file: file, connection: other, client: client))
        XCTAssertEqual(try Data(contentsOf: file), original)
        let corrupt = Data("broken journal".utf8); try corrupt.write(to: file)
        XCTAssertThrowsError(try RemoteTaskStore(file: file, connection: connection, client: client))
        XCTAssertEqual(try Data(contentsOf: file), corrupt)
    }

    func testFailedLocalCommitDoesNotSubmitOrClearTheDraft() async throws {
        let state = DeliveryScenario(); DeliveryProtocol.install(state)
        let (file, _, _, store) = try setup()
        store.setDraft("Do not lose this input")
        try FileManager.default.removeItem(at: file)
        try FileManager.default.createDirectory(at: file, withIntermediateDirectories: false)
        XCTAssertThrowsError(try store.enqueue())
        await store.refresh()
        XCTAssertEqual(store.draft, "Do not lose this input")
        XCTAssertTrue(store.tasks.isEmpty)
        XCTAssertFalse(state.requests.contains { $0.httpMethod == "POST" })
    }

    func testRichHTMLAndMarkdownDeliverablesDecodeAndResolveAcrossMessagesAndWorkDetail() throws {
        let htmlID = UUID()
        let mdID = UUID()
        let htmlDoc = AgentAttachment(
            id: htmlID,
            name: "startup-roadmap.html",
            kind: .document,
            mediaType: "text/html",
            byteCount: 120_000,
            text: String(repeating: "a", count: 120_000)
        )
        let mdDoc = AgentAttachment(
            id: mdID,
            name: "competitive-matrix.md",
            kind: .document,
            mediaType: "text/markdown",
            byteCount: 80_000,
            text: String(repeating: "#", count: 80_000)
        )
        XCTAssertTrue(htmlDoc.isHTMLDocument)
        XCTAssertFalse(htmlDoc.isImmersiveStory)
        XCTAssertFalse(htmlDoc.isMarkdownDocument)
        XCTAssertTrue(mdDoc.isMarkdownDocument)
        XCTAssertFalse(mdDoc.isHTMLDocument)
        XCTAssertFalse(mdDoc.isImmersiveStory)
        XCTAssertNoThrow(try AgentAttachment.validate([htmlDoc, mdDoc]))

        let storyDoc = AgentAttachment(
            name: "MoMo-周记-2026-12-03_2026-12-09.html",
            kind: .document,
            mediaType: "text/html",
            byteCount: 120,
            text: "<!doctype html><html><head><meta name=\"momo-presentation\" content=\"story\" /></head><body>hi</body></html>"
        )
        let storyDocReversed = AgentAttachment(
            name: "story.html",
            kind: .document,
            mediaType: "text/html",
            byteCount: 120,
            text: "<!doctype html><html><head><meta content='story' name='momo-presentation'></head><body>hi</body></html>"
        )
        let mdWithStoryMeta = AgentAttachment(
            name: "notes.md",
            kind: .document,
            mediaType: "text/markdown",
            byteCount: 120,
            text: "<meta name=\"momo-presentation\" content=\"story\">"
        )
        XCTAssertTrue(storyDoc.isImmersiveStory)
        XCTAssertTrue(storyDocReversed.isImmersiveStory)
        XCTAssertFalse(mdWithStoryMeta.isImmersiveStory)

        let oversized = AgentAttachment(
            name: "oversized.md",
            kind: .document,
            mediaType: "text/markdown",
            byteCount: 260_000,
            text: String(repeating: "x", count: 260_000)
        )
        XCTAssertThrowsError(try AgentAttachment.validate([oversized]))

        // Server-generated deliverables up to 512 KB decode without client upload validation limits.
        let serverDeliverableID = UUID()
        let serverPageJSON = """
        {
          "data": [{
            "id": "msg-proactive-1",
            "seq": 1,
            "role": "assistant",
            "content": "已为你整理好创业方案对比与原型。",
            "created_at": 1730620000.0,
            "run_id": "superagent:tkt-1",
            "attachments": [{
              "id": "\(serverDeliverableID.uuidString.lowercased())",
              "name": "interactive-prototype.html",
              "kind": "document",
              "media_type": "text/html",
              "byte_count": 320000,
              "text": "\(String(repeating: "p", count: 320_000))"
            }]
          }],
          "next_cursor": 1,
          "has_more": false
        }
        """.data(using: .utf8)!
        let page = try JSONDecoder().decode(ConversationPage.self, from: serverPageJSON)
        XCTAssertEqual(page.data.first?.attachments?.first?.id, serverDeliverableID)
        XCTAssertEqual(page.data.first?.attachments?.first?.isHTMLDocument, true)

        let detailWithAttachmentsJSON = """
        {
          "id": "sa_ticket:tkt-1",
          "ticket_id": "tkt-1",
          "title": "调研 AI 硬件创业切入点并输出可交互方案",
          "status": "completed",
          "status_label": "已完成",
          "origin_kind": "proactive_recording",
          "origin_label": "主动发现 · 录音触发",
          "cancellable": false,
          "matched_rules": ["research_and_synthesis"],
          "turn_count": 2,
          "step_count": 5,
          "todos": [],
          "activities": [],
          "attachments": [{
            "id": "\(mdID.uuidString.lowercased())",
            "name": "research-brief.md",
            "kind": "document",
            "media_type": "text/markdown",
            "byte_count": 2048,
            "text": "# 创业调研报告\\n\\n- 方案 A\\n- 方案 B"
          }]
        }
        """.data(using: .utf8)!
        let detail = try JSONDecoder().decode(ConversationWorkDetail.self, from: detailWithAttachmentsJSON)
        XCTAssertEqual(detail.attachments.count, 1)
        XCTAssertEqual(detail.attachments.first?.id, mdID)
        XCTAssertEqual(detail.attachments.first?.isMarkdownDocument, true)

        // Legacy work detail payloads without "attachments" still decode cleanly to [].
        let legacyDetailJSON = """
        {
          "id": "sa_ticket:tkt-legacy",
          "title": "旧版任务",
          "status": "completed",
          "status_label": "已完成",
          "origin_kind": "proactive_recording",
          "origin_label": "主动发现",
          "cancellable": false
        }
        """.data(using: .utf8)!
        let legacyDetail = try JSONDecoder().decode(ConversationWorkDetail.self, from: legacyDetailJSON)
        XCTAssertTrue(legacyDetail.attachments.isEmpty)
    }

    func testDraftSidecarNeverRewritesJournalAndClearedByEnqueue() async throws {
        let state = DeliveryScenario()
        DeliveryProtocol.install(state)
        let (file, connection, client, store) = try setup()
        XCTAssertTrue(store.isEmpty)

        // Persist a seeded journal once, then verify typing + flushDraft never touch tasks.json again.
        store.setDraft("第一条消息")
        _ = try store.enqueue()
        XCTAssertFalse(store.isEmpty)
        let journalWritesAfterFirstSend = store.journalWriteCount

        for partial in ["你", "你好", "你好世界", "你好世界，今天怎么样"] {
            store.setDraft(partial, fromUserTyping: true)
        }
        store.flushDraft()
        XCTAssertEqual(store.journalWriteCount, journalWritesAfterFirstSend)
        XCTAssertGreaterThanOrEqual(store.draftSidecarWriteCount, 1)

        let reopenedWithDraft = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopenedWithDraft.draft, "你好世界，今天怎么样")
        XCTAssertFalse(reopenedWithDraft.isEmpty)

        // Enqueuing clears the draft with a strictly newer draftRevision so stale sidecar never resurrects it.
        _ = try store.enqueue()
        XCTAssertEqual(store.draft, "")
        let reopenedAfterSend = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopenedAfterSend.draft, "")
        XCTAssertEqual(reopenedAfterSend.tasks.count, 2)
    }

    func testWaitingForReplyAndHasActiveTaskScaleLinearlyOnLargeTranscripts() async throws {
        let state = DeliveryScenario()
        DeliveryProtocol.install(state)
        let (file, connection, client, store) = try setup()

        // Seed a realistic 600-message, 100-task, 100-run journal on disk to ensure O(N) cached evaluation.
        let nowTs = Date().timeIntervalSince1970
        var messages: [[String: Any]] = []
        var runs: [[String: Any]] = []
        for idx in 1...300 {
            let runID = "run-\(idx)"
            messages.append([
                "id": "u-\(idx)", "seq": idx * 2 - 1, "role": "user",
                "content": "问题 \(idx)", "created_at": nowTs - Double(700 - idx), "run_id": runID
            ])
            messages.append([
                "id": "a-\(idx)", "seq": idx * 2, "role": "assistant",
                "content": "回复 \(idx)", "created_at": nowTs - Double(699 - idx), "run_id": runID
            ])
            runs.append([
                "run_id": runID, "session_id": "momo-main-\(connection.assistantID.uuidString.lowercased())",
                "status": "completed", "created_at": nowTs - Double(700 - idx)
            ])
        }
        var doc = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any])
        doc["messages"] = messages
        doc["sharedRuns"] = runs
        doc["messageCursor"] = 600
        try JSONSerialization.data(withJSONObject: doc).write(to: file)

        let largeStore = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertFalse(largeStore.isEmpty)
        XCTAssertFalse(largeStore.waitingForReply)
        XCTAssertFalse(largeStore.hasActiveTask)

        let clock = ContinuousClock()
        let elapsed = clock.measure {
            for _ in 0..<50 {
                XCTAssertFalse(largeStore.waitingForReply)
                XCTAssertFalse(largeStore.hasActiveTask)
            }
        }
        XCTAssertLessThan(elapsed, .milliseconds(50), "Cached task activity lookup must stay sub-millisecond even on 600-message journals")
        _ = store
    }

    func testOutboxSidecarKeepsEnqueueAndSubmitOffFullJournalAndSurvivesColdReopen() async throws {
        let state = DeliveryScenario()
        DeliveryProtocol.install(state)
        let (file, connection, client, store) = try setup()

        // Seed a realistic 600-message journal (~250 KB) to verify send/submit never rewrite tasks.json synchronously.
        let nowTs = Date().timeIntervalSince1970
        let padding = String(repeating: "历史对话内容。", count: 25)
        var messages: [[String: Any]] = []
        for idx in 1...300 {
            let runID = "hist-\(idx)"
            messages.append([
                "id": "hu-\(idx)", "seq": idx * 2 - 1, "role": "user",
                "content": "问题 \(idx) \(padding)", "created_at": nowTs - Double(700 - idx), "run_id": runID
            ])
            messages.append([
                "id": "ha-\(idx)", "seq": idx * 2, "role": "assistant",
                "content": "回复 \(idx) \(padding)", "created_at": nowTs - Double(699 - idx), "run_id": runID
            ])
        }
        var doc = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any])
        doc["messages"] = messages
        doc["messageCursor"] = 600
        try JSONSerialization.data(withJSONObject: doc).write(to: file)
        let outboxFile = file.appendingPathExtension("outbox")

        let largeStore = try RemoteTaskStore(file: file, connection: connection, client: client)
        // Complete one-time initial conversation discovery before measuring steady-state send/submit disk I/O.
        await largeStore.refresh()
        largeStore.background()
        let journalWritesBeforeSend = largeStore.journalWriteCount
        largeStore.setDraft("第一句话。第二句话一起发。")

        let clock = ContinuousClock()
        var opID: UUID!
        let enqueueElapsed = try clock.measure {
            opID = try largeStore.enqueue()
        }
        XCTAssertLessThan(enqueueElapsed, .milliseconds(50), "enqueue() must write tiny outbox sidecar instead of encoding multi-MB tasks.json")
        XCTAssertEqual(largeStore.journalWriteCount, journalWritesBeforeSend, "enqueue() must not synchronously rewrite full tasks.json")
        XCTAssertEqual(largeStore.outboxSidecarWriteCount, 1)
        XCTAssertTrue(FileManager.default.fileExists(atPath: outboxFile.path))
        let outboxBytes = try Data(contentsOf: outboxFile).count
        let journalBytes = try Data(contentsOf: file).count
        XCTAssertLessThan(outboxBytes * 20, journalBytes, "Outbox sidecar must remain tiny compared to the full transcript journal")

        // Immediate cold reopen before consolidation recovers the enqueued task and cleared draft.
        let reopenedBeforeWire = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopenedBeforeWire.draft, "")
        XCTAssertEqual(reopenedBeforeWire.tasks.last?.id, opID)
        XCTAssertEqual(reopenedBeforeWire.tasks.last?.input, "第一句话。第二句话一起发。")
        XCTAssertEqual(reopenedBeforeWire.messages.count, 600)

        // Submitting persists firstAttemptAt + admission receipt via the tiny outbox sidecar too.
        await largeStore.refresh(userInitiated: true)
        XCTAssertEqual(largeStore.journalWriteCount, journalWritesBeforeSend)
        XCTAssertGreaterThanOrEqual(largeStore.outboxSidecarWriteCount, 3)

        let reopenedAfterSubmit = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopenedAfterSubmit.tasks.last?.id, opID)
        XCTAssertNotNil(reopenedAfterSubmit.tasks.last?.firstAttemptAt)
        XCTAssertEqual(reopenedAfterSubmit.tasks.last?.run?.runID, "run-one")

        // Consolidating on background() folds outbox into tasks.json and deletes tasks.json.outbox.
        largeStore.background()
        XCTAssertGreaterThan(largeStore.journalWriteCount, journalWritesBeforeSend)
        XCTAssertFalse(FileManager.default.fileExists(atPath: outboxFile.path))
        let reopenedAfterConsolidation = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopenedAfterConsolidation.tasks.last?.id, opID)
        XCTAssertEqual(reopenedAfterConsolidation.tasks.last?.run?.runID, "run-one")
        _ = store
    }

    func testAddAttachmentsAsyncPersistsOffMainActorAndSurvivesReload() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let file = folder.appendingPathComponent("tasks.json")
        let connection = AgentConnection(
            workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
            baseURL: URL(string: "https://agent.test")!
        )
        let client = try AgentClient(baseURL: connection.baseURL, credential: "secret", assistantID: connection.assistantID)
        let store = try RemoteTaskStore(file: file, connection: connection, client: client)

        let payload = Data(repeating: 0xAB, count: 64 * 1024)
        let preview = Data(repeating: 0xCD, count: 4 * 1024)
        let photo1 = AgentAttachment(name: "photo1.jpg", kind: .image, mediaType: "image/jpeg", byteCount: payload.count, data: payload, preview: preview)
        let photo2 = AgentAttachment(name: "photo2.jpg", kind: .image, mediaType: "image/jpeg", byteCount: payload.count, data: payload, preview: preview)

        try await store.addAttachmentsAsync([photo1, photo2])
        XCTAssertEqual(store.draftAttachments.map(\.id), [photo1.id, photo2.id])
        XCTAssertEqual(store.outboxSidecarWriteCount, 1)

        // Cold reopen before consolidation must recover both attachments from tasks.json.outbox.
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopened.draftAttachments.map(\.id), [photo1.id, photo2.id])
        XCTAssertEqual(reopened.draftAttachments.first?.data, payload)
        XCTAssertEqual(reopened.draftAttachments.last?.preview, preview)
    }

    func testNonTransientPrepareSubmissionFailureStopsAutoRetryUntilExplicitCheckAgain() async throws {
        let state = DeliveryScenario()
        DeliveryProtocol.install(state)
        let (file, connection, client, store) = try setup()
        store.setDraft("帮我推进这项待办：[原音](momoagent://source/3833295f-368f-4ded-8da8-d2e6f65a04f2/e1dda964-7f96-4f1c-856b-cb97bc4b23c0)")
        let id = try store.enqueue()
        var preparations = 0
        store.prepareSubmission = { _ in
            preparations += 1
            throw NSError(domain: "SyncError", code: 1, userInfo: [NSLocalizedDescriptionKey: "引用的录音稿已变化，请从转录页重新选择，任务尚未发送。"])
        }
        for _ in 0..<3 { await store.refresh() }
        XCTAssertEqual(preparations, 1, "A non-transient delivery failure must not spin-retry on every foreground poll")
        XCTAssertTrue(store.tasks.first?.deliveryFailed == true)
        XCTAssertTrue(state.submissions.isEmpty)

        // Reopening after a fix/restart must not silently auto-send an already failed task without user retry.
        store.background()
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        reopened.prepareSubmission = { _ in }
        await reopened.refresh()
        XCTAssertTrue(state.submissions.isEmpty, "Failed task must wait for explicit user retry rather than silently sending on refresh")

        await reopened.checkAgain(id: id)
        XCTAssertEqual(state.submissions.count, 1, "Explicit checkAgain must submit the previously failed task")
    }

    func testMultiImageBinaryUploadPersistsEachAssetSHA256Immediately() async throws {
        // 1st upload succeeds, 2nd upload fails on both initial attempt (#2) and immediate retry (#3),
        // then succeeds on explicit retry (#4). Image #1 must only ever be uploaded once.
        let state = DeliveryScenario(
            supportsBinaryAttachmentUpload: true,
            failAttachmentUploadAttempts: [2, 3]
        )
        DeliveryProtocol.install(state)
        let (file, connection, client, store) = try setup()
        let firstBytes = Data(repeating: 0x11, count: 64)
        let secondBytes = Data(repeating: 0x22, count: 96)
        let firstDigest = SHA256.hash(data: firstBytes).map { String(format: "%02x", $0) }.joined()
        let secondDigest = SHA256.hash(data: secondBytes).map { String(format: "%02x", $0) }.joined()
        let firstPhoto = AgentAttachment(name: "one.png", kind: .image, mediaType: "image/png", byteCount: firstBytes.count, data: firstBytes)
        let secondPhoto = AgentAttachment(name: "two.png", kind: .image, mediaType: "image/png", byteCount: secondBytes.count, data: secondBytes)
        try store.addAttachments([firstPhoto, secondPhoto])
        store.setDraft("two screenshots")
        let id = try store.enqueue()
        await store.refresh()

        // After attempt #1 + immediate retry (where image #1 succeeded and image #2 failed twice),
        // image #1 already has assetSHA256 written back and was NOT re-uploaded on immediate retry.
        let afterFailure = try XCTUnwrap(store.tasks.first(where: { $0.id == id })?.attachments)
        XCTAssertEqual(afterFailure.count, 2)
        XCTAssertEqual(afterFailure[0].assetSHA256, firstDigest)
        XCTAssertNil(afterFailure[0].data)
        XCTAssertNil(afterFailure[1].assetSHA256)
        XCTAssertEqual(afterFailure[1].data, secondBytes)
        XCTAssertEqual(
            state.attachmentUploadKeys,
            [firstPhoto.id.uuidString.lowercased(), secondPhoto.id.uuidString.lowercased(), secondPhoto.id.uuidString.lowercased()],
            "Immediate retry must skip image #1 after its assetSHA256 was persisted"
        )

        // Survives process reconstruction and explicit retry only uploads image #2.
        store.background()
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        let restored = try XCTUnwrap(reopened.tasks.first(where: { $0.id == id })?.attachments)
        XCTAssertEqual(restored[0].assetSHA256, firstDigest)
        XCTAssertNil(restored[0].data)
        XCTAssertNil(restored[1].assetSHA256)

        await reopened.checkAgain(id: id)
        XCTAssertEqual(reopened.tasks.first(where: { $0.id == id })?.run?.runID, "run-one")
        let afterRetry = try XCTUnwrap(reopened.tasks.first(where: { $0.id == id })?.attachments)
        XCTAssertEqual(afterRetry[0].assetSHA256, firstDigest)
        XCTAssertEqual(afterRetry[1].assetSHA256, secondDigest)
        XCTAssertEqual(
            state.attachmentUploadKeys,
            [
                firstPhoto.id.uuidString.lowercased(),
                secondPhoto.id.uuidString.lowercased(),
                secondPhoto.id.uuidString.lowercased(),
                secondPhoto.id.uuidString.lowercased()
            ],
            "Image #1 must never be re-uploaded across retries or process restart"
        )
    }
}

private final class DeliveryScenario: @unchecked Sendable {
    var connection: AgentConnection?
    private let lock = NSLock()
    private var recorded: [URLRequest] = []
    private var bodies: [Data] = []
    private var uploadedKeys: [String] = []
    private var session = ""
    private var polls = 0
    let receiptsToLose: Int
    let status: String
    let missingRun: Bool
    let loseFirstStatus: Bool
    let supportsRecordingReferences: Bool
    let rejectsRecordingReference: Bool
    let supportsBinaryAttachmentUpload: Bool
    let failAttachmentUploadAttempts: Set<Int>
    init(receiptsToLose: Int = 0, status: String = "running", missingRun: Bool = false, loseFirstStatus: Bool = false,
         supportsRecordingReferences: Bool = false, rejectsRecordingReference: Bool = false,
         supportsBinaryAttachmentUpload: Bool = false, failAttachmentUploadAttempts: Set<Int> = []) {
        self.receiptsToLose = receiptsToLose; self.status = status; self.missingRun = missingRun
        self.loseFirstStatus = loseFirstStatus
        self.supportsRecordingReferences = supportsRecordingReferences
        self.rejectsRecordingReference = rejectsRecordingReference
        self.supportsBinaryAttachmentUpload = supportsBinaryAttachmentUpload
        self.failAttachmentUploadAttempts = failAttachmentUploadAttempts
    }
    var requests: [URLRequest] { lock.withLock { recorded } }
    var submissions: [Data] { lock.withLock { bodies } }
    var attachmentUploadKeys: [String] { lock.withLock { uploadedKeys } }

    func reply(_ request: URLRequest) throws -> Data {
        try lock.withLock {
            recorded.append(request)
            if request.url!.path == "/momo/v1/conversation" {
                let c = connection!
                session = "momo-main-" + c.assistantID.uuidString.lowercased()
                return try JSONSerialization.data(withJSONObject: ["conversation_id": "fixture", "session_id": session,
                    "assistant_id": c.assistantID.uuidString, "instance_id": c.instanceID.uuidString,
                    "capabilities": [
                        "shared_conversation": true,
                        "server_owned_completion": true,
                        "durable_steering": true,
                        "independent_chat_while_waiting": false,
                        "system_push": false,
                        "recording_references": supportsRecordingReferences,
                        "binary_attachment_upload": supportsBinaryAttachmentUpload
                    ]])
            }
            if request.httpMethod == "POST", request.url!.path == "/momo/v1/conversation/attachments" {
                var body = request.httpBody ?? Data()
                if body.isEmpty, let stream = request.httpBodyStream {
                    stream.open(); defer { stream.close() }
                    var buffer = [UInt8](repeating: 0, count: 1024)
                    while stream.hasBytesAvailable {
                        let count = stream.read(&buffer, maxLength: buffer.count)
                        if count <= 0 { break }; body.append(buffer, count: count)
                    }
                }
                let key = request.value(forHTTPHeaderField: "Idempotency-Key") ?? ""
                uploadedKeys.append(key)
                if failAttachmentUploadAttempts.contains(uploadedKeys.count) {
                    throw URLError(.networkConnectionLost)
                }
                let digest = SHA256.hash(data: body).map { String(format: "%02x", $0) }.joined()
                let mediaType = request.value(forHTTPHeaderField: "Content-Type") ?? "application/octet-stream"
                return try JSONSerialization.data(withJSONObject: [
                    "asset_sha256": digest,
                    "byte_count": body.count,
                    "media_type": mediaType
                ])
            }
            if request.httpMethod == "GET", request.url!.path == "/momo/v1/conversation/messages" { return Data(#"{"data":[],"next_cursor":0,"has_more":false}"#.utf8) }
            if request.url!.path == "/momo/v1/conversation/runs" { return Data(#"{"data":[]}"#.utf8) }
            if request.url!.path.hasSuffix("/capabilities") {
                return Data(#"{"features":{"run_submission":true,"runs_idempotency":{"supported":true,"durable":true,"retention_seconds":86400}}}"#.utf8)
            }
            if request.httpMethod == "POST" {
                let stream = request.httpBodyStream!
                stream.open(); defer { stream.close() }
                var body = Data(), buffer = [UInt8](repeating: 0, count: 1024)
                while stream.hasBytesAvailable {
                    let count = stream.read(&buffer, maxLength: buffer.count)
                    if count <= 0 { break }; body.append(buffer, count: count)
                }
                bodies.append(body)
                if rejectsRecordingReference {
                    return Data(#"{"error":{"code":"recording_reference_changed","message":"recording_reference_changed"}}"#.utf8)
                }
                if bodies.count <= receiptsToLose { throw URLError(.timedOut) }
                return try JSONSerialization.data(withJSONObject: ["run_id": "run-one", "status": "started"])
            }
            polls += 1
            if loseFirstStatus && polls == 1 { throw URLError(.badURL) }
            return try JSONSerialization.data(withJSONObject: ["run_id": "run-one", "session_id": session,
                                                               "status": status == "unknown" ? "unknown" : polls == 1 ? "running" : "completed", "output": "actual-result"])
        }
    }
}

private final class DeliveryProtocol: URLProtocol, @unchecked Sendable {
    private static let lock = NSLock()
    nonisolated(unsafe) private static var scenario: DeliveryScenario?
    static func install(_ value: DeliveryScenario) { lock.withLock { scenario = value } }
    static func configure(_ connection: AgentConnection) { lock.withLock { scenario?.connection = connection } }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        do {
            let state = Self.lock.withLock { Self.scenario! }
            let data = try state.reply(request)
            var status = 200
            if state.missingRun && request.httpMethod == "GET" && request.url!.path.contains("/runs/") { status = 404 }
            if state.rejectsRecordingReference && request.httpMethod == "POST" { status = 409 }
            client?.urlProtocol(self, didReceive: HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data); client?.urlProtocolDidFinishLoading(self)
        } catch { client?.urlProtocol(self, didFailWithError: error) }
    }
    override func stopLoading() {}
}
