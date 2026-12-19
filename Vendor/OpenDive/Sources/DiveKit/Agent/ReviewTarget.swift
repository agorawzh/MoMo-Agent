import AppKit

/// Identity of the foreground app and the window under a proposed confirmation.
/// No window titles or field values are read or persisted.
struct ReviewTarget: Equatable {
    let pid: pid_t
    let window: CGWindowID
    let bounds: CGRect
    var label: String?
    var control: AXUIElement?
    var focus: AXUIElement?

    @MainActor static func current(at point: CGPoint) -> Self? {
        guard var target = windowAt(point),
              target.pid == NSWorkspace.shared.frontmostApplication?.processIdentifier else { return nil }
        target.focus = ActionRisk.focus(target.pid)
        let hit = ActionRisk.hit(point, pid: target.pid)
        target.control = hit?.element
        target.label = hit?.label
        return target
    }

    static func menuOwner(layer: Int, role: String?, owner: pid_t?, front: pid_t?) -> pid_t? {
        guard layer >= Int(CGWindowLevelForKey(.mainMenuWindow)),
              role == kAXMenuBarItemRole, let owner, owner == front else { return nil }
        return owner
    }

    @MainActor private static func resolvedOwner(_ point: CGPoint, layer: Int, fallback: pid_t) -> pid_t {
        // Never look through an overlay. Only substitute an AX-confirmed foreground menu item.
        guard layer >= Int(CGWindowLevelForKey(.mainMenuWindow)), AXIsProcessTrusted() else { return fallback }
        let system = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(system, 0.1)
        var item: AXUIElement?
        var role: CFTypeRef?
        var owner: pid_t = 0
        guard AXUIElementCopyElementAtPosition(system, Float(point.x), Float(point.y), &item) == .success,
              let item, AXUIElementGetPid(item, &owner) == .success else { return fallback }
        AXUIElementSetMessagingTimeout(item, 0.1)
        guard AXUIElementCopyAttributeValue(item, kAXRoleAttribute as CFString, &role) == .success else { return fallback }
        return menuOwner(layer: layer, role: role as? String, owner: owner,
                         front: NSWorkspace.shared.frontmostApplication?.processIdentifier) ?? fallback
    }

    @MainActor static func windowAt(_ point: CGPoint) -> Self? {
        guard let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
                                                        kCGNullWindowID) as? [[String: Any]] else { return nil }
        var expected: pid_t?
        for item in windows {
            guard let owner = item[kCGWindowOwnerPID as String] as? pid_t,
                  owner != ProcessInfo.processInfo.processIdentifier,
                  let id = item[kCGWindowNumber as String] as? CGWindowID,
                  let values = item[kCGWindowBounds as String] as? NSDictionary,
                  let bounds = CGRect(dictionaryRepresentation: values), bounds.contains(point),
                  (item[kCGWindowAlpha as String] as? Double ?? 1) > 0.05 else { continue }
            let layer = item[kCGWindowLayer as String] as? Int ?? 0
            // A transparent Dock surface may span the entire display. Only skip it when
            // the system-wide AX hit identifies the foreground process underneath.
            if layer == Int(CGWindowLevelForKey(.dockWindow)),
               NSRunningApplication(processIdentifier: owner)?.bundleIdentifier == "com.apple.dock",
               AXIsProcessTrusted() {
                var hit: AXUIElement?
                var pid: pid_t = 0
                let system = AXUIElementCreateSystemWide()
                AXUIElementSetMessagingTimeout(system, 0.1)
                if AXUIElementCopyElementAtPosition(system, Float(point.x), Float(point.y), &hit) == .success,
                   let hit, AXUIElementGetPid(hit, &pid) == .success,
                   pid != owner, pid == NSWorkspace.shared.frontmostApplication?.processIdentifier {
                    expected = pid
                    continue
                }
            }
            if let expected, owner != expected { return nil }
            return Self(pid: resolvedOwner(point, layer: layer, fallback: owner), window: id, bounds: bounds)
        }
        return nil
    }
}
