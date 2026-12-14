import CSQLite
import Foundation
import Testing
import MoMoContracts
@testable import MoMoRecording

@Suite struct RecordingReconciliationTests {
    @Test func pagesSurviveRestartAndKeepTheirOriginalHighWater() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(17, fixture: fixture, store: store)
        let first = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        #expect(first.items.count == ReconciliationLimits.maximumItems)
        let reopened = try fixture.store()
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: first.sourceDeviceID, beginNewRound: true) == first)
        let added = try await addChunks(1, startingAt: 17, fixture: fixture, store: reopened)
        let firstResponse = try response(first) { _ in .unknown }
        let firstOutcome = try await reopened.applyReconciliationResponse(firstResponse)
        #expect(firstOutcome.retryChunkIDs == first.items.map(\.chunkID))
        let second = try #require(await reopened.nextReconciliationRequest(sourceDeviceID: first.sourceDeviceID))
        #expect(second.items.map(\.chunkID) == [chunks[16].envelope.manifest.chunkID])
        #expect(!second.items.contains { $0.chunkID == added[0].envelope.manifest.chunkID })
        #expect(try await reopened.applyReconciliationResponse(firstResponse).ignored)
        let secondOutcome = try await reopened.applyReconciliationResponse(self.response(second) { _ in .unknown })
        #expect(secondOutcome.retryChunkIDs == [chunks[16].envelope.manifest.chunkID])
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: first.sourceDeviceID) == nil)
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: first.sourceDeviceID, beginNewRound: true) != nil)
    }

    @Test func removedChunksAreTerminalAndDuplicateReceiptStillRequeuesApplication() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunk = try await store.sealChunk(audioAt: fixture.source, envelope: fixture.envelope)
        #expect(try await store.confirmedReceipt(chunkID: chunk.envelope.manifest.chunkID) == nil)
        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        let receipt = try fixture.receipt()
        let original = try await store.applyReconciliationResponse(response(request) { _ in .received(receipt) })
        let applied = try #require(original.receiptApplications.first)
        #expect(try await store.confirmedReceipt(chunkID: chunk.envelope.manifest.chunkID) == receipt)
        #expect(try await store.cleanupAcknowledgedChunks() == [chunk.envelope.manifest.chunkID])

        let reopened = try fixture.store()
        #expect(try await reopened.confirmedReceipt(chunkID: chunk.envelope.manifest.chunkID) == receipt)
        #expect(!FileManager.default.fileExists(atPath: chunk.audioURL.path))
        // Removed chunks are terminal and must never be re-audited over Bluetooth again.
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: request.sourceDeviceID, beginNewRound: true) == nil)
        // Re-applying a duplicate direct Receipt still returns the exact same ReceiptApplied for outbox replay.
        let replayed = try await reopened.applyReceipt(receipt)
        #expect(replayed == applied)
        #expect(try await reopened.controlBatch(kind: .receipt, after: 0).map(\.message) == [.receiptApplied(applied)])
        #expect(try await reopened.chunk(id: chunk.envelope.manifest.chunkID)?.state == .removed)
    }

    @Test func deletedTailFinishesOldRoundBeforeRequestedFreshRoundCanStart() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(17, fixture: fixture, store: store)
        let original = fixture.envelope.manifest
        let tail = try ManifestEnvelope(manifest: ChunkManifest(sessionID: UUID(), epochID: UUID(),
            sourceDeviceID: original.sourceDeviceID, sourceBuild: "reconciliation-tests", sequence: 0,
            frames: FrameRange(start: 0, count: 160), timebaseHz: 16_000,
            wallClockAnchor: original.wallClockAnchor, timezoneOffset: 0,
            codec: .pcmInt16, sampleRate: 16_000, channels: 1, decodedFrameCount: 160,
            byteCount: original.byteCount, audioSHA256: original.audioSHA256, sourceKind: .fixture))
        _ = try await store.sealChunk(audioAt: fixture.source, envelope: tail)
        try await store.prepareDeletion(DeleteSession(sessionID: tail.manifest.sessionID, generation: 1),
            deviceID: original.sourceDeviceID)

        let first = try #require(await store.nextReconciliationRequest(sourceDeviceID: original.sourceDeviceID))
        #expect(first.items.count == 16)
        _ = try await store.applyReconciliationResponse(response(first) { _ in .missing })
        let second = try #require(await store.nextReconciliationRequest(sourceDeviceID: original.sourceDeviceID))
        #expect(second.items.map(\.chunkID) == [chunks[16].envelope.manifest.chunkID])
        #expect(try await store.nextReconciliationRequest(sourceDeviceID: original.sourceDeviceID, beginNewRound: true) == second)
        _ = try await store.applyReconciliationResponse(response(second) { _ in .unknown })
        #expect(try await store.reconciliationRoundIsComplete() == false)

        // The first pass advances past deleted row 18; it must not consume the caller's fresh-round request.
        #expect(try await store.nextReconciliationRequest(sourceDeviceID: original.sourceDeviceID, beginNewRound: true) == nil)
        #expect(try await store.reconciliationRoundIsComplete())
        let reopened = try fixture.store()
        let fresh = try #require(await reopened.nextReconciliationRequest(sourceDeviceID: original.sourceDeviceID, beginNewRound: true))
        #expect(fresh.messageID != first.messageID && fresh.items == first.items)
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: original.sourceDeviceID) == fresh)
    }

    @Test func missingAndConflictNeverEraseOrResendAnInvalidOriginal() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(3, fixture: fixture, store: store)
        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        let damaged = chunks[1]
        try Data([0, 1]).write(to: damaged.audioURL)
        let conflict = chunks[2]
        let result = try await store.applyReconciliationResponse(response(request) {
            $0.chunkID == conflict.envelope.manifest.chunkID ? .conflict : .missing
        })
        #expect(result.retryChunkIDs == [chunks[0].envelope.manifest.chunkID])
        #expect(result.unavailableChunkIDs == [damaged.envelope.manifest.chunkID])
        #expect(result.conflictingChunkIDs == [conflict.envelope.manifest.chunkID])
        #expect(try await store.chunk(id: damaged.envelope.manifest.chunkID)?.state == .damaged)
        #expect(try await store.pendingChunkBatch(after: 0).map { $0.chunk.envelope.manifest.chunkID } == result.retryChunkIDs)
        #expect(try await store.cleanupAcknowledgedChunks().isEmpty)
        #expect(try Data(contentsOf: damaged.audioURL) == Data([0, 1]))
        #expect(try ContentHash.sha256(fileAt: conflict.audioURL) == conflict.envelope.manifest.audioSHA256)
    }

    @Test func fullIdentityValidationPrecedesEffectsAndOldLibraryRepliesCannotRebind() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunk = try await store.sealChunk(audioAt: fixture.source, envelope: fixture.envelope)
        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        let wrong = try fixture.receipt(audioHash: String(repeating: "0", count: 64))
        await #expect(throws: RecordingReconciliationError.responseMismatch) {
            try await store.applyReconciliationResponse(response(request) { _ in .received(wrong) })
        }
        let unrelated = try DeleteSession(sessionID: UUID(), generation: 1)
        await #expect(throws: RecordingReconciliationError.responseMismatch) {
            try await store.applyReconciliationResponse(response(request) { _ in .deleted(unrelated) })
        }
        #expect(try await store.pendingReceiptApplications().isEmpty)
        let receipt = try fixture.receipt()
        _ = try await store.applyReceipt(receipt)
        let newLibrary = UUID()
        await #expect(throws: RecordingError.receiverMismatch) {
            try await store.bindReceiver(deviceID: fixture.receiverID, libraryInstanceID: newLibrary)
        }
        try await store.replaceReceiverAfterUserConfirmation(deviceID: fixture.receiverID, libraryInstanceID: newLibrary)
        #expect(try await store.confirmedReceipt(chunkID: chunk.envelope.manifest.chunkID) == nil)
        let stale = try await store.applyReconciliationResponse(response(request) { _ in .received(receipt) })
        #expect(stale.ignored)
        #expect(try await store.cleanupAcknowledgedChunks().isEmpty)
        #expect(try await store.boundReceiver()?.libraryInstanceID == newLibrary)
        #expect(try ContentHash.sha256(fileAt: chunk.audioURL) == fixture.envelope.manifest.audioSHA256)
        // Because the uncleaned acknowledged chunk was restored to ready, the new library reconciles it.
        let newRequest = try #require(await store.nextReconciliationRequest(sourceDeviceID: request.sourceDeviceID))
        #expect(newRequest.libraryInstanceID == newLibrary && newRequest.messageID != request.messageID)
    }

    @Test func deletionResponsePersistsBarrierBeforeRuntimeStopsAndCleansCapture() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunk = try await store.sealChunk(audioAt: fixture.source, envelope: fixture.envelope)
        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        let deletion = try DeleteSession(sessionID: fixture.envelope.manifest.sessionID, generation: 1)
        let outcome = try await store.applyReconciliationResponse(response(request) { _ in .deleted(deletion) })
        let scoped = try #require(outcome.deletions.first)
        #expect(scoped.deletionID == deletion.deletionID && scoped.libraryInstanceID == fixture.libraryID)
        let reopened = try fixture.store()
        #expect(try await reopened.pendingDeletions() == [scoped])
        #expect(try await reopened.pendingDeletionApplications().isEmpty)
        #expect(try await reopened.cleanupAcknowledgedChunks().isEmpty)
        #expect(FileManager.default.fileExists(atPath: chunk.audioURL.path))
        _ = try await reopened.completeDeletionAfterCaptureStopped(deletionID: deletion.deletionID)
        #expect(!FileManager.default.fileExists(atPath: chunk.audioURL.path))
        #expect(try await reopened.pendingDeletionApplications().count == 1)
    }

    @Test func expirationOnReadyChunkDoesNotAuthorizeWatchCleanupOrAutomaticRetransmission() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunk = try await store.sealChunk(audioAt: fixture.source, envelope: fixture.envelope)
        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        let outcome = try await store.applyReconciliationResponse(response(request) { _ in .expired })
        #expect(outcome.unavailableChunkIDs == [chunk.envelope.manifest.chunkID])
        #expect(outcome.retryChunkIDs.isEmpty)
        let reopened = try fixture.store()
        #expect(try await reopened.cleanupAcknowledgedChunks().isEmpty)
        #expect(try await reopened.pendingChunks().isEmpty)
        #expect(try await reopened.pendingChunkBatch(after: 0).isEmpty)
        #expect(try await !reopened.hasLocalSyncPayload(excluding: []))
        // A reported pending row alone is not actionable, even after the user flushes audio.
        let end = try await reopened.audioTransferBatchEnd(force: true)
        #expect(try await reopened.pendingChunkBatch(after: 0, through: end).isEmpty)
        #expect(try await reopened.nextAudioBatchDelay() == nil)
        #expect(try await reopened.confirmedReceipt(chunkID: chunk.envelope.manifest.chunkID) == nil)
        #expect(try ContentHash.sha256(fileAt: chunk.audioURL) == chunk.envelope.manifest.audioSHA256)
        #expect(try await reopened.queueSummary(sessionID: fixture.envelope.manifest.sessionID).pendingChunkCount == 1)
    }

    @Test func filePagesAreBoundedAndAdvancePastUnconfirmedHead() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(9, fixture: fixture, store: store)
        var cursor: Int64 = 0
        var received: [UUID] = []
        for count in [4, 4, 1] {
            let page = try await store.pendingChunkBatch(after: cursor)
            #expect(page.count == count)
            cursor = try #require(page.last).sequence
            received += page.map { $0.chunk.envelope.manifest.chunkID }
        }
        #expect(received == chunks.map { $0.envelope.manifest.chunkID })
        #expect(try await store.pendingChunkBatch(after: cursor).isEmpty)
        await #expect(throws: RecordingReconciliationError.invalidCursor) { try await store.pendingChunkBatch(after: 0, limit: 5) }
    }

    @Test(arguments: [ReconcileItemState.unknown, .missing, .expired, .conflict])
    func staleNegativeResponseForRemovedChunkIsIgnoredAsTerminal(state: ReconcileItemState) async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunk = try await store.sealChunk(audioAt: fixture.source, envelope: fixture.envelope)
        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        // Direct receipt arrives and cleans up local audio while the reconcileRequest is still in flight.
        let receipt = try fixture.receipt()
        _ = try await store.applyReceipt(receipt)
        #expect(try await store.cleanupAcknowledgedChunks() == [chunk.envelope.manifest.chunkID])

        let outcome = try await store.applyReconciliationResponse(response(request) { _ in state })
        #expect(!outcome.ignored)
        #expect(outcome.retryChunkIDs.isEmpty)
        #expect(outcome.unavailableChunkIDs.isEmpty)
        #expect(outcome.conflictingChunkIDs.isEmpty)
        #expect(try await store.chunk(id: chunk.envelope.manifest.chunkID)?.state == .removed)
        #expect(try await store.confirmedReceipt(chunkID: chunk.envelope.manifest.chunkID) == receipt)
        #expect(try await store.nextReconciliationRequest(sourceDeviceID: request.sourceDeviceID, beginNewRound: true) == nil)
    }

    @Test func staleUnknownForAcknowledgedChunkAndDirectReceiptAfterMissingBothSucceed() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(2, fixture: fixture, store: store)
        let raced = chunks[0], retried = chunks[1]
        let racedReceipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
            chunkID: raced.envelope.manifest.chunkID, audioSHA256: raced.envelope.manifest.audioSHA256,
            manifestSHA256: raced.envelope.manifestSHA256)
        let retriedReceipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
            chunkID: retried.envelope.manifest.chunkID, audioSHA256: retried.envelope.manifest.audioSHA256,
            manifestSHA256: retried.envelope.manifestSHA256)

        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        // Chunk 0 receives a direct Receipt while the reconcileRequest is in flight.
        _ = try await store.applyReceipt(racedReceipt)

        let outcome = try await store.applyReconciliationResponse(response(request) {
            $0.chunkID == raced.envelope.manifest.chunkID ? .unknown : .missing
        })
        // Stale .unknown must not revert the already-acknowledged chunk; .missing schedules chunk 1 for retry.
        #expect(outcome.retryChunkIDs == [retried.envelope.manifest.chunkID])
        #expect(try await store.chunk(id: raced.envelope.manifest.chunkID)?.state == .acknowledged)
        #expect(try await store.confirmedReceipt(chunkID: raced.envelope.manifest.chunkID) == racedReceipt)

        // Once chunk 1 is re-uploaded and iPhone returns its direct Receipt, Watch accepts it immediately.
        let applied = try await store.applyReceipt(retriedReceipt)
        #expect(applied.receipt == retriedReceipt)
        #expect(try await store.cleanupAcknowledgedChunks().count == 2)
    }

    @Test func removedHistoryIsNeverReAuditedEvenAfterTwentyFourHoursOrReceiverChange() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(200, fixture: fixture, store: store)
        for chunk in chunks {
            let receipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID, audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256)
            _ = try await store.applyReceipt(receipt)
        }
        #expect(try await store.cleanupAcknowledgedChunks().count == 200)

        let source = fixture.envelope.manifest.sourceDeviceID
        let reopened = try fixture.store()
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: source, beginNewRound: true) == nil)

        // Adding fresh ready chunks reconciles ONLY those fresh chunks, skipping all 200 removed rows.
        let added = try await addChunks(17, startingAt: 200, fixture: fixture, store: reopened)
        let page1 = try #require(await reopened.nextReconciliationRequest(sourceDeviceID: source, beginNewRound: true))
        #expect(page1.items.map(\.chunkID) == added.prefix(16).map { $0.envelope.manifest.chunkID })
        _ = try await reopened.applyReconciliationResponse(response(page1) { _ in .unknown })
        let page2 = try #require(await reopened.nextReconciliationRequest(sourceDeviceID: source))
        #expect(page2.items.map(\.chunkID) == [added.last!.envelope.manifest.chunkID])
        _ = try await reopened.applyReconciliationResponse(response(page2) { _ in .unknown })
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: source) == nil)

        // Even after switching to a new receiver library, already-removed chunks (no audio on Watch) are not audited;
        // only the 17 chunks still holding local audio are reconciled against the new library.
        try await reopened.replaceReceiverAfterUserConfirmation(deviceID: fixture.receiverID, libraryInstanceID: UUID())
        let rebound = try #require(await reopened.nextReconciliationRequest(sourceDeviceID: source, beginNewRound: true))
        #expect(rebound.items.map(\.chunkID) == added.prefix(16).map { $0.envelope.manifest.chunkID })
        #expect(rebound.libraryInstanceID != fixture.libraryID)
    }

    @Test func schemaSixMigrationRetainsInFlightRequestAndClearsLegacyFullHistoryState() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(3, fixture: fixture, store: store)
        let removedChunk = chunks[0], pendingChunk = chunks[1]
        let removedReceipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
            chunkID: removedChunk.envelope.manifest.chunkID, audioSHA256: removedChunk.envelope.manifest.audioSHA256,
            manifestSHA256: removedChunk.envelope.manifestSHA256)
        _ = try await store.applyReceipt(removedReceipt)
        #expect(try await store.cleanupAcknowledgedChunks() == [removedChunk.envelope.manifest.chunkID])

        let source = fixture.envelope.manifest.sourceDeviceID
        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: source))
        let database = try RecordingDatabase(url: fixture.root.appendingPathComponent("watch/recording.sqlite"))
        // Seed legacy schema-6 + pre-refactor holds, retry actions, and historical audit cursors.
        try database.execute("INSERT OR REPLACE INTO reconciliation_receipt_holds(chunk_id,request_id) VALUES(?,?)",
                             [.text(removedChunk.envelope.manifest.chunkID.uuidString), .text(UUID().uuidString)])
        try database.execute("INSERT OR REPLACE INTO reconciliation_file_actions(chunk_id,action) VALUES(?,'retry')",
                             [.text(pendingChunk.envelope.manifest.chunkID.uuidString)])
        try database.execute("INSERT OR REPLACE INTO control_positions(kind,position) VALUES('history_audit_cursor',1)")
        try database.execute("INSERT OR REPLACE INTO control_positions(kind,position) VALUES('history_audit_high_water',3)")
        try database.execute("ALTER TABLE reconciliation_round DROP COLUMN full_history")
        try database.execute("ALTER TABLE reconciliation_round DROP COLUMN history_audited_at")
        try database.execute("PRAGMA user_version=6")

        let reopened = try fixture.store()
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: source) == request)
        #expect(try database.rows("SELECT COUNT(*) FROM reconciliation_receipt_holds") { sqlite3_column_int64($0, 0) }.first == 0)
        #expect(try database.rows("SELECT COUNT(*) FROM reconciliation_file_actions WHERE action='retry'") { sqlite3_column_int64($0, 0) }.first == 0)
        #expect(try database.rows("SELECT COUNT(*) FROM control_positions WHERE kind LIKE 'history_audit_%'") { sqlite3_column_int64($0, 0) }.first == 0)
        #expect(try database.rows("SELECT full_history FROM reconciliation_round WHERE id=1") { sqlite3_column_int64($0, 0) }.first == 0)

        _ = try await reopened.applyReconciliationResponse(response(request) { item in
            let c = try #require(chunks.first { $0.envelope.manifest.chunkID == item.chunkID })
            return .received(try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
                chunkID: item.chunkID, audioSHA256: c.envelope.manifest.audioSHA256, manifestSHA256: c.envelope.manifestSHA256))
        })
        #expect(try ContentHash.sha256(fileAt: pendingChunk.audioURL) == pendingChunk.envelope.manifest.audioSHA256)
        #expect(try await reopened.nextReconciliationRequest(sourceDeviceID: source, beginNewRound: true) == nil)
    }

    @Test func prunedHistoricalRequestsAndPrunedChunksNeverPoisonDuplicateReconciliationResponses() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let source = fixture.envelope.manifest.sourceDeviceID
        // Seal 40 chunks (3 full pages of 16, 16, 8) and close their capture epoch so terminal pruning is eligible.
        let chunks = try await addChunks(40, fixture: fixture, store: store)
        var receipts: [UUID: Receipt] = [:]
        for chunk in chunks {
            receipts[chunk.envelope.manifest.chunkID] = try Receipt(
                receiverDeviceID: fixture.receiverID,
                libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID,
                audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256
            )
        }

        let ended = try CaptureEpochEnded(
            sessionID: fixture.envelope.manifest.sessionID,
            epochID: fixture.envelope.manifest.epochID,
            sourceDeviceID: source,
            endFrame: Int64(40 * 160),
            reason: .stopped
        )
        try await store.recordEpochEnded(ended)
        try await store.markControlPreserved(.epochEnded(ended), receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID)

        // Simulate interactive inline replies advancing Watch through all 3 pages while WatchConnectivity
        // also queues duplicate transferUserInfo ReconcileResponses that arrive after pruneHistoricalLedger.
        var duplicateResponses: [ReconcileResponse] = []
        let auditNow = fixture.envelope.manifest.sealedAt.addingTimeInterval(30 * 86_400)
        while let request = try await store.nextReconciliationRequest(sourceDeviceID: source) {
            let reply = try response(request) { item in
                .received(try #require(receipts[item.chunkID]))
            }
            duplicateResponses.append(reply)
            let outcome = try await store.applyReconciliationResponse(reply, now: auditNow)
            #expect(!outcome.ignored)
        }
        #expect(duplicateResponses.count == 3)
        _ = try await store.cleanupAcknowledgedChunks()
        // Mark all ReceiptApplied deliveries confirmed so old removed chunks can be pruned too.
        for applied in try await store.pendingReceiptApplications() {
            try await store.markControlPreserved(
                .receiptApplied(applied),
                receiverDeviceID: fixture.receiverID,
                libraryInstanceID: fixture.libraryID
            )
        }
        _ = try await store.pruneHistoricalLedger(
            now: auditNow,
            retentionInterval: 14 * 86_400,
            minimumRetainedChunks: 4,
            retainedProcessedRequests: 1
        )

        // Late duplicate ReconcileResponses for pruned requests AND pruned chunks must return ignored=true, never throw!
        for staleReply in duplicateResponses {
            let staleOutcome = try await store.applyReconciliationResponse(staleReply, now: auditNow)
            #expect(staleOutcome.ignored)
        }

        // Seal fresh chunks afterward and verify reconciliation continues without head-of-line blockage.
        let freshChunks = try await addChunks(2, startingAt: 40, fixture: fixture, store: store)
        let freshRequest = try #require(await store.nextReconciliationRequest(
            sourceDeviceID: source,
            beginNewRound: true
        ))
        #expect(freshRequest.items.map(\.chunkID) == freshChunks.map { $0.envelope.manifest.chunkID })
        let freshReply = try response(freshRequest) { item in
            let chunk = try #require(freshChunks.first { $0.envelope.manifest.chunkID == item.chunkID })
            return .received(try Receipt(
                receiverDeviceID: fixture.receiverID,
                libraryInstanceID: fixture.libraryID,
                chunkID: item.chunkID,
                audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256
            ))
        }
        let freshOutcome = try await store.applyReconciliationResponse(freshReply, now: auditNow.addingTimeInterval(60))
        #expect(!freshOutcome.ignored)
        #expect(freshOutcome.receiptApplications.count == 2)
        #expect(try await store.cleanupAcknowledgedChunks().count == 2)
    }

    @Test func defaultTwentyFourHourPruneAndIncrementalVacuumKeepFreshDatabaseCompactWithoutChangingRowIDs() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let source = fixture.envelope.manifest.sourceDeviceID
        // Keep sealedAt recent (< 24h) so cleanupAcknowledgedChunks() leaves rows intact until explicit pruning.
        let oldTime = Date().addingTimeInterval(-3_600)
        let oldSession = UUID(), oldEpoch = UUID()
        try await store.saveIntent(.recording, sessionID: oldSession)
        try await store.beginEpoch(sessionID: oldSession, epochID: oldEpoch, sourceDeviceID: source)
        let data = Data((0..<320).map { UInt8($0 % 251) })
        let audioHash = ContentHash.sha256(data)
        try data.write(to: fixture.source)

        var appliedBatch: [ReceiptApplied] = []
        for seq in 0..<220 {
            let manifest = try ChunkManifest(
                sessionID: oldSession, epochID: oldEpoch, sourceDeviceID: source, sourceBuild: "prune-test",
                sequence: Int64(seq), frames: FrameRange(start: Int64(seq * 160), count: 160), timebaseHz: 16_000,
                wallClockAnchor: oldTime, timezoneOffset: 0, codec: .pcmInt16, sampleRate: 16_000, channels: 1,
                decodedFrameCount: 160, byteCount: Int64(data.count), audioSHA256: audioHash,
                sealedAt: oldTime, sourceKind: .fixture
            )
            let chunk = try await store.sealChunk(audioAt: fixture.source, envelope: ManifestEnvelope(manifest: manifest))
            let receipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID, audioSHA256: audioHash, manifestSHA256: chunk.envelope.manifestSHA256)
            appliedBatch.append(try await store.applyReceipt(receipt))
            if appliedBatch.count == ReceiptBatchLimits.maximumItems {
                let packed = try ControlMessage.packReceiptsApplied(appliedBatch)
                try await store.markControlPreserved(packed, receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID)
                appliedBatch.removeAll()
            }
        }
        if !appliedBatch.isEmpty {
            let packed = try ControlMessage.packReceiptsApplied(appliedBatch)
            try await store.markControlPreserved(packed, receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID)
        }
        let ended = try CaptureEpochEnded(sessionID: oldSession, epochID: oldEpoch, sourceDeviceID: source,
                                          endFrame: Int64(220 * 160), reason: .stopped)
        try await store.recordEpochEnded(ended)
        try await store.markControlPreserved(.epochEnded(ended), receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID)
        try await store.saveIntent(.stopped, sessionID: oldSession)
        #expect(try await store.cleanupAcknowledgedChunks().count == 220)

        let dbURL = fixture.root.appendingPathComponent("watch/recording.sqlite")
        let db = try RecordingDatabase(url: dbURL)
        #expect(try db.rows("PRAGMA auto_vacuum") { sqlite3_column_int64($0, 0) }.first == 2)
        let maxRowBefore = try db.rows("SELECT COALESCE(MAX(rowid), 0) FROM chunks") { sqlite3_column_int64($0, 0) }.first ?? 0

        // After 25 hours, default 24h retention prunes 220 - 128 = 92 chunks WITHOUT requiring any reconciliation round.
        let pruned = try await store.pruneHistoricalLedger(now: oldTime.addingTimeInterval(25 * 3_600))
        #expect(pruned == 92)
        let maxRowAfter = try db.rows("SELECT COALESCE(MAX(rowid), 0) FROM chunks") { sqlite3_column_int64($0, 0) }.first ?? 0
        #expect(maxRowAfter == maxRowBefore, "Incremental vacuum must never rewrite rowids")
        let compactedLegacy = try await store.compactStorageIfNeeded(now: oldTime.addingTimeInterval(25 * 3_600))
        #expect(!compactedLegacy)
        #expect(try db.rows("PRAGMA freelist_count") { sqlite3_column_int64($0, 0) }.first == 0)
    }

    @Test func compactStorageUpgradesLegacyBloatedDatabaseShrinksDiskFootprintAndRemapsCursors() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let watchDir = fixture.root.appendingPathComponent("watch")
        try FileManager.default.createDirectory(at: watchDir, withIntermediateDirectories: true)
        let dbURL = watchDir.appendingPathComponent("recording.sqlite")

        // Create a legacy auto_vacuum=NONE database first (simulating existing production Watch SQLite files).
        do {
            let legacyDB = try RecordingDatabase(url: dbURL)
            try legacyDB.execute("PRAGMA auto_vacuum = NONE")
            try legacyDB.execute("VACUUM")
            #expect(try legacyDB.rows("PRAGMA auto_vacuum") { sqlite3_column_int64($0, 0) }.first == 0)
        }

        let store = try await boundStore(fixture)
        let source = fixture.envelope.manifest.sourceDeviceID
        // Keep sealedAt recent (< 24h) so cleanupAcknowledgedChunks() leaves rows intact until explicit pruning.
        let oldTime = Date().addingTimeInterval(-3_600)
        let oldSession = UUID(), oldEpoch = UUID()
        try await store.saveIntent(.recording, sessionID: oldSession)
        try await store.beginEpoch(sessionID: oldSession, epochID: oldEpoch, sourceDeviceID: source)
        let data = Data((0..<320).map { UInt8($0 % 251) })
        let audioHash = ContentHash.sha256(data)
        try data.write(to: fixture.source)

        // Seed 650 old confirmed chunks (> 1.5 MB) so deleting them creates > 1 MB of freelist bloat.
        for seq in 0..<650 {
            let manifest = try ChunkManifest(
                sessionID: oldSession, epochID: oldEpoch, sourceDeviceID: source, sourceBuild: "compact-test",
                sequence: Int64(seq), frames: FrameRange(start: Int64(seq * 160), count: 160), timebaseHz: 16_000,
                wallClockAnchor: oldTime, timezoneOffset: 0, codec: .pcmInt16, sampleRate: 16_000, channels: 1,
                decodedFrameCount: 160, byteCount: Int64(data.count), audioSHA256: audioHash,
                sealedAt: oldTime, sourceKind: .fixture
            )
            let chunk = try await store.sealChunk(audioAt: fixture.source, envelope: ManifestEnvelope(manifest: manifest))
            let receipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID, audioSHA256: audioHash, manifestSHA256: chunk.envelope.manifestSHA256)
            let applied = try await store.applyReceipt(receipt)
            try await store.markControlPreserved(.receiptApplied(applied), receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID)
        }
        let ended = try CaptureEpochEnded(sessionID: oldSession, epochID: oldEpoch, sourceDeviceID: source,
                                          endFrame: Int64(650 * 160), reason: .stopped)
        try await store.recordEpochEnded(ended)
        try await store.markControlPreserved(.epochEnded(ended), receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID)
        try await store.saveIntent(.stopped, sessionID: oldSession)
        #expect(try await store.cleanupAcknowledgedChunks().count == 650)

        // Now add an active session with 2 ready chunks: admit the first, keep the second waiting, and place a mark.
        let activeSession = UUID(), activeEpoch = UUID()
        let recentTime = oldTime.addingTimeInterval(48 * 3_600)
        try await store.saveIntent(.recording, sessionID: activeSession)
        try await store.beginEpoch(sessionID: activeSession, epochID: activeEpoch, sourceDeviceID: source)
        let firstReadyManifest = try ChunkManifest(
            sessionID: activeSession, epochID: activeEpoch, sourceDeviceID: source, sourceBuild: "compact-test",
            sequence: 0, frames: FrameRange(start: 0, count: 160), timebaseHz: 16_000,
            wallClockAnchor: recentTime, timezoneOffset: 0, codec: .pcmInt16, sampleRate: 16_000, channels: 1,
            decodedFrameCount: 160, byteCount: Int64(data.count), audioSHA256: audioHash,
            sealedAt: recentTime, sourceKind: .fixture
        )
        let firstReady = try await store.sealChunk(audioAt: fixture.source, envelope: ManifestEnvelope(manifest: firstReadyManifest))
        let admittedBefore = try await store.audioTransferBatchEnd(now: recentTime, force: true)
        try await store.saveFileTransferPosition(admittedBefore)

        // Complete a reconciliation round through admittedBefore so reconciliation_round exists and is complete.
        let roundReq = try #require(await store.nextReconciliationRequest(sourceDeviceID: source, beginNewRound: true, through: admittedBefore))
        _ = try await store.applyReconciliationResponse(response(roundReq) { _ in .unknown }, now: recentTime)

        let secondReadyManifest = try ChunkManifest(
            sessionID: activeSession, epochID: activeEpoch, sourceDeviceID: source, sourceBuild: "compact-test",
            sequence: 1, frames: FrameRange(start: 160, count: 160), timebaseHz: 16_000,
            wallClockAnchor: recentTime.addingTimeInterval(60), timezoneOffset: 0, codec: .pcmInt16, sampleRate: 16_000, channels: 1,
            decodedFrameCount: 160, byteCount: Int64(data.count), audioSHA256: audioHash,
            sealedAt: recentTime.addingTimeInterval(60), sourceKind: .fixture
        )
        let secondReady = try await store.sealChunk(audioAt: fixture.source, envelope: ManifestEnvelope(manifest: secondReadyManifest))
        let mark = try CaptureMark(sessionID: activeSession, epochID: activeEpoch, sourceDeviceID: source, sourceFrame: 400)
        try await store.recordMark(mark)

        let sizeBefore: Int64
        do {
            let preCompactDB = try RecordingDatabase(url: dbURL)
            try preCompactDB.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            sizeBefore = try FileManager.default.attributesOfItem(atPath: dbURL.path)[.size] as? Int64 ?? 0
        }

        // Run compaction: drains 522 old rows, converts legacy DB to INCREMENTAL via VACUUM, shrinks file, remaps cursors!
        let compacted = try await store.compactStorageIfNeeded(now: recentTime.addingTimeInterval(60))
        #expect(compacted)

        let postCompactDB = try RecordingDatabase(url: dbURL)
        let sizeAfter = try FileManager.default.attributesOfItem(atPath: dbURL.path)[.size] as? Int64 ?? 0
        #expect(sizeAfter < sizeBefore / 2, "Compaction must dramatically reclaim legacy SQLite bloat (\(sizeBefore) -> \(sizeAfter))")
        #expect(try postCompactDB.rows("PRAGMA auto_vacuum") { sqlite3_column_int64($0, 0) }.first == 2)
        #expect(try postCompactDB.rows("PRAGMA freelist_count") { sqlite3_column_int64($0, 0) }.first == 0)

        // Verify audio_batch and file cursors remapped cleanly: firstReady is still <= audio_batch, secondReady is still > audio_batch!
        let admittedAfter = try await store.audioTransferBatchEnd(now: recentTime.addingTimeInterval(60), force: false)
        let admittedReady = try await store.pendingChunkBatch(after: 0, through: admittedAfter, limit: 4)
        #expect(admittedReady.map { $0.chunk.envelope.manifest.chunkID } == [firstReady.envelope.manifest.chunkID])
        let waitingReady = try await store.pendingChunkBatch(after: admittedAfter, limit: 4)
        #expect(waitingReady.map { $0.chunk.envelope.manifest.chunkID } == [secondReady.envelope.manifest.chunkID])
        #expect(try await store.fileTransferPosition() == admittedAfter)
        #expect(try await store.reconciliationRoundIsComplete())

        // Verify audio_mark cursor still resolves to the exact mark event after VACUUM.
        let markPayload = try postCompactDB.rows("SELECT payload FROM capture_events WHERE rowid=(SELECT position FROM control_positions WHERE kind='audio_mark')") {
            try WireJSON.decode(ControlMessage.self, from: RecordingDatabase.data($0, 0))
        }.first
        #expect(markPayload == .captureMark(mark))
    }

    @Test(arguments: [ReconcileItemState.missing, .conflict, .expired])
    func negativeReconciliationOnAcknowledgedChunkSuppressesReceiptOutboxUntilReconfirmed(state: ReconcileItemState) async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunk = try await store.sealChunk(audioAt: fixture.source, envelope: fixture.envelope)
        let request = try #require(await store.nextReconciliationRequest(sourceDeviceID: fixture.envelope.manifest.sourceDeviceID))
        let receipt = try fixture.receipt()
        let originalApplication = try await store.applyReceipt(receipt)
        #expect(try await store.pendingReceiptApplications() == [originalApplication])
        #expect(try await store.controlBatch(kind: .receipt, after: 0).map(\.message) == [.receiptApplied(originalApplication)])

        // Reconcile response reverts the acknowledged chunk back to ready.
        _ = try await store.applyReconciliationResponse(response(request) { _ in state })
        let reopened = try fixture.store()
        #expect(try await reopened.chunk(id: chunk.envelope.manifest.chunkID)?.state == .ready)
        #expect(try await reopened.confirmedReceipt(chunkID: chunk.envelope.manifest.chunkID) == nil)
        #expect(try await reopened.pendingReceiptApplications().isEmpty)
        #expect(try await reopened.controlBatch(kind: .receipt, after: 0).isEmpty)
        #expect(try await !reopened.hasPendingControlMessages())
        #expect(try await reopened.cleanupAcknowledgedChunks().isEmpty)

        // Once re-uploaded and confirmed again, the exact same ReceiptApplied resumes delivery.
        let reapplied = try await reopened.applyReceipt(receipt)
        #expect(reapplied == originalApplication)
        #expect(try await reopened.pendingReceiptApplications() == [originalApplication])
        #expect(try await reopened.controlBatch(kind: .receipt, after: 0).map(\.message) == [.receiptApplied(originalApplication)])
        #expect(try await reopened.cleanupAcknowledgedChunks() == [chunk.envelope.manifest.chunkID])
    }

    @Test func legacyAndStrandedIncompleteRoundsCloseAndUnblockLegacyVacuumCompaction() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let watchDir = fixture.root.appendingPathComponent("watch")
        try FileManager.default.createDirectory(at: watchDir, withIntermediateDirectories: true)
        let dbURL = watchDir.appendingPathComponent("recording.sqlite")
        do {
            let legacyDB = try RecordingDatabase(url: dbURL)
            try legacyDB.execute("PRAGMA auto_vacuum = NONE")
            try legacyDB.execute("VACUUM")
        }

        // Case 1: Legacy build-155 DB stuck mid-full_history crawl (full_history=1, cursor < high_water, request_id=NULL).
        let store = try await boundStore(fixture)
        let source = fixture.envelope.manifest.sourceDeviceID
        let chunks = try await addChunks(20, fixture: fixture, store: store)
        for chunk in chunks {
            let receipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID, audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256)
            _ = try await store.applyReceipt(receipt)
        }
        #expect(try await store.cleanupAcknowledgedChunks().count == 20)
        do {
            let rawDB = try RecordingDatabase(url: dbURL)
            try rawDB.execute("""
                INSERT OR REPLACE INTO reconciliation_round(id,source_id,receiver_id,library_id,high_water,cursor,request_id,full_history)
                VALUES(1,?,?,?,20,4,NULL,1)
                """, [.text(source.uuidString), .text(fixture.receiverID.uuidString), .text(fixture.libraryID.uuidString)])
        }

        // Reopening must advance cursor to high_water on legacy full_history=1 rounds with request_id=NULL.
        let upgraded = try fixture.store()
        #expect(try await upgraded.reconciliationRoundIsComplete())

        // Case 2: Runtime stranded pending round (full_history=0, cursor < high_water, request_id=NULL)
        // whose remaining chunks were all confirmed by direct Receipts while pendingChunkCount dropped to 0.
        let extra = try await addChunks(20, startingAt: 20, fixture: fixture, store: upgraded)
        let page1 = try #require(await upgraded.nextReconciliationRequest(sourceDeviceID: source, beginNewRound: true))
        _ = try await upgraded.applyReconciliationResponse(response(page1) { item in
            let c = try #require(extra.first { $0.envelope.manifest.chunkID == item.chunkID })
            return .received(try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
                chunkID: item.chunkID, audioSHA256: c.envelope.manifest.audioSHA256, manifestSHA256: c.envelope.manifestSHA256))
        })
        // Remaining 4 chunks in page 2 are confirmed via direct Receipts (no page-2 reconcileRequest ever sent).
        for chunk in extra.dropFirst(16) {
            let receipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID, audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256)
            _ = try await upgraded.applyReceipt(receipt)
        }
        #expect(try await upgraded.cleanupAcknowledgedChunks().count == 20)
        #expect(try await !upgraded.reconciliationRoundIsComplete())

        // compactStorageIfNeeded() must detect zero unresolved chunks in (cursor, high_water], close the round,
        // and complete the legacy auto_vacuum=INCREMENTAL + VACUUM upgrade!
        let compacted = try await upgraded.compactStorageIfNeeded()
        #expect(compacted)
        #expect(try await upgraded.reconciliationRoundIsComplete())
        let verifyDB = try RecordingDatabase(url: dbURL)
        #expect(try verifyDB.rows("PRAGMA auto_vacuum") { sqlite3_column_int64($0, 0) }.first == 2)

        // Case 3: Stranded in-flight request_id IS NOT NULL on an incremental DB whose chunks were all confirmed
        // and removed via direct Receipts (while the ReconcileResponse was lost).
        let more = try await addChunks(3, startingAt: 40, fixture: fixture, store: upgraded)
        let strandedRequest = try #require(await upgraded.nextReconciliationRequest(sourceDeviceID: source, beginNewRound: true))
        for chunk in more {
            let receipt = try Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID, audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256)
            _ = try await upgraded.applyReceipt(receipt)
        }
        #expect(try await upgraded.cleanupAcknowledgedChunks().count == 3)
        #expect(try await !upgraded.reconciliationRoundIsComplete())

        _ = try await upgraded.compactStorageIfNeeded()
        #expect(try await upgraded.reconciliationRoundIsComplete(),
                "Stranded request_id whose chunks are all removed must close so the next recording does not replay an obsolete request")
        let lateReply = try response(strandedRequest) { _ in .unknown }
        #expect(try await upgraded.applyReconciliationResponse(lateReply).ignored)
    }

    @Test func staleHighAudioBatchCursorClampsToMaxRowIDAndPreservesFiveMinuteBatching() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let now = Date()
        let session = UUID(), epoch = UUID()
        let source = fixture.envelope.manifest.sourceDeviceID
        try await store.saveIntent(.recording, sessionID: session)
        try await store.beginEpoch(sessionID: session, epochID: epoch, sourceDeviceID: source)
        let data = Data((0..<320).map { UInt8($0 % 251) })
        let audioHash = ContentHash.sha256(data)
        try data.write(to: fixture.source)

        // Seed 1 confirmed chunk (rowid 1), then inject a stale high audio_batch position (5000) simulating
        // an interrupted legacy VACUUM before cursor remap.
        let firstManifest = try ChunkManifest(
            sessionID: session, epochID: epoch, sourceDeviceID: source, sourceBuild: "clamp-test",
            sequence: 0, frames: FrameRange(start: 0, count: 160), timebaseHz: 16_000,
            wallClockAnchor: now, timezoneOffset: 0, codec: .pcmInt16, sampleRate: 16_000, channels: 1,
            decodedFrameCount: 160, byteCount: Int64(data.count), audioSHA256: audioHash,
            sealedAt: now, sourceKind: .fixture
        )
        let first = try await store.sealChunk(audioAt: fixture.source, envelope: ManifestEnvelope(manifest: firstManifest))
        _ = try await store.applyReceipt(Receipt(receiverDeviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID,
            chunkID: first.envelope.manifest.chunkID, audioSHA256: audioHash, manifestSHA256: first.envelope.manifestSHA256))
        _ = try await store.cleanupAcknowledgedChunks()
        do {
            let db = try RecordingDatabase(url: fixture.root.appendingPathComponent("watch/recording.sqlite"))
            try db.execute("INSERT OR REPLACE INTO control_positions(kind,position) VALUES('audio_batch',5000)")
        }

        // Calling audioTransferBatchEnd clamps stale 5000 -> 1 so a newly sealed chunk (rowid 2) still waits 5 minutes!
        let clamped = try await store.audioTransferBatchEnd(now: now, force: false)
        #expect(clamped == 1)

        let secondManifest = try ChunkManifest(
            sessionID: session, epochID: epoch, sourceDeviceID: source, sourceBuild: "clamp-test",
            sequence: 1, frames: FrameRange(start: 160, count: 160), timebaseHz: 16_000,
            wallClockAnchor: now.addingTimeInterval(60), timezoneOffset: 0, codec: .pcmInt16, sampleRate: 16_000, channels: 1,
            decodedFrameCount: 160, byteCount: Int64(data.count), audioSHA256: audioHash,
            sealedAt: now.addingTimeInterval(60), sourceKind: .fixture
        )
        _ = try await store.sealChunk(audioAt: fixture.source, envelope: ManifestEnvelope(manifest: secondManifest))
        let admittedAfterSeal = try await store.audioTransferBatchEnd(now: now.addingTimeInterval(65), force: false)
        #expect(admittedAfterSeal == 1, "Newly sealed chunk must wait for its 5-minute batch window instead of bypassing via stale high audio_batch")
        let delay = try await store.nextAudioBatchDelay(now: now.addingTimeInterval(65))
        #expect((delay ?? 0) > 200)
    }

    @Test func localSyncNeedsUploadableAudioOrAnUndeliveredReceipt() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let deletion = try DeleteSession(sessionID: UUID(), generation: 1, receiverDeviceID: fixture.receiverID,
                                         libraryInstanceID: fixture.libraryID)
        try await store.prepareDeletion(deletion, deviceID: fixture.envelope.manifest.sourceDeviceID)
        _ = try await store.completeDeletionAfterCaptureStopped(deletionID: deletion.deletionID)
        #expect(try await store.hasPendingControlMessages())
        #expect(try await !store.hasLocalSyncPayload(excluding: []))

        _ = try await store.sealChunk(audioAt: fixture.source, envelope: fixture.envelope)
        #expect(try await store.hasLocalSyncPayload(excluding: []))
        let applied = try await store.applyReceipt(fixture.receipt())
        #expect(try await store.pendingChunkCount() == 0)
        #expect(try await store.hasLocalSyncPayload(excluding: []))
        try await store.markControlPreserved(.receiptApplied(applied), receiverDeviceID: fixture.receiverID,
                                             libraryInstanceID: fixture.libraryID)
        #expect(try await !store.hasLocalSyncPayload(excluding: []))
    }

    @Test func unavailableAudioCannotHideALaterUploadableChunk() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(17, fixture: fixture, store: store)
        let unavailable = Set(chunks.map(\.envelope.manifest.chunkID))
        #expect(try await !store.hasLocalSyncPayload(excluding: unavailable))
        _ = try await addChunks(1, startingAt: 17, fixture: fixture, store: store)
        #expect(try await store.hasLocalSyncPayload(excluding: unavailable))
    }

    private func boundStore(_ fixture: RecordingFixture) async throws -> RecordingStore {
        let store = try fixture.store()
        try await store.bindReceiver(deviceID: fixture.receiverID, libraryInstanceID: fixture.libraryID)
        return store
    }

    @Test func deliveredReceiptsAreSkippedViaIndexWithoutBlockingNewUndeliveredReceipts() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(40, fixture: fixture, store: store)
        for chunk in chunks {
            let receipt = try Receipt(
                receiverDeviceID: fixture.receiverID,
                libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID,
                audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256
            )
            let applied = try await store.applyReceipt(receipt)
            try await store.markControlPreserved(.receiptApplied(applied),
                                                 receiverDeviceID: fixture.receiverID,
                                                 libraryInstanceID: fixture.libraryID)
        }
        #expect(try await !store.hasPendingControlMessages())
        let reopened = try fixture.store()
        #expect(try await !reopened.hasPendingControlMessages())

        let extra = try await addChunks(1, startingAt: 40, fixture: fixture, store: reopened)
        let newReceipt = try Receipt(
            receiverDeviceID: fixture.receiverID,
            libraryInstanceID: fixture.libraryID,
            chunkID: extra[0].envelope.manifest.chunkID,
            audioSHA256: extra[0].envelope.manifest.audioSHA256,
            manifestSHA256: extra[0].envelope.manifestSHA256
        )
        let newApplied = try await reopened.applyReceipt(newReceipt)
        #expect(try await reopened.hasPendingControlMessages())
        let pending = try await reopened.controlBatch(kind: .receipt, after: 0, limit: 8)
        #expect(pending.map(\.message) == [.receiptApplied(newApplied)])
    }

    @Test func receiptAppliedBatchMarksAllConstituentReceiptsDeliveredInOneTransaction() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(ReceiptBatchLimits.maximumItems, fixture: fixture, store: store)
        var appliedItems: [ReceiptApplied] = []
        for chunk in chunks {
            let receipt = try Receipt(
                receiverDeviceID: fixture.receiverID,
                libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID,
                audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256
            )
            appliedItems.append(try await store.applyReceipt(receipt))
        }
        #expect(try await store.hasPendingControlMessages())
        let packed = try ControlMessage.packReceiptsApplied(appliedItems)
        try await store.markControlPreserved(
            packed,
            receiverDeviceID: fixture.receiverID,
            libraryInstanceID: fixture.libraryID
        )
        #expect(try await !store.hasPendingControlMessages())
        #expect(try await store.controlBatch(kind: .receipt, after: 0, limit: 32).isEmpty)
    }

    @Test func savedReceiptCursorTracksUnsubmittedItemsWithoutReplayingSubmittedOnes() async throws {
        let fixture = try RecordingFixture()
        defer { fixture.clean() }
        let store = try await boundStore(fixture)
        let chunks = try await addChunks(6, fixture: fixture, store: store)
        var firstReceipt: Receipt?
        for (index, chunk) in chunks.prefix(5).enumerated() {
            let receipt = try Receipt(
                receiverDeviceID: fixture.receiverID,
                libraryInstanceID: fixture.libraryID,
                chunkID: chunk.envelope.manifest.chunkID,
                audioSHA256: chunk.envelope.manifest.audioSHA256,
                manifestSHA256: chunk.envelope.manifestSHA256
            )
            if index == 0 { firstReceipt = receipt }
            _ = try await store.applyReceipt(receipt)
        }
        let firstBatch = try await store.controlBatch(kind: .receipt, after: 0, limit: 12)
        #expect(firstBatch.count == 5)
        let savedPosition = try #require(firstBatch.last?.sequence)
        try await store.saveControlPosition(savedPosition, kind: .receipt)

        // After advancing the saved cursor without interactive delivery confirmation yet,
        // unsubmitted checks report idle while full undelivered checks still see the 5 rows.
        #expect(try await !store.hasPendingReceiptControls(afterSavedPosition: true))
        #expect(try await store.hasPendingReceiptControls(afterSavedPosition: false))
        #expect(try await !store.hasPendingControlMessages(afterSavedPositions: true))

        // Arriving receipt #6 only reads [6], never re-packing [1..5].
        let sixth = chunks[5]
        let sixthReceipt = try Receipt(
            receiverDeviceID: fixture.receiverID,
            libraryInstanceID: fixture.libraryID,
            chunkID: sixth.envelope.manifest.chunkID,
            audioSHA256: sixth.envelope.manifest.audioSHA256,
            manifestSHA256: sixth.envelope.manifestSHA256
        )
        _ = try await store.applyReceipt(sixthReceipt)
        #expect(try await store.hasPendingReceiptControls(afterSavedPosition: true))
        let nextBatch = try await store.controlBatch(kind: .receipt, after: savedPosition, limit: 12)
        #expect(nextBatch.count == 1)

        // Re-receiving the exact same Receipt (same receiptID) rewinds SQLite's saved position to 0.
        let resentFirst = try #require(firstReceipt)
        _ = try await store.applyReceipt(resentFirst)
        #expect(try await store.controlPosition(kind: .receipt) == 0)
    }

    private func response(_ request: ReconcileRequest, state: (ReconcileChunkIdentity) throws -> ReconcileItemState) throws -> ReconcileResponse {
        try ReconcileResponse(requestID: request.messageID, requestSHA256: request.requestSHA256,
            sourceDeviceID: request.sourceDeviceID, receiverDeviceID: request.receiverDeviceID, libraryInstanceID: request.libraryInstanceID,
            results: request.items.map { try ReconcileResult(chunkID: $0.chunkID, state: state($0)) })
    }
}

func removeSchemaFiveTables(_ database: RecordingDatabase) throws {
    for table in ["control_deliveries", "control_positions"] { try database.execute("DROP TABLE IF EXISTS \(table)") }
    for table in ["reconciliation_receipt_holds", "reconciliation_file_actions", "reconciliation_round", "reconciliation_requests", "recording_status"] {
        try database.execute("DROP TABLE \(table)")
    }
}

private func addChunks(_ count: Int, startingAt offset: Int = 0, fixture: RecordingFixture, store: RecordingStore) async throws -> [RecordedChunk] {
    var chunks: [RecordedChunk] = []
    let original = fixture.envelope.manifest
    for index in offset..<(offset + count) {
        let data = Data((0..<320).map { UInt8(($0 + index * 7) % 251) })
        let source = fixture.root.appendingPathComponent("source-\(index).pcm")
        try data.write(to: source)
        let manifest = try ChunkManifest(sessionID: original.sessionID, epochID: original.epochID,
            sourceDeviceID: original.sourceDeviceID, sourceBuild: "reconciliation-tests", sequence: Int64(index),
            frames: FrameRange(start: Int64(index * 160), count: 160), timebaseHz: 16_000,
            wallClockAnchor: original.wallClockAnchor, timezoneOffset: original.timezoneOffset,
            codec: .pcmInt16, sampleRate: 16_000, channels: 1, decodedFrameCount: 160,
            byteCount: Int64(data.count), audioSHA256: ContentHash.sha256(data), sourceKind: .fixture)
        chunks.append(try await store.sealChunk(audioAt: source, envelope: ManifestEnvelope(manifest: manifest)))
    }
    return chunks
}
