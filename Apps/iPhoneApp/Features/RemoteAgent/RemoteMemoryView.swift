import SwiftUI
import MoMoAgentClient

@MainActor @Observable
final class RemoteMemoryProjection {
    struct Input: Equatable, Sendable {
        let memories: [ContextMemory]
        let query: String
    }

    private(set) var tree: MemoryVaultTree = .empty
    private(set) var visibleTree: MemoryVaultTree = .empty
    private(set) var isLoading = false
    @ObservationIgnored private var loadedInput: Input?
    @ObservationIgnored private var generation = UUID()

    func update(_ input: Input) async {
        let owner = UUID()
        generation = owner
        guard loadedInput != input else { isLoading = false; return }
        isLoading = true
        defer { if generation == owner { isLoading = false } }
        let cachedTree = loadedInput?.memories == input.memories ? tree : nil
        // Sorting and searching can parse every notebook; never do this in View.body.
        let worker = Task.detached(priority: .userInitiated) { () -> (MemoryVaultTree, MemoryVaultTree)? in
            guard !Task.isCancelled else { return nil }
            let tree = cachedTree ?? MemoryVaultTree.build(from: input.memories)
            guard !Task.isCancelled else { return nil }
            let visible = tree.filtered(matching: input.query)
            return Task.isCancelled ? nil : (tree, visible)
        }
        let result = await withTaskCancellationHandler {
            await worker.value
        } onCancel: {
            worker.cancel()
        }
        guard let result, !Task.isCancelled, generation == owner else { return }
        tree = result.0
        visibleTree = result.1
        loadedInput = input
    }
}

struct RemoteMemoryView: View {
    let sync: PhoneContextSync
    var taskStore: RemoteTaskStore? = nil
    @Binding var notebookTarget: String?
    var allowsAutoRefresh: () -> Bool = { true }
    var onSelectBriefingCard: ((DreamBriefingCard) -> Void)? = nil
    @State private var forgetting: ContextMemory?
    @State private var searchQuery = ""
    @State private var expandedFolderIDs: Set<String>? = nil
    @State private var projection = RemoteMemoryProjection()
    @Environment(\.colorScheme) private var scheme

    private var vaultTree: MemoryVaultTree {
        projection.tree
    }

    private var trimmedQuery: String {
        searchQuery.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var visibleTree: MemoryVaultTree {
        projection.visibleTree
    }

    private var showsSingleFlatCoreOnly: Bool {
        visibleTree.rootItems.isEmpty
            && visibleTree.rootFolders.count == 1
            && visibleTree.rootFolders[0].id == "core"
            && visibleTree.rootFolders[0].subfolders.isEmpty
    }

    private var allFoldersExpanded: Bool {
        let current = expandedFolderIDs ?? vaultTree.defaultExpandedFolderIDs
        return !vaultTree.allFolderIDs.isEmpty && vaultTree.allFolderIDs.isSubset(of: current)
    }

    private func toggleAllFolders() {
        withAnimation(.easeInOut(duration: 0.16)) {
            if allFoldersExpanded {
                expandedFolderIDs = []
            } else {
                expandedFolderIDs = vaultTree.allFolderIDs
            }
        }
    }

    private func isFolderExpanded(_ folderID: String) -> Bool {
        if !trimmedQuery.isEmpty {
            return true
        }
        let current = expandedFolderIDs ?? vaultTree.defaultExpandedFolderIDs
        return current.contains(folderID)
    }

    private func toggleFolder(_ folderID: String) {
        var current = expandedFolderIDs ?? vaultTree.defaultExpandedFolderIDs
        if current.contains(folderID) {
            current.remove(folderID)
        } else {
            current.insert(folderID)
        }
        withAnimation(.easeInOut(duration: 0.16)) {
            expandedFolderIDs = current
        }
    }

    private func searchSnippet(for memory: ContextMemory, query: String) -> String? {
        guard !query.isEmpty else { return nil }
        for rawLine in memory.text.components(separatedBy: .newlines) {
            let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !line.isEmpty, !line.hasPrefix("# ") else { continue }
            if line.localizedStandardContains(query) {
                return MemoryCardDigest.cleanInlineNoise(
                    line.replacingOccurrences(of: #"^[#>*\-\d.\s]+"#, with: "", options: .regularExpression)
                )
            }
        }
        return nil
    }

    var body: some View {
        let colors = MemoryNotebookPalette(scheme: scheme)
        ScrollView {
            LazyVStack(alignment: .leading, spacing: visibleTree.isEmpty ? 16 : 20) {
                if sync.hasLegacyChanges {
                    Text("旧版待同步修改已保留，请核对当前记忆后重新修改。")
                        .phoneText(.metadata)
                        .foregroundStyle(colors.secondaryInk)
                        .padding(.horizontal, 4)
                }
                if let failure = sync.failure {
                    Text(failure)
                        .phoneText(.metadata)
                        .foregroundStyle(MoMoPalette.failure)
                        .padding(.horizontal, 4)
                }

                if visibleTree.isEmpty {
                    ContentUnavailableView {
                        Label(
                            vaultTree.isEmpty ? String(localized: "还没有记忆") : String(localized: "没有匹配的笔记"),
                            systemImage: vaultTree.isEmpty ? "brain" : "magnifyingglass"
                        )
                    } description: {
                        Text(
                            vaultTree.isEmpty
                                ? (sync.isSyncing || projection.isLoading ? String(localized: "正在读取记忆…") : String(localized: "下拉即可同步记忆。"))
                                : String(localized: "试试其他关键词。")
                        )
                    }
                    .accessibilityIdentifier("remote.memoryEmpty")
                    syncStatusFooter
                        .padding(.horizontal, 4)
                } else {
                    if !visibleTree.rootItems.isEmpty {
                        LazyVStack(alignment: .leading, spacing: 2) {
                            ForEach(Array(visibleTree.rootItems.enumerated()), id: \.element.id) { idx, memory in
                                VStack(alignment: .leading, spacing: 0) {
                                    if idx > 0 {
                                        Divider()
                                            .overlay(colors.line.opacity(0.45))
                                            .padding(.horizontal, 12)
                                    }
                                    directoryNoteRow(memory, colors: colors)
                                }
                            }
                        }
                    }

                    ForEach(visibleTree.rootFolders) { rootFolder in
                        let showHeader = !showsSingleFlatCoreOnly
                        let expanded = !showHeader || isFolderExpanded(rootFolder.id)
                        let childRows = expanded ? flattenedSubtreeRows(under: rootFolder, baseDepth: showHeader ? 1 : 0) : []

                        VStack(alignment: .leading, spacing: 4) {
                            if showHeader {
                                VStack(alignment: .leading, spacing: 0) {
                                    VaultFolderHeaderRow(
                                        node: rootFolder,
                                        isExpanded: expanded,
                                        onToggle: { toggleFolder(rootFolder.id) }
                                    )
                                    if expanded && !childRows.isEmpty {
                                        Divider()
                                            .overlay(colors.line.opacity(0.6))
                                            .padding(.horizontal, 12)
                                    }
                                }
                            }

                            if expanded {
                                LazyVStack(alignment: .leading, spacing: 2) {
                                    ForEach(Array(childRows.enumerated()), id: \.element.id) { idx, row in
                                        VStack(alignment: .leading, spacing: 0) {
                                            switch row {
                                            case let .subfolder(subNode, expandedSub, indentLevel):
                                                VaultFolderHeaderRow(
                                                    node: subNode,
                                                    isExpanded: expandedSub,
                                                    onToggle: { toggleFolder(subNode.id) }
                                                )
                                                .padding(.top, idx > 0 ? 10 : 4)
                                                .padding(.leading, CGFloat(indentLevel) * 14)

                                            case let .note(memory, indentLevel, isFirstInGroup):
                                                if idx > 0 && !isFirstInGroup {
                                                    Divider()
                                                        .overlay(colors.line.opacity(0.45))
                                                        .padding(.leading, 12 + CGFloat(indentLevel) * 14)
                                                        .padding(.trailing, 12)
                                                }
                                                directoryNoteRow(memory, colors: colors)
                                                    .padding(.leading, CGFloat(indentLevel) * 14)
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    syncStatusFooter
                        .padding(.horizontal, 12)
                }
            }
            .padding(.horizontal, 12)
            .padding(.top, 8)
            .padding(.bottom, 24)
        }
        .scrollDismissesKeyboard(.immediately)
        .refreshable {
            await sync.refreshMemories()
        }
        .background(colors.paper.ignoresSafeArea())
        .tint(colors.ink)
        .navigationTitle("记忆")
        .navigationBarTitleDisplayMode(.inline)
        .toolbarBackground(colors.paper, for: .navigationBar)
        .toolbarBackground(.visible, for: .navigationBar)
        .searchable(
            text: $searchQuery,
            placement: .navigationBarDrawer(displayMode: .automatic),
            prompt: "搜索笔记、项目、人物…"
        )
        .toolbar {
            if !showsSingleFlatCoreOnly && !vaultTree.allFolderIDs.isEmpty && trimmedQuery.isEmpty {
                ToolbarItem(placement: .topBarTrailing) {
                    Button(allFoldersExpanded ? String(localized: "全部折叠") : String(localized: "全部展开"),
                           systemImage: allFoldersExpanded ? "rectangle.compress.vertical" : "rectangle.expand.vertical") {
                        toggleAllFolders()
                    }
                }
            }
        }
        .navigationDestination(item: $notebookTarget) { id in
            RemoteMemoryDetail(sync: sync, taskStore: taskStore, memoryID: id)
        }
        .alert(forgetting?.kind == "person" ? String(localized: "删除该人物档案？") : String(localized: "忘记这条记忆？"), isPresented: Binding(get: { forgetting != nil }, set: { if !$0 { forgetting = nil } })) {
            if let memory = forgetting {
                Button(memory.kind == "person" ? String(localized: "删除") : String(localized: "忘记"), role: .destructive) { Task { await sync.forget(memory) }; forgetting = nil }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text(forgetting?.kind == "person"
                 ? String(localized: "删除人物笔记和 Mac 上明确关联的非本人声纹。未关联的声纹保留。")
                 : String(localized: "连接 Mac 后删除这条记忆。原始录音与聊天记录仍保留。"))
        }
        .task {
            guard allowsAutoRefresh() else { return }
            await sync.refreshMemories(minimumInterval: 10)
        }
        .task(id: RemoteMemoryProjection.Input(memories: sync.memories, query: trimmedQuery)) {
            await projection.update(.init(memories: sync.memories, query: trimmedQuery))
        }
    }

    private static func cleanExcerpt(_ raw: String) -> String {
        // Strip [[path/to/note.md]] wiki-links down to clean readable names
        let regex = try? NSRegularExpression(pattern: #"\[\[([^\]]+)\]\]"#)
        let ns = raw as NSString
        var output = raw
        if let regex {
            let matches = regex.matches(in: raw, range: NSRange(location: 0, length: ns.length))
            for match in matches.reversed() {
                guard match.numberOfRanges > 1 else { continue }
                let inner = ns.substring(with: match.range(at: 1))
                let display = inner
                    .components(separatedBy: "|").last?
                    .components(separatedBy: "/").last?
                    .replacingOccurrences(of: ".md", with: "") ?? inner
                if let range = Range(match.range, in: output) {
                    output.replaceSubrange(range, with: display)
                }
            }
        }
        return output.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    @ViewBuilder
    private func directoryNoteRow(_ memory: ContextMemory, colors: MemoryNotebookPalette) -> some View {
        let matchedSnippet = searchSnippet(for: memory, query: trimmedQuery)
        let digest = MemoryCardDigest.cached(for: memory)
        let rawExcerpt = matchedSnippet ?? digest.highlights.first
        let excerpt = rawExcerpt.map(Self.cleanExcerpt)

        NavigationLink {
            RemoteMemoryDetail(sync: sync, taskStore: taskStore, memoryID: memory.id)
        } label: {
            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Text(digest.title)
                        .font(.system(size: 14.5, weight: .medium))
                        .foregroundStyle(colors.ink.opacity(0.92))
                        .lineLimit(1)
                    Spacer(minLength: 6)
                    if let date = digest.dateBadge {
                        Text(date)
                            .font(.system(size: 11.5, weight: .regular))
                            .monospacedDigit()
                            .foregroundStyle(colors.secondaryInk.opacity(0.75))
                    }
                }
                if let excerpt, !excerpt.isEmpty {
                    Text(excerpt)
                        .font(.system(size: 13))
                        .foregroundStyle(colors.secondaryInk)
                        .lineLimit(2)
                        .lineSpacing(2)
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 11)
            .frame(maxWidth: .infinity, minHeight: 46, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("remote.memoryRow." + memory.id)
        .contextMenu {
            Button("复制 Markdown", systemImage: "doc.on.doc") {
                MemoryCardDigest.copyToPasteboard(memory.text)
            }
            Divider()
            Button(memory.kind == "person" ? String(localized: "删除该人物") : String(localized: "忘记这条记忆"), role: .destructive) {
                forgetting = memory
            }
        }
    }

    private var syncStatusFooter: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                if sync.memoryReview?.running == true || sync.isDreamRequesting {
                    Text("正在整理…")
                } else if let date = sync.lastSynced {
                    Text("上次同步")
                    Text(date, style: .relative)
                } else if sync.isSyncing {
                    Text("正在读取记忆…")
                } else {
                    Text("尚未同步")
                }
                Spacer(minLength: 8)
            }
            if let deliveryFailure = sync.sourceDeliveryFailure {
                Text(deliveryFailure)
            } else if sync.pendingSources > 0 {
                Text("\(sync.pendingSources) 份待送达")
            }
        }
        .font(.caption2)
        .foregroundStyle(MemoryNotebookPalette(scheme: scheme).secondaryInk)
        .padding(.top, 4)
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("remote.memorySyncStatus")
    }

    private enum SubtreeRow: Identifiable {
        case subfolder(MemoryVaultFolderNode, Bool, Int)
        case note(ContextMemory, Int, Bool)

        var id: String {
            switch self {
            case let .subfolder(node, _, _): return "folder:\(node.id)"
            case let .note(memory, _, _): return memory.id
            }
        }
    }

    private func flattenedSubtreeRows(under folder: MemoryVaultFolderNode, baseDepth: Int) -> [SubtreeRow] {
        var result: [SubtreeRow] = []

        func walk(_ node: MemoryVaultFolderNode, indentLevel: Int) {
            for sub in node.subfolders {
                let subExpanded = isFolderExpanded(sub.id)
                result.append(.subfolder(sub, subExpanded, indentLevel))
                if subExpanded {
                    walk(sub, indentLevel: indentLevel + 1)
                }
            }
            for (idx, item) in node.directItems.enumerated() {
                result.append(.note(item, indentLevel, idx == 0 && !node.subfolders.isEmpty))
            }
        }

        walk(folder, indentLevel: baseDepth)
        return result
    }

    @ViewBuilder
    private func treeGuideLines(levels: Int, colors: MemoryNotebookPalette) -> some View {
        if levels > 0 {
            ZStack(alignment: .leading) {
                ForEach(0..<levels, id: \.self) { level in
                    Rectangle()
                        .fill(colors.line.opacity(0.75))
                        .frame(width: 1)
                        .padding(.leading, 16 + CGFloat(level) * 14)
                }
            }
            .accessibilityHidden(true)
        }
    }

}

private struct VaultFolderHeaderRow: View {
    let node: MemoryVaultFolderNode
    let isExpanded: Bool
    let onToggle: () -> Void
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let colors = MemoryNotebookPalette(scheme: scheme)
        let isRoot = node.depth == 0
        Button(action: onToggle) {
            HStack(spacing: isRoot ? 8 : 6) {
                Image(systemName: isExpanded ? "chevron.down" : "chevron.right")
                    .font(.system(size: isRoot ? 12 : 10, weight: .bold))
                    .foregroundStyle(isRoot ? colors.ink.opacity(0.7) : colors.secondaryInk.opacity(0.8))
                    .frame(width: isRoot ? 14 : 12)
                    .accessibilityHidden(true)

                if !isRoot {
                    Image(systemName: "folder")
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(colors.secondaryInk.opacity(0.85))
                        .accessibilityHidden(true)
                }

                Text(node.name)
                    .font(.system(size: isRoot ? 20 : 15.5, weight: isRoot ? .bold : .semibold))
                    .tracking(isRoot ? -0.3 : -0.1)
                    .foregroundStyle(isRoot ? colors.ink : colors.ink.opacity(0.82))
                    .lineLimit(1)

                Spacer(minLength: 6)

                Text("\(node.totalItemCount)")
                    .font(.system(size: isRoot ? 13 : 12, weight: isRoot ? .medium : .regular))
                    .monospacedDigit()
                    .foregroundStyle(colors.secondaryInk.opacity(isRoot ? 0.8 : 0.65))
            }
            .padding(.horizontal, 12)
            .padding(.vertical, isRoot ? 9 : 6)
            .frame(maxWidth: .infinity, minHeight: isRoot ? 44 : 34, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("\(node.name)，\(node.totalItemCount) 篇")
        .accessibilityHint(isExpanded ? String(localized: "点击折叠文件夹") : String(localized: "点击展开文件夹"))
        .accessibilityIdentifier("remote.memoryFolder.\(node.id)")
    }
}

private struct RemoteMemoryDetail: View {
    let sync: PhoneContextSync
    var taskStore: RemoteTaskStore? = nil
    let memoryID: String
    @State private var pushedLinkedMemoryID: String? = nil
    @State private var showingInstructionBar = false
    @State private var instructionDraft = ""
    @State private var submittingInstruction = false
    @State private var instructionReceipt: String? = nil
    @State private var instructionError: String? = nil
    @State private var confirmingForget = false
    @State private var forgetInFlight = false
    @FocusState private var instructionFieldFocused: Bool
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var scheme
    @Environment(\.openURL) private var parentOpenURL

    private var activeMemories: [ContextMemory] {
        sync.memories.filter { $0.status != "forgotten" }
    }

    private var memory: ContextMemory? {
        activeMemories.first { $0.id == memoryID }
    }

    private func openLinked(_ nextID: String) {
        guard nextID != memoryID else { return }
        pushedLinkedMemoryID = nextID
    }

    private var canInstruct: Bool {
        taskStore != nil
    }

    private func submitInstruction() {
        guard let memory, let store = taskStore else { return }
        let trimmed = instructionDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !submittingInstruction else { return }
        let fullPrompt = MemoryCardDigest.buildInstructionPrompt(for: memory, instruction: trimmed)
        submittingInstruction = true
        instructionError = nil

        do {
            try store.enqueueIndependentMessage(fullPrompt)
            instructionDraft = ""
            instructionFieldFocused = false
            withAnimation(.easeInOut(duration: 0.16)) {
                showingInstructionBar = false
                instructionReceipt = String(localized: "已交给 MoMo 修改记忆与说话人，完成后自动同步")
            }
            submittingInstruction = false
            Task {
                await store.refresh(userInitiated: true)
            }
        } catch {
            submittingInstruction = false
            instructionError = error.localizedDescription
        }
    }

    var body: some View {
        let colors = MemoryNotebookPalette(scheme: scheme)

        Group {
            if let memory {
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        ClientMemoryContent(
                            memory: memory,
                            allMemories: activeMemories,
                            onSelectLinkedMemory: { openLinked($0.id) },
                            borderless: true,
                            showsInlineTopBar: false,
                            showsInlineInstructionBar: false
                        )
                        if let failure = sync.failure {
                            Text(failure)
                                .phoneText(.metadata)
                                .foregroundStyle(MoMoPalette.failure)
                        }
                    }
                    .padding(.horizontal, 20)
                    .padding(.top, 8)
                    .padding(.bottom, 36)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .scrollDismissesKeyboard(.immediately)
            }
        }
        .navigationDestination(item: $pushedLinkedMemoryID) { targetID in
            RemoteMemoryDetail(sync: sync, taskStore: taskStore, memoryID: targetID)
        }
        .environment(\.openURL, OpenURLAction { url in
            if DreamMemoryLinkResolver.isMemoryURL(url) {
                if let next = DreamMemoryLinkResolver.resolve(url: url, in: sync.memories), next.id != memoryID {
                    openLinked(next.id)
                }
                return .handled
            }
            parentOpenURL(url)
            return .handled
        })
        .safeAreaInset(edge: .bottom) {
            bottomInstructionOverlay(colors: colors)
        }
        .background(colors.paper.ignoresSafeArea())
        .navigationTitle("")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(.hidden, for: .tabBar)
        .toolbarBackground(colors.paper, for: .navigationBar)
        .toolbarBackground(.visible, for: .navigationBar)
        .toolbar {
            ToolbarItem(placement: .principal) {
                if let memory {
                    Text(MemoryVaultTree.breadcrumbText(for: memory))
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(colors.secondaryInk)
                        .lineLimit(1)
                        .truncationMode(.head)
                }
            }
            ToolbarItemGroup(placement: .topBarTrailing) {
                if let memory {
                    if canInstruct {
                        Button {
                            withAnimation(.easeInOut(duration: 0.18)) {
                                showingInstructionBar.toggle()
                                instructionError = nil
                            }
                            if showingInstructionBar {
                                instructionFieldFocused = true
                            } else {
                                instructionFieldFocused = false
                            }
                        } label: {
                            Image(systemName: "wand.and.stars")
                                .foregroundStyle(showingInstructionBar ? colors.tabAccent(memory.kind) : colors.ink)
                        }
                        .accessibilityLabel("指令修改")
                        .accessibilityIdentifier("remote.memoryInstructToggle")
                    }

                    Menu {
                        Button {
                            MemoryCardDigest.copyToPasteboard(memory.text)
                        } label: {
                            Label("复制 Markdown", systemImage: "doc.on.doc")
                        }
                        ShareLink(item: memory.text) {
                            Label("分享", systemImage: "square.and.arrow.up")
                        }
                        Divider()
                        Button(memory.kind == "person" ? String(localized: "删除该人物") : String(localized: "忘记这条记忆"), systemImage: "trash", role: .destructive) {
                            confirmingForget = true
                        }
                        .accessibilityIdentifier("remote.forgetMemory")
                    } label: {
                        Image(systemName: "ellipsis")
                    }
                    .accessibilityLabel("记忆操作")
                    .accessibilityIdentifier("remote.memoryActions")
                    .disabled(forgetInFlight)
                }
            }
        }
        .alert(memory?.kind == "person" ? String(localized: "删除该人物档案？") : String(localized: "忘记这条记忆？"), isPresented: $confirmingForget) {
            if let memory {
                Button(memory.kind == "person" ? String(localized: "删除") : String(localized: "忘记"), role: .destructive) {
                    forgetInFlight = true
                    Task { await sync.forget(memory); forgetInFlight = false }
                }
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text(memory?.kind == "person"
                 ? String(localized: "删除人物笔记和 Mac 上明确关联的非本人声纹。未关联的声纹保留。")
                 : String(localized: "连接 Mac 后删除这条记忆。原始录音与聊天记录仍保留。"))
        }
        .onChange(of: memory == nil) { _, missing in if missing { dismiss() } }
    }

    @ViewBuilder
    private func bottomInstructionOverlay(colors: MemoryNotebookPalette) -> some View {
        if showingInstructionBar, let memory {
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) {
                    Image(systemName: "wand.and.stars")
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(colors.tabAccent(memory.kind))
                    TextField("告诉 MoMo 怎么改（如：这段是 shengli 说的）…", text: $instructionDraft, axis: .vertical)
                        .lineLimit(1...3)
                        .font(.system(size: 14.5))
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .focused($instructionFieldFocused)
                        .disabled(submittingInstruction)
                        .onSubmit {
                            submitInstruction()
                        }
                        .accessibilityIdentifier("remote.memoryInstructInput")
                        .frame(maxWidth: .infinity, minHeight: 36, alignment: .leading)
                        .background {
                            Color.clear
                                .contentShape(Rectangle())
                                .onTapGesture {
                                    if !instructionFieldFocused && !submittingInstruction {
                                        instructionFieldFocused = true
                                    }
                                }
                        }

                    if submittingInstruction {
                        ProgressView()
                            .controlSize(.small)
                    } else {
                        Button {
                            submitInstruction()
                        } label: {
                            Image(systemName: "arrow.up.circle.fill")
                                .font(.system(size: 26))
                                .foregroundStyle(
                                    instructionDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                        ? colors.secondaryInk.opacity(0.35)
                                        : colors.ink
                                )
                        }
                        .buttonStyle(.plain)
                        .disabled(instructionDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        .accessibilityLabel("发送修改指令")
                        .accessibilityIdentifier("remote.memoryInstructSend")
                    }
                }
                .padding(.leading, 14)
                .padding(.trailing, 8)
                .padding(.vertical, 8)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 20, style: .continuous))
                .overlay {
                    RoundedRectangle(cornerRadius: 20, style: .continuous)
                        .strokeBorder(colors.line, lineWidth: 0.7)
                }
                .shadow(color: .black.opacity(0.08), radius: 10, y: 3)

                if let instructionError {
                    Text(instructionError)
                        .font(.footnote)
                        .foregroundStyle(MoMoPalette.failure)
                        .padding(.horizontal, 6)
                }
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 8)
        } else if let receipt = instructionReceipt {
            HStack(spacing: 8) {
                Image(systemName: "checkmark.circle.fill")
                    .font(.system(size: 14))
                    .foregroundStyle(MoMoPalette.success)
                Text(receipt)
                    .font(.footnote)
                    .foregroundStyle(colors.ink)
                    .lineLimit(2)
                Spacer(minLength: 4)
                Button {
                    withAnimation(.easeInOut(duration: 0.16)) {
                        instructionReceipt = nil
                    }
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(colors.secondaryInk)
                        .frame(width: 28, height: 28)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("关闭提示")
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 9)
            .background(.regularMaterial, in: Capsule())
            .overlay {
                Capsule().strokeBorder(colors.line, lineWidth: 0.7)
            }
            .padding(.horizontal, 16)
            .padding(.bottom, 8)
        }
    }
}

/// Only a recognized leading source stamp is moved out of the list excerpt.
/// The detail and share action always use the original, unmodified memory.
struct MemoryPreview {
    let date: String?
    let sourceNote: String?
    let text: String

    init(text original: String) {
        let text = original.trimmingCharacters(in: .whitespacesAndNewlines)
        let pattern = #"^(\d{1,2}/\d{1,2}(?:[–—-]\d{1,2})?)\s*(?:录音\s*)?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?:\s+v\d+(?:[–—-]\d+)?)?\s*(?:[（(](归属\s*/\s*执行未核)[）)]\s*[：:]\s*)?"#
        if let expression = try? NSRegularExpression(pattern: pattern),
           let match = expression.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)),
           let stamp = Range(match.range, in: text), let dateRange = Range(match.range(at: 1), in: text),
           !text[stamp.upperBound...].trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            date = String(text[dateRange])
            sourceNote = Range(match.range(at: 2), in: text).map { String(text[$0]) }
            self.text = String(text[stamp.upperBound...])
        } else {
            date = nil
            sourceNote = nil
            self.text = text
        }
    }
}
