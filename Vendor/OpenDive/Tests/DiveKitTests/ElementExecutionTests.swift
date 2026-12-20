import XCTest
import FreefallCore
@testable import DiveKit

final class ElementExecutionTests: XCTestCase {
    @MainActor func testRevocationDuringMainActorHitTestPreventsPress() async {
        let executor = Executor()
        executor.taskAuthorization = { true }
        var batch = BatchResult()
        let action = AXAction(method: "ax_press", recheck: {
            await MainActor.run {
                // A synchronous AppKit hit test can re-enter the host before returning.
                executor.taskAuthorization = { false }
            }
            return true
        }, dispatch: {
            XCTFail("Revoked while resolving the target")
            return false
        })
        do {
            try await executor.runElement(action, batch: &batch) {}
            XCTFail("Expected refusal after the hit test")
        } catch is InputError {
            XCTAssertFalse(batch.uncertainElementAction)
            XCTAssertFalse(executor.pendingOutcome)
        } catch { XCTFail("\(error)") }
    }

    @MainActor func testSlowButtonAcknowledgementDoesNotBlockOrReplay() async throws {
        var presses = 0
        let action = AXAction(method: "ax_press", recheck: { true }, dispatch: {
            XCTAssertFalse(Thread.isMainThread)
            presses += 1
            Thread.sleep(forTimeInterval: 0.12)
            return true
        })
        let executor = Executor()
        executor.taskAuthorization = { true }
        var batch = BatchResult()
        try await executor.runElement(action, batch: &batch) {}
        XCTAssertEqual(presses, 1)
        XCTAssertFalse(batch.uncertainElementAction)
    }

    @MainActor func testStaleControlOrChangedFrameRefusesBeforeWrite() async {
        for current in [false, true] {
            let executor = Executor()
            executor.taskAuthorization = { true }
            var batch = BatchResult()
            let action = AXAction(method: "ax_insert", recheck: { current }, dispatch: {
                XCTFail("Stale input")
                return false
            })
            do {
                try await executor.runElement(action, batch: &batch) {
                    throw InputError("Foreground changed")
                }
                XCTFail("Expected refusal")
            } catch is InputError {
                XCTAssertFalse(batch.uncertainElementAction)
                XCTAssertFalse(executor.pendingOutcome)
            } catch { XCTFail("\(error)") }
        }
    }

    @MainActor func testRevokedOrInterruptedLeaseNeverDispatches() async {
        let executor = Executor()
        let action = AXAction(method: "ax_press", recheck: { true }, dispatch: { XCTFail("unauthorized"); return false })
        for authorized in [false, true] {
            var batch = BatchResult()
            executor.taskAuthorization = { authorized }
            executor.userInterrupted = authorized
            do {
                try await executor.runElement(action, batch: &batch) {}
                XCTFail("Expected refusal")
            } catch is InputError {
                XCTAssertFalse(batch.uncertainElementAction)
                XCTAssertFalse(executor.pendingOutcome)
            } catch { XCTFail("\(error)") }
        }
    }

    @MainActor func testUncertainActionStopsWithoutDispatchingAgain() async {
        for accepted in [false, true] {
            let executor = Executor()
            executor.taskAuthorization = { true }
            var writes = 0
            var methods: [String] = []
            executor.onElementAction = { methods.append($0) }
            executor.dispatchType = { _ in XCTFail("Unexpected keyboard retry") }
            let action = AXAction(method: "ax_insert", recheck: { true }, dispatch: { writes += 1; return accepted }, verify: { false })
            var batch = BatchResult()
            do {
                try await executor.runElement(action, batch: &batch) {}
                XCTFail("Unconfirmed edit accepted")
            } catch is InputError {
                XCTAssertEqual(writes, 1)
                XCTAssertTrue(batch.uncertainElementAction)
                XCTAssertTrue(executor.pendingOutcome)
                XCTAssertEqual(methods, ["uncertain"])
            } catch { XCTFail("\(error)") }
        }
    }

    @MainActor func testInsertTimeoutCanOnlyBeResolvedByReadback() async {
        var writes = 0, reads = 0
        let action = AXAction(method: "ax_insert", recheck: { true },
                              dispatch: { writes += 1; return false },
                              verify: { reads += 1; return reads == 3 })
        let confirmed = await action.run()
        XCTAssertTrue(confirmed)
        XCTAssertEqual(writes, 1)
        XCTAssertEqual(reads, 3)
        let unknown = AXAction(method: "ax_insert", recheck: { true }, dispatch: { false })
        let result = await unknown.run()
        XCTAssertFalse(result)
    }

    @MainActor func testDelayedReadbackRetriesOnlyObservation() async throws {
        var writes = 0, reads = 0
        let executor = Executor()
        executor.taskAuthorization = { true }
        let action = AXAction(method: "ax_focus", recheck: { true }, dispatch: { writes += 1; return true },
                              verify: { reads += 1; return reads == 2 })
        var batch = BatchResult()
        try await executor.runElement(action, batch: &batch) {}
        XCTAssertEqual(writes, 1)
        XCTAssertEqual(reads, 2)
        XCTAssertFalse(batch.uncertainElementAction)
    }
}
