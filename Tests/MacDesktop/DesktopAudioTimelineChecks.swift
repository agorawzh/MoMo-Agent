import AVFoundation
import Foundation
import MoMoAgentClient

@main
enum DesktopAudioTimelineChecks {
    private static func makeChunk(
        id: String,
        seq: Int,
        recordedAt: Double,
        duration: Double = 60.0,
        exists: Bool = true,
        path: String? = "/tmp/fake.m4a"
    ) throws -> SourceAudioChunkItem {
        let obj: [String: Any?] = [
            "chunk_id": id,
            "chunk_seq": seq,
            "recorded_at": recordedAt,
            "duration_sec": duration,
            "end_at": recordedAt + duration,
            "codec": "aac",
            "byte_size": 120_000,
            "exists": exists,
            "path": path,
            "vad_status": "speech",
            "transcription_status": "done",
        ]
        let data = try JSONSerialization.data(withJSONObject: obj.compactMapValues { $0 })
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(SourceAudioChunkItem.self, from: data)
    }

    private static func writeSineWav(to url: URL, durationSec: Double = 1.5, sampleRate: Int = 16_000) throws {
        let frameCount = Int(Double(sampleRate) * durationSec)
        var pcm = Data(capacity: frameCount * 2)
        for i in 0..<frameCount {
            let sample = Int16(sin(Double(i) * 2.0 * .pi * 440.0 / Double(sampleRate)) * 8_000)
            var le = sample.littleEndian
            withUnsafeBytes(of: &le) { pcm.append(contentsOf: $0) }
        }
        var wav = Data()
        func appendASCII(_ s: String) { wav.append(contentsOf: s.utf8) }
        func appendU32(_ v: UInt32) { var le = v.littleEndian; withUnsafeBytes(of: &le) { wav.append(contentsOf: $0) } }
        func appendU16(_ v: UInt16) { var le = v.littleEndian; withUnsafeBytes(of: &le) { wav.append(contentsOf: $0) } }

        let dataSize = UInt32(pcm.count)
        appendASCII("RIFF")
        appendU32(36 + dataSize)
        appendASCII("WAVE")
        appendASCII("fmt ")
        appendU32(16)
        appendU16(1)
        appendU16(1)
        appendU32(UInt32(sampleRate))
        appendU32(UInt32(sampleRate * 2))
        appendU16(2)
        appendU16(16)
        appendASCII("data")
        appendU32(dataSize)
        wav.append(pcm)
        try wav.write(to: url)
    }

    @MainActor
    private static func waitUntilPlaying(_ player: DesktopRecordingAudioPlayer, timeoutMs: Int = 2_000) async throws {
        let deadline = ContinuousClock.now.advanced(by: .milliseconds(timeoutMs))
        while !player.isPlaying && player.error == nil && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(5))
        }
    }

    @MainActor
    static func main() async throws {
        // 1. Contiguous chunks & cross-chunk sentence range mapping
        let c0 = try makeChunk(id: "c0", seq: 0, recordedAt: 1_000)
        let c1 = try makeChunk(id: "c1", seq: 1, recordedAt: 1_060)
        let cGap = try makeChunk(id: "c2", seq: 2, recordedAt: 2_000) // After a 15-min pause
        let missing = try makeChunk(id: "c_missing", seq: 3, recordedAt: 3_000, exists: false)

        let full = DesktopAudioTimeline(chunks: [cGap, c0, c1, missing])
        precondition(full.segments.map(\.chunk.chunkId) == ["c0", "c1", "c2"])
        precondition(abs(full.totalDurationSec - 180.0) < 0.001)

        // Single-chunk sentence [1012.0, 1018.5] -> [12.0, 18.5]
        let r1 = full.spanOffsetRange(startWallClock: 1_012.0, endWallClock: 1_018.5)!
        precondition(abs(r1.startOffset - 12.0) < 0.001)
        precondition(abs((r1.endOffset ?? 0) - 18.5) < 0.001)

        // Cross-chunk sentence [1058.0, 1064.0] across c0 -> c1 -> [58.0, 64.0]
        let rCross = full.spanOffsetRange(startWallClock: 1_058.0, endWallClock: 1_064.0)!
        precondition(abs(rCross.startOffset - 58.0) < 0.001)
        precondition(abs((rCross.endOffset ?? 0) - 64.0) < 0.001)

        // Sentence ending right before a pause gap [1116.0, 1120.0] clamps at 120.0 (never jumps to 2000s!)
        let rBeforeGap = full.spanOffsetRange(startWallClock: 1_116.0, endWallClock: 1_120.0)!
        precondition(abs(rBeforeGap.startOffset - 116.0) < 0.001)
        precondition(abs((rBeforeGap.endOffset ?? 0) - 120.0) < 0.001)

        // Missing/unrecorded interval [1500, 1505] or [3010, 3015] must NOT match a later/earlier chunk
        precondition(!full.canPlay(startWallClock: 1_500.0, endWallClock: 1_505.0))
        precondition(!full.canPlay(startWallClock: 3_010.0, endWallClock: 3_015.0))

        // Wall-clock recovery across gap: offset 130s -> 10s into cGap (2000 + 10 = 2010)
        precondition(abs((full.wallClock(forOffset: 130.0) ?? 0) - 2_010.0) < 0.001)

        // 2. Window scoping excludes distant chunks and never falls back to wrong-hour audio
        let winScoped = DesktopAudioTimeline(chunks: [c0, c1, cGap], windowStart: 2_005, windowEnd: 2_045)
        precondition(winScoped.segments.map(\.chunk.chunkId) == ["c2"])
        precondition(winScoped.totalDurationSec == 40)
        precondition(winScoped.chunkPosition(forOffset: 0).withinChunk == 5)
        precondition(winScoped.wallClock(forOffset: 40) == 2_045)
        precondition(!winScoped.canPlay(startWallClock: 2_046, endWallClock: 2_050))
        let shortSpan = winScoped.spanOffsetRange(startWallClock: 2_010, endWallClock: 2_010.05)!
        precondition(abs((shortSpan.endOffset ?? 0) - 5.05) < 0.001)
        let emptyWin = DesktopAudioTimeline(chunks: [c0, c1], windowStart: 5_000, windowEnd: 5_060)
        precondition(emptyWin.isEmpty)

        // natural_groups reports the last known start as endAt for legacy spans.
        for starts in [[1_030.0], [1_010.0, 1_030.0]] {
            let legacy = starts.map { DesktopAudioSpanInterval(id: String($0), startWallClock: $0, endWallClock: nil) }
            let window = ContextSourceWindow(id: "legacy", sourceId: "session", sourceRevision: "1",
                recordedAt: starts.first, endAt: starts.last, offset: 0, end: 10, totalCharacters: 10, summary: nil, preview: nil)
            let bounds = DesktopAudioTimeline.windowBounds(window, spans: legacy, chunks: [c0, c1], nextWindowStart: nil)
            precondition(bounds.start == starts.first && bounds.end == 1_060)
            let timeline = DesktopAudioTimeline(chunks: [c0, c1], windowStart: bounds.start, windowEnd: bounds.end)
            precondition(timeline.canPlay(startWallClock: 1_030))
            let capped = DesktopAudioTimeline.windowBounds(window, spans: legacy, chunks: [c0], nextWindowStart: 1_040)
            precondition(capped.end == 1_040)
            let absent = DesktopAudioTimeline.windowBounds(window, spans: legacy, chunks: [c1], nextWindowStart: nil)
            precondition(absent.end == 1_030)
        }

        // 3. Binary search activeSpanID tracking
        let spans = [
            DesktopAudioSpanInterval(id: "s1", startWallClock: 1_005, endWallClock: 1_010),
            DesktopAudioSpanInterval(id: "s2", startWallClock: 1_015, endWallClock: 1_022),
            DesktopAudioSpanInterval(id: "s3", startWallClock: 2_002, endWallClock: 2_009),
        ]
        precondition(full.activeSpanID(atWallClock: 1_007.5, spans: spans) == "s1")
        precondition(full.activeSpanID(atWallClock: 1_012.5, spans: spans) == nil)
        precondition(full.activeSpanID(atWallClock: 2_005.0, spans: spans) == "s3")

        // 4. DesktopRecordingAudioPlayer toggleSpan state transitions (play -> pause -> resume -> switch)
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent("momo-audio-check-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }
        let wavURL = tmpDir.appendingPathComponent("chunk0.wav")
        try writeSineWav(to: wavURL, durationSec: 2.0)

        let liveChunk = try makeChunk(id: "live0", seq: 0, recordedAt: 10_000, duration: 2.0, exists: true, path: wavURL.path)
        let player = DesktopRecordingAudioPlayer()
        player.load(sourceID: "lib/sess", chunks: [liveChunk], spans: [
            DesktopAudioSpanInterval(id: "spA", startWallClock: 10_000.2, endWallClock: 10_000.9),
            DesktopAudioSpanInterval(id: "spB", startWallClock: 10_001.1, endWallClock: 10_001.8),
        ])
        precondition(player.hasAudio && player.chunksRevision == 1)
        precondition(player.canPlaySpan(startWallClock: 10_000.2, endWallClock: 10_000.9))
        precondition(!player.canPlaySpan(startWallClock: 20_000.0, endWallClock: 20_001.0))

        player.seek(toOffset: 0.4)
        player.togglePlayPause()
        try await waitUntilPlaying(player)
        precondition(player.isPlaying && player.activeSpanID == "spA")
        player.toggleSpan(id: "spA", startWallClock: 10_000.2, endWallClock: 10_000.9)
        let pausedAt = player.currentTimeSec
        precondition(!player.isPlaying && player.activeSpanID == "spA" && pausedAt >= 0.39)
        player.toggleSpan(id: "spA", startWallClock: 10_000.2, endWallClock: 10_000.9)
        precondition(player.isPlaying && abs(player.currentTimeSec - pausedAt) < 0.05)
        player.stop()

        player.toggleSpan(id: "spA", startWallClock: 10_000.2, endWallClock: 10_000.9)
        precondition(player.activeSpanID == "spA")
        try await waitUntilPlaying(player)
        if player.error == nil {
            precondition(player.isPlaying)
            // Clicking same active span pauses while keeping activeSpanID
            player.toggleSpan(id: "spA", startWallClock: 10_000.2, endWallClock: 10_000.9)
            precondition(!player.isPlaying && player.activeSpanID == "spA")
            // Clicking a second span switches immediately to spB (cache hit -> 0 ms synchronous!)
            player.toggleSpan(id: "spB", startWallClock: 10_001.1, endWallClock: 10_001.8)
            precondition(player.isPlaying && player.activeSpanID == "spB")
        }
        if player.isPlaying {
            try await Task.sleep(for: .milliseconds(850))
            precondition(!player.isPlaying)
            precondition(abs(player.currentTimeSec - 1.8) < 0.001)

            player.load(sourceID: "trimmed", chunks: [liveChunk], windowStart: 10_000.5, windowEnd: 10_000.8)
            player.togglePlayPause()
            try await waitUntilPlaying(player)
            try await Task.sleep(for: .milliseconds(450))
            precondition(!player.isPlaying)
            precondition(abs(player.currentTimeSec - 0.3) < 0.001)
        }
        // Rapid stop during load must never leave playback running afterward
        player.load(sourceID: "race", chunks: [liveChunk])
        player.togglePlayPause()
        player.stop()
        try await Task.sleep(for: .milliseconds(50))
        precondition(!player.isPlaying && player.activeSpanID == nil)

        // 5. P1-2 regressions: detached cancellation, same-chunk seek reuse, >2 MB cache protection, pause-while-loading progress
        final class RenderProbeBox: @unchecked Sendable {
            private let lock = NSLock()
            var renderCount = 0
            var hasStarted = false
            var hasFinished = false
            var observedDetachedCancellation = false
            let release = DispatchSemaphore(value: 0)

            func recordStart() -> Int {
                lock.withLock {
                    renderCount += 1
                    hasStarted = true
                    return renderCount
                }
            }
            func markCancelled() {
                lock.withLock { observedDetachedCancellation = true }
            }
            func markFinished() {
                lock.withLock { hasFinished = true }
            }
            var snapshot: (count: Int, started: Bool, finished: Bool, cancelled: Bool) {
                lock.withLock { (renderCount, hasStarted, hasFinished, observedDetachedCancellation) }
            }
        }

        @MainActor
        func waitUntil(timeoutMs: Int = 2_000, _ message: String = "", _ condition: () -> Bool) async throws {
            let deadline = ContinuousClock.now.advanced(by: .milliseconds(timeoutMs))
            while !condition() && ContinuousClock.now < deadline {
                try await Task.sleep(for: .milliseconds(5))
            }
            precondition(condition(), message)
        }

        // 5a. Cancelling renderTask via pause() / stop() propagates cancellation into Task.detached
        do {
            let cancelProbe = RenderProbeBox()
            let cancelPlayer = DesktopRecordingAudioPlayer()
            cancelPlayer.chunkRenderWork = { url, enhancementEnabled, allowTempCAF in
                guard allowTempCAF else {
                    // Ignore load()'s initial prefetch so the primary render hits cache miss cleanly.
                    throw CancellationError()
                }
                _ = cancelProbe.recordStart()
                defer { cancelProbe.markFinished() }
                for _ in 0..<200 {
                    if Task.isCancelled {
                        cancelProbe.markCancelled()
                        throw CancellationError()
                    }
                    Thread.sleep(forTimeInterval: 0.005)
                }
                return try DesktopRecordingAudioPlayer.defaultRenderPreparedChunkSync(
                    url: url,
                    enhancementEnabled: enhancementEnabled,
                    allowTempCAF: allowTempCAF
                )
            }
            cancelPlayer.load(sourceID: "p12-cancel", chunks: [liveChunk], spans: [
                DesktopAudioSpanInterval(id: "spA", startWallClock: 10_000.2, endWallClock: 10_000.9),
                DesktopAudioSpanInterval(id: "spB", startWallClock: 10_001.1, endWallClock: 10_001.8),
            ])
            cancelPlayer.toggleSpan(id: "spB", startWallClock: 10_001.1, endWallClock: 10_001.8)
            try await waitUntil("render started") { cancelProbe.snapshot.started }
            precondition(cancelPlayer.isLoadingChunk && abs(cancelPlayer.currentTimeSec - 1.1) < 0.01)

            // 5d. Pausing during isLoadingChunk preserves currentTimeSec (never resets to 0) AND cancels Task.detached!
            cancelPlayer.toggleSpan(id: "spB", startWallClock: 10_001.1, endWallClock: 10_001.8)
            precondition(!cancelPlayer.isPlaying && !cancelPlayer.isLoadingChunk)
            precondition(cancelPlayer.activeSpanID == "spB")
            precondition(abs(cancelPlayer.currentTimeSec - 1.1) < 0.01, "Pause while loading must keep sentence start offset")
            try await waitUntil("render finished") { cancelProbe.snapshot.finished }
            precondition(cancelProbe.snapshot.cancelled, "renderTask cancellation must propagate to Task.detached")
            cancelPlayer.stop()
        }

        // 5b. Same-chunk seek during isLoadingChunk reuses the single in-flight render without rebuilding
        do {
            let seekProbe = RenderProbeBox()
            let seekPlayer = DesktopRecordingAudioPlayer()
            seekPlayer.chunkRenderWork = { url, enhancementEnabled, allowTempCAF in
                guard allowTempCAF else { throw CancellationError() }
                _ = seekProbe.recordStart()
                _ = seekProbe.release.wait(timeout: .now() + 2)
                return try DesktopRecordingAudioPlayer.defaultRenderPreparedChunkSync(
                    url: url,
                    enhancementEnabled: enhancementEnabled,
                    allowTempCAF: allowTempCAF
                )
            }
            seekPlayer.load(sourceID: "p12-seek", chunks: [liveChunk], spans: [
                DesktopAudioSpanInterval(id: "spA", startWallClock: 10_000.2, endWallClock: 10_000.9),
                DesktopAudioSpanInterval(id: "spB", startWallClock: 10_001.1, endWallClock: 10_001.8),
            ])
            seekPlayer.togglePlayPause()
            try await waitUntil("seek render started") { seekProbe.snapshot.started }
            precondition(seekPlayer.isLoadingChunk)

            // Drag slider repeatedly inside the same loading chunk
            seekPlayer.seek(toOffset: 0.7)
            seekPlayer.seek(toOffset: 1.35)
            precondition(seekPlayer.isLoadingChunk && abs(seekPlayer.currentTimeSec - 1.35) < 0.01)

            seekProbe.release.signal()
            try await waitUntilPlaying(seekPlayer)
            precondition(seekProbe.snapshot.count == 1, "Same-chunk seek during load must reuse in-flight render")
            precondition(seekPlayer.isPlaying && seekPlayer.currentTimeSec >= 1.30)
            seekPlayer.stop()
        }

        // 5c. > 2 MB chunk prefetch does NOT evict active chunk from 32 MB LRU cache, and oversize prefetch respects active protection
        do {
            let largeChunk0URL = tmpDir.appendingPathComponent("large0.wav")
            let largeChunk1URL = tmpDir.appendingPathComponent("large1.wav")
            try writeSineWav(to: largeChunk0URL, durationSec: 2.0)
            try writeSineWav(to: largeChunk1URL, durationSec: 2.0)
            let chunk0 = try makeChunk(id: "lg0", seq: 0, recordedAt: 20_000, duration: 2.0, exists: true, path: largeChunk0URL.path)
            let chunk1 = try makeChunk(id: "lg1", seq: 1, recordedAt: 20_002, duration: 2.0, exists: true, path: largeChunk1URL.path)

            // Build real 2.6 MB valid WAV bytes (44.1 kHz, 30s) to simulate realistic 60s chunks > 2 MB
            let bigWavURL = tmpDir.appendingPathComponent("big_2_6mb.wav")
            try writeSineWav(to: bigWavURL, durationSec: 30.0, sampleRate: 44_100)
            let bigWavBytes = try Data(contentsOf: bigWavURL)
            precondition(bigWavBytes.count > 2 * 1024 * 1024)

            let prefetchProbe = RenderProbeBox()
            let cachePlayer = DesktopRecordingAudioPlayer()
            cachePlayer.chunkRenderWork = { url, _, allowTempCAF in
                let key = DesktopRecordingAudioPlayer.cacheKey(for: url, enhancementEnabled: true)!
                if !allowTempCAF && url.lastPathComponent == "large1.wav" {
                    defer { prefetchProbe.markFinished() }
                    return .enhancedWAV(bigWavBytes, key)
                }
                return .enhancedWAV(bigWavBytes, key)
            }
            cachePlayer.load(sourceID: "p12-cache", chunks: [chunk0, chunk1], spans: [
                DesktopAudioSpanInterval(id: "lgA", startWallClock: 20_000.2, endWallClock: 20_000.8),
                DesktopAudioSpanInterval(id: "lgB", startWallClock: 20_001.0, endWallClock: 20_001.6),
            ])
            cachePlayer.toggleSpan(id: "lgA", startWallClock: 20_000.2, endWallClock: 20_000.8)
            try await waitUntilPlaying(cachePlayer)
            try await waitUntil("prefetch cached chunk 1") { prefetchProbe.snapshot.finished && cachePlayer.isChunkCached(at: 1) }
            precondition(cachePlayer.isChunkCached(at: 0), "Active >2 MB chunk 0 must NOT be evicted by prefetch of chunk 1")
            precondition(cachePlayer.isChunkCached(at: 1), "Prefetched >2 MB chunk 1 should fit alongside chunk 0 in 32 MB cache")
            // Switching span within chunk 0 must remain a 0 ms synchronous cache hit
            cachePlayer.toggleSpan(id: "lgB", startWallClock: 20_001.0, endWallClock: 20_001.6)
            precondition(cachePlayer.isPlaying && !cachePlayer.isLoadingChunk && cachePlayer.activeSpanID == "lgB")
            cachePlayer.stop()

            // Oversize protection: even if active chunk is 18 MB and prefetch chunk is 18 MB (> 32 MB combined), active chunk 0 stays protected!
            var huge18MBBuilder = Data(capacity: 18 * 1024 * 1024)
            huge18MBBuilder.append(bigWavBytes)
            huge18MBBuilder.append(Data(count: (18 * 1024 * 1024) - bigWavBytes.count))
            let huge18MB = huge18MBBuilder
            let hugePrefetchProbe = RenderProbeBox()
            let protectPlayer = DesktopRecordingAudioPlayer()
            protectPlayer.chunkRenderWork = { url, _, allowTempCAF in
                let key = DesktopRecordingAudioPlayer.cacheKey(for: url, enhancementEnabled: true)!
                if !allowTempCAF && url.lastPathComponent == "large1.wav" {
                    defer { hugePrefetchProbe.markFinished() }
                    return .enhancedWAV(huge18MB, key)
                }
                if !allowTempCAF && url.lastPathComponent == "large0.wav" {
                    throw CancellationError()
                }
                return .enhancedWAV(huge18MB, key)
            }
            protectPlayer.load(sourceID: "p12-protect", chunks: [chunk0, chunk1])
            protectPlayer.togglePlayPause()
            try await waitUntilPlaying(protectPlayer)
            try await waitUntil("huge prefetch finished") { hugePrefetchProbe.snapshot.finished }
            try await Task.sleep(for: .milliseconds(30))
            precondition(protectPlayer.isChunkCached(at: 0), "Active chunk must NEVER be evicted when prefetch would exceed cache budget")
            precondition(!protectPlayer.isChunkCached(at: 1), "Oversize prefetch must yield rather than evicting active chunk")
            protectPlayer.stop()
        }

        // 6. B2 regression: cancelling right after chunkRenderWork produces .enhancedTempCAF deletes the temp CAF on disk
        do {
            let cafCancelProbe = RenderProbeBox()
            let leakedTempCAF = tmpDir.appendingPathComponent("b2-cancel-boundary-\(UUID().uuidString).caf")
            let cafCancelPlayer = DesktopRecordingAudioPlayer()
            cafCancelPlayer.chunkRenderWork = { _, _, allowTempCAF in
                guard allowTempCAF else { throw CancellationError() }
                // Write a real temporary CAF file on disk and wait until cancellation arrives,
                // then return .enhancedTempCAF(leakedTempCAF) to deterministically hit the post-work cancellation boundary.
                try Data("caf-placeholder".utf8).write(to: leakedTempCAF)
                _ = cafCancelProbe.recordStart()
                defer { cafCancelProbe.markFinished() }
                for _ in 0..<200 {
                    if Task.isCancelled {
                        cafCancelProbe.markCancelled()
                        return .enhancedTempCAF(leakedTempCAF)
                    }
                    Thread.sleep(forTimeInterval: 0.005)
                }
                return .enhancedTempCAF(leakedTempCAF)
            }
            cafCancelPlayer.load(sourceID: "b2-temp-caf", chunks: [liveChunk])
            cafCancelPlayer.togglePlayPause()
            try await waitUntil("B2 temp CAF render started") { cafCancelProbe.snapshot.started }
            precondition(FileManager.default.fileExists(atPath: leakedTempCAF.path))

            // Cancel while detached work is about to return .enhancedTempCAF(leakedTempCAF)
            cafCancelPlayer.pause()
            try await waitUntil("B2 temp CAF render finished") { cafCancelProbe.snapshot.finished }
            try await waitUntil("B2 temp CAF deleted after cancellation") {
                !FileManager.default.fileExists(atPath: leakedTempCAF.path)
            }
            precondition(cafCancelProbe.snapshot.cancelled)
            precondition(!FileManager.default.fileExists(atPath: leakedTempCAF.path), "Cancelled .enhancedTempCAF must be deleted")
            cafCancelPlayer.stop()
        }

        print("Desktop audio timeline and per-span playback checks passed")
    }
}
