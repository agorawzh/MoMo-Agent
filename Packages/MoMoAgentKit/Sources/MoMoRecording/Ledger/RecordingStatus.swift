import CSQLite
import Foundation
import MoMoContracts

public struct RecordingQueueSummary: Sendable {
    public let sealedDuration: TimeInterval
    public let pendingDuration: TimeInterval
    public let pendingChunkCount: Int
    public let pendingBytes: Int64
}

extension RecordingStore {
    /// Cold launches have no live sampler. Read queue metadata without opening historical audio
    /// or JSON-decoding ready chunk envelopes inside WatchConnectivity's 2-second CPU grant.
    public func coldStatus(sourceDeviceID: UUID, sourceBuild: String) throws -> StatusSnapshot {
        let queue = try pendingByteSummary()
        let payload = try WatchCaptureStatus(receiverLibraryInstanceID: boundReceiver()?.libraryInstanceID,
            sessionID: nil, epochID: nil, activity: .idle, capturedDuration: 0, sealedDuration: 0,
            pendingChunkCount: queue.pendingChunkCount, pendingBytes: queue.pendingBytes, audioBatchVersion: 1)
        return try saveStatus(sourceDeviceID: sourceDeviceID, sourceBuild: sourceBuild, payload: payload,
            refreshObservation: true)
    }

    public func pendingByteSummary() throws -> (pendingChunkCount: Int, pendingBytes: Int64) {
        func readAggregate() throws -> (count: Int, knownBytes: Int64, missingCount: Int64) {
            try database.rows("""
                SELECT COUNT(*), COALESCE(SUM(byte_count), 0), COALESCE(SUM(CASE WHEN byte_count IS NULL THEN 1 ELSE 0 END), 0)
                FROM chunks WHERE state='ready'
                """) { row in
                (
                    count: Int(sqlite3_column_int64(row, 0)),
                    knownBytes: sqlite3_column_int64(row, 1),
                    missingCount: sqlite3_column_int64(row, 2)
                )
            }.first ?? (count: 0, knownBytes: 0, missingCount: 0)
        }
        // Lock-free fast path in steady state when all ready rows already have indexed byte_count.
        let fast = try readAggregate()
        guard fast.missingCount > 0 else {
            return (fast.count, fast.knownBytes)
        }
        // Read legacy rows, backfill validated metadata, and re-aggregate atomically.
        return try database.transaction {
            let legacyRows = try database.rows(
                "SELECT rowid, envelope FROM chunks WHERE state='ready' AND byte_count IS NULL"
            ) { (sqlite3_column_int64($0, 0), RecordingDatabase.data($0, 1)) }
            noteColdStatusDecodedRows(legacyRows.count)
            if !legacyRows.isEmpty {
                try backfillChunkMetadata(legacyRows) { _ in }
            }
            let refreshed = try readAggregate()
            guard refreshed.missingCount == 0, refreshed.knownBytes >= 0 else {
                throw RecordingReconciliationError.responseMismatch
            }
            return (refreshed.count, refreshed.knownBytes)
        }
    }

    public func queueSummary(sessionID: UUID?) throws -> RecordingQueueSummary {
        do {
            return try database.transaction {
                let version = try database.rows("PRAGMA data_version") { sqlite3_column_int64($0, 0) }.first
                // Another connection may write during tests or recovery. Rebuild from its committed state.
                if queueDataVersion != version || queueIndex?.sealedSessionID != sessionID { queueIndex = nil }
                let index = queueIndex ?? RecordingQueueIndex(sealedSessionID: sessionID)
                let changes = database.changedChunkRows
                let rows: [(Int64, ManifestEnvelope, String)]
                if queueIndex == nil {
                    if let sessionID {
                        rows = try database.rows("SELECT rowid,envelope,state FROM chunks WHERE state='ready' OR session_id=?",
                            [.text(sessionID.uuidString)], read: Self.queueRow)
                    } else {
                        rows = try database.rows("SELECT rowid,envelope,state FROM chunks WHERE state='ready'", read: Self.queueRow)
                    }
                } else if changes.isEmpty {
                    rows = []
                } else {
                    // SQLite rowids originate from its update hook, not external input.
                    let ids = changes.map(String.init).joined(separator: ",")
                    rows = try database.rows("SELECT rowid,envelope,state FROM chunks WHERE rowid IN (\(ids))", read: Self.queueRow)
                }
                noteQueueDecodedRows(rows.count)
                try index.apply(rows, changedRows: changes)
                let sealed = try sessionID.map { try isDeleted($0) ? 0 : index.sealedDuration(sessionID: $0) } ?? 0
                queueIndex = index
                queueDataVersion = version
                database.acknowledgeChunkChanges()
                return RecordingQueueSummary(sealedDuration: sealed, pendingDuration: index.pendingDuration,
                    pendingChunkCount: index.pendingCount, pendingBytes: index.pendingBytes)
            }
        } catch {
            // Failed validation/COMMIT cannot leave a partially updated derived cache in use.
            queueIndex = nil
            throw error
        }
    }

    private static func queueRow(_ row: OpaquePointer) throws -> (Int64, ManifestEnvelope, String) {
        (sqlite3_column_int64(row, 0), try WireJSON.decode(ManifestEnvelope.self, from: RecordingDatabase.data(row, 1)),
         RecordingDatabase.text(row, 2))
    }

    /// Replays reuse the last snapshot; an explicit fresh observation advances its source timestamp and revision.
    public func saveStatus(sourceDeviceID: UUID, sourceBuild: String, payload: WatchCaptureStatus,
                           sampledAt: Date = Date(), refreshObservation: Bool = false) throws -> StatusSnapshot {
        try payload.validate()
        if !refreshObservation,
           let record = try database.rows("SELECT payload FROM recording_status WHERE id=1", read: { RecordingDatabase.data($0, 0) }).first,
           !record.isEmpty {
            let previous = try WireJSON.decode(StatusSnapshot.self, from: record)
            if previous.sourceDeviceID == sourceDeviceID,
               previous.sourceBuild == sourceBuild,
               previous.payload == .watch(payload) {
                return previous
            }
        }
        return try database.transaction {
            guard let record = try database.rows("SELECT store_id,revision,payload FROM recording_status WHERE id=1", read: { row in
                (RecordingDatabase.text(row, 0), sqlite3_column_int64(row, 1), RecordingDatabase.data(row, 2))
            }).first, let storeID = UUID(uuidString: record.0) else { throw RecordingReconciliationError.responseMismatch }
            if !record.2.isEmpty {
                let previous = try WireJSON.decode(StatusSnapshot.self, from: record.2)
                if !refreshObservation, previous.sourceDeviceID == sourceDeviceID, previous.sourceBuild == sourceBuild, previous.payload == .watch(payload) {
                    return previous
                }
            }
            guard record.1 < Int64.max else { throw RecordingReconciliationError.invalidCursor }
            let snapshot = try StatusSnapshot(sourceDeviceID: sourceDeviceID, sourceBuild: sourceBuild,
                sourceStoreInstanceID: storeID, revision: record.1 + 1, sampledAt: sampledAt, payload: .watch(payload))
            let encoded = try WireJSON.encode(snapshot)
            try database.execute("UPDATE recording_status SET revision=?,payload=? WHERE id=1", [.integer(snapshot.revision), .blob(encoded)])
            return try WireJSON.decode(StatusSnapshot.self, from: encoded)
        }
    }
}
