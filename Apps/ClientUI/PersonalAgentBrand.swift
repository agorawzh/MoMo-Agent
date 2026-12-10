import SwiftUI
import WebKit
#if os(iOS)
import UIKit
#endif

/// Original product artwork; never replace it with a waveform or a font glyph.
struct PhoneBrandIcon: View {
    var size: CGFloat = 22

    var body: some View {
        Image("PhoneBrandIcon")
            .resizable()
            .scaledToFit()
            .frame(width: size, height: size)
            .clipShape(RoundedRectangle(cornerRadius: size * 0.27, style: .continuous))
            .accessibilityHidden(true)
    }
}

/// Approved Pebble lettering; native text supplies layout, Dynamic Type and VoiceOver semantics.
struct PhoneBrandWordmark: View {
    enum Name: String {
        case momoAgent = "MoMo Agent"
        case momo = "MoMo"

        var asset: String { self == .momoAgent ? "PhoneWordmark" : "MoMoWordmark" }
    }

    let name: Name
    var shimmering: Bool = false
    @ScaledMetric private var size: CGFloat
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.scenePhase) private var scenePhase

    init(_ name: Name = .momoAgent, size: CGFloat = 18, shimmering: Bool = false) {
        self.name = name
        self.shimmering = shimmering
        _size = ScaledMetric(wrappedValue: size, relativeTo: .body)
    }

    private var shimmerActive: Bool {
        shimmering && !reduceMotion && scenePhase == .active
    }

    var body: some View {
        Text(name.rawValue)
            .font(.system(size: size, weight: .medium))
            .lineLimit(1)
            .minimumScaleFactor(0.65)
            .fixedSize(horizontal: false, vertical: true)
            .foregroundStyle(.clear)
            .overlay {
                let wordmark = Image(name.asset)
                    .renderingMode(.template)
                    .resizable()
                    .scaledToFit()
                wordmark
                    .foregroundStyle(MoMoPalette.ink)
                    .opacity(shimmerActive && colorScheme == .dark ? 0.84 : 1)
                    .overlay {
                        if shimmerActive {
                            #if os(iOS)
                            WordmarkShimmerSweep(
                                assetName: name.asset,
                                isDark: colorScheme == .dark,
                                travel: max(64, size * 4.8)
                            )
                            .transition(.opacity)
                            #else
                            WordmarkShimmerSweep(isDark: colorScheme == .dark, travel: max(64, size * 4.8))
                                .mask { wordmark }
                                .transition(.opacity)
                            #endif
                        }
                    }
                    .animation(reduceMotion ? nil : .easeOut(duration: 0.25), value: shimmerActive)
                    .allowsHitTesting(false)
                    .accessibilityHidden(true)
            }
    }
}

private struct WordmarkShimmerSweep: View {
    #if os(iOS)
    let assetName: String
    #endif
    let isDark: Bool
    let travel: CGFloat
    #if !os(iOS)
    @State private var sweeping = false
    #endif

    var body: some View {
        #if os(iOS)
        WordmarkShimmerLayerView(assetName: assetName, isDark: isDark, travel: travel)
            .allowsHitTesting(false)
            .accessibilityHidden(true)
        #else
        LinearGradient(
            stops: [
                .init(color: .clear, location: 0.0),
                .init(color: .clear, location: 0.34),
                .init(color: Color.white.opacity(isDark ? 0.92 : 0.42), location: 0.50),
                .init(color: .clear, location: 0.66),
                .init(color: .clear, location: 1.0),
            ],
            startPoint: .topLeading,
            endPoint: .bottomTrailing
        )
        .drawingGroup()
        .scaleEffect(x: 2.4, y: 1.4)
        .offset(x: sweeping ? travel : -travel)
        .onAppear {
            guard !sweeping else { return }
            withAnimation(.linear(duration: 1.8).repeatForever(autoreverses: false)) {
                sweeping = true
            }
        }
        .onDisappear { sweeping = false }
        #endif
    }
}

#if os(iOS)
private struct WordmarkShimmerLayerView: UIViewRepresentable {
    let assetName: String
    let isDark: Bool
    let travel: CGFloat

    func makeUIView(context: Context) -> ShimmerUIView {
        ShimmerUIView()
    }

    func updateUIView(_ view: ShimmerUIView, context: Context) {
        view.configure(assetName: assetName, isDark: isDark, travel: travel)
    }

    @MainActor
    final class ShimmerUIView: UIView {
        private let gradientLayer = CAGradientLayer()
        private let maskImageView = UIImageView()
        private var currentAssetName: String?
        private var currentIsDark: Bool?
        private var currentTravel: CGFloat = 0

        override init(frame: CGRect) {
            super.init(frame: frame)
            isUserInteractionEnabled = false
            backgroundColor = .clear
            clipsToBounds = true
            maskImageView.contentMode = .scaleAspectFit
            mask = maskImageView
            gradientLayer.startPoint = CGPoint(x: 0, y: 0)
            gradientLayer.endPoint = CGPoint(x: 1, y: 1)
            gradientLayer.locations = [0.0, 0.34, 0.50, 0.66, 1.0]
            layer.addSublayer(gradientLayer)
        }

        required init?(coder: NSCoder) { fatalError() }

        func configure(assetName: String, isDark: Bool, travel: CGFloat) {
            if currentAssetName != assetName {
                currentAssetName = assetName
                maskImageView.image = UIImage(named: assetName)
            }
            if currentIsDark != isDark {
                currentIsDark = isDark
                let peak = UIColor.white.withAlphaComponent(isDark ? 0.92 : 0.42).cgColor
                let clear = UIColor.clear.cgColor
                gradientLayer.colors = [clear, clear, peak, clear, clear]
            }
            if abs(currentTravel - travel) > 0.5 {
                currentTravel = travel
                syncAnimation()
            }
        }

        override func layoutSubviews() {
            super.layoutSubviews()
            maskImageView.frame = bounds
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            let w = bounds.width * 2.4
            let h = bounds.height * 1.4
            gradientLayer.bounds = CGRect(x: 0, y: 0, width: w, height: h)
            gradientLayer.position = CGPoint(x: bounds.midX, y: bounds.midY)
            CATransaction.commit()
        }

        override func didMoveToWindow() {
            super.didMoveToWindow()
            syncAnimation()
        }

        private func syncAnimation() {
            gradientLayer.removeAnimation(forKey: "shimmerSweep")
            guard window != nil, currentTravel > 0 else { return }
            let anim = CABasicAnimation(keyPath: "transform.translation.x")
            anim.fromValue = -currentTravel
            anim.toValue = currentTravel
            anim.duration = 1.8
            anim.repeatCount = .infinity
            anim.isRemovedOnCompletion = false
            gradientLayer.add(anim, forKey: "shimmerSweep")
        }
    }
}
#endif

enum PersonalAgentExpression: String, CaseIterable {
    case present, listening, thinking, working, speaking, settled, concerned, greeting, connecting
}

/// One live actor keeps its identity as the parent moves it between home and conversation.
struct PersonalAgentSlot: View {
    let size: CGFloat
    let active: Bool
    var playful = false
    var expression: PersonalAgentExpression = .present
    var conversationID: UUID?
    var deferColdMount = false
    var action: () -> Void = {}
    @State private var greeting = 0
    @State private var greetingPulse = false
    @State private var greetingTask: Task<Void, Never>?
    @State private var visible = false

    var body: some View {
        ZStack {
            // UIKit-backed live content must not be rendered as a Button label snapshot.
            PersonalAgentActor(size: size, active: (active || greetingPulse) && visible, greeting: greeting, playful: playful,
                               expression: expression, conversationID: conversationID, deferColdMount: deferColdMount)
                .allowsHitTesting(false)
            Button {
                greeting += 1
                greetingPulse = true
                greetingTask?.cancel()
                greetingTask = Task { @MainActor in
                    try? await Task.sleep(for: .milliseconds(980))
                    if !Task.isCancelled { greetingPulse = false }
                }
                action()
            } label: {
                Color.clear.frame(width: size, height: size).contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel("和 MoMo 打个招呼")
            .accessibilityIdentifier("personalAgent.avatar")
        }
        .frame(width: size, height: size)
        .onAppear { visible = true }
        .onDisappear { visible = false; greetingTask?.cancel(); greetingPulse = false }
    }
}

#if os(iOS)
/// Coordinates one-time cold-launch deferral for the decorative Avatar `WKWebView` so it never
/// spawns a second WebContent/GPU XPC process while `ChatWKWebView` and 3rd-party IMEs cold-boot.
@MainActor private enum PersonalAgentActorColdMountGate {
    static var didInitialSettle = false
}
#endif

struct PersonalAgentActor: View {
    let size: CGFloat
    let active: Bool
    let greeting: Int
    var playful = false
    var expression: PersonalAgentExpression = .present
    var conversationID: UUID?
    var deferColdMount = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.scenePhase) private var scenePhase
    @State private var loaded = PersonalAgentWebSurface.hasWarmView
    @State private var lowPower = ProcessInfo.processInfo.isLowPowerModeEnabled
    #if os(iOS)
    @State private var didColdMountSettle = PersonalAgentWebSurface.hasWarmView || PersonalAgentActorColdMountGate.didInitialSettle
    #endif

    var body: some View {
        ZStack {
            ConnectingOrbitRing(
                size: size,
                visible: expression == .connecting,
                animating: expression == .connecting && active && !reduceMotion && scenePhase == .active
            )
            Image("MoMoStill").renderingMode(.template).resizable().scaledToFit()
                .foregroundStyle(MoMoPalette.ink).frame(width: size, height: size)
                .opacity(loaded ? 0 : 1)
            #if os(iOS)
            if !deferColdMount || didColdMountSettle {
                PersonalAgentWebSurface(dark: colorScheme == .dark, reduceMotion: reduceMotion,
                                        active: active && scenePhase == .active, greeting: greeting,
                                        playful: playful, expression: expression, conversationID: conversationID,
                                        lowPower: lowPower || size <= 96, availability: { loaded = $0 })
                    // Extra transparent viewport lets the SVG jump without clipping its ears.
                    .frame(width: size * 1.5, height: size * 1.5)
                    .opacity(loaded ? 1 : 0)
            }
            #else
            PersonalAgentWebSurface(dark: colorScheme == .dark, reduceMotion: reduceMotion,
                                    active: active && scenePhase == .active, greeting: greeting,
                                    playful: playful, expression: expression, conversationID: conversationID,
                                    lowPower: lowPower || size <= 96, availability: { loaded = $0 })
                // Extra transparent viewport lets the SVG jump without clipping its ears.
                .frame(width: size * 1.5, height: size * 1.5)
                .opacity(loaded ? 1 : 0)
            #endif
        }
        .frame(width: size, height: size)
        .allowsHitTesting(false)
        .accessibilityHidden(true)
        #if os(iOS)
        .task(id: active && scenePhase == .active) {
            guard deferColdMount, !didColdMountSettle, active, scenePhase == .active else { return }
            if !PersonalAgentActorColdMountGate.didInitialSettle {
                do { try await Task.sleep(for: .milliseconds(700)) } catch { return }
                guard !Task.isCancelled, active, scenePhase == .active else { return }
                PersonalAgentActorColdMountGate.didInitialSettle = true
            }
            didColdMountSettle = true
        }
        #endif
        .onReceive(NotificationCenter.default.publisher(for: .NSProcessInfoPowerStateDidChange).receive(on: RunLoop.main)) { _ in
            lowPower = ProcessInfo.processInfo.isLowPowerModeEnabled
        }
        .onChange(of: scenePhase) {
            if scenePhase == .active { lowPower = ProcessInfo.processInfo.isLowPowerModeEnabled }
        }
    }
}

/// Render-Server monochrome orbital halo shown behind MoMo while establishing a Mac link.
private struct ConnectingOrbitRing: View {
    let size: CGFloat
    let visible: Bool
    let animating: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    #if !os(iOS)
    @State private var spinning = false
    #endif

    private var diameter: CGFloat { size * 0.90 }
    private var lineWidth: CGFloat { max(1.8, size * (2.1 / 84.0)) }

    var body: some View {
        ZStack {
            if visible {
                #if os(iOS)
                ConnectingOrbitLayerView(diameter: diameter, lineWidth: lineWidth, animating: animating)
                    .transition(.opacity.combined(with: .scale(scale: 0.88)))
                #else
                ZStack {
                    Circle()
                        .stroke(MoMoPalette.ink.opacity(0.11), lineWidth: lineWidth)
                    Circle()
                        .trim(from: 0.0, to: 0.27)
                        .stroke(
                            AngularGradient(
                                stops: [
                                    .init(color: MoMoPalette.ink.opacity(0.0), location: 0.0),
                                    .init(color: MoMoPalette.ink.opacity(0.20), location: 0.14),
                                    .init(color: MoMoPalette.ink.opacity(0.68), location: 0.26),
                                    .init(color: MoMoPalette.ink.opacity(0.68), location: 0.30),
                                    .init(color: MoMoPalette.ink.opacity(0.0), location: 0.31),
                                ],
                                center: .center
                            ),
                            style: StrokeStyle(lineWidth: lineWidth, lineCap: .round)
                        )
                }
                .drawingGroup()
                .rotationEffect(.degrees(spinning ? 360 : 0))
                .transition(.opacity.combined(with: .scale(scale: 0.88)))
                #endif
            }
        }
        .frame(width: diameter, height: diameter)
        .offset(y: -size * 0.06)
        .animation(reduceMotion ? nil : .easeOut(duration: 0.28), value: visible)
        #if !os(iOS)
        .onAppear { syncSpin(visible && animating) }
        .onChange(of: animating) { _, active in syncSpin(visible && active) }
        .onChange(of: visible) { _, shown in syncSpin(shown && animating) }
        .onDisappear { syncSpin(false) }
        #endif
    }

    #if !os(iOS)
    private func syncSpin(_ shouldSpin: Bool) {
        if shouldSpin {
            guard !spinning else { return }
            withAnimation(.linear(duration: 1.85).repeatForever(autoreverses: false)) {
                spinning = true
            }
        } else {
            var transaction = Transaction()
            transaction.disablesAnimations = true
            withTransaction(transaction) { spinning = false }
        }
    }
    #endif
}

#if os(iOS)
private struct ConnectingOrbitLayerView: UIViewRepresentable {
    let diameter: CGFloat
    let lineWidth: CGFloat
    let animating: Bool

    func makeUIView(context: Context) -> OrbitUIView {
        OrbitUIView()
    }

    func updateUIView(_ view: OrbitUIView, context: Context) {
        view.configure(lineWidth: lineWidth, animating: animating)
    }

    @MainActor
    final class OrbitUIView: UIView {
        private let trackLayer = CAShapeLayer()
        private let sweepContainer = CALayer()
        private let conicLayer = CAGradientLayer()
        private let arcMaskLayer = CAShapeLayer()
        private var currentLineWidth: CGFloat = 2
        private var shouldAnimate = false

        override init(frame: CGRect) {
            super.init(frame: frame)
            isUserInteractionEnabled = false
            backgroundColor = .clear
            trackLayer.fillColor = nil
            layer.addSublayer(trackLayer)

            conicLayer.type = .conic
            conicLayer.startPoint = CGPoint(x: 0.5, y: 0.5)
            conicLayer.endPoint = CGPoint(x: 1.0, y: 0.5)
            conicLayer.locations = [0.0, 0.14, 0.26, 0.30, 0.31]

            arcMaskLayer.fillColor = nil
            arcMaskLayer.strokeColor = UIColor.white.cgColor
            arcMaskLayer.lineCap = .round
            arcMaskLayer.strokeStart = 0.0
            arcMaskLayer.strokeEnd = 0.27
            conicLayer.mask = arcMaskLayer

            sweepContainer.addSublayer(conicLayer)
            layer.addSublayer(sweepContainer)
            applyColors()
            registerForTraitChanges([UITraitUserInterfaceStyle.self]) { (self: OrbitUIView, _) in
                self.applyColors()
            }
        }

        required init?(coder: NSCoder) { fatalError() }

        func configure(lineWidth: CGFloat, animating: Bool) {
            if abs(currentLineWidth - lineWidth) > 0.05 {
                currentLineWidth = lineWidth
                trackLayer.lineWidth = lineWidth
                arcMaskLayer.lineWidth = lineWidth
                setNeedsLayout()
            }
            if shouldAnimate != animating {
                shouldAnimate = animating
                syncSpin()
            }
        }

        private func applyColors() {
            let ink = (UIColor(named: "PhoneInk") ?? .label).resolvedColor(with: traitCollection)
            trackLayer.strokeColor = ink.withAlphaComponent(0.11).cgColor
            conicLayer.colors = [
                ink.withAlphaComponent(0.0).cgColor,
                ink.withAlphaComponent(0.20).cgColor,
                ink.withAlphaComponent(0.68).cgColor,
                ink.withAlphaComponent(0.68).cgColor,
                ink.withAlphaComponent(0.0).cgColor,
            ]
        }

        override func layoutSubviews() {
            super.layoutSubviews()
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            let rect = bounds.insetBy(dx: currentLineWidth / 2, dy: currentLineWidth / 2)
            let center = CGPoint(x: bounds.midX, y: bounds.midY)
            let radius = max(0, min(rect.width, rect.height) / 2)
            let path = UIBezierPath(arcCenter: center, radius: radius, startAngle: 0, endAngle: .pi * 2, clockwise: true).cgPath
            trackLayer.frame = bounds
            trackLayer.path = path
            trackLayer.lineWidth = currentLineWidth
            sweepContainer.frame = bounds
            conicLayer.frame = bounds
            arcMaskLayer.frame = bounds
            arcMaskLayer.path = path
            arcMaskLayer.lineWidth = currentLineWidth
            CATransaction.commit()
        }

        override func didMoveToWindow() {
            super.didMoveToWindow()
            applyColors()
            syncSpin()
        }

        private func syncSpin() {
            if shouldAnimate && window != nil {
                guard sweepContainer.animation(forKey: "orbitSpin") == nil else { return }
                let anim = CABasicAnimation(keyPath: "transform.rotation.z")
                anim.fromValue = 0
                anim.toValue = CGFloat.pi * 2
                anim.duration = 1.85
                anim.repeatCount = .infinity
                anim.isRemovedOnCompletion = false
                sweepContainer.add(anim, forKey: "orbitSpin")
            } else {
                sweepContainer.removeAnimation(forKey: "orbitSpin")
            }
        }
    }
}
#endif

#if os(macOS)
private typealias AgentWebRepresentable = NSViewRepresentable

@MainActor private enum WarmAvatarWebPool {
    struct Entry {
        let web: WKWebView
        let resourceURL: URL
        let sent: PersonalAgentWebSurface.Coordinator.Appearance?
    }
    static var entry: Entry?
    static func take() -> Entry? {
        defer { entry = nil }
        return entry
    }
}
#else
private typealias AgentWebRepresentable = UIViewRepresentable

/// Read-only Avatar `WKWebView` that explicitly refuses UIKit first-responder status so it can
/// never compete with `ComposerUITextView` or 3rd-party IME sessions.
@MainActor private final class NonFocusableAvatarWKWebView: WKWebView {
    override var canBecomeFirstResponder: Bool { false }
}

/// Hosts a `WKWebView` inside a lightweight container that parks the `WKWebView` invisibly at
/// index 0 of the owning `UITabBarController.view` across tab switches (`willMove(toWindow: nil)`).
/// Keeping `oldWindow === newWindow` during reparenting prevents UIKit from calling
/// `-[WKWebView(WKViewInternalIOS) didMoveToWindow]` on tab switches, eliminating WebKit's
/// synchronous `RemoteLayerTreeDrawingAreaProxy::waitForDidUpdateActivityState` (`__psynch_cvwait`)
/// main-thread stall per `WKWebView` while keeping the parked view strictly scoped to the tab
/// controller's view hierarchy (never leaking onto `UIWindow`).
@MainActor
final class TabSwitchPreservingWebContainer<WebView: WKWebView>: UIView {
    let webView: WebView
    private var parkedInTabContainer = false
    private var dismantled = false

    init(webView: WebView) {
        self.webView = webView
        super.init(frame: .zero)
        backgroundColor = .clear
        isOpaque = false
        isUserInteractionEnabled = webView.isUserInteractionEnabled
        webView.translatesAutoresizingMaskIntoConstraints = true
        webView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        addSubview(webView)
    }

    required init?(coder: NSCoder) { fatalError() }

    override func layoutSubviews() {
        super.layoutSubviews()
        if !parkedInTabContainer, webView.superview === self, webView.frame != bounds {
            webView.frame = bounds
        }
    }

    override func willMove(toWindow newWindow: UIWindow?) {
        if !dismantled,
           newWindow == nil,
           let currentWindow = window,
           webView.superview === self,
           let tabContainerView = owningTabBarContainerView(in: currentWindow) {
            let preservedSize = bounds.size.width > 0 && bounds.size.height > 0 ? bounds.size : webView.bounds.size
            webView.autoresizingMask = []
            webView.frame = CGRect(origin: .zero, size: preservedSize)
            webView.isHidden = true
            webView.accessibilityElementsHidden = true
            tabContainerView.insertSubview(webView, at: 0)
            parkedInTabContainer = true
        }
        super.willMove(toWindow: newWindow)
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        guard !dismantled, window != nil else { return }
        if parkedInTabContainer || webView.superview !== self {
            parkedInTabContainer = false
            addSubview(webView)
            webView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
            webView.frame = bounds
            webView.accessibilityElementsHidden = false
            webView.isHidden = false
        }
    }

    func dismantle() {
        dismantled = true
        parkedInTabContainer = false
        webView.isHidden = false
        webView.accessibilityElementsHidden = false
        webView.removeFromSuperview()
    }

    private func owningTabBarContainerView(in currentWindow: UIWindow) -> UIView? {
        var responder: UIResponder? = next
        while let current = responder {
            if let tbc = current as? UITabBarController,
               let container = tbc.view,
               container.window === currentWindow {
                return container
            }
            responder = current.next
        }
        return nil
    }
}
#endif

private struct PersonalAgentWebSurface: AgentWebRepresentable {
    static var hasWarmView: Bool {
        #if os(macOS)
        MainActor.assumeIsolated { WarmAvatarWebPool.entry != nil }
        #else
        false
        #endif
    }

    let dark: Bool
    let reduceMotion: Bool
    let active: Bool
    let greeting: Int
    let playful: Bool
    let expression: PersonalAgentExpression
    let conversationID: UUID?
    let lowPower: Bool
    let availability: (Bool) -> Void

    func makeCoordinator() -> Coordinator { Coordinator(availability: availability) }
    #if os(macOS)
    func makeNSView(context: Context) -> WKWebView { makeWebView(context: context) }
    func updateNSView(_ web: WKWebView, context: Context) { updateWebView(web, context: context) }
    static func dismantleNSView(_ web: WKWebView, coordinator: Coordinator) { dismantleWebView(web, coordinator: coordinator) }
    #else
    func makeUIView(context: Context) -> TabSwitchPreservingWebContainer<WKWebView> {
        TabSwitchPreservingWebContainer(webView: makeWebView(context: context))
    }
    func updateUIView(_ container: TabSwitchPreservingWebContainer<WKWebView>, context: Context) {
        updateWebView(container.webView, context: context)
    }
    static func dismantleUIView(_ container: TabSwitchPreservingWebContainer<WKWebView>, coordinator: Coordinator) {
        container.dismantle()
        dismantleWebView(container.webView, coordinator: coordinator)
    }
    #endif
    private func makeWebView(context: Context) -> WKWebView {
        #if os(macOS)
        let forceUnavailable: Bool = {
            #if DEBUG
            return ProcessInfo.processInfo.environment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] == "1"
            #else
            return false
            #endif
        }()
        if !forceUnavailable, let warm = WarmAvatarWebPool.take() {
            warm.web.navigationDelegate = context.coordinator
            context.coordinator.adoptWarm(web: warm.web, resourceURL: warm.resourceURL, sent: warm.sent)
            return warm.web
        }
        #endif
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
        configuration.preferences.isFraudulentWebsiteWarningEnabled = false
        #if os(iOS)
        let web: WKWebView = NonFocusableAvatarWKWebView(frame: .zero, configuration: configuration)
        #else
        let web = WKWebView(frame: .zero, configuration: configuration)
        #endif
        #if os(iOS)
        web.isOpaque = false
        web.backgroundColor = .clear
        web.underPageBackgroundColor = .clear
        web.scrollView.backgroundColor = .clear
        web.scrollView.contentInsetAdjustmentBehavior = .never
        web.scrollView.bounces = false
        web.scrollView.isScrollEnabled = false
        web.scrollView.showsHorizontalScrollIndicator = false
        web.scrollView.showsVerticalScrollIndicator = false
        web.isUserInteractionEnabled = false
        #else
        web.setValue(false, forKey: "drawsBackground")
        #endif
        web.navigationDelegate = context.coordinator
        context.coordinator.web = web
        #if DEBUG
        if ProcessInfo.processInfo.environment["MOMO_UI_TEST_AVATAR_UNAVAILABLE"] == "1" { return web }
        #endif
        if let url = Bundle.main.url(forResource: "agent-avatar", withExtension: "html", subdirectory: "Web") {
            context.coordinator.resourceURL = url
            web.loadFileURL(url, allowingReadAccessTo: url.deletingLastPathComponent())
        } else { Task { @MainActor in availability(false) } }
        return web
    }
    private func updateWebView(_ web: WKWebView, context: Context) {
        context.coordinator.availability = availability
        context.coordinator.update(.init(dark: dark, reduceMotion: reduceMotion, active: active, greeting: greeting,
                                         playful: playful, expression: expression, conversationID: conversationID, lowPower: lowPower))
    }
    private static func dismantleWebView(_ web: WKWebView, coordinator: Coordinator) {
        #if os(macOS)
        if WarmAvatarWebPool.entry == nil, let warm = coordinator.detachWarmState(for: web) {
            web.navigationDelegate = nil
            coordinator.invalidate()
            coordinator.web = nil
            WarmAvatarWebPool.entry = warm
            return
        }
        #endif
        web.stopLoading()
        web.navigationDelegate = nil
        coordinator.invalidate()
        coordinator.web = nil
    }

    @MainActor final class Coordinator: NSObject, WKNavigationDelegate {
        struct Appearance: Equatable {
            let dark: Bool
            let reduceMotion: Bool
            let active: Bool
            let greeting: Int
            let playful: Bool
            let expression: PersonalAgentExpression
            let conversationID: UUID?
            let lowPower: Bool
            var arguments: [String: Any] {
                ["dark": dark, "reduceMotion": reduceMotion, "active": active, "greeting": greeting,
                 "playful": playful, "expression": expression.rawValue, "conversationID": conversationID?.uuidString ?? "",
                 "lowPower": lowPower]
            }
        }
        weak var web: WKWebView?
        var resourceURL: URL?
        var availability: (Bool) -> Void
        private var generation = 0
        private var reloadAttempts = 0
        private var ready = false
        private var sending = false
        private var needsReload = false
        private var pending: Appearance?
        private var sent: Appearance?
        init(availability: @escaping (Bool) -> Void) { self.availability = availability }
        func invalidate() { generation += 1; ready = false; sending = false; sent = nil }
        #if os(macOS)
        func adoptWarm(web: WKWebView, resourceURL: URL, sent: Appearance?) {
            self.web = web
            self.resourceURL = resourceURL
            self.ready = true
            self.needsReload = false
            self.sent = sent
            self.availability(true)
        }
        func detachWarmState(for web: WKWebView) -> WarmAvatarWebPool.Entry? {
            guard ready, !needsReload, let resourceURL else { return nil }
            var pausedSent = sent ?? pending
            if let base = pausedSent, base.active {
                let paused = Appearance(
                    dark: base.dark,
                    reduceMotion: base.reduceMotion,
                    active: false,
                    greeting: base.greeting,
                    playful: base.playful,
                    expression: base.expression,
                    conversationID: base.conversationID,
                    lowPower: base.lowPower
                )
                pausedSent = paused
                web.callAsyncJavaScript(
                    "if (window.agentAvatar) window.agentAvatar.update(appearance);",
                    arguments: ["appearance": paused.arguments],
                    in: nil,
                    in: .page,
                    completionHandler: nil
                )
            }
            return WarmAvatarWebPool.Entry(web: web, resourceURL: resourceURL, sent: pausedSent)
        }
        #endif
        private func reloadIfPossible() {
            guard reloadAttempts < 1, let web, let resourceURL else { return }
            reloadAttempts += 1
            needsReload = false
            web.loadFileURL(resourceURL, allowingReadAccessTo: resourceURL.deletingLastPathComponent())
        }
        private func recover() {
            invalidate(); availability(false)
            guard pending?.active != false else {
                needsReload = true
                return
            }
            reloadIfPossible()
        }
        func update(_ appearance: Appearance) {
            let resumed = appearance.active && pending?.active == false
            pending = appearance
            if resumed { reloadAttempts = 0 }
            if needsReload, appearance.active {
                reloadIfPossible()
            } else {
                flush()
            }
        }
        private func flush() {
            guard ready, !sending, let appearance = pending, appearance != sent, let web else { return }
            sending = true
            let generation = generation
            web.callAsyncJavaScript("if (!window.agentAvatar || !document.querySelector('svg.life-avatar path[d]')) throw new Error('Avatar unavailable'); window.agentAvatar.update(appearance); return true", arguments: ["appearance": appearance.arguments],
                                    in: nil, in: .page) { [weak self] result in
                guard let self, self.generation == generation else { return }
                sending = false
                switch result {
                case .success:
                    reloadAttempts = 0
                    sent = appearance
                    availability(true)
                    flush()
                case .failure: recover()
                }
            }
        }
        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { ready = true; flush() }
        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: any Error) { if (error as NSError).code != NSURLErrorCancelled { recover() } }
        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: any Error) { if (error as NSError).code != NSURLErrorCancelled { recover() } }
        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { recover() }
        func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                     decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void) {
            decisionHandler(action.request.url == resourceURL && action.targetFrame?.isMainFrame == true ? .allow : .cancel)
        }
    }
}
