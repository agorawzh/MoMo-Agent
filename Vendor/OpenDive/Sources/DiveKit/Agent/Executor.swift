import AppKit

public struct LineResult: CustomStringConvertible, Sendable {
    public let line: String
    public let ok: Bool
    public let note: String?
    public var description: String { (ok ? "✓ " : "✗ ") + line + (note.map { " → " + $0 } ?? "") }
}

public struct BatchResult: Sendable {
    public var results: [LineResult] = []
    public var finished: String?
    public var said: [String] = []
    public var touchedDesktop = false
    public var failed: Bool { results.contains { !$0.ok } }
    public var report: String { results.map(\.description).joined(separator: "\n") }
}

/// A drawing mapped to desktop points, for the overlay (never captured).
public enum InkEvent: Sendable {
    public enum Shape: Sendable {
        case rect(CGRect)
        case circle(center: CGPoint, radius: CGFloat)
        case line(CGPoint, CGPoint)
        case arrow(CGPoint, CGPoint)
        case label(CGPoint, String)
    }
    case add(Shape, color: String, id: String?)
    case clear(id: String?)
}

/// Runs command lines against the desktop. Semantics: lines run in order,
/// the first failure skips the rest and releases everything held, and user input
/// interrupts the batch.
@MainActor public final class Executor {
    public let input: InputDriver
    public var log: TaskLog?
    /// Status line for the HUD.
    public var onStatus: ((String) -> Void)?
    /// `say` lines, shown in the caption bubble.
    public var onSay: ((String) -> Void)?
    /// `confirm`: show TEXT at a desktop point for MS; return false if the user cancelled.
    public var onConfirm: ((String, CGPoint, Int) async -> Bool)?
    /// Drawings for the user only.
    public var onInk: ((InkEvent) -> Void)?
    /// Set by the takeover monitor when the user clicks or types.
    public var userInterrupted = false
    /// Grid point of the last click/drag/scroll — where keyboard input most likely lands.
    public private(set) var focus: (x: Double, y: Double)?
    /// Recently executed lines, for the "Confirmed commands" context.
    public private(set) var confirmed: [String] = []

    public init(input: InputDriver? = nil) { self.input = input ?? InputDriver() }

    // MARK: quiet periods
    //  • after you move the mouse: extra time before clicks and drag starts can resume
    //  • after you click, drag, or scroll: extra time before any command can resume
    //  • after key or modifier input: extra time before keyboard commands, clicks, and drag starts

    public enum UserActivity: Sendable { case pointer, button, key }
    public struct QuietPeriods: Sendable {
        public var pointer = 0.5, button = 1.0, key = 0.8
        public init() {}
    }
    public var quiet = QuietPeriods()
    private var lastPointer = -Double.infinity, lastButton = -Double.infinity, lastKey = -Double.infinity

    public func noteUser(_ activity: UserActivity) {
        let now = ProcessInfo.processInfo.systemUptime
        switch activity {
        case .pointer: lastPointer = now
        case .button: lastButton = now
        case .key: lastKey = now
        }
    }

    private func quietUntil(_ command: Command) -> Double {
        let clicks: Bool, keys: Bool
        switch command {
        case .click, .drag: clicks = true; keys = false
        case .hold(let what): clicks = Command.Button(rawValue: what) != nil; keys = !clicks
        case .type, .press, .url: clicks = false; keys = true
        default: clicks = false; keys = false
        }
        var until = lastButton + quiet.button
        if clicks { until = max(until, lastPointer + quiet.pointer) }
        if clicks || keys { until = max(until, lastKey + quiet.key) }
        return until
    }

    /// Waits until the user has been quiet long enough for this command (up to 20 s).
    private func waitForQuiet(_ command: Command) async throws {
        guard command.touchesDesktop else { return }
        let deadline = ProcessInfo.processInfo.systemUptime + 20
        while true {
            let now = ProcessInfo.processInfo.systemUptime
            let until = quietUntil(command)
            if until <= now { return }
            if now > deadline || Task.isCancelled { throw InputError("Blocked or interrupted by user input.") }
            try? await Task.sleep(nanoseconds: UInt64(min(0.2, until - now) * 1e9))
        }
    }

    public func run(_ lines: [String], on frame: Frame, step: Int) async -> BatchResult {
        var batch = BatchResult()
        var skipping = false
        func skipRest() {
            skipping = true
            if input.holdsAnything { input.releaseAll() }
        }
        for line in lines {
            if Task.isCancelled { break }
            guard let parsed = CommandParser.parse(line) else { continue }
            if skipping { batch.results.append(.init(line: line, ok: false, note: "skipped")); continue }
            switch parsed {
            case .failure(let error):
                batch.results.append(.init(line: line, ok: false, note: error.message)); skipRest()
                log?.event("command", ["step": step, "line": line, "ok": false, "note": error.message, "ms": 0])
            case .success(.ignored):
                batch.results.append(.init(line: line, ok: false, note: "not a command; ignored"))
            case .success(let command):
                onStatus?(line)
                let started = Date()
                do {
                    try await waitForQuiet(command)
                    let note = try await execute(command, frame: frame, batch: &batch)
                    batch.results.append(.init(line: line, ok: true, note: note))
                    if command.touchesDesktop { batch.touchedDesktop = true }
                    remember(line)
                } catch {
                    batch.results.append(.init(line: line, ok: false, note: "\(error)")); skipRest()
                }
                log?.event("command", ["step": step, "line": line, "ok": batch.results.last!.ok,
                                       "note": batch.results.last!.note ?? "", "ms": Int(Date().timeIntervalSince(started) * 1000)])
                if batch.finished != nil { return batch }
                if userInterrupted && !skipping {
                    skipRest()
                    batch.results.append(.init(line: "(remaining commands)", ok: false, note: "Blocked or interrupted by user input."))
                }
            }
        }
        if skipping, batch.results.contains(where: { $0.note == "skipped" }) {
            batch.results.append(.init(line: "(rest of reply)", ok: false,
                                       note: "The rest of the reply was skipped. All held keys, modifiers, and mouse buttons were released."))
        }
        return batch
    }

    private func remember(_ line: String) {
        confirmed.append(line)
        if confirmed.count > 12 { confirmed.removeFirst(confirmed.count - 12) }
    }

    public func reset() {
        confirmed.removeAll(); focus = nil; userInterrupted = false
        input.releaseAll()
        onInk?(.clear(id: nil))
    }

    private func execute(_ command: Command, frame: Frame, batch: inout BatchResult) async throws -> String? {
        switch command {
        case .open(let name):
            focus = nil
            return try await AppLauncher.open(name)
        case .url(let address):
            try await input.press(["cmd", "l"])
            try? await Task.sleep(nanoseconds: 150_000_000)
            try await input.press(["cmd", "a"])
            try await input.type(address)
            try await input.press(["return"])
            return NSWorkspace.shared.frontmostApplication?.localizedName.map { "sent to \($0)" }
        case .click(let x, let y, let button, let count):
            if let x, let y {
                let p = frame.point(x, y)
                try refuseOwnWindow(at: p)
                try await input.click(p, button: button, count: count)
                focus = (x, y)
            } else {
                try refuseOwnWindow(at: input.pointer)
                try await input.click(button: button, count: count)
                focus = frame.grid(input.pointer).map { (Double($0.x), Double($0.y)) }
            }
            return NSWorkspace.shared.frontmostApplication?.localizedName.map { "frontmost: \($0)" }
        case .move(let x, let y, let speed):
            await input.move(to: frame.point(x, y), speed: speed); return nil
        case .moveBy(let dx, let dy, let speed):
            let scale = frame.bounds.width / 1000, scaleY = frame.bounds.height / 1000
            let p = input.pointer
            let target = CGPoint(x: min(max(p.x + dx * scale, frame.bounds.minX), frame.bounds.maxX - 1),
                                 y: min(max(p.y + dy * scaleY, frame.bounds.minY), frame.bounds.maxY - 1))
            await input.move(to: target, speed: speed); return nil
        case .drag(let x1, let y1, let x2, let y2):
            try await input.drag(from: frame.point(x1, y1), to: frame.point(x2, y2)); focus = (x2, y2); return nil
        case .scroll(let x, let y, let direction, let n):
            await input.scroll(at: frame.point(x, y), direction: direction, notches: n); focus = (x, y); return nil
        case .scrollBy(let dy, let dx):
            await input.scroll(pixelsDown: dy * frame.bounds.height / 1000, right: dx * frame.bounds.width / 1000); return nil
        case .type(let text):
            try await input.type(text); return nil
        case .press(let keys, let count):
            try await input.press(keys, count: count); return nil
        case .hold(let what):
            try input.hold(what); return "held: \(input.heldDescription)"
        case .release:
            input.releaseAll(); return nil
        case .wait(let ms):
            try? await Task.sleep(nanoseconds: UInt64(ms) * 1_000_000); return nil
        case .display(let id):
            guard let d = ScreenCapture.displays().first(where: { $0.id == id }) else {
                throw InputError("No display \(id). Use an ID from the display list.")
            }
            await input.move(to: CGPoint(x: d.frame.midX, y: d.frame.midY), speed: .fast)
            focus = nil
            return "the next screenshot shows display \(id)"
        case .confirm(let ms, let x, let y, let text):
            guard let onConfirm else { return "no reviewer; continuing" }
            let go = await onConfirm(text, frame.point(x, y), ms)
            if !go { throw InputError("The user cancelled: \(text). Do not do it; ask what they want instead.") }
            return "user did not cancel"
        case .ink(let ink):
            onInk?(.add(map(ink.shape, frame), color: ink.color, id: ink.id)); return nil
        case .inkClear(let id):
            onInk?(.clear(id: id)); return nil
        case .say(let text):
            batch.said.append(text); onSay?(text); return nil
        case .done(let summary):
            batch.finished = summary.isEmpty ? "Done" : summary; return nil
        case .ignored:
            return nil
        }
    }

    private func map(_ shape: Ink.Shape, _ frame: Frame) -> InkEvent.Shape {
        switch shape {
        case .rect(let x1, let y1, let x2, let y2):
            let a = frame.point(x1, y1), b = frame.point(x2, y2)
            return .rect(CGRect(x: min(a.x, b.x), y: min(a.y, b.y), width: abs(a.x - b.x), height: abs(a.y - b.y)))
        case .circle(let cx, let cy, let r):
            return .circle(center: frame.point(cx, cy), radius: r * frame.bounds.width / 1000)
        case .line(let x1, let y1, let x2, let y2): return .line(frame.point(x1, y1), frame.point(x2, y2))
        case .arrow(let x1, let y1, let x2, let y2): return .arrow(frame.point(x1, y1), frame.point(x2, y2))
        case .label(let x, let y, let text): return .label(frame.point(x, y), text)
        }
    }

    /// Clicking OpenDive's own panel would steal focus from the target app.
    private func refuseOwnWindow(at p: CGPoint) throws {
        let own = ProcessInfo.processInfo.processIdentifier
        let clickThrough = Set(NSApp?.windows.filter { $0.ignoresMouseEvents }.map { CGWindowID($0.windowNumber) } ?? [])
        let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        for info in list {
            if let n = info[kCGWindowNumber as String] as? CGWindowID, clickThrough.contains(n) { continue }
            guard (info[kCGWindowLayer as String] as? Int ?? 0) < 1000,
                  let b = info[kCGWindowBounds as String] as? [String: CGFloat],
                  CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0).contains(p) else { continue }
            if info[kCGWindowOwnerPID as String] as? Int32 == own, (info[kCGWindowAlpha as String] as? Double ?? 1) > 0.05 {
                throw InputError("That point is covered by OpenDive's own panel. Choose another point.")
            }
            return
        }
    }
}
