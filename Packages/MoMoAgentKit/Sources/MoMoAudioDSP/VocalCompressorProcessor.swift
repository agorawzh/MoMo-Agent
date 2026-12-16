import Foundation

/// Syllable-rate feed-forward vocal dynamics compressor (default -18 dBFS threshold, 3.5:1 ratio, 6 dB soft knee,
/// 6 ms attack, 110 ms release) with noise-floor-gated vocal makeup so normal -16.5 dBFS speech stays transparent
/// while near-field peaks are smoothly tamed.
public struct VocalCompressorProcessor: AudioSignalProcessor, Sendable, Equatable {
    public let identifier = "vocal_compressor"
    public var latencyFrames: Int { 0 }

    public let thresholdDb: Float
    public let ratio: Float
    public let kneeWidthDb: Float
    public let attackMs: Double
    public let releaseMs: Double
    public let makeupGainDb: Float

    private var sampleRate: Double = 16_000
    private var controlInterval: Int = 8
    private var analysis: AudioSignalAnalysis?
    private var isEffectivelySilent: Bool = false
    private var makeupLowDb: Double = -34.0
    private var makeupHighDb: Double = -22.0

    private var rmsPower: Double = 1e-12
    private var gainReductionDb: Double = 0.0
    private var activeMakeupDb: Double = 0.0
    private var windowEnergySum: Double = 0.0
    private var windowSampleCount: Int = 0
    private var currentLinearGain: Double = 1.0
    private var linearGainStep: Double = 0.0

    public init(
        thresholdDb: Float = -18.0,
        ratio: Float = 3.5,
        kneeWidthDb: Float = 6.0,
        attackMs: Double = 6.0,
        releaseMs: Double = 110.0,
        makeupGainDb: Float = 2.8
    ) {
        self.thresholdDb = thresholdDb
        self.ratio = max(1.0, ratio)
        self.kneeWidthDb = max(0.0, kneeWidthDb)
        self.attackMs = max(0.5, attackMs)
        self.releaseMs = max(5.0, releaseMs)
        self.makeupGainDb = max(0.0, makeupGainDb)
    }

    public init(configuration: SpeechPlaybackPipeline.Configuration) {
        self.init(
            thresholdDb: configuration.compressorThresholdDb,
            ratio: configuration.compressorRatio,
            kneeWidthDb: configuration.compressorKneeWidthDb,
            attackMs: configuration.compressorAttackMs,
            releaseMs: configuration.compressorReleaseMs,
            makeupGainDb: configuration.compressorMakeupGainDb
        )
    }

    public mutating func prepare(sampleRate: Double, analysis: AudioSignalAnalysis?) {
        let validRate = (sampleRate.isFinite && sampleRate > 0) ? sampleRate : 16_000
        self.sampleRate = validRate
        self.controlInterval = max(1, Int((validRate * 0.0005).rounded()))
        self.analysis = analysis
        reset()
    }

    public mutating func reset() {
        let nf = Double(analysis?.noiseFloorDb ?? -60.0)
        isEffectivelySilent = analysis?.isEffectivelySilent ?? false
        makeupLowDb = max(-34.0, nf + 6.0)
        makeupHighDb = max(makeupLowDb + 6.0, Double(thresholdDb) - 4.0)

        let hasLeading = (analysis?.hasLeadingSpeech ?? false) && !isEffectivelySilent
        if hasLeading {
            let seedDb = Double(thresholdDb) + 1.5
            rmsPower = pow(10.0, seedDb / 10.0)
            let initialGr = staticGainReductionDb(inputDb: seedDb)
            gainReductionDb = initialGr
            activeMakeupDb = gatedMakeupDb(levelDb: seedDb)
        } else {
            rmsPower = 1e-12
            gainReductionDb = 0.0
            activeMakeupDb = 0.0
        }

        windowEnergySum = 0.0
        windowSampleCount = 0
        currentLinearGain = pow(10.0, (activeMakeupDb - gainReductionDb) / 20.0)
        linearGainStep = 0.0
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
        let rmsCoeff = 1.0 - exp(-dt / 0.015)
        rmsPower += rmsCoeff * (max(meanSquare, 1e-12) - rmsPower)
        let levelDb = 10.0 * log10(max(rmsPower, 1e-12))

        let attackCoeff = 1.0 - exp(-dt / (attackMs / 1000.0))
        let releaseCoeff = 1.0 - exp(-dt / (releaseMs / 1000.0))

        let targetGr = staticGainReductionDb(inputDb: levelDb)
        let grCoeff = targetGr > gainReductionDb ? attackCoeff : releaseCoeff
        gainReductionDb += grCoeff * (targetGr - gainReductionDb)

        let targetMakeup = gatedMakeupDb(levelDb: levelDb)
        let muCoeff = targetMakeup > activeMakeupDb ? attackCoeff : releaseCoeff
        activeMakeupDb += muCoeff * (targetMakeup - activeMakeupDb)

        let nextLinearGain = pow(10.0, (activeMakeupDb - gainReductionDb) / 20.0)
        linearGainStep = (nextLinearGain - currentLinearGain) / Double(controlInterval)
    }

    private func staticGainReductionDb(inputDb: Double) -> Double {
        let thresh = Double(thresholdDb)
        let slope = 1.0 - 1.0 / Double(ratio)
        let knee = Double(kneeWidthDb)
        let halfKnee = knee * 0.5
        let over = inputDb - thresh
        if knee > 0.0 {
            if over <= -halfKnee {
                return 0.0
            } else if over < halfKnee {
                let x = over + halfKnee
                return slope * (x * x) / (2.0 * knee)
            } else {
                return slope * over
            }
        } else {
            return over > 0.0 ? slope * over : 0.0
        }
    }

    private func gatedMakeupDb(levelDb: Double) -> Double {
        guard makeupGainDb > 0.0, !isEffectivelySilent else { return 0.0 }
        let t = min(1.0, max(0.0, (levelDb - makeupLowDb) / max(1.0, makeupHighDb - makeupLowDb)))
        return Double(makeupGainDb) * (t * t * (3.0 - 2.0 * t))
    }
}
