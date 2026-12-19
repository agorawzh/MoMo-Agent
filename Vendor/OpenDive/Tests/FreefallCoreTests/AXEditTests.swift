import Foundation
import Testing
@testable import FreefallCore

@Suite struct AXEditTests {
    @Test func preservesBothSidesOfCaretAndSelection() {
        let original = "A🐾中文"
        let caret = AXEdit(value: original, selection: NSRange(location: 3, length: 0), inserting: "!")
        #expect(caret?.expected == "A🐾!中文")
        let replaced = AXEdit(value: original, selection: NSRange(location: 1, length: 2), inserting: "B")
        #expect(replaced?.expected == "AB中文")
        #expect(AXEdit(value: "", selection: NSRange(location: 0, length: 0), inserting: "测")?.expected == "测")
    }

    @Test func rejectsStaleOrSplitUTF16Ranges() {
        for range in [NSRange(location: 1, length: 0), NSRange(location: 0, length: 3),
                      NSRange(location: NSNotFound, length: 1), NSRange(location: 2, length: Int.max)] {
            #expect(AXEdit(value: "🐾", selection: range, inserting: "x") == nil)
        }
    }
}
