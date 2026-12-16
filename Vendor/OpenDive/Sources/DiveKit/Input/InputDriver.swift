import AppKit
import Carbon.HIToolbox
import CoreGraphics

public struct InputError: Error, CustomStringConvertible, Sendable {
    public let message: String
    public init(_ message: String) { self.message = message }
    public var description: String { message }
}

/// Posts synthetic HID events and tracks what is held (hold/release model).
///
/// Main-actor isolated on purpose: the Text Input Sources (TIS) API hangs when it is
/// called from a background executor, and typing needs it to bypass input methods.
/// Every event carries `InputDriver.tag` so the takeover monitor can tell our input
/// from the user's.
@MainActor public final class InputDriver {
    public static let tag: Int64 = 0x4F50_454E_4449_5645 // "OPENDIVE"
    private let source = CGEventSource(stateID: .privateState)
    /// Called with every pointer position we move to (drives the on-screen companion).
    public var onPointer: ((CGPoint) -> Void)?
    /// Default pointer speed for `move` without SPEED.
    public var defaultSpeed: Command.Speed = .balanced

    private var heldKeys: [String: CGKeyCode] = [:]
    private var heldModifiers: [String: (code: CGKeyCode, flag: CGEventFlags)] = [:]
    private var heldButtons: Set<Command.Button> = []

    public init() {}

    public var pointer: CGPoint { CGEvent(source: nil)?.location ?? .zero }

    /// Human-readable list for the context header, e.g. "shift, left button".
    public var heldDescription: String {
        let parts = heldModifiers.keys.sorted() + heldKeys.keys.sorted() + heldButtons.map { "\($0.rawValue) button" }.sorted()
        return parts.isEmpty ? "none" : parts.joined(separator: ", ")
    }
    public var holdsAnything: Bool { !heldKeys.isEmpty || !heldModifiers.isEmpty || !heldButtons.isEmpty }
    private var heldFlags: CGEventFlags { heldModifiers.values.reduce(CGEventFlags()) { $0.union($1.flag) } }

    private func post(_ event: CGEvent?, extraFlags: CGEventFlags = []) {
        guard let event else { return }
        event.flags = heldFlags.union(extraFlags)
        event.setIntegerValueField(.eventSourceUserData, value: Self.tag)
        event.post(tap: .cghidEventTap)
    }

    private func mouse(_ type: CGEventType, _ p: CGPoint, _ button: CGMouseButton = .left, clicks: Int64 = 1) {
        let e = CGEvent(mouseEventSource: source, mouseType: type, mouseCursorPosition: p, mouseButton: button)
        e?.setIntegerValueField(.mouseEventClickState, value: clicks)
        post(e)
    }

    private static func events(for button: Command.Button) -> (down: CGEventType, up: CGEventType, drag: CGEventType, cg: CGMouseButton) {
        switch button {
        case .left: return (.leftMouseDown, .leftMouseUp, .leftMouseDragged, .left)
        case .right: return (.rightMouseDown, .rightMouseUp, .rightMouseDragged, .right)
        case .middle: return (.otherMouseDown, .otherMouseUp, .otherMouseDragged, .center)
        }
    }

    // MARK: pointer

    /// Motion duration: T = (600 / rate) · ln(1 + d/150) / ln 5, capped at 1.2 s.
    nonisolated public static func motionDuration(distance: Double, rate: Double = 2400) -> Double {
        guard distance > 1 else { return 0 }
        return min(1.2, (600 / rate) * log(1 + distance / 150) / log(5))
    }

    nonisolated public static func duration(distance: Double, speed: Command.Speed) -> Double {
        switch speed {
        case .fast: return 0
        case .balanced: return motionDuration(distance: distance, rate: 2400)
        case .deliberate: return motionDuration(distance: distance, rate: 900)
        case .pointsPerSecond(let v): return min(3, distance / v)
        }
    }

    public func move(to target: CGPoint, speed: Command.Speed? = nil) async {
        let start = pointer
        let distance = hypot(target.x - start.x, target.y - start.y)
        let duration = Self.duration(distance: distance, speed: speed ?? defaultSpeed)
        let steps = duration == 0 ? 1 : max(4, Int(duration * 120))
        let held = heldButtons.first.map { Self.events(for: $0) }
        // Minimum-jerk easing with a slight arc, so the motion reads as a hand, not a teleport.
        // Drags stay straight so the drop point is exact.
        let normal = distance > 0 ? CGPoint(x: -(target.y - start.y) / distance, y: (target.x - start.x) / distance) : .zero
        let bow = held == nil ? min(40, distance * 0.08) : 0
        for i in 1...steps {
            // Stop means stop: no more pointer events once the task is cancelled.
            if Task.isCancelled { return }
            let t = Double(i) / Double(steps)
            let e = t * t * t * (10 - 15 * t + 6 * t * t)
            let arc = sin(.pi * e) * bow
            let p = i == steps ? target : CGPoint(x: start.x + (target.x - start.x) * e + normal.x * arc,
                                                  y: start.y + (target.y - start.y) * e + normal.y * arc)
            if let held { mouse(held.drag, p, held.cg) } else { mouse(.mouseMoved, p) }
            onPointer?(p)
            if i < steps { try? await Task.sleep(nanoseconds: UInt64(duration / Double(steps) * 1e9)) }
        }
    }

    /// Clicks at the current pointer position.
    public func click(button: Command.Button = .left, count: Int = 1) async throws {
        if heldButtons.contains(button) { throw InputError("The \(button.rawValue) button is already held. Use release before clicking it.") }
        let p = pointer
        let ev = Self.events(for: button)
        for i in 1...max(1, count) {
            try Task.checkCancellation()   // never between down and up
            mouse(ev.down, p, ev.cg, clicks: Int64(i))
            try? await Task.sleep(nanoseconds: 30_000_000)
            mouse(ev.up, p, ev.cg, clicks: Int64(i))
            if i < count { try? await Task.sleep(nanoseconds: 60_000_000) }
        }
    }

    public func click(_ p: CGPoint, button: Command.Button = .left, count: Int = 1) async throws {
        await move(to: p)
        try await Task.sleep(nanoseconds: 70_000_000) // let hover state settle before pressing
        try await click(button: button, count: count)
    }

    public func drag(from a: CGPoint, to b: CGPoint) async throws {
        await move(to: a)
        try Task.checkCancellation()
        try hold("left")
        try? await Task.sleep(nanoseconds: 90_000_000)
        await move(to: b, speed: .deliberate)
        try? await Task.sleep(nanoseconds: 60_000_000)
        releaseAll()
    }

    public func scroll(at p: CGPoint, direction: Command.Direction, notches: Int) async {
        await move(to: p)
        let (dy, dx): (Int32, Int32) = switch direction {
        case .up: (3, 0); case .down: (-3, 0); case .left: (0, 3); case .right: (0, -3)
        }
        for _ in 0..<notches {
            if Task.isCancelled { return }
            let e = CGEvent(scrollWheelEvent2Source: source, units: .line, wheelCount: 2, wheel1: dy, wheel2: dx, wheel3: 0)
            e?.location = p
            post(e)
            try? await Task.sleep(nanoseconds: 30_000_000)
        }
    }

    /// Pixel scroll at the pointer; positive = content moves so you see further down/right.
    public func scroll(pixelsDown dy: Double, right dx: Double) async {
        let steps = max(1, Int(max(abs(dy), abs(dx)) / 60))
        for _ in 0..<steps {
            if Task.isCancelled { return }
            let e = CGEvent(scrollWheelEvent2Source: source, units: .pixel, wheelCount: 2,
                            wheel1: Int32(-dy / Double(steps)), wheel2: Int32(-dx / Double(steps)), wheel3: 0)
            e?.location = pointer
            post(e)
            try? await Task.sleep(nanoseconds: 16_000_000)
        }
    }

    // MARK: keys

    public func hold(_ name: String) throws {
        if let button = Command.Button(rawValue: name) {
            guard !heldButtons.contains(button) else { throw InputError("\(name) is already held. Use release before holding it again.") }
            let ev = Self.events(for: button)
            mouse(ev.down, pointer, ev.cg)
            heldButtons.insert(button)
        } else if let m = KeyMap.modifier(name) {
            guard heldModifiers[name] == nil else { throw InputError("\(name) is already held.") }
            heldModifiers[name] = m
            post(CGEvent(keyboardEventSource: source, virtualKey: m.code, keyDown: true))
        } else if let code = KeyMap.code(name) {
            guard heldKeys[name] == nil else { throw InputError("\(name) is already held.") }
            heldKeys[name] = code
            post(CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: true))
        } else {
            throw InputError("Unknown key \(name).")
        }
    }

    /// Releases every held key, modifier and mouse button. Safe to call any time.
    public func releaseAll() {
        let p = pointer
        for button in heldButtons { let ev = Self.events(for: button); mouse(ev.up, p, ev.cg) }
        heldButtons.removeAll()
        for (_, code) in heldKeys { post(CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false)) }
        heldKeys.removeAll()
        for name in heldModifiers.keys.sorted().reversed() {
            let m = heldModifiers.removeValue(forKey: name)!
            post(CGEvent(keyboardEventSource: source, virtualKey: m.code, keyDown: false))
        }
    }

    public func press(_ keys: [String], count: Int = 1) async throws {
        var mods: [(code: CGKeyCode, flag: CGEventFlags)] = []
        var main: CGKeyCode?
        for k in keys {
            if let m = KeyMap.modifier(k) { mods.append(m) }
            else if let c = KeyMap.code(k) { main = c }
            else { throw InputError("Unknown key \(k).") }
        }
        guard let main else { throw InputError("No key to press.") }
        if let held = heldKeys.first(where: { $0.value == main }) {
            throw InputError("\(held.key) is already held. Use release before tapping it.")
        }
        let all = mods.reduce(CGEventFlags()) { $0.union($1.flag) }
        for i in 0..<count {
            try Task.checkCancellation()   // never between key down and key up
            var down = CGEventFlags()
            for m in mods {
                down.insert(m.flag)
                post(CGEvent(keyboardEventSource: source, virtualKey: m.code, keyDown: true), extraFlags: down)
            }
            post(CGEvent(keyboardEventSource: source, virtualKey: main, keyDown: true), extraFlags: all)
            try? await Task.sleep(nanoseconds: 25_000_000)
            post(CGEvent(keyboardEventSource: source, virtualKey: main, keyDown: false), extraFlags: all)
            for m in mods.reversed() {
                down.remove(m.flag)
                post(CGEvent(keyboardEventSource: source, virtualKey: m.code, keyDown: false), extraFlags: down)
            }
            // Allow the focused app to process each repeat.
            if i < count - 1 { try? await Task.sleep(nanoseconds: 140_000_000) }
        }
        try? await Task.sleep(nanoseconds: 40_000_000)
    }

    /// Types literal text as Unicode key events. Input methods (Pinyin, Japanese…)
    /// would intercept them, so an ASCII layout is selected while typing.
    public func type(_ text: String) async throws {
        if IsSecureEventInputEnabled() { throw InputError("A password field has secure input on. Ask the user to type it.") }
        if !heldModifiers.isEmpty || !heldKeys.isEmpty { throw InputError("Keys are held (\(heldDescription)). Use release before typing text.") }
        let previous = InputSource.selectASCII()
        if previous != nil { try? await Task.sleep(nanoseconds: 80_000_000) }
        // On stop, put the user's input source back right away.
        defer { if Task.isCancelled, let previous { InputSource.restore(previous) } }
        for (index, line) in text.components(separatedBy: "\n").enumerated() {
            if index > 0 { try await press(["return"]) }
            var chunk: [UniChar] = []
            func flush() {
                guard !chunk.isEmpty else { return }
                for down in [true, false] {
                    let e = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: down)
                    chunk.withUnsafeBufferPointer { e?.keyboardSetUnicodeString(stringLength: $0.count, unicodeString: $0.baseAddress) }
                    post(e)
                }
                chunk.removeAll()
            }
            for unit in line.utf16 {
                if Task.isCancelled { throw CancellationError() }
                chunk.append(unit)
                if chunk.count >= 16 { flush(); try? await Task.sleep(nanoseconds: 10_000_000) }
            }
            flush()
        }
        if let previous, !Task.isCancelled {
            // Restore only after the queued key events have been delivered.
            try? await Task.sleep(nanoseconds: 150_000_000)
            InputSource.restore(previous)
        }
    }
}

@MainActor enum InputSource {
    static func selectASCII() -> TISInputSource? {
        guard let current = TISCopyCurrentKeyboardInputSource()?.takeRetainedValue(), !isPlainLayout(current),
              let ascii = TISCopyCurrentASCIICapableKeyboardInputSource()?.takeRetainedValue() else { return nil }
        TISSelectInputSource(ascii)
        return current
    }
    static func restore(_ source: TISInputSource) { TISSelectInputSource(source) }

    /// Input methods such as Pinyin report ASCII-capable but still intercept keys,
    /// so only a plain keyboard layout counts.
    private static func isPlainLayout(_ source: TISInputSource) -> Bool {
        guard let rawType = TISGetInputSourceProperty(source, kTISPropertyInputSourceType) else { return false }
        let type = Unmanaged<CFString>.fromOpaque(rawType).takeUnretainedValue() as String
        return type == (kTISTypeKeyboardLayout as String)
    }
}
