import AppKit
import XCTest
@testable import DiveKit

final class ClipboardReceiptTests: XCTestCase {
    @MainActor func testPrivateImageFileAndTextRepresentations() async throws {
        let board = NSPasteboard.withUniqueName()
        defer { board.releaseGlobally() }
        let original = board.changeCount
        XCTAssertNil(ClipboardReceipt.capture(board, after: original, id: "no-change"))
        board.clearContents()
        board.setString("fallback", forType: .string)
        let bitmap = try XCTUnwrap(NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 2, pixelsHigh: 2,
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
            bytesPerRow: 0, bitsPerPixel: 0))
        board.setData(try XCTUnwrap(bitmap.representation(using: .png, properties: [:])), forType: .png)
        guard case .object(let image) = ClipboardReceipt.capture(board, after: original, id: "copy1")
        else { return XCTFail("Expected an image") }
        XCTAssertEqual(image.metadata(on: board), ["id": "copy1", "kind": "image"])
        board.clearContents()
        board.setString("file:///tmp/example.png", forType: .fileURL)
        board.setString("example.png", forType: .string)
        XCTAssertNil(image.metadata(on: board))
        guard case .object(let files) = ClipboardReceipt.capture(board, after: image.count, id: "copy2")
        else { return XCTFail("Expected a file reference") }
        XCTAssertEqual(files.metadata(on: board), ["id": "copy2", "kind": "files"])
        board.clearContents()
        board.setString("draft", forType: .string)
        guard case .text("draft", let count) = ClipboardReceipt.capture(board, after: files.count, id: "copy3")
        else { return XCTFail("Missing ordinary text") }
        board.clearContents()
        board.setString("promise", forType: .init("com.apple.pasteboard.promised-file-url"))
        board.setString("preview", forType: .string)
        XCTAssertNil(ClipboardReceipt.capture(board, after: count, id: "copy4"))
    }

    func testShortcutAliasesAndUnsafeTargets() {
        XCTAssertTrue(ClipboardReceipt.endsWithCopy(["press cmd+a", "press command+c"]))
        XCTAssertFalse(ClipboardReceipt.endsWithCopy(["press cmd+c", "press cmd+v"]))
        XCTAssertFalse(ClipboardReceipt.endsWithCopy(["type cmd+c"]))
        XCTAssertTrue(ClipboardReceipt.containsPaste(["press cmd+v"]))
        XCTAssertTrue(ClipboardReceipt.containsPaste(["click 1,2", "key command+v"]))
        XCTAssertTrue(ClipboardReceipt.containsPaste(["hotkey meta+v 2"]))
        XCTAssertFalse(ClipboardReceipt.containsPaste(["type press cmd+v", "press cmd+c"]))
        XCTAssertFalse(ClipboardReceipt.acceptsFocus(kind: "secure", role: "AXTextArea"))
        XCTAssertFalse(ClipboardReceipt.acceptsFocus(kind: "other", role: "AXScrollArea"))
        XCTAssertTrue(ClipboardReceipt.acceptsFocus(kind: "text_area", role: "AXTextArea"))
        XCTAssertTrue(ClipboardReceipt.acceptsFocus(kind: "other", role: "AXList"))
    }
}
