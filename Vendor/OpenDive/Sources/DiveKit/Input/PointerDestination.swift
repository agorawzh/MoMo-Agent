import AppKit

/// A virtual press owns its destination through mouse-up, even on cancellation.
struct PointerDestination: Equatable {
    let pid: pid_t
    let window: CGWindowID
    let bounds: CGRect

    // AppKit needs both the window number and a top-left local position. The public
    // under-pointer fields alone leave NSEvent.windowNumber at zero. Isolate the
    // undocumented macOS dependency here and fail closed if it disappears.
    private typealias SetLocation = @convention(c) (CGEvent, Double, Double) -> Void
    private static let setLocation: SetLocation? = {
        guard let symbol = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "CGEventSetWindowLocation") else { return nil }
        return unsafeBitCast(symbol, to: SetLocation.self)
    }()

    func encode(_ event: CGEvent) throws {
        guard let setLocation = Self.setLocation, let field = CGEventField(rawValue: 51) else {
            throw InputError("Separate pointer unavailable. Select System Cursor Takeover to use the Mac pointer.")
        }
        for key in [field, .mouseEventWindowUnderMousePointer, .mouseEventWindowUnderMousePointerThatCanHandleThisEvent] {
            event.setIntegerValueField(key, value: Int64(window))
        }
        let p = event.location
        setLocation(event, p.x - bounds.minX, p.y - bounds.minY)
    }
}
