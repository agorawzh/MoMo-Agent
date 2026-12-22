import SwiftUI
import MoMoAgentClient
import MoMoContracts

/// Phase 3 native Learned Preferences view (v5 paper-and-ink editorial aesthetic).
/// Zero explanatory microcopy, zero engineering hints, zero toasts.
struct LearnedPreferencesView: View {
    enum Filter: String, CaseIterable, Identifiable {
        case all
        case decision
        case thumb
        case observing

        var id: String { rawValue }

        var title: LocalizedStringKey {
            switch self {
            case .all: "全部"
            case .decision: "推进边界"
            case .thumb: "回复风格"
            case .observing: "观察中"
            }
        }
    }

    let store: RemoteTaskStore?
    var refreshTrigger: Int = 0
    var onActiveCountChanged: ((Int) -> Void)? = nil

    @State private var response = LearnedPreferencesResponse()
    @State private var hasLoadedOnce = false
    @State private var isLoading = false
    @State private var loadFailed = false
    @State private var selectedFilter: Filter = .all
    @State private var expandedQuoteIDs: Set<String> = []
    @State private var editingRuleID: String? = nil
    @State private var editDraft = ""
    @State private var locallyRevokedIDs: Set<String> = []
    @State private var busyIDs: Set<String> = []
    @State private var actionError: String? = nil
    @FocusState private var focusedRuleID: String?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var activeRuleCount: Int {
        response.items.filter { !locallyRevokedIDs.contains($0.id) && $0.status == "active" }.count
    }

    private var filteredItems: [LearnedPreferenceItem] {
        response.items.filter { item in
            let isRevoked = locallyRevokedIDs.contains(item.id)
            switch selectedFilter {
            case .all:
                return true
            case .observing:
                return item.status == "observing" || (isRevoked && item.category == "observing")
            case .decision:
                return item.category == "decision" && (item.status == "active" || isRevoked)
            case .thumb:
                return item.category == "thumb" && (item.status == "active" || isRevoked)
            }
        }
    }

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                if let actionError {
                    inlineActionErrorBanner(actionError)
                }

                if !response.pendingProposals.isEmpty {
                    VStack(alignment: .leading, spacing: 10) {
                        ForEach(response.pendingProposals) { proposal in
                            proposalCard(proposal)
                        }
                    }
                }

                filterBar

                if isLoading && !hasLoadedOnce {
                    HStack {
                        Spacer()
                        ProgressView()
                            .controlSize(.small)
                        Spacer()
                    }
                    .padding(.vertical, 36)
                } else if loadFailed && response.items.isEmpty && response.pendingProposals.isEmpty {
                    HStack {
                        Spacer()
                        Button {
                            Task { await loadPreferences(silent: false, minimumInterval: 0) }
                        } label: {
                            Text("重新加载", bundle: AppLanguage.resourceBundle)
                                .font(.system(size: 13, weight: .medium))
                                .foregroundStyle(MoMoPalette.ink)
                                .padding(.horizontal, 14)
                                .padding(.vertical, 7)
                                .background(MoMoPalette.surface, in: Capsule())
                        }
                        .buttonStyle(.plain)
                        Spacer()
                    }
                    .padding(.vertical, 36)
                } else if filteredItems.isEmpty {
                    HStack {
                        Spacer()
                        Text(response.items.isEmpty ? "还没有学到的偏好" : "该分类下暂无偏好", bundle: AppLanguage.resourceBundle)
                            .font(.system(size: 13))
                            .foregroundStyle(MoMoPalette.muted)
                        Spacer()
                    }
                    .padding(.vertical, 36)
                } else {
                    VStack(spacing: 0) {
                        Rectangle()
                            .fill(MoMoPalette.line)
                            .frame(height: 0.5)
                        ForEach(filteredItems) { item in
                            preferenceRow(item)
                            Rectangle()
                                .fill(MoMoPalette.line)
                                .frame(height: 0.5)
                        }
                    }
                }
            }
            #if os(macOS)
            .padding(.horizontal, 22)
            .padding(.vertical, 18)
            #else
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            #endif
        }
        .background(MoMoPalette.canvas)
        .task(id: "\(store.map { ObjectIdentifier($0).debugDescription } ?? "none")|\(refreshTrigger)") {
            await loadPreferences(silent: hasLoadedOnce, minimumInterval: 10)
        }
        #if os(iOS)
        .refreshable {
            await loadPreferences(silent: true, minimumInterval: 0)
        }
        #endif
    }

    private func proposalCard(_ proposal: LearnedPreferenceProposal) -> some View {
        let isBusy = busyIDs.contains(proposal.id)
        return VStack(alignment: .leading, spacing: 10) {
            Text(verbatim: proposal.ruleText)
                .font(.system(size: 14, weight: .medium))
                .foregroundStyle(MoMoPalette.ink)
                .lineSpacing(3)
                .fixedSize(horizontal: false, vertical: true)

            HStack(spacing: 8) {
                Button {
                    Task { await decideProposal(proposal, action: "approve") }
                } label: {
                    Text("记住", bundle: AppLanguage.resourceBundle)
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(MoMoPalette.canvas)
                        .padding(.horizontal, 15)
                        .padding(.vertical, 6)
                        .background(MoMoPalette.ink, in: Capsule())
                }
                .buttonStyle(.plain)
                .disabled(isBusy)

                Button {
                    Task { await decideProposal(proposal, action: "reject") }
                } label: {
                    Text("忽略", bundle: AppLanguage.resourceBundle)
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(MoMoPalette.ink)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 5.5)
                        .overlay {
                            Capsule().strokeBorder(MoMoPalette.line, lineWidth: 0.75)
                        }
                }
                .buttonStyle(.plain)
                .disabled(isBusy)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 13)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(MoMoPalette.paper, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .strokeBorder(MoMoPalette.line, lineWidth: 1)
        }
    }

    private var filterBar: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(Filter.allCases) { filter in
                    let isSelected = selectedFilter == filter
                    Button {
                        withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.14)) {
                            selectedFilter = filter
                        }
                    } label: {
                        let pill = Text(filter.title, bundle: AppLanguage.resourceBundle)
                            .font(.system(size: 12.5, weight: isSelected ? .semibold : .medium))
                            .foregroundStyle(isSelected ? MoMoPalette.canvas : MoMoPalette.ink)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 6)
                            .background(isSelected ? MoMoPalette.ink : MoMoPalette.surface, in: Capsule())
                        #if os(macOS)
                        pill
                            .frame(minHeight: 28)
                            .contentShape(Capsule())
                        #else
                        pill
                            .frame(minHeight: 36)
                            .contentShape(Rectangle())
                        #endif
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(isSelected ? .isSelected : [])
                }
            }
        }
    }

    private func preferenceRow(_ item: LearnedPreferenceItem) -> some View {
        let isRevoked = locallyRevokedIDs.contains(item.id)
        let isEditing = editingRuleID == item.id && !isRevoked
        let isBusy = busyIDs.contains(item.id)
        let showQuote = expandedQuoteIDs.contains(item.id) && !isRevoked && !item.evidenceQuote.isEmpty

        return VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top, spacing: 12) {
                VStack(alignment: .leading, spacing: 6) {
                    if isEditing {
                        inlineEditor(for: item, isBusy: isBusy)
                    } else {
                        Text(verbatim: item.ruleText)
                            .font(.system(size: 14, weight: .regular))
                            .foregroundStyle(MoMoPalette.ink)
                            .strikethrough(isRevoked, color: MoMoPalette.muted)
                            .lineSpacing(3)
                            .fixedSize(horizontal: false, vertical: true)
                    }

                    if !item.sourceTag.isEmpty {
                        let isObserving = item.status == "observing"
                        Text(verbatim: item.sourceTag)
                            .font(.system(size: 11, weight: .regular))
                            .foregroundStyle(MoMoPalette.muted)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2)
                            .background(
                                isObserving ? Color.clear : MoMoPalette.surface,
                                in: RoundedRectangle(cornerRadius: 5, style: .continuous)
                            )
                            .overlay {
                                if isObserving {
                                    RoundedRectangle(cornerRadius: 5, style: .continuous)
                                        .strokeBorder(
                                            MoMoPalette.line,
                                            style: StrokeStyle(lineWidth: 0.75, dash: [3, 2])
                                        )
                                }
                            }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)

                HStack(spacing: 2) {
                    if isRevoked {
                        Button {
                            Task { await toggleRevoke(item, restore: true) }
                        } label: {
                            Text("撤销", bundle: AppLanguage.resourceBundle)
                                .font(.system(size: 12, weight: .medium))
                                .foregroundStyle(MoMoPalette.muted)
                                .padding(.horizontal, 8)
                                .frame(minHeight: 28)
                                .contentShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                        }
                        .buttonStyle(.plain)
                        .disabled(isBusy)
                    } else {
                        if !item.evidenceQuote.isEmpty {
                            rowIconButton(
                                symbol: "text.quote",
                                label: String(localized: "来源", bundle: AppLanguage.resourceBundle),
                                isActive: showQuote
                            ) {
                                withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.14)) {
                                    if expandedQuoteIDs.contains(item.id) {
                                        expandedQuoteIDs.remove(item.id)
                                    } else {
                                        expandedQuoteIDs.insert(item.id)
                                    }
                                }
                            }
                        }

                        rowIconButton(
                            symbol: "pencil",
                            label: String(localized: "编辑", bundle: AppLanguage.resourceBundle),
                            isActive: isEditing
                        ) {
                            if isEditing {
                                editingRuleID = nil
                                focusedRuleID = nil
                            } else {
                                editDraft = item.ruleText
                                editingRuleID = item.id
                                focusedRuleID = item.id
                            }
                        }
                        .disabled(isBusy)

                        rowIconButton(
                            symbol: "trash",
                            label: String(localized: "忘记", bundle: AppLanguage.resourceBundle),
                            isDestructive: true
                        ) {
                            Task { await toggleRevoke(item, restore: false) }
                        }
                        .disabled(isBusy)
                    }
                }
            }

            if showQuote {
                Text(verbatim: item.evidenceQuote)
                    .font(.system(size: 12.5))
                    .foregroundStyle(MoMoPalette.muted)
                    .lineSpacing(3)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, 11)
                    .padding(.vertical, 8)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(MoMoPalette.surface, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
            }
        }
        .padding(.vertical, 13)
        .padding(.horizontal, 2)
        .opacity(isRevoked ? 0.45 : 1)
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.16), value: isRevoked)
    }

    private func inlineEditor(for item: LearnedPreferenceItem, isBusy: Bool) -> some View {
        let trimmed = editDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        let canSave = !trimmed.isEmpty && trimmed.count <= 400 && !isBusy

        return HStack(spacing: 6) {
            TextField(String(localized: "修改偏好", bundle: AppLanguage.resourceBundle), text: $editDraft)
                .textFieldStyle(.plain)
                .font(.system(size: 13))
                .foregroundStyle(MoMoPalette.ink)
                .focused($focusedRuleID, equals: item.id)
                .onSubmit {
                    if canSave {
                        Task { await saveEdit(for: item) }
                    }
                }
                #if os(macOS)
                .onExitCommand {
                    editingRuleID = nil
                    focusedRuleID = nil
                }
                #endif

            Button {
                Task { await saveEdit(for: item) }
            } label: {
                Image(systemName: "checkmark")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(canSave ? MoMoPalette.canvas : MoMoPalette.muted)
                    .frame(width: 24, height: 24)
                    .background(canSave ? MoMoPalette.ink : MoMoPalette.surface, in: Circle())
            }
            .buttonStyle(.plain)
            .disabled(!canSave)
            .accessibilityLabel(Text("保存", bundle: AppLanguage.resourceBundle))
        }
        .padding(.leading, 11)
        .padding(.trailing, 3)
        .frame(height: 32)
        .background(MoMoPalette.paper, in: Capsule())
        .overlay {
            Capsule().strokeBorder(MoMoPalette.line, lineWidth: 0.85)
        }
    }

    private func rowIconButton(
        symbol: String,
        label: String,
        isActive: Bool = false,
        isDestructive: Bool = false,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 13, weight: .regular))
                .foregroundStyle(
                    isDestructive
                        ? MoMoPalette.muted
                        : (isActive ? MoMoPalette.ink : MoMoPalette.muted)
                )
                #if os(macOS)
                .frame(width: 28, height: 28)
                #else
                .frame(width: 34, height: 34)
                #endif
                .background(isActive ? MoMoPalette.surface : Color.clear, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                .contentShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
        }
        .buttonStyle(.plain)
        .accessibilityLabel(label)
    }

    private func inlineActionErrorBanner(_ message: String) -> some View {
        HStack(alignment: .center, spacing: 8) {
            Text(verbatim: message)
                .font(.system(size: 12.5))
                .foregroundStyle(MoMoPalette.failure)
                .lineSpacing(2)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button {
                actionError = nil
            } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundStyle(MoMoPalette.failure)
                    .frame(width: 24, height: 24)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(Text("关闭", bundle: AppLanguage.resourceBundle))
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 9)
        .background(MoMoPalette.failureBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(MoMoPalette.failure.opacity(0.22), lineWidth: 0.75)
        }
    }

    private func friendlyActionError(_ error: Error) -> String {
        if let clientError = error as? AgentClientError {
            switch clientError {
            case let .http(_, _, message, _):
                if let trimmed = message?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty {
                    return trimmed
                }
            default:
                break
            }
        }
        return String(localized: "操作未完成", bundle: AppLanguage.resourceBundle)
    }

    private func loadPreferences(silent: Bool, minimumInterval: TimeInterval = 0) async {
        guard let store else { return }
        actionError = nil
        if !silent { isLoading = true }
        defer { isLoading = false }
        do {
            let fetched = try await store.fetchLearnedPreferences(minimumInterval: minimumInterval)
            // Preserve any locally-revoked rows still visible for in-session Undo.
            let fetchedIDs = Set(fetched.items.map(\.id))
            let keptRevoked = response.items.filter { locallyRevokedIDs.contains($0.id) && !fetchedIDs.contains($0.id) }
            let mergedItems = fetched.items + keptRevoked
            response = LearnedPreferencesResponse(
                pendingProposals: fetched.pendingProposals,
                items: mergedItems,
                counts: fetched.counts
            )
            hasLoadedOnce = true
            loadFailed = false
            onActiveCountChanged?(activeRuleCount)
        } catch {
            if !hasLoadedOnce {
                loadFailed = true
            }
        }
    }

    private func decideProposal(_ proposal: LearnedPreferenceProposal, action: String) async {
        guard let store, busyIDs.insert(proposal.id).inserted else { return }
        actionError = nil
        defer { busyIDs.remove(proposal.id) }
        do {
            let result = try await store.decideLearnedPreferenceProposal(proposalID: proposal.id, action: action)
            let nextProposals = response.pendingProposals.filter { $0.id != proposal.id }
            var nextItems = response.items
            if let added = result.item {
                nextItems.removeAll { $0.id == added.id }
                nextItems.insert(added, at: 0)
                locallyRevokedIDs.remove(added.id)
            }
            let nextCounts = LearnedPreferencesCounts(
                pending: nextProposals.count,
                active: nextItems.filter { !locallyRevokedIDs.contains($0.id) && $0.status == "active" }.count,
                observing: nextItems.filter { !locallyRevokedIDs.contains($0.id) && $0.status == "observing" }.count
            )
            withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.16)) {
                response = LearnedPreferencesResponse(pendingProposals: nextProposals, items: nextItems, counts: nextCounts)
            }
            onActiveCountChanged?(activeRuleCount)
        } catch {
            // Keep proposal intact and surface inline mutation failure.
            actionError = friendlyActionError(error)
        }
    }

    private func saveEdit(for item: LearnedPreferenceItem) async {
        let trimmed = editDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let store, !trimmed.isEmpty, trimmed.count <= 400, busyIDs.insert(item.id).inserted else { return }
        actionError = nil
        defer { busyIDs.remove(item.id) }
        do {
            let result = try await store.editLearnedPreference(ruleID: item.id, ruleText: trimmed)
            var nextItems = response.items
            if let index = nextItems.firstIndex(where: { $0.id == item.id }) {
                if let updated = result.item {
                    nextItems[index] = updated
                } else {
                    nextItems[index].ruleText = trimmed
                    nextItems[index].sourceTag = String(localized: "已编辑", bundle: AppLanguage.resourceBundle)
                    nextItems[index].userEdited = true
                }
            }
            response = LearnedPreferencesResponse(
                pendingProposals: response.pendingProposals,
                items: nextItems,
                counts: response.counts
            )
            editingRuleID = nil
            focusedRuleID = nil
        } catch {
            // Keep edit state intact and surface inline mutation failure (e.g. duplicate rule 400).
            actionError = friendlyActionError(error)
        }
    }

    private func toggleRevoke(_ item: LearnedPreferenceItem, restore: Bool) async {
        guard let store, busyIDs.insert(item.id).inserted else { return }
        actionError = nil
        defer { busyIDs.remove(item.id) }
        do {
            let result = try await store.revokeLearnedPreference(ruleID: item.id, restore: restore)
            if restore {
                locallyRevokedIDs.remove(item.id)
            } else {
                locallyRevokedIDs.insert(item.id)
                if editingRuleID == item.id {
                    editingRuleID = nil
                    focusedRuleID = nil
                }
                expandedQuoteIDs.remove(item.id)
            }
            if let updated = result.item, let index = response.items.firstIndex(where: { $0.id == item.id }) {
                var nextItems = response.items
                nextItems[index] = updated
                response = LearnedPreferencesResponse(
                    pendingProposals: response.pendingProposals,
                    items: nextItems,
                    counts: response.counts
                )
            }
            onActiveCountChanged?(activeRuleCount)
        } catch {
            // Preserve current row state and surface inline mutation failure.
            actionError = friendlyActionError(error)
        }
    }
}
