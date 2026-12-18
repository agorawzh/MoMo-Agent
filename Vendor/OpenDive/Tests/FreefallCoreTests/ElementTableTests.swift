import Foundation
import Testing
@testable import FreefallCore

@Suite struct ElementTableTests {
    func snap(_ role: String = "AXButton", name: String = "Send", f: [Double] = [10, 20, 60, 24], enabled: Bool = true, pid: Int32 = 42)
        -> ElementSnapshot
    {
        ElementSnapshot(role: role, name: name, frame: f, enabled: enabled, pid: pid)
    }

    @Test func staleCheckComparesRoleNameAndFrame() {
        let then = snap()
        #expect(ElementCheck.changed(then, snap()) == nil)
        #expect(ElementCheck.changed(then, snap(f: [10.6, 20, 60, 24.4])) == nil)  // rounding
        #expect(ElementCheck.changed(then, snap(enabled: false)) == nil)  // reported separately
        #expect(ElementCheck.changed(then, nil) == "element gone")
        #expect(ElementCheck.changed(then, snap("AXStaticText")) == "role changed")
        #expect(ElementCheck.changed(then, snap(name: "Delete")) == "label changed")
        #expect(ElementCheck.changed(then, snap(f: [10, 60, 60, 24])) == "frame changed")
        #expect(ElementCheck.changed(then, snap(pid: 7)) == "element in another process")
    }

    func entry(_ role: String, _ x: Int, _ y: Int, actionable: Bool, enabled: Bool = true, ref: Int) -> ElementEntry<Int> {
        ElementEntry(info: AXElementInfo(role: role, title: "t\(ref)", x: x, y: y, w: 10, h: 10), actionable: actionable,
                     snapshot: snap(role, name: "t\(ref)", enabled: enabled), ref: ref)
    }

    @Test func tableListsActionableFirstInReadingOrderAndCaps() {
        let items = [
            entry("AXStaticText", 0, 0, actionable: false, ref: 1),
            entry("AXButton", 50, 100, actionable: true, ref: 2),
            entry("AXButton", 10, 100, actionable: true, ref: 3),
            entry("AXButton", 0, 0, actionable: true, enabled: false, ref: 4),
            entry("AXTextField", 0, 40, actionable: true, ref: 5),
        ]
        let (all, cut) = ElementOrdering.numbered(items)
        #expect(all.map(\.ref) == [5, 3, 2, 4, 1] && !cut)
        #expect(all.map { $0.info.n } == [1, 2, 3, 4, 5])
        #expect(all[3].info.enabled == false && all[0].info.enabled == nil)
        let (few, cut2) = ElementOrdering.numbered(items, limit: 2)
        #expect(few.map(\.ref) == [5, 3] && cut2)
        #expect(ElementOrdering.sameTable(all, ElementOrdering.numbered(items).0))
        #expect(!ElementOrdering.sameTable(all, few))
    }

    @Test func storeKeepsTheLastTables() {
        var s = ElementTableStore<Int>(capacity: 2)
        let (t, _) = ElementOrdering.numbered([entry("AXButton", 0, 0, actionable: true, ref: 9)])
        let a = s.add(t), b = s.add(t), c = s.add(t)
        #expect(Set([a, b, c]).count == 3 && s.latest == c)
        #expect(s.lookup(table: a, n: 1) == nil)  // evicted
        #expect(s.lookup(table: c, n: 1)?.ref == 9 && s.lookup(table: c, n: 2) == nil)
    }
}
