import MapKit
import MoMoAgentClient
import SwiftUI

extension LifeIllustration {
    var coordinate: CLLocationCoordinate2D? {
        guard let latitude, let longitude else { return nil }
        let coordinate = CLLocationCoordinate2D(latitude: latitude, longitude: longitude)
        return CLLocationCoordinate2DIsValid(coordinate) ? coordinate : nil
    }

    func clock(_ timestamp: Double) -> String {
        var format = Date.FormatStyle().hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)
        format.timeZone = TimeZone(identifier: timezone) ?? .current
        return Date(timeIntervalSince1970: timestamp).formatted(format)
    }

    var stayCaption: String {
        guard let placeStart, let placeEnd else { return clock(windowStart) + "–" + clock(windowEnd) }
        return clock(placeStart) + "–" + clock(placeEnd)
    }
}

struct IllustrationJourneyStop: Identifiable, Equatable {
    let id: String
    let illustrations: [LifeIllustration]

    var primary: LifeIllustration { illustrations[0] }

    var coordinate: CLLocationCoordinate2D? {
        illustrations.lazy.compactMap(\.coordinate).first
    }

    var place: String? {
        illustrations.lazy
            .compactMap { $0.place?.trimmingCharacters(in: .whitespacesAndNewlines) }
            .first { !$0.isEmpty }
    }

    var startTime: Double {
        illustrations.compactMap(\.placeStart).min() ?? illustrations.map(\.windowStart).min() ?? 0
    }

    var endTime: Double {
        illustrations.compactMap(\.placeEnd).max() ?? illustrations.map(\.windowEnd).max() ?? 0
    }

    var stayCaption: String {
        primary.clock(startTime) + "–" + primary.clock(endTime)
    }

    func contains(id itemID: String) -> Bool {
        illustrations.contains { $0.id == itemID }
    }

    static func group(items: [LifeIllustration]) -> [Self] {
        let sorted = items.sorted { $0.windowStart < $1.windowStart }
        let allWaypoints = sorted.flatMap(\.routePoints)
            .filter { $0.kind == "waypoint" || $0.kind == "visit" }
            .sorted { $0.timestamp < $1.timestamp }
        var groups: [[LifeIllustration]] = []

        for item in sorted {
            guard var current = groups.last, let previous = current.last else {
                groups.append([item])
                continue
            }
            if shouldMerge(current: current, previous: previous, next: item, waypoints: allWaypoints) {
                current.append(item)
                groups[groups.count - 1] = current
            } else {
                groups.append([item])
            }
        }
        return groups.map { Self(id: $0[0].id, illustrations: $0) }
    }

    private static func shouldMerge(
        current: [LifeIllustration],
        previous: LifeIllustration,
        next: LifeIllustration,
        waypoints: [LifeIllustrationRoutePoint]
    ) -> Bool {
        if let anchor = current.lazy.compactMap(\.coordinate).first, let candidate = next.coordinate {
            let anchorPoint = MKMapPoint(anchor)
            guard anchorPoint.distance(to: MKMapPoint(candidate)) <= 160 else { return false }
            let gapStart = previous.placeEnd ?? previous.windowEnd
            let gapEnd = next.placeStart ?? next.windowStart
            let wanderedAway = waypoints.contains { point in
                guard point.timestamp >= gapStart, point.timestamp <= gapEnd else { return false }
                let coord = CLLocationCoordinate2D(latitude: point.latitude, longitude: point.longitude)
                return CLLocationCoordinate2DIsValid(coord) && anchorPoint.distance(to: MKMapPoint(coord)) > 400
            }
            return !wanderedAway
        }
        if current.allSatisfy({ $0.coordinate == nil }), next.coordinate == nil {
            let lhs = previous.place?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let rhs = next.place?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return !lhs.isEmpty && lhs == rhs
        }
        return false
    }
}

struct IllustrationJourneyLeg: Identifiable {
    let id: String
    let origin: IllustrationJourneyStop
    let destination: IllustrationJourneyStop
    let coordinates: [CLLocationCoordinate2D]
    private let customTimeCaption: String?

    init(
        id: String? = nil,
        origin: IllustrationJourneyStop,
        destination: IllustrationJourneyStop,
        coordinates: [CLLocationCoordinate2D],
        customTimeCaption: String? = nil
    ) {
        self.id = id ?? (origin.id + "/" + destination.id)
        self.origin = origin
        self.destination = destination
        self.coordinates = coordinates
        self.customTimeCaption = customTimeCaption
    }

    var timeCaption: String? {
        if let customTimeCaption { return customTimeCaption }
        guard let departure = origin.illustrations.last?.placeEnd,
              let arrival = destination.illustrations.first?.placeStart,
              arrival >= departure else { return nil }
        return origin.primary.clock(departure) + " → " + destination.primary.clock(arrival)
    }

    static func make(items: [LifeIllustration]) -> [Self] {
        make(stops: IllustrationJourneyStop.group(items: items), allItems: items)
    }

    static func make(stops: [IllustrationJourneyStop], allItems: [LifeIllustration]) -> [Self] {
        let located = stops.filter { $0.coordinate != nil }
        guard !located.isEmpty else { return [] }

        // Deduplicate route points replicated across every illustration snapshot of the day.
        var seenPointKeys = Set<String>()
        let points: [LifeIllustrationRoutePoint] = allItems
            .flatMap(\.routePoints)
            .filter { $0.kind == "waypoint" || $0.kind == "visit" }
            .sorted { $0.timestamp < $1.timestamp }
            .filter { pt in
                let coord = CLLocationCoordinate2D(latitude: pt.latitude, longitude: pt.longitude)
                guard CLLocationCoordinate2DIsValid(coord) else { return false }
                let key = "\(Int(pt.timestamp.rounded())):\(Int((pt.latitude * 10_000).rounded())),\(Int((pt.longitude * 10_000).rounded()))"
                return seenPointKeys.insert(key).inserted
            }

        var legs: [Self] = []

        // 1) Leading commute leg: e.g. departed from Home before the first recorded illustration at Office.
        if let first = located.first, let firstCoord = first.coordinate {
            let firstStart = first.illustrations.first?.placeStart ?? first.startTime
            let firstPt = MKMapPoint(firstCoord)
            let leading = points.filter { $0.timestamp < firstStart }
            if let earliestFarIdx = leading.firstIndex(where: {
                firstPt.distance(to: MKMapPoint(CLLocationCoordinate2D(latitude: $0.latitude, longitude: $0.longitude))) > 400
            }) {
                let slice = leading[earliestFarIdx...]
                var coords: [CLLocationCoordinate2D] = []
                for pt in slice {
                    let c = CLLocationCoordinate2D(latitude: pt.latitude, longitude: pt.longitude)
                    if let last = coords.last {
                        if MKMapPoint(last).distance(to: MKMapPoint(c)) > 30 { coords.append(c) }
                    } else {
                        coords.append(c)
                    }
                }
                if let last = coords.last, MKMapPoint(last).distance(to: firstPt) > 30 {
                    coords.append(firstCoord)
                }
                if coords.count >= 2 {
                    let caption: String? = {
                        guard let dep = slice.first?.timestamp, firstStart >= dep, firstStart - dep <= 3 * 3600 else { return nil }
                        return first.primary.clock(dep) + " → " + first.primary.clock(firstStart)
                    }()
                    legs.append(Self(
                        id: "lead/\(first.id)",
                        origin: first,
                        destination: first,
                        coordinates: coords,
                        customTimeCaption: caption
                    ))
                }
            }
        }

        // 2) Stop-to-stop legs (including round-trip loops whose endpoints are at the same place
        //    when intermediate waypoints/visits wandered > 200 m away, e.g. Office -> Home -> Office).
        for (origin, destination) in zip(located, located.dropFirst()) {
            guard let from = origin.coordinate, let to = destination.coordinate else { continue }
            let start = origin.illustrations.last?.placeEnd ?? origin.endTime
            let end = destination.illustrations.first?.placeStart ?? destination.startTime
            let transitPoints = points.filter { $0.timestamp >= start && $0.timestamp <= end }
            let fromPt = MKMapPoint(from)
            let directDist = fromPt.distance(to: MKMapPoint(to))
            let wanderedLoop = transitPoints.contains { pt in
                fromPt.distance(to: MKMapPoint(CLLocationCoordinate2D(latitude: pt.latitude, longitude: pt.longitude))) > 200
            }
            guard directDist > 30 || wanderedLoop else { continue }
            var coordinates = [from]
            for point in transitPoints {
                let coordinate = CLLocationCoordinate2D(latitude: point.latitude, longitude: point.longitude)
                if let last = coordinates.last, MKMapPoint(last).distance(to: MKMapPoint(coordinate)) > 30 {
                    coordinates.append(coordinate)
                }
            }
            if let last = coordinates.last, MKMapPoint(last).distance(to: MKMapPoint(to)) > 30 || coordinates.count == 1 {
                coordinates.append(to)
            }
            legs.append(Self(origin: origin, destination: destination, coordinates: coordinates))
        }

        // 3) Trailing commute leg: departed after the last located illustration.
        if let last = located.last, let lastCoord = last.coordinate {
            let lastEnd = last.illustrations.last?.placeEnd ?? last.endTime
            let lastPt = MKMapPoint(lastCoord)
            let trailing = points.filter { $0.timestamp > lastEnd }
            if let latestFarIdx = trailing.lastIndex(where: {
                lastPt.distance(to: MKMapPoint(CLLocationCoordinate2D(latitude: $0.latitude, longitude: $0.longitude))) > 400
            }) {
                let slice = trailing[...latestFarIdx]
                var coords: [CLLocationCoordinate2D] = [lastCoord]
                for pt in slice {
                    let c = CLLocationCoordinate2D(latitude: pt.latitude, longitude: pt.longitude)
                    if let prev = coords.last, MKMapPoint(prev).distance(to: MKMapPoint(c)) > 30 {
                        coords.append(c)
                    }
                }
                if coords.count >= 2 {
                    let caption: String? = {
                        guard let arr = slice.last?.timestamp, arr >= lastEnd, arr - lastEnd <= 3 * 3600 else { return nil }
                        return last.primary.clock(lastEnd) + " → " + last.primary.clock(arr)
                    }()
                    legs.append(Self(
                        id: "\(last.id)/trail",
                        origin: last,
                        destination: last,
                        coordinates: coords,
                        customTimeCaption: caption
                    ))
                }
            }
        }

        return legs
    }
}

struct JourneyMapCommand: Equatable {
    enum Action: Equatable {
        case zoomIn
        case zoomOut
        case revealStop(String)
        case fitAll
    }
    let id: Int
    let action: Action
}

struct JourneyProjection: Equatable {
    var mapLoaded = false
    var mapFailed = false
    var cameraCustomized = false
}

func journeySmoothedPoints(_ raw: [CGPoint], seed: Int = 0) -> [CGPoint] {
    var deduped: [CGPoint] = []
    for point in raw {
        if let last = deduped.last, hypot(point.x - last.x, point.y - last.y) < 4.0 { continue }
        deduped.append(point)
    }
    guard deduped.count >= 2 else { return deduped }

    var waved: [CGPoint] = [deduped[0]]
    for index in 1..<deduped.count {
        let start = deduped[index - 1], end = deduped[index]
        let dx = end.x - start.x, dy = end.y - start.y
        let dist = hypot(dx, dy)
        if dist > 64 {
            let nx = -dy / dist, ny = dx / dist
            let sign: CGFloat = (seed + index).isMultiple(of: 2) ? 1 : -1
            let amp = min(18, max(7, dist * 0.09)) * sign
            waved.append(CGPoint(x: start.x + dx * 0.34 + nx * amp, y: start.y + dy * 0.34 + ny * amp))
            waved.append(CGPoint(x: start.x + dx * 0.68 - nx * amp * 0.55, y: start.y + dy * 0.68 - ny * amp * 0.55))
        }
        waved.append(end)
    }

    let passes = waved.count <= 8 ? 2 : 1
    var smoothed = waved
    for _ in 0..<passes {
        guard smoothed.count >= 3 else { break }
        var next = [smoothed[0]]
        for index in 0..<(smoothed.count - 1) {
            let a = smoothed[index], b = smoothed[index + 1]
            if index > 0 {
                next.append(CGPoint(x: a.x * 0.75 + b.x * 0.25, y: a.y * 0.75 + b.y * 0.25))
            }
            if index + 1 < smoothed.count - 1 {
                next.append(CGPoint(x: a.x * 0.25 + b.x * 0.75, y: a.y * 0.25 + b.y * 0.75))
            }
        }
        next.append(smoothed[smoothed.count - 1])
        smoothed = next
    }
    return smoothed
}

func journeyCurve(_ raw: [CGPoint], seed: Int = 0) -> Path {
    let points = journeySmoothedPoints(raw, seed: seed)
    return Path { path in
        guard let first = points.first else { return }
        path.move(to: first)
        for index in 1..<points.count {
            let before = points[max(0, index - 2)]
            let start = points[index - 1]
            let end = points[index]
            let after = points[min(points.count - 1, index + 1)]
            let tension: CGFloat = 0.21
            path.addCurve(to: end,
                control1: CGPoint(x: start.x + (end.x - before.x) * tension, y: start.y + (end.y - before.y) * tension),
                control2: CGPoint(x: end.x - (after.x - start.x) * tension, y: end.y - (after.y - start.y) * tension))
        }
    }
}

func journeyRouteSample(_ raw: [CGPoint], seed: Int = 0, fraction: CGFloat) -> (point: CGPoint, angle: CGFloat)? {
    let points = journeySmoothedPoints(raw, seed: seed)
    guard points.count >= 2 else { return nil }
    var lengths: [CGFloat] = [0]
    var total: CGFloat = 0
    for index in 1..<points.count {
        total += hypot(points[index].x - points[index - 1].x, points[index].y - points[index - 1].y)
        lengths.append(total)
    }
    guard total > 1 else { return nil }
    let target = min(max(0.05, fraction), 0.95) * total
    for index in 1..<points.count where lengths[index] >= target {
        let segStart = lengths[index - 1]
        let segLen = max(0.001, lengths[index] - segStart)
        let t = (target - segStart) / segLen
        let a = points[index - 1], b = points[index]
        let point = CGPoint(x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t)
        return (point, atan2(b.y - a.y, b.x - a.x))
    }
    let a = points[points.count - 2], b = points[points.count - 1]
    return (b, atan2(b.y - a.y, b.x - a.x))
}

func journeyWorldCurvePoints(
    _ coordinates: [CLLocationCoordinate2D],
    isRoadFitted: Bool,
    seed: Int = 0
) -> [MKMapPoint] {
    var deduped: [MKMapPoint] = []
    deduped.reserveCapacity(coordinates.count)
    for coordinate in coordinates where CLLocationCoordinate2DIsValid(coordinate) {
        let point = MKMapPoint(coordinate)
        if let last = deduped.last, hypot(point.x - last.x, point.y - last.y) < 2.0 { continue }
        deduped.append(point)
    }
    guard deduped.count >= 2 else { return deduped }

    if isRoadFitted {
        // Real MKDirections street polylines already trace roads; apply one light corner-smoothing pass
        // without injecting synthetic lateral waves that would drift off streets when zooming.
        guard deduped.count >= 3 else { return deduped }
        var smoothed: [MKMapPoint] = [deduped[0]]
        smoothed.reserveCapacity(deduped.count * 2)
        for index in 0..<(deduped.count - 1) {
            let a = deduped[index], b = deduped[index + 1]
            if index > 0 {
                smoothed.append(MKMapPoint(x: a.x * 0.85 + b.x * 0.15, y: a.y * 0.85 + b.y * 0.15))
            }
            if index + 1 < deduped.count - 1 {
                smoothed.append(MKMapPoint(x: a.x * 0.15 + b.x * 0.85, y: a.y * 0.15 + b.y * 0.85))
            }
        }
        smoothed.append(deduped[deduped.count - 1])
        return smoothed
    }

    var waved: [MKMapPoint] = [deduped[0]]
    for index in 1..<deduped.count {
        let start = deduped[index - 1], end = deduped[index]
        let dx = end.x - start.x, dy = end.y - start.y
        let dist = hypot(dx, dy)
        if dist > 120 {
            let nx = -dy / dist, ny = dx / dist
            let sign: Double = (seed + index).isMultiple(of: 2) ? 1 : -1
            let amp = dist * 0.085 * sign
            waved.append(MKMapPoint(x: start.x + dx * 0.34 + nx * amp, y: start.y + dy * 0.34 + ny * amp))
            waved.append(MKMapPoint(x: start.x + dx * 0.68 - nx * amp * 0.55, y: start.y + dy * 0.68 - ny * amp * 0.55))
        }
        waved.append(end)
    }

    var control = waved
    for _ in 0..<(waved.count <= 8 ? 2 : 1) {
        guard control.count >= 3 else { break }
        var next = [control[0]]
        for index in 0..<(control.count - 1) {
            let a = control[index], b = control[index + 1]
            if index > 0 {
                next.append(MKMapPoint(x: a.x * 0.75 + b.x * 0.25, y: a.y * 0.75 + b.y * 0.25))
            }
            if index + 1 < control.count - 1 {
                next.append(MKMapPoint(x: a.x * 0.25 + b.x * 0.75, y: a.y * 0.25 + b.y * 0.75))
            }
        }
        next.append(control[control.count - 1])
        control = next
    }

    // Sample Catmull-Rom cubic segments into dense world-space vertices for crisp MKOverlayRenderer strokes.
    var dense: [MKMapPoint] = [control[0]]
    let tension = 0.21
    let subdivisions = 8
    for index in 1..<control.count {
        let before = control[max(0, index - 2)]
        let start = control[index - 1]
        let end = control[index]
        let after = control[min(control.count - 1, index + 1)]
        let c1 = MKMapPoint(x: start.x + (end.x - before.x) * tension, y: start.y + (end.y - before.y) * tension)
        let c2 = MKMapPoint(x: end.x - (after.x - start.x) * tension, y: end.y - (after.y - start.y) * tension)
        for step in 1...subdivisions {
            let t = Double(step) / Double(subdivisions)
            let u = 1.0 - t
            let x = u * u * u * start.x + 3 * u * u * t * c1.x + 3 * u * t * t * c2.x + t * t * t * end.x
            let y = u * u * u * start.y + 3 * u * u * t * c1.y + 3 * u * t * t * c2.y + t * t * t * end.y
            dense.append(MKMapPoint(x: x, y: y))
        }
    }
    return dense
}

func journeyWorldRouteSample(_ points: [MKMapPoint], fraction: Double) -> (point: MKMapPoint, angle: Double)? {
    guard points.count >= 2 else { return nil }
    var lengths: [Double] = [0]
    lengths.reserveCapacity(points.count)
    var total = 0.0
    for index in 1..<points.count {
        total += hypot(points[index].x - points[index - 1].x, points[index].y - points[index - 1].y)
        lengths.append(total)
    }
    guard total > 1 else { return nil }
    let target = min(max(0.05, fraction), 0.95) * total
    for index in 1..<points.count where lengths[index] >= target {
        let segStart = lengths[index - 1]
        let segLen = max(0.001, lengths[index] - segStart)
        let t = (target - segStart) / segLen
        let a = points[index - 1], b = points[index]
        let point = MKMapPoint(x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t)
        return (point, atan2(b.y - a.y, b.x - a.x))
    }
    let a = points[points.count - 2], b = points[points.count - 1]
    return (b, atan2(b.y - a.y, b.x - a.x))
}

// MARK: - Road-Snapping Anchor Planner & Persistent Route Cache

/// Selects minimal road-snapping anchors and realistic transport modes so each journey leg
/// resolves in 1–2 Apple Maps requests instead of 4 sequential `.walking` requests.
enum JourneyRoadRoutePlanner {
    /// Minimum perpendicular deviation from the straight chord before keeping an intermediate waypoint.
    static let bendDeviationMeters: CLLocationDistance = 220
    /// Maximum number of intermediate waypoints retained per leg (at most 4 parallel MKDirections segments,
    /// preserving round-trip apexes like Office -> Home -> Office as well as outbound/inbound bends).
    static let maxIntermediateAnchors = 3
    /// Trips shorter than 2 km default to walking; longer trips default to road/automobile routing.
    static let walkingThresholdMeters: CLLocationDistance = 2_000

    static func selectAnchors(_ coordinates: [CLLocationCoordinate2D]) -> [CLLocationCoordinate2D] {
        let valid = coordinates.filter(CLLocationCoordinate2DIsValid)
        guard valid.count > 2 else { return valid }

        // Never drop intermediate waypoints just because start & end are close: round-trip legs
        // (e.g. Office -> Home 8.5km away -> Office) have tiny chord length yet huge true deviation!
        var chosenIndices: [Int] = [0, valid.count - 1]
        for _ in 0..<maxIntermediateAnchors {
            var bestIdx: Int?
            var bestMeters: CLLocationDistance = bendDeviationMeters
            for pairIdx in 0..<(chosenIndices.count - 1) {
                let leftIdx = chosenIndices[pairIdx]
                let rightIdx = chosenIndices[pairIdx + 1]
                guard rightIdx - leftIdx > 1 else { continue }
                let a = MKMapPoint(valid[leftIdx])
                let b = MKMapPoint(valid[rightIdx])
                for candidateIdx in (leftIdx + 1)..<rightIdx {
                    let p = MKMapPoint(valid[candidateIdx])
                    let dev = perpendicularDistanceMeters(point: p, segmentStart: a, segmentEnd: b)
                    if dev > bestMeters,
                       p.distance(to: a) >= 220,
                       p.distance(to: b) >= 220 {
                        bestMeters = dev
                        bestIdx = candidateIdx
                    }
                }
            }
            guard let insertIdx = bestIdx else { break }
            chosenIndices.append(insertIdx)
            chosenIndices.sort()
        }
        return chosenIndices.map { valid[$0] }
    }

    static func preferredTransports(distanceMeters: CLLocationDistance) -> [MKDirectionsTransportType] {
        distanceMeters < walkingThresholdMeters ? [.walking, .automobile] : [.automobile, .walking]
    }

    /// Coordinate-quantized (~11 m) cache key so repeated visits, caption updates, and recurring daily commutes hit cache.
    static func cacheKey(for coordinates: [CLLocationCoordinate2D]) -> String {
        let anchors = selectAnchors(coordinates)
        let encoded = anchors.map { coord -> String in
            let lat = Int((coord.latitude * 10_000).rounded())
            let lon = Int((coord.longitude * 10_000).rounded())
            return "\(lat),\(lon)"
        }.joined(separator: ";")
        return "v3:\(encoded)"
    }

    private static func perpendicularDistanceMeters(
        point p: MKMapPoint,
        segmentStart a: MKMapPoint,
        segmentEnd b: MKMapPoint
    ) -> CLLocationDistance {
        let dx = b.x - a.x
        let dy = b.y - a.y
        let lenSq = dx * dx + dy * dy
        guard lenSq > 1 else { return p.distance(to: a) }
        let t = max(0, min(1, ((p.x - a.x) * dx + (p.y - a.y) * dy) / lenSq))
        let proj = MKMapPoint(x: a.x + t * dx, y: a.y + t * dy)
        return p.distance(to: proj)
    }
}

/// Thread-safe memory + disk cache and bounded-concurrency road-snapping engine shared across
/// timeline pre-warming and `LifeIllustrationMapSurface`.
///
/// Supports synchronous frame-0 lookups (`cached(for:)`) so opening or revisiting the Journey Map
/// paints road-snapped polylines on the very first frame without flashing synthetic fallback curves.
final class JourneyRoadRouteCache: @unchecked Sendable {
    typealias SegmentResolver = @Sendable (
        CLLocationCoordinate2D,
        CLLocationCoordinate2D,
        MKDirectionsTransportType
    ) async -> [CLLocationCoordinate2D]?

    static let shared = JourneyRoadRouteCache()
    private static let maxEntries = 300

    private struct StoredEntry: Codable {
        /// Interleaved [lat0, lon0, lat1, lon1, ...] rounded to 5 decimals (~1.1 m) for compact disk storage.
        let coords: [Double]
        var lastUsed: TimeInterval

        init(coordinates: [CLLocationCoordinate2D], lastUsed: TimeInterval) {
            var flat: [Double] = []
            flat.reserveCapacity(coordinates.count * 2)
            for c in coordinates {
                flat.append((c.latitude * 100_000).rounded() / 100_000)
                flat.append((c.longitude * 100_000).rounded() / 100_000)
            }
            self.coords = flat
            self.lastUsed = lastUsed
        }

        func decodedCoordinates() -> [CLLocationCoordinate2D] {
            guard coords.count >= 4, coords.count.isMultiple(of: 2) else { return [] }
            var out: [CLLocationCoordinate2D] = []
            out.reserveCapacity(coords.count / 2)
            var idx = 0
            while idx + 1 < coords.count {
                let c = CLLocationCoordinate2D(latitude: coords[idx], longitude: coords[idx + 1])
                if CLLocationCoordinate2DIsValid(c) { out.append(c) }
                idx += 2
            }
            return out
        }
    }

    private let lock = NSLock()
    private let storageURL: URL?
    private let segmentResolver: SegmentResolver
    private var entries: [String: StoredEntry] = [:]
    private var decodedCache: [String: [CLLocationCoordinate2D]] = [:]
    private var negativeCache: [String: TimeInterval] = [:]
    private var inFlight: [String: Task<[CLLocationCoordinate2D]?, Never>] = [:]
    private var persistTask: Task<Void, Never>?
    private static let negativeCacheTTL: TimeInterval = 30 * 60

    init(
        storageURL: URL? = JourneyRoadRouteCache.defaultStorageURL(),
        segmentResolver: SegmentResolver? = nil
    ) {
        self.storageURL = storageURL
        self.segmentResolver = segmentResolver ?? Self.defaultSegmentResolver
        if let storageURL,
           let raw = try? Data(contentsOf: storageURL),
           let loaded = try? JSONDecoder().decode([String: StoredEntry].self, from: raw) {
            self.entries = loaded
        }
    }

    private static func defaultStorageURL() -> URL? {
        FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first?
            .appendingPathComponent("journey-road-routes-v1.json")
    }

    private final class SendableDirections: @unchecked Sendable {
        let value: MKDirections
        init(_ value: MKDirections) { self.value = value }
    }

    private static let defaultSegmentResolver: SegmentResolver = { start, end, transport in
        let request = MKDirections.Request()
        request.source = MKMapItem(placemark: MKPlacemark(coordinate: start))
        request.destination = MKMapItem(placemark: MKPlacemark(coordinate: end))
        request.transportType = transport
        let box = SendableDirections(MKDirections(request: request))
        return await withTaskCancellationHandler {
            do {
                let response = try await box.value.calculate()
                guard let route = response.routes.first, route.polyline.pointCount >= 2 else { return nil }
                let pts = route.polyline.points()
                let count = route.polyline.pointCount
                var coords: [CLLocationCoordinate2D] = []
                coords.reserveCapacity(count)
                for i in 0..<count {
                    coords.append(pts[i].coordinate)
                }
                return coords
            } catch {
                return nil
            }
        } onCancel: {
            box.value.cancel()
        }
    }

    /// Synchronous frame-0 lookup for a journey leg (O(1) memory/disk hit).
    func cached(for leg: IllustrationJourneyLeg) -> [CLLocationCoordinate2D]? {
        cached(coordinates: leg.coordinates)
    }

    func cached(coordinates: [CLLocationCoordinate2D]) -> [CLLocationCoordinate2D]? {
        let key = JourneyRoadRoutePlanner.cacheKey(for: coordinates)
        lock.lock()
        defer { lock.unlock() }
        if let hit = decodedCache[key] {
            entries[key]?.lastUsed = Date().timeIntervalSince1970
            return hit
        }
        guard var stored = entries[key] else { return nil }
        let coords = stored.decodedCoordinates()
        guard coords.count >= 2 else {
            entries.removeValue(forKey: key)
            return nil
        }
        stored.lastUsed = Date().timeIntervalSince1970
        entries[key] = stored
        decodedCache[key] = coords
        return coords
    }

    /// Returns true when this leg recently failed road-snapping across all transports
    /// so repeated opens fall back instantaneously without re-querying MKDirections or stalling UI.
    func isKnownUnsnappable(for leg: IllustrationJourneyLeg) -> Bool {
        isKnownUnsnappable(coordinates: leg.coordinates)
    }

    func isKnownUnsnappable(coordinates: [CLLocationCoordinate2D]) -> Bool {
        let key = JourneyRoadRoutePlanner.cacheKey(for: coordinates)
        let now = Date().timeIntervalSince1970
        lock.lock()
        defer { lock.unlock() }
        guard let expiry = negativeCache[key] else { return false }
        if expiry > now {
            return true
        }
        negativeCache.removeValue(forKey: key)
        return false
    }

    /// Resolves a single leg with in-flight deduplication and automatic transport fallback.
    func resolve(leg: IllustrationJourneyLeg) async -> [CLLocationCoordinate2D]? {
        await resolve(coordinates: leg.coordinates)
    }

    func resolve(coordinates: [CLLocationCoordinate2D]) async -> [CLLocationCoordinate2D]? {
        let anchors = JourneyRoadRoutePlanner.selectAnchors(coordinates)
        guard anchors.count >= 2 else { return nil }
        let key = JourneyRoadRoutePlanner.cacheKey(for: anchors)
        if let hit = cached(coordinates: anchors) {
            return hit
        }
        if isKnownUnsnappable(coordinates: anchors) {
            return nil
        }

        let sharedTask: Task<[CLLocationCoordinate2D]?, Never> = {
            lock.lock()
            defer { lock.unlock() }
            if let existing = inFlight[key] {
                return existing
            }
            let resolver = self.segmentResolver
            let task = Task<[CLLocationCoordinate2D]?, Never>(priority: .userInitiated) { [weak self] in
                let result = await Self.computeSnappedLeg(anchors: anchors, resolver: resolver)
                guard let self else { return result }
                self.finishInFlight(key: key, coordinates: result)
                return result
            }
            inFlight[key] = task
            return task
        }()

        return await sharedTask.value
    }

    /// Resolves all uncached legs in parallel with bounded concurrency (`maxConcurrency`, default 4).
    /// Calls `onResolved` on each completed leg so callers can update incrementally when needed.
    func resolveMissing(
        legs: [IllustrationJourneyLeg],
        maxConcurrency: Int = 4,
        onResolved: (@Sendable (String, [CLLocationCoordinate2D]?) async -> Void)? = nil
    ) async -> [String: [CLLocationCoordinate2D]] {
        guard !legs.isEmpty else { return [:] }
        var resolved: [String: [CLLocationCoordinate2D]] = [:]
        var missing: [(id: String, coordinates: [CLLocationCoordinate2D])] = []
        for leg in legs {
            if let hit = cached(for: leg) {
                resolved[leg.id] = hit
            } else if !isKnownUnsnappable(for: leg) {
                missing.append((leg.id, leg.coordinates))
            }
        }
        guard !missing.isEmpty else { return resolved }

        let limit = max(1, min(maxConcurrency, missing.count))
        await withTaskGroup(of: (String, [CLLocationCoordinate2D]?).self) { group in
            var nextIndex = 0
            for _ in 0..<limit {
                let item = missing[nextIndex]
                nextIndex += 1
                group.addTask {
                    let coords = await self.resolve(coordinates: item.coordinates)
                    return (item.id, coords)
                }
            }
            while let (legID, coords) = await group.next() {
                if let coords {
                    resolved[legID] = coords
                }
                if let onResolved {
                    await onResolved(legID, coords)
                }
                if !Task.isCancelled, nextIndex < missing.count {
                    let item = missing[nextIndex]
                    nextIndex += 1
                    group.addTask {
                        let nextCoords = await self.resolve(coordinates: item.coordinates)
                        return (item.id, nextCoords)
                    }
                }
            }
        }
        return resolved
    }

    /// Silently pre-warms road-snapped routes for a day's illustrations before the user opens the map.
    func prewarm(
        items: [LifeIllustration],
        debounce: Duration = .milliseconds(350),
        maxConcurrency: Int = 3,
        maxLegs: Int = 12
    ) async {
        let legs = IllustrationJourneyLeg.make(items: items)
        guard !legs.isEmpty else { return }
        let uncached = legs.prefix(maxLegs).filter { cached(for: $0) == nil && !isKnownUnsnappable(for: $0) }
        guard !uncached.isEmpty else { return }
        if debounce > .zero {
            do { try await Task.sleep(for: debounce) } catch { return }
        }
        guard !Task.isCancelled else { return }
        _ = await resolveMissing(legs: Array(uncached), maxConcurrency: maxConcurrency)
    }

    private static func computeSnappedLeg(
        anchors: [CLLocationCoordinate2D],
        resolver: @escaping SegmentResolver
    ) async -> [CLLocationCoordinate2D]? {
        let pairs = Array(zip(anchors, anchors.dropFirst()))
        guard !pairs.isEmpty else { return nil }

        // Resolve sub-segments in parallel when a bent leg has 2–3 segments, preserving exact order.
        var segments = [[CLLocationCoordinate2D]?](repeating: nil, count: pairs.count)
        await withTaskGroup(of: (Int, [CLLocationCoordinate2D]?).self) { group in
            for (idx, pair) in pairs.enumerated() {
                group.addTask {
                    let dist = MKMapPoint(pair.0).distance(to: MKMapPoint(pair.1))
                    for transport in JourneyRoadRoutePlanner.preferredTransports(distanceMeters: dist) {
                        if let snapped = await resolver(pair.0, pair.1, transport), snapped.count >= 2 {
                            return (idx, snapped)
                        }
                    }
                    return (idx, nil)
                }
            }
            for await (idx, snapped) in group {
                segments[idx] = snapped
            }
        }

        // Keep partial road geometry when at least one sub-segment snapped rather than discarding the entire leg.
        guard segments.contains(where: { $0 != nil }) else { return nil }
        var stitched: [CLLocationCoordinate2D] = []
        for (idx, seg) in segments.enumerated() {
            let chunk = seg ?? [pairs[idx].0, pairs[idx].1]
            if stitched.isEmpty {
                stitched.append(contentsOf: chunk)
            } else {
                stitched.append(contentsOf: chunk.dropFirst())
            }
        }
        return stitched.count >= 2 ? stitched : nil
    }

    private func finishInFlight(key: String, coordinates: [CLLocationCoordinate2D]?) {
        lock.lock()
        inFlight.removeValue(forKey: key)
        let now = Date().timeIntervalSince1970
        if let coordinates, coordinates.count >= 2 {
            negativeCache.removeValue(forKey: key)
            entries[key] = StoredEntry(coordinates: coordinates, lastUsed: now)
            decodedCache[key] = coordinates
            if entries.count > Self.maxEntries {
                let victims = entries.sorted { $0.value.lastUsed < $1.value.lastUsed }
                    .prefix(entries.count - Self.maxEntries)
                for (victimKey, _) in victims {
                    entries.removeValue(forKey: victimKey)
                    decodedCache.removeValue(forKey: victimKey)
                }
            }
            schedulePersistLocked()
        } else {
            negativeCache[key] = now + Self.negativeCacheTTL
        }
        lock.unlock()
    }

    private func schedulePersistLocked() {
        guard storageURL != nil else { return }
        persistTask?.cancel()
        persistTask = Task.detached(priority: .utility) { [weak self] in
            do { try await Task.sleep(for: .milliseconds(300)) } catch { return }
            self?.flushToDisk()
        }
    }

    func flushToDisk() {
        guard let storageURL else { return }
        lock.lock()
        let snapshot = entries
        lock.unlock()
        guard let data = try? JSONEncoder().encode(snapshot) else { return }
        try? FileManager.default.createDirectory(
            at: storageURL.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        try? data.write(to: storageURL, options: .atomic)
    }
}
