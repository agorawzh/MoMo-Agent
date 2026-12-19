import AppKit

extension AXNode: ContextNode {}

/// Answers `ax.query`: the actionable elements of the target app (or, only
/// in a session without a target, the frontmost app) with their frames in
/// screenshot pixels. The brain matches spoken targets ("the search field",
/// "the second result") against these before it pays for a grounding model.
public enum AXSearch {
    static let roles: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union([
        "AXStaticText", "AXCell", "AXRow", "AXImage", "AXLink", "AXDisclosureTriangle",
    ])

    /// Password fields (NSSecureTextField reports role AXTextField with
    /// subrole AXSecureTextField) are never listed, so their values never leave.
    public static func isSecure(role: String, subrole: String) -> Bool {
        ElementContext.isSecure(role: role, subrole: subrole)
    }

    /// The role the brain sees. A search field is a text field with subrole
    /// AXSearchField and is reported as AXSearchField: the safety gate lets
    /// Return there search without asking, and never trusts a field's label
    /// for that ("Email address" is a form field).
    public static func reportedRole(role: String, subrole: String) -> String {
        role == "AXTextField" && subrole == "AXSearchField" ? "AXSearchField" : role
    }

    public static func elements(of a: NSRunningApplication?, mapping: Mapping?, limit: Int = 300, maxNodes: Int = 4000) -> (String?, [AXElementInfo]) {
        guard let a, let mapping else { return (nil, []) }
        let result = collect(of: a, mapping: mapping, maxNodes: maxNodes)
        return (a.localizedName, result.entries.prefix(max(0, limit)).map(\.info))
    }

    struct Walk {
        var entries = [ElementEntry<AXNode>]()
        var incomplete = false
        var overlay = false
    }

    // Read each node in one AX round trip. Never request AXValue or selected text.
    // The model's display limit must not stop discovery of later fields or targets.
    private static let keys = [
        kAXRoleAttribute, kAXSubroleAttribute, kAXChildrenAttribute, kAXPositionAttribute,
        kAXSizeAttribute, kAXTitleAttribute, kAXDescriptionAttribute, kAXPlaceholderValueAttribute,
        kAXIdentifierAttribute, kAXHelpAttribute, kAXEnabledAttribute
    ]

    private static func attributes(_ node: AXNode) -> [Any]? {
        AXUIElementSetMessagingTimeout(node.element, 0.04)
        var raw: CFArray?
        guard AXUIElementCopyMultipleAttributeValues(node.element, keys as CFArray, [], &raw) == .success,
              let values = raw as? [Any], values.count == keys.count else { return nil }
        return usable(values) ? values : nil
    }

    static func usable(_ values: [Any]) -> Bool {
        guard values.count == keys.count else { return false }
        // AppKit may return AXError.failure for an optional description on
        // an otherwise valid NSTextView. Only structural errors invalidate the walk.
        for index in [0, 1, 2, 3, 4, 7, 10] {
            guard CFGetTypeID(values[index] as CFTypeRef) == AXValueGetTypeID() else { continue }
            let ax = values[index] as! AXValue
            guard AXValueGetType(ax) == .axError else { continue }
            var error = AXError.success
            guard AXValueGetValue(ax, .axError, &error),
                  error == .attributeUnsupported || error == .noValue else { return false }
        }
        return true
    }

    private static func rect(_ values: [Any]) -> CGRect? {
        var origin = CGPoint.zero, size = CGSize.zero
        guard CFGetTypeID(values[3] as CFTypeRef) == AXValueGetTypeID(),
              CFGetTypeID(values[4] as CFTypeRef) == AXValueGetTypeID(),
              AXValueGetValue(values[3] as! AXValue, .cgPoint, &origin),
              AXValueGetValue(values[4] as! AXValue, .cgSize, &size),
              origin.x.isFinite, origin.y.isFinite, size.width.isFinite, size.height.isFinite
        else { return nil }
        return CGRect(origin: origin, size: size)
    }

    /// Clip only the prompt rectangle. Stale checks use the original global frame.
    static func visibleBox(_ frame: CGRect, mapping m: Mapping) -> (x: Int, y: Int, w: Int, h: Int)? {
        let display = CGRect(x: m.display.x, y: m.display.y, width: m.display.widthPt, height: m.display.heightPt)
        let visible = frame.intersection(display)
        guard !visible.isNull, visible.width > 1, visible.height > 1,
              let first = m.toShot(visible.minX, visible.minY),
              let last = m.toShot(min(visible.maxX, display.maxX - 0.5),
                                  min(visible.maxY, display.maxY - 0.5)) else { return nil }
        return (first.x, first.y, max(1, last.x - first.x), max(1, last.y - first.y))
    }

    static func collect(of app: NSRunningApplication, mapping m: Mapping, maxNodes: Int = 4000) -> Walk {
        let root = AXNode.application(pid: app.processIdentifier)
        AXUIElementSetMessagingTimeout(root.element, 0.04)
        guard let window = root.node(kAXFocusedWindowAttribute) else { return Walk(incomplete: true) }
        let deadline = ProcessInfo.processInfo.systemUptime + 0.10
        // Follow the focus path first, even inside a long list. Keep traversing
        // from the window so secure ancestors and transient layers still apply.
        var path = [AXUIElement]()
        let transient = transientRoots(root, windows: [window], focusPath: &path, deadline: deadline)
        var result = Walk(overlay: !transient.isEmpty)
        typealias Branch = (node: AXNode, ancestor: String, layer: String?, isRoot: Bool)
        var stack: [Branch] = [(window, "", nil, false)]
        stack += transient.reversed().map { ($0.node, "", $0.layer, true) }
        // Defer long lists so a sidebar cannot starve the toolbar or editor.
        var deferred = [Branch]()
        var seen = 0
        while !stack.isEmpty || !deferred.isEmpty {
            guard seen < maxNodes, ProcessInfo.processInfo.systemUptime <= deadline, !Task.isCancelled else {
                result.incomplete = true
                break
            }
            let (n, ancestor, inherited, isRoot) = stack.isEmpty ? deferred.removeLast() : stack.removeLast()
            seen += 1
            if !isRoot, transient.contains(where: { CFEqual($0.node.element, n.element) }) { continue }
            guard n.pid == app.processIdentifier, let values = attributes(n),
                  let role = values[0] as? String, !role.isEmpty else {
                result.incomplete = true
                continue
            }
            let subrole = values[1] as? String ?? ""
            if isSecure(role: role, subrole: subrole) { continue }
            let layer = ElementContext.layer(role: role, subrole: subrole) ?? inherited
            if layer != nil { result.overlay = true }
            let title = values[5] as? String ?? "", label = values[6] as? String ?? ""
            let field = AXNode.textRoles.contains(role)
            if !field, let children = values[2] as? [AXUIElement] {
                let parent = ElementContext.ancestor(role: role, ownName: title.isEmpty ? label : title, inherited: ancestor)
                let count = min(children.count, max(0, maxNodes - seen - stack.count - deferred.count))
                if count < children.count { result.incomplete = true }
                var next: [Branch] = children.prefix(count).reversed().map { (AXNode($0), parent, layer, false) }
                var priority: Branch?
                if let child = path.last, let index = next.firstIndex(where: { CFEqual($0.node.element, child) }) {
                    priority = next.remove(at: index)
                    path.removeLast()
                }
                if layer == nil && (role == "AXTable" || role == "AXOutline" || role == "AXList") {
                    deferred += next
                } else {
                    stack += next
                }
                if let priority { stack.append(priority) }
            }
            guard roles.contains(role), role != "AXStaticText" else { continue }
            guard let f = rect(values), let box = visibleBox(f, mapping: m) else {
                if field { result.incomplete = true }
                continue
            }
            let placeholder = values[7] as? String ?? "", id = values[8] as? String ?? ""
            let help = String((values[9] as? String ?? "").prefix(ElementContext.nameLimit))
            let named = !title.isEmpty || !label.isEmpty || !id.isEmpty || !placeholder.isEmpty
            guard field || named || ElementContext.listsUnnamed(pressable: AXNode.pressRoles.contains(role),
                                                               help: help, ancestor: ancestor) else { continue }
            let info = AXElementInfo(role: reportedRole(role: role, subrole: subrole), title: title.nilIfEmpty,
                                     label: label.nilIfEmpty, placeholder: placeholder.nilIfEmpty, id: id.nilIfEmpty,
                                     x: box.x, y: box.y, w: box.w, h: box.h,
                                     help: help.nilIfEmpty, ancestor: !named && help.isEmpty ? ancestor.nilIfEmpty : nil,
                                     layer: layer)
            let snap = ElementSnapshot(role: role, name: [title, label, placeholder, id].joined(separator: "\u{1F}"),
                                       frame: [f.minX, f.minY, f.width, f.height],
                                       enabled: values[10] as? Bool ?? true, pid: app.processIdentifier)
            result.entries.append(ElementEntry(info: info, actionable: ElementReader.actionable.contains(info.role),
                                               snapshot: snap, ref: n))
        }
        return result
    }

    /// The app's open menus, popovers, sheets and dialogs, found cheaply
    /// (a few attribute reads, no tree walk): dialog windows, sheets and
    /// popovers directly in a window, menus and popovers hanging off the
    /// app (context and pop-up menus), the open menu of the menu bar, and
    /// the container the focused element sits in. Closed menus have no
    /// frame and are left out. Never another app: everything comes from `root`.
    private static func transientRoots(_ root: AXNode, windows: [AXNode], focusPath: inout [AXUIElement],
                                       deadline: TimeInterval) -> [(node: AXNode, layer: String)] {
        var out: [(node: AXNode, layer: String)] = []
        func add(_ n: AXNode) {
            guard ProcessInfo.processInfo.systemUptime < deadline, n.pid == root.pid else { return }
            AXUIElementSetMessagingTimeout(n.element, 0.04)
            guard let layer = ElementContext.layer(role: n.role, subrole: n.subrole) else { return }
            guard let f = n.frame, f.width > 1, f.height > 1 else { return }
            if out.contains(where: { CFEqual($0.node.element, n.element) }) { return }
            out.append((n, layer))
        }
        root.children.forEach(add)  // context and pop-up menus
        for w in windows {
            add(w)  // a dialog or alert window
            w.children.forEach(add)  // its sheet or popover
        }
        // An open menu bar menu hangs off its selected item.
        if let bar = root.node(kAXMenuBarAttribute) {
            for item in bar.children where (item.attr(kAXSelectedAttribute) as? Bool) == true { item.children.forEach(add) }
        }
        // Focus sits in what just opened (a menu item, a popover's field).
        var p = root.focused
        for _ in 0..<16 {
            guard let n = p, n.pid == root.pid, ProcessInfo.processInfo.systemUptime < deadline else { break }
            AXUIElementSetMessagingTimeout(n.element, 0.04)
            let role = n.role
            if ElementContext.layer(role: role, subrole: n.subrole) != nil {
                add(n)
                break
            }
            if role == "AXApplication" || role == "AXWindow" { break }
            focusPath.append(n.element)
            p = n.parent
        }
        return out
    }

    /// A dialog's title and the text in it (static texts, a bounded walk,
    /// never under a password field), for the gate: "Delete “Report 12”?
    /// This cannot be undone."
    static func dialogText(_ d: AXNode, title: String, maxNodes: Int = 80) -> String {
        ElementContext.dialogText(of: d, title: title, maxNodes: maxNodes)
    }
}

extension String {
    var nilIfEmpty: String? { isEmpty ? nil : self }
}
