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
    fun refusesToExceedFourAttachments() {
        val store = store()
        (1..4).forEach { store.addAttachment(document("d$it")) }
        assertFalse(store.setRecordingAttachment(recording("blocked")))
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
}
