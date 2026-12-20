import Foundation
import FreefallCore
import XCTest
@testable import DiveKit

final class StreamActionTests: XCTestCase {
    func testBrowserEvidenceUsesBundleIdentity() {
        XCTAssertTrue(StreamAction.isBrowser("com.vivaldi.Vivaldi"))
        XCTAssertTrue(StreamAction.isBrowser("com.openai.atlas"))
        XCTAssertFalse(StreamAction.isBrowser("Google Chrome"))
        XCTAssertFalse(StreamAction.isBrowser(nil))
    }

    func testNewTabIsOnlyEarlyInAnObservedBrowser() throws {
        let command = try XCTUnwrap(CommandParser.parse("press cmd+t")).get()
        for (app, expected) in [("com.google.Chrome", true), ("com.apple.Safari", true), ("com.apple.Terminal", false)] {
            XCTAssertEqual(StreamAction.permits("navigate", command: command, control: nil, focus: "other",
                                               selection: nil, searchMatches: false, frontBundle: app), expected)
        }
        XCTAssertFalse(try permits("navigate", "press cmd+t"))
    }
    func permits(_ method: String, _ text: String, role: String? = nil, title: String? = nil,
                 focus: String? = nil, selected: Int = 0, matched: Bool = false) throws -> Bool {
        let parsed = try XCTUnwrap(CommandParser.parse(text)).get()
        let control = role.map { AXElementInfo(role: $0, title: title, x: 0, y: 0, w: 80, h: 40) }
        return StreamAction.permits(method, command: parsed, control: control, focus: focus,
                                    selection: NSRange(location: 0, length: selected), searchMatches: matched)
    }

    func testClickNeedsKnownControlAndChecksActualLabel() throws {
        let click = "click 10,20"
        XCTAssertTrue(try permits("click", click, role: "AXLink", title: "设置"))
        XCTAssertTrue(try permits("focus", click, role: "AXTextArea"))
        XCTAssertFalse(try permits("click", click))
        XCTAssertFalse(try permits("focus", click, role: "AXButton", title: "浏览"))
        for title in ["确认", "确定", "同意", "继续", "立即支付", "授权", "Submit", "Delete file", "  ", "确认删除"] {
            XCTAssertFalse(try permits("click", click, role: "AXButton", title: title))
        }
    }

    func testTypingAndReturnRequireAppropriateField() throws {
        XCTAssertTrue(try permits("type", "type 原文", role: "AXTextArea", focus: "text_area"))
        XCTAssertFalse(try permits("type", "type 原文", role: "AXTextArea", focus: "text_area", selected: 2))
        XCTAssertFalse(try permits("type", "type 原文", role: "AXTextField", focus: "secure"))
        XCTAssertFalse(try permits("type", "type 原文", role: "AXButton", focus: "text_field"))
        XCTAssertTrue(try permits("search", "press return", focus: "search", matched: true))
        XCTAssertFalse(try permits("search", "press return", focus: "search"))
        XCTAssertFalse(try permits("search", "press return", focus: "text_area", matched: true))
    }

    func testStreamingCannotMasqueradeAsNavigation() throws {
        XCTAssertTrue(try permits("navigate", "press cmd+f"))
        XCTAssertTrue(try permits("scroll", "scroll 30,50 down 4"))
        for command in ["press cmd+delete", "press cmd+v", "press return", "type test", "press cmd+f 2"] {
            XCTAssertFalse(try permits("navigate", command))
        }
    }
}
