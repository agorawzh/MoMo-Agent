package com.momoagent.android.ui

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.filled.ChevronRight
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Search
import androidx.compose.material.icons.outlined.AutoStories
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.Description
import androidx.compose.material.icons.outlined.Edit
import androidx.compose.material.icons.outlined.FormatQuote
import androidx.compose.material.icons.outlined.Tune
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.momoagent.android.R
import com.momoagent.android.data.ContextMemory
import com.momoagent.android.data.LearnedPreferenceItem
import com.momoagent.android.data.LearnedPreferenceProposal
import com.momoagent.android.remote.ContextState
import com.momoagent.android.remote.ContextStore

@Composable
fun MemoryScreen(
    contextStore: ContextStore?,
    onConnect: () -> Unit,
    onSettings: () -> Unit,
) {
    val palette = LocalMoMoPalette.current
    var selected by remember { mutableStateOf<ContextMemory?>(null) }
    var showingLearnedPreferences by rememberSaveable { mutableStateOf(false) }
    var query by rememberSaveable { mutableStateOf("") }

    if (contextStore != null && showingLearnedPreferences) {
        val state by contextStore.state.collectAsStateWithLifecycle()
        LearnedPreferencesPane(
            state = state,
            onBack = { showingLearnedPreferences = false },
            onReload = { contextStore.loadLearnedPreferences() },
            onDecideProposal = { id, action -> contextStore.decideLearnedPreferenceProposal(id, action) },
            onEditRule = { id, text, onDone -> contextStore.editLearnedPreference(id, text, onDone) },
            onRevokeRule = { id, restore -> contextStore.revokeLearnedPreference(id, restore) },
            onDismissActionError = { contextStore.clearLearnedPreferenceError() },
        )
        return
    }

    Column(modifier = Modifier.fillMaxSize()) {
        PageHeader(
            title = stringResource(R.string.memory_title),
            onRefresh = contextStore?.let {
                {
                    it.loadMemories()
                    it.loadLearnedPreferences()
                }
            },
            onSettings = onSettings,
        )
        if (contextStore == null) {
            EmptyPanel(
                title = stringResource(R.string.memory_no_notes),
                icon = Icons.Outlined.AutoStories,
                body = stringResource(R.string.memory_empty),
                action = stringResource(R.string.memory_connect),
                onAction = onConnect,
            )
        } else {
            val state by contextStore.state.collectAsStateWithLifecycle()
            val activePrefCount = state.learnedPreferences.items.count {
                it.id !in state.locallyRevokedPreferenceIDs && it.status == "active"
            }
            when {
                state.memoriesLoading && state.memories.isEmpty() -> {
                    Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                        CircularProgressIndicator(
                            modifier = Modifier.size(22.dp),
                            strokeWidth = 2.dp,
                            color = palette.muted,
                        )
                    }
                }
                state.memoriesFailure != null && state.memories.isEmpty() -> {
                    EmptyPanel(
                        title = stringResource(R.string.memory_failed),
                        body = state.memoriesFailure.orEmpty(),
                        action = stringResource(R.string.memory_refresh),
                        onAction = {
                            contextStore.loadMemories()
                            contextStore.loadLearnedPreferences()
                        },
                    )
                }
                state.memories.isEmpty() -> {
                    Column(modifier = Modifier.fillMaxSize()) {
                        LearnedPreferencesEntryRow(
                            activeCount = activePrefCount,
                            onClick = {
                                contextStore.loadLearnedPreferences()
                                showingLearnedPreferences = true
                            },
                            modifier = Modifier.padding(horizontal = 20.dp),
                        )
                        EmptyPanel(
                            title = stringResource(R.string.memory_no_notes),
                            icon = Icons.Outlined.AutoStories,
                            body = stringResource(R.string.memory_synced_empty),
                        )
                    }
                }
                else -> {
                    val learnedTitle = stringResource(R.string.learned_preferences_title)
                    val showLearnedRow = query.isBlank() || learnedTitle.contains(query, ignoreCase = true)
                    val filtered = state.memories.filter { memory ->
                        query.isBlank() ||
                            memory.text.contains(query, ignoreCase = true) ||
                            memory.kind.contains(query, ignoreCase = true) ||
                            memory.path?.contains(query, ignoreCase = true) == true
                    }
                    Column(modifier = Modifier.fillMaxSize()) {
                        MemorySearch(query = query, onQueryChange = { query = it })
                        if (filtered.isEmpty() && !showLearnedRow) {
                            Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                                Text(stringResource(R.string.memory_search_empty), style = MoMoType.body, color = palette.muted)
                            }
                        } else {
                            LazyColumn(
                                modifier = Modifier.fillMaxSize(),
                                contentPadding = PaddingValues(horizontal = 20.dp, vertical = 8.dp),
                            ) {
                                if (showLearnedRow) {
                                    item(key = "special:learned_preferences") {
                                        LearnedPreferencesEntryRow(
                                            activeCount = activePrefCount,
                                            onClick = {
                                                contextStore.loadLearnedPreferences()
                                                showingLearnedPreferences = true
                                            },
                                        )
                                    }
                                }
                                items(filtered, key = { it.id }) { memory ->
                                    MemoryCard(memory) { selected = memory }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    selected?.let { memory ->
        MemoryNoteDialog(memory) { selected = null }
    }
}

@Composable
private fun MemorySearch(query: String, onQueryChange: (String) -> Unit) {
    val palette = LocalMoMoPalette.current
    GlassSurface(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 16.dp, vertical = 4.dp),
        shape = RoundedCornerShape(50),
        contentPadding = PaddingValues(horizontal = 14.dp, vertical = 10.dp),
    ) {
        Row(modifier = Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Icon(Icons.Filled.Search, contentDescription = null, tint = palette.muted, modifier = Modifier.size(18.dp))
            Spacer(Modifier.size(8.dp))
            BasicTextField(
                value = query,
                onValueChange = onQueryChange,
                singleLine = true,
                textStyle = MoMoType.body.copy(color = palette.ink),
                cursorBrush = SolidColor(palette.ink),
                modifier = Modifier.weight(1f),
                decorationBox = { inner ->
                    Box {
                        if (query.isEmpty()) {
                            Text(stringResource(R.string.memory_search_hint), style = MoMoType.body, color = palette.muted)
                        }
                        inner()
                    }
                },
            )
        }
    }
}

@Composable
private fun MemoryCard(memory: ContextMemory, onClick: () -> Unit) {
    val palette = LocalMoMoPalette.current
    Column(
        modifier = Modifier.fillMaxWidth().clickable(onClick = onClick).padding(vertical = 16.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        memory.path?.takeIf { it.isNotBlank() }?.let { path ->
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                Icon(
                    Icons.Outlined.Description,
                    contentDescription = null,
                    tint = palette.muted,
                    modifier = Modifier.size(14.dp),
                )
                Text(
                    text = memoryBreadcrumb(path),
                    style = MoMoType.caption,
                    color = palette.muted,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
            }
        }
        Text(memory.text, style = MoMoType.body, color = palette.ink, maxLines = 4, overflow = TextOverflow.Ellipsis)
        val metadata = listOfNotNull(
            memory.kind.takeIf { it.isNotBlank() },
            memory.basis.takeIf { it.isNotBlank() },
            if (memory.evidence.isEmpty()) null else stringResource(R.string.memory_evidence_count, memory.evidence.size),
        )
        if (metadata.isNotEmpty()) Text(metadata.joinToString(" · "), style = MoMoType.metadata, color = palette.muted)
    }
    HorizontalDivider(color = palette.line)
}

@Composable
fun MemoryNoteDialog(memory: ContextMemory, onClose: () -> Unit) {
    val palette = LocalMoMoPalette.current
    val title = memory.path?.trim('/')?.substringAfterLast('/')?.removeSuffix(".md")
        ?.takeIf { it.isNotBlank() }
        ?: stringResource(R.string.memory_title)
    GlassDialog(
        onDismiss = onClose,
        title = title,
    ) {
        Column(
            modifier = Modifier
                .heightIn(max = 380.dp)
                .verticalScroll(rememberScrollState())
                .fillMaxWidth(),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            memory.path?.takeIf { it.isNotBlank() }?.let { path ->
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    Icon(
                        Icons.Outlined.Description,
                        contentDescription = null,
                        tint = palette.muted,
                        modifier = Modifier.size(14.dp),
                    )
                    Text(memoryBreadcrumb(path), style = MoMoType.caption, color = palette.muted)
                }
            }
            Text(memory.text, style = MoMoType.body, color = palette.ink)
            if (memory.evidence.isNotEmpty()) {
                Text(stringResource(R.string.memory_evidence), style = MoMoType.section, color = palette.ink)
                memory.evidence.forEach { evidence ->
                    Surface(
                        color = palette.surface.copy(alpha = 0.6f),
                        shape = RoundedCornerShape(12.dp),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Text(
                            text = evidence.quote,
                            style = MoMoType.metadata,
                            color = palette.muted,
                            modifier = Modifier.padding(12.dp),
                        )
                    }
                }
            }
        }
    }
}

private fun memoryBreadcrumb(path: String): String =
    path.trim('/').split('/').joinToString(" / ")

@Composable
private fun LearnedPreferencesEntryRow(
    activeCount: Int,
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val palette = LocalMoMoPalette.current
    Column(modifier = modifier.fillMaxWidth()) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .clickable(onClick = onClick)
                .padding(vertical = 15.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Icon(
                Icons.Outlined.Tune,
                contentDescription = null,
                tint = palette.muted,
                modifier = Modifier.size(16.dp),
            )
            Text(
                text = stringResource(R.string.learned_preferences_title),
                style = MoMoType.section,
                color = palette.ink,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                modifier = Modifier.weight(1f),
            )
            if (activeCount > 0) {
                Text(
                    text = activeCount.toString(),
                    style = MoMoType.metadata,
                    color = palette.muted,
                )
            }
            Icon(
                Icons.Filled.ChevronRight,
                contentDescription = null,
                tint = palette.muted,
                modifier = Modifier.size(18.dp),
            )
        }
        HorizontalDivider(color = palette.line)
    }
}

private enum class LearnedPreferenceFilter { All, Decision, Thumb, Observing }

@Composable
private fun LearnedPreferencesPane(
    state: ContextState,
    onBack: () -> Unit,
    onReload: () -> Unit,
    onDecideProposal: (String, String) -> Unit,
    onEditRule: (String, String, (Boolean) -> Unit) -> Unit,
    onRevokeRule: (String, Boolean) -> Unit,
    onDismissActionError: () -> Unit,
) {
    val palette = LocalMoMoPalette.current
    var filter by rememberSaveable { mutableStateOf(LearnedPreferenceFilter.All) }
    var expandedQuotes by remember { mutableStateOf(setOf<String>()) }
    var editingRuleID by remember { mutableStateOf<String?>(null) }
    var editDraft by remember { mutableStateOf("") }

    LaunchedEffect(Unit) {
        if (!state.learnedPreferencesLoaded && !state.learnedPreferencesLoading) {
            onReload()
        }
    }

    val filteredItems = state.learnedPreferences.items.filter { item ->
        val isRevoked = item.id in state.locallyRevokedPreferenceIDs
        when (filter) {
            LearnedPreferenceFilter.All -> true
            LearnedPreferenceFilter.Observing -> item.status == "observing" || (isRevoked && item.category == "observing")
            LearnedPreferenceFilter.Decision -> item.category == "decision" && (item.status == "active" || isRevoked)
            LearnedPreferenceFilter.Thumb -> item.category == "thumb" && (item.status == "active" || isRevoked)
        }
    }

    Column(modifier = Modifier.fillMaxSize().background(palette.canvas)) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .statusBarsPadding()
                .padding(horizontal = 8.dp, vertical = 6.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            IconButton(onClick = onBack) {
                Icon(
                    Icons.AutoMirrored.Filled.ArrowBack,
                    contentDescription = stringResource(R.string.chat_task_back),
                    tint = palette.ink,
                )
            }
            Text(
                text = stringResource(R.string.learned_preferences_title),
                style = MoMoType.subheading,
                color = palette.ink,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
        }
        HorizontalDivider(color = palette.line)

        LazyColumn(
            modifier = Modifier.fillMaxSize(),
            contentPadding = PaddingValues(horizontal = 16.dp, vertical = 14.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            state.learnedPreferencesActionError?.let { rawError ->
                item(key = "action_error") {
                    val errorText = rawError.ifBlank { stringResource(R.string.learned_pref_action_failed) }
                    Surface(
                        color = palette.failure.copy(alpha = 0.08f),
                        shape = RoundedCornerShape(10.dp),
                        border = BorderStroke(0.75.dp, palette.failure.copy(alpha = 0.25f)),
                        modifier = Modifier.fillMaxWidth(),
                    ) {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .padding(start = 12.dp, end = 4.dp, top = 8.dp, bottom = 8.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Text(
                                text = errorText,
                                style = MoMoType.caption,
                                color = palette.failure,
                                modifier = Modifier.weight(1f),
                            )
                            IconButton(
                                onClick = onDismissActionError,
                                modifier = Modifier.size(28.dp),
                            ) {
                                Icon(
                                    Icons.Default.Close,
                                    contentDescription = stringResource(R.string.chat_dismiss),
                                    tint = palette.failure,
                                    modifier = Modifier.size(16.dp),
                                )
                            }
                        }
                    }
                }
            }

            if (state.learnedPreferences.pendingProposals.isNotEmpty()) {
                items(state.learnedPreferences.pendingProposals, key = { "proposal:${it.id}" }) { proposal ->
                    LearnedProposalCard(
                        proposal = proposal,
                        busy = proposal.id in state.busyPreferenceIDs,
                        onApprove = { onDecideProposal(proposal.id, "approve") },
                        onReject = { onDecideProposal(proposal.id, "reject") },
                    )
                }
            }

            item(key = "filter_bar") {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    val tabs = listOf(
                        LearnedPreferenceFilter.All to R.string.learned_pref_filter_all,
                        LearnedPreferenceFilter.Decision to R.string.learned_pref_filter_decision,
                        LearnedPreferenceFilter.Thumb to R.string.learned_pref_filter_thumb,
                        LearnedPreferenceFilter.Observing to R.string.learned_pref_filter_observing,
                    )
                    tabs.forEach { (tab, labelRes) ->
                        val active = filter == tab
                        Surface(
                            color = if (active) palette.ink else palette.surface,
                            shape = CircleShape,
                            modifier = Modifier
                                .clip(CircleShape)
                                .clickable { filter = tab },
                        ) {
                            Text(
                                text = stringResource(labelRes),
                                fontSize = 12.5.sp,
                                fontWeight = if (active) FontWeight.SemiBold else FontWeight.Medium,
                                color = if (active) palette.canvas else palette.ink,
                                modifier = Modifier.padding(horizontal = 12.dp, vertical = 7.dp),
                            )
                        }
                    }
                }
            }

            when {
                state.learnedPreferencesLoading && !state.learnedPreferencesLoaded -> {
                    item(key = "loading") {
                        Box(
                            modifier = Modifier.fillMaxWidth().padding(vertical = 36.dp),
                            contentAlignment = Alignment.Center,
                        ) {
                            CircularProgressIndicator(
                                modifier = Modifier.size(20.dp),
                                strokeWidth = 2.dp,
                                color = palette.muted,
                            )
                        }
                    }
                }
                state.learnedPreferencesFailure != null &&
                    state.learnedPreferences.items.isEmpty() &&
                    state.learnedPreferences.pendingProposals.isEmpty() -> {
                    item(key = "reload") {
                        Box(
                            modifier = Modifier.fillMaxWidth().padding(vertical = 36.dp),
                            contentAlignment = Alignment.Center,
                        ) {
                            Surface(
                                color = palette.surface,
                                shape = CircleShape,
                                modifier = Modifier.clip(CircleShape).clickable(onClick = onReload),
                            ) {
                                Text(
                                    text = stringResource(R.string.learned_pref_reload),
                                    style = MoMoType.body,
                                    color = palette.ink,
                                    modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp),
                                )
                            }
                        }
                    }
                }
                filteredItems.isEmpty() -> {
                    item(key = "empty") {
                        Box(
                            modifier = Modifier.fillMaxWidth().padding(vertical = 36.dp),
                            contentAlignment = Alignment.Center,
                        ) {
                            Text(
                                text = stringResource(
                                    if (state.learnedPreferences.items.isEmpty()) {
                                        R.string.learned_pref_empty
                                    } else {
                                        R.string.learned_pref_filter_empty
                                    },
                                ),
                                style = MoMoType.metadata,
                                color = palette.muted,
                            )
                        }
                    }
                }
                else -> {
                    item(key = "list_top_divider") {
                        HorizontalDivider(color = palette.line)
                    }
                    items(filteredItems, key = { it.id }) { item ->
                        val isRevoked = item.id in state.locallyRevokedPreferenceIDs
                        val isEditing = editingRuleID == item.id && !isRevoked
                        val isBusy = item.id in state.busyPreferenceIDs
                        val showQuote = item.id in expandedQuotes && !isRevoked && item.evidenceQuote.isNotBlank()
                        LearnedPreferenceRow(
                            item = item,
                            isRevoked = isRevoked,
                            isEditing = isEditing,
                            editDraft = if (isEditing) editDraft else item.ruleText,
                            isBusy = isBusy,
                            showQuote = showQuote,
                            onDraftChange = { editDraft = it },
                            onToggleQuote = {
                                expandedQuotes = if (item.id in expandedQuotes) {
                                    expandedQuotes - item.id
                                } else {
                                    expandedQuotes + item.id
                                }
                            },
                            onStartEdit = {
                                if (isEditing) {
                                    editingRuleID = null
                                } else {
                                    editDraft = item.ruleText
                                    editingRuleID = item.id
                                }
                            },
                            onSaveEdit = {
                                val candidate = editDraft.trim()
                                if (candidate.isNotEmpty()) {
                                    onEditRule(item.id, candidate) { ok ->
                                        if (ok) editingRuleID = null
                                    }
                                }
                            },
                            onRevoke = {
                                if (editingRuleID == item.id) editingRuleID = null
                                expandedQuotes = expandedQuotes - item.id
                                onRevokeRule(item.id, false)
                            },
                            onUndo = { onRevokeRule(item.id, true) },
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun LearnedProposalCard(
    proposal: LearnedPreferenceProposal,
    busy: Boolean,
    onApprove: () -> Unit,
    onReject: () -> Unit,
) {
    val palette = LocalMoMoPalette.current
    Surface(
        color = palette.paper,
        shape = RoundedCornerShape(14.dp),
        border = BorderStroke(1.dp, palette.line),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(
            modifier = Modifier.padding(horizontal = 14.dp, vertical = 13.dp),
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Text(
                text = proposal.ruleText,
                style = MoMoType.body.copy(fontWeight = FontWeight.Medium),
                color = palette.ink,
            )
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Surface(
                    color = palette.ink,
                    shape = CircleShape,
                    modifier = Modifier
                        .clip(CircleShape)
                        .clickable(enabled = !busy, onClick = onApprove),
                ) {
                    Text(
                        text = stringResource(R.string.learned_pref_remember),
                        fontSize = 12.5.sp,
                        fontWeight = FontWeight.Medium,
                        color = palette.canvas,
                        modifier = Modifier.padding(horizontal = 15.dp, vertical = 6.dp),
                    )
                }
                Surface(
                    color = Color.Transparent,
                    shape = CircleShape,
                    border = BorderStroke(0.75.dp, palette.line),
                    modifier = Modifier
                        .clip(CircleShape)
                        .clickable(enabled = !busy, onClick = onReject),
                ) {
                    Text(
                        text = stringResource(R.string.learned_pref_ignore),
                        fontSize = 12.5.sp,
                        fontWeight = FontWeight.Medium,
                        color = palette.ink,
                        modifier = Modifier.padding(horizontal = 14.dp, vertical = 6.dp),
                    )
                }
            }
        }
    }
}

@Composable
private fun LearnedPreferenceRow(
    item: LearnedPreferenceItem,
    isRevoked: Boolean,
    isEditing: Boolean,
    editDraft: String,
    isBusy: Boolean,
    showQuote: Boolean,
    onDraftChange: (String) -> Unit,
    onToggleQuote: () -> Unit,
    onStartEdit: () -> Unit,
    onSaveEdit: () -> Unit,
    onRevoke: () -> Unit,
    onUndo: () -> Unit,
) {
    val palette = LocalMoMoPalette.current
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .alpha(if (isRevoked) 0.45f else 1f),
    ) {
        Column(
            modifier = Modifier.fillMaxWidth().padding(vertical = 12.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(10.dp),
                verticalAlignment = Alignment.Top,
            ) {
                Column(
                    modifier = Modifier.weight(1f),
                    verticalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    if (isEditing) {
                        val canSave = editDraft.trim().isNotEmpty() && editDraft.trim().length <= 400 && !isBusy
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(34.dp)
                                .background(palette.paper, CircleShape)
                                .border(0.85.dp, palette.line, CircleShape)
                                .padding(start = 11.dp, end = 4.dp),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            BasicTextField(
                                value = editDraft,
                                onValueChange = onDraftChange,
                                singleLine = true,
                                textStyle = MoMoType.body.copy(fontSize = 13.sp, color = palette.ink),
                                cursorBrush = SolidColor(palette.ink),
                                keyboardOptions = KeyboardOptions(imeAction = ImeAction.Done),
                                keyboardActions = KeyboardActions(onDone = { if (canSave) onSaveEdit() }),
                                modifier = Modifier.weight(1f),
                            )
                            Box(
                                modifier = Modifier
                                    .size(24.dp)
                                    .clip(CircleShape)
                                    .background(if (canSave) palette.ink else palette.surface)
                                    .clickable(enabled = canSave, onClick = onSaveEdit),
                                contentAlignment = Alignment.Center,
                            ) {
                                Icon(
                                    Icons.Filled.Check,
                                    contentDescription = stringResource(R.string.learned_pref_save),
                                    tint = if (canSave) palette.canvas else palette.muted,
                                    modifier = Modifier.size(13.dp),
                                )
                            }
                        }
                    } else {
                        Text(
                            text = item.ruleText,
                            style = MoMoType.body.copy(
                                textDecoration = if (isRevoked) TextDecoration.LineThrough else TextDecoration.None,
                            ),
                            color = palette.ink,
                        )
                    }

                    if (item.sourceTag.isNotBlank()) {
                        val observing = item.status == "observing"
                        Surface(
                            color = if (observing) Color.Transparent else palette.surface,
                            shape = RoundedCornerShape(5.dp),
                            border = if (observing) BorderStroke(0.75.dp, palette.line) else null,
                        ) {
                            Text(
                                text = item.sourceTag,
                                fontSize = 11.sp,
                                color = palette.muted,
                                modifier = Modifier.padding(horizontal = 7.dp, vertical = 2.dp),
                            )
                        }
                    }
                }

                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(2.dp),
                ) {
                    if (isRevoked) {
                        Text(
                            text = stringResource(R.string.learned_pref_undo),
                            fontSize = 12.sp,
                            fontWeight = FontWeight.Medium,
                            color = palette.muted,
                            modifier = Modifier
                                .clip(RoundedCornerShape(7.dp))
                                .clickable(enabled = !isBusy, onClick = onUndo)
                                .padding(horizontal = 8.dp, vertical = 6.dp),
                        )
                    } else {
                        if (item.evidenceQuote.isNotBlank()) {
                            IconButton(
                                onClick = onToggleQuote,
                                modifier = Modifier.size(34.dp),
                            ) {
                                Icon(
                                    Icons.Outlined.FormatQuote,
                                    contentDescription = stringResource(R.string.learned_pref_source),
                                    tint = if (showQuote) palette.ink else palette.muted,
                                    modifier = Modifier.size(16.dp),
                                )
                            }
                        }
                        IconButton(
                            onClick = onStartEdit,
                            enabled = !isBusy,
                            modifier = Modifier.size(34.dp),
                        ) {
                            Icon(
                                Icons.Outlined.Edit,
                                contentDescription = stringResource(R.string.learned_pref_edit),
                                tint = if (isEditing) palette.ink else palette.muted,
                                modifier = Modifier.size(16.dp),
                            )
                        }
                        IconButton(
                            onClick = onRevoke,
                            enabled = !isBusy,
                            modifier = Modifier.size(34.dp),
                        ) {
                            Icon(
                                Icons.Outlined.Delete,
                                contentDescription = stringResource(R.string.learned_pref_forget),
                                tint = palette.muted,
                                modifier = Modifier.size(16.dp),
                            )
                        }
                    }
                }
            }

            if (showQuote) {
                Surface(
                    color = palette.surface,
                    shape = RoundedCornerShape(9.dp),
                    modifier = Modifier.fillMaxWidth(),
                ) {
                    Text(
                        text = item.evidenceQuote,
                        style = MoMoType.metadata,
                        color = palette.muted,
                        modifier = Modifier.padding(horizontal = 11.dp, vertical = 8.dp),
                    )
                }
            }
        }
        HorizontalDivider(color = palette.line)
    }
}
