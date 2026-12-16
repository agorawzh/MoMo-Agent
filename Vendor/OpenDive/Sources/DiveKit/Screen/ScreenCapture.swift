import AppKit
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

/// One screenshot plus the mapping from the model's 0–1000 grid to Quartz points.
public struct Frame: Sendable {
    public let jpeg: Data
    public let pixelSize: CGSize
    /// The captured display in Quartz global points (top-left origin).
    public let bounds: CGRect
    public let displayID: CGDirectDisplayID

    public init(jpeg: Data, pixelSize: CGSize, bounds: CGRect, displayID: CGDirectDisplayID) {
        self.jpeg = jpeg; self.pixelSize = pixelSize; self.bounds = bounds; self.displayID = displayID
    }

    public func point(_ x: Double, _ y: Double) -> CGPoint {
        CGPoint(x: bounds.minX + min(bounds.width - 1, bounds.width * x / 1000),
                y: bounds.minY + min(bounds.height - 1, bounds.height * y / 1000))
    }

    public func grid(_ p: CGPoint) -> (x: Int, y: Int)? {
        guard bounds.contains(p) else { return nil }
        return (Int(((p.x - bounds.minX) / bounds.width * 1000).rounded()),
                Int(((p.y - bounds.minY) / bounds.height * 1000).rounded()))
    }
}

public enum ScreenError: Error, LocalizedError {
    case permission, noDisplay, capture(String)
    public var errorDescription: String? {
        switch self {
        case .permission: return "Screen Recording is off for OpenDive. Turn it on in System Settings › Privacy & Security › Screen & System Audio Recording, then reopen OpenDive."
        case .noDisplay: return "The display is no longer available."
        case .capture(let m): return "Screen capture failed: \(m)"
        }
    }
}

public enum ScreenCapture {
    /// Active displays in Quartz global points, main display first.
    public static func displays() -> [(id: CGDirectDisplayID, frame: CGRect)] {
        var ids = [CGDirectDisplayID](repeating: 0, count: 16), count: UInt32 = 0
        CGGetActiveDisplayList(16, &ids, &count)
        return ids.prefix(Int(count)).map { ($0, CGDisplayBounds($0)) }
            .sorted { ($0.id == CGMainDisplayID() ? 0 : 1, $0.frame.minX) < ($1.id == CGMainDisplayID() ? 0 : 1, $1.frame.minX) }
    }

    public static func displayUnderPointer() -> CGDirectDisplayID {
        let p = CGEvent(source: nil)?.location ?? .zero
        var id = CGMainDisplayID(), count: UInt32 = 0
        CGGetDisplaysWithPoint(p, 1, &id, &count)
        return count > 0 ? id : CGMainDisplayID()
    }

    /// Captures the display without OpenDive's own windows (HUD, cursor, panel).
    public static func capture(display id: CGDirectDisplayID, maxWidth: Int = 1440, includeOwnWindows: Bool = false) async throws -> Frame {
        guard CGPreflightScreenCaptureAccess() else { throw ScreenError.permission }
        let content: SCShareableContent
        do { content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true) }
        catch { throw ScreenError.capture(error.localizedDescription) }
        guard let display = content.displays.first(where: { $0.displayID == id }) else { throw ScreenError.noDisplay }
        let own = includeOwnWindows ? [] : content.applications.filter { $0.processID == ProcessInfo.processInfo.processIdentifier }
        let filter = SCContentFilter(display: display, excludingApplications: own, exceptingWindows: [])
        let config = SCStreamConfiguration()
        let scale = min(1, Double(maxWidth) / Double(display.width))
        config.width = Int(Double(display.width) * scale)
        config.height = Int(Double(display.height) * scale)
        config.showsCursor = true
        config.pixelFormat = kCVPixelFormatType_32BGRA
        let image: CGImage
        do { image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config) }
        catch { throw ScreenError.capture(error.localizedDescription) }
        guard let jpeg = encodeJPEG(image) else { throw ScreenError.capture("JPEG encoding failed") }
        return Frame(jpeg: jpeg, pixelSize: CGSize(width: image.width, height: image.height),
                     bounds: CGDisplayBounds(id), displayID: id)
    }

    public static func encodeJPEG(_ image: CGImage, quality: Double = 0.72) -> Data? {
        let data = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
        CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        return CGImageDestinationFinalize(dest) ? data as Data : nil
    }
}
