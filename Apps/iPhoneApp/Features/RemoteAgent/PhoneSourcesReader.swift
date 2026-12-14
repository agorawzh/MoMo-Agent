import CoreLocation
import CoreMotion
import CryptoKit
import EventKit
import Foundation
import MoMoAgentClient

/// EventKit is read-only here. Visits use the system's low-power arrival/departure service.
@MainActor final class PhoneSourcesReader: NSObject, PhoneSourcesReading, CLLocationManagerDelegate {
    var onChange: (() -> Void)?
    var onKindsChanged: ((Set<PhoneSourceKind>) -> Void)?
    private let events = EKEventStore()
    private let location = CLLocationManager()
    private let geocoder = CLGeocoder()
    private let motion = CMMotionActivityManager()
    private nonisolated let eventKitQueue = DispatchQueue(label: "com.momoagent.phone-sources.eventkit", qos: .utility)
    private nonisolated let motionQueue: OperationQueue = {
        let q = OperationQueue()
        q.name = "com.momoagent.phone-sources.motion"
        q.maxConcurrentOperationCount = 1
        q.qualityOfService = .utility
        return q
    }()
    private nonisolated let visitsDiskQueue = DispatchQueue(label: "com.momoagent.phone-sources.visits-disk", qos: .utility)
    private let file: URL
    private var visits: [PhoneSourceSnapshot.Record] = []
    private var enabled = false
    private var monitoringActive = false
    private var lastLocationRequestAt: Date?
    private var locationFailed = false
    private var visitAccessWaiter: CheckedContinuation<Void, Error>?
    private static let alwaysPromptedKey = "momo.location.didRequestAlwaysAuthorization"
    enum ReadError: Error { case denied, unavailable, tooManyRecords }

    private struct RawMotionSample: Sendable {
        let start: Double
        let kind: String
        let confidence: String
        let confidenceRank: Int
    }

    init(directory: URL) throws {
        file = directory.appendingPathComponent("phone-visits.json")
        if FileManager.default.fileExists(atPath: file.path) {
            visits = try JSONDecoder().decode([PhoneSourceSnapshot.Record].self, from: Data(contentsOf: file))
        }
        super.init()
        location.delegate = self
        NotificationCenter.default.addObserver(self, selector: #selector(eventsChanged), name: .EKEventStoreChanged, object: events)
    }
    private func notifyChanged(_ kinds: Set<PhoneSourceKind>) {
        if let onKindsChanged {
            onKindsChanged(kinds)
        } else {
            onChange?()
        }
    }

    @objc nonisolated private func eventsChanged() {
        Task { @MainActor [weak self] in
            self?.notifyChanged([.calendar, .reminders])
        }
    }

    func canPromptAuthorization(_ kind: PhoneSourceKind) -> Bool {
        switch kind {
        case .visits:
            return location.authorizationStatus == .notDetermined
        case .calendar:
            return EKEventStore.authorizationStatus(for: .event) == .notDetermined
        case .reminders:
            return EKEventStore.authorizationStatus(for: .reminder) == .notDetermined
        case .motion:
            return CMMotionActivityManager.isActivityAvailable() && CMMotionActivityManager.authorizationStatus() == .notDetermined
        }
    }

    func authorization(_ kind: PhoneSourceKind) -> String {
        switch kind {
        case .visits:
            if locationFailed { return "temporarily_unavailable" }
            switch location.authorizationStatus {
            case .authorizedAlways: return "enabled"
            case .authorizedWhenInUse: return "foreground_only"
            default: return "needs_permission"
            }
        case .calendar:
            return EKEventStore.authorizationStatus(for: .event) == .fullAccess ? "enabled" : "needs_permission"
        case .reminders:
            return EKEventStore.authorizationStatus(for: .reminder) == .fullAccess ? "enabled" : "needs_permission"
        case .motion:
            guard CMMotionActivityManager.isActivityAvailable() else { return "unavailable" }
            switch CMMotionActivityManager.authorizationStatus() {
            case .authorized: return "enabled"
            case .notDetermined, .denied, .restricted: return "needs_permission"
            @unknown default: return "needs_permission"
            }
        }
    }
    func authorize(_ kind: PhoneSourceKind) async throws {
        switch kind {
        case .calendar:
            guard try await events.requestFullAccessToEvents() else { throw ReadError.denied }
        case .reminders:
            guard try await events.requestFullAccessToReminders() else { throw ReadError.denied }
        case .visits:
            locationFailed = false
            switch location.authorizationStatus {
            case .notDetermined:
                try await withCheckedThrowingContinuation { continuation in
                    visitAccessWaiter = continuation
                    location.requestWhenInUseAuthorization()
                }
            case .authorizedWhenInUse, .authorizedAlways: break
            default: throw ReadError.denied
            }
        case .motion:
            guard CMMotionActivityManager.isActivityAvailable() else { throw ReadError.unavailable }
            let status = CMMotionActivityManager.authorizationStatus()
            if status == .denied || status == .restricted { throw ReadError.denied }
            let now = Date()
            nonisolated(unsafe) let manager = motion
            _ = try await Self.queryMotionSamples(using: manager, queue: motionQueue, from: now.addingTimeInterval(-86400), to: now)
            guard CMMotionActivityManager.authorizationStatus() == .authorized else { throw ReadError.denied }
        }
    }
    func canPromptBackgroundVisits() -> Bool {
        location.authorizationStatus == .authorizedWhenInUse
            && !UserDefaults.standard.bool(forKey: Self.alwaysPromptedKey)
    }
    func requestBackgroundVisits() {
        guard enabled && location.authorizationStatus == .authorizedWhenInUse else { return }
        UserDefaults.standard.set(true, forKey: Self.alwaysPromptedKey)
        location.requestAlwaysAuthorization()
    }
    func setVisitsEnabled(_ value: Bool) throws {
        enabled = value
        if enabled {
            locationFailed = false
            updateMonitoring()
        } else {
            monitoringActive = false
            lastLocationRequestAt = nil
            location.stopMonitoringVisits()
            location.stopMonitoringSignificantLocationChanges()
            geocoder.cancelGeocode()
            visits = []
            try saveVisits()
        }
    }

    func foregroundVisitsIfEnabled() {
        guard enabled else { return }
        locationFailed = false
        updateMonitoring()
    }

    private func updateMonitoring() {
        if enabled && ["enabled", "foreground_only"].contains(authorization(.visits)) {
            if !monitoringActive {
                monitoringActive = true
                location.startMonitoringVisits()
                if CLLocationManager.significantLocationChangeMonitoringAvailable() {
                    location.startMonitoringSignificantLocationChanges()
                }
            }
            let now = Date()
            let latestStart = visits.compactMap(\.start).max() ?? 0
            let needsFreshFix = visits.isEmpty || now.timeIntervalSince1970 - latestStart > 1800
            let cooledDown = lastLocationRequestAt.map { now.timeIntervalSince($0) > 1800 } ?? true
            if needsFreshFix && cooledDown {
                lastLocationRequestAt = now
                location.requestLocation()
            }
        } else {
            monitoringActive = false
            location.stopMonitoringVisits()
            location.stopMonitoringSignificantLocationChanges()
        }
    }

    private nonisolated static func validateAndSort(_ records: [PhoneSourceSnapshot.Record]) throws -> [PhoneSourceSnapshot.Record] {
        // Refuse an oversized snapshot rather than silently dropping user data.
        guard records.count <= 2000, records.allSatisfy({ ($0.title?.utf8.count ?? 0) <= 8192 && $0.sourceName.utf8.count <= 1024 }) else {
            throw ReadError.tooManyRecords
        }
        return records.sorted { ($0.start ?? 0, $0.id) < ($1.start ?? 0, $1.id) }
    }

    func read(_ kind: PhoneSourceKind, from: Date, to: Date) async throws -> [PhoneSourceSnapshot.Record] {
        guard ["enabled", "foreground_only"].contains(authorization(kind)) else { throw ReadError.denied }
        switch kind {
        case .visits:
            if pruneVisits() {
                try saveVisits()
            }
            let minTime = from.timeIntervalSince1970
            let maxTime = to.timeIntervalSince1970 + 250
            var seenIDs = Set<String>()
            let values = visits.filter { record in
                guard seenIDs.insert(record.id).inserted else { return false }
                let latest = max(record.start ?? 0, record.end ?? 0)
                return latest >= minTime && latest <= maxTime
            }
            return try Self.validateAndSort(values)
        case .calendar:
            nonisolated(unsafe) let store = events
            let values = try await Self.queryCalendarRecords(using: store, queue: eventKitQueue, from: from, to: to)
            try Task.checkCancellation()
            guard authorization(kind) == "enabled" else { throw ReadError.denied }
            return values
        case .reminders:
            // Include overdue and undated incomplete items; do not imply a seven-day due-date filter.
            nonisolated(unsafe) let store = events
            let result = try await Self.queryRemindersRecords(using: store)
            try Task.checkCancellation()
            guard authorization(kind) == "enabled" else { throw ReadError.denied }
            guard let result else { throw ReadError.unavailable }
            return result
        case .motion:
            guard CMMotionActivityManager.isActivityAvailable() else { throw ReadError.unavailable }
            guard CMMotionActivityManager.authorizationStatus() == .authorized else { throw ReadError.denied }
            let windowEnd = to
            let windowStart = max(from, windowEnd.addingTimeInterval(-86400))
            nonisolated(unsafe) let manager = motion
            let values = try await Self.queryMergedMotionRecords(using: manager, queue: motionQueue, from: windowStart, to: windowEnd)
            try Task.checkCancellation()
            guard authorization(.motion) == "enabled" else { throw ReadError.denied }
            return values
        }
    }

    /// All Objective-C callback wrappers below MUST remain `nonisolated static` so Swift 6 never
    /// emits `@MainActor` `_swift_task_checkIsolatedSwift` assertions inside callbacks executed on
    /// `eventKitQueue` or `motionQueue` (which would otherwise trap with `SIGTRAP` on real devices).
    private nonisolated static func queryCalendarRecords(
        using store: EKEventStore,
        queue: DispatchQueue,
        from start: Date,
        to end: Date
    ) async throws -> [PhoneSourceSnapshot.Record] {
        // EKEventStore.events(matching:) performs synchronous XPC to calaccessd; run strictly off MainActor
        // so background calendar refreshes never stall scrolling on Today or Transcripts.
        nonisolated(unsafe) let unsafeStore = store
        return try await withCheckedThrowingContinuation { continuation in
            queue.async {
                let predicate = unsafeStore.predicateForEvents(withStart: start, end: end, calendars: nil)
                let records: [PhoneSourceSnapshot.Record] = unsafeStore.events(matching: predicate).map { event in
                    .init(
                        id: Self.digest(event.calendarItemIdentifier + ":" + String(event.startDate.timeIntervalSince1970)),
                        title: event.title ?? "",
                        sourceName: event.calendar.title,
                        start: event.startDate.timeIntervalSince1970,
                        end: event.endDate.timeIntervalSince1970,
                        allDay: event.isAllDay
                    )
                }
                do {
                    continuation.resume(returning: try Self.validateAndSort(records))
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    private nonisolated static func queryRemindersRecords(using store: EKEventStore) async throws -> [PhoneSourceSnapshot.Record]? {
        nonisolated(unsafe) let unsafeStore = store
        let predicate = unsafeStore.predicateForIncompleteReminders(withDueDateStarting: nil, ending: nil, calendars: nil)
        return try await withCheckedThrowingContinuation { continuation in
            unsafeStore.fetchReminders(matching: predicate) { reminders in
                // Copy EventKit objects on their callback queue; only Sendable values cross actors.
                guard let reminders else {
                    continuation.resume(returning: nil)
                    return
                }
                do {
                    continuation.resume(returning: try Self.validateAndSort(reminders.map(Self.reminderRecord)))
                } catch {
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    nonisolated static func queryMergedMotionRecords(
        using motion: CMMotionActivityManager,
        queue: OperationQueue,
        from start: Date,
        to end: Date
    ) async throws -> [PhoneSourceSnapshot.Record] {
        let windowStart = start.timeIntervalSince1970
        let windowEnd = end.timeIntervalSince1970
        let merged = try await runMotionQuery(using: motion, queue: queue, from: start, to: end) { activities in
            let mapped = activities.map(Self.rawMotionSample)
            return Self.mergeMotionSamples(mapped, windowStart: windowStart, windowEnd: windowEnd)
        }
        return try Self.validateAndSort(merged)
    }

    private nonisolated static func queryMotionSamples(
        using motion: CMMotionActivityManager,
        queue: OperationQueue,
        from start: Date,
        to end: Date
    ) async throws -> [RawMotionSample] {
        try await runMotionQuery(using: motion, queue: queue, from: start, to: end) { activities in
            activities.map(Self.rawMotionSample)
        }
    }

    nonisolated static func runMotionQuery<Result: Sendable>(
        using motion: CMMotionActivityManager,
        queue: OperationQueue,
        from start: Date,
        to end: Date,
        transform: @escaping @Sendable ([CMMotionActivity]) -> Result
    ) async throws -> Result {
        nonisolated(unsafe) let unsafeMotion = motion
        return try await withCheckedThrowingContinuation { continuation in
            unsafeMotion.queryActivityStarting(from: start, to: end, to: queue) { activities, error in
                if let error {
                    let nsError = error as NSError
                    if nsError.domain == CMErrorDomain,
                       nsError.code == Int(CMErrorMotionActivityNotAuthorized.rawValue) {
                        continuation.resume(throwing: ReadError.denied)
                    } else {
                        continuation.resume(throwing: error)
                    }
                    return
                }
                continuation.resume(returning: transform(activities ?? []))
            }
        }
    }

    private nonisolated static func rawMotionSample(_ activity: CMMotionActivity) -> RawMotionSample {
        let kind: String
        if activity.automotive { kind = "automotive" }
        else if activity.cycling { kind = "cycling" }
        else if activity.running { kind = "running" }
        else if activity.walking { kind = "walking" }
        else if activity.stationary { kind = "stationary" }
        else { kind = "unknown" }

        let confidence: String
        let rank: Int
        switch activity.confidence {
        case .high: confidence = "high"; rank = 2
        case .medium: confidence = "medium"; rank = 1
        case .low: confidence = "low"; rank = 0
        @unknown default: confidence = "low"; rank = 0
        }
        return RawMotionSample(
            start: activity.startDate.timeIntervalSince1970,
            kind: kind,
            confidence: confidence,
            confidenceRank: rank
        )
    }

    private nonisolated static func mergeMotionSamples(
        _ samples: [RawMotionSample],
        windowStart: Double,
        windowEnd: Double
    ) -> [PhoneSourceSnapshot.Record] {
        guard !samples.isEmpty, windowEnd > windowStart else { return [] }
        let sorted = samples.filter { $0.start.isFinite }.sorted { $0.start < $1.start }
        guard !sorted.isEmpty else { return [] }

        struct Segment {
            var kind: String
            var start: Double
            var end: Double
            var confidenceDurations: [String: Double]
        }

        var segments: [Segment] = []
        for index in sorted.indices {
            let current = sorted[index]
            let rawEnd = index + 1 < sorted.count ? sorted[index + 1].start : windowEnd
            let segStart = max(windowStart, current.start)
            let segEnd = min(windowEnd, rawEnd)
            guard segEnd > segStart else { continue }
            let duration = segEnd - segStart

            // Ignore ultra-brief (< 45s) low-confidence or unknown blips.
            if (current.confidenceRank == 0 || current.kind == "unknown") && duration < 45 {
                if !segments.isEmpty {
                    segments[segments.count - 1].end = max(segments[segments.count - 1].end, segEnd)
                }
                continue
            }

            if var last = segments.last, last.kind == current.kind, segStart - last.end <= 60 {
                last.end = max(last.end, segEnd)
                last.confidenceDurations[current.confidence, default: 0] += duration
                segments[segments.count - 1] = last
            } else {
                segments.append(Segment(
                    kind: current.kind,
                    start: segStart,
                    end: segEnd,
                    confidenceDurations: [current.confidence: duration]
                ))
            }
        }

        if segments.count > 180 {
            segments = Array(segments.suffix(180))
        }

        var usedIDs = Set<String>()
        return segments.map { seg in
            let highDur = seg.confidenceDurations["high", default: 0]
            let medDur = seg.confidenceDurations["medium", default: 0]
            let lowDur = seg.confidenceDurations["low", default: 0]
            let conf: String
            if highDur >= medDur && highDur >= lowDur && highDur > 0 { conf = "high" }
            else if medDur >= lowDur && medDur > 0 { conf = "medium" }
            else { conf = "low" }

            var baseSec = Int(seg.start)
            var candidateID = "motion-\(baseSec)-\(seg.kind)"
            while !usedIDs.insert(candidateID).inserted {
                baseSec += 1
                candidateID = "motion-\(baseSec)-\(seg.kind)"
            }
            return PhoneSourceSnapshot.Record(
                id: candidateID,
                title: seg.kind,
                sourceName: "CoreMotion confidence:\(conf)",
                start: seg.start,
                end: seg.end
            )
        }
    }
    private nonisolated static func reminderRecord(_ reminder: EKReminder) -> PhoneSourceSnapshot.Record {
        let due = reminder.dueDateComponents.flatMap { ($0.calendar ?? Calendar.current).date(from: $0)?.timeIntervalSince1970 }
        return .init(id: digest(reminder.calendarItemIdentifier), title: reminder.title ?? "", sourceName: reminder.calendar.title,
                     start: due, allDay: reminder.dueDateComponents.map { $0.hour == nil })
    }
    private nonisolated static func digest(_ value: String) -> String { SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined() }
    private func saveVisits() throws {
        Self.writeVisits(visits, to: file, on: visitsDiskQueue)
    }

    private nonisolated static func writeVisits(
        _ snapshot: [PhoneSourceSnapshot.Record],
        to destination: URL,
        on queue: DispatchQueue
    ) {
        queue.async {
            if let data = try? JSONEncoder().encode(snapshot) {
                try? data.write(to: destination, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
            }
        }
    }
    @discardableResult
    private func pruneVisits() -> Bool {
        let beforeCount = visits.count
        let cutoff = Date.now.addingTimeInterval(-7 * 86400).timeIntervalSince1970
        visits.removeAll { ($0.end ?? $0.start ?? 0) < cutoff }
        visits.sort { ($0.start ?? $0.end ?? 0) < ($1.start ?? $1.end ?? 0) }
        var excess = max(0, visits.count - 1800)
        visits.removeAll { record in
            guard excess > 0, record.sourceName == "CoreLocation significant_change" else { return false }
            excess -= 1
            return true
        }
        if visits.count > 1800 { visits.removeFirst(visits.count - 1800) }
        return visits.count != beforeCount
    }
    private func enrichVisit(_ record: PhoneSourceSnapshot.Record) async {
        guard enabled, !geocoder.isGeocoding, let latitude = record.latitude, let longitude = record.longitude else { return }
        do {
            let places = try await geocoder.reverseGeocodeLocation(CLLocation(latitude: latitude, longitude: longitude))
            guard enabled, let index = visits.firstIndex(where: { $0.id == record.id }), let place = places.first else { return }
            let name = Self.formatVisitPlace(place)
            guard !name.isEmpty, visits[index].title != name else { return }
            visits[index].title = name
            try saveVisits(); notifyChanged([.visits])
        } catch {
            // The visit's coordinates and times remain available when address lookup is offline.
        }
    }
    private nonisolated static func formatVisitPlace(_ place: CLPlacemark) -> String {
        let aoi = place.areasOfInterest?.first?.trimmingCharacters(in: .whitespacesAndNewlines)
        let subLocality = place.subLocality?.trimmingCharacters(in: .whitespacesAndNewlines)
        let locality = place.locality?.trimmingCharacters(in: .whitespacesAndNewlines)
        let admin = place.administrativeArea?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let aoi, !aoi.isEmpty {
            if let subLocality, !subLocality.isEmpty, !aoi.contains(subLocality) {
                return "\(subLocality) · \(aoi)"
            }
            return aoi
        }
        if var rawName = place.name?.trimmingCharacters(in: .whitespacesAndNewlines), !rawName.isEmpty {
            for prefix in [admin, locality].compactMap({ $0 }) where !prefix.isEmpty && rawName.count > prefix.count {
                if rawName.hasPrefix(prefix) { rawName.removeFirst(prefix.count) }
            }
            rawName = rawName.trimmingCharacters(in: .whitespacesAndNewlines)
            if !rawName.isEmpty {
                if let subLocality, !subLocality.isEmpty, !rawName.contains(subLocality) {
                    return "\(subLocality) · \(rawName)"
                }
                return rawName
            }
        }
        return [locality, subLocality, place.thoroughfare].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " ")
    }
    nonisolated func locationManagerDidChangeAuthorization(_ manager: CLLocationManager) {
        Task { @MainActor [weak self] in
            guard let self else { return }
            locationFailed = false
            if location.authorizationStatus != .notDetermined, let waiter = visitAccessWaiter {
                visitAccessWaiter = nil
                if ["enabled", "foreground_only"].contains(authorization(.visits)) { waiter.resume() }
                else { waiter.resume(throwing: ReadError.denied) }
            }
            if authorization(.visits) == "needs_permission" {
                geocoder.cancelGeocode(); visits = []
                do { try saveVisits() } catch { locationFailed = true }
            }
            updateMonitoring(); notifyChanged([.visits])
        }
    }
    nonisolated func locationManager(_ manager: CLLocationManager, didVisit visit: CLVisit) {
        let latitude = visit.coordinate.latitude, longitude = visit.coordinate.longitude, accuracy = visit.horizontalAccuracy
        let arrival = visit.arrivalDate == .distantPast ? nil : visit.arrivalDate.timeIntervalSince1970
        let departure = visit.departureDate == .distantFuture ? nil : visit.departureDate.timeIntervalSince1970
        Task { @MainActor [weak self] in
            guard let self, enabled, [.authorizedAlways, .authorizedWhenInUse].contains(location.authorizationStatus),
                  (-90...90).contains(latitude), (-180...180).contains(longitude), accuracy.isFinite, accuracy >= 0,
                  arrival != nil || departure != nil else { return }
            locationFailed = false
            let id = Self.digest("\(latitude):\(longitude):\(arrival ?? departure!)")
            let existingTitle = visits.first(where: { $0.id == id })?.title
            let record = PhoneSourceSnapshot.Record(id: id, title: existingTitle, sourceName: "CoreLocation visits",
                                                    start: arrival, end: departure,
                                                    latitude: latitude, longitude: longitude, accuracy: accuracy)
            visits.removeAll { $0.id == id }; visits.append(record); pruneVisits()
            do { try saveVisits() } catch { locationFailed = true }
            notifyChanged([.visits])
            if existingTitle == nil { await enrichVisit(record) }
        }
    }
    nonisolated func locationManager(_ manager: CLLocationManager, didUpdateLocations locations: [CLLocation]) {
        let records = locations.compactMap { fix -> PhoneSourceSnapshot.Record? in
            let latitude = fix.coordinate.latitude, longitude = fix.coordinate.longitude
            let timestamp = fix.timestamp.timeIntervalSince1970
            guard CLLocationCoordinate2DIsValid(fix.coordinate), latitude.isFinite, longitude.isFinite,
                  timestamp.isFinite, fix.horizontalAccuracy.isFinite, (0...500).contains(fix.horizontalAccuracy) else { return nil }
            return .init(id: Self.digest("sig:\(latitude):\(longitude):\(timestamp)"), title: nil,
                         sourceName: "CoreLocation significant_change", start: timestamp, end: timestamp,
                         latitude: latitude, longitude: longitude, accuracy: fix.horizontalAccuracy)
        }.sorted { ($0.start ?? 0) < ($1.start ?? 0) }
        Task { @MainActor [weak self] in
            guard let self, enabled, !records.isEmpty,
                  [.authorizedAlways, .authorizedWhenInUse].contains(location.authorizationStatus) else { return }
            locationFailed = false
            var didAppend = false
            for record in records {
                guard let latitude = record.latitude, let longitude = record.longitude, let timestamp = record.start else { continue }
                if let prior = visits.filter({ $0.sourceName == "CoreLocation significant_change" }).max(by: { ($0.start ?? 0) < ($1.start ?? 0) }),
                   let priorTime = prior.start, let priorLatitude = prior.latitude, let priorLongitude = prior.longitude {
                    let distance = CLLocation(latitude: latitude, longitude: longitude)
                        .distance(from: CLLocation(latitude: priorLatitude, longitude: priorLongitude))
                    if distance < 150 && abs(timestamp - priorTime) < 300 { continue }
                }
                visits.append(record)
                didAppend = true
            }
            guard didAppend else { return }
            pruneVisits()
            do { try saveVisits() } catch { locationFailed = true }
            notifyChanged([.visits])
            if let newest = visits.last, newest.title == nil {
                await enrichVisit(newest)
            }
        }
    }
    nonisolated func locationManager(_ manager: CLLocationManager, didFailWithError error: Error) {
        if let clError = error as? CLError, clError.code == .denied {
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.monitoringActive = false
                self.location.stopMonitoringVisits()
                self.location.stopMonitoringSignificantLocationChanges()
                self.notifyChanged([.visits])
            }
            return
        }
        // Transient one-shot location errors (network, timeout, locationUnknown) must not
        // permanently disable visit monitoring or lock `authorization(.visits)` to unavailable.
    }
}
