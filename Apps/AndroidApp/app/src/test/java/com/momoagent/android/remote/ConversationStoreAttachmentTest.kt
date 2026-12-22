package com.momoagent.android.remote

import com.momoagent.android.data.AgentApi
import com.momoagent.android.data.AgentAttachment
import com.momoagent.android.data.AgentConnection
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.asCoroutineDispatcher
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import kotlinx.coroutines.SupervisorJob
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ConversationStoreAttachmentTest {
    private fun store(): ConversationStore = ConversationStore(
        api = AgentApi(),
        scope = CoroutineScope(SupervisorJob() + Dispatchers.Unconfined),
        connection = AgentConnection(
            workspaceID = "w",
            assistantID = "a",
            instanceID = "i",
            baseURL = "https://example.test",
            dataURL = "https://example.test",
        ),
        credential = "token",
        loadReadingPosition = { null },
        saveReadingPosition = {},
    )

    private fun document(id: String) = AgentAttachment(
        id = id,
        name = id,
        kind = "document",
        mediaType = "text/plain",
        byteCount = 1,
        text = "x",
    )

    private fun recording(selection: String) = RecordingSelection(
        libraryID = "11111111-1111-1111-1111-111111111111",
        sessionID = "22222222-2222-2222-2222-222222222222",
        version = 1,
        generation = 0,
        spanIDs = listOf("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        name = selection,
    ).toAttachment()

    @Test
    fun replacesAnExistingRecordingReferenceAndKeepsTheDraft() {
        val store = store()
        store.setDraft("my question")
        store.addAttachment(document("d1"))
        assertTrue(store.setRecordingAttachment(recording("first")))
        assertEquals("my question", store.state.value.draft)
        assertTrue(store.setRecordingAttachment(recording("second")))
        val attachments = store.state.value.attachments
        assertEquals(2, attachments.size)
        assertEquals(listOf("second"), attachments.filter { it.recording != null }.map { it.name })
        assertEquals("my question", store.state.value.draft)
    }

    @Test
    fun refusesToExceedNineAttachments() {
        val store = store()
        (1..9).forEach { assertTrue("Attachment #$it should be accepted", store.addAttachment(document("d$it"))) }
        assertFalse(store.addAttachment(document("d10")))
        assertFalse(store.setRecordingAttachment(recording("blocked")))
        assertEquals(9, store.state.value.attachments.size)
        assertTrue(store.state.value.attachments.none { it.recording != null })
    }

    @Test
    fun restoresTheOriginalOperationAndAttachmentAfterRestart() = runBlocking {
        val original = OutgoingMessage("op-restart", "follow up", listOf(recording("reference")))
        val pending = ConcurrentHashMap(mapOf(original.operationID to Json.encodeToString(original)))
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path?.substringBefore('?')) {
                "/momo/v1/conversation/snapshot" -> MockResponse().setBody("""{"conversation_id":"c"}""")
                "/momo/v1/conversation/messages" -> MockResponse().setBody("""{"run_id":"accepted","status":"queued"}""")
                else -> MockResponse().setResponseCode(503)
            }
        }
        server.start()
        val dispatcher = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope = CoroutineScope(SupervisorJob() + dispatcher)
        try {
            val base = server.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
                pendingSends = { pending.values.toList() },
                checkpointSend = { id, value -> if (value == null) pending.remove(id) else pending[id] = value },
            )
            store.start()
            withTimeout(5_000) { store.state.first { it.outgoing.singleOrNull()?.runID == "accepted" } }
            assertTrue(pending.isEmpty())
            var request = server.takeRequest()
            while (request.path != "/momo/v1/conversation/messages") request = server.takeRequest()
            assertEquals(original.operationID, request.getHeader("Idempotency-Key"))
            val body = request.body.readUtf8()
            assertTrue(body.contains("follow up"))
            assertTrue(body.contains("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"))
        } finally {
            scope.cancel()
            dispatcher.close()
            server.shutdown()
        }
    }

    @Test
    fun serializesTheRecordingReferenceContract() {
        val json = Json {
            encodeDefaults = true
            explicitNulls = false
        }
        val encoded = json.encodeToString(recording("reference"))
        assertTrue(encoded.contains("\"recording\""))
        assertTrue(encoded.contains("\"library_id\""))
        assertTrue(encoded.contains("\"session_id\""))
        assertTrue(encoded.contains("\"span_ids\""))
        assertTrue(encoded.contains("\"byte_count\":0"))
    }

    @Test
    fun failedOutgoingMessageStaysBeforeNewerServerMessagesInRenderPayload() = runBlocking {
        val failed = OutgoingMessage(
            operationID = "op-failed",
            content = "old failed message",
            attachments = emptyList(),
            createdAt = 1_796_966_160.0,
            failed = true,
            failure = "send failed",
            retryOnReconnect = false,
        )
        val pending = ConcurrentHashMap(mapOf(failed.operationID to Json.encodeToString(failed)))
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path?.substringBefore('?')) {
                "/momo/v1/conversation/snapshot" -> MockResponse().setBody(
                    """
                    {
                      "conversation_id": "c",
                      "cursor": 3,
                      "messages": {
                        "data": [
                          {"id": "m1", "seq": 1, "role": "assistant", "content": "todo added", "created_at": 1796966100.0},
                          {"id": "m2", "seq": 2, "role": "user", "content": "newer message", "created_at": 1796966190.0, "run_id": "r2", "operation_id": "op-newer"},
                          {"id": "m3", "seq": 3, "role": "assistant", "content": "done", "created_at": 1796966195.0, "run_id": "r2"}
                        ],
                        "next_cursor": 3,
                        "has_more": false
                      }
                    }
                    """.trimIndent(),
                )
                else -> MockResponse().setResponseCode(503)
            }
        }
        server.start()
        val dispatcher = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope = CoroutineScope(SupervisorJob() + dispatcher)
        try {
            val base = server.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
                pendingSends = { pending.values.toList() },
                checkpointSend = { id, value -> if (value == null) pending.remove(id) else pending[id] = value },
            )
            store.start()
            withTimeout(5_000) { store.state.first { !it.loading && it.messages.size == 3 } }
            val payload = store.renderPayload(dark = false, scale = 1.0, reduceMotion = true)
            val parsed = Json.parseToJsonElement(payload)
            val ids = parsed.jsonObject["messages"]!!.let { elem ->
                (elem as kotlinx.serialization.json.JsonArray).map { it.jsonObject["id"]!!.toString().trim('"') }
            }
            assertEquals(listOf("m1", "local-op-failed", "m2", "m3"), ids)
        } finally {
            scope.cancel()
            dispatcher.close()
            server.shutdown()
        }
    }

    @Test
    fun coldStartSkipsCapabilitiesRttWhenSnapshotCarriesFeedbackServerTs() = runBlocking {
        val capabilitiesCalls = java.util.concurrent.atomic.AtomicInteger(0)
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path?.substringBefore('?')) {
                "/v1/capabilities" -> {
                    capabilitiesCalls.incrementAndGet()
                    MockResponse().setBody("""{"features":{"chat_feedback":true}}""")
                }
                "/momo/v1/conversation/snapshot" -> MockResponse().setBody(
                    """
                    {
                      "conversation_id": "c1",
                      "cursor": 1,
                      "feedback_server_ts": 0.0,
                      "messages": {
                        "data": [
                          {"id": "m1", "seq": 1, "role": "assistant", "content": "hi", "created_at": 1796966100.0}
                        ],
                        "next_cursor": 1,
                        "has_more": false
                      }
                    }
                    """.trimIndent(),
                )
                else -> MockResponse().setResponseCode(503)
            }
        }
        server.start()
        val dispatcher = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope = CoroutineScope(SupervisorJob() + dispatcher)
        try {
            val base = server.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
            )
            store.start()
            val settled = withTimeout(5_000) { store.state.first { !it.loading && it.messages.size == 1 } }
            assertTrue(settled.chatFeedbackSupported)
            assertEquals(0, capabilitiesCalls.get())
        } finally {
            scope.cancel()
            dispatcher.close()
            server.shutdown()
        }
    }

    @Test
    fun fiveMoMoReactionsOptimisticSwitchAndErrorRollback() = runBlocking {
        val failNext = java.util.concurrent.atomic.AtomicBoolean(false)
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path?.substringBefore('?')) {
                "/momo/v1/conversation/snapshot" -> MockResponse().setBody(
                    """
                    {
                      "conversation_id": "c1",
                      "cursor": 1,
                      "feedback_server_ts": 1734169100.0,
                      "message_feedback": {"m1": "heart"},
                      "messages": {
                        "data": [
                          {"id": "m1", "seq": 1, "role": "assistant", "content": "hi", "created_at": 1796966100.0}
                        ],
                        "next_cursor": 1,
                        "has_more": false,
                        "message_feedback": {"m1": "heart"}
                      }
                    }
                    """.trimIndent(),
                )
                "/momo/v1/conversation/feedback" -> {
                    if (failNext.getAndSet(false)) {
                        MockResponse().setResponseCode(500).setBody("""{"error":{"code":"boom"}}""")
                    } else {
                        val body = request.body.readUtf8()
                        val rx = Regex("\"reaction\":\"([^\"]*)\"").find(body)?.groupValues?.get(1).orEmpty()
                        val rxJson = if (rx.isEmpty()) "null" else "\"$rx\""
                        MockResponse().setBody("""{"ok":true,"changed":true,"message_id":"m1","reaction":$rxJson,"updated_at":1734169200.0}""")
                    }
                }
                else -> MockResponse().setResponseCode(503)
            }
        }
        server.start()
        val dispatcher = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope = CoroutineScope(SupervisorJob() + dispatcher)
        try {
            val base = server.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
            )
            store.start()
            val loaded = withTimeout(5_000) { store.state.first { !it.loading && it.messageFeedback["m1"] == "heart" } }
            assertEquals("heart", loaded.messageFeedback["m1"])

            // Switch to spark -> confirmed.
            val epochBefore = store.state.value.feedbackSyncEpoch
            store.setMessageFeedback("m1", "spark")
            val afterSpark = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epochBefore } }
            assertEquals("spark", afterSpark.messageFeedback["m1"])

            // Switch to thumbs_down fails -> rolls back to spark.
            failNext.set(true)
            val epochFail = afterSpark.feedbackSyncEpoch
            store.setMessageFeedback("m1", "thumbs_down")
            val afterFail = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epochFail } }
            assertEquals("spark", afterFail.messageFeedback["m1"])

            // Unsupported reaction is rejected cleanly without mutating state.
            val epochInvalid = afterFail.feedbackSyncEpoch
            store.setMessageFeedback("m1", "fire")
            val afterInvalid = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epochInvalid } }
            assertEquals("spark", afterInvalid.messageFeedback["m1"])

            // Switch to smile and then clear.
            val epochSmile = afterInvalid.feedbackSyncEpoch
            store.setMessageFeedback("m1", "smile")
            val afterSmile = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epochSmile } }
            assertEquals("smile", afterSmile.messageFeedback["m1"])

            val epochClear = afterSmile.feedbackSyncEpoch
            store.setMessageFeedback("m1", null)
            val afterClear = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epochClear } }
            assertEquals(null, afterClear.messageFeedback["m1"])
        } finally {
            scope.cancel()
            dispatcher.close()
            server.shutdown()
        }
    }

    @Test
    fun domain404NeverPermanentlyDisablesChatFeedbackWhileLegacy404BeforeDiscoveryDowngrades() = runBlocking {
        // 1. After snapshot proves feedback_server_ts != null, domain 404 on feedback & choice must roll back
        //    WITHOUT latching chatFeedbackSupported = false or triggering sendQuickReply.
        val quickReplies = java.util.concurrent.atomic.AtomicInteger(0)
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path?.substringBefore('?')) {
                "/momo/v1/conversation/snapshot" -> MockResponse().setBody(
                    """
                    {
                      "conversation_id": "c1",
                      "cursor": 1,
                      "feedback_server_ts": 1734169100.0,
                      "messages": {
                        "data": [{"id": "m1", "seq": 1, "role": "assistant", "content": "hi", "created_at": 1796966100.0}],
                        "next_cursor": 1,
                        "has_more": false
                      }
                    }
                    """.trimIndent(),
                )
                "/momo/v1/conversation/feedback" -> {
                    val body = request.body.readUtf8()
                    if (body.contains("\"missing-id\"")) {
                        MockResponse().setResponseCode(404).setBody("""{"error":{"code":"not_found","message":"Message not found"}}""")
                    } else {
                        MockResponse().setBody("""{"ok":true,"changed":true,"message_id":"m1","reaction":"thumbs_up","updated_at":1734169200.0}""")
                    }
                }
                "/momo/v1/conversation/choices/respond" ->
                    MockResponse().setResponseCode(404).setBody("""{"error":{"code":"not_found","message":"Message not found"}}""")
                "/momo/v1/conversation/messages" -> {
                    quickReplies.incrementAndGet()
                    MockResponse().setBody("""{"run_id":"run_legacy","status":"queued"}""")
                }
                else -> MockResponse().setResponseCode(503)
            }
        }
        server.start()
        val dispatcher = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope = CoroutineScope(SupervisorJob() + dispatcher)
        try {
            val base = server.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
            )
            store.start()
            val loaded = withTimeout(5_000) { store.state.first { !it.loading && it.chatFeedbackSupported } }
            assertTrue(loaded.chatFeedbackSupported)

            val epoch1 = loaded.feedbackSyncEpoch
            store.setMessageFeedback("missing-id", "thumbs_up")
            val afterFb404 = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epoch1 } }
            assertTrue("Domain 404 must NEVER lock chatFeedbackSupported=false", afterFb404.chatFeedbackSupported)
            assertEquals(null, afterFb404.messageFeedback["missing-id"])

            val epoch2 = afterFb404.feedbackSyncEpoch
            store.respondToChoice(
                com.momoagent.android.data.ChoiceRespondBody(
                    operationID = "op-ch-404",
                    messageID = "missing-id",
                    cardKey = "card-0",
                    cardKind = "decision",
                    disposition = "proceed",
                    replyText = "推进",
                    sendReply = true,
                ),
            )
            val afterChoice404 = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epoch2 } }
            assertTrue("Domain 404 on choice must keep chatFeedbackSupported=true", afterChoice404.chatFeedbackSupported)
            assertEquals("Domain 404 must not downgrade to sendQuickReply", 0, quickReplies.get())

            // Subsequent valid reaction still succeeds (not permanently disabled!).
            val epoch3 = afterChoice404.feedbackSyncEpoch
            store.setMessageFeedback("m1", "thumbs_up")
            val afterValid = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epoch3 } }
            assertEquals("thumbs_up", afterValid.messageFeedback["m1"])
        } finally {
            scope.cancel()
            dispatcher.close()
            server.shutdown()
        }

        // 2. Before capability discovery, unstructured legacy 404 DOES downgrade proceed+sendReply to quick reply.
        val legacyQuickReplies = java.util.concurrent.atomic.AtomicInteger(0)
        val legacyServer = MockWebServer()
        legacyServer.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path?.substringBefore('?')) {
                "/momo/v1/conversation/choices/respond" -> MockResponse().setResponseCode(404).setBody("404: Not Found")
                "/momo/v1/conversation/messages" -> {
                    legacyQuickReplies.incrementAndGet()
                    MockResponse().setBody("""{"run_id":"run_legacy_2","status":"queued"}""")
                }
                else -> MockResponse().setResponseCode(503)
            }
        }
        legacyServer.start()
        val dispatcher2 = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope2 = CoroutineScope(SupervisorJob() + dispatcher2)
        try {
            val base = legacyServer.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope2, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
            )
            val epoch0 = store.state.value.feedbackSyncEpoch
            store.respondToChoice(
                com.momoagent.android.data.ChoiceRespondBody(
                    operationID = "op-legacy-404",
                    messageID = "m1",
                    cardKey = "card-0",
                    cardKind = "decision",
                    disposition = "proceed",
                    replyText = "旧服务端推进",
                    sendReply = true,
                ),
            )
            val settled = withTimeout(5_000) { store.state.first { it.feedbackSyncEpoch > epoch0 } }
            assertTrue(!settled.chatFeedbackSupported)
            withTimeout(5_000) {
                while (legacyQuickReplies.get() < 1) {
                    kotlinx.coroutines.delay(20)
                }
            }
            assertEquals(1, legacyQuickReplies.get())
        } finally {
            scope2.cancel()
            dispatcher2.close()
            legacyServer.shutdown()
        }
    }

    @Test
    fun initialFeedbackPaginationOverLimitPreservesAllRowsWithoutEmptyTrailingRtt() = runBlocking {
        val feedbackCalls = java.util.concurrent.atomic.AtomicInteger(0)
        val sseEventSent = java.util.concurrent.atomic.AtomicBoolean(false)
        val t1 = 1765825383.1234567
        val t2 = Math.nextUp(t1)
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path.orEmpty()
                return when {
                    path.startsWith("/momo/v1/conversation/snapshot") -> MockResponse().setBody(
                        """{"conversation_id":"c1","cursor":1,"messages":{"data":[],"next_cursor":1,"has_more":false}}""",
                    )
                    path.startsWith("/momo/v1/capabilities") -> MockResponse().setBody(
                        """{"features":{"chat_feedback":true}}""",
                    )
                    path.startsWith("/momo/v1/conversation/subscribe") -> {
                        val body = if (sseEventSent.compareAndSet(false, true)) {
                            "data: {\"conversation_id\":\"c1\",\"kind\":\"ready\",\"head_cursor\":1}\n\n" +
                                "event: resource.changed\ndata: {\"conversation_id\":\"c1\",\"kind\":\"resource.changed\",\"resource\":\"chat_feedback\"}\n\n"
                        } else {
                            "data: {\"conversation_id\":\"c1\",\"kind\":\"ready\",\"head_cursor\":1}\n\n"
                        }
                        MockResponse()
                            .setHeader("Content-Type", "text/event-stream")
                            .setBody(body)
                    }
                    path.startsWith("/momo/v1/conversation/feedback") -> {
                        val n = feedbackCalls.incrementAndGet()
                        if (n == 1) {
                            MockResponse().setBody(
                                """{"message_feedback":{"m1":"thumbs_up"},"cleared_message_ids":[],"choice_states":{},"server_ts":$t1,"has_more":true}""",
                            )
                        } else {
                            assertTrue(path.contains("after_ts="))
                            val sentTs = path.substringAfter("after_ts=").toDouble()
                            assertEquals(t1, sentTs, 0.0)
                            MockResponse().setBody(
                                """{"message_feedback":{"m2":"spark"},"cleared_message_ids":[],"choice_states":{},"server_ts":$t2,"has_more":false}""",
                            )
                        }
                    }
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        server.start()
        val dispatcher = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope = CoroutineScope(SupervisorJob() + dispatcher)
        try {
            val base = server.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
            )
            store.start()
            val synced = withTimeout(5_000) {
                store.state.first { it.messageFeedback["m1"] == "thumbs_up" && it.messageFeedback["m2"] == "spark" }
            }
            assertEquals("thumbs_up", synced.messageFeedback["m1"])
            assertEquals("spark", synced.messageFeedback["m2"])
            assertEquals("Must paginate in exactly 2 RTTs with zero empty trailing page", 2, feedbackCalls.get())
        } finally {
            scope.cancel()
            dispatcher.close()
            server.shutdown()
        }
    }

    private fun sha256Hex(bytes: ByteArray): String =
        java.security.MessageDigest.getInstance("SHA-256").digest(bytes)
            .joinToString("") { "%02x".format(java.util.Locale.ROOT, it) }

    @Test
    fun uploadsImageViaBinaryEndpointAndSendsAssetSha256Reference() = runBlocking {
        val rawBytes = byteArrayOf(0x89.toByte(), 0x50, 0x4E, 0x47, 1, 2, 3, 4)
        val digest = sha256Hex(rawBytes)
        val uploadedBodies = java.util.concurrent.CopyOnWriteArrayList<ByteArray>()
        val messageBodies = java.util.concurrent.CopyOnWriteArrayList<String>()
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path?.substringBefore('?').orEmpty()
                return when {
                    path == "/momo/v1/conversation/snapshot" -> MockResponse().setBody("""{"conversation_id":"c"}""")
                    path == "/momo/v1/conversation/attachments" && request.method == "POST" -> {
                        uploadedBodies.add(request.body.readByteArray())
                        MockResponse().setBody(
                            """{"asset_sha256":"$digest","byte_count":${rawBytes.size},"media_type":"image/png"}""",
                        )
                    }
                    path == "/momo/v1/conversation/messages" && request.method == "POST" -> {
                        messageBodies.add(request.body.readUtf8())
                        MockResponse().setBody("""{"run_id":"run-bin","status":"queued"}""")
                    }
                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        server.start()
        val dispatcher = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope = CoroutineScope(SupervisorJob() + dispatcher)
        try {
            val base = server.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
            )
            val photo = AgentAttachment(
                id = "11111111-1111-1111-1111-111111111111",
                name = "retina.png",
                kind = "image",
                mediaType = "image/png",
                byteCount = rawBytes.size,
                data = java.util.Base64.getEncoder().encodeToString(rawBytes),
                preview = java.util.Base64.getEncoder().encodeToString(byteArrayOf(9, 8, 7)),
            )
            assertTrue(store.addAttachment(photo))
            store.setDraft("check screenshot")
            store.send()
            withTimeout(5_000) { store.state.first { it.outgoing.singleOrNull()?.runID == "run-bin" } }
            assertEquals(1, uploadedBodies.size)
            assertTrue(uploadedBodies[0].contentEquals(rawBytes))
            assertEquals(1, messageBodies.size)
            assertTrue(messageBodies[0].contains(digest))
            assertFalse(messageBodies[0].contains("\"data\":"))
        } finally {
            scope.cancel()
            dispatcher.close()
            server.shutdown()
        }
    }

    @Test
    fun attachmentUploadAndDownloadVerifySha256AndByteCountIntegrity() {
        val rawBytes = "hello-momo-attachment-integrity".toByteArray()
        val validDigest = sha256Hex(rawBytes)
        val wrongDigest = "f".repeat(64)
        val server = MockWebServer()
        server.start()
        try {
            val base = server.url("/").toString().trimEnd('/')
            val connection = AgentConnection("w", "a", "i", base, base)
            val api = AgentApi()

            // 1) Upload rejects mismatched SHA-256 digest
            server.enqueue(
                MockResponse().setBody(
                    """{"asset_sha256":"$wrongDigest","byte_count":${rawBytes.size},"media_type":"image/png"}""",
                ),
            )
            var uploadDigestFailed = false
            try {
                api.uploadConversationAttachment(connection, "token", rawBytes, "image/png", "a.png", "op-1")
            } catch (_: java.io.IOException) {
                uploadDigestFailed = true
            }
            assertTrue("Upload must reject mismatched SHA-256", uploadDigestFailed)

            // 2) Upload rejects mismatched byte_count
            server.enqueue(
                MockResponse().setBody(
                    """{"asset_sha256":"$validDigest","byte_count":${rawBytes.size + 1},"media_type":"image/png"}""",
                ),
            )
            var uploadSizeFailed = false
            try {
                api.uploadConversationAttachment(connection, "token", rawBytes, "image/png", "a.png", "op-2")
            } catch (_: java.io.IOException) {
                uploadSizeFailed = true
            }
            assertTrue("Upload must reject mismatched byte_count", uploadSizeFailed)

            // 3) Download succeeds when SHA-256 matches
            server.enqueue(MockResponse().setBody(okio.Buffer().write(rawBytes)))
            val downloaded = api.downloadConversationAttachment(connection, "token", validDigest)
            assertTrue(downloaded.contentEquals(rawBytes))

            // 4) Download rejects corrupted payload whose SHA-256 differs from requested digest
            server.enqueue(MockResponse().setBody(okio.Buffer().write("corrupted-bytes".toByteArray())))
            var downloadIntegrityFailed = false
            try {
                api.downloadConversationAttachment(connection, "token", validDigest)
            } catch (_: java.io.IOException) {
                downloadIntegrityFailed = true
            }
            assertTrue("Download must reject SHA-256 mismatch", downloadIntegrityFailed)
        } finally {
            server.shutdown()
        }
    }

    @Test
    fun readBoundedBytesRejectsOversizeStreamEarly() {
        val exact = ByteArray(128) { 7 }
        val read = com.momoagent.android.ui.readBoundedBytes(java.io.ByteArrayInputStream(exact), maxBytes = 128)
        assertTrue(read.contentEquals(exact))

        var bytesProduced = 0L
        val endlessStream = object : java.io.InputStream() {
            override fun read(): Int {
                bytesProduced += 1
                return 0x42
            }

            override fun read(b: ByteArray, off: Int, len: Int): Int {
                val n = minOf(len, 16 * 1024)
                java.util.Arrays.fill(b, off, off + n, 0x42.toByte())
                bytesProduced += n
                return n
            }
        }
        var rejected = false
        try {
            com.momoagent.android.ui.readBoundedBytes(endlessStream, maxBytes = 32 * 1024)
        } catch (_: IllegalArgumentException) {
            rejected = true
        }
        assertTrue("Oversize stream must be rejected", rejected)
        assertTrue("Bounded reader must stop shortly after maxBytes", bytesProduced <= 64 * 1024L)
    }

    @Test
    fun enforces100MiBTotalAttachmentLimit() {
        val store = store()
        val fortyMiB = 40 * 1_048_576
        val a = AgentAttachment(id = "a1", name = "a.png", kind = "image", mediaType = "image/png", byteCount = fortyMiB)
        val b = AgentAttachment(id = "a2", name = "b.png", kind = "image", mediaType = "image/png", byteCount = fortyMiB)
        val c = AgentAttachment(id = "a3", name = "c.png", kind = "image", mediaType = "image/png", byteCount = fortyMiB)
        assertTrue(store.addAttachment(a))
        assertTrue(store.addAttachment(b))
        assertFalse(store.addAttachment(c))
        assertEquals(2, store.state.value.attachments.size)
    }

    @Test
    fun checkpointsEachUploadedAttachmentSha256SoRetryResumesFromFailedItem() = runBlocking {
        val b1 = "image-one-bytes".toByteArray()
        val b2 = "image-two-bytes".toByteArray()
        val sha1 = java.security.MessageDigest.getInstance("SHA-256").digest(b1).joinToString("") { "%02x".format(it) }
        val sha2 = java.security.MessageDigest.getInstance("SHA-256").digest(b2).joinToString("") { "%02x".format(it) }
        val b1B64 = java.util.Base64.getEncoder().encodeToString(b1)
        val b2B64 = java.util.Base64.getEncoder().encodeToString(b2)
        val pending = ConcurrentHashMap<String, String>()
        val uploadCalls = java.util.concurrent.atomic.AtomicInteger(0)
        val server = MockWebServer()
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when (request.path?.substringBefore('?')) {
                "/momo/v1/conversation/snapshot" -> MockResponse().setBody("""{"conversation_id":"c"}""")
                "/momo/v1/conversation/attachments" -> {
                    when (uploadCalls.incrementAndGet()) {
                        1 -> MockResponse().setBody("""{"asset_sha256":"$sha1","byte_count":${b1.size},"media_type":"image/png"}""")
                        2 -> MockResponse().setResponseCode(503).setBody("""{"error":"unavailable"}""")
                        else -> MockResponse().setBody("""{"asset_sha256":"$sha2","byte_count":${b2.size},"media_type":"image/png"}""")
                    }
                }
                "/momo/v1/conversation/messages" -> MockResponse().setBody("""{"run_id":"accepted-2img","status":"queued"}""")
                else -> MockResponse().setResponseCode(404)
            }
        }
        server.start()
        val dispatcher = Executors.newSingleThreadExecutor().asCoroutineDispatcher()
        val scope = CoroutineScope(SupervisorJob() + dispatcher)
        try {
            val base = server.url("/").toString().trimEnd('/')
            val store = ConversationStore(
                AgentApi(), scope, AgentConnection("w", "a", "i", base, base), "token", { null }, {},
                pendingSends = { pending.values.toList() },
                checkpointSend = { id, value -> if (value == null) pending.remove(id) else pending[id] = value },
            )
            assertTrue(store.addAttachment(AgentAttachment("img-1", "1.png", "image", "image/png", b1.size, data = b1B64)))
            assertTrue(store.addAttachment(AgentAttachment("img-2", "2.png", "image", "image/png", b2.size, data = b2B64)))
            store.setDraft("two images")
            store.send()
            withTimeout(5_000) { store.state.first { it.outgoing.singleOrNull()?.failed == true } }
            val opID = store.state.value.outgoing.single().operationID
            // Attachment #1 must already be checkpointed with assetSha256 and stripped raw data.
            val firstAtt = store.state.value.outgoing.single().attachments[0]
            assertEquals(sha1, firstAtt.assetSha256)
            assertEquals(null, firstAtt.data)
            // Retrying must ONLY upload attachment #2 (total 3 uploads, not 4!).
            store.retry(opID)
            withTimeout(5_000) { store.state.first { it.outgoing.singleOrNull()?.runID == "accepted-2img" } }
            assertEquals(3, uploadCalls.get())
        } finally {
            scope.cancel()
            dispatcher.close()
            server.shutdown()
        }
    }
}
