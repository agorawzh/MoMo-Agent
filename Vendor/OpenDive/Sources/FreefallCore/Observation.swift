import AppKit

/// One immutable, frame-bound AX table. Handles never leave the Mac.
public final class Observation: @unchecked Sendable {
    public let token: String
    public let wire: Data
    private let entries: [Int: ElementEntry<AXNode>]
    private let owner: NSRunningApplication
    public let focused: Int?
    public let selection: NSRange?
    public let truncated: Bool

    public func control(_ number: Int) -> AXElementInfo? {
        entries[number]?.info
    }

    private init(token: String, wire: Data, entries: [Int: ElementEntry<AXNode>],
                 owner: NSRunningApplication, focused: Int?, truncated: Bool) {
        self.token = token
        self.wire = wire
        self.entries = entries
        self.owner = owner
        self.focused = focused
        self.selection = focused.flatMap { entries[$0]?.ref.selectedRange }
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

    /// A nil point denotes typing into the field already focused in this observation.
    public func binding(_ number: Int, at point: CGPoint?) async -> ElementBinding? {
        guard let item = entries[number], item.snapshot.enabled,
              point != nil || focused == number else { return nil }
        let binding = ElementBinding(item: item, owner: owner, point: point, selection: selection)
        return await binding.isCurrent() ? binding : nil
    }
}
