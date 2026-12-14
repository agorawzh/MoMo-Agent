import Foundation
import Testing
import MoMoContracts
@testable import MoMoArchive

struct MacAudioUploadStoreTests {
    /// Slice 1 (iPhone side): Out-of-order Watch chunk arrival MUST preserve immutable `manifest.sequence`
    /// rather than dynamically renumbering via ROW_NUMBER() when earlier chunks arrive later.
    @Test func outOfOrderArrivalKeepsImmutableManifestSequence() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let baseTime = Date()

        // Minute 2 (sequence = 1) arrives BEFORE minute 1 (sequence = 0)
        let chunk2ID = UUID()
        let env2 = try fixture.envelope(
            chunkID: chunk2ID,
            startFrame: 16_000,
            frameCount: 16_000,
            sequence: 1,
            sealedAt: baseTime.addingTimeInterval(60)
        )
        _ = try await store.commitReceivedChunk(try fixture.deliver(env2, to: store))

        let pendingFirst = try await store.pendingMacAudioUploads(limit: 8)
        #expect(pendingFirst.count == 1)
        #expect(pendingFirst[0].chunkID == chunk2ID)
        #expect(pendingFirst[0].chunkSeq == 1, "Out-of-order chunk must keep its immutable manifest.sequence (1), not 0")

        // Minute 1 (sequence = 0) arrives later
        let chunk1ID = UUID()
        let env1 = try fixture.envelope(
            chunkID: chunk1ID,
            startFrame: 0,
            frameCount: 16_000,
            sequence: 0,
            sealedAt: baseTime
        )
        _ = try await store.commitReceivedChunk(try fixture.deliver(env1, to: store))

        let pendingBoth = try await store.pendingMacAudioUploads(limit: 8)
        let seqByID = Dictionary(uniqueKeysWithValues: pendingBoth.map { ($0.chunkID, $0.chunkSeq) })
        #expect(seqByID[chunk1ID] == 0)
        #expect(seqByID[chunk2ID] == 1)
    }

    /// Slice 4: Caching a partial Mac transcript covering only chunk 1 of a 3-chunk recording
    /// MUST NOT prematurely mark uploaded chunks 2 and 3 as complete in `transcription_jobs`.
    @Test func partialTranscriptDoesNotPrematurelyCompleteUntranscribedChunks() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let baseAnchor = Date(timeIntervalSince1970: 1_790_000_000)

        var chunkIDs: [UUID] = []
        for idx in 0..<3 {
            let cid = UUID()
            chunkIDs.append(cid)
            let env = try fixture.envelope(
                chunkID: cid,
                startFrame: Int64(idx * 16_000),
                frameCount: 16_000,
                sequence: Int64(idx),
                sealedAt: baseAnchor.addingTimeInterval(Double(idx + 1))
            )
            _ = try await store.commitReceivedChunk(try fixture.deliver(env, to: store))
            try await store.markMacAudioChunkUploaded(
                chunkID: cid,
                remoteSHA256: env.manifest.audioSHA256,
                remoteSourceID: "\(store.libraryInstanceID.uuidString.lowercased())/\(fixture.sessionID.uuidString.lowercased())"
            )
        }

        // Mac has only transcribed chunk 0 so far (0..0.9s); chunks 1 and 2 are still queued on Mac!
        try await store.cacheMacRemoteTranscript(
            sessionID: fixture.sessionID,
            spans: [
                MacRemoteTranscriptSpanInput(
                    id: UUID(),
                    text: "第一段话刚转完。",
                    recordedAt: baseAnchor.addingTimeInterval(0.1),
                    endAt: baseAnchor.addingTimeInterval(0.9),
                    speaker: "我",
                    isOwner: true,
                    timezoneOffset: 28_800
                )
            ],
            macGeneration: 1,
            macVersion: 2
        )

        // Chunks 1 and 2 MUST remain unsettled so AudioUploadCoordinator keeps polling batch-status for them!
        let unsettled = Set(try await store.uploadedUnsettledMacAudioChunkIDs(limit: 16))
        #expect(!unsettled.contains(chunkIDs[0]), "Chunk 0 covered by transcript should be settled")
        #expect(unsettled.contains(chunkIDs[1]), "Chunk 1 not yet transcribed must stay unsettled")
        #expect(unsettled.contains(chunkIDs[2]), "Chunk 2 not yet transcribed must stay unsettled")

        _ = try await store.markMacAudioChunksStatus([chunkIDs[1]: "failed"])
        let waiting = try await store.uploadedUnsettledMacAudioChunkIDs(limit: 16)
        #expect(!waiting.contains(chunkIDs[1]))
        let retry = try await store.uploadedUnsettledMacAudioChunks(limit: 16, now: Date().addingTimeInterval(310))
        #expect(retry.contains { $0.chunkID == chunkIDs[1] && $0.wasFailed })
        let resumed = try await store.markMacAudioChunksStatus([chunkIDs[1]: "processing"])
        #expect(resumed == 1)
        #expect(try await store.uploadedUnsettledMacAudioChunkIDs().contains(chunkIDs[1]))

        // Once Mac batch-status explicitly reports silent/done for chunks 1 and 2, they settle cleanly.
        let changed = try await store.markMacAudioChunksStatus([chunkIDs[1]: "silent", chunkIDs[2]: "done"])
        #expect(changed == 2)
        let unsettledAfter = try await store.uploadedUnsettledMacAudioChunkIDs(limit: 16)
        #expect(unsettledAfter.isEmpty)
    }

    /// Slice 2 (Archive side): Transient failures enter exponential backoff and permanent failures
    /// never head-of-line block older healthy chunks.
    @Test func backoffAndPermanentFailuresDoNotBlockHealthyChunks() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let t0 = Date(timeIntervalSince1970: 1_790_000_000)

        let olderID = UUID()
        let newestTransientID = UUID()
        let newestPermanentID = UUID()

        let envOlder = try fixture.envelope(chunkID: olderID, startFrame: 0, frameCount: 16_000, sequence: 0, sealedAt: t0)
        let envTrans = try fixture.envelope(chunkID: newestTransientID, startFrame: 16_000, frameCount: 16_000, sequence: 1, sealedAt: t0.addingTimeInterval(60))
        let envPerm = try fixture.envelope(chunkID: newestPermanentID, startFrame: 32_000, frameCount: 16_000, sequence: 2, sealedAt: t0.addingTimeInterval(120))

        for env in [envOlder, envTrans, envPerm] {
            _ = try await store.commitReceivedChunk(try fixture.deliver(env, to: store))
        }

        // Permanent failure on newest chunk + transient failure on second-newest
        try await store.markMacAudioChunkFailed(chunkID: newestPermanentID, error: "HTTP 422 corrupt", permanent: true, now: t0)
        try await store.markMacAudioChunkFailed(chunkID: newestTransientID, error: "HTTP 503", permanent: false, now: t0, retryDelay: 30)

        // Immediately after failure (t0 + 1s): ONLY older healthy chunk is eligible!
        let eligibleNow = try await store.pendingMacAudioUploads(limit: 8, now: t0.addingTimeInterval(1))
        #expect(eligibleNow.map(\.chunkID) == [olderID])

        // After 31s backoff expires: transient chunk becomes eligible again; permanent chunk stays skipped!
        let eligibleLater = try await store.pendingMacAudioUploads(limit: 8, now: t0.addingTimeInterval(31))
        #expect(eligibleLater.map(\.chunkID) == [newestTransientID, olderID])

        // Resetting transient backoff immediately revives transient chunk without reviving permanent chunk.
        try await store.markMacAudioChunkFailed(chunkID: newestTransientID, error: "HTTP 503", permanent: false, now: t0.addingTimeInterval(31), retryDelay: 600)
        #expect(try await store.pendingMacAudioUploads(limit: 8, now: t0.addingTimeInterval(32)).map(\.chunkID) == [olderID])
        try await store.resetTransientMacAudioUploadBackoff()
        #expect(try await store.pendingMacAudioUploads(limit: 8, now: t0.addingTimeInterval(32)).map(\.chunkID) == [newestTransientID, olderID])

        let counts = try await store.macAudioUploadCounts()
        #expect(counts.pending == 1)
        #expect(counts.failed == 1)
        #expect(counts.permanentFailed == 1)
    }

    /// Slice 5 (Archive side): Synced Mac source revisions persist across ArchiveStore restarts.
    @Test func syncedSourceRevisionsPersistAcrossRestart() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        try await store.setMacSyncedSourceRevision(sourceID: "lib/sess1", revision: "1:4:abc:0")
        let reopened = try fixture.store()
        #expect(try await reopened.macSyncedSourceRevisions() == ["lib/sess1": "1:4:abc:0"])
        try await reopened.clearMacSyncedSourceRevisions()
        #expect(try await reopened.macSyncedSourceRevisions().isEmpty)
    }

    /// Legacy already-transcribed historical chunks (complete with no upload row) MUST NOT be
    /// automatically backfilled on upgrade, while untranscribed chunks and explicitly re-queued chunks upload.
    @Test func legacyAlreadyTranscribedChunksAreNotAutoBackfilled() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let t0 = Date(timeIntervalSince1970: 1_790_000_000)

        let untranscribed = UUID()
        let legacyComplete = UUID()
        let legacySilent = UUID()
        let envNew = try fixture.envelope(chunkID: untranscribed, startFrame: 0, frameCount: 16_000, sequence: 0, sealedAt: t0)
        let envDone = try fixture.envelope(chunkID: legacyComplete, startFrame: 16_000, frameCount: 16_000, sequence: 1, sealedAt: t0.addingTimeInterval(60))
        let envSilent = try fixture.envelope(chunkID: legacySilent, startFrame: 32_000, frameCount: 16_000, sequence: 2, sealedAt: t0.addingTimeInterval(120))
        for env in [envNew, envDone, envSilent] {
            _ = try await store.commitReceivedChunk(try fixture.deliver(env, to: store))
        }

        // Simulate legacy on-device ASR having already settled envDone & envSilent before upgrading.
        _ = try await store.markMacAudioChunksStatus([legacyComplete: "done", legacySilent: "silent"])

        let ordered = try await store.pendingMacAudioUploads(limit: 8)
        #expect(ordered.map(\.chunkID) == [untranscribed])
        let counts = try await store.macAudioUploadCounts()
        #expect(counts.pending == 1)

        // Explicitly re-queuing a previously uploaded chunk (e.g. after Mac DB reset) still uploads even if complete.
        try await store.markMacAudioChunkUploaded(chunkID: legacyComplete, remoteSHA256: envDone.manifest.audioSHA256, remoteSourceID: "lib/sess")
        let requeued = try await store.requeueMissingRemoteMacAudioChunks([legacyComplete])
        #expect(requeued == 1)
        let afterRequeue = try await store.pendingMacAudioUploads(limit: 8)
        #expect(afterRequeue.map(\.chunkID) == [untranscribed, legacyComplete])
    }

    /// Reclaiming locally uploaded Mac audio frees older settled chunks while protecting recent,
    /// unuploaded, or unsettled chunks, and keeps playback timelines playable via Mac streaming.
    @Test func pruneUploadedMacAudioReclaimsOldSettledChunksAndPreservesRemotePlaybackAvailability() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let now = Date(timeIntervalSince1970: 1_795_000_000)

        let oldUploadedSettled = UUID()
        let recentUploadedSettled = UUID()
        let oldUploadedUnsettled = UUID()
        let oldUnuploadedSettled = UUID()

        let envs = [
            try fixture.envelope(chunkID: oldUploadedSettled, startFrame: 0, frameCount: 16_000, sequence: 0, sealedAt: now.addingTimeInterval(-7200)),
            try fixture.envelope(chunkID: recentUploadedSettled, startFrame: 16_000, frameCount: 16_000, sequence: 1, sealedAt: now.addingTimeInterval(-600)),
            try fixture.envelope(chunkID: oldUploadedUnsettled, startFrame: 32_000, frameCount: 16_000, sequence: 2, sealedAt: now.addingTimeInterval(-7200)),
            try fixture.envelope(chunkID: oldUnuploadedSettled, startFrame: 48_000, frameCount: 16_000, sequence: 3, sealedAt: now.addingTimeInterval(-7200)),
        ]
        for env in envs {
            guard case .accepted(let receipt) = try await store.commitReceivedChunk(try fixture.deliver(env, to: store)) else {
                Issue.record("Expected accepted chunk")
                return
            }
            try await store.applyReceipt(ReceiptApplied(receipt: receipt))
        }
        try await store.markMacAudioChunkUploaded(chunkID: oldUploadedSettled, remoteSHA256: envs[0].manifest.audioSHA256, remoteSourceID: "lib/s")
        try await store.markMacAudioChunkUploaded(chunkID: recentUploadedSettled, remoteSHA256: envs[1].manifest.audioSHA256, remoteSourceID: "lib/s")
        try await store.markMacAudioChunkUploaded(chunkID: oldUploadedUnsettled, remoteSHA256: envs[2].manifest.audioSHA256, remoteSourceID: "lib/s")
        _ = try await store.markMacAudioChunksStatus([
            oldUploadedSettled: "done",
            recentUploadedSettled: "done",
            oldUnuploadedSettled: "done",
        ])

        let reclaimed = try await store.pruneUploadedMacAudio(keepRecentSeconds: 3600, maxUploadedLocalBytes: 128 * 1024 * 1024, limit: 16, now: now)
        #expect(reclaimed == [oldUploadedSettled], "Only old + uploaded + settled chunk should be reclaimed locally")

        // Recording remains playable via Mac streaming even though oldUploadedSettled was removed from local disk!
        let summary = try await store.recordingSummary(sessionID: fixture.sessionID)
        #expect(summary.audioState == .available)
        let timeline = try await store.playbackTimeline(sessionID: fixture.sessionID, expectedGeneration: 0)
        let reclaimedPart = try #require(timeline.parts.first { $0.manifest.chunkID == oldUploadedSettled })
        #expect(reclaimedPart.audioAvailable == true)
        #expect(reclaimedPart.remoteMacAvailable == true)
        let localPart = try #require(timeline.parts.first { $0.manifest.chunkID == recentUploadedSettled })
        #expect(localPart.audioAvailable == true)
        #expect(localPart.remoteMacAvailable == false)

        let versions = try await store.localSessionVersions()
        let v = try #require(versions[fixture.sessionID])
        #expect(v.generation == 0)
        #expect(v.transcriptVersion == 0)
    }

    @Test func legacyFailedChunksAreRecheckedAndResettableForRetry() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let t0 = Date(timeIntervalSince1970: 1_796_000_000)

        let chunkID = UUID()
        let env = try fixture.envelope(chunkID: chunkID, startFrame: 0, frameCount: 16_000, sequence: 0, sealedAt: t0)
        _ = try await store.commitReceivedChunk(try fixture.deliver(env, to: store))
        // Simulate a legacy failed chunk (error_code != 'mac_transcription_failed')
        let ticket = try #require(try await store.claimAnalysisJob(configurationHash: "legacy-asr"))
        try await store.failAnalysis(ticket: ticket, errorCode: "speech_processing", retryable: false)
        try await store.markMacAudioChunkUploaded(chunkID: chunkID, remoteSHA256: env.manifest.audioSHA256, remoteSourceID: "lib/s")

        // Must be returned by uploadedUnsettledMacAudioChunks even when error_code != 'mac_transcription_failed'
        let unsettled = try await store.uploadedUnsettledMacAudioChunks(limit: 16, now: t0)
        #expect(unsettled.map(\.chunkID) == [chunkID])
        #expect(unsettled.first?.wasFailed == true)

        // Marking "pending" when Mac resumes/requeues must clear the legacy failed state
        let reopened = try await store.markMacAudioChunksStatus([chunkID: "pending"])
        #expect(reopened == 1)

        // Marking "failed" sets 5-min recheck backoff; manual resetFailedMacAudioChunksForRetry clears it immediately
        _ = try await store.markMacAudioChunksStatus([chunkID: "failed"])
        let deferred = try await store.uploadedUnsettledMacAudioChunks(limit: 16, now: Date())
        #expect(deferred.isEmpty)

        let resetCount = try await store.resetFailedMacAudioChunksForRetry(sessionID: fixture.sessionID)
        #expect(resetCount == 1)
        let afterReset = try await store.uploadedUnsettledMacAudioChunks(limit: 16, now: Date())
        #expect(afterReset.map(\.chunkID) == [chunkID])
        #expect(afterReset.first?.wasFailed == false)
    }

    @Test func uploadCountsCacheHitsOnSteadyStateAndInvalidatesOnMutation() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let t0 = Date(timeIntervalSince1970: 1_797_000_000)

        let chunkID = UUID()
        let env = try fixture.envelope(chunkID: chunkID, startFrame: 0, frameCount: 16_000, sequence: 0, sealedAt: t0)
        _ = try await store.commitReceivedChunk(try fixture.deliver(env, to: store))

        let first = try await store.macAudioUploadCounts()
        let second = try await store.macAudioUploadCounts()
        #expect(first == second)
        #expect(first.pending == 1 && first.uploaded == 0)
        #expect(await store.macAudioUploadCountsQueryCount == 1, "Repeated steady-state polls must hit revision cache")

        try await store.markMacAudioChunkFailed(chunkID: chunkID, error: "HTTP 503", permanent: false, now: t0)
        let afterFail = try await store.macAudioUploadCounts()
        #expect(afterFail.pending == 0 && afterFail.failed == 1)
        #expect(await store.macAudioUploadCountsQueryCount == 2)

        try await store.markMacAudioChunkUploaded(chunkID: chunkID, remoteSHA256: env.manifest.audioSHA256, remoteSourceID: "lib/s")
        let afterUpload = try await store.macAudioUploadCounts()
        #expect(afterUpload.uploaded == 1 && afterUpload.failed == 0)
        #expect(await store.macAudioUploadCountsQueryCount == 3)
        #expect(try await store.macAuthoritativeSessionIDs() == [fixture.sessionID])
    }

    @Test func binarySearchRemoteTranscriptSpanMappingMatchesExactChunkBoundaries() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let baseAnchor = Date(timeIntervalSince1970: 1_790_000_000)

        var chunkIDs: [UUID] = []
        for idx in 0..<4 {
            let cid = UUID()
            chunkIDs.append(cid)
            let env = try fixture.envelope(
                chunkID: cid,
                startFrame: Int64(idx * 16_000),
                frameCount: 16_000,
                sequence: Int64(idx),
                sealedAt: baseAnchor.addingTimeInterval(Double(idx + 1))
            )
            _ = try await store.commitReceivedChunk(try fixture.deliver(env, to: store))
            try await store.markMacAudioChunkUploaded(chunkID: cid, remoteSHA256: env.manifest.audioSHA256, remoteSourceID: "lib/s")
        }

        let sBefore = UUID(), sExact1 = UUID(), sMid2 = UUID(), sAfter = UUID()
        try await store.cacheMacRemoteTranscript(
            sessionID: fixture.sessionID,
            spans: [
                MacRemoteTranscriptSpanInput(id: sBefore, text: "早于首块", recordedAt: baseAnchor.addingTimeInterval(-0.5), endAt: baseAnchor.addingTimeInterval(0.2)),
                MacRemoteTranscriptSpanInput(id: sExact1, text: "恰好第二块边界", recordedAt: baseAnchor.addingTimeInterval(1.0), endAt: baseAnchor.addingTimeInterval(1.5)),
                MacRemoteTranscriptSpanInput(id: sMid2, text: "第三块中间", recordedAt: baseAnchor.addingTimeInterval(2.4), endAt: baseAnchor.addingTimeInterval(2.8)),
                MacRemoteTranscriptSpanInput(id: sAfter, text: "末尾之后", recordedAt: baseAnchor.addingTimeInterval(9.0), endAt: baseAnchor.addingTimeInterval(9.5)),
            ],
            macGeneration: 0,
            macVersion: 1
        )
        let doc = try await store.readTranscript(sessionID: fixture.sessionID)
        let byID = Dictionary(uniqueKeysWithValues: doc.spans.map { ($0.id, $0.chunkID) })
        #expect(byID[sBefore] == chunkIDs[0])
        #expect(byID[sExact1] == chunkIDs[1])
        #expect(byID[sMid2] == chunkIDs[2])
        #expect(byID[sAfter] == chunkIDs[3])
    }

    @Test func partialIndexUploadQueriesScaleAndMatchExactCountsAndUnsettledStatus() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let base = Date(timeIntervalSince1970: 1_798_000_000)

        // Seed 60 settled/uploaded chunks + 2 pending + 1 failed-due + 1 failed-in-backoff + 1 uploaded-unsettled.
        var settledIDs: [UUID] = []
        for idx in 0..<60 {
            let cid = UUID()
            settledIDs.append(cid)
            let env = try fixture.envelope(
                chunkID: cid,
                startFrame: Int64(idx * 16_000),
                frameCount: 16_000,
                sequence: Int64(idx),
                sealedAt: base.addingTimeInterval(Double(idx))
            )
            _ = try await store.commitReceivedChunk(try fixture.deliver(env, to: store))
            try await store.markMacAudioChunkUploaded(chunkID: cid, remoteSHA256: env.manifest.audioSHA256, remoteSourceID: "lib/s")
        }
        _ = try await store.markMacAudioChunksStatus(Dictionary(uniqueKeysWithValues: settledIDs.map { ($0, "done") }))

        let pendingA = UUID(), pendingB = UUID(), failedDue = UUID(), failedLater = UUID(), unsettled = UUID()
        let extras: [(UUID, Int64, TimeInterval)] = [
            (pendingA, 60, 100), (pendingB, 61, 101), (failedDue, 62, 102), (failedLater, 63, 103), (unsettled, 64, 104)
        ]
        var extraSHAs: [UUID: String] = [:]
        for (cid, seq, offset) in extras {
            let env = try fixture.envelope(
                chunkID: cid,
                startFrame: seq * 16_000,
                frameCount: 16_000,
                sequence: seq,
                sealedAt: base.addingTimeInterval(offset)
            )
            extraSHAs[cid] = env.manifest.audioSHA256
            _ = try await store.commitReceivedChunk(try fixture.deliver(env, to: store))
        }
        try await store.markMacAudioChunkFailed(chunkID: failedDue, error: "timeout", permanent: false, now: base.addingTimeInterval(100), retryDelay: 5)
        try await store.markMacAudioChunkFailed(chunkID: failedLater, error: "timeout", permanent: false, now: base.addingTimeInterval(100), retryDelay: 600)
        try await store.markMacAudioChunkUploaded(chunkID: unsettled, remoteSHA256: extraSHAs[unsettled]!, remoteSourceID: "lib/s")

        let queryNow = base.addingTimeInterval(120)
        let pending = try await store.pendingMacAudioUploads(limit: 16, now: queryNow)
        #expect(Set(pending.map(\.chunkID)) == [pendingA, pendingB, failedDue])
        #expect(!pending.map(\.chunkID).contains(failedLater))

        let counts = try await store.macAudioUploadCounts()
        #expect(counts.pending == 2)
        #expect(counts.failed == 2)
        #expect(counts.uploaded == 61)
        #expect(counts.permanentFailed == 0)

        let unsettledRows = try await store.uploadedUnsettledMacAudioChunks(limit: 16, now: queryNow)
        #expect(unsettledRows.map(\.chunkID) == [unsettled])

        // Verify partial indexes exist and SQLite drives from them without full-scanning `chunks`.
        let db = try ArchiveDatabase(url: store.rootURL.appendingPathComponent("Library/Application Support/MoMoAgent/archive.sqlite"))
        let indexNames = Set(try db.rows("SELECT name FROM sqlite_master WHERE type='index'").compactMap { $0.string(0) })
        #expect(indexNames.contains("transcription_jobs_incomplete"))
        #expect(indexNames.contains("mac_audio_uploads_actionable"))
        let pendingPlan = try db.rows("""
            EXPLAIN QUERY PLAN
            WITH candidates(chunk_id) AS MATERIALIZED (
                SELECT chunk_id FROM mac_audio_uploads
                WHERE upload_state IN ('pending', 'failed')
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                UNION
                SELECT chunk_id FROM transcription_jobs
                WHERE state != 'complete'
            )
            SELECT c.id FROM candidates cand
            CROSS JOIN chunks c ON c.id = cand.chunk_id
            CROSS JOIN sessions s ON s.id = c.session_id
            LEFT JOIN mac_audio_uploads u ON u.chunk_id = c.id
            LEFT JOIN transcription_jobs j ON j.chunk_id = c.id
            WHERE s.deleted = 0 AND c.retention = 'present'
            """, [.double(queryNow.timeIntervalSince1970)]).compactMap { $0.string(3) }
        #expect(!pendingPlan.contains(where: { $0 == "SCAN c" || $0.hasPrefix("SCAN chunks") }),
                "pendingMacAudioUploads must drive from partial indexes, got plan: \(pendingPlan)")
        #expect(pendingPlan.contains(where: { $0.contains("mac_audio_uploads_actionable") }),
                "pendingMacAudioUploads must use mac_audio_uploads_actionable, got plan: \(pendingPlan)")
        #expect(pendingPlan.contains(where: { $0.contains("transcription_jobs_incomplete") }),
                "pendingMacAudioUploads must use transcription_jobs_incomplete, got plan: \(pendingPlan)")
    }

    @Test func restoreMacRemoteSessionRestoresTranscriptAndPlaybackMetadataWithoutReupload() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let oldLibraryID = UUID()
        let playableSessionID = UUID()
        let textOnlySessionID = UUID()
        let remoteChunkID1 = UUID()
        let remoteChunkID2 = UUID()
        let span1 = UUID(), span2 = UUID(), span3 = UUID()
        let baseDate = Date(timeIntervalSince1970: 1_796_860_800) // 2026-12-10 08:00:00 +0800
        let tz = 28_800

        // 1. Restore historical session WITH remote audio chunks stored on Mac.
        let playableRemoteID = "\(oldLibraryID.uuidString.lowercased())/\(playableSessionID.uuidString.lowercased())"
        try await store.restoreMacRemoteSession(
            sessionID: playableSessionID,
            remoteSourceID: playableRemoteID,
            spans: [
                MacRemoteTranscriptSpanInput(id: span1, text: "早会确认周报功能", recordedAt: baseDate, endAt: baseDate.addingTimeInterval(3.0), speaker: "我", isOwner: true, timezoneOffset: tz),
                MacRemoteTranscriptSpanInput(id: span2, text: "下午发 TestFlight", recordedAt: baseDate.addingTimeInterval(12.0), endAt: baseDate.addingTimeInterval(15.0), speaker: "小王", isOwner: false, timezoneOffset: tz),
            ],
            remoteAudioChunks: [
                MacRemoteAudioChunkInput(chunkID: remoteChunkID1, sequence: 0, recordedAt: baseDate, durationSeconds: 10.0, codec: "aac", byteCount: 24_000, existsOnMac: true),
                MacRemoteAudioChunkInput(chunkID: remoteChunkID2, sequence: 1, recordedAt: baseDate.addingTimeInterval(10.0), durationSeconds: 10.0, codec: "aac", byteCount: 22_000, existsOnMac: true),
            ],
            macGeneration: 2,
            macVersion: 5
        )

        // 2. Restore older transcript-only session (no audio chunks on Mac).
        let textOnlyRemoteID = "\(oldLibraryID.uuidString.lowercased())/\(textOnlySessionID.uuidString.lowercased())"
        let earlierDate = baseDate.addingTimeInterval(-3600)
        try await store.restoreMacRemoteSession(
            sessionID: textOnlySessionID,
            remoteSourceID: textOnlyRemoteID,
            spans: [
                MacRemoteTranscriptSpanInput(id: span3, text: "早期仅文字归档记录", recordedAt: earlierDate, endAt: earlierDate.addingTimeInterval(4.0), speaker: "我", isOwner: true, timezoneOffset: tz),
            ],
            remoteAudioChunks: [],
            macGeneration: 1,
            macVersion: 3
        )

        // Both sessions must be recognized as Mac-authoritative (never re-uploaded by PhoneContextSync)
        // and must queue zero pending uploads or unsettled transcription polls.
        let macOwned = try await store.macAuthoritativeSessionIDs()
        #expect(macOwned.contains(playableSessionID))
        #expect(macOwned.contains(textOnlySessionID))
        #expect(try await store.pendingMacAudioUploads(limit: 16).isEmpty)
        #expect(try await store.uploadedUnsettledMacAudioChunks(limit: 16).isEmpty)
        #expect(try await store.remoteSourceID(forSession: playableSessionID) == playableRemoteID)
        #expect(try await store.remoteSourceLibraryID(forSession: playableSessionID) == oldLibraryID)
        #expect(try await store.remoteSourceID(forSession: textOnlySessionID) == textOnlyRemoteID)

        // Timeline must render both restored sessions on their exact date with exact spans & audio availability.
        var tzCalendar = Calendar(identifier: .gregorian)
        tzCalendar.timeZone = TimeZone(secondsFromGMT: tz) ?? .current
        let day = TimelineDay(calendarDate: baseDate, calendar: tzCalendar)
        let windows = try await store.timelineDay(day)
        let texts = windows.flatMap(\.paragraphs).map(\.text)
        #expect(texts.contains("早会确认周报功能"))
        #expect(texts.contains("下午发 TestFlight"))
        #expect(texts.contains("早期仅文字归档记录"))

        // Playable session streams from Mac; transcript-only session cleanly marks audio unavailable.
        let playableTimeline = try await store.playbackTimeline(sessionID: playableSessionID, expectedGeneration: 2)
        #expect(playableTimeline.parts.count == 2)
        #expect(playableTimeline.parts.allSatisfy { $0.audioAvailable && $0.remoteMacAvailable })
        #expect(Set(playableTimeline.parts.map(\.manifest.chunkID)) == [remoteChunkID1, remoteChunkID2])

        let textOnlyTimeline = try await store.playbackTimeline(sessionID: textOnlySessionID, expectedGeneration: 1)
        #expect(textOnlyTimeline.parts.count == 1)
        #expect(textOnlyTimeline.parts.allSatisfy { !$0.audioAvailable && !$0.remoteMacAvailable })

        // Updating a restored session with a newer Mac version (e.g. speaker relabel) updates spans in place.
        try await store.restoreMacRemoteSession(
            sessionID: playableSessionID,
            remoteSourceID: playableRemoteID,
            spans: [
                MacRemoteTranscriptSpanInput(id: span1, text: "早会确认周报功能", recordedAt: baseDate, endAt: baseDate.addingTimeInterval(3.0), speaker: "我", isOwner: true, timezoneOffset: tz),
                MacRemoteTranscriptSpanInput(id: span2, text: "下午发 TestFlight", recordedAt: baseDate.addingTimeInterval(12.0), endAt: baseDate.addingTimeInterval(15.0), speaker: "小明", isOwner: false, timezoneOffset: tz),
            ],
            macGeneration: 2,
            macVersion: 6
        )
        let updatedDoc = try await store.readTranscript(sessionID: playableSessionID)
        #expect(updatedDoc.version == 6)
        #expect(updatedDoc.spans.first(where: { $0.id == span2 })?.speaker == "小明")

        // Deleting a restored session locally must prevent future Mac syncs from resurrecting it.
        _ = try await store.deleteSession(id: textOnlySessionID)
        #expect(try await store.localDeletedSessionIDs().contains(textOnlySessionID))
        try await store.restoreMacRemoteSession(
            sessionID: textOnlySessionID,
            remoteSourceID: textOnlyRemoteID,
            spans: [
                MacRemoteTranscriptSpanInput(id: span3, text: "不应复活", recordedAt: earlierDate, endAt: earlierDate.addingTimeInterval(4.0), speaker: "我", isOwner: true, timezoneOffset: tz),
            ],
            macGeneration: 1,
            macVersion: 9
        )
        #expect(try await store.localSessionVersions()[textOnlySessionID] == nil)
    }

    @Test func upgradeRestoredPlaceholderSessionHealsRemotePlaybackAndPreservesCitations() async throws {
        let fixture = try Fixture()
        defer { fixture.remove() }
        let store = try fixture.store()
        let oldLibraryID = UUID()
        let unverifiedSessionID = UUID()
        let confirmedTextOnlySessionID = UUID()
        let span1 = UUID(), span2 = UUID(), span3 = UUID()
        let baseDate = Date(timeIntervalSince1970: 1_796_860_800) // 2026-12-10 08:00:00 +0800
        let tz = 28_800

        // Simulate a legacy unverified placeholder restore (audio lookup interrupted) and a confirmed text-only restore.
        let unverifiedRemoteID = "\(oldLibraryID.uuidString.lowercased())/\(unverifiedSessionID.uuidString.lowercased())"
        try await store.restoreMacRemoteSession(
            sessionID: unverifiedSessionID,
            remoteSourceID: unverifiedRemoteID,
            spans: [
                MacRemoteTranscriptSpanInput(id: span1, text: "第一段跨夜录音", recordedAt: baseDate, endAt: baseDate.addingTimeInterval(3.0), speaker: "我", isOwner: true, timezoneOffset: tz),
                MacRemoteTranscriptSpanInput(id: span2, text: "第二段上午会议", recordedAt: baseDate.addingTimeInterval(15.0), endAt: baseDate.addingTimeInterval(18.0), speaker: "小王", isOwner: false, timezoneOffset: tz),
            ],
            remoteAudioChunks: [],
            macGeneration: 1,
            macVersion: 335,
            audioLookupConfirmed: false
        )

        let confirmedRemoteID = "\(oldLibraryID.uuidString.lowercased())/\(confirmedTextOnlySessionID.uuidString.lowercased())"
        try await store.restoreMacRemoteSession(
            sessionID: confirmedTextOnlySessionID,
            remoteSourceID: confirmedRemoteID,
            spans: [
                MacRemoteTranscriptSpanInput(id: span3, text: "确认无原音历史归档", recordedAt: baseDate.addingTimeInterval(-3600), endAt: baseDate.addingTimeInterval(-3596), speaker: "我", isOwner: true, timezoneOffset: tz),
            ],
            remoteAudioChunks: [],
            macGeneration: 1,
            macVersion: 4,
            audioLookupConfirmed: true
        )

        // Only the unverified placeholder should be queued for self-healing.
        let pendingPlaceholders = try await store.macRestoredPlaceholderSessions(limit: 16)
        #expect(pendingPlaceholders == [MacRestoredPlaceholderSession(sessionID: unverifiedSessionID, remoteSourceID: unverifiedRemoteID)])

        // Upgrade with real Mac chunks and verify playback, timeline windows, and preserved (generation, version).
        let chunk1 = UUID(), chunk2 = UUID()
        let upgraded = try await store.upgradeRestoredSessionAudioChunks(
            sessionID: unverifiedSessionID,
            remoteSourceID: unverifiedRemoteID,
            remoteAudioChunks: [
                MacRemoteAudioChunkInput(chunkID: chunk1, sequence: 0, recordedAt: baseDate.addingTimeInterval(-5.0), durationSeconds: 15.0, codec: "aac", byteCount: 30_000, existsOnMac: true),
                MacRemoteAudioChunkInput(chunkID: chunk2, sequence: 1, recordedAt: baseDate.addingTimeInterval(10.0), durationSeconds: 15.0, codec: "aac", byteCount: 31_000, existsOnMac: true),
            ]
        )
        #expect(upgraded)
        #expect(try await store.macRestoredPlaceholderSessions(limit: 16).isEmpty)

        let doc = try await store.readTranscript(sessionID: unverifiedSessionID)
        #expect(doc.generation == 1)
        #expect(doc.version == 335)
        #expect(doc.spans.first(where: { $0.id == span1 })?.chunkID == chunk1)
        #expect(doc.spans.first(where: { $0.id == span2 })?.chunkID == chunk2)

        let playback = try await store.playbackTimeline(sessionID: unverifiedSessionID, expectedGeneration: 1)
        #expect(playback.parts.count == 2)
        #expect(playback.parts.allSatisfy { $0.audioAvailable && $0.remoteMacAvailable })
        #expect(Set(playback.parts.map(\.manifest.chunkID)) == [chunk1, chunk2])

        var tzCalendar = Calendar(identifier: .gregorian)
        tzCalendar.timeZone = TimeZone(secondsFromGMT: tz) ?? .current
        let day = TimelineDay(calendarDate: baseDate, calendar: tzCalendar)
        let windows = try await store.timelineDay(day)
        let texts = windows.flatMap(\.paragraphs).map(\.text)
        #expect(texts.contains("第一段跨夜录音"))
        #expect(texts.contains("第二段上午会议"))

        // Marking another unverified placeholder as audio-unavailable prevents repeated re-probing.
        let unavailableSessionID = UUID()
        let unavailableRemoteID = "\(oldLibraryID.uuidString.lowercased())/\(unavailableSessionID.uuidString.lowercased())"
        try await store.restoreMacRemoteSession(
            sessionID: unavailableSessionID,
            remoteSourceID: unavailableRemoteID,
            spans: [
                MacRemoteTranscriptSpanInput(id: UUID(), text: "已过期的录音", recordedAt: baseDate.addingTimeInterval(-7200), endAt: baseDate.addingTimeInterval(-7196), speaker: "我", isOwner: true, timezoneOffset: tz),
            ],
            remoteAudioChunks: [],
            macGeneration: 1,
            macVersion: 2,
            audioLookupConfirmed: false
        )
        #expect(try await store.macRestoredPlaceholderSessions(limit: 16).map(\.sessionID) == [unavailableSessionID])
        try await store.markMacRestoredAudioUnavailable(sessionID: unavailableSessionID)
        #expect(try await store.macRestoredPlaceholderSessions(limit: 16).isEmpty)
    }
}
