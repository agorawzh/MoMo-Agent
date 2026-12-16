import Foundation

/// 2nd-order Butterworth high-pass biquad filter (default 90 Hz).
/// Removes DC offset, wrist/sleeve friction, desk thumps, and wind rumble prior to envelope detection.
public struct HighPassFilterProcessor: AudioSignalProcessor, Sendable, Equatable {
    private struct BiquadState: Sendable, Equatable {
        var z1: Double = 0
        var z2: Double = 0
    }

    public let identifier = "high_pass_filter"
    public var latencyFrames: Int { 0 }
    public let cutoffHz: Double

    private var sampleRate: Double = 16_000
    private var b0: Double = 1
    private var b1: Double = 0
    private var b2: Double = 0
    private var a1: Double = 0
    private var a2: Double = 0
    private var channelStates: [BiquadState] = [BiquadState()]

    public init(cutoffHz: Double = 90.0) {
        self.cutoffHz = cutoffHz
    }

    public mutating func prepare(sampleRate: Double, analysis: AudioSignalAnalysis?) {
        let validRate = (sampleRate.isFinite && sampleRate > 0) ? sampleRate : 16_000
        self.sampleRate = validRate
        let clampedCutoff = min(max(cutoffHz, 10.0), validRate * 0.45)
        let w0 = 2.0 * Double.pi * clampedCutoff / validRate
        let cosW0 = cos(w0)
        let sinW0 = sin(w0)
        let alpha = sinW0 / Double(2.0).squareRoot() // Butterworth Q = 1 / sqrt(2)
        let a0 = 1.0 + alpha
        b0 = ((1.0 + cosW0) * 0.5) / a0
        b1 = -(1.0 + cosW0) / a0
        b2 = b0
        a1 = (-2.0 * cosW0) / a0
        a2 = (1.0 - alpha) / a0
        reset()
    }

    public mutating func reset() {
        channelStates = [BiquadState()]
    }

    public mutating func process(_ samples: UnsafeMutableBufferPointer<Float>) {
        processSingleChannel(samples, channelIndex: 0)
    }

    public mutating func processMultiChannel(_ channels: [UnsafeMutableBufferPointer<Float>]) {
        let frameCount = channels.map(\.count).min() ?? 0
        guard frameCount > 0 else { return }
        if channelStates.count < channels.count {
            channelStates.append(contentsOf: repeatElement(BiquadState(), count: channels.count - channelStates.count))
        }
        for (index, buffer) in channels.enumerated() {
            if buffer.count == frameCount {
                processSingleChannel(buffer, channelIndex: index)
            } else {
                let slice = UnsafeMutableBufferPointer(rebasing: buffer.prefix(frameCount))
                processSingleChannel(slice, channelIndex: index)
            }
        }
    }

    /// Filters a single channel using Direct Form II Transposed in Double precision for 48 kHz+ numerical stability.
    internal mutating func processSingleChannel(_ samples: UnsafeMutableBufferPointer<Float>, channelIndex: Int) {
        guard !samples.isEmpty else { return }
        if channelStates.count <= channelIndex {
            channelStates.append(contentsOf: repeatElement(BiquadState(), count: channelIndex - channelStates.count + 1))
        }
        var z1 = channelStates[channelIndex].z1
        var z2 = channelStates[channelIndex].z2
        let b0 = self.b0
        let b1 = self.b1
        let b2 = self.b2
        let a1 = self.a1
        let a2 = self.a2

        for i in 0..<samples.count {
            let raw = samples[i]
            // Clamp extreme finite inputs to [-64, 64] so biquad state and Float(y) can never overflow to ±Inf.
            let x = raw.isFinite ? min(64.0, max(-64.0, Double(raw))) : 0.0
            let y = b0 * x + z1
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            let out = Float(y)
            samples[i] = out.isFinite ? out : 0.0
        }
        channelStates[channelIndex] = BiquadState(z1: z1, z2: z2)
    }
}
