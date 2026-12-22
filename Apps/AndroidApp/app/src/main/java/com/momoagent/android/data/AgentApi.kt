package com.momoagent.android.data

import java.io.IOException
import java.net.URLEncoder
import java.security.MessageDigest
import java.util.Locale
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.buffer
import kotlinx.coroutines.flow.callbackFlow
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartReader
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.sse.EventSource
import okhttp3.sse.EventSourceListener
import okhttp3.sse.EventSources

/**
 * HTTP and SSE client for the Mac access boundary.
 *
 * The wire contract is owned by the Swift `MoMoAgentClient` package. Keep field
 * names and routes identical; the Mac accepts no arbitrary proxy target.
 */
class AgentApi {
    private val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        encodeDefaults = true
        explicitNulls = false
        coerceInputValues = true
    }
    private val mediaType = "application/json; charset=utf-8".toMediaType()

    private val http = OkHttpClient.Builder()
        .connectTimeout(12, TimeUnit.SECONDS)
        .readTimeout(30, TimeUnit.SECONDS)
        .build()

    private val clients = ConcurrentHashMap<String, OkHttpClient>()

    fun pairRequest(invitation: PairingInvitation, name: String, credential: String): PairingReceipt {
        val body = json.encodeToString(PairRequestBody(invitation.invitationID, name))
        val request = Request.Builder()
            .url(join(invitation.endpoint, "pair/requests"))
            .header("Authorization", "Bearer $credential")
            .header("Content-Type", "application/json")
            .post(body.toRequestBody(mediaType))
            .build()
        return execute(request, clientFor(invitation.tlsSHA256))
    }

    fun pairStatus(invitation: PairingInvitation, id: String, credential: String): PairingReceipt {
        val request = Request.Builder()
            .url(join(invitation.endpoint, "pair/requests/$id"))
            .header("Authorization", "Bearer $credential")
            .get()
            .build()
        return execute(request, clientFor(invitation.tlsSHA256))
    }

    fun capabilities(connection: AgentConnection, credential: String): AgentCapabilities {
        val request = authenticated(connection, credential, join(connection.baseURL, "v1/capabilities"))
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun conversationSnapshot(connection: AgentConnection, credential: String): ConversationSnapshot {
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/conversation/snapshot"))
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun snapshot(connection: AgentConnection, credential: String): ConversationSnapshot =
        conversationSnapshot(connection, credential)

    fun subscribe(
        connection: AgentConnection,
        credential: String,
        after: Int,
    ): Flow<ConversationEvent> {
        val request = authenticated(
            connection,
            credential,
            join(connection.baseURL, "momo/v1/conversation/subscribe") + "?after=$after&domains=1",
        )
            .header("Accept", "text/event-stream")
            .get()
            .build()
        return events(request, streamClientFor(connection.tlsSHA256))
            .map { json.decodeFromString<ConversationEvent>(it) }
    }

    fun conversationMessagesBefore(
        connection: AgentConnection,
        credential: String,
        before: Int,
        limit: Int = 50,
    ): ConversationPage {
        val clamped = limit.coerceIn(1, 100)
        val request = authenticated(
            connection,
            credential,
            join(connection.baseURL, "momo/v1/conversation/messages") + "?before=$before&limit=$clamped",
        )
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun fetchConversationFeedback(
        connection: AgentConnection,
        credential: String,
        afterTs: Double? = null,
    ): ConversationFeedbackSnapshot {
        val suffix = if (afterTs != null && afterTs.isFinite() && afterTs >= 0.0) {
            "?after_ts=${String.format(Locale.US, "%.9f", afterTs)}"
        } else {
            ""
        }
        val request = authenticated(
            connection,
            credential,
            join(connection.baseURL, "momo/v1/conversation/feedback") + suffix,
        )
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun setMessageFeedback(
        connection: AgentConnection,
        credential: String,
        messageID: String,
        reaction: String?,
        operationID: String,
    ): MessageFeedbackResponse {
        val normalized = normalizeMessageReaction(reaction) ?: ""
        val body = json.encodeToString(
            MessageFeedbackBody(
                operationID = operationID,
                messageID = messageID,
                reaction = normalized,
                note = "",
            ),
        )
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/conversation/feedback"))
            .header("Idempotency-Key", operationID)
            .header("Accept", "application/json")
            .post(body.toRequestBody(mediaType))
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun respondToChoice(
        connection: AgentConnection,
        credential: String,
        choice: ChoiceRespondBody,
    ): ChoiceRespondResponse {
        val safeChoice = if (choice.disposition == "proceed") {
            choice.copy(updateReason = false)
        } else {
            choice.copy(sendReply = false)
        }
        val body = json.encodeToString(safeChoice)
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/conversation/choices/respond"))
            .header("Idempotency-Key", safeChoice.operationID)
            .header("Accept", "application/json")
            .post(body.toRequestBody(mediaType))
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun fetchLearnedPreferences(
        connection: AgentConnection,
        credential: String,
    ): LearnedPreferencesResponse {
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/memories/learned-preferences"))
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun decideLearnedPreferenceProposal(
        connection: AgentConnection,
        credential: String,
        proposalID: String,
        action: String,
        operationID: String,
    ): LearnedPreferenceDecideResponse {
        val body = json.encodeToString(LearnedPreferenceDecideBody(proposalID = proposalID, action = action))
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/memories/learned-preferences/decide"))
            .header("Idempotency-Key", operationID)
            .header("Accept", "application/json")
            .post(body.toRequestBody(mediaType))
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun editLearnedPreference(
        connection: AgentConnection,
        credential: String,
        ruleID: String,
        ruleText: String,
        operationID: String,
    ): LearnedPreferenceEditResponse {
        val body = json.encodeToString(LearnedPreferenceEditBody(ruleID = ruleID, ruleText = ruleText))
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/memories/learned-preferences/edit"))
            .header("Idempotency-Key", operationID)
            .header("Accept", "application/json")
            .post(body.toRequestBody(mediaType))
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun revokeLearnedPreference(
        connection: AgentConnection,
        credential: String,
        ruleID: String,
        restore: Boolean,
        operationID: String,
    ): LearnedPreferenceRevokeResponse {
        val body = json.encodeToString(LearnedPreferenceRevokeBody(ruleID = ruleID, restore = restore))
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/memories/learned-preferences/revoke"))
            .header("Idempotency-Key", operationID)
            .header("Accept", "application/json")
            .post(body.toRequestBody(mediaType))
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun uploadConversationAttachment(
        connection: AgentConnection,
        credential: String,
        bytes: ByteArray,
        mediaType: String,
        filename: String,
        operationID: String,
    ): UploadedAttachmentReceipt {
        require(bytes.isNotEmpty() && bytes.size <= AgentAttachment.MAX_ATTACHMENT_BYTES) {
            "attachment too large"
        }
        val safeFilename = URLEncoder.encode(
            filename.replace("\r", "").replace("\n", "").take(256).ifBlank { "attachment" },
            "UTF-8",
        )
        val contentMediaType = runCatching { mediaType.toMediaType() }
            .getOrElse { "application/octet-stream".toMediaType() }
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/conversation/attachments"))
            .header("Content-Type", contentMediaType.toString())
            .header("Idempotency-Key", operationID)
            .header("X-MoMo-Filename", safeFilename)
            .header("Accept", "application/json")
            .post(bytes.toRequestBody(contentMediaType))
            .build()
        val uploadClient = clientFor(connection.tlsSHA256).newBuilder()
            .writeTimeout(180, TimeUnit.SECONDS)
            .readTimeout(180, TimeUnit.SECONDS)
            .build()
        val receipt: UploadedAttachmentReceipt = execute(request, uploadClient)
        val expectedSha256 = sha256Hex(bytes)
        if (receipt.byteCount != bytes.size || receipt.assetSha256 != expectedSha256) {
            throw IOException("Uploaded attachment integrity check failed")
        }
        return receipt
    }

    fun downloadConversationAttachment(
        connection: AgentConnection,
        credential: String,
        sha256: String,
    ): ByteArray {
        require(Regex("^[a-f0-9]{64}$").matches(sha256)) { "invalid attachment digest" }
        val request = authenticated(
            connection,
            credential,
            join(connection.baseURL, "momo/v1/conversation/attachments/$sha256"),
        )
            .get()
            .build()
        val downloadClient = clientFor(connection.tlsSHA256).newBuilder()
            .readTimeout(180, TimeUnit.SECONDS)
            .build()
        downloadClient.newCall(request).execute().use { response ->
            if (!response.isSuccessful) {
                throw AgentHttpException(response.code, response.body?.string()?.take(512).orEmpty())
            }
            val body = response.body ?: throw IOException("Missing attachment body")
            val contentLength = body.contentLength()
            if (contentLength > AgentAttachment.MAX_ATTACHMENT_BYTES) {
                throw IOException("Attachment exceeds 50 MiB limit")
            }
            val digest = MessageDigest.getInstance("SHA-256")
            val stream = body.byteStream()
            val out = java.io.ByteArrayOutputStream()
            val buffer = ByteArray(32 * 1024)
            while (true) {
                val read = stream.read(buffer)
                if (read <= 0) break
                if (out.size() + read > AgentAttachment.MAX_ATTACHMENT_BYTES) {
                    throw IOException("Attachment exceeds 50 MiB limit")
                }
                digest.update(buffer, 0, read)
                out.write(buffer, 0, read)
            }
            val actualSha256 = digest.digest().joinToString("") { "%02x".format(Locale.ROOT, it) }
            if (actualSha256 != sha256) {
                throw IOException("Downloaded attachment integrity check failed")
            }
            return out.toByteArray()
        }
    }

    private fun sha256Hex(bytes: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(Locale.ROOT, it) }

    fun sendMessage(
        connection: AgentConnection,
        credential: String,
        content: String,
        operationID: String,
        attachments: List<AgentAttachment> = emptyList(),
    ): AgentRun {
        val body = json.encodeToString(
            MessageBody(
                operationID = operationID,
                content = content,
                intent = "new",
                attachments = attachments.takeIf { it.isNotEmpty() },
            ),
        )
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/conversation/messages"))
            .header("Idempotency-Key", operationID)
            .header("Accept", "application/json")
            .post(body.toRequestBody(mediaType))
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun submitMessage(
        connection: AgentConnection,
        credential: String,
        content: String,
        operationID: String,
    ): Flow<AgentRunEvent> {
        val body = json.encodeToString(MessageBody(operationID, content))
        val request = authenticated(connection, credential, join(connection.baseURL, "momo/v1/conversation/messages"))
            .header("Accept", "text/event-stream")
            .post(body.toRequestBody(mediaType))
            .build()
        return events(request, streamClientFor(connection.tlsSHA256))
            .map { json.decodeFromString<AgentRunEvent>(it) }
    }

    fun revoke(connection: AgentConnection, credential: String) {
        val request = Request.Builder()
            .url(join(connection.baseURL, "pair/revoke"))
            .header("Authorization", "Bearer $credential")
            .header("Content-Type", "application/json")
            .post("{}".toRequestBody(mediaType))
            .build()
        execute<RevokeResponse>(request, clientFor(connection.tlsSHA256))
    }

    fun contextStatus(connection: AgentConnection, credential: String): ContextStatus {
        val request = authenticated(connection, credential, join(connection.dataURL, "v1/status"))
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun contextMemories(
        connection: AgentConnection,
        credential: String,
        after: String? = null,
        revision: Long? = null,
        limit: Int = 200,
    ): MemoryPage {
        val query = buildString {
            append("?limit=").append(limit)
            if (after != null) append("&after=").append(URLEncoder.encode(after, "UTF-8"))
            if (revision != null) append("&revision=").append(revision)
        }
        val request = authenticated(connection, credential, join(connection.dataURL, "v1/memories$query"))
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun searchRecordings(connection: AgentConnection, credential: String, term: String): List<RecordingMatch> {
        val url = join(connection.dataURL, "v1/recordings/search")
        val request = authenticated(connection, credential, url)
            .post(json.encodeToString(mapOf("query" to term)).toRequestBody(mediaType)).build()
        return execute<RecordingSearchResponse>(request, clientFor(connection.tlsSHA256)).matches
    }

    fun contextSources(
        connection: AgentConnection,
        credential: String,
        after: String? = null,
        limit: Int = 200,
    ): SourcePage {
        val query = buildString {
            append("?limit=").append(limit).append("&summarize=1")
            if (after != null) append("&after=").append(URLEncoder.encode(after, "UTF-8"))
        }
        val request = authenticated(
            connection,
            credential,
            join(connection.dataURL, "v1/sources$query"),
        )
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun contextSource(
        connection: AgentConnection,
        credential: String,
        source: ContextSource,
        offset: Int = 0,
        limit: Int = 24_000,
    ): SourceTextPage {
        val path = "v1/source?source_id=${URLEncoder.encode(source.id, "UTF-8")}" +
            "&revision=${URLEncoder.encode(source.revision, "UTF-8")}&offset=$offset&limit=$limit"
        val request = authenticated(connection, credential, join(connection.dataURL, path))
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun desktopStatus(connection: AgentConnection, credential: String): DesktopStatus {
        val request = authenticated(connection, credential, join(connection.baseURL, "desktop/v1/status"))
            .get()
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun desktopControl(
        connection: AgentConnection,
        credential: String,
        operation: String,
        session: String? = null,
        requestID: String? = null,
    ): DesktopStatus {
        val body = json.encodeToString(DesktopControlBody(session = session, requestID = requestID))
        val request = authenticated(connection, credential, join(connection.baseURL, "desktop/v1/$operation"))
            .post(body.toRequestBody(mediaType))
            .build()
        return execute(request, clientFor(connection.tlsSHA256))
    }

    fun desktopInput(
        connection: AgentConnection,
        credential: String,
        session: String,
        event: DesktopInputEvent,
        eventID: String,
    ) {
        val body = json.encodeToString(DesktopInputBody(session = session, eventID = eventID, event = event))
        val request = authenticated(connection, credential, join(connection.baseURL, "desktop/v1/input"))
            .post(body.toRequestBody(mediaType))
            .build()
        executeIgnoringBody(request, clientFor(connection.tlsSHA256))
    }

    fun desktopFrameAck(
        connection: AgentConnection,
        credential: String,
        streamID: String,
        sequence: Int,
    ) {
        val body = json.encodeToString(DesktopFrameReceipt(streamID = streamID, sequence = sequence))
        val request = authenticated(connection, credential, join(connection.baseURL, "desktop/v1/frame-ack"))
            .post(body.toRequestBody(mediaType))
            .build()
        executeIgnoringBody(request, clientFor(connection.tlsSHA256))
    }

    fun desktopFrames(connection: AgentConnection, credential: String): Flow<DesktopPicture> = callbackFlow {
        val request = authenticated(connection, credential, join(connection.baseURL, "desktop/v1/frames"))
            .header("Accept", "multipart/x-mixed-replace")
            .get()
            .build()
        val call = streamClientFor(connection.tlsSHA256).newCall(request)
        val worker = launch(Dispatchers.IO) {
            try {
                call.execute().use { response ->
                    if (!response.isSuccessful) {
                        throw AgentHttpException(
                            response.code,
                            response.body?.string()?.take(512).orEmpty(),
                        )
                    }
                    val reader = MultipartReader(response.body ?: throw IOException("Missing desktop stream"))
                    while (isActive) {
                        val part = reader.nextPart() ?: break
                        val streamID = part.headers["X-Stream-ID"].orEmpty()
                        val sequence = part.headers["X-Frame-Sequence"]?.toIntOrNull() ?: 0
                        val bytes = part.body.readByteArray()
                        if (streamID.isEmpty() || sequence <= 0 || bytes.size !in 5..(512 * 1024)) {
                            throw IOException("Invalid desktop frame")
                        }
                        trySend(DesktopPicture(bytes, streamID, sequence))
                    }
                }
                close()
            } catch (error: CancellationException) {
                close()
            } catch (error: Exception) {
                close(error)
            }
        }
        awaitClose {
            call.cancel()
            worker.cancel()
        }
    }.buffer(Channel.CONFLATED)

    private fun authenticated(connection: AgentConnection, credential: String, url: String): Request.Builder =
        Request.Builder()
            .url(url)
            .header("Authorization", "Bearer $credential")
            .header("X-Hermes-Session-Key", "momo:${connection.assistantID.lowercase()}")
            .header("Content-Type", "application/json")

    private fun clientFor(fingerprint: String?): OkHttpClient {
        if (fingerprint == null) return http
        return clients.getOrPut(fingerprint) { pinnedClient(http, fingerprint) }
    }

    private fun streamClientFor(fingerprint: String?): OkHttpClient =
        clientFor(fingerprint).newBuilder()
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .build()

    private fun events(request: Request, client: OkHttpClient): Flow<String> = callbackFlow {
        val listener = object : EventSourceListener() {
            override fun onEvent(eventSource: EventSource, id: String?, type: String?, data: String) {
                trySend(data)
            }

            override fun onFailure(eventSource: EventSource, t: Throwable?, response: Response?) {
                close(t ?: IOException("Stream failed with HTTP ${response?.code}"))
            }

            override fun onClosed(eventSource: EventSource) {
                close()
            }
        }
        val source = EventSources.createFactory(client).newEventSource(request, listener)
        awaitClose { source.cancel() }
    }

    private fun executeIgnoringBody(request: Request, client: OkHttpClient = http) {
        client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) {
                throw AgentHttpException(response.code, response.body?.string()?.take(512).orEmpty())
            }
        }
    }

    private inline fun <reified T> execute(request: Request, client: OkHttpClient = http): T {
        client.newCall(request).execute().use { response ->
            val body = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw AgentHttpException(response.code, body.take(512))
            }
            return json.decodeFromString(body)
        }
    }

    private fun join(base: String, path: String): String = base.trimEnd('/') + "/" + path.trimStart('/')
}

class AgentHttpException(
    val status: Int,
    val rawBody: String,
    val errorCode: String? = extractErrorCode(rawBody),
) : IOException("HTTP $status: $rawBody") {
    val isDomainNotFound: Boolean
        get() = status == 404 && errorCode == "not_found"

    companion object {
        internal fun extractErrorCode(body: String): String? {
            val trimmed = body.trim()
            if (!trimmed.startsWith("{")) return null
            return runCatching {
                val root = Json.parseToJsonElement(trimmed).jsonObject
                val errObj = root["error"]?.jsonObject ?: return null
                errObj["code"]?.jsonPrimitive?.contentOrNull?.takeIf { it.isNotEmpty() }
            }.getOrNull()
        }
    }
}
