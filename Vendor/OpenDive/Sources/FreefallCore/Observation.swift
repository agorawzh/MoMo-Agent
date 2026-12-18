import AppKit

/// One immutable, frame-bound AX table. Handles never leave the Mac.
public final class Observation: @unchecked Sendable {
    public let token: String
    public let wire: Data
    private let entries: [Int: ElementEntry<AXNode>]
    private let owner: NSRunningApplication
    public let focused: Int?
    public let truncated: Bool

    private init(token: String, wire: Data, entries: [Int: ElementEntry<AXNode>],
                 owner: NSRunningApplication, focused: Int?, truncated: Bool) {
        self.token = token
        self.wire = wire
        self.entries = entries
        self.owner = owner
        self.focused = focused
        self.truncated = truncated
    }

    public static func read(pid: pid_t, token: String, bounds: CGRect) async -> Observation? {
        await Task.detached(priority: .userInitiated) {
            guard let app = NSRunningApplication(processIdentifier: pid), app.isActive,
                  pid != ProcessInfo.processInfo.processIdentifier, !bounds.isEmpty else { return nil }
            let display = DisplayGeometry(id: 0, x: bounds.minX, y: bounds.minY,
                                          widthPt: bounds.width, heightPt: bounds.height, scale: 1)
            let mapping = Mapping(shotW: 1000, shotH: 1000, display: display)
            let (items, truncated) = ElementReader.table(of: app, mapping: mapping, limit: 64)
            let focused = AXNode.application(pid: pid).focused
            var controls = [Int: ElementEntry<AXNode>]()
            var visible = [AXElementInfo]()
            var focusID: Int?
            for entry in items where entry.actionable && entry.snapshot.pid == pid {
                var info = entry.info
                guard let n = info.n else { continue }
                info.dialog = nil
                info.value = nil
                info.title = info.title.map { String($0.prefix(80)) }
                info.label = info.label.map { String($0.prefix(80)) }
                info.placeholder = info.placeholder.map { String($0.prefix(80)) }
                info.id = info.id.map { String($0.prefix(80)) }
                if let focused, CFEqual(focused.element, entry.ref.element) { focusID = n }
                visible.append(info)
                controls[n] = entry
            }
            guard !visible.isEmpty, app.isActive, !app.isTerminated,
                  let wire = try? JSONEncoder().encode(visible) else { return nil }
            return Observation(token: token, wire: wire, entries: controls, owner: app,
                               focused: focusID, truncated: truncated)
        }.value
    }

    public func checked(_ number: Int, command: String, bounds: CGRect) async -> Bool {
        await Task.detached(priority: .userInitiated) { [self] in
            guard let item = entries[number], item.snapshot.enabled, !owner.isTerminated, owner.isActive,
                  !item.ref.isSecure, let now = ElementReader.snapshot(item.ref), now.enabled,
                  ElementCheck.changed(item.snapshot, now) == nil else { return false }
            if command.hasPrefix("type ") {
                guard item.ref.isText, let field = AXNode.application(pid: now.pid).focused else { return false }
                return CFEqual(field.element, item.ref.element)
            }
            let x = item.info.x + item.info.w / 2, y = item.info.y + item.info.h / 2
            guard command == "click \(x),\(y)" else { return false }
            let point = CGPoint(x: bounds.minX + bounds.width * Double(x) / 1000,
                                y: bounds.minY + bounds.height * Double(y) / 1000)
            var hit = AXNode.systemWide.element(at: point)
            for _ in 0..<8 {
                guard let node = hit, node.pid == now.pid else { return false }
                if CFEqual(node.element, item.ref.element) { return true }
                hit = node.parent
            }
            return false
        }.value
    }
}
