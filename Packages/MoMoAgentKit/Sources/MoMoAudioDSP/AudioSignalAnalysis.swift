import AVFoundation
import Accelerate
import Foundation

/// Macro-level acoustic summary computed by a fast frame-level prescan (< 1 ms for 60 s of 16 kHz audio).
/// Seeds the speech leveler's noise floor and initial gain so 1–3 s clips start at target loudness with zero fade-in.
public struct AudioSignalAnalysis: Sendable, Equatable {
    /// Estimated background noise floor in dBFS (frame RMS P15 with short-clip P05 guard, clamped to `[-75, -35]`).
    public let noiseFloorDb: Float
    /// Active speech level estimate in dBFS (frame RMS P90).
    public let speechLevelDb: Float
    /// Active speech RMS in dBFS over the initial 250 ms window (falls back to `noiseFloorDb` if leading audio is silent).
    public let initialSpeechDb: Float
    /// Absolute sample peak in dBFS across the scanned audio.
    public let peakDb: Float
    /// Whether active speech is already present in the first ~40 ms so initial gain can start engaged without boosting silence.
    public let hasLeadingSpeech: Bool

    public init(
        noiseFloorDb: Float,
        speechLevelDb: Float,
        initialSpeechDb: Float,
        peakDb: Float,
        hasLeadingSpeech: Bool = false
    ) {
        self.noiseFloorDb = noiseFloorDb
        self.speechLevelDb = speechLevelDb
        self.initialSpeechDb = initialSpeechDb
        self.peakDb = peakDb
        self.hasLeadingSpeech = hasLeadingSpeech
    }

    /// Estimated speech-to-noise ratio in dB (`max(0, speechLevelDb - noiseFloorDb)`).
    public var estimatedSnrDb: Float {
        max(0, speechLevelDb - noiseFloorDb)
    }

    /// True when the clip contains only quiet background noise or digital silence.
    public var isEffectivelySilent: Bool {
        estimatedSnrDb < 4.0 && speechLevelDb < -46.0
    }
}

/// Fast single-pass frame-level signal analyzer using Accelerate/vDSP.
public enum AudioSignalAnalyzer {
    private static let frameDurationSeconds: Double = 0.020
    private static let initialWindowSeconds: Double = 0.250
    private static let leadingWindowSeconds: Double = 0.040
    private static let minNoiseFloorDb: Float = -75.0
    private static let maxNoiseFloorDb: Float = -35.0
    private static let activeFrameMarginDb: Float = 4.0

    public static func analyze(
        samples: [Float],
        sampleRate: Double,
        highPassCutoffHz: Double? = 90.0
    ) -> AudioSignalAnalysis {
        guard !samples.isEmpty, sampleRate.isFinite, sampleRate > 0 else {
            return AudioSignalAnalysis(
                noiseFloorDb: -60.0,
                speechLevelDb: -120.0,
                initialSpeechDb: -60.0,
                peakDb: -120.0,
                hasLeadingSpeech: false
            )
        }
        var accumulator = FrameAccumulator(sampleRate: sampleRate, channelCount: 1, highPassCutoffHz: highPassCutoffHz)
        let chunkSize = 8_192
        samples.withUnsafeBufferPointer { buf in
            guard let base = buf.baseAddress else { return }
            var offset = 0
            while offset < buf.count {
                let count = min(chunkSize, buf.count - offset)
                accumulator.consume(channels: [UnsafeBufferPointer(start: base.advanced(by: offset), count: count)])
                offset += count
            }
        }
        return accumulator.finalize()
    }

    public static func analyze(
        channels: [[Float]],
        sampleRate: Double,
        highPassCutoffHz: Double? = 90.0
    ) -> AudioSignalAnalysis {
        guard let first = channels.first, !first.isEmpty, sampleRate.isFinite, sampleRate > 0 else {
            return AudioSignalAnalysis(
                noiseFloorDb: -60.0,
                speechLevelDb: -120.0,
                initialSpeechDb: -60.0,
                peakDb: -120.0,
                hasLeadingSpeech: false
            )
        }
        let frameCount = channels.map(\.count).min() ?? 0
        guard frameCount > 0 else {
            return AudioSignalAnalysis(
                noiseFloorDb: -60.0,
                speechLevelDb: -120.0,
                initialSpeechDb: -60.0,
                peakDb: -120.0,
                hasLeadingSpeech: false
            )
        }
        var accumulator = FrameAccumulator(
            sampleRate: sampleRate,
            channelCount: channels.count,
            highPassCutoffHz: highPassCutoffHz
        )
        let chunkSize = 8_192
        var offset = 0
        while offset < frameCount {
            let count = min(chunkSize, frameCount - offset)
            accumulator.consumeSlices(channels: channels, offset: offset, count: count)
            offset += count
        }
        return accumulator.finalize()
    }

    /// Streams an audio file range in O(1) memory to compute `AudioSignalAnalysis`.
    /// When `contextStartFrame`/`contextEndFrame` expand beyond `[startFrame, endFrame]`,
    /// background noise floor is estimated across the wider context window while `speechLevelDb`,
    /// `initialSpeechDb`, `peakDb`, and `hasLeadingSpeech` strictly measure `[startFrame, endFrame]`.
    public static func analyze(
        file: AVAudioFile,
        startFrame: AVAudioFramePosition,
        endFrame: AVAudioFramePosition,
        contextStartFrame: AVAudioFramePosition? = nil,
        contextEndFrame: AVAudioFramePosition? = nil,
        highPassCutoffHz: Double? = 90.0,
        cancellationCheck: () throws -> Void = {}
    ) throws -> AudioSignalAnalysis {
        let format = file.processingFormat
        let sampleRate = format.sampleRate
        let channelCount = Int(format.channelCount)
        let fileLength = file.length
        let clampedStart = max(0, min(startFrame, fileLength))
        let clampedEnd = max(clampedStart, min(endFrame, fileLength))
        guard sampleRate.isFinite, sampleRate > 0, channelCount > 0, clampedEnd > clampedStart else {
            return AudioSignalAnalysis(
                noiseFloorDb: -60.0,
                speechLevelDb: -120.0,
                initialSpeechDb: -60.0,
                peakDb: -120.0,
                hasLeadingSpeech: false
            )
        }
        let scanStart = max(0, min(contextStartFrame ?? clampedStart, clampedStart))
        let scanEnd = min(fileLength, max(contextEndFrame ?? clampedEnd, clampedEnd))
        let hasExtendedContext = (scanStart < clampedStart) || (scanEnd > clampedEnd)

        let chunkCapacity: AVAudioFrameCount = 8_192
        guard let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: chunkCapacity) else {
            throw EnhancedPlaybackAudioRendererError.renderFailed
        }
        var targetAccumulator = FrameAccumulator(
            sampleRate: sampleRate,
            channelCount: channelCount,
            highPassCutoffHz: highPassCutoffHz
        )
        var contextAccumulator: FrameAccumulator? = hasExtendedContext
            ? FrameAccumulator(sampleRate: sampleRate, channelCount: channelCount, highPassCutoffHz: highPassCutoffHz)
            : nil

        file.framePosition = scanStart
        while file.framePosition < scanEnd {
            try cancellationCheck()
            let chunkStart = file.framePosition
            let remaining = scanEnd - chunkStart
            let toRead = AVAudioFrameCount(min(Int64(chunkCapacity), remaining))
            try file.read(into: buffer, frameCount: toRead)
            let readFrames = Int(buffer.frameLength)
            if readFrames == 0 { break }
            guard let floatData = buffer.floatChannelData else {
                throw EnhancedPlaybackAudioRendererError.invalidAudioFormat
            }
            if contextAccumulator != nil {
                var fullPtrs: [UnsafeBufferPointer<Float>] = []
                fullPtrs.reserveCapacity(channelCount)
                for ch in 0..<channelCount {
                    fullPtrs.append(UnsafeBufferPointer(start: floatData[ch], count: readFrames))
                }
                contextAccumulator?.consume(channels: fullPtrs)
            }
            let chunkEnd = chunkStart + AVAudioFramePosition(readFrames)
            let overlapStart = max(chunkStart, clampedStart)
            let overlapEnd = min(chunkEnd, clampedEnd)
            if overlapEnd > overlapStart {
                let offset = Int(overlapStart - chunkStart)
                let count = Int(overlapEnd - overlapStart)
                var targetPtrs: [UnsafeBufferPointer<Float>] = []
                targetPtrs.reserveCapacity(channelCount)
                for ch in 0..<channelCount {
                    targetPtrs.append(UnsafeBufferPointer(start: floatData[ch].advanced(by: offset), count: count))
                }
                targetAccumulator.consume(channels: targetPtrs)
            }
        }
        let contextFloorDb = contextAccumulator?.estimateNoiseFloorDb()
        return targetAccumulator.finalize(contextNoiseFloorDb: contextFloorDb)
    }

    private struct FrameAccumulator {
        private let sampleRate: Double
        private let channelCount: Int
        private let frameLength: Int
        private var hpf: HighPassFilterProcessor?
        private var frameDb: [Float] = []
        private var pendingEnergy: Double = 0
        private var pendingCount: Int = 0
        private var maxAbsPeak: Float = 0
        private var scratch: [Float] = []

        init(sampleRate: Double, channelCount: Int, highPassCutoffHz: Double?) {
            self.sampleRate = sampleRate
            self.channelCount = max(1, channelCount)
            self.frameLength = max(1, Int((sampleRate * frameDurationSeconds).rounded()))
            if let cutoff = highPassCutoffHz, cutoff > 0 {
                var filter = HighPassFilterProcessor(cutoffHz: cutoff)
                filter.prepare(sampleRate: sampleRate, analysis: nil)
                self.hpf = filter
            }
        }

        mutating func consumeSlices(channels: [[Float]], offset: Int, count: Int) {
            if channels.count == 1 {
                channels[0].withUnsafeBufferPointer { full in
                    let slice = UnsafeBufferPointer(start: full.baseAddress?.advanced(by: offset), count: count)
                    consume(channels: [slice])
                }
                return
            }
            // Copy small chunks (<= 8,192 frames) into temporary buffers only when analyzing multi-channel arrays.
            let copies = channels.map { Array($0[offset..<(offset + count)]) }
            var ptrs: [UnsafeBufferPointer<Float>] = []
            ptrs.reserveCapacity(copies.count)
            func recurse(_ index: Int) {
                if index == copies.count {
                    consume(channels: ptrs)
                    return
                }
                copies[index].withUnsafeBufferPointer { buf in
                    ptrs.append(buf)
                    recurse(index + 1)
                }
            }
            recurse(0)
        }

        mutating func consume(channels: [UnsafeBufferPointer<Float>]) {
            let frameCount = channels.map(\.count).min() ?? 0
            guard frameCount > 0 else { return }
            let activeChannels = channels.count

            // 1. Update raw peak across all channels via vDSP (with non-finite fallback).
            for ch in 0..<activeChannels {
                guard let base = channels[ch].baseAddress else { continue }
                var chunkPeak: Float = 0
                vDSP_maxmgv(base, 1, &chunkPeak, vDSP_Length(frameCount))
                if chunkPeak.isFinite {
                    if chunkPeak > maxAbsPeak { maxAbsPeak = chunkPeak }
                } else {
                    for i in 0..<frameCount {
                        let v = abs(base[i])
                        if v.isFinite && v > maxAbsPeak { maxAbsPeak = v }
                    }
                }
            }

            // 2. Optionally high-pass filter into scratch for rumble-immune level statistics.
            if hpf != nil {
                if scratch.count < frameCount * activeChannels {
                    scratch = [Float](repeating: 0, count: frameCount * activeChannels)
                }
                for ch in 0..<activeChannels {
                    guard let base = channels[ch].baseAddress else { continue }
                    let dstOffset = ch * frameCount
                    scratch.withUnsafeMutableBufferPointer { dst in
                        guard let dstBase = dst.baseAddress else { return }
                        dstBase.advanced(by: dstOffset).update(from: base, count: frameCount)
                        let sub = UnsafeMutableBufferPointer(start: dstBase.advanced(by: dstOffset), count: frameCount)
                        hpf?.processSingleChannel(sub, channelIndex: ch)
                    }
                }
                scratch.withUnsafeBufferPointer { buf in
                    guard let base = buf.baseAddress else { return }
                    var filteredPtrs: [UnsafeBufferPointer<Float>] = []
                    filteredPtrs.reserveCapacity(activeChannels)
                    for ch in 0..<activeChannels {
                        filteredPtrs.append(UnsafeBufferPointer(start: base.advanced(by: ch * frameCount), count: frameCount))
                    }
                    accumulateFrames(channels: filteredPtrs, frameCount: frameCount)
                }
            } else {
                accumulateFrames(channels: channels, frameCount: frameCount)
            }
        }

        private mutating func accumulateFrames(channels: [UnsafeBufferPointer<Float>], frameCount: Int) {
            let chCount = channels.count
            var idx = 0
            while idx < frameCount {
                let needed = frameLength - pendingCount
                let take = min(needed, frameCount - idx)
                var energySum = 0.0
                for ch in 0..<chCount {
                    guard let base = channels[ch].baseAddress else { continue }
                    var chEnergy: Float = 0
                    vDSP_svesq(base.advanced(by: idx), 1, &chEnergy, vDSP_Length(take))
                    if chEnergy.isFinite {
                        energySum += Double(chEnergy)
                    } else {
                        for k in 0..<take {
                            let s = base[idx + k]
                            if s.isFinite { energySum += Double(s) * Double(s) }
                        }
                    }
                }
                pendingEnergy += energySum / Double(chCount)
                pendingCount += take
                idx += take
                if pendingCount == frameLength {
                    let msq = pendingEnergy / Double(frameLength)
                    frameDb.append(Float(10.0 * log10(max(msq, 1e-12))))
                    pendingEnergy = 0
                    pendingCount = 0
                }
            }
        }

        private static func noiseFloorFromFrames(_ frames: [Float]) -> Float {
            // Exclude digital-zero frames (<= -85 dBFS, e.g. Bluetooth HFP dropouts or AAC priming)
            // so >=5% zero-fill never collapses the floor to -75 dBFS and breaks the -34 dBFS noise ceiling.
            // Fall back to all frames only when the entire clip is pure digital silence.
            let audible = frames.filter { $0 > -85.0 }
            let pool = audible.isEmpty ? frames : audible
            let sorted = pool.sorted()
            let count = sorted.count
            let p05 = sorted[min(count - 1, Int(Double(count - 1) * 0.05))]
            let p15 = sorted[min(count - 1, Int(Double(count - 1) * 0.15))]
            let p25 = sorted[min(count - 1, Int(Double(count - 1) * 0.25))]
            // Use exact P15 whenever a flat background floor is present (stationary noise or recordings with pauses);
            // fall back to P05 on tightly trimmed 1–3 s speech-only clips where P15 lands inside active speech.
            let hasFlatNoiseFloor = (p15 - p05) <= 2.0 && (p25 - p05) <= 3.5
            let rawFloor = hasFlatNoiseFloor ? p15 : p05
            return min(maxNoiseFloorDb, max(minNoiseFloorDb, rawFloor))
        }

        mutating func estimateNoiseFloorDb() -> Float? {
            flushPendingFrameIfNeeded()
            guard !frameDb.isEmpty else { return nil }
            return Self.noiseFloorFromFrames(frameDb)
        }

        private mutating func flushPendingFrameIfNeeded() {
            if pendingCount > 0 && (frameDb.isEmpty || pendingCount >= frameLength / 2) {
                let msq = pendingEnergy / Double(pendingCount)
                frameDb.append(Float(10.0 * log10(max(msq, 1e-12))))
                pendingEnergy = 0
                pendingCount = 0
            }
        }

        mutating func finalize(contextNoiseFloorDb: Float? = nil) -> AudioSignalAnalysis {
            flushPendingFrameIfNeeded()
            let peakDb = maxAbsPeak > 1e-6 ? Float(20.0 * log10(Double(maxAbsPeak))) : -120.0
            guard !frameDb.isEmpty else {
                return AudioSignalAnalysis(
                    noiseFloorDb: -60.0,
                    speechLevelDb: -120.0,
                    initialSpeechDb: -60.0,
                    peakDb: peakDb,
                    hasLeadingSpeech: false
                )
            }

            let sorted = frameDb.sorted()
            let count = sorted.count
            let p90 = sorted[min(count - 1, Int(Double(count - 1) * 0.90))]

            let targetFloorDb = Self.noiseFloorFromFrames(frameDb)
            let noiseFloorDb: Float
            if let contextNoiseFloorDb {
                noiseFloorDb = min(targetFloorDb, min(maxNoiseFloorDb, max(minNoiseFloorDb, contextNoiseFloorDb)))
            } else {
                noiseFloorDb = targetFloorDb
            }

            let initialFrameCount = max(1, Int((initialWindowSeconds / frameDurationSeconds).rounded()))
            let initialSlice = frameDb.prefix(initialFrameCount)
            let activeInitial = initialSlice.filter { $0 >= noiseFloorDb + activeFrameMarginDb }
            let initialSpeechDb: Float
            if !activeInitial.isEmpty {
                let meanPower = activeInitial.reduce(0.0) { $0 + pow(10.0, Double($1) / 10.0) } / Double(activeInitial.count)
                initialSpeechDb = Float(10.0 * log10(max(meanPower, 1e-12)))
            } else {
                initialSpeechDb = noiseFloorDb
            }

            let leadingFrameCount = max(1, Int((leadingWindowSeconds / frameDurationSeconds).rounded()))
            let hasLeadingSpeech = frameDb.prefix(leadingFrameCount).contains { $0 >= noiseFloorDb + activeFrameMarginDb }

            return AudioSignalAnalysis(
                noiseFloorDb: noiseFloorDb,
                speechLevelDb: p90,
                initialSpeechDb: initialSpeechDb,
                peakDb: peakDb,
                hasLeadingSpeech: hasLeadingSpeech
            )
        }
    }
}
