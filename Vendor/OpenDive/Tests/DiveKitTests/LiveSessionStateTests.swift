import XCTest
@testable import DiveKit

final class LiveSessionStateTests: XCTestCase {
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
        XCTAssertFalse(state.verified(done: true))
        XCTAssertFalse(state.verified(done: false))
        XCTAssertFalse(state.verified(done: true))
        state.interrupt()
        XCTAssertFalse(state.verified(done: true))
        XCTAssertTrue(state.verified(done: true))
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
