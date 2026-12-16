import AVFoundation
import Foundation
import SwiftUI
import XCTest
@testable import MoMoArchive
import MoMoContracts
import MoMoRecording
@testable import MoMoAgent

@MainActor
final class AudioPlaybackIntegrationTests: XCTestCase {
    func testSelectingPositionBeforePlayValidatesAudioWithoutStartingSound() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe()
        let player = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await player.stop() }
        let target = AudioPlaybackTarget.recording(fixture.source.sessionID, fixture.source.generation)
        try await player.seek(to: 1.5, in: target)
        XCTAssertEqual(player.snapshot?.target, target)
        XCTAssertEqual(player.snapshot?.state, .paused)
        XCTAssertEqual(try XCTUnwrap(player.snapshot?.position), 1.5, accuracy: 0.001)
        XCTAssertFalse(player.playbackRequested)
        XCTAssertEqual(probe.playbackStarts, 0)
        XCTAssertTrue(probe.operations.isEmpty, "Selecting a position must not activate the audio session.")
        try await player.resume()
        XCTAssertEqual(player.snapshot?.state, .playing)
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(player.snapshot?.position), 1.5)
    }

    func testExplicitMarkPositionIsAppliedBeforeNativeAudioStarts() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe()
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        try await playback.play(.transcript(fixture.source), from: 2.25)
        XCTAssertEqual(probe.playbackStarts, 1)
        XCTAssertEqual(try XCTUnwrap(probe.positionsAtStart.first), 2.25, accuracy: 1.0 / 16_000)
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(playback.snapshot?.position), 2.25)
    }

    func testUnavailableMarkDoesNotSkipToTheNextAvailableAudio() async throws {
        let fixture = try await makeRecording()
        let lease = try await fixture.archive.acquireAudioLease(source: fixture.source)
        let original = lease.manifest
        await fixture.archive.releaseAudioLease(id: lease.id)
        let manifest = try ChunkManifest(sessionID: UUID(), epochID: UUID(), sourceDeviceID: original.sourceDeviceID,
            sourceBuild: "mark-gap", sequence: 1, frames: FrameRange(start: 16_000, count: original.frames.count),
            timebaseHz: 16_000, wallClockAnchor: original.wallClockAnchor, timezoneOffset: original.timezoneOffset,
            codec: original.codec, sampleRate: original.sampleRate, channels: original.channels,
            decodedFrameCount: original.decodedFrameCount, byteCount: original.byteCount,
            audioSHA256: original.audioSHA256, sourceKind: .fixture)
        let upload = fixture.archive.rootURL.appendingPathComponent("marked-gap.wav")
        try FileManager.default.copyItem(at: fixture.audioURL, to: upload)
        _ = try await fixture.archive.commitReceivedChunk(fixture.archive.inbox.preserve(fileURL: upload,
            envelope: ManifestEnvelope(manifest: manifest)))
        let probe = PlaybackSessionProbe()
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        do {
            try await playback.play(.recording(manifest.sessionID, 0), from: 0.5)
            XCTFail("Missing marked audio must not jump forward.")
        } catch PlaybackError.unavailable { }
        XCTAssertEqual(probe.playbackStarts, 0)
        XCTAssertTrue(probe.operations.isEmpty)
        XCTAssertEqual(playback.playbackState, .failed)
    }

    func testWholeRecordingWithoutTranscriptPagesNativePlaybackAndReleasesFinishedAudio() async throws {
        let fixture = try await makeRecording()
        let original = try await fixture.archive.readTranscript(sessionID: fixture.source.sessionID)
        let empty = try await fixture.archive.reviseTranscript(sessionID: original.sessionID,
            expectedVersion: original.version, spans: [])
        let lease = try await fixture.archive.acquireAudioLease(chunkID: original.spans[0].chunkID)
        let manifest = lease.manifest
        await fixture.archive.releaseAudioLease(id: lease.id)
        let next = try ManifestEnvelope(manifest: ChunkManifest(sessionID: manifest.sessionID, epochID: UUID(), chunkID: UUID(),
            sourceDeviceID: manifest.sourceDeviceID, sourceBuild: "native-playback-fixture", sequence: 0,
            frames: manifest.frames, timebaseHz: manifest.timebaseHz,
            wallClockAnchor: manifest.wallClockAnchor.addingTimeInterval(60), timezoneOffset: manifest.timezoneOffset,
            codec: manifest.codec, sampleRate: manifest.sampleRate, channels: manifest.channels,
            decodedFrameCount: manifest.decodedFrameCount, byteCount: manifest.byteCount,
            audioSHA256: manifest.audioSHA256, sourceKind: .fixture))
        let upload = fixture.archive.rootURL.appendingPathComponent("second-playback-upload.wav")
        try FileManager.default.copyItem(at: fixture.audioURL, to: upload)
        let item = try fixture.archive.inbox.preserve(fileURL: upload, envelope: next)
        _ = try await fixture.archive.commitReceivedChunk(item)
        for receipt in try await fixture.archive.pendingReceipts() {
            try await fixture.archive.applyReceipt(ReceiptApplied(receipt: receipt))
        }
        let probe = PlaybackSessionProbe()
        probe.playbackStarted.expectedFulfillmentCount = 2
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        try await playback.playRecording(sessionID: manifest.sessionID, generation: empty.generation)
        XCTAssertEqual(playback.playingRecordingID, manifest.sessionID)
        XCTAssertNil(playback.playingSpanID, "Whole-recording playback must not manufacture a transcript source.")
        await fulfillment(of: [probe.playbackStarted], timeout: 15)
        XCTAssertEqual(probe.playbackStarts, 2)
        // The start callback and the old segment's archive cleanup use separate queues.
        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        var released = false
        repeat {
            let leases = await fixture.archive.audioLeases
            released = !leases.values.contains(manifest.chunkID)
            if !released { try await Task.sleep(for: .milliseconds(20)) }
        } while !released && ContinuousClock.now < deadline
        XCTAssertTrue(released, "A finished segment must release its lease while the next segment plays.")
        // Automatic cleanup protects the entire playing recording, including future pages and seeking.
        let expired = try await fixture.archive.applyRetention(now: manifest.sealedAt.addingTimeInterval(8 * 86_400),
            replayFloors: [manifest.epochID: manifest.frames.end])
        XCTAssertTrue(expired.isEmpty)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertEqual(playback.playingRecordingID, manifest.sessionID)
        XCTAssertNil(playback.failure)
        let second = try await fixture.archive.acquireAudioLease(chunkID: next.manifest.chunkID)
        await fixture.archive.releaseAudioLease(id: second.id)
        _ = try await fixture.archive.deleteSession(id: manifest.sessionID)
        // Explicit deletion retains the directory until its final active reader finishes.
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: second.audioURL.path))
        await playback.stop()
        XCTAssertNil(playback.playingRecordingID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: second.audioURL.path))
    }

    func testStopDuringPreparationWaitsForNativeCleanupBeforeReleasingLease() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(blockPreparation: true)
        defer { probe.releasePreparation() }
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        let starting = Task { try await playback.playRecording(sessionID: fixture.source.sessionID, generation: fixture.source.generation) }
        await fulfillment(of: [probe.preparationEntered], timeout: 5)
        let stopEntered = expectation(description: "Stop entered while native preparation is pending")
        let stopping = Task { stopEntered.fulfill(); await playback.stop() }
        await fulfillment(of: [stopEntered], timeout: 5)
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertNil(playback.playingSpanID)
        XCTAssertNil(playback.playingRecordingID)
        probe.releasePreparation()
        do { try await starting.value; XCTFail("Stopped preparation must not begin playback.") }
        catch is CancellationError {}
        await stopping.value
        XCTAssertEqual(probe.playbackStarts, 0)
        XCTAssertEqual(probe.operations, [.activate, .deactivate])
        XCTAssertFalse(probe.ranOnMainThread)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
    }

    func testCancellationDuringPreparationDoesNotStartThePlayerAndReleasesLease() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(blockPreparation: true)
        defer { probe.releasePreparation() }
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        let starting = Task { try await playback.play(fixture.source) }
        await fulfillment(of: [probe.preparationEntered], timeout: 5)
        starting.cancel()
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        probe.releasePreparation()
        do { try await starting.value; XCTFail("Cancelled preparation must not begin playback.") }
        catch is CancellationError {}
        XCTAssertNil(playback.playingSpanID)
        XCTAssertEqual(probe.playbackStarts, 0)
        XCTAssertEqual(probe.operations, [.activate, .deactivate])
        XCTAssertFalse(probe.ranOnMainThread)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
    }

    func testNewPlayDuringPreparationCannotBeStoppedByTheOldAttempt() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(blockPreparation: true)
        defer { probe.releasePreparation() }
        let owner = probe.owner()
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: owner)
        addTeardownBlock { await playback.stop() }
        let first = Task { try await playback.play(fixture.source) }
        await fulfillment(of: [probe.preparationEntered], timeout: 5)
        let replacementEntered = expectation(description: "Replacement entered while old preparation is pending")
        let second = Task { replacementEntered.fulfill(); try await playback.play(fixture.source) }
        await fulfillment(of: [replacementEntered], timeout: 5)
        probe.releasePreparation()
        do { try await first.value; XCTFail("Replaced preparation must not begin playback.") }
        catch is CancellationError {}
        try await second.value
        try await owner.deactivate(for: 1)
        let progress = try await owner.progress(for: 2)
        XCTAssertTrue(progress.isPlaying)
        XCTAssertEqual(playback.playingSpanID, fixture.source.spanID)
        XCTAssertEqual(probe.playbackStarts, 1)
        XCTAssertEqual(probe.preparations, 2)
        XCTAssertEqual(probe.operations, [.activate, .deactivate, .activate])
        XCTAssertFalse(probe.ranOnMainThread)
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        await playback.stop()
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
    }

    func testStopBeforeActivationCompletesReleasesItsLeaseWithoutStartingPlayback() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(blockActivation: true)
        defer { probe.releaseActivation() }
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        let starting = Task { try await playback.play(fixture.source) }
        await fulfillment(of: [probe.activationEntered], timeout: 5)
        let stopEntered = expectation(description: "Stop entered before activation completed")
        let stopping = Task { stopEntered.fulfill(); await playback.stop() }
        await fulfillment(of: [stopEntered], timeout: 5)
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        probe.releaseActivation()
        do { try await starting.value; XCTFail("A stopped activation must not begin playback.") }
        catch is CancellationError {}
        await stopping.value
        XCTAssertNil(playback.playingSpanID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertEqual(probe.operations, [.activate, .deactivate])
        XCTAssertFalse(probe.ranOnMainThread)
    }

    func testNewPlayDuringOldDeactivationKeepsTheNewPlayerAndLease() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(blockDeactivation: true)
        defer { probe.releaseDeactivation() }
        let owner = probe.owner()
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: owner)
        addTeardownBlock { await playback.stop() }
        try await playback.play(fixture.source)
        let stopping = Task { await playback.stop() }
        await fulfillment(of: [probe.deactivationEntered], timeout: 5)
        let secondPlayEntered = expectation(description: "Second play entered while old cleanup is pending")
        let starting = Task {
            secondPlayEntered.fulfill()
            try await playback.play(fixture.source)
        }
        await fulfillment(of: [secondPlayEntered], timeout: 5)
        probe.releaseDeactivation()
        try await starting.value
        await stopping.value
        // An old stop arriving after the new activation cannot deactivate the current owner.
        try await owner.deactivate(for: 1)
        XCTAssertEqual(probe.operations, [.activate, .deactivate, .activate])
        XCTAssertEqual(playback.playingSpanID, fixture.source.spanID)
        XCTAssertNil(playback.failure)
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        await playback.stop()
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertEqual(probe.operations, [.activate, .deactivate, .activate, .deactivate])
        XCTAssertFalse(probe.ranOnMainThread)
    }

    func testCancellationDuringActivationCleansTheSessionAndLease() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(blockActivation: true)
        defer { probe.releaseActivation() }
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        let starting = Task { try await playback.play(fixture.source) }
        await fulfillment(of: [probe.activationEntered], timeout: 5)
        starting.cancel()
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        probe.releaseActivation()
        do { try await starting.value; XCTFail("Cancelled activation must not begin playback.") }
        catch is CancellationError {}
        XCTAssertNil(playback.playingSpanID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertEqual(probe.operations, [.activate, .deactivate])
        XCTAssertFalse(probe.ranOnMainThread)
    }

    func testActivationFailureReleasesLeaseAndDeactivatesItsAttempt() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(failActivation: true)
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        do { try await playback.play(fixture.source); XCTFail("Expected injected activation failure.") }
        catch PlaybackSessionProbe.Failure.activation {}
        XCTAssertNil(playback.playingSpanID)
        XCTAssertEqual(probe.operations, [.activate, .deactivate])
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertFalse(probe.ranOnMainThread)
    }

    func testPlayerCreationFailureAfterActivationReleasesLeaseAndSession() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(blockActivation: true)
        defer { probe.releaseActivation() }
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        let starting = Task { try await playback.play(fixture.source) }
        await fulfillment(of: [probe.activationEntered], timeout: 5)
        // The lease is already validated; simulate a Files edit before AVAudioPlayer opens its source.
        try Data("invalid audio".utf8).write(to: fixture.audioURL)
        probe.releaseActivation()
        let result = await starting.result
        if case .success = result { XCTFail("AVAudioPlayer must reject the damaged file.") }
        XCTAssertNil(playback.playingSpanID)
        XCTAssertEqual(probe.operations, [.activate, .deactivate])
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        XCTAssertFalse(probe.ranOnMainThread)
    }

    // This fixture supplies a transcript to test native playback and leases. It does not exercise ASR.
    func testDeletionStopsNativePlaybackAndExplicitStopWaitsForLeaseCleanup() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe(blockDeactivation: true)
        defer { probe.releaseDeactivation() }
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }

        try await playback.play(fixture.source)
        XCTAssertEqual(playback.playingSpanID, fixture.source.spanID)
        XCTAssertNil(playback.failure)
        try await Task.sleep(for: .seconds(1))
        XCTAssertEqual(playback.playingSpanID, fixture.source.spanID,
                       "The real audio must still be playing after one second.")
        XCTAssertNil(playback.failure)

        // With no other reader, deferred physical deletion proves the player owns an Archive lease.
        _ = try await fixture.archive.deleteSession(id: fixture.source.sessionID)
        let recordings = try await fixture.archive.recordings()
        XCTAssertTrue(recordings.isEmpty)
        // The live identity barrier stops a deleted target; native cleanup is deliberately held
        // after player.stop(), before session deactivation and Archive lease release complete.
        await fulfillment(of: [probe.deactivationEntered], timeout: 5)
        XCTAssertNil(playback.snapshot)
        XCTAssertNil(playback.playingSpanID)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path),
                      "Deletion must preserve the file until native cleanup releases its lease.")

        let stopEntered = expectation(description: "Explicit stop entered during deletion cleanup")
        var stopReturned = false
        let stopping = Task {
            stopEntered.fulfill()
            await playback.stop()
            stopReturned = true
        }
        await fulfillment(of: [stopEntered], timeout: 5)
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertFalse(stopReturned, "Close must join the cleanup already started by the deletion barrier.")
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.audioURL.path))
        probe.releaseDeactivation()
        await stopping.value
        XCTAssertTrue(stopReturned)
        XCTAssertNil(playback.playingSpanID)
        XCTAssertNil(playback.failure)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.audioURL.path),
                       "Stopping must release the lease and finish pending audio deletion.")
        XCTAssertEqual(probe.operations, [.activate, .deactivate])
        XCTAssertFalse(probe.ranOnMainThread)
    }

    func testInterruptionDuringInitialPreparationAfterMissingPrefixCanResume() async throws {
        let fixture = try await makeRecording()
        let originalLease = try await fixture.archive.acquireAudioLease(source: fixture.source)
        let original = originalLease.manifest
        await fixture.archive.releaseAudioLease(id: originalLease.id)
        let sessionID = UUID()
        let envelope = try ManifestEnvelope(manifest: ChunkManifest(sessionID: sessionID, epochID: UUID(),
            sourceDeviceID: original.sourceDeviceID, sourceBuild: "missing-prefix-playback", sequence: 1,
            frames: FrameRange(start: 16_000, count: original.frames.count), timebaseHz: 16_000,
            wallClockAnchor: original.wallClockAnchor, timezoneOffset: original.timezoneOffset,
            codec: original.codec, sampleRate: original.sampleRate, channels: original.channels,
            decodedFrameCount: original.decodedFrameCount, byteCount: original.byteCount,
            audioSHA256: original.audioSHA256, sourceKind: .fixture))
        let upload = fixture.archive.rootURL.appendingPathComponent("missing-prefix-upload.wav")
        try FileManager.default.copyItem(at: fixture.audioURL, to: upload)
        _ = try await fixture.archive.commitReceivedChunk(fixture.archive.inbox.preserve(fileURL: upload, envelope: envelope))
        let probe = PlaybackSessionProbe(blockActivation: true)
        defer { probe.releaseActivation() }
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }
        let starting = Task { try await playback.playRecording(sessionID: sessionID, generation: 0) }
        await fulfillment(of: [probe.activationEntered], timeout: 5)
        NotificationCenter.default.post(name: AVAudioSession.interruptionNotification, object: nil,
            userInfo: [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue])
        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        while playback.snapshot?.state != .paused && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(playback.snapshot?.state, .paused)
        XCTAssertEqual(playback.snapshot?.position, 1)
        probe.releaseActivation()
        do { try await starting.value; XCTFail("Interrupted preparation must not start sound.") }
        catch is CancellationError {}
        XCTAssertEqual(probe.playbackStarts, 0)
        try await playback.resume()
        XCTAssertEqual(playback.snapshot?.state, .playing)
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(playback.snapshot?.position), 1)
    }

    func testSpeakerAttributionUpdateAllowsPlaybackAndResumeWhileTextEditInvalidates() async throws {
        let fixture = try await makeRecording()
        let probe = PlaybackSessionProbe()
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        addTeardownBlock { await playback.stop() }

        try await playback.play(.transcript(fixture.source))
        await playback.pause()
        XCTAssertEqual(playback.snapshot?.state, .paused)

        // Updating speaker attribution bumps transcriptVersion without altering audio frames or text.
        try await fixture.archive.correctSpeakers([fixture.source], feedback: .person("小李"), scope: .selection, deferGlobalRematch: true)

        try await playback.resume()
        XCTAssertEqual(playback.snapshot?.state, .playing)

        // Starting playback again from the older pre-speaker-edit citation also resolves cleanly.
        try await playback.play(.transcript(fixture.source), from: 0.5)
        await playback.pause()

        // Revising the actual transcript text must still reject resume with staleSource.
        let latest = try await fixture.archive.readTranscript(sessionID: fixture.source.sessionID)
        let latestSpan = try XCTUnwrap(latest.spans.first)
        let editedSpan = TranscriptSpan(
            id: latestSpan.id,
            chunkID: latestSpan.chunkID,
            frames: latestSpan.frames,
            text: "已被修改的文本内容",
            speaker: latestSpan.speaker,
            sourceRanges: latestSpan.sourceRanges,
            attribution: latestSpan.attribution,
            startsNewSpeakerTurn: latestSpan.startsNewSpeakerTurn
        )
        _ = try await fixture.archive.reviseTranscript(
            sessionID: latest.sessionID,
            expectedVersion: latest.version,
            spans: [editedSpan]
        )

        do {
            try await playback.resume()
            XCTFail("Expected staleSource after transcript text edit")
        } catch let error as ArchiveError {
            XCTAssertEqual(error, .staleSource)
        }
    }

    // MARK: - Round-1 Review Regressions (P1-1 & P2-4)

    func testEarphoneCaptureRuntimeMultiLeaseConcurrencyAndReclaim() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("MoMoEarphoneLease-\(UUID())", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let store = try RecordingStore(rootURL: root.appendingPathComponent("Recording", isDirectory: true))
        let archive = try ArchiveStore(rootURL: root.appendingPathComponent("Archive", isDirectory: true), receiverDeviceID: UUID())
        let suiteName = "com.momoagent.tests.earphone.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let settings = CaptureDeviceSettings(defaults: defaults)
        let runtime = EarphoneCaptureRuntime(
            store: store,
            archive: archive,
            deviceID: UUID(),
            sourceBuild: "lease-test",
            directory: root.appendingPathComponent("Earphone", isDirectory: true),
            settings: settings
        )

        XCTAssertFalse(runtime.isAudioSessionYielded)
        XCTAssertEqual(runtime.activeAudioSessionLeaseCount, 0)

        // Two concurrent UUID leases (e.g. transcript playback + voiceprint preview)
        async let leaseATask = runtime.acquireAudioSessionLease()
        async let leaseBTask = runtime.acquireAudioSessionLease()
        let (leaseA, leaseB) = await (leaseATask, leaseBTask)
        XCTAssertNotEqual(leaseA, leaseB)
        XCTAssertTrue(runtime.isAudioSessionYielded)
        XCTAssertEqual(runtime.activeAudioSessionLeaseCount, 2)

        // Legacy yield/reclaim must use its own separate lease slot and never clear UUID leases.
        await runtime.yieldAudioSession()
        XCTAssertEqual(runtime.activeAudioSessionLeaseCount, 3)
        runtime.reclaimAudioSession()
        XCTAssertEqual(runtime.activeAudioSessionLeaseCount, 2)
        XCTAssertTrue(runtime.isAudioSessionYielded)

        // Releasing only leaseA keeps yielded == true until leaseB also releases.
        runtime.releaseAudioSessionLease(leaseA)
        XCTAssertEqual(runtime.activeAudioSessionLeaseCount, 1)
        XCTAssertTrue(runtime.isAudioSessionYielded)

        // Duplicate release of leaseA is idempotent and does not affect leaseB.
        runtime.releaseAudioSessionLease(leaseA)
        XCTAssertEqual(runtime.activeAudioSessionLeaseCount, 1)

        // Final release restores yielded == false cleanly.
        runtime.releaseAudioSessionLease(leaseB)
        XCTAssertEqual(runtime.activeAudioSessionLeaseCount, 0)
        XCTAssertFalse(runtime.isAudioSessionYielded)
    }

    func testPlaybackLeaseBridgeSuspensionWindowStopAndRapidSwitchLeaveNoOrphanLease() async throws {
        let fixture = try await makeRecording()
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("MoMoPlaybackLeaseBridge-\(UUID())", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let store = try RecordingStore(rootURL: root.appendingPathComponent("Recording", isDirectory: true))
        let suiteName = "com.momoagent.tests.leasebridge.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let earphone = EarphoneCaptureRuntime(
            store: store,
            archive: fixture.archive,
            deviceID: UUID(),
            sourceBuild: "lease-bridge-test",
            directory: root.appendingPathComponent("Earphone", isDirectory: true),
            settings: CaptureDeviceSettings(defaults: defaults)
        )

        let probe = PlaybackSessionProbe()
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        let bridge = PlaybackEarphoneLeaseBridge()
        bridge.bind(playback: playback, earphone: earphone)
        addTeardownBlock { await playback.stop(deactivateImmediately: true) }

        // 1. play -> stop while suspended inside EarphoneCaptureRuntime.awaitYieldShutdown
        var shutdownEntered1 = expectation(description: "Yield shutdown #1 entered")
        var releaseShutdown1: CheckedContinuation<Void, Never>?
        earphone.onYieldShutdownForTesting = {
            shutdownEntered1.fulfill()
            await withCheckedContinuation { cont in
                releaseShutdown1 = cont
            }
        }

        let play1 = Task { try await playback.play(.transcript(fixture.source)) }
        await fulfillment(of: [shutdownEntered1], timeout: 5)
        XCTAssertTrue(earphone.isAudioSessionYielded)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)

        // Stop while acquireAudioSessionLease is still suspended inside awaitYieldShutdown
        await playback.stop()
        releaseShutdown1?.resume()
        do {
            try await play1.value
            XCTFail("Stopped play during yield shutdown must throw CancellationError")
        } catch is CancellationError {}
        XCTAssertFalse(earphone.isAudioSessionYielded, "play -> stop during yield shutdown must not leak an orphan lease")
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 0)

        // 2. Rapid play(A) -> play(B) while suspended inside EarphoneCaptureRuntime.awaitYieldShutdown
        shutdownEntered1 = expectation(description: "Yield shutdown #2 entered")
        var releaseShutdown2: CheckedContinuation<Void, Never>?
        earphone.onYieldShutdownForTesting = {
            shutdownEntered1.fulfill()
            await withCheckedContinuation { cont in
                releaseShutdown2 = cont
            }
        }

        let playA = Task { try await playback.play(.transcript(fixture.source)) }
        await fulfillment(of: [shutdownEntered1], timeout: 5)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)

        // Trigger a replacement play(B) while play(A) is still awaiting yield shutdown
        let playB = Task {
            try await playback.play(.recording(fixture.source.sessionID, fixture.source.generation))
        }
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1, "Fixed bridge lease ID must deduplicate rapid play(A) -> play(B)")

        releaseShutdown2?.resume()
        do {
            try await playA.value
            XCTFail("Replaced play(A) must throw CancellationError")
        } catch is CancellationError {}
        try await playB.value
        XCTAssertEqual(playback.snapshot?.state, .playing)
        XCTAssertTrue(earphone.isAudioSessionYielded)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)

        await playback.stop()
        XCTAssertFalse(earphone.isAudioSessionYielded, "Stopping after rapid play(A) -> play(B) must release the lease cleanly")
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 0)

        // 3. VoiceprintSamplePlaybackCoordinator cancelled while suspended inside awaitYieldShutdown also releases cleanly
        let vpShutdownEntered = expectation(description: "Voiceprint yield shutdown entered")
        var releaseVPShutdown: CheckedContinuation<Void, Never>?
        earphone.onYieldShutdownForTesting = {
            vpShutdownEntered.fulfill()
            await withCheckedContinuation { cont in
                releaseVPShutdown = cont
            }
        }
        let wavData = Self.makeTinyTestWAVData(durationSec: 1.0)
        let vpCoordinator = VoiceprintSamplePlaybackCoordinator(
            acquireLease: { await earphone.acquireAudioSessionLease() },
            releaseLease: { earphone.releaseAudioSessionLease($0) },
            activateSession: {},
            deactivateSession: {},
            makePlayer: { data in try AVAudioPlayer(data: data, fileTypeHint: AVFileType.wav.rawValue) },
            startPlayer: { _ in true }
        )
        vpCoordinator.toggle(id: "vp-suspend", fetchAudio: { wavData }, onFailure: { XCTFail($0) })
        await fulfillment(of: [vpShutdownEntered], timeout: 5)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)
        // Cancel while still suspended inside acquireAudioSessionLease
        vpCoordinator.toggle(id: "vp-suspend", fetchAudio: { wavData }, onFailure: { XCTFail($0) })
        releaseVPShutdown?.resume()
        let vpDeadline = ContinuousClock.now.advanced(by: .seconds(2))
        while earphone.isAudioSessionYielded && ContinuousClock.now < vpDeadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertNil(vpCoordinator.playingID)
        XCTAssertFalse(earphone.isAudioSessionYielded, "Cancelled voiceprint acquire during yield shutdown must release lease")
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 0)
    }

    func testVoiceprintPreviewHandoverFromMainPlaybackNeverDropsEarphoneLeaseToZero() async throws {
        let fixture = try await makeRecording()
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("MoMoNB2Handover-\(UUID())", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let store = try RecordingStore(rootURL: root.appendingPathComponent("Recording", isDirectory: true))
        let suiteName = "com.momoagent.tests.nb2.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let earphone = EarphoneCaptureRuntime(
            store: store,
            archive: fixture.archive,
            deviceID: UUID(),
            sourceBuild: "nb2-handover-test",
            directory: root.appendingPathComponent("Earphone", isDirectory: true),
            settings: CaptureDeviceSettings(defaults: defaults)
        )

        let probe = PlaybackSessionProbe()
        let playback = AudioPlaybackController(archive: fixture.archive, audioSession: probe.owner())
        let bridge = PlaybackEarphoneLeaseBridge()
        bridge.bind(playback: playback, earphone: earphone)
        addTeardownBlock { await playback.stop(deactivateImmediately: true) }

        try await playback.play(.transcript(fixture.source))
        XCTAssertTrue(earphone.isAudioSessionYielded)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)

        var leaseCountsDuringHandover: [Int] = []
        var yieldedDuringHandover: [Bool] = []
        let wavData = Self.makeTinyTestWAVData(durationSec: 1.0)
        let vpCoordinator = VoiceprintSamplePlaybackCoordinator(
            onBeforeActivate: {
                // Before stopping main playback, voiceprint must ALREADY hold its own lease (count == 2).
                leaseCountsDuringHandover.append(earphone.activeAudioSessionLeaseCount)
                yieldedDuringHandover.append(earphone.isAudioSessionYielded)
                await playback.stop(deactivateImmediately: true)
                // After stopping main playback, voiceprint lease still keeps count == 1 (never 0!).
                leaseCountsDuringHandover.append(earphone.activeAudioSessionLeaseCount)
                yieldedDuringHandover.append(earphone.isAudioSessionYielded)
            },
            acquireLease: { await earphone.acquireAudioSessionLease() },
            releaseLease: { earphone.releaseAudioSessionLease($0) },
            activateSession: {},
            deactivateSession: {},
            makePlayer: { data in try AVAudioPlayer(data: data, fileTypeHint: AVFileType.wav.rawValue) },
            startPlayer: { _ in true }
        )
        addTeardownBlock { vpCoordinator.stop() }

        vpCoordinator.toggle(id: "vp-handover", fetchAudio: { wavData }, onFailure: { XCTFail($0) })
        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        while vpCoordinator.playingID != "vp-handover" && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(vpCoordinator.playingID, "vp-handover")
        XCTAssertEqual(leaseCountsDuringHandover, [2, 1], "Lease count must transition 1 -> 2 -> 1 without ever hitting 0")
        XCTAssertEqual(yieldedDuringHandover, [true, true])
        XCTAssertTrue(earphone.isAudioSessionYielded)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)

        vpCoordinator.stop()
        XCTAssertFalse(earphone.isAudioSessionYielded)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 0)
    }

    func testVoiceprintCoordinatorLifecycleRacesBackgroundAndInterruptionsReleaseLease() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("MoMoVoiceprintCoord-\(UUID())", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let store = try RecordingStore(rootURL: root.appendingPathComponent("Recording", isDirectory: true))
        let archive = try ArchiveStore(rootURL: root.appendingPathComponent("Archive", isDirectory: true), receiverDeviceID: UUID())
        let suiteName = "com.momoagent.tests.vpcoord.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let earphone = EarphoneCaptureRuntime(
            store: store,
            archive: archive,
            deviceID: UUID(),
            sourceBuild: "vp-test",
            directory: root.appendingPathComponent("Earphone", isDirectory: true),
            settings: CaptureDeviceSettings(defaults: defaults)
        )

        let wavData = Self.makeTinyTestWAVData(durationSec: 1.0)
        let coordinator = VoiceprintSamplePlaybackCoordinator(
            acquireLease: { await earphone.acquireAudioSessionLease() },
            releaseLease: { earphone.releaseAudioSessionLease($0) },
            activateSession: {},
            deactivateSession: {},
            makePlayer: { data in try AVAudioPlayer(data: data, fileTypeHint: AVFileType.wav.rawValue) },
            startPlayer: { _ in true }
        )
        addTeardownBlock { coordinator.stop() }

        // 1. Double-tap while loading cancels and never leaves a dangling lease or playing state.
        var fetchAContinuation: CheckedContinuation<Data, Error>?
        coordinator.toggle(
            id: "A",
            fetchAudio: {
                try await withCheckedThrowingContinuation { cont in
                    fetchAContinuation = cont
                }
            },
            onFailure: { XCTFail("Unexpected failure: \($0)") }
        )
        XCTAssertEqual(coordinator.loadingID, "A")
        try await Task.sleep(for: .milliseconds(20))
        // Second tap while still loading cancels A
        coordinator.toggle(id: "A", fetchAudio: { wavData }, onFailure: { XCTFail($0) })
        XCTAssertNil(coordinator.loadingID)
        XCTAssertNil(coordinator.playingID)
        fetchAContinuation?.resume(returning: wavData)
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertNil(coordinator.playingID)
        XCTAssertFalse(earphone.isAudioSessionYielded)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 0)

        // 2. Rapid A -> B switch while A is still fetching: B wins, stale A releases cleanly without killing B.
        var slowFetchA: CheckedContinuation<Data, Error>?
        coordinator.toggle(
            id: "A",
            fetchAudio: {
                try await withCheckedThrowingContinuation { cont in
                    slowFetchA = cont
                }
            },
            onFailure: { XCTFail("Unexpected failure A: \($0)") }
        )
        try await Task.sleep(for: .milliseconds(20))
        coordinator.toggle(id: "B", fetchAudio: { wavData }, onFailure: { XCTFail("Unexpected failure B: \($0)") })
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(coordinator.playingID, "B")
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)
        XCTAssertTrue(earphone.isAudioSessionYielded)

        // Now complete stale A late; B must remain playing with exactly 1 active lease!
        slowFetchA?.resume(returning: wavData)
        try await Task.sleep(for: .milliseconds(40))
        XCTAssertEqual(coordinator.playingID, "B")
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)

        // 2b. Rapid A -> B -> A where attempt-1 A finishes AFTER attempt-3 A started: attempt-3 A must stay playing.
        coordinator.stop()
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 0)
        var slowFirstA: CheckedContinuation<Data, Error>?
        coordinator.toggle(
            id: "A",
            fetchAudio: {
                try await withCheckedThrowingContinuation { cont in slowFirstA = cont }
            },
            onFailure: { XCTFail("Unexpected failure A1: \($0)") }
        )
        try await Task.sleep(for: .milliseconds(15))
        coordinator.toggle(id: "B", fetchAudio: { wavData }, onFailure: { XCTFail("Unexpected failure B2: \($0)") })
        try await Task.sleep(for: .milliseconds(15))
        coordinator.toggle(id: "A", fetchAudio: { wavData }, onFailure: { XCTFail("Unexpected failure A3: \($0)") })
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(coordinator.playingID, "A")
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)
        slowFirstA?.resume(returning: wavData)
        try await Task.sleep(for: .milliseconds(40))
        XCTAssertEqual(coordinator.playingID, "A")
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 1)

        // 3. Backgrounding via scenePhase != .active stops preview and releases lease immediately.
        coordinator.handleScenePhaseChange(.background)
        XCTAssertNil(coordinator.playingID)
        XCTAssertFalse(earphone.isAudioSessionYielded)
        XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 0)

        // 4. System interruption, route loss (.oldDeviceUnavailable), and mediaServicesWereReset all stop & release lease.
        let notifications: [(Notification.Name, [AnyHashable: Any]?)] = [
            (AVAudioSession.interruptionNotification, [AVAudioSessionInterruptionTypeKey: AVAudioSession.InterruptionType.began.rawValue]),
            (AVAudioSession.routeChangeNotification, [AVAudioSessionRouteChangeReasonKey: AVAudioSession.RouteChangeReason.oldDeviceUnavailable.rawValue]),
            (AVAudioSession.mediaServicesWereResetNotification, nil),
        ]
        for (name, userInfo) in notifications {
            coordinator.toggle(id: "C", fetchAudio: { wavData }, onFailure: { XCTFail($0) })
            try await Task.sleep(for: .milliseconds(40))
            XCTAssertEqual(coordinator.playingID, "C")
            XCTAssertTrue(earphone.isAudioSessionYielded)

            NotificationCenter.default.post(name: name, object: nil, userInfo: userInfo)
            let deadline = ContinuousClock.now.advanced(by: .seconds(1))
            while (coordinator.playingID != nil || earphone.isAudioSessionYielded) && ContinuousClock.now < deadline {
                try await Task.sleep(for: .milliseconds(10))
            }
            XCTAssertNil(coordinator.playingID, "Notification \(name.rawValue) must stop preview playback")
            XCTAssertFalse(earphone.isAudioSessionYielded, "Notification \(name.rawValue) must release earphone lease")
            XCTAssertEqual(earphone.activeAudioSessionLeaseCount, 0)
        }
    }

    func testPlaybackAudioSessionEnhancedWAVCacheHitEvictionAndEnhancementOffFallback() async throws {
        let fixture = try await makeRecording()

        // 1. Enhancement enabled: play -> pause -> resume -> seek reuses cached WAV without repeated double-pass decode.
        let probeOn = PlaybackSessionProbe(enhancementEnabled: true)
        let sessionOn = probeOn.owner()
        let playbackOn = AudioPlaybackController(archive: fixture.archive, audioSession: sessionOn)
        addTeardownBlock { await playbackOn.stop(deactivateImmediately: true) }

        try await playbackOn.play(.transcript(fixture.source))
        let rendersAfterPlay = await sessionOn.enhancedRenderCount()
        let cachedAfterPlay = await sessionOn.cachedEnhancedWAVCount()
        XCTAssertEqual(rendersAfterPlay, 1)
        XCTAssertEqual(cachedAfterPlay, 1)

        await playbackOn.pause()
        try await playbackOn.resume()
        let rendersAfterResume = await sessionOn.enhancedRenderCount()
        XCTAssertEqual(rendersAfterResume, 1, "pause -> resume on same segment must hit WAV cache")

        try await playbackOn.seek(to: 1.5, continuePlaying: true)
        let rendersAfterSeek = await sessionOn.enhancedRenderCount()
        XCTAssertEqual(rendersAfterSeek, 1, "seek within same segment must hit WAV cache")

        // NB4: Releasing hardware AVAudioSession immediately (e.g. pause/seek while Bluetooth earphone capture is active)
        // must NOT evict the in-memory WAV cache so resuming/seeking the same segment remains a cache hit.
        await playbackOn.pause()
        playbackOn.deactivateHardwareSessionImmediately()
        let cachedAfterHardwareDeactivate = await sessionOn.cachedEnhancedWAVCount()
        XCTAssertEqual(cachedAfterHardwareDeactivate, 1, "deactivateHardwareSessionImmediately must keep WAV cache warm")
        try await playbackOn.resume()
        let rendersAfterHardwareReclaimResume = await sessionOn.enhancedRenderCount()
        XCTAssertEqual(rendersAfterHardwareReclaimResume, 1, "resume after hardware session release must still hit WAV cache")

        // Explicit cache clear / full stop(deactivateImmediately: true) releases the WAV cache cleanly.
        sessionOn.clearEnhancedWAVCache()
        let cachedAfterExplicitClear = await sessionOn.cachedEnhancedWAVCount()
        XCTAssertEqual(cachedAfterExplicitClear, 0, "clearEnhancedWAVCache must clear WAV cache")

        // Replaying after cache clear renders fresh once, and stop(deactivateImmediately: true) also clears cache.
        try await playbackOn.play(.transcript(fixture.source))
        let rendersAfterClearAndReplay = await sessionOn.enhancedRenderCount()
        XCTAssertEqual(rendersAfterClearAndReplay, 2)
        await playbackOn.stop(deactivateImmediately: true)
        let cachedAfterFullStop = await sessionOn.cachedEnhancedWAVCount()
        XCTAssertEqual(cachedAfterFullStop, 0, "stop(deactivateImmediately: true) must clear WAV cache")

        // 2. Enhancement disabled override: plays raw audio cleanly with zero DSP renders and zero WAV cache usage.
        let probeOff = PlaybackSessionProbe(enhancementEnabled: false)
        let sessionOff = probeOff.owner()
        let playbackOff = AudioPlaybackController(archive: fixture.archive, audioSession: sessionOff)
        addTeardownBlock { await playbackOff.stop(deactivateImmediately: true) }

        try await playbackOff.play(.transcript(fixture.source))
        XCTAssertEqual(playbackOff.snapshot?.state, .playing)
        let rendersWhenOff = await sessionOff.enhancedRenderCount()
        let cachedWhenOff = await sessionOff.cachedEnhancedWAVCount()
        XCTAssertEqual(rendersWhenOff, 0, "Disabled enhancement override must skip DSP rendering")
        XCTAssertEqual(cachedWhenOff, 0)
        await playbackOff.stop(deactivateImmediately: true)
    }

    private static func makeTinyTestWAVData(durationSec: Double, sampleRate: Int = 16_000) -> Data {
        let frameCount = Int(Double(sampleRate) * durationSec)
        let pcmByteCount = frameCount * 2
        var wav = Data(capacity: 44 + pcmByteCount)
        func appendASCII(_ s: String) { wav.append(contentsOf: s.utf8) }
        func appendU32(_ v: UInt32) { var le = v.littleEndian; withUnsafeBytes(of: &le) { wav.append(contentsOf: $0) } }
        func appendU16(_ v: UInt16) { var le = v.littleEndian; withUnsafeBytes(of: &le) { wav.append(contentsOf: $0) } }
        appendASCII("RIFF")
        appendU32(UInt32(36 + pcmByteCount))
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
        appendU32(UInt32(pcmByteCount))
        for i in 0..<frameCount {
            var sample = Int16(sin(Double(i) * 2.0 * .pi * 440.0 / Double(sampleRate)) * 4_000).littleEndian
            withUnsafeBytes(of: &sample) { wav.append(contentsOf: $0) }
        }
        return wav
    }

    func makeRecording(frames: FrameRange? = nil) async throws -> (archive: ArchiveStore, source: SourceReference, audioURL: URL) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("MoMoPlayback-\(UUID())", isDirectory: true)
        let runID = UUID()
        let archive = try ArchiveStore(rootURL: root, receiverDeviceID: UUID())
        let controls = try ControlInbox(directory: root.appendingPathComponent("Controls", isDirectory: true))
        let fixture = PhoneUITestConfiguration(runID: runID, rootURL: root, importFixture: true)
        let bundle = Bundle(for: AudioPlaybackIntegrationTests.self)
        try fixture.stage(in: archive, controls: controls, bundle: bundle)
        let received = try await archive.processInbox()
        XCTAssertEqual(received.count, 1)
        guard let result = received.first, case .accepted = try result.result.get() else {
            throw PlaybackFixtureError.notAccepted
        }
        let claimed = try await archive.claimAnalysisJob(configurationHash: "native-playback-fixture")
        let ticket = try XCTUnwrap(claimed)
        let audio = try AVAudioFile(forReading: ticket.audioURL)
        XCTAssertGreaterThan(Double(audio.length) / audio.processingFormat.sampleRate, 3)
        XCTAssertEqual(try ContentHash.sha256(fileAt: ticket.audioURL), ticket.manifest.audioSHA256)
        let document = try await archive.commitTranscript(ticket: ticket, spans: [
            TranscriptSpan(chunkID: ticket.chunkID, frames: frames ?? ticket.manifest.frames,
                           text: "回放测试夹具，不代表自动转写结果。")
        ])
        let span = try XCTUnwrap(document.spans.first)
        let location = XCTAttachment(string: "Playback-only fixture; no ASR. Evidence directory: \(root.path)")
        location.name = "playback-evidence-directory"
        location.lifetime = .keepAlways
        add(location)
        return (archive, document.source(for: span), ticket.audioURL)
    }
}

private enum PlaybackFixtureError: Error { case notAccepted }

/// Test gates wrap real AVAudioSession operations; successful activation is never faked.
private final class PlaybackSessionProbe: @unchecked Sendable {
    enum Operation: Equatable { case activate, deactivate }
    enum Failure: Error { case activation, gateTimedOut }
    let activationEntered = XCTestExpectation(description: "Blocking activation entered")
    let deactivationEntered = XCTestExpectation(description: "Blocking deactivation entered")
    let preparationEntered = XCTestExpectation(description: "Real player prepared before blocked completion")
    let playbackStarted = XCTestExpectation(description: "Native player started")
    private let activationGate = DispatchSemaphore(value: 0)
    private let deactivationGate = DispatchSemaphore(value: 0)
    private let preparationGate = DispatchSemaphore(value: 0)
    private let lock = NSLock()
    private let blockActivation: Bool
    private let blockDeactivation: Bool
    private let failActivation: Bool
    private let blockPreparation: Bool
    private let enhancementEnabled: Bool
    private var recorded: [Operation] = []
    private var mainThread = false
    private var preparedPlayers = 0
    private var startedPlayers = 0
    private var startPositions: [TimeInterval] = []

    init(blockActivation: Bool = false, blockDeactivation: Bool = false,
         failActivation: Bool = false, blockPreparation: Bool = false,
         enhancementEnabled: Bool = true) {
        self.blockActivation = blockActivation
        self.blockDeactivation = blockDeactivation
        self.failActivation = failActivation
        self.blockPreparation = blockPreparation
        self.enhancementEnabled = enhancementEnabled
        playbackStarted.assertForOverFulfill = false
    }

    var operations: [Operation] { lock.withLock { recorded } }
    var ranOnMainThread: Bool { lock.withLock { mainThread } }
    var preparations: Int { lock.withLock { preparedPlayers } }
    var playbackStarts: Int { lock.withLock { startedPlayers } }
    var positionsAtStart: [TimeInterval] { lock.withLock { startPositions } }
    func releaseActivation() { activationGate.signal() }
    func releaseDeactivation() { deactivationGate.signal() }
    func releasePreparation() { preparationGate.signal() }

    func owner() -> PlaybackAudioSession {
        PlaybackAudioSession(activate: { [self] in try activate() },
                             deactivate: { [self] in try deactivate() },
                             prepare: { [self] in try prepare($0) },
                             start: { [self] in start($0) },
                             enhancementEnabled: { [self] in enhancementEnabled })
    }

    private func record(_ operation: Operation) -> Bool {
        lock.withLock {
            let first = !recorded.contains(operation)
            recorded.append(operation)
            mainThread = mainThread || Thread.isMainThread
            return first
        }
    }

    private func activate() throws {
        let first = record(.activate)
        if first, blockActivation {
            activationEntered.fulfill()
            guard activationGate.wait(timeout: .now() + 5) == .success else { throw Failure.gateTimedOut }
        }
        let session = AVAudioSession.sharedInstance()
        try session.setCategory(.playback, mode: .spokenAudio)
        try session.setActive(true)
        if first, failActivation { throw Failure.activation }
    }

    private func deactivate() throws {
        let first = record(.deactivate)
        if first, blockDeactivation {
            deactivationEntered.fulfill()
            guard deactivationGate.wait(timeout: .now() + 5) == .success else { throw Failure.gateTimedOut }
        }
        try AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    private func prepare(_ player: AVAudioPlayer) throws -> Bool {
        let first = lock.withLock {
            preparedPlayers += 1
            mainThread = mainThread || Thread.isMainThread
            return preparedPlayers == 1
        }
        let prepared = player.prepareToPlay()
        if first, blockPreparation {
            preparationEntered.fulfill()
            guard preparationGate.wait(timeout: .now() + 5) == .success else { throw Failure.gateTimedOut }
        }
        return prepared
    }

    private func start(_ player: AVAudioPlayer) -> Bool {
        lock.withLock {
            startedPlayers += 1
            startPositions.append(player.currentTime)
            mainThread = mainThread || Thread.isMainThread
        }
        let started = player.play()
        if started { playbackStarted.fulfill() }
        return started
    }
}
