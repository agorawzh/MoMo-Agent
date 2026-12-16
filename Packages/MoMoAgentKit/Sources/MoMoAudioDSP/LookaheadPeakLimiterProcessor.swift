import Foundation

/// Zero-overshoot lookahead brickwall peak limiter (default -1.0 dBFS ceiling, 4 ms lookahead) with NaN/Inf guard.
/// Uses an O(1) circular monotonic deque + moving-average attack smoother so output never clips while remaining
/// click-free. Exposes `latencyFrames` so `SpeechPlaybackPipeline` aligns output frames 1:1 with zero time shift.
public struct LookaheadPeakLimiterProcessor: AudioSignalProcessor, Sendable, Equatable {
    private struct DequeEntry: Sendable, Equatable {
        var index: Int64
        var value: Double
    }

    public let identifier = "lookahead_peak_limiter"
    public var latencyFrames: Int { lookaheadFrames }

    public let ceilingDb: Float
    public let lookaheadMs: Double
    public let releaseMs: Double

    private var sampleRate: Double = 16_000
    private var lookaheadFrames: Int = 64
    private var ceilingLinear: Double = 0.8912509381337456
    private var releaseCoeff: Double = 0.99875

    // Per-channel circular delay lines (lazily sized to channel count)
    private var delayLines: [[Float]] = []
    private var delayWriteIndex: Int = 0

    // O(1) circular monotonic deque tracking sliding minimum required gain over (lookaheadFrames + 1)
    private var dequeBuffer: [DequeEntry] = []
    private var dequeHead: Int = 0
    private var dequeCount: Int = 0
    private var sampleIndex: Int64 = 0
    private var releasedGain: Double = 1.0

    // Moving average of width `lookaheadFrames` gives smooth linear attack ramp guaranteed <= required gain at peak
    private var maBuffer: [Double] = []
    private var maIndex: Int = 0
    private var maSum: Double = 0.0
    private var maStepsSinceRecompute: Int = 0

    public init(
        ceilingDb: Float = -1.0,
        lookaheadMs: Double = 4.0,
        releaseMs: Double = 50.0
    ) {
        self.ceilingDb = min(-0.1, ceilingDb)
        self.lookaheadMs = max(0.5, lookaheadMs)
        self.releaseMs = max(5.0, releaseMs)
    }

    public init(configuration: SpeechPlaybackPipeline.Configuration) {
        self.init(
            ceilingDb: configuration.limiterCeilingDb,
            lookaheadMs: configuration.limiterLookaheadMs
        )
    }

    public mutating func prepare(sampleRate: Double, analysis: AudioSignalAnalysis?) {
        let validRate = (sampleRate.isFinite && sampleRate > 0) ? sampleRate : 16_000
        self.sampleRate = validRate
        self.lookaheadFrames = max(1, Int((validRate * lookaheadMs / 1000.0).rounded()))
        self.ceilingLinear = pow(10.0, Double(ceilingDb) / 20.0)
        self.releaseCoeff = exp(-1.0 / (validRate * (releaseMs / 1000.0)))
        reset()
    }

    public mutating func reset() {
        let L = max(1, lookaheadFrames)
        delayLines = [[Float](repeating: 0, count: L)]
        delayWriteIndex = 0
        dequeBuffer = [DequeEntry](repeating: DequeEntry(index: 0, value: 1.0), count: L + 2)
        dequeHead = 0
        dequeCount = 0
        sampleIndex = 0
        releasedGain = 1.0
        maBuffer = [Double](repeating: 1.0, count: L)
        maIndex = 0
        maSum = Double(L)
        maStepsSinceRecompute = 0
    }

    public mutating func process(_ samples: UnsafeMutableBufferPointer<Float>) {
        processMultiChannel([samples])
    }

    public mutating func processMultiChannel(_ channels: [UnsafeMutableBufferPointer<Float>]) {
        let frameCount = channels.map(\.count).min() ?? 0
        guard frameCount > 0 else { return }
        let channelCount = channels.count
        let L = max(1, lookaheadFrames)

        if delayLines.isEmpty || delayLines[0].count != L {
            reset()
        }
        if delayLines.count < channelCount {
            for _ in delayLines.count..<channelCount {
                delayLines.append([Float](repeating: 0, count: L))
            }
        }

        let dequeCap = dequeBuffer.count
        let windowSpan = Int64(L + 1)
        let invL = 1.0 / Double(L)
        let ceilLin = ceilingLinear
        let ceilFloat = Float(ceilLin)
        let rel = releaseCoeff

        for i in 0..<frameCount {
            var linkedPeak = 0.0
            for ch in 0..<channelCount {
                let raw = channels[ch][i]
                let clean: Float = raw.isFinite ? raw : 0
                let a = abs(Double(clean))
                if a > linkedPeak { linkedPeak = a }
            }

            let requiredGain = linkedPeak > ceilLin ? (ceilLin / linkedPeak) : 1.0
            if requiredGain < releasedGain {
                releasedGain = requiredGain
            } else {
                releasedGain = 1.0 - rel * (1.0 - releasedGain)
            }

            // Pop entries from back >= releasedGain to maintain increasing order (front is minimum)
            while dequeCount > 0 {
                let backIdx = (dequeHead + dequeCount - 1) % dequeCap
                if dequeBuffer[backIdx].value >= releasedGain {
                    dequeCount -= 1
                } else {
                    break
                }
            }
            let pushIdx = (dequeHead + dequeCount) % dequeCap
            dequeBuffer[pushIdx] = DequeEntry(index: sampleIndex, value: releasedGain)
            dequeCount += 1

            // Evict expired entries outside [sampleIndex - L, sampleIndex]
            let expireBefore = sampleIndex - windowSpan
            while dequeCount > 0 && dequeBuffer[dequeHead].index <= expireBefore {
                dequeHead = (dequeHead + 1) % dequeCap
                dequeCount -= 1
            }

            let minWindowGain = dequeBuffer[dequeHead].value
            maSum += minWindowGain - maBuffer[maIndex]
            maBuffer[maIndex] = minWindowGain
            maIndex += 1
            if maIndex == L { maIndex = 0 }

            maStepsSinceRecompute += 1
            if maStepsSinceRecompute >= 16_384 {
                var fresh = 0.0
                for k in 0..<L { fresh += maBuffer[k] }
                maSum = fresh
                maStepsSinceRecompute = 0
            }

            let gain = Float(min(1.0, max(0.0, maSum * invL)))

            // Swap delayed samples out and push current clean samples in
            for ch in 0..<channelCount {
                let raw = channels[ch][i]
                let clean: Float = raw.isFinite ? raw : 0
                let delayed = delayLines[ch][delayWriteIndex]
                delayLines[ch][delayWriteIndex] = clean
                var out = delayed * gain
                if !out.isFinite {
                    out = 0
                } else if out > ceilFloat {
                    out = ceilFloat
                } else if out < -ceilFloat {
                    out = -ceilFloat
                }
                channels[ch][i] = out
            }

            delayWriteIndex += 1
            if delayWriteIndex == L { delayWriteIndex = 0 }
            sampleIndex += 1
        }
    }
}
