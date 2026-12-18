import AppKit
import Carbon.HIToolbox
import CoreGraphics

public struct InputError: LocalizedError, CustomStringConvertible, Sendable {
    public let message: String
    public init(_ message: String) { self.message = message }
    public var description: String { message }
    public var errorDescription: String? { message }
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

    var interrupted: () -> Bool = { false }
    var frontPID: () -> pid_t? = { NSWorkspace.shared.frontmostApplication?.processIdentifier }

    var restrictedPID: pid_t?
    var focusOwner: () -> pid_t? = {
        let system = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(system, 0.12)
        var raw: CFTypeRef?
        guard AXUIElementCopyAttributeValue(system, kAXFocusedUIElementAttribute as CFString, &raw) == .success,
              let raw, CFGetTypeID(raw) == AXUIElementGetTypeID() else { return nil }
        var pid: pid_t = 0
        guard AXUIElementGetPid(raw as! AXUIElement, &pid) == .success else { return nil }
        return pid
    }

    func checkOwner(_ expected: pid_t?) throws {
        try Task.checkCancellation()
        if let restrictedPID, expected != restrictedPID || focusOwner() != restrictedPID {
            throw InputError("Keyboard focus is outside the shared application or cannot be verified.")
        }
        guard !interrupted(), let expected, frontPID() == expected else {
            throw InputError("Input interrupted or keyboard focus changed. Observe again.")
        }
    }

    private func focusedField(_ pid: pid_t?) -> AXUIElement? {
        guard let pid, AXIsProcessTrusted() else { return nil }
        return ActionRisk.focus(pid)
    }

    static func chunks(_ line: String) -> [[UniChar]] {
        var chunks: [[UniChar]] = []
        var chunk: [UniChar] = []
        for scalar in line.unicodeScalars {
            let units = scalar.utf16
            if chunk.count + units.count > 16 {
                chunks.append(chunk)
                chunk.removeAll(keepingCapacity: true)
            }
            chunk.append(contentsOf: units)
        }
        if !chunk.isEmpty { chunks.append(chunk) }
        return chunks
    }

    public var separatePointer = true {
        willSet { if separatePointer != newValue { releaseAll(); resetPointer() } }
    }
    public var onPress: ((Bool) -> Void)?
    private var position: CGPoint?
    private var dragTarget: PointerDestination?
    func resetPointer() { position = nil }
    public var pointer: CGPoint { position ?? CGEvent(source: nil)?.location ?? .zero }

    private func destination(at p: CGPoint) throws -> PointerDestination? {
        guard separatePointer else { return nil }
        guard let hit = ReviewTarget.windowAt(p), hit.pid == frontPID(),
              restrictedPID == nil || restrictedPID == hit.pid else {
            throw InputError("Separate pointer requires a visible foreground window. Focus the target app first.")
        }
        return PointerDestination(pid: hit.pid, window: hit.window, bounds: hit.bounds)
    }

    private func sendPointer(_ event: CGEvent?, to target: PointerDestination?, beforeDispatch: (() -> Void)? = nil) throws {
        guard let event else { throw InputError("Cannot create pointer event.") }
        guard let target else {
            guard !separatePointer else { throw InputError("Missing pointer target.") }
            beforeDispatch?()
            return post(event)
        }
        try target.encode(event)
        event.flags = heldFlags
        event.setIntegerValueField(.eventSourceUserData, value: Self.tag)
        beforeDispatch?()
        event.postToPid(target.pid)
    }

    /// Human-readable list for the context header, e.g. "shift, left button".
    public var heldDescription: String {
        let parts = heldModifiers.keys.sorted() + heldKeys.keys.sorted() + heldButtons.map { "\($0.rawValue) button" }.sorted()
        return parts.isEmpty ? "none" : parts.joined(separator: ", ")
    }
    var heldKeyNames: [String] { Array(heldModifiers.keys) + Array(heldKeys.keys) }
    public var holdsAnything: Bool { !heldKeys.isEmpty || !heldModifiers.isEmpty || !heldButtons.isEmpty }
    private var heldFlags: CGEventFlags { heldModifiers.values.reduce(CGEventFlags()) { $0.union($1.flag) } }

    private func post(_ event: CGEvent?, extraFlags: CGEventFlags = []) {
        guard let event else { return }
        event.flags = heldFlags.union(extraFlags)
        event.setIntegerValueField(.eventSourceUserData, value: Self.tag)
        event.post(tap: .cghidEventTap)
    }

    private func mouse(_ type: CGEventType, _ p: CGPoint, _ button: CGMouseButton = .left, clicks: Int64 = 1,
                       to target: PointerDestination?, beforeDispatch: (() -> Void)? = nil) throws {
        let e = CGEvent(mouseEventSource: source, mouseType: type, mouseCursorPosition: p, mouseButton: button)
        e?.setIntegerValueField(.mouseEventClickState, value: clicks)
        try sendPointer(e, to: target, beforeDispatch: beforeDispatch)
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

    public func move(to target: CGPoint, speed: Command.Speed? = nil) async throws {
        try await move(to: target, speed: speed, verify: nil)
    }

    // Resolve the foreground window before spending time on another screenshot.
    // The movement loop rechecks it before posting the actual pointer event.
    func approachClick(at point: CGPoint, verify: @escaping () async throws -> Void) async throws {
        try await move(to: point, speed: nil, verify: verify)
    }

    private func move(to target: CGPoint, speed: Command.Speed?, verify: (() async throws -> Void)?) async throws {
        let expected = heldButtons.isEmpty ? try destination(at: target) : nil
        try await verify?()
        try Task.checkCancellation()
        let start = pointer
        let distance = hypot(target.x - start.x, target.y - start.y)
        let reduced = separatePointer && heldButtons.isEmpty && NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
        let duration = Self.duration(distance: distance, speed: reduced ? .fast : speed ?? defaultSpeed)
        let steps = duration == 0 ? 1 : max(4, Int(duration * 120))
        let held = heldButtons.first.map { Self.events(for: $0) }
        // Minimum-jerk easing with a slight arc, so the motion reads as a hand, not a teleport.
        // Drags stay straight so the drop point is exact.
        let normal = distance > 0 ? CGPoint(x: -(target.y - start.y) / distance, y: (target.x - start.x) / distance) : .zero
        let bow = held == nil ? min(40, distance * 0.08) : 0
        for i in 1...steps {
            // Stop means stop: no more pointer events once the task is cancelled.
            try Task.checkCancellation()
            guard !interrupted() else { throw InputError("Pointer movement interrupted.") }
            let t = Double(i) / Double(steps)
            let e = t * t * t * (10 - 15 * t + 6 * t * t)
            let arc = sin(.pi * e) * bow
            let p = i == steps ? target : CGPoint(x: start.x + (target.x - start.x) * e + normal.x * arc,
                                                  y: start.y + (target.y - start.y) * e + normal.y * arc)
            if let held {
                if let dragTarget, frontPID() != dragTarget.pid { throw InputError("Drag lost focus.") }
                try mouse(held.drag, p, held.cg, to: dragTarget)
            } else if !separatePointer || i == steps {
                // Intermediate frames are visual only. Never hover unrelated apps en route.
                guard try destination(at: p) == expected else { throw InputError("Pointer target changed during movement.") }
                try mouse(.mouseMoved, p, to: expected)
            }
            if separatePointer { position = p }
            onPointer?(p)
            if i < steps { try? await Task.sleep(nanoseconds: UInt64(duration / Double(steps) * 1e9)) }
        }
    }

    /// Clicks at the current pointer position.
    public func click(button: Command.Button = .left, count: Int = 1) async throws {
        try await click(button: button, count: count, beforeDispatch: nil)
    }

    func click(button: Command.Button, count: Int, beforeDispatch: (() -> Void)?) async throws {
        if heldButtons.contains(button) { throw InputError("The \(button.rawValue) button is already held. Use release before clicking it.") }
        let p = pointer
        let ev = Self.events(for: button)
        let target = try destination(at: p)
        for i in 1...max(1, count) {
            try Task.checkCancellation()   // never between down and up
            guard try destination(at: p) == target else { throw InputError("Click target changed.") }
            guard !interrupted() else { throw InputError("Click interrupted.") }
            try mouse(ev.down, p, ev.cg, clicks: Int64(i), to: target, beforeDispatch: i == 1 ? beforeDispatch : nil)
            onPress?(true)
            try? await Task.sleep(nanoseconds: 30_000_000)
            try mouse(ev.up, p, ev.cg, clicks: Int64(i), to: target)
            onPress?(false)
            if i < count { try? await Task.sleep(nanoseconds: 60_000_000) }
        }
    }

    public func click(_ p: CGPoint, button: Command.Button = .left, count: Int = 1) async throws {
        try await move(to: p)
        try await Task.sleep(nanoseconds: 70_000_000) // let hover state settle before pressing
        guard hypot(pointer.x - p.x, pointer.y - p.y) <= 4 else {
            throw InputError("Pointer did not reach the requested target.")
        }
        try await click(button: button, count: count)
    }

    public func drag(from a: CGPoint, to b: CGPoint, beforeDown: () throws -> Void = {}) async throws {
        try await move(to: a)
        try Task.checkCancellation()
        guard hypot(pointer.x - a.x, pointer.y - a.y) <= 4 else { throw InputError("Drag target changed.") }
        try beforeDown()
        try hold("left")
        defer { releaseAll() }
        try? await Task.sleep(nanoseconds: 90_000_000)
        try await move(to: b, speed: .deliberate)
        try? await Task.sleep(nanoseconds: 60_000_000)
        try Task.checkCancellation()
    }

    public func scroll(at p: CGPoint, direction: Command.Direction, notches: Int) async throws {
        try await move(to: p)
        let (dy, dx): (Int32, Int32) = switch direction {
        case .up: (3, 0); case .down: (-3, 0); case .left: (0, 3); case .right: (0, -3)
        }
        try await wheel(steps: notches, units: .line, dy: dy, dx: dx)
    }

    private func wheel(steps: Int, units: CGScrollEventUnit, dy: Int32, dx: Int32) async throws {
        let p = pointer
        let target = try destination(at: p)
        func send(_ phase: Int64, _ y: Int32, _ x: Int32) throws {
            let event = CGEvent(scrollWheelEvent2Source: source, units: units, wheelCount: 2, wheel1: y, wheel2: x, wheel3: 0)
            event?.location = p
            if target != nil { event?.setIntegerValueField(.scrollWheelEventScrollPhase, value: phase) }
            try sendPointer(event, to: target)
        }
        var began = false
        defer { if began, target != nil { try? send(4, 0, 0) } }
        for index in 0..<steps {
            try Task.checkCancellation()
            guard !interrupted() else { throw InputError("Scroll interrupted.") }
            guard try destination(at: p) == target else { throw InputError("Scroll target changed.") }
            try send(index == 0 ? 1 : 2, dy, dx)
            began = true
            try await Task.sleep(nanoseconds: units == .line ? 30_000_000 : 16_000_000)
        }
    }

    /// Pixel scroll at the pointer; positive = content moves so you see further down/right.
    public func scroll(pixelsDown dy: Double, right dx: Double) async throws {
        let steps = max(1, Int(max(abs(dy), abs(dx)) / 60))
        try await wheel(steps: steps, units: .pixel, dy: Int32(-dy / Double(steps)), dx: Int32(-dx / Double(steps)))
    }

    // MARK: keys

    public func hold(_ name: String) throws {
        try Task.checkCancellation()
        guard !interrupted() else { throw InputError("Input interrupted.") }
        if let button = Command.Button(rawValue: name) {
            guard heldButtons.isEmpty else { throw InputError("\(name) is already held. Use release before holding it again.") }
            let ev = Self.events(for: button)
            let target = try destination(at: pointer)
            try mouse(ev.down, pointer, ev.cg, to: target)
            dragTarget = target
            onPress?(true)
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
        for button in heldButtons { let ev = Self.events(for: button); try? mouse(ev.up, p, ev.cg, to: dragTarget); onPress?(false) }
        dragTarget = nil
        heldButtons.removeAll()
        for (_, code) in heldKeys { post(CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false)) }
        heldKeys.removeAll()
        for name in heldModifiers.keys.sorted().reversed() {
            let m = heldModifiers.removeValue(forKey: name)!
            post(CGEvent(keyboardEventSource: source, virtualKey: m.code, keyDown: false))
        }
    }

    public func press(_ keys: [String], count: Int = 1) async throws {
        try await press(keys, count: count, beforeDispatch: nil)
    }

    func press(_ keys: [String], count: Int, beforeDispatch: (() -> Void)?) async throws {
        var mods: [(code: CGKeyCode, flag: CGEventFlags)] = []
        var main: CGKeyCode?
        for k in keys {
            if let m = KeyMap.modifier(k) { mods.append(m) }
            else if let c = KeyMap.code(k) {
                guard main == nil else { throw InputError("Press one non-modifier key at a time.") }
                main = c
            }
            else { throw InputError("Unknown key \(k).") }
        }
        guard let main else { throw InputError("No key to press.") }
        if let held = heldKeys.first(where: { $0.value == main }) {
            throw InputError("\(held.key) is already held. Use release before tapping it.")
        }
        let all = mods.reduce(CGEventFlags()) { $0.union($1.flag) }
        let owner = frontPID()
        for i in 0..<count {
            try checkOwner(owner)   // never between key down and key up
            guard let keyDown = CGEvent(keyboardEventSource: source, virtualKey: main, keyDown: true) else {
                throw InputError("Cannot create keyboard event.")
            }
            if i == 0 { beforeDispatch?() }
            var down = CGEventFlags()
            for m in mods {
                down.insert(m.flag)
                post(CGEvent(keyboardEventSource: source, virtualKey: m.code, keyDown: true), extraFlags: down)
            }
            post(keyDown, extraFlags: all)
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
        let owner = frontPID()
        try checkOwner(owner)
        let field = focusedField(owner)
        func validateTarget() throws {
            try checkOwner(owner)
            guard !IsSecureEventInputEnabled() else { throw InputError("Secure input is active.") }
            if let field {
                guard let current = focusedField(owner) else {
                    throw InputError("Unable to verify focus. Inspect partial text before continuing.")
                }
                guard field != current else { return }
                throw InputError("The focused field changed during typing. Check the partial text.")
            }
        }
        let previous = InputSource.selectASCII()
        defer { if let previous { InputSource.restore(previous) } }
        if previous != nil { try await Task.sleep(nanoseconds: 80_000_000) }
        for (index, line) in text.components(separatedBy: "\n").enumerated() {
            if index > 0 {
                try validateTarget()
                try await press(["return"])
            }
            for chunk in Self.chunks(line) {
                try validateTarget()
                for down in [true, false] {
                    let e = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: down)
                    chunk.withUnsafeBufferPointer { e?.keyboardSetUnicodeString(stringLength: $0.count, unicodeString: $0.baseAddress) }
                    post(e)
                }
                try await Task.sleep(nanoseconds: 10_000_000)
            }
        }
        if previous != nil { try await Task.sleep(nanoseconds: 150_000_000) }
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
