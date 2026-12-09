import SwiftUI
import UIKit
import MoMoArchive

private enum PhoneTab: Hashable { case chat, today, transcripts, memory }

struct PhoneRootView: View {
    let runtime: PhoneRuntime
    @Environment(\.scenePhase) private var scenePhase
    @State private var selectedTab: PhoneTab = .chat
    @State private var showingSettings = false
    @State private var notebookTarget: String?
    @State private var discussionRequest: UUID?
    @State private var composerFocusToken: UInt64 = 0
    @State private var todoFocusTask: Task<Void, Never>?

    var body: some View {
        Group {
            if runtime.remoteAgent.setupStep == .welcome {
                WelcomeExperienceView(finishTitle: "开始配对", finish: { runtime.remoteAgent.advanceSetup(.connect) })
            } else if runtime.remoteAgent.setupStep == .connect {
                PhoneConnectionFlow(agent: runtime.remoteAgent, finish: { runtime.remoteAgent.advanceSetup(.completed) }, deferConnection: {
                    selectedTab = .transcripts; runtime.remoteAgent.advanceSetup(.deferred)
                })
            } else { mainTabs }
        }
        .onChange(of: runtime.remoteAgent.notifications.navigationRevision) { _, _ in
            showingSettings = false; selectedTab = .chat
        }
        .alert(
            runtime.remoteAgent.store?.activeProviderNotice?.title ?? "",
            isPresented: Binding(
                get: { runtime.remoteAgent.store?.activeProviderNotice != nil },
                set: { if !$0 { runtime.remoteAgent.store?.dismissProviderNotice() } }
            ),
            presenting: runtime.remoteAgent.store?.activeProviderNotice
        ) { notice in
            Button("知道了", role: .cancel) {
                runtime.remoteAgent.store?.dismissProviderNotice(notice.id)
            }
        } message: { notice in
            Text(verbatim: notice.message)
        }
        .onChange(of: selectedTab) { _, tab in
            if tab != .chat {
                todoFocusTask?.cancel()
                todoFocusTask = nil
            }
            updateChatVisibility()
        }
        .onChange(of: showingSettings) { _, showing in
            if showing {
                todoFocusTask?.cancel()
                todoFocusTask = nil
            }
            updateChatVisibility()
        }
        .onChange(of: scenePhase) { _, phase in
            if phase != .active {
                todoFocusTask?.cancel()
                todoFocusTask = nil
            }
            updateChatVisibility()
        }
        .task(id: selectedTab == .today) {
            guard selectedTab == .today,
                  runtime.remoteAgent.connection != nil,
                  runtime.remoteAgent.connectionManager.state == .ready else { return }
            await runtime.remoteAgent.interestReading.refresh(minimumInterval: 30)
        }
        .task {
            #if DEBUG
            if let initial = ProcessInfo.processInfo.environment["MOMO_UI_TEST_INITIAL_TAB"] {
                switch initial {
                case "transcripts", "timeline": selectedTab = .transcripts
                case "today", "briefing": selectedTab = .today
                case "memory", "memories": selectedTab = .memory
                default: selectedTab = .chat
                }
            }
            #endif
            if runtime.remoteAgent.notifications.route.pending != nil { selectedTab = .chat; showingSettings = false }
            updateChatVisibility()
            if scenePhase == .active { await runtime.foreground() } else { await runtime.start() }
        }
    }

    private var mainTabs: some View {
        TabView(selection: $selectedTab) {
            Tab(String(localized: "聊天"), systemImage: "bubble.left.and.bubble.right", value: .chat) {
                // Mount PhoneRemoteView directly without an empty NavigationStack wrapper so the
                // chat composer responder chain stays flat and ChatKeyboardDockedViewController's
                // explicit composerBottomConstraint coordinates directly with UITabBarController.
                PhoneRemoteView(agent: runtime.remoteAgent, openSettings: { showingSettings = true },
                    library: runtime.library, requestWatchStatus: runtime.requestWatchStatus,
                    openLibrary: { selectedTab = .transcripts },
                    openToday: { selectedTab = .today },
                    openMemory: { id in notebookTarget = id; selectedTab = .memory },
                    dictate: runtime.remoteAgent.speechDataClient != nil ? { [weak agent = runtime.remoteAgent] samples in
                        guard let agent else { throw ChatVoiceFailure.unavailable }
                        return try await agent.dictateAudio(samples: samples)
                    } : nil,
                    stopPlayback: { await runtime.playback.stop(deactivateImmediately: true) },
                    chatIsVisible: selectedTab == .chat && !showingSettings, chatIsSelected: selectedTab == .chat,
                    composerFocusToken: composerFocusToken)
                    .recordingSourceLinks(archive: runtime.archive, playback: runtime.playback)
            }
            Tab(String(localized: "今日"), systemImage: "sun.horizon", value: .today) {
                NavigationStack {
                    PhoneTodayTabHost(
                        agent: runtime.remoteAgent,
                        isTabSelected: selectedTab == .today,
                        onOpenChat: { selectedTab = .chat },
                        onFocusComposer: {
                            todoFocusTask?.cancel()
                            todoFocusTask = Task { @MainActor in
                                // Let the iOS TabView transition and multi-line composer height commit
                                // settle before requesting first responder so UIKeyboardTaskQueue never
                                // races an in-flight tab / safeAreaInset relayout.
                                try? await Task.sleep(for: .milliseconds(220))
                                guard !Task.isCancelled, selectedTab == .chat, !showingSettings, scenePhase == .active else { return }
                                composerFocusToken &+= 1
                            }
                        },
                        onOpenMemory: { targetID in
                            if let targetID { notebookTarget = targetID }
                            selectedTab = .memory
                        }
                    )
                }
            }
            Tab(String(localized: "转录"), systemImage: "doc.text", value: .transcripts) {
                NavigationStack {
                    LibraryView(model: runtime.library, playback: runtime.playback, searchClient: runtime.remoteAgent.speechDataClient,
                        uploader: runtime.uploader,
                        delete: { try await runtime.delete(sessionID: $0) },
                        refresh: { await runtime.refresh(reconcileFiles: true, awaitRemoteSync: true) },
                        onAppearRefresh: { await runtime.refreshLibraryOnAppear() },
                        canDiscuss: runtime.remoteAgent.store != nil,
                        discuss: { discuss([$0]) }, illustrations: runtime.lifeIllustrations, openSettings: { showingSettings = true },
                        discussSources: { sources, window in discuss(sources, window: window) },
                        requestWatchStatus: runtime.requestWatchStatus,
                        onSpeakersChanged: { await runtime.didCommitTargetedSpeakerFeedback() },
                        resolveFiles: { try await runtime.resolveFiles($0, choosing: $1) },
                        isTabSelected: selectedTab == .transcripts)
                }
            }
            Tab(String(localized: "记忆"), systemImage: "book.closed", value: .memory) {
                NavigationStack {
                    if let sync = runtime.remoteAgent.context {
                        RemoteMemoryView(
                            sync: sync,
                            taskStore: runtime.remoteAgent.store,
                            notebookTarget: $notebookTarget,
                            allowsAutoRefresh: { [weak agent = runtime.remoteAgent] in
                                agent?.connectionManager.state == .ready
                            }
                        ) { card in
                            selectedTab = .chat
                            if let store = runtime.remoteAgent.store {
                                try? store.enqueueIndependentMessage(card.prompt)
                                runtime.remoteAgent.connectionManager.wakeIfBackedOff()
                                Task { await store.refresh(userInitiated: true) }
                            }
                        }
                        .recordingSourceLinks(archive: runtime.archive, playback: runtime.playback)
                    } else {
                        ContentUnavailableView {
                            Label("尚未连接 Mac", systemImage: "book.closed")
                        } description: {
                            Text("配对并连接 Mac 后，即可在这里查看和管理长期记忆。")
                        } actions: {
                            Button("连接 Mac") {
                                runtime.remoteAgent.advanceSetup(.connect)
                            }
                            .buttonStyle(ClientPrimaryButton())
                        }
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .phonePageSurface()
                        .navigationTitle("记忆")
                        .navigationBarTitleDisplayMode(.inline)
                    }
                }
            }
        }
        .tint(MoMoPalette.ink)
        .phonePageSurface()
        .environment(runtime.earphone)
        .environment(runtime.remoteAgent)
        .environment(runtime.uploader)
        .sheet(isPresented: $showingSettings) {
            NavigationStack {
                SettingsView(archive: runtime.archive, remoteAgent: runtime.remoteAgent,
                    uploader: runtime.uploader,
                    speechSettings: runtime.speechSettings, illustrations: runtime.lifeIllustrations, earphone: runtime.earphone,
                    onSpeakersChanged: { await runtime.didMutateSpeakers() })
                    .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { showingSettings = false } } }
            }
        }
        .safeAreaInset(edge: .top, spacing: 0) {
            if let failure = runtime.failure ?? runtime.refreshFailure ?? runtime.syncFailure ?? runtime.statusFailure ?? runtime.library.speakerFeedbackFailure {
                HStack {
                    Text(failure).font(.footnote).accessibilityIdentifier("app.failure")
                    Button("关闭", action: runtime.dismissFailure).accessibilityIdentifier("app.failure.dismiss")
                }.padding(12).background(.regularMaterial)
            }
        }
        .overlay(alignment: .top) {
            PhoneTabConnectingOverlay(agent: runtime.remoteAgent, isVisible: selectedTab != .chat)
        }
        .overlay {
            PhoneTabBarEdgeTouchOverlay(
                tabs: [.chat, .today, .transcripts, .memory],
                selectedTab: $selectedTab,
                isEnabled: !showingSettings
            )
            .ignoresSafeArea()
        }
        .modifier(ForegroundVoiceCalls(runtime: runtime, listening: scenePhase == .active && !showingSettings))
    }

    private func updateChatVisibility() {
        runtime.remoteAgent.notifications.chatVisible = selectedTab == .chat && !showingSettings && scenePhase == .active
    }

    private func discuss(_ sources: [SourceReference], window: TimelineWindow? = nil) {
        let request = UUID()
        discussionRequest = request
        selectedTab = .chat
        Task {
            let resolved = await runtime.prepareSourcesForDiscussion(sources)
            guard discussionRequest == request, selectedTab == .chat else { return }
            let title: String
            if let window {
                let start = TimelineDate.time(window.id.start, offset: window.id.timezoneOffset)
                let end = TimelineDate.time(window.end, offset: window.id.timezoneOffset)
                title = String(localized: "录音 · \(start)–\(end)")
            } else {
                title = String(localized: "录音引用")
            }
            runtime.remoteAgent.selectSources(resolved, title: title)
        }
    }
}

/// Leaf host isolating `context.memories` observations from `PhoneRootView`'s 4-tab hierarchy.
private struct PhoneTodayTabHost: View {
    let agent: PhoneRemoteAgent
    let isTabSelected: Bool
    let onOpenChat: () -> Void
    let onFocusComposer: () -> Void
    let onOpenMemory: (String?) -> Void

    var body: some View {
        if agent.connection != nil {
            TodayMagazineView(
                store: agent.interestReading,
                fallbackBriefing: agent.context?.cachedFallbackBriefing,
                canDispatchAction: agent.store != nil,
                isTabSelected: isTabSelected,
                allowsAutoRefresh: { [weak agent] in
                    agent?.connectionManager.state == .ready
                },
                onSelectActionCard: { card in
                    onOpenChat()
                    if let store = agent.store {
                        try? store.enqueueIndependentMessage(card.prompt)
                        agent.connectionManager.wakeIfBackedOff()
                        Task { await store.refresh(userInitiated: true) }
                    }
                },
                onDispatchTodo: { todo in
                    if let store = agent.store {
                        store.setDraft(TodayTodoPromptBuilder.draft(for: todo))
                    }
                    onOpenChat()
                    onFocusComposer()
                },
                onOpenMemoryURL: { url in
                    if let matched = DreamMemoryLinkResolver.resolve(url: url, in: agent.context?.memories ?? []) {
                        onOpenMemory(matched.id)
                    } else {
                        Task {
                            await agent.context?.refreshMemories()
                            let matchedID = DreamMemoryLinkResolver.resolve(url: url, in: agent.context?.memories ?? [])?.id
                            onOpenMemory(matchedID)
                        }
                    }
                },
                onRefreshRequested: {
                    await agent.context?.refreshMemories()
                }
            )
        } else {
            ContentUnavailableView {
                Label("尚未连接 Mac", systemImage: "sun.horizon")
            } description: {
                Text("配对并连接 Mac 后，即可在这里阅读每日简报与延伸发现。")
            } actions: {
                Button("连接 Mac") {
                    agent.advanceSetup(.connect)
                }
                .buttonStyle(ClientPrimaryButton())
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .phonePageSurface()
            .navigationTitle("今日")
            .navigationBarTitleDisplayMode(.inline)
        }
    }
}

/// Leaf overlay isolating `connectionManager.state` transitions from `PhoneRootView`'s 4-tab hierarchy.
/// Uses lightweight monochrome capsule chrome instead of a root-level live Liquid Glass backdrop so tab
/// transitions stay smooth even while connecting.
private struct PhoneTabConnectingOverlay: View {
    let agent: PhoneRemoteAgent
    let isVisible: Bool

    private var shouldShow: Bool {
        isVisible
            && agent.connection != nil
            && agent.connectionManager.state == .checking
            && !agent.connectionManager.isProbingLiveSession
    }

    var body: some View {
        Group {
            if shouldShow {
                HStack(spacing: 6) {
                    Circle()
                        .fill(Color.orange)
                        .frame(width: 6, height: 6)
                        .accessibilityHidden(true)
                    Text("正在连接中")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 6)
                .background(MoMoPalette.paper.opacity(0.96), in: Capsule())
                .overlay { Capsule().strokeBorder(MoMoPalette.line, lineWidth: 0.5) }
                .shadow(color: .black.opacity(0.06), radius: 6, y: 2)
                .padding(.top, 8)
                .accessibilityIdentifier("remote.connectingBanner")
            }
        }
        .allowsHitTesting(false)
    }
}

/// Captures taps in the outer bottom/side margins around iOS 26+'s floating capsule `UITabBar`
/// so taps under or beside a tab item switch tabs instead of falling through to underlying
/// scroll views (e.g. `TodayMagazineView`). Native `UIControl` tab buttons are never intercepted.
private struct PhoneTabBarEdgeTouchOverlay: UIViewRepresentable {
    let tabs: [PhoneTab]
    @Binding var selectedTab: PhoneTab
    let isEnabled: Bool

    func makeUIView(context: Context) -> PhoneTabBarEdgeTouchView {
        PhoneTabBarEdgeTouchView()
    }

    func updateUIView(_ view: PhoneTabBarEdgeTouchView, context: Context) {
        view.tabs = tabs
        view.isTouchForwardingEnabled = isEnabled
        view.onSelectTab = { tab in
            if selectedTab != tab {
                selectedTab = tab
            }
        }
    }
}

@MainActor
private final class PhoneTabBarEdgeTouchView: UIView {
    var tabs: [PhoneTab] = []
    var isTouchForwardingEnabled = true
    var onSelectTab: ((PhoneTab) -> Void)?

    private weak var cachedTabBar: UITabBar?
    private var pendingStartPoint: CGPoint?
    private var isKeyboardVisible = false
    nonisolated(unsafe) private var keyboardObservers: [NSObjectProtocol] = []

    override init(frame: CGRect) {
        super.init(frame: frame)
        configureOverlay()
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        configureOverlay()
    }

    deinit {
        let center = NotificationCenter.default
        for observer in keyboardObservers {
            center.removeObserver(observer)
        }
    }

    private func configureOverlay() {
        backgroundColor = .clear
        isOpaque = false
        isAccessibilityElement = false
        accessibilityElementsHidden = true
        let center = NotificationCenter.default
        let willShow = center.addObserver(forName: UIResponder.keyboardWillShowNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            MainActor.assumeIsolated { self?.handleKeyboardEndFrame(endFrame) }
        }
        let willChange = center.addObserver(forName: UIResponder.keyboardWillChangeFrameNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            MainActor.assumeIsolated { self?.handleKeyboardEndFrame(endFrame) }
        }
        let willHide = center.addObserver(forName: UIResponder.keyboardWillHideNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.isKeyboardVisible = false }
        }
        let didHide = center.addObserver(forName: UIResponder.keyboardDidHideNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.isKeyboardVisible = false }
        }
        keyboardObservers = [willShow, willChange, willHide, didHide]
    }

    private func handleKeyboardEndFrame(_ endFrame: CGRect?) {
        guard let window, let endFrame else {
            isKeyboardVisible = false
            return
        }
        let localFrame = window.convert(endFrame, from: nil)
        let overlap = window.bounds.maxY - localFrame.minY
        isKeyboardVisible = overlap > 10 && localFrame.height > 10
    }

    override func hitTest(_ point: CGPoint, with event: UIEvent?) -> UIView? {
        guard isTouchForwardingEnabled, !isKeyboardVisible, !isHidden, alpha > 0.01, !tabs.isEmpty, let window,
              let tabBar = resolveTabBar(in: window),
              !tabBar.isHidden, tabBar.alpha > 0.01, tabBar.window === window else {
            return nil
        }
        let barFrame = tabBar.convert(tabBar.bounds, to: self)
        guard barFrame.width > 100, barFrame.height > 20,
              barFrame.maxY <= bounds.maxY + 2,
              barFrame.minY >= bounds.maxY - 140,
              barFrame.minY < bounds.maxY - 12 else {
            return nil
        }
        let barBand = CGRect(x: 0, y: barFrame.minY, width: bounds.width, height: bounds.maxY - barFrame.minY)
        guard barBand.contains(point) else { return nil }
        guard !Self.hasActiveTextInputFirstResponder(in: window),
              !hasPresentedModal(in: window, tabBar: tabBar) else {
            return nil
        }

        let pointInBar = tabBar.convert(point, from: self)
        if let nativeHit = tabBar.hitTest(pointInBar, with: event),
           Self.containsInteractiveControl(nativeHit, stoppingAt: tabBar) {
            return nil
        }
        return self
    }

    override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard touches.count == 1, let touch = touches.first else {
            pendingStartPoint = nil
            return
        }
        pendingStartPoint = touch.location(in: self)
    }

    override func touchesMoved(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard let start = pendingStartPoint, let touch = touches.first else { return }
        let loc = touch.location(in: self)
        if hypot(loc.x - start.x, loc.y - start.y) > 16 {
            pendingStartPoint = nil
        }
    }

    override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent?) {
        pendingStartPoint = nil
    }

    override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent?) {
        guard let start = pendingStartPoint, let touch = touches.first, !tabs.isEmpty else {
            pendingStartPoint = nil
            return
        }
        pendingStartPoint = nil
        let end = touch.location(in: self)
        guard hypot(end.x - start.x, end.y - start.y) <= 16,
              let window, let tabBar = resolveTabBar(in: window) else {
            return
        }
        let barFrame = tabBar.convert(tabBar.bounds, to: self)
        guard end.y >= barFrame.minY - 8, end.y <= bounds.maxY + 2,
              let targetTab = resolveTab(atX: end.x, in: tabBar) else {
            return
        }
        onSelectTab?(targetTab)
    }

    private func resolveTab(atX x: CGFloat, in tabBar: UITabBar) -> PhoneTab? {
        guard !tabs.isEmpty else { return nil }
        let controls = Self.tabControls(in: tabBar, relativeTo: self)
        if controls.count == tabs.count {
            var bestIndex = 0
            var bestDistance = CGFloat.greatestFiniteMagnitude
            for (idx, frame) in controls.enumerated() {
                let distance = abs(frame.midX - x)
                if distance < bestDistance {
                    bestDistance = distance
                    bestIndex = idx
                }
            }
            return tabs[bestIndex]
        }
        let clampedX = max(0, min(max(1, bounds.width) - 0.5, x))
        let index = Int(floor((clampedX / max(1, bounds.width)) * CGFloat(tabs.count)))
        return tabs[min(max(0, index), tabs.count - 1)]
    }

    private func resolveTabBar(in window: UIWindow) -> UITabBar? {
        if let cached = cachedTabBar, cached.window === window, !cached.isHidden {
            return cached
        }
        let rootView = window.rootViewController?.view ?? window
        let found = Self.findTabBar(in: rootView, ignoring: self)
        cachedTabBar = found
        return found
    }

    private func hasPresentedModal(in window: UIWindow, tabBar: UITabBar) -> Bool {
        func hasModal(in controller: UIViewController?) -> Bool {
            guard let controller else { return false }
            if controller.presentedViewController != nil { return true }
            return controller.children.contains(where: hasModal(in:))
        }
        if hasModal(in: window.rootViewController) {
            return true
        }
        var responder: UIResponder? = tabBar
        while let next = responder?.next {
            if let vc = next as? UIViewController {
                return hasModal(in: vc)
            }
            responder = next
        }
        return false
    }

    private static func hasActiveTextInputFirstResponder(in root: UIView) -> Bool {
        if (root is UITextView || root is UITextField), root.isFirstResponder {
            return true
        }
        for sub in root.subviews where hasActiveTextInputFirstResponder(in: sub) {
            return true
        }
        return false
    }

    private static func containsInteractiveControl(_ view: UIView, stoppingAt ancestor: UIView) -> Bool {
        var cur: UIView? = view
        while let candidate = cur {
            if candidate is UIControl {
                return true
            }
            if candidate === ancestor {
                break
            }
            cur = candidate.superview
        }
        return false
    }

    private static func findTabBar(in root: UIView, ignoring ignored: UIView) -> UITabBar? {
        if root === ignored { return nil }
        if let tabBar = root as? UITabBar, !tabBar.isHidden {
            return tabBar
        }
        for subview in root.subviews {
            if let found = findTabBar(in: subview, ignoring: ignored) {
                return found
            }
        }
        return nil
    }

    private static func tabControls(in tabBar: UITabBar, relativeTo target: UIView) -> [CGRect] {
        var frames: [CGRect] = []
        func collect(_ view: UIView) {
            if let control = view as? UIControl, control.isUserInteractionEnabled, !control.isHidden, control.alpha > 0.01 {
                let rect = control.convert(control.bounds, to: target)
                if rect.width > 12, rect.height > 12 {
                    frames.append(rect)
                    return
                }
            }
            for sub in view.subviews {
                collect(sub)
            }
        }
        collect(tabBar)
        frames.sort { $0.minX < $1.minX }
        // Deduplicate mirrored portal/glass copies that occupy the exact same horizontal slot.
        var merged: [CGRect] = []
        for frame in frames {
            if let last = merged.last, abs(last.midX - frame.midX) < 12 {
                continue
            }
            merged.append(frame)
        }
        return merged
    }
}
