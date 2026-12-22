import SwiftUI
import UIKit
import MoMoAgentClient
import MoMoArchive

struct PhoneRemoteView: View {
    let agent: PhoneRemoteAgent
    let openSettings: () -> Void
    var updater: PhoneUpdater? = nil
    var library: LibraryModel? = nil
    var watchStatus: WatchStatusObservation? = nil
    var requestWatchStatus: ((Bool) -> Void)?
    let openLibrary: () -> Void
    var openToday: () -> Void = {}
    var openMemory: (String?) -> Void = { _ in }
    var canDictate: (() -> Bool)? = nil
    var dictate: (@Sendable ([Float]) async throws -> String)? = nil
    var stopPlayback: () async -> Void = {}
    var chatIsVisible = true
    var chatIsSelected = true
    var composerFocusToken: UInt64 = 0
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @State private var showingTasks = false
    @State private var tasksSheetDetent: PresentationDetent = .medium
    @State private var showingDesktop = false
    @State private var reconnecting = false
    @State private var pendingPrefillPrompt: String?

    var body: some View {
        Group {
            if let store = agent.store {
                RemoteConversationView(store: store, agent: agent, library: library, watchStatus: watchStatus,
                    requestWatchStatus: requestWatchStatus, openLibrary: openLibrary, openToday: openToday, reconnect: { reconnecting = true },
                    openDesktop: { showingDesktop = true }, openNotebook: openMemory,
                    canDictate: canDictate, dictate: dictate, stopPlayback: stopPlayback,
                    chatIsVisible: chatIsVisible && !showingDesktop && !showingTasks && !reconnecting, chatIsSelected: chatIsSelected,
                    composerFocusToken: composerFocusToken)
            } else {
                VStack(spacing: 24) {
                    RemoteAvatar(size: 120, active: chatIsVisible && !showingDesktop && !showingTasks && !reconnecting,
                        expression: .present, library: library, watchStatus: watchStatus,
                        requestWatchStatus: requestWatchStatus, openLibrary: openLibrary)
                    PhoneBrandWordmark(.momo, size: 26)
                        .accessibilityIdentifier("personalAgent.name")
                    Text("让生活成为你的上下文").phoneText(.title)
                    Button("开始配对") { agent.advanceSetup(.connect) }
                        .buttonStyle(ClientPrimaryButton()).accessibilityIdentifier("remote.connect")
                    if let failure = agent.failure { Text(failure).font(.footnote).foregroundStyle(.red) }
                }.padding(28).frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .phonePageSurface()
        .ignoresSafeArea(.keyboard, edges: .bottom)
        .navigationTitle("")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar(.hidden, for: .navigationBar)
        .overlay(alignment: .top) {
            if #available(iOS 26, *) {
                GlassEffectContainer(spacing: 12) { headerActions }
            } else {
                headerActions
            }
        }
        .onChange(of: showingDesktop) { _, value in agent.notifications.desktopVisible = value }
        .onChange(of: agent.notifications.navigationRevision) { _, _ in showingDesktop = false; showingTasks = false }
        .sheet(isPresented: $showingTasks, onDismiss: {
            tasksSheetDetent = .medium
            if let prompt = pendingPrefillPrompt {
                pendingPrefillPrompt = nil
                agent.store?.prefillDraftAndFocus(prompt)
            }
        }) {
            AgentActiveTasksSheet(
                store: agent.store,
                onPrefillChat: { prompt in
                    pendingPrefillPrompt = prompt
                    showingTasks = false
                }
            ) { isDetail in
                if isDetail { tasksSheetDetent = .large }
            }
            .presentationDetents([.medium, .large], selection: $tasksSheetDetent)
            .presentationDragIndicator(.visible)
        }
        .fullScreenCover(isPresented: $reconnecting) { PhoneConnectionFlow(agent: agent, reconnecting: true, finish: { reconnecting = false }) }
        .fullScreenCover(isPresented: $showingDesktop) { PhoneDesktopView(agent: agent) }
    }

    private var headerActions: some View {
        HStack(spacing: 10) {
            headerButton("设置", icon: "gearshape", id: "remote.settings", action: openSettings)
                .overlay(alignment: .topTrailing) {
                    PhoneSettingsUpdateDot(updater: updater)
                }
            Spacer()
            PhoneTasksHeaderButton(store: agent.store, reduceTransparency: reduceTransparency) {
                showingTasks = true
            }
            headerButton("电脑桌面", icon: "desktopcomputer", id: "remote.desktop") { showingDesktop = true }
        }.padding(.horizontal, 16).frame(height: 72)
    }

    private func headerButton(_ title: String, icon: String, id: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            headerSymbol(icon)
        }.buttonStyle(.plain).accessibilityLabel(LocalizedStringKey(title)).accessibilityIdentifier(id)
    }

    @ViewBuilder private func headerSymbol(_ icon: String) -> some View {
        let symbol = Image(systemName: icon).font(.system(size: 20, weight: .regular))
            .foregroundStyle(MoMoPalette.ink).frame(width: 44, height: 44).contentShape(Circle())
        if reduceTransparency {
            symbol
                .background(MoMoPalette.paper, in: Circle())
                .overlay { Circle().strokeBorder(MoMoPalette.line, lineWidth: 0.5) }
        } else if #available(iOS 26, *) {
            symbol.glassEffect(.regular.interactive(), in: .circle)
        } else {
            symbol.background(.regularMaterial, in: Circle())
                .overlay { Circle().strokeBorder(MoMoPalette.line, lineWidth: 0.5) }
        }
    }
}

@MainActor @Observable
private final class ConversationViewportState {
    var frame: CGRect = .zero
}

/// Leaf button isolating `AgentActiveTasksSnapshot` (`tasks`/`sharedRuns`/`backgroundWork`)
/// from `PhoneRemoteView` so background task updates never re-diff the conversation or composer.
private struct PhoneTasksHeaderButton: View {
    let store: RemoteTaskStore?
    let reduceTransparency: Bool
    let action: () -> Void

    var body: some View {
        let snapshot = AgentActiveTasksSnapshot(store: store)
        let badge = snapshot.badgeText
        Button(action: action) {
            if let badge {
                tasksBadgeCapsule(badge)
            } else {
                headerSymbol("checklist")
            }
        }
        .buttonStyle(.plain)
        .accessibilityLabel(snapshot.count > 0 ? LocalizedStringKey("正在进行的任务，\(snapshot.count) 项") : LocalizedStringKey("正在进行的任务"))
        .accessibilityIdentifier("remote.tasks")
    }

    @ViewBuilder private func tasksBadgeCapsule(_ badge: String) -> some View {
        let content = HStack(spacing: 6) {
            Image(systemName: "checklist")
                .font(.system(size: 18, weight: .regular))
                .foregroundStyle(MoMoPalette.ink)
            Text(badge)
                .font(.system(size: 11, weight: .bold))
                .foregroundStyle(MoMoPalette.canvas)
                .padding(.horizontal, 6)
                .frame(minWidth: 18, minHeight: 18)
                .background(MoMoPalette.ink, in: Capsule())
        }
        .padding(.horizontal, 12)
        .frame(height: 44)
        .contentShape(Capsule())
        if reduceTransparency {
            content
                .background(MoMoPalette.paper, in: Capsule())
                .overlay { Capsule().strokeBorder(MoMoPalette.line, lineWidth: 0.5) }
        } else if #available(iOS 26, *) {
            content.glassEffect(.regular.interactive(), in: .capsule)
        } else {
            content.background(.regularMaterial, in: Capsule())
                .overlay { Capsule().strokeBorder(MoMoPalette.line, lineWidth: 0.5) }
        }
    }

    @ViewBuilder private func headerSymbol(_ icon: String) -> some View {
        let symbol = Image(systemName: icon).font(.system(size: 20, weight: .regular))
            .foregroundStyle(MoMoPalette.ink).frame(width: 44, height: 44).contentShape(Circle())
        if reduceTransparency {
            symbol
                .background(MoMoPalette.paper, in: Circle())
                .overlay { Circle().strokeBorder(MoMoPalette.line, lineWidth: 0.5) }
        } else if #available(iOS 26, *) {
            symbol.glassEffect(.regular.interactive(), in: .circle)
        } else {
            symbol.background(.regularMaterial, in: Circle())
                .overlay { Circle().strokeBorder(MoMoPalette.line, lineWidth: 0.5) }
        }
    }
}

private struct RemoteConversationView: View {
    let store: RemoteTaskStore
    let agent: PhoneRemoteAgent
    let library: LibraryModel?
    let watchStatus: WatchStatusObservation?
    let requestWatchStatus: ((Bool) -> Void)?
    let openLibrary: () -> Void
    let openToday: () -> Void
    let reconnect: () -> Void
    let openDesktop: () -> Void
    let openNotebook: (String?) -> Void
    let canDictate: (() -> Bool)?
    let dictate: (@Sendable ([Float]) async throws -> String)?
    let stopPlayback: () async -> Void
    let chatIsVisible: Bool
    let chatIsSelected: Bool
    var composerFocusToken: UInt64 = 0
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.openURL) private var parentOpenURL
    @Environment(\.openMoMoVoiceCall) private var openVoiceCall
    @State private var composerScroll = ComposerScroll()
    @State private var composerController = NativeComposerController()
    @State private var composerEditingState = ComposerEditingState()
    @State private var composerBridge = ComposerHostBridge()
    @State private var sendFailure: String?
    @State private var viewportState = ConversationViewportState()
    @State private var previewAttachment: AgentAttachment?
    @State private var dismissedBriefingCardIDs: Set<String> = DreamDismissedCardsStore.load()
    @State private var previewingMemoryNote: ContextMemory?

    private var identityActive: Bool {
        chatIsVisible && previewAttachment == nil && previewingMemoryNote == nil
    }

    private func syncComposerBridgeCallbacks() {
        let canDictateCheck = canDictate
        let dictateHandler = dictate
        composerBridge.canDictate = {
            if let canDictateCheck { return canDictateCheck() }
            return dictateHandler != nil
        }
        composerBridge.openLiveVoice = openVoiceCall
        composerBridge.dictate = dictateHandler
        composerBridge.stopPlayback = stopPlayback
        composerBridge.onCompose = { [composerScroll, agent] in
            composerScroll.requestLatest()
            agent.prewarmForCompose()
        }
        composerBridge.onEndEditing = { [agent] in
            agent.uploadKeyboardDiagnosticsIfNeeded()
        }
        composerBridge.onBottomInsetChange = { [composerScroll] inset in
            composerScroll.setBottomInset(inset)
        }
        composerBridge.onSent = { [composerScroll, agent] in
            sendFailure = nil
            composerScroll.requestLatest()
            agent.connectionManager.wakeIfBackedOff()
        }
        composerBridge.onPreviewAttachment = { previewAttachment = $0 }
        composerBridge.onError = { sendFailure = $0 }
    }

    var body: some View {
        let isEmpty = store.isEmpty
        let voiceInputEnabled = chatIsVisible && previewAttachment == nil && previewingMemoryNote == nil
        let _ = syncComposerBridgeCallbacks()
        ChatKeyboardDockedContainer(
            store: store,
            composerController: composerController,
            editingState: composerEditingState,
            bridge: composerBridge,
            prompt: String(localized: "发消息给 MoMo"),
            onSend: {
                do {
                    try store.enqueue()
                    composerBridge.onSent()
                    Task { await store.refresh(userInitiated: true) }
                } catch {
                    composerBridge.onError(error.localizedDescription)
                }
            }
        ) {
            VStack(spacing: 0) {
                if isEmpty {
                    identityHeader(isEmpty: true, active: identityActive)
                } else {
                    PhoneHeaderViewport { inset in
                        PhoneTranscriptHost(
                            store: store,
                            agent: agent,
                            composerScroll: composerScroll,
                            chatIsVisible: chatIsVisible && previewAttachment == nil && previewingMemoryNote == nil,
                            chatIsSelected: chatIsSelected,
                            headerInset: inset,
                            openLibrary: openLibrary,
                            onPreviewAttachment: { previewAttachment = $0 },
                            onDismissKeyboard: { composerController.dismissFromTranscriptDrag() },
                            onSentQuickReply: {
                                composerScroll.requestLatest()
                                sendFailure = nil
                                agent.connectionManager.wakeIfBackedOff()
                            },
                            onError: { sendFailure = $0 }
                        )
                    }
                    .phoneScrollHeader { identityHeader(isEmpty: false, active: identityActive) }
                }
                PhoneHomeSuggestionsHost(
                    store: store,
                    agent: agent,
                    compact: !isEmpty,
                    dismissedBriefingCardIDs: $dismissedBriefingCardIDs,
                    onSent: {
                        sendFailure = nil
                        composerScroll.requestLatest()
                        agent.connectionManager.wakeIfBackedOff()
                    },
                    onOpenToday: openToday,
                    onOpenNotebook: { openNotebook(nil) },
                    onError: { sendFailure = $0 }
                )
                PhoneTaskControlsHost(
                    store: store,
                    viewportState: viewportState,
                    onControlVisibility: agent.notifications.controlVisible,
                    openDesktop: openDesktop
                )
                PhoneTaskRecoveryHost(
                    store: store,
                    agent: agent,
                    reconnect: reconnect
                )
                PhoneComposerFailureHost(
                    store: store,
                    agent: agent,
                    sendFailure: sendFailure
                )
            }
            .background {
                PhoneConversationViewportObserver(store: store, viewportState: viewportState)
            }
            .animation(reduceMotion ? nil : .smooth(duration: 0.35), value: isEmpty)
        }
        .onChange(of: composerFocusToken &+ store.composerFocusRevision, initial: true) { _, token in
            if composerBridge.focusRequestToken != token {
                composerBridge.focusRequestToken = token
            }
        }
        .onChange(of: voiceInputEnabled, initial: true) { _, enabled in
            if composerBridge.voiceInputEnabled != enabled {
                composerBridge.voiceInputEnabled = enabled
            }
        }
        .onChange(of: chatIsVisible) { _, visible in
            if !visible { composerController.blur(reason: "chatNotVisible") }
        }
        .onChange(of: previewAttachment != nil) { _, presenting in
            if presenting { composerController.blur(reason: "previewAttachment") }
        }
        .onChange(of: previewingMemoryNote != nil) { _, presenting in
            if presenting { composerController.blur(reason: "previewMemory") }
        }
        .onChange(of: agent.notifications.navigationRevision) { _, _ in
            if agent.notifications.focusedTarget?.messageID == nil { composerScroll.requestLatest() }
        }
        .task {
            guard agent.connectionManager.state == .ready else { return }
            await agent.waitForColdLaunchQuietWindowIfNeeded()
            guard !Task.isCancelled, agent.connectionManager.state == .ready else { return }
            async let memories: Void = agent.context?.refreshMemories(minimumInterval: 15) ?? ()
            async let reading: Void = agent.interestReading.refresh(minimumInterval: 60)
            await memories
            await reading
        }
        .clientAttachmentPreviewPresenter($previewAttachment) { item in
            try await store.resolveAttachment(item)
        }
        .sheet(item: $previewingMemoryNote) { note in
            MemoryNotePreviewSheet(
                memory: note,
                allMemories: agent.context?.memories ?? [],
                onOpenFullNotebook: { openNotebook($0) }
            )
            .presentationDetents([.medium, .large])
            .presentationDragIndicator(.visible)
        }
        .environment(\.openURL, OpenURLAction { url in
            guard DreamMemoryLinkResolver.isMemoryURL(url) else {
                parentOpenURL(url)
                return .handled
            }
            let memories = agent.context?.memories ?? []
            if let matched = DreamMemoryLinkResolver.resolve(url: url, in: memories) {
                previewingMemoryNote = matched
            } else {
                Task {
                    await agent.context?.refreshMemories()
                    if let matched = DreamMemoryLinkResolver.resolve(url: url, in: agent.context?.memories ?? []) {
                        previewingMemoryNote = matched
                    } else {
                        openNotebook(nil)
                    }
                }
            }
            return .handled
        })
    }

    private func identityHeader(isEmpty: Bool, active: Bool) -> some View {
        RemoteIdentityHeader(
            isEmpty: isEmpty,
            active: active,
            editingState: composerEditingState,
            store: store,
            library: library,
            watchStatus: watchStatus,
            requestWatchStatus: requestWatchStatus,
            openLibrary: openLibrary
        )
    }
}

/// Leaf banner isolating recording-reference and store interaction failures from `RemoteConversationView`.
private struct PhoneComposerFailureHost: View {
    let store: RemoteTaskStore
    let agent: PhoneRemoteAgent
    let sendFailure: String?

    var body: some View {
        if let failure = agent.recordingReferenceFailure ?? sendFailure ?? store.interactionFailure {
            Text(failure).foregroundStyle(.red).font(.footnote)
        }
    }
}

/// Leaf host isolating `connectionManager.state` & diagnosis changes from `RemoteConversationView`.
private struct PhoneTaskRecoveryHost: View {
    let store: RemoteTaskStore
    let agent: PhoneRemoteAgent
    let reconnect: () -> Void

    var body: some View {
        RemoteTaskRecoveryView(
            store: store,
            connectionStatus: .init(
                isConnecting: agent.connectionManager.state == .checking && !agent.connectionManager.isProbingLiveSession,
                suppressCalmConnectingBanner: true,
                isWaitingForNetwork: agent.connectionManager.state == .waitingForNetwork,
                isRetrying: agent.connectionManager.state == .retrying,
                isUnavailable: agent.connectionManager.state == .unavailable,
                isAuthenticationRequired: agent.connectionManager.state == .authenticationRequired,
                isSilentRecovering: agent.connectionManager.isSilentRecovering,
                diagnosis: agent.connectionManager.diagnosis,
                hostStall: agent.connectionManager.lastHostStall,
                onDismissHostStall: { agent.connectionManager.dismissHostStall() }
            ),
            reconnect: reconnect,
            retry: { await agent.reconnect() }
        )
    }
}

/// Leaf header rendering the MoMo avatar and wordmark cleanly without broadcasting transient
/// transport-layer probing states (Mac-as-Backend UX: chat stays calm like a cloud messaging app).
private struct RemoteIdentityHeader: View {
    let isEmpty: Bool
    let active: Bool
    let editingState: ComposerEditingState
    let store: RemoteTaskStore
    let library: LibraryModel?
    let watchStatus: WatchStatusObservation?
    let requestWatchStatus: ((Bool) -> Void)?
    let openLibrary: () -> Void

    private var avatarExpression: PersonalAgentExpression {
        store.hasActiveTask ? .working : .present
    }

    var body: some View {
        // Pause the Avatar WKWebView while the keyboard/IME is active so 30fps WebKit
        // RemoteLayerTree commits and WKContentView._updateChangedSelection never contend
        // with ComposerUITextView / third-party IME IPC on the Main Thread.
        let avatarActive = active && !editingState.isEditing
        VStack(spacing: 6) {
            RemoteAvatar(size: isEmpty ? 144 : 84, active: avatarActive, expression: avatarExpression,
                deferColdMount: true,
                library: library, watchStatus: watchStatus, requestWatchStatus: requestWatchStatus, openLibrary: openLibrary)
            PhoneBrandWordmark(.momo, size: isEmpty ? 22 : 14)
                .accessibilityIdentifier("personalAgent.name")
        }
        .frame(maxWidth: .infinity)
        .frame(maxHeight: isEmpty ? .infinity : nil)
        .padding(.bottom, isEmpty ? 0 : 8)
    }
}

private struct PhoneTranscriptHost: View {
    let store: RemoteTaskStore
    let agent: PhoneRemoteAgent
    let composerScroll: ComposerScroll
    let chatIsVisible: Bool
    let chatIsSelected: Bool
    let headerInset: CGFloat
    let openLibrary: () -> Void
    let onPreviewAttachment: (AgentAttachment?) -> Void
    let onDismissKeyboard: () -> Void
    let onSentQuickReply: () -> Void
    let onError: (String?) -> Void

    var body: some View {
        let snapshot = ChatRenderSnapshot(
            store: store,
            readingPosition: agent.readingPosition,
            notificationTarget: agent.notifications.focusedTarget
        )
        ChatRendererView(
            snapshot: snapshot,
            composerScroll: composerScroll,
            isChatVisible: chatIsVisible,
            isChatSelected: chatIsSelected,
            headerInset: headerInset,
            onReadingPosition: agent.rememberReadingPosition,
            onAttachment: { id in onPreviewAttachment(store.attachment(id: id)) },
            onRetryMessage: { id in
                do {
                    if try store.reselectRecording(id: id) {
                        onError(nil)
                        openLibrary()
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
                    onSentQuickReply()
                } catch {
                    onError(error.localizedDescription)
                }
            },
            onMessageFeedback: { messageID, reaction in
                Task { await store.setMessageFeedback(messageID: messageID, reaction: reaction) }
            },
            onChoiceDecision: { decision in
                if decision.disposition == "proceed" {
                    onSentQuickReply()
                }
                Task { _ = await store.respondToChoice(decision) }
            },
            onLoadOlder: {
                Task { await store.loadOlderPage() }
            },
            onDismissKeyboard: onDismissKeyboard
        )
    }
}

private struct PhoneHomeSuggestionsHost: View {
    let store: RemoteTaskStore
    let agent: PhoneRemoteAgent
    let compact: Bool
    @Binding var dismissedBriefingCardIDs: Set<String>
    let onSent: () -> Void
    let onOpenToday: () -> Void
    let onOpenNotebook: () -> Void
    let onError: (String) -> Void

    private var briefingDocument: DreamBriefingDocument? {
        agent.context?.cachedFallbackBriefing
    }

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
                onOpenBriefing: onOpenToday,
                onOpenNotebook: onOpenNotebook
            )
            .padding(.top, compact ? 8 : 0)
            .padding(.bottom, 8)
        }
    }
}

/// Measures `RemoteConversationView`'s global frame ONLY while pending task controls exist,
/// avoiding redundant geometry callbacks on every keyboard expand/collapse during normal chat.
private struct PhoneConversationViewportObserver: View {
    let store: RemoteTaskStore
    let viewportState: ConversationViewportState

    var body: some View {
        if PhoneTaskControlsHost.hasPendingControls(in: store) {
            Color.clear
                .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: {
                    viewportState.frame = $0
                }
        }
    }
}

private struct PhoneTaskControlsHost: View {
    let store: RemoteTaskStore
    let viewportState: ConversationViewportState
    let onControlVisibility: (AgentRun, AgentControl, Bool) -> Void
    let openDesktop: () -> Void

    static func hasPendingControls(in store: RemoteTaskStore) -> Bool {
        store.sharedRuns.contains {
            !$0.isTerminal && ($0.pendingControls?.isEmpty == false ||
                ["computer", "computer_human"].contains($0.waitReason ?? ""))
        } || store.backgroundWork.contains(where: \.isPending)
          || store.tasks.contains { $0.deliveryFailed && $0.needsReview && $0.targetRunID != nil }
          || !store.rejectedSharedSupplements.isEmpty
    }

    var body: some View {
        if Self.hasPendingControls(in: store) {
            RemoteTaskControlsView(
                store: store,
                viewport: viewportState.frame,
                onControlVisibility: onControlVisibility,
                openDesktop: openDesktop
            )
        }
    }
}

private struct RemoteAvatar: View {
    let size: CGFloat
    let active: Bool
    var expression: PersonalAgentExpression = .present
    var deferColdMount = false
    let library: LibraryModel?
    let watchStatus: WatchStatusObservation?
    let requestWatchStatus: ((Bool) -> Void)?
    let openLibrary: () -> Void
    @Environment(EarphoneCaptureRuntime.self) private var earphone: EarphoneCaptureRuntime?
    var body: some View {
        PersonalAgentSlot(size: size, active: active, expression: expression, deferColdMount: deferColdMount)
            .watchStatusRefresh(requestWatchStatus, active: active, initialViewing: false, continuousViewing: false, intervalSeconds: 6)
            .frame(height: size * (72.0 / 84.0), alignment: .top)
            .overlay(alignment: .bottomTrailing) {
                if let earphone, earphone.settings.device == .earphone {
                    RemoteEarphoneBadgeHost(earphone: earphone, openLibrary: openLibrary)
                } else {
                    RemoteWatchBadgeHost(active: active, library: library, fallbackWatchStatus: watchStatus,
                                         requestWatchStatus: requestWatchStatus, openLibrary: openLibrary)
                }
            }
    }
}

/// Leaf view isolating EarphoneCaptureRuntime state updates from the Avatar and Chat hierarchy.
private struct RemoteEarphoneBadgeHost: View {
    let earphone: EarphoneCaptureRuntime
    let openLibrary: () -> Void
    @State private var showingStatus = false

    var body: some View {
        let status = EarphoneStatusPresentation(earphone)
        Button { showingStatus.toggle() } label: {
            HStack(spacing: 2) {
                Image(systemName: CaptureDevice.earphone.symbol).font(.system(size: 11, weight: .medium))
                Circle().fill(status.indicatorColor).frame(width: 5, height: 5)
            }.foregroundStyle(MoMoPalette.ink).padding(4)
                .background(MoMoPalette.paper, in: Capsule())
                .overlay { Capsule().strokeBorder(MoMoPalette.line, lineWidth: 1) }
                .frame(width: 44, height: 44).contentShape(Rectangle())
        }.buttonStyle(.plain)
            .accessibilityLabel(status.title).accessibilityValue(status.indicator.title)
            .accessibilityHint("查看耳机录音状态").accessibilityIdentifier("assistant.earphoneStatus")
            .popover(isPresented: $showingStatus, attachmentAnchor: .rect(.bounds), arrowEdge: .top) {
                EarphoneStatusPopover(runtime: earphone) { showingStatus = false; openLibrary() }
                    .presentationCompactAdaptation(.popover)
            }
            .offset(x: 8, y: 8)
    }
}

/// Leaf view isolating 5-second WatchStatusObservation ticks from PhoneRootView, Chat, and Avatar WKWebView.
private struct RemoteWatchBadgeHost: View {
    let active: Bool
    let library: LibraryModel?
    let fallbackWatchStatus: WatchStatusObservation?
    let requestWatchStatus: ((Bool) -> Void)?
    let openLibrary: () -> Void
    @State private var showingStatus = false

    private var currentWatchStatus: WatchStatusObservation? {
        library?.watchStatus ?? fallbackWatchStatus
    }

    var body: some View {
        let observation = currentWatchStatus
        TimelineView(.periodic(from: .now, by: active ? 5 : 3600)) { clock in
            let status = WatchStatusPresentation(observation: observation, now: clock.date)
            Button { showingStatus.toggle() } label: {
                HStack(spacing: 2) {
                    Image(systemName: "applewatch").font(.system(size: 11, weight: .medium))
                    Circle().fill(status.indicatorColor).frame(width: 5, height: 5)
                }.foregroundStyle(MoMoPalette.ink).padding(4)
                    .background(MoMoPalette.paper, in: Capsule())
                    .overlay { Capsule().strokeBorder(MoMoPalette.line, lineWidth: 1) }
                    .frame(width: 44, height: 44).contentShape(Rectangle())
            }.buttonStyle(.plain)
                .accessibilityLabel(status.title).accessibilityValue(status.indicator.title)
                .accessibilityHint("查看录音与同步状态").accessibilityIdentifier("assistant.watchStatus")
                .popover(isPresented: $showingStatus, attachmentAnchor: .rect(.bounds), arrowEdge: .top) {
                    WatchStatusPopover(observation: observation, requestWatchStatus: requestWatchStatus) { showingStatus = false; openLibrary() }
                        .presentationCompactAdaptation(.popover)
                }
        }.offset(x: 8, y: 8)
    }
}

struct PhoneMacConnectionView: View {
    @Bindable var agent: PhoneRemoteAgent
    var showsDoneButton = true
    @Environment(\.dismiss) private var dismiss
    @State private var pairing = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 28) {
                PhoneSettingsSection(title: "这台 Mac") {
                    PhoneSettingsSurface {
                        PhoneSettingsLinkRow(title: "配对状态", value: agent.connection == nil ? "尚未配对" : "已配对", disclosure: false)
                            .accessibilityIdentifier("remote.deviceState")
                        if agent.connection != nil {
                            Divider().padding(.leading, 18)
                            PhoneSettingsLinkRow(title: "连接状态", value: connectionLabel, disclosure: false)
                        }
                        Divider().padding(.leading, 18)
                        if needsPairing {
                            Button { pairing = true } label: {
                                PhoneSettingsLinkRow(title: agent.connection == nil ? "扫码配对" : "重新配对", symbol: "qrcode")
                            }.accessibilityIdentifier("remote.pairDevice")
                        } else {
                            Button { Task { await agent.reconnect() } } label: {
                                HStack {
                                    PhoneSettingsLinkRow(title: agent.connecting ? "正在重连" : "重新连接", symbol: "arrow.clockwise", disclosure: false)
                                    if agent.connecting { ProgressView().padding(.trailing, 18) }
                                }
                            }.disabled(agent.connecting).accessibilityIdentifier("remote.reconnectDevice")
                        }
                    }
                    if let failure = agent.failure { Text(failure).phoneText(.metadata).foregroundStyle(MoMoPalette.failure) }
                    else if let headline = agent.connectionManager.diagnosis?.headline {
                        Text(headline).phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                    }
                }
                if let endpoint = agent.connection?.baseURL {
                    PhoneSettingsSection(title: "网络") {
                        PhoneSettingsSurface {
                            if let network = agent.network {
                                PhoneSettingsLinkRow(title: "传输方式", value: network.routeLabel, disclosure: false)
                                    .accessibilityIdentifier("remote.networkRoute")
                            } else if agent.connection?.network == "relay" {
                                PhoneSettingsLinkRow(title: "加密中继", value: "端到端加密", disclosure: false)
                                    .accessibilityIdentifier("remote.networkRoute")
                            } else if agent.connection?.network == "tailscale" {
                                PhoneSettingsLinkRow(title: "Tailscale", value: agent.tailnet.state == "Running" ? "已连接私网" : "等待连接", disclosure: false)
                                    .accessibilityIdentifier("remote.networkRoute")
                            }
                            VStack(alignment: .leading, spacing: 8) {
                                Text("地址").phoneText(.metadata).foregroundStyle(MoMoPalette.muted)
                                Text(endpoint.absoluteString).phoneText(.metadata).textSelection(.enabled)
                            }.frame(maxWidth: .infinity, alignment: .leading).padding(18)
                        }
                    }
                }
                PhoneSettingsSection(title: "连接管理") {
                    PhoneSettingsSurface {
                        if agent.connection != nil && !needsPairing {
                            Button { pairing = true } label: { PhoneSettingsLinkRow(title: "重新配对", symbol: "qrcode") }
                                .accessibilityIdentifier("remote.pairDevice")
                            Divider().padding(.leading, 18)
                        }
                        NavigationLink { PhoneManualConnectionView(agent: agent) } label: {
                            PhoneSettingsLinkRow(title: "手动配置")
                        }.accessibilityIdentifier("remote.manualConnection")
                    }
                }
            }.buttonStyle(.plain).padding(24)
        }
        .phonePageSurface()
        .fullScreenCover(isPresented: $pairing) { PhoneConnectionFlow(agent: agent, reconnecting: true, finish: { pairing = false }) }
        .navigationTitle("Mac 连接").navigationBarTitleDisplayMode(.inline)
        .toolbar {
            if showsDoneButton { ToolbarItem(placement: .cancellationAction) { Button("完成") { dismiss() } } }
        }
    }

    private var needsPairing: Bool { agent.connection == nil || agent.store?.connectionState == .authenticationRequired }
    private var connectionLabel: String {
        if agent.pairingInProgress { return String(localized: "正在连接") }
        guard agent.connection != nil else { return String(localized: "暂未连接") }
        return agent.connectionManager.state.label
    }
}

private struct PhoneManualConnectionView: View {
    let agent: PhoneRemoteAgent
    @Environment(\.dismiss) private var dismiss
    @State private var configuration = ""
    @State private var credential = ""

    var body: some View {
        Form {
            Section {
                TextEditor(text: $configuration).frame(minHeight: 180).font(.system(.footnote, design: .monospaced))
                    .autocorrectionDisabled().textInputAutocapitalization(.never)
                    .accessibilityLabel("连接信息").accessibilityIdentifier("remote.connectionJSON")
            } header: { Text("连接信息") } footer: { Text("粘贴 Mac 提供的连接信息。") }
            Section {
                SecureField("设备密钥", text: $credential).textInputAutocapitalization(.never).autocorrectionDisabled()
                    .accessibilityIdentifier("remote.credential")
            } footer: { Text("密钥保存在这台手机的钥匙串中。") }
            Section {
                Button(agent.pairingInProgress ? "正在连接…" : "保存") {
                    Task {
                        if await agent.connect(configuration: configuration, credential: credential) {
                            credential = ""; dismiss()
                        }
                    }
                }.disabled(agent.pairingInProgress || credential.isEmpty || configuration.isEmpty)
                    .accessibilityIdentifier("remote.saveConnection")
                if let failure = agent.failure { Text(failure).font(.footnote).foregroundStyle(.red) }
            }
        }
        .scrollContentBackground(.hidden)
        .phonePageSurface()
        .tint(MoMoPalette.ink)
        .navigationTitle("手动配置")
        .navigationBarTitleDisplayMode(.inline)
        .task {
            if let connection = agent.connection,
               let data = try? JSONEncoder().encode(connection), let value = String(data: data, encoding: .utf8) {
                configuration = value
            }
        }
    }
}
