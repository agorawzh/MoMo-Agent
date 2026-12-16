import CoreGraphics

extension FrameDiff {
    /// Check that the page translated in the requested direction when the OS only
    /// acknowledged wheel delivery. Ignore browser chrome and fixed sidebars.
    public static func scrolled(_ before: Frame, _ after: Frame, down: Bool) -> Bool {
        let side = 128
        let region = CGRect(x: 150, y: 230, width: 700, height: 740)
        guard before.bounds == after.bounds, before.displayID == after.displayID,
              let a = image(before.jpeg), let b = image(after.jpeg),
              let old = thumbnail(a, region: region, side: side),
              let new = thumbnail(b, region: region, side: side) else { return false }
        func difference(_ shift: Int) -> Double {
            let count = (side - shift) * side
            let previous = down ? shift * side : 0
            let current = down ? 0 : shift * side
            var total = 0
            for i in 0..<count {
                total += abs(Int(old[previous + i]) - Int(new[current + i]))
            }
            return Double(total) / Double(count)
        }
        let baseline = difference(0)
        guard baseline >= 0.6 else { return false }
        return (2...90).contains { difference($0) < baseline * 0.65 }
    }
}
