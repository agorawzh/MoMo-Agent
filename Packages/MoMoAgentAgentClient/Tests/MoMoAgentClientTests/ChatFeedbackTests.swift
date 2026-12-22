import Foundation
import XCTest
@testable import MoMoAgentClient

@MainActor
final class ChatFeedbackTests: XCTestCase {
    private func makeStore(_ wire: FeedbackTestWire) async throws -> (RemoteTaskStore, URL, AgentClient, AgentConnection) {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        addTeardownBlock { try? FileManager.default.removeItem(at: folder) }
        let connection = AgentConnection(
            workspaceID: UUID(),
            assistantID: UUID(),
            instanceID: UUID(),
            baseURL: URL(string: "https://feedback.invalid")!
        )
        await wire.configure(connection)
        let client = try AgentClient(
            baseURL: connection.baseURL,
            credential: "fixture-token",
            assistantID: connection.assistantID,
            transport: wire
        )
        let file = folder.appendingPathComponent("journal.json")
        return (try RemoteTaskStore(file: file, connection: connection, client: client), file, client, connection)
    }

    func testBackwardCompatibleDecodingWithoutFeedbackFields() throws {
        let legacySnapshotJSON = """
        {
          "conversation_id": "conv-1",
          "cursor": 5,
          "messages": {
            "data": [
              {"id": "assistant-1", "seq": 1, "role": "assistant", "content": "你好", "created_at": 1700000000}
            ],
            "next_cursor": 1,
            "has_more": false
          },
          "runs": [],
          "background_work": [],
          "message_states": {}
        }
        """
        let snapshot = try JSONDecoder().decode(ConversationSnapshot.self, from: Data(legacySnapshotJSON.utf8))
        XCTAssertNil(snapshot.messageFeedback)
        XCTAssertNil(snapshot.choiceStates)
        XCTAssertNil(snapshot.messages.messageFeedback)
        XCTAssertNil(snapshot.messages.choiceStates)
        XCTAssertEqual(snapshot.messages.data.count, 1)
    }

    func testSnapshotPersistencePaginationAndOptimisticFeedbackWithRollback() async throws {
        let wire = FeedbackTestWire()
        let (store, file, client, connection) = try await makeStore(wire)
        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-20", "seq": 20, "role": "assistant", "content": "最新建议", "created_at": 1734169200.0]
            ],
            hasMore: true,
            messageFeedback: ["assistant-20": "thumbs_up"],
            choiceStates: [
                "assistant-20:card-0": [
                    "message_id": "assistant-20",
                    "card_key": "card-0",
                    "card_id": "",
                    "card_kind": "decision",
                    "card_topic": "calendar",
                    "card_title": "加进日历",
                    "disposition": "decline",
                    "status": "declined",
                    "selected_option_ids": [],
                    "selected_labels": ["不推进"],
                    "unselected_labels": [],
                    "reason": "临时改期",
                    "updated_at": 1734169205.0
                ]
            ]
        )
        await wire.seedOlderPage(
            messages: [
                ["id": "assistant-10", "seq": 10, "role": "assistant", "content": "历史消息", "created_at": 1734169000.0]
            ],
            messageFeedback: ["assistant-10": "thumbs_up"],
            choiceStates: [
                "assistant-10:card-0": [
                    "message_id": "assistant-10",
                    "card_key": "card-0",
                    "card_kind": "choice",
                    "disposition": "proceed",
                    "status": "submitted",
                    "selected_labels": ["确认保留"]
                ]
            ]
        )

        await store.catchUpInbox()
        XCTAssertEqual(store.messageFeedback["assistant-20"], "thumbs_up")
        XCTAssertEqual(store.choiceStates["assistant-20:card-0"]?.reason, "临时改期")
        XCTAssertTrue(store.hasOlderMessages)

        // Load older page and verify embedded historical feedback merges in.
        let loaded = await store.loadOlderPage()
        XCTAssertTrue(loaded)
        XCTAssertEqual(store.messageFeedback["assistant-10"], "thumbs_up")
        XCTAssertEqual(store.choiceStates["assistant-10:card-0"]?.status, "submitted")

        // Verify hot-tail persistence restores snapshot feedback across restart.
        store.background()
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        XCTAssertEqual(reopened.messageFeedback["assistant-20"], "thumbs_up")
        XCTAssertEqual(reopened.choiceStates["assistant-20:card-0"]?.status, "declined")

        // Clear thumbs-up succeeds with Idempotency-Key matching operation_id.
        let opClear = UUID()
        let cleared = await reopened.setMessageFeedback(messageID: "assistant-20", reaction: nil, operationID: opClear)
        XCTAssertTrue(cleared)
        XCTAssertNil(reopened.messageFeedback["assistant-20"])
        let lastFeedbackReq = await wire.lastRequest(matching: "/momo/v1/conversation/feedback", method: "POST")
        XCTAssertEqual(lastFeedbackReq?.value(forHTTPHeaderField: "Idempotency-Key"), opClear.uuidString.lowercased())

        // Rollback on failure restores previous state.
        await wire.setFailNextFeedback(true)
        let failedSet = await reopened.setMessageFeedback(messageID: "assistant-20", reaction: "thumbs_up")
        XCTAssertFalse(failedSet)
        XCTAssertNil(reopened.messageFeedback["assistant-20"], "Failed feedback mutation must roll back optimistic value")
    }

    func testChoiceProceedMergesRunWithoutDuplicatePostAndDeclineUpdatesReason() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)
        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-30", "seq": 30, "role": "assistant", "content": "两个选择", "created_at": 1734169300.0]
            ],
            hasMore: false
        )
        await store.catchUpInbox()

        // 1. Proceed returns run and seamlessly merges into sharedRuns without posting /conversation/messages.
        let proceedOp = UUID()
        let proceedResponse = await store.respondToChoice(
            ChatChoiceDecisionRequest(
                messageID: "assistant-30",
                cardKey: "prop_cal",
                cardID: "prop_cal",
                cardKind: "decision",
                cardTopic: "calendar",
                cardTitle: "加入日历",
                disposition: "proceed",
                selectedOptionIDs: ["proceed"],
                selectedLabels: ["推进"],
                replyText: "把联调加入日历",
                sendReply: true,
                updateReason: false
            ),
            operationID: proceedOp
        )
        XCTAssertEqual(proceedResponse?.choiceState?.status, "submitted")
        XCTAssertEqual(proceedResponse?.run?.runID, "run_momo_choice_1")
        XCTAssertEqual(store.choiceStates["assistant-30:prop_cal"]?.status, "submitted")
        XCTAssertTrue(store.sharedRuns.contains(where: { $0.runID == "run_momo_choice_1" && $0.status == "queued" }))
        let messagePostCount = await wire.countRequests(matching: "/momo/v1/conversation/messages", method: "POST")
        XCTAssertEqual(messagePostCount, 0, "Proceed must never fire a duplicate /conversation/messages POST")
        let choiceReq = await wire.lastRequest(matching: "/momo/v1/conversation/choices/respond", method: "POST")
        XCTAssertEqual(choiceReq?.value(forHTTPHeaderField: "Idempotency-Key"), proceedOp.uuidString.lowercased())

        // 2. Decline + post-decline reason update without triggering chat reply.
        let declineResponse = await store.respondToChoice(
            ChatChoiceDecisionRequest(
                messageID: "assistant-30",
                cardKey: "card-1",
                cardKind: "choice",
                cardTitle: "怎么处理待办",
                disposition: "decline",
                selectedLabels: ["先不用"],
                unselectedLabels: ["保留", "完成"],
                sendReply: false,
                updateReason: false
            )
        )
        XCTAssertEqual(declineResponse?.choiceState?.status, "declined")
        XCTAssertNil(declineResponse?.run)
        XCTAssertEqual(store.choiceStates["assistant-30:card-1"]?.reason, "")

        let reasonResponse = await store.respondToChoice(
            ChatChoiceDecisionRequest(
                messageID: "assistant-30",
                cardKey: "card-1",
                cardKind: "choice",
                cardTitle: "怎么处理待办",
                disposition: "decline",
                reason: "我自己改时间",
                sendReply: false,
                updateReason: true
            )
        )
        XCTAssertEqual(reasonResponse?.choiceState?.reason, "我自己改时间")
        XCTAssertEqual(store.choiceStates["assistant-30:card-1"]?.reason, "我自己改时间")

        // 3. Failure rolls back optimistic choice state.
        await wire.setFailNextChoice(true)
        let failedChoice = await store.respondToChoice(
            ChatChoiceDecisionRequest(
                messageID: "assistant-30",
                cardKey: "card-2",
                cardKind: "decision",
                cardTitle: "失败回滚测试",
                disposition: "decline"
            )
        )
        XCTAssertNil(failedChoice)
        XCTAssertNil(store.choiceStates["assistant-30:card-2"])
    }

    func testResourceChangedChatFeedbackTriggersIncrementalSyncAndClearsRemovedIDs() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)
        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-1", "seq": 1, "role": "assistant", "content": "第一条", "created_at": 1734169000.0],
                ["id": "assistant-2", "seq": 2, "role": "assistant", "content": "第二条", "created_at": 1734169010.0]
            ],
            hasMore: false,
            messageFeedback: ["assistant-1": "thumbs_up"]
        )
        await wire.setIncrementalFeedback(
            messageFeedback: ["assistant-2": "thumbs_up"],
            clearedMessageIDs: ["assistant-1"],
            choiceStates: [
                "assistant-2:card-0": [
                    "message_id": "assistant-2",
                    "card_key": "card-0",
                    "card_kind": "decision",
                    "disposition": "decline",
                    "status": "declined",
                    "reason": "跨端同步原因",
                    "updated_at": 1734169500.0
                ]
            ],
            serverTs: 1734169500.25
        )
        await wire.enqueueDomainEvent(resource: "chat_feedback")

        var invalidated: [ConversationDomainResource] = []
        store.onResourceInvalidated = { invalidated.append($0) }

        store.foreground()
        for _ in 0..<100 {
            if store.feedbackServerTs == 1734169500.25 && store.messageFeedback["assistant-1"] == nil {
                break
            }
            try await Task.sleep(for: .milliseconds(20))
        }
        store.background()

        XCTAssertTrue(invalidated.contains(.chatFeedback))
        XCTAssertNil(store.messageFeedback["assistant-1"], "cleared_message_ids must remove stale local reactions")
        XCTAssertEqual(store.messageFeedback["assistant-2"], "thumbs_up")
        XCTAssertEqual(store.choiceStates["assistant-2:card-0"]?.reason, "跨端同步原因")
        XCTAssertEqual(store.feedbackServerTs, 1734169500.25)

        // Second incremental sync passes full-precision %.9f after_ts query param.
        await store.refreshConversationFeedbackIncremental()
        let feedbackGet = await wire.lastRequest(matching: "/momo/v1/conversation/feedback", method: "GET")
        XCTAssertTrue(feedbackGet?.url?.query?.contains("after_ts=1734169500.250000000") == true)
    }

    func testLearnedPreferencesEndpointsEnforceStrictBodyAndIdempotencyKey() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)

        let list = try await store.fetchLearnedPreferences()
        XCTAssertEqual(list.pendingProposals.count, 1)
        XCTAssertEqual(list.items.count, 1)
        XCTAssertEqual(list.counts.pending, 1)

        let opDecide = UUID()
        let decided = try await store.decideLearnedPreferenceProposal(proposalID: "prop_1", action: "approve", operationID: opDecide)
        XCTAssertTrue(decided.ok)
        XCTAssertEqual(decided.item?.status, "active")
        let decideReq = await wire.lastRequest(matching: "/momo/v1/memories/learned-preferences/decide", method: "POST")
        XCTAssertEqual(decideReq?.value(forHTTPHeaderField: "Idempotency-Key"), opDecide.uuidString.lowercased())
        let decideKeys = Set((try JSONSerialization.jsonObject(with: decideReq?.httpBody ?? Data()) as? [String: Any] ?? [:]).keys)
        XCTAssertEqual(decideKeys, ["proposal_id", "action"])

        let opEdit = UUID()
        let edited = try await store.editLearnedPreference(ruleID: "rule_1", ruleText: "22:00 后不再主动推送复盘", operationID: opEdit)
        XCTAssertTrue(edited.ok)
        XCTAssertEqual(edited.item?.userEdited, true)
        let editReq = await wire.lastRequest(matching: "/momo/v1/memories/learned-preferences/edit", method: "POST")
        XCTAssertEqual(editReq?.value(forHTTPHeaderField: "Idempotency-Key"), opEdit.uuidString.lowercased())
        let editKeys = Set((try JSONSerialization.jsonObject(with: editReq?.httpBody ?? Data()) as? [String: Any] ?? [:]).keys)
        XCTAssertEqual(editKeys, ["rule_id", "rule_text"])

        let opRevoke = UUID()
        let revoked = try await store.revokeLearnedPreference(ruleID: "rule_1", restore: false, operationID: opRevoke)
        XCTAssertTrue(revoked.ok)
        XCTAssertFalse(revoked.restored)
        let revokeReq = await wire.lastRequest(matching: "/momo/v1/memories/learned-preferences/revoke", method: "POST")
        XCTAssertEqual(revokeReq?.value(forHTTPHeaderField: "Idempotency-Key"), opRevoke.uuidString.lowercased())
        let revokeKeys = Set((try JSONSerialization.jsonObject(with: revokeReq?.httpBody ?? Data()) as? [String: Any] ?? [:]).keys)
        XCTAssertEqual(revokeKeys, ["rule_id", "restore"])

        let restored = try await store.revokeLearnedPreference(ruleID: "rule_1", restore: true)
        XCTAssertTrue(restored.restored)
    }

    func testLegacyServerWithoutChatFeedbackCapabilityDowngradesChoiceToQuickReplyAndIgnoresThumbsUp() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)
        defer { store.background() }

        await wire.setSupportsChatFeedback(false)
        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-legacy", "seq": 1, "role": "assistant", "content": "要推进吗？", "created_at": 1734169200.0]
            ],
            hasMore: false
        )

        await store.catchUpInbox()
        XCTAssertFalse(store.supportsChatFeedback)

        // Thumbs-up on old server without chat_feedback capability must NOT hit 404 endpoint.
        let epochBeforeThumb = store.feedbackSyncEpoch
        let liked = await store.setMessageFeedback(messageID: "assistant-legacy", reaction: "thumbs_up")
        XCTAssertFalse(liked)
        XCTAssertGreaterThan(store.feedbackSyncEpoch, epochBeforeThumb)
        let fbPosts = await wire.countRequests(matching: "/momo/v1/conversation/feedback", method: "POST")
        XCTAssertEqual(fbPosts, 0)

        // Choice proceed on old server seamlessly downgrades to quickReply (/messages) instead of 404 rollback!
        let resp = await store.respondToChoice(
            ChatChoiceDecisionRequest(
                messageID: "assistant-legacy",
                cardKey: "card-0",
                cardKind: "decision",
                cardTitle: "同步日程",
                disposition: "proceed",
                selectedOptionIDs: ["proceed"],
                selectedLabels: ["推进"],
                replyText: "请把明天 17:00 评审同步进日历",
                sendReply: true
            )
        )
        XCTAssertNotNil(resp)
        XCTAssertEqual(store.choiceStates["assistant-legacy:card-0"]?.status, "submitted")
        let choicePosts = await wire.countRequests(matching: "/momo/v1/conversation/choices/respond", method: "POST")
        XCTAssertEqual(choicePosts, 0)

        // Verify the downgraded quickReply entered outbox/messages delivery.
        let deadline = Date().addingTimeInterval(2.0)
        while Date() < deadline {
            if await wire.countRequests(matching: "/momo/v1/conversation/messages", method: "POST") >= 1 { break }
            try? await Task.sleep(for: .milliseconds(25))
        }
        let msgPosts = await wire.countRequests(matching: "/momo/v1/conversation/messages", method: "POST")
        XCTAssertEqual(msgPosts, 1)
    }

    func testSnapshotFeedbackServerTsInitializesIncrementalCursorAndTracksSyncEpoch() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)
        defer { store.background() }

        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-ts", "seq": 1, "role": "assistant", "content": "已处理", "created_at": 1734169200.0]
            ],
            hasMore: false,
            feedbackServerTs: 1734169450.25
        )
        await store.catchUpInbox()
        XCTAssertEqual(store.feedbackServerTs, 1734169450.25)

        // Trigger incremental feedback refresh -> request must pass after_ts initialized from snapshot!
        await wire.setIncrementalFeedback(
            messageFeedback: ["assistant-ts": "thumbs_up"],
            clearedMessageIDs: [],
            choiceStates: [:],
            serverTs: 1734169600.5
        )
        await store.refreshConversationFeedbackIncremental()
        let req = await wire.lastRequest(matching: "/momo/v1/conversation/feedback", method: "GET")
        XCTAssertTrue(req?.url?.query?.contains("after_ts=1734169450.25") == true)
        XCTAssertEqual(store.feedbackServerTs, 1734169600.5)

        // Verify feedbackSyncEpoch increments on both confirmation and failure rollback (P2-1).
        let e0 = store.feedbackSyncEpoch
        let ok = await store.setMessageFeedback(messageID: "assistant-ts", reaction: nil)
        XCTAssertTrue(ok)
        let e1 = store.feedbackSyncEpoch
        XCTAssertGreaterThan(e1, e0)

        await wire.setFailNextFeedback(true)
        let failed = await store.setMessageFeedback(messageID: "assistant-ts", reaction: "thumbs_up")
        XCTAssertFalse(failed)
        XCTAssertGreaterThan(store.feedbackSyncEpoch, e1)
        XCTAssertNil(store.messageFeedback["assistant-ts"])
    }

    func testColdReopenPersistsFeedbackServerTsAndCatchesUpClearsOutsideSnapshotWindow() async throws {
        let wire = FeedbackTestWire()
        let (store, file, client, connection) = try await makeStore(wire)

        // Initial session loads two messages; msg-1 (seq 1) has thumbs_up and server watermark 1734169500.0.
        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-old-1", "seq": 1, "role": "assistant", "content": "旧消息", "created_at": 1734169100.0],
                ["id": "assistant-new-2", "seq": 2, "role": "assistant", "content": "较新消息", "created_at": 1734169200.0]
            ],
            hasMore: false,
            messageFeedback: ["assistant-old-1": "thumbs_up"],
            feedbackServerTs: 1734169500.0
        )
        await store.catchUpInbox()
        XCTAssertEqual(store.messageFeedback["assistant-old-1"], "thumbs_up")
        XCTAssertEqual(store.feedbackServerTs, 1734169500.0)
        store.background()

        // Cold reopen restores persisted feedbackServerTs alongside retained messages & feedback.
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        defer { reopened.background() }
        XCTAssertEqual(reopened.feedbackServerTs, 1734169500.0)
        XCTAssertEqual(reopened.messageFeedback["assistant-old-1"], "thumbs_up")

        // While offline, another device cleared thumbs_up on assistant-old-1 (outside the latest snapshot window).
        // Server snapshot returns only seq 2..3 (bridges seq 1..2 locally) with advanced feedbackServerTs 1734169700.0.
        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-new-2", "seq": 2, "role": "assistant", "content": "较新消息", "created_at": 1734169200.0],
                ["id": "assistant-new-3", "seq": 3, "role": "assistant", "content": "最新消息", "created_at": 1734169300.0]
            ],
            hasMore: true,
            messageFeedback: [:],
            feedbackServerTs: 1734169700.0
        )
        await wire.setIncrementalFeedback(
            messageFeedback: [:],
            clearedMessageIDs: ["assistant-old-1"],
            choiceStates: [:],
            serverTs: 1734169700.0
        )
        _ = try await reopened.refreshInboxInBackground()

        // Delta catch-up must query after_ts=1734169500 and clear stale feedback on retained assistant-old-1.
        let deadline = Date().addingTimeInterval(2.0)
        while Date() < deadline {
            if reopened.messageFeedback["assistant-old-1"] == nil && reopened.feedbackServerTs == 1734169700.0 {
                break
            }
            try? await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertNil(reopened.messageFeedback["assistant-old-1"])
        XCTAssertEqual(reopened.feedbackServerTs, 1734169700.0)
        let req = await wire.lastRequest(matching: "/momo/v1/conversation/feedback", method: "GET")
        XCTAssertTrue(req?.url?.query?.contains("after_ts=1734169500") == true)
    }

    func testZeroWatermarkSkipsEmptyReopenPollAndCatchesUpWhenFirstFeedbackArrives() async throws {
        let wire = FeedbackTestWire()
        let (store, file, client, connection) = try await makeStore(wire)

        // Initial session with zero feedback anywhere on server -> feedbackServerTs == 0.0.
        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-old-z1", "seq": 1, "role": "assistant", "content": "旧消息", "created_at": 1734169100.0],
                ["id": "assistant-new-z2", "seq": 2, "role": "assistant", "content": "较新消息", "created_at": 1734169200.0]
            ],
            hasMore: false,
            messageFeedback: [:],
            feedbackServerTs: 0.0
        )
        await store.catchUpInbox()
        XCTAssertEqual(store.feedbackServerTs, 0.0)
        store.background()

        // Cold reopen with retained message outside snapshot window, server still has zero feedback (0.0).
        let reopened = try RemoteTaskStore(file: file, connection: connection, client: client)
        defer { reopened.background() }
        XCTAssertEqual(reopened.feedbackServerTs, 0.0)

        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-new-z2", "seq": 2, "role": "assistant", "content": "较新消息", "created_at": 1734169200.0],
                ["id": "assistant-new-z3", "seq": 3, "role": "assistant", "content": "最新消息", "created_at": 1734169300.0]
            ],
            hasMore: true,
            messageFeedback: [:],
            feedbackServerTs: 0.0
        )
        _ = try await reopened.refreshInboxInBackground()
        try? await Task.sleep(for: .milliseconds(80))
        let zeroPollCount = await wire.countRequests(matching: "/momo/v1/conversation/feedback", method: "GET")
        XCTAssertEqual(zeroPollCount, 0, "Zero-feedback cold reopen must not trigger wasted empty /feedback poll")

        // Now another device reacts to retained assistant-old-z1 -> watermark advances from 0.0 to 1734169800.0.
        await wire.seedSnapshot(
            messages: [
                ["id": "assistant-new-z2", "seq": 2, "role": "assistant", "content": "较新消息", "created_at": 1734169200.0],
                ["id": "assistant-new-z3", "seq": 3, "role": "assistant", "content": "最新消息", "created_at": 1734169300.0]
            ],
            hasMore: true,
            messageFeedback: [:],
            feedbackServerTs: 1734169800.0
        )
        await wire.setIncrementalFeedback(
            messageFeedback: ["assistant-old-z1": "thumbs_up"],
            clearedMessageIDs: [],
            choiceStates: [:],
            serverTs: 1734169800.0
        )
        _ = try await reopened.refreshInboxInBackground()

        let deadline = Date().addingTimeInterval(2.0)
        while Date() < deadline {
            if reopened.messageFeedback["assistant-old-z1"] == "thumbs_up" && reopened.feedbackServerTs == 1734169800.0 {
                break
            }
            try? await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertEqual(reopened.messageFeedback["assistant-old-z1"], "thumbs_up")
        XCTAssertEqual(reopened.feedbackServerTs, 1734169800.0)
    }

    func testFiveMoMoReactionsSwitchClearRejectInvalidAndIncrementalSync() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)
        await wire.seedSnapshot(
            messages: [[
                "id": "assistant-rx-1",
                "seq": 1,
                "role": "assistant",
                "content": "帮你核对好了露营清单",
                "created_at": 1734169100.0
            ]],
            hasMore: false,
            messageFeedback: ["assistant-rx-1": "thumbs_up"],
            feedbackServerTs: 1734169100.0
        )

        _ = try await store.refreshInboxInBackground()
        XCTAssertEqual(store.messageFeedback["assistant-rx-1"], "thumbs_up")

        // Switch through all 5 MoMo reactions cleanly.
        for reaction in ["heart", "thumbs_down", "spark", "smile", "thumbs_up"] {
            let ok = await store.setMessageFeedback(messageID: "assistant-rx-1", reaction: reaction)
            XCTAssertTrue(ok, "Expected reaction \(reaction) to succeed")
            XCTAssertEqual(store.messageFeedback["assistant-rx-1"], reaction)
        }

        // Unsupported reaction string is rejected without mutating stored reaction.
        let invalidOk = await store.setMessageFeedback(messageID: "assistant-rx-1", reaction: "fire")
        XCTAssertFalse(invalidOk)
        XCTAssertEqual(store.messageFeedback["assistant-rx-1"], "thumbs_up")

        // Rollback restores previous non-thumbs_up reaction (e.g. heart) on HTTP failure.
        let setHeartOk = await store.setMessageFeedback(messageID: "assistant-rx-1", reaction: "heart")
        XCTAssertTrue(setHeartOk)
        await wire.setFailNextFeedback(true)
        let failedSwitch = await store.setMessageFeedback(messageID: "assistant-rx-1", reaction: "spark")
        XCTAssertFalse(failedSwitch)
        XCTAssertEqual(store.messageFeedback["assistant-rx-1"], "heart")

        // Incremental sync updates to new reaction (smile) and then clears it.
        await wire.setIncrementalFeedback(
            messageFeedback: ["assistant-rx-1": "smile"],
            clearedMessageIDs: [],
            choiceStates: [:],
            serverTs: 1734169600.0
        )
        await store.refreshConversationFeedbackIncremental()
        XCTAssertEqual(store.messageFeedback["assistant-rx-1"], "smile")

        // Clear reaction explicitly.
        let clearOk = await store.setMessageFeedback(messageID: "assistant-rx-1", reaction: nil)
        XCTAssertTrue(clearOk)
        XCTAssertNil(store.messageFeedback["assistant-rx-1"])
    }

    func testB2AfterTsPreservesNextUpPrecisionAndInitialPaginationHasZeroDropsOrEmptyPages() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)
        let t1 = 1765825383.1234567
        let t2 = t1.nextUp
        XCTAssertGreaterThan(t2, t1)

        // Queue two chronological pages for initial after_ts == nil catch-up (> limit).
        await wire.enqueueIncrementalFeedbackPage(
            messageFeedback: ["asst-p1": "thumbs_up"],
            clearedMessageIDs: [],
            choiceStates: [:],
            serverTs: t1,
            hasMore: true
        )
        await wire.enqueueIncrementalFeedbackPage(
            messageFeedback: ["asst-p2": "heart"],
            clearedMessageIDs: [],
            choiceStates: [:],
            serverTs: t2,
            hasMore: false
        )

        await store.refreshConversationFeedbackIncremental()
        XCTAssertEqual(store.messageFeedback["asst-p1"], "thumbs_up")
        XCTAssertEqual(store.messageFeedback["asst-p2"], "heart")
        XCTAssertEqual(store.feedbackServerTs, t2)

        let getReqs = await wire.allRequests(matching: "/momo/v1/conversation/feedback", method: "GET")
        XCTAssertEqual(getReqs.count, 2, "Must complete in exactly 2 pages with zero trailing empty RTT")
        XCTAssertNil(getReqs[0].url?.query, "Initial fetch must omit after_ts")
        let q1 = getReqs[1].url?.query ?? ""
        XCTAssertTrue(q1.hasPrefix("after_ts="))
        let val1 = String(q1.dropFirst("after_ts=".count))
        XCTAssertNotNil(val1.range(of: #"^\d+(?:\.\d+)?$"#, options: .regularExpression))
        XCTAssertEqual(Double(val1), t1, "Serialized after_ts must round-trip IEEE-754 t1 without precision loss")

        // Next sync at t2 = nextUp(t1) must serialize a strictly distinct full-precision value.
        await wire.enqueueIncrementalFeedbackPage(
            messageFeedback: [:],
            clearedMessageIDs: [],
            choiceStates: [:],
            serverTs: t2,
            hasMore: false
        )
        await store.refreshConversationFeedbackIncremental()
        let q2 = await wire.lastRequest(matching: "/momo/v1/conversation/feedback", method: "GET")?.url?.query ?? ""
        let val2 = String(q2.dropFirst("after_ts=".count))
        XCTAssertEqual(Double(val2), t2)
        XCTAssertNotEqual(val1, val2, "t1 and nextUp(t1) must never collide under cursor formatting")
    }

    func testB3DomainNotFound404DoesNotDowngradeChoiceToQuickReplyWhileLegacy404Does() async throws {
        // 1. Structured domain 404 (Message not found) before capability discovery must roll back, NOT quick-reply.
        let wireDomain = FeedbackTestWire()
        let (storeDomain, _, _, _) = try await makeStore(wireDomain)
        await wireDomain.setNextChoice404Mode(.structuredDomainNotFound)
        let req = ChatChoiceDecisionRequest(
            messageID: "missing-msg-1",
            cardKey: "card-0",
            cardKind: "decision",
            disposition: "proceed",
            selectedLabels: ["推进"],
            replyText: "帮我推进日程同步",
            sendReply: true
        )
        let domainRes = await storeDomain.respondToChoice(req)
        XCTAssertNil(domainRes)
        XCTAssertNil(storeDomain.choiceStates["missing-msg-1:card-0"])
        let domainMsgPosts = await wireDomain.countRequests(matching: "/momo/v1/conversation/messages", method: "POST")
        XCTAssertEqual(domainMsgPosts, 0, "Structured domain 404 must NEVER downgrade to quickReply")

        // 2. Unstructured legacy route-missing 404 before capability discovery still downgrades cleanly.
        let wireLegacy = FeedbackTestWire()
        let (storeLegacy, _, _, _) = try await makeStore(wireLegacy)
        await wireLegacy.setSupportsChatFeedback(false)
        await wireLegacy.setNextChoice404Mode(.unstructuredLegacyRoute)
        let legacyRes = await storeLegacy.respondToChoice(req)
        XCTAssertEqual(legacyRes?.ok, true)
        XCTAssertEqual(storeLegacy.choiceStates["missing-msg-1:card-0"]?.status, "submitted")
        let deadline = Date().addingTimeInterval(2.0)
        while Date() < deadline {
            if await wireLegacy.countRequests(matching: "/momo/v1/conversation/messages", method: "POST") >= 1 { break }
            try? await Task.sleep(for: .milliseconds(25))
        }
        let legacyMsgPosts = await wireLegacy.countRequests(matching: "/momo/v1/conversation/messages", method: "POST")
        XCTAssertEqual(legacyMsgPosts, 1, "Unstructured legacy 404 before capability check must still downgrade to quickReply")

        // 3. After capability discovery confirms chat_feedback=true, even an unstructured 404 must NOT downgrade.
        let wireConfirmed = FeedbackTestWire()
        let (storeConfirmed, _, _, _) = try await makeStore(wireConfirmed)
        await wireConfirmed.setSupportsChatFeedback(true)
        await storeConfirmed.catchUpInbox()
        XCTAssertTrue(storeConfirmed.supportsChatFeedback)
        await wireConfirmed.setNextChoice404Mode(.unstructuredLegacyRoute)
        let confirmedRes = await storeConfirmed.respondToChoice(req)
        XCTAssertNil(confirmedRes)
        XCTAssertNil(storeConfirmed.choiceStates["missing-msg-1:card-0"])
        let confirmedMsgPosts = await wireConfirmed.countRequests(matching: "/momo/v1/conversation/messages", method: "POST")
        XCTAssertEqual(confirmedMsgPosts, 0, "Once chat_feedback capability is confirmed, 404 must not downgrade to quickReply")
    }

    func testB6LearnedPreferencesThrottlingAndInvalidationDecoupledFromChatFeedback() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)
        await wire.seedSnapshot(
            messages: [["id": "assistant-1", "seq": 1, "role": "assistant", "content": "你好", "created_at": 1734169000.0]],
            hasMore: false
        )

        // First fetch hits wire; repeated fetch within minimumInterval returns cached value (0 extra RTTs).
        _ = try await store.fetchLearnedPreferences(minimumInterval: 30)
        _ = try await store.fetchLearnedPreferences(minimumInterval: 30)
        var prefCount = await wire.countRequests(matching: "/momo/v1/memories/learned-preferences", method: "GET")
        XCTAssertEqual(prefCount, 1)

        // SSE resource.changed("chat_feedback") must NOT invalidate learnedPreferences cache.
        await wire.enqueueDomainEvent(resource: "chat_feedback")
        store.foreground()
        for _ in 0..<60 {
            if await wire.countRequests(matching: "/momo/v1/conversation/feedback", method: "GET") >= 1 { break }
            try await Task.sleep(for: .milliseconds(20))
        }
        store.background()
        _ = try await store.fetchLearnedPreferences(minimumInterval: 30)
        prefCount = await wire.countRequests(matching: "/momo/v1/memories/learned-preferences", method: "GET")
        XCTAssertEqual(prefCount, 1, "chat_feedback SSE must never bust learned-preferences cache")

        // SSE resource.changed("memories") DOES invalidate cache so next fetch refreshes immediately.
        var invalidated: [ConversationDomainResource] = []
        store.onResourceInvalidated = { invalidated.append($0) }
        await wire.enqueueDomainEvent(resource: "memories")
        store.foreground()
        for _ in 0..<60 {
            if invalidated.contains(.memories) { break }
            try await Task.sleep(for: .milliseconds(20))
        }
        store.background()
        _ = try await store.fetchLearnedPreferences(minimumInterval: 30)
        prefCount = await wire.countRequests(matching: "/momo/v1/memories/learned-preferences", method: "GET")
        XCTAssertEqual(prefCount, 2, "memories SSE must invalidate learned-preferences cache")

        // Explicit edit mutation also invalidates cache.
        _ = try await store.editLearnedPreference(ruleID: "rule_1", ruleText: "简洁回复")
        _ = try await store.fetchLearnedPreferences(minimumInterval: 30)
        prefCount = await wire.countRequests(matching: "/momo/v1/memories/learned-preferences", method: "GET")
        XCTAssertEqual(prefCount, 3)
    }

    func testP3LearnedPreferencesGenerationPreventsStaleFetchFromPoisoningOrOverwritingCache() async throws {
        let wire = FeedbackTestWire()
        let (store, _, _, _) = try await makeStore(wire)
        await wire.seedSnapshot(
            messages: [["id": "assistant-1", "seq": 1, "role": "assistant", "content": "你好", "created_at": 1734169000.0]],
            hasMore: false
        )

        // Case 1: In-flight GET starts before edit mutation; when it completes late, it must NOT poison cache.
        await wire.setLearnedPreferencesRuleText("旧规则")
        await wire.holdNextLearnedPreferencesGetRequest()
        let slowFetch1 = Task { try await store.fetchLearnedPreferences(minimumInterval: 30) }
        await wire.waitForHeldLearnedPreferencesGet()

        await wire.setLearnedPreferencesRuleText("新规则")
        _ = try await store.editLearnedPreference(ruleID: "rule_1", ruleText: "新规则")

        await wire.releaseHeldLearnedPreferencesGet()
        let staleResponse1 = try await slowFetch1.value
        XCTAssertEqual(staleResponse1.items.first?.ruleText, "旧规则")

        let freshAfterMutation = try await store.fetchLearnedPreferences(minimumInterval: 30)
        XCTAssertEqual(freshAfterMutation.items.first?.ruleText, "新规则")
        var prefCount = await wire.countRequests(matching: "/momo/v1/memories/learned-preferences", method: "GET")
        XCTAssertEqual(prefCount, 2, "Stale in-flight fetch must not populate cache after concurrent mutation")

        // Case 2: In-flight GET completes after invalidation AND a newer GET already populated cache;
        // stale response must NOT overwrite the newer cached entry.
        await wire.setLearnedPreferencesRuleText("更旧规则")
        await wire.holdNextLearnedPreferencesGetRequest()
        let slowFetch2 = Task { try await store.fetchLearnedPreferences(minimumInterval: 0) }
        await wire.waitForHeldLearnedPreferencesGet()

        await wire.setLearnedPreferencesRuleText("最新规则")
        store.invalidateLearnedPreferencesCache()
        let newestResponse = try await store.fetchLearnedPreferences(minimumInterval: 30)
        XCTAssertEqual(newestResponse.items.first?.ruleText, "最新规则")

        await wire.releaseHeldLearnedPreferencesGet()
        let staleResponse2 = try await slowFetch2.value
        XCTAssertEqual(staleResponse2.items.first?.ruleText, "更旧规则")

        let cachedAfterStale = try await store.fetchLearnedPreferences(minimumInterval: 30)
        XCTAssertEqual(cachedAfterStale.items.first?.ruleText, "最新规则")
        prefCount = await wire.countRequests(matching: "/momo/v1/memories/learned-preferences", method: "GET")
        XCTAssertEqual(prefCount, 4, "Delayed stale GET must not overwrite newer cached learned preferences")
    }
}

private enum Choice404Mode {
    case none
    case structuredDomainNotFound
    case unstructuredLegacyRoute
}

private actor FeedbackTestWire: AgentTransport {
    private var connection: AgentConnection?
    private var recordedRequests: [URLRequest] = []
    private var snapshotMessages: [[String: Any]] = []
    private var snapshotHasMore = false
    private var snapshotFeedback: [String: String] = [:]
    private var snapshotChoices: [String: [String: Any]] = [:]
    private var snapshotFeedbackServerTs: Double? = nil
    private var supportsChatFeedback = true
    private var olderMessages: [[String: Any]] = []
    private var olderFeedback: [String: String] = [:]
    private var olderChoices: [String: [String: Any]] = [:]
    private var incrementalFeedback: [String: String] = [:]
    private var incrementalCleared: [String] = []
    private var incrementalChoices: [String: [String: Any]] = [:]
    private var incrementalServerTs: Double = 1734169400.0
    private var incrementalPageQueue: [[String: Any]] = []
    private var pendingDomainResources: [String] = []
    private var failNextFeedback = false
    private var failNextChoice = false
    private var nextChoice404Mode: Choice404Mode = .none
    private var learnedPreferencesRuleText = "22:00 后不推工作复盘"
    private var holdNextLearnedPreferencesGet = false
    private var heldLearnedPreferencesGetWaiting = false
    private var heldLearnedPreferencesGetArrived: CheckedContinuation<Void, Never>? = nil
    private var heldLearnedPreferencesGetRelease: CheckedContinuation<Void, Never>? = nil

    func configure(_ value: AgentConnection) { connection = value }
    func setFailNextFeedback(_ flag: Bool) { failNextFeedback = flag }
    func setFailNextChoice(_ flag: Bool) { failNextChoice = flag }
    func setNextChoice404Mode(_ mode: Choice404Mode) { nextChoice404Mode = mode }
    func setSupportsChatFeedback(_ flag: Bool) { supportsChatFeedback = flag }
    func enqueueDomainEvent(resource: String) { pendingDomainResources.append(resource) }
    func setLearnedPreferencesRuleText(_ text: String) { learnedPreferencesRuleText = text }
    func holdNextLearnedPreferencesGetRequest() {
        holdNextLearnedPreferencesGet = true
        heldLearnedPreferencesGetWaiting = false
    }
    func waitForHeldLearnedPreferencesGet() async {
        if heldLearnedPreferencesGetWaiting { return }
        await withCheckedContinuation { cont in
            if heldLearnedPreferencesGetWaiting {
                cont.resume()
            } else {
                heldLearnedPreferencesGetArrived = cont
            }
        }
    }
    func releaseHeldLearnedPreferencesGet() {
        heldLearnedPreferencesGetWaiting = false
        let cont = heldLearnedPreferencesGetRelease
        heldLearnedPreferencesGetRelease = nil
        cont?.resume()
    }
    func enqueueIncrementalFeedbackPage(
        messageFeedback: [String: String],
        clearedMessageIDs: [String],
        choiceStates: [String: [String: Any]],
        serverTs: Double,
        hasMore: Bool
    ) {
        incrementalPageQueue.append([
            "message_feedback": messageFeedback,
            "cleared_message_ids": clearedMessageIDs,
            "choice_states": choiceStates,
            "server_ts": serverTs,
            "has_more": hasMore
        ])
    }

    func seedSnapshot(
        messages: [[String: Any]],
        hasMore: Bool,
        messageFeedback: [String: String] = [:],
        choiceStates: [String: [String: Any]] = [:],
        feedbackServerTs: Double? = nil
    ) {
        snapshotMessages = messages
        snapshotHasMore = hasMore
        snapshotFeedback = messageFeedback
        snapshotChoices = choiceStates
        snapshotFeedbackServerTs = feedbackServerTs
    }

    func seedOlderPage(
        messages: [[String: Any]],
        messageFeedback: [String: String] = [:],
        choiceStates: [String: [String: Any]] = [:]
    ) {
        olderMessages = messages
        olderFeedback = messageFeedback
        olderChoices = choiceStates
    }

    func setIncrementalFeedback(
        messageFeedback: [String: String],
        clearedMessageIDs: [String],
        choiceStates: [String: [String: Any]],
        serverTs: Double
    ) {
        incrementalFeedback = messageFeedback
        incrementalCleared = clearedMessageIDs
        incrementalChoices = choiceStates
        incrementalServerTs = serverTs
    }

    func lastRequest(matching path: String, method: String) -> URLRequest? {
        recordedRequests.last { $0.url?.path == path && ($0.httpMethod ?? "GET") == method }
    }

    func allRequests(matching path: String, method: String) -> [URLRequest] {
        recordedRequests.filter { $0.url?.path == path && ($0.httpMethod ?? "GET") == method }
    }

    func countRequests(matching path: String, method: String) -> Int {
        recordedRequests.filter { $0.url?.path == path && ($0.httpMethod ?? "GET") == method }.count
    }

    func open(_ request: URLRequest) async throws -> AgentByteStream? {
        recordedRequests.append(request)
        guard let conn = connection, let url = request.url else {
            return makeJSONStream(status: 500, body: ["error": ["code": "not_configured", "message": "not configured"]])
        }
        let method = request.httpMethod ?? "GET"
        let path = url.path

        if method == "GET", path == "/momo/v1/conversation" {
            var caps: [String: Any] = [
                "shared_conversation": true,
                "server_owned_completion": true,
                "durable_steering": true,
                "independent_chat_while_waiting": true,
                "system_push": true,
                "conversation_events": true,
                "domain_events": true,
                "message_idempotency": ["supported": true, "durable": true, "retention_seconds": 3600]
            ]
            if supportsChatFeedback {
                caps["chat_feedback"] = true
            }
            return makeJSONStream(status: 200, body: [
                "conversation_id": "conv-main",
                "session_id": "momo-main-" + conn.assistantID.uuidString.lowercased(),
                "assistant_id": conn.assistantID.uuidString.lowercased(),
                "instance_id": conn.instanceID.uuidString.lowercased(),
                "read_through": 0,
                "capabilities": caps
            ])
        }

        if method == "POST", path == "/momo/v1/conversation/messages" {
            return makeJSONStream(status: 200, body: [
                "run_id": "run_momo_legacy_quick_reply",
                "status": "queued"
            ])
        }

        if method == "GET", path == "/momo/v1/conversation/snapshot" {
            let maxSeq = snapshotMessages.compactMap { $0["seq"] as? Int }.max() ?? 0
            var snapBody: [String: Any] = [
                "conversation_id": "conv-main",
                "cursor": max(1, maxSeq),
                "messages": [
                    "data": snapshotMessages,
                    "next_cursor": maxSeq,
                    "has_more": snapshotHasMore,
                    "message_feedback": snapshotFeedback,
                    "choice_states": snapshotChoices
                ],
                "runs": [],
                "background_work": [],
                "message_states": [:],
                "message_feedback": snapshotFeedback,
                "choice_states": snapshotChoices
            ]
            if let ts = snapshotFeedbackServerTs {
                snapBody["feedback_server_ts"] = ts
            }
            return makeJSONStream(status: 200, body: snapBody)
        }

        if method == "GET", path == "/momo/v1/conversation/messages" {
            let minSeq = olderMessages.compactMap { $0["seq"] as? Int }.min() ?? 0
            return makeJSONStream(status: 200, body: [
                "data": olderMessages,
                "next_cursor": minSeq,
                "has_more": false,
                "message_feedback": olderFeedback,
                "choice_states": olderChoices
            ])
        }

        if method == "GET", path == "/momo/v1/conversation/subscribe" {
            var frames: [Data] = []
            let ready = try JSONSerialization.data(withJSONObject: [
                "conversation_id": "conv-main",
                "kind": "ready",
                "head_cursor": 2
            ])
            frames.append(Data("data: ".utf8) + ready + Data("\n\n".utf8))
            for resource in pendingDomainResources {
                let evt = try JSONSerialization.data(withJSONObject: [
                    "conversation_id": "conv-main",
                    "kind": "resource.changed",
                    "resource": resource
                ])
                frames.append(Data("event: resource.changed\ndata: ".utf8) + evt + Data("\n\n".utf8))
            }
            pendingDomainResources.removeAll()
            let chunks = AsyncThrowingStream<Data, Error> { continuation in
                for frame in frames { continuation.yield(frame) }
                let sleeper = Task {
                    try? await Task.sleep(for: .seconds(5))
                    continuation.finish()
                }
                continuation.onTermination = { _ in sleeper.cancel() }
            }
            return AgentByteStream(status: 200, contentType: "text/event-stream", chunks: chunks)
        }

        if method == "GET", path == "/momo/v1/conversation/feedback" {
            if !incrementalPageQueue.isEmpty {
                let page = incrementalPageQueue.removeFirst()
                return makeJSONStream(status: 200, body: page)
            }
            return makeJSONStream(status: 200, body: [
                "message_feedback": incrementalFeedback,
                "cleared_message_ids": incrementalCleared,
                "choice_states": incrementalChoices,
                "server_ts": incrementalServerTs,
                "has_more": false
            ])
        }

        if method == "POST", path == "/momo/v1/conversation/feedback" {
            if failNextFeedback {
                failNextFeedback = false
                return makeJSONStream(status: 500, body: ["error": ["code": "boom", "message": "failed"]])
            }
            let obj = (try? JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any]) ?? [:]
            let reaction = obj["reaction"] as? String
            return makeJSONStream(status: 200, body: [
                "ok": true,
                "idempotent": false,
                "changed": true,
                "message_id": obj["message_id"] as? String ?? "",
                "reaction": reaction ?? NSNull(),
                "updated_at": 1734169350.0
            ])
        }

        if method == "POST", path == "/momo/v1/conversation/choices/respond" {
            if nextChoice404Mode == .structuredDomainNotFound {
                nextChoice404Mode = .none
                return makeJSONStream(status: 404, body: ["error": ["code": "not_found", "message": "Message not found"]])
            }
            if nextChoice404Mode == .unstructuredLegacyRoute {
                nextChoice404Mode = .none
                let chunks = AsyncThrowingStream<Data, Error> { continuation in
                    continuation.yield(Data("404: Not Found".utf8))
                    continuation.finish()
                }
                return AgentByteStream(status: 404, contentType: "text/plain", chunks: chunks)
            }
            if failNextChoice {
                failNextChoice = false
                return makeJSONStream(status: 500, body: ["error": ["code": "boom", "message": "failed"]])
            }
            let obj = (try? JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any]) ?? [:]
            let disposition = obj["disposition"] as? String ?? "decline"
            let status = disposition == "proceed" ? "submitted" : "declined"
            let choiceState: [String: Any] = [
                "message_id": obj["message_id"] as? String ?? "",
                "card_key": obj["card_key"] as? String ?? "",
                "card_id": obj["card_id"] as? String ?? "",
                "card_kind": obj["card_kind"] as? String ?? "choice",
                "card_topic": obj["card_topic"] as? String ?? "",
                "card_title": obj["card_title"] as? String ?? "",
                "disposition": disposition,
                "status": status,
                "selected_option_ids": obj["selected_option_ids"] as? [String] ?? [],
                "selected_labels": obj["selected_labels"] as? [String] ?? [],
                "unselected_labels": obj["unselected_labels"] as? [String] ?? [],
                "reason": obj["reason"] as? String ?? "",
                "operation_id": obj["operation_id"] as? String ?? "",
                "updated_at": 1734169360.0
            ]
            var resp: [String: Any] = [
                "ok": true,
                "idempotent": false,
                "changed": true,
                "already_decided": false,
                "choice_state": choiceState
            ]
            if disposition == "proceed" {
                resp["run"] = [
                    "run_id": "run_momo_choice_1",
                    "status": "queued"
                ]
            } else {
                resp["run"] = NSNull()
            }
            return makeJSONStream(status: 200, body: resp)
        }

        if method == "GET", path == "/momo/v1/memories/learned-preferences" {
            let capturedRuleText = learnedPreferencesRuleText
            if holdNextLearnedPreferencesGet {
                holdNextLearnedPreferencesGet = false
                heldLearnedPreferencesGetWaiting = true
                let arrived = heldLearnedPreferencesGetArrived
                heldLearnedPreferencesGetArrived = nil
                arrived?.resume()
                await withCheckedContinuation { cont in
                    heldLearnedPreferencesGetRelease = cont
                }
            }
            return makeJSONStream(status: 200, body: [
                "pending_proposals": [[
                    "id": "prop_1",
                    "rule_text": "方案对比先给表格",
                    "target_file": "LEARNINGS.md",
                    "category": "thumb",
                    "source_tag": "来自 3 次赞成",
                    "evidence_quote": "对比表很清楚",
                    "status": "pending",
                    "created_at": 1734169000.0
                ]],
                "items": [[
                    "id": "rule_1",
                    "rule_text": capturedRuleText,
                    "target_file": "PROACTIVE_PREFERENCES.md",
                    "category": "decision",
                    "status": "active",
                    "source_tag": "来自不推进说明",
                    "evidence_quote": "十点后别推了",
                    "hit_count": 2,
                    "distinct_days": 2,
                    "user_edited": false
                ]],
                "counts": ["pending": 1, "active": 1, "observing": 0]
            ])
        }

        if method == "POST", path == "/momo/v1/memories/learned-preferences/decide" {
            let obj = (try? JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any]) ?? [:]
            return makeJSONStream(status: 200, body: [
                "ok": true,
                "changed": true,
                "proposal": ["id": obj["proposal_id"] as? String ?? "", "rule_text": "方案对比先给表格", "status": "approved"],
                "item": ["id": "rule_new", "rule_text": "方案对比先给表格", "category": "thumb", "status": "active", "source_tag": "来自 3 次赞成"]
            ])
        }

        if method == "POST", path == "/momo/v1/memories/learned-preferences/edit" {
            let obj = (try? JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any]) ?? [:]
            return makeJSONStream(status: 200, body: [
                "ok": true,
                "changed": true,
                "item": [
                    "id": obj["rule_id"] as? String ?? "",
                    "rule_text": obj["rule_text"] as? String ?? "",
                    "category": "decision",
                    "status": "active",
                    "source_tag": "已编辑",
                    "user_edited": true
                ]
            ])
        }

        if method == "POST", path == "/momo/v1/memories/learned-preferences/revoke" {
            let obj = (try? JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any]) ?? [:]
            let restore = obj["restore"] as? Bool ?? false
            return makeJSONStream(status: 200, body: [
                "ok": true,
                "changed": true,
                "restored": restore,
                "item": [
                    "id": obj["rule_id"] as? String ?? "",
                    "rule_text": "22:00 后不推工作复盘",
                    "category": "decision",
                    "status": restore ? "active" : "revoked",
                    "source_tag": "来自不推进说明"
                ]
            ])
        }

        return makeJSONStream(status: 404, body: ["error": ["code": "not_found", "message": path]])
    }

    private func makeJSONStream(status: Int, body: [String: Any]) -> AgentByteStream {
        let data = (try? JSONSerialization.data(withJSONObject: body)) ?? Data("{}".utf8)
        let chunks = AsyncThrowingStream<Data, Error> { continuation in
            continuation.yield(data)
            continuation.finish()
        }
        return AgentByteStream(status: status, contentType: "application/json", chunks: chunks)
    }
}
