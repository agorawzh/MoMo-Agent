import AppKit

extension AXNode {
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
    let item: ElementEntry<AXNode>
    let owner: NSRunningApplication
    package let point: CGPoint?
    let selection: NSRange?

    public var requestsFocus: Bool { point != nil && AXNode.textRoles.contains(item.snapshot.role) }

    public func matchesFocus(_ element: AXUIElement) -> Bool {
        CFEqual(item.ref.element, element)
    }

    private var focused: Bool {
        guard let current = AXNode.application(pid: item.snapshot.pid).focused else { return false }
        return CFEqual(current.element, item.ref.element)
    }

    private func valid() -> Bool {
        let node = item.ref
        AXUIElementSetMessagingTimeout(node.element, 0.06)
        guard owner.isActive, !owner.isTerminated, owner.processIdentifier == item.snapshot.pid,
              !node.isSecure, let now = ElementReader.snapshot(node), now.enabled,
              ElementCheck.changed(item.snapshot, now) == nil else { return false }
        guard let point else {
            guard let selection else { return false }
            return node.isText && focused && selection == node.selectedRange
        }
        var hit = AXNode.systemWide.element(at: point)
        for _ in 0..<8 {
            guard let current = hit, current.pid == now.pid, !current.isSecure else { return false }
            if CFEqual(current.element, node.element) { return true }
            // A nested actionable control owns the click, never its enclosing button.
            if current.isText || AXNode.pressRoles.contains(current.role) { return false }
            hit = current.parent
        }
        return false
    }

    package func isCurrent() async -> Bool {
        await Task.detached(priority: .userInitiated) { valid() }.value
    }

    package enum Preparation {
        case stale, unsupported
        case ready(AXAction)
    }

    package func prepare(text: String?) async -> Preparation {
        await Task.detached(priority: .userInitiated) { () -> Preparation in
            guard valid() else { return .stale }
            let node = item.ref
            if let text {
                guard point == nil, focused else { return .stale }
                guard let selection else { return .stale }
                guard node.isSettable(kAXSelectedTextAttribute) else { return .unsupported }
                guard let count = node.attr(kAXNumberOfCharactersAttribute) as? Int, (0...32768).contains(count),
                      let value = node.attr(kAXValueAttribute) as? String, value.utf16.count == count,
                      let edit = AXEdit(value: value, selection: selection, inserting: text) else { return .stale }
                return .ready(AXAction(method: "ax_insert", recheck: {
                    valid() && node.value?.utf16.elementsEqual(value.utf16) == true
                }, dispatch: {
                    node.set(kAXSelectedTextAttribute, text as CFString)
                }, verify: {
                    focused && !node.isSecure && node.value?.utf16.elementsEqual(edit.expected.utf16) == true
                }))
            }
            guard point != nil else { return .stale }
            if node.isText {
                guard node.isSettable(kAXFocusedAttribute) else { return .unsupported }
                return .ready(AXAction(method: "ax_focus", recheck: { valid() }, dispatch: {
                    node.set(kAXFocusedAttribute, kCFBooleanTrue)
                }, verify: { focused }))
            }
            guard AXNode.pressRoles.contains(node.role), node.actions.contains(kAXPressAction) else {
                return .unsupported
            }
            // Press only acknowledges dispatch. The next observation verifies the task.
            return .ready(AXAction(method: "ax_press", recheck: {
                valid() && node.actions.contains(kAXPressAction)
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
    private let recheck: () -> Bool
    private let dispatch: () -> Bool
    private let verify: (() -> Bool)?

    package init(method: String, recheck: @escaping () -> Bool, dispatch: @escaping () -> Bool,
                 verify: (() -> Bool)? = nil) {
        self.method = method
        self.recheck = recheck
        self.dispatch = dispatch
        self.verify = verify
    }

    package func isCurrent() async -> Bool {
        await Task.detached(priority: .userInitiated) { recheck() }.value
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
        guard dispatch() else { return false }
        guard let verify else { return true }
        return await Task.detached(priority: .userInitiated) {
            if verify() { return true }
            try? await Task.sleep(for: .milliseconds(60))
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
