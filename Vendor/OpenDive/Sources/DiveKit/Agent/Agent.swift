// Adapted from OpenDive 18806c62, Sources/DiveKit/Agent/Agent.swift.
// Qwen supplies one decision at a time through MoMo's existing call gateway.
// The host owns action authorization and keeps the original display fixed.
import Foundation
import CoreGraphics

@MainActor public final class BrowseAgent {
    public let id: UUID
    public let display: CGDirectDisplayID
    public private(set) var step = 0
    public private(set) var confirming = false
    private let deadline = ContinuousClock.now.advanced(by: .seconds(24))
    private var previous: Frame?
    private var expected: UUID?
    private var cancelled = false

    public init(id: UUID, display: CGDirectDisplayID) {
        self.id = id
        self.display = display
    }

    public var active: Bool {
        !cancelled && .now < deadline && ScreenCapture.displayUnderPointer() == display
    }

    public func stop() {
        cancelled = true
        expected = nil
        previous = nil
    }

    private func capture() async -> Frame? {
        guard active, !Task.isCancelled else { return nil }
        let frame = try? await ScreenCapture.capture(display: display, maxWidth: 1280, includeOwnWindows: true)
        return active ? frame : nil
    }

    /// Like Agent.settled, wait for a quiet pair of frames after an action.
    public func observe(after touched: Bool) async -> (frame: Frame, token: UUID)? {
        guard active else { return nil }
        if touched { try? await Task.sleep(nanoseconds: 120_000_000) }
        guard var last = await capture() else { return nil }
        let deadline = Date().addingTimeInterval(0.45)
        let region = CGRect(x: 0, y: 0, width: 1000, height: 1000)
        while touched && Date() < deadline {
            try? await Task.sleep(nanoseconds: 90_000_000)
            guard let next = await capture() else { return nil }
            let change = FrameDiff.change(last, next, region: region)
            last = next
            if let change, change < 0.6 { break }
        }
        guard active else { return nil }
        previous = last
        let token = UUID()
        expected = token
        return (last, token)
    }

    /// Consume each observation once. A late decision cannot act on a different screen.
    public func accept(_ token: UUID, command: String) async -> Bool {
        guard active, token == expected, let previous else { return false }
        expected = nil
        guard let current = await capture(),
              let change = FrameDiff.change(previous, current, region: CGRect(x: 0, y: 0, width: 1000, height: 1000)),
              change < 2.0, active else { return false }
        if command == "finish" { return confirming }
        if command == "verify" {
            guard !confirming else { return false }
            confirming = true
        } else {
            guard step < 5 else { return false }
            confirming = false
            step += 1
        }
        return true
    }
}
