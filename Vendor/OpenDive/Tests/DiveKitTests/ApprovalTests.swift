import AppKit
import XCTest
@testable import DiveKit

final class ApprovalTests: XCTestCase {
    private let bounds = CGRect(x: 0, y: 0, width: 800, height: 600)
    private let request = "confirm 1000 100,200 Send draft?"
    private let click = "click 100,200"
    private var frame: Frame {
        let context = CGContext(data: nil, width: 80, height: 60, bitsPerComponent: 8, bytesPerRow: 80,
                                space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)!
        context.clear(bounds)
        return Frame(image: context.makeImage()!, bounds: bounds, displayID: 42)
    }

    @MainActor private func fixture() -> Executor {
        let executor = Executor()
        executor.inspectFrame = { observed, _ in observed }
        let screen = bounds
        executor.displays = { [(UInt32(42), screen)] }
        // Deny the dispatch-stage probe even if an earlier check regresses.
        var count = 0
        executor.reviewTarget = { _ in
            count += 1
            return count < 3 ? ReviewTarget(pid: 10, window: 1, bounds: screen) : nil
        }
        return executor
    }

    @MainActor func testMissingObservationCannotBypassTargetCheck() async {
        let executor = fixture()
        let target = ReviewTarget(pid: 10, window: 1, bounds: bounds, focus: AXUIElementCreateApplication(10))
        executor.reviewTarget = { _ in target }
        executor.onConfirm = { _, _, _ in true }
        executor.dispatchPress = { _, _, _ in XCTFail("Missing image must block dispatch") }
        let missing = Frame(jpeg: Data(), pixelSize: bounds.size, bounds: bounds, displayID: 42)
        let result = await executor.run([request, "press return"], on: missing, step: 1)
        XCTAssertTrue(result.report.contains("Missing target image"), result.report)
        XCTAssertFalse(executor.pendingOutcome)
    }

    @MainActor func testMissingReviewerDeniesAndSkipsRest() async {
        let executor = fixture()
        let result = await executor.run([request, click, "done Sent"], on: frame, step: 1)
        XCTAssertTrue(result.report.contains("No reviewer"))
        XCTAssertFalse(result.touchedDesktop)
        XCTAssertNil(result.finished)
        XCTAssertTrue(executor.confirmed.isEmpty)
    }

    @MainActor func testOnlyOneMatchingActionCanBeReviewed() async {
        let executor = fixture()
        executor.onConfirm = { _, _, _ in XCTFail("Invalid review"); return false }
        for rest in [[], ["click 101,200"], ["click"], ["click 100,200 double"], [click, click],
                     ["press return 2"], ["wait 10", click], ["type anything"]] {
            let result = await executor.run([request] + rest, on: frame, step: 1)
            XCTAssertTrue(result.failed)
            XCTAssertFalse(result.touchedDesktop)
        }
    }

    @MainActor func testDeclineAndExpiredApprovalDoNotDispatch() async {
        for late in [false, true] {
            let executor = fixture()
            executor.onConfirm = { text, point, ms in
                XCTAssertEqual(point, CGPoint(x: 80, y: 120))
                XCTAssertTrue(text.contains("Send draft?"))
                if late { try? await Task.sleep(for: .milliseconds(ms + 5)) }
                return late
            }
            let result = await executor.run([request, click], on: frame, step: 1)
            XCTAssertTrue(result.report.contains("declined or expired"))
            XCTAssertFalse(result.touchedDesktop)
        }
    }

    @MainActor func testWindowChangeAndTakeoverInvalidateApproval() async {
        for takeover in [false, true] {
            let executor = fixture()
            executor.onConfirm = { [weak executor] _, _, _ in
                if takeover { executor?.noteUser(.key) }
                else { executor?.reviewTarget = { _ in nil } }
                return true
            }
            let result = await executor.run([request, click], on: frame, step: 1)
            XCTAssertTrue(result.report.contains(takeover ? "User input" : "target changed"))
            XCTAssertFalse(result.touchedDesktop)
            XCTAssertTrue(executor.confirmed.isEmpty)
        }
    }

    @MainActor func testCancellationOfApprovalRejectsLateCallback() async {
        let executor = fixture()
        executor.onConfirm = { _, _, _ in
            withUnsafeCurrentTask { $0?.cancel() }
            return true
        }
        let result = await Task { await executor.run([request, click], on: frame, step: 1) }.value
        XCTAssertTrue(result.failed)
        XCTAssertFalse(result.touchedDesktop)
    }
}

extension ApprovalTests {
    @MainActor func testNoImplicitSubmission() async {
        let executor = fixture()
        executor.input.frontPID = { nil }
        executor.dispatchPress = { _, _, _ in XCTFail("Unapproved key") }
        for line in ["press return", "press enter", "type hi\\n", "type a\\nb", "hold return"] {
            let result = await executor.run([line], on: frame, step: 1)
            XCTAssertTrue(result.report.contains("confirm"), result.report)
            XCTAssertFalse(result.touchedDesktop)
        }
    }

    @MainActor func testLateApprovalGetsSeparateDispatchWindow() async {
        let executor = fixture()
        let target = ReviewTarget(pid: 10, window: 1, bounds: bounds, focus: AXUIElementCreateApplication(10))
        var now = ContinuousClock.now
        executor.approvalTime = { now }
        executor.reviewTarget = { _ in target }
        executor.onConfirm = { _, _, _ in
            now = now.advanced(by: .milliseconds(999))
            return true
        }
        var pressed = 0
        executor.dispatchPress = { keys, count, beforeDispatch in
            XCTAssertEqual(keys, ["return"])
            beforeDispatch?()
            pressed += count
        }
        executor.onStatus = { [weak executor] line in
            if line == "press return" {
                XCTAssertTrue(executor?.reviewing == true)
                now = now.advanced(by: .milliseconds(200))
            }
        }
        let result = await executor.run([request, "", "# reviewed", "press return"], on: frame, step: 1)
        XCTAssertFalse(result.failed, result.report)
        XCTAssertFalse(executor.reviewing)
        XCTAssertTrue(executor.pendingOutcome)
        XCTAssertEqual(pressed, 1)
        executor.onStatus = nil
        let next = await executor.run(["press return"], on: frame, step: 2)
        XCTAssertTrue(next.failed)
        XCTAssertEqual(pressed, 1)
    }

    @MainActor func testRejectedKeyDispatchDoesNotLeavePendingOutcome() async {
        let executor = fixture()
        let target = ReviewTarget(pid: 10, window: 1, bounds: bounds, focus: AXUIElementCreateApplication(10))
        executor.reviewTarget = { _ in target }
        executor.onConfirm = { _, _, _ in true }
        executor.input.frontPID = { nil }
        var outcomes: [Bool] = []
        executor.onOutcomePending = { outcomes.append($0) }
        let result = await executor.run([request, "press return"], on: frame, step: 1)
        XCTAssertTrue(result.report.contains("keyboard focus changed"), result.report)
        XCTAssertTrue(outcomes.isEmpty)
        XCTAssertFalse(executor.pendingOutcome)
        XCTAssertFalse(executor.reviewing)
    }

    func testAXRetriesJustOnce() {
        var timeouts = [Float]()
        let result: Int? = ActionRisk.retry { t in
            timeouts.append(t)
            return timeouts.count == 2 ? 42 : nil
        }
        XCTAssertEqual(result, 42)
        XCTAssertEqual(timeouts, [0.06, 0.20])
        XCTAssertNil(ActionRisk.retry { _ -> Int? in nil })
    }

    @MainActor func testReturningToPointerScreenAndReset() async {
        let executor = fixture()
        var pointer: UInt32 = 11
        executor.pointerDisplay = { pointer }
        var pressed = 0
        executor.dispatchPress = { _, count, _ in pressed += count }
        _ = await executor.run(["display 42"], on: frame, step: 1)
        let blocked = await executor.run(["press tab"], on: frame, step: 2)
        XCTAssertTrue(blocked.failed)
        pointer = 42
        _ = await executor.run(["press tab"], on: frame, step: 2)
        XCTAssertEqual(pressed, 0, "Moving the pointer does not focus a field")
        executor.quiet.button = 0
        executor.noteUser(.button)
        _ = await executor.run(["press tab"], on: frame, step: 3)
        _ = await executor.run(["display 42"], on: frame, step: 4)
        _ = await executor.run(["press tab"], on: frame, step: 5)
        XCTAssertEqual(pressed, 2)
        executor.userInterrupted = true
        executor.reset()
        XCTAssertFalse(executor.userInterrupted)
    }
}
