import AppKit

/// Reads the target app's element table (`ax.elements`) with the same walk
/// `ax.query` uses (`AXSearch`), and re-reads one element before acting.
///
/// Privacy: only the app the capture is bound to (pid plus start time) is
/// read, never another app; password fields and what is under them are never
/// listed; partially visible controls are mapped to the visible intersection.
public enum ElementReader {
    /// Roles the model acts on directly (listed first).
    static let actionable: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union(["AXCell", "AXRow"])

    public static func snapshot(_ n: AXNode) -> ElementSnapshot? {
        let role = n.role
        guard !role.isEmpty, let f = n.frame else { return nil }  // gone, or not on screen
        let name = [n.title, n.label, n.string("AXPlaceholderValue") ?? "", n.identifier].joined(separator: "\u{1F}")
        return ElementSnapshot(role: role, name: name, frame: [Double(f.minX), Double(f.minY), Double(f.width), Double(f.height)],
                               enabled: n.enabled, pid: n.pid)
    }

    /// The numbered table for one frame: actionable and enabled first, at most `limit`.
    public static func table(of app: NSRunningApplication?, mapping: Mapping?, limit: Int = ElementOrdering.defaultLimit)
        -> (entries: [ElementEntry<AXNode>], truncated: Bool)
    {
        guard let app, let mapping else { return ([], true) }
        let walk = AXSearch.collect(of: app, mapping: mapping)
        let (numbered, cut) = ElementOrdering.numbered(walk.entries, limit: limit)
        return (numbered, walk.incomplete || cut)
    }

    /// Pick the prompt subset locally. Keep reading order for the chosen controls.
    /// The request only affects visibility, never authorization or automatic dispatch.
    static func targets<Ref>(_ candidates: [ElementEntry<Ref>], request: String, limit: Int,
                             incomplete: Bool, overlay: Bool, focused: (Ref) -> Bool)
        -> (entries: [ElementEntry<Ref>], truncated: Bool, fieldsComplete: Bool) {
        let controls = candidates.filter(\.actionable)
        let ordered = ElementOrdering.numbered(controls, limit: controls.count).0
        let query = String(request.prefix(4096)).lowercased()
        func rank(_ item: ElementEntry<Ref>) -> Int {
            let layer = item.info.layer == nil ? 6 : 0
            if focused(item.ref) { return layer }
            if !item.snapshot.enabled { return layer + 5 }
            let field = AXNode.textRoles.contains(item.info.role)
            let names = [item.info.title, item.info.label, item.info.placeholder, item.info.help]
            if names.contains(where: { name in
                guard let name, (2...80).contains(name.count) else { return false }
                return query.contains(name.lowercased())
            }) { return layer + (field ? 1 : 3) }
            return layer + (field ? 2 : 4)
        }
        let selected: [ElementEntry<Ref>]
        if ordered.count > limit {
            let buckets = Dictionary(grouping: ordered, by: rank)
            selected = Array(buckets.keys.sorted().flatMap { buckets[$0] ?? [] }.prefix(limit))
        } else {
            selected = ordered
        }
        let fields = { (item: ElementEntry<Ref>) in AXNode.textRoles.contains(item.info.role) }
        let complete = !incomplete && !overlay && !controls.contains { $0.info.layer != nil }
            && controls.filter(fields).count == selected.filter(fields).count
        return (ElementOrdering.numbered(selected, limit: limit).0, incomplete || controls.count > limit, complete)
    }
}
