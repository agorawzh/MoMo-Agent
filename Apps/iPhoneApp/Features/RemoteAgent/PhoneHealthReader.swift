import Foundation
import HealthKit
import MoMoAgentClient

struct PhoneHealthReadResult: Sendable {
    var observations: [HealthSnapshot.Observation] = []
    var sleepSessions: [HealthSnapshot.SleepSession] = []
    var workouts: [HealthSnapshot.WorkoutSummary] = []
    var activitySummaries: [HealthSnapshot.ActivityRingSummary] = []
}

@MainActor
protocol PhoneHealthReading {
    var available: Bool { get }
    func authorize() async throws
    func read(now: Date, start: Date, calendar: Calendar) async throws -> [HealthSnapshot.Observation]
    func readSnapshot(now: Date, start: Date, calendar: Calendar) async throws -> PhoneHealthReadResult
}

extension PhoneHealthReading {
    func readSnapshot(now: Date, start: Date, calendar: Calendar) async throws -> PhoneHealthReadResult {
        let observations = try await read(now: now, start: start, calendar: calendar)
        return PhoneHealthReadResult(observations: observations)
    }
}

@MainActor
final class PhoneHealthReader: PhoneHealthReading {
    private let store = HKHealthStore()
    var available: Bool { HKHealthStore.isHealthDataAvailable() }

    private struct CumulativeSpec: @unchecked Sendable {
        let metric: String
        let type: HKQuantityType
        let hkUnit: HKUnit
        let unitLabel: String
    }

    private struct VitalSpec: @unchecked Sendable {
        let metric: String
        let type: HKQuantityType
        let hkUnit: HKUnit
        let unitLabel: String
        let scale: Double
        let includeDailyAverage: Bool
    }

    private struct RawSleepSample: Sendable {
        enum Stage: Sendable {
            case inBed, awake, deep, core, rem, asleepUnspecified
        }
        let stage: Stage
        let start: Double
        let end: Double
        let sourceName: String
        let sourceBundle: String
    }

    private nonisolated static var cumulativeSpecs: [CumulativeSpec] {
        [
            .init(metric: "steps", type: HKQuantityType(.stepCount), hkUnit: .count(), unitLabel: "count"),
            .init(metric: "active_energy", type: HKQuantityType(.activeEnergyBurned), hkUnit: .kilocalorie(), unitLabel: "kcal"),
            .init(metric: "distance_walking_running", type: HKQuantityType(.distanceWalkingRunning), hkUnit: .meter(), unitLabel: "m"),
            .init(metric: "flights_climbed", type: HKQuantityType(.flightsClimbed), hkUnit: .count(), unitLabel: "count"),
        ]
    }

    private nonisolated static var vitalSpecs: [VitalSpec] {
        var list: [VitalSpec] = [
            .init(metric: "heart_rate", type: HKQuantityType(.heartRate),
                  hkUnit: .count().unitDivided(by: .minute()), unitLabel: "count/min", scale: 1.0, includeDailyAverage: false),
            .init(metric: "resting_heart_rate", type: HKQuantityType(.restingHeartRate),
                  hkUnit: .count().unitDivided(by: .minute()), unitLabel: "count/min", scale: 1.0, includeDailyAverage: true),
            .init(metric: "hrv_sdnn", type: HKQuantityType(.heartRateVariabilitySDNN),
                  hkUnit: .secondUnit(with: .milli), unitLabel: "ms", scale: 1.0, includeDailyAverage: true),
            .init(metric: "oxygen_saturation", type: HKQuantityType(.oxygenSaturation),
                  hkUnit: .percent(), unitLabel: "%", scale: 100.0, includeDailyAverage: false),
            .init(metric: "respiratory_rate", type: HKQuantityType(.respiratoryRate),
                  hkUnit: .count().unitDivided(by: .minute()), unitLabel: "count/min", scale: 1.0, includeDailyAverage: false),
            .init(metric: "vo2_max", type: HKQuantityType(.vo2Max),
                  hkUnit: HKUnit.literUnit(with: .milli).unitDivided(by: .gramUnit(with: .kilo).unitMultiplied(by: .minute())),
                  unitLabel: "mL/kg/min", scale: 1.0, includeDailyAverage: false),
            .init(metric: "environmental_audio_exposure", type: HKQuantityType(.environmentalAudioExposure),
                  hkUnit: .decibelAWeightedSoundPressureLevel(), unitLabel: "dBASPL", scale: 1.0, includeDailyAverage: false),
            .init(metric: "headphone_audio_exposure", type: HKQuantityType(.headphoneAudioExposure),
                  hkUnit: .decibelAWeightedSoundPressureLevel(), unitLabel: "dBASPL", scale: 1.0, includeDailyAverage: false),
        ]
        if #available(iOS 16.0, *) {
            list.append(.init(
                metric: "wrist_temperature",
                type: HKQuantityType(.appleSleepingWristTemperature),
                hkUnit: .degreeCelsius(),
                unitLabel: "degC",
                scale: 1.0,
                includeDailyAverage: false
            ))
        }
        return list
    }

    private var allReadTypes: Set<HKObjectType> {
        var set = Set<HKObjectType>()
        for spec in Self.cumulativeSpecs { set.insert(spec.type) }
        for spec in Self.vitalSpecs { set.insert(spec.type) }
        set.insert(HKCategoryType(.sleepAnalysis))
        set.insert(HKObjectType.workoutType())
        set.insert(HKObjectType.activitySummaryType())
        return set
    }

    func authorize() async throws {
        // Completion means the sheet completed, not that read access was granted.
        try await store.requestAuthorization(toShare: [], read: allReadTypes)
    }

    func read(now: Date, start: Date, calendar: Calendar) async throws -> [HealthSnapshot.Observation] {
        try await readSnapshot(now: now, start: start, calendar: calendar).observations
    }

    private nonisolated static func sanitizedProvenance(name: String, bundle: String) -> (name: String, bundle: String) {
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedBundle = bundle.trimmingCharacters(in: .whitespacesAndNewlines)
        let safeName = trimmedName.isEmpty ? "Apple Health" : String(trimmedName.prefix(256))
        let safeBundle = trimmedBundle.isEmpty ? "com.apple.Health" : String(trimmedBundle.prefix(256))
        return (safeName, safeBundle)
    }

    private nonisolated static func finiteNonNegative(_ value: Double, max upperBound: Double? = nil) -> Double {
        guard value.isFinite, value >= 0 else { return 0 }
        if let upperBound {
            return min(value, upperBound)
        }
        return value
    }

    private nonisolated static func isValidObservationValue(_ value: Double, for metric: String) -> Bool {
        guard value.isFinite else { return false }
        if metric == "wrist_temperature" {
            return (-25.0...45.0).contains(value)
        }
        return value >= 0
    }

    private struct DayWindow: Sendable {
        let start: Date
        let end: Date
    }

    private struct HealthStoreBox: @unchecked Sendable {
        let store: HKHealthStore
    }

    func readSnapshot(now: Date, start: Date, calendar: Calendar) async throws -> PhoneHealthReadResult {
        let box = HealthStoreBox(store: store)
        return try await Self.readSnapshotOffMain(storeBox: box, now: now, start: start, calendar: calendar)
    }

    /// Executes all HealthKit queries, daily collection aggregation, sleep clustering, workout mapping,
    /// and observation deduplication strictly off `@MainActor` using `HKStatisticsCollectionQuery`
    /// (cutting 42 per-day XPC queries down to 6 collection queries) and bounded concurrency.
    private nonisolated static func readSnapshotOffMain(
        storeBox: HealthStoreBox,
        now: Date,
        start: Date,
        calendar: Calendar
    ) async throws -> PhoneHealthReadResult {
        let dayWindows: [DayWindow] = {
            var windows: [DayWindow] = []
            var day = start
            while day < now {
                guard let next = calendar.date(byAdding: .day, value: 1, to: day) else { break }
                windows.append(DayWindow(start: day, end: min(next, now)))
                day = next
            }
            return windows
        }()

        let cumulative = cumulativeSpecs
        let vitals = vitalSpecs

        async let cumulativeObservations: [HealthSnapshot.Observation] = withThrowingTaskGroup(
            of: (Int, [HealthSnapshot.Observation]).self
        ) { group in
            for (index, spec) in cumulative.enumerated() {
                group.addTask(priority: .utility) {
                    try Task.checkCancellation()
                    let values = try await queryDailyStatisticsCollection(
                        storeBox: storeBox,
                        type: spec.type,
                        unit: spec.hkUnit,
                        options: .cumulativeSum,
                        dayWindows: dayWindows,
                        from: start,
                        to: now,
                        calendar: calendar,
                        average: false
                    )
                    let obs: [HealthSnapshot.Observation] = values.compactMap { entry in
                        guard isValidObservationValue(entry.value, for: spec.metric) else { return nil }
                        return HealthSnapshot.Observation(
                            metric: spec.metric,
                            unit: spec.unitLabel,
                            value: entry.value,
                            start: entry.window.start,
                            end: entry.window.end,
                            sourceName: "Apple Health · 每日合计",
                            sourceBundle: "com.apple.Health"
                        )
                    }
                    return (index, obs)
                }
            }
            var ordered = Array(repeating: [HealthSnapshot.Observation](), count: cumulative.count)
            for try await (index, obs) in group {
                ordered[index] = obs
            }
            return ordered.flatMap { $0 }
        }

        async let vitalObservations: [HealthSnapshot.Observation] = withThrowingTaskGroup(
            of: (Int, [HealthSnapshot.Observation]).self
        ) { group in
            let maxInFlight = 4
            var nextIndex = 0
            func enqueueNext() {
                guard nextIndex < vitals.count else { return }
                let index = nextIndex
                let spec = vitals[index]
                nextIndex += 1
                group.addTask(priority: .utility) {
                    try Task.checkCancellation()
                    var items: [HealthSnapshot.Observation] = []
                    if let latest = try await queryLatestObservation(storeBox: storeBox, spec: spec, from: start, to: now) {
                        items.append(latest)
                    }
                    if spec.includeDailyAverage {
                        let values = try await queryDailyStatisticsCollection(
                            storeBox: storeBox,
                            type: spec.type,
                            unit: spec.hkUnit,
                            options: .discreteAverage,
                            dayWindows: dayWindows,
                            from: start,
                            to: now,
                            calendar: calendar,
                            average: true
                        )
                        for entry in values {
                            let scaled = entry.value * spec.scale
                            if isValidObservationValue(scaled, for: spec.metric) {
                                items.append(.init(
                                    metric: spec.metric,
                                    unit: spec.unitLabel,
                                    value: scaled,
                                    start: entry.window.start,
                                    end: entry.window.end,
                                    sourceName: "Apple Health · 每日均值",
                                    sourceBundle: "com.apple.Health.daily_avg"
                                ))
                            }
                        }
                    }
                    return (index, items)
                }
            }
            for _ in 0..<min(maxInFlight, vitals.count) { enqueueNext() }
            var ordered = Array(repeating: [HealthSnapshot.Observation](), count: vitals.count)
            for try await (index, obs) in group {
                ordered[index] = obs
                enqueueNext()
            }
            return ordered.flatMap { $0 }
        }

        async let sleepSessions = querySleepSessions(storeBox: storeBox, from: start, to: now)
        async let workouts = queryWorkouts(storeBox: storeBox, from: start, to: now)
        async let activitySummaries = queryActivitySummaries(storeBox: storeBox, from: start, to: now, calendar: calendar)

        var observations = try await cumulativeObservations + vitalObservations
        try Task.checkCancellation()

        // Deduplicate on the exact server key (metric, rounded start ms, sourceBundle) so HealthKit
        // overlaps or DST boundaries can never produce a 400 duplicate-observation rejection.
        var seenObservationKeys = Set<String>()
        observations = observations.filter { obs in
            let roundedMillis = Int64((obs.start * 1000.0).rounded())
            let key = "\(obs.metric)|\(roundedMillis)|\(obs.sourceBundle)"
            return seenObservationKeys.insert(key).inserted
        }
        if observations.count > 150 {
            observations = Array(observations.suffix(150))
        }

        return PhoneHealthReadResult(
            observations: observations,
            sleepSessions: try await sleepSessions,
            workouts: try await workouts,
            activitySummaries: try await activitySummaries
        )
    }

    private nonisolated static func shouldRethrow(_ error: Error) -> Bool {
        if error is CancellationError { return true }
        if let hkError = error as? HKError {
            return hkError.code == .errorDatabaseInaccessible
        }
        let nsError = error as NSError
        if nsError.domain == HKErrorDomain, nsError.code == HKError.Code.errorDatabaseInaccessible.rawValue {
            return true
        }
        return false
    }

    private nonisolated static func queryDailyStatisticsCollection(
        storeBox: HealthStoreBox,
        type: HKQuantityType,
        unit: HKUnit,
        options: HKStatisticsOptions,
        dayWindows: [DayWindow],
        from start: Date,
        to end: Date,
        calendar: Calendar,
        average: Bool = false
    ) async throws -> [(window: DayWindow, value: Double)] {
        guard !dayWindows.isEmpty else { return [] }
        nonisolated(unsafe) let unsafeType = type
        nonisolated(unsafe) let unsafeUnit = unit
        let anchorDate = calendar.startOfDay(for: start)
        let interval = DateComponents(day: 1)
        do {
            return try await withCheckedThrowingContinuation { continuation in
                let predicate = HKQuery.predicateForSamples(withStart: start, end: end, options: .strictStartDate)
                let query = HKStatisticsCollectionQuery(
                    quantityType: unsafeType,
                    quantitySamplePredicate: predicate,
                    options: options,
                    anchorDate: anchorDate,
                    intervalComponents: interval
                )
                query.initialResultsHandler = { executedQuery, collection, error in
                    storeBox.store.stop(executedQuery)
                    if let error {
                        continuation.resume(throwing: error)
                        return
                    }
                    guard let collection else {
                        continuation.resume(returning: [])
                        return
                    }
                    var results: [(window: DayWindow, value: Double)] = []
                    results.reserveCapacity(dayWindows.count)
                    for window in dayWindows {
                        guard let statistics = collection.statistics(for: window.start) else { continue }
                        let quantity = average ? statistics.averageQuantity() : statistics.sumQuantity()
                        if let value = quantity?.doubleValue(for: unsafeUnit) {
                            results.append((window: window, value: value))
                        }
                    }
                    continuation.resume(returning: results)
                }
                storeBox.store.execute(query)
            }
        } catch {
            if Self.shouldRethrow(error) { throw error }
            return []
        }
    }

    private nonisolated static func queryLatestObservation(
        storeBox: HealthStoreBox,
        spec: VitalSpec,
        from start: Date,
        to end: Date
    ) async throws -> HealthSnapshot.Observation? {
        nonisolated(unsafe) let hkUnit = spec.hkUnit
        nonisolated(unsafe) let sampleType = spec.type
        let metric = spec.metric
        let unitLabel = spec.unitLabel
        let scale = spec.scale
        do {
            return try await withCheckedThrowingContinuation { continuation in
                let predicate = HKQuery.predicateForSamples(withStart: start, end: end, options: [.strictStartDate, .strictEndDate])
                let sort = NSSortDescriptor(key: HKSampleSortIdentifierEndDate, ascending: false)
                let query = HKSampleQuery(sampleType: sampleType, predicate: predicate, limit: 1, sortDescriptors: [sort]) { _, samples, error in
                    if let error {
                        continuation.resume(throwing: error)
                        return
                    }
                    guard let sample = samples?.first as? HKQuantitySample else {
                        continuation.resume(returning: nil)
                        return
                    }
                    let rawValue = sample.quantity.doubleValue(for: hkUnit) * scale
                    guard Self.isValidObservationValue(rawValue, for: metric) else {
                        continuation.resume(returning: nil)
                        return
                    }
                    let clampedStart = max(start, min(end, sample.startDate))
                    let clampedEnd = max(clampedStart, min(end, sample.endDate))
                    let provenance = Self.sanitizedProvenance(
                        name: sample.sourceRevision.source.name,
                        bundle: sample.sourceRevision.source.bundleIdentifier
                    )
                    let obs = HealthSnapshot.Observation(
                        metric: metric,
                        unit: unitLabel,
                        value: rawValue,
                        start: clampedStart,
                        end: clampedEnd,
                        sourceName: provenance.name,
                        sourceBundle: provenance.bundle
                    )
                    continuation.resume(returning: obs)
                }
                storeBox.store.execute(query)
            }
        } catch {
            if Self.shouldRethrow(error) { throw error }
            return nil
        }
    }

    private nonisolated static func querySleepSessions(
        storeBox: HealthStoreBox,
        from start: Date,
        to end: Date
    ) async throws -> [HealthSnapshot.SleepSession] {
        let sleepType = HKCategoryType(.sleepAnalysis)
        let rawSamples: [RawSleepSample]
        do {
            rawSamples = try await withCheckedThrowingContinuation { continuation in
                let predicate = HKQuery.predicateForSamples(withStart: start, end: end, options: [])
                let sort = NSSortDescriptor(key: HKSampleSortIdentifierStartDate, ascending: true)
                let query = HKSampleQuery(sampleType: sleepType, predicate: predicate, limit: 2000, sortDescriptors: [sort]) { _, samples, error in
                    if let error {
                        continuation.resume(throwing: error)
                        return
                    }
                    let categorySamples = (samples as? [HKCategorySample]) ?? []
                    let mapped: [RawSleepSample] = categorySamples.compactMap { sample in
                        guard let value = HKCategoryValueSleepAnalysis(rawValue: sample.value) else { return nil }
                        let stage: RawSleepSample.Stage
                        switch value {
                        case .inBed: stage = .inBed
                        case .awake: stage = .awake
                        case .asleepDeep: stage = .deep
                        case .asleepCore: stage = .core
                        case .asleepREM: stage = .rem
                        case .asleepUnspecified: stage = .asleepUnspecified
                        @unknown default: stage = .asleepUnspecified
                        }
                        return RawSleepSample(
                            stage: stage,
                            start: sample.startDate.timeIntervalSince1970,
                            end: sample.endDate.timeIntervalSince1970,
                            sourceName: sample.sourceRevision.source.name,
                            sourceBundle: sample.sourceRevision.source.bundleIdentifier
                        )
                    }
                    continuation.resume(returning: mapped)
                }
                storeBox.store.execute(query)
            }
        } catch {
            if Self.shouldRethrow(error) { throw error }
            return []
        }

        return Self.groupSleepSessions(rawSamples, windowStart: start.timeIntervalSince1970, windowEnd: end.timeIntervalSince1970)
    }

    private nonisolated static func groupSleepSessions(
        _ samples: [RawSleepSample],
        windowStart: Double,
        windowEnd: Double
    ) -> [HealthSnapshot.SleepSession] {
        let clamped: [RawSleepSample] = samples.compactMap { s in
            let a = max(windowStart, s.start)
            let b = min(windowEnd, s.end)
            guard a.isFinite, b.isFinite, b > a else { return nil }
            return RawSleepSample(stage: s.stage, start: a, end: b, sourceName: s.sourceName, sourceBundle: s.sourceBundle)
        }.sorted { ($0.start, $0.end) < ($1.start, $1.end) }

        guard !clamped.isEmpty else { return [] }

        var clusters: [[RawSleepSample]] = []
        var currentCluster: [RawSleepSample] = []
        var clusterMaxEnd: Double = -.infinity
        let maxGapSeconds: Double = 45 * 60

        for sample in clamped {
            if currentCluster.isEmpty || sample.start - clusterMaxEnd <= maxGapSeconds {
                currentCluster.append(sample)
                clusterMaxEnd = max(clusterMaxEnd, sample.end)
            } else {
                clusters.append(currentCluster)
                currentCluster = [sample]
                clusterMaxEnd = sample.end
            }
        }
        if !currentCluster.isEmpty { clusters.append(currentCluster) }

        var sessions: [HealthSnapshot.SleepSession] = []
        for cluster in clusters {
            guard let sessionStart = cluster.map(\.start).min(),
                  let sessionEnd = cluster.map(\.end).max(),
                  sessionEnd > sessionStart else { continue }

            var deepIntervals: [(Double, Double)] = []
            var coreIntervals: [(Double, Double)] = []
            var remIntervals: [(Double, Double)] = []
            var unspecIntervals: [(Double, Double)] = []
            var awakeIntervals: [(Double, Double)] = []
            var inBedIntervals: [(Double, Double)] = []
            var sourceSleepWeights: [String: (name: String, bundle: String, seconds: Double)] = [:]

            for item in cluster {
                let pair = (item.start, item.end)
                switch item.stage {
                case .deep: deepIntervals.append(pair)
                case .core: coreIntervals.append(pair)
                case .rem: remIntervals.append(pair)
                case .asleepUnspecified: unspecIntervals.append(pair)
                case .awake: awakeIntervals.append(pair)
                case .inBed: inBedIntervals.append(pair)
                }
                let weight = (item.stage == .inBed || item.stage == .awake) ? (item.end - item.start) * 0.1 : (item.end - item.start)
                let key = "\(item.sourceBundle)|\(item.sourceName)"
                var entry = sourceSleepWeights[key] ?? (item.sourceName, item.sourceBundle, 0)
                entry.seconds += weight
                sourceSleepWeights[key] = entry
            }

            let maxSleepSeconds: Double = 3 * 86400
            let deepSeconds = Self.finiteNonNegative(mergedDuration(deepIntervals), max: maxSleepSeconds)
            let coreSeconds = Self.finiteNonNegative(mergedDuration(coreIntervals), max: maxSleepSeconds)
            let remSeconds = Self.finiteNonNegative(mergedDuration(remIntervals), max: maxSleepSeconds)
            let awakeSeconds = Self.finiteNonNegative(mergedDuration(awakeIntervals), max: maxSleepSeconds)
            let allAsleepIntervals = deepIntervals + coreIntervals + remIntervals + unspecIntervals
            let asleepSeconds = Self.finiteNonNegative(mergedDuration(allAsleepIntervals), max: maxSleepSeconds)
            let inBedSeconds = Self.finiteNonNegative(mergedDuration(inBedIntervals + allAsleepIntervals + awakeIntervals), max: maxSleepSeconds)

            guard asleepSeconds > 0 || inBedSeconds > 0 else { continue }
            let dominantSource = sourceSleepWeights.values.max(by: { $0.seconds < $1.seconds })
                ?? (cluster[0].sourceName, cluster[0].sourceBundle, 0)
            let provenance = Self.sanitizedProvenance(name: dominantSource.name, bundle: dominantSource.bundle)
            let sessionID = "sleep-\(Int(sessionStart))-\(Int(sessionEnd))"
            if sessions.contains(where: { $0.id == sessionID }) { continue }

            sessions.append(.init(
                id: sessionID,
                start: sessionStart,
                end: sessionEnd,
                asleepSeconds: asleepSeconds,
                inBedSeconds: inBedSeconds,
                deepSeconds: deepSeconds,
                coreSeconds: coreSeconds,
                remSeconds: remSeconds,
                awakeSeconds: awakeSeconds,
                sourceName: provenance.name,
                sourceBundle: provenance.bundle
            ))
        }

        if sessions.count > 21 {
            sessions = Array(sessions.suffix(21))
        }
        return sessions
    }

    private nonisolated static func mergedDuration(_ intervals: [(Double, Double)]) -> Double {
        let valid = intervals.filter { $0.1 > $0.0 }.sorted { $0.0 < $1.0 }
        guard let first = valid.first else { return 0 }
        var total: Double = 0
        var curStart = first.0
        var curEnd = first.1
        for interval in valid.dropFirst() {
            if interval.0 <= curEnd {
                curEnd = max(curEnd, interval.1)
            } else {
                total += curEnd - curStart
                curStart = interval.0
                curEnd = interval.1
            }
        }
        total += curEnd - curStart
        return total
    }

    private nonisolated static func queryWorkouts(
        storeBox: HealthStoreBox,
        from start: Date,
        to end: Date
    ) async throws -> [HealthSnapshot.WorkoutSummary] {
        do {
            let fetched: [HealthSnapshot.WorkoutSummary] = try await withCheckedThrowingContinuation { continuation in
                let predicate = HKQuery.predicateForSamples(withStart: start, end: end, options: .strictStartDate)
                let sort = NSSortDescriptor(key: HKSampleSortIdentifierStartDate, ascending: false)
                let query = HKSampleQuery(sampleType: .workoutType(), predicate: predicate, limit: 40, sortDescriptors: [sort]) { _, samples, error in
                    if let error {
                        continuation.resume(throwing: error)
                        return
                    }
                    let workouts = (samples as? [HKWorkout]) ?? []
                    let energyType = HKQuantityType(.activeEnergyBurned)
                    let summaries: [HealthSnapshot.WorkoutSummary] = workouts.compactMap { workout in
                        let energy = workout.statistics(for: energyType)?.sumQuantity()?.doubleValue(for: .kilocalorie())
                        let distance = workout.totalDistance?.doubleValue(for: .meter())
                        let windowEndSec = end.timeIntervalSince1970
                        let windowStartSec = start.timeIntervalSince1970
                        let rawStart = workout.startDate.timeIntervalSince1970
                        let rawEnd = workout.endDate.timeIntervalSince1970
                        guard rawStart.isFinite, rawEnd.isFinite, rawStart > 0 else { return nil }
                        let wStart = min(rawStart, windowEndSec)
                        let wEnd = max(wStart, min(windowEndSec + 30, rawEnd))
                        guard wEnd >= windowStartSec else { return nil }
                        // Clamp absurd unended workout durations to <= 3 days so both current and legacy
                        // Mac servers accept the snapshot without wedging Health sync.
                        let clampedDuration = Self.finiteNonNegative(workout.duration, max: 3 * 86400)
                        let provenance = Self.sanitizedProvenance(
                            name: workout.sourceRevision.source.name,
                            bundle: workout.sourceRevision.source.bundleIdentifier
                        )
                        return HealthSnapshot.WorkoutSummary(
                            id: workout.uuid.uuidString.lowercased(),
                            activityType: Self.workoutActivityIdentifier(workout.workoutActivityType),
                            start: wStart,
                            end: wEnd,
                            durationSeconds: clampedDuration,
                            activeEnergyKcal: (energy?.isFinite == true && energy! >= 0) ? energy : nil,
                            distanceMeters: (distance?.isFinite == true && distance! > 0) ? distance : nil,
                            sourceName: provenance.name,
                            sourceBundle: provenance.bundle
                        )
                    }
                    continuation.resume(returning: summaries.sorted { $0.start < $1.start })
                }
                storeBox.store.execute(query)
            }
            return fetched
        } catch {
            if Self.shouldRethrow(error) { throw error }
            return []
        }
    }

    private nonisolated static func queryActivitySummaries(
        storeBox: HealthStoreBox,
        from start: Date,
        to end: Date,
        calendar: Calendar
    ) async throws -> [HealthSnapshot.ActivityRingSummary] {
        var gregorian = Calendar(identifier: .gregorian)
        gregorian.timeZone = calendar.timeZone
        var startComponents = gregorian.dateComponents([.era, .year, .month, .day], from: start)
        startComponents.calendar = gregorian
        var endComponents = gregorian.dateComponents([.era, .year, .month, .day], from: end)
        endComponents.calendar = gregorian
        let predicate = HKQuery.predicate(forActivitySummariesBetweenStart: startComponents, end: endComponents)
        let queryCalendar = gregorian

        do {
            return try await withCheckedThrowingContinuation { continuation in
                let query = HKActivitySummaryQuery(predicate: predicate) { _, summaries, error in
                    if let error {
                        continuation.resume(throwing: error)
                        return
                    }
                    var byDate: [String: HealthSnapshot.ActivityRingSummary] = [:]
                    for summary in summaries ?? [] {
                        let comps = summary.dateComponents(for: queryCalendar)
                        guard let year = comps.year, let month = comps.month, let day = comps.day else { continue }
                        let dateString = String(format: "%04d-%02d-%02d", year, month, day)
                        let activeEnergy = summary.activeEnergyBurned.doubleValue(for: .kilocalorie())
                        let activeEnergyGoal = summary.activeEnergyBurnedGoal.doubleValue(for: .kilocalorie())
                        let exercise = summary.appleExerciseTime.doubleValue(for: .minute())
                        let exerciseGoal = summary.exerciseTimeGoal?.doubleValue(for: .minute()) ?? 0
                        let stand = summary.appleStandHours.doubleValue(for: .count())
                        let standGoal = summary.standHoursGoal?.doubleValue(for: .count()) ?? 0
                        byDate[dateString] = HealthSnapshot.ActivityRingSummary(
                            date: dateString,
                            activeEnergyKcal: Self.finiteNonNegative(activeEnergy),
                            activeEnergyGoalKcal: Self.finiteNonNegative(activeEnergyGoal),
                            exerciseMinutes: Self.finiteNonNegative(exercise),
                            exerciseGoalMinutes: Self.finiteNonNegative(exerciseGoal),
                            standHours: Self.finiteNonNegative(stand),
                            standGoalHours: Self.finiteNonNegative(standGoal)
                        )
                    }
                    let mapped = byDate.values.sorted { $0.date < $1.date }
                    continuation.resume(returning: Array(mapped.suffix(7)))
                }
                storeBox.store.execute(query)
            }
        } catch {
            if Self.shouldRethrow(error) { throw error }
            return []
        }
    }

    private nonisolated static func workoutActivityIdentifier(_ type: HKWorkoutActivityType) -> String {
        switch type {
        case .climbing: return "climbing"
        case .running: return "running"
        case .walking: return "walking"
        case .cycling: return "cycling"
        case .traditionalStrengthTraining: return "traditional_strength_training"
        case .functionalStrengthTraining: return "functional_strength_training"
        case .coreTraining: return "core_training"
        case .yoga: return "yoga"
        case .pilates: return "pilates"
        case .swimming: return "swimming"
        case .hiking: return "hiking"
        case .highIntensityIntervalTraining: return "high_intensity_interval_training"
        case .elliptical: return "elliptical"
        case .rowing: return "rowing"
        case .stairClimbing: return "stair_climbing"
        case .stairs: return "stairs"
        case .stepTraining: return "step_training"
        case .jumpRope: return "jump_rope"
        case .cardioDance, .socialDance: return "dance"
        case .cooldown: return "cooldown"
        case .flexibility: return "flexibility"
        case .mindAndBody: return "mind_and_body"
        case .tennis: return "tennis"
        case .tableTennis: return "table_tennis"
        case .badminton: return "badminton"
        case .pickleball: return "pickleball"
        case .squash: return "squash"
        case .basketball: return "basketball"
        case .soccer: return "soccer"
        case .volleyball: return "volleyball"
        case .baseball: return "baseball"
        case .golf: return "golf"
        case .snowboarding: return "snowboarding"
        case .downhillSkiing, .crossCountrySkiing: return "skiing"
        case .skatingSports: return "skating"
        case .surfingSports: return "surfing"
        case .paddleSports: return "paddle_sports"
        case .martialArts: return "martial_arts"
        case .boxing, .kickboxing: return "boxing"
        case .mixedCardio: return "mixed_cardio"
        case .crossTraining: return "cross_training"
        case .other: return "other"
        default: return "other"
        }
    }
}
