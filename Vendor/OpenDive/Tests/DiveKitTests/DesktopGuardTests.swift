import XCTest
@testable import DiveKit

final class DesktopGuardTests: XCTestCase {
    @MainActor func testApplicationBindingCannotBeRetargetedOrSkipAuthorization() async throws {
        let app = try XCTUnwrap(AppLauncher.Target("Finder", exactOnly: true))
        let executor = Executor()
        executor.taskAuthorization = { false }
        let observed = frame(22)
        let changed = await executor.run(["open Different"], on: observed, step: 1, application: app)
        XCTAssertTrue(changed.report.contains("Invalid application binding"))
        let revoked = await executor.run(["open Finder"], on: observed, step: 2, application: app)
        XCTAssertTrue(revoked.report.contains("authorization expired"))
        XCTAssertTrue(executor.confirmed.isEmpty)
    }

    private func frame(_ id: UInt32) -> Frame {
        Frame(jpeg: Data(), pixelSize: .zero, bounds: CGRect(x: -800, y: 0, width: 800, height: 600), displayID: id)
    }

    @MainActor func testPreviewDoesNotMoveAndRequiresNewTarget() async {
        let executor = Executor()
        executor.input.frontPID = { nil } // Prevent any key dispatch if validation regresses.
        let second = frame(22)
        executor.displays = { [(UInt32(22), second.bounds)] }
        executor.input.onPointer = { _ in XCTFail("preview moved pointer") }
        let result = await executor.run(["display 22", "done old frame"], on: frame(11), step: 1)
        XCTAssertEqual(result.displayPreview, 22)
        XCTAssertFalse(result.touchedDesktop)
        XCTAssertNil(result.finished)
        let blocked = await executor.run(["press left"], on: second, step: 2)
        XCTAssertTrue(blocked.report.contains("Preview only"), blocked.report)
        let removed = await executor.run(["display 11"], on: second, step: 3)
        XCTAssertTrue(removed.failed)
    }

    @MainActor func testUserInputAndLayoutInvalidateObservedFrame() async {
        let executor = Executor()
        executor.input.frontPID = { nil } // Prevent any key dispatch if validation regresses.
        executor.quiet.key = 0
        let old = frame(22)
        executor.noteUser(.key)
        let stale = await executor.run(["press left"], on: old, step: 1)
        XCTAssertTrue(stale.report.contains("since capture"), stale.report)
        executor.displays = { [] }
        let missing = await executor.run(["press left"], on: frame(22), step: 2)
        XCTAssertTrue(missing.report.contains("display"), missing.report)
    }

    @MainActor func testInputOwnerAndUnicodeChunks() async throws {
        let driver = InputDriver()
        driver.frontPID = { 20 }
        try driver.checkOwner(20)
        XCTAssertThrowsError(try driver.checkOwner(21))
        driver.interrupted = { true }
        XCTAssertThrowsError(try driver.checkOwner(20))
        let text = String(repeating: "x", count: 15) + "😀中文🍎"
        let chunks = InputDriver.chunks(text)
        XCTAssertTrue(chunks.allSatisfy { $0.count <= 16 })
        XCTAssertEqual(chunks.map { String(decoding: $0, as: UTF16.self) }.joined(), text)
    }

    func testAmbiguousShortcutIsNotReviewable() {
        guard case .failure? = CommandParser.parse("press cmd+a+return") else {
            return XCTFail("Ambiguous chord accepted")
        }
    }

    func testMetricsDropUnknownInputAndProviderErrors() {
        let r = TaskLog.redact(["message":"secret", "line":"secret", "reason":"secret"])
        XCTAssertFalse(String(describing: r).contains("secret"))
        XCTAssertEqual(TaskLog.redact(["line":"type\tsecret"])["line"] as? String, "type")
    }
}

extension DesktopGuardTests {
    @MainActor func testLocalRiskChecksWhenModelSkipsConfirm() async {
        for label in ["Send", "Delete file", "Pay now", "发送邮件", "确认下单"] {
            XCTAssertTrue(ActionRisk.riskyLabel(label))
        }
        for label in ["Sender", "Playback", "Open", "预览"] { XCTAssertFalse(ActionRisk.riskyLabel(label)) }
        XCTAssertTrue(ActionRisk.riskyShortcut(["return"]))
        for alias in ["cmd", "command", "meta", "super"] {
            for key in ["return", "enter", "backspace", "delete", "forwarddelete"] {
                XCTAssertTrue(ActionRisk.riskyShortcut([alias, key]))
            }
        }
        let executor = Executor()
        executor.input.frontPID = { nil }
        let observed = frame(7)
        executor.displays = { [(UInt32(7), observed.bounds)] }
        let result = await executor.run(["press cmd+return", "done sent"], on: observed, step: 1)
        XCTAssertTrue(result.report.contains("requires confirm"), result.report)
        XCTAssertNil(result.finished)
        XCTAssertFalse(result.touchedDesktop)
    }
}

extension DesktopGuardTests {
    @MainActor func testPinnedDisplayRejectsPreviewAndCrossScreenInput() async {
        let executor = Executor()
        executor.sharedDisplay = 11
        let a = frame(11), b = frame(22)
        executor.displays = { [(a.displayID, a.bounds), (b.displayID, b.bounds)] }
        executor.pointerDisplay = { 22 }
        executor.dispatchPress = { _, _, _ in XCTFail("Cross-screen input") }
        let preview = await executor.run(["display 22"], on: a, step: 1)
        XCTAssertNil(preview.displayPreview)
        XCTAssertTrue(preview.failed)
        let moved = await executor.run(["press tab"], on: a, step: 2)
        XCTAssertTrue(moved.failed)
        executor.pointerDisplay = { 11 }
        let wrongFrame = await executor.run(["press tab"], on: b, step: 3)
        XCTAssertTrue(wrongFrame.failed)
    }
}
