package com.momoagent.android.remote

import com.momoagent.android.data.AgentApi
import com.momoagent.android.data.AgentConnection
import com.momoagent.android.data.AgentHttpException
import com.momoagent.android.data.AgentLink
import com.momoagent.android.data.ContextMemory
import com.momoagent.android.data.ContextSource
import com.momoagent.android.data.ContextSpan
import com.momoagent.android.data.ContextWindow
import com.momoagent.android.data.LearnedPreferencesCounts
import com.momoagent.android.data.LearnedPreferencesResponse
import com.momoagent.android.data.RecordingLink
import com.momoagent.android.data.parseAgentLink
import java.io.IOException
import java.util.UUID
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive

data class TranscriptDetail(
    val source: ContextSource,
    val window: ContextWindow? = null,
    val text: String = "",
    val spans: List<ContextSpan> = emptyList(),
    val nextOffset: Int? = null,
    val complete: Boolean = false,
)

data class TranscriptSearchHit(
    val source: ContextSource,
    val window: ContextWindow,
    val snippet: String,
)

sealed interface RecordingLinkResult {
    data class Found(
        val source: ContextSource,
        val span: ContextSpan,
        val window: ContextWindow?,
    ) : RecordingLinkResult
    data object Missing : RecordingLinkResult
    data object Changed : RecordingLinkResult
    data class Failed(val message: String) : RecordingLinkResult
}

sealed interface MemoryLinkResult {
    data class Found(val memory: ContextMemory) : MemoryLinkResult
    data object Missing : MemoryLinkResult
    data class Failed(val message: String) : MemoryLinkResult
}

data class ContextState(
    val memories: List<ContextMemory> = emptyList(),
    val sources: List<ContextSource> = emptyList(),
    val memoriesLoading: Boolean = true,
    val sourcesLoading: Boolean = true,
    val memoriesFailure: String? = null,
    val sourcesFailure: String? = null,
    val detail: TranscriptDetail? = null,
    val detailLoading: Boolean = false,
    val detailFailure: String? = null,
    val searchQuery: String = "",
    val searchHits: List<TranscriptSearchHit> = emptyList(),
    val searchLoading: Boolean = false,
    val searchFailure: String? = null,
    val learnedPreferences: LearnedPreferencesResponse = LearnedPreferencesResponse(),
    val learnedPreferencesLoading: Boolean = false,
    val learnedPreferencesLoaded: Boolean = false,
    val learnedPreferencesFailure: String? = null,
    val learnedPreferencesActionError: String? = null,
    val locallyRevokedPreferenceIDs: Set<String> = emptySet(),
    val busyPreferenceIDs: Set<String> = emptySet(),
)

/** Read-only view of the Mac context APIs used by the Memory and Transcripts tabs. */
class ContextStore(
    private val api: AgentApi,
    private val scope: CoroutineScope,
    private val connection: AgentConnection,
    private val credential: String,
) {
    private val _state = MutableStateFlow(ContextState())
    val state: StateFlow<ContextState> = _state
    private var memoriesJob: Job? = null
    private var learnedPreferencesJob: Job? = null
    private var sourcesJob: Job? = null
    private var detailJob: Job? = null
    private var searchJob: Job? = null
    private var detailRequest = 0
    private var searchGeneration = 0
    private val fullSources = LinkedHashMap<String, TranscriptDetail>()

    fun loadAll() {
        loadMemories()
        loadLearnedPreferences()
        loadSources()
    }

    fun refresh() = loadAll()

    fun loadMemories() {
        memoriesJob?.cancel()
        memoriesJob = scope.launch {
            _state.update { it.copy(memoriesLoading = true, memoriesFailure = null) }
            try {
                val items = fetchMemories()
                _state.update {
                    it.copy(memories = items, memoriesLoading = false, memoriesFailure = null)
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                _state.update { it.copy(memoriesLoading = false, memoriesFailure = error.message) }
            }
        }
    }

    fun loadLearnedPreferences() {
        learnedPreferencesJob?.cancel()
        learnedPreferencesJob = scope.launch {
            _state.update { it.copy(learnedPreferencesLoading = true, learnedPreferencesFailure = null) }
            try {
                val fetched = withContext(Dispatchers.IO) {
                    api.fetchLearnedPreferences(connection, credential)
                }
                _state.update { current ->
                    val fetchedIDs = fetched.items.map { it.id }.toSet()
                    val keptRevoked = current.learnedPreferences.items.filter {
                        it.id in current.locallyRevokedPreferenceIDs && it.id !in fetchedIDs
                    }
                    current.copy(
                        learnedPreferences = fetched.copy(items = fetched.items + keptRevoked),
                        learnedPreferencesLoading = false,
                        learnedPreferencesLoaded = true,
                        learnedPreferencesFailure = null,
                        learnedPreferencesActionError = null,
                    )
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                _state.update {
                    it.copy(
                        learnedPreferencesLoading = false,
                        learnedPreferencesFailure = error.message,
                    )
                }
            }
        }
    }

    fun clearLearnedPreferenceError() {
        _state.update { it.copy(learnedPreferencesActionError = null) }
    }

    private fun extractPreferenceActionError(error: Exception): String {
        if (error is AgentHttpException) {
            val raw = error.message.orEmpty().substringAfter("HTTP ${error.status}: ", "").trim()
            val parsed = runCatching {
                val root = Json.parseToJsonElement(raw).jsonObject
                root["error"]?.jsonObject?.get("message")?.jsonPrimitive?.content
                    ?: root["message"]?.jsonPrimitive?.content
            }.getOrNull()?.trim()
            if (!parsed.isNullOrEmpty()) return parsed
        }
        return ""
    }

    fun decideLearnedPreferenceProposal(proposalID: String, action: String) {
        if (proposalID.isBlank() || action !in setOf("approve", "reject")) return
        if (proposalID in _state.value.busyPreferenceIDs) return
        _state.update {
            it.copy(
                busyPreferenceIDs = it.busyPreferenceIDs + proposalID,
                learnedPreferencesActionError = null,
            )
        }
        val operationID = UUID.randomUUID().toString().lowercase()
        scope.launch {
            try {
                val result = withContext(Dispatchers.IO) {
                    api.decideLearnedPreferenceProposal(connection, credential, proposalID, action, operationID)
                }
                _state.update { current ->
                    val nextProposals = current.learnedPreferences.pendingProposals.filterNot { it.id == proposalID }
                    val nextItems = buildList {
                        result.item?.let { add(it) }
                        current.learnedPreferences.items
                            .filterNot { it.id == result.item?.id }
                            .forEach { add(it) }
                    }
                    val nextRevoked = result.item?.let { current.locallyRevokedPreferenceIDs - it.id }
                        ?: current.locallyRevokedPreferenceIDs
                    val nextCounts = LearnedPreferencesCounts(
                        pending = nextProposals.size,
                        active = nextItems.count { it.id !in nextRevoked && it.status == "active" },
                        observing = nextItems.count { it.id !in nextRevoked && it.status == "observing" },
                    )
                    current.copy(
                        learnedPreferences = LearnedPreferencesResponse(nextProposals, nextItems, nextCounts),
                        locallyRevokedPreferenceIDs = nextRevoked,
                        learnedPreferencesActionError = null,
                    )
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                val msg = extractPreferenceActionError(error)
                _state.update { it.copy(learnedPreferencesActionError = msg) }
            } finally {
                _state.update { it.copy(busyPreferenceIDs = it.busyPreferenceIDs - proposalID) }
            }
        }
    }

    fun editLearnedPreference(ruleID: String, ruleText: String, onDone: (Boolean) -> Unit = {}) {
        val trimmed = ruleText.trim()
        if (ruleID.isBlank() || trimmed.isEmpty() || trimmed.length > 400) {
            onDone(false)
            return
        }
        if (ruleID in _state.value.busyPreferenceIDs) {
            onDone(false)
            return
        }
        _state.update {
            it.copy(
                busyPreferenceIDs = it.busyPreferenceIDs + ruleID,
                learnedPreferencesActionError = null,
            )
        }
        val operationID = UUID.randomUUID().toString().lowercase()
        scope.launch {
            var succeeded = false
            try {
                val result = withContext(Dispatchers.IO) {
                    api.editLearnedPreference(connection, credential, ruleID, trimmed, operationID)
                }
                _state.update { current ->
                    val nextItems = current.learnedPreferences.items.map { item ->
                        if (item.id == ruleID) {
                            result.item ?: item.copy(ruleText = trimmed, userEdited = true)
                        } else {
                            item
                        }
                    }
                    current.copy(
                        learnedPreferences = current.learnedPreferences.copy(items = nextItems),
                        learnedPreferencesActionError = null,
                    )
                }
                succeeded = true
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                succeeded = false
                val msg = extractPreferenceActionError(error)
                _state.update { it.copy(learnedPreferencesActionError = msg) }
            } finally {
                _state.update { it.copy(busyPreferenceIDs = it.busyPreferenceIDs - ruleID) }
                onDone(succeeded)
            }
        }
    }

    fun revokeLearnedPreference(ruleID: String, restore: Boolean) {
        if (ruleID.isBlank() || ruleID in _state.value.busyPreferenceIDs) return
        _state.update {
            it.copy(
                busyPreferenceIDs = it.busyPreferenceIDs + ruleID,
                learnedPreferencesActionError = null,
            )
        }
        val operationID = UUID.randomUUID().toString().lowercase()
        scope.launch {
            try {
                val result = withContext(Dispatchers.IO) {
                    api.revokeLearnedPreference(connection, credential, ruleID, restore, operationID)
                }
                _state.update { current ->
                    val nextRevoked = if (restore) {
                        current.locallyRevokedPreferenceIDs - ruleID
                    } else {
                        current.locallyRevokedPreferenceIDs + ruleID
                    }
                    val nextItems = current.learnedPreferences.items.map { item ->
                        if (item.id == ruleID) result.item ?: item else item
                    }
                    val nextCounts = LearnedPreferencesCounts(
                        pending = current.learnedPreferences.pendingProposals.size,
                        active = nextItems.count { it.id !in nextRevoked && it.status == "active" },
                        observing = nextItems.count { it.id !in nextRevoked && it.status == "observing" },
                    )
                    current.copy(
                        learnedPreferences = current.learnedPreferences.copy(items = nextItems, counts = nextCounts),
                        locallyRevokedPreferenceIDs = nextRevoked,
                        learnedPreferencesActionError = null,
                    )
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                val msg = extractPreferenceActionError(error)
                _state.update { it.copy(learnedPreferencesActionError = msg) }
            } finally {
                _state.update { it.copy(busyPreferenceIDs = it.busyPreferenceIDs - ruleID) }
            }
        }
    }

    fun loadSources() {
        sourcesJob?.cancel()
        sourcesJob = scope.launch {
            _state.update { it.copy(sourcesLoading = true, sourcesFailure = null) }
            try {
                val items = fetchSources()
                _state.update {
                    it.copy(sources = items, sourcesLoading = false, sourcesFailure = null)
                }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                _state.update { it.copy(sourcesLoading = false, sourcesFailure = error.message) }
            }
        }
    }

    private suspend fun fetchMemories(): List<ContextMemory> {
        val items = mutableListOf<ContextMemory>()
        var cursor: String? = null
        var revision: Long? = null
        do {
            val page = withContext(Dispatchers.IO) {
                api.contextMemories(connection, credential, after = cursor, revision = revision, limit = 200)
            }
            if (revision == null) revision = page.revision
            items += page.items
            cursor = page.nextCursor
            if (page.items.isEmpty()) break
        } while (cursor != null && items.size < 20_000)
        return items
    }

    private suspend fun fetchSources(): List<ContextSource> {
        val items = mutableListOf<ContextSource>()
        var cursor: String? = null
        do {
            val page = withContext(Dispatchers.IO) {
                api.contextSources(connection, credential, after = cursor, limit = 200)
            }
            items += page.items
            cursor = page.nextCursor
            if (page.items.isEmpty()) break
        } while (cursor != null && items.size < 20_000)
        return items
    }

    /**
     * Resolves a chat citation against the Mac. The link names a session and span,
     * while the data API identifies the source by its library/session id; the
     * citation URL returned with each span is the version/generation check.
     */
    suspend fun resolveRecordingLink(link: RecordingLink): RecordingLinkResult {
        var source = _state.value.sources.firstOrNull { it.matchesSession(link.sessionID) }
        if (source == null) {
            source = try {
                refreshSourcesAndFind(link.sessionID)
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                return RecordingLinkResult.Failed(error.message.orEmpty())
            }
        }
        if (source == null) return RecordingLinkResult.Missing

        var refreshed = false
        while (true) {
            val current = source ?: return RecordingLinkResult.Missing
            val detail = try {
                // A citation must observe the current source even when its text is cached.
                fetchFullSource(current)
            } catch (error: CancellationException) {
                throw error
            } catch (error: AgentHttpException) {
                when (error.status) {
                    404 -> {
                        evictSourceCache(current.id)
                        return RecordingLinkResult.Missing
                    }
                    409 -> {
                        evictSourceCache(current.id)
                        if (refreshed) return RecordingLinkResult.Changed
                        source = try {
                            refreshSourcesAndFind(link.sessionID)
                        } catch (error: CancellationException) {
                            throw error
                        } catch (error: Exception) {
                            return RecordingLinkResult.Failed(error.message.orEmpty())
                        } ?: return RecordingLinkResult.Missing
                        if (source.revision == current.revision) return RecordingLinkResult.Changed
                        refreshed = true
                        continue
                    }
                    else -> return RecordingLinkResult.Failed(error.message.orEmpty())
                }
            } catch (error: Exception) {
                if (!error.message.orEmpty().contains("Transcript changed", ignoreCase = true)) {
                    return RecordingLinkResult.Failed(error.message.orEmpty())
                }
                evictSourceCache(current.id)
                if (refreshed) return RecordingLinkResult.Changed
                source = try {
                    refreshSourcesAndFind(link.sessionID)
                } catch (error: CancellationException) {
                    throw error
                } catch (error: Exception) {
                    return RecordingLinkResult.Failed(error.message.orEmpty())
                } ?: return RecordingLinkResult.Missing
                if (source.revision == current.revision) return RecordingLinkResult.Changed
                refreshed = true
                continue
            }

            val span = detail.spans.firstOrNull { it.id.equals(link.spanID, ignoreCase = true) }
                ?: return RecordingLinkResult.Missing
            val citation = span.citationURL?.let(::parseAgentLink) as? AgentLink.Recording
                ?: return RecordingLinkResult.Changed
            if (citation.link != link) return RecordingLinkResult.Changed
            return RecordingLinkResult.Found(current, span, windowForSpan(current, detail.spans, span.id))
        }
    }

    private suspend fun refreshSourcesAndFind(sessionID: String): ContextSource? {
        val items = fetchSources()
        _state.update { it.copy(sources = items, sourcesLoading = false, sourcesFailure = null) }
        return items.firstOrNull { it.matchesSession(sessionID) }
    }

    suspend fun resolveMemoryLink(path: String): MemoryLinkResult {
        resolveMemoryPath(path, _state.value.memories)?.let { return MemoryLinkResult.Found(it) }
        return try {
            val items = fetchMemories()
            _state.update { it.copy(memories = items, memoriesLoading = false, memoriesFailure = null) }
            resolveMemoryPath(path, items)?.let { MemoryLinkResult.Found(it) }
                ?: MemoryLinkResult.Missing
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            MemoryLinkResult.Failed(error.message.orEmpty())
        }
    }

    private fun windowForSpan(
        source: ContextSource,
        spans: List<ContextSpan>,
        spanID: String,
    ): ContextWindow? {
        var position = 0
        for (span in spans) {
            val length = span.text.codePointCount(0, span.text.length)
            if (span.id.equals(spanID, ignoreCase = true)) {
                return source.windows.firstOrNull { position >= it.offset && position < it.end }
                    ?: source.windows.minByOrNull {
                        minOf(kotlin.math.abs(it.offset - position), kotlin.math.abs(it.end - position))
                    }
            }
            position += length + 1
        }
        return null
    }

    fun openSource(source: ContextSource, window: ContextWindow? = null) {
        detailRequest += 1
        val request = detailRequest
        detailJob?.cancel()
        val cached = synchronized(fullSources) { fullSources[cacheKey(source)] }
        if (cached != null) {
            _state.update {
                it.copy(
                    detail = cached.copy(window = window),
                    detailLoading = false,
                    detailFailure = null,
                )
            }
            return
        }
        _state.update {
            it.copy(
                detail = TranscriptDetail(source = source, window = window),
                detailLoading = true,
                detailFailure = null,
            )
        }
        detailJob = scope.launch {
            loadDetailPages(source, window, request, startOffset = 0, initial = TranscriptDetail(source, window))
        }
    }

    fun retryDetail() {
        val current = _state.value.detail ?: return
        detailRequest += 1
        val request = detailRequest
        detailJob?.cancel()
        _state.update { it.copy(detailLoading = true, detailFailure = null) }
        detailJob = scope.launch {
            loadDetailPages(current.source, current.window, request, current.nextOffset ?: 0, current)
        }
    }

    fun closeDetail() {
        detailRequest += 1
        detailJob?.cancel()
        detailJob = null
        _state.update {
            it.copy(detail = null, detailLoading = false, detailFailure = null)
        }
    }

    fun search(query: String) {
        val normalized = query.trim()
        searchJob?.cancel()
        searchGeneration += 1
        val generation = searchGeneration
        if (normalized.isEmpty()) {
            _state.update {
                it.copy(searchQuery = "", searchHits = emptyList(), searchLoading = false, searchFailure = null)
            }
            return
        }
        _state.update {
            it.copy(searchQuery = normalized, searchHits = emptyList(), searchLoading = true, searchFailure = null)
        }
        val sources = _state.value.sources
        searchJob = scope.launch {
            try {
                val hits = try {
                    val matches = withContext(Dispatchers.IO) { api.searchRecordings(connection, credential, normalized) }
                    val byID = sources.associateBy { it.id }
                    matches.map { match ->
                        val source = byID[match.sourceID]?.takeIf { it.revision == match.sourceRevision }
                            ?: ContextSource(id = match.sourceID, revision = match.sourceRevision, recordedAt = match.recordedAt)
                        val window = ContextWindow(id = match.spanID, sourceID = source.id, sourceRevision = source.revision,
                            recordedAt = match.recordedAt, offset = match.offset, end = match.end)
                        TranscriptSearchHit(source, window, listOfNotNull(match.speaker, match.text).joinToString(" · "))
                    }
                } catch (error: com.momoagent.android.data.AgentHttpException) {
                    if (error.status != 404) throw error
                    legacySearch(sources, normalized, generation)
                }
                if (generation != searchGeneration) return@launch
                _state.update { it.copy(searchHits = hits, searchLoading = false, searchFailure = null) }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                if (generation == searchGeneration) {
                    _state.update { it.copy(searchLoading = false, searchFailure = error.message) }
                }
            }
        }
    }

    private suspend fun legacySearch(sources: List<ContextSource>, normalized: String, generation: Int): List<TranscriptSearchHit> {
        val semaphore = Semaphore(4)
        return coroutineScope {
            sources.map { source ->
                async(Dispatchers.IO) { semaphore.withPermit { findHits(source, normalized, generation) } }
            }.awaitAll().flatten()
        }
    }

    private suspend fun findHits(source: ContextSource, query: String, generation: Int): List<TranscriptSearchHit> {
        // A body read failure must surface as a search failure, not as "no matches".
        val detail = loadFullSource(source)
        if (generation != searchGeneration) return emptyList()
        val windows = source.windows.ifEmpty { listOf(syntheticWindow(source)) }
        val sourceMatch = source.summary?.contains(query, ignoreCase = true) == true ||
            source.preview?.contains(query, ignoreCase = true) == true
        val hits = mutableListOf<TranscriptSearchHit>()
        for (window in windows) {
            val local = windowText(detail, window)
            val index = local.indexOf(query, ignoreCase = true)
            val direct = window.summary?.contains(query, ignoreCase = true) == true ||
                window.preview?.contains(query, ignoreCase = true) == true
            if (index < 0 && !direct) continue
            val snippet = if (index >= 0) {
                snippet(local, index, query.length)
            } else {
                window.summary ?: window.preview ?: source.summary ?: source.preview.orEmpty()
            }
            hits += TranscriptSearchHit(source, window, snippet)
        }
        if (hits.isEmpty() && sourceMatch) {
            val window = windows.first()
            hits += TranscriptSearchHit(source, window, source.summary ?: source.preview.orEmpty())
        }
        return hits
    }

    private fun windowText(detail: TranscriptDetail, window: ContextWindow): String {
        val start = utf16Length(detail.text, window.offset)
        val end = utf16Length(detail.text, window.end)
        if (start >= detail.text.length) return ""
        return detail.text.substring(start.coerceAtLeast(0), end.coerceIn(start, detail.text.length))
    }

    private fun snippet(text: String, index: Int, length: Int): String {
        val start = (index - 48).coerceAtLeast(0)
        val end = (index + length + 96).coerceAtMost(text.length)
        return text.substring(start, end).replace('\n', ' ').trim()
    }

    private fun syntheticWindow(source: ContextSource): ContextWindow = ContextWindow(
        id = source.id,
        sourceID = source.id,
        sourceRevision = source.revision,
        recordedAt = source.recordedAt,
        endAt = source.recordedAt,
        offset = 0,
        end = source.totalCharacters,
        totalCharacters = source.totalCharacters,
        preview = source.preview,
        summary = source.summary,
    )

    private suspend fun loadDetailPages(
        source: ContextSource,
        window: ContextWindow?,
        request: Int,
        startOffset: Int,
        initial: TranscriptDetail,
    ) {
        var offset = startOffset
        var text = initial.text
        val spans = LinkedHashMap<String, ContextSpan>()
        initial.spans.forEach { spans[it.id] = it }
        try {
            while (true) {
                val page = withContext(Dispatchers.IO) {
                    api.contextSource(connection, credential, source, offset = offset, limit = 24_000)
                }
                if (request != detailRequest) return
                if (page.sourceRevision.isNotEmpty() && source.revision.isNotEmpty() &&
                    page.sourceRevision != source.revision
                ) {
                    throw IOException("Transcript changed; reload the list")
                }
                text += page.text
                page.spans.forEach { spans.putIfAbsent(it.id, it) }
                val next = page.nextOffset
                val nextDetail = TranscriptDetail(
                    source = source,
                    window = window,
                    text = text,
                    spans = spans.values.toList(),
                    nextOffset = next,
                    complete = next == null,
                )
                _state.update {
                    if (request != detailRequest) it
                    else it.copy(
                        detail = nextDetail,
                        detailLoading = next != null,
                        detailFailure = null,
                    )
                }
                if (next == null || next <= offset) break
                offset = next
            }
            _state.update { if (request == detailRequest) it.copy(detailLoading = false) else it }
            val loaded = _state.value.detail
            if (loaded != null && loaded.complete && loaded.source.id == source.id) {
                synchronized(fullSources) {
                    fullSources[cacheKey(source)] = loaded
                    while (fullSources.size > 24) {
                        val oldest = fullSources.keys.firstOrNull() ?: break
                        fullSources.remove(oldest)
                    }
                }
            }
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            if (request == detailRequest) {
                _state.update { it.copy(detailLoading = false, detailFailure = error.message) }
            }
        }
    }

    private suspend fun loadFullSource(source: ContextSource): TranscriptDetail {
        synchronized(fullSources) { fullSources[cacheKey(source)] }?.let { return it }
        return fetchFullSource(source)
    }

    /** Always reads the current source revision; used when a citation must be verified. */
    private suspend fun fetchFullSource(source: ContextSource): TranscriptDetail {
        var offset = 0
        var text = ""
        val spans = LinkedHashMap<String, ContextSpan>()
        while (true) {
            val page = withContext(Dispatchers.IO) {
                api.contextSource(connection, credential, source, offset = offset, limit = 24_000)
            }
            if (page.sourceRevision.isNotEmpty() && source.revision.isNotEmpty() && page.sourceRevision != source.revision) {
                throw IOException("Transcript changed; reload the list")
            }
            text += page.text
            page.spans.forEach { spans.putIfAbsent(it.id, it) }
            val next = page.nextOffset
            if (next == null || next <= offset) break
            offset = next
        }
        val detail = TranscriptDetail(source, text = text, spans = spans.values.toList(), complete = true)
        synchronized(fullSources) {
            fullSources[cacheKey(source)] = detail
            while (fullSources.size > 24) {
                val oldest = fullSources.keys.firstOrNull() ?: break
                fullSources.remove(oldest)
            }
        }
        return detail
    }

    private fun evictSourceCache(sourceID: String) {
        synchronized(fullSources) {
            fullSources.keys.filter { it.startsWith("$sourceID@") }.forEach(fullSources::remove)
        }
    }

    private fun cacheKey(source: ContextSource): String = source.id + "@" + source.revision

    private fun ContextSource.matchesSession(sessionID: String): Boolean =
        id.substringAfterLast('/').equals(sessionID, ignoreCase = true)

    /** Number of UTF-16 units represented in the first [codePoints] code points. */
    fun utf16Length(text: String, codePoints: Int): Int {
        if (codePoints <= 0) return 0
        var units = 0
        var points = 0
        while (units < text.length && points < codePoints) {
            val isPair = Character.isHighSurrogate(text[units]) &&
                units + 1 < text.length && Character.isLowSurrogate(text[units + 1])
            units += if (isPair) 2 else 1
            points += 1
        }
        return units
    }
}
