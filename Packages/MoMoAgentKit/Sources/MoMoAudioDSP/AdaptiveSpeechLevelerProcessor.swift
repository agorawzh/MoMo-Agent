import Foundation

/// Noise-floor-aware adaptive speech leveler with soft SNR gating and ceiling protection.
/// Lifts far-field speech (-45..-32 dBFS) toward conversational loudness (-16.5 dBFS) while keeping silent pauses
/// quiet and automatically narrowing boost in noisy environments.
public struct AdaptiveSpeechLevelerProcessor: AudioSignalProcessor, Sendable, Equatable {
    public let identifier = "adaptive_speech_leveler"
    public var latencyFrames: Int { 0 }

    public let targetSpeechRmsDb: Float
    public let maxUpwardGainDb: Float
    public let maxDownwardGainDb: Float
    public let maxNoiseFloorOutputDb: Float
    public let gateSnrKneeLowDb: Float
    public let gateSnrKneeHighDb: Float

    private var sampleRate: Double = 16_000
    private var controlInterval: Int = 32
    private var analysis: AudioSignalAnalysis?
    private var isEffectivelySilent: Bool = false

    // Envelope & tracker states (Double precision for long-stream stability)
    private var noiseFloorDb: Double = -60.0
    private var minTrackedNoiseFloorDb: Double = -75.0
    private var speechPower: Double = 1e-4
    private var gatePower: Double = 1e-6
    private var gateOpen: Double = 0.0
    private var appliedGainDb: Double = 0.0
    private var holdRemainingSec: Double = 0.0
    private var silenceDurationSec: Double = 0.0
    private var turnLockRemainingSec: Double = 0.0
    private var highLevelDurationSec: Double = 0.0
    private var lowSpeechDropDurationSec: Double = 0.0

    // Long-window (~1.8 s = 36 x 50 ms) low-modulation minimum-statistics tracker for noise-floor upward recovery
    private static let minStatSubWindowSec: Double = 0.050
    private static let minStatWindowCount: Int = 36
    private var minStatEnergySum: Double = 0.0
    private var minStatDurationSec: Double = 0.0
    private var minStatHistoryDb: [Double] = Array(repeating: -120.0, count: 36)
    private var minStatWriteIndex: Int = 0
    private var minStatFilledCount: Int = 0

    // Persistent sub-block cadence for bit-exact chunk-size invariance across streaming & full-buffer modes
    private var windowEnergySum: Double = 0.0
    private var windowSampleCount: Int = 0
    private var currentLinearGain: Double = 1.0
    private var linearGainStep: Double = 0.0

    public init(
        targetSpeechRmsDb: Float = -16.5,
        maxUpwardGainDb: Float = 26.0,
        maxDownwardGainDb: Float = -12.0,
        maxNoiseFloorOutputDb: Float = -34.0,
        gateSnrKneeLowDb: Float = 3.0,
        gateSnrKneeHighDb: Float = 9.0
    ) {
        self.targetSpeechRmsDb = targetSpeechRmsDb
        self.maxUpwardGainDb = max(0, maxUpwardGainDb)
        self.maxDownwardGainDb = min(0, maxDownwardGainDb)
        self.maxNoiseFloorOutputDb = maxNoiseFloorOutputDb
        self.gateSnrKneeLowDb = gateSnrKneeLowDb
        self.gateSnrKneeHighDb = max(gateSnrKneeLowDb + 0.5, gateSnrKneeHighDb)
    }

    public init(configuration: SpeechPlaybackPipeline.Configuration) {
        self.init(
            targetSpeechRmsDb: configuration.targetSpeechRmsDb,
            maxUpwardGainDb: configuration.maxUpwardGainDb,
            maxNoiseFloorOutputDb: configuration.maxNoiseFloorOutputDb,
            gateSnrKneeLowDb: configuration.gateSnrKneeLowDb,
            gateSnrKneeHighDb: configuration.gateSnrKneeHighDb
        )
    }

    public mutating func prepare(sampleRate: Double, analysis: AudioSignalAnalysis?) {
        let validRate = (sampleRate.isFinite && sampleRate > 0) ? sampleRate : 16_000
        self.sampleRate = validRate
        self.controlInterval = max(1, Int((validRate * 0.002).rounded()))
        self.analysis = analysis
        reset()
    }

    public mutating func reset() {
        let targetDb = Double(targetSpeechRmsDb)
        let nf = Double(analysis?.noiseFloorDb ?? -60.0)
        self.noiseFloorDb = min(-35.0, max(-75.0, nf))
        if let analysis {
            self.minTrackedNoiseFloorDb = max(-75.0, Double(analysis.noiseFloorDb) - 4.0)
        } else {
            self.minTrackedNoiseFloorDb = -75.0
        }
        self.isEffectivelySilent = analysis?.isEffectivelySilent ?? false

        let initialLevelDb: Double
        if let analysis {
            if Double(analysis.initialSpeechDb) >= self.noiseFloorDb + 4.0 {
                initialLevelDb = Double(analysis.initialSpeechDb)
            } else if Double(analysis.speechLevelDb) >= self.noiseFloorDb + 4.0 {
                initialLevelDb = Double(analysis.speechLevelDb)
            } else {
                initialLevelDb = targetDb
            }
        } else {
            initialLevelDb = targetDb
        }

        self.speechPower = pow(10.0, initialLevelDb / 10.0)
        let hasLeading = (analysis?.hasLeadingSpeech ?? false) && !isEffectivelySilent
        self.gatePower = hasLeading ? self.speechPower : pow(10.0, self.noiseFloorDb / 10.0)

        let ceilingCap = max(0.0, Double(maxNoiseFloorOutputDb) - self.noiseFloorDb)
        let effectiveMax = isEffectivelySilent ? 0.0 : min(Double(maxUpwardGainDb), ceilingCap)
        if hasLeading {
            self.gateOpen = 1.0
            self.appliedGainDb = min(effectiveMax, max(Double(maxDownwardGainDb), targetDb - initialLevelDb))
        } else {
            self.gateOpen = 0.0
            self.appliedGainDb = 0.0
        }

        self.holdRemainingSec = 0.0
        self.silenceDurationSec = 0.0
        self.turnLockRemainingSec = 0.0
        self.highLevelDurationSec = 0.0
        self.lowSpeechDropDurationSec = 0.0
        self.minStatEnergySum = 0.0
        self.minStatDurationSec = 0.0
        self.minStatHistoryDb = Array(repeating: -120.0, count: Self.minStatWindowCount)
        self.minStatWriteIndex = 0
        self.minStatFilledCount = 0
        self.windowEnergySum = 0.0
        self.windowSampleCount = 0
        self.currentLinearGain = pow(10.0, self.appliedGainDb / 20.0)
        self.linearGainStep = 0.0
    }

    public mutating func process(_ samples: UnsafeMutableBufferPointer<Float>) {
        processMultiChannel([samples])
    }

    public mutating func processMultiChannel(_ channels: [UnsafeMutableBufferPointer<Float>]) {
        let frameCount = channels.map(\.count).min() ?? 0
        guard frameCount > 0 else { return }
        let channelCount = channels.count
        let invChannels = 1.0 / Double(channelCount)

        for i in 0..<frameCount {
            var linkedSq = 0.0
            for ch in 0..<channelCount {
                let raw = channels[ch][i]
                let s = raw.isFinite ? Double(raw) : 0.0
                linkedSq += s * s
            }
            linkedSq *= invChannels

            let g = Float(currentLinearGain)
            for ch in 0..<channelCount {
                let raw = channels[ch][i]
                channels[ch][i] = raw.isFinite ? raw * g : 0
            }
            currentLinearGain += linearGainStep

            windowEnergySum += linkedSq
            windowSampleCount += 1
            if windowSampleCount == controlInterval {
                let msq = windowEnergySum / Double(controlInterval)
                let dt = Double(controlInterval) / sampleRate
                updateControl(meanSquare: msq, dt: dt)
                windowEnergySum = 0.0
                windowSampleCount = 0
            }
        }
    }

    private mutating func updateControl(meanSquare: Double, dt: Double) {
        let blockPower = max(meanSquare, 1e-12)
        let blockDb = 10.0 * log10(blockPower)

        // 1. Short-term gate detector (fast onset 6 ms, clean pause release 25 ms).
        let gateTau = blockPower > gatePower ? 0.006 : 0.025
        let gateCoeff = 1.0 - exp(-dt / gateTau)
        gatePower += gateCoeff * (blockPower - gatePower)
        let gateDb = 10.0 * log10(max(gatePower, 1e-12))

        // 2. Real-time asymmetric noise-floor tracker:
        //    - Ignore digital zeros below -85 dBFS.
        //    - Bound downward drift to `minTrackedNoiseFloorDb` (analysis floor - 4 dB when prescanned).
        //    - Drift slowly upward when gate is quiet.
        //    - Maintain a ~1.8 s (36 x 50 ms) low-modulation stationary minimum-statistics fallback so
        //      transitioning from an ultra-quiet segment (-72 dBFS) into steady HVAC/room tone (-55 dBFS)
        //      recovers upward cleanly without deadlocking the soft gate open.
        minStatEnergySum += blockPower * dt
        minStatDurationSec += dt
        if minStatDurationSec >= Self.minStatSubWindowSec {
            let subDb = 10.0 * log10(max(minStatEnergySum / minStatDurationSec, 1e-12))
            minStatHistoryDb[minStatWriteIndex] = subDb
            minStatWriteIndex = (minStatWriteIndex + 1) % Self.minStatWindowCount
            if minStatFilledCount < Self.minStatWindowCount {
                minStatFilledCount += 1
            }
            minStatEnergySum = 0.0
            minStatDurationSec = 0.0
        }

        if blockDb > -85.0 {
            if gateDb < noiseFloorDb {
                let fallCoeff = 1.0 - exp(-dt / 0.35)
                noiseFloorDb += fallCoeff * (gateDb - noiseFloorDb)
            } else if gateOpen < 0.25 && gateDb < noiseFloorDb + 10.0 {
                noiseFloorDb = min(gateDb, noiseFloorDb + 1.2 * dt)
            }
            if minStatFilledCount >= Self.minStatWindowCount {
                var windowMinDb = minStatHistoryDb[0]
                var windowMaxDb = minStatHistoryDb[0]
                for idx in 1..<Self.minStatWindowCount {
                    let v = minStatHistoryDb[idx]
                    if v < windowMinDb { windowMinDb = v }
                    if v > windowMaxDb { windowMaxDb = v }
                }
                let windowSpreadDb = windowMaxDb - windowMinDb
                // Low-modulation stationary background noise over the full 1.8 s window.
                // Clamp upward target at -35 dBFS so transitioning from quiet (-65 dBFS) into loud
                // steady street/subway noise (-30 dBFS) still lifts noiseFloorDb to the -35 dBFS cap
                // instead of deadlocking below -35 dBFS and boosting steady noise toward -15 dBFS.
                let targetFloor = min(-35.0, windowMinDb)
                if windowSpreadDb <= 4.5 && targetFloor > noiseFloorDb + 1.5 && windowMinDb <= -24.0 {
                    let recoverCoeff = 1.0 - exp(-dt / 0.12)
                    noiseFloorDb += recoverCoeff * (targetFloor - noiseFloorDb)
                }
            }
            noiseFloorDb = min(-35.0, max(minTrackedNoiseFloorDb, noiseFloorDb))
        }

        // 3. Smoothstep SNR soft gate over [floor + kneeLow, floor + kneeHigh].
        let snrDb = gateDb - noiseFloorDb
        let kneeLow = Double(gateSnrKneeLowDb)
        let kneeHigh = Double(gateSnrKneeHighDb)
        let norm = min(1.0, max(0.0, (snrDb - kneeLow) / max(0.5, kneeHigh - kneeLow)))
        let rawGate = norm * norm * (3.0 - 2.0 * norm)

        if rawGate >= gateOpen {
            let openCoeff = 1.0 - exp(-dt / 0.005)
            gateOpen += openCoeff * (rawGate - gateOpen)
            if rawGate > 0.5 {
                holdRemainingSec = 0.065
            }
        } else if holdRemainingSec > 0.0 {
            holdRemainingSec = max(0.0, holdRemainingSec - dt)
        } else {
            let closeCoeff = 1.0 - exp(-dt / 0.030)
            gateOpen += closeCoeff * (rawGate - gateOpen)
        }

        // Track pauses >= 120 ms so a new speaker turn locks rapidly to the new speaker's level.
        if gateOpen < 0.25 {
            silenceDurationSec += dt
        } else if gateOpen >= 0.5 {
            if silenceDurationSec >= 0.12 {
                turnLockRemainingSec = max(turnLockRemainingSec, 0.18)
            }
            silenceDurationSec = 0.0
        }

        // 4. Unbiased power-domain speech RMS tracker with <35 ms transient-spike immunity
        //    and >=80 ms >12 dB near-to-far drop detection for rapid far-field turn pickup.
        //    Require instantaneous `blockSnrDb` above the noise gate so post-speech silence tails
        //    during `gatePower` ring-down are never mistaken for a quiet far-field speaker.
        let currentSpeechDb = 10.0 * log10(max(speechPower, 1e-12))
        let blockSnrDb = blockDb - noiseFloorDb
        if gateOpen > 0.55 && snrDb >= kneeHigh * 0.65 && blockSnrDb >= kneeLow {
            let isExtremeSpike = blockDb > currentSpeechDb + 12.0
            if isExtremeSpike {
                highLevelDurationSec += dt
            } else {
                highLevelDurationSec = 0.0
            }

            if blockSnrDb >= kneeHigh * 0.65 && blockDb < currentSpeechDb - 12.0 {
                lowSpeechDropDurationSec += dt
                if lowSpeechDropDurationSec >= 0.080 {
                    turnLockRemainingSec = max(turnLockRemainingSec, 0.20)
                }
            } else {
                lowSpeechDropDurationSec = 0.0
            }

            if !isExtremeSpike || highLevelDurationSec >= 0.035 {
                if turnLockRemainingSec > 0.0 && blockSnrDb >= kneeHigh * 0.65 && blockDb < currentSpeechDb {
                    // Use dB-domain smoothing during rapid near-to-far turn lock so 20–30 dB drops converge in ~100 ms.
                    let dropCoeff = 1.0 - exp(-dt / 0.035)
                    let nextSpeechDb = currentSpeechDb + dropCoeff * (blockDb - currentSpeechDb)
                    speechPower = pow(10.0, nextSpeechDb / 10.0)
                } else {
                    let speechTau: Double
                    if highLevelDurationSec >= 0.035 {
                        speechTau = 0.030
                    } else if turnLockRemainingSec > 0.0 {
                        speechTau = 0.035
                    } else {
                        speechTau = 0.200
                    }
                    let speechCoeff = 1.0 - exp(-dt / speechTau)
                    speechPower += speechCoeff * (blockPower - speechPower)
                }
            }
            turnLockRemainingSec = max(0.0, turnLockRemainingSec - dt)
        } else {
            highLevelDurationSec = 0.0
            lowSpeechDropDurationSec = 0.0
        }

        // 5. Compute noise-ceiling-bounded gain and smooth toward target.
        let updatedSpeechDb = 10.0 * log10(max(speechPower, 1e-12))
        let targetDb = Double(targetSpeechRmsDb)
        let ceilingCap = max(0.0, Double(maxNoiseFloorOutputDb) - noiseFloorDb)
        let effectiveMax = isEffectivelySilent ? 0.0 : min(Double(maxUpwardGainDb), ceilingCap)
        let rawSpeechGainDb = min(effectiveMax, max(Double(maxDownwardGainDb), targetDb - updatedSpeechDb))
        var desiredGainDb = rawSpeechGainDb * gateOpen

        // Fast backoff if sustained loud near-field speech enters while boosted.
        if highLevelDurationSec >= 0.035 {
            let safetyGainDb = max(Double(maxDownwardGainDb), (targetDb + 4.0) - gateDb)
            desiredGainDb = min(desiredGainDb, safetyGainDb)
        }

        let gainTau: Double
        if desiredGainDb < appliedGainDb {
            gainTau = highLevelDurationSec >= 0.035 ? 0.015 : 0.030
        } else {
            gainTau = turnLockRemainingSec > 0.0 ? 0.025 : 0.060
        }
        let gainCoeff = 1.0 - exp(-dt / gainTau)
        appliedGainDb += gainCoeff * (desiredGainDb - appliedGainDb)

        let nextLinearGain = pow(10.0, appliedGainDb / 20.0)
        linearGainStep = (nextLinearGain - currentLinearGain) / Double(controlInterval)
    }
}
