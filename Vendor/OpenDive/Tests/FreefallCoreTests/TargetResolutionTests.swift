import ApplicationServices
import Testing
@testable import FreefallCore

@Suite struct TargetResolutionTests {
    private func item(_ number: Int, _ role: String, _ title: String = "") -> ElementEntry<Int> {
        let info = AXElementInfo(role: role, title: title, x: 20, y: number, w: 100, h: 10)
        let snapshot = ElementSnapshot(role: role, name: title, frame: [20, Double(number), 100, 10],
                                       enabled: true, pid: 100)
        return ElementEntry(info: info, actionable: true, snapshot: snapshot, ref: number)
    }

    @Test func lateFieldsAndNamedTargetsSurviveThePromptLimit() {
        var controls = (1...250).map { item($0, "AXRow") }
        controls += [item(251, "AXTextArea"), item(252, "AXSearchField"), item(253, "AXButton", "展开详情")]
        let result = ElementReader.targets(controls, request: "请展开详情", limit: 64, incomplete: false,
                                           overlay: false, focused: { $0 == 251 })
        #expect(result.truncated && result.fieldsComplete)
        #expect(result.entries.compactMap(\.info.n) == Array(1...64))
        #expect(result.entries.suffix(3).map(\.ref) == [251, 252, 253])
    }

    @Test func missingDescriptionDoesNotDiscardAnAppKitEditor() throws {
        var error = AXError.failure
        let failure = try #require(AXValueCreate(.axError, &error))
        var values: [Any] = Array(repeating: "", count: 11)
        values[0] = "AXTextArea"
        values[6] = failure
        #expect(AXSearch.usable(values))
        values[2] = failure
        #expect(!AXSearch.usable(values))
        #expect(!AXSearch.usable([]))
    }

    @Test func partiallyVisibleControlsUseTheVisibleAreaOnTheCapturedDisplay() throws {
        let display = DisplayGeometry(id: 2, x: -1000, y: 100, widthPt: 1000, heightPt: 1000, scale: 1)
        let mapping = Mapping(shotW: 1000, shotH: 1000, display: display)
        let field = CGRect(x: -1250, y: 50, width: 500, height: 150)
        let box = try #require(AXSearch.visibleBox(field, mapping: mapping))
        #expect(box.x == 0 && box.y == 0 && box.w == 250 && box.h == 100)
        #expect(AXSearch.visibleBox(field.offsetBy(dx: -250, dy: 0), mapping: mapping) == nil)
        #expect(AXSearch.visibleBox(field.offsetBy(dx: -249, dy: 0), mapping: mapping) == nil)
    }

    @Test func partialTraversalOverlayAndDroppedFieldsDoNotProveUniqueness() {
        let fields = (1...65).map { item($0, "AXTextField") }
        for (incomplete, overlay, limit) in [(true, false, 65), (false, true, 65), (false, false, 64)] {
            let result = ElementReader.targets(fields, request: "", limit: limit, incomplete: incomplete,
                                               overlay: overlay, focused: { $0 == 65 })
            #expect(!result.fieldsComplete)
            #expect(result.entries.contains { $0.ref == 65 })
        }
        var top = item(66, "AXButton")
        top.info.layer = "sheet"
        let sheet = ElementReader.targets(fields + [top], request: "", limit: 1, incomplete: false,
                                           overlay: false, focused: { $0 == 65 })
        #expect(sheet.entries.map(\.ref) == [66])
        #expect(!sheet.fieldsComplete)
    }

    @Test func visualHitCannotPromoteAnUnrelatedParentOrCrossTheOwnerBoundary() {
        for role in ["AXStaticText", "AXImage", "AXGroup"] {
            #expect(ElementBinding.policy(role: role, secure: false, enabled: true, sameOwner: true) == .parent)
        }
        for role in ["AXButton", "AXLink", "AXTextArea", "AXRow", "AXSearchField"] {
            #expect(ElementBinding.policy(role: role, secure: false, enabled: true, sameOwner: true) == .bind)
            #expect(ElementBinding.policy(role: role, secure: false, enabled: false, sameOwner: true) == .refresh)
            #expect(ElementBinding.policy(role: role, secure: true, enabled: true, sameOwner: true) == .refresh)
            #expect(ElementBinding.policy(role: role, secure: false, enabled: true, sameOwner: false) == .refresh)
        }
        for role in ["AXSlider", "AXWindow", "AXWebArea", "AXLayoutArea"] {
            #expect(ElementBinding.policy(role: role, secure: false, enabled: true, sameOwner: true) == .pointer)
        }
    }
}
