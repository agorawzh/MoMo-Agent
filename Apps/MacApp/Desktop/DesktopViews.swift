import AppKit
import CoreImage.CIFilterBuiltins
import SwiftUI
import MoMoAgentClient
import MoMoContracts

struct DesktopRoot: View {
    @Bindable var model: DesktopModel
    @State private var visitedTabs: Set<String> = ["chat"]
    @State private var chatDetailOpen = false
    @State private var memoryDetailOpen = ProcessInfo.processInfo.environment["MOMO_UI_PREVIEW"] == "1"
        && ProcessInfo.processInfo.environment["MOMO_PREVIEW_OPEN_DETAIL"] == "1"
    @State private var sourcesDetailOpen = false
    @State private var inspectorWidth: CGFloat = ProcessInfo.processInfo.environment["MOMO_UI_PREVIEW"] == "1"
        && ProcessInfo.processInfo.environment["MOMO_PREVIEW_OPEN_DETAIL"] == "1" ? 560 : 360
    @State private var sourcesResetToken: UInt64 = 0
    @State private var composerFocusToken: UInt64 = 0
    @State private var recordingCitation: RecordingCitation?
    @State private var chatNoteID: String?
    @State private var notebookTarget: String?
    @State private var previewingMemoryNote: ContextMemory?
    @State private var speechBannerDismissed = false
    @Environment(\.openWindow) private var openWindow

    private func openNote(_ note: ContextMemory) {
        if note.kind == "briefing" {
            model.selection = "today"
            return
        }
        if model.selection == "chat" {
            chatNoteID = note.id
            chatDetailOpen = true
        } else { previewingMemoryNote = note }
    }

    private var activeDetailOpen: Bool {
        switch model.selection {
        case "memory": memoryDetailOpen
        case "sources": sourcesDetailOpen
        default: chatDetailOpen
        }
    }

    private var activeDetailBinding: Binding<Bool> {
        switch model.selection {
        case "memory": $memoryDetailOpen
        case "sources": $sourcesDetailOpen
        default: $chatDetailOpen
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            DesktopTopChromeBar(
                model: model,
                chatDetailOpen: $chatDetailOpen,
                activeDetailOpen: activeDetailBinding
            )

            HStack(spacing: 0) {
                DesktopSidebarRail(
                    selection: model.selection,
                    online: model.status?.agentOnline == true,
                    busy: model.taskStore?.hasActiveTask == true,
                    memoryCount: model.vaultSnapshot.flatVisibleItems.count,
                    updater: model.updater,
                    onSelect: { target in
                        if target == "sources" && model.selection == "sources" {
                            sourcesResetToken &+= 1
                        } else {
                            model.selection = target
                        }
                    },
                    onOpenSettings: {
                        openWindow(id: MoMoAgentMacApp.settingsID)
                    }
                )
                .frame(width: 74)

                // Floating white workspace card framed against the outer gray shell (#F2F2F4 / #0D0D0F).
                VStack(spacing: 0) {
                    if let failure = model.failure {
                        HStack(spacing: 10) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .font(.system(size: 12.5))
                                .foregroundStyle(MoMoPalette.failure)
                            Text(failure)
                                .font(.system(size: 12.5))
                                .lineLimit(2)
                            Spacer()
                            Button("关闭") { model.failure = nil }
                                .buttonStyle(.plain)
                                .font(.system(size: 12, weight: .medium))
                                .foregroundStyle(MoMoPalette.muted)
                        }
                        .padding(.horizontal, 18)
                        .padding(.vertical, 10)
                        .background(MoMoPalette.failureBackground)
                        .overlay(alignment: .bottom) {
                            Rectangle().fill(MoMoPalette.borderSubtle).frame(height: 0.5)
                        }
                        .accessibilityIdentifier("desktop.failure")
                    }

                    if !speechBannerDismissed,
                       model.speechHost.downloadState != .idle || model.speechHost.hasMissingModels {
                        DesktopSpeechModelBanner(
                            speechHost: model.speechHost,
                            onOpenSettings: { openWindow(id: MoMoAgentMacApp.settingsID) },
                            onDismiss: { speechBannerDismissed = true }
                        )
                    }

                    // Lazily mount each workspace tab once and hide inactive tabs via AppKit `NSView.isHidden`
                    // so switching tabs is an instant layer toggle with zero teardown, zero scroll loss, and zero tracking-area leakage.
                    ZStack {
                        if visitedTabs.contains("chat") || model.selection == "chat" {
                            let active = model.selection == "chat"
                            DesktopKeepAliveTabHost(isActive: active) {
                                DesktopChat(
                                    model: model,
                                    isActive: active,
                                    composerFocusToken: composerFocusToken,
                                    noteID: $chatNoteID,
                                    openNotebook: { id in notebookTarget = id; model.selection = "memory" },
                                    onOpenSettings: { openWindow(id: MoMoAgentMacApp.settingsID) },
                                    detailOpen: $chatDetailOpen,
                                    inspectorWidth: $inspectorWidth
                                )
                            }
                            .accessibilityHidden(!active)
                            .zIndex(active ? 1 : 0)
                        }

                        if visitedTabs.contains("sources") || model.selection == "sources" {
                            let active = model.selection == "sources"
                            DesktopKeepAliveTabHost(isActive: active) {
                                DesktopSources(
                                    model: model,
                                    isActive: active,
                                    resetToken: sourcesResetToken,
                                    detailOpen: $sourcesDetailOpen,
                                    inspectorWidth: $inspectorWidth
                                )
                            }
                            .accessibilityHidden(!active)
                            .zIndex(active ? 1 : 0)
                        }

                        if visitedTabs.contains("today") || model.selection == "today" {
                            let active = model.selection == "today"
                            DesktopKeepAliveTabHost(isActive: active) {
                                TodayMagazineView(
                                    store: model.interestReading,
                                    fallbackBriefing: model.vaultSnapshot.briefingDocument,
                                    canDispatchAction: model.taskStore != nil,
                                    onSelectActionCard: { card in
                                        guard let store = model.taskStore else { return }
                                        do {
                                            try store.enqueueIndependentMessage(card.prompt)
                                            model.selection = "chat"
                                            Task { await store.refresh(userInitiated: true) }
                                        } catch {
                                            model.failure = error.localizedDescription
                                        }
                                    },
                                    onDispatchTodo: { todo in
                                        guard let store = model.taskStore else { return }
                                        store.setDraft(TodayTodoPromptBuilder.draft(for: todo))
                                        model.selection = "chat"
                                        Task { @MainActor in
                                            try? await Task.sleep(for: .milliseconds(60))
                                            composerFocusToken &+= 1
                                        }
                                    },
                                    onOpenMemoryURL: { url in
                                        if let matched = DreamMemoryLinkResolver.resolve(url: url, in: model.vaultSnapshot.activeMemories) {
                                            openNote(matched)
                                        } else {
                                            Task {
                                                await model.loadContext()
                                                if let matched = DreamMemoryLinkResolver.resolve(url: url, in: model.vaultSnapshot.activeMemories) {
                                                    openNote(matched)
                                                } else {
                                                    model.selection = "memory"
                                                }
                                            }
                                        }
                                    },
                                    onRefreshRequested: {
                                        await model.loadContext(silent: true)
                                    }
                                )
                            }
                            .accessibilityHidden(!active)
                            .zIndex(active ? 1 : 0)
                        }

                        if visitedTabs.contains("memory") || model.selection == "memory" {
                            let active = model.selection == "memory"
                            DesktopKeepAliveTabHost(isActive: active) {
                                DesktopMemory(
                                    model: model,
                                    notebookTarget: $notebookTarget,
                                    isActive: active,
                                    detailOpen: $memoryDetailOpen,
                                    inspectorWidth: $inspectorWidth
                                )
                            }
                            .accessibilityHidden(!active)
                            .zIndex(active ? 1 : 0)
                        }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .onChange(of: model.selection, initial: true) { _, next in
                        visitedTabs.insert(next)
                    }
                    .onChange(of: model.speechHost.downloadState) { _, next in
                        if case .failed = next {
                            speechBannerDismissed = false
                        } else if next == .idle && !model.speechHost.hasMissingModels {
                            speechBannerDismissed = false
                        }
                    }
                    .task(id: model.selection == "today") {
                        guard model.selection == "today" else { return }
                        await model.interestReading.refresh(minimumInterval: 20)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .sandInsetStage(cornerRadius: 16, fill: MoMoPalette.pane)
                .overlay(alignment: .bottomTrailing) {
                    DesktopFloatingUpdateCard(updater: model.updater) {
                        model.prepareForUpdateRestart()
                    }
                    .padding(.trailing, 18)
                    .padding(.bottom, 18)
                }
                .animation(.easeOut(duration: 0.18), value: model.updater.isFloatingCardVisible)
                .padding(.trailing, 8)
                .padding(.bottom, 8)
            }
        }
        .background(MoMoPalette.sidebar)
        .background(DesktopWindowChrome())
        .ignoresSafeArea(.container)
        .environment(\.openURL, OpenURLAction { url in
            guard url.scheme?.lowercased() == "momoagent" else { return .systemAction }
            if DreamMemoryLinkResolver.isMemoryURL(url) {
                if let matched = DreamMemoryLinkResolver.resolve(url: url, in: model.vaultSnapshot.activeMemories) {
                    openNote(matched)
                } else {
                    Task {
                        await model.loadContext()
                        if let matched = DreamMemoryLinkResolver.resolve(url: url, in: model.vaultSnapshot.activeMemories) {
                            openNote(matched)
                        } else {
                            model.selection = "memory"
                        }
                    }
                }
                return .handled
            }
            if let citation = RecordingCitation(url: url) { recordingCitation = citation }
            else { model.failure = String(localized: "这条录音来源不可用。") }
            return .handled
        })
        .sheet(item: $recordingCitation) { citation in
            DesktopRecordingCitation(model: model, citation: citation)
        }
        .sheet(item: $previewingMemoryNote) { note in
            MemoryNotePreviewSheet(
                memory: note,
                allMemories: model.vaultSnapshot.activeMemories,
                onOpenFullNotebook: { id in notebookTarget = id; model.selection = "memory" }
            )
        }
        .alert(
            model.taskStore?.activeProviderNotice?.title ?? "",
            isPresented: Binding(
                get: { model.taskStore?.activeProviderNotice != nil },
                set: { if !$0 { model.taskStore?.dismissProviderNotice() } }
            ),
            presenting: model.taskStore?.activeProviderNotice
        ) { notice in
            Button("更换模型服务") {
                model.taskStore?.dismissProviderNotice(notice.id)
                model.managingModel = true
                openWindow(id: MoMoAgentMacApp.settingsID)
            }
            Button("知道了", role: .cancel) {
                model.taskStore?.dismissProviderNotice(notice.id)
            }
        } message: { notice in
            Text(verbatim: notice.message)
        }
    }
}

/// AppKit-backed keep-alive container for desktop workspace tabs.
/// Toggles `NSView.isHidden` directly instead of tearing down SwiftUI/AppKit subtrees
/// (`WKWebView`, `NSTableView`, `MKMapView`, `ScrollView`) or leaving invisible `NSTrackingArea`s active.
private struct DesktopKeepAliveTabHost<Content: View>: NSViewRepresentable {
    let isActive: Bool
    @ViewBuilder let content: () -> Content

    struct BridgedContent: View {
        let content: Content
        let openURL: OpenURLAction
        let scenePhase: ScenePhase
        let locale: Locale

        var body: some View {
            content
                .tint(MoMoPalette.ink)
                .foregroundStyle(MoMoPalette.ink)
                .environment(\.openURL, openURL)
                .environment(\.scenePhase, scenePhase)
                .environment(\.locale, locale)
        }
    }

    final class ContainerView: NSView {
        let hostingView: NSHostingView<BridgedContent>

        init(rootView: BridgedContent) {
            self.hostingView = NSHostingView(rootView: rootView)
            super.init(frame: .zero)
            hostingView.sizingOptions = []
            hostingView.translatesAutoresizingMaskIntoConstraints = true
            hostingView.autoresizingMask = []
            addSubview(hostingView)
        }

        @available(*, unavailable)
        required init?(coder: NSCoder) { nil }

        override func layout() {
            super.layout()
            // Skip resizing hidden tabs during live window/sidebar drags; sync lazily on reveal.
            guard !isHidden else { return }
            if hostingView.frame != bounds {
                hostingView.frame = bounds
            }
        }
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView: ContainerView, context: Context) -> CGSize? {
        proposal.replacingUnspecifiedDimensions()
    }

    func makeNSView(context: Context) -> ContainerView {
        let container = ContainerView(rootView: makeBridged(context: context))
        container.isHidden = !isActive
        return container
    }

    func updateNSView(_ container: ContainerView, context: Context) {
        let wasHidden = container.isHidden
        if isActive {
            container.hostingView.rootView = makeBridged(context: context)
            if wasHidden {
                container.isHidden = false
                if container.bounds.size != .zero && container.hostingView.frame != container.bounds {
                    container.hostingView.frame = container.bounds
                    container.hostingView.layoutSubtreeIfNeeded()
                }
            }
        } else if !wasHidden {
            if let window = container.window,
               let responder = window.firstResponder as? NSView,
               responder.isDescendant(of: container) {
                window.makeFirstResponder(nil)
            }
            container.isHidden = true
            // Deliver one final update so `isActive: false` suspends WebKit and timers cleanly.
            container.hostingView.rootView = makeBridged(context: context)
        }
    }

    private func makeBridged(context: Context) -> BridgedContent {
        BridgedContent(
            content: content(),
            openURL: context.environment.openURL,
            scenePhase: context.environment.scenePhase,
            locale: context.environment.locale
        )
    }
}

/// Unified 44pt top gray chrome bar housing traffic lights clearance and right-aligned toolbar controls.
private struct DesktopTopChromeBar: View {
    @Bindable var model: DesktopModel
    @Binding var chatDetailOpen: Bool
    @Binding var activeDetailOpen: Bool
    @Environment(\.accessibilityReduceMotion) private var reducedMotion

    var body: some View {
        ZStack {
            DesktopWindowDragRegion()

            HStack(spacing: 0) {
                // Keep clear of native traffic lights (~70pt) and the B2 ceramic rail width.
                Color.clear
                    .frame(width: 74)
                    .allowsHitTesting(false)

                Spacer(minLength: 12)

                HStack(spacing: 6) {
                    if model.selection == "chat", let store = model.taskStore {
                        DesktopChatModeCapsule(store: store)
                        DesktopActiveTasksBadgeButton(store: store, showingActiveTasks: $chatDetailOpen)
                    }

                    if model.selection != "today" {
                        DesktopRightPanelToggleButton(isOpen: activeDetailOpen) {
                            withAnimation(reducedMotion ? nil : DesktopRightInspectorContainer<EmptyView>.toggleAnimation) {
                                activeDetailOpen.toggle()
                            }
                        }
                    }
                }
                .padding(.trailing, 12)
            }
        }
        .frame(height: 44)
    }
}

/// Codex-aligned collapsible right inspector (`E.m9` spring 0.5s bounce 0.1, fixed inner frame so content never squishes during reveal, leading 0.5pt border + subtle elevation shadow, 320–520pt drag resize with 160pt collapse hysteresis).
struct DesktopRightInspectorContainer<Content: View>: View {
    static var toggleAnimation: Animation { .spring(duration: 0.5, bounce: 0.1) }
    private static var minWidth: CGFloat { 320 }
    private static var maxWidth: CGFloat { 520 }
    private static var collapseThreshold: CGFloat { 160 } // Codex B7: 0.5 * 320

    @Binding var isOpen: Bool
    @Binding var width: CGFloat
    @ViewBuilder var content: () -> Content
    @State private var keepContentMounted = false
    @State private var dragStartWidth: CGFloat?
    @State private var dragCollapsePreview = false
    @State private var handleHovered = false
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reducedMotion

    var body: some View {
        let clampedWidth = min(Self.maxWidth, max(Self.minWidth, width))
        let visibleWidth: CGFloat = isOpen ? clampedWidth : 0
        let shouldRenderContent = isOpen || keepContentMounted

        ZStack(alignment: .leading) {
            if shouldRenderContent {
                content()
                    .frame(width: clampedWidth)
                    .frame(maxHeight: .infinity)
                    .background(MoMoPalette.pane)
            }
        }
        .frame(width: visibleWidth, alignment: .leading)
        .frame(maxHeight: .infinity)
        .clipped()
        .allowsHitTesting(isOpen)
        .accessibilityHidden(!isOpen)
        .task(id: isOpen) {
            if isOpen {
                keepContentMounted = true
            } else if keepContentMounted {
                if !reducedMotion {
                    try? await Task.sleep(for: .milliseconds(550))
                }
                if !Task.isCancelled && !isOpen {
                    keepContentMounted = false
                }
            }
        }
        .overlay(alignment: .leading) {
            if isOpen {
                ZStack(alignment: .leading) {
                    Rectangle()
                        .fill(Color.clear)
                        .frame(width: 1)
                        .shadow(
                            color: Color.black.opacity(colorScheme == .dark ? 0.30 : 0.08),
                            radius: 8,
                            x: -4,
                            y: 0
                        )
                        .allowsHitTesting(false)

                    Rectangle()
                        .fill(handleHovered || dragStartWidth != nil ? MoMoPalette.borderFocus : MoMoPalette.borderSubtle)
                        .frame(width: handleHovered || dragStartWidth != nil ? 1.0 : 0.5)
                        .allowsHitTesting(false)

                    Color.clear
                        .frame(width: 7)
                        .contentShape(Rectangle())
                        .onHover { inside in
                            handleHovered = inside
                            if inside { NSCursor.resizeLeftRight.push() }
                            else { NSCursor.pop() }
                        }
                        .gesture(
                            DragGesture(minimumDistance: 2, coordinateSpace: .global)
                                .onChanged { value in
                                    let base = dragStartWidth ?? clampedWidth
                                    if dragStartWidth == nil { dragStartWidth = base }
                                    let proposed = base - value.translation.width
                                    if proposed < Self.collapseThreshold {
                                        dragCollapsePreview = true
                                    } else {
                                        dragCollapsePreview = false
                                        width = min(Self.maxWidth, max(Self.minWidth, proposed))
                                    }
                                }
                                .onEnded { _ in
                                    let shouldCollapse = dragCollapsePreview
                                    dragStartWidth = nil
                                    dragCollapsePreview = false
                                    if shouldCollapse {
                                        withAnimation(reducedMotion ? nil : Self.toggleAnimation) {
                                            isOpen = false
                                        }
                                    }
                                }
                        )
                }
                .accessibilityHidden(true)
            }
        }
        .animation(dragStartWidth != nil || reducedMotion ? nil : Self.toggleAnimation, value: isOpen)
    }
}

/// Elevated ceramic narrow rail resting directly on the outer desktop shell (B2: crisp white/graphite floating tile).
/// Fixed 74pt icon + micro-caption rail preserving all ⌘1–⌘4 / ⌘, affordances.
private struct DesktopSidebarRail: View {
    let selection: String
    let online: Bool
    let busy: Bool
    let memoryCount: Int
    let updater: DesktopUpdater
    let onSelect: (String) -> Void
    let onOpenSettings: () -> Void
    @State private var commandHeld = false
    @State private var flagsMonitor: Any?
    @Namespace private var activeTileNamespace
    @Environment(\.accessibilityReduceMotion) private var reducedMotion

    private var brandHelpText: String {
        if busy { return "MoMo 正在处理任务…" }
        return online ? "MoMo 本地在线就绪" : "MoMo 服务未运行"
    }

    private var memoryHelpText: String {
        memoryCount > 0 ? String(localized: "记忆（⌘4 · \(memoryCount) 篇）") : String(localized: "记忆（⌘4）")
    }

    var body: some View {
        VStack(alignment: .center, spacing: 0) {
            DesktopSidebarBrandBadge(
                size: 32,
                online: online,
                busy: busy,
                helpText: brandHelpText
            ) {
                onSelect("chat")
            }
            .padding(.top, 4)
            .padding(.bottom, 12)

            Capsule()
                .fill(MoMoPalette.ink.opacity(0.08))
                .frame(width: 18, height: 1)
                .padding(.bottom, 14)
                .accessibilityHidden(true)

            VStack(spacing: 7) {
                DesktopSidebarRailItem(
                    title: String(localized: "聊天"),
                    helpText: String(localized: "聊天（⌘1）"),
                    icon: "bubble.left",
                    activeIcon: "bubble.left.fill",
                    isSelected: selection == "chat",
                    keycap: commandHeld ? "⌘1" : nil,
                    showBusyDot: busy && selection != "chat",
                    accessibilityID: "desktop.destination.chat",
                    namespace: activeTileNamespace
                ) {
                    onSelect("chat")
                }

                DesktopSidebarRailItem(
                    title: String(localized: "今日"),
                    helpText: String(localized: "今日（⌘2）"),
                    icon: "sun.horizon",
                    activeIcon: "sun.horizon.fill",
                    isSelected: selection == "today",
                    keycap: commandHeld ? "⌘2" : nil,
                    showBusyDot: false,
                    accessibilityID: "desktop.destination.today",
                    namespace: activeTileNamespace
                ) {
                    onSelect("today")
                }

                DesktopSidebarRailItem(
                    title: String(localized: "转录"),
                    helpText: String(localized: "转录（⌘3）"),
                    icon: "waveform",
                    activeIcon: "waveform",
                    isSelected: selection == "sources",
                    keycap: commandHeld ? "⌘3" : nil,
                    showBusyDot: false,
                    accessibilityID: "desktop.destination.sources",
                    namespace: activeTileNamespace
                ) {
                    onSelect("sources")
                }

                DesktopSidebarRailItem(
                    title: String(localized: "记忆"),
                    helpText: memoryHelpText,
                    icon: "book.closed",
                    activeIcon: "book.closed.fill",
                    isSelected: selection == "memory",
                    keycap: commandHeld ? "⌘4" : nil,
                    showBusyDot: false,
                    accessibilityID: "desktop.destination.memory",
                    namespace: activeTileNamespace
                ) {
                    onSelect("memory")
                }
            }
            .animation(reducedMotion ? nil : .spring(duration: 0.30, bounce: 0.14), value: selection)

            Spacer(minLength: 16)
                .background(DesktopWindowDragRegion())

            Capsule()
                .fill(MoMoPalette.ink.opacity(0.08))
                .frame(width: 18, height: 1)
                .padding(.bottom, 10)
                .accessibilityHidden(true)

            if updater.hasCollapsedOrPendingSidebarBadge {
                let isReady: Bool = {
                    if case .readyToInstall = updater.status { return true }
                    return false
                }()
                DesktopSidebarUpdateButton(
                    tooltip: updater.sidebarBadgeTooltip,
                    ready: isReady
                ) {
                    updater.expandFloatingCard()
                }
                .padding(.bottom, 4)
            }

            DesktopSidebarRailUtilityButton(
                title: String(localized: "设置"),
                helpText: String(localized: "设置（⌘,）"),
                icon: "gearshape",
                keycap: commandHeld ? "⌘," : nil,
                action: onOpenSettings
            )
            .padding(.bottom, 14)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .onAppear {
            if flagsMonitor == nil {
                flagsMonitor = NSEvent.addLocalMonitorForEvents(matching: .flagsChanged) { event in
                    let onlyCmd = event.modifierFlags.intersection([.command, .option, .control, .shift]) == .command
                    if commandHeld != onlyCmd {
                        commandHeld = onlyCmd
                    }
                    return event
                }
            }
        }
        .onDisappear {
            if let monitor = flagsMonitor {
                NSEvent.removeMonitor(monitor)
                flagsMonitor = nil
            }
        }
    }
}

/// Top sculpted brand squircle with a quiet cutout status indicator for Mac local-first readiness.
private struct DesktopSidebarBrandBadge: View {
    let size: CGFloat
    let online: Bool
    let busy: Bool
    let helpText: String
    let action: () -> Void
    @State private var hovered = false
    @State private var pulsing = false
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reducedMotion
    @Environment(\.scenePhase) private var scenePhase

    private var shouldPulse: Bool {
        busy && !reducedMotion && scenePhase == .active
    }

    private func syncPulse() {
        if shouldPulse {
            withAnimation(.easeInOut(duration: 1.2).repeatForever(autoreverses: true)) {
                pulsing = true
            }
        } else {
            withAnimation(nil) {
                pulsing = false
            }
        }
    }

    private var statusColor: Color {
        if busy { return Color(red: 0.18, green: 0.49, blue: 0.96) }
        if online { return Color(red: 0.21, green: 0.63, blue: 0.41) }
        return MoMoPalette.muted.opacity(0.45)
    }

    var body: some View {
        Button(action: action) {
            ZStack(alignment: .bottomTrailing) {
                PhoneBrandIcon(size: size)
                    .shadow(
                        color: colorScheme == .dark ? .clear : Color.black.opacity(hovered ? 0.20 : 0.13),
                        radius: hovered ? 6 : 4,
                        x: 0,
                        y: 1.5
                    )
                    .overlay {
                        RoundedRectangle(cornerRadius: size * 0.27, style: .continuous)
                            .strokeBorder(
                                Color.white.opacity(colorScheme == .dark ? 0.16 : 0.10),
                                lineWidth: 0.5
                            )
                    }

                Circle()
                    .fill(statusColor)
                    .frame(width: 7.5, height: 7.5)
                    .opacity(busy && !reducedMotion && pulsing ? 0.42 : 1.0)
                    .overlay {
                        Circle().stroke(MoMoPalette.sidebar, lineWidth: 2)
                    }
                    .offset(x: 2, y: 2)
            }
            .frame(width: 42, height: 38)
            .contentShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.94))
        .onHover { hovered = $0 }
        .onAppear { syncPulse() }
        .onDisappear { pulsing = false }
        .onChange(of: shouldPulse) { _, _ in syncPulse() }
        .help(helpText)
        .accessibilityLabel(helpText)
    }
}

/// Native zero-WebKit MoMo avatar with Grok Bot `--sand-status-dot-ring` cutout badge.
struct SandNativeAvatarBadge: View {
    var size: CGFloat = 26
    var online: Bool = true
    var busy: Bool = false
    var ringBackground: Color = MoMoPalette.canvas

    var body: some View {
        ZStack(alignment: .bottomTrailing) {
            ZStack {
                RoundedRectangle(cornerRadius: size * 0.32, style: .continuous)
                    .fill(MoMoPalette.ink.opacity(0.07))
                Image("MoMoStill")
                    .renderingMode(.template)
                    .resizable()
                    .scaledToFit()
                    .foregroundStyle(MoMoPalette.ink)
                    .frame(width: size * 0.72, height: size * 0.72)
            }
            .frame(width: size, height: size)

            Circle()
                .fill(busy ? Color(red: 0.12, green: 0.53, blue: 0.99) : (online ? MoMoPalette.ink.opacity(0.75) : MoMoPalette.muted.opacity(0.38)))
                .frame(width: 7, height: 7)
                .overlay {
                    Circle().stroke(ringBackground, lineWidth: 1.8)
                }
                .offset(x: 1.5, y: 1.5)
        }
        .accessibilityHidden(true)
    }
}

private struct DesktopSidebarQuickAskButton: View {
    let keycap: String?
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                Image(systemName: "square.and.pencil")
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                Text("向 MoMo 提问")
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundStyle(MoMoPalette.ink)
                Spacer(minLength: 4)
                if let keycap {
                    SandKeyCapBadge(text: keycap)
                }
            }
            .padding(.horizontal, 12)
            .frame(maxWidth: .infinity, minHeight: 33)
            .momoElevatedCard(cornerRadius: 999, isFocused: hovered, shadowStrength: hovered ? 0.95 : 0.55)
            .contentShape(Capsule())
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.98))
        .onHover { hovered = $0 }
        .keyboardShortcut("n", modifiers: [.command])
        .help("聚焦输入框向 MoMo 提问（⌘N）")
    }
}

private struct DesktopSidebarQuickAskCompactButton: View {
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            Image(systemName: "square.and.pencil")
                .font(.system(size: 13.5, weight: .medium))
                .foregroundStyle(MoMoPalette.ink)
                .frame(width: 34, height: 34)
                .momoElevatedCard(cornerRadius: 999, isFocused: hovered, shadowStrength: 0.6)
                .contentShape(Circle())
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.94))
        .onHover { hovered = $0 }
        .keyboardShortcut("n", modifiers: [.command])
        .help("向 MoMo 提问（⌘N）")
    }
}

private struct SandKeyCapBadge: View {
    let text: String

    var body: some View {
        Text(text)
            .font(.system(size: 10.5, weight: .medium, design: .monospaced))
            .foregroundStyle(MoMoPalette.muted)
            .padding(.horizontal, 5)
            .padding(.vertical, 1.5)
            .background(MoMoPalette.ink.opacity(0.055), in: RoundedRectangle(cornerRadius: 4.5, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 4.5, style: .continuous)
                    .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.5)
            }
            .accessibilityHidden(true)
    }
}

private struct DesktopSidebarAgentPod: View {
    let online: Bool
    let busy: Bool
    let keycap: String?
    let onSelectChat: () -> Void
    let onOpenSettings: () -> Void
    @State private var podHovered = false
    @State private var gearHovered = false

    var body: some View {
        HStack(spacing: 6) {
            Button(action: onSelectChat) {
                HStack(spacing: 9) {
                    SandNativeAvatarBadge(size: 28, online: online, busy: busy, ringBackground: MoMoPalette.sidebar)
                    VStack(alignment: .leading, spacing: 1) {
                        Text("MoMo")
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(MoMoPalette.ink)
                        Text(online ? (busy ? "正在处理任务…" : "在线就绪") : "尚未运行")
                            .font(.system(size: 11, weight: .regular))
                            .foregroundStyle(MoMoPalette.muted)
                            .lineLimit(1)
                    }
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 6)
                .background(
                    podHovered ? MoMoPalette.hoverFill : Color.clear,
                    in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                )
                .contentShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            }
            .buttonStyle(.plain)
            .onHover { podHovered = $0 }

            Button(action: onOpenSettings) {
                HStack(spacing: 4) {
                    if let keycap {
                        SandKeyCapBadge(text: keycap)
                    }
                    Image(systemName: "gearshape")
                        .font(.system(size: 13.5, weight: .regular))
                        .foregroundStyle(gearHovered ? MoMoPalette.ink : MoMoPalette.muted)
                        .frame(width: 28, height: 28)
                        .background(
                            gearHovered ? MoMoPalette.hoverFill : Color.clear,
                            in: Circle()
                        )
                        .contentShape(Circle())
                }
            }
            .buttonStyle(MoMoPressableButtonStyle(scale: 0.94))
            .onHover { gearHovered = $0 }
            .help("设置（⌘,）")
            .accessibilityLabel("设置")
        }
    }
}

/// Clean minimalist Codex-style split-pane icon (rounded rect + single vertical divider, no inner dashes).
private struct CodexSidebarPaneShape: Shape {
    let side: CodexSidebarPaneIcon.Side

    func path(in rect: CGRect) -> Path {
        let box = CGRect(x: 1.5, y: 2.5, width: rect.width - 3, height: rect.height - 5)
        var path = Path(roundedRect: box, cornerRadius: 3.0, style: .continuous)
        let dividerX = side == .left ? box.minX + box.width * 0.34 : box.maxX - box.width * 0.34
        path.move(to: CGPoint(x: dividerX, y: box.minY + 0.5))
        path.addLine(to: CGPoint(x: dividerX, y: box.maxY - 0.5))
        return path
    }
}

private struct CodexSidebarPaneIcon: View {
    enum Side { case left, right }
    let side: Side

    var body: some View {
        CodexSidebarPaneShape(side: side)
            .stroke(style: StrokeStyle(lineWidth: 1.45, lineCap: .round, lineJoin: .round))
            .frame(width: 18, height: 17)
            .accessibilityHidden(true)
    }
}

private struct DesktopRightPanelToggleButton: View {
    let isOpen: Bool
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        Button(action: action) {
            CodexSidebarPaneIcon(side: .right)
                .foregroundStyle(isOpen || hovered ? MoMoPalette.ink : MoMoPalette.ink.opacity(0.62))
                .frame(width: 30, height: 30)
                .background(
                    isOpen ? MoMoPalette.activeFill : (hovered ? MoMoPalette.hoverFill : Color.clear),
                    in: RoundedRectangle(cornerRadius: 8, style: .continuous)
                )
                .contentShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.95))
        .onHover { hovered = $0 }
        .help(isOpen ? "收起右侧详情栏" : "展开右侧详情栏")
        .accessibilityLabel(isOpen ? "收起右侧详情栏" : "展开右侧详情栏")
        .accessibilityIdentifier("desktop.rightPanelToggle")
    }
}

/// Elevated ceramic narrow-rail destination (B2): gliding white/graphite porcelain tile + crisp micro-label.
private struct DesktopSidebarRailItem: View {
    let title: String
    let helpText: String
    let icon: String
    let activeIcon: String
    let isSelected: Bool
    let keycap: String?
    let showBusyDot: Bool
    let accessibilityID: String?
    let namespace: Namespace.ID
    let action: () -> Void
    @State private var hovered = false
    @Environment(\.colorScheme) private var colorScheme

    private var activeTileFill: Color {
        colorScheme == .dark
            ? Color(.sRGB, red: 38.0 / 255, green: 38.0 / 255, blue: 43.0 / 255, opacity: 1.0)
            : Color(.sRGB, red: 1.0, green: 1.0, blue: 1.0, opacity: 1.0)
    }

    private var activeTileRim: Color {
        colorScheme == .dark
            ? Color.white.opacity(0.13)
            : Color.black.opacity(0.07)
    }

    private var activeIconForeground: Color {
        colorScheme == .dark
            ? Color.white
            : Color(.sRGB, red: 28.0 / 255, green: 28.0 / 255, blue: 31.0 / 255, opacity: 1.0)
    }

    var body: some View {
        let tileWidth: CGFloat = 42
        let tileShape = RoundedRectangle(cornerRadius: 11, style: .continuous)

        let btn = Button(action: action) {
            VStack(spacing: 3.5) {
                ZStack {
                    if isSelected {
                        tileShape
                            .fill(activeTileFill)
                            .shadow(
                                color: colorScheme == .dark ? Color.black.opacity(0.36) : Color.black.opacity(0.065),
                                radius: colorScheme == .dark ? 6 : 4,
                                x: 0,
                                y: colorScheme == .dark ? 2 : 1.5
                            )
                            .overlay {
                                tileShape.strokeBorder(activeTileRim, lineWidth: 0.5)
                            }
                            .matchedGeometryEffect(id: "desktop.rail.activeCeramicTile", in: namespace)
                    } else if hovered {
                        tileShape.fill(MoMoPalette.hoverFill)
                    }

                    Image(systemName: isSelected ? activeIcon : icon)
                        .font(.system(size: 16, weight: isSelected ? .semibold : .regular))
                        .foregroundStyle(isSelected ? activeIconForeground : (hovered ? MoMoPalette.ink : MoMoPalette.muted))
                        .accessibilityHidden(true)

                    if showBusyDot {
                        Circle()
                            .fill(Color(red: 0.18, green: 0.49, blue: 0.96))
                            .frame(width: 6, height: 6)
                            .overlay {
                                Circle().stroke(MoMoPalette.sidebar, lineWidth: 1.5)
                            }
                            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topTrailing)
                            .padding(5)
                            .accessibilityHidden(true)
                    }
                }
                .frame(width: tileWidth, height: 34)

                Group {
                    if let keycap {
                        Text(keycap)
                            .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                            .foregroundStyle(isSelected ? MoMoPalette.ink : MoMoPalette.muted)
                    } else {
                        Text(LocalizedStringKey(title))
                            .font(.system(size: 10.5, weight: isSelected ? .semibold : .regular))
                            .tracking(-0.08)
                            .foregroundStyle(isSelected ? MoMoPalette.ink : (hovered ? MoMoPalette.ink.opacity(0.86) : MoMoPalette.muted.opacity(0.88)))
                    }
                }
                .lineLimit(1)
                .frame(height: 13)
            }
            .frame(width: 58)
            .padding(.vertical, 2)
            .contentShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.95))
        .onHover { hovered = $0 }
        .help(helpText)
        .accessibilityLabel(LocalizedStringKey(title))
        .accessibilityAddTraits(isSelected ? .isSelected : [])

        if let accessibilityID {
            btn.accessibilityIdentifier(accessibilityID)
        } else {
            btn
        }
    }
}

/// Quiet bottom rail utility action (Settings) matching the narrow rail's optical proportions.
private struct DesktopSidebarRailUtilityButton: View {
    let title: String
    let helpText: String
    let icon: String
    let keycap: String?
    let action: () -> Void
    @State private var hovered = false

    var body: some View {
        let tileWidth: CGFloat = 42
        Button(action: action) {
            VStack(spacing: 3.5) {
                Image(systemName: icon)
                    .font(.system(size: 15.5, weight: .regular))
                    .foregroundStyle(hovered ? MoMoPalette.ink : MoMoPalette.muted)
                    .frame(width: tileWidth, height: 34)
                    .background(
                        hovered ? MoMoPalette.hoverFill : Color.clear,
                        in: RoundedRectangle(cornerRadius: 11, style: .continuous)
                    )
                    .accessibilityHidden(true)

                Group {
                    if let keycap {
                        Text(keycap)
                            .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                            .foregroundStyle(MoMoPalette.muted)
                    } else {
                        Text(LocalizedStringKey(title))
                            .font(.system(size: 10.5, weight: .regular))
                            .tracking(-0.08)
                            .foregroundStyle(hovered ? MoMoPalette.ink.opacity(0.86) : MoMoPalette.muted.opacity(0.85))
                    }
                }
                .lineLimit(1)
                .frame(height: 13)
            }
            .frame(width: 58)
            .padding(.vertical, 2)
            .contentShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.95))
        .onHover { hovered = $0 }
        .help(helpText)
        .accessibilityLabel(LocalizedStringKey(title))
    }
}

/// Grok Bot `sand-kit-working-badge` lightweight 3-dot pulse without WebKit overhead.
struct SandWorkingDots: View {
    @State private var pulsing = false

    var body: some View {
        HStack(spacing: 2.5) {
            ForEach(0..<3, id: \.self) { idx in
                Circle()
                    .fill(MoMoPalette.ink.opacity(pulsing ? 0.85 : 0.25))
                    .frame(width: 3.5, height: 3.5)
                    .animation(
                        .easeInOut(duration: 0.65).repeatForever(autoreverses: true).delay(Double(idx) * 0.16),
                        value: pulsing
                    )
            }
        }
        .onAppear { pulsing = true }
        .accessibilityHidden(true)
    }
}

struct DesktopDevices: View {
    private enum RowLayout {
        static let symbolColumn: CGFloat = 22
        static let labelSpacing: CGFloat = 9
    }

    @Bindable var model: DesktopModel
    @State private var revoking: AccessStatus.Device?
    @State private var showingPairing = false
    @Binding var showingMethod: Bool
    @State private var detailsExpanded = false

    var body: some View {
        Form {
            if showingMethod {
                Section {
                    DesktopConnectionSetup(model: model, inSettings: true, onSaved: { showingMethod = false })
                }
            } else {
                if model.status == nil {
                    Section {
                        LabeledContent {
                            Button("准备") { Task { await model.prepare() } }
                                .disabled(model.busy != nil).accessibilityIdentifier("desktop.prepare")
                        } label: { Text("准备此 Mac 后可配对手机") }
                    }
                    Section { connectionDetails }
                } else {
                    devices
                    network
                }
                if let busy = model.busy { ProgressView(busy).controlSize(.small) }
                if let failure = model.failure {
                    Text(failure).font(.callout).foregroundStyle(MoMoPalette.failure).textSelection(.enabled)
                }
            }
        }
        .formStyle(.grouped)
        .sheet(isPresented: $showingPairing, onDismiss: { model.isPairingDevice = false }) {
            DesktopPairingSheet(model: model, onFinish: { showingPairing = false })
        }
        .onDisappear { model.isPairingDevice = false }
        .confirmationDialog("移除这台设备？", isPresented: Binding(get: { revoking != nil }, set: { if !$0 { revoking = nil } })) {
            if let revoking { Button("移除设备", role: .destructive) { Task { await model.control("devices/revoke", body: ["id": revoking.id]) }; self.revoking = nil } }
        } message: { Text("它将无法访问这台电脑，已有任务会继续。") }
    }

    private var pairPhone: some View {
        Button {
            model.isPairingDevice = true
            Task {
                if model.status?.invitation == nil { _ = await model.inviteForPairing() }
                showingPairing = true
            }
        } label: {
            HStack(spacing: RowLayout.labelSpacing) {
                Image(systemName: "plus")
                    .font(.system(size: 14, weight: .semibold))
                    .frame(width: RowLayout.symbolColumn)
                    .accessibilityHidden(true)
                Text("配对手机").fontWeight(.medium)
                Spacer(minLength: 0)
            }
            .foregroundStyle(Color.accentColor)
            .frame(minHeight: 20)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(model.busy != nil).accessibilityIdentifier("desktop.addDevice")
    }

    private var devices: some View {
        let paired = model.status?.devices.filter { $0.state == "approved" } ?? []
        return Section {
            ForEach(paired) { device in
                HStack(spacing: RowLayout.labelSpacing) {
                    Image(systemName: "iphone").font(.system(size: 19, weight: .regular))
                        .frame(width: RowLayout.symbolColumn).accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(verbatim: device.name).font(.body.weight(.medium))
                        if let seen = device.lastSeen, seen > 0 {
                            HStack(spacing: 4) {
                                Text("上次联系")
                                Text(Date(timeIntervalSince1970: seen), format: .relative(presentation: .named))
                            }
                            .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                    .accessibilityElement(children: .combine)
                    Spacer(minLength: 10)
                    Menu {
                        Button("移除设备", role: .destructive) { revoking = device }
                    } label: {
                        Image(systemName: "ellipsis").font(.body.weight(.medium))
                            .foregroundStyle(.secondary).frame(width: 24, height: 24)
                    }
                    .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                    .accessibilityLabel(Text("更多") + Text(verbatim: " · " + device.name))
                    .disabled(model.busy != nil)
                    .accessibilityIdentifier("desktop.deviceActions")
                }
                .padding(.vertical, 1)
            }
            pairPhone
        } header: {
            Text(paired.isEmpty ? "尚未配对手机" : "已配对设备")
        }
    }

    private var connectionDetails: some View {
        DisclosureGroup(isExpanded: $detailsExpanded) {
            VStack(alignment: .leading, spacing: 8) {
                if let url = model.status?.tunnel.endpoint {
                    LabeledContent("当前地址") {
                        Text(verbatim: url).font(.callout.monospaced()).foregroundStyle(.secondary)
                            .textSelection(.enabled)
                    }
                }
                DesktopNetworkProxy(model: model)
                Divider().padding(.vertical, 2)
                DesktopBackupRelay(model: model)
            }.padding(.top, 12).padding(.leading, 5)
        } label: {
            Text("连接详情")
        }
        .accessibilityIdentifier("desktop.connectionDetails")
    }

    private var network: some View {
        Section("这台 Mac") {
            LabeledContent {
                HStack(spacing: 8) {
                    Text(tunnelLabel).foregroundStyle(.secondary)
                    Toggle("远程访问", isOn: Binding(get: { model.status?.tunnel.state != "stopped" }, set: { enabled in
                        Task { await model.control(enabled ? "tunnel/start" : "tunnel/stop") }
                    }))
                    .labelsHidden().toggleStyle(.switch)
                    .accessibilityHint(tunnelLabel)
                    .disabled(model.busy != nil).accessibilityIdentifier("desktop.remoteAccess")
                }
            } label: { Text("远程访问") }
            Button { showingMethod = true } label: {
                HStack {
                    Text("连接方式")
                    Spacer()
                    Text(["tailscale", "embedded"].contains(model.status?.tunnel.mode ?? "") ? "Tailscale 私网" : model.status?.tunnel.mode == "external" ? "自建服务器" : model.status?.tunnel.mode == "relay" ? "加密中继" : "待选择").foregroundStyle(.secondary)
                    Image(systemName: "chevron.right").font(.system(size: 12)).foregroundStyle(.secondary).accessibilityHidden(true)
                }.contentShape(Rectangle())
            }.buttonStyle(.plain).disabled(model.busy != nil).accessibilityIdentifier("desktop.connectionMethod")
            connectionDetails
            if let error = model.status?.tunnel.error {
                Text(error).font(.system(size: 12)).foregroundStyle(MoMoPalette.failure).textSelection(.enabled)
            }
        }
    }

    private var tunnelLabel: String {
        switch model.status?.tunnel.state {
        case "connected": String(localized: "可用")
        case "starting": String(localized: "准备中")
        case "reconnecting": String(localized: "恢复中")
        case "failed", "needs_setup": String(localized: "需要设置")
        default: String(localized: "已关闭")
        }
    }
}

private struct DesktopBackupRelay: View {
    let model: DesktopModel
    @State private var endpoint: String = ""
    @State private var registrationKey: String = ""
    @State private var saving = false
    @State private var localError: String?

    private var backup: AccessStatus.Tunnel? { model.status?.backupRelay }

    private var statusText: String {
        switch backup?.state {
        case "connected": return String(localized: "可用")
        case "starting": return String(localized: "连接中")
        case "reconnecting": return String(localized: "恢复中")
        case "needs_setup", "failed": return String(localized: "需要检查")
        default: return String(localized: "未启用")
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("备用加密中继").font(.body)
                Spacer()
                Text(statusText).font(.callout).foregroundStyle(backup?.state == "connected" ? .green : .secondary)
            }
            Text("与主通道并行运行，主链路受阻时手机自动无感切换。")
                .font(.caption).foregroundStyle(.secondary)
            TextField("https://relay.example.com", text: $endpoint)
                .textFieldStyle(.roundedBorder)
                .accessibilityIdentifier("settings.backupRelayEndpoint")
            SecureField("注册密钥（可选）", text: $registrationKey)
                .textFieldStyle(.roundedBorder)
                .accessibilityIdentifier("settings.backupRelayKey")
            HStack(spacing: 8) {
                Spacer()
                if backup != nil {
                    Button("关闭备用") {
                        Task { await save(enabled: false) }
                    }
                    .buttonStyle(.bordered)
                    .disabled(saving)
                    .accessibilityIdentifier("settings.disableBackupRelay")
                }
                Button(saving ? "正在保存" : "保存并启用") {
                    Task { await save(enabled: true) }
                }
                .buttonStyle(.borderedProminent)
                .disabled(saving || endpoint.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                .accessibilityIdentifier("settings.saveBackupRelay")
            }
            if let err = localError ?? backup?.error {
                Text(err).font(.system(size: 12)).foregroundStyle(MoMoPalette.failure).textSelection(.enabled)
            }
        }
        .onAppear {
            if endpoint.isEmpty, let existing = backup?.configuredEndpoint ?? backup?.endpoint {
                endpoint = existing
            }
        }
        .onChange(of: backup?.configuredEndpoint) { _, newValue in
            if endpoint.isEmpty, let newValue { endpoint = newValue }
        }
    }

    @MainActor
    private func save(enabled: Bool) async {
        saving = true
        localError = nil
        defer { saving = false }
        let body: [String: Any]
        if enabled {
            body = [
                "enabled": true,
                "endpoint": endpoint.trimmingCharacters(in: .whitespacesAndNewlines),
                "registration_key": registrationKey.trimmingCharacters(in: .whitespacesAndNewlines),
            ]
        } else {
            body = ["enabled": false]
        }
        let ok = await model.control("tunnel/backup-relay", body: body)
        if ok {
            registrationKey = ""
            if !enabled { endpoint = "" }
        } else {
            localError = model.failure ?? String(localized: "请填写有效的 https:// 中继地址。")
        }
    }
}

struct PairingQRCode: View {
    let payload: String
    @State private var image: NSImage?
    var body: some View {
        Group { if let image { Image(nsImage: image).interpolation(.none).resizable().scaledToFit() } else { ProgressView() } }
            .accessibilityLabel("手机配对二维码")
            .task(id: payload) {
                let filter = CIFilter.qrCodeGenerator(); filter.message = Data(payload.utf8); filter.correctionLevel = "M"
                guard let output = filter.outputImage, let cg = CIContext().createCGImage(output, from: output.extent) else { return }
                image = NSImage(cgImage: cg, size: output.extent.size)
            }
    }
}

struct DesktopChat: View {
    private let headerOverlap: CGFloat = 12
    @Bindable var model: DesktopModel
    var isActive: Bool = true
    var composerFocusToken: UInt64 = 0
    @Binding var noteID: String?
    let openNotebook: (String) -> Void
    let onOpenSettings: () -> Void
    @Binding var detailOpen: Bool
    @Binding var inspectorWidth: CGFloat
    @State private var composerScroll = ComposerScroll()
    @State private var previewAttachment: AgentAttachment?
    @State private var dismissedBriefingCardIDs: Set<String> = DreamDismissedCardsStore.load()
    @Environment(\.accessibilityReduceMotion) private var reduced

    private var briefingDocument: DreamBriefingDocument? {
        model.vaultSnapshot.briefingDocument
    }

    var body: some View {
        HStack(spacing: 0) {
            VStack(spacing: 0) {
                if let store = model.taskStore {
                    let isEmpty = store.isEmpty

                    // Iconic centered MoMo live mascot header with independent status dot & hover card.
                    VStack(spacing: isEmpty ? 18 : 6) {
                        ZStack(alignment: .bottomTrailing) {
                            PersonalAgentSlot(
                                size: isEmpty ? 136 : 54,
                                active: isActive && (isEmpty || store.hasActiveTask),
                                playful: isEmpty,
                                expression: store.hasActiveTask ? .thinking : .present
                            )
                            DesktopMascotStatusAnchor(
                                model: model,
                                online: model.isAgentOnline,
                                busy: store.hasActiveTask,
                                isLarge: isEmpty,
                                onOpenSettings: {
                                    model.managingConnection = true
                                    onOpenSettings()
                                }
                            )
                            .offset(x: isEmpty ? -18 : -2, y: isEmpty ? -22 : -4)
                        }
                        .zIndex(20)
                        PhoneBrandWordmark(.momo, size: isEmpty ? 22 : 12)
                    }
                    .frame(maxWidth: .infinity)
                    .frame(maxHeight: isEmpty ? .infinity : nil)
                    .padding(.top, isEmpty ? 0 : 18)
                    .padding(.bottom, isEmpty ? 0 : 8)
                    .zIndex(5)

                    if !isEmpty {
                        // Isolated transcript host: never re-evaluates or rebuilds 400+ message snapshot when typing in draft!
                        DesktopChatTranscriptStage(
                            store: store,
                            readingPosition: model.readingPosition,
                            composerScroll: composerScroll,
                            headerOverlap: headerOverlap,
                            isChatVisible: isActive && previewAttachment == nil,
                            isChatSelected: isActive,
                            onReadingPosition: model.rememberReadingPosition,
                            onPreviewAttachment: { previewAttachment = $0 },
                            onNavigateSources: {
                                model.failure = nil
                                model.selection = "sources"
                            },
                            onError: { model.failure = $0 }
                        )
                        .padding(.top, -headerOverlap)
                    }

                    DesktopHomeSuggestionsHost(
                        store: store,
                        briefingDocument: briefingDocument,
                        compact: !isEmpty,
                        dismissedBriefingCardIDs: $dismissedBriefingCardIDs,
                        onSent: { composerScroll.requestLatest() },
                        onOpenBriefing: { model.selection = "today" },
                        onOpenNotebook: { model.selection = "memory" },
                        onError: { model.failure = $0 }
                    )
                    .frame(maxWidth: 724)

                    RemoteTaskControlsView(store: store, returnDesktop: {
                        do { try model.desktopHost?.returnControl() }
                        catch { model.failure = error.localizedDescription }
                    })
                    .frame(maxWidth: 724)

                    RemoteTaskRecoveryView(store: store)
                        .frame(maxWidth: 724)

                    if let failure = store.interactionFailure {
                        Text(failure)
                            .font(.system(size: 12))
                            .foregroundStyle(MoMoPalette.failure)
                            .padding(.bottom, 4)
                    }

                    DesktopComposerHost(
                        store: store,
                        focusRequestToken: composerFocusToken,
                        onSent: { composerScroll.requestLatest() },
                        onPreviewAttachment: { previewAttachment = $0 },
                        onError: { model.failure = $0 }
                    )
                    .frame(maxWidth: 724)
                    .padding(.horizontal, 28)
                    .padding(.bottom, 18)
                    .padding(.top, 8)
                } else {
                    Spacer()
                    ZStack(alignment: .bottomTrailing) {
                        PersonalAgentSlot(size: 136, active: false, expression: .concerned)
                        DesktopMascotStatusAnchor(
                            model: model,
                            online: false,
                            busy: false,
                            isLarge: true,
                            onOpenSettings: {
                                model.managingConnection = true
                                onOpenSettings()
                            }
                        )
                        .offset(x: -18, y: -22)
                    }
                    .zIndex(20)
                    PhoneBrandWordmark(.momo, size: 22).padding(.top, 10)
                    Text("MoMo 暂时没有连接上")
                        .font(.system(size: 14.5, weight: .medium))
                        .foregroundStyle(MoMoPalette.muted)
                        .padding(.top, 4)
                    Button("检查连接") {
                        model.managingConnection = true
                        onOpenSettings()
                    }
                    .buttonStyle(DesktopSetupButton(minimumHeight: 42, fontSize: 13.5))
                    .frame(width: 200)
                    .padding(.top, 14)
                    Spacer()
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(MoMoPalette.pane)

            DesktopRightInspectorContainer(isOpen: $detailOpen, width: $inspectorWidth) {
                if let noteID, let note = model.vaultSnapshot.byID[noteID] {
                    VStack(alignment: .leading) {
                        HStack {
                            Button("任务") { self.noteID = nil }
                            Spacer()
                            Button("打开完整笔记本") { openNotebook(note.id) }
                            Button { detailOpen = false; self.noteID = nil } label: { Image(systemName: "xmark") }
                                .accessibilityLabel("收起笔记")
                        }.buttonStyle(.borderless).padding()
                        ScrollView {
                            ClientMemoryContent(memory: note, allMemories: model.vaultSnapshot.activeMemories,
                                                onSelectLinkedMemory: { self.noteID = $0.id }, borderless: true)
                                .padding(.horizontal)
                        }
                    }
                } else {
                    VStack(spacing: 0) {
                        let tasksSnap = AgentActiveTasksSnapshot(store: model.taskStore)
                        HStack(spacing: 8) {
                            Text("任务")
                                .font(.system(size: 13, weight: .semibold))
                                .foregroundStyle(MoMoPalette.ink)
                            Spacer(minLength: 8)
                            if tasksSnap.count > 0 {
                                Text("\(tasksSnap.count) 项进行中")
                                    .font(.system(size: 11))
                                    .foregroundStyle(MoMoPalette.muted)
                            }
                            Button {
                                withAnimation(reduced ? nil : DesktopRightInspectorContainer<EmptyView>.toggleAnimation) {
                                    detailOpen = false
                                }
                            } label: {
                                Image(systemName: "xmark")
                                    .font(.system(size: 11.5, weight: .medium))
                                    .foregroundStyle(MoMoPalette.muted)
                                    .frame(width: 26, height: 26)
                                    .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .help("收起任务栏")
                            .accessibilityLabel("收起任务栏")
                        }
                        .padding(.leading, 16)
                        .padding(.trailing, 10)
                        .frame(height: 44)
                        .overlay(alignment: .bottom) {
                            Rectangle().fill(MoMoPalette.borderSubtle).frame(height: 0.5)
                        }

                        AgentActiveTasksSheet(store: model.taskStore, isPopover: true)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(MoMoPalette.pane)
        .task {
            if model.memories.isEmpty {
                await model.loadContextIfStale(maxAge: 15)
            }
        }
        .clientAttachmentPreviewPresenter($previewAttachment)
        .animation(reduced ? nil : .spring(response: 0.5, dampingFraction: 0.86), value: model.taskStore?.isEmpty)
    }
}

/// Independent green/red status dot placed at the bottom-right of the Chat MoMo avatar.
/// Hovering (or clicking) the dot reveals a compact non-wrapping status popover; when offline, includes a direct link to Settings.
private struct DesktopMascotStatusAnchor: View {
    let model: DesktopModel
    let online: Bool
    let busy: Bool
    let isLarge: Bool
    let onOpenSettings: () -> Void
    @State private var dotHovered = false
    @State private var popoverHovered = false
    @State private var showingPopover = false
    @State private var closeTask: Task<Void, Never>?

    private var dotColor: Color {
        online
            ? Color(.sRGB, red: 40.0 / 255, green: 200.0 / 255, blue: 64.0 / 255)
            : Color(.sRGB, red: 255.0 / 255, green: 69.0 / 255, blue: 58.0 / 255)
    }

    private var statusTitle: String {
        if !online { return "MoMo 尚未运行" }
        return busy ? "MoMo 正在思考…" : "MoMo 正在运行"
    }

    private var moodText: String {
        if !online { return "本地引擎休眠中，可前往设置检查连接" }
        if busy { return "正在认真处理你的任务，稍等片刻 ✦" }
        return "耳朵竖着，等你随时喊我 ✦"
    }

    private func scheduleCloseIfNeeded() {
        closeTask?.cancel()
        guard !dotHovered && !popoverHovered else { return }
        closeTask = Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(220))
            if !Task.isCancelled && !dotHovered && !popoverHovered {
                showingPopover = false
            }
        }
    }

    var body: some View {
        let dotSize: CGFloat = isLarge ? 16 : 11
        let ringWidth: CGFloat = isLarge ? 3 : 2.2

        Button {
            closeTask?.cancel()
            showingPopover.toggle()
        } label: {
            Circle()
                .fill(dotColor)
                .frame(width: dotSize, height: dotSize)
                .overlay {
                    Circle().stroke(MoMoPalette.pane, lineWidth: ringWidth)
                }
                .shadow(color: Color.black.opacity(0.14), radius: 2, x: 0, y: 1)
                .scaleEffect(dotHovered ? 1.15 : 1.0)
                .padding(5)
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .onHover { inside in
            withAnimation(.easeOut(duration: 0.14)) {
                dotHovered = inside
            }
            if inside {
                closeTask?.cancel()
                showingPopover = true
            } else {
                scheduleCloseIfNeeded()
            }
        }
        .popover(isPresented: $showingPopover, arrowEdge: .bottom) {
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 6) {
                    Circle()
                        .fill(dotColor)
                        .frame(width: 7, height: 7)
                    Text(statusTitle)
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(MoMoPalette.ink)
                    if !online {
                        Spacer(minLength: 10)
                        Button {
                            showingPopover = false
                            onOpenSettings()
                        } label: {
                            HStack(spacing: 2) {
                                Text("前往设置")
                                Image(systemName: "chevron.right")
                                    .font(.system(size: 9.5, weight: .semibold))
                            }
                            .font(.system(size: 11.5, weight: .medium))
                            .foregroundStyle(Color.accentColor)
                        }
                        .buttonStyle(.plain)
                        .help("打开设置检查连接")
                    }
                }
                Text(moodText)
                    .font(.system(size: 12))
                    .foregroundStyle(MoMoPalette.ink.opacity(0.84))
                    .fixedSize(horizontal: true, vertical: false)

                Rectangle()
                    .fill(MoMoPalette.borderSubtle)
                    .frame(height: 0.5)
                    .padding(.top, 2)

                HStack(spacing: 14) {
                    let todayKey = DesktopTranscriptSnapshot.dayKey(for: Date())
                    let todayCount = model.transcriptSnapshot.windowsByDayKey[todayKey]?.count ?? 0
                    let memoryCount = model.vaultSnapshot.activeMemories.count
                    Text("今日转录 \(todayCount) 段")
                    Text("记忆 \(memoryCount) 篇")
                }
                .font(.system(size: 11).monospacedDigit())
                .foregroundStyle(MoMoPalette.muted)
                .fixedSize(horizontal: true, vertical: false)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 12)
            .background(MoMoPalette.paper)
            .onHover { inside in
                popoverHovered = inside
                if inside {
                    closeTask?.cancel()
                } else {
                    scheduleCloseIfNeeded()
                }
            }
        }
        .onDisappear { closeTask?.cancel() }
        .accessibilityLabel(statusTitle)
    }
}

/// Strictly isolated transcript stage so typing in `store.draft` NEVER rebuilds `ChatRenderSnapshot`.
private struct DesktopChatTranscriptStage: View {
    let store: RemoteTaskStore
    let readingPosition: ChatReadingPosition?
    let composerScroll: ComposerScroll
    let headerOverlap: CGFloat
    let isChatVisible: Bool
    let isChatSelected: Bool
    let onReadingPosition: (ChatReadingPosition) -> Void
    let onPreviewAttachment: (AgentAttachment) -> Void
    let onNavigateSources: () -> Void
    let onError: (String) -> Void

    var body: some View {
        let snapshot = ChatRenderSnapshot(
            store: store,
            readingPosition: readingPosition
        )
        ChatRendererView(
            snapshot: snapshot,
            composerScroll: composerScroll,
            isChatVisible: isChatVisible,
            isChatSelected: isChatSelected,
            headerInset: headerOverlap,
            onReadingPosition: onReadingPosition,
            onAttachment: { id in
                if let att = store.attachment(id: id) {
                    onPreviewAttachment(att)
                }
            },
            onRetryMessage: { id in
                do {
                    if try store.reselectRecording(id: id) {
                        onNavigateSources()
                    } else {
                        Task { await store.checkAgain(id: id) }
                    }
                } catch {
                    onError(error.localizedDescription)
                }
            },
            onQuickReply: { text in
                do {
                    try store.enqueueIndependentMessage(text)
                } catch {
                    onError(error.localizedDescription)
                }
            },
            onLoadOlder: {
                Task { await store.loadOlderPage() }
            }
        )
        .frame(maxWidth: 760)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

private struct DesktopHomeSuggestionsHost: View {
    let store: RemoteTaskStore
    let briefingDocument: DreamBriefingDocument?
    let compact: Bool
    @Binding var dismissedBriefingCardIDs: Set<String>
    let onSent: () -> Void
    let onOpenBriefing: () -> Void
    let onOpenNotebook: () -> Void
    let onError: (String) -> Void

    var body: some View {
        if !store.hasDraftContent,
           !store.hasActiveTask,
           let doc = briefingDocument,
           !doc.cards.filter({ !$0.isDismissed(in: dismissedBriefingCardIDs, headline: doc.headline) }).isEmpty {
            DreamHomeCardsSection(
                document: doc,
                dismissedIDs: $dismissedBriefingCardIDs,
                compact: compact,
                onSelectCard: { card in
                    do {
                        try store.enqueueIndependentMessage(card.prompt)
                        onSent()
                        Task { await store.refresh(userInitiated: true) }
                    } catch {
                        onError(error.localizedDescription)
                    }
                },
                onOpenBriefing: onOpenBriefing,
                onOpenNotebook: onOpenNotebook
            )
            .padding(.top, compact ? 6 : 2)
            .padding(.bottom, compact ? 4 : 6)
        }
    }
}

/// Codex-aligned 30pt segmented capsule for switching Standard vs Creator mode in the top gray chrome bar.
private struct DesktopChatModeCapsule: View {
    @MainActor private static var cachedModeByStore: [ObjectIdentifier: ChatMode] = [:]

    let store: RemoteTaskStore
    @State private var currentMode: ChatMode
    @State private var loaded: Bool
    @State private var switching = false
    @Environment(\.colorScheme) private var colorScheme

    init(store: RemoteTaskStore) {
        self.store = store
        let cached = Self.cachedModeByStore[ObjectIdentifier(store)]
        _currentMode = State(initialValue: cached ?? .standard)
        _loaded = State(initialValue: cached != nil)
    }

    var body: some View {
        HStack(spacing: 1) {
            modeOption(.standard, title: String(localized: "日常"))
            modeOption(.creator, title: String(localized: "创作"))
        }
        .padding(3)
        .frame(height: 30)
        .background(
            MoMoPalette.ink.opacity(colorScheme == .dark ? 0.075 : 0.048),
            in: RoundedRectangle(cornerRadius: 9, style: .continuous)
        )
        .task(id: ObjectIdentifier(store)) {
            if let fetched = try? await store.chatMode() {
                Self.cachedModeByStore[ObjectIdentifier(store)] = fetched
                currentMode = fetched
                loaded = true
            }
        }
        .opacity(loaded ? 1 : 0.75)
    }

    private func modeOption(_ mode: ChatMode, title: String) -> some View {
        let selected = currentMode == mode
        return Button {
            guard !switching, currentMode != mode else { return }
            let previous = currentMode
            currentMode = mode
            Self.cachedModeByStore[ObjectIdentifier(store)] = mode
            switching = true
            Task {
                defer { switching = false }
                if let updated = try? await store.chatMode(setting: mode) {
                    Self.cachedModeByStore[ObjectIdentifier(store)] = updated
                    currentMode = updated
                } else {
                    Self.cachedModeByStore[ObjectIdentifier(store)] = previous
                    currentMode = previous
                }
            }
        } label: {
            Text(LocalizedStringKey(title))
                .font(.system(size: 13, weight: selected ? .medium : .regular))
                .foregroundStyle(selected ? MoMoPalette.ink : MoMoPalette.ink.opacity(0.62))
                .padding(.horizontal, 10)
                .frame(height: 24)
                .background {
                    if selected {
                        RoundedRectangle(cornerRadius: 6.5, style: .continuous)
                            .fill(MoMoPalette.paper)
                            .shadow(
                                color: colorScheme == .dark ? .clear : Color.black.opacity(0.06),
                                radius: 2,
                                x: 0,
                                y: 1
                            )
                    }
                }
                .contentShape(RoundedRectangle(cornerRadius: 6.5, style: .continuous))
        }
        .buttonStyle(.plain)
        .help(mode == .creator ? "切换至深度创作模式" : "切换至日常对话模式")
    }
}

private struct DesktopComposerHost: View {
    let store: RemoteTaskStore
    var focusRequestToken: UInt64 = 0
    let onSent: () -> Void
    let onPreviewAttachment: (AgentAttachment) -> Void
    let onError: (String) -> Void

    var body: some View {
        ClientComposer(
            text: Binding(get: { store.draft }, set: { store.setDraft($0) }),
            store: store,
            inputID: "desktop.message",
            sendID: "desktop.send",
            prompt: String(localized: "发消息给 MoMo"),
            focusRequestToken: focusRequestToken,
            onPreviewAttachment: onPreviewAttachment,
            onError: onError
        ) {
            do {
                try store.enqueue()
                onSent()
                Task { await store.refresh(userInitiated: true) }
            } catch {
                onError(error.localizedDescription)
            }
        }
    }
}

private struct DesktopActiveTasksBadgeButton: View {
    let store: RemoteTaskStore?
    @Binding var showingActiveTasks: Bool
    @State private var hovered = false
    @Environment(\.accessibilityReduceMotion) private var reducedMotion

    var body: some View {
        let tasksSnap = AgentActiveTasksSnapshot(store: store)
        Button {
            withAnimation(reducedMotion ? nil : DesktopRightInspectorContainer<EmptyView>.toggleAnimation) {
                showingActiveTasks.toggle()
            }
        } label: {
            HStack(spacing: 6) {
                if tasksSnap.count > 0 {
                    SandWorkingDots()
                } else {
                    Image(systemName: "list.bullet")
                        .font(.system(size: 14.5, weight: .regular))
                        .accessibilityHidden(true)
                }
                Text("任务")
                    .font(.system(size: 13, weight: .medium))
                if let badge = tasksSnap.badgeText {
                    Text(badge)
                        .font(.system(size: 10.5, weight: .semibold).monospacedDigit())
                        .foregroundStyle(MoMoPalette.ink)
                        .padding(.horizontal, 5)
                        .frame(minWidth: 16, minHeight: 16)
                        .background(MoMoPalette.ink.opacity(0.10), in: Capsule())
                        .accessibilityHidden(true)
                }
            }
            .foregroundStyle(showingActiveTasks || hovered ? MoMoPalette.ink : MoMoPalette.ink.opacity(0.62))
            .padding(.horizontal, 10)
            .frame(height: 30)
            .background(
                showingActiveTasks ? MoMoPalette.activeFill : (hovered ? MoMoPalette.hoverFill : Color.clear),
                in: RoundedRectangle(cornerRadius: 9, style: .continuous)
            )
            .contentShape(RoundedRectangle(cornerRadius: 9, style: .continuous))
        }
        .buttonStyle(MoMoPressableButtonStyle(scale: 0.96))
        .onHover { hovered = $0 }
        .help(showingActiveTasks ? "收起任务详情栏" : "展开正在进行的任务")
        .accessibilityLabel(tasksSnap.count > 0 ? LocalizedStringKey("正在进行的任务，\(tasksSnap.count) 项") : LocalizedStringKey("正在进行的任务"))
        .accessibilityIdentifier("desktop.activeTasks")
    }
}

private struct RecordingScreeningSettings: View {
    let model: DesktopModel
    @State private var draft = ""
    private var limit: Int? { model.lifePulseConfig.recordingTokenLimit }
    private var value: Int? { Int(draft.trimmingCharacters(in: .whitespaces)) }
    private var valid: Bool { draft.isEmpty || (value ?? 0) > 0 }

    var body: some View {
        Toggle("录音初筛", isOn: Binding(
            get: { limit != 0 },
            set: { save($0 ? nil : 0) }
        ))
        .onChange(of: limit, initial: true) { _, current in
            draft = current.flatMap { $0 > 0 ? String($0) : nil } ?? ""
        }
        if limit != 0 {
            HStack {
                Text("每 24 小时初筛用量上限")
                Spacer()
                TextField("不限", text: $draft)
                    .frame(width: 110)
                    .multilineTextAlignment(.trailing)
                    .accessibilityIdentifier("settings.recordingTokenLimit")
                    .onSubmit { if valid { save(value) } }
                Text("Token")
                Button("保存") { save(value) }
                    .disabled(!valid || value == limit)
            }
            Text(valid ? "留空即可取消上限。手动设限后，剩余额度不足时将暂停初筛，可能延迟或错过提醒。转交主助手后的用量另计。" : "请输入正整数，或留空取消上限。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    private func save(_ newLimit: Int?) {
        var next = model.lifePulseConfig
        next.recordingTokenLimit = newLimit
        model.updateLifePulseConfiguration(next)
        guard model.lifePulseSaveError == nil else { return }
        draft = limit.flatMap { $0 > 0 ? String($0) : nil } ?? ""
    }
}

struct DesktopSettings: View {
    private enum Page: String, CaseIterable, Identifiable {
        case general = "通用", model = "模型", speech = "声纹与转录", pairing = "设备", connectors = "连接器", controls = "电脑控制", runtime = "运行环境"
        var id: Self { self }
        var icon: String {
            switch self {
            case .general: "gearshape"
            case .model: "sparkles"
            case .speech: "person.wave.2"
            case .pairing: "iphone"
            case .connectors: "link.circle"
            case .controls: "cursorarrow.click"
            case .runtime: "cpu"
            }
        }
    }

    private enum Location: Equatable {
        case pane(Page)
        case connectionMethod

        var page: Page {
            switch self {
            case .pane(let page): page
            case .connectionMethod: .pairing
            }
        }

        var title: LocalizedStringKey {
            self == .connectionMethod ? "连接方式" : LocalizedStringKey(page.rawValue)
        }
    }

    @Bindable var model: DesktopModel
    @State private var history: [Location] = [.pane(.general)]
    @State private var index = 0
    @State private var search = ""
    @State private var permissions = DesktopPermissionsController()
    @State private var showingEngineTasks = false
    @State private var showingProactivePromptEditor = false
    private var location: Location { history[index] }
    private var page: Page { location.page }

    private func navigate(_ next: Location) {
        guard next != location else { return }
        history.removeSubrange((index + 1)..<history.count)
        history.append(next)
        index += 1
    }

    var body: some View {
        NavigationSplitView(columnVisibility: .constant(.all)) {
            List(selection: Binding(get: { page }, set: { navigate(.pane($0)) })) {
                ForEach(matchingPages) { destination in
                    Label(LocalizedStringKey(destination.rawValue), systemImage: destination.icon)
                        .symbolVariant(.none)
                        .symbolRenderingMode(.monochrome)
                    .tag(destination)
                    .accessibilityIdentifier("settings." + destination.rawValue)
                }
                if matchingPages.isEmpty {
                    Text("没有匹配的设置").font(.callout).foregroundStyle(.secondary)
                }
            }
            .listStyle(.sidebar)
            .toolbar(removing: .sidebarToggle)
            .searchable(text: $search, placement: .sidebar, prompt: Text("搜索"))
            .onSubmit(of: .search) { if let first = matchingPages.first { navigate(.pane(first)) } }
            .navigationSplitViewColumnWidth(min: 172, ideal: 196, max: 240)
        } detail: {
            Group {
                switch page {
                case .model: modelSettings
                case .speech: DesktopVoiceprintsAndSpeechView(model: model)
                case .pairing:
                    DesktopDevices(model: model, showingMethod: Binding(
                        get: { location == .connectionMethod },
                        set: { show in
                            if show { navigate(.connectionMethod) }
                            else if index > 0, history[index - 1] == .pane(.pairing) { index -= 1 }
                            else { navigate(.pane(.pairing)) }
                        }
                    ))
                case .connectors: DesktopConnectorsView(model: model)
                case .general, .controls, .runtime: preferences
                }
            }
            .navigationTitle(location.title)
            .toolbar {
                ToolbarItemGroup(placement: .navigation) {
                    Button("后退", systemImage: "chevron.backward") { index -= 1 }
                        .disabled(index == 0).keyboardShortcut("[", modifiers: .command)
                        .accessibilityIdentifier("settings.back")
                    Button("前进", systemImage: "chevron.forward") { index += 1 }
                        .disabled(index + 1 >= history.count).keyboardShortcut("]", modifiers: .command)
                        .accessibilityIdentifier("settings.forward")
                }
            }
        }
        .navigationSplitViewStyle(.balanced)
        .frame(minWidth: 680, idealWidth: 790, minHeight: 450, idealHeight: 540)
        .environment(\.desktopSettingsDensity, true)
        .onAppear {
            model.loadLifePulseConfiguration()
            if model.managingModel { open(.model); model.managingModel = false }
            else if model.managingConnection { open(.pairing); model.managingConnection = false }
        }
        .sheet(isPresented: $showingProactivePromptEditor) {
            DesktopProactivePromptEditorSheet(model: model)
        }
        .onChange(of: model.managingConnection) { _, show in
            if show { open(.pairing); model.managingConnection = false }
        }
        .onChange(of: model.managingModel) { _, show in
            if show { open(.model); model.managingModel = false }
        }
    }

    private func open(_ page: Page) {
        search = ""
        navigate(.pane(page))
    }

    private var matchingPages: [Page] {
        let query = search.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !query.isEmpty else { return Page.allCases }
        return Page.allCases.filter { destination in
            let terms: [String]
            switch destination {
            case .general: terms = [String(localized: "通用"), String(localized: "应用更新"), String(localized: "自动更新"), String(localized: "检查更新"), String(localized: "更新方式"), String(localized: "版本"), "Updates", String(localized: "主动守护"), String(localized: "巡检频率"), String(localized: "勿扰时段"), String(localized: "守护规则"), "Life Pulse", String(localized: "提示词"), String(localized: "时间线"), String(localized: "凌晨记录默认折叠至"), String(localized: "生活插画")]
            case .controls: terms = [String(localized: "电脑控制"), String(localized: "屏幕与控制权限"), String(localized: "连接与权限")]
            case .runtime: terms = [String(localized: "运行环境"), String(localized: "智能体引擎"), String(localized: "结果文件夹"), "DeepSeek Harness", "SuperAgent", "Antigravity", "ACP", "Proactive"]
            case .model: terms = [String(localized: "模型"), String(localized: "聊天模式"), String(localized: "创作"), "Creator", "API", "Codex", "Claude", "Antigravity", "Gemini", "agy"]
            case .speech: terms = [String(localized: "声纹与转录"), String(localized: "声纹"), String(localized: "转录"), String(localized: "说话人"), "MOSS", "ReDimNet2", "Core ML", String(localized: "热词")]
            case .pairing: terms = [String(localized: "设备"), String(localized: "配对手机"), String(localized: "网络代理"), "Tailscale", String(localized: "远程访问")]
            case .connectors: terms = [String(localized: "连接器"), String(localized: "飞书"), "Feishu", "Lark", String(localized: "邮件"), "Email", "Composio", "Outlook", "Gmail", "OAuth"]
            }
            return terms.contains { $0.localizedStandardContains(query) }
        }
    }

    private var modelSettings: some View {
        Form {
            if let notice = model.taskStore?.providerNotice {
                HStack(alignment: .top, spacing: 10) {
                    Image(systemName: "info.circle.fill")
                        .font(.system(size: 15))
                        .foregroundStyle(.secondary)
                        .padding(.top, 1)
                        .accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 4) {
                        Text(verbatim: notice.title)
                            .font(.system(size: 13, weight: .medium))
                        Text(verbatim: notice.message)
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: 0)
                }
                .accessibilityIdentifier("settings.providerNotice")
            }
            if let store = model.taskStore {
                ChatModeSettings(store: store)
            }
            Section("接入方式") {
                ModelConnectionFields(model: model)
            }
            if model.status?.agentOnline == true {
                HStack {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("MoMo 正在运行").font(.system(size: 14))
                        Text("可直接点击「更换接入服务」切换供应商或模型，保存时将自动重启生效").font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("停止运行") { model.stopAgent() }
                        .buttonStyle(.bordered)
                        .disabled(!model.ownsAgent).accessibilityIdentifier("settings.stopAgent")
                }
            }
            if let busy = model.busy { ProgressView(busy).controlSize(.small) }
            if let failure = model.failure { Text(failure).font(.callout).foregroundStyle(MoMoPalette.failure).textSelection(.enabled) }
        }
        .formStyle(.grouped)
    }

    private var preferences: some View {
        Form {
            switch page {
            case .general: dailyPreferences
            case .controls: controlPreferences
            case .runtime: runtimePreferences
            case .model, .pairing, .connectors, .speech: EmptyView()
            }
        }
        .formStyle(.grouped)
        .task(id: page == .runtime) {
            guard page == .runtime else { return }
            while !Task.isCancelled {
                if model.status?.agentOnline == true {
                    await model.refreshProactiveSnapshot()
                }
                do { try await Task.sleep(for: .seconds(8)) } catch { break }
            }
        }
    }

    @ViewBuilder private var dailyPreferences: some View {
        Section("主动守护") {
            if let error = model.lifePulseSaveError {
                Text(error).foregroundStyle(.red)
            }
            if model.modelProvider != .agy {
                RecordingScreeningSettings(model: model)
            }
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("触发频率").font(.system(size: 14))
                    Text("定时检查日程、录音和飞书的间隔。新录音的初筛单独运行。")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Spacer(minLength: 16)
                Picker("触发频率", selection: Binding(
                    get: { model.lifePulseConfig.intervalMinutes },
                    set: { mins in
                        var next = model.lifePulseConfig
                        next.intervalMinutes = mins
                        model.updateLifePulseConfiguration(next)
                    }
                )) {
                    let options = DesktopLifePulseConfig.intervalOptions.contains(model.lifePulseConfig.intervalMinutes)
                        ? DesktopLifePulseConfig.intervalOptions
                        : (DesktopLifePulseConfig.intervalOptions + [model.lifePulseConfig.intervalMinutes]).sorted()
                    ForEach(options, id: \.self) { mins in
                        Text(DesktopLifePulseConfig.intervalLabel(for: mins)).tag(mins)
                    }
                }
                .labelsHidden()
                .fixedSize()
                .accessibilityIdentifier("settings.lifePulse.interval")
            }

            Toggle(isOn: Binding(
                get: { model.lifePulseConfig.quietEnabled },
                set: { enabled in
                    var next = model.lifePulseConfig
                    next.quietEnabled = enabled
                    model.updateLifePulseConfiguration(next)
                }
            )) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("勿扰时段").font(.system(size: 14))
                    Text("该时段内默认静默，除非临近日程、运动或刚醒来。")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
            }
            .toggleStyle(.switch)
            .controlSize(.small)
            .accessibilityIdentifier("settings.lifePulse.quietEnabled")

            if model.lifePulseConfig.quietEnabled {
                HStack(spacing: 10) {
                    Text("静默时间").font(.system(size: 13.5)).foregroundStyle(.secondary)
                    Spacer(minLength: 12)
                    Picker("开始", selection: Binding(
                        get: { model.lifePulseConfig.quietStart },
                        set: { value in
                            var next = model.lifePulseConfig
                            next.quietStart = value
                            model.updateLifePulseConfiguration(next)
                        }
                    )) {
                        let opts = DesktopLifePulseConfig.halfHourOptions.contains(model.lifePulseConfig.quietStart)
                            ? DesktopLifePulseConfig.halfHourOptions
                            : [model.lifePulseConfig.quietStart] + DesktopLifePulseConfig.halfHourOptions
                        ForEach(opts, id: \.self) { hm in
                            Text(hm).tag(hm)
                        }
                    }
                    .labelsHidden()
                    .fixedSize()
                    .accessibilityIdentifier("settings.lifePulse.quietStart")

                    Text("至").font(.system(size: 13)).foregroundStyle(.secondary)

                    Picker("结束", selection: Binding(
                        get: { model.lifePulseConfig.quietEnd },
                        set: { value in
                            var next = model.lifePulseConfig
                            next.quietEnd = value
                            model.updateLifePulseConfiguration(next)
                        }
                    )) {
                        let opts = DesktopLifePulseConfig.halfHourOptions.contains(model.lifePulseConfig.quietEnd)
                            ? DesktopLifePulseConfig.halfHourOptions
                            : [model.lifePulseConfig.quietEnd] + DesktopLifePulseConfig.halfHourOptions
                        ForEach(opts, id: \.self) { hm in
                            Text(hm).tag(hm)
                        }
                    }
                    .labelsHidden()
                    .fixedSize()
                    .accessibilityIdentifier("settings.lifePulse.quietEnd")
                }
            }

            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("守护规则（Markdown）").font(.system(size: 14))
                    Text("以 PROACTIVE_PREFERENCES.md 存储，你和 MoMo 都可直接编辑。")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Spacer(minLength: 16)
                Button("编辑规则") { showingProactivePromptEditor = true }
                    .buttonStyle(.bordered)
                    .accessibilityIdentifier("settings.lifePulse.editPrompt")
            }
        }

        Section("时间线") {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("凌晨记录默认折叠至").font(.system(size: 14))
                    Text("只折叠显示，不改变录音日期。默认 08:00。")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Spacer(minLength: 16)
                if model.dayStartHour != TranscriptReadingBoundary.defaultHour {
                    Button("恢复默认") { model.selectDayStartHour(TranscriptReadingBoundary.defaultHour) }
                        .buttonStyle(.bordered)
                        .accessibilityIdentifier("settings.dayStartHour.reset")
                }
                Picker("凌晨记录默认折叠至", selection: Binding(
                    get: { model.dayStartHour },
                    set: { model.selectDayStartHour($0) }
                )) {
                    ForEach(Array(TranscriptReadingBoundary.hourRange), id: \.self) { hour in
                        Text(TranscriptReadingBoundary.label(for: hour)).tag(hour)
                    }
                }
                .labelsHidden()
                .fixedSize()
                .accessibilityIdentifier("settings.dayStartHour")
            }
        }
        Section {
            VStack(alignment: .leading, spacing: 7) {
                LifeIllustrationSettingsControls(store: model.lifeIllustrations)
            }
            .toggleStyle(.switch).controlSize(.small)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        DesktopUpdateSettingsSection(updater: model.updater) {
            model.prepareForUpdateRestart()
        }
    }

    @ViewBuilder private var controlPreferences: some View {
        Section("电脑控制") {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("屏幕与控制权限").font(.system(size: 14))
                    Text("在系统设置「隐私与安全性」开启辅助功能与屏幕录制后，MoMo 与配对手机可查看和操作电脑")
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }
                Spacer(minLength: 16)
                Button("管理") { permissions.present() }
                    .buttonStyle(.bordered)
                    .accessibilityIdentifier("settings.permissions")
            }
            HStack {
                Text("电脑控制权").fontWeight(.regular)
                Spacer()
                if model.desktopHost?.humanHasControl == true {
                    Button("交还 MoMo") {
                        do { try model.desktopHost?.returnControl() }
                        catch { model.desktopFailure = error.localizedDescription }
                    }
                    .buttonStyle(.bordered)
                    .accessibilityIdentifier("settings.returnControl")
                } else {
                    Text(model.desktopHost == nil ? "尚未连接" : "MoMo").foregroundStyle(.secondary)
                }
            }
            if let error = model.desktopFailure { Text(error).font(.system(size: 12)).foregroundStyle(MoMoPalette.failure) }
        }
    }

    @ViewBuilder private var runtimePreferences: some View {
        let activeEngineIsAgy: Bool = {
            if let runningEngine = model.proactiveSnapshot?.engine?.lowercased(), !runningEngine.isEmpty {
                return runningEngine == "agy"
            }
            return model.modelProvider == .agy
        }()
        Section("智能体引擎") {
            HStack {
                Text("Agent Runtime").font(.system(size: 14))
                Spacer(minLength: 16)
                Text(activeEngineIsAgy ? "Antigravity ACP" : "DeepSeek Harness").foregroundStyle(.secondary)
            }
            if let snap = model.proactiveSnapshot {
                if let usage = snap.recordingUsage {
                    VStack(alignment: .leading, spacing: 4) {
                        Text("录音初筛 · 近 24 小时")
                        Text("\(usage.tokens) Token · \(usage.calls) 次初筛 · 转交主助手 \(usage.handoffs) 次")
                        if let limit = usage.limit, limit > 0 { Text("初筛上限 \(limit) Token") }
                        if usage.estimated_calls > 0 { Text("含 \(usage.estimated_calls) 次估算用量") }
                        if usage.paused { Text("初筛已暂停，待处理 \(usage.pending) 段") }
                        if usage.failures > 0 { Text("初筛失败 \(usage.failures) 次，请检查模型服务。") }
                    }.font(.callout)
                }
                HStack(spacing: 12) {
                    VStack(alignment: .leading, spacing: 3) {
                        Text("引擎状态").font(.system(size: 14))
                        Text(snap.dshReady
                             ? String(localized: "已就绪 · 进行中 \(snap.activeTickets) · 已分析 \(snap.totalDecisions)")
                             : (activeEngineIsAgy
                                ? String(localized: "正在启动 Antigravity ACP…")
                                : String(localized: "正在启动 DeepSeek SuperAgent…")))
                            .font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("查看任务") { showingEngineTasks.toggle() }
                        .buttonStyle(.bordered)
                        .accessibilityIdentifier("settings.superagentTasks")
                        .popover(isPresented: $showingEngineTasks, arrowEdge: .bottom) {
                            AgentActiveTasksSheet(store: model.taskStore, isPopover: true)
                                .frame(width: 420)
                                .frame(minHeight: 300, maxHeight: 540)
                        }
                }
            }
        }
        Section("运行环境") {
            if model.hasBundledRuntime {
                HStack {
                    Text("运行组件")
                    Spacer()
                    Text("已内置").foregroundStyle(.secondary)
                }
            } else {
                settingsAction("运行组件", action: "准备", id: "settings.prepareRuntime", disabled: model.busy != nil) {
                    Task { await model.prepare() }
                }
            }
            settingsAction("结果文件夹", action: "打开", id: "settings.openResults") { model.showFiles() }
            if let busy = model.busy { ProgressView(busy).controlSize(.small) }
            if let failure = model.failure { Text(failure).font(.system(size: 12)).foregroundStyle(MoMoPalette.failure) }
        }
    }

    private func settingsAction(_ title: String, action label: String, id: String, disabled: Bool = false, perform: @escaping () -> Void) -> some View {
        HStack {
            Text(LocalizedStringKey(title)).font(.system(size: 14))
            Spacer()
            Button(LocalizedStringKey(label), action: perform)
                .buttonStyle(.bordered)
                .disabled(disabled).accessibilityIdentifier(id)
        }
    }
}

/// The presentation owns its measured height so each pairing step can resize the sheet.
private struct DesktopPairingSheet: View {
    let model: DesktopModel
    let onFinish: () -> Void
    @State private var contentHeight: CGFloat = 360

    var body: some View {
        if #available(macOS 15, *) {
            content.presentationSizing(PairingPresentationSize(height: min(contentHeight, 640)))
        } else {
            content
        }
    }

    private var content: some View {
        ScrollView {
            DesktopOnboardingPairing(model: model, onFinish: onFinish)
                .padding(20).frame(maxWidth: .infinity).fixedSize(horizontal: false, vertical: true)
                .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { contentHeight = $0 }
        }.frame(width: 480, height: min(contentHeight, 640))
    }
}

@available(macOS 15, *)
private struct PairingPresentationSize: PresentationSizing {
    let height: CGFloat

    func proposedSize(for root: PresentationSizingRoot, context: PresentationSizingContext) -> ProposedViewSize {
        ProposedViewSize(width: 480, height: height)
    }
}

extension View {
    func desktopSettingsRow() -> some View {
        frame(minHeight: 20).padding(.vertical, 12)
    }
}

struct DesktopSettingsControlSurface: ViewModifier {
    var active = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.colorSchemeContrast) private var contrast
    func body(content: Content) -> some View {
        content
            .font(.system(size: 13, weight: .regular))
            .padding(.horizontal, 10).frame(minHeight: 28)
            .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 7, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 7, style: .continuous)
                    .strokeBorder(Color.primary.opacity(active ? 0.36 : contrast == .increased ? 0.30 : 0.11), lineWidth: active ? 0.85 : 0.5)
                    .allowsHitTesting(false).accessibilityHidden(true)
            }
            .contentShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
            .opacity(enabled ? 1 : 0.4)
    }
}

/// Clean native Markdown editor sheet for `memories/PROACTIVE_PREFERENCES.md` (shared with MoMo AI).
private struct DesktopProactivePromptEditorSheet: View {
    @Bindable var model: DesktopModel
    @Environment(\.dismiss) private var dismiss
    @State private var draft = ""
    @State private var errorMessage: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("主动守护规则（PROACTIVE_PREFERENCES.md）")
                        .font(.system(size: 15, weight: .semibold))
                    Text("每次 Life Pulse 巡检都会直接读取这份 Markdown；在聊天里让 MoMo 调整也会同步更新此文件。")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 12)
                Button("在 Finder 中显示") {
                    if !FileManager.default.fileExists(atPath: model.proactivePreferencesURL.path) {
                        try? model.saveProactivePreferencesMarkdown(draft)
                    }
                    NSWorkspace.shared.activateFileViewerSelecting([model.proactivePreferencesURL])
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
            }

            TextEditor(text: $draft)
                .font(.system(size: 12.5, design: .monospaced))
                .scrollContentBackground(.hidden)
                .padding(8)
                .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                .overlay {
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .strokeBorder(Color.primary.opacity(0.12), lineWidth: 0.5)
                        .allowsHitTesting(false)
                }

            if let errorMessage {
                Text(errorMessage)
                    .font(.system(size: 12))
                    .foregroundStyle(MoMoPalette.failure)
            }

            HStack {
                Spacer()
                Button("取消") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("保存") {
                    do {
                        try model.saveProactivePreferencesMarkdown(draft)
                        dismiss()
                    } catch {
                        errorMessage = error.localizedDescription
                    }
                }
                .buttonStyle(.borderedProminent)
                .keyboardShortcut("s", modifiers: .command)
            }
        }
        .padding(18)
        .frame(width: 600, height: 440)
        .onAppear {
            draft = model.readProactivePreferencesMarkdown()
        }
    }
}

private struct DesktopSpeechModelBanner: View {
    @Bindable var speechHost: MacSpeechHost
    let onOpenSettings: () -> Void
    let onDismiss: () -> Void

    private var isFailure: Bool {
        if case .failed = speechHost.downloadState { return true }
        return false
    }

    var body: some View {
        HStack(spacing: 10) {
            switch speechHost.downloadState {
            case .downloading(let received, let total, _, let sourceHost):
                let fraction = total > 0 ? min(1.0, max(0.0, Double(received) / Double(total))) : 0.0
                Image(systemName: "arrow.down.circle")
                    .font(.system(size: 13))
                    .foregroundStyle(MoMoPalette.muted)
                Text("正在下载本地语音模型")
                    .font(.system(size: 12.5, weight: .medium))
                ProgressView(value: fraction)
                    .progressViewStyle(.linear)
                    .frame(width: 110)
                Text("\(Self.formatBytes(received)) / \(Self.formatBytes(total))")
                    .font(.system(size: 12).monospacedDigit())
                    .foregroundStyle(MoMoPalette.muted)
                if !sourceHost.isEmpty {
                    Text("· \(sourceHost)")
                        .font(.system(size: 11.5))
                        .foregroundStyle(MoMoPalette.muted)
                }
                Spacer()
                Button("设置", action: onOpenSettings)
                    .buttonStyle(.plain)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.muted)
                Button("隐藏", action: onDismiss)
                    .buttonStyle(.plain)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.muted)

            case .verifying(let received, let total, _, _):
                ProgressView()
                    .controlSize(.mini)
                Text("正在校验本地语音模型…")
                    .font(.system(size: 12.5, weight: .medium))
                Text("\(Self.formatBytes(received)) / \(Self.formatBytes(total))")
                    .font(.system(size: 12).monospacedDigit())
                    .foregroundStyle(MoMoPalette.muted)
                Spacer()
                Button("隐藏", action: onDismiss)
                    .buttonStyle(.plain)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.muted)

            case .failed(let message):
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.system(size: 12.5))
                    .foregroundStyle(MoMoPalette.failure)
                Text("本地语音模型下载失败：\(message)")
                    .font(.system(size: 12.5))
                    .lineLimit(1)
                    .truncationMode(.tail)
                Spacer()
                Button(speechHost.alternateSourceActionTitle) {
                    speechHost.retryWithAlternateSource()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                Button("重试") {
                    speechHost.ensureModelsDownloaded()
                }
                .buttonStyle(.plain)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(MoMoPalette.ink)
                Button("关闭", action: onDismiss)
                    .buttonStyle(.plain)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.muted)

            case .idle:
                Image(systemName: "waveform.circle")
                    .font(.system(size: 13))
                    .foregroundStyle(MoMoPalette.muted)
                Text("本地语音模型尚未下载（约 \(Self.formatBytes(speechHost.catalogTotalBytes))），下载后自动启用本地转录与声纹。")
                    .font(.system(size: 12.5))
                    .foregroundStyle(MoMoPalette.muted)
                    .lineLimit(1)
                Spacer()
                Button("立即下载") {
                    speechHost.ensureModelsDownloaded()
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                Button("隐藏", action: onDismiss)
                    .buttonStyle(.plain)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(MoMoPalette.muted)
            }
        }
        .padding(.horizontal, 18)
        .padding(.vertical, 9)
        .background(isFailure ? MoMoPalette.failureBackground : MoMoPalette.surface)
        .overlay(alignment: .bottom) {
            Rectangle().fill(MoMoPalette.borderSubtle).frame(height: 0.5)
        }
        .accessibilityIdentifier("desktop.speechModelBanner")
    }

    private static func formatBytes(_ bytes: Int64) -> String {
        ByteCountFormatter.string(fromByteCount: max(0, bytes), countStyle: .file)
    }
}
