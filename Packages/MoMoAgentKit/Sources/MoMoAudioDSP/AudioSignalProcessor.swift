import Foundation

/// Single pluggable DSP stage in the playback speech-enhancement pipeline.
/// Stages are value-oriented, `Sendable`, and support both streaming chunk processing and full-buffer execution.
public protocol AudioSignalProcessor: Sendable {
    /// Stable stage identifier for diagnostics and pipeline composition.
    var identifier: String { get }
    /// Processing delay introduced by this stage in sample frames (0 for zero-latency stages, >0 for lookahead stages).
    var latencyFrames: Int { get }
    /// Initializes filter coefficients and envelope state for the target sample rate and optional prescan analysis.
    mutating func prepare(sampleRate: Double, analysis: AudioSignalAnalysis?)
    /// Processes mono Float32 PCM samples in place.
    mutating func process(_ samples: UnsafeMutableBufferPointer<Float>)
    /// Processes multi-channel non-interleaved Float32 PCM samples in place with channel-linked dynamics where applicable.
    mutating func processMultiChannel(_ channels: [UnsafeMutableBufferPointer<Float>])
    /// Resets internal filter memory and envelope state while keeping configuration intact.
    mutating func reset()
}

public extension AudioSignalProcessor {
    mutating func processMultiChannel(_ channels: [UnsafeMutableBufferPointer<Float>]) {
        guard !channels.isEmpty else { return }
        if channels.count == 1 {
            process(channels[0])
            return
        }
        for channel in channels {
            process(channel)
        }
    }
}
