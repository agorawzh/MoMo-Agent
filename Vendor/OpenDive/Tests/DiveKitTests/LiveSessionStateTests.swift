import XCTest
@testable import DiveKit

final class LiveSessionStateTests: XCTestCase {
    func testReceiptPreservesEarlierDispatchAndOmitsCommandBodies() {
        var batch = BatchResult()
        batch.results = [
            .init(line: "type private text", ok: true, note: nil),
            .init(line: "press return", ok: false, note: "focus changed"),
            .init(line: "click 100,200", ok: false, note: "skipped"),
        ]
        XCTAssertEqual(batch.outcomes, ["dispatched", "unknown", "skipped"])
        batch.results = [.init(line: "done check", ok: true, note: nil)]
        XCTAssertEqual(batch.outcomes, ["observe"])
    }

    func testStepBudgetExtendsOnlyForSuccessfulActionsWithNewEvidence() {
        let bounds = CGRect(x: 0, y: 0, width: 100, height: 100)
        func frame(_ n: Int) -> Frame {
            Frame(jpeg: Data(), pixelSize: bounds.size, bounds: bounds, displayID: 1,
                  capturedAt: Double(n), frontPID: Int32(n + 1))
        }
        var budget = StepBudget()
        var action = BatchResult()
        action.touchedDesktop = true
        for n in 0..<120 {
            XCTAssertTrue(budget.admit(limit: 60))
            budget.observe(action, before: frame(n), after: frame(n + 1), focus: nil)
        }
        var failed = action
        failed.results.append(LineResult(line: "click 100,100", ok: false, note: nil))
        for _ in 0..<60 {
            XCTAssertTrue(budget.admit(limit: 60))
            budget.observe(BatchResult(), before: frame(1), after: frame(2), focus: nil)
            budget.observe(action, before: frame(1), after: frame(1), focus: nil)
            budget.observe(failed, before: frame(1), after: frame(2), focus: nil)
        }
        XCTAssertFalse(budget.admit(limit: 60))
    }

    @MainActor func testCallsAreBoundToObservationAndIntent() async {
        let state = LiveSessionState()
        state.observed()
        let first = state.ticket
        XCTAssertTrue(state.accepts(first))
        state.observed()
        XCTAssertFalse(state.accepts(first))
        let second = state.ticket
        state.interrupt()
        XCTAssertFalse(state.accepts(second))
        XCTAssertFalse(state.accepts(state.ticket))
        state.observed()
        XCTAssertFalse(state.accepts(second))
        XCTAssertTrue(state.accepts(state.ticket))
    }

    @MainActor func testInterruptionCancelsInFlightBatch() async {
        let state = LiveSessionState()
        let action = Task { try? await Task.sleep(nanoseconds: 1_000_000_000); return BatchResult() }
        state.batch = action
        state.interrupt()
        XCTAssertTrue(action.isCancelled)
        _ = await action.value
    }

    @MainActor func testDuplicateIdentitySurvivesSteeringButNotNewSession() async {
        let state = LiveSessionState()
        XCTAssertNil(state.previous("tool-1"))
        state.remember("tool-1", "already sent")
        state.interrupt()
        state.observed()
        XCTAssertEqual(state.previous("tool-1"), "already sent")
        XCTAssertNil(LiveSessionState().previous("tool-1"))
    }

    @MainActor func testDoneRequiresConsecutiveClaimsPerTask() async {
        let state = LiveSessionState()
        XCTAssertFalse(state.verifying)
        XCTAssertFalse(state.verified(done: true))
        XCTAssertTrue(state.verifying)
        XCTAssertFalse(state.verified(done: false))
        XCTAssertFalse(state.verified(done: true))
        state.interrupt()
        XCTAssertFalse(state.verifying)
        XCTAssertFalse(state.verified(done: true))
        XCTAssertTrue(state.verified(done: true))
        XCTAssertFalse(state.verifying)
        XCTAssertFalse(state.verified(done: true))
    }

    @MainActor func testPreviewTracksTargetUntilPointerChangesDisplays() async {
        let state = LiveSessionState()
        state.preview(2, pointer: 1)
        XCTAssertEqual(state.display(pointer: 1), 2)
        XCTAssertEqual(state.display(pointer: 1), 2)
        XCTAssertEqual(state.display(pointer: 3), 3)
        XCTAssertEqual(state.display(pointer: 1), 1)
        state.preview(2, pointer: 1)
        XCTAssertEqual(state.display(pointer: 2), 2)
        XCTAssertEqual(state.display(pointer: 1), 1)
    }
}
