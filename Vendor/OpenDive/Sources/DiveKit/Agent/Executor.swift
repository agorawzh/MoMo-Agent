import AppKit
import Carbon.HIToolbox
import FreefallCore

public struct LineResult: CustomStringConvertible, Sendable {
    public let line: String
    public let ok: Bool
    public let note: String?
    public var description: String { (ok ? "✓ " : "✗ ") + line + (note.map { " → " + $0 } ?? "") }
}

public struct BatchResult: Sendable {
    public var results: [LineResult] = []
    var uncertainElementAction = false
    public var finished: String?
    public var said: [String] = []
    public var touchedDesktop = false
    // Explicit waits at the end of a batch already give the UI time to update.
    var lastActionAt: TimeInterval?
    public var displayPreview: CGDirectDisplayID?
    // An execution error alone cannot establish that no input was posted.
    var outcomes: [String] {
        results.map { result in
            if !result.ok { return result.note == "skipped" ? "skipped" : "unknown" }
            guard case .success(let command)? = CommandParser.parse(result.line) else { return "unknown" }
            return command.touchesDesktop ? "dispatched" : "observe"
        }
    }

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
    public private(set) var pendingOutcome = false
    /// Set by the paired MoMo host only while its validated task owns the input lease.
    public var taskAuthorization: (() -> Bool)?
    public var onOutcomePending: ((Bool) -> Void)?
    public var onElementAction: ((String) -> Void)?

    func recordOutcome(pending: Bool) {
        pendingOutcome = pending
        onOutcomePending?(pending)
        log?.event(pending ? "approvedDispatchPending" : "outcomeReviewed")
    }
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
    private var reviewID: UUID?
    var reviewing: Bool { reviewID != nil }
    /// Grid point of the last click/drag/scroll — where keyboard input most likely lands.
    public private(set) var focus: (x: Double, y: Double)?
    /// Recently executed lines, for the "Confirmed commands" context.
    public private(set) var confirmed: [String] = []

    var inspectFrame: (Frame, pid_t?) async throws -> Frame = { previous, application in
        try await ScreenCapture.capture(display: previous.displayID, application: application)
    }

    // Compare against the actual frame delivered to the model, including after a review.
    private func checkTarget(_ point: CGPoint, on frame: Frame) async throws {
        // A local script can compare captured pixels directly without encoding JPEG.
        guard frame.image != nil || !frame.jpeg.isEmpty else { throw InputError("Missing target image.") }
        guard let grid = frame.grid(point) else { throw InputError("Target outside observation.") }
        let fresh = try await inspectFrame(frame, sharedApp?.processIdentifier)
        try Task.checkCancellation()
        guard !userInterrupted, fresh.frontPID == frame.frontPID,
              let delta = FrameDiff.change(frame, fresh, region: FrameDiff.region(
                around: Double(grid.x), Double(grid.y), radius: 36)), delta < 9 else {
            throw InputError("Target changed. Observe again before acting.")
        }
        log?.event("targetCheck", ["ageMs": Int((fresh.capturedAt - frame.capturedAt) * 1000), "value": delta])
    }

    var reviewTarget: (CGPoint) -> ReviewTarget? = { ReviewTarget.current(at: $0) }
    var riskyButton = ActionRisk.requiresApproval
    var displays = ScreenCapture.displays
    var sharedApp: NSRunningApplication? { didSet { input.restrictedPID = sharedApp?.processIdentifier } }
    var sharedDisplay: CGDirectDisplayID?
    var approvalTime = { ContinuousClock.now }
    var pointerDisplay = ScreenCapture.displayUnderPointer
    var dispatchType: (String) async throws -> Void
    var dispatchPress: ([String], Int, (() -> Void)?) async throws -> Void
    private var previewStarted = -Double.infinity
    private var preview: CGDirectDisplayID?

    public init(input: InputDriver? = nil) {
        self.input = input ?? InputDriver()
        dispatchType = { [input = self.input] in try await input.type($0) }
        dispatchPress = { [input = self.input] in try await input.press($0, count: $1, beforeDispatch: $2) }
        self.input.interrupted = { [weak self] in
            guard let self else { return true }
            if self.taskAuthorization?() == false { return true }
            if let app = self.sharedApp, !app.isActive || app.isTerminated { return true }
            return self.userInterrupted
        }
    }

    private func validate(_ command: Command, frame: Frame, beforeMove: Bool = false) throws {
        if case .release = command { return }
        guard command.touchesDesktop else { return }
        if taskAuthorization?() == false { throw InputError("Task authorization expired.") }
        if let app = sharedApp {
            guard !app.isTerminated, app.isActive, frame.frontPID == app.processIdentifier else {
                throw InputError("Shared application lost focus.")
            }
            let point: CGPoint
            switch command {
            case .open, .drag, .hold, .moveBy, .scrollBy:
                throw InputError("Unavailable when sharing one app.")
            case .move(let x, let y, _), .click(let x?, let y?, _, _), .scroll(let x, let y, _, _):
                point = frame.point(x, y)
            case .click: point = input.pointer
            default: point = .zero
            }
            switch command {
            case .click(.some, .some, _, _) where beforeMove && input.separatePointer:
                break // Recheck the window after the follower has moved, before mouse-down.
            case .move, .click, .scroll:
                guard ReviewTarget.windowAt(point)?.pid == app.processIdentifier else {
                    throw InputError("Target outside shared app.")
                }
            default: break
            }
        }
        if let sharedDisplay, frame.displayID != sharedDisplay || pointerDisplay() != sharedDisplay {
            throw InputError("Return the pointer to the shared display before continuing.")
        }
        guard !userInterrupted, max(lastKey, lastButton) <= frame.capturedAt else {
            throw InputError("User input since capture. Recheck the new screenshot.")
        }
        guard displays().contains(where: { $0.id == frame.displayID && $0.frame == frame.bounds }) else {
            throw InputError(ScreenError.noDisplay.localizedDescription)
        }
        if let pid = frame.frontPID, NSWorkspace.shared.frontmostApplication?.processIdentifier != pid {
            throw InputError("The foreground app changed. Recheck the new screenshot.")
        }
        if preview == frame.displayID {
            switch command {
            case .press, .type, .hold, .url, .click(nil, _, _, _), .moveBy, .scrollBy:
                throw InputError("Preview only. Click a target on the shown display first.")
            default: break
            }
        }
    }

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

    public func run(_ lines: [String], on frame: Frame, step: Int, binding: ElementBinding? = nil,
                    application: AppLauncher.Target? = nil) async -> BatchResult {
        let request = UUID()
        defer { if reviewID == request { reviewID = nil } }
        var batch = BatchResult()
        if let application {
            guard lines.count == 1, binding == nil,
                  case .success(.open(application.name))? = CommandParser.parse(lines[0]) else {
                batch.results.append(.init(line: "(open)", ok: false, note: "Invalid application binding."))
                return batch
            }
        }
        if binding != nil && (lines.count != 1 || taskAuthorization?() != true || input.holdsAnything) {
            batch.results.append(.init(line: "(element)", ok: false, note: "Invalid element batch."))
            return batch
        }
        if preview == pointerDisplay(), lastButton > previewStarted { preview = nil }
        let beganInPreview = preview == frame.displayID
        var skipping = false
        func skipRest() {
            skipping = true
            if input.holdsAnything { input.releaseAll() }
        }
        var layoutChanged = false
        var approvalFrame = frame
        var approval: (target: ReviewTarget, point: CGPoint, deadline: ContinuousClock.Instant)?
        for (index, line) in lines.enumerated() {
            if Task.isCancelled { break }
            guard let parsed = CommandParser.parse(line) else { continue }
            if skipping { batch.results.append(.init(line: line, ok: false, note: "skipped")); continue }
            switch parsed {
            case .failure(let error):
                batch.results.append(.init(line: line, ok: false, note: error.message)); skipRest()
                log?.event("command", ["step": step, "line": line, "ok": false, "note": error.message, "ms": 0])
            case .success(.ignored):
                if approval != nil { continue }
                batch.results.append(.init(line: line, ok: false, note: "not a command; ignored"))
            case .success(let command):
                onStatus?(line)
                let started = Date()
                do {
                    if beganInPreview, preview == nil, command.touchesDesktop {
                        throw InputError("Display selected. Check the new screenshot before continuing.")
                    }
                    if batch.displayPreview != nil { throw InputError("Wait for the requested display frame.") }
                    if approval == nil { try await waitForQuiet(command) }
                    try Task.checkCancellation()
                    try validate(command, frame: frame, beforeMove: true)
                    let note: String?
                    if case .confirm(let ms, let x, let y, let text) = command {
                        guard let onConfirm else { throw InputError("No reviewer. Action denied.") }
                        guard let nextIndex = lines.indices.dropFirst(index + 1).first(where: { i in
                                  guard let parsed = CommandParser.parse(lines[i]) else { return false }
                                  if case .success(.ignored) = parsed { return false }
                                  return true
                              }),
                              case .success(let next)? = CommandParser.parse(lines[nextIndex]),
                              !lines.dropFirst(nextIndex + 1).contains(where: {
                                  if case .success(let later)? = CommandParser.parse($0) { return later.touchesDesktop }
                                  return false
                              }) else { throw InputError("Confirm exactly one action at the end of the batch.") }
                        let description: String
                        switch next {
                        case .click(let cx, let cy, .left, 1) where cx == x && cy == y:
                            description = "Click at \(Int(x)),\(Int(y))"
                        case .press(let keys, 1):
                            description = "Press " + keys.joined(separator: "+")
                        default: throw InputError("Use one matching click or a single key combination after confirm.")
                        }
                        input.releaseAll()
                        try validate(next, frame: frame)
                        guard !layoutChanged else { throw InputError("Inspect a new screenshot after navigation before requesting approval.") }
                        if batch.touchedDesktop {
                            approvalFrame = try await inspectFrame(frame, sharedApp?.processIdentifier)
                            try Task.checkCancellation()
                            guard approvalFrame.frontPID == frame.frontPID, approvalFrame.bounds == frame.bounds,
                                  approvalFrame.displayID == frame.displayID else { throw InputError("Review context changed.") }
                            try validate(next, frame: frame)
                        }
                        let point = frame.point(x, y)
                        guard let target = reviewTarget(point) else { throw InputError("Cannot verify foreground window. Activate it using a safe blank area, then inspect a new screenshot.") }
                        if case .press = next, target.focus == nil { throw InputError("Cannot verify keyboard focus.") }
                        let deadline = approvalTime().advanced(by: .milliseconds(ms))
                        let app = NSRunningApplication(processIdentifier: target.pid)?.localizedName ?? "App"
                        let label = Self.controlLabel(target.label)
                        reviewID = request
                        let reason = text.components(separatedBy: .controlCharacters.union(.newlines)).joined(separator: " ")
                        let approved = await onConfirm("\(app) · \(description) \(label) — \(reason)", point, ms)
                        try Task.checkCancellation()
                        guard reviewID == request, approved, approvalTime() < deadline else {
                            throw InputError("Approval declined or expired. Do not retry without new instructions.")
                        }
                        try validate(next, frame: frame)
                        guard reviewTarget(point) == target else { throw InputError("Approval target changed.") }
                        approval = (target, point, approvalTime().advanced(by: .seconds(3)))
                        note = "Explicitly approved once"
                    } else if let review = approval {
                        defer { if reviewID == request { reviewID = nil } }
                        approval = nil
                        guard approvalTime() < review.deadline, reviewTarget(review.point) == review.target else {
                            throw InputError("Approval expired or target changed.")
                        }
                        try await checkTarget(review.point, on: approvalFrame)
                        if case .click = command {
                            try await input.move(to: review.point)
                            try await Task.sleep(nanoseconds: 70_000_000)
                            guard hypot(input.pointer.x - review.point.x, input.pointer.y - review.point.y) <= 4 else {
                                throw InputError("Approved pointer target changed.")
                            }
                            try refuseOwnWindow(at: review.point)
                        }
                        try Task.checkCancellation()
                        try validate(command, frame: frame)
                        guard approvalTime() < review.deadline, reviewTarget(review.point) == review.target else {
                            throw InputError("Approval expired or target changed.")
                        }
                        let beforeDispatch = { self.recordOutcome(pending: true) }
                        if case .click(let x?, let y?, _, _) = command {
                            try await input.click(button: .left, count: 1, beforeDispatch: beforeDispatch)
                            focus = (x, y)
                            preview = nil
                            note = "Approved click dispatched. Verify outcome before continuing."
                        } else if case .press(let keys, let count) = command {
                            try await dispatchPress(keys, count, beforeDispatch)
                            note = nil
                        } else {
                            throw InputError("Approved action changed.")
                        }
                    } else {
                        if case .type(let text) = command, text.contains(where: { $0.isNewline }) {
                            throw InputError("Type one line at a time. Use confirm then press return separately.")
                        }
                        let chord: [String]
                        switch command {
                        case .press(let keys, _): chord = keys
                        case .hold(let key): chord = [key]
                        default: chord = []
                        }
                        if !chord.isEmpty, ActionRisk.riskyShortcut(input.heldKeyNames + chord), taskAuthorization?() != true {
                            throw InputError("Shortcut requires confirm before one press. Ask the user before proceeding.")
                        }
                        note = try await execute(command, frame: frame, batch: &batch, binding: binding, application: application)
                    }
                    try Task.checkCancellation()
                    batch.results.append(.init(line: line, ok: true, note: note))
                    if command.touchesDesktop {
                        batch.touchedDesktop = true
                        batch.lastActionAt = ProcessInfo.processInfo.systemUptime
                        switch command {
                        case .type, .move, .moveBy, .release: break
                        default: layoutChanged = true
                        }
                    }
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
        preview = nil
        sharedDisplay = nil
        sharedApp = nil
        if pendingOutcome { recordOutcome(pending: false) }
        reviewID = nil
        confirmed.removeAll(); focus = nil; userInterrupted = false
        input.releaseAll()
        input.resetPointer()
        onInk?(.clear(id: nil))
    }

    static func controlLabel(_ raw: String?) -> String {
        guard let raw else { return "" }
        let cleaned = raw.components(separatedBy: .controlCharacters.union(.newlines)
            .union(CharacterSet(charactersIn: "“”"))).joined(separator: " ")
        let value = cleaned.trimmingCharacters(in: .whitespacesAndNewlines)
        return value.isEmpty ? "" : "Control: “" + value.prefix(60) + "”"
    }

    private func checkUnreviewedClick(_ point: CGPoint) throws {
        guard riskyButton(point) else { return }
        if taskAuthorization?() != true {
            throw InputError("Button requires confirm before one matching click. Ask the user before proceeding.")
        }
        recordOutcome(pending: true)
    }

    nonisolated static func webAddress(_ address: String, streaming: Bool = false) -> Bool {
        guard !address.contains(where: { $0.isWhitespace || $0.isNewline }),
              let parts = URLComponents(string: address),
              ["https", "http"].contains(parts.scheme?.lowercased() ?? ""),
              parts.user == nil, parts.password == nil, parts.host?.isEmpty == false else { return false }
        if streaming {
            return !address.contains("\\") && (parts.percentEncodedPath.isEmpty || parts.percentEncodedPath == "/")
                && parts.query == nil && parts.fragment == nil && parts.port != 0
        }
        return true
    }

    func runElement(_ action: AXAction, batch: inout BatchResult, validateInput: () throws -> Void) async throws {
        guard await action.isCurrent() else { throw InputError("Control changed before dispatch.") }
        try Task.checkCancellation()
        try validateInput()
        guard taskAuthorization?() == true, !userInterrupted else { throw InputError("Authorization expired.") }
        guard await action.run() else {
            batch.uncertainElementAction = true
            recordOutcome(pending: true)
            onElementAction?("uncertain")
            throw InputError("Unconfirmed control action. Do not retry.")
        }
        onElementAction?(action.method)
    }

    /// A stale control never becomes a free coordinate or a keystroke.
    private func execute(_ command: Command, frame: Frame, batch: inout BatchResult,
                         binding: ElementBinding?, application: AppLauncher.Target?) async throws -> String? {
        if let binding {
            let text: String?
            switch command {
            case .click(let x?, let y?, .left, 1) where binding.point == frame.point(x, y):
                try await checkTarget(frame.point(x, y), on: frame)
                text = nil
            case .type(let value) where binding.point == nil:
                text = value
            default: throw InputError("Mismatched element command.")
            }
            let preparation = await binding.prepare(text: text)
            try Task.checkCancellation()
            try validate(command, frame: frame)
            if text != nil && IsSecureEventInputEnabled() { throw InputError("Secure input is active.") }
            switch preparation {
            case .stale: throw InputError("Element changed. Observe again.")
            case .unsupported:
                if text != nil {
                    guard await binding.isCurrent() else { throw InputError("Input selection changed.") }
                    try Task.checkCancellation()
                    try validate(command, frame: frame)
                }
            case .ready(let action):
                if let point = binding.point {
                    try refuseOwnWindow(at: point)
                    try checkUnreviewedClick(point)
                }
                try await runElement(action, batch: &batch) {
                    try self.validate(command, frame: frame)
                    if text != nil && IsSecureEventInputEnabled() { throw InputError("Secure input is active.") }
                }
                if case .click(let x?, let y?, _, _) = command {
                    focus = (x, y)
                    preview = nil
                }
                return action.method
            }
        }
        switch command {
        case .open(let name):
            focus = nil
            if let application { return try await AppLauncher.open(application.url) }
            return try await AppLauncher.open(name)
        case .url(let address):
            guard let owner = input.frontPID(),
                  let bundle = NSRunningApplication(processIdentifier: owner)?.bundleIdentifier,
                  StreamAction.browsers.contains(bundle), !input.holdsAnything,
                  Self.webAddress(address) else {
                throw InputError("Use an explicit https or http web address in a recognized browser with no keys held.")
            }
            try await input.press(["cmd", "l"])
            try? await Task.sleep(nanoseconds: 150_000_000)
            try input.checkOwner(owner)
            guard let addressField = ActionRisk.focus(owner) else { throw InputError("Cannot verify address field.") }
            try await input.press(["cmd", "a"])
            try input.checkOwner(owner)
            guard ActionRisk.focus(owner) == addressField else { throw InputError("Address field changed.") }
            try await input.type(address)
            try input.checkOwner(owner)
            guard ActionRisk.focus(owner) == addressField else { throw InputError("Address field changed.") }
            try await input.press(["return"])
            return NSWorkspace.shared.frontmostApplication?.localizedName.map { "sent to \($0)" }
        case .click(let x, let y, let button, let count):
            if let x, let y {
                let p = frame.point(x, y)
                try await input.approachClick(at: p) {
                    try await self.checkTarget(p, on: frame)
                }
                try await Task.sleep(nanoseconds: 70_000_000)
                try refuseOwnWindow(at: p)
                guard hypot(input.pointer.x - p.x, input.pointer.y - p.y) <= 4 else {
                    throw InputError("Pointer did not reach the requested target.")
                }
                if let binding {
                    guard await binding.isCurrent() else { throw InputError("Control changed before click.") }
                    try Task.checkCancellation()
                }
                try validate(command, frame: frame)
                try checkUnreviewedClick(p)
                try await input.click(button: button, count: count)
                if binding != nil { onElementAction?("pointer") }
                preview = nil
                focus = (x, y)
            } else {
                try refuseOwnWindow(at: input.pointer)
                let expected = input.pointer
                try await checkTarget(expected, on: frame)
                guard expected == input.pointer else { throw InputError("Pointer changed.") }
                try validate(command, frame: frame)
                try checkUnreviewedClick(input.pointer)
                try await input.click(button: button, count: count)
                focus = frame.grid(input.pointer).map { (Double($0.x), Double($0.y)) }
            }
            return NSWorkspace.shared.frontmostApplication?.localizedName.map { "frontmost: \($0)" }
        case .move(let x, let y, let speed):
            try await input.move(to: frame.point(x, y), speed: speed); return nil
        case .moveBy(let dx, let dy, let speed):
            let scale = frame.bounds.width / 1000, scaleY = frame.bounds.height / 1000
            let p = input.pointer
            let target = CGPoint(x: min(max(p.x + dx * scale, frame.bounds.minX), frame.bounds.maxX - 1),
                                 y: min(max(p.y + dy * scaleY, frame.bounds.minY), frame.bounds.maxY - 1))
            try await input.move(to: target, speed: speed); return nil
        case .drag(let x1, let y1, let x2, let y2):
            let start = frame.point(x1, y1), end = frame.point(x2, y2)
            guard !input.holdsAnything else { throw InputError("Release held input before dragging.") }
            try checkUnreviewedClick(start)
            try await checkTarget(start, on: frame)
            try await input.drag(from: start, to: end) {
                try validate(command, frame: frame)
                try refuseOwnWindow(at: input.pointer)
                try refuseOwnWindow(at: end, excludingFollower: true)
                try checkUnreviewedClick(input.pointer)
            }
            focus = (x2, y2); return nil
        case .scroll(let x, let y, let direction, let n):
            try await input.scroll(at: frame.point(x, y), direction: direction, notches: n); focus = (x, y); return nil
        case .scrollBy(let dy, let dx):
            try await input.scroll(pixelsDown: dy * frame.bounds.height / 1000, right: dx * frame.bounds.width / 1000); return nil
        case .type(let text):
            try await dispatchType(text)
            if binding != nil { onElementAction?("keyboard") }
            return nil
        case .press(let keys, let count):
            let protected = ActionRisk.riskyShortcut(input.heldKeyNames + keys)
            let mark: (() -> Void)? = protected ? { self.recordOutcome(pending: true) } : nil
            try await dispatchPress(keys, count, mark); return nil
        case .hold(let what):
            if Command.Button(rawValue: what) != nil {
                let point = input.pointer
                try refuseOwnWindow(at: point)
                try await checkTarget(point, on: frame)
                try validate(command, frame: frame)
                guard input.pointer == point else { throw InputError("Pointer moved before hold.") }
                try refuseOwnWindow(at: point)
                try checkUnreviewedClick(point)
            }
            try input.hold(what); return "held: \(input.heldDescription)"
        case .release:
            input.releaseAll(); return nil
        case .wait(let ms):
            try? await Task.sleep(nanoseconds: UInt64(ms) * 1_000_000); return nil
        case .display(let id):
            if let sharedDisplay, id != sharedDisplay { throw InputError("That display is outside the sharing scope.") }
            guard displays().contains(where: { $0.id == id }) else {
                throw InputError("No display \(id). Use an ID from the display list.")
            }
            input.releaseAll()
            previewStarted = ProcessInfo.processInfo.systemUptime
            if id != pointerDisplay() { preview = id }
            else if preview != id { preview = nil }
            batch.displayPreview = id
            focus = nil
            return "Previewing display \(id). Pointer and keyboard focus unchanged."
        case .confirm:
            throw InputError("Confirmation must be reviewed in the batch.")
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
    func refuseOwnWindow(at p: CGPoint, excludingFollower: Bool = false) throws {
        let own = ProcessInfo.processInfo.processIdentifier
        let windows = NSApp?.windows ?? []
        func isExcludedFollower(_ window: NSWindow) -> Bool {
            excludingFollower && window.identifier?.rawValue == "OpenDiveFollower"
        }
        // AppKit knows the overlay's current position before the Window Server list catches up.
        if let top = NSScreen.screens.first?.frame.maxY {
            let point = CGPoint(x: p.x, y: top - p.y)
            if windows.contains(where: {
                !isExcludedFollower($0) && $0.isVisible && $0.isOnActiveSpace && !$0.ignoresMouseEvents &&
                $0.level.rawValue >= NSWindow.Level.screenSaver.rawValue && $0.frame.contains(point)
            }) {
                throw InputError("OpenDive controls cover the target. Move the panel before clicking.")
            }
        }
        // A deferred AppKit window has no Window Server ID yet.
        let excludedIDs = Set(windows.filter { $0.ignoresMouseEvents || isExcludedFollower($0) }
            .compactMap { CGWindowID(exactly: $0.windowNumber) })
        let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        for info in list {
            if let n = info[kCGWindowNumber as String] as? CGWindowID, excludedIDs.contains(n) { continue }
            guard (info[kCGWindowAlpha as String] as? Double ?? 1) > 0.05 else { continue }
            if info[kCGWindowOwnerPID as String] as? Int32 != own, (info[kCGWindowLayer as String] as? Int ?? 0) > 0 { continue }
            guard let b = info[kCGWindowBounds as String] as? NSDictionary,
                  let rect = CGRect(dictionaryRepresentation: b), rect.contains(p) else { continue }
            if info[kCGWindowOwnerPID as String] as? Int32 == own, (info[kCGWindowAlpha as String] as? Double ?? 1) > 0.05 {
                throw InputError("That point is covered by OpenDive's own panel. Choose another point.")
            }
            return
        }
    }
}
