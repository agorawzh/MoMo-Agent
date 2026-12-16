import AppKit

final class CircleButton: NSView {
    private let action: () -> Void
    private let image: NSImageView
    private var hover = false { didSet { needsDisplay = true } }

    init(symbol: String, diameter: CGFloat, action: @escaping () -> Void) {
        self.action = action
        let img = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)!
            .withSymbolConfiguration(.init(pointSize: diameter * 0.42, weight: .semibold))!
        image = NSImageView(image: img)
        image.contentTintColor = NSColor(white: 0.3, alpha: 1)
        super.init(frame: NSRect(x: 0, y: 0, width: diameter, height: diameter))
        wantsLayer = true
        layer?.shadowColor = NSColor.black.cgColor
        layer?.shadowOpacity = 0.18; layer?.shadowRadius = 5; layer?.shadowOffset = CGSize(width: 0, height: -1)
        image.frame = bounds
        image.imageScaling = .scaleNone
        addSubview(image)
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect], owner: self))
    }
    required init?(coder: NSCoder) { fatalError() }

    override func draw(_ dirtyRect: NSRect) {
        let r = bounds.insetBy(dx: 0.5, dy: 0.5)
        (hover ? NSColor(white: 0.97, alpha: 1) : NSColor(white: 1, alpha: 0.94)).setFill()
        let p = NSBezierPath(ovalIn: r); p.fill()
        NSColor.black.withAlphaComponent(0.1).setStroke(); p.lineWidth = 0.5; p.stroke()
    }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseEntered(with event: NSEvent) { hover = true }
    override func mouseExited(with event: NSEvent) { hover = false }
    override func mouseDown(with event: NSEvent) {}
    override func mouseUp(with event: NSEvent) {
        if bounds.contains(convert(event.locationInWindow, from: nil)) { action() }
    }
}

/// Decoration that never takes clicks.
final class PassThroughView: NSView {
    override func hitTest(_ point: NSPoint) -> NSView? { nil }
}

/// Background that drags its window (the composer can be moved anywhere).
final class DragView: NSView {
    override var mouseDownCanMoveWindow: Bool { true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}
