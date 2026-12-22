package com.momoagent.android.data

import java.security.MessageDigest
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.flow.take
import kotlinx.coroutines.flow.toList
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

class AgentApiTest {
    private lateinit var server: MockWebServer
    private lateinit var api: AgentApi

    @Before
    fun setUp() {
        server = MockWebServer()
        server.start()
        api = AgentApi()
    }

    @After
    fun tearDown() {
        server.shutdown()
    }

    private fun connection(tlsSHA256: String? = null): AgentConnection {
        val base = server.url("/").toString().trimEnd('/')
        return AgentConnection(
            workspaceID = "w",
            assistantID = "a",
            instanceID = "i",
            baseURL = base,
            dataURL = base + "/context",
            eventTransport = "sse",
            tlsSHA256 = tlsSHA256,
        )
    }

    private fun startHttps(): HeldCertificate {
        server.shutdown()
        server = MockWebServer()
        val held = HeldCertificate.Builder()
            .commonName("localhost")
            .addSubjectAlternativeName("localhost")
            .addSubjectAlternativeName("127.0.0.1")
            .build()
        val certificates = HandshakeCertificates.Builder()
            .heldCertificate(held)
            .build()
        server.useHttps(certificates.sslSocketFactory(), false)
        server.start()
        return held
    }

    private fun fingerprint(certificate: X509Certificate): String =
        MessageDigest.getInstance("SHA-256")
            .digest(certificate.encoded)
            .joinToString("") { "%02x".format(it) }

    @Test
    fun submitMessageParsesSseAndSendsWireBody() = runBlocking {
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "text/event-stream")
                .setBody(
                    "data: {\"event\":\"run.accepted\",\"run_id\":\"r1\",\"receipt\":{\"run_id\":\"r1\",\"status\":\"queued\"}}\n\n" +
                        "data: {\"event\":\"message.delta\",\"run_id\":\"r1\",\"seq\":1,\"delta\":\"Hi\"}\n\n" +
                        "data: {\"event\":\"run.completed\",\"run_id\":\"r1\",\"seq\":2}\n\n",
                ),
        )

        val events = api.submitMessage(connection(), "credential", "hello", "op-1")
            .take(3)
            .toList()

        assertEquals(
            listOf("run.accepted", "message.delta", "run.completed"),
            events.map { it.event },
        )
        assertEquals("Hi", events[1].delta)

        val request = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertEquals("POST", request.method)
        assertEquals("/momo/v1/conversation/messages", request.path)
        assertEquals("Bearer credential", request.getHeader("Authorization"))
        assertEquals("text/event-stream", request.getHeader("Accept"))
        assertTrue(request.body.readUtf8().contains("\"operation_id\":\"op-1\""))
    }

    @Test
    fun snapshotSendsSessionKeyAndDecodesPage() = runBlocking {
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody(
                    "{\"conversation_id\":\"c\",\"cursor\":3," +
                        "\"messages\":{\"data\":[{\"id\":\"m\",\"seq\":1,\"role\":\"user\",\"content\":\"hi\"}]}," +
                        "\"runs\":[]}",
                ),
        )

        val snapshot = api.snapshot(connection(), "credential")

        assertEquals("c", snapshot.conversationID)
        assertEquals(3, snapshot.cursor)
        assertEquals("hi", snapshot.messages.data.single().content)

        val request = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertEquals("/momo/v1/conversation/snapshot", request.path)
        assertEquals("momo:a", request.getHeader("X-Hermes-Session-Key"))
    }

    @Test
    fun lanSnapshotPinsTheServerCertificate() = runBlocking {
        val held = startHttps()
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody("{\"conversation_id\":\"c\",\"cursor\":1,\"messages\":{\"data\":[]},\"runs\":[]}"),
        )

        val snapshot = api.snapshot(connection(fingerprint(held.certificate)), "credential")

        assertEquals("c", snapshot.conversationID)
    }

    @Test
    fun wrongCertificatePinIsRejected() = runBlocking {
        startHttps()
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody("{\"conversation_id\":\"c\",\"cursor\":1,\"messages\":{\"data\":[]},\"runs\":[]}"),
        )

        val result = runCatching { api.snapshot(connection("0".repeat(64)), "credential") }

        assertTrue(result.isFailure)
    }

    @Test
    fun feedbackChoicesAndLearnedPreferencesEnforceWireContractAndIdempotencyKey() = runBlocking {
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody("""{"ok":true,"idempotent":false,"changed":true,"message_id":"assistant-1","reaction":"thumbs_up","updated_at":1734169200.0}"""),
        )
        val fb = api.setMessageFeedback(connection(), "credential", "assistant-1", "thumbs_up", "op-fb-1")
        assertEquals("thumbs_up", fb.reaction)
        val fbReq = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertEquals("/momo/v1/conversation/feedback", fbReq.path)
        assertEquals("op-fb-1", fbReq.getHeader("Idempotency-Key"))
        assertTrue(fbReq.body.readUtf8().contains("\"reaction\":\"thumbs_up\""))

        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody(
                    """{"ok":true,"idempotent":false,"changed":true,"already_decided":false,"choice_state":{"message_id":"assistant-1","card_key":"card-0","card_kind":"decision","disposition":"proceed","status":"submitted","selected_labels":["推进"]},"run":{"run_id":"run_1","status":"queued"}}""",
                ),
        )
        val choice = api.respondToChoice(
            connection(),
            "credential",
            ChoiceRespondBody(
                operationID = "op-choice-1",
                messageID = "assistant-1",
                cardKey = "card-0",
                cardKind = "decision",
                disposition = "proceed",
                selectedOptionIDs = listOf("proceed"),
                selectedLabels = listOf("推进"),
                replyText = "推进此事",
                sendReply = true,
            ),
        )
        assertEquals("submitted", choice.choiceState?.status)
        assertEquals("run_1", choice.run?.runID)
        val choiceReq = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertEquals("/momo/v1/conversation/choices/respond", choiceReq.path)
        assertEquals("op-choice-1", choiceReq.getHeader("Idempotency-Key"))

        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody("""{"message_feedback":{"assistant-2":"thumbs_up"},"cleared_message_ids":["assistant-1"],"choice_states":{},"server_ts":1734169500.5}"""),
        )
        val sync = api.fetchConversationFeedback(connection(), "credential", afterTs = 1734169200.0)
        assertEquals(listOf("assistant-1"), sync.clearedMessageIDs)
        assertEquals("thumbs_up", sync.messageFeedback["assistant-2"])
        val syncReq = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertEquals("/momo/v1/conversation/feedback?after_ts=1734169200.000000000", syncReq.path)

        // B2: IEEE-754 float64 precision around 1.76e9 — t1 and nextUp(t1) produce distinct lossless query params.
        val t1 = 1765825383.1234567
        val t2 = Math.nextUp(t1)
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody("""{"message_feedback":{},"cleared_message_ids":[],"choice_states":{},"server_ts":$t2,"has_more":false}"""),
        )
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody("""{"message_feedback":{},"cleared_message_ids":[],"choice_states":{},"server_ts":$t2,"has_more":false}"""),
        )
        api.fetchConversationFeedback(connection(), "credential", afterTs = t1)
        api.fetchConversationFeedback(connection(), "credential", afterTs = t2)
        val req1 = server.takeRequest(2, TimeUnit.SECONDS)!!
        val req2 = server.takeRequest(2, TimeUnit.SECONDS)!!
        val q1 = req1.path!!.substringAfter("after_ts=")
        val q2 = req2.path!!.substringAfter("after_ts=")
        assertTrue(Regex("^\\d+(?:\\.\\d+)?$").matches(q1))
        assertTrue(Regex("^\\d+(?:\\.\\d+)?$").matches(q2))
        assertEquals(t1, q1.toDouble(), 0.0)
        assertEquals(t2, q2.toDouble(), 0.0)
        assertTrue(q1 != q2)

        // B3: AgentHttpException distinguishes structured domain not_found 404 from unstructured legacy 404.
        val domain404 = AgentHttpException(404, """{"error":{"code":"not_found","message":"Message not found"}}""")
        assertTrue(domain404.isDomainNotFound)
        val legacy404 = AgentHttpException(404, "404: Not Found")
        assertTrue(!legacy404.isDomainNotFound)

        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody("""{"ok":true,"changed":true,"proposal":{"id":"prop_1","status":"approved"},"item":{"id":"rule_1","rule_text":"简明收口","category":"thumb","status":"active"}}"""),
        )
        val decided = api.decideLearnedPreferenceProposal(connection(), "credential", "prop_1", "approve", "op-dec-1")
        assertEquals("active", decided.item?.status)
        val decReq = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertEquals("/momo/v1/memories/learned-preferences/decide", decReq.path)
        assertEquals("op-dec-1", decReq.getHeader("Idempotency-Key"))
        val decBody = decReq.body.readUtf8()
        assertTrue(decBody.contains("\"proposal_id\":\"prop_1\""))
        assertTrue(!decBody.contains("operation_id"))
    }

    @Test
    fun snapshotAndPageDecodeExplicitNullCardIdAndReplyMessageId() = runBlocking {
        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody(
                    """{"conversation_id":"c","cursor":4,"feedback_server_ts":1734169500.5,""" +
                        """"messages":{"data":[{"id":"assistant-1","seq":2,"role":"assistant","content":"hi"}],""" +
                        """"next_cursor":2,"has_more":true,"message_feedback":{"assistant-1":"thumbs_up"},""" +
                        """"choice_states":{"assistant-1:card-0":{"message_id":"assistant-1","card_key":"card-0","card_id":null,"card_kind":"decision","disposition":"decline","status":"declined","selected_option_ids":[],"selected_labels":["不推进"],"unselected_labels":[],"reason":"","reply_message_id":null,"operation_id":"op-1","updated_at":1734169500.0}}},""" +
                        """"choice_states":{"assistant-1:card-0":{"message_id":"assistant-1","card_key":"card-0","card_id":null,"card_kind":"decision","disposition":"decline","status":"declined","selected_option_ids":[],"selected_labels":["不推进"],"unselected_labels":[],"reason":"","reply_message_id":null,"operation_id":"op-1","updated_at":1734169500.0}},""" +
                        """"runs":[]}""",
                ),
        )
        val snap = api.snapshot(connection(), "credential")
        assertEquals(1734169500.5, snap.feedbackServerTs ?: 0.0, 0.001)
        val snapChoice = snap.choiceStates["assistant-1:card-0"]!!
        assertEquals("", snapChoice.cardID.orEmpty())
        assertEquals(null, snapChoice.replyMessageID)
        assertEquals("declined", snapChoice.status)

        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody(
                    """{"data":[{"id":"assistant-0","seq":1,"role":"assistant","content":"older"}],"next_cursor":1,"has_more":false,""" +
                        """"message_feedback":{},""" +
                        """"choice_states":{"assistant-0:card-0":{"message_id":"assistant-0","card_key":"card-0","card_id":null,"card_kind":"choice","disposition":"proceed","status":"submitted","reply_message_id":null}}}""",
                ),
        )
        val page = api.conversationMessagesBefore(connection(), "credential", before = 2, limit = 50)
        val pageChoice = page.choiceStates["assistant-0:card-0"]!!
        assertEquals("", pageChoice.cardID.orEmpty())
        assertEquals(null, pageChoice.replyMessageID)
        assertEquals("submitted", pageChoice.status)
    }

    @Test
    fun setMessageFeedbackSupportsAllFiveMoMoReactionsAndClear() = runBlocking {
        for (reaction in listOf("thumbs_up", "heart", "thumbs_down", "spark", "smile")) {
            server.enqueue(
                MockResponse()
                    .setHeader("Content-Type", "application/json")
                    .setBody("""{"ok":true,"idempotent":false,"changed":true,"message_id":"assistant-5","reaction":"$reaction","updated_at":1734169250.0}"""),
            )
            val res = api.setMessageFeedback(connection(), "credential", "assistant-5", reaction, "op-rx-$reaction")
            assertEquals(reaction, res.reaction)
            val req = server.takeRequest(2, TimeUnit.SECONDS)!!
            assertTrue(req.body.readUtf8().contains("\"reaction\":\"$reaction\""))
        }

        server.enqueue(
            MockResponse()
                .setHeader("Content-Type", "application/json")
                .setBody("""{"ok":true,"idempotent":false,"changed":true,"message_id":"assistant-5","reaction":null,"updated_at":1734169260.0}"""),
        )
        val cleared = api.setMessageFeedback(connection(), "credential", "assistant-5", null, "op-rx-clear")
        assertEquals(null, cleared.reaction)
        val clearReq = server.takeRequest(2, TimeUnit.SECONDS)!!
        assertTrue(clearReq.body.readUtf8().contains("\"reaction\":\"\""))
    }
}
