import AVFoundation
import Foundation
import Observation
import SwiftUI
import MoMoAgentClient
import MoMoAudioDSP

/// Span timestamp interval used for per-sentence playback and live highlight tracking.
struct DesktopAudioSpanInterval: Equatable, Sendable {
    let id: String
    let startWallClock: Double
    let endWallClock: Double?
}

/// Pure wall-clock <-> concatenated player offset mapper across Mac-stored recording chunks.
struct DesktopAudioTimeline: Equatable, Sendable {
    struct Segment: Equatable, Sendable {
        let chunk: SourceAudioChunkItem
        let wallStart: Double
        let wallEnd: Double
        var fileStart: Double { wallStart - chunk.recordedAt }
        let playerStartOffset: Double
        let playerEndOffset: Double
    }

    let segments: [Segment]
    let totalDurationSec: Double

    init(chunks: [SourceAudioChunkItem], windowStart: Double? = nil, windowEnd: Double? = nil) {
        let valid = chunks.filter { $0.exists && $0.durationSec > 0 }.sorted {
            if $0.recordedAt != $1.recordedAt { return $0.recordedAt < $1.recordedAt }
            if $0.chunkSeq != $1.chunkSeq { return $0.chunkSeq < $1.chunkSeq }
            return $0.chunkId < $1.chunkId
        }
        var built: [Segment] = []
        var acc = 0.0
        for chunk in valid where chunk.path != nil {
            let start = max(chunk.recordedAt, windowStart ?? chunk.recordedAt)
            let end = min(chunk.endAt, chunk.recordedAt + chunk.durationSec, windowEnd ?? chunk.endAt)
            guard end > start else { continue }
            let next = acc + (end - start)
            built.append(Segment(chunk: chunk, wallStart: start, wallEnd: end, playerStartOffset: acc, playerEndOffset: next))
            acc = next
        }
        self.segments = built
        self.totalDurationSec = acc
    }

    static func windowBounds(
        _ window: ContextSourceWindow, spans: [DesktopAudioSpanInterval],
        chunks: [SourceAudioChunkItem], nextWindowStart: Double?
    ) -> (start: Double?, end: Double?) {
        let start = window.recordedAt ?? spans.map(\.startWallClock).min()
        let reportedEnd = window.endAt ?? spans.map { $0.endWallClock ?? $0.startWallClock }.max()
        // Older windows report the last sentence's start as the window end when it has no end timestamp.
        guard let last = spans.max(by: { $0.startWallClock < $1.startWallClock }),
              (last.endWallClock ?? last.startWallClock) <= last.startWallClock,
              reportedEnd == last.startWallClock else { return (start, reportedEnd) }
        let chunkEnd = chunks.lazy.filter {
            $0.exists && $0.path != nil && $0.recordedAt <= last.startWallClock
        }.map { min($0.endAt, $0.recordedAt + $0.durationSec) }.filter { $0 > last.startWallClock }.min()
        guard let chunkEnd else { return (start, reportedEnd) }
        return (start, min(chunkEnd, nextWindowStart ?? chunkEnd))
    }

    var isEmpty: Bool { segments.isEmpty }

    func canPlay(startWallClock: Double, endWallClock: Double? = nil) -> Bool {
        spanOffsetRange(startWallClock: startWallClock, endWallClock: endWallClock) != nil
    }

    func spanOffsetRange(startWallClock: Double, endWallClock: Double? = nil) -> (startOffset: Double, endOffset: Double?)? {
        guard startWallClock.isFinite else { return nil }
        if let endWallClock, !endWallClock.isFinite || endWallClock <= startWallClock { return nil }
        guard let startIndex = segments.firstIndex(where: {
            $0.wallEnd > startWallClock && ($0.wallStart <= startWallClock || $0.wallStart < (endWallClock ?? startWallClock))
        }) else { return nil }
        let first = segments[startIndex]
        let startOffset = first.playerStartOffset + max(0, startWallClock - first.wallStart)
        guard let endWallClock else { return (startOffset, nil) }
        var last = first
        for segment in segments.dropFirst(startIndex + 1) {
            guard last.wallEnd < endWallClock, segment.wallStart < endWallClock,
                  segment.wallStart - last.wallEnd <= 1.5 else { break }
            last = segment
        }
        return (startOffset, last.playerStartOffset + (min(endWallClock, last.wallEnd) - last.wallStart))
    }

    func chunkPosition(forOffset offsetSec: Double) -> (index: Int, withinChunk: Double) {
        guard !segments.isEmpty else { return (0, 0) }
        let clamped = max(0.0, min(totalDurationSec, offsetSec))
        for (idx, seg) in segments.enumerated() {
            if clamped < seg.playerEndOffset || idx == segments.count - 1 {
                let within = max(0.0, min(seg.wallEnd - seg.wallStart, clamped - seg.playerStartOffset))
                return (idx, seg.fileStart + within)
            }
        }
        return (0, 0)
    }

    func wallClock(forOffset offsetSec: Double) -> Double? {
        guard !segments.isEmpty else { return nil }
        let (idx, within) = chunkPosition(forOffset: offsetSec)
        return segments[idx].chunk.recordedAt + within
    }

    func activeSpanID(atWallClock wall: Double, spans: [DesktopAudioSpanInterval]) -> String? {
        guard !spans.isEmpty else { return nil }
        // Find the last sentence that has started.
        var lo = 0
        var hi = spans.count - 1
        var candidate: Int?
        while lo <= hi {
            let mid = (lo + hi) / 2
            if spans[mid].startWallClock <= wall {
                candidate = mid
                lo = mid + 1
            } else {
                hi = mid - 1
            }
        }
        guard let idx = candidate else { return nil }
        let sp = spans[idx]
        let upperBound: Double
        if let end = sp.endWallClock, end > sp.startWallClock {
            upperBound = end
        } else if idx + 1 < spans.count {
            upperBound = min(sp.startWallClock + 15.0, spans[idx + 1].startWallClock)
        } else {
            upperBound = sp.startWallClock + 15.0
        }
        return wall < upperBound ? sp.id : nil
    }
}

/// Native macOS audio player for Mac-stored original recording chunks (`context/audio/`).
/// Supports continuous multi-chunk timeline playback, per-sentence clip playback (`toggleSpan`),
/// seeking to any transcript span wall-clock timestamp, and direct playback from `momoagent://source/...` citations.
@MainActor @Observable
final class DesktopRecordingAudioPlayer: NSObject, AVAudioPlayerDelegate {
    private(set) var sourceID: String?
    private(set) var timeline = DesktopAudioTimeline(chunks: [])
    private(set) var chunksRevision: UInt64 = 0
    private(set) var isPlaying = false
    private(set) var currentTimeSec: Double = 0
    private(set) var activeChunkIndex: Int = 0
    private(set) var activeSpanID: String?
    private(set) var error: String?

    @ObservationIgnored private var player: AVAudioPlayer?
    @ObservationIgnored private var tickTimer: Task<Void, Never>?
    @ObservationIgnored private var spanIntervals: [DesktopAudioSpanInterval] = []
    @ObservationIgnored private var isSentencePlayback = false
    @ObservationIgnored private var stopAtOffsetSec: Double?
    @ObservationIgnored private var loadGeneration: UInt64 = 0
    @ObservationIgnored private(set) var isLoadingChunk = false
    @ObservationIgnored private var pendingOffsetInChunk: Double = 0
    @ObservationIgnored private var renderTask: Task<Void, Never>?
    @ObservationIgnored private var prefetchTask: Task<Void, Never>?
    @ObservationIgnored private var temporaryRenderedCAF: TemporaryCAFHandle?
    @ObservationIgnored private var activeEnhancedCacheKey: EnhancedChunkCacheKey?
    @ObservationIgnored private var enhancedCache = EnhancedChunkLRUCache(maxEntries: 2, maxTotalBytes: 32 * 1024 * 1024)
    @ObservationIgnored var chunkRenderWork: ChunkRenderWork = { @Sendable url, enhancementEnabled, allowTempCAF in
        try DesktopRecordingAudioPlayer.defaultRenderPreparedChunkSync(
            url: url,
            enhancementEnabled: enhancementEnabled,
            allowTempCAF: allowTempCAF
        )
    }

    private final class TemporaryCAFHandle: Sendable {
        let url: URL
        init(url: URL) { self.url = url }
        deinit { try? FileManager.default.removeItem(at: url) }
    }

    struct EnhancedChunkCacheKey: Hashable, Sendable {
        let standardizedPath: String
        let fileSize: Int64
        let modifiedTimestamp: Double
        let enhancementEnabled: Bool
    }

    private struct EnhancedChunkLRUCache {
        let maxEntries: Int
        let maxTotalBytes: Int
        private var entries: [(key: EnhancedChunkCacheKey, data: Data)] = []
        private var totalBytes: Int = 0

        init(maxEntries: Int, maxTotalBytes: Int) {
            self.maxEntries = maxEntries
            self.maxTotalBytes = maxTotalBytes
        }

        func contains(_ key: EnhancedChunkCacheKey) -> Bool {
            entries.contains(where: { $0.key == key })
        }

        mutating func value(for key: EnhancedChunkCacheKey) -> Data? {
            guard let idx = entries.firstIndex(where: { $0.key == key }) else { return nil }
            let hit = entries.remove(at: idx)
            entries.append(hit)
            return hit.data
        }

        mutating func insert(_ data: Data, for key: EnhancedChunkCacheKey, protectedKey: EnhancedChunkCacheKey? = nil) {
            guard data.count <= maxTotalBytes else { return }
            let existingIdx = entries.firstIndex(where: { $0.key == key })
            let existingBytes = existingIdx.map { entries[$0].data.count } ?? 0
            var projectedCount = entries.count - (existingIdx != nil ? 1 : 0) + 1
            var projectedBytes = totalBytes - existingBytes + data.count
            var evictionIndices: [Int] = []
            for idx in entries.indices where idx != existingIdx {
                guard projectedCount > maxEntries || projectedBytes > maxTotalBytes else { break }
                if let protectedKey, protectedKey != key, entries[idx].key == protectedKey {
                    continue
                }
                evictionIndices.append(idx)
                projectedCount -= 1
                projectedBytes -= entries[idx].data.count
            }
            guard projectedCount <= maxEntries && projectedBytes <= maxTotalBytes else {
                // Never evict the currently active chunk on behalf of a background prefetch.
                return
            }
            if let existingIdx {
                evictionIndices.append(existingIdx)
            }
            for idx in evictionIndices.sorted(by: >) {
                totalBytes -= entries[idx].data.count
                entries.remove(at: idx)
            }
            entries.append((key: key, data: data))
            totalBytes += data.count
        }

        mutating func removeAll() {
            entries.removeAll()
            totalBytes = 0
        }
    }

    enum PreparedChunkAudio: Sendable {
        case enhancedWAV(Data, EnhancedChunkCacheKey)
        case enhancedTempCAF(URL)
        case rawFile(URL)
    }

    typealias ChunkRenderWork = @Sendable (_ url: URL, _ enhancementEnabled: Bool, _ allowTempCAF: Bool) throws -> PreparedChunkAudio

    private nonisolated static let maxInMemoryEnhancedDurationSec: Double = 120.0

    func isChunkCached(at index: Int) -> Bool {
        guard timeline.segments.indices.contains(index),
              let path = timeline.segments[index].chunk.path,
              let key = Self.cacheKey(for: URL(fileURLWithPath: path), enhancementEnabled: true) else {
            return false
        }
        return enhancedCache.contains(key)
    }

    var chunks: [SourceAudioChunkItem] { timeline.segments.map(\.chunk) }

    var totalDurationSec: Double { timeline.totalDurationSec }

    var hasAudio: Bool { !timeline.isEmpty }

    var timelineStartWallClock: Double? { timeline.segments.first?.wallStart }

    var currentWallClock: Double? {
        timeline.wallClock(forOffset: currentTimeSec)
    }

    func load(
        sourceID: String,
        chunks: [SourceAudioChunkItem],
        windowStart: Double? = nil,
        windowEnd: Double? = nil,
        spans: [DesktopAudioSpanInterval] = []
    ) {
        let nextTimeline = DesktopAudioTimeline(chunks: chunks, windowStart: windowStart, windowEnd: windowEnd)
        self.spanIntervals = spans.sorted { $0.startWallClock < $1.startWallClock }
        if self.sourceID == sourceID && self.timeline == nextTimeline { return }
        stop()
        self.sourceID = sourceID
        self.timeline = nextTimeline
        self.currentTimeSec = 0
        self.activeChunkIndex = 0
        self.activeSpanID = nil
        self.isSentencePlayback = false
        self.stopAtOffsetSec = nil
        self.error = nil
        self.chunksRevision &+= 1
        schedulePrefetch(forChunkIndex: 0)
    }

    func updateSpanIntervals(_ spans: [DesktopAudioSpanInterval]) {
        self.spanIntervals = spans.sorted { $0.startWallClock < $1.startWallClock }
    }

    func canPlaySpan(startWallClock: Double?, endWallClock: Double? = nil) -> Bool {
        guard let startWallClock else { return false }
        return timeline.canPlay(startWallClock: startWallClock, endWallClock: endWallClock)
    }

    func togglePlayPause() {
        if isPlaying || isLoadingChunk {
            pause()
        } else {
            let resumeOffset = currentTimeSec >= max(0.0, totalDurationSec - 0.1) ? 0.0 : currentTimeSec
            play(fromOffset: resumeOffset, clearSpanScope: true)
        }
    }

    func toggleSpan(id: String, startWallClock: Double, endWallClock: Double? = nil) {
        let isCurrentSentence = activeSpanID == id
        if isCurrentSentence && (isPlaying || isLoadingChunk) {
            updateCurrentTime()
            pause()
            return
        }
        let nextStart = endWallClock == nil ? spanIntervals.first { $0.startWallClock > startWallClock }?.startWallClock : nil
        guard let range = timeline.spanOffsetRange(startWallClock: startWallClock, endWallClock: endWallClock ?? nextStart) else {
            error = String(localized: "这段原音未同步或已清理")
            return
        }
        let segmentIndex = timeline.chunkPosition(forOffset: range.startOffset).index
        let endOffset = range.endOffset ?? timeline.segments[segmentIndex].playerEndOffset
        activeSpanID = id
        isSentencePlayback = true
        stopAtOffsetSec = endOffset
        let resume = isCurrentSentence && (range.startOffset..<endOffset).contains(currentTimeSec)
        play(fromOffset: resume ? currentTimeSec : range.startOffset, clearSpanScope: false)
    }

    func play(atWallClock timestamp: Double, endWallClock: Double? = nil) {
        guard let range = timeline.spanOffsetRange(startWallClock: timestamp, endWallClock: endWallClock) else {
            error = String(localized: "这段原音未同步或已清理")
            return
        }
        isSentencePlayback = false
        stopAtOffsetSec = range.endOffset
        play(fromOffset: range.startOffset, clearSpanScope: false)
    }

    func seek(toOffset offsetSec: Double) {
        let clamped = max(0.0, min(totalDurationSec, offsetSec))
        stopAtOffsetSec = nil
        isSentencePlayback = false
        currentTimeSec = clamped
        syncActiveSpanForContinuousPlayback()
        guard isPlaying || isLoadingChunk else { return }
        let (chosenIdx, withinChunk) = timeline.chunkPosition(forOffset: clamped)
        if isLoadingChunk, chosenIdx == activeChunkIndex {
            pendingOffsetInChunk = withinChunk
            return
        }
        if !isLoadingChunk, chosenIdx == activeChunkIndex, let p = player {
            p.currentTime = min(max(0, withinChunk), p.duration)
        } else {
            startChunk(index: chosenIdx, offsetInChunk: withinChunk)
        }
    }

    func play(fromOffset offsetSec: Double, clearSpanScope: Bool = true) {
        guard !timeline.isEmpty else { return }
        if clearSpanScope {
            stopAtOffsetSec = nil
            isSentencePlayback = false
        }
        let clamped = max(0.0, min(totalDurationSec, offsetSec))
        let (chosenIdx, withinChunk) = timeline.chunkPosition(forOffset: clamped)
        if isLoadingChunk, chosenIdx == activeChunkIndex {
            pendingOffsetInChunk = withinChunk
            currentTimeSec = clamped
            syncActiveSpanForContinuousPlayback()
            return
        }
        if !isLoadingChunk, chosenIdx == activeChunkIndex, let p = player {
            p.currentTime = min(max(0, withinChunk), p.duration)
            isPlaying = p.play()
            guard isPlaying else { return }
            error = nil
            updateCurrentTime()
            startTimer()
            return
        }
        startChunk(index: chosenIdx, offsetInChunk: withinChunk)
    }

    func pause() {
        loadGeneration &+= 1
        renderTask?.cancel()
        renderTask = nil
        isLoadingChunk = false
        player?.pause()
        isPlaying = false
        tickTimer?.cancel()
        tickTimer = nil
    }

    func stop() {
        loadGeneration &+= 1
        renderTask?.cancel()
        renderTask = nil
        prefetchTask?.cancel()
        prefetchTask = nil
        isLoadingChunk = false
        pendingOffsetInChunk = 0
        tickTimer?.cancel()
        tickTimer = nil
        player?.delegate = nil
        player?.stop()
        player = nil
        cleanupTemporaryCAF()
        activeEnhancedCacheKey = nil
        enhancedCache.removeAll()
        isPlaying = false
        activeSpanID = nil
        isSentencePlayback = false
        stopAtOffsetSec = nil
    }

    private func startChunk(index: Int, offsetInChunk: Double) {
        guard timeline.segments.indices.contains(index),
              let path = timeline.segments[index].chunk.path else {
            stop()
            return
        }
        let url = URL(fileURLWithPath: path)
        loadGeneration &+= 1
        let generation = loadGeneration
        renderTask?.cancel()
        renderTask = nil
        pendingOffsetInChunk = offsetInChunk

        let enhancementEnabled = SpeechPlaybackPipeline.isEnhancementEnabled
        if !enhancementEnabled {
            isLoadingChunk = false
            activeEnhancedCacheKey = nil
            activatePreparedAudio(.rawFile(url), index: index, offsetInChunk: offsetInChunk)
            return
        }

        if let cacheKey = Self.cacheKey(for: url, enhancementEnabled: true),
           let cachedWAV = enhancedCache.value(for: cacheKey) {
            isLoadingChunk = false
            activeEnhancedCacheKey = cacheKey
            activatePreparedAudio(.enhancedWAV(cachedWAV, cacheKey), index: index, offsetInChunk: offsetInChunk)
            schedulePrefetch(forChunkIndex: index + 1)
            return
        }

        // Cache miss: render off MainActor with generation fencing so rapid clicks/stops never race.
        prefetchTask?.cancel()
        prefetchTask = nil
        tickTimer?.cancel()
        tickTimer = nil
        player?.delegate = nil
        player?.stop()
        player = nil
        cleanupTemporaryCAF()
        activeEnhancedCacheKey = nil
        isPlaying = false
        isLoadingChunk = true
        activeChunkIndex = index
        let segment = timeline.segments[index]
        currentTimeSec = min(segment.playerEndOffset, max(segment.playerStartOffset, segment.playerStartOffset + offsetInChunk - segment.fileStart))
        syncActiveSpanForContinuousPlayback()

        let renderWork = chunkRenderWork
        renderTask = Task { [weak self] in
            guard let prepared = await Self.renderPreparedChunkOffMain(
                url: url,
                enhancementEnabled: enhancementEnabled,
                allowTempCAF: true,
                work: renderWork
            ) else {
                return
            }
            guard let self else {
                if case .enhancedTempCAF(let tempURL) = prepared {
                    try? FileManager.default.removeItem(at: tempURL)
                }
                return
            }
            guard !Task.isCancelled, self.loadGeneration == generation else {
                if case .enhancedTempCAF(let tempURL) = prepared {
                    try? FileManager.default.removeItem(at: tempURL)
                }
                return
            }
            let targetOffset = self.pendingOffsetInChunk
            self.renderTask = nil
            self.isLoadingChunk = false
            if case .enhancedWAV(let wav, let key) = prepared {
                self.activeEnhancedCacheKey = key
                self.enhancedCache.insert(wav, for: key, protectedKey: key)
            } else {
                self.activeEnhancedCacheKey = nil
            }
            self.activatePreparedAudio(prepared, index: index, offsetInChunk: targetOffset)
            self.schedulePrefetch(forChunkIndex: index + 1)
        }
    }

    private func activatePreparedAudio(_ prepared: PreparedChunkAudio, index: Int, offsetInChunk: Double) {
        guard timeline.segments.indices.contains(index),
              let path = timeline.segments[index].chunk.path else {
            if case .enhancedTempCAF(let tempURL) = prepared {
                try? FileManager.default.removeItem(at: tempURL)
            }
            stop()
            return
        }
        let fallbackURL = URL(fileURLWithPath: path)
        do {
            player?.delegate = nil
            player?.stop()
            cleanupTemporaryCAF()

            let p: AVAudioPlayer
            switch prepared {
            case .enhancedWAV(let wav, _):
                if let enhancedPlayer = try? AVAudioPlayer(data: wav, fileTypeHint: AVFileType.wav.rawValue) {
                    p = enhancedPlayer
                } else {
                    p = try AVAudioPlayer(contentsOf: fallbackURL)
                }
            case .enhancedTempCAF(let cafURL):
                if let enhancedPlayer = try? AVAudioPlayer(contentsOf: cafURL) {
                    temporaryRenderedCAF = TemporaryCAFHandle(url: cafURL)
                    p = enhancedPlayer
                } else {
                    try? FileManager.default.removeItem(at: cafURL)
                    p = try AVAudioPlayer(contentsOf: fallbackURL)
                }
            case .rawFile(let url):
                p = try AVAudioPlayer(contentsOf: url)
            }

            p.delegate = self
            p.prepareToPlay()
            p.currentTime = min(max(0, offsetInChunk), p.duration)
            self.isPlaying = p.play()
            self.player = p
            self.activeChunkIndex = index
            guard self.isPlaying else { return }
            self.error = nil
            updateCurrentTime()
            startTimer()
        } catch {
            self.error = error.localizedDescription
            self.isPlaying = false
        }
    }

    private func schedulePrefetch(forChunkIndex index: Int) {
        guard SpeechPlaybackPipeline.isEnhancementEnabled,
              timeline.segments.indices.contains(index),
              let path = timeline.segments[index].chunk.path else { return }
        let url = URL(fileURLWithPath: path)
        guard let cacheKey = Self.cacheKey(for: url, enhancementEnabled: true),
              !enhancedCache.contains(cacheKey) else { return }
        let expectedRevision = chunksRevision
        let renderWork = chunkRenderWork
        prefetchTask?.cancel()
        prefetchTask = Task(priority: .utility) { [weak self] in
            guard let prepared = await Self.renderPreparedChunkOffMain(
                url: url,
                enhancementEnabled: true,
                allowTempCAF: false,
                work: renderWork
            ) else {
                return
            }
            guard let self, !Task.isCancelled, self.chunksRevision == expectedRevision else {
                if case .enhancedTempCAF(let tempURL) = prepared {
                    try? FileManager.default.removeItem(at: tempURL)
                }
                return
            }
            if case .enhancedWAV(let wav, let key) = prepared {
                self.enhancedCache.insert(
                    wav,
                    for: key,
                    protectedKey: self.activeEnhancedCacheKey ?? self.activeChunkCacheKey()
                )
            }
        }
    }

    private func activeChunkCacheKey() -> EnhancedChunkCacheKey? {
        guard timeline.segments.indices.contains(activeChunkIndex),
              let path = timeline.segments[activeChunkIndex].chunk.path else { return nil }
        return Self.cacheKey(for: URL(fileURLWithPath: path), enhancementEnabled: true)
    }

    private func cleanupTemporaryCAF() {
        temporaryRenderedCAF = nil
    }

    nonisolated static func cacheKey(for url: URL, enhancementEnabled: Bool) -> EnhancedChunkCacheKey? {
        let standardized = url.standardizedFileURL.path
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: standardized) else {
            return nil
        }
        let size = (attrs[.size] as? NSNumber)?.int64Value ?? 0
        let modified = (attrs[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
        return EnhancedChunkCacheKey(
            standardizedPath: standardized,
            fileSize: size,
            modifiedTimestamp: modified,
            enhancementEnabled: enhancementEnabled
        )
    }

    nonisolated static func defaultRenderPreparedChunkSync(
        url: URL,
        enhancementEnabled: Bool,
        allowTempCAF: Bool
    ) throws -> PreparedChunkAudio {
        guard enhancementEnabled else { return .rawFile(url) }
        try Task.checkCancellation()
        let probe = try AVAudioFile(forReading: url, commonFormat: .pcmFormatFloat32, interleaved: false)
        let rate = probe.processingFormat.sampleRate
        guard rate.isFinite, rate > 0, probe.length > 0 else { return .rawFile(url) }
        let durationSec = Double(probe.length) / rate
        if durationSec <= maxInMemoryEnhancedDurationSec {
            let wav = try EnhancedPlaybackAudioRenderer.renderEnhancedWAV(
                fromFile: url,
                pipeline: .speechClarity(),
                cancellationCheck: { try Task.checkCancellation() }
            )
            try Task.checkCancellation()
            if let key = cacheKey(for: url, enhancementEnabled: true) {
                return .enhancedWAV(wav, key)
            }
            let fallbackKey = EnhancedChunkCacheKey(
                standardizedPath: url.standardizedFileURL.path,
                fileSize: 0,
                modifiedTimestamp: 0,
                enhancementEnabled: true
            )
            return .enhancedWAV(wav, fallbackKey)
        } else if allowTempCAF {
            let cafURL = FileManager.default.temporaryDirectory
                .appendingPathComponent("MoMoDesktopPlayback-\(UUID().uuidString).caf")
            do {
                try EnhancedPlaybackAudioRenderer.renderEnhancedCAF(
                    fromFile: url,
                    to: cafURL,
                    pipeline: .speechClarity(),
                    cancellationCheck: { try Task.checkCancellation() }
                )
                try Task.checkCancellation()
                return .enhancedTempCAF(cafURL)
            } catch {
                try? FileManager.default.removeItem(at: cafURL)
                throw error
            }
        }
        return .rawFile(url)
    }

    private nonisolated static func renderPreparedChunkOffMain(
        url: URL,
        enhancementEnabled: Bool,
        allowTempCAF: Bool = true,
        work: @escaping ChunkRenderWork
    ) async -> PreparedChunkAudio? {
        guard enhancementEnabled else { return .rawFile(url) }
        let job = Task.detached(priority: .userInitiated) { () -> PreparedChunkAudio? in
            var prepared: PreparedChunkAudio?
            do {
                try Task.checkCancellation()
                let result = try work(url, enhancementEnabled, allowTempCAF)
                prepared = result
                if Task.isCancelled {
                    if case .enhancedTempCAF(let tempURL) = result {
                        try? FileManager.default.removeItem(at: tempURL)
                    }
                    return nil
                }
                return result
            } catch is CancellationError {
                if case .enhancedTempCAF(let tempURL) = prepared {
                    try? FileManager.default.removeItem(at: tempURL)
                }
                return nil
            } catch {
                if case .enhancedTempCAF(let tempURL) = prepared {
                    try? FileManager.default.removeItem(at: tempURL)
                }
                return .rawFile(url)
            }
        }
        return await withTaskCancellationHandler {
            await job.value
        } onCancel: {
            job.cancel()
        }
    }

    private func startTimer() {
        tickTimer?.cancel()
        tickTimer = Task { [weak self] in
            while !Task.isCancelled {
                guard let self, self.isPlaying else { return }
                let limit = self.stopAtOffsetSec ?? self.totalDurationSec
                let delay = min(0.06, max(0.001, limit - self.currentTimeSec))
                do { try await Task.sleep(for: .seconds(delay)) } catch { return }
                self.updateCurrentTime()
            }
        }
    }

    private func syncActiveSpanForContinuousPlayback() {
        guard !isSentencePlayback else { return }
        let nextSpan = currentWallClock.flatMap { timeline.activeSpanID(atWallClock: $0, spans: spanIntervals) }
        if activeSpanID != nextSpan {
            activeSpanID = nextSpan
        }
    }

    private func finishScopedSpanPlayback(at offsetSec: Double) {
        pause()
        currentTimeSec = min(totalDurationSec, offsetSec)
        stopAtOffsetSec = nil
        isSentencePlayback = false
        if activeSpanID != nil {
            activeSpanID = nil
        }
    }

    private func updateCurrentTime() {
        guard let player, timeline.segments.indices.contains(activeChunkIndex) else { return }
        let prefix = timeline.segments[activeChunkIndex].playerStartOffset
        let local = player.currentTime
        let segment = timeline.segments[activeChunkIndex]
        let nextTime = max(prefix, prefix + local - segment.fileStart)
        if let stopAt = stopAtOffsetSec, nextTime >= stopAt {
            finishScopedSpanPlayback(at: stopAt)
            return
        }
        if nextTime >= totalDurationSec {
            stop()
            currentTimeSec = totalDurationSec
            return
        }
        currentTimeSec = min(nextTime, segment.playerEndOffset)
        syncActiveSpanForContinuousPlayback()
    }

    nonisolated func audioPlayerDidFinishPlaying(_ finishedPlayer: AVAudioPlayer, successfully flag: Bool) {
        let finishedID = ObjectIdentifier(finishedPlayer)
        Task { @MainActor [weak self] in
            guard let self, let current = self.player, ObjectIdentifier(current) == finishedID else { return }
            let nextIdx = self.activeChunkIndex + 1
            if let stopAt = self.stopAtOffsetSec,
               !self.timeline.segments.indices.contains(nextIdx) || self.timeline.segments[nextIdx].playerStartOffset >= stopAt {
                self.finishScopedSpanPlayback(at: stopAt)
                return
            }
            if flag && self.timeline.segments.indices.contains(nextIdx) {
                self.startChunk(index: nextIdx, offsetInChunk: self.timeline.segments[nextIdx].fileStart)
            } else {
                self.stop()
                self.currentTimeSec = 0
            }
        }
    }
}

#if !MOMO_STANDALONE_AUDIO_TESTS
/// Compact native macOS audio playback bar pinned inside `DesktopTranscripts` and citation previews.
struct DesktopAudioPlaybackBar: View {
    @Bindable var player: DesktopRecordingAudioPlayer

    var body: some View {
        if player.hasAudio {
            HStack(spacing: 12) {
                Button {
                    player.togglePlayPause()
                } label: {
                    Image(systemName: player.isPlaying ? "pause.fill" : "play.fill")
                        .font(.system(size: 13, weight: .semibold))
                        .frame(width: 28, height: 28)
                        .background(MoMoPalette.ink.opacity(0.08), in: Circle())
                }
                .buttonStyle(.plain)
                .help(player.isPlaying ? "暂停播放原音" : "播放录音原音")

                Text(Self.formatDuration(player.currentTimeSec))
                    .font(.system(size: 11.5, weight: .regular, design: .monospaced))
                    .foregroundStyle(MoMoPalette.muted)
                    .frame(width: 44, alignment: .leading)

                Slider(
                    value: Binding(
                        get: { player.currentTimeSec },
                        set: { player.seek(toOffset: $0) }
                    ),
                    in: 0...max(0.1, player.totalDurationSec)
                )
                .controlSize(.small)

                Text(Self.formatDuration(player.totalDurationSec))
                    .font(.system(size: 11.5, weight: .regular, design: .monospaced))
                    .foregroundStyle(MoMoPalette.muted)
                    .frame(width: 44, alignment: .trailing)

                if let err = player.error {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .foregroundStyle(MoMoPalette.failure)
                        .help(err)
                }
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 8)
            .background(MoMoPalette.paper, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(MoMoPalette.borderSubtle, lineWidth: 0.75)
            }
        }
    }

    private static func formatDuration(_ seconds: Double) -> String {
        let total = max(0, Int(seconds.rounded()))
        let m = total / 60
        let s = total % 60
        return String(format: "%02d:%02d", m, s)
    }
}

/// Compact AI-native speaker quick-picker (1-click existing person or type name + Return).
struct DesktopSpeakerLockSheet: View {
    let model: DesktopModel
    let sourceID: String
    let span: SourceTextSpan
    let onCommitted: (String?) -> Void
    var onClose: (() -> Void)? = nil
    @Environment(\.dismiss) private var dismiss

    @State private var profiles: [VoiceprintProfile] = []
    @State private var query = ""
    @State private var enrollVoiceprint = true
    @State private var applyToCluster = true
    @State private var busy = false
    @State private var error: String?
    @FocusState private var inputFocused: Bool

    private var trimmedQuery: String {
        query.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var filteredProfiles: [VoiceprintProfile] {
        let sorted = profiles.sorted { ($0.isOwner ? 0 : 1) < ($1.isOwner ? 0 : 1) }
        guard !trimmedQuery.isEmpty else { return sorted }
        return sorted.filter {
            $0.name.localizedStandardContains(trimmedQuery)
                || $0.aliases.contains(where: { $0.localizedStandardContains(trimmedQuery) })
        }
    }

    private var canCreateTypedName: Bool {
        !trimmedQuery.isEmpty
            && !profiles.contains(where: { $0.name.caseInsensitiveCompare(trimmedQuery) == .orderedSame })
    }

    private var currentNamedSpeaker: String? {
        guard let s = span.speaker?.trimmingCharacters(in: .whitespacesAndNewlines),
              !s.isEmpty, !s.hasPrefix("说话人") else { return nil }
        return s
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // Inline search / create field (auto-focused: type + Enter = instant bind)
            HStack(spacing: 8) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                TextField("选择或输入姓名…", text: $query)
                    .textFieldStyle(.plain)
                    .font(.system(size: 13))
                    .focused($inputFocused)
                    .onSubmit {
                        if let first = filteredProfiles.first, trimmedQuery.caseInsensitiveCompare(first.name) == .orderedSame {
                            Task { await pickExisting(first) }
                        } else if canCreateTypedName {
                            Task { await createAndBind(trimmedQuery) }
                        } else if let first = filteredProfiles.first {
                            Task { await pickExisting(first) }
                        }
                    }
                if busy {
                    ProgressView().controlSize(.mini)
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 10)

            Divider()

            // Direct 1-click people list
            ScrollView {
                VStack(spacing: 2) {
                    if !profiles.contains(where: \.isOwner) && (trimmedQuery.isEmpty || "我".localizedStandardContains(trimmedQuery)) {
                        personRow(name: "我", badge: "本人", isOwner: true, selected: span.isOwner == true) {
                            Task { await createAndBind("我", isOwner: true) }
                        }
                    }
                    ForEach(filteredProfiles) { person in
                        let isSelected = (span.voiceProfileId == person.id)
                            || (person.isOwner && span.isOwner == true)
                            || (span.speaker == person.name)
                        personRow(
                            name: person.name,
                            badge: person.isOwner ? "本人" : nil,
                            isOwner: person.isOwner,
                            selected: isSelected
                        ) {
                            Task { await pickExisting(person) }
                        }
                    }
                    if canCreateTypedName {
                        Button {
                            Task { await createAndBind(trimmedQuery) }
                        } label: {
                            HStack(spacing: 8) {
                                Image(systemName: "plus.circle.fill")
                                    .font(.system(size: 14))
                                    .foregroundStyle(Color.accentColor)
                                Text("新建「\(trimmedQuery)」")
                                    .font(.system(size: 13, weight: .medium))
                                Spacer()
                                Text("↵")
                                    .font(.system(size: 11))
                                    .foregroundStyle(.tertiary)
                            }
                            .padding(.horizontal, 10)
                            .padding(.vertical, 7)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .disabled(busy)
                    }
                }
                .padding(6)
            }
            .frame(maxHeight: 200)

            if let error {
                Text(error)
                    .font(.system(size: 11))
                    .foregroundStyle(MoMoPalette.failure)
                    .padding(.horizontal, 12)
                    .padding(.bottom, 6)
            }

            Divider()

            // Compact bottom bar: scope + learn toggle + reject
            VStack(spacing: 8) {
                HStack(spacing: 8) {
                    Picker("", selection: $applyToCluster) {
                        Text("本场").tag(true)
                        Text("仅此句").tag(false)
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .controlSize(.small)
                    .frame(width: 112)

                    Spacer(minLength: 6)

                    Toggle("记住声纹", isOn: $enrollVoiceprint)
                        .toggleStyle(.checkbox)
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                }

                if let current = currentNamedSpeaker {
                    HStack {
                        Button("不是「\(current)」", role: .destructive) {
                            Task { await rejectCurrent() }
                        }
                        .buttonStyle(.plain)
                        .font(.system(size: 11.5))
                        .foregroundStyle(MoMoPalette.failure)
                        .disabled(busy)
                        Spacer()
                    }
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 9)
        }
        .frame(width: 268)
        .onAppear { inputFocused = true }
        .task {
            if let fetched = try? await model.voiceprintProfiles() {
                profiles = fetched
            }
        }
    }

    private func personRow(name: String, badge: String?, isOwner: Bool, selected: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 8) {
                Circle()
                    .fill(isOwner ? MoMoPalette.successBackground : MoMoPalette.ink.opacity(0.08))
                    .frame(width: 22, height: 22)
                    .overlay {
                        Text(String(name.prefix(1)))
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(isOwner ? MoMoPalette.success : MoMoPalette.ink)
                    }
                Text(name)
                    .font(.system(size: 13))
                    .foregroundStyle(MoMoPalette.ink)
                    .lineLimit(1)
                if let badge {
                    Text(badge)
                        .font(.system(size: 10, weight: .medium))
                        .foregroundStyle(MoMoPalette.success)
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .background(MoMoPalette.successBackground, in: Capsule())
                }
                Spacer(minLength: 4)
                if selected {
                    Image(systemName: "checkmark")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(isOwner ? MoMoPalette.success : MoMoPalette.ink)
                }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 6)
            .background(selected ? MoMoPalette.ink.opacity(0.05) : Color.clear, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(busy)
    }

    private func pickExisting(_ person: VoiceprintProfile) async {
        await commit(profileID: person.id, targetName: nil, isOwner: person.isOwner)
    }

    private func createAndBind(_ name: String, isOwner: Bool = false) async {
        await commit(profileID: nil, targetName: name, isOwner: isOwner)
    }

    private func commit(profileID: String?, targetName: String?, isOwner: Bool) async {
        busy = true; error = nil
        defer { busy = false }
        do {
            let res = try await model.bindTranscriptSpeaker(
                sourceID: sourceID,
                spanIDs: [span.id],
                clusterKey: span.clusterKey,
                profileID: profileID,
                targetName: targetName,
                isOwner: isOwner,
                enrollVoiceprint: enrollVoiceprint,
                rematchHistory: enrollVoiceprint,
                scope: applyToCluster ? "cluster" : "selection"
            )
            let updated = res.rematch?.updatedSpans ?? 0
            let banner = updated > 0 ? "已设为「\(res.targetName)」· 同步更新 \(updated) 处" : "已设为「\(res.targetName)」"
            onCommitted(banner)
            if let onClose { onClose() } else { dismiss() }
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func rejectCurrent() async {
        busy = true; error = nil
        defer { busy = false }
        do {
            _ = try await model.rejectSpeakerMatch(
                sourceID: sourceID,
                profileID: span.voiceProfileId,
                speakerName: span.speaker,
                spanIDs: [span.id],
                clusterKey: span.clusterKey
            )
            onCommitted("已取消「\(span.speaker ?? "")」标记")
            if let onClose { onClose() } else { dismiss() }
        } catch {
            self.error = error.localizedDescription
        }
    }
}
#endif
