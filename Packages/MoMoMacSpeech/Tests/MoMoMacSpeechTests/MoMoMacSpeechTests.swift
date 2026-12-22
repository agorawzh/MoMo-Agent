import Foundation
import XCTest
@testable import MoMoMacSpeech

final class MoMoMacSpeechTests: XCTestCase {
    func testMOSSSegmentParser() {
        let raw = "[0.15][S01]你好，我们今天讨论 MoMo Agent 的架构。[3.40]\n[3.55][S02]好的，我觉得声纹绑定很实用。[6.10]"
        let segs = MOSSTranscriber.parseSegments(raw, clipDurationSec: 10.0)
        XCTAssertEqual(segs.count, 2)
        XCTAssertEqual(segs[0].speakerTag, "S01")
        XCTAssertEqual(segs[0].startSec, 0.15, accuracy: 0.001)
        XCTAssertEqual(segs[0].endSec, 3.40, accuracy: 0.001)
        XCTAssertEqual(segs[0].text, "你好，我们今天讨论 MoMo Agent 的架构。")
        XCTAssertEqual(segs[1].speakerTag, "S02")
        XCTAssertEqual(segs[1].text, "好的，我觉得声纹绑定很实用。")
    }

    func testMOSSSegmentParserSalvagesUnclosedTrailingSegmentAndSkipsEmptyTags() {
        // Unclosed trailing segment aborted mid-repetition loop must salvage valid prefix
        let raw = "[0.20][S01]第一句正常结束。[2.50]\n[2.80][S02]我们先把接口调通，然后但是但是但是但是[12."
        let segs = MOSSTranscriber.parseSegments(raw, clipDurationSec: 10.0)
        XCTAssertEqual(segs.count, 2)
        XCTAssertEqual(segs[0].text, "第一句正常结束。")
        XCTAssertEqual(segs[1].speakerTag, "S02")
        XCTAssertEqual(segs[1].startSec, 2.80, accuracy: 0.001)
        XCTAssertEqual(segs[1].endSec, 10.0, accuracy: 0.001)
        XCTAssertEqual(segs[1].text, "我们先把接口调通，然后但是")

        // Unclosed empty tag preceding a real segment must not swallow the real segment
        let withEmpty = "[1.00][S01]\n[2.10][S01][2.30][3.00][S02]这里有真实说话内容。[5.50]"
        let parsed = MOSSTranscriber.parseSegments(withEmpty, clipDurationSec: 10.0)
        XCTAssertEqual(parsed.count, 1)
        XCTAssertEqual(parsed[0].speakerTag, "S02")
        XCTAssertEqual(parsed[0].text, "这里有真实说话内容。")
    }

    func testMOSSEmptyTagLoopAndPhraseRepetitionDetectors() {
        let emptyLoop = "[2.91][S01][3.13][3.81][S01][4.03][4.25][S01][4.94][5.10][S01][5.60][6.00][S01][6.40][7.00][S01][7.30]"
        XCTAssertTrue(MOSSTranscriber.hasEmptyTagLoop(emptyLoop))

        let unclosedEmptyLoop = "[1.0][S01]\n[2.0][S01]\n[3.0][S01]\n[4.0][S01]\n[5.0][S01]\n[6.0][S01]"
        XCTAssertTrue(MOSSTranscriber.hasEmptyTagLoop(unclosedEmptyLoop))

        let normalSpeech = "[0.15][S01]你好[1.20][1.30][S02][1.50][1.60][S02]在的[2.40]"
        XCTAssertFalse(MOSSTranscriber.hasEmptyTagLoop(normalSpeech))

        XCTAssertTrue(MOSSTranscriber.hasTrailingPhraseRepetition("前面是正常内容但是但是但是但是"))
        XCTAssertFalse(MOSSTranscriber.hasTrailingPhraseRepetition("哈哈哈今天真开心嗯嗯嗯"))
        XCTAssertEqual(MOSSTranscriber.stripTrailingRepetitionLoop("正常前半句，可以可以可以可以"), "正常前半句，可以")
    }

    func testReDimNetBucketSelection() {
        XCTAssertEqual(ReDimNetMelFrontend.selectBucket(forSampleCount: 16_000 * 2), 200)
        XCTAssertEqual(ReDimNetMelFrontend.selectBucket(forSampleCount: 16_000 * 4), 400)
        XCTAssertEqual(ReDimNetMelFrontend.selectBucket(forSampleCount: 16_000 * 6), 600)
    }

    func testBPEQwenTokenizerAddedAndSpecialTokens() throws {
        let mossDir = CoreMLBundleManager.defaultModelsRoot.appendingPathComponent("MOSSCoreML")
        try XCTSkipUnless(FileManager.default.fileExists(atPath: mossDir.appendingPathComponent("vocab.json").path), "MOSSCoreML bundle missing")
        let tok = try BPEQwenTokenizer(directory: mossDir)
        let special = tok.encode("<|im_start|>user\n<|audio_start|><|audio_end|><|im_end|>")
        XCTAssertEqual(special.first, 151644, "Expected <|im_start|> token ID 151644")
        XCTAssertEqual(special.last, 151645, "Expected <|im_end|> token ID 151645")
        XCTAssertTrue(special.contains(151669) && special.contains(151670), "Missing <|audio_start|>(151669) / <|audio_end|>(151670) special tokens")

        let sample = "今天讨论 MoMo Agent 声纹识别与 CoreML 加速！"
        let ids = tok.encode(sample)
        XCTAssertFalse(ids.isEmpty)
        XCTAssertEqual(tok.decode(ids), sample)
    }

    func testMelFrontendsFiniteAndDeterministic() throws {
        let root = CoreMLBundleManager.defaultModelsRoot
        let mossMelURL = root.appendingPathComponent("MOSSCoreML/whisper_mel_filters_80x201.bin")
        let redimMelURL = root.appendingPathComponent("ReDimNet2Plus/mel_filterbank_72x256.bin")
        let redimWinURL = root.appendingPathComponent("ReDimNet2Plus/hamming_window_400.bin")
        try XCTSkipUnless(
            FileManager.default.fileExists(atPath: mossMelURL.path) &&
            FileManager.default.fileExists(atPath: redimMelURL.path) &&
            FileManager.default.fileExists(atPath: redimWinURL.path),
            "Frontend filterbank assets missing"
        )
        let samples = (0..<32_000).map { i in Float(sin(Double(i) * 0.08)) * 0.25 }

        let wMel = try WhisperMelFrontend(melFiltersURL: mossMelURL)
        let w1 = wMel.extractChunk(samples[...])
        let w2 = wMel.extractChunk(samples[...])
        XCTAssertEqual(w1.count, 80 * 3000)
        XCTAssertEqual(w1, w2)
        XCTAssertTrue(w1.allSatisfy(\.isFinite))

        let rMel = try ReDimNetMelFrontend(melFilterbankURL: redimMelURL, windowURL: redimWinURL)
        let r1 = rMel.extractForBucket(samples, bucketFrames: 600)
        let r2 = rMel.extractForBucket(samples, bucketFrames: 600)
        XCTAssertEqual(r1.count, 72 * 600)
        XCTAssertEqual(r1, r2)
        XCTAssertTrue(r1.allSatisfy(\.isFinite))
    }

    func testSileroVADDeterminismAndPingPongReset() throws {
        let vadURL = CoreMLBundleManager.defaultModelsRoot.appendingPathComponent("SileroVAD/SileroVAD.mlmodelc")
        try XCTSkipUnless(FileManager.default.fileExists(atPath: vadURL.path), "SileroVAD bundle missing")
        let repoRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let zhWav = repoRoot.appendingPathComponent("Models/TestFixtures/zh.wav")
        try XCTSkipUnless(FileManager.default.fileExists(atPath: zhWav.path), "zh.wav fixture missing")

        let decoded = try AudioDecoder.decodeFile(at: zhWav)
        let vad = SileroVADRunner(modelURL: vadURL)
        let r1 = vad.detectSpeech(samples: decoded.samples)
        let r2 = vad.detectSpeech(samples: decoded.samples)
        XCTAssertTrue(r1.hasSpeech)
        XCTAssertEqual(r1.speechSeconds, r2.speechSeconds, accuracy: 1e-6)
        XCTAssertEqual(r1.intervals.count, r2.intervals.count)
    }

    func testSileroVADAndReDimNetCoreMLRealAudio() throws {
        let modelsRoot = CoreMLBundleManager.defaultModelsRoot
        let mgr = CoreMLBundleManager(modelsRoot: modelsRoot, idleEvictionSeconds: 0)
        let repoRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let zhWav = repoRoot.appendingPathComponent("Models/TestFixtures/zh.wav")
        try XCTSkipUnless(FileManager.default.fileExists(atPath: zhWav.path), "zh.wav fixture missing")

        let decoded = try AudioDecoder.decodeFile(at: zhWav)
        XCTAssertEqual(decoded.sampleRate, 16_000)
        XCTAssertGreaterThan(decoded.durationSeconds, 2.0)

        let vad = mgr.getVAD()
        let vadRes = vad.detectSpeech(samples: decoded.samples)
        XCTAssertTrue(vadRes.hasSpeech)
        XCTAssertGreaterThan(vadRes.speechSeconds, 1.0)

        if mgr.redimnetAvailable {
            let enc = try mgr.getReDimNet()
            XCTAssertEqual(enc.acceleratorMask, 1, "ReDimNet2+ should run on ANE/GPU")
            let emb1 = try enc.extractEmbedding(samples: decoded.samples, vad: vad)
            XCTAssertEqual(emb1.embedding.count, 192)
            let norm = sqrt(emb1.embedding.reduce(0.0) { $0 + Double($1) * Double($1) })
            XCTAssertEqual(norm, 1.0, accuracy: 1e-4)

            // Same speaker split into two slices should have high self-similarity
            let half = decoded.samples.count / 2
            let firstHalf = Array(decoded.samples[0..<half])
            let secondHalf = Array(decoded.samples[half..<decoded.samples.count])
            if Double(firstHalf.count) / 16_000.0 >= 1.6 && Double(secondHalf.count) / 16_000.0 >= 1.6 {
                let eA = try enc.extractEmbedding(samples: firstHalf, vad: nil, requireMinSeconds: 1.0)
                let eB = try enc.extractEmbedding(samples: secondHalf, vad: nil, requireMinSeconds: 1.0)
                let sim = ReDimNetVoiceEncoder.cosineSimilarity(eA.embedding, eB.embedding)
                XCTAssertGreaterThan(sim, 0.55, "Same-speaker halves cosine too low: \(sim)")
            }
        }

        if mgr.mossAvailable {
            let moss = try mgr.getMOSS()
            XCTAssertEqual(moss.acceleratorMask, 3, "MOSS encoder and decoder should both run on ANE/GPU")
            let tx1 = try moss.transcribe(samples: decoded.samples)
            XCTAssertFalse(tx1.rawText.isEmpty)
            XCTAssertFalse(tx1.segments.isEmpty)

            // Exercise Dual-KV short -> long -> short exclusive MLState switching when Dual-KV bundle is installed
            if moss.shortKvLen > 0 {
                var longSamples = decoded.samples
                longSamples.append(contentsOf: [Float](repeating: 0, count: 16_000 * 80)) // ~85.6s -> forces 4096 KV slot
                let txLong = try moss.transcribe(samples: longSamples)
                XCTAssertFalse(txLong.rawText.isEmpty)
                let tx2 = try moss.transcribe(samples: decoded.samples)
                XCTAssertEqual(tx2.rawText, tx1.rawText, "Dual-KV short->long->short round-trip must be deterministic")
            }
        }
    }

    func testLoopbackHTTPServerHealthAndEmbed() async throws {
        let mgr = CoreMLBundleManager(modelsRoot: CoreMLBundleManager.defaultModelsRoot, idleEvictionSeconds: 0)
        let port = UInt16.random(in: 24000...29000)
        let token = "test-secret-token"
        let server = MacSpeechHTTPServer(port: port, authToken: token, bundleManager: mgr)
        try server.start()
        defer { server.stop() }

        let url = URL(string: "http://127.0.0.1:\(port)/internal/v1/health")!
        var req = URLRequest(url: url)
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")

        let (bodyData, resp) = try await URLSession.shared.data(for: req)
        let statusCode = (resp as? HTTPURLResponse)?.statusCode ?? 0
        XCTAssertEqual(statusCode, 200)
        let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: bodyData) as? [String: Any])
        XCTAssertNotNil(obj["models_root"])
        XCTAssertNotNil(obj["redimnet_available"])
        XCTAssertEqual(obj["silero_available"] as? Bool, true)
    }

    func testStatusVADHealthAndUnloadDoNotBlockDuringSlowMOSSLoad() async throws {
        let tmpDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("momo-bundle-lock-test-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }

        // Seed minimal marker files so `mossAvailable` returns true and `getMOSS()` enters `mossLoader`.
        let mossRequired = [
            "MOSSCoreML/MOSSAudioEncoder.mlmodelc/weights/weight.bin",
            "MOSSCoreML/MOSSDecoder.mlmodelc/weights/weight.bin",
            "MOSSCoreML/embedding.int8.bin",
            "MOSSCoreML/moss_coreml_config.json",
            "MOSSCoreML/whisper_mel_filters_80x201.bin",
            "MOSSCoreML/vocab.json",
            "MOSSCoreML/merges.txt",
        ]
        for rel in mossRequired {
            let fileURL = tmpDir.appendingPathComponent(rel)
            try FileManager.default.createDirectory(at: fileURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try Data("stub".utf8).write(to: fileURL)
        }

        let enteredMOSSLoad = DispatchSemaphore(value: 0)
        let releaseMOSSLoad = DispatchSemaphore(value: 0)
        let finishedMOSSLoad = DispatchSemaphore(value: 0)

        let mgr = CoreMLBundleManager(
            modelsRoot: tmpDir,
            idleEvictionSeconds: 0,
            mossLoader: { _ in
                enteredMOSSLoad.signal()
                _ = releaseMOSSLoad.wait(timeout: .now() + 10)
                throw SpeechEngineError.inferenceFailed("simulated slow MOSS compile")
            }
        )

        let port = UInt16.random(in: 24000...29000)
        let server = MacSpeechHTTPServer(port: port, authToken: "lock-test", bundleManager: mgr)
        try server.start()
        defer { server.stop() }

        DispatchQueue.global(qos: .utility).async {
            _ = try? mgr.getMOSS()
            finishedMOSSLoad.signal()
        }

        XCTAssertEqual(enteredMOSSLoad.wait(timeout: .now() + 5), .success, "MOSS loader should have started")

        // 1. `status()` must NOT block while `getMOSS()` is compiling/loading.
        let t0 = Date()
        let st = mgr.status()
        let statusElapsed = Date().timeIntervalSince(t0)
        XCTAssertTrue(st.mossAvailable)
        XCTAssertFalse(st.mossLoaded)
        XCTAssertLessThan(statusElapsed, 0.5, "status() blocked on slow MOSS load (\(statusElapsed)s)")

        // 2. `getVAD()` must NOT head-of-line block behind `getMOSS()`.
        let t1 = Date()
        let vad = mgr.getVAD()
        let vadElapsed = Date().timeIntervalSince(t1)
        XCTAssertFalse(vad.usesCoreML)
        XCTAssertLessThan(vadElapsed, 0.5, "getVAD() blocked on slow MOSS load (\(vadElapsed)s)")

        // 3. `unloadHeavyModels()` must NOT block while `getMOSS()` is in flight.
        let t2 = Date()
        mgr.unloadHeavyModels()
        let unloadElapsed = Date().timeIntervalSince(t2)
        XCTAssertLessThan(unloadElapsed, 0.5, "unloadHeavyModels() blocked on slow MOSS load (\(unloadElapsed)s)")

        // 4. `/internal/v1/health` must respond immediately while `getMOSS()` is blocked.
        let healthStart = Date()
        let url = URL(string: "http://127.0.0.1:\(port)/internal/v1/health")!
        let (_, resp) = try await URLSession.shared.data(from: url)
        XCTAssertEqual((resp as? HTTPURLResponse)?.statusCode, 200)
        XCTAssertLessThan(Date().timeIntervalSince(healthStart), 1.0, "/internal/v1/health blocked on slow MOSS load")

        releaseMOSSLoad.signal()
        XCTAssertEqual(finishedMOSSLoad.wait(timeout: .now() + 5), .success)
    }

    func testUnloadAllDuringInFlightVADLoadDoesNotCacheStaleHandle() throws {
        final class LockedBox<T>: @unchecked Sendable {
            private let lock = NSLock()
            private var storage: T
            init(_ initial: T) { self.storage = initial }
            func withLock<R>(_ body: (inout T) -> R) -> R {
                lock.lock()
                defer { lock.unlock() }
                return body(&storage)
            }
        }

        let tmpDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("momo-bundle-gen-test-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }

        let enteredLoad = DispatchSemaphore(value: 0)
        let releaseLoad = DispatchSemaphore(value: 0)
        let finishedLoad = DispatchSemaphore(value: 0)
        let loadCalls = LockedBox(0)

        let mgr = CoreMLBundleManager(
            modelsRoot: tmpDir,
            idleEvictionSeconds: 0,
            vadLoader: { url in
                let callNumber = loadCalls.withLock { count -> Int in
                    count += 1
                    return count
                }
                if callNumber == 1 {
                    enteredLoad.signal()
                    _ = releaseLoad.wait(timeout: .now() + 10)
                }
                return SileroVADRunner(modelURL: url)
            }
        )

        let firstRunnerBox = LockedBox<SileroVADRunner?>(nil)
        DispatchQueue.global(qos: .utility).async {
            let runner = mgr.getVAD()
            firstRunnerBox.withLock { $0 = runner }
            finishedLoad.signal()
        }

        XCTAssertEqual(enteredLoad.wait(timeout: .now() + 5), .success)
        // Evict while the first load is in flight; this bumps `vadGeneration`.
        mgr.unloadAll()
        releaseLoad.signal()
        XCTAssertEqual(finishedLoad.wait(timeout: .now() + 5), .success)
        let firstRunner = firstRunnerBox.withLock { $0 }
        XCTAssertNotNil(firstRunner)

        // Because `unloadAll()` bumped `vadGeneration`, the stale runner must not have been cached,
        // so the next `getVAD()` must invoke `vadLoader` a second time.
        let secondRunner = mgr.getVAD()
        XCTAssertFalse(secondRunner === firstRunner)
        XCTAssertEqual(loadCalls.withLock { $0 }, 2)
    }

    func testUnloadAndIdleQuiescenceTriggerMallocPressureReliefAfterDroppingHandles() throws {
        final class LockedState: @unchecked Sendable {
            private let lock = NSLock()
            var reliefCount = 0
            var weakRunnerWasNilOnRelief: [Bool] = []
            weak var trackedRunner: SileroVADRunner?

            func track(_ runner: SileroVADRunner) {
                lock.lock()
                trackedRunner = runner
                lock.unlock()
            }

            func recordRelief() {
                lock.lock()
                reliefCount += 1
                weakRunnerWasNilOnRelief.append(trackedRunner == nil)
                lock.unlock()
            }

            func snapshot() -> (count: Int, runnerNilFlags: [Bool]) {
                lock.lock()
                defer { lock.unlock() }
                return (reliefCount, weakRunnerWasNilOnRelief)
            }
        }

        let tmpDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("momo-bundle-relief-test-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }

        let state = LockedState()
        let mgr = CoreMLBundleManager(
            modelsRoot: tmpDir,
            idleEvictionSeconds: 1800,
            pressureReliefIdleSeconds: 60,
            vadLoader: { url in SileroVADRunner(modelURL: url) },
            memoryPressureReleaser: { state.recordRelief() }
        )

        // Unloading when nothing is loaded must not spuriously invoke pressure relief.
        mgr.unloadHeavyModels()
        mgr.invalidateMOSS()
        mgr.unloadAll()
        XCTAssertEqual(state.snapshot().count, 0)

        // Load a VAD handle inside an inner scope so only `mgr` holds a strong reference.
        do {
            let runner = mgr.getVAD()
            state.track(runner)
        }
        // Unloading must drop the handle BEFORE running `memoryPressureReleaser`.
        mgr.unloadAll()
        let afterUnload = state.snapshot()
        XCTAssertEqual(afterUnload.count, 1)
        XCTAssertEqual(afterUnload.runnerNilFlags, [true], "Evicted model handle must be released before malloc pressure relief runs")

        // Repeated unload with nothing loaded is a no-op.
        mgr.unloadAll()
        XCTAssertEqual(state.snapshot().count, 1)

        // Fresh usage followed by quiescent tick (> pressureReliefIdleSeconds) runs pressure relief once per burst.
        _ = mgr.getVAD()
        let now = Date()
        mgr.evictIfIdle(now: now.addingTimeInterval(30))
        XCTAssertEqual(state.snapshot().count, 1)
        mgr.evictIfIdle(now: now.addingTimeInterval(65))
        XCTAssertEqual(state.snapshot().count, 2)
        // Subsequent idle ticks for the same burst must not repeat pressure relief.
        mgr.evictIfIdle(now: now.addingTimeInterval(120))
        XCTAssertEqual(state.snapshot().count, 2)
    }

    private final class LockedLog: @unchecked Sendable {
        private let lock = NSLock()
        private var items: [String] = []
        func append(_ s: String) {
            lock.lock()
            items.append(s)
            lock.unlock()
        }
        func snapshot() -> [String] {
            lock.lock()
            defer { lock.unlock() }
            return items
        }
    }

    func testPriorityInferenceSchedulerOrdersDictateOverLiveOverBackfill() {
        let scheduler = PriorityInferenceScheduler(label: "test.priority.scheduler")
        let log = LockedLog()
        let firstStarted = DispatchSemaphore(value: 0)
        let releaseFirst = DispatchSemaphore(value: 0)
        let allDone = DispatchGroup()

        allDone.enter()
        scheduler.enqueue(priority: .backfill) {
            log.append("in-flight")
            firstStarted.signal()
            _ = releaseFirst.wait(timeout: .now() + 5)
            allDone.leave()
        }
        XCTAssertEqual(firstStarted.wait(timeout: .now() + 5), .success)

        // While one backfill job is in flight, enqueue mixed priorities.
        let queued: [(InferencePriority, String)] = [
            (.backfill, "backfill-1"),
            (.backfill, "backfill-2"),
            (.live, "live-1"),
            (.dictate, "dictate-1"),
            (.live, "live-2"),
        ]
        for (prio, name) in queued {
            allDone.enter()
            scheduler.enqueue(priority: prio) {
                log.append(name)
                allDone.leave()
            }
        }

        releaseFirst.signal()
        XCTAssertEqual(allDone.wait(timeout: .now() + 5), .success)
        XCTAssertEqual(
            log.snapshot(),
            ["in-flight", "dictate-1", "live-1", "live-2", "backfill-1", "backfill-2"]
        )
    }

    func testPriorityInferenceSchedulerAgingBoostPreventsBackfillStarvation() {
        let scheduler = PriorityInferenceScheduler(
            label: "test.priority.aging",
            maxPending: 32,
            agingBoostSeconds: 0.05
        )
        let log = LockedLog()
        let blockerStarted = DispatchSemaphore(value: 0)
        let releaseBlocker = DispatchSemaphore(value: 0)
        let allDone = DispatchGroup()

        allDone.enter()
        scheduler.enqueue(priority: .live) {
            log.append("blocker")
            blockerStarted.signal()
            _ = releaseBlocker.wait(timeout: .now() + 5)
            allDone.leave()
        }
        XCTAssertEqual(blockerStarted.wait(timeout: .now() + 5), .success)

        // Enqueue an old backfill item and let it age past `agingBoostSeconds` (0.05s).
        allDone.enter()
        scheduler.enqueue(priority: .backfill) {
            log.append("aged-backfill")
            allDone.leave()
        }
        Thread.sleep(forTimeInterval: 0.08)

        // Now enqueue a fresh `.live` item and a fresh `.dictate` item.
        // Aged backfill has effective priority `.live` with an earlier seq, so it MUST beat `fresh-live`,
        // while `dictate` MUST still beat `aged-backfill`.
        allDone.enter()
        scheduler.enqueue(priority: .live) {
            log.append("fresh-live")
            allDone.leave()
        }
        allDone.enter()
        scheduler.enqueue(priority: .dictate) {
            log.append("dictate")
            allDone.leave()
        }

        releaseBlocker.signal()
        XCTAssertEqual(allDone.wait(timeout: .now() + 5), .success)
        XCTAssertEqual(
            log.snapshot(),
            ["blocker", "dictate", "aged-backfill", "fresh-live"]
        )
    }

    func testPriorityInferenceSchedulerImmediateCancellationPrunesPendingAndReleasesCapture() {
        final class PayloadSentinel: @unchecked Sendable {}
        final class LockedBool: @unchecked Sendable {
            private let lock = NSLock()
            private var value = false
            func setTrue() {
                lock.lock()
                value = true
                lock.unlock()
            }
            func get() -> Bool {
                lock.lock()
                defer { lock.unlock() }
                return value
            }
        }

        let scheduler = PriorityInferenceScheduler(label: "test.priority.cancel", maxPending: 8)
        let blockerStarted = DispatchSemaphore(value: 0)
        let releaseBlocker = DispatchSemaphore(value: 0)
        let allDone = DispatchGroup()

        allDone.enter()
        scheduler.enqueue(priority: .live) {
            blockerStarted.signal()
            _ = releaseBlocker.wait(timeout: .now() + 5)
            allDone.leave()
        }
        XCTAssertEqual(blockerStarted.wait(timeout: .now() + 5), .success)

        let cancelToken = MOSSTranscriber.CancellationToken()
        let cancelledWorkRan = LockedBool()
        weak var weakSentinel: PayloadSentinel?

        autoreleasepool {
            let sentinel = PayloadSentinel()
            weakSentinel = sentinel
            let res = scheduler.enqueue(priority: .backfill, cancelToken: cancelToken) {
                _ = sentinel
                cancelledWorkRan.setTrue()
            }
            XCTAssertEqual(res, .enqueued)
            XCTAssertEqual(scheduler.pendingCount, 1)
            XCTAssertNotNil(weakSentinel)

            // Cancelling the token must prune from `pending` synchronously and drop the captured object immediately.
            cancelToken.cancel()
        }

        XCTAssertEqual(scheduler.pendingCount, 0)
        XCTAssertNil(weakSentinel, "Cancelled pending item must immediately release its captured PCM/payload object")

        releaseBlocker.signal()
        XCTAssertEqual(allDone.wait(timeout: .now() + 5), .success)
        XCTAssertFalse(cancelledWorkRan.get(), "Cancelled pending item must never execute")
    }

    func testPriorityInferenceSchedulerEnforcesMaxPendingForNonDictate() {
        let scheduler = PriorityInferenceScheduler(label: "test.priority.overload", maxPending: 2)
        let blockerStarted = DispatchSemaphore(value: 0)
        let releaseBlocker = DispatchSemaphore(value: 0)
        let allDone = DispatchGroup()

        allDone.enter()
        XCTAssertEqual(
            scheduler.enqueue(priority: .live) {
                blockerStarted.signal()
                _ = releaseBlocker.wait(timeout: .now() + 5)
                allDone.leave()
            },
            .enqueued
        )
        XCTAssertEqual(blockerStarted.wait(timeout: .now() + 5), .success)

        // Fill `maxPending == 2` slots.
        allDone.enter()
        XCTAssertEqual(scheduler.enqueue(priority: .backfill) { allDone.leave() }, .enqueued)
        allDone.enter()
        XCTAssertEqual(scheduler.enqueue(priority: .live) { allDone.leave() }, .enqueued)
        XCTAssertEqual(scheduler.pendingCount, 2)
        XCTAssertFalse(scheduler.canAccept(priority: .backfill))
        XCTAssertFalse(scheduler.canAccept(priority: .live))
        XCTAssertTrue(scheduler.canAccept(priority: .dictate))

        // Excess non-dictate requests MUST be rejected immediately.
        XCTAssertEqual(scheduler.enqueue(priority: .backfill) { XCTFail("Should not run") }, .rejectedOverloaded)
        XCTAssertEqual(scheduler.enqueue(priority: .live) { XCTFail("Should not run") }, .rejectedOverloaded)

        // Interactive `.dictate` MUST still be admitted above `maxPending`.
        allDone.enter()
        XCTAssertEqual(scheduler.enqueue(priority: .dictate) { allDone.leave() }, .enqueued)

        releaseBlocker.signal()
        XCTAssertEqual(allDone.wait(timeout: .now() + 5), .success)
    }

    func testPriorityInferenceSchedulerDictatePreemptsInFlightBackfillOnly() {
        let scheduler = PriorityInferenceScheduler(label: "test.priority.preempt")

        // 1. `.dictate` arriving while `.backfill` is in flight MUST preempt it.
        let bfStarted = DispatchSemaphore(value: 0)
        let bfPreempted = DispatchSemaphore(value: 0)
        let bfDone = DispatchSemaphore(value: 0)
        let dictateDone = DispatchSemaphore(value: 0)
        let bfToken = MOSSTranscriber.CancellationToken()
        bfToken.onCancel {
            bfPreempted.signal()
        }

        scheduler.enqueue(priority: .backfill, cancelToken: bfToken) {
            bfStarted.signal()
            _ = bfPreempted.wait(timeout: .now() + 5)
            bfDone.signal()
        }
        XCTAssertEqual(bfStarted.wait(timeout: .now() + 5), .success)
        XCTAssertFalse(bfToken.isPreempted)

        scheduler.enqueue(priority: .dictate) {
            dictateDone.signal()
        }
        XCTAssertEqual(bfDone.wait(timeout: .now() + 5), .success)
        XCTAssertTrue(bfToken.isPreempted, "In-flight backfill must be preempted when dictate arrives")
        XCTAssertFalse(bfToken.isClientCancelled, "Preemption must remain distinct from client disconnect")
        XCTAssertTrue(bfToken.isCancelled, "Preemption must trigger cooperative cancellation in MOSS")
        XCTAssertEqual(dictateDone.wait(timeout: .now() + 5), .success)

        // 2. `.dictate` arriving while `.live` is in flight MUST NOT preempt `.live`.
        let liveStarted = DispatchSemaphore(value: 0)
        let releaseLive = DispatchSemaphore(value: 0)
        let liveDone = DispatchSemaphore(value: 0)
        let dictateAfterLiveDone = DispatchSemaphore(value: 0)
        let liveToken = MOSSTranscriber.CancellationToken()

        scheduler.enqueue(priority: .live, cancelToken: liveToken) {
            liveStarted.signal()
            _ = releaseLive.wait(timeout: .now() + 5)
            liveDone.signal()
        }
        XCTAssertEqual(liveStarted.wait(timeout: .now() + 5), .success)

        scheduler.enqueue(priority: .dictate) {
            dictateAfterLiveDone.signal()
        }
        XCTAssertFalse(liveToken.isPreempted, "Dictate must NOT preempt an in-flight live request")
        XCTAssertFalse(liveToken.isCancelled, "Dictate must NOT cancel an in-flight live request")
        releaseLive.signal()
        XCTAssertEqual(liveDone.wait(timeout: .now() + 5), .success)
        XCTAssertEqual(dictateAfterLiveDone.wait(timeout: .now() + 5), .success)

        // 3. `.dictate` arriving while another `.dictate` is in flight MUST NOT preempt it.
        let d1Started = DispatchSemaphore(value: 0)
        let releaseD1 = DispatchSemaphore(value: 0)
        let d1Done = DispatchSemaphore(value: 0)
        let d2Done = DispatchSemaphore(value: 0)
        let d1Token = MOSSTranscriber.CancellationToken()

        scheduler.enqueue(priority: .dictate, cancelToken: d1Token) {
            d1Started.signal()
            _ = releaseD1.wait(timeout: .now() + 5)
            d1Done.signal()
        }
        XCTAssertEqual(d1Started.wait(timeout: .now() + 5), .success)

        scheduler.enqueue(priority: .dictate) {
            d2Done.signal()
        }
        XCTAssertFalse(d1Token.isPreempted, "Dictate must NOT preempt another in-flight dictate request")
        XCTAssertFalse(d1Token.isCancelled)
        releaseD1.signal()
        XCTAssertEqual(d1Done.wait(timeout: .now() + 5), .success)
        XCTAssertEqual(d2Done.wait(timeout: .now() + 5), .success)
    }

    func testVADEndpointDoesNotBlockBehindSlowAcousticRequest() async throws {
        let tmpDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("momo-vad-acoustic-decouple-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }

        // Seed minimal marker files so `audioSetAvailable` is true and `/internal/v1/acoustic` enters `audioSetLoader`.
        let astRequired = [
            "AudioSetAST/AudioSetAST.mlmodelc/weights/weight.bin",
            "AudioSetAST/ast_config.json",
            "AudioSetAST/audioset_labels.json",
            "AudioSetAST/kaldi_mel_128x257.bin",
            "AudioSetAST/hanning_window_400.bin",
        ]
        for rel in astRequired {
            let fileURL = tmpDir.appendingPathComponent(rel)
            try FileManager.default.createDirectory(at: fileURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try Data("stub".utf8).write(to: fileURL)
        }

        // Write a tiny valid 1-second silent PCM WAV file.
        let wavURL = tmpDir.appendingPathComponent("sample.wav")
        try Self.writeSilentWav(to: wavURL, sampleRate: 16_000, samplesCount: 16_000)

        let enteredAcoustic = DispatchSemaphore(value: 0)
        let releaseAcoustic = DispatchSemaphore(value: 0)

        let mgr = CoreMLBundleManager(
            modelsRoot: tmpDir,
            idleEvictionSeconds: 0,
            audioSetLoader: { _ in
                enteredAcoustic.signal()
                _ = releaseAcoustic.wait(timeout: .now() + 10)
                throw SpeechEngineError.inferenceFailed("simulated slow GPU AST")
            }
        )

        let port = UInt16.random(in: 24000...29000)
        let token = "decouple-test"
        let server = MacSpeechHTTPServer(port: port, authToken: token, bundleManager: mgr)
        try server.start()
        defer {
            releaseAcoustic.signal()
            server.stop()
        }

        // Fire slow `/internal/v1/acoustic` request in background.
        let acousticTask = Task {
            var req = URLRequest(url: URL(string: "http://127.0.0.1:\(port)/internal/v1/acoustic")!)
            req.httpMethod = "POST"
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try JSONSerialization.data(withJSONObject: ["audio_path": wavURL.path, "engine": "ast"])
            _ = try? await URLSession.shared.data(for: req)
        }

        XCTAssertEqual(enteredAcoustic.wait(timeout: .now() + 5), .success, "Acoustic handler should have started")

        // `/internal/v1/vad` with `analyze_acoustic: false` MUST complete immediately without waiting for `acousticQueue`!
        let vadStart = Date()
        var vadReq = URLRequest(url: URL(string: "http://127.0.0.1:\(port)/internal/v1/vad")!)
        vadReq.httpMethod = "POST"
        vadReq.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        vadReq.setValue("application/json", forHTTPHeaderField: "Content-Type")
        vadReq.httpBody = try JSONSerialization.data(withJSONObject: [
            "audio_path": wavURL.path,
            "threshold": 0.45,
            "analyze_acoustic": false,
        ])
        let (vadData, vadResp) = try await URLSession.shared.data(for: vadReq)
        let vadElapsed = Date().timeIntervalSince(vadStart)
        XCTAssertEqual((vadResp as? HTTPURLResponse)?.statusCode, 200)
        XCTAssertLessThan(vadElapsed, 1.5, "VAD blocked behind slow acoustic request (\(vadElapsed)s)")
        let vadObj = try XCTUnwrap(JSONSerialization.jsonObject(with: vadData) as? [String: Any])
        XCTAssertNil(vadObj["acoustic"])

        releaseAcoustic.signal()
        _ = await acousticTask.result
    }

    private static func writeSilentWav(to url: URL, sampleRate: UInt32, samplesCount: Int) throws {
        let dataBytes = UInt32(samplesCount * 2)
        var data = Data()
        data.append(contentsOf: "RIFF".utf8)
        var chunkSize = (36 + dataBytes).littleEndian
        data.append(Data(bytes: &chunkSize, count: 4))
        data.append(contentsOf: "WAVEfmt ".utf8)
        var subchunk1 = UInt32(16).littleEndian
        data.append(Data(bytes: &subchunk1, count: 4))
        var audioFormat = UInt16(1).littleEndian
        var numChannels = UInt16(1).littleEndian
        var sr = sampleRate.littleEndian
        var byteRate = (sampleRate * 2).littleEndian
        var blockAlign = UInt16(2).littleEndian
        var bitsPerSample = UInt16(16).littleEndian
        data.append(Data(bytes: &audioFormat, count: 2))
        data.append(Data(bytes: &numChannels, count: 2))
        data.append(Data(bytes: &sr, count: 4))
        data.append(Data(bytes: &byteRate, count: 4))
        data.append(Data(bytes: &blockAlign, count: 2))
        data.append(Data(bytes: &bitsPerSample, count: 2))
        data.append(contentsOf: "data".utf8)
        var subchunk2 = dataBytes.littleEndian
        data.append(Data(bytes: &subchunk2, count: 4))
        data.append(Data(count: Int(dataBytes)))
        try data.write(to: url)
    }
}
