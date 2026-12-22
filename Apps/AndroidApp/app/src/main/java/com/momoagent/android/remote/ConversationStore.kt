package com.momoagent.android.remote

import android.util.Base64
import com.momoagent.android.data.AgentApi
import com.momoagent.android.data.AgentAttachment
import com.momoagent.android.data.AgentConnection
import com.momoagent.android.data.AgentHttpException
import com.momoagent.android.data.AgentRun
import com.momoagent.android.data.AgentRunEvent
import com.momoagent.android.data.ChatChoiceState
import com.momoagent.android.data.ChoiceRespondBody
import com.momoagent.android.data.ConversationEvent
import com.momoagent.android.data.ConversationMessage
import com.momoagent.android.data.ConversationSnapshot
import com.momoagent.android.data.ConversationWork
import com.momoagent.android.data.ProviderServiceNotice
import com.momoagent.android.data.normalizeMessageReaction
import java.util.Locale
import java.util.UUID
import kotlin.math.min
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.decodeFromString
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject

enum class ConnectionState { Connecting, Ready, Retrying, AuthenticationRequired, Unavailable }

@kotlinx.serialization.Serializable
data class OutgoingMessage(
    val operationID: String,
    val content: String,
    val attachments: List<AgentAttachment>,
    val createdAt: Double = System.currentTimeMillis() / 1_000.0,
    val afterMessageSeq: Int? = null,
    val runID: String? = null,
    val failed: Boolean = false,
    val failure: String? = null,
    val retryOnReconnect: Boolean = false,
)

data class ConversationState(
    val conversationID: String = "",
    val messages: List<ConversationMessage> = emptyList(),
    val outgoing: List<OutgoingMessage> = emptyList(),
    val runs: Map<String, AgentRun> = emptyMap(),
    val streaming: Map<String, String> = emptyMap(),
    val works: List<ConversationWork> = emptyList(),
    val messageStates: Map<String, String> = emptyMap(),
    val messageFeedback: Map<String, String> = emptyMap(),
    val choiceStates: Map<String, ChatChoiceState> = emptyMap(),
    val chatFeedbackSupported: Boolean = true,
    val feedbackSyncEpoch: Int = 0,
    val providerNotice: ProviderServiceNotice? = null,
    val cursor: Int = 0,
    val olderMessagesBefore: Int? = null,
    val loadingOlderMessages: Boolean = false,
    val olderMessagesError: String? = null,
    val loading: Boolean = true,
    val failure: String? = null,
    val connection: ConnectionState = ConnectionState.Connecting,
    val draft: String = "",
    val attachments: List<AgentAttachment> = emptyList(),
    val recordingReferenceFailure: Boolean = false,
) {
    val hasOlderMessages: Boolean
        get() = olderMessagesBefore != null

    val busy: Boolean
        get() = runs.values.any { !it.isTerminal } ||
            outgoing.any { !it.failed && it.runID == null }
}

/**
 * Mirrors the parts of the iPhone RemoteTaskStore the Android client consumes:
 * snapshot + conversation subscription, optimistic sends, receipts and streaming.
 */
class ConversationStore(
    private val api: AgentApi,
    private val scope: CoroutineScope,
    val connection: AgentConnection,
    private val credential: String,
    private val loadReadingPosition: () -> String?,
    private val saveReadingPosition: (String?) -> Unit,
    private val pendingSends: () -> List<String> = { emptyList() },
    private val checkpointSend: (String, String?) -> Unit = { _, _ -> },
    private val onResourceInvalidated: (String) -> Unit = {},
) {
    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
        explicitNulls = false
        coerceInputValues = true
    }
    private val _state = MutableStateFlow(ConversationState())
    val state: StateFlow<ConversationState> = _state

    private var job: Job? = null
    private var feedbackRefreshJob: Job? = null
    private var feedbackRefreshPending = false
    private var olderPageJob: Job? = null
    private var feedbackServerTs: Double? = null
    private var chatFeedbackCapabilityChecked = false
    private var feedbackMutationSeq = 0L
    private val pendingFeedbackMutations = mutableMapOf<String, Long>()
    private val pendingChoiceMutations = mutableMapOf<String, Long>()
    private var subscriptionStarted = false
    private var restoredOutbox = false
    private var savingDraft = false
    private val dispatchLock = Any()
    private val dispatching = mutableMapOf<String, UUID>()

    fun start() {
        if (job?.isActive == true) return
        job = scope.launch {
            if (!restoredOutbox) {
                try {
                    val saved = withContext(Dispatchers.IO) { pendingSends().map { json.decodeFromString<OutgoingMessage>(it) } }
                    _state.update { state ->
                        state.copy(outgoing = (state.outgoing + saved).distinctBy { it.operationID }.sortedBy { it.createdAt })
                    }
                    restoredOutbox = true
                } catch (error: CancellationException) { throw error }
                catch (error: Exception) { _state.update { it.copy(failure = error.message) }; return@launch }
            }
            loadSnapshot()
            subscribeLoop()
        }
    }

    fun stop() {
        job?.cancel()
        job = null
        feedbackRefreshJob?.cancel()
        feedbackRefreshJob = null
        feedbackRefreshPending = false
        olderPageJob?.cancel()
        olderPageJob = null
        subscriptionStarted = false
    }

    fun refresh() {
        if (job?.isActive != true) {
            start()
            return
        }
        scope.launch { loadSnapshot() }
    }

    fun newDesktopSession(): DesktopStore = DesktopStore(api, connection, credential)

    fun setDraft(value: String) {
        _state.update { it.copy(draft = value) }
    }

    fun addAttachment(value: AgentAttachment): Boolean {
        var added = false
        _state.update { current ->
            val currentTotal = current.attachments.sumOf { it.byteCount.toLong() }
            if (current.attachments.size >= AgentAttachment.MAX_ATTACHMENT_COUNT ||
                value.byteCount > AgentAttachment.MAX_ATTACHMENT_BYTES ||
                currentTotal + value.byteCount.toLong() > AgentAttachment.MAX_TOTAL_ATTACHMENT_BYTES
            ) {
                current
            } else {
                added = true
                current.copy(attachments = current.attachments + value)
            }
        }
        return added
    }

    suspend fun resolveAttachmentBytes(item: AgentAttachment): ByteArray? {
        item.data?.let { encoded ->
            return runCatching { java.util.Base64.getDecoder().decode(encoded) }.getOrNull()
        }
        val sha = item.assetSha256 ?: return null
        return withContext(Dispatchers.IO) {
            runCatching { api.downloadConversationAttachment(connection, credential, sha) }.getOrNull()
        }
    }

    fun removeAttachment(id: String) {
        _state.update { it.copy(attachments = it.attachments.filterNot { item -> item.id == id }) }
    }

    fun dismissProviderNotice() {
        _state.update { it.copy(providerNotice = null) }
    }

    fun dismissFailure() {
        _state.update { it.copy(failure = null) }
    }

    fun dismissRecordingReferenceFailure() {
        _state.update { it.copy(recordingReferenceFailure = false) }
    }

    /**
     * Replaces any previous recording reference while keeping the draft and other
     * attachments. Returns false when the attachment limit leaves no room.
     */
    fun setRecordingAttachment(attachment: AgentAttachment): Boolean {
        if (attachment.recording == null) return false
        val current = _state.value
        val others = current.attachments.filterNot { it.recording != null }
        if (others.size >= AgentAttachment.MAX_ATTACHMENT_COUNT) return false
        _state.update {
            it.copy(
                attachments = others + attachment,
                recordingReferenceFailure = false,
            )
        }
        return true
    }

    fun send() {
        val current = _state.value
        val content = current.draft.trim()
        if (content.isEmpty() && current.attachments.isEmpty()) return
        val operationID = UUID.randomUUID().toString().lowercase()
        val anchorSeq = current.messages.maxOfOrNull { it.seq }
            ?: if (!current.loading) 0 else null
        val outgoing = OutgoingMessage(operationID, content, current.attachments, afterMessageSeq = anchorSeq)
        if (savingDraft) return
        savingDraft = true
        scope.launch {
            try {
                withContext(Dispatchers.IO) { checkpointSend(operationID, json.encodeToString(outgoing)) }
                _state.update { state ->
                    state.copy(
                        outgoing = (state.outgoing + outgoing).distinctBy { it.operationID },
                        draft = if (state.draft == current.draft) "" else state.draft,
                        attachments = state.attachments.filterNot { it in current.attachments },
                        failure = null,
                        recordingReferenceFailure = false,
                    )
                }
                dispatch(outgoing)
            } catch (error: CancellationException) { throw error }
            catch (error: Exception) { _state.update { it.copy(failure = error.message) } }
            finally { savingDraft = false }
        }
    }

    fun retry(operationID: String) {
        val toDispatch = synchronized(dispatchLock) {
            if (dispatching.containsKey(operationID)) return
            val existing = _state.value.outgoing.firstOrNull { it.operationID == operationID } ?: return
            _state.update { current ->
                current.copy(
                    outgoing = current.outgoing.map {
                        if (it.operationID == operationID) it.copy(failed = false, failure = null) else it
                    },
                    failure = null,
                    recordingReferenceFailure = false,
                )
            }
            val token = UUID.randomUUID()
            dispatching[operationID] = token
            existing.copy(failed = false, failure = null) to token
        }
        launchDispatch(toDispatch.first, toDispatch.second)
    }

    fun sendQuickReply(text: String) {
        val content = text.trim()
        if (content.isEmpty()) return
        val current = _state.value
        val operationID = UUID.randomUUID().toString().lowercase()
        val anchorSeq = current.messages.maxOfOrNull { it.seq }
            ?: if (!current.loading) 0 else null
        val outgoing = OutgoingMessage(operationID, content, emptyList(), afterMessageSeq = anchorSeq)
        scope.launch {
            try {
                withContext(Dispatchers.IO) { checkpointSend(operationID, json.encodeToString(outgoing)) }
                _state.update { state ->
                    state.copy(
                        outgoing = (state.outgoing + outgoing).distinctBy { it.operationID },
                        failure = null,
                    )
                }
                dispatch(outgoing)
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                _state.update { it.copy(failure = error.message) }
            }
        }
    }

    fun setMessageFeedback(messageID: String, reaction: String?) {
        val trimmedID = messageID.trim()
        if (trimmedID.isEmpty()) return
        if (chatFeedbackCapabilityChecked && !_state.value.chatFeedbackSupported) {
            _state.update { it.copy(feedbackSyncEpoch = it.feedbackSyncEpoch + 1) }
            return
        }
        val trimmedReaction = reaction?.trim().orEmpty()
        val normalized = if (trimmedReaction.isEmpty()) {
            null
        } else {
            normalizeMessageReaction(trimmedReaction) ?: run {
                _state.update { it.copy(feedbackSyncEpoch = it.feedbackSyncEpoch + 1) }
                return
            }
        }
        val previous = _state.value.messageFeedback[trimmedID]
        feedbackMutationSeq += 1
        val token = feedbackMutationSeq
        pendingFeedbackMutations[trimmedID] = token
        val operationID = UUID.randomUUID().toString().lowercase()
        _state.update { current ->
            val updated = if (normalized != null) {
                current.messageFeedback + (trimmedID to normalized)
            } else {
                current.messageFeedback - trimmedID
            }
            current.copy(messageFeedback = updated)
        }
        scope.launch {
            try {
                val response = withContext(Dispatchers.IO) {
                    api.setMessageFeedback(connection, credential, trimmedID, normalized, operationID)
                }
                if (pendingFeedbackMutations[trimmedID] == token) {
                    pendingFeedbackMutations.remove(trimmedID)
                    _state.update { current ->
                        val confirmed = response.reaction?.takeIf { it.isNotEmpty() }
                        val updated = if (confirmed != null) {
                            current.messageFeedback + (trimmedID to confirmed)
                        } else {
                            current.messageFeedback - trimmedID
                        }
                        current.copy(
                            messageFeedback = updated,
                            feedbackSyncEpoch = current.feedbackSyncEpoch + 1,
                        )
                    }
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                val legacyMissingRoute = isLegacyMissingFeedbackRoute(error)
                if (legacyMissingRoute) {
                    chatFeedbackCapabilityChecked = true
                }
                if (pendingFeedbackMutations[trimmedID] == token) {
                    pendingFeedbackMutations.remove(trimmedID)
                    _state.update { current ->
                        val reverted = if (previous != null) {
                            current.messageFeedback + (trimmedID to previous)
                        } else {
                            current.messageFeedback - trimmedID
                        }
                        current.copy(
                            messageFeedback = reverted,
                            chatFeedbackSupported = if (legacyMissingRoute) false else current.chatFeedbackSupported,
                            feedbackSyncEpoch = current.feedbackSyncEpoch + 1,
                        )
                    }
                }
            }
        }
    }

    fun respondToChoice(choice: ChoiceRespondBody) {
        if (choice.messageID.isEmpty() || choice.cardKey.isEmpty()) return
        val stateKey = "${choice.messageID}:${choice.cardKey}"
        val previous = _state.value.choiceStates[stateKey]
        val optimisticStatus = if (choice.disposition == "proceed") "submitted" else "declined"
        val optimistic = ChatChoiceState(
            messageID = choice.messageID,
            cardKey = choice.cardKey,
            cardID = choice.cardID.ifEmpty { previous?.cardID.orEmpty() },
            cardKind = choice.cardKind.ifEmpty { previous?.cardKind ?: "choice" },
            cardTopic = choice.cardTopic.ifEmpty { previous?.cardTopic.orEmpty() },
            cardTitle = choice.cardTitle.ifEmpty { previous?.cardTitle.orEmpty() },
            disposition = if (choice.updateReason) (previous?.disposition ?: choice.disposition) else choice.disposition,
            status = if (choice.updateReason) (previous?.status ?: optimisticStatus) else optimisticStatus,
            selectedOptionIDs = if (choice.updateReason) (previous?.selectedOptionIDs ?: choice.selectedOptionIDs) else choice.selectedOptionIDs,
            selectedLabels = if (choice.updateReason) (previous?.selectedLabels ?: choice.selectedLabels) else choice.selectedLabels,
            unselectedLabels = if (choice.updateReason) (previous?.unselectedLabels ?: choice.unselectedLabels) else choice.unselectedLabels,
            reason = if (choice.updateReason) choice.reason else if (choice.disposition == "proceed") "" else choice.reason,
            replyMessageID = previous?.replyMessageID,
            operationID = choice.operationID,
            updatedAt = System.currentTimeMillis() / 1_000.0,
        )
        // Seamless downgrade when connected to an older Mac server without `capabilities.chat_feedback`.
        if (chatFeedbackCapabilityChecked && !_state.value.chatFeedbackSupported) {
            if (choice.disposition == "proceed" && choice.sendReply && choice.replyText.isNotBlank()) {
                _state.update { current ->
                    current.copy(
                        choiceStates = current.choiceStates + (stateKey to optimistic),
                        feedbackSyncEpoch = current.feedbackSyncEpoch + 1,
                    )
                }
                sendQuickReply(choice.replyText)
            } else {
                _state.update { current ->
                    val nextChoices = if (choice.updateReason) current.choiceStates else current.choiceStates + (stateKey to optimistic)
                    current.copy(
                        choiceStates = nextChoices,
                        feedbackSyncEpoch = current.feedbackSyncEpoch + 1,
                    )
                }
            }
            return
        }
        feedbackMutationSeq += 1
        val token = feedbackMutationSeq
        pendingChoiceMutations[stateKey] = token
        _state.update { current ->
            current.copy(choiceStates = current.choiceStates + (stateKey to optimistic))
        }
        scope.launch {
            try {
                val response = withContext(Dispatchers.IO) {
                    api.respondToChoice(connection, credential, choice)
                }
                _state.update { current ->
                    var next = current
                    if (pendingChoiceMutations[stateKey] == token) {
                        pendingChoiceMutations.remove(stateKey)
                        response.choiceState?.let { authoritative ->
                            next = next.copy(choiceStates = next.choiceStates + (stateKey to authoritative))
                        }
                        next = next.copy(feedbackSyncEpoch = next.feedbackSyncEpoch + 1)
                    }
                    response.run?.takeIf { it.runID.isNotEmpty() }?.let { run ->
                        next = next.copy(runs = next.runs + (run.runID to run))
                    }
                    next
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                val legacyMissingRoute = isLegacyMissingFeedbackRoute(error)
                if (legacyMissingRoute) {
                    chatFeedbackCapabilityChecked = true
                    if (choice.disposition == "proceed" &&
                        choice.sendReply &&
                        choice.replyText.isNotBlank()
                    ) {
                        if (pendingChoiceMutations[stateKey] == token) {
                            pendingChoiceMutations.remove(stateKey)
                            _state.update { current ->
                                current.copy(
                                    choiceStates = current.choiceStates + (stateKey to optimistic),
                                    chatFeedbackSupported = false,
                                    feedbackSyncEpoch = current.feedbackSyncEpoch + 1,
                                )
                            }
                        }
                        sendQuickReply(choice.replyText)
                        return@launch
                    }
                }
                if (pendingChoiceMutations[stateKey] == token) {
                    pendingChoiceMutations.remove(stateKey)
                    _state.update { current ->
                        val reverted = if (previous != null) {
                            current.choiceStates + (stateKey to previous)
                        } else {
                            current.choiceStates - stateKey
                        }
                        current.copy(
                            choiceStates = reverted,
                            chatFeedbackSupported = if (legacyMissingRoute) false else current.chatFeedbackSupported,
                            feedbackSyncEpoch = current.feedbackSyncEpoch + 1,
                        )
                    }
                }
            }
        }
    }

    private fun isLegacyMissingFeedbackRoute(error: Exception): Boolean {
        if (chatFeedbackCapabilityChecked) return false
        val httpError = error as? AgentHttpException ?: return false
        return httpError.status == 404 && !httpError.isDomainNotFound
    }

    fun loadOlderPage(limit: Int = 50) {
        if (olderPageJob?.isActive == true) return
        val before = _state.value.olderMessagesBefore ?: return
        _state.update { it.copy(loadingOlderMessages = true, olderMessagesError = null) }
        olderPageJob = scope.launch {
            try {
                val page = withContext(Dispatchers.IO) {
                    api.conversationMessagesBefore(connection, credential, before = before, limit = limit)
                }
                _state.update { current ->
                    val mergedMessages = (current.messages + page.data)
                        .distinctBy { it.id }
                        .sortedBy { it.seq }
                    val mergedFeedback = current.messageFeedback.toMutableMap()
                    page.messageFeedback.forEach { (id, reaction) ->
                        if (id !in pendingFeedbackMutations) mergedFeedback[id] = reaction
                    }
                    val mergedChoices = current.choiceStates.toMutableMap()
                    page.choiceStates.forEach { (key, state) ->
                        if (key !in pendingChoiceMutations) mergedChoices[key] = state
                    }
                    current.copy(
                        messages = mergedMessages,
                        messageFeedback = mergedFeedback,
                        choiceStates = mergedChoices,
                        olderMessagesBefore = if (page.hasMore && page.data.isNotEmpty() && page.nextCursor < before) page.nextCursor else null,
                        loadingOlderMessages = false,
                        olderMessagesError = null,
                    )
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                _state.update {
                    it.copy(loadingOlderMessages = false, olderMessagesError = error.message ?: "load failed")
                }
            } finally {
                olderPageJob = null
            }
        }
    }

    private fun scheduleIncrementalFeedbackRefresh() {
        if (feedbackRefreshJob?.isActive == true) {
            feedbackRefreshPending = true
            return
        }
        feedbackRefreshJob = scope.launch {
            try {
                do {
                    feedbackRefreshPending = false
                    refreshFeedbackIncremental()
                } while (feedbackRefreshPending && isActive)
            } finally {
                feedbackRefreshJob = null
                feedbackRefreshPending = false
            }
        }
    }

    private suspend fun refreshFeedbackIncremental() {
        try {
            repeat(10) {
                val cursorBefore = feedbackServerTs
                val snap = withContext(Dispatchers.IO) {
                    api.fetchConversationFeedback(connection, credential, afterTs = cursorBefore)
                }
                _state.update { current ->
                    val nextFeedback = current.messageFeedback.toMutableMap()
                    snap.messageFeedback.forEach { (id, reaction) ->
                        if (id !in pendingFeedbackMutations) nextFeedback[id] = reaction
                    }
                    snap.clearedMessageIDs.forEach { id ->
                        if (id !in pendingFeedbackMutations) nextFeedback.remove(id)
                    }
                    val nextChoices = current.choiceStates.toMutableMap()
                    snap.choiceStates.forEach { (key, state) ->
                        if (key !in pendingChoiceMutations) nextChoices[key] = state
                    }
                    current.copy(messageFeedback = nextFeedback, choiceStates = nextChoices)
                }
                snap.serverTs?.let { ts ->
                    feedbackServerTs = maxOf(feedbackServerTs ?: 0.0, ts)
                }
                val nextTs = snap.serverTs
                if (!snap.hasMore || nextTs == null || nextTs <= (cursorBefore ?: -1.0)) {
                    return
                }
            }
        } catch (error: CancellationException) {
            throw error
        } catch (_: Exception) {
            // Best-effort sync; next snapshot or invalidation reconciles cleanly.
        }
    }

    private fun prepareAttachmentsForSend(
        operationID: String,
        attachments: List<AgentAttachment>,
    ): List<AgentAttachment> {
        if (attachments.none { it.data != null && it.assetSha256 == null }) return attachments
        val inlineImageTotal = attachments
            .filter { it.kind == "image" && it.assetSha256 == null && it.data != null }
            .sumOf { it.byteCount }
        val legacyInlineAllowed = attachments.all { item ->
            if (item.data == null || item.assetSha256 != null) true
            else item.kind == "image" &&
                item.mediaType.lowercase(Locale.ROOT) in setOf("image/jpeg", "image/png") &&
                item.byteCount <= AgentAttachment.MAX_INLINE_LEGACY_IMAGE_BYTES
        } && inlineImageTotal <= AgentAttachment.MAX_INLINE_LEGACY_TOTAL_IMAGE_BYTES

        val uploaded = attachments.toMutableList()
        for (index in uploaded.indices) {
            val item = uploaded[index]
            val rawBase64 = item.data
            if (rawBase64 == null || item.assetSha256 != null) {
                continue
            }
            val rawBytes = java.util.Base64.getDecoder().decode(rawBase64)
            try {
                val receipt = api.uploadConversationAttachment(
                    connection = connection,
                    credential = credential,
                    bytes = rawBytes,
                    mediaType = item.mediaType,
                    filename = item.name,
                    operationID = item.id,
                )
                uploaded[index] = item.copy(data = null, byteCount = receipt.byteCount, assetSha256 = receipt.assetSha256)
                val progress = uploaded.toList()
                var updatedOutgoing: OutgoingMessage? = null
                _state.update { current ->
                    updatedOutgoing = null
                    current.copy(
                        outgoing = current.outgoing.map { msg ->
                            if (msg.operationID == operationID) {
                                val next = msg.copy(attachments = progress)
                                updatedOutgoing = next
                                next
                            } else msg
                        },
                    )
                }
                updatedOutgoing?.let { msg ->
                    runCatching { checkpointSend(operationID, json.encodeToString(msg)) }
                }
            } catch (error: AgentHttpException) {
                if (error.status == 404 && legacyInlineAllowed) {
                    return attachments
                }
                throw error
            }
        }
        return uploaded
    }

    private fun dispatch(outgoing: OutgoingMessage) {
        val token = synchronized(dispatchLock) {
            if (dispatching.containsKey(outgoing.operationID)) return
            UUID.randomUUID().also { dispatching[outgoing.operationID] = it }
        }
        launchDispatch(outgoing, token)
    }

    private fun launchDispatch(outgoing: OutgoingMessage, token: UUID) {
        scope.launch {
            try {
                val run = withContext(Dispatchers.IO) {
                    val prepared = prepareAttachmentsForSend(outgoing.operationID, outgoing.attachments)
                    api.sendMessage(connection, credential, outgoing.content, outgoing.operationID, prepared)
                }
                // The Mac durably accepted this operation. A lost response replays the same ID.
                withContext(Dispatchers.IO) { checkpointSend(outgoing.operationID, null) }
                synchronized(dispatchLock) {
                    if (dispatching[outgoing.operationID] == token) {
                        dispatching.remove(outgoing.operationID)
                    }
                    _state.update { current ->
                        current.copy(
                            outgoing = current.outgoing.map {
                                if (it.operationID == outgoing.operationID) it.copy(runID = run.runID) else it
                            },
                            runs = current.runs + (run.runID to run),
                        )
                    }
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                val message = error.message ?: "send failed"
                val referenceChanged = message.contains("recording_reference_changed")
                val retryOnReconnect = error !is AgentHttpException || error.status in setOf(408, 429) || error.status >= 500
                var checkpointFailure: String? = null
                if (!retryOnReconnect) {
                    try {
                        withContext(Dispatchers.IO) {
                            val latest = _state.value.outgoing.firstOrNull { it.operationID == outgoing.operationID } ?: outgoing
                            val failed = latest.copy(failed = true, failure = message, retryOnReconnect = false)
                            checkpointSend(outgoing.operationID, json.encodeToString(failed))
                        }
                    } catch (error: CancellationException) {
                        throw error
                    } catch (error: Exception) {
                        checkpointFailure = error.message ?: message
                    }
                }
                synchronized(dispatchLock) {
                    if (dispatching[outgoing.operationID] != token) return@synchronized
                    dispatching.remove(outgoing.operationID)
                    _state.update { current ->
                        current.copy(
                            outgoing = current.outgoing.map {
                                if (it.operationID == outgoing.operationID) {
                                    it.copy(failed = true, failure = message, retryOnReconnect = retryOnReconnect)
                                } else it
                            },
                            failure = checkpointFailure ?: if (referenceChanged) current.failure else message,
                            recordingReferenceFailure = current.recordingReferenceFailure || referenceChanged,
                        )
                    }
                }
            } finally {
                synchronized(dispatchLock) {
                    if (dispatching[outgoing.operationID] == token) {
                        dispatching.remove(outgoing.operationID)
                    }
                }
            }
        }
    }

    private suspend fun loadSnapshot() {
        _state.update { it.copy(loading = true, connection = ConnectionState.Connecting) }
        try {
            val snapshot = withContext(Dispatchers.IO) { api.conversationSnapshot(connection, credential) }
            var resolvedFeedbackCap: Boolean? = null
            if (!chatFeedbackCapabilityChecked) {
                if (snapshot.feedbackServerTs != null) {
                    // Snapshot already proves chat_feedback support; skip serial /capabilities RTT (§5).
                    chatFeedbackCapabilityChecked = true
                    resolvedFeedbackCap = true
                } else {
                    val caps = withContext(Dispatchers.IO) {
                        runCatching { api.capabilities(connection, credential) }.getOrNull()
                    }
                    if (caps != null) {
                        chatFeedbackCapabilityChecked = true
                        resolvedFeedbackCap = caps.features.chatFeedback == true
                    }
                }
            }
            snapshot.feedbackServerTs?.let { ts ->
                feedbackServerTs = maxOf(feedbackServerTs ?: 0.0, ts)
            }
            val echoed = snapshot.messages.data.mapNotNull { it.operationID }.toSet()
            val acknowledged = _state.value.outgoing.filter { it.operationID in echoed }
            withContext(Dispatchers.IO) { acknowledged.forEach { checkpointSend(it.operationID, null) } }
            _state.update { current ->
                val sortedMessages = snapshot.messages.data.sortedBy { it.seq }
                val incomingFeedback = snapshot.messageFeedback.ifEmpty { snapshot.messages.messageFeedback }
                val incomingChoices = snapshot.choiceStates.ifEmpty { snapshot.messages.choiceStates }
                val mergedFeedback = incomingFeedback.toMutableMap()
                pendingFeedbackMutations.keys.forEach { id ->
                    val localVal = current.messageFeedback[id]
                    if (localVal != null) mergedFeedback[id] = localVal else mergedFeedback.remove(id)
                }
                val mergedChoices = incomingChoices.toMutableMap()
                pendingChoiceMutations.keys.forEach { key ->
                    val localVal = current.choiceStates[key]
                    if (localVal != null) mergedChoices[key] = localVal else mergedChoices.remove(key)
                }
                current.copy(
                    conversationID = snapshot.conversationID,
                    messages = sortedMessages,
                    runs = snapshot.runs.associateBy { it.runID },
                    works = snapshot.backgroundWork,
                    messageStates = snapshot.messageStates,
                    messageFeedback = mergedFeedback,
                    choiceStates = mergedChoices,
                    chatFeedbackSupported = resolvedFeedbackCap ?: current.chatFeedbackSupported,
                    providerNotice = snapshot.providerNotice ?: current.providerNotice,
                    cursor = maxOf(current.cursor, snapshot.cursor),
                    olderMessagesBefore = if (snapshot.messages.hasMore) sortedMessages.minOfOrNull { it.seq } else null,
                    loadingOlderMessages = false,
                    olderMessagesError = null,
                    outgoing = current.outgoing.filterNot { it.operationID in echoed },
                    loading = false,
                    connection = ConnectionState.Ready,
                    failure = null,
                )
            }
            _state.value.outgoing.filter { it.runID == null && (!it.failed || it.retryOnReconnect) }.forEach(::dispatch)
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            val auth = (error as? AgentHttpException)?.status == 401
            _state.update {
                it.copy(
                    loading = false,
                    connection = if (auth) ConnectionState.AuthenticationRequired else ConnectionState.Unavailable,
                    failure = error.message,
                )
            }
        }
    }

    private suspend fun subscribeLoop() {
        var backoff = 250L
        while (scope.isActive) {
            if (subscriptionStarted.not()) subscriptionStarted = true
            try {
                api.subscribe(connection, credential, _state.value.cursor).collect { event ->
                    if (event.kind == "ready" && _state.value.connection in setOf(ConnectionState.Retrying, ConnectionState.Unavailable)) {
                        loadSnapshot()
                    }
                    apply(event)
                }
                delay(250)
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                val message = error.message.orEmpty()
                if (message.contains("401")) {
                    _state.update { it.copy(connection = ConnectionState.AuthenticationRequired) }
                    return
                }
                _state.update {
                    it.copy(
                        connection = if (it.connection == ConnectionState.AuthenticationRequired) {
                            it.connection
                        } else ConnectionState.Retrying,
                    )
                }
                delay(backoff)
                backoff = min(5_000L, backoff * 2)
            }
        }
    }

    private suspend fun apply(event: ConversationEvent) {
        if (event.kind == "message.created") {
            val echoed = event.message?.operationID
            if (echoed != null && _state.value.outgoing.any { it.operationID == echoed }) {
                withContext(Dispatchers.IO) { checkpointSend(echoed, null) }
            }
        }
        if (event.kind == "ready" || event.kind == "heartbeat") {
            _state.update { it.copy(connection = ConnectionState.Ready) }
            return
        }
        if (event.kind == "resource.changed") {
            _state.update { it.copy(connection = ConnectionState.Ready) }
            val resource = event.resource
            if (resource == "chat_feedback") {
                scheduleIncrementalFeedbackRefresh()
            }
            if (!resource.isNullOrBlank()) {
                onResourceInvalidated(resource)
            }
            return
        }
        val cursor = event.cursor
        _state.update { current ->
            if (cursor != null && cursor <= current.cursor) return@update current
            var next = current.copy(cursor = cursor ?: current.cursor)
            event.providerNotice?.let { next = next.copy(providerNotice = it) }
            event.messageStates?.let { next = next.copy(messageStates = next.messageStates + it) }
            event.backgroundWork?.let { next = next.copy(works = it) }
            when (event.kind) {
                "message.created" -> event.message?.let { message ->
                    val echoed = message.operationID
                    val outgoing = next.outgoing.filterNot { it.operationID == echoed }
                    val messages = (next.messages.filterNot { it.id == message.id } + message)
                        .sortedBy { it.seq }
                    next = next.copy(messages = messages, outgoing = outgoing)
                    if (message.role == "assistant" && message.runID != null) {
                        next = next.copy(streaming = next.streaming - message.runID)
                    }
                }
                "run.updated" -> event.run?.let { run ->
                    next = next.copy(runs = next.runs + (run.runID to run))
                }
                "run.event" -> event.runEvent?.let { value -> next = applyRunEvent(next, value) }
            }
            next.copy(connection = ConnectionState.Ready)
        }
    }

    private fun applyRunEvent(current: ConversationState, event: AgentRunEvent): ConversationState {
        val runID = event.runID
        if (runID.isEmpty()) return current
        val previous = current.streaming[runID].orEmpty()
        val text = when (event.event) {
            "message.delta" -> previous + event.delta.orEmpty()
            "message.interim" -> event.text ?: previous
            else -> previous
        }
        val run = current.runs[runID]
        val terminal = event.event in setOf("run.completed", "run.failed", "run.cancelled", "run.interrupted")
        val updatedRun = when {
            run == null && terminal -> AgentRun(runID = runID, status = terminalStatus(event.event))
            run != null && terminal -> run.copy(status = terminalStatus(event.event))
            else -> run
        }
        return current.copy(
            streaming = if (text.isNotEmpty()) current.streaming + (runID to text) else current.streaming,
            runs = if (updatedRun != null) current.runs + (runID to updatedRun) else current.runs,
        )
    }

    private fun terminalStatus(event: String): String = when (event) {
        "run.completed" -> "completed"
        "run.failed" -> "failed"
        "run.cancelled" -> "cancelled"
        "run.interrupted" -> "interrupted"
        else -> "running"
    }

    fun renderPayload(dark: Boolean, scale: Double, reduceMotion: Boolean, headerInset: Double = 0.0): String {
        val current = _state.value
        val remoteRows = mutableListOf<RenderMessage>()
        val remoteAnchors = mutableListOf<Pair<Int, Double?>>()
        val confirmedAssistantRuns = current.messages
            .filter { it.role == "assistant" }
            .mapNotNull { it.runID }
            .toSet()
        for (message in current.messages) {
            if (message.role !in setOf("user", "assistant", "system")) continue
            val blocks = renderBlocks(message)
            val sentAtMs = message.createdAt.takeIf { it > 0 }?.times(1_000)
            remoteRows += RenderMessage(
                id = message.id,
                turnID = message.runID ?: if (message.role == "user") message.operationID ?: message.id else message.id,
                role = message.role,
                state = "complete",
                blocks = blocks,
                sentAtMs = sentAtMs,
                delivery = if (message.role == "user") receipt(message) else null,
                reaction = if (message.role == "assistant") current.messageFeedback[message.id] else null,
            )
            remoteAnchors += message.seq to sentAtMs
        }
        val insertedFailedBuckets = mutableMapOf<Int, MutableList<RenderMessage>>()
        val tailOutgoing = mutableListOf<RenderMessage>()
        for (outgoing in current.outgoing) {
            if (current.messages.any { it.operationID == outgoing.operationID }) continue
            val blocks = buildList {
                outgoing.attachments.forEach { add(attachmentBlock("${outgoing.operationID}:${it.id}", it)) }
                if (outgoing.content.isNotEmpty() || isEmpty()) {
                    add(RenderBlock(id = "${outgoing.operationID}:text", type = "text", text = outgoing.content))
                }
            }
            val row = RenderMessage(
                id = "local-${outgoing.operationID}",
                turnID = outgoing.operationID,
                role = "user",
                state = "complete",
                blocks = blocks,
                sentAtMs = outgoing.createdAt * 1_000,
                delivery = if (outgoing.failed) "failed" else receipt(outgoing),
                deliveryError = outgoing.failure,
            )
            if (outgoing.failed) {
                val anchorSeq = outgoing.afterMessageSeq
                val index = if (anchorSeq != null) {
                    val lastBeforeOrAt = remoteAnchors.indexOfLast { it.first <= anchorSeq }
                    if (lastBeforeOrAt >= 0) lastBeforeOrAt + 1 else 0
                } else {
                    val createdMs = outgoing.createdAt * 1_000
                    val firstNewer = remoteAnchors.indexOfFirst { (_, sentAtMs) -> sentAtMs != null && sentAtMs > createdMs }
                    if (firstNewer >= 0) firstNewer else remoteRows.size
                }
                if (index < remoteRows.size) {
                    insertedFailedBuckets.getOrPut(index) { mutableListOf() }.add(row)
                } else {
                    tailOutgoing += row
                }
            } else {
                tailOutgoing += row
            }
        }
        val rendered = mutableListOf<RenderMessage>()
        for (index in remoteRows.indices) {
            insertedFailedBuckets[index]?.let { rendered += it }
            rendered += remoteRows[index]
        }
        rendered += tailOutgoing
        for (run in current.runs.values) {
            val text = current.streaming[run.runID].orEmpty()
            if (text.isEmpty() || run.runID in confirmedAssistantRuns) continue
            rendered += RenderMessage(
                id = "${run.runID}:streaming",
                turnID = run.runID,
                role = "assistant",
                state = if (run.isTerminal) "complete" else "streaming",
                blocks = listOf(RenderBlock(id = "${run.runID}:text", type = "text", text = text)),
                sentAtMs = run.createdAt?.times(1_000),
            )
        }
        val lastUser = rendered.indexOfLast { it.role == "user" }
        val waiting = lastUser >= 0 &&
            rendered[lastUser].delivery in setOf("delivered", "read") &&
            rendered.drop(lastUser + 1).none { it.role == "assistant" }
        val payload = ChatRenderPayload(
            sessionID = connection.assistantID,
            locale = renderLocale(),
            messages = rendered,
            busy = current.busy,
            waitingForReply = waiting,
            hasOlderMessages = current.hasOlderMessages,
            loadingOlderMessages = current.loadingOlderMessages,
            olderMessagesError = current.olderMessagesError,
            messageFeedback = current.messageFeedback,
            choiceStates = current.choiceStates,
            chatFeedbackSupported = current.chatFeedbackSupported,
            feedbackSyncEpoch = current.feedbackSyncEpoch,
            readingPosition = readingPosition(),
            appearance = RenderAppearance(
                dark = dark,
                reduceMotion = reduceMotion,
                scale = scale,
                headerInset = headerInset,
                platform = "android",
            ),
        )
        return json.encodeToString(ChatRenderPayload.serializer(), payload)
    }

    private fun renderBlocks(message: ConversationMessage): List<RenderBlock> = buildList {
        message.attachments?.forEach { add(attachmentBlock("${message.id}:${it.id}", it)) }
        if (message.content.isNotEmpty() || isEmpty()) {
            add(RenderBlock(id = "${message.id}:text", type = "text", text = message.content))
        }
    }

    private fun attachmentBlock(id: String, item: AgentAttachment): RenderBlock {
        val preview = item.preview?.let { "data:image/jpeg;base64,$it" }
        return RenderBlock(
            id = id,
            type = "attachment",
            name = item.name,
            preview = preview,
            kind = item.kind,
            format = displayFormat(item),
            size = displaySize(item.byteCount),
            attachmentID = item.id,
        )
    }

    private fun displayFormat(item: AgentAttachment): String {
        val subtype = item.mediaType.substringAfter('/', "").uppercase(Locale.ROOT)
        if (subtype.isNotEmpty()) return subtype
        return item.name.substringAfterLast('.', "").uppercase(Locale.ROOT)
    }

    private fun displaySize(bytes: Int): String = when {
        bytes >= 1_048_576 -> String.format(Locale.US, "%.1f MB", bytes / 1_048_576.0)
        bytes >= 1_024 -> String.format(Locale.US, "%.1f KB", bytes / 1_024.0)
        else -> "$bytes B"
    }

    private fun receipt(message: ConversationMessage): String? {
        val state = currentState(message.id) ?: message.deliveryState
        if (state == "not_applied") return "failed"
        if (state == "applied") return "read"
        val run = message.runID?.let { _state.value.runs[it] }
        if (run != null) return receipt(run, state)
        return when (state) {
            "read" -> "read"
            "delivered" -> "delivered"
            else -> null
        }
    }

    private fun receipt(outgoing: OutgoingMessage): String? {
        if (outgoing.failed) return "failed"
        val run = outgoing.runID?.let { _state.value.runs[it] } ?: return null
        return receipt(run, null)
    }

    private fun receipt(run: AgentRun, messageState: String?): String? {
        if (run.deliveryState == "not_applied" || run.status == "not_applied" || messageState == "not_applied") {
            return "failed"
        }
        if (run.deliveryState == "applied") return "read"
        if (run.deliveryState in setOf("pending", "steering")) return "delivered"
        if (messageState in setOf("pending", "steering")) return "delivered"
        if (run.executionGeneration != null ||
            run.status in setOf(
                "running", "waiting_for_approval", "waiting_for_input",
                "waiting_for_computer", "stopping", "completed",
            )
        ) {
            return "read"
        }
        return "delivered"
    }

    private fun currentState(messageID: String): String? = _state.value.messageStates[messageID]

    private fun readingPosition(): JsonObject? {
        val raw = loadReadingPosition() ?: return null
        return runCatching { json.parseToJsonElement(raw).jsonObject }.getOrNull()
    }

    fun saveReadingPosition(value: String?) {
        saveReadingPosition.invoke(value)
    }

    private fun renderLocale(): String = when (Locale.getDefault().language) {
        "zh" -> "zh-Hans"
        "ja" -> "ja"
        "ko" -> "ko"
        else -> "en"
    }
}

private fun Base64.decodeOrNull(value: String): ByteArray? =
    runCatching { Base64.decode(value, Base64.DEFAULT) }.getOrNull()
