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
    public let fieldsComplete: Bool

    public func control(_ number: Int) -> AXElementInfo? {
        entries[number]?.info
    }

    private init(token: String, wire: Data, entries: [Int: ElementEntry<AXNode>],
                 owner: NSRunningApplication, focused: Int?, truncated: Bool, fieldsComplete: Bool) {
        self.token = token
        self.wire = wire
        self.entries = entries
        self.owner = owner
        self.focused = focused
        self.selection = focused.flatMap { entries[$0]?.ref.selectedRange }
        self.truncated = truncated
        self.fieldsComplete = fieldsComplete
    }

    public static func read(pid: pid_t, token: String, bounds: CGRect, request: String = "") async -> Observation? {
        await Task.detached(priority: .userInitiated) {
            guard let app = NSRunningApplication(processIdentifier: pid), app.isActive,
                  pid != ProcessInfo.processInfo.processIdentifier, !bounds.isEmpty else { return nil }
            let display = DisplayGeometry(id: 0, x: bounds.minX, y: bounds.minY,
                                          widthPt: bounds.width, heightPt: bounds.height, scale: 1)
            let mapping = Mapping(shotW: 1000, shotH: 1000, display: display)
            let walk = AXSearch.collect(of: app, mapping: mapping)
            let focused = AXNode.application(pid: pid).focused
            let (items, truncated, fieldsComplete) = ElementReader.targets(
                walk.entries, request: request, limit: ElementOrdering.defaultLimit,
                incomplete: walk.incomplete, overlay: walk.overlay
            ) { node in
                focused.map { CFEqual($0.element, node.element) } ?? false
            }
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
                               focused: focusID, truncated: truncated, fieldsComplete: fieldsComplete)
        }.value
    }

    /// A nil point denotes typing into the field already focused in this observation.
    public func binding(_ number: Int, at point: CGPoint?) async -> ElementBinding? {
        guard let item = entries[number], item.snapshot.enabled,
              point != nil || focused == number else { return nil }
        let binding = ElementBinding(ref: item.ref, snapshot: item.snapshot, owner: owner, point: point, selection: selection)
        return await binding.isCurrent() ? binding : nil
    }
}
