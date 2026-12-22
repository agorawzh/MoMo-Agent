import SwiftUI
#if os(macOS)
import AppKit

/// Zero-overhead Return / Shift+Return key interceptor that attaches an invisible NSView probe
/// instead of wrapping SwiftUI's TextField inside a nested NSHostingController (eliminating double layout on every keystroke).
struct ComposerReturnKeyHandler<Content: View>: View {
    var send: () -> Void
    @ViewBuilder var content: () -> Content

    var body: some View {
        content()
            .background(ComposerReturnKeyProbe(send: send))
    }
}

struct ComposerReturnKeyProbe: NSViewRepresentable {
    var send: () -> Void

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> NSView {
        let probe = NSView(frame: .zero)
        context.coordinator.probe = probe
        context.coordinator.send = send
        context.coordinator.monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak coordinator = context.coordinator] event in
            let handled = MainActor.assumeIsolated {
                guard let coordinator else { return false }
                return coordinator.handle(event) == nil
            }
            return handled ? nil : event
        }
        return probe
    }

    func updateNSView(_ nsView: NSView, context: Context) {
        context.coordinator.probe = nsView
        context.coordinator.send = send
    }

    static func dismantleNSView(_ nsView: NSView, coordinator: Coordinator) {
        if let monitor = coordinator.monitor {
            NSEvent.removeMonitor(monitor)
        }
        coordinator.monitor = nil
        coordinator.probe = nil
        coordinator.send = {}
    }

    @MainActor final class Coordinator {
        weak var probe: NSView?
        var send: () -> Void = {}
        var monitor: Any?

        func handle(_ event: NSEvent) -> NSEvent? {
            guard event.type == .keyDown, event.keyCode == 36 || event.keyCode == 76,
                  let probe, !probe.isHiddenOrHasHiddenAncestor,
                  let window = probe.window, window.isKeyWindow, event.window === window,
                  let editor = window.firstResponder as? NSTextView,
                  let field = editor.delegate as? NSTextField,
                  field.isEnabled, editor.isEditable,
                  field.currentEditor() === editor else { return event }
            let probeRect = probe.convert(probe.bounds, to: nil).insetBy(dx: -12, dy: -12)
            let fieldRect = field.convert(field.bounds, to: nil)
            guard probeRect.intersects(fieldRect) else { return event }
            let modifiers = event.modifierFlags.intersection([.shift, .command, .option, .control])
            if modifiers == .command {
                return editor.hasMarkedText() || event.isARepeat ? nil : event
            }
            guard !editor.hasMarkedText() else { return event }
            if modifiers == .shift {
                editor.insertNewlineIgnoringFieldEditor(nil)
                return nil
            }
            guard modifiers.isEmpty else { return event }
            if !event.isARepeat { send() }
            return nil
        }
    }
}

/// Preserves a single structural identity for the Mac composer `TextField` across compact/expanded transitions
/// so AppKit never tears down the active `NSTextField` or its field editor while the user is typing.
struct MacComposerAdaptiveLayout: Layout {
    var expanded: Bool
    var hasAttachmentControl: Bool
    var hasTopAccessories: Bool

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let width = (proposal.width?.isFinite == true) ? max(180, proposal.width!) : 480
        let offset = hasAttachmentControl ? 1 : 0
        guard subviews.count >= offset + 3 else { return CGSize(width: width, height: 44) }
        let attachSize = hasAttachmentControl ? subviews[0].sizeThatFits(.unspecified) : .zero
        let hintSize = subviews[offset + 1].sizeThatFits(.unspecified)
        let sendSize = subviews[offset + 2].sizeThatFits(.unspecified)

        if expanded {
            let topPad: CGFloat = hasTopAccessories ? 8 : 13
            let inputWidth = max(60, width - 30)
            let inputSize = subviews[offset].sizeThatFits(ProposedViewSize(width: inputWidth, height: nil))
            let toolbarHeight = max(attachSize.height, sendSize.height, hintSize.height)
            return CGSize(width: width, height: topPad + inputSize.height + 8 + toolbarHeight + 7)
        } else {
            let leading: CGFloat = hasAttachmentControl ? (7 + attachSize.width + 7 + 2) : 17
            let trailing: CGFloat = 7 + sendSize.width + 7
            let inputWidth = max(60, width - leading - trailing)
            let inputSize = subviews[offset].sizeThatFits(ProposedViewSize(width: inputWidth, height: nil))
            let height = max(44, inputSize.height + 16, attachSize.height + 14, sendSize.height + 14)
            return CGSize(width: width, height: height)
        }
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        let offset = hasAttachmentControl ? 1 : 0
        guard subviews.count >= offset + 3 else { return }
        let attachSize = hasAttachmentControl ? subviews[0].sizeThatFits(.unspecified) : .zero
        let hintSize = subviews[offset + 1].sizeThatFits(.unspecified)
        let sendSize = subviews[offset + 2].sizeThatFits(.unspecified)

        if expanded {
            let topPad: CGFloat = hasTopAccessories ? 8 : 13
            let inputWidth = max(60, bounds.width - 30)
            let inputSize = subviews[offset].sizeThatFits(ProposedViewSize(width: inputWidth, height: nil))
            subviews[offset].place(
                at: CGPoint(x: bounds.minX + 15, y: bounds.minY + topPad),
                anchor: .topLeading,
                proposal: ProposedViewSize(width: inputWidth, height: inputSize.height)
            )
            let toolbarHeight = max(attachSize.height, sendSize.height, hintSize.height)
            let toolbarCenterY = bounds.minY + topPad + inputSize.height + 8 + toolbarHeight * 0.5
            if hasAttachmentControl {
                subviews[0].place(
                    at: CGPoint(x: bounds.minX + 8, y: toolbarCenterY),
                    anchor: .leading,
                    proposal: ProposedViewSize(attachSize)
                )
            }
            subviews[offset + 2].place(
                at: CGPoint(x: bounds.maxX - 8, y: toolbarCenterY),
                anchor: .trailing,
                proposal: ProposedViewSize(sendSize)
            )
            subviews[offset + 1].place(
                at: CGPoint(x: bounds.maxX - 8 - sendSize.width - 8, y: toolbarCenterY),
                anchor: .trailing,
                proposal: ProposedViewSize(hintSize)
            )
        } else {
            let leading: CGFloat = hasAttachmentControl ? (7 + attachSize.width + 7 + 2) : 17
            let trailing: CGFloat = 7 + sendSize.width + 7
            let inputWidth = max(60, bounds.width - leading - trailing)
            let inputSize = subviews[offset].sizeThatFits(ProposedViewSize(width: inputWidth, height: nil))
            let midY = bounds.midY
            if hasAttachmentControl {
                subviews[0].place(
                    at: CGPoint(x: bounds.minX + 7, y: midY),
                    anchor: .leading,
                    proposal: ProposedViewSize(attachSize)
                )
            }
            subviews[offset].place(
                at: CGPoint(x: bounds.minX + leading, y: midY),
                anchor: .leading,
                proposal: ProposedViewSize(width: inputWidth, height: inputSize.height)
            )
            subviews[offset + 2].place(
                at: CGPoint(x: bounds.maxX - 7, y: midY),
                anchor: .trailing,
                proposal: ProposedViewSize(sendSize)
            )
            subviews[offset + 1].place(
                at: CGPoint(x: bounds.maxX - 7 - sendSize.width - 8, y: midY),
                anchor: .trailing,
                proposal: ProposedViewSize(hintSize)
            )
        }
    }
}
#else
import UIKit
import OSLog
import Observation
import PhotosUI
import UniformTypeIdentifiers
import MoMoAgentClient

/// Privacy-safe rolling diagnostics for iOS keyboard lifecycle, frame transitions, and UITextInput milestones.
/// Logs ONLY static event names, frame dimensions, text length counts, responder booleans, and IME language
/// identifier — never user text or message content.
enum KeyboardDiagnosticsLog {
    private static let logger = Logger(subsystem: "com.momoagent.ios", category: "Keyboard")
    private static let queue = DispatchQueue(label: "com.momoagent.ios.keyboard-diag", qos: .utility)
    private static let maxBytes = 64 * 1024
    /// Owned exclusively by `queue` so ISO-8601 ICU formatting never runs on Main Thread.
    private nonisolated(unsafe) static let isoFormatter: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.timeZone = .current
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()

    static func record(_ event: String, details: String = "") {
        let line = details.isEmpty ? event : "\(event) \(details)"
        logger.notice("\(line, privacy: .public)")
        #if !targetEnvironment(simulator)
        let now = Date()
        queue.async {
            let timestamp = isoFormatter.string(from: now)
            let entry = "\(timestamp) \(line)\n"
            guard let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first else { return }
            let url = caches.appendingPathComponent("keyboard-diag.log")
            let data = Data(entry.utf8)
            if let existing = try? Data(contentsOf: url), existing.count + data.count > maxBytes {
                let tail = existing.suffix(maxBytes / 2)
                var trimmed = Data(tail)
                trimmed.append(data)
                try? trimmed.write(to: url, options: .atomic)
            } else if FileManager.default.fileExists(atPath: url.path),
                      let handle = try? FileHandle(forWritingTo: url) {
                defer { try? handle.close() }
                _ = try? handle.seekToEnd()
                try? handle.write(contentsOf: data)
            } else {
                try? data.write(to: url, options: .atomic)
            }
        }
        #endif
    }

    /// Reads the tail of the privacy-safe diagnostics log completely off Main Thread for
    /// remote upload to the paired Mac.
    static func readTailOffMain(maxBytes limit: Int = 48 * 1024) async -> (text: String, byteCount: Int)? {
        #if targetEnvironment(simulator)
        return nil
        #else
        await withCheckedContinuation { continuation in
            queue.async {
                guard let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first else {
                    continuation.resume(returning: nil)
                    return
                }
                let url = caches.appendingPathComponent("keyboard-diag.log")
                guard let data = try? Data(contentsOf: url), !data.isEmpty else {
                    continuation.resume(returning: nil)
                    return
                }
                let slice = data.count > limit ? data.suffix(limit) : data
                let text = String(decoding: slice, as: UTF8.self)
                continuation.resume(returning: (text, data.count))
            }
        }
        #endif
    }
}

/// Purely observational Main-RunLoop stall monitor active ONLY while the chat composer is focused.
/// Never mutates UIKit/IME state; logs `mainStall` / `mainStallOngoing` to `KeyboardDiagnosticsLog`
/// when Main Thread fails to service an async ping within 250 ms.
private final class FocusedMainThreadStallMonitor: @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.momoagent.ios.main-stall-monitor", qos: .utility)
    private var timer: DispatchSourceTimer?
    private var active = false
    private var probeInFlight = false
    private var probeSentNs: UInt64 = 0
    private var lastOngoingReportNs: UInt64 = 0

    deinit {
        let timer = self.timer
        queue.async {
            timer?.cancel()
        }
    }

    func start() {
        #if !targetEnvironment(simulator)
        queue.async { [weak self] in
            guard let self, !self.active else { return }
            self.active = true
            self.probeInFlight = false
            self.probeSentNs = 0
            self.lastOngoingReportNs = 0
            let source = DispatchSource.makeTimerSource(queue: self.queue)
            source.schedule(deadline: .now() + .milliseconds(250), repeating: .milliseconds(250), leeway: .milliseconds(50))
            source.setEventHandler { [weak self] in
                self?.tickOnQueue()
            }
            self.timer = source
            source.resume()
        }
        #endif
    }

    func stop() {
        #if !targetEnvironment(simulator)
        queue.async { [weak self] in
            guard let self else { return }
            self.active = false
            self.probeInFlight = false
            self.timer?.cancel()
            self.timer = nil
        }
        #endif
    }

    private func tickOnQueue() {
        guard active else { return }
        let nowNs = DispatchTime.now().uptimeNanoseconds
        if probeInFlight {
            let elapsedNs = nowNs &- probeSentNs
            if elapsedNs >= 1_000_000_000, nowNs &- lastOngoingReportNs >= 2_000_000_000 {
                lastOngoingReportNs = nowNs
                KeyboardDiagnosticsLog.record("mainStallOngoing", details: "ms=\(elapsedNs / 1_000_000)")
            }
            return
        }
        probeInFlight = true
        probeSentNs = nowNs
        let sentNs = nowNs
        DispatchQueue.main.async { [weak self] in
            let ackNs = DispatchTime.now().uptimeNanoseconds
            guard let self else { return }
            self.queue.async { [weak self] in
                guard let self else { return }
                self.probeInFlight = false
                guard self.active else { return }
                let lagMs = (ackNs &- sentNs) / 1_000_000
                if lagMs >= 250 {
                    KeyboardDiagnosticsLog.record("mainStall", details: "ms=\(lagMs)")
                }
            }
        }
    }
}

/// Imperative + leaf-observable bridge between the chat screen and the pure-UIKit
/// `NativeChatComposerBarView` so parent SwiftUI re-renders during connecting/recovery never
/// rebuild or touch `ComposerUITextView`.
@MainActor @Observable
final class ComposerHostBridge {
    var focusRequestToken: UInt64 = 0
    var voiceInputEnabled: Bool = true
    @ObservationIgnored var openLiveVoice: (@MainActor @Sendable () -> Void)?
    @ObservationIgnored var canDictate: () -> Bool = { false }
    @ObservationIgnored var dictate: (@Sendable ([Float]) async throws -> String)?
    @ObservationIgnored var stopPlayback: () async -> Void = {}
    @ObservationIgnored var onCompose: () -> Void = {}
    @ObservationIgnored var onEndEditing: () -> Void = {}
    @ObservationIgnored var onBottomInsetChange: (CGFloat) -> Void = { _ in }
    @ObservationIgnored var onSent: () -> Void = {}
    @ObservationIgnored var onPreviewAttachment: (AgentAttachment) -> Void = { _ in }
    @ObservationIgnored var onError: (String) -> Void = { _ in }
}

/// Native UIKit container that docks the pure-UIKit `NativeChatComposerBarView` directly inside
/// `ChatKeyboardDockedViewController` via an explicit `composerBottomConstraint` pinned to
/// `view.safeAreaLayoutGuide.bottomAnchor` — with ZERO `UIHostingController` and ZERO
/// `UIViewRepresentable` wrapping `ComposerUITextView`:
/// - Eliminates both SwiftUI keyboard safe-area blank-gap desyncs and iOS 26/27
///   `UIKeyboardLayoutGuide` corruption after `UITabBarController` tab round-trips;
/// - Eliminates `UIHostingController(sizingOptions: [.intrinsicContentSize])` ↔ `UITextView`
///   sizing feedback loops during 3rd-party Chinese IME (`markedTextRange`) composition;
/// - Cleanly resigns the chat composer and resets the bottom offset in `viewWillDisappear`
///   before tab switches or modals detach it.
struct ChatKeyboardDockedContainer<Content: View>: View {
    let store: RemoteTaskStore
    let composerController: NativeComposerController
    let editingState: ComposerEditingState
    let bridge: ComposerHostBridge
    var prompt: String = String(localized: "发消息给 MoMo")
    let onSend: () -> Void
    @ViewBuilder let content: () -> Content

    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.openURL) private var openURL
    @Environment(\.colorScheme) private var colorScheme
    @Environment(EarphoneCaptureRuntime.self) private var earphone: EarphoneCaptureRuntime?
    @Environment(PhoneRemoteAgent.self) private var remoteAgent: PhoneRemoteAgent?
    @Environment(AudioUploadCoordinator.self) private var uploader: AudioUploadCoordinator?

    var body: some View {
        ChatKeyboardDockedRepresentable(
            store: store,
            composerController: composerController,
            editingState: editingState,
            bridge: bridge,
            earphone: earphone,
            prompt: prompt,
            onSend: onSend,
            content: bridgedContent(content())
        )
        .ignoresSafeArea(.keyboard, edges: .bottom)
        .ignoresSafeArea(.container, edges: [.top, .bottom])
    }

    private func bridgedContent<V: View>(_ view: V) -> some View {
        view
            .environment(\.scenePhase, scenePhase)
            .environment(\.openURL, openURL)
            .environment(\.colorScheme, colorScheme)
            .environment(earphone)
            .environment(remoteAgent)
            .environment(uploader)
    }
}

private struct ChatKeyboardDockedRepresentable<Content: View>: UIViewControllerRepresentable {
    let store: RemoteTaskStore
    let composerController: NativeComposerController
    let editingState: ComposerEditingState
    let bridge: ComposerHostBridge
    let earphone: EarphoneCaptureRuntime?
    let prompt: String
    let onSend: () -> Void
    let content: Content

    func makeUIViewController(context: Context) -> ChatKeyboardDockedViewController<Content> {
        ChatKeyboardDockedViewController(
            store: store,
            composerController: composerController,
            editingState: editingState,
            bridge: bridge,
            earphone: earphone,
            prompt: prompt,
            onSend: onSend,
            content: content
        )
    }

    func updateUIViewController(_ controller: ChatKeyboardDockedViewController<Content>, context: Context) {
        controller.update(
            content: content,
            store: store,
            composerController: composerController,
            editingState: editingState,
            bridge: bridge,
            earphone: earphone,
            prompt: prompt,
            onSend: onSend
        )
    }
}

@MainActor
final class ChatKeyboardDockedViewController<Content: View>: UIViewController {
    weak var composerController: NativeComposerController?
    private weak var bridge: ComposerHostBridge?
    private let contentHost: UIHostingController<Content>
    private let composerBackdropView = UIView()
    let composerBar: NativeChatComposerBarView
    private var contentBottomConstraint: NSLayoutConstraint?
    private var composerBottomConstraint: NSLayoutConstraint?
    private var restingComposerHeight: CGFloat = 52
    private var keyboardOverlapFromBottom: CGFloat = 0
    private var lastReportedBottomInset: CGFloat = 0
    private var bottomInsetTask: Task<Void, Never>?
    private var isViewVisible = false
    private let composerVerticalMargin: CGFloat = 8
    private let composerHorizontalMargin: CGFloat = 16
    nonisolated(unsafe) private var keyboardObservers: [NSObjectProtocol] = []

    init(
        store: RemoteTaskStore?,
        composerController: NativeComposerController,
        editingState: ComposerEditingState? = nil,
        bridge: ComposerHostBridge? = nil,
        earphone: EarphoneCaptureRuntime? = nil,
        prompt: String = String(localized: "发消息给 MoMo"),
        onSend: @escaping () -> Void = {},
        content: Content
    ) {
        self.composerController = composerController
        self.bridge = bridge
        self.contentHost = UIHostingController(rootView: content)
        self.composerBar = NativeChatComposerBarView(
            store: store,
            controller: composerController,
            editingState: editingState,
            bridge: bridge,
            earphone: earphone,
            prompt: prompt,
            onSend: onSend
        )
        super.init(nibName: nil, bundle: nil)
        self.composerBar.presentingViewController = { [weak self] in self }
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    deinit {
        bottomInsetTask?.cancel()
        let center = NotificationCenter.default
        for observer in keyboardObservers {
            center.removeObserver(observer)
        }
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        applyCanvasPalette()

        contentHost.safeAreaRegions = [.container]
        contentHost.view.backgroundColor = .clear
        contentHost.view.translatesAutoresizingMaskIntoConstraints = false
        contentHost.view.setContentHuggingPriority(.defaultLow, for: .vertical)
        contentHost.view.setContentCompressionResistancePriority(.defaultLow, for: .vertical)

        composerBackdropView.translatesAutoresizingMaskIntoConstraints = false
        composerBackdropView.isUserInteractionEnabled = false
        composerBackdropView.isAccessibilityElement = false

        composerBar.translatesAutoresizingMaskIntoConstraints = false
        composerBar.setContentHuggingPriority(.required, for: .vertical)
        composerBar.setContentCompressionResistancePriority(UILayoutPriority(751), for: .vertical)

        addChild(contentHost)
        view.addSubview(contentHost.view)
        contentHost.didMove(toParent: self)

        view.addSubview(composerBackdropView)
        view.addSubview(composerBar)

        let restingClearance = -(restingComposerHeight + composerVerticalMargin * 2)
        let contentBottom = contentHost.view.bottomAnchor.constraint(
            equalTo: view.safeAreaLayoutGuide.bottomAnchor,
            constant: restingClearance
        )
        contentBottomConstraint = contentBottom

        let bottomConstraint = composerBar.bottomAnchor.constraint(
            equalTo: view.safeAreaLayoutGuide.bottomAnchor,
            constant: -composerVerticalMargin
        )
        composerBottomConstraint = bottomConstraint

        // Keep `contentHost.view` decoupled from `composerBar.topAnchor` so keyboard frame jumps
        // (e.g. WeType 0 -> 75 -> 361 -> 320 -> 361) and 1..5 line composer growth NEVER resize
        // `UIHostingController` or `ChatWKWebView` synchronously during IME handshakes.
        NSLayoutConstraint.activate([
            contentHost.view.topAnchor.constraint(equalTo: view.topAnchor),
            contentHost.view.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            contentHost.view.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            contentBottom,

            composerBackdropView.topAnchor.constraint(equalTo: composerBar.topAnchor, constant: -composerVerticalMargin),
            composerBackdropView.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            composerBackdropView.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            composerBackdropView.bottomAnchor.constraint(equalTo: view.bottomAnchor),

            composerBar.leadingAnchor.constraint(equalTo: view.leadingAnchor, constant: composerHorizontalMargin),
            composerBar.trailingAnchor.constraint(equalTo: view.trailingAnchor, constant: -composerHorizontalMargin),
            bottomConstraint,
        ])

        registerForTraitChanges([UITraitUserInterfaceStyle.self]) { (self: ChatKeyboardDockedViewController<Content>, _) in
            self.applyCanvasPalette()
        }

        installKeyboardObservers()
    }

    private func applyCanvasPalette() {
        let canvas = UIColor(named: "PhoneBackground") ?? .systemBackground
        view.backgroundColor = canvas
        composerBackdropView.backgroundColor = canvas
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        let composerHeight = composerBar.bounds.height
        guard composerHeight > 1 else { return }
        if !isComposerOwningKeyboard() && keyboardOverlapFromBottom <= 0.5 {
            let targetResting = max(52, ceil(composerHeight))
            restingComposerHeight = targetResting
            let targetContentBottom = -(targetResting + composerVerticalMargin * 2)
            if let contentBottomConstraint, abs(contentBottomConstraint.constant - targetContentBottom) > 1.0 {
                contentBottomConstraint.constant = targetContentBottom
            }
        } else if keyboardOverlapFromBottom >= 120 {
            scheduleBottomInsetSync(immediateHide: false)
        }
    }

    override func viewWillAppear(_ animated: Bool) {
        super.viewWillAppear(animated)
        isViewVisible = true
        if !isComposerOwningKeyboard() {
            keyboardOverlapFromBottom = 0
            applyKeyboardBottomOffset(animated: false)
        }
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        isViewVisible = true
    }

    override func viewWillDisappear(_ animated: Bool) {
        super.viewWillDisappear(animated)
        isViewVisible = false
        // Always resign before UITabBarController or a modal detaches the Chat tab so
        // out-of-process 3rd-party IMEs (e.g. WeType) never get stranded on an orphaned responder.
        composerController?.blur(reason: "viewWillDisappear")
        composerController?.resetEditingState()
        composerBar.cancelTransientInputs()
        keyboardOverlapFromBottom = 0
        applyKeyboardBottomOffset(animated: false)
    }

    override func viewSafeAreaInsetsDidChange() {
        super.viewSafeAreaInsetsDidChange()
        applyKeyboardBottomOffset(animated: false)
    }

    func update(
        content: Content,
        store: RemoteTaskStore?,
        composerController: NativeComposerController,
        editingState: ComposerEditingState? = nil,
        bridge: ComposerHostBridge? = nil,
        earphone: EarphoneCaptureRuntime? = nil,
        prompt: String = String(localized: "发消息给 MoMo"),
        onSend: @escaping () -> Void = {}
    ) {
        contentHost.rootView = content
        self.composerController = composerController
        self.bridge = bridge
        composerBar.updateConfiguration(
            store: store,
            controller: composerController,
            editingState: editingState,
            bridge: bridge,
            earphone: earphone,
            prompt: prompt,
            onSend: onSend
        )
    }

    private func installKeyboardObservers() {
        guard keyboardObservers.isEmpty else { return }
        let center = NotificationCenter.default
        let willShow = center.addObserver(forName: UIResponder.keyboardWillShowNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            let duration = (note.userInfo?[UIResponder.keyboardAnimationDurationUserInfoKey] as? Double) ?? 0
            let curveRaw = (note.userInfo?[UIResponder.keyboardAnimationCurveUserInfoKey] as? UInt) ?? 7
            MainActor.assumeIsolated {
                self?.handleKeyboardFrame(endFrame: endFrame, duration: duration, curveRaw: curveRaw, isHiding: false)
            }
        }
        let willChange = center.addObserver(forName: UIResponder.keyboardWillChangeFrameNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            let duration = (note.userInfo?[UIResponder.keyboardAnimationDurationUserInfoKey] as? Double) ?? 0
            let curveRaw = (note.userInfo?[UIResponder.keyboardAnimationCurveUserInfoKey] as? UInt) ?? 7
            MainActor.assumeIsolated {
                self?.handleKeyboardFrame(endFrame: endFrame, duration: duration, curveRaw: curveRaw, isHiding: false)
            }
        }
        let willHide = center.addObserver(forName: UIResponder.keyboardWillHideNotification, object: nil, queue: .main) { [weak self] note in
            let duration = (note.userInfo?[UIResponder.keyboardAnimationDurationUserInfoKey] as? Double) ?? 0
            let curveRaw = (note.userInfo?[UIResponder.keyboardAnimationCurveUserInfoKey] as? UInt) ?? 7
            MainActor.assumeIsolated {
                self?.handleKeyboardFrame(endFrame: nil, duration: duration, curveRaw: curveRaw, isHiding: true)
            }
        }
        let didHide = center.addObserver(forName: UIResponder.keyboardDidHideNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.handleKeyboardFrame(endFrame: nil, duration: 0, curveRaw: 7, isHiding: true)
            }
        }
        keyboardObservers = [willShow, willChange, willHide, didHide]
    }

    private func isComposerOwningKeyboard() -> Bool {
        composerController?.textView?.isFirstResponder == true || composerController?.isFocused == true
    }

    private func handleKeyboardFrame(endFrame: CGRect?, duration: Double, curveRaw: UInt, isHiding: Bool) {
        if isHiding {
            keyboardOverlapFromBottom = 0
            applyKeyboardBottomOffset(animated: duration > 0, duration: duration, curveRaw: curveRaw)
            return
        }

        guard isViewVisible,
              view.window != nil,
              view.bounds.height > 0,
              isComposerOwningKeyboard() else {
            if keyboardOverlapFromBottom != 0 {
                keyboardOverlapFromBottom = 0
                applyKeyboardBottomOffset(animated: false)
            }
            return
        }

        guard let endFrame, endFrame.height > 0 else {
            keyboardOverlapFromBottom = 0
            applyKeyboardBottomOffset(animated: duration > 0, duration: duration, curveRaw: curveRaw)
            return
        }

        let localEnd: CGRect
        if let screenSpace = view.window?.screen.coordinateSpace {
            localEnd = view.convert(endFrame, from: screenSpace)
        } else {
            localEnd = view.convert(endFrame, from: nil)
        }
        let intersection = view.bounds.intersection(localEnd)
        let isDockedAtBottom = !intersection.isNull && !intersection.isEmpty && intersection.maxY >= view.bounds.maxY - 2
        keyboardOverlapFromBottom = isDockedAtBottom ? max(0, view.bounds.maxY - intersection.minY) : 0
        applyKeyboardBottomOffset(animated: duration > 0, duration: duration, curveRaw: curveRaw)
    }

    private func applyKeyboardBottomOffset(animated: Bool, duration: Double = 0, curveRaw: UInt = 7) {
        guard let composerBottomConstraint else { return }
        let liftAboveSafeArea = max(0, keyboardOverlapFromBottom - view.safeAreaInsets.bottom)
        let targetConstant = -(composerVerticalMargin + liftAboveSafeArea)
        let moved = abs(composerBottomConstraint.constant - targetConstant) > 0.5
        if moved {
            composerBottomConstraint.constant = targetConstant
            if view.window != nil {
                if animated, duration > 0 {
                    let options = UIView.AnimationOptions(rawValue: curveRaw << 16).union(.beginFromCurrentState)
                    UIView.animate(withDuration: duration, delay: 0, options: options) {
                        self.view.layoutIfNeeded()
                    }
                } else {
                    view.layoutIfNeeded()
                }
            }
        }
        scheduleBottomInsetSync(immediateHide: keyboardOverlapFromBottom <= 0.5)
    }

    private func scheduleBottomInsetSync(immediateHide: Bool) {
        bottomInsetTask?.cancel()
        bottomInsetTask = nil
        if immediateHide {
            reportBottomInset(0)
            return
        }
        // Hold bottom-inset JS IPC while a 3rd-party keyboard (e.g. WeType) is still mid-boot at
        // the 75pt accessory dock bar; coalesce rapid 361 <-> 320 panel height transitions cleanly.
        guard keyboardOverlapFromBottom >= 120 else { return }
        bottomInsetTask = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: .milliseconds(160)) } catch { return }
            guard let self, !Task.isCancelled, self.keyboardOverlapFromBottom >= 120 else { return }
            let liftAboveSafeArea = max(0, self.keyboardOverlapFromBottom - self.view.safeAreaInsets.bottom)
            let extraComposer = ceil(self.composerBar.bounds.height) - self.restingComposerHeight
            self.reportBottomInset(max(0, liftAboveSafeArea + extraComposer))
        }
    }

    private func reportBottomInset(_ inset: CGFloat) {
        let clamped = max(0, inset.rounded())
        guard abs(lastReportedBottomInset - clamped) > 0.5 else { return }
        lastReportedBottomInset = clamped
        bridge?.onBottomInsetChange(clamped)
    }
}

/// Isolated editing flag observed ONLY by `RemoteIdentityHeader` so pausing the Avatar WKWebView
/// while the keyboard is up never re-evaluates `RemoteConversationView`, `PhoneTranscriptHost`,
/// or `NativeChatComposerBarView`.
@MainActor @Observable
final class ComposerEditingState {
    var isEditing = false
}

/// Direct UIKit responder & lifecycle controller for the iOS chat composer.
/// - Defers programmatic `becomeFirstResponder()` off SwiftUI transactions;
/// - Resigns cleanly on tab switch (`viewWillDisappear`), modal presentation, downward transcript
///   drag, and `didEnterBackground`;
/// - Defers Avatar `WKWebView` pause until after `keyboardDidShow` (or settle delay) so zero WebKit
///   JS IPC competes with 3rd-party IME `RTIInputSystemSession` handshakes during `beginEditing`;
/// - Never invokes timer-driven input-view reloads, responder resign/re-focus resets, or
///   `keyboardDidHide` auto-resigns that break 3rd-party keyboard extensions.
@MainActor
final class NativeComposerController {
    weak var textView: ComposerUITextView?
    weak var editingState: ComposerEditingState?
    private(set) var isFocused = false
    private(set) var lastKeyboardOverlap: CGFloat = 0
    private(set) var lastFocusBeganAt: ContinuousClock.Instant?

    /// Settle delays for pausing/resuming the Avatar WKWebView off the critical IME handshake window.
    var avatarPauseDelay: Duration = .milliseconds(400)
    var avatarResumeSettleDelay: Duration = .milliseconds(250)
    /// Upper bound for holding compose/avatar pause while a 75pt dock-only bar is shown (allows
    /// WeType to finish cold-booting to 361pt, while hardware/Bluetooth keyboards still settle cleanly).
    var dockBootMaxWait: Duration = .milliseconds(1500)

    private var pendingFocus: (active: Bool, moveCaretToEnd: Bool) = (false, false)
    private var focusGeneration: UInt64 = 0
    private var focusComposeTask: Task<Void, Never>?
    private var pendingComposeAction: (() -> Void)?
    private var editingStateTask: Task<Void, Never>?
    private let stallMonitor = FocusedMainThreadStallMonitor()
    nonisolated(unsafe) private var lifecycleObservers: [NSObjectProtocol] = []

    /// True when UIKit has presented only the 75pt accessory dock while a 3rd-party keyboard
    /// extension (e.g. WeType) is still cold-booting its full software keyboard panel.
    private var isMidDockOnlyKeyboardBoot: Bool {
        lastKeyboardOverlap > 0 && lastKeyboardOverlap < 120
    }

    init() {}

    deinit {
        let center = NotificationCenter.default
        for observer in lifecycleObservers {
            center.removeObserver(observer)
        }
    }

    func attach(_ view: ComposerUITextView) {
        if textView === view {
            if pendingFocus.active, view.window != nil {
                let moveEnd = pendingFocus.moveCaretToEnd
                pendingFocus = (false, false)
                scheduleFocus(on: view, moveCaretToEnd: moveEnd)
            }
            return
        }
        textView = view
        installLifecycleObserversIfNeeded()
        view.onWindowAttached = { [weak self, weak view] in
            guard let self, let view, self.pendingFocus.active else { return }
            let moveEnd = self.pendingFocus.moveCaretToEnd
            self.pendingFocus = (false, false)
            self.scheduleFocus(on: view, moveCaretToEnd: moveEnd)
        }
        if pendingFocus.active, view.window != nil {
            let moveEnd = pendingFocus.moveCaretToEnd
            pendingFocus = (false, false)
            scheduleFocus(on: view, moveCaretToEnd: moveEnd)
        }
    }

    func detach(_ view: ComposerUITextView) {
        guard textView === view else { return }
        cancelPendingFocus()
        cancelPendingComposeScroll()
        editingStateTask?.cancel()
        editingStateTask = nil
        textView = nil
        isFocused = false
        lastFocusBeganAt = nil
        stallMonitor.stop()
        removeLifecycleObservers()
    }

    func focus(moveCaretToEnd: Bool = false) {
        focusGeneration &+= 1
        guard let textView else {
            pendingFocus = (true, moveCaretToEnd)
            return
        }
        if textView.window == nil {
            pendingFocus = (true, moveCaretToEnd)
            return
        }
        pendingFocus = (false, false)
        scheduleFocus(on: textView, moveCaretToEnd: moveCaretToEnd)
    }

    func cancelPendingFocus() {
        focusGeneration &+= 1
        pendingFocus = (false, false)
    }

    func blur(reason: String = "explicit") {
        cancelPendingFocus()
        cancelPendingComposeScroll()
        guard let textView, textView.isFirstResponder else { return }
        KeyboardDiagnosticsLog.record("blur", details: "reason=\(reason) overlap=\(Int(lastKeyboardOverlap))")
        textView.resignFirstResponder()
    }

    /// Targeted drag-to-dismiss entrypoint used by `ChatWebCoordinator` instead of broadcasting
    /// global `UIApplication.sendAction(resignFirstResponder)`.
    func dismissFromTranscriptDrag() {
        blur(reason: "transcriptDrag")
    }

    func handleFocusChange(_ focused: Bool, onCompose: @escaping () -> Void) {
        isFocused = focused
        cancelPendingComposeScroll()
        if focused {
            lastFocusBeganAt = .now
            textView?.resetInputTelemetrySession()
            stallMonitor.start()
            let lang = textView?.textInputMode?.primaryLanguage ?? "nil"
            KeyboardDiagnosticsLog.record(
                "beginEditing",
                details: "overlap=\(Int(lastKeyboardOverlap)) lang=\(lang)"
            )
            // Defer Avatar WKWebView pause past the initial 3rd-party IME RTI handshake window
            // (or immediately once keyboardDidShow confirms the software keyboard is settled).
            scheduleEditingStateUpdate(focused: true, delay: avatarPauseDelay)
            // Wait until the iOS keyboard presentation settles before asking WKWebView to scroll
            // or prewarming network routes; if a 3rd-party keyboard is still mid-boot at the 75pt
            // dock bar, wait up to `dockBootMaxWait` (releasing early when didShow/didChange >= 120).
            pendingComposeAction = onCompose
            focusComposeTask = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .milliseconds(320))
                guard !Task.isCancelled, let self, self.isFocused, self.textView?.isFirstResponder == true else { return }
                if self.isMidDockOnlyKeyboardBoot {
                    let extraWait = self.dockBootMaxWait
                    if extraWait > .zero {
                        try? await Task.sleep(for: extraWait)
                    }
                    guard !Task.isCancelled, self.isFocused, self.textView?.isFirstResponder == true else { return }
                }
                self.consumePendingComposeAction()
            }
        } else {
            lastFocusBeganAt = nil
            pendingComposeAction = nil
            stallMonitor.stop()
            KeyboardDiagnosticsLog.record("endEditing", details: "overlap=\(Int(lastKeyboardOverlap))")
            scheduleEditingStateUpdate(focused: false, delay: avatarResumeSettleDelay)
        }
    }

    private func consumePendingComposeAction() {
        guard let action = pendingComposeAction else { return }
        pendingComposeAction = nil
        action()
    }

    func cancelPendingComposeScroll() {
        focusComposeTask?.cancel()
        focusComposeTask = nil
        pendingComposeAction = nil
    }

    func resetEditingState() {
        editingStateTask?.cancel()
        editingStateTask = nil
        if editingState?.isEditing == true {
            editingState?.isEditing = false
        }
    }

    private func scheduleEditingStateUpdate(focused: Bool, delay: Duration) {
        editingStateTask?.cancel()
        editingStateTask = Task { @MainActor [weak self] in
            guard let self else { return }
            if delay > .zero {
                try? await Task.sleep(for: delay)
            }
            guard !Task.isCancelled, self.isFocused == focused else { return }
            if focused, self.isMidDockOnlyKeyboardBoot {
                // Hold Avatar WKWebView JS IPC while WeType cold-boots at the 75pt dock bar,
                // with an upper-bound fallback for external hardware keyboards that remain at ~55-75pt.
                if self.dockBootMaxWait > .zero {
                    try? await Task.sleep(for: self.dockBootMaxWait)
                }
                guard !Task.isCancelled, self.isFocused == focused else { return }
            }
            if self.editingState?.isEditing != focused {
                self.editingState?.isEditing = focused
            }
        }
    }

    private func installLifecycleObserversIfNeeded() {
        guard lifecycleObservers.isEmpty else { return }
        let center = NotificationCenter.default
        let willShow = center.addObserver(forName: UIResponder.keyboardWillShowNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            MainActor.assumeIsolated { self?.handleKeyboardNotification(name: "willShow", endFrame: endFrame, isDidSettle: false, isDidHide: false) }
        }
        let didShow = center.addObserver(forName: UIResponder.keyboardDidShowNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            MainActor.assumeIsolated { self?.handleKeyboardNotification(name: "didShow", endFrame: endFrame, isDidSettle: true, isDidHide: false) }
        }
        let willChange = center.addObserver(forName: UIResponder.keyboardWillChangeFrameNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            MainActor.assumeIsolated { self?.handleKeyboardNotification(name: "willChange", endFrame: endFrame, isDidSettle: false, isDidHide: false) }
        }
        let didChange = center.addObserver(forName: UIResponder.keyboardDidChangeFrameNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            MainActor.assumeIsolated { self?.handleKeyboardNotification(name: "didChange", endFrame: endFrame, isDidSettle: true, isDidHide: false) }
        }
        let willHide = center.addObserver(forName: UIResponder.keyboardWillHideNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            MainActor.assumeIsolated { self?.handleKeyboardNotification(name: "willHide", endFrame: endFrame, isDidSettle: false, isDidHide: false) }
        }
        let didHide = center.addObserver(forName: UIResponder.keyboardDidHideNotification, object: nil, queue: .main) { [weak self] note in
            let endFrame = (note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue)?.cgRectValue
            MainActor.assumeIsolated { self?.handleKeyboardNotification(name: "didHide", endFrame: endFrame, isDidSettle: false, isDidHide: true) }
        }
        let inputMode = center.addObserver(forName: UITextInputMode.currentInputModeDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self, self.textView != nil else { return }
                let lang = self.textView?.textInputMode?.primaryLanguage ?? "nil"
                KeyboardDiagnosticsLog.record("inputModeChange", details: "lang=\(lang) focused=\(self.isFocused) overlap=\(Int(self.lastKeyboardOverlap))")
            }
        }
        let didEnterBackground = center.addObserver(forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated {
                // Cleanly tear down the RTI input session before another app claims the shared
                // 3rd-party keyboard extension process, preventing zombie firstResponder on return.
                self?.blur(reason: "didEnterBackground")
            }
        }
        lifecycleObservers = [willShow, didShow, willChange, didChange, willHide, didHide, inputMode, didEnterBackground]
    }

    private func removeLifecycleObservers() {
        guard !lifecycleObservers.isEmpty else { return }
        let center = NotificationCenter.default
        for observer in lifecycleObservers {
            center.removeObserver(observer)
        }
        lifecycleObservers.removeAll()
    }

    func handleKeyboardNotification(name: String, endFrame: CGRect?, isDidShow: Bool = false, isDidSettle: Bool = false, isDidHide: Bool) {
        guard let tv = textView else { return }
        let overlap = computeKeyboardOverlap(endFrame: endFrame)
        lastKeyboardOverlap = isDidHide ? 0 : overlap
        if let endFrame {
            KeyboardDiagnosticsLog.record(name, details: "endH=\(Int(endFrame.height)) overlap=\(Int(lastKeyboardOverlap)) firstResp=\(tv.isFirstResponder)")
        } else {
            KeyboardDiagnosticsLog.record(name, details: "end=nil overlap=\(Int(lastKeyboardOverlap)) firstResp=\(tv.isFirstResponder)")
        }
        // Pause Avatar WKWebView and fire deferred compose work once a full software keyboard has
        // finished presenting (via either didShow or didChangeFrame expansion from 75pt -> 361pt).
        if (isDidShow || isDidSettle), isFocused, lastKeyboardOverlap >= 120 {
            if editingState?.isEditing != true {
                editingStateTask?.cancel()
                editingStateTask = nil
                editingState?.isEditing = true
            }
            if tv.isFirstResponder {
                focusComposeTask?.cancel()
                focusComposeTask = nil
                consumePendingComposeAction()
            }
        }
    }

    private func computeKeyboardOverlap(endFrame: CGRect?) -> CGFloat {
        guard let endFrame, endFrame.height > 0 else { return 0 }
        guard let window = textView?.window else { return 0 }
        let localFrame = window.convert(endFrame, from: window.screen.coordinateSpace)
        let intersection = window.bounds.intersection(localFrame)
        guard !intersection.isNull, !intersection.isEmpty, intersection.maxY >= window.bounds.maxY - 2 else { return 0 }
        return max(0, window.bounds.maxY - intersection.minY)
    }

    /// Commits any in-flight IME marked text (e.g. Chinese Pinyin) right before sending so the
    /// final uncommitted syllable is never dropped when tapping Send.
    func commitPendingText() -> String {
        guard let textView else { return "" }
        if textView.markedTextRange != nil {
            textView.unmarkText()
        }
        textView.updatePlaceholderVisibility()
        return textView.text ?? ""
    }

    /// Defers programmatic `becomeFirstResponder()` to the next RunLoop turn so it never runs
    /// synchronously inside SwiftUI's `.onChange` / `didMoveToWindow` commit transaction,
    /// preventing `UIKeyboardTaskQueue` contention during tab transitions.
    private func scheduleFocus(on textView: ComposerUITextView, moveCaretToEnd: Bool) {
        focusGeneration &+= 1
        let gen = focusGeneration
        DispatchQueue.main.async { [weak self, weak textView] in
            guard let self, let textView, self.focusGeneration == gen, textView.window != nil else { return }
            self.applyFocus(to: textView, moveCaretToEnd: moveCaretToEnd)
        }
    }

    private func applyFocus(to textView: ComposerUITextView, moveCaretToEnd: Bool) {
        let wasFirstResponder = textView.isFirstResponder
        // Position the caret BEFORE `becomeFirstResponder()` so UIKit starts the keyboard /
        // IME session once with the final selection rather than issuing a mid-handshake
        // selection-change IPC to `UIKeyboardTaskQueue`.
        let endRange: NSRange? = (moveCaretToEnd && !wasFirstResponder && textView.markedTextRange == nil)
            ? NSRange(location: ((textView.text ?? "") as NSString).length, length: 0)
            : nil
        if let endRange, textView.selectedRange != endRange {
            textView.selectedRange = endRange
        }
        if !wasFirstResponder {
            _ = textView.becomeFirstResponder()
        }
        if let endRange {
            let gen = focusGeneration
            DispatchQueue.main.async { [weak self, weak textView] in
                guard let self, let textView, self.focusGeneration == gen, textView.window != nil else { return }
                let clampedEnd = min(endRange.location, ((textView.text ?? "") as NSString).length)
                textView.scrollRangeToVisible(NSRange(location: clampedEnd, length: 0))
            }
        }
    }
}

/// Stock-behavior TextKit 1 (`NSLayoutManager`) `UITextView` engineered for rock-solid CJK /
/// 3rd-party IME (WeType, Sogou, Apple Pinyin) composition and Paste:
/// - Explicitly opts into synchronous TextKit 1 (`NSLayoutManager`) to avoid TextKit 2 async
///   viewport / `markedTextRange` desynchronization on iOS 18–27;
/// - Zero custom `UIGestureRecognizer`s, zero gesture-delegate shadowing, zero
///   `closestPosition(to:)` hit-test overrides, and zero `contentOffset` mutations in `layoutSubviews`;
/// - Constrains horizontal `intrinsicContentSize` (`noIntrinsicMetric`) so long drafts always wrap
///   vertically inside the composer pill.
final class ComposerUITextView: UITextView {
    let placeholderLabel = UILabel()
    var onWindowAttached: (() -> Void)?
    var maxVisibleLines: Int = 5
    var minBoxHeight: CGFloat = 44
    var leadingInset: CGFloat = 4 {
        didSet {
            if abs(oldValue - leadingInset) > 0.5 {
                applyInsets()
                updatePlaceholderConstraints()
            }
        }
    }
    var targetBoxHeight: CGFloat = 44

    private var placeholderLeadingConstraint: NSLayoutConstraint?
    private var placeholderTopConstraint: NSLayoutConstraint?
    private var placeholderTrailingConstraint: NSLayoutConstraint?
    private var inputSessionBeganNs: UInt64 = 0
    private var lastTextInputNs: UInt64 = 0
    private var loggedFirstTextInput = false
    private var loggedFirstDeleteBackward = false

    override var intrinsicContentSize: CGSize {
        CGSize(width: UIView.noIntrinsicMetric, height: targetBoxHeight)
    }

    private static func makeTextKit1Stack() -> (NSTextStorage, NSLayoutManager, NSTextContainer) {
        let storage = NSTextStorage()
        let layoutManager = NSLayoutManager()
        let container = NSTextContainer(size: CGSize(width: 0, height: CGFloat.greatestFiniteMagnitude))
        container.widthTracksTextView = true
        container.lineFragmentPadding = 0
        container.lineBreakMode = .byWordWrapping
        layoutManager.addTextContainer(container)
        storage.addLayoutManager(layoutManager)
        return (storage, layoutManager, container)
    }

    override init(frame: CGRect, textContainer: NSTextContainer?) {
        if let textContainer {
            super.init(frame: frame, textContainer: textContainer)
        } else {
            let (storage, layoutManager, container) = Self.makeTextKit1Stack()
            super.init(frame: frame, textContainer: container)
            withExtendedLifetime((storage, layoutManager)) {}
        }
        configure()
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        configure()
    }

    private func configure() {
        backgroundColor = .clear
        let scaledFont = Self.resolvedBodyFont()
        font = scaledFont
        adjustsFontForContentSizeCategory = true
        let ink = UIColor(named: "PhoneInk") ?? .label
        textColor = ink
        tintColor = ink
        allowsEditingTextAttributes = false
        if #available(iOS 18.0, *) {
            supportsAdaptiveImageGlyph = false
        }
        keyboardType = .default
        returnKeyType = .default
        autocorrectionType = .default
        spellCheckingType = .no
        if #available(iOS 17.0, *) {
            inlinePredictionType = .no
        }
        smartDashesType = .default
        smartQuotesType = .default

        // Keep `isScrollEnabled = true` permanently with bouncing disabled so TextKit never flips
        // scroll container modes mid-edit or on long pasted/dispatched drafts.
        isScrollEnabled = true
        bounces = false
        showsHorizontalScrollIndicator = false
        showsVerticalScrollIndicator = true
        alwaysBounceVertical = false
        alwaysBounceHorizontal = false
        contentInsetAdjustmentBehavior = .never
        setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        setContentHuggingPriority(.defaultLow, for: .horizontal)
        textContainer.lineFragmentPadding = 0
        textContainer.lineBreakMode = .byWordWrapping
        textContainer.widthTracksTextView = true
        applyInsets()

        placeholderLabel.translatesAutoresizingMaskIntoConstraints = false
        placeholderLabel.font = scaledFont
        placeholderLabel.adjustsFontForContentSizeCategory = true
        placeholderLabel.textColor = (UIColor(named: "PhoneMuted") ?? .secondaryLabel).withAlphaComponent(0.75)
        placeholderLabel.numberOfLines = 1
        placeholderLabel.lineBreakMode = .byTruncatingTail
        placeholderLabel.isUserInteractionEnabled = false
        placeholderLabel.isAccessibilityElement = false
        addSubview(placeholderLabel)

        let leading = placeholderLabel.leadingAnchor.constraint(equalTo: frameLayoutGuide.leadingAnchor, constant: textContainerInset.left)
        let top = placeholderLabel.topAnchor.constraint(equalTo: frameLayoutGuide.topAnchor, constant: textContainerInset.top)
        let trailing = placeholderLabel.trailingAnchor.constraint(lessThanOrEqualTo: frameLayoutGuide.trailingAnchor, constant: -textContainerInset.right)
        placeholderLeadingConstraint = leading
        placeholderTopConstraint = top
        placeholderTrailingConstraint = trailing
        NSLayoutConstraint.activate([leading, top, trailing])

        registerForTraitChanges([UITraitPreferredContentSizeCategory.self]) { (self: ComposerUITextView, _) in
            let updatedFont = Self.resolvedBodyFont()
            self.font = updatedFont
            self.placeholderLabel.font = updatedFont
            self.applyInsets()
            self.updatePlaceholderConstraints()
        }
    }

    private static func resolvedBodyFont() -> UIFont {
        let baseFont = UIFont.systemFont(ofSize: PhoneTextStyle.body.size, weight: .regular)
        return UIFontMetrics(forTextStyle: .body).scaledFont(for: baseFont)
    }

    override func paste(_ sender: Any?) {
        let beforeLen = textStorage.length
        KeyboardDiagnosticsLog.record("paste", details: "before=\(beforeLen) firstResp=\(isFirstResponder)")
        super.paste(sender)
    }

    func resetInputTelemetrySession() {
        let nowNs = DispatchTime.now().uptimeNanoseconds
        inputSessionBeganNs = nowNs
        lastTextInputNs = nowNs
        loggedFirstTextInput = false
        loggedFirstDeleteBackward = false
    }

    override func insertText(_ text: String) {
        recordTextInputTelemetry(event: "insertText", payloadLength: text.utf16.count)
        super.insertText(text)
    }

    override func setMarkedText(_ markedText: String?, selectedRange: NSRange) {
        recordTextInputTelemetry(event: "setMarkedText", payloadLength: markedText?.utf16.count ?? 0)
        super.setMarkedText(markedText, selectedRange: selectedRange)
    }

    override func deleteBackward() {
        recordTextInputTelemetry(event: "deleteBackward", payloadLength: 0)
        super.deleteBackward()
    }

    private func recordTextInputTelemetry(event: String, payloadLength: Int) {
        let nowNs = DispatchTime.now().uptimeNanoseconds
        let baseline = lastTextInputNs > 0 ? lastTextInputNs : inputSessionBeganNs
        let gapMs = baseline > 0 ? (nowNs &- baseline) / 1_000_000 : 0
        lastTextInputNs = nowNs
        if !loggedFirstTextInput {
            loggedFirstTextInput = true
            let sinceFocusMs = inputSessionBeganNs > 0 ? (nowNs &- inputSessionBeganNs) / 1_000_000 : 0
            KeyboardDiagnosticsLog.record(event, details: "first=true len=\(payloadLength) sinceFocusMs=\(sinceFocusMs)")
        } else if event == "deleteBackward", !loggedFirstDeleteBackward {
            loggedFirstDeleteBackward = true
            KeyboardDiagnosticsLog.record(event, details: "first=true gapMs=\(gapMs)")
        } else if gapMs >= 1_500 {
            KeyboardDiagnosticsLog.record(event, details: "len=\(payloadLength) gapMs=\(gapMs)")
        }
    }

    private func applyInsets() {
        let lineHeight = ceil((font ?? .systemFont(ofSize: PhoneTextStyle.body.size)).lineHeight)
        let verticalSpace = max(0, minBoxHeight - lineHeight)
        let topInset = max(8, floor(verticalSpace / 2))
        let bottomInset = max(8, verticalSpace - topInset)
        textContainerInset = UIEdgeInsets(top: topInset, left: leadingInset, bottom: bottomInset, right: 4)
    }

    private func updatePlaceholderConstraints() {
        placeholderLeadingConstraint?.constant = textContainerInset.left
        placeholderTopConstraint?.constant = textContainerInset.top
        placeholderTrailingConstraint?.constant = -textContainerInset.right
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        if window != nil {
            onWindowAttached?()
        }
    }

    func updatePlaceholderVisibility() {
        let shouldHide = textStorage.length > 0
        if placeholderLabel.isHidden != shouldHide {
            placeholderLabel.isHidden = shouldHide
        }
    }

    func maxBoxHeight() -> CGFloat {
        let lineHeight = ceil((font ?? .systemFont(ofSize: PhoneTextStyle.body.size)).lineHeight)
        return ceil(lineHeight * CGFloat(maxVisibleLines) + textContainerInset.top + textContainerInset.bottom)
    }

    func fittedBoxHeight(forWidth width: CGFloat) -> CGFloat {
        guard width > 1, textStorage.length > 0 else { return minBoxHeight }
        let maxHeight = maxBoxHeight()
        let fitting = sizeThatFits(CGSize(width: width, height: .greatestFiniteMagnitude)).height
        return min(maxHeight, max(minBoxHeight, ceil(fitting)))
    }
}

/// Pure UIKit chat composer bar directly hosted inside `ChatKeyboardDockedViewController`.
/// Zero `UIHostingController` and zero `UIViewRepresentable` sit in the typing/IME path:
/// - Owns `ComposerUITextView`, `+` (`UIMenu` attachment picker), pure-UIKit horizontal attachment
///   strip, `mic` voice trigger (mounting `ChatVoiceInputView` ONLY while recording), and `send`;
/// - Drives dynamic 1..5-line height directly via a UIKit `NSLayoutConstraint`;
/// - Observes external draft revisions, attachments, focus requests, and voice state via
///   `withObservationTracking` on `@MainActor`.
@MainActor
final class NativeChatComposerBarView: UIView,
    UITextViewDelegate,
    UIDocumentPickerDelegate,
    UIImagePickerControllerDelegate,
    UINavigationControllerDelegate {

    let textView: ComposerUITextView
    var presentingViewController: (() -> UIViewController?)?

    private weak var store: RemoteTaskStore?
    private weak var controller: NativeComposerController?
    private weak var editingState: ComposerEditingState?
    private weak var bridge: ComposerHostBridge?
    private weak var earphone: EarphoneCaptureRuntime?
    private var prompt: String
    private var inputID: String
    private var sendID: String
    private var onSend: () -> Void

    // Fallback mode for standalone SwiftUI tests/previews without a RemoteTaskStore.
    private var fallbackExternalText: String = ""
    private var fallbackExternalRevision: UInt64 = 0
    private var readFallbackText: (() -> String)?
    private var onFallbackCommitText: ((String) -> Void)?
    private var directVoiceInputEnabled: Bool = true
    private var directDictate: (@Sendable ([Float]) async throws -> String)?
    private var directStopPlayback: () async -> Void = {}
    private var directOnCompose: () -> Void = {}
    private var directOnPreviewAttachment: ((AgentAttachment) -> Void)?
    private var directOnError: ((String) -> Void)?
    private var directFocusToken: UInt64 = 0

    // Pure UIKit subviews
    private let pillView = UIView()
    private let rootStack = UIStackView()
    private let attachmentScrollView = UIScrollView()
    private let attachmentStack = UIStackView()
    private var attachmentScrollHeightConstraint: NSLayoutConstraint!
    private let importingLabel = UILabel()
    private let inputRowView = UIView()
    private let attachButton = UIButton(type: .system)
    private let attachCircleView = UIView()
    private let attachIconView = UIImageView()
    private let micButton = UIButton(type: .system)
    private let sendButton = UIButton(type: .system)
    private let sendCircleView = UIView()
    private let sendIconView = UIImageView()
    private let voiceContainerView = UIView()
    private(set) var voiceHostController: UIHostingController<AnyView>?
    private let voiceFailureStack = UIStackView()
    private let voiceFailureLabel = UILabel()
    private let voiceSettingsButton = UIButton(type: .system)

    private var textViewHeightConstraint: NSLayoutConstraint!
    private var textViewLeadingToAttach: NSLayoutConstraint!
    private var textViewLeadingToRow: NSLayoutConstraint!

    // Draft / IME / observation state
    let voice: ChatVoiceInput
    private var lastSyncedText: String = ""
    private var lastStoreID: ObjectIdentifier?
    private var lastObservedExternalRevision: UInt64 = 0
    private var lastObservedFocusToken: UInt64 = 0
    private var lastObservedAttachmentSignature: [UUID] = []
    private var lastMeasuredTextWidth: CGFloat = 0
    private var lastHasStoreForAttachmentButton: Bool?
    private var showsLiveVoice = false
    private var lastTrailingButtonEnabled: Bool?
    private var hasConfiguredVoiceAudioHooks = false
    private weak var lastHookedEarphone: EarphoneCaptureRuntime?
    private var lastLoggedCharLen: Int = 0
    private var isImportingAttachments = false
    private var cameraRequest: Task<Void, Never>?
    private var cameraRequestID: UUID?
    private var wasMarkedTextActive = false
    private var lastLoggedTextChangeAt: ContinuousClock.Instant?
    private var observationGeneration: UInt64 = 0
    private var pendingObservationGeneration: UInt64?
    nonisolated(unsafe) private var backgroundObserver: NSObjectProtocol?

    init(
        store: RemoteTaskStore?,
        controller: NativeComposerController,
        editingState: ComposerEditingState? = nil,
        bridge: ComposerHostBridge? = nil,
        earphone: EarphoneCaptureRuntime? = nil,
        voice: ChatVoiceInput = ChatVoiceInput(),
        prompt: String = String(localized: "发消息给 MoMo"),
        inputID: String = "remote.input",
        sendID: String = "remote.send",
        initialFallbackText: String = "",
        readFallbackText: (() -> String)? = nil,
        onFallbackCommitText: ((String) -> Void)? = nil,
        onSend: @escaping () -> Void = {}
    ) {
        self.store = store
        self.controller = controller
        self.editingState = editingState
        self.bridge = bridge
        self.earphone = earphone
        self.voice = voice
        self.prompt = prompt
        self.inputID = inputID
        self.sendID = sendID
        self.fallbackExternalText = initialFallbackText
        self.readFallbackText = readFallbackText
        self.onFallbackCommitText = onFallbackCommitText
        self.onSend = onSend
        self.textView = ComposerUITextView()
        super.init(frame: .zero)

        configureHierarchy()
        configureVoiceAudioHooks()
        applyInitialTextAndState()
        installBackgroundObserver()
        controller.editingState = editingState
        controller.attach(textView)
        startObserving()
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    deinit {
        if let backgroundObserver {
            NotificationCenter.default.removeObserver(backgroundObserver)
        }
    }

    override func willMove(toWindow newWindow: UIWindow?) {
        super.willMove(toWindow: newWindow)
        if newWindow == nil {
            stopObserving()
            cancelTransientInputs()
        }
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        if window != nil {
            controller?.attach(textView)
            startObserving()
            syncFromObservedSources()
        }
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        let width = textView.bounds.width
        if width > 1, abs(width - lastMeasuredTextWidth) > 0.5 {
            lastMeasuredTextWidth = width
            updateTextViewHeightIfNeeded(forWidth: width)
        }
    }

    override var intrinsicContentSize: CGSize {
        CGSize(width: UIView.noIntrinsicMetric, height: UIView.noIntrinsicMetric)
    }

    func cancelTransientInputs() {
        cameraRequest?.cancel()
        cameraRequest = nil
        cameraRequestID = nil
        voice.cancel()
        syncObservedControls()
    }

    func updateConfiguration(
        store: RemoteTaskStore?,
        controller: NativeComposerController,
        editingState: ComposerEditingState? = nil,
        bridge: ComposerHostBridge? = nil,
        earphone: EarphoneCaptureRuntime? = nil,
        prompt: String = String(localized: "发消息给 MoMo"),
        inputID: String = "remote.input",
        sendID: String = "remote.send",
        directFocusToken: UInt64 = 0,
        directVoiceInputEnabled: Bool = true,
        directDictate: (@Sendable ([Float]) async throws -> String)? = nil,
        directStopPlayback: @escaping () async -> Void = {},
        directOnCompose: @escaping () -> Void = {},
        directOnPreviewAttachment: ((AgentAttachment) -> Void)? = nil,
        directOnError: ((String) -> Void)? = nil,
        fallbackText: String? = nil,
        readFallbackText: (() -> String)? = nil,
        onFallbackCommitText: ((String) -> Void)? = nil,
        onSend: @escaping () -> Void
    ) {
        let previousStore = self.store
        let previousStoreID = lastStoreID
        let nextStoreID = store.map(ObjectIdentifier.init)
        let storeChanged = (previousStore !== store) || (previousStoreID != nextStoreID)

        let previousBridge = self.bridge
        let bridgeChanged = previousBridge !== bridge
        let previousController = self.controller
        self.store = store
        self.controller = controller
        self.editingState = editingState
        self.bridge = bridge
        self.earphone = earphone
        self.prompt = prompt
        self.inputID = inputID
        self.sendID = sendID
        self.directVoiceInputEnabled = directVoiceInputEnabled
        self.directDictate = directDictate
        self.directStopPlayback = directStopPlayback
        self.directOnCompose = directOnCompose
        self.directOnPreviewAttachment = directOnPreviewAttachment
        self.directOnError = directOnError
        if let readFallbackText {
            self.readFallbackText = readFallbackText
        }
        if let onFallbackCommitText {
            self.onFallbackCommitText = onFallbackCommitText
        }
        self.onSend = onSend

        configureVoiceAudioHooks()
        controller.editingState = editingState
        if previousController !== controller {
            previousController?.detach(textView)
            controller.attach(textView)
        }

        if textView.accessibilityIdentifier != inputID {
            textView.accessibilityIdentifier = inputID
        }
        if textView.placeholderLabel.text != prompt {
            textView.placeholderLabel.text = prompt
            textView.accessibilityLabel = prompt
        }
        updateAttachmentButtonVisibility()

        if storeChanged {
            voice.cancel()
            lastStoreID = nextStoreID
            lastObservedExternalRevision = store?.draftExternalRevision ?? fallbackExternalRevision
            handleStoreScopeTransition(to: store)
        } else if store == nil, let fallbackText, fallbackText != fallbackExternalText {
            fallbackExternalText = fallbackText
            if textView.markedTextRange == nil, textView.text != fallbackText {
                applyExternalText(fallbackText)
            }
        }

        if bridgeChanged {
            lastObservedFocusToken = bridge?.focusRequestToken ?? directFocusToken
        }

        if bridge == nil, directFocusToken != self.directFocusToken {
            self.directFocusToken = directFocusToken
            if directFocusToken > 0 {
                controller.focus(moveCaretToEnd: true)
            }
        }

        if storeChanged || bridgeChanged {
            startObserving()
            syncFromObservedSources()
        } else {
            syncObservedControls()
        }
    }

    /// Commits any in-flight IME marked text, syncs to backing store, and optionally blurs.
    @discardableResult
    func flushComposerDraft(blur: Bool) -> String {
        let committed = controller?.commitPendingText() ?? {
            if textView.markedTextRange != nil { textView.unmarkText() }
            textView.updatePlaceholderVisibility()
            return textView.text ?? ""
        }()
        lastSyncedText = committed
        if let store {
            if store.draft != committed {
                store.setDraft(committed, fromUserTyping: true)
            }
        } else if fallbackExternalText != committed {
            fallbackExternalText = committed
            onFallbackCommitText?(committed)
        }
        if blur {
            controller?.blur()
        }
        updateSendButtonState()
        return committed
    }

    // MARK: - View Hierarchy & Styling

    private func configureHierarchy() {
        backgroundColor = .clear
        pillView.translatesAutoresizingMaskIntoConstraints = false
        pillView.layer.cornerRadius = 26
        pillView.layer.cornerCurve = .continuous
        addSubview(pillView)

        rootStack.translatesAutoresizingMaskIntoConstraints = false
        rootStack.axis = .vertical
        rootStack.alignment = .fill
        rootStack.spacing = 4
        pillView.addSubview(rootStack)

        NSLayoutConstraint.activate([
            pillView.topAnchor.constraint(equalTo: topAnchor),
            pillView.leadingAnchor.constraint(equalTo: leadingAnchor),
            pillView.trailingAnchor.constraint(equalTo: trailingAnchor),
            pillView.bottomAnchor.constraint(equalTo: bottomAnchor),

            rootStack.topAnchor.constraint(equalTo: pillView.topAnchor, constant: 4),
            rootStack.leadingAnchor.constraint(equalTo: pillView.leadingAnchor, constant: 4),
            rootStack.trailingAnchor.constraint(equalTo: pillView.trailingAnchor, constant: -4),
            rootStack.bottomAnchor.constraint(equalTo: pillView.bottomAnchor, constant: -4),
        ])

        // 1. Pure UIKit horizontal attachment strip
        attachmentScrollView.translatesAutoresizingMaskIntoConstraints = false
        attachmentScrollView.showsHorizontalScrollIndicator = false
        attachmentScrollView.showsVerticalScrollIndicator = false
        attachmentScrollView.alwaysBounceHorizontal = false
        attachmentScrollView.backgroundColor = .clear
        attachmentScrollView.isHidden = true
        attachmentScrollHeightConstraint = attachmentScrollView.heightAnchor.constraint(equalToConstant: 120)
        attachmentScrollHeightConstraint.priority = UILayoutPriority(999)
        attachmentScrollHeightConstraint.isActive = true

        attachmentStack.translatesAutoresizingMaskIntoConstraints = false
        attachmentStack.axis = .horizontal
        attachmentStack.alignment = .center
        attachmentStack.spacing = 14
        attachmentStack.isLayoutMarginsRelativeArrangement = true
        attachmentStack.layoutMargins = UIEdgeInsets(top: 14, left: 12, bottom: 10, right: 16)
        attachmentScrollView.addSubview(attachmentStack)
        let attachmentStackHeight = attachmentStack.heightAnchor.constraint(equalTo: attachmentScrollView.frameLayoutGuide.heightAnchor)
        attachmentStackHeight.priority = UILayoutPriority(999)
        NSLayoutConstraint.activate([
            attachmentStack.topAnchor.constraint(equalTo: attachmentScrollView.contentLayoutGuide.topAnchor),
            attachmentStack.bottomAnchor.constraint(equalTo: attachmentScrollView.contentLayoutGuide.bottomAnchor),
            attachmentStack.leadingAnchor.constraint(equalTo: attachmentScrollView.contentLayoutGuide.leadingAnchor),
            attachmentStack.trailingAnchor.constraint(equalTo: attachmentScrollView.contentLayoutGuide.trailingAnchor),
            attachmentStackHeight,
        ])
        rootStack.addArrangedSubview(attachmentScrollView)

        // 2. Importing indicator label
        importingLabel.translatesAutoresizingMaskIntoConstraints = false
        importingLabel.text = String(localized: "正在读取附件…")
        importingLabel.font = Self.resolvedCaptionFont()
        importingLabel.adjustsFontForContentSizeCategory = true
        importingLabel.textAlignment = .center
        importingLabel.isHidden = true
        rootStack.addArrangedSubview(importingLabel)

        // 3. Main input row: [+] [ComposerUITextView] [mic] [send]
        inputRowView.translatesAutoresizingMaskIntoConstraints = false
        inputRowView.backgroundColor = .clear
        rootStack.addArrangedSubview(inputRowView)

        configureAttachButton()
        configureTextView()
        configureMicButton()
        configureSendButton()

        inputRowView.addSubview(attachButton)
        inputRowView.addSubview(textView)
        inputRowView.addSubview(micButton)
        inputRowView.addSubview(sendButton)

        textViewHeightConstraint = textView.heightAnchor.constraint(equalToConstant: textView.minBoxHeight)
        textViewHeightConstraint.priority = UILayoutPriority(999)
        textViewLeadingToAttach = textView.leadingAnchor.constraint(equalTo: attachButton.trailingAnchor, constant: 6)
        textViewLeadingToRow = textView.leadingAnchor.constraint(equalTo: inputRowView.leadingAnchor)
        let inputRowMinHeight = inputRowView.heightAnchor.constraint(greaterThanOrEqualToConstant: 44)
        inputRowMinHeight.priority = UILayoutPriority(999)

        NSLayoutConstraint.activate([
            attachButton.leadingAnchor.constraint(equalTo: inputRowView.leadingAnchor),
            attachButton.bottomAnchor.constraint(equalTo: inputRowView.bottomAnchor),
            attachButton.widthAnchor.constraint(equalToConstant: 44),
            attachButton.heightAnchor.constraint(equalToConstant: 44),

            textView.topAnchor.constraint(equalTo: inputRowView.topAnchor),
            textView.bottomAnchor.constraint(equalTo: inputRowView.bottomAnchor),
            textView.trailingAnchor.constraint(equalTo: micButton.leadingAnchor, constant: -6),
            textViewHeightConstraint,

            micButton.bottomAnchor.constraint(equalTo: inputRowView.bottomAnchor),
            micButton.trailingAnchor.constraint(equalTo: sendButton.leadingAnchor, constant: -6),
            micButton.widthAnchor.constraint(equalToConstant: 44),
            micButton.heightAnchor.constraint(equalToConstant: 44),

            sendButton.trailingAnchor.constraint(equalTo: inputRowView.trailingAnchor),
            sendButton.bottomAnchor.constraint(equalTo: inputRowView.bottomAnchor),
            sendButton.widthAnchor.constraint(equalToConstant: 44),
            sendButton.heightAnchor.constraint(equalToConstant: 44),

            inputRowMinHeight,
        ])
        updateAttachmentButtonVisibility()

        // 4. Voice overlay container (empty & hidden unless voice.isActive)
        voiceContainerView.translatesAutoresizingMaskIntoConstraints = false
        voiceContainerView.backgroundColor = .clear
        let voiceMinHeight = voiceContainerView.heightAnchor.constraint(greaterThanOrEqualToConstant: 88)
        voiceMinHeight.priority = UILayoutPriority(999)
        voiceMinHeight.isActive = true
        voiceContainerView.isHidden = true
        rootStack.addArrangedSubview(voiceContainerView)

        // 5. Voice failure banner
        voiceFailureStack.translatesAutoresizingMaskIntoConstraints = false
        voiceFailureStack.axis = .horizontal
        voiceFailureStack.alignment = .top
        voiceFailureStack.spacing = 8
        voiceFailureStack.isLayoutMarginsRelativeArrangement = true
        voiceFailureStack.layoutMargins = UIEdgeInsets(top: 0, left: 12, bottom: 8, right: 12)
        voiceFailureStack.isHidden = true
        voiceFailureStack.accessibilityIdentifier = "assistant.voice.failure"

        voiceFailureLabel.font = Self.resolvedCaptionFont()
        voiceFailureLabel.adjustsFontForContentSizeCategory = true
        voiceFailureLabel.numberOfLines = 0
        voiceFailureLabel.setContentHuggingPriority(.defaultLow, for: .horizontal)

        applyVoiceSettingsButtonConfiguration()
        voiceSettingsButton.setContentCompressionResistancePriority(.required, for: .horizontal)
        voiceSettingsButton.addAction(UIAction { _ in
            if let url = URL(string: UIApplication.openSettingsURLString) {
                UIApplication.shared.open(url)
            }
        }, for: .touchUpInside)
        voiceSettingsButton.isHidden = true

        voiceFailureStack.addArrangedSubview(voiceFailureLabel)
        voiceFailureStack.addArrangedSubview(voiceSettingsButton)
        rootStack.addArrangedSubview(voiceFailureStack)

        applyPalette()
        registerForTraitChanges([UITraitUserInterfaceStyle.self, UITraitPreferredContentSizeCategory.self]) { (self: NativeChatComposerBarView, _) in
            self.applyPalette()
            self.applyDynamicTypeMetrics()
            self.rebuildAttachmentStrip(attachments: self.store?.draftAttachments ?? [])
        }
    }

    private static func resolvedCaptionFont() -> UIFont {
        UIFontMetrics(forTextStyle: .caption1).scaledFont(for: .systemFont(ofSize: PhoneTextStyle.caption.size))
    }

    private func applyVoiceSettingsButtonConfiguration() {
        let captionFont = Self.resolvedCaptionFont()
        var settingsConfig = UIButton.Configuration.plain()
        settingsConfig.contentInsets = .zero
        settingsConfig.title = String(localized: "打开设置")
        settingsConfig.titleTextAttributesTransformer = UIConfigurationTextAttributesTransformer { incoming in
            var updated = incoming
            updated.font = captionFont
            return updated
        }
        voiceSettingsButton.configuration = settingsConfig
    }

    private func applyDynamicTypeMetrics() {
        let captionFont = Self.resolvedCaptionFont()
        importingLabel.font = captionFont
        voiceFailureLabel.font = captionFont
        applyVoiceSettingsButtonConfiguration()
        lastMeasuredTextWidth = 0
        updateTextViewHeightIfNeeded()
        invalidateIntrinsicContentSize()
    }

    private func configureAttachButton() {
        attachButton.translatesAutoresizingMaskIntoConstraints = false
        attachButton.showsMenuAsPrimaryAction = true
        attachButton.menu = buildAttachmentMenu()
        attachButton.accessibilityLabel = String(localized: "拍照或添加照片和文件")
        attachButton.accessibilityIdentifier = "assistant.attachments"

        attachCircleView.translatesAutoresizingMaskIntoConstraints = false
        attachCircleView.isUserInteractionEnabled = false
        attachCircleView.layer.cornerRadius = 16
        attachCircleView.layer.cornerCurve = .continuous
        attachButton.addSubview(attachCircleView)

        attachIconView.image = UIImage(systemName: "plus", withConfiguration: UIImage.SymbolConfiguration(pointSize: 18, weight: .medium))
        attachIconView.translatesAutoresizingMaskIntoConstraints = false
        attachIconView.isUserInteractionEnabled = false
        attachCircleView.addSubview(attachIconView)

        NSLayoutConstraint.activate([
            attachCircleView.centerXAnchor.constraint(equalTo: attachButton.centerXAnchor),
            attachCircleView.centerYAnchor.constraint(equalTo: attachButton.centerYAnchor),
            attachCircleView.widthAnchor.constraint(equalToConstant: 32),
            attachCircleView.heightAnchor.constraint(equalToConstant: 32),
            attachIconView.centerXAnchor.constraint(equalTo: attachCircleView.centerXAnchor),
            attachIconView.centerYAnchor.constraint(equalTo: attachCircleView.centerYAnchor),
        ])
    }

    private func buildAttachmentMenu() -> UIMenu {
        let cameraAction = UIAction(title: String(localized: "拍照"), image: UIImage(systemName: "camera")) { [weak self] _ in
            self?.openCamera()
        }
        cameraAction.accessibilityIdentifier = "assistant.attachments.camera"
        let photosAction = UIAction(title: String(localized: "照片图库"), image: UIImage(systemName: "photo.on.rectangle")) { [weak self] _ in
            self?.openPhotoLibrary()
        }
        let filesAction = UIAction(title: String(localized: "选择文件"), image: UIImage(systemName: "doc")) { [weak self] _ in
            self?.openDocumentPicker()
        }
        return UIMenu(children: [cameraAction, photosAction, filesAction])
    }

    private func configureTextView() {
        textView.translatesAutoresizingMaskIntoConstraints = false
        textView.accessibilityIdentifier = inputID
        textView.accessibilityLabel = prompt
        textView.placeholderLabel.text = prompt
        textView.delegate = self
    }

    private func configureMicButton() {
        micButton.translatesAutoresizingMaskIntoConstraints = false
        let config = UIImage.SymbolConfiguration(pointSize: 20, weight: .regular)
        micButton.setImage(UIImage(systemName: "mic", withConfiguration: config), for: .normal)
        micButton.accessibilityLabel = String(localized: "语音输入")
        micButton.accessibilityIdentifier = "assistant.voice.start"
        micButton.addAction(UIAction { [weak self] _ in
            self?.startVoiceInput()
        }, for: .touchUpInside)
    }

    private func configureSendButton() {
        sendButton.translatesAutoresizingMaskIntoConstraints = false
        sendButton.accessibilityLabel = String(localized: "发送给 MoMo")
        sendButton.accessibilityIdentifier = sendID
        sendButton.addAction(UIAction { [weak self] _ in
            guard let self else { return }
            if self.showsLiveVoice {
                let committed = self.flushComposerDraft(blur: true)
                guard !Self.hasContent(committed), self.showsLiveVoice, self.sendButton.isEnabled else { return }
                self.bridge?.openLiveVoice?()
            } else {
                self.handleSendTap()
            }
        }, for: .touchUpInside)

        sendCircleView.translatesAutoresizingMaskIntoConstraints = false
        sendCircleView.isUserInteractionEnabled = false
        sendCircleView.layer.cornerRadius = 16
        sendCircleView.layer.cornerCurve = .continuous
        sendButton.addSubview(sendCircleView)

        sendIconView.translatesAutoresizingMaskIntoConstraints = false
        sendIconView.isUserInteractionEnabled = false
        sendIconView.image = UIImage(systemName: "arrow.up", withConfiguration: UIImage.SymbolConfiguration(pointSize: 16, weight: .semibold))
        sendCircleView.addSubview(sendIconView)

        NSLayoutConstraint.activate([
            sendCircleView.centerXAnchor.constraint(equalTo: sendButton.centerXAnchor),
            sendCircleView.centerYAnchor.constraint(equalTo: sendButton.centerYAnchor),
            sendCircleView.widthAnchor.constraint(equalToConstant: 32),
            sendCircleView.heightAnchor.constraint(equalToConstant: 32),
            sendIconView.centerXAnchor.constraint(equalTo: sendCircleView.centerXAnchor),
            sendIconView.centerYAnchor.constraint(equalTo: sendCircleView.centerYAnchor),
        ])
    }

    private func updateAttachmentButtonVisibility() {
        let hasStore = store != nil
        guard lastHasStoreForAttachmentButton != hasStore else { return }
        lastHasStoreForAttachmentButton = hasStore
        attachButton.isHidden = !hasStore
        textViewLeadingToAttach.isActive = hasStore
        textViewLeadingToRow.isActive = !hasStore
        textView.leadingInset = hasStore ? 4 : 16
    }

    private func applyPalette() {
        lastTrailingButtonEnabled = nil
        let ink = UIColor(named: "PhoneInk") ?? .label
        let muted = UIColor(named: "PhoneMuted") ?? .secondaryLabel
        let surface = UIColor(named: "PhoneSurface") ?? .secondarySystemBackground
        pillView.backgroundColor = surface
        tintColor = ink
        attachButton.tintColor = ink
        attachIconView.tintColor = ink
        attachCircleView.backgroundColor = ink.withAlphaComponent(0.06)
        micButton.tintColor = ink
        importingLabel.textColor = muted
        voiceFailureLabel.textColor = muted
        voiceSettingsButton.tintColor = ink
        textView.textColor = ink
        textView.tintColor = ink
        textView.placeholderLabel.textColor = muted.withAlphaComponent(0.75)
        updateSendButtonState()
    }

    private func configureVoiceAudioHooks() {
        if hasConfiguredVoiceAudioHooks, lastHookedEarphone === earphone { return }
        hasConfiguredVoiceAudioHooks = true
        lastHookedEarphone = earphone
        let earphone = self.earphone
        voice.sessionWillActivate = { await earphone?.yieldAudioSession() }
        voice.sessionDidDeactivate = { earphone?.reclaimAudioSession() }
    }

    private func installBackgroundObserver() {
        backgroundObserver = NotificationCenter.default.addObserver(
            forName: UIApplication.didEnterBackgroundNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.voice.cancel()
                self?.syncObservedControls()
            }
        }
    }

    // MARK: - Initial Sync & Observation

    private func applyInitialTextAndState() {
        let initial = store?.draft ?? fallbackExternalText
        lastStoreID = store.map(ObjectIdentifier.init)
        lastObservedExternalRevision = store?.draftExternalRevision ?? fallbackExternalRevision
        lastObservedFocusToken = bridge?.focusRequestToken ?? directFocusToken
        textView.text = initial
        lastSyncedText = initial
        textView.updatePlaceholderVisibility()
        syncObservedControls()
        updateSendButtonState()
    }

    private func startObserving() {
        observationGeneration &+= 1
        pendingObservationGeneration = nil
        let gen = observationGeneration
        registerObservationPass(generation: gen)
    }

    private func stopObserving() {
        observationGeneration &+= 1
        pendingObservationGeneration = nil
    }

    private func registerObservationPass(generation: UInt64) {
        guard generation == observationGeneration else { return }
        withObservationTracking {
            _ = store?.draftExternalRevision
            _ = store?.draftAttachments
            _ = bridge?.focusRequestToken
            _ = bridge?.voiceInputEnabled
            _ = voice.isActive
            _ = voice.failure
            _ = voice.permissionDenied
        } onChange: { [weak self] in
            DispatchQueue.main.async { [weak self] in
                MainActor.assumeIsolated {
                    guard let self, self.observationGeneration == generation else { return }
                    self.scheduleObservedSync(generation: generation)
                }
            }
        }
    }

    private func scheduleObservedSync(generation: UInt64) {
        guard pendingObservationGeneration != generation else { return }
        pendingObservationGeneration = generation
        DispatchQueue.main.async { [weak self] in
            guard let self, self.observationGeneration == generation else { return }
            self.pendingObservationGeneration = nil
            self.syncFromObservedSources()
            self.registerObservationPass(generation: generation)
        }
    }

    private func syncFromObservedSources() {
        if let store {
            let rev = store.draftExternalRevision
            if rev != lastObservedExternalRevision {
                lastObservedExternalRevision = rev
                let external = store.draft
                // Preserve active Chinese Pinyin composition if an external revision fired without
                // changing the committed draft text (e.g. attaching a recording reference mid-syllable,
                // even when starting from an empty draft).
                if textView.markedTextRange != nil, external == lastSyncedText {
                    // Keep active marked text intact.
                } else if textView.text != external {
                    applyExternalText(external)
                }
            }
        }

        if let bridge {
            let token = bridge.focusRequestToken
            if token != lastObservedFocusToken {
                lastObservedFocusToken = token
                if token > 0 {
                    controller?.focus(moveCaretToEnd: true)
                }
            }
        }

        syncObservedControls()
    }

    private func handleStoreScopeTransition(to newStore: RemoteTaskStore?) {
        let external = newStore?.draft ?? fallbackExternalText
        let current = textView.text ?? ""
        if current.isEmpty && !external.isEmpty {
            applyExternalText(external)
        } else if !current.isEmpty {
            if textView.markedTextRange == nil {
                lastSyncedText = current
                if current != external {
                    newStore?.setDraft(current, fromUserTyping: true)
                }
            } else {
                // Keep lastSyncedText aligned with the replacement store's committed draft while
                // Chinese IME composition is uncommitted so ending editing commits cleanly.
                lastSyncedText = external
            }
        }
        rebuildAttachmentStrip(attachments: newStore?.draftAttachments ?? [])
        updateSendButtonState()
    }

    private func applyExternalText(_ external: String) {
        if textView.markedTextRange != nil {
            textView.unmarkText()
        }
        wasMarkedTextActive = false
        textView.text = external
        lastSyncedText = external
        textView.updatePlaceholderVisibility()
        if external.isEmpty, textView.contentOffset != .zero {
            textView.setContentOffset(.zero, animated: false)
        }
        lastMeasuredTextWidth = 0
        updateTextViewHeightIfNeeded()
        updateSendButtonState()
    }

    private func syncObservedControls() {
        let attachments = store?.draftAttachments ?? []
        let signature = attachments.map(\.id)
        if signature != lastObservedAttachmentSignature {
            lastObservedAttachmentSignature = signature
            rebuildAttachmentStrip(attachments: attachments)
        }
        let wasImportingHidden = importingLabel.isHidden
        importingLabel.isHidden = !isImportingAttachments
        if wasImportingHidden != importingLabel.isHidden {
            invalidateIntrinsicContentSize()
        }

        let voiceEnabled = bridge?.voiceInputEnabled ?? directVoiceInputEnabled
        if !voiceEnabled, voice.isActive {
            voice.cancel()
        }
        micButton.isEnabled = voiceEnabled && !isImportingAttachments && cameraRequest == nil

        let atAttachmentLimit = attachments.count >= AgentAttachment.maxAttachmentCount
        attachButton.isEnabled = !isImportingAttachments && cameraRequest == nil && !atAttachmentLimit
        attachCircleView.alpha = attachButton.isEnabled ? 1.0 : 0.45

        syncVoiceOverlay()
        syncVoiceFailureBanner()
        updateSendButtonState()
    }

    private func syncVoiceOverlay() {
        let wasVoiceHidden = voiceContainerView.isHidden
        if voice.isActive {
            inputRowView.isHidden = true
            voiceContainerView.isHidden = false
            if voiceHostController == nil {
                let host = UIHostingController(rootView: AnyView(ChatVoiceInputView(voice: voice).buttonStyle(.plain)))
                host.safeAreaRegions = []
                host.view.backgroundColor = .clear
                host.view.translatesAutoresizingMaskIntoConstraints = false
                if let parent = resolveOwningViewController() {
                    parent.addChild(host)
                    voiceContainerView.addSubview(host.view)
                    host.didMove(toParent: parent)
                } else {
                    voiceContainerView.addSubview(host.view)
                }
                NSLayoutConstraint.activate([
                    host.view.topAnchor.constraint(equalTo: voiceContainerView.topAnchor),
                    host.view.leadingAnchor.constraint(equalTo: voiceContainerView.leadingAnchor),
                    host.view.trailingAnchor.constraint(equalTo: voiceContainerView.trailingAnchor),
                    host.view.bottomAnchor.constraint(equalTo: voiceContainerView.bottomAnchor),
                ])
                voiceHostController = host
            }
        } else {
            if let host = voiceHostController {
                host.willMove(toParent: nil)
                host.view.removeFromSuperview()
                host.removeFromParent()
                voiceHostController = nil
            }
            voiceContainerView.isHidden = true
            inputRowView.isHidden = false
        }
        if wasVoiceHidden != voiceContainerView.isHidden {
            invalidateIntrinsicContentSize()
        }
    }

    private func syncVoiceFailureBanner() {
        let wasHidden = voiceFailureStack.isHidden
        if let failure = voice.failure {
            voiceFailureLabel.text = failure
            voiceSettingsButton.isHidden = !voice.permissionDenied
            voiceFailureStack.isHidden = false
        } else {
            voiceFailureStack.isHidden = true
        }
        if wasHidden != voiceFailureStack.isHidden {
            invalidateIntrinsicContentSize()
        }
    }

    private func hasNonWhitespaceText() -> Bool {
        if let marked = textView.markedTextRange,
           let composing = textView.text(in: marked),
           Self.hasContent(composing) {
            return true
        }
        return Self.hasContent(textView.text ?? "")
    }

    private static func hasContent(_ text: String) -> Bool {
        text.unicodeScalars.contains { !CharacterSet.whitespacesAndNewlines.contains($0) }
    }

    private func updateSendButtonState() {
        let hasText = hasNonWhitespaceText()
        let hasAttachments = !(store?.draftAttachments.isEmpty ?? true)
        let callMode = !hasText && !hasAttachments && !isImportingAttachments && !voice.isActive
            && bridge?.openLiveVoice != nil
        let canSend = (hasText || hasAttachments) && !isImportingAttachments && !voice.isActive
        let enabled = callMode ? (bridge?.voiceInputEnabled == true && cameraRequest == nil) : canSend
        let identifier = callMode ? "assistant.liveVoice.open" : sendID
        guard showsLiveVoice != callMode || lastTrailingButtonEnabled != enabled
                || sendButton.accessibilityIdentifier != identifier else { return }
        showsLiveVoice = callMode
        lastTrailingButtonEnabled = enabled
        sendButton.isEnabled = enabled
        sendButton.accessibilityIdentifier = identifier
        sendButton.accessibilityLabel = callMode ? String(localized: "实时语音") : String(localized: "发送给 MoMo")
        let icon = callMode ? "waveform" : "arrow.up"
        sendIconView.image = UIImage(systemName: icon, withConfiguration: UIImage.SymbolConfiguration(pointSize: 16, weight: .semibold))

        let ink = UIColor(named: "PhoneInk") ?? .label
        let canvas = UIColor(named: "PhoneBackground") ?? .systemBackground
        let muted = UIColor(named: "PhoneMuted") ?? .secondaryLabel
        sendCircleView.backgroundColor = ink.withAlphaComponent(enabled ? 1.0 : 0.12)
        sendIconView.tintColor = enabled ? canvas : muted
    }

    func prepareHeightForContainerWidth(_ containerWidth: CGFloat) {
        guard containerWidth > 1 else { return }
        let pillPadding: CGFloat = 8
        let trailingControls: CGFloat = 44 + 6 + 44 + 6
        let leadingControls: CGFloat = store != nil ? (44 + 6) : 0
        let textWidth = max(1, containerWidth - pillPadding - leadingControls - trailingControls)
        updateTextViewHeightIfNeeded(forWidth: textWidth)
    }

    private func updateTextViewHeightIfNeeded(forWidth explicitWidth: CGFloat? = nil) {
        let width = explicitWidth ?? textView.bounds.width
        guard width > 1 else { return }
        let clamped = textView.fittedBoxHeight(forWidth: width)
        textView.targetBoxHeight = clamped
        guard abs(textViewHeightConstraint.constant - clamped) > 0.5 else { return }
        textViewHeightConstraint.constant = clamped
        textView.invalidateIntrinsicContentSize()
        invalidateIntrinsicContentSize()
        setNeedsLayout()
        superview?.setNeedsLayout()
    }

    // MARK: - UITextViewDelegate (Strict markedTextRange Isolation)

    func textViewDidBeginEditing(_ textView: UITextView) {
        controller?.handleFocusChange(true) { [weak self] in
            guard let self else { return }
            if let bridge = self.bridge {
                bridge.onCompose()
            } else {
                self.directOnCompose()
            }
        }
    }

    func textViewDidEndEditing(_ textView: UITextView) {
        if textView.markedTextRange != nil {
            textView.unmarkText()
        }
        wasMarkedTextActive = false
        let current = textView.text ?? ""
        if current != lastSyncedText {
            lastSyncedText = current
            commitDraftToBackingStore(current)
        }
        self.textView.updatePlaceholderVisibility()
        updateSendButtonState()
        controller?.handleFocusChange(false, onCompose: {})
        bridge?.onEndEditing()
    }

    func textViewDidChange(_ textView: UITextView) {
        self.textView.updatePlaceholderVisibility()

        let isMarked = textView.markedTextRange != nil
        let charLen = textView.textStorage.length
        if isMarked && !wasMarkedTextActive {
            KeyboardDiagnosticsLog.record("markedBegin", details: "len=\(charLen)")
        } else if !isMarked && wasMarkedTextActive {
            KeyboardDiagnosticsLog.record("markedCommit", details: "len=\(charLen)")
        } else {
            let now = ContinuousClock.now
            let jumped = abs(charLen - lastLoggedCharLen) >= 4
            let shouldLog = charLen == 0
                || jumped
                || lastLoggedTextChangeAt == nil
                || lastLoggedTextChangeAt!.duration(to: now) >= .seconds(1)
            if shouldLog {
                lastLoggedTextChangeAt = now
                lastLoggedCharLen = charLen
                KeyboardDiagnosticsLog.record("textChange", details: "len=\(charLen) marked=\(isMarked)")
            }
        }
        wasMarkedTextActive = isMarked

        // Pure UIKit AutoLayout height & Send button update — zero SwiftUI work and zero setNeedsLayout().
        updateTextViewHeightIfNeeded()
        updateSendButtonState()

        // Golden CJK IME rule: NEVER bridge text or mutate external stores while markedTextRange != nil.
        guard !isMarked else { return }

        let current = textView.text ?? ""
        if current != lastSyncedText {
            lastSyncedText = current
            commitDraftToBackingStore(current)
        }
    }

    private func commitDraftToBackingStore(_ committed: String) {
        if let store {
            store.setDraft(committed, fromUserTyping: true)
        } else {
            fallbackExternalText = committed
            onFallbackCommitText?(committed)
        }
    }

    // MARK: - Actions (Send / Voice / Attachments)

    private func handleSendTap() {
        let finalText = flushComposerDraft(blur: false)
        let finalLen = (finalText as NSString).length
        onSend()
        let liveText = textView.text ?? ""
        let liveLen = (liveText as NSString).length
        var preservedLen = 0
        if let store {
            if store.draft.isEmpty,
               !finalText.isEmpty,
               liveText.hasPrefix(finalText),
               liveText.count > finalText.count {
                // Preserve any trailing characters appended by a 3rd-party IME (e.g. WeType)
                // during send instead of blindly wiping textView.text to "".
                let trailing = String(liveText.dropFirst(finalText.count))
                preservedLen = (trailing as NSString).length
                applyExternalText(trailing)
                commitDraftToBackingStore(trailing)
            } else if store.draft != liveText {
                applyExternalText(store.draft)
            }
            lastObservedExternalRevision = store.draftExternalRevision
        } else {
            let latestFallback = readFallbackText?() ?? fallbackExternalText
            fallbackExternalText = latestFallback
            if latestFallback.isEmpty,
               !finalText.isEmpty,
               liveText.hasPrefix(finalText),
               liveText.count > finalText.count {
                let trailing = String(liveText.dropFirst(finalText.count))
                preservedLen = (trailing as NSString).length
                applyExternalText(trailing)
                commitDraftToBackingStore(trailing)
            } else if latestFallback != liveText {
                applyExternalText(latestFallback)
            }
        }
        lastLoggedCharLen = textView.textStorage.length
        KeyboardDiagnosticsLog.record("send", details: "len=\(finalLen) liveLen=\(liveLen) preserved=\(preservedLen)")
        syncObservedControls()
    }

    private func startVoiceInput() {
        let recognizer: (@Sendable ([Float]) async throws -> String)?
        if let bridge {
            recognizer = bridge.canDictate() ? bridge.dictate : nil
        } else {
            recognizer = directDictate
        }
        guard let recognizer else {
            voice.failure = ChatVoiceFailure.unavailable.localizedDescription
            syncVoiceFailureBanner()
            return
        }
        _ = flushComposerDraft(blur: true)
        if let bridge { bridge.onCompose() } else { directOnCompose() }
        let stopPlayback = bridge?.stopPlayback ?? directStopPlayback
        voice.start(recognize: recognizer, stopPlayback: stopPlayback) { [weak self] result in
            guard let self else { return }
            let current = self.store?.draft ?? self.fallbackExternalText
            let merged = current.isEmpty ? result : current + "\n" + result
            if let store = self.store {
                store.setDraft(merged)
                self.lastObservedExternalRevision = store.draftExternalRevision
            } else {
                self.fallbackExternalText = merged
                self.onFallbackCommitText?(merged)
            }
            self.applyExternalText(merged)
            self.controller?.focus(moveCaretToEnd: true)
        }
        syncObservedControls()
    }

    private func reportError(_ message: String) {
        if let bridge { bridge.onError(message) } else { directOnError?(message) }
    }

    private func previewAttachment(_ attachment: AgentAttachment) {
        if let bridge { bridge.onPreviewAttachment(attachment) } else { directOnPreviewAttachment?(attachment) }
    }

    /// Owning view controller in this view's own responder chain (never walks `.presentedViewController`),
    /// used strictly for UIKit child view-controller containment (`addChild` for `voiceHostController`).
    private func resolveOwningViewController() -> UIViewController? {
        if let provided = presentingViewController?() {
            return provided
        }
        var responder: UIResponder? = next
        while let current = responder {
            if let vc = current as? UIViewController {
                return vc
            }
            responder = current.next
        }
        return nil
    }

    /// Topmost presenter (walks `.presentedViewController`), used strictly for modal pickers & alerts.
    private func resolvePresentingViewController() -> UIViewController? {
        if let owner = resolveOwningViewController() {
            return topMostViewController(from: owner)
        }
        if let root = window?.rootViewController {
            return topMostViewController(from: root)
        }
        return nil
    }

    private func topMostViewController(from root: UIViewController) -> UIViewController {
        var current = root
        while let presented = current.presentedViewController, !presented.isBeingDismissed {
            current = presented
        }
        return current
    }

    private func openCamera() {
        let attachmentsCount = store?.draftAttachments.count ?? 0
        guard cameraRequest == nil, !isImportingAttachments, attachmentsCount < AgentAttachment.maxAttachmentCount else { return }
        _ = flushComposerDraft(blur: true)
        let requestID = UUID()
        cameraRequestID = requestID
        cameraRequest = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.cameraRequestID == requestID {
                    self.cameraRequestID = nil
                    self.cameraRequest = nil
                    self.syncObservedControls()
                }
            }
            self.syncObservedControls()
            let failure = await ChatCameraPicker.authorizationFailure()
            guard !Task.isCancelled, self.cameraRequestID == requestID else { return }
            if let failure {
                self.presentCameraFailureAlert(failure)
                return
            }
            guard let presenter = self.resolvePresentingViewController() else { return }
            let picker = UIImagePickerController()
            picker.sourceType = .camera
            picker.mediaTypes = [UTType.image.identifier]
            picker.cameraCaptureMode = .photo
            picker.allowsEditing = false
            picker.delegate = self
            picker.modalPresentationStyle = .fullScreen
            presenter.present(picker, animated: true)
        }
    }

    private func presentCameraFailureAlert(_ failure: ChatCameraFailure) {
        guard let presenter = resolvePresentingViewController() else { return }
        let alert = UIAlertController(
            title: String(localized: "无法使用相机"),
            message: failure.message,
            preferredStyle: .alert
        )
        if failure == .denied {
            alert.addAction(UIAlertAction(title: String(localized: "打开设置"), style: .default) { _ in
                if let url = URL(string: UIApplication.openSettingsURLString) {
                    UIApplication.shared.open(url)
                }
            })
        }
        alert.addAction(UIAlertAction(title: String(localized: "取消"), style: .cancel))
        presenter.present(alert, animated: true)
    }

    private func openPhotoLibrary() {
        let attachmentsCount = store?.draftAttachments.count ?? 0
        guard !isImportingAttachments, attachmentsCount < AgentAttachment.maxAttachmentCount,
              let presenter = resolvePresentingViewController() else { return }
        _ = flushComposerDraft(blur: true)
        var configuration = PHPickerConfiguration()
        configuration.filter = .images
        configuration.selectionLimit = max(1, AgentAttachment.maxAttachmentCount - attachmentsCount)
        // Deliver native HEIC/JPEG representation directly instead of blocking the Photos
        // extension process on synchronous HEIC -> JPEG transcoding before returning.
        configuration.preferredAssetRepresentationMode = .current
        let picker = PHPickerViewController(configuration: configuration)
        picker.delegate = self
        presenter.present(picker, animated: true)
    }

    private func openDocumentPicker() {
        let attachmentsCount = store?.draftAttachments.count ?? 0
        guard !isImportingAttachments, attachmentsCount < AgentAttachment.maxAttachmentCount,
              let presenter = resolvePresentingViewController() else { return }
        _ = flushComposerDraft(blur: true)
        let picker = UIDocumentPickerViewController(forOpeningContentTypes: ClientAttachmentImporter.allowedTypes, asCopy: false)
        picker.allowsMultipleSelection = true
        picker.delegate = self
        presenter.present(picker, animated: true)
    }

    // MARK: - Picker Delegates

    func imagePickerControllerDidCancel(_ picker: UIImagePickerController) {
        picker.dismiss(animated: true)
    }

    func imagePickerController(_ picker: UIImagePickerController, didFinishPickingMediaWithInfo info: [UIImagePickerController.InfoKey: Any]) {
        picker.dismiss(animated: true)
        guard let image = info[.originalImage] as? UIImage else {
            reportError(ChatAttachmentImportError.unreadable.localizedDescription)
            return
        }
        isImportingAttachments = true
        syncObservedControls()
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                self.isImportingAttachments = false
                self.syncObservedControls()
            }
            do {
                let value = try await Task.detached(priority: .userInitiated) {
                    try ChatAttachmentImporter.cameraImage(image)
                }.value
                try await self.store?.addAttachmentsAsync([value])
            } catch {
                self.reportError(error.localizedDescription)
            }
        }
    }

    func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) {
        guard !urls.isEmpty else { return }
        guard urls.count + (store?.draftAttachments.count ?? 0) <= AgentAttachment.maxAttachmentCount else {
            reportError(String(localized: "一次最多添加 9 个附件。"))
            return
        }
        isImportingAttachments = true
        syncObservedControls()
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                self.isImportingAttachments = false
                self.syncObservedControls()
            }
            do {
                let values = try await Task.detached(priority: .userInitiated) {
                    try urls.map(ClientAttachmentImporter.file)
                }.value
                try await self.store?.addAttachmentsAsync(values)
            } catch {
                self.reportError(error.localizedDescription)
            }
        }
    }

    private struct UncheckedSendableProvider: @unchecked Sendable {
        let provider: NSItemProvider
    }

    private func handlePhotoPickerProviders(_ providers: [NSItemProvider]) {
        guard !providers.isEmpty else { return }
        guard providers.count + (store?.draftAttachments.count ?? 0) <= AgentAttachment.maxAttachmentCount else {
            reportError(String(localized: "一次最多添加 9 个附件。"))
            return
        }
        isImportingAttachments = true
        syncObservedControls()
        let boxed = providers.map(UncheckedSendableProvider.init)
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                self.isImportingAttachments = false
                self.syncObservedControls()
            }
            do {
                // Load and downscale selected photos concurrently off MainActor while preserving
                // user selection order, avoiding serial iCloud/HEIC bottlenecks.
                let indexed = try await withThrowingTaskGroup(of: (Int, AgentAttachment).self) { group in
                    for (index, item) in boxed.enumerated() {
                        group.addTask(priority: .userInitiated) {
                            let attachment = try await Self.loadImageAttachment(from: item.provider)
                            return (index, attachment)
                        }
                    }
                    var results: [(Int, AgentAttachment)] = []
                    results.reserveCapacity(boxed.count)
                    for try await pair in group {
                        results.append(pair)
                    }
                    return results.sorted { $0.0 < $1.0 }.map(\.1)
                }
                try await self.store?.addAttachmentsAsync(indexed)
            } catch {
                self.reportError(error.localizedDescription)
            }
        }
    }

    private nonisolated static func loadImageAttachment(from provider: NSItemProvider) async throws -> AgentAttachment {
        let typeID = provider.registeredTypeIdentifiers.first {
            UTType($0)?.conforms(to: .image) == true
        } ?? UTType.image.identifier
        do {
            return try await loadImageViaFileRepresentation(from: provider, typeID: typeID)
        } catch {
            let data = try await loadImageData(from: provider, typeID: typeID)
            return try ClientAttachmentImporter.image(data)
        }
    }

    private nonisolated static func loadImageViaFileRepresentation(
        from provider: NSItemProvider,
        typeID: String
    ) async throws -> AgentAttachment {
        try await withCheckedThrowingContinuation { continuation in
            _ = provider.loadFileRepresentation(forTypeIdentifier: typeID) { url, error in
                guard let url else {
                    continuation.resume(throwing: error ?? ClientAttachmentImportError.unreadable)
                    return
                }
                // Read the original image bytes and generate a 320px thumbnail before returning from
                // the completion handler (Photos deletes the temporary file on return).
                do {
                    let attachment = try ClientAttachmentImporter.image(at: url, name: provider.suggestedName)
                    continuation.resume(returning: attachment)
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    private nonisolated static func loadImageData(
        from provider: NSItemProvider,
        typeID: String
    ) async throws -> Data {
        try await withCheckedThrowingContinuation { continuation in
            _ = provider.loadDataRepresentation(forTypeIdentifier: typeID) { data, error in
                if let data {
                    continuation.resume(returning: data)
                } else {
                    continuation.resume(throwing: error ?? ClientAttachmentImportError.unreadable)
                }
            }
        }
    }

    // MARK: - Pure UIKit Attachment Strip

    private func rebuildAttachmentStrip(attachments: [AgentAttachment]) {
        for subview in attachmentStack.arrangedSubviews {
            attachmentStack.removeArrangedSubview(subview)
            subview.removeFromSuperview()
        }
        guard !attachments.isEmpty else {
            if !attachmentScrollView.isHidden {
                attachmentScrollView.isHidden = true
                invalidateIntrinsicContentSize()
            }
            return
        }
        attachmentScrollView.isHidden = false
        let allRecording = attachments.allSatisfy { $0.recording != nil }
        attachmentScrollHeightConstraint.constant = allRecording ? 68 : 120
        for item in attachments {
            attachmentStack.addArrangedSubview(makeAttachmentChipView(for: item))
        }
        invalidateIntrinsicContentSize()
    }

    private func makeAttachmentChipView(for item: AgentAttachment) -> UIView {
        let ink = UIColor(named: "PhoneInk") ?? .label
        let muted = UIColor(named: "PhoneMuted") ?? .secondaryLabel
        let surface = UIColor(named: "PhoneSurface") ?? .secondarySystemBackground
        let canvas = UIColor(named: "PhoneBackground") ?? .systemBackground

        let container = AttachmentChipContainerView()
        container.translatesAutoresizingMaskIntoConstraints = false
        container.backgroundColor = .clear
        container.accessibilityIdentifier = "assistant.attachment.\(item.id)"

        if item.recording != nil {
            let pill = UIView()
            pill.translatesAutoresizingMaskIntoConstraints = false
            pill.backgroundColor = surface
            pill.layer.cornerRadius = 12
            pill.layer.cornerCurve = .continuous
            pill.accessibilityIdentifier = "assistant.recording-reference"

            let icon = UIImageView(image: UIImage(systemName: "waveform", withConfiguration: UIImage.SymbolConfiguration(pointSize: 12, weight: .medium)))
            icon.translatesAutoresizingMaskIntoConstraints = false
            icon.tintColor = ink

            let label = UILabel()
            label.translatesAutoresizingMaskIntoConstraints = false
            label.text = item.name
            label.font = .systemFont(ofSize: 12, weight: .medium)
            label.textColor = ink

            pill.addSubview(icon)
            pill.addSubview(label)
            container.addSubview(pill)
            NSLayoutConstraint.activate([
                pill.topAnchor.constraint(equalTo: container.topAnchor),
                pill.bottomAnchor.constraint(equalTo: container.bottomAnchor),
                pill.leadingAnchor.constraint(equalTo: container.leadingAnchor),
                pill.trailingAnchor.constraint(equalTo: container.trailingAnchor),
                pill.heightAnchor.constraint(equalToConstant: 44),
                icon.leadingAnchor.constraint(equalTo: pill.leadingAnchor, constant: 12),
                icon.centerYAnchor.constraint(equalTo: pill.centerYAnchor),
                label.leadingAnchor.constraint(equalTo: icon.trailingAnchor, constant: 6),
                label.trailingAnchor.constraint(equalTo: pill.trailingAnchor, constant: -20),
                label.centerYAnchor.constraint(equalTo: pill.centerYAnchor),
            ])
        } else {
            let previewButton = UIButton(type: .custom)
            previewButton.translatesAutoresizingMaskIntoConstraints = false
            previewButton.backgroundColor = surface
            previewButton.layer.cornerRadius = 12
            previewButton.layer.cornerCurve = .continuous
            previewButton.clipsToBounds = true
            previewButton.layer.borderWidth = 0.5
            previewButton.layer.borderColor = muted.withAlphaComponent(0.2).resolvedColor(with: traitCollection).cgColor
            previewButton.accessibilityLabel = String(localized: "预览\(item.name)")
            previewButton.addAction(UIAction { [weak self] _ in
                self?.previewAttachment(item)
            }, for: .touchUpInside)

            if let bytes = item.preview ?? item.data, let uiImage = UIImage(data: bytes) {
                let imageView = UIImageView(image: uiImage)
                imageView.translatesAutoresizingMaskIntoConstraints = false
                imageView.contentMode = .scaleAspectFit
                imageView.isUserInteractionEnabled = false
                imageView.isAccessibilityElement = false
                previewButton.addSubview(imageView)
                NSLayoutConstraint.activate([
                    imageView.topAnchor.constraint(equalTo: previewButton.topAnchor),
                    imageView.bottomAnchor.constraint(equalTo: previewButton.bottomAnchor),
                    imageView.leadingAnchor.constraint(equalTo: previewButton.leadingAnchor),
                    imageView.trailingAnchor.constraint(equalTo: previewButton.trailingAnchor),
                ])
            } else {
                let docStack = UIStackView()
                docStack.translatesAutoresizingMaskIntoConstraints = false
                docStack.axis = .vertical
                docStack.alignment = .leading
                docStack.spacing = 4
                docStack.isUserInteractionEnabled = false

                let nameLabel = UILabel()
                nameLabel.text = item.name
                nameLabel.font = .systemFont(ofSize: 12)
                nameLabel.textColor = ink
                nameLabel.numberOfLines = 2

                let sizeLabel = UILabel()
                sizeLabel.text = item.displaySize
                sizeLabel.font = .systemFont(ofSize: 11)
                sizeLabel.textColor = muted

                let spacer = UIView()
                spacer.setContentHuggingPriority(.defaultLow, for: .vertical)

                let badgeContainer = UIView()
                badgeContainer.backgroundColor = canvas
                badgeContainer.layer.cornerRadius = 5
                badgeContainer.layer.cornerCurve = .continuous
                let formatLabel = UILabel()
                formatLabel.translatesAutoresizingMaskIntoConstraints = false
                formatLabel.text = item.displayFormat
                formatLabel.font = .systemFont(ofSize: 10, weight: .medium)
                formatLabel.textColor = muted
                badgeContainer.addSubview(formatLabel)
                NSLayoutConstraint.activate([
                    formatLabel.topAnchor.constraint(equalTo: badgeContainer.topAnchor, constant: 2),
                    formatLabel.bottomAnchor.constraint(equalTo: badgeContainer.bottomAnchor, constant: -2),
                    formatLabel.leadingAnchor.constraint(equalTo: badgeContainer.leadingAnchor, constant: 6),
                    formatLabel.trailingAnchor.constraint(equalTo: badgeContainer.trailingAnchor, constant: -6),
                ])

                docStack.addArrangedSubview(nameLabel)
                docStack.addArrangedSubview(sizeLabel)
                docStack.addArrangedSubview(spacer)
                docStack.addArrangedSubview(badgeContainer)

                previewButton.addSubview(docStack)
                NSLayoutConstraint.activate([
                    docStack.topAnchor.constraint(equalTo: previewButton.topAnchor, constant: 10),
                    docStack.bottomAnchor.constraint(equalTo: previewButton.bottomAnchor, constant: -10),
                    docStack.leadingAnchor.constraint(equalTo: previewButton.leadingAnchor, constant: 10),
                    docStack.trailingAnchor.constraint(equalTo: previewButton.trailingAnchor, constant: -10),
                ])
            }

            container.addSubview(previewButton)
            NSLayoutConstraint.activate([
                previewButton.topAnchor.constraint(equalTo: container.topAnchor),
                previewButton.bottomAnchor.constraint(equalTo: container.bottomAnchor),
                previewButton.leadingAnchor.constraint(equalTo: container.leadingAnchor),
                previewButton.trailingAnchor.constraint(equalTo: container.trailingAnchor),
                previewButton.widthAnchor.constraint(equalToConstant: 96),
                previewButton.heightAnchor.constraint(equalToConstant: 96),
            ])
        }

        let removeButton = UIButton(type: .system)
        removeButton.translatesAutoresizingMaskIntoConstraints = false
        removeButton.accessibilityLabel = String(localized: "移除\(item.name)")
        removeButton.addAction(UIAction { [weak self] _ in
            self?.store?.removeAttachment(item.id)
        }, for: .touchUpInside)

        let badgeCircle = UIView()
        badgeCircle.translatesAutoresizingMaskIntoConstraints = false
        badgeCircle.isUserInteractionEnabled = false
        badgeCircle.backgroundColor = canvas
        badgeCircle.layer.cornerRadius = 10
        badgeCircle.layer.borderWidth = 0.5
        badgeCircle.layer.borderColor = muted.withAlphaComponent(0.25).resolvedColor(with: traitCollection).cgColor

        let xIcon = UIImageView(image: UIImage(systemName: "xmark", withConfiguration: UIImage.SymbolConfiguration(pointSize: 10, weight: .semibold)))
        xIcon.translatesAutoresizingMaskIntoConstraints = false
        xIcon.tintColor = ink
        xIcon.isUserInteractionEnabled = false
        badgeCircle.addSubview(xIcon)
        removeButton.addSubview(badgeCircle)
        container.addSubview(removeButton)
        container.removeButton = removeButton

        NSLayoutConstraint.activate([
            removeButton.widthAnchor.constraint(equalToConstant: 36),
            removeButton.heightAnchor.constraint(equalToConstant: 36),
            removeButton.centerXAnchor.constraint(equalTo: container.trailingAnchor, constant: -4),
            removeButton.centerYAnchor.constraint(equalTo: container.topAnchor, constant: 4),
            badgeCircle.centerXAnchor.constraint(equalTo: removeButton.centerXAnchor),
            badgeCircle.centerYAnchor.constraint(equalTo: removeButton.centerYAnchor),
            badgeCircle.widthAnchor.constraint(equalToConstant: 20),
            badgeCircle.heightAnchor.constraint(equalToConstant: 20),
            xIcon.centerXAnchor.constraint(equalTo: badgeCircle.centerXAnchor),
            xIcon.centerYAnchor.constraint(equalTo: badgeCircle.centerYAnchor),
        ])

        return container
    }
}

extension NativeChatComposerBarView: PHPickerViewControllerDelegate {
    nonisolated func picker(_ picker: PHPickerViewController, didFinishPicking results: [PHPickerResult]) {
        nonisolated(unsafe) let providers = results.map(\.itemProvider)
        MainActor.assumeIsolated {
            picker.dismiss(animated: true)
            handlePhotoPickerProviders(providers)
        }
    }
}

/// Routes overhanging corner-button touches strictly to `removeButton` without expanding
/// `point(inside:)` symmetrically (so adjacent chips never swallow a neighbor's `×` tap).
private final class AttachmentChipContainerView: UIView {
    weak var removeButton: UIButton?

    override func hitTest(_ point: CGPoint, with event: UIEvent?) -> UIView? {
        guard !isHidden, alpha > 0.01, isUserInteractionEnabled else { return nil }
        if let removeButton, !removeButton.isHidden, removeButton.alpha > 0.01, removeButton.isUserInteractionEnabled {
            let converted = convert(point, to: removeButton)
            if removeButton.point(inside: converted, with: event) {
                return removeButton.hitTest(converted, with: event) ?? removeButton
            }
        }
        return super.hitTest(point, with: event)
    }
}

/// Thin 1-layer SwiftUI bridge for standalone `ClientComposer` usage in tests/previews on iOS.
/// Production Chat embeds `NativeChatComposerBarView` directly in `ChatKeyboardDockedViewController`
/// without any `UIHostingController` or `UIViewRepresentable` wrapper around the composer.
struct NativeChatComposerBarRepresentable: UIViewRepresentable {
    @Binding var text: String
    let store: RemoteTaskStore?
    let controller: NativeComposerController
    let editingState: ComposerEditingState?
    let bridge: ComposerHostBridge?
    let earphone: EarphoneCaptureRuntime?
    let prompt: String
    let inputID: String
    let sendID: String
    let focusRequestToken: UInt64
    let voiceInputEnabled: Bool
    let dictate: (@Sendable ([Float]) async throws -> String)?
    let stopPlayback: () async -> Void
    let onCompose: () -> Void
    let onPreviewAttachment: ((AgentAttachment) -> Void)?
    let onError: ((String) -> Void)?
    let send: () -> Void

    func makeUIView(context: Context) -> NativeChatComposerBarView {
        let binding = _text
        let bar = NativeChatComposerBarView(
            store: store,
            controller: controller,
            editingState: editingState,
            bridge: bridge,
            earphone: earphone,
            prompt: prompt,
            inputID: inputID,
            sendID: sendID,
            initialFallbackText: store == nil ? binding.wrappedValue : "",
            readFallbackText: store == nil ? { binding.wrappedValue } : nil,
            onFallbackCommitText: store == nil ? { updated in
                if binding.wrappedValue != updated { binding.wrappedValue = updated }
            } : nil,
            onSend: send
        )
        bar.setContentHuggingPriority(.required, for: .vertical)
        bar.setContentCompressionResistancePriority(.required, for: .vertical)
        return bar
    }

    func updateUIView(_ bar: NativeChatComposerBarView, context: Context) {
        let binding = _text
        bar.updateConfiguration(
            store: store,
            controller: controller,
            editingState: editingState,
            bridge: bridge,
            earphone: earphone,
            prompt: prompt,
            inputID: inputID,
            sendID: sendID,
            directFocusToken: focusRequestToken,
            directVoiceInputEnabled: voiceInputEnabled,
            directDictate: dictate,
            directStopPlayback: stopPlayback,
            directOnCompose: onCompose,
            directOnPreviewAttachment: onPreviewAttachment,
            directOnError: onError,
            fallbackText: store == nil ? binding.wrappedValue : nil,
            readFallbackText: store == nil ? { binding.wrappedValue } : nil,
            onFallbackCommitText: store == nil ? { updated in
                if binding.wrappedValue != updated { binding.wrappedValue = updated }
            } : nil,
            onSend: send
        )
    }

    func sizeThatFits(_ proposal: ProposedViewSize, uiView: NativeChatComposerBarView, context: Context) -> CGSize? {
        let width: CGFloat
        if let proposedWidth = proposal.width, proposedWidth.isFinite {
            width = max(0, proposedWidth)
        } else {
            width = uiView.bounds.width > 1 ? uiView.bounds.width : 320
        }
        uiView.prepareHeightForContainerWidth(width)
        let target = CGSize(width: width, height: UIView.layoutFittingCompressedSize.height)
        let measured = uiView.systemLayoutSizeFitting(
            target,
            withHorizontalFittingPriority: .required,
            verticalFittingPriority: .fittingSizeLevel
        )
        return CGSize(width: width, height: max(52, ceil(measured.height)))
    }
}
#endif

extension View {
    @ViewBuilder func composerSurface() -> some View {
        momoElevatedCard(cornerRadius: 24, shadowStrength: 0.85)
    }
}
