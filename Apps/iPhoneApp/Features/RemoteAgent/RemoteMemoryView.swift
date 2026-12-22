import SwiftUI
import MoMoAgentClient
import MoMoContracts

@MainActor @Observable
final class RemoteMemoryProjection {
    struct Input: Equatable, Sendable {
        let memories: [ContextMemory]
        let query: String
        let referenceDay: Date

        init(
            memories: [ContextMemory],
            query: String,
            referenceDay: Date = Calendar.autoupdatingCurrent.startOfDay(for: Date())
        ) {
            self.memories = memories
            self.query = query
            self.referenceDay = referenceDay
        }
    }

    private(set) var tree: MemoryVaultTree = .empty
    private(set) var visibleTree: MemoryVaultTree = .empty
    private(set) var overview: MemoryOverviewSnapshot = .empty
    private(set) var isLoading = false
    @ObservationIgnored private var loadedInput: Input?
    @ObservationIgnored private var generation = UUID()

    func update(_ input: Input) async {
        let owner = UUID()
        generation = owner
        guard loadedInput != input else { isLoading = false; return }
        isLoading = true
        defer { if generation == owner { isLoading = false } }
        let sameMemories = loadedInput?.memories == input.memories
        let sameReferenceDay = loadedInput?.referenceDay == input.referenceDay
        let cachedTree = sameMemories ? tree : nil
        let cachedOverview = (sameMemories && sameReferenceDay) ? overview : nil
        // Sorting, overview aggregation, and searching can parse every notebook; never do this in View.body.
        let worker = Task.detached(priority: .userInitiated) { () -> (MemoryVaultTree, MemoryVaultTree, MemoryOverviewSnapshot)? in
            guard !Task.isCancelled else { return nil }
            let tree = cachedTree ?? MemoryVaultTree.build(from: input.memories)
            guard !Task.isCancelled else { return nil }
            let overview = cachedOverview ?? MemoryOverviewSnapshot.build(
                from: input.memories,
                referenceDate: input.referenceDay
            )
            guard !Task.isCancelled else { return nil }
            let visible = tree.filtered(matching: input.query)
            return Task.isCancelled ? nil : (tree, visible, overview)
        }
        let result = await withTaskCancellationHandler {
            await worker.value
        } onCancel: {
            worker.cancel()
        }
        guard let result, !Task.isCancelled, generation == owner else { return }
        tree = result.0
        visibleTree = result.1
        overview = result.2
        loadedInput = input
    }
}

private struct MemoryV2Palette {
    let scheme: ColorScheme
    private var dark: Bool { scheme == .dark }

    var canvas: Color {
        dark ? Self.rgb(0x111112) : Self.rgb(0xF6F6F4)
    }

    var sheet: Color {
        dark ? Self.rgb(0x1A1A1C) : Color.white
    }

    var insetPreviewFill: Color {
        dark ? Color.white.opacity(0.055) : Color.white.opacity(0.90)
    }

    var insetPreviewShadow: Color {
        dark ? .clear : Color(.sRGB, red: 24.0 / 255, green: 24.0 / 255, blue: 22.0 / 255, opacity: 0.045)
    }

    var subbarSurface: Color {
        dark ? Color.white.opacity(0.045) : Color.black.opacity(0.036)
    }

    var sheetShadow: Color {
        dark ? .clear : Color(.sRGB, red: 24.0 / 255, green: 24.0 / 255, blue: 22.0 / 255, opacity: 0.042)
    }

    var sheetBorder: Color {
        dark ? Color.white.opacity(0.065) : .clear
    }

    var slateInk: Color {
        MemoryCategoryVisualTone.tone(for: .projects).tokens(dark: dark).accentInk.swiftUIColor
    }

    var searchSurface: Color {
        dark ? Self.rgb(0x1E1E21) : Self.rgb(0xEEEDE9)
    }

    var searchBorder: Color {
        dark ? Color.white.opacity(0.085) : Color.black.opacity(0.055)
    }

    private static func rgb(_ value: UInt32) -> Color {
        Color(
            .sRGB,
            red: Double((value >> 16) & 255) / 255,
            green: Double((value >> 8) & 255) / 255,
            blue: Double(value & 255) / 255
        )
    }
}

private enum MemoryMotion {
    static let expandSpring = Animation.spring(duration: 0.34, bounce: 0.06)
    static let folderSpring = Animation.spring(duration: 0.34, bounce: 0.05)
    static let chipPressSpring = Animation.spring(duration: 0.22, bounce: 0.08)
    static let subtleFade = Animation.easeOut(duration: 0.18)
}

private enum MemoryPresentationHelper {
    private static let wikiLinkRegex = try? NSRegularExpression(pattern: #"\[\[([^\]]+)\]\]"#)

    static func cleanExcerpt(_ raw: String) -> String {
        guard !raw.isEmpty else { return "" }
        var output = raw
        if let regex = wikiLinkRegex {
            let ns = raw as NSString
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

    static func searchSnippet(for memory: ContextMemory, query: String) -> String? {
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

    static func categoryDisplayTitle(
        for kind: MemoryOverviewSnapshot.CategoryCard.Kind,
        rawFolderSegment: String
    ) -> String {
        switch kind {
        case .projects: return String(localized: "项目")
        case .people: return String(localized: "人物")
        case .life: return String(localized: "生活")
        case .topics: return String(localized: "专题")
        case .journal: return String(localized: "每日日志")
        case .core: return String(localized: "核心记忆")
        case .custom: return rawFolderSegment
        }
    }

    static func categoryDisplayUnit(
        for kind: MemoryOverviewSnapshot.CategoryCard.Kind,
        count: Int
    ) -> String {
        if count == 1 {
            switch kind {
            case .people: return String(localized: "memory.unit.person.singular", defaultValue: "位")
            case .core: return String(localized: "memory.unit.item.singular", defaultValue: "条")
            default: return String(localized: "memory.unit.note.singular", defaultValue: "篇")
            }
        }
        switch kind {
        case .people: return String(localized: "位")
        case .core: return String(localized: "条")
        default: return String(localized: "篇")
        }
    }

    static func categorySymbol(for kind: MemoryOverviewSnapshot.CategoryCard.Kind) -> String {
        switch kind {
        case .projects: return "folder"
        case .people: return "person"
        case .life: return "heart"
        case .topics: return "book.closed"
        case .journal: return "calendar"
        case .core: return "brain"
        case .custom: return "folder"
        }
    }
}

private struct MemoryTactileScaleButtonStyle: ButtonStyle {
    var pressedScale: CGFloat = 0.95
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .scaleEffect(configuration.isPressed ? pressedScale : 1)
            .animation(reduceMotion ? nil : MemoryMotion.chipPressSpring, value: configuration.isPressed)
    }
}

private extension MemorySRGBColorToken {
    var swiftUIColor: Color {
        Color(.sRGB, red: red, green: green, blue: blue, opacity: opacity)
    }
}

private struct MemoryV2SheetModifier: ViewModifier {
    let cornerRadius: CGFloat
    let palette: MemoryV2Palette
    var fillOverride: Color? = nil
    var borderOverride: Color? = nil

    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
        let resolvedFill = fillOverride ?? palette.sheet
        let resolvedBorder = borderOverride ?? palette.sheetBorder
        content
            .clipShape(shape)
            .background {
                // Keep the ambient shadow strictly on the static sheet backdrop shape
                // while clipping animated inner content cleanly inside the rounded card.
                shape
                    .fill(resolvedFill)
                    .shadow(color: palette.sheetShadow, radius: 10, x: 0, y: 2)
            }
            .overlay {
                if resolvedBorder != .clear {
                    shape
                        .strokeBorder(resolvedBorder, lineWidth: 0.5)
                        .allowsHitTesting(false)
                }
            }
    }
}

private extension View {
    func memoryV2Sheet(
        cornerRadius: CGFloat = 20,
        palette: MemoryV2Palette,
        fill: Color? = nil,
        border: Color? = nil
    ) -> some View {
        modifier(
            MemoryV2SheetModifier(
                cornerRadius: cornerRadius,
                palette: palette,
                fillOverride: fill,
                borderOverride: border
            )
        )
    }
}

private struct MemoryChipFlowLayout: Layout {
    let horizontalAlignment: HorizontalAlignment
    let horizontalSpacing: CGFloat
    let verticalSpacing: CGFloat

    init(
        horizontalAlignment: HorizontalAlignment = .trailing,
        horizontalSpacing: CGFloat = 6,
        verticalSpacing: CGFloat = 6
    ) {
        self.horizontalAlignment = horizontalAlignment
        self.horizontalSpacing = horizontalSpacing
        self.verticalSpacing = verticalSpacing
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let proposedWidth = proposal.width.flatMap { $0.isFinite ? $0 : nil }
        let maxWidth = proposedWidth ?? .greatestFiniteMagnitude
        let rows = arrangeRows(maxWidth: maxWidth, subviews: subviews)
        let width = rows.map(\.width).max() ?? 0
        let totalHeight = rows.enumerated().reduce(CGFloat(0)) { acc, pair in
            acc + pair.element.height + (pair.offset > 0 ? verticalSpacing : 0)
        }
        return CGSize(
            width: proposedWidth ?? width,
            height: totalHeight
        )
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        let maxWidth = bounds.width.isFinite ? bounds.width : .greatestFiniteMagnitude
        let rows = arrangeRows(maxWidth: maxWidth, subviews: subviews)
        var y = bounds.minY
        for row in rows {
            let startX: CGFloat
            switch horizontalAlignment {
            case .trailing:
                startX = bounds.maxX - row.width
            case .center:
                startX = bounds.minX + (bounds.width - row.width) / 2
            default:
                startX = bounds.minX
            }
            var x = max(bounds.minX, startX)
            for item in row.items {
                let yOffset = (row.height - item.size.height) / 2
                item.subview.place(
                    at: CGPoint(x: x, y: y + yOffset),
                    proposal: ProposedViewSize(width: item.size.width, height: item.size.height)
                )
                x += item.size.width + horizontalSpacing
            }
            y += row.height + verticalSpacing
        }
    }

    private struct RowItem {
        let subview: LayoutSubview
        let size: CGSize
    }

    private struct Row {
        var items: [RowItem]
        var width: CGFloat
        var height: CGFloat
    }

    private func arrangeRows(maxWidth: CGFloat, subviews: Subviews) -> [Row] {
        var rows: [Row] = []
        var currentItems: [RowItem] = []
        var currentWidth: CGFloat = 0
        var currentHeight: CGFloat = 0

        for subview in subviews {
            let measured = subview.sizeThatFits(ProposedViewSize(width: maxWidth, height: nil))
            let clampedWidth = min(measured.width, maxWidth)
            let size = CGSize(width: clampedWidth, height: measured.height)
            let nextWidth = currentItems.isEmpty ? size.width : currentWidth + horizontalSpacing + size.width
            if !currentItems.isEmpty && nextWidth > maxWidth {
                rows.append(Row(items: currentItems, width: currentWidth, height: currentHeight))
                currentItems = [RowItem(subview: subview, size: size)]
                currentWidth = size.width
                currentHeight = size.height
            } else {
                currentItems.append(RowItem(subview: subview, size: size))
                currentWidth = nextWidth
                currentHeight = max(currentHeight, size.height)
            }
        }
        if !currentItems.isEmpty {
            rows.append(Row(items: currentItems, width: currentWidth, height: currentHeight))
        }
        return rows
    }
}

struct RemoteMemoryView: View {
    private struct ChipSelection: Equatable {
        let categoryID: String
        let chipID: String
    }

    private struct CategoryRoute: Identifiable, Hashable {
        let id: String
    }

    let sync: PhoneContextSync
    var taskStore: RemoteTaskStore? = nil
    var learnedPreferencesRefreshToken: Int = 0
    @Binding var notebookTarget: String?
    var allowsAutoRefresh: () -> Bool = { true }
    var onSelectBriefingCard: ((DreamBriefingCard) -> Void)? = nil
    @State private var forgetting: ContextMemory?
    @State private var searchQuery = ""
    @State private var expandedFolderIDs: Set<String>? = nil
    @State private var pushedCategoryRoute: CategoryRoute? = nil
    @State private var selectedChip: ChipSelection? = nil
    @State private var folderHapticTick = 0
    @State private var projection = RemoteMemoryProjection()
    @State private var learnedPreferencesActiveCount: Int? = nil
    @State private var referenceDay: Date = Calendar.autoupdatingCurrent.startOfDay(for: Date())
    @FocusState private var searchFieldFocused: Bool
    @Environment(\.colorScheme) private var scheme
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var vaultTree: MemoryVaultTree {
        projection.tree
    }

    private var overview: MemoryOverviewSnapshot {
        projection.overview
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

    private var showsOverviewSections: Bool {
        trimmedQuery.isEmpty && !overview.categories.isEmpty
    }

    private var showsDirectoryExpandToggle: Bool {
        !showsSingleFlatCoreOnly
            && !vaultTree.allFolderIDs.isEmpty
            && trimmedQuery.isEmpty
    }

    private var allFoldersExpanded: Bool {
        let current = expandedFolderIDs ?? vaultTree.defaultExpandedFolderIDs
        return !vaultTree.allFolderIDs.isEmpty && vaultTree.allFolderIDs.isSubset(of: current)
    }

    private func toggleAllFolders() {
        folderHapticTick &+= 1
        withAnimation(reduceMotion ? nil : MemoryMotion.folderSpring) {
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
        folderHapticTick &+= 1
        withAnimation(reduceMotion ? nil : MemoryMotion.folderSpring) {
            expandedFolderIDs = current
        }
    }

    private func openCategory(_ categoryID: String) {
        pushedCategoryRoute = CategoryRoute(id: categoryID)
    }

    private func toggleChipSelection(categoryID: String, chipID: String) {
        let candidate = ChipSelection(categoryID: categoryID, chipID: chipID)
        withAnimation(reduceMotion ? nil : MemoryMotion.expandSpring) {
            selectedChip = selectedChip == candidate ? nil : candidate
        }
    }

    private func refreshReferenceDayIfNeeded() {
        let today = Calendar.autoupdatingCurrent.startOfDay(for: Date())
        if referenceDay != today {
            referenceDay = today
        }
    }

    var body: some View {
        let colors = MemoryNotebookPalette(scheme: scheme)
        let v2 = MemoryV2Palette(scheme: scheme)

        ScrollView {
            LazyVStack(alignment: .leading, spacing: visibleTree.isEmpty ? 16 : 12) {
                if !vaultTree.isEmpty || !searchQuery.isEmpty {
                    MemorySearchBarView(
                        query: $searchQuery,
                        isFocused: $searchFieldFocused,
                        colors: colors,
                        v2: v2
                    )
                }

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
                    if taskStore != nil && showsLearnedPreferencesRow {
                        learnedPreferencesDirectoryRow(colors: colors)
                            .memoryV2Sheet(cornerRadius: 20, palette: v2)
                    }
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
                    if showsOverviewSections {
                        VStack(alignment: .leading, spacing: 11) {
                            ForEach(overview.categories) { card in
                                let activeChip: MemoryOverviewSnapshot.CategoryCard.Chip? = {
                                    guard let selectedChip, selectedChip.categoryID == card.id else { return nil }
                                    return card.chips.first(where: { $0.id == selectedChip.chipID })
                                }()
                                MemoryOverviewCategoryCard(
                                    card: card,
                                    activeChip: activeChip,
                                    colors: colors,
                                    v2: v2,
                                    sync: sync,
                                    taskStore: taskStore,
                                    onOpenCategory: { openCategory(card.id) },
                                    onSelectChip: { chipID in
                                        toggleChipSelection(categoryID: card.id, chipID: chipID)
                                    }
                                )
                            }
                        }

                        directorySectionHeader(colors: colors, v2: v2)
                    } else if showsDirectoryExpandToggle {
                        directorySectionHeader(colors: colors, v2: v2)
                    }

                    if !visibleTree.rootItems.isEmpty {
                        VStack(alignment: .leading, spacing: 0) {
                            ForEach(Array(visibleTree.rootItems.enumerated()), id: \.element.id) { idx, memory in
                                VStack(alignment: .leading, spacing: 0) {
                                    if idx > 0 {
                                        Divider()
                                            .overlay(colors.line.opacity(0.45))
                                            .padding(.horizontal, 16)
                                    }
                                    MemoryDirectoryNoteRow(
                                        memory: memory,
                                        query: trimmedQuery,
                                        colors: colors,
                                        sync: sync,
                                        taskStore: taskStore,
                                        onForget: { forgetting = memory }
                                    )
                                }
                            }
                        }
                        .padding(.vertical, 4)
                        .memoryV2Sheet(cornerRadius: 20, palette: v2)
                    }

                    let hasCoreFolder = visibleTree.rootFolders.contains(where: { $0.id == "core" })
                    if taskStore != nil && showsLearnedPreferencesRow && !hasCoreFolder {
                        learnedPreferencesDirectoryRow(colors: colors)
                            .padding(.vertical, 2)
                            .memoryV2Sheet(cornerRadius: 20, palette: v2)
                    }

                    ForEach(visibleTree.rootFolders) { rootFolder in
                        let showHeader = !showsSingleFlatCoreOnly
                        let expanded = !showHeader || isFolderExpanded(rootFolder.id)
                        let childRows = expanded ? flattenedSubtreeRows(under: rootFolder, baseDepth: showHeader ? 1 : 0) : []
                        let showLearnedHere = taskStore != nil && showsLearnedPreferencesRow && rootFolder.id == "core"
                        let rootKind = MemoryOverviewSnapshot.categoryKind(forRootSegment: rootFolder.id)
                        let rootAccent = MemoryCategoryVisualTone.tone(for: rootKind).tokens(dark: scheme == .dark).accentInk.swiftUIColor

                        VStack(alignment: .leading, spacing: 0) {
                            if showHeader {
                                VaultFolderHeaderRow(
                                    node: rootFolder,
                                    isExpanded: expanded,
                                    accentColor: rootAccent,
                                    v2: v2,
                                    onToggle: { toggleFolder(rootFolder.id) }
                                )
                            }

                            if expanded {
                                // Use an eager VStack inside each folder card (never nest LazyVStack
                                // inside an outer LazyVStack on the same scroll axis, which breaks
                                // SwiftUI height estimation and causes overlapping rows).
                                VStack(alignment: .leading, spacing: 0) {
                                    if showHeader && (!childRows.isEmpty || showLearnedHere) {
                                        Divider()
                                            .overlay(colors.line.opacity(0.55))
                                            .padding(.horizontal, 16)
                                    }
                                    if showLearnedHere {
                                        learnedPreferencesDirectoryRow(colors: colors)
                                        if !childRows.isEmpty {
                                            Divider()
                                                .overlay(colors.line.opacity(0.45))
                                                .padding(.horizontal, 16)
                                        }
                                    }
                                    ForEach(Array(childRows.enumerated()), id: \.element.id) { idx, row in
                                        VStack(alignment: .leading, spacing: 0) {
                                            switch row {
                                            case let .subfolder(subNode, expandedSub, indentLevel):
                                                VaultFolderHeaderRow(
                                                    node: subNode,
                                                    isExpanded: expandedSub,
                                                    accentColor: rootAccent,
                                                    v2: v2,
                                                    onToggle: { toggleFolder(subNode.id) }
                                                )
                                                .padding(.top, idx > 0 ? 8 : 6)
                                                .padding(.bottom, 2)
                                                .padding(.leading, CGFloat(max(0, indentLevel - 1)) * 8)

                                            case let .note(memory, indentLevel, isFirstInGroup):
                                                if idx > 0 && !isFirstInGroup {
                                                    Divider()
                                                        .overlay(colors.line.opacity(0.45))
                                                        .padding(.leading, 16 + CGFloat(max(0, indentLevel - 1)) * 8)
                                                        .padding(.trailing, 16)
                                                }
                                                MemoryDirectoryNoteRow(
                                                    memory: memory,
                                                    query: trimmedQuery,
                                                    colors: colors,
                                                    sync: sync,
                                                    taskStore: taskStore,
                                                    onForget: { forgetting = memory }
                                                )
                                                .padding(.leading, CGFloat(max(0, indentLevel - 1)) * 8)
                                            }
                                        }
                                    }
                                }
                                .padding(.bottom, 4)
                                .clipped()
                                .transition(
                                    .asymmetric(
                                        insertion: .opacity.combined(with: .move(edge: .top)),
                                        removal: .opacity
                                    )
                                )
                            }
                        }
                        .padding(.vertical, showHeader ? 3 : 6)
                        .memoryV2Sheet(cornerRadius: 20, palette: v2)
                    }

                    syncStatusFooter
                        .padding(.horizontal, 6)
                        .padding(.top, 2)
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 8)
            .padding(.bottom, 28)
        }
        .scrollDismissesKeyboard(.immediately)
        .phoneSoftTopEdge()
        .refreshable {
            await sync.refreshMemories()
        }
        .background(v2.canvas.ignoresSafeArea())
        .tint(colors.ink)
        .navigationTitle("记忆")
        .navigationBarTitleDisplayMode(.inline)
        .toolbarBackground(v2.canvas, for: .navigationBar)
        .toolbarBackground(.visible, for: .navigationBar)
        .sensoryFeedback(.selection, trigger: selectedChip)
        .sensoryFeedback(.selection, trigger: folderHapticTick)
        .navigationDestination(item: $notebookTarget) { id in
            RemoteMemoryDetail(sync: sync, taskStore: taskStore, memoryID: id)
        }
        .navigationDestination(item: $pushedCategoryRoute) { route in
            MemoryCategoryDetailView(
                categoryID: route.id,
                sync: sync,
                taskStore: taskStore,
                projection: projection,
                learnedPreferencesActiveCount: $learnedPreferencesActiveCount,
                learnedPreferencesRefreshToken: learnedPreferencesRefreshToken
            )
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
        .task(id: RemoteMemoryProjection.Input(memories: sync.memories, query: trimmedQuery, referenceDay: referenceDay)) {
            await projection.update(.init(memories: sync.memories, query: trimmedQuery, referenceDay: referenceDay))
        }
        .onReceive(NotificationCenter.default.publisher(for: .NSCalendarDayChanged)) { _ in
            refreshReferenceDayIfNeeded()
        }
        .onChange(of: scenePhase) { _, newPhase in
            if newPhase == .active {
                refreshReferenceDayIfNeeded()
            }
        }
        .onChange(of: projection.tree) { _, updatedTree in
            if let route = pushedCategoryRoute,
               !updatedTree.rootFolders.contains(where: { $0.id.caseInsensitiveCompare(route.id) == .orderedSame }) {
                pushedCategoryRoute = nil
            }
            if let selectedChip,
               !updatedTree.flatOrderedItems.contains(where: { $0.id == selectedChip.chipID }) {
                self.selectedChip = nil
            }
        }
        .task(id: "\(taskStore.map { ObjectIdentifier($0).debugDescription } ?? "none")|\(learnedPreferencesRefreshToken)") {
            guard allowsAutoRefresh(), let store = taskStore else { return }
            if let fetched = try? await store.fetchLearnedPreferences(minimumInterval: 30) {
                learnedPreferencesActiveCount = fetched.counts.active
            }
        }
    }

    @ViewBuilder
    private func directorySectionHeader(
        colors: MemoryNotebookPalette,
        v2: MemoryV2Palette
    ) -> some View {
        HStack(spacing: 8) {
            Text("全部目录")
                .font(.system(size: 13.5, weight: .medium))
                .foregroundStyle(colors.secondaryInk)
            Spacer(minLength: 8)
            if showsDirectoryExpandToggle {
                Button {
                    toggleAllFolders()
                } label: {
                    Text(allFoldersExpanded ? String(localized: "全部折叠") : String(localized: "全部展开"))
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(v2.slateInk)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 4)
                        .background(v2.subbarSurface, in: Capsule())
                        .contentTransition(.opacity)
                }
                .buttonStyle(MemoryTactileScaleButtonStyle(pressedScale: 0.94))
                .accessibilityIdentifier("remote.memoryToggleAllFolders")
            }
        }
        .padding(.horizontal, 4)
        .padding(.top, showsOverviewSections ? 8 : 2)
    }

    private var showsLearnedPreferencesRow: Bool {
        trimmedQuery.isEmpty
            || String(localized: "学到的偏好", bundle: AppLanguage.resourceBundle).localizedStandardContains(trimmedQuery)
    }

    private func learnedPreferencesDirectoryRow(colors: MemoryNotebookPalette) -> some View {
        NavigationLink {
            LearnedPreferencesView(
                store: taskStore,
                refreshTrigger: learnedPreferencesRefreshToken,
                onActiveCountChanged: { learnedPreferencesActiveCount = $0 }
            )
            .navigationTitle(Text("学到的偏好", bundle: AppLanguage.resourceBundle))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar(.hidden, for: .tabBar)
        } label: {
            HStack(alignment: .center, spacing: 10) {
                Text("学到的偏好", bundle: AppLanguage.resourceBundle)
                    .font(.system(size: 14.5, weight: .medium))
                    .foregroundStyle(colors.ink.opacity(0.92))
                    .lineLimit(1)
                Spacer(minLength: 6)
                if let count = learnedPreferencesActiveCount, count > 0 {
                    Text("\(count)")
                        .font(.system(size: 11.5, weight: .regular))
                        .monospacedDigit()
                        .foregroundStyle(colors.secondaryInk.opacity(0.82))
                }
                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(colors.secondaryInk.opacity(0.5))
                    .accessibilityHidden(true)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 11)
            .frame(maxWidth: .infinity, minHeight: 46, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("remote.memoryRow.learnedPreferences")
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
                result.append(.note(item, indentLevel, idx == 0))
            }
        }

        walk(folder, indentLevel: baseDepth)
        return result
    }
}

private struct MemorySearchBarView: View {
    @Binding var query: String
    var isFocused: FocusState<Bool>.Binding
    let colors: MemoryNotebookPalette
    let v2: MemoryV2Palette
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        HStack(spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundStyle(colors.secondaryInk.opacity(0.85))
                    .accessibilityHidden(true)

                TextField(
                    "",
                    text: $query,
                    prompt: Text("搜索笔记、项目、人物…")
                        .foregroundStyle(colors.secondaryInk)
                )
                .font(.system(size: 14.5))
                .foregroundStyle(colors.ink)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled(true)
                .submitLabel(.search)
                .focused(isFocused)
                .accessibilityIdentifier("remote.memorySearchField")

                if !query.isEmpty {
                    Button {
                        query = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .font(.system(size: 15))
                            .foregroundStyle(colors.secondaryInk.opacity(0.65))
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("清除搜索")
                    .accessibilityIdentifier("remote.memorySearchClear")
                }
            }
            .padding(.horizontal, 13)
            .frame(height: 38)
            .background(v2.searchSurface, in: Capsule())
            .overlay {
                Capsule()
                    .strokeBorder(v2.searchBorder, lineWidth: 0.5)
                    .allowsHitTesting(false)
            }

            if isFocused.wrappedValue || !query.isEmpty {
                Button("取消") {
                    query = ""
                    isFocused.wrappedValue = false
                }
                .font(.system(size: 14.5, weight: .regular))
                .foregroundStyle(v2.slateInk)
                .buttonStyle(.plain)
                .transition(.move(edge: .trailing).combined(with: .opacity))
            }
        }
        .animation(reduceMotion ? nil : MemoryMotion.subtleFade, value: isFocused.wrappedValue || !query.isEmpty)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("remote.memorySearchBar")
    }
}

private struct MemoryOverviewCategoryCard: View {
    let card: MemoryOverviewSnapshot.CategoryCard
    let activeChip: MemoryOverviewSnapshot.CategoryCard.Chip?
    let colors: MemoryNotebookPalette
    let v2: MemoryV2Palette
    let sync: PhoneContextSync
    let taskStore: RemoteTaskStore?
    let onOpenCategory: () -> Void
    let onSelectChip: (String) -> Void
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let title = MemoryPresentationHelper.categoryDisplayTitle(for: card.kind, rawFolderSegment: card.rawFolderSegment)
        let unit = MemoryPresentationHelper.categoryDisplayUnit(for: card.kind, count: card.totalCount)
        let symbol = MemoryPresentationHelper.categorySymbol(for: card.kind)
        let tone = card.visualTone.tokens(dark: scheme == .dark)

        VStack(alignment: .leading, spacing: 10) {
            Button(action: onOpenCategory) {
                HStack(spacing: 6) {
                    Image(systemName: symbol)
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(tone.accentInk.swiftUIColor)
                        .accessibilityHidden(true)
                    Text(title)
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(tone.labelInk.swiftUIColor)
                    Spacer(minLength: 8)
                    Image(systemName: "chevron.right")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(tone.accentInk.swiftUIColor.opacity(0.65))
                        .accessibilityHidden(true)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityHidden(true)

            HStack(alignment: .bottom, spacing: 12) {
                Button(action: onOpenCategory) {
                    HStack(alignment: .firstTextBaseline, spacing: 3) {
                        Text("\(card.totalCount)")
                            .font(.system(size: 26, weight: .semibold))
                            .tracking(-0.5)
                            .monospacedDigit()
                            .foregroundStyle(colors.ink)
                        Text(unit)
                            .font(.system(size: 12, weight: .regular))
                            .foregroundStyle(colors.secondaryInk)
                    }
                    .frame(minHeight: 32, alignment: .bottomLeading)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("\(title)，共 \(card.totalCount) \(unit)")
                .accessibilityHint(String(localized: "筛选查看该分类"))

                Spacer(minLength: 4)

                if !card.chips.isEmpty {
                    MemoryChipFlowLayout(horizontalAlignment: .trailing, horizontalSpacing: 6, verticalSpacing: 6) {
                        ForEach(card.chips) { chip in
                            let isSelected = activeChip?.id == chip.id
                            Button {
                                onSelectChip(chip.id)
                            } label: {
                                // Reserve the semibold width invisibly so toggling selection
                                // never shifts neighboring chips onto a different line.
                                ZStack {
                                    Text(chip.label)
                                        .font(.system(size: 12, weight: .semibold))
                                        .lineLimit(1)
                                        .hidden()
                                        .accessibilityHidden(true)
                                    Text(chip.label)
                                        .font(.system(size: 12, weight: isSelected ? .semibold : .regular))
                                        .foregroundStyle(isSelected ? tone.chipSelectedInk.swiftUIColor : colors.ink.opacity(0.84))
                                        .lineLimit(1)
                                }
                                .padding(.horizontal, 11)
                                .padding(.vertical, 5.5)
                                .background(
                                    isSelected ? tone.chipSelectedFill.swiftUIColor : tone.chipFill.swiftUIColor,
                                    in: Capsule()
                                )
                                .overlay {
                                    Capsule()
                                        .strokeBorder(
                                            isSelected ? tone.chipSelectedBorder.swiftUIColor : .clear,
                                            lineWidth: 0.65
                                        )
                                }
                            }
                            .buttonStyle(MemoryTactileScaleButtonStyle(pressedScale: 0.945))
                            .accessibilityAddTraits(isSelected ? .isSelected : [])
                            .accessibilityIdentifier("remote.memoryOverviewChip.\(chip.id)")
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .trailing)
                }
            }

            if let chip = activeChip {
                MemoryChipPreviewCard(
                    chip: chip,
                    tone: tone,
                    colors: colors,
                    v2: v2,
                    sync: sync,
                    taskStore: taskStore
                )
                .padding(.top, 2)
                .clipped()
                .transition(
                    .asymmetric(
                        insertion: .opacity.combined(with: .scale(scale: 0.965, anchor: .top)),
                        removal: .opacity.combined(with: .scale(scale: 0.98, anchor: .top))
                    )
                )
            }
        }
        .padding(.horizontal, 17)
        .padding(.top, 14)
        .padding(.bottom, 15)
        .memoryV2Sheet(
            cornerRadius: 20,
            palette: v2,
            fill: tone.surface.swiftUIColor,
            border: tone.border.swiftUIColor
        )
        .accessibilityIdentifier("remote.memoryOverviewCard.\(card.id)")
    }
}

private struct MemoryChipPreviewCard: View {
    let chip: MemoryOverviewSnapshot.CategoryCard.Chip
    let tone: MemoryCategoryVisualTone.ModeTokens
    let colors: MemoryNotebookPalette
    let v2: MemoryV2Palette
    let sync: PhoneContextSync
    let taskStore: RemoteTaskStore?

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 14, style: .continuous)
        let cleanedExcerpt = MemoryPresentationHelper.cleanExcerpt(chip.excerpt)

        NavigationLink {
            RemoteMemoryDetail(sync: sync, taskStore: taskStore, memoryID: chip.id)
        } label: {
            HStack(alignment: .center, spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Text(chip.fullTitle)
                            .font(.system(size: 13.5, weight: .semibold))
                            .foregroundStyle(colors.ink)
                            .lineLimit(1)
                        Spacer(minLength: 6)
                        if let date = chip.dateBadge, !date.isEmpty {
                            Text(date)
                                .font(.system(size: 11, weight: .regular))
                                .monospacedDigit()
                                .foregroundStyle(colors.secondaryInk)
                        }
                    }
                    if !cleanedExcerpt.isEmpty {
                        Text(cleanedExcerpt)
                            .font(.system(size: 12))
                            .foregroundStyle(colors.secondaryInk)
                            .lineLimit(2)
                            .lineSpacing(2)
                    }
                }
                .id(chip.id)
                .transition(.opacity)
                .frame(maxWidth: .infinity, alignment: .leading)

                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(tone.accentInk.swiftUIColor)
                    .frame(width: 24, height: 24)
                    .background(tone.chipFill.swiftUIColor, in: Circle())
                    .accessibilityHidden(true)
            }
            .padding(.horizontal, 13)
            .padding(.vertical, 10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background {
                shape
                    .fill(v2.insetPreviewFill)
                    .shadow(color: v2.insetPreviewShadow, radius: 4, x: 0, y: 1)
            }
            .overlay {
                shape
                    .strokeBorder(tone.border.swiftUIColor, lineWidth: 0.5)
                    .allowsHitTesting(false)
            }
            .contentShape(shape)
        }
        .buttonStyle(MemoryTactileScaleButtonStyle(pressedScale: 0.985))
        .accessibilityIdentifier("remote.memoryOverviewPreview.\(chip.id)")
    }
}

private struct MemoryDirectoryNoteRow: View {
    let memory: ContextMemory
    let query: String
    let colors: MemoryNotebookPalette
    let sync: PhoneContextSync
    let taskStore: RemoteTaskStore?
    let onForget: () -> Void

    var body: some View {
        let matchedSnippet = MemoryPresentationHelper.searchSnippet(for: memory, query: query)
        let digest = MemoryCardDigest.cached(for: memory)
        let rawExcerpt = matchedSnippet ?? digest.highlights.first
        let excerpt = rawExcerpt.map(MemoryPresentationHelper.cleanExcerpt)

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
            .padding(.horizontal, 16)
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
                onForget()
            }
        }
    }
}

private struct MemoryCategoryDetailView: View {
    let categoryID: String
    let sync: PhoneContextSync
    let taskStore: RemoteTaskStore?
    let projection: RemoteMemoryProjection
    @Binding var learnedPreferencesActiveCount: Int?
    let learnedPreferencesRefreshToken: Int

    @State private var searchQuery = ""
    @State private var forgetting: ContextMemory?
    @FocusState private var searchFocused: Bool
    @Environment(\.colorScheme) private var scheme
    @Environment(\.dismiss) private var dismiss

    private var trimmedQuery: String {
        searchQuery.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var sourceFolder: MemoryVaultFolderNode? {
        projection.tree.rootFolders.first {
            $0.id.caseInsensitiveCompare(categoryID) == .orderedSame
        }
    }

    private var displayedFolder: MemoryVaultFolderNode? {
        guard let sourceFolder else { return nil }
        guard !trimmedQuery.isEmpty else { return sourceFolder }
        return filterFolder(sourceFolder, matching: trimmedQuery)
    }

    private func filterFolder(_ node: MemoryVaultFolderNode, matching query: String) -> MemoryVaultFolderNode? {
        let matchedSubfolders = node.subfolders.compactMap { filterFolder($0, matching: query) }
        let matchedDirect = node.directItems.filter { memory in
            let digest = MemoryCardDigest.cached(for: memory)
            return digest.title.localizedStandardContains(query)
                || memory.text.localizedStandardContains(query)
                || (memory.path?.localizedStandardContains(query) == true)
        }
        let total = matchedDirect.count + matchedSubfolders.reduce(0) { $0 + $1.totalItemCount }
        guard total > 0 else { return nil }
        return MemoryVaultFolderNode(
            id: node.id,
            name: node.name,
            depth: node.depth,
            accentKind: node.accentKind,
            subfolders: matchedSubfolders,
            directItems: matchedDirect,
            totalItemCount: total
        )
    }

    private struct SubfolderNoteGroup: Identifiable {
        let id: String
        let subfolderTitle: String?
        let notes: [ContextMemory]
    }

    private func collectNotes(under node: MemoryVaultFolderNode) -> [SubfolderNoteGroup] {
        var groups: [SubfolderNoteGroup] = []
        if !node.directItems.isEmpty {
            groups.append(SubfolderNoteGroup(id: "direct:\(node.id)", subfolderTitle: nil, notes: node.directItems))
        }
        for sub in node.subfolders {
            let nested = collectFlatNotes(under: sub)
            if !nested.isEmpty {
                groups.append(SubfolderNoteGroup(id: "sub:\(sub.id)", subfolderTitle: sub.name, notes: nested))
            }
        }
        return groups
    }

    private func collectFlatNotes(under node: MemoryVaultFolderNode) -> [ContextMemory] {
        var items = node.directItems
        for sub in node.subfolders {
            items.append(contentsOf: collectFlatNotes(under: sub))
        }
        return items
    }

    var body: some View {
        let colors = MemoryNotebookPalette(scheme: scheme)
        let v2 = MemoryV2Palette(scheme: scheme)
        let kind = MemoryOverviewSnapshot.categoryKind(forRootSegment: categoryID)
        let tone = MemoryCategoryVisualTone.tone(for: kind).tokens(dark: scheme == .dark)
        let title = MemoryPresentationHelper.categoryDisplayTitle(for: kind, rawFolderSegment: sourceFolder?.name ?? categoryID)
        let totalCount = sourceFolder?.totalItemCount ?? 0
        let unit = MemoryPresentationHelper.categoryDisplayUnit(for: kind, count: totalCount)

        ScrollView {
            LazyVStack(alignment: .leading, spacing: 14) {
                if totalCount > 6 || !searchQuery.isEmpty {
                    MemorySearchBarView(
                        query: $searchQuery,
                        isFocused: $searchFocused,
                        colors: colors,
                        v2: v2
                    )
                }

                if let folder = displayedFolder {
                    let showLearnedHere = taskStore != nil
                        && folder.id == "core"
                        && (trimmedQuery.isEmpty
                            || String(localized: "学到的偏好", bundle: AppLanguage.resourceBundle).localizedStandardContains(trimmedQuery))

                    if showLearnedHere {
                        NavigationLink {
                            LearnedPreferencesView(
                                store: taskStore,
                                refreshTrigger: learnedPreferencesRefreshToken,
                                onActiveCountChanged: { learnedPreferencesActiveCount = $0 }
                            )
                            .navigationTitle(Text("学到的偏好", bundle: AppLanguage.resourceBundle))
                            .navigationBarTitleDisplayMode(.inline)
                            .toolbar(.hidden, for: .tabBar)
                        } label: {
                            HStack(spacing: 10) {
                                Text("学到的偏好", bundle: AppLanguage.resourceBundle)
                                    .font(.system(size: 14.5, weight: .medium))
                                    .foregroundStyle(colors.ink.opacity(0.92))
                                Spacer(minLength: 6)
                                if let count = learnedPreferencesActiveCount, count > 0 {
                                    Text("\(count)")
                                        .font(.system(size: 11.5))
                                        .monospacedDigit()
                                        .foregroundStyle(colors.secondaryInk.opacity(0.82))
                                }
                                Image(systemName: "chevron.right")
                                    .font(.system(size: 11, weight: .semibold))
                                    .foregroundStyle(colors.secondaryInk.opacity(0.5))
                            }
                            .padding(.horizontal, 16)
                            .padding(.vertical, 12)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .memoryV2Sheet(cornerRadius: 18, palette: v2)
                    }

                    if !folder.directItems.isEmpty {
                        notesCard(folder.directItems, colors: colors, v2: v2)
                    }

                    ForEach(folder.subfolders) { sub in
                        let subUnit = MemoryPresentationHelper.categoryDisplayUnit(for: kind, count: sub.totalItemCount)
                        let subGroups = collectNotes(under: sub)

                        VStack(alignment: .leading, spacing: 8) {
                            HStack(spacing: 6) {
                                Image(systemName: "folder")
                                    .font(.system(size: 12, weight: .medium))
                                    .foregroundStyle(tone.accentInk.swiftUIColor)
                                    .accessibilityHidden(true)
                                Text(sub.name)
                                    .font(.system(size: 13, weight: .medium))
                                    .foregroundStyle(tone.labelInk.swiftUIColor)
                                    .lineLimit(1)
                                Spacer(minLength: 8)
                                Text("\(sub.totalItemCount) \(subUnit)")
                                    .font(.system(size: 11.5, weight: .regular))
                                    .monospacedDigit()
                                    .foregroundStyle(colors.secondaryInk)
                            }
                            .padding(.horizontal, 6)

                            VStack(alignment: .leading, spacing: 0) {
                                ForEach(Array(subGroups.enumerated()), id: \.element.id) { groupIdx, group in
                                    if let nestedTitle = group.subfolderTitle {
                                        HStack(spacing: 6) {
                                            Image(systemName: "folder")
                                                .font(.system(size: 11.5, weight: .medium))
                                                .foregroundStyle(tone.accentInk.swiftUIColor)
                                                .accessibilityHidden(true)
                                            Text(nestedTitle)
                                                .font(.system(size: 12.5, weight: .semibold))
                                                .foregroundStyle(colors.ink.opacity(0.84))
                                                .lineLimit(1)
                                            Spacer(minLength: 6)
                                            Text("\(group.notes.count)")
                                                .font(.system(size: 11))
                                                .monospacedDigit()
                                                .foregroundStyle(colors.secondaryInk)
                                        }
                                        .padding(.horizontal, 10)
                                        .padding(.vertical, 6)
                                        .background(v2.subbarSurface, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                                        .padding(.horizontal, 12)
                                        .padding(.top, groupIdx > 0 ? 10 : 8)
                                        .padding(.bottom, 2)
                                    }

                                    ForEach(Array(group.notes.enumerated()), id: \.element.id) { idx, memory in
                                        if idx > 0 {
                                            Divider()
                                                .overlay(colors.line.opacity(0.45))
                                                .padding(.horizontal, 16)
                                        }
                                        MemoryDirectoryNoteRow(
                                            memory: memory,
                                            query: trimmedQuery,
                                            colors: colors,
                                            sync: sync,
                                            taskStore: taskStore,
                                            onForget: { forgetting = memory }
                                        )
                                    }
                                }
                            }
                            .padding(.vertical, 4)
                            .memoryV2Sheet(cornerRadius: 18, palette: v2)
                        }
                    }
                } else {
                    ContentUnavailableView {
                        Label(String(localized: "没有匹配的笔记"), systemImage: "magnifyingglass")
                    } description: {
                        Text("试试其他关键词。")
                    }
                    .padding(.top, 36)
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 10)
            .padding(.bottom, 28)
        }
        .scrollDismissesKeyboard(.immediately)
        .phoneSoftTopEdge()
        .refreshable {
            await sync.refreshMemories()
        }
        .background(v2.canvas.ignoresSafeArea())
        .navigationTitle(title)
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(.hidden, for: .tabBar)
        .toolbarBackground(v2.canvas, for: .navigationBar)
        .toolbarBackground(.visible, for: .navigationBar)
        .toolbar {
            if totalCount > 0 {
                ToolbarItem(placement: .topBarTrailing) {
                    Text("\(totalCount) \(unit)")
                        .font(.system(size: 12, weight: .medium))
                        .monospacedDigit()
                        .foregroundStyle(tone.labelInk.swiftUIColor)
                        .padding(.horizontal, 9)
                        .padding(.vertical, 4)
                        .background(tone.chipFill.swiftUIColor, in: Capsule())
                }
            }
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
        .onChange(of: sourceFolder == nil) { _, missing in
            if missing { dismiss() }
        }
    }

    private func notesCard(
        _ notes: [ContextMemory],
        colors: MemoryNotebookPalette,
        v2: MemoryV2Palette
    ) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(Array(notes.enumerated()), id: \.element.id) { idx, memory in
                if idx > 0 {
                    Divider()
                        .overlay(colors.line.opacity(0.45))
                        .padding(.horizontal, 16)
                }
                MemoryDirectoryNoteRow(
                    memory: memory,
                    query: trimmedQuery,
                    colors: colors,
                    sync: sync,
                    taskStore: taskStore,
                    onForget: { forgetting = memory }
                )
            }
        }
        .padding(.vertical, 4)
        .memoryV2Sheet(cornerRadius: 18, palette: v2)
    }
}

private struct VaultFolderHeaderRow: View {
    let node: MemoryVaultFolderNode
    let isExpanded: Bool
    let accentColor: Color
    let v2: MemoryV2Palette
    let onToggle: () -> Void
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let colors = MemoryNotebookPalette(scheme: scheme)
        let isRoot = node.depth == 0
        let rootKind = MemoryOverviewSnapshot.categoryKind(forRootSegment: node.id)
        let rootSymbol = MemoryPresentationHelper.categorySymbol(for: rootKind)

        Button(action: onToggle) {
            if isRoot {
                HStack(spacing: 10) {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 11.5, weight: .bold))
                        .foregroundStyle(colors.secondaryInk.opacity(0.78))
                        .rotationEffect(.degrees(isExpanded ? 90 : 0))
                        .frame(width: 14)
                        .accessibilityHidden(true)

                    Image(systemName: rootSymbol)
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(accentColor)
                        .frame(width: 24, height: 24)
                        .background(v2.subbarSurface, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                        .accessibilityHidden(true)

                    Text(node.name)
                        .font(.system(size: 15.5, weight: .semibold))
                        .tracking(-0.2)
                        .foregroundStyle(colors.ink)
                        .lineLimit(1)

                    Spacer(minLength: 6)

                    Text("\(node.totalItemCount)")
                        .font(.system(size: 12, weight: .medium))
                        .monospacedDigit()
                        .foregroundStyle(colors.secondaryInk)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 2.5)
                        .background(v2.subbarSurface, in: Capsule())
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .frame(maxWidth: .infinity, minHeight: 46, alignment: .leading)
                .contentShape(Rectangle())
            } else {
                HStack(spacing: 6) {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 9.5, weight: .bold))
                        .foregroundStyle(colors.secondaryInk.opacity(0.78))
                        .rotationEffect(.degrees(isExpanded ? 90 : 0))
                        .frame(width: 11)
                        .accessibilityHidden(true)

                    Image(systemName: "folder")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(accentColor)
                        .accessibilityHidden(true)

                    Text(node.name)
                        .font(.system(size: 13, weight: .semibold))
                        .tracking(-0.1)
                        .foregroundStyle(colors.ink.opacity(0.86))
                        .lineLimit(1)

                    Spacer(minLength: 6)

                    Text("\(node.totalItemCount)")
                        .font(.system(size: 11.5, weight: .regular))
                        .monospacedDigit()
                        .foregroundStyle(colors.secondaryInk.opacity(0.78))
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .frame(maxWidth: .infinity, minHeight: 32, alignment: .leading)
                .background(v2.subbarSurface, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                .padding(.horizontal, 12)
                .contentShape(Rectangle())
            }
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
