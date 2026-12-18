import CoreGraphics
import Foundation
import ImageIO

/// Measures local visual changes. A quiet region alone cannot establish the outcome of an action.
public enum FrameDiff {
    /// Mean absolute grayscale difference (0–255) of a region given in 0–1000 grid units.
    public static func change(_ a: Frame, _ b: Frame, region: CGRect) -> Double? {
        guard a.displayID == b.displayID, a.bounds == b.bounds else { return nil }
        guard let ia = a.image ?? image(a.jpeg), let ib = b.image ?? image(b.jpeg) else { return nil }
        guard let ta = thumbnail(ia, region: region), let tb = thumbnail(ib, region: region), ta.count == tb.count else { return nil }
        var sum = 0
        for i in 0..<ta.count { sum += abs(Int(ta[i]) - Int(tb[i])) }
        return Double(sum) / Double(ta.count)
    }

    /// A square of `radius` grid units around a point, clamped to the frame.
    public static func region(around x: Double, _ y: Double, radius: Double = 220) -> CGRect {
        let minX = max(0, x - radius), minY = max(0, y - radius)
        return CGRect(x: minX, y: minY, width: min(1000, x + radius) - minX, height: min(1000, y + radius) - minY)
    }

    static func image(_ jpeg: Data) -> CGImage? {
        guard let src = CGImageSourceCreateWithData(jpeg as CFData, nil) else { return nil }
        return CGImageSourceCreateImageAtIndex(src, 0, nil)
    }

    static func thumbnail(_ image: CGImage, region: CGRect, side: Int = 48) -> [UInt8]? {
        let w = Double(image.width), h = Double(image.height)
        let crop = CGRect(x: region.minX / 1000 * w, y: region.minY / 1000 * h,
                          width: region.width / 1000 * w, height: region.height / 1000 * h).integral
        guard let cropped = image.cropping(to: crop) else { return nil }
        var pixels = [UInt8](repeating: 0, count: side * side)
        guard let ctx = CGContext(data: &pixels, width: side, height: side, bitsPerComponent: 8, bytesPerRow: side,
                                  space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue) else { return nil }
        ctx.interpolationQuality = .medium
        ctx.draw(cropped, in: CGRect(x: 0, y: 0, width: side, height: side))
        return pixels
    }
}
