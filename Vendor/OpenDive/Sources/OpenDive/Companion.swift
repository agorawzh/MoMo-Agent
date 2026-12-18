import AppKit
import QuartzCore

/// On-screen companion:
///   • the MoMo avatar follows the action pointer.
///     It rides just below-right of the agent's cursor, so the real cursor hotspot and the
///     target stay visible, and its arrow points back at the hotspot.
///   • a compact light status pill under it ("Working ■"); ■ stops the task.
///   • a black caption bubble for what the model says and for the final result.
///
/// None of the panels can become key or activate OpenDive; the close button remains available after stopping.
@MainActor final class Companion {
    enum State: Equatable { case working(String), thinking(String), done, stopped, failed }

    var onStop: (() -> Void)?
    /// ▶ in the pill after a stop: continue the task.
    var onContinue: (() -> Void)?
    /// Whether there is something to continue (set by the app).
    var canContinue = false { didSet { pillView.canContinue = canContinue; refreshPill() } }
    /// × on the companion: "停止并隐藏".
    var onClose: (() -> Void)?
    var onMark: ((CompanionMark) -> Void)?
    private var fadeGeneration = 0
    private(set) lazy var closeButton = CircleButton(symbol: "xmark", diameter: 24) { [weak self] in self?.close() }
    var isVisible: Bool { buddy.isVisible }
    var canDismiss: Bool { closer.isVisible }

    func close() {
        guard isVisible else { return }
        onClose?()
        hide()
    }

    var separatePointer = false
    private let cursor = OverlayPanel()
    private let arrow = ActionPointerView()
    func press(_ down: Bool) { arrow.pressed = down }
    private let buddy = OverlayPanel()
    private let pill = OverlayPanel()
    private let bubble = OverlayPanel()
    /// × on the companion: stop the task and hide.
    private let closer = OverlayPanel()
    private let buddyView = BuddyView()
    private let pillView = PillView()
    private let captionView = CaptionView()

    private var tip: CGPoint?             // AppKit global coordinates (y up)
    private var state: State = .done
    private var finished = false           // final text is on screen; ignore late speech
    private var fade: DispatchWorkItem?
    private var speechTimer: DispatchWorkItem?
    private var sayText: String?
    /// The streamed reply so far, so it can be shown whole once the model's turn ends.
    private var lastSpeech = ""

    /// Stop reasons, shown verbatim.
    static let stopReasons: Set<String> = ["Escape pressed twice", "Stop shortcut pressed", "Stopped from the Dock",
                                           "Stopped from companion", "Stopped from composer", "Stopped from the menu", "Blocked or interrupted by user input."]

    /// Space kept around each drawn shape inside its panel, for shadows.
    static let margin: CGFloat = 14

    init() {
        cursor.contentView = arrow
        cursor.identifier = NSUserInterfaceItemIdentifier("OpenDiveActionPointer")
        buddy.contentView = buddyView
        // Drag the companion (and its pill/caption) out of the way.
        buddyView.onDrag = { [weak self] dx, dy in
            guard let self, let t = self.tip else { return }
            self.tip = CGPoint(x: t.x + dx, y: t.y + dy)
            self.layout(); self.showAll()
        }
        pill.contentView = pillView
        bubble.contentView = captionView
        pillView.onStop = { [weak self] in self?.onStop?() }
        pillView.onContinue = { [weak self] in self?.onContinue?() }
        pillView.toolTip = "停止操作"
        let x = closeButton
        x.frame.origin = NSPoint(x: Self.margin / 2, y: Self.margin / 2)
        let host = NSView(frame: NSRect(x: 0, y: 0, width: 24 + Self.margin, height: 24 + Self.margin))
        host.addSubview(x)
        closer.contentView = host
        closer.ignoresMouseEvents = false
    }

    private var busy: Bool {
        switch state { case .working, .thinking: return true; default: return false }
    }

    // MARK: public

    /// Moves the companion next to `quartz` (top-left origin global point), the agent's cursor.
    private var envelope: CGFloat = 0
    func meter(_ value: Float) {
        guard isVisible, !finished, !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion else { return }
        let next = CGFloat(min(1, max(0, value)))
        envelope += (next - envelope) * (next > envelope ? 0.55 : 0.18)
        buddyView.alphaValue = 0.82 + 0.18 * envelope
    }

    func point(at quartz: CGPoint) {
        guard let primary = NSScreen.screens.first else { return }
        let p = CGPoint(x: quartz.x, y: primary.frame.maxY - quartz.y)
        if separatePointer {
            cursor.setFrame(ActionPointerView.frame(at: p), display: true)
            if !cursor.isVisible { cursor.orderFrontRegardless() }
            return
        }
        tip = p
        layout(); showAll()
    }

    func status(_ text: String, working: Bool) {
        apply(working ? .working(text) : .done)
    }

    func thinking(_ on: Bool) {
        switch state {
        case .working(let t) where on: apply(.thinking(t))
        case .thinking(let t) where !on: apply(.working(t))
        default: break
        }
    }

    /// Shows a whole message as it is (clears the bubble with "").
    func say(_ text: String) {
        guard !finished else { return }
        speechTimer?.cancel(); speechTimer = nil
        setCaption(text)
    }

    /// Streamed Live speech: cumulative and often cut off, so it is transient. Finished sentences
    /// show at once; an unfinished tail only after the stream has been quiet for a moment, so raw
    /// fragments never flash. `finish` always replaces it, and the next action clears it.
    func speak(_ text: String) {
        guard !finished else { return }
        lastSpeech = text
        // A `say` line was already shown whole by acting(_:); do not re-stream it.
        if let sayText, text.trimmingCharacters(in: .whitespacesAndNewlines) == sayText { return }
        speechTimer?.cancel(); speechTimer = nil
        let complete = Self.completeSentences(text)
        if !complete.isEmpty { setCaption(complete) }
        let full = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard full != complete, !full.isEmpty else { return }
        let work = DispatchWorkItem { [weak self] in
            guard let self, !self.finished else { return }
            self.setCaption(full + "…")
        }
        speechTimer = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.2, execute: work)
    }

    /// The model finished its reply: show all of it (wrapping over several lines if needed),
    /// with no trailing "…".
    func speechEnded() {
        speechTimer?.cancel(); speechTimer = nil
        let full = lastSpeech.trimmingCharacters(in: .whitespacesAndNewlines)
        lastSpeech = ""
        guard !finished, !full.isEmpty else { return }
        if let sayText, full == sayText { return }
        setCaption(full)
    }

    /// A command line started. `say` lines arrive as captions next; any other action makes
    /// what was said stale, so it is cleared after a short grace period.
    func acting(_ line: String) {
        speechTimer?.cancel(); speechTimer = nil
        // say/wait/ink lines do not make what was said stale.
        let verb = line.lowercased().split(separator: " ").first.map(String.init) ?? ""
        if verb == "say" {
            // `say TEXT` is a whole message: show it at once.
            let text = String(line.dropFirst(3)).trimmingCharacters(in: .whitespacesAndNewlines)
            sayText = text
            if !finished, !text.isEmpty { setCaption(text) }
            return
        }
        guard !["say", "wait", "sleep", "rect", "circle", "line", "arrow", "label", "clear"].contains(verb) else { return }
        let shown = captionView.text
        guard !shown.isEmpty, !finished else { return }
        let work = DispatchWorkItem { [weak self] in
            guard let self, !self.finished, self.captionView.text == shown else { return }
            self.setCaption("")
        }
        speechTimer = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.5, execute: work)
    }

    /// Shows the final message (the full `done` summary or the reason it stopped), then fades out.
    func finish(_ text: String, error: Bool) {
        envelope = 0; buddyView.alphaValue = 1
        speechTimer?.cancel(); speechTimer = nil
        finished = false
        if error {
            apply(Self.stopReasons.contains(text) || text.hasPrefix("Stopped") || text.hasPrefix("已停止") ? .stopped : .failed)
        } else {
            apply(.done)
        }
        setCaption(text)
        finished = true
        // Stopped or failed: stay up longer so ▶ can be clicked.
        let reading = state == .done ? min(20, 5 + Double(text.count) * 0.07) : 45
        scheduleFade(after: reading)
    }

    private func refreshPill() {
        pill.ignoresMouseEvents = !pillView.showsButton
        pillView.toolTip = pillView.showsContinue ? "继续" : (pillView.showsStop ? "停止操作" : nil)
    }

    func hide() {
        cursor.orderOut(nil)
        fadeGeneration += 1
        fade?.cancel(); fade = nil
        speechTimer?.cancel(); speechTimer = nil
        lastSpeech = ""; sayText = nil; captionView.text = ""
        finished = true
        buddyView.mark = .pointer
        onMark?(.pointer)
        for p in [buddy, pill, bubble, closer] { p.orderOut(nil) }
        tip = nil
    }

    // MARK: state

    private func apply(_ new: State) {
        if case .working = new { finished = false }
        if case .thinking = new { finished = false }
        state = new
        let mark: CompanionMark
        switch new {
        case .working("Listening"): mark = .listening
        case .working, .thinking: mark = .pointer
        case .done: mark = .complete
        case .stopped: mark = .stopped
        case .failed: mark = .failed
        }
        if buddyView.mark != mark { buddyView.mark = mark; onMark?(mark) }
        closeButton.toolTip = busy ? "停止并隐藏" : "关闭"
        closeButton.setAccessibilityLabel(closeButton.toolTip)
        pillView.state = new
        buddyView.busy = {
            switch new { case .working, .thinking: return true; default: return false }
        }()
        refreshPill()
        // The tile overlaps the click point only in system cursor mode.
        buddy.ignoresMouseEvents = !separatePointer && {
            switch new { case .working(let t): return t != "Listening"; case .thinking: return true; default: return false }
        }()
        if mark != .pointer { cursor.orderOut(nil); press(false) }
        if tip == nil { restNearMouse() }
        layout(); showAll()
    }

    private func setCaption(_ text: String) {
        let clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if clean == captionView.text { return }
        captionView.text = clean
        if tip == nil { restNearMouse() }
        layout(); showAll()
    }

    // MARK: layout

    private func restNearMouse() {
        if separatePointer, let area = NSScreen.screens.first?.visibleFrame {
            tip = CGPoint(x: area.midX - BuddyView.tipToCenter.x, y: area.maxY - 30)
            return
        }
        let m = NSEvent.mouseLocation
        tip = CGPoint(x: m.x, y: m.y)
    }

    private func showAll() {
        fadeGeneration += 1
        if let fade { fade.cancel(); self.fade = nil }
        for p in [buddy, pill] { p.alphaValue = 1; p.orderFrontRegardless() }
        closer.alphaValue = 1; closer.orderFrontRegardless()
        if captionView.text.isEmpty {
            bubble.orderOut(nil)
        } else {
            bubble.alphaValue = 1; bubble.orderFrontRegardless()
        }
    }

    private func scheduleFade(after seconds: Double) {
        let generation = fadeGeneration
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            NSAnimationContext.runAnimationGroup({ ctx in
                ctx.duration = 0.5
                for p in [self.buddy, self.pill, self.bubble, self.closer] { p.animator().alphaValue = 0 }
            }, completionHandler: { Task { @MainActor in if self.fadeGeneration == generation { self.hide() } } })
        }
        fade = work
        DispatchQueue.main.asyncAfter(deadline: .now() + seconds, execute: work)
    }

    /// Layout: the tiles sit on the cursor (pointer tip on the hotspot), the status
    /// pill is centred right under it, and the black caption (with its dot) is centred below
    /// the pill. Near the bottom of the screen the pill and caption go above the tiles.
    private func layout() {
        guard let tip else { return }
        let screen = NSScreen.screens.first { NSPointInRect(tip, $0.frame) } ?? NSScreen.main
        let v = (screen?.visibleFrame ?? .zero).insetBy(dx: 8, dy: 8)
        let m = Self.margin
        let e = BuddyView.tileExtent
        let c = CGPoint(x: tip.x + BuddyView.tipToCenter.x, y: tip.y + BuddyView.tipToCenter.y)

        let side = e + 2 * m + 20   // room for the glow
        buddy.setFrame(NSRect(x: c.x - side / 2, y: c.y - side / 2, width: side, height: side), display: false)

        let cs = NSSize(width: 24 + m, height: 24 + m)
        // Keep the entire interactive close panel clear of the pointer even at screen edges.
        let dx = cs.width / 2 + 12
        let edge = CGPoint(x: tip.x + (tip.x + dx + cs.width / 2 <= v.maxX ? dx : -dx),
                           y: c.y + e * BuddyView.squash * 0.2 + BuddyView.stack / 2 + 3)
        closer.setFrame(NSRect(x: min(max(edge.x - cs.width / 2, v.minX), v.maxX - cs.width),
                               y: min(max(edge.y - cs.height / 2, v.minY), v.maxY - cs.height),
                               width: cs.width, height: cs.height), display: false)

        let pinned = !separatePointer && UserDefaults.standard.bool(forKey: "pinSessionPanel")
        let follower = NSUserInterfaceItemIdentifier("OpenDiveFollower")
        closer.identifier = separatePointer ? nil : follower
        pill.identifier = separatePointer || pinned ? nil : follower
        let panelFrame = pinned ? (NSScreen.screens.first?.visibleFrame ?? v).insetBy(dx: 12, dy: 12) : v
        let pillSize = pillView.intrinsicContentSize
        let capSize = captionView.text.isEmpty ? .zero
            : captionView.fittingSize(maxWidth: min(620, panelFrame.width - 40), maxHeight: panelFrame.height * 0.4)
        let overlap: CGFloat = 6, gap: CGFloat = 26
        let below = c.y - e / 2 + overlap - pillSize.height - (capSize == .zero ? 0 : gap + capSize.height) >= v.minY

        func centred(_ w: CGFloat) -> CGFloat { min(max(c.x - w / 2, v.minX), v.maxX - w) }
        var pf = NSRect(x: centred(pillSize.width),
                        y: below ? c.y - e / 2 + overlap - pillSize.height : c.y + e / 2 - overlap,
                        width: pillSize.width, height: pillSize.height)
        if pinned {
            pf.origin = CGPoint(x: panelFrame.midX - pf.width / 2, y: panelFrame.maxY - pf.height)
        }
        if !pinned && pf.insetBy(dx: -m, dy: -m).contains(tip) {
            pf.origin.y = tip.y + m + 10
        }
        pill.setFrame(pf.insetBy(dx: -m, dy: -m), display: false)

        guard capSize != .zero else { return }
        // The capsule and its dot are centred together under the tiles.
        var cf = NSRect(x: min(max(c.x - capSize.width / 2, v.minX), v.maxX - capSize.width),
                        y: below ? pf.minY - gap - capSize.height : pf.maxY + gap,
                        width: capSize.width, height: capSize.height)
        cf.origin.y = min(max(cf.origin.y, v.minY), v.maxY - cf.height)
        if pinned {
            cf.origin = CGPoint(x: panelFrame.midX - cf.width / 2, y: max(panelFrame.minY, pf.minY - gap - cf.height))
        }
        bubble.setFrame(cf.insetBy(dx: -m, dy: -m), display: true)
    }
}

/// A pass-through window with its hotspot fixed independently of the session controls.
final class ActionPointerView: NSView {
    static func frame(at tip: CGPoint) -> CGRect {
        CGRect(x: tip.x - 18, y: tip.y - 38, width: 56, height: 56)
    }
    var pressed = false { didSet { needsDisplay = true } }
    override func draw(_ dirtyRect: NSRect) {
        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        ctx.translateBy(x: 18, y: 38)
        if pressed {
            ctx.setFillColor(NSColor.systemCyan.withAlphaComponent(0.3).cgColor)
            ctx.fillEllipse(in: CGRect(x: -14, y: -14, width: 28, height: 28))
            ctx.setStrokeColor(NSColor.systemBlue.cgColor)
            ctx.setLineWidth(2)
            ctx.strokeEllipse(in: CGRect(x: -14, y: -14, width: 28, height: 28))
        }
        let path = Companion.arrowPath(scale: pressed ? 0.68 : 0.84)
        ctx.setShadow(offset: CGSize(width: 0, height: -1), blur: 3, color: NSColor.black.withAlphaComponent(0.55).cgColor)
        ctx.addPath(path)
        ctx.setLineJoin(.round)
        ctx.setLineWidth(3)
        ctx.setStrokeColor(NSColor.white.cgColor)
        ctx.setFillColor(NSColor.systemBlue.cgColor)
        ctx.drawPath(using: .fillStroke)
        ctx.addPath(path)
        ctx.clip()
        NSGradient(starting: .systemCyan, ending: .systemBlue)?.draw(from: .zero, to: CGPoint(x: 13, y: -15), options: [.drawsAfterEndingLocation])
    }
}

// MARK: - Panels

/// Borderless, non-activating, never key, joins every Space and full-screen apps.
final class OverlayPanel: NSPanel {
    init() {
        super.init(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        level = .screenSaver
        isOpaque = false; backgroundColor = .clear; hasShadow = false
        ignoresMouseEvents = true
        hidesOnDeactivate = false
        becomesKeyOnlyIfNeeded = true
        isReleasedWhenClosed = false
        animationBehavior = .none
        collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
    }
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

private extension NSColor {
    static func rgb(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat, _ a: CGFloat = 1) -> NSColor {
        NSColor(srgbRed: r / 255, green: g / 255, blue: b / 255, alpha: a)
    }
}

enum CompanionMark: Equatable {
    case pointer, listening, stopped, complete, failed
}

// MoMo's existing avatar follows OpenDive's pointer positioning and drag behavior.
final class BuddyView: NSView {
    static let tileExtent: CGFloat = 60
    static let tipToCenter = CGPoint(x: 18, y: -18)
    static let squash: CGFloat = 1
    static let stack: CGFloat = 0
    var mark: CompanionMark = .pointer
    var onDrag: ((CGFloat, CGFloat) -> Void)?
    var busy = false { didSet { needsDisplay = true } }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseDragged(with event: NSEvent) { onDrag?(event.deltaX, -event.deltaY) }
    override func draw(_ dirtyRect: NSRect) {
        let rect = CGRect(x: bounds.midX - 23, y: bounds.midY - 23, width: 46, height: 46)
        NSColor.white.setFill()
        NSBezierPath(ovalIn: rect).fill()
        NSImage(named: "MoMoStill")?.draw(in: rect.insetBy(dx: 6, dy: 6))
        if busy {
            NSColor.controlAccentColor.setFill()
            NSBezierPath(ovalIn: CGRect(x: rect.maxX - 10, y: rect.minY, width: 9, height: 9)).fill()
        }
    }
}

extension Companion {
    /// The leading run of finished sentences in streamed speech ("" while none is finished).
    nonisolated static func completeSentences(_ text: String, final: Bool = false) -> String {
        let enders: Set<Character> = ["。", "！", "？", "!", "?", ".", "…", "；", ";"]
        var end: String.Index?
        var i = text.startIndex
        while i < text.endIndex {
            let c = text[i]
            let next = text.index(after: i)
            // "." ends a sentence only before whitespace (not 3.5 or example.org); at the very end
            // of a stream more digits may follow, so it counts there only when the text is final.
            if enders.contains(c), c != "." || (next == text.endIndex ? final : text[next].isWhitespace) {
                end = next
            }
            i = next
        }
        guard let end else { return "" }
        return String(text[..<end]).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// The OpenDive pointer: rounded arrow with a notch, tip at the origin's top-left, y up.
    /// Path from the original OpenDive PointerArtwork.
    static func arrowPath(scale s: CGFloat) -> CGPath {
        func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x * s, y: -y * s) }
        let a = CGMutablePath()
        a.move(to: p(0, 0))
        a.addQuadCurve(to: p(3.7, 0.36), control: p(1.0, 0))
        a.addLine(to: p(28.6, 9.82))
        a.addCurve(to: p(28.8, 14.7), control1: p(31.2, 10.8), control2: p(31.35, 13.66))
        a.addLine(to: p(18.9, 18.7))
        a.addQuadCurve(to: p(17.6, 20.02), control: p(18.0, 19.1))
        a.addLine(to: p(13.16, 30.0))
        a.addCurve(to: p(8.31, 29.6), control1: p(12.08, 32.48), control2: p(9.15, 32.17))
        a.addLine(to: p(0.24, 3.5))
        a.addQuadCurve(to: p(0, 0), control: p(0, 2.2))
        a.closeSubpath()
        return a
    }
}

// MARK: - Pill

final class PillView: NSView {
    var onStop: (() -> Void)?
    /// ▶ after a stop or failure: start again.
    var onContinue: (() -> Void)?
    var canContinue = false { didSet { if canContinue != oldValue { refresh() } } }
    var showsContinue: Bool {
        guard canContinue else { return false }
        switch state { case .stopped, .failed: return true; default: return false }
    }
    /// The round button on the right: ■ while working, ▶ after a stop.
    var showsButton: Bool { showsStop || showsContinue }
    var state: Companion.State = .done {
        didSet { if state != oldValue { refresh() } }
    }
    var showsStop: Bool {
        switch state { case .working, .thinking: return true; default: return false }
    }

    private let spinner = CAShapeLayer()
    private static let height: CGFloat = 28
    private static let font = NSFont.systemFont(ofSize: 13, weight: .medium)

    private var title: String {
        switch state {
        case .working(let t), .thinking(let t): return t
        // Pill copy.
        case .done: return "Completed"
        case .stopped: return "已停止"
        case .failed: return "Couldn’t finish"
        }
    }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        spinner.fillColor = NSColor.clear.cgColor
        spinner.strokeColor = NSColor.rgb(36, 128, 246).cgColor
        spinner.lineWidth = 2; spinner.lineCap = .round
        spinner.strokeStart = 0; spinner.strokeEnd = 0.7
        spinner.path = CGPath(ellipseIn: CGRect(x: 1, y: 1, width: 10, height: 10), transform: nil)
        spinner.bounds = CGRect(x: 0, y: 0, width: 12, height: 12)
        refresh()
    }
    required init?(coder: NSCoder) { fatalError() }

    override var isFlipped: Bool { false }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override var intrinsicContentSize: NSSize {
        let w = (title as NSString).size(withAttributes: [.font: Self.font]).width
        // Layout: [14][icon 14 + 6 when finished][text][8 | stop 20][4] or [14] at the end.
        return NSSize(width: ceil(14 + (showsIcon ? 20 : 0) + w + (showsButton ? 8 + 20 + 4 : 14)), height: Self.height)
    }

    private var showsIcon: Bool { !showsStop }
    private var capsule: NSRect { bounds.insetBy(dx: Companion.margin, dy: Companion.margin) }
    private var stopRect: NSRect {
        NSRect(x: capsule.maxX - 4 - 20, y: capsule.midY - 10, width: 20, height: 20)
    }

    private func refresh() {
        spinner.removeAllAnimations()
        spinner.isHidden = !showsStop
        if case .thinking = state {
            spinner.strokeEnd = 0.7
            let spin = CABasicAnimation(keyPath: "transform.rotation.z")
            spin.fromValue = 0; spin.toValue = -2 * Double.pi; spin.duration = 0.9; spin.repeatCount = .infinity
            spinner.add(spin, forKey: "spin")
        } else if case .working = state {
            spinner.strokeEnd = 0.7
            let spin = CABasicAnimation(keyPath: "transform.rotation.z")
            spin.fromValue = 0; spin.toValue = -2 * Double.pi; spin.duration = 1.6; spin.repeatCount = .infinity
            spinner.add(spin, forKey: "spin")
        }
        needsLayout = true; needsDisplay = true
    }

    override func viewDidChangeBackingProperties() {
        super.viewDidChangeBackingProperties()
        spinner.contentsScale = window?.backingScaleFactor ?? 2
    }

    override func layout() {
        super.layout()
        CATransaction.begin(); CATransaction.setDisableActions(true)
        spinner.position = CGPoint(x: capsule.minX + 12 + 7, y: capsule.midY)
        CATransaction.commit()
    }

    override func draw(_ dirtyRect: NSRect) {
        let r = capsule
        let shape = NSBezierPath(roundedRect: r, xRadius: r.height / 2, yRadius: r.height / 2)
        NSGraphicsContext.saveGraphicsState()
        let shadow = NSShadow()
        shadow.shadowColor = NSColor(white: 0, alpha: 0.18); shadow.shadowBlurRadius = 8
        shadow.shadowOffset = NSSize(width: 0, height: -2)
        shadow.set()
        NSColor(white: 0.99, alpha: 0.94).setFill(); shape.fill()
        NSGraphicsContext.restoreGraphicsState()
        NSColor(white: 0, alpha: 0.07).setStroke(); shape.lineWidth = 0.5; shape.stroke()

        // Leading status icon (the spinner layer covers the working states).
        let icon = NSRect(x: r.minX + 14, y: r.midY - 7, width: showsIcon ? 14 : 0, height: 14)
        switch state {
        case .done: drawSymbol("checkmark.circle.fill", in: icon, color: NSColor.rgb(38, 168, 92))
        case .stopped: drawSymbol("stop.circle.fill", in: icon, color: NSColor(white: 0.45, alpha: 1))
        case .failed: drawSymbol("exclamationmark.circle.fill", in: icon, color: NSColor.rgb(226, 72, 60))
        default: break
        }

        let attrs: [NSAttributedString.Key: Any] = [.font: Self.font, .foregroundColor: NSColor(white: 0.1, alpha: 1), .kern: -0.1]
        let size = (title as NSString).size(withAttributes: attrs)
        (title as NSString).draw(at: NSPoint(x: icon.maxX + (showsIcon ? 6 : 0), y: r.midY - size.height / 2 + 0.5), withAttributes: attrs)

        if showsButton {
            let s = stopRect
            NSColor(white: 0.04, alpha: 1).setFill()
            NSBezierPath(ovalIn: s).fill()
            NSColor.white.setFill()
            if showsContinue {
                // ▶, nudged right so it looks centred.
                let play = NSBezierPath()
                play.move(to: NSPoint(x: s.midX - 3, y: s.midY + 4.5))
                play.line(to: NSPoint(x: s.midX + 4.5, y: s.midY))
                play.line(to: NSPoint(x: s.midX - 3, y: s.midY - 4.5))
                play.close()
                play.lineJoinStyle = .round; play.lineWidth = 1.5
                NSColor.white.setStroke(); play.stroke(); play.fill()
            } else {
                NSBezierPath(roundedRect: s.insetBy(dx: 6.5, dy: 6.5), xRadius: 1.2, yRadius: 1.2).fill()
            }
        }
    }

    private func drawSymbol(_ name: String, in rect: NSRect, color: NSColor) {
        let config = NSImage.SymbolConfiguration(pointSize: 13, weight: .semibold)
            .applying(.init(paletteColors: [.white, color]))
        guard let img = NSImage(systemSymbolName: name, accessibilityDescription: nil)?.withSymbolConfiguration(config) else { return }
        img.draw(in: rect)
    }

    override func hitTest(_ point: NSPoint) -> NSView? {
        showsButton && stopRect.insetBy(dx: -6, dy: -6).contains(convert(point, from: superview)) ? self : nil
    }

    override func mouseDown(with event: NSEvent) {
        guard showsButton, stopRect.insetBy(dx: -6, dy: -6).contains(convert(event.locationInWindow, from: nil)) else { return }
        if showsContinue { onContinue?() } else { onStop?() }
    }
}

// MARK: - Caption

final class CaptionView: NSView {
    var text = "" { didSet { if text != oldValue { needsDisplay = true } } }

    private static let padH: CGFloat = 22, padV: CGFloat = 10
    private static let font = NSFont.systemFont(ofSize: 22, weight: .medium)
    /// Room on the right for the black dot (12 pt gap + 20 pt dot).
    static let dotSpace: CGFloat = 32

    private var attributed: NSAttributedString {
        let para = NSMutableParagraphStyle()
        para.lineBreakMode = .byWordWrapping
        para.lineHeightMultiple = 1.05
        para.lineBreakStrategy = [.standard]
        return NSAttributedString(string: text, attributes: [
            .font: Self.font, .foregroundColor: NSColor.white, .paragraphStyle: para,
        ])
    }

    private func textHeight(width: CGFloat) -> CGFloat {
        ceil(attributed.boundingRect(with: NSSize(width: width, height: CGFloat.greatestFiniteMagnitude),
                                     options: [.usesLineFragmentOrigin, .usesFontLeading]).height)
    }

    /// Size of the drawn bubble (without the shadow margin).
    func fittingSize(maxWidth: CGFloat, maxHeight: CGFloat) -> NSSize {
        let limit = maxWidth - 2 * Self.padH - Self.dotSpace
        let single = ceil(attributed.boundingRect(with: NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude),
                                                  options: [.usesLineFragmentOrigin, .usesFontLeading]).width)
        var w = min(single, limit)
        // Balance wrapped lines: shrink the width while the line count stays the same.
        if single > limit {
            let h = textHeight(width: limit)
            var lo = limit * 0.55, hi = limit
            for _ in 0..<8 {
                let mid = (lo + hi) / 2
                if textHeight(width: mid) > h { lo = mid } else { hi = mid }
            }
            w = hi
        }
        w = ceil(w) + 1
        let h = min(textHeight(width: w), maxHeight - 2 * Self.padV)
        return NSSize(width: w + 2 * Self.padH + Self.dotSpace, height: max(h + 2 * Self.padV, 48))
    }

    override func draw(_ dirtyRect: NSRect) {
        var r = bounds.insetBy(dx: Companion.margin, dy: Companion.margin)
        guard r.width > Self.dotSpace, r.height > 0 else { return }
        // The dot, vertically centred to the right of the capsule.
        let d: CGFloat = 20
        NSColor.black.setFill()
        NSBezierPath(ovalIn: NSRect(x: r.maxX - d, y: r.midY - d / 2, width: d, height: d)).fill()
        r.size.width -= Self.dotSpace
        let radius = min(24, r.height / 2)
        let shape = NSBezierPath(roundedRect: r, xRadius: radius, yRadius: radius)
        NSGraphicsContext.saveGraphicsState()
        let shadow = NSShadow()
        shadow.shadowColor = NSColor(white: 0, alpha: 0.25); shadow.shadowBlurRadius = 10
        shadow.shadowOffset = NSSize(width: 0, height: -3)
        shadow.set()
        NSColor.black.setFill(); shape.fill()
        NSGraphicsContext.restoreGraphicsState()

        let textRect = r.insetBy(dx: Self.padH, dy: Self.padV)
        let h = textHeight(width: textRect.width)
        if h <= textRect.height + 1 {
            // Fits: centre it, with slack so the last line is never dropped by rounding.
            let y = textRect.midY - h / 2
            attributed.draw(with: NSRect(x: textRect.minX, y: y - 4, width: textRect.width, height: h + 4),
                            options: [.usesLineFragmentOrigin, .usesFontLeading])
        } else {
            attributed.draw(with: textRect, options: [.usesLineFragmentOrigin, .usesFontLeading, .truncatesLastVisibleLine])
        }
    }
}
