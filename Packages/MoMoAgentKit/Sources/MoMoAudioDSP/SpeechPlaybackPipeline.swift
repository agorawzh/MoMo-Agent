import Foundation

/// Composable playback speech-enhancement pipeline (Hugging Face style: explicit `Configuration`,
/// ordered pluggable `stages`, `Sendable` streaming session with exact zero-latency alignment).
public struct SpeechPlaybackPipeline: Sendable {
    public static let environmentOverrideKey = "MOMO_PLAYBACK_ENHANCEMENT"
    public static let userDefaultsOverrideKey = "momo.playback.enhancement.enabled"

    public struct Configuration: Sendable, Equatable {
        /// Stage 1: 2nd-order Butterworth high-pass cutoff (Hz) removing sleeve rub, desk thumps, and DC.
        public var highPassCutoffHz: Double
        /// Stage 2: Target active speech RMS loudness in dBFS (~ -16 LUFS broadcast speech).
        public var targetSpeechRmsDb: Float
        /// Stage 2: Maximum upward boost in dB for quiet far-field speakers.
        public var maxUpwardGainDb: Float
        /// Stage 2: Maximum allowed background noise floor output in dBFS (auto-narrows gain in noisy rooms).
        public var maxNoiseFloorOutputDb: Float
        /// Stage 2: Lower SNR knee in dB above noise floor where soft gate begins opening.
        public var gateSnrKneeLowDb: Float
        /// Stage 2: Upper SNR knee in dB above noise floor where soft gate is fully open.
        public var gateSnrKneeHighDb: Float
        /// Stage 3: Syllable-rate vocal compressor threshold in dBFS.
        public var compressorThresholdDb: Float
        /// Stage 3: Vocal compressor ratio (e.g. 3.5 -> 3.5:1).
        public var compressorRatio: Float
        /// Stage 3: Soft knee width in dB.
        public var compressorKneeWidthDb: Float
        /// Stage 3: Compressor attack time constant in milliseconds.
        public var compressorAttackMs: Double
        /// Stage 3: Compressor release time constant in milliseconds.
        public var compressorReleaseMs: Double
        /// Stage 3: Noise-floor-gated vocal makeup gain in dB compensating nominal compression at target speech level.
        public var compressorMakeupGainDb: Float
        /// Stage 4: Lookahead brickwall peak limiter ceiling in dBFS.
        public var limiterCeilingDb: Float
        /// Stage 4: Lookahead window in milliseconds (latency-compensated to zero net offset).
        public var limiterLookaheadMs: Double

        public init(
            highPassCutoffHz: Double = 90.0,
            targetSpeechRmsDb: Float = -16.5,
            maxUpwardGainDb: Float = 26.0,
            maxNoiseFloorOutputDb: Float = -34.0,
            gateSnrKneeLowDb: Float = 3.0,
            gateSnrKneeHighDb: Float = 9.0,
            compressorThresholdDb: Float = -18.0,
            compressorRatio: Float = 3.5,
            compressorKneeWidthDb: Float = 6.0,
            compressorAttackMs: Double = 6.0,
            compressorReleaseMs: Double = 110.0,
            compressorMakeupGainDb: Float = 2.8,
            limiterCeilingDb: Float = -1.0,
            limiterLookaheadMs: Double = 4.0
        ) {
            self.highPassCutoffHz = highPassCutoffHz
            self.targetSpeechRmsDb = targetSpeechRmsDb
            self.maxUpwardGainDb = maxUpwardGainDb
            self.maxNoiseFloorOutputDb = maxNoiseFloorOutputDb
            self.gateSnrKneeLowDb = gateSnrKneeLowDb
            self.gateSnrKneeHighDb = gateSnrKneeHighDb
            self.compressorThresholdDb = compressorThresholdDb
            self.compressorRatio = compressorRatio
            self.compressorKneeWidthDb = compressorKneeWidthDb
            self.compressorAttackMs = compressorAttackMs
            self.compressorReleaseMs = compressorReleaseMs
            self.compressorMakeupGainDb = compressorMakeupGainDb
            self.limiterCeilingDb = limiterCeilingDb
            self.limiterLookaheadMs = limiterLookaheadMs
        }

        public static let speechClarity = Configuration()
    }

    /// Stateful latency-compensated streaming session supporting arbitrary chunk sizes and exact flush.
    public struct StreamingSession: Sendable {
        private var stages: [any AudioSignalProcessor]
        private let channelCount: Int
        public let totalLatencyFrames: Int
        private var primingToDiscard: Int
        private var flushed: Bool = false

        internal init(stages: [any AudioSignalProcessor], channelCount: Int) {
            self.stages = stages
            self.channelCount = max(1, channelCount)
            let latency = stages.reduce(0) { $0 + max(0, $1.latencyFrames) }
            self.totalLatencyFrames = latency
            self.primingToDiscard = latency
        }

        public var isPassthrough: Bool { stages.isEmpty }

        /// Processes a mono chunk and returns time-aligned output frames (may be shorter during initial lookahead priming).
        public mutating func processChunk(_ input: [Float]) -> [Float] {
            guard !input.isEmpty else { return [] }
            if stages.isEmpty { return input }
            let out = processMultiChannelChunk([input])
            return out.first ?? []
        }

        /// Processes non-interleaved multi-channel chunks and returns latency-aligned output frames.
        public mutating func processMultiChannelChunk(_ input: [[Float]]) -> [[Float]] {
            let frameCount = input.map(\.count).min() ?? 0
            guard !input.isEmpty, frameCount > 0 else {
                return Array(repeating: [], count: max(1, input.count))
            }
            var work = input.map { $0.count == frameCount ? $0 : Array($0.prefix(frameCount)) }
            if stages.isEmpty { return work }
            runStages(&work, fromStage: 0)
            return discardPriming(&work)
        }

        /// Flushes lookahead delay lines at end-of-stream so total output frames equal total input frames 1:1.
        public mutating func flush() -> [Float] {
            if stages.isEmpty || flushed { return [] }
            let out = flushMultiChannel()
            return out.first ?? []
        }

        /// Flushes multi-channel lookahead delay lines at end-of-stream with exact 1:1 total frame preservation.
        public mutating func flushMultiChannel() -> [[Float]] {
            if stages.isEmpty || flushed {
                flushed = true
                return Array(repeating: [], count: channelCount)
            }
            flushed = true
            guard totalLatencyFrames > 0 else {
                return Array(repeating: [], count: channelCount)
            }
            var emitted = Array(repeating: [Float](), count: channelCount)
            for idx in 0..<stages.count {
                let stageLatency = max(0, stages[idx].latencyFrames)
                guard stageLatency > 0 else { continue }
                var zeros = Array(repeating: [Float](repeating: 0, count: stageLatency), count: channelCount)
                runStages(&zeros, fromStage: idx)
                let aligned = discardPriming(&zeros)
                for ch in 0..<channelCount {
                    emitted[ch].append(contentsOf: aligned[ch])
                }
            }
            return emitted
        }

        private mutating func runStages(_ buffers: inout [[Float]], fromStage startIndex: Int) {
            for stageIndex in startIndex..<stages.count {
                if buffers.count == 1 {
                    buffers[0].withUnsafeMutableBufferPointer { buf in
                        stages[stageIndex].process(buf)
                    }
                } else {
                    withMutableChannelBuffers(&buffers) { ptrs in
                        stages[stageIndex].processMultiChannel(ptrs)
                    }
                }
            }
        }

        private mutating func discardPriming(_ buffers: inout [[Float]]) -> [[Float]] {
            let count = buffers.map(\.count).min() ?? 0
            guard primingToDiscard > 0 else { return buffers }
            if count <= primingToDiscard {
                primingToDiscard -= count
                return Array(repeating: [], count: buffers.count)
            }
            let drop = primingToDiscard
            primingToDiscard = 0
            return buffers.map { Array($0.dropFirst(drop)) }
        }
    }

    public var stages: [any AudioSignalProcessor]

    public init(stages: [any AudioSignalProcessor]) {
        self.stages = stages
    }

    public var isPassthrough: Bool { stages.isEmpty }

    /// Default 4-stage speech clarity preset: HPF -> Adaptive Speech Leveler -> Vocal Compressor -> Lookahead Limiter.
    public static func speechClarity(_ config: Configuration = .speechClarity) -> Self {
        Self(stages: [
            HighPassFilterProcessor(cutoffHz: config.highPassCutoffHz),
            AdaptiveSpeechLevelerProcessor(configuration: config),
            VocalCompressorProcessor(configuration: config),
            LookaheadPeakLimiterProcessor(configuration: config),
        ])
    }

    /// Strict bit-identical passthrough preset for A/B comparison and internal override mode.
    public static var passthrough: Self {
        Self(stages: [])
    }

    /// Internal development / A/B override switch (not exposed in UI). Enabled silently by default.
    public static var isEnhancementEnabled: Bool {
        isEnhancementEnabled(environment: ProcessInfo.processInfo.environment, defaults: .standard)
    }

    /// Testable internal override check: environment variable `MOMO_PLAYBACK_ENHANCEMENT` takes precedence over
    /// `UserDefaults` key `momo.playback.enhancement.enabled`; defaults to `true`.
    public static func isEnhancementEnabled(
        environment: [String: String],
        defaults: UserDefaults
    ) -> Bool {
        if let rawEnv = environment[environmentOverrideKey] {
            if let parsed = parseBooleanFlag(rawEnv) {
                return parsed
            }
        }
        if let rawDefault = defaults.object(forKey: userDefaultsOverrideKey) {
            if let boolVal = rawDefault as? Bool {
                return boolVal
            }
            if let intVal = rawDefault as? Int {
                return intVal != 0
            }
            if let strVal = rawDefault as? String, let parsed = parseBooleanFlag(strVal) {
                return parsed
            }
        }
        return true
    }

    /// Returns `.speechClarity()` when playback enhancement is active, or `.passthrough` when internally disabled.
    public static func defaultForPlayback() -> Self {
        isEnhancementEnabled ? .speechClarity() : .passthrough
    }

    /// High-pass cutoff frequency if the pipeline includes a `HighPassFilterProcessor` (used to align prescan analysis).
    public var analysisHighPassCutoffHz: Double? {
        for stage in stages {
            if let hpf = stage as? HighPassFilterProcessor {
                return hpf.cutoffHz
            }
        }
        return nil
    }

    /// Creates a latency-compensated streaming session ready to process arbitrary chunks followed by `flush()`.
    public func makeStreamingSession(
        sampleRate: Double,
        channelCount: Int = 1,
        analysis: AudioSignalAnalysis? = nil
    ) -> StreamingSession {
        var prepared = stages
        for idx in 0..<prepared.count {
            prepared[idx].prepare(sampleRate: sampleRate, analysis: analysis)
        }
        return StreamingSession(stages: prepared, channelCount: channelCount)
    }

    /// Processes a mono Float32 buffer in place with automatic prescan and exact zero-latency alignment.
    public mutating func processBuffer(
        _ samples: inout [Float],
        sampleRate: Double,
        analysis: AudioSignalAnalysis? = nil
    ) {
        guard !samples.isEmpty, !stages.isEmpty else { return }
        let resolvedAnalysis = analysis ?? AudioSignalAnalyzer.analyze(
            samples: samples,
            sampleRate: sampleRate,
            highPassCutoffHz: analysisHighPassCutoffHz
        )
        var session = makeStreamingSession(sampleRate: sampleRate, channelCount: 1, analysis: resolvedAnalysis)
        var output = session.processChunk(samples)
        let tail = session.flush()
        if !tail.isEmpty {
            output.append(contentsOf: tail)
        }
        samples = output
    }

    /// Processes non-interleaved multi-channel Float32 buffers in place with linked dynamics and zero-latency alignment.
    public mutating func processMultiChannelBuffer(
        _ channels: inout [[Float]],
        sampleRate: Double,
        analysis: AudioSignalAnalysis? = nil
    ) {
        let frameCount = channels.map(\.count).min() ?? 0
        guard !channels.isEmpty, frameCount > 0, !stages.isEmpty else { return }
        let resolvedAnalysis = analysis ?? AudioSignalAnalyzer.analyze(
            channels: channels,
            sampleRate: sampleRate,
            highPassCutoffHz: analysisHighPassCutoffHz
        )
        var session = makeStreamingSession(
            sampleRate: sampleRate,
            channelCount: channels.count,
            analysis: resolvedAnalysis
        )
        var output = session.processMultiChannelChunk(channels)
        let tail = session.flushMultiChannel()
        for ch in 0..<channels.count {
            if !tail[ch].isEmpty {
                output[ch].append(contentsOf: tail[ch])
            }
        }
        channels = output
    }

    private static func parseBooleanFlag(_ raw: String) -> Bool? {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "off", "0", "false", "no", "disabled":
            return false
        case "on", "1", "true", "yes", "enabled":
            return true
        default:
            return nil
        }
    }
}

/// Safely borrows non-overlapping mutable buffer pointers for all channels in a `[[Float]]` array without CoW copies.
internal func withMutableChannelBuffers<R>(
    _ channels: inout [[Float]],
    body: ([UnsafeMutableBufferPointer<Float>]) throws -> R
) rethrows -> R {
    let count = channels.count
    if count == 1 {
        return try channels[0].withUnsafeMutableBufferPointer { b0 in
            try body([b0])
        }
    }
    if count == 2 {
        var c0 = channels[0]
        var c1 = channels[1]
        channels = []
        defer { channels = [c0, c1] }
        return try c0.withUnsafeMutableBufferPointer { b0 in
            try c1.withUnsafeMutableBufferPointer { b1 in
                try body([b0, b1])
            }
        }
    }

    var remaining = channels
    channels = []
    var restored = Array(repeating: [Float](), count: count)
    var pointers: [UnsafeMutableBufferPointer<Float>] = []
    pointers.reserveCapacity(count)

    func borrow(index: Int) throws -> R {
        if index == count {
            return try body(pointers)
        }
        var current = remaining[index]
        remaining[index] = []
        defer { restored[index] = current }
        return try current.withUnsafeMutableBufferPointer { buf in
            pointers.append(buf)
            defer { pointers.removeLast() }
            return try borrow(index: index + 1)
        }
    }

    defer { channels = restored }
    return try borrow(index: 0)
}
