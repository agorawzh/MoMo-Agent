import AppKit
import DiveKit

/// Quartz global (top-left origin) → AppKit global (bottom-left origin).
@MainActor private func appKit(_ p: CGPoint) -> CGPoint {
    let h = NSScreen.screens.first?.frame.height ?? 0
    return CGPoint(x: p.x, y: h - p.y)
}

/// Ink: drawings for the user only. One click-through panel per screen.
/// OpenDive's screenshots exclude its own windows, so the model never sees them.
@MainActor final class InkOverlay {
    private struct Item { let shape: InkEvent.Shape; let color: NSColor; let id: String? }
    private var items: [Item] = []
    private var windows: [NSPanel] = []

    func handle(_ event: InkEvent) {
        switch event {
        case .add(let shape, let color, let id):
            if let id { items.removeAll { $0.id == id } }
            items.append(Item(shape: shape, color: Self.color(color), id: id))
        case .clear(let id):
            if let id { items.removeAll { $0.id == id } } else { items.removeAll() }
        }
        redraw()
    }

    private func redraw() {
        if items.isEmpty { windows.forEach { $0.orderOut(nil) }; return }
        if windows.count != NSScreen.screens.count {
            windows.forEach { $0.close() }
            windows = NSScreen.screens.map { screen in
                let w = NSPanel(contentRect: screen.frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
                w.isOpaque = false; w.backgroundColor = .clear; w.hasShadow = false
                w.ignoresMouseEvents = true
                w.level = .screenSaver
                w.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
                w.contentView = InkView()
                return w
            }
        }
        for (w, screen) in zip(windows, NSScreen.screens) {
            w.setFrame(screen.frame, display: false)
            let view = w.contentView as! InkView
            view.origin = screen.frame.origin
            view.items = items.map { ($0.shape, $0.color) }
            view.needsDisplay = true
            w.orderFrontRegardless()
        }
    }

    static func color(_ name: String) -> NSColor {
        switch name {
        case "orange": .systemOrange; case "yellow": .systemYellow; case "green": .systemGreen
        case "blue": .systemBlue; case "purple": .systemPurple; case "pink": .systemPink
        case "white": .white; case "black": .black; case "gray": .systemGray
        default: .systemRed
        }
    }
}

private final class InkView: NSView {
    var origin: CGPoint = .zero
    var items: [(InkEvent.Shape, NSColor)] = []

    private func local(_ p: CGPoint) -> CGPoint {
        let g = MainActor.assumeIsolated { appKit(p) }
        return CGPoint(x: g.x - origin.x, y: g.y - origin.y)
    }

    override func draw(_ dirtyRect: NSRect) {
        for (shape, color) in items {
            color.setStroke()
            let path = NSBezierPath()
            path.lineWidth = 4; path.lineCapStyle = .round; path.lineJoinStyle = .round
            switch shape {
            case .rect(let r):
                let a = local(CGPoint(x: r.minX, y: r.maxY))
                path.appendRoundedRect(CGRect(x: a.x, y: a.y, width: r.width, height: r.height), xRadius: 8, yRadius: 8)
            case .circle(let c, let radius):
                let p = local(c)
                path.appendOval(in: CGRect(x: p.x - radius, y: p.y - radius, width: radius * 2, height: radius * 2))
            case .line(let a, let b):
                path.move(to: local(a)); path.line(to: local(b))
            case .arrow(let a, let b):
                let p = local(a), q = local(b)
                path.move(to: p); path.line(to: q)
                let angle = atan2(q.y - p.y, q.x - p.x)
                for side in [-1.0, 1.0] {
                    path.move(to: q)
                    path.line(to: CGPoint(x: q.x - 18 * cos(angle + side * .pi / 7), y: q.y - 18 * sin(angle + side * .pi / 7)))
                }
            case .label(let at, let text):
                let p = local(at)
                let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 15, weight: .semibold), .foregroundColor: NSColor.white]
                let size = (text as NSString).boundingRect(with: CGSize(width: 320, height: 400), options: [.usesLineFragmentOrigin], attributes: attrs).size
                let box = CGRect(x: p.x, y: p.y - size.height - 12, width: size.width + 20, height: size.height + 12)
                color.withAlphaComponent(0.92).setFill()
                NSBezierPath(roundedRect: box, xRadius: 9, yRadius: 9).fill()
                (text as NSString).draw(with: box.insetBy(dx: 10, dy: 6), options: [.usesLineFragmentOrigin], attributes: attrs)
                continue
            }
            // Soft halo so ink reads on any background.
            NSGraphicsContext.saveGraphicsState()
            let shadow = NSShadow(); shadow.shadowColor = color.withAlphaComponent(0.55); shadow.shadowBlurRadius = 8
            shadow.set()
            path.stroke()
            NSGraphicsContext.restoreGraphicsState()
        }
    }
}

/// `confirm MS X,Y TEXT`: a countdown pill at the target with Cancel and Approve.
/// Timeout, task cancellation, and Esc all deny the request.
@MainActor final class ConfirmPill {
    private var panel: NSPanel?
    private var continuation: CheckedContinuation<Bool, Never>?
    private var timer: Timer?
    private var keyMonitor: Any?
    private var requestID: UUID?
    private var deadline: ContinuousClock.Instant?

    func ask(_ text: String, at point: CGPoint, ms: Int) async -> Bool {
        finish(false)
        let id = UUID()
        return await withTaskCancellationHandler {
            guard !Task.isCancelled else { return false }
            return await withCheckedContinuation { c in
                requestID = id
                continuation = c
                show(text, at: point, ms: ms, id: id)
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                if self?.requestID == id { self?.finish(false) }
            }
        }
    }

    private func show(_ text: String, at point: CGPoint, ms: Int, id: UUID) {
        let label = NSTextField(labelWithString: text)
        label.font = .systemFont(ofSize: 13, weight: .medium)
        label.textColor = .white
        label.lineBreakMode = .byWordWrapping
        label.maximumNumberOfLines = 0
        label.toolTip = text
        let count = NSTextField(labelWithString: "\(Int(ceil(Double(ms) / 1000)))s")
        count.font = .monospacedDigitSystemFont(ofSize: 13, weight: .semibold)
        count.textColor = NSColor.white.withAlphaComponent(0.7)
        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelTapped))
        let now = NSButton(title: "Approve", target: self, action: #selector(nowTapped))
        for b in [cancel, now] { b.bezelStyle = .rounded; b.controlSize = .small }
        cancel.keyEquivalent = "\u{1b}"

        let stack = NSStackView(views: [label, count, cancel, now])
        stack.spacing = 10; stack.edgeInsets = NSEdgeInsets(top: 8, left: 14, bottom: 8, right: 10)
        stack.alignment = .centerY
        let width = min(460, max(260, label.intrinsicContentSize.width + 230))
        label.preferredMaxLayoutWidth = width - 230

        let bg = NSVisualEffectView()
        bg.material = .hudWindow; bg.appearance = NSAppearance(named: .darkAqua)
        bg.state = .active; bg.wantsLayer = true; bg.layer?.cornerRadius = 18
        bg.addSubview(stack)
        stack.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([stack.leadingAnchor.constraint(equalTo: bg.leadingAnchor), stack.trailingAnchor.constraint(equalTo: bg.trailingAnchor),
                                     stack.topAnchor.constraint(equalTo: bg.topAnchor), stack.bottomAnchor.constraint(equalTo: bg.bottomAnchor)])

        // Below the target, clamped to its screen; above it when there is no room.
        let target = appKit(point)
        let screens = NSScreen.screens
        guard let screen = screens.first(where: { $0.frame.contains(target) }) ?? NSScreen.main ?? screens.first else {
            finish(false)
            return
        }
        let height = max(58, stack.fittingSize.height)
        var frame = CGRect(x: target.x - width / 2, y: target.y - 36 - height, width: width, height: height)
        if frame.minY < screen.visibleFrame.minY { frame.origin.y = target.y + 36 }
        frame.origin.y = max(screen.visibleFrame.minY, min(frame.minY, screen.visibleFrame.maxY - height))
        frame.origin.x = min(max(frame.minX, screen.visibleFrame.minX + 8), screen.visibleFrame.maxX - width - 8)

        let p = NSPanel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        p.isOpaque = false; p.backgroundColor = .clear; p.hasShadow = true
        p.level = .screenSaver
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        p.contentView = bg
        p.orderFrontRegardless()
        panel = p

        let end = ContinuousClock.now.advanced(by: .milliseconds(ms))
        deadline = end
        timer = Timer.scheduledTimer(withTimeInterval: 0.2, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated {
                guard self?.requestID == id else { return }
                let left = ContinuousClock.now.duration(to: end)
                if left <= .zero { self?.finish(false) }
                else { count.stringValue = "\(left.components.seconds + (left.components.attoseconds > 0 ? 1 : 0))s" }
            }
        }
        // Esc cancels even though the target app keeps keyboard focus.
        keyMonitor = NSEvent.addGlobalMonitorForEvents(matching: .keyDown) { [weak self] e in
            if e.keyCode == 53 { Task { @MainActor in if self?.requestID == id { self?.finish(false) } } }
        }
    }

    @objc private func cancelTapped() { finish(false) }
    @objc private func nowTapped() { finish(true) }

    func finish(_ go: Bool) {
        timer?.invalidate(); timer = nil
        if let keyMonitor { NSEvent.removeMonitor(keyMonitor) }
        keyMonitor = nil
        panel?.orderOut(nil); panel = nil
        let accepted = go && deadline.map { ContinuousClock.now < $0 } == true
        requestID = nil; deadline = nil
        continuation?.resume(returning: accepted); continuation = nil
    }
}
