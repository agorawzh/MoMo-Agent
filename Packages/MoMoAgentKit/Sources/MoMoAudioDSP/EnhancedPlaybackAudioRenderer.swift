import AVFoundation
import Accelerate
import Foundation

public enum EnhancedPlaybackAudioRendererError: Error, LocalizedError, Sendable, Equatable {
    case invalidAudioFormat
    case invalidFrameRange
    case unsupportedChannelCount
    case emptyAudio
    case renderFailed

    public var errorDescription: String? {
        switch self {
        case .invalidAudioFormat: return "Unsupported or unreadable playback audio format."
        case .invalidFrameRange: return "Requested playback frame range is out of bounds."
        case .unsupportedChannelCount: return "Unsupported channel count for playback audio rendering."
        case .emptyAudio: return "Audio source contains no playable frames."
        case .renderFailed: return "Failed to render enhanced playback audio."
        }
    }
}

/// Shared decode -> `SpeechPlaybackPipeline` -> encode renderer for Mac and iPhone playback.
/// Never modifies original audio files on disk; supports in-memory WAV rendering, memory-backed M4A/WAV clips,
/// and O(1)-memory streaming CAF rendering for long recordings (> 120 s).
public enum EnhancedPlaybackAudioRenderer {
    private static let streamChunkFrames: AVAudioFrameCount = 8_192
    private static let maxInMemoryWAVFrames: Int64 = 16_000_000
    private static let subrangeContextPaddingSeconds: Double = 2.5

    /// Renders an audio file (or frame slice) through `pipeline` into a 16-bit PCM WAV `Data` buffer.
    public static func renderEnhancedWAV(
        fromFile url: URL,
        startFrame: AVAudioFramePosition? = nil,
        endFrame: AVAudioFramePosition? = nil,
        pipeline: SpeechPlaybackPipeline = .defaultForPlayback(),
        cancellationCheck: () throws -> Void = {}
    ) throws -> Data {
        try cancellationCheck()
        let probeFile = try AVAudioFile(forReading: url, commonFormat: .pcmFormatFloat32, interleaved: false)
        let format = probeFile.processingFormat
        let rawRate = format.sampleRate
        let sourceChannelCount = Int(format.channelCount)
        guard rawRate.isFinite,
              (1...384_000).contains(Int(rawRate.rounded())),
              sourceChannelCount > 0 else {
            throw EnhancedPlaybackAudioRendererError.invalidAudioFormat
        }
        let start = startFrame ?? 0
        let end = endFrame ?? probeFile.length
        guard start >= 0, end > start, end <= probeFile.length else {
            throw EnhancedPlaybackAudioRendererError.invalidFrameRange
        }
        let requestedFrames = end - start
        guard requestedFrames <= maxInMemoryWAVFrames else {
            throw EnhancedPlaybackAudioRendererError.invalidFrameRange
        }

        // Native mono/stereo preserved; >2 channels cleanly downmixed to mono for universal AVAudioPlayer support.
        let outputChannelCount = sourceChannelCount <= 2 ? sourceChannelCount : 1
        let sampleRateU32 = UInt32(Int(rawRate.rounded()))
        let totalFramesCapacity = Int(requestedFrames)
        let pcmByteCapacity = totalFramesCapacity * outputChannelCount * MemoryLayout<Int16>.size
        guard pcmByteCapacity > 0, pcmByteCapacity <= Int(UInt32.max) - 44 else {
            throw EnhancedPlaybackAudioRendererError.renderFailed
        }

        // Pass 1: Fast O(1)-memory prescan (skipped for passthrough).
        let analysis = try prescanAnalysis(
            for: probeFile,
            start: start,
            end: end,
            sampleRate: rawRate,
            pipeline: pipeline,
            cancellationCheck: cancellationCheck
        )

        // Pass 2: Open a fresh AVAudioFile so compressed AAC/M4A decoders always start from clean priming state.
        try cancellationCheck()
        let readFile = try AVAudioFile(forReading: url, commonFormat: .pcmFormatFloat32, interleaved: false)
        readFile.framePosition = start
        guard let pcmBuffer = AVAudioPCMBuffer(pcmFormat: readFile.processingFormat, frameCapacity: streamChunkFrames) else {
            throw EnhancedPlaybackAudioRendererError.renderFailed
        }

        var session = pipeline.makeStreamingSession(
            sampleRate: rawRate,
            channelCount: outputChannelCount,
            analysis: analysis
        )

        var wavData = Data(count: 44 + pcmByteCapacity)
        writeWAVHeader(
            into: &wavData,
            sampleRate: sampleRateU32,
            channelCount: UInt16(outputChannelCount),
            pcmByteCount: UInt32(pcmByteCapacity)
        )

        var writtenFrames = 0
        var scaledScratch = [Float](repeating: 0, count: Int(streamChunkFrames))
        var clippedScratch = [Float](repeating: 0, count: Int(streamChunkFrames))

        try wavData.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress else { throw EnhancedPlaybackAudioRendererError.renderFailed }
            let pcmBase = base.advanced(by: 44).assumingMemoryBound(to: Int16.self)

            while readFile.framePosition < end {
                try cancellationCheck()
                let remaining = end - readFile.framePosition
                let toRead = AVAudioFrameCount(min(Int64(streamChunkFrames), remaining))
                try readFile.read(into: pcmBuffer, frameCount: toRead)
                let readFrames = Int(pcmBuffer.frameLength)
                if readFrames == 0 { break }

                let chunkChannels = try extractChannels(
                    from: pcmBuffer,
                    sourceChannelCount: sourceChannelCount,
                    outputChannelCount: outputChannelCount
                )
                let processed = session.processMultiChannelChunk(chunkChannels)
                writtenFrames = try encodeInt16PCM(
                    channels: processed,
                    into: pcmBase,
                    atFrameOffset: writtenFrames,
                    maxFrames: totalFramesCapacity,
                    scaledScratch: &scaledScratch,
                    clippedScratch: &clippedScratch
                )
            }

            try cancellationCheck()
            let tail = session.flushMultiChannel()
            writtenFrames = try encodeInt16PCM(
                channels: tail,
                into: pcmBase,
                atFrameOffset: writtenFrames,
                maxFrames: totalFramesCapacity,
                scaledScratch: &scaledScratch,
                clippedScratch: &clippedScratch
            )
        }

        guard writtenFrames > 0 else {
            throw EnhancedPlaybackAudioRendererError.emptyAudio
        }
        if writtenFrames < totalFramesCapacity {
            // Compressed AAC/M4A files occasionally yield slightly fewer decoded frames than container length.
            let actualPCMBytes = writtenFrames * outputChannelCount * MemoryLayout<Int16>.size
            wavData.count = 44 + actualPCMBytes
            writeWAVHeader(
                into: &wavData,
                sampleRate: sampleRateU32,
                channelCount: UInt16(outputChannelCount),
                pcmByteCount: UInt32(actualPCMBytes)
            )
        }
        return wavData
    }

    /// Renders in-memory audio data (M4A, AAC, WAV, CAF, MP3, etc.) into an enhanced 16-bit PCM WAV `Data` buffer.
    /// Guarantees zero temporary file leaks even on decode errors or cancellation.
    public static func renderEnhancedWAV(
        fromData data: Data,
        pipeline: SpeechPlaybackPipeline = .defaultForPlayback(),
        cancellationCheck: () throws -> Void = {}
    ) throws -> Data {
        try cancellationCheck()
        guard !data.isEmpty else {
            throw EnhancedPlaybackAudioRendererError.emptyAudio
        }
        let ext = inferFileExtension(from: data)
        let tempURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("MoMoDSP-clip-\(UUID().uuidString).\(ext)")
        try data.write(to: tempURL, options: .atomic)
        defer { try? FileManager.default.removeItem(at: tempURL) }
        return try renderEnhancedWAV(fromFile: tempURL, pipeline: pipeline, cancellationCheck: cancellationCheck)
    }

    /// Renders in-memory audio data off the caller's executor with detached cancellation propagation and builds
    /// an `AVAudioPlayer`, falling back to `rawData` if enhancement is disabled or rendering fails.
    public static func makeEnhancedAudioPlayer(
        fromRawData rawData: Data,
        pipeline: SpeechPlaybackPipeline = .speechClarity(),
        enhancementEnabled: Bool = SpeechPlaybackPipeline.isEnhancementEnabled
    ) async throws -> sending AVAudioPlayer {
        try Task.checkCancellation()
        guard enhancementEnabled, !pipeline.isPassthrough else {
            return try AVAudioPlayer(data: rawData)
        }
        let job = Task.detached(priority: .userInitiated) { () -> Data? in
            guard !Task.isCancelled else { return nil }
            return try? renderEnhancedWAV(
                fromData: rawData,
                pipeline: pipeline,
                cancellationCheck: { try Task.checkCancellation() }
            )
        }
        let enhanced = await withTaskCancellationHandler {
            await job.value
        } onCancel: {
            job.cancel()
        }
        try Task.checkCancellation()
        if let enhanced, let player = try? AVAudioPlayer(data: enhanced, fileTypeHint: AVFileType.wav.rawValue) {
            return player
        }
        return try AVAudioPlayer(data: rawData)
    }

    /// Streams an audio file (or frame slice) through `pipeline` into a Float32 `.caf` file with O(1) memory usage.
    /// Ideal for long recordings (> 120 s). Cleans up partial output on cancellation or error.
    public static func renderEnhancedCAF(
        fromFile url: URL,
        to destinationURL: URL,
        startFrame: AVAudioFramePosition? = nil,
        endFrame: AVAudioFramePosition? = nil,
        pipeline: SpeechPlaybackPipeline = .defaultForPlayback(),
        cancellationCheck: () throws -> Void = {}
    ) throws {
        try cancellationCheck()
        let probeFile = try AVAudioFile(forReading: url, commonFormat: .pcmFormatFloat32, interleaved: false)
        let format = probeFile.processingFormat
        let rawRate = format.sampleRate
        let sourceChannelCount = Int(format.channelCount)
        guard rawRate.isFinite,
              (1...384_000).contains(Int(rawRate.rounded())),
              sourceChannelCount > 0 else {
            throw EnhancedPlaybackAudioRendererError.invalidAudioFormat
        }
        let start = startFrame ?? 0
        let end = endFrame ?? probeFile.length
        guard start >= 0, end > start, end <= probeFile.length else {
            throw EnhancedPlaybackAudioRendererError.invalidFrameRange
        }

        let outputChannelCount = sourceChannelCount <= 2 ? sourceChannelCount : 1
        guard let outputFormat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: rawRate,
            channels: AVAudioChannelCount(outputChannelCount),
            interleaved: false
        ) else {
            throw EnhancedPlaybackAudioRendererError.invalidAudioFormat
        }

        let analysis = try prescanAnalysis(
            for: probeFile,
            start: start,
            end: end,
            sampleRate: rawRate,
            pipeline: pipeline,
            cancellationCheck: cancellationCheck
        )

        var succeeded = false
        defer {
            if !succeeded {
                try? FileManager.default.removeItem(at: destinationURL)
            }
        }

        try cancellationCheck()
        let readFile = try AVAudioFile(forReading: url, commonFormat: .pcmFormatFloat32, interleaved: false)
        readFile.framePosition = start
        // CoreAudio audio files are always interleaved on disk; clear AVLinearPCMIsNonInterleaved
        // while keeping the processing buffer deinterleaved to avoid runtime warnings on stereo CAF output.
        var fileSettings = outputFormat.settings
        fileSettings[AVLinearPCMIsNonInterleaved] = false
        let writeFile = try AVAudioFile(
            forWriting: destinationURL,
            settings: fileSettings,
            commonFormat: .pcmFormatFloat32,
            interleaved: false
        )
        guard let readBuffer = AVAudioPCMBuffer(pcmFormat: readFile.processingFormat, frameCapacity: streamChunkFrames) else {
            throw EnhancedPlaybackAudioRendererError.renderFailed
        }

        var session = pipeline.makeStreamingSession(
            sampleRate: rawRate,
            channelCount: outputChannelCount,
            analysis: analysis
        )

        var writtenFrames = 0
        while readFile.framePosition < end {
            try cancellationCheck()
            let remaining = end - readFile.framePosition
            let toRead = AVAudioFrameCount(min(Int64(streamChunkFrames), remaining))
            try readFile.read(into: readBuffer, frameCount: toRead)
            let readFrames = Int(readBuffer.frameLength)
            if readFrames == 0 { break }

            let chunkChannels = try extractChannels(
                from: readBuffer,
                sourceChannelCount: sourceChannelCount,
                outputChannelCount: outputChannelCount
            )
            let processed = session.processMultiChannelChunk(chunkChannels)
            writtenFrames += try writeFloatChannels(processed, format: outputFormat, to: writeFile)
        }

        try cancellationCheck()
        let tail = session.flushMultiChannel()
        writtenFrames += try writeFloatChannels(tail, format: outputFormat, to: writeFile)

        guard writtenFrames > 0 else {
            throw EnhancedPlaybackAudioRendererError.emptyAudio
        }
        succeeded = true
    }

    // MARK: - Helpers

    /// Runs Pass-1 prescan. For sub-ranges of a longer file, extends noise-floor scanning by ±2.5 s
    /// into surrounding audio so tightly trimmed speech-only utterances keep an accurate room floor
    /// while `speechLevelDb` / `initialSpeechDb` / `hasLeadingSpeech` stay strictly scoped to `[start, end]`.
    private static func prescanAnalysis(
        for file: AVAudioFile,
        start: AVAudioFramePosition,
        end: AVAudioFramePosition,
        sampleRate: Double,
        pipeline: SpeechPlaybackPipeline,
        cancellationCheck: () throws -> Void
    ) throws -> AudioSignalAnalysis? {
        guard !pipeline.isPassthrough else { return nil }
        let padFrames = AVAudioFramePosition((sampleRate * subrangeContextPaddingSeconds).rounded())
        let isSubrange = (start > 0) || (end < file.length)
        let contextStart = isSubrange ? max(0, start - padFrames) : start
        let contextEnd = isSubrange ? min(file.length, end + padFrames) : end
        return try AudioSignalAnalyzer.analyze(
            file: file,
            startFrame: start,
            endFrame: end,
            contextStartFrame: contextStart,
            contextEndFrame: contextEnd,
            highPassCutoffHz: pipeline.analysisHighPassCutoffHz,
            cancellationCheck: cancellationCheck
        )
    }

    private static func extractChannels(
        from buffer: AVAudioPCMBuffer,
        sourceChannelCount: Int,
        outputChannelCount: Int
    ) throws -> [[Float]] {
        guard let floatData = buffer.floatChannelData else {
            throw EnhancedPlaybackAudioRendererError.invalidAudioFormat
        }
        let n = Int(buffer.frameLength)
        guard n > 0 else { return Array(repeating: [], count: outputChannelCount) }

        if sourceChannelCount == outputChannelCount {
            var result: [[Float]] = []
            result.reserveCapacity(outputChannelCount)
            for ch in 0..<outputChannelCount {
                result.append(Array(UnsafeBufferPointer(start: floatData[ch], count: n)))
            }
            return result
        }

        // Downmix >2 channels equally to mono
        var mono = [Float](repeating: 0, count: n)
        let inv = 1.0 / Float(sourceChannelCount)
        for ch in 0..<sourceChannelCount {
            let src = floatData[ch]
            for i in 0..<n {
                let s = src[i]
                if s.isFinite {
                    mono[i] += s * inv
                }
            }
        }
        return [mono]
    }

    private static func writeFloatChannels(
        _ channels: [[Float]],
        format: AVAudioFormat,
        to file: AVAudioFile
    ) throws -> Int {
        let frameCount = channels.map(\.count).min() ?? 0
        guard frameCount > 0 else { return 0 }
        guard let outBuffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frameCount)),
              let dstData = outBuffer.floatChannelData else {
            throw EnhancedPlaybackAudioRendererError.renderFailed
        }
        outBuffer.frameLength = AVAudioFrameCount(frameCount)
        for ch in 0..<channels.count {
            channels[ch].withUnsafeBufferPointer { src in
                guard let srcBase = src.baseAddress else { return }
                dstData[ch].update(from: srcBase, count: frameCount)
            }
        }
        try file.write(from: outBuffer)
        return frameCount
    }

    private static func encodeInt16PCM(
        channels: [[Float]],
        into pcmBase: UnsafeMutablePointer<Int16>,
        atFrameOffset frameOffset: Int,
        maxFrames: Int,
        scaledScratch: inout [Float],
        clippedScratch: inout [Float]
    ) throws -> Int {
        let minChannelCount = channels.map(\.count).min() ?? 0
        guard let first = channels.first, minChannelCount > 0 else { return frameOffset }
        let n = min(minChannelCount, max(0, maxFrames - frameOffset))
        guard n > 0 else { return frameOffset }
        let channelCount = channels.count

        if channelCount == 1 {
            if scaledScratch.count < n { scaledScratch = [Float](repeating: 0, count: n) }
            if clippedScratch.count < n { clippedScratch = [Float](repeating: 0, count: n) }
            let count = vDSP_Length(n)
            var scale: Float = 32767.0
            var low: Float = -32767.0
            var high: Float = 32767.0
            first.withUnsafeBufferPointer { src in
                guard let srcBase = src.baseAddress else { return }
                var energy: Float = 0
                vDSP_svesq(srcBase, 1, &energy, count)
                if energy.isFinite {
                    vDSP_vsmul(srcBase, 1, &scale, &scaledScratch, 1, count)
                    vDSP_vclip(scaledScratch, 1, &low, &high, &clippedScratch, 1, count)
                    vDSP_vfixr16(clippedScratch, 1, pcmBase.advanced(by: frameOffset), 1, count)
                } else {
                    for f in 0..<n {
                        let s = srcBase[f]
                        let clamped = s.isFinite ? max(-1.0, min(1.0, s)) : 0
                        pcmBase[frameOffset + f] = Int16((clamped * 32767.0).rounded()).littleEndian
                    }
                }
            }
        } else {
            for f in 0..<n {
                let dstIdx = (frameOffset + f) * channelCount
                for ch in 0..<channelCount {
                    let s = channels[ch][f]
                    let clamped = s.isFinite ? max(-1.0, min(1.0, s)) : 0
                    pcmBase[dstIdx + ch] = Int16((clamped * 32767.0).rounded()).littleEndian
                }
            }
        }
        return frameOffset + n
    }

    private static func writeWAVHeader(
        into data: inout Data,
        sampleRate: UInt32,
        channelCount: UInt16,
        pcmByteCount: UInt32
    ) {
        data.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress else { return }
            func putASCII(_ s: StaticString, at offset: Int) {
                memcpy(base.advanced(by: offset), s.utf8Start, 4)
            }
            func putU32(_ v: UInt32, at offset: Int) {
                var le = v.littleEndian
                memcpy(base.advanced(by: offset), &le, 4)
            }
            func putU16(_ v: UInt16, at offset: Int) {
                var le = v.littleEndian
                memcpy(base.advanced(by: offset), &le, 2)
            }
            putASCII("RIFF", at: 0)
            putU32(36 &+ pcmByteCount, at: 4)
            putASCII("WAVE", at: 8)
            putASCII("fmt ", at: 12)
            putU32(16, at: 16)
            putU16(1, at: 20)
            putU16(channelCount, at: 22)
            putU32(sampleRate, at: 24)
            putU32(sampleRate &* UInt32(channelCount) &* 2, at: 28)
            putU16(channelCount &* 2, at: 32)
            putU16(16, at: 34)
            putASCII("data", at: 36)
            putU32(pcmByteCount, at: 40)
        }
    }

    private static func inferFileExtension(from data: Data) -> String {
        guard data.count >= 12 else { return "m4a" }
        let bytes = [UInt8](data.prefix(12))
        if bytes[0] == 0x52, bytes[1] == 0x49, bytes[2] == 0x46, bytes[3] == 0x46,
           bytes[8] == 0x57, bytes[9] == 0x41, bytes[10] == 0x56, bytes[11] == 0x45 {
            return "wav"
        }
        if bytes[0] == 0x63, bytes[1] == 0x61, bytes[2] == 0x66, bytes[3] == 0x66 {
            return "caf"
        }
        if bytes[4] == 0x66, bytes[5] == 0x74, bytes[6] == 0x79, bytes[7] == 0x70 {
            return "m4a"
        }
        if bytes[0] == 0x49, bytes[1] == 0x44, bytes[2] == 0x33 {
            return "mp3"
        }
        if bytes[0] == 0xFF, (bytes[1] & 0xE0) == 0xE0 {
            return "mp3"
        }
        if bytes[0] == 0x46, bytes[1] == 0x4F, bytes[2] == 0x52, bytes[3] == 0x4D {
            return "aiff"
        }
        if bytes[0] == 0x66, bytes[1] == 0x4C, bytes[2] == 0x61, bytes[3] == 0x43 {
            return "flac"
        }
        return "m4a"
    }
}
