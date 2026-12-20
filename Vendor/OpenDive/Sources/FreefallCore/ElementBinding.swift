import AppKit

extension AXNode {
    /// Web editors may advertise a writable selection without dispatching
    /// the DOM input events the page requires. Decide before any AX write.
    var inWebContent: Bool {
        var cursor = parent
        for _ in 0..<24 {
            guard let node = cursor, node.pid == pid else { break }
            AXUIElementSetMessagingTimeout(node.element, 0.04)
            switch node.role {
            case "AXWebArea": return true
            case "AXWindow", "AXApplication": return false
            default: cursor = node.parent
            }
        }
        return false
    }

    public var selectedRange: NSRange? {
        guard let raw = attr(kAXSelectedTextRangeAttribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
        var range = CFRange()
        guard AXValueGetValue(raw as! AXValue, .cfRange, &range),
              range.location >= 0, range.length >= 0 else { return nil }
        return NSRange(location: range.location, length: range.length)
    }
}

/// Frame-local adaptation of Freefall's executeElement. Only reads run on a
/// detached task. OpenDive checks the live input lease immediately before dispatch.
public struct ElementBinding: @unchecked Sendable {
    let ref: AXNode
    let snapshot: ElementSnapshot
    let owner: NSRunningApplication
    package let point: CGPoint?
    let selection: NSRange?
    var visual = false

    public enum Hit: Sendable {
        case bound(ElementBinding), pointer, refresh
    }

    enum HitPolicy: Equatable { case bind, parent, pointer, refresh }

    static func policy(role: String, secure: Bool, enabled: Bool, sameOwner: Bool) -> HitPolicy {
        guard sameOwner, !secure, enabled, !role.isEmpty else { return .refresh }
        if ElementReader.actionable.contains(role) { return .bind }
        // Climb through decoration only. A canvas, slider or other custom
        // control owns its own click even when a parent supports AXPress.
        return ["AXStaticText", "AXImage", "AXGroup"].contains(role) ? .parent : .pointer
    }

    /// Discover the real hit, including controls omitted from the model's table.
    /// A changed or forbidden target must never degrade to a free click.
    public static func discover(at point: CGPoint, pid: pid_t) async -> Hit {
        await Task.detached(priority: .userInitiated) { () -> Hit in
            guard pid != ProcessInfo.processInfo.processIdentifier,
                  let app = NSRunningApplication(processIdentifier: pid), app.isActive else { return .refresh }
            guard var node = await AXNode.systemHit(at: point) else { return .pointer }
            for _ in 0..<8 {
                guard node.pid == pid else { return .refresh }
                AXUIElementSetMessagingTimeout(node.element, 0.04)
                let role = node.role
                switch policy(role: role, secure: AXSearch.isSecure(role: role, subrole: node.subrole),
                              enabled: node.enabled, sameOwner: app.isActive && !app.isTerminated) {
                case .refresh: return .refresh
                case .pointer: return .pointer
                case .parent:
                    guard let parent = node.parent else { return .pointer }
                    node = parent
                case .bind:
                    guard node.frame?.contains(point) == true, let snap = ElementReader.snapshot(node),
                          snap.role == role, snap.enabled, snap.pid == pid else { return .refresh }
                    let binding = ElementBinding(ref: node, snapshot: snap, owner: app, point: point,
                                                 selection: nil, visual: true)
                    return await binding.valid() ? .bound(binding) : .refresh
                }
            }
            return .pointer
        }.value
    }

    /// A bound menu item is checked again by isCurrent() before AXPress.
    /// The name stays local; a changed pasteboard is still required.
    public var isCopyMenuItem: Bool {
        snapshot.role == "AXMenuItem" && snapshot.name.trimmingCharacters(in: .whitespaces)
            .range(of: #"^(?:复制|複製|拷贝|拷貝|copy\b)"#, options: [.regularExpression, .caseInsensitive]) != nil
    }

    public var requestsFocus: Bool { point != nil && AXNode.textRoles.contains(snapshot.role) }

    public func matchesFocus(_ element: AXUIElement) -> Bool {
        CFEqual(ref.element, element)
    }

    private var focused: Bool {
        guard let current = AXNode.application(pid: snapshot.pid).focused else { return false }
        return CFEqual(current.element, ref.element)
    }

    private func valid() async -> Bool {
        let node = ref
        AXUIElementSetMessagingTimeout(node.element, 0.06)
        guard owner.isActive, !owner.isTerminated, owner.processIdentifier == snapshot.pid,
              !node.isSecure, let now = ElementReader.snapshot(node), now.enabled,
              ElementCheck.changed(snapshot, now) == nil else { return false }
        guard let point else {
            guard let selection else { return false }
            return node.isText && focused && selection == node.selectedRange
        }
        var hit = await AXNode.systemHit(at: point)
        guard owner.isActive, !owner.isTerminated else { return false }
        for _ in 0..<8 {
            guard let current = hit, current.pid == now.pid, !current.isSecure else { return false }
            if CFEqual(current.element, node.element) { return true }
            if visual && Self.policy(role: current.role, secure: false, enabled: current.enabled, sameOwner: true) != .parent {
                return false
            }
            // A nested actionable control owns the click, never its enclosing button.
            if current.isText || AXNode.pressRoles.contains(current.role) { return false }
            hit = current.parent
        }
        return false
    }

    package func isCurrent() async -> Bool {
        await Task.detached(priority: .userInitiated) { await valid() }.value
    }

    package enum Preparation {
        case stale, unsupported
        case ready(AXAction)
    }

    package func prepare(text: String?) async -> Preparation {
        await Task.detached(priority: .userInitiated) { () -> Preparation in
            guard await valid() else { return .stale }
            let node = ref
            if let text {
                guard point == nil, focused else { return .stale }
                guard let selection else { return .stale }
                guard node.isSettable(kAXSelectedTextAttribute), !node.inWebContent else { return .unsupported }
                // AXNumberOfCharacters is optional. Missing extraction support
                // can choose keyboard input only before attempting any write.
                let count = node.attr(kAXNumberOfCharactersAttribute) as? Int
                if let count, !(0...32768).contains(count) { return .stale }
                guard let value = node.attr(kAXValueAttribute) as? String else { return .unsupported }
                guard value.utf16.count <= 32768, count == nil || count == value.utf16.count,
                      let edit = AXEdit(value: value, selection: selection, inserting: text) else { return .stale }
                guard !edit.expected.utf16.elementsEqual(value.utf16) else { return .stale }
                return .ready(AXAction(method: "ax_insert", recheck: {
                    await valid() && node.value?.utf16.elementsEqual(value.utf16) == true
                }, dispatch: {
                    node.set(kAXSelectedTextAttribute, text as CFString)
                }, verify: {
                    owner.isActive && !owner.isTerminated && focused && !node.isSecure
                        && node.value?.utf16.elementsEqual(edit.expected.utf16) == true
                }))
            }
            guard point != nil else { return .stale }
            if node.isText {
                // A visual click may position the caret. Focus alone is equivalent
                // only for empty fields, and only while they remain empty.
                func canFocus() -> Bool {
                    !visual || (node.attr(kAXNumberOfCharactersAttribute) as? Int) == 0
                }
                guard canFocus(), node.isSettable(kAXFocusedAttribute) else { return .unsupported }
                return .ready(AXAction(method: "ax_focus", recheck: { await valid() && canFocus() }, dispatch: {
                    node.set(kAXFocusedAttribute, kCFBooleanTrue)
                }, verify: { focused }))
            }
            guard AXNode.pressRoles.contains(node.role), node.actions.contains(kAXPressAction) else {
                return .unsupported
            }
            // Press only acknowledges dispatch. The next observation verifies the task.
            return .ready(AXAction(method: "ax_press", recheck: {
                await valid() && node.actions.contains(kAXPressAction)
            }, dispatch: {
                // AppKit can wait for the button highlight animation before
                // acknowledging AXPress. The 60 ms inspection limit is too short.
                guard owner.isActive, !owner.isTerminated,
                      AXUIElementSetMessagingTimeout(node.element, 0.5) == .success,
                      !Task.isCancelled else { return false }
                return node.perform(kAXPressAction)
            }))
        }.value
    }
}

/// A failed AX write can mean the application did act but timed out answering.
/// Never follow an attempted dispatch with an event-based retry.
package struct AXAction: @unchecked Sendable {
    package let method: String
    private let recheck: () async -> Bool
    private let dispatch: () -> Bool
    private let verify: (() -> Bool)?

    package init(method: String, recheck: @escaping () async -> Bool, dispatch: @escaping () -> Bool,
                 verify: (() -> Bool)? = nil) {
        self.method = method
        self.recheck = recheck
        self.dispatch = dispatch
        self.verify = verify
    }

    package func isCurrent() async -> Bool {
        await Task.detached(priority: .userInitiated) { await recheck() }.value
    }

    @MainActor package func run() async -> Bool {
        // Keep the longer AXPress acknowledgement off the host's main thread.
        // A structured child inherits cancellation. Never dispatch a second press.
        if method == "ax_press" {
            return await withTaskGroup(of: Bool.self) { group in
                group.addTask(priority: .userInitiated) { !Task.isCancelled && dispatch() }
                return await group.next() == true
            }
        }
        let acknowledged = dispatch()
        // A timed-out insert may already have changed the editor. Only
        // exact post-write readback can resolve it. Never issue a second input.
        guard acknowledged || method == "ax_insert" else { return false }
        guard let verify else { return acknowledged }
        return await Task.detached(priority: .userInitiated) {
            if verify() { return true }
            try? await Task.sleep(for: .milliseconds(60))
            if verify() { return true }
            guard method == "ax_insert" else { return false }
            try? await Task.sleep(for: .milliseconds(120))
            return verify()
        }.value
    }
}

/// AX selection offsets are UTF-16. Never replace the whole AXValue or send
/// its contents to the gateway. A missing selection keeps keyboard semantics.
struct AXEdit {
    let expected: String

    init?(value: String, selection: NSRange, inserting text: String) {
        guard selection.location >= 0, selection.length >= 0,
              selection.location <= value.utf16.count,
              selection.length <= value.utf16.count - selection.location,
              let start = String.Index(value.utf16.index(value.utf16.startIndex, offsetBy: selection.location), within: value),
              let end = String.Index(value.utf16.index(start, offsetBy: selection.length), within: value)
        else { return nil }
        expected = value.replacingCharacters(in: start..<end, with: text)
    }
}
