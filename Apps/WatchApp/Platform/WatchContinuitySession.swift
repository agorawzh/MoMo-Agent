import Foundation
import HealthKit
import os

@MainActor
protocol WatchContinuityManaging: AnyObject {
    var isActive: Bool { get }
    var onUpdate: (@MainActor () -> Void)? { get set }
    func ensureActive() async
    func stop() async
}

/// Maintains a lightweight watchOS HealthKit workout session (`.mindAndBody`, `.indoor`)
/// alongside continuous recording so watchOS keeps the app process alive during phone calls
/// and system audio interruptions, allowing `AVAudioSession.interruptionNotification (.ended)`
/// to automatically resume capture.
/// Intentionally omits `HKLiveWorkoutBuilder` / `HKLiveWorkoutDataSource` so Watch avoids
/// continuous live heart-rate collection wakeups and never writes workouts to Fitness history.
@MainActor
final class WatchContinuitySession: NSObject, WatchContinuityManaging {
    private let healthStore = HKHealthStore()
    private let logger = Logger(subsystem: "com.momoagent.ios.watchkitapp", category: "Continuity")
    private var session: HKWorkoutSession?
    private var authorizationRequested = false
    private var starting = false
    private var desiredActive = false

    private(set) var isActive = false
    var onUpdate: (@MainActor () -> Void)?

    func ensureActive() async {
        guard HKHealthStore.isHealthDataAvailable() else { return }
        desiredActive = true
        if isActive || starting { return }
        if let existing = session, existing.state == .running || existing.state == .prepared {
            isActive = true
            onUpdate?()
            return
        }
        starting = true
        defer { starting = false }

        if !authorizationRequested {
            let shareTypes: Set<HKSampleType> = [HKObjectType.workoutType()]
            do {
                try await healthStore.requestAuthorization(toShare: shareTypes, read: [])
                authorizationRequested = true
            } catch {
                logger.warning("HealthKit authorization failed (continuing audio-only): \(error.localizedDescription, privacy: .public)")
                return
            }
            guard desiredActive else { return }
        }

        let configuration = HKWorkoutConfiguration()
        configuration.activityType = .mindAndBody
        configuration.locationType = .indoor

        do {
            let workoutSession = try HKWorkoutSession(healthStore: healthStore, configuration: configuration)
            workoutSession.delegate = self
            self.session = workoutSession

            workoutSession.prepare()
            workoutSession.startActivity(with: Date())
            if self.session === workoutSession {
                isActive = true
                onUpdate?()
                logger.info("Watch continuity workout session started (indoor keep-alive)")
            }
        } catch {
            logger.warning("Continuity workout session unavailable (continuing audio-only): \(error.localizedDescription, privacy: .public)")
            let failedSession = self.session
            self.session = nil
            isActive = false
            failedSession?.end()
            onUpdate?()
        }
    }

    func stop() async {
        desiredActive = false
        let activeSession = session
        session = nil
        let hadState = isActive
        isActive = false
        if hadState { onUpdate?() }

        guard let activeSession else { return }
        if activeSession.state != .ended, activeSession.state != .stopped {
            activeSession.end()
        }
        logger.info("Watch continuity workout session stopped")
    }

    private func handleStateChange(_ workoutSession: HKWorkoutSession, to state: HKWorkoutSessionState) {
        guard self.session === workoutSession else { return }
        switch state {
        case .running:
            if !isActive {
                isActive = true
                onUpdate?()
            }
        case .ended, .stopped:
            self.session = nil
            isActive = false
            onUpdate?()
            logger.info("Watch continuity workout session ended externally")
        default:
            break
        }
    }

    private func handleFailure(_ workoutSession: HKWorkoutSession, error: Error) {
        logger.warning("Watch continuity workout session failed: \(error.localizedDescription, privacy: .public)")
        guard self.session === workoutSession else { return }
        self.session = nil
        isActive = false
        onUpdate?()
    }
}

extension WatchContinuitySession: HKWorkoutSessionDelegate {
    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession,
                                    didChangeTo toState: HKWorkoutSessionState,
                                    from fromState: HKWorkoutSessionState,
                                    date: Date) {
        Task { @MainActor [weak self] in
            self?.handleStateChange(workoutSession, to: toState)
        }
    }

    nonisolated func workoutSession(_ workoutSession: HKWorkoutSession, didFailWithError error: Error) {
        Task { @MainActor [weak self] in
            self?.handleFailure(workoutSession, error: error)
        }
    }
}
