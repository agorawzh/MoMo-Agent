import AppKit

/// Geometry only. Never include field values, labels, or off-screen controls.
enum ButtonLocations {
    static func centers(pid: pid_t, frame: Frame) -> [String] {
        let app = AXUIElementCreateApplication(pid)
        let deadline = ProcessInfo.processInfo.systemUptime + 0.12
        func read(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
            guard ProcessInfo.processInfo.systemUptime < deadline else { return nil }
            AXUIElementSetMessagingTimeout(element, 0.04)
            var result: CFTypeRef?
            return AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success ? result : nil
        }
        guard let window = read(app, kAXFocusedWindowAttribute),
              CFGetTypeID(window) == AXUIElementGetTypeID() else { return [] }
        var queue = [window as! AXUIElement]
        var points: [(x: Int,y: Int)] = []
        var index = 0
        while index < queue.count, points.count < 24, ProcessInfo.processInfo.systemUptime < deadline {
            let node = queue[index]
            index += 1
            guard let role = read(node, kAXRoleAttribute) as? String else { continue }
            if role != kAXButtonRole {
                if queue.count < 96, let children = read(node, kAXChildrenAttribute) as? [AXUIElement] {
                    queue.append(contentsOf: children.prefix(96 - queue.count))
                }
                continue
            }
            var origin = CGPoint.zero, size = CGSize.zero
            guard let pos = read(node, kAXPositionAttribute), let dim = read(node, kAXSizeAttribute),
                  CFGetTypeID(pos) == AXValueGetTypeID(), CFGetTypeID(dim) == AXValueGetTypeID(),
                  AXValueGetValue(pos as! AXValue, .cgPoint, &origin),
                  AXValueGetValue(dim as! AXValue, .cgSize, &size), size.width >= 18, size.height >= 12 else { continue }
            let center = CGPoint(x: origin.x + size.width / 2, y: origin.y + size.height / 2)
            guard let grid = frame.grid(center) else { continue }
            var hit: AXUIElement?
            if AXUIElementCopyElementAtPosition(app, Float(center.x), Float(center.y), &hit) == .success, hit == node {
                points.append(grid)
            }
        }
        return points.sorted { ($0.y,$0.x) < ($1.y,$1.x) }.map { "\($0.x),\($0.y)" }
    }
}
