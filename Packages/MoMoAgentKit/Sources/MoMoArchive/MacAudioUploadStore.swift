import Foundation
import MoMoContracts

public struct PendingMacAudioChunk: Sendable, Identifiable, Equatable {
    public let chunkID: UUID
    public let sessionID: UUID
    public let deviceID: UUID
    public let chunkSeq: Int
    public let recordedAt: Date
    public let durationSec: Double
    public let timezoneOffset: Int
    public let sourceKind: String
    public let codec: String
    public let sampleRate: Int
    public let audioSHA256: String
    public let audioURL: URL
    public let byteCount: Int64
    public let isRetry: Bool

    public var id: UUID { chunkID }
}

public struct UnsettledMacAudioChunk: Sendable, Equatable {
    public let wasFailed: Bool
    public let chunkID: UUID
    public let sessionID: UUID

    public init(chunkID: UUID, sessionID: UUID, wasFailed: Bool = false) {
        self.wasFailed = wasFailed
        self.chunkID = chunkID
        self.sessionID = sessionID
    }
}

public struct MacAudioUploadCounts: Sendable, Equatable {
    public let pending: Int
    public let uploaded: Int
    public let failed: Int
    public let permanentFailed: Int

    public init(pending: Int = 0, uploaded: Int = 0, failed: Int = 0, permanentFailed: Int = 0) {
        self.pending = pending
        self.uploaded = uploaded
        self.failed = failed
        self.permanentFailed = permanentFailed
    }
}

public struct MacRemoteTranscriptSpanInput: Sendable, Equatable {
    public let id: UUID
    public let text: String
    public let recordedAt: Date
    public let endAt: Date?
    public let speaker: String?
    public let isOwner: Bool?
    public let timezoneOffset: Int?

    public init(
        id: UUID,
        text: String,
        recordedAt: Date,
        endAt: Date? = nil,
        speaker: String? = nil,
        isOwner: Bool? = nil,
        timezoneOffset: Int? = nil
    ) {
        self.id = id
        self.text = text
        self.recordedAt = recordedAt
        self.endAt = endAt
        self.speaker = speaker
        self.isOwner = isOwner
        self.timezoneOffset = timezoneOffset
    }
}

public struct MacRemoteAudioChunkInput: Sendable, Equatable {
    public let chunkID: UUID
    public let sequence: Int
    public let recordedAt: Date
    public let durationSeconds: Double
    public let codec: String
    public let byteCount: Int64
    public let existsOnMac: Bool

    public init(
        chunkID: UUID,
        sequence: Int,
        recordedAt: Date,
        durationSeconds: Double,
        codec: String,
        byteCount: Int64,
        existsOnMac: Bool
    ) {
        self.chunkID = chunkID
        self.sequence = sequence
        self.recordedAt = recordedAt
        self.durationSeconds = durationSeconds
        self.codec = codec
        self.byteCount = byteCount
        self.existsOnMac = existsOnMac
    }
}

public struct MacRestoredPlaceholderSession: Sendable, Equatable {
    public let sessionID: UUID
    public let remoteSourceID: String

    public init(sessionID: UUID, remoteSourceID: String) {
        self.sessionID = sessionID
        self.remoteSourceID = remoteSourceID
    }
}

extension ArchiveStore {
    /// Returns locally stored audio chunks that need to be uploaded to Mac:
    /// - All chunks that have not yet been transcribed (`j.state IS NULL OR j.state != 'complete'`)
    /// - Any chunk explicitly queued/retrying in `mac_audio_uploads` (`pending` / `failed`)
    /// Skips legacy already-transcribed historical chunks (`j.state = 'complete'` with no upload row)
    /// so upgrading from on-device ASR never backfills tens of thousands of settled/silent old segments.
    private func hasOrphanChunksWithoutJob(version: (dataVersion: Int64, revision: UInt64)) throws -> Bool {
        if let cached = cachedHasOrphanChunksWithoutJob,
           cached.dataVersion == version.dataVersion,
           cached.revision == version.revision {
            return cached.value
        }
        // `transcription_jobs.chunk_id` is UNIQUE NOT NULL REFERENCES chunks(id) with foreign_keys=ON,
        // so equal counts guarantee every chunk has a transcription_jobs row (j.state IS NULL impossible).
        let row = try database.rows("SELECT (SELECT COUNT(*) FROM chunks), (SELECT COUNT(*) FROM transcription_jobs)").first
        let chunksCount = row?.integer(0) ?? 0
        let jobsCount = row?.integer(1) ?? 0
        let hasOrphans = jobsCount < chunksCount
        cachedHasOrphanChunksWithoutJob = (version.dataVersion, version.revision, hasOrphans)
        return hasOrphans
    }

    public func pendingMacAudioUploads(limit: Int = 16, now: Date = Date()) throws -> [PendingMacAudioChunk] {
        guard (1...128).contains(limit) else { throw ArchiveError.invalidQuery }
        let version = try currentMacUploadVersion()
        let nowTimestamp = now.timeIntervalSince1970
        let rows: [SQLRow]
        if try !hasOrphanChunksWithoutJob(version: version) {
            rows = try database.rows("""
                WITH candidates(chunk_id) AS MATERIALIZED (
                    SELECT chunk_id FROM mac_audio_uploads
                    WHERE upload_state IN ('pending', 'failed')
                      AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    UNION
                    SELECT chunk_id FROM transcription_jobs
                    WHERE state != 'complete'
                )
                SELECT c.id, c.session_id, c.manifest, c.relative_path, COALESCE(u.retry_count, 0)
                FROM candidates cand
                CROSS JOIN chunks c ON c.id = cand.chunk_id
                CROSS JOIN sessions s ON s.id = c.session_id
                LEFT JOIN mac_audio_uploads u ON u.chunk_id = c.id
                LEFT JOIN transcription_jobs j ON j.chunk_id = c.id
                WHERE s.deleted = 0
                  AND c.retention = 'present'
                  AND (
                    u.upload_state IN ('pending', 'failed')
                    OR (u.upload_state IS NULL AND (j.state IS NULL OR j.state != 'complete'))
                  )
                  AND (u.next_retry_at IS NULL OR u.next_retry_at <= ?)
                ORDER BY CASE WHEN j.state IS NULL OR j.state != 'complete' THEN 0 ELSE 1 END ASC,
                         c.sealed_at DESC,
                         c.storage_sequence DESC
                LIMIT ?
                """, [.double(nowTimestamp), .double(nowTimestamp), .integer(Int64(limit))])
        } else {
            rows = try database.rows("""
                SELECT c.id, c.session_id, c.manifest, c.relative_path, COALESCE(u.retry_count, 0)
                FROM chunks c
                JOIN sessions s ON s.id = c.session_id
                LEFT JOIN mac_audio_uploads u ON u.chunk_id = c.id
                LEFT JOIN transcription_jobs j ON j.chunk_id = c.id
                WHERE s.deleted = 0
                  AND c.retention = 'present'
                  AND (
                    u.upload_state IN ('pending', 'failed')
                    OR (u.upload_state IS NULL AND (j.state IS NULL OR j.state != 'complete'))
                  )
                  AND (u.next_retry_at IS NULL OR u.next_retry_at <= ?)
                ORDER BY CASE WHEN j.state IS NULL OR j.state != 'complete' THEN 0 ELSE 1 END ASC,
                         c.sealed_at DESC,
                         c.storage_sequence DESC
                LIMIT ?
                """, [.double(nowTimestamp), .integer(Int64(limit))])
        }

        var out: [PendingMacAudioChunk] = []
        out.reserveCapacity(rows.count)
        for row in rows {
            let chunkID = try row.requireUUID(0)
            let sessionID = try row.requireUUID(1)
            let manifest = try WireJSON.decode(ChunkManifest.self, from: row.requireData(2))
            let relPath = try row.requireString(3)
            let url = rootURL.appendingPathComponent(relPath)
            // Do not silently skip missing files inside LIMIT; return them so AudioUploadCoordinator
            // isolates missing-file chunks as permanent_failed instead of head-of-line blocking older chunks.
            let timebase = manifest.timebaseHz > 0 ? manifest.timebaseHz : Double(max(16_000, manifest.sampleRate))
            // `manifest.wallClockAnchor` is the epoch start; each chunk starts at `wallClockAnchor + frames.start / timebaseHz`.
            let chunkRecordedAt = manifest.wallClockAnchor.addingTimeInterval(Double(manifest.frames.start) / timebase)
            let duration = max(0.5, Double(manifest.frames.count) / timebase)
            let srcKind: String = (manifest.sourceKind == .phone) ? "earphone" : "watch"
            out.append(PendingMacAudioChunk(
                chunkID: chunkID,
                sessionID: sessionID,
                deviceID: manifest.sourceDeviceID,
                chunkSeq: Int(max(0, manifest.sequence)),
                recordedAt: chunkRecordedAt,
                durationSec: duration,
                timezoneOffset: manifest.timezoneOffset,
                sourceKind: srcKind,
                codec: manifest.codec.rawValue,
                sampleRate: Int(manifest.sampleRate),
                audioSHA256: manifest.audioSHA256,
                audioURL: url,
                byteCount: manifest.byteCount,
                isRetry: (row.integer(4) ?? 0) > 0
            ))
        }
        return out
    }

    public func markMacAudioChunkUploaded(chunkID: UUID, remoteSHA256: String, remoteSourceID: String) throws {
        try markMacAudioChunksUploaded([(chunkID: chunkID, remoteSHA256: remoteSHA256, remoteSourceID: remoteSourceID)])
    }

    public func markMacAudioChunksUploaded(_ receipts: [(chunkID: UUID, remoteSHA256: String, remoteSourceID: String)]) throws {
        guard !receipts.isEmpty else { return }
        let now = Date().timeIntervalSince1970
        try database.transaction {
            for item in receipts {
                try database.execute("""
                    INSERT INTO mac_audio_uploads(chunk_id, upload_state, remote_sha256, remote_source_id, uploaded_at, last_error, retry_count, next_retry_at)
                    VALUES(?, 'uploaded', ?, ?, ?, NULL, 0, NULL)
                    ON CONFLICT(chunk_id) DO UPDATE SET
                        upload_state='uploaded', remote_sha256=excluded.remote_sha256,
                        remote_source_id=excluded.remote_source_id, uploaded_at=excluded.uploaded_at,
                        last_error=NULL, retry_count=0, next_retry_at=NULL
                    """, [
                    .text(item.chunkID.uuidString),
                    .text(item.remoteSHA256),
                    .text(item.remoteSourceID),
                    .double(now)
                ])
            }
        }
    }

    public func markMacAudioChunkFailed(
        chunkID: UUID,
        error: String,
        permanent: Bool = false,
        now: Date = Date(),
        retryDelay: TimeInterval? = nil
    ) throws {
        let existingRetry = try database.rows(
            "SELECT retry_count FROM mac_audio_uploads WHERE chunk_id = ?",
            [.text(chunkID.uuidString)]
        ).first?.integer(0) ?? 0
        let nextAttempts = existingRetry + 1
        let state = permanent ? "permanent_failed" : "failed"
        let computedDelay: TimeInterval?
        if permanent {
            computedDelay = nil
        } else if let retryDelay {
            computedDelay = max(0, retryDelay)
        } else {
            // Bounded exponential backoff: 15s, 30s, 60s, 120s, 240s, 480s, capped at 600s.
            let expStep = min(6, Int(max(0, nextAttempts - 1)))
            computedDelay = min(600, 15.0 * pow(2.0, Double(expStep)))
        }
        let nextRetryValue: SQLValue = computedDelay.map { .double(now.timeIntervalSince1970 + $0) } ?? .null
        try database.execute("""
            INSERT INTO mac_audio_uploads(chunk_id, upload_state, last_error, retry_count, next_retry_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(chunk_id) DO UPDATE SET
                upload_state=CASE WHEN upload_state='uploaded' THEN 'uploaded' ELSE excluded.upload_state END,
                last_error=CASE WHEN upload_state='uploaded' THEN last_error ELSE excluded.last_error END,
                retry_count=CASE WHEN upload_state='uploaded' THEN retry_count ELSE excluded.retry_count END,
                next_retry_at=CASE WHEN upload_state='uploaded' THEN NULL ELSE excluded.next_retry_at END
            """, [
            .text(chunkID.uuidString),
            .text(state),
            .text(String(error.prefix(400))),
            .integer(nextAttempts),
            nextRetryValue
        ])
    }

    /// Clears transient backoff timers (e.g. when network reachability recovers or user requests retry)
    /// without reviving permanently rejected chunks.
    public func resetTransientMacAudioUploadBackoff() throws {
        try database.execute("UPDATE mac_audio_uploads SET next_retry_at = NULL WHERE upload_state = 'failed'")
    }

    public func macSyncedSourceRevisions() throws -> [String: String] {
        let rows = try database.rows("SELECT source_id, revision FROM mac_synced_source_revisions")
        var result: [String: String] = [:]
        result.reserveCapacity(rows.count)
        for row in rows {
            if let sid = row.string(0), let rev = row.string(1) {
                result[sid] = rev
            }
        }
        return result
    }

    /// Only complete, consecutive pages of one revision may seed a resumed download.
    public func macTranscriptDownloadPages(sourceID: String, revision: String) throws -> [(nextOffset: Int, spans: Data)] {
        try database.execute("DELETE FROM mac_transcript_download_pages WHERE source_id = ? AND revision != ?", [.text(sourceID), .text(revision)])
        let rows = try database.rows("""
            SELECT offset, next_offset, spans FROM mac_transcript_download_pages
            WHERE source_id = ? AND revision = ? ORDER BY offset
            """, [.text(sourceID), .text(revision)])
        var offset = 0
        var pages: [(nextOffset: Int, spans: Data)] = []
        for row in rows {
            guard try row.requireInt(0) == offset else { break }
            offset = Int(try row.requireInt(1))
            pages.append((offset, try row.requireData(2)))
        }
        return pages
    }

    public func saveMacTranscriptDownloadPage(sourceID: String, revision: String, sessionID: UUID,
                                             offset: Int, nextOffset: Int, spans: Data) throws {
        try database.execute("""
            INSERT OR REPLACE INTO mac_transcript_download_pages(source_id, revision, session_id, offset, next_offset, spans)
            VALUES (?, ?, ?, ?, ?, ?)
            """, [.text(sourceID), .text(revision), .text(sessionID.uuidString),
                  .integer(Int64(offset)), .integer(Int64(nextOffset)), .blob(spans)])
    }

    public func setMacSyncedSourceRevision(sourceID: String, revision: String) throws {
        try database.transaction {
            try database.execute("""
                INSERT INTO mac_synced_source_revisions(source_id, revision, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET revision=excluded.revision, updated_at=excluded.updated_at
                """, [.text(sourceID), .text(revision), .double(Date().timeIntervalSince1970)])
            try database.execute("DELETE FROM mac_transcript_download_pages WHERE source_id = ?", [.text(sourceID)])
        }
    }

    public func clearMacSyncedSourceRevisions() throws {
        try database.transaction {
            try database.execute("DELETE FROM mac_synced_source_revisions")
            try database.execute("DELETE FROM mac_transcript_download_pages")
        }
    }

    /// Returns uploaded chunk IDs whose local `transcription_jobs` row is still pending so iPhone
    /// can poll Mac's `/v1/audio/chunks/batch-status` and mark silent/done/failed chunks cleanly.
    public func uploadedUnsettledMacAudioChunks(limit: Int = 64, offset: Int = 0, now: Date = Date()) throws -> [UnsettledMacAudioChunk] {
        guard (1...256).contains(limit), offset >= 0 else { throw ArchiveError.invalidQuery }
        let nowTimestamp = now.timeIntervalSince1970
        let version = try currentMacUploadVersion()
        if offset == 0,
           let cached = cachedUnsettledMacAudioEmpty,
           cached.dataVersion == version.dataVersion,
           cached.revision == version.revision,
           cached.nextRecheckAt.map({ nowTimestamp < $0 }) ?? true {
            return []
        }
        // Drive from `transcription_jobs WHERE state != 'complete'` (partial index `transcription_jobs_incomplete`)
        // so 40k+ completed uploaded chunks are never scanned.
        let rows = try database.rows("""
            SELECT u.chunk_id, c.session_id, j.state
            FROM transcription_jobs j
            CROSS JOIN mac_audio_uploads u ON u.chunk_id = j.chunk_id
            CROSS JOIN chunks c ON c.id = j.chunk_id
            CROSS JOIN sessions s ON s.id = c.session_id
            WHERE j.state != 'complete' AND u.upload_state = 'uploaded' AND s.deleted = 0
              AND (j.state != 'failed' OR COALESCE(u.failed_status_recheck_at, 0) <= ?)
            ORDER BY (j.state = 'failed'), u.uploaded_at DESC, u.chunk_id ASC
            LIMIT ? OFFSET ?
            """, [.double(nowTimestamp), .integer(Int64(limit)), .integer(Int64(offset))])
        if offset == 0 {
            if rows.isEmpty {
                let nextRecheck = try database.rows("""
                    SELECT MIN(u.failed_status_recheck_at)
                    FROM transcription_jobs j
                    CROSS JOIN mac_audio_uploads u ON u.chunk_id = j.chunk_id
                    CROSS JOIN chunks c ON c.id = j.chunk_id
                    CROSS JOIN sessions s ON s.id = c.session_id
                    WHERE j.state = 'failed' AND u.upload_state = 'uploaded' AND s.deleted = 0
                      AND u.failed_status_recheck_at IS NOT NULL
                    """).first?.double(0)
                cachedUnsettledMacAudioEmpty = (version.dataVersion, version.revision, nextRecheck)
            } else {
                cachedUnsettledMacAudioEmpty = nil
            }
        }
        return rows.compactMap { row in
            guard let chunkID = try? row.requireUUID(0),
                  let sessionID = try? row.requireUUID(1) else { return nil }
            return UnsettledMacAudioChunk(chunkID: chunkID, sessionID: sessionID, wasFailed: row.string(2) == "failed")
        }
    }

    public func uploadedUnsettledMacAudioChunkIDs(limit: Int = 64, offset: Int = 0) throws -> [UUID] {
        try uploadedUnsettledMacAudioChunks(limit: limit, offset: offset).map(\.chunkID)
    }

    /// Re-queues locally present chunks that Mac reports as `uploaded: false` (e.g. after Mac DB reset/restore).
    public func requeueMissingRemoteMacAudioChunks(_ chunkIDs: [UUID]) throws -> Int {
        guard !chunkIDs.isEmpty else { return 0 }
        var requeued = 0
        try database.transaction {
            for cid in chunkIDs {
                let present = try database.rows(
                    "SELECT 1 FROM chunks WHERE id = ? AND retention = 'present'",
                    [.text(cid.uuidString)]
                ).first != nil
                guard present else { continue }
                try database.execute("""
                    UPDATE mac_audio_uploads
                    SET upload_state = 'pending', remote_sha256 = NULL, uploaded_at = NULL,
                        last_error = 'Mac missing chunk; requeued', retry_count = 0, next_retry_at = NULL
                    WHERE chunk_id = ? AND upload_state = 'uploaded'
                    """, [.text(cid.uuidString)])
                requeued += 1
            }
        }
        return requeued
    }

    /// Updates local `transcription_jobs` from Mac's chunk transcription status (`done` / `silent` / `failed`)
    /// so Timeline & RecordingSummary leave "等待转录" cleanly without requiring local iPhone ASR.
    public func markMacAudioChunksStatus(_ statuses: [UUID: String]) throws -> Int {
        guard !statuses.isEmpty else { return 0 }
        var changed = 0
        try database.transaction {
            for (chunkID, rawStatus) in statuses {
                let lower = rawStatus.lowercased()
                let jobState: String
                let errorCode: SQLValue
                let expectedErrorString: String
                switch lower {
                case "pending", "processing":
                    let resumed = try database.rows("""
                        UPDATE transcription_jobs SET state='pending', error_code=NULL
                        WHERE chunk_id=? AND state='failed' RETURNING chunk_id
                        """, [.text(chunkID.uuidString)])
                    changed += resumed.count
                    continue
                case "done":
                    jobState = "complete"
                    errorCode = .null
                    expectedErrorString = ""
                case "silent":
                    jobState = "complete"
                    errorCode = .text("no_speech")
                    expectedErrorString = "no_speech"
                case "failed":
                    try database.execute("UPDATE mac_audio_uploads SET failed_status_recheck_at = ? WHERE chunk_id = ?",
                                         [.double(Date().addingTimeInterval(300).timeIntervalSince1970), .text(chunkID.uuidString)])
                    jobState = "failed"
                    errorCode = .text("mac_transcription_failed")
                    expectedErrorString = "mac_transcription_failed"
                default:
                    continue
                }
                let needsUpdate = try database.rows(
                    "SELECT state, COALESCE(error_code, '') FROM transcription_jobs WHERE chunk_id = ?",
                    [.text(chunkID.uuidString)]
                ).first.map { $0.string(0) != jobState || $0.string(1) != expectedErrorString } ?? false
                guard needsUpdate else { continue }
                try database.execute(
                    "UPDATE transcription_jobs SET state = ?, error_code = ? WHERE chunk_id = ?",
                    [.text(jobState), errorCode, .text(chunkID.uuidString)]
                )
                changed += 1
            }
        }
        return changed
    }

    /// Clears local failure backoff and transitions failed chunks in `sessionID` back to `pending`
    /// after the user manually requests re-transcription from the Timeline detail view.
    public func resetFailedMacAudioChunksForRetry(sessionID: UUID) throws -> Int {
        var updated = 0
        try database.transaction {
            try database.execute("""
                UPDATE mac_audio_uploads
                SET failed_status_recheck_at = NULL,
                    next_retry_at = CASE WHEN upload_state = 'failed' THEN NULL ELSE next_retry_at END
                WHERE chunk_id IN (SELECT id FROM chunks WHERE session_id = ?)
                """, [.text(sessionID.uuidString)])
            let rows = try database.rows("""
                UPDATE transcription_jobs
                SET state = 'pending', error_code = NULL
                WHERE chunk_id IN (SELECT id FROM chunks WHERE session_id = ?)
                  AND state = 'failed'
                RETURNING chunk_id
                """, [.text(sessionID.uuidString)])
            updated = rows.count
        }
        return updated
    }

    private func currentMacUploadVersion() throws -> (dataVersion: Int64, revision: UInt64) {
        let dataVersion = try database.rows("PRAGMA data_version").first?.integer(0) ?? 0
        return (dataVersion, database.macUploadRevision)
    }

    public func macAudioUploadCounts() throws -> MacAudioUploadCounts {
        let version = try currentMacUploadVersion()
        if let cached = cachedMacAudioUploadCounts,
           cached.dataVersion == version.dataVersion,
           cached.revision == version.revision {
            return cached.value
        }
        #if DEBUG
        macAudioUploadCountsQueryCount += 1
        #endif
        let pending: Int64
        if try !hasOrphanChunksWithoutJob(version: version) {
            pending = try database.rows("""
                WITH pending_candidates(chunk_id) AS MATERIALIZED (
                    SELECT chunk_id FROM mac_audio_uploads WHERE upload_state = 'pending'
                    UNION
                    SELECT chunk_id FROM transcription_jobs WHERE state != 'complete'
                )
                SELECT COUNT(*)
                FROM pending_candidates cand
                CROSS JOIN chunks c ON c.id = cand.chunk_id
                CROSS JOIN sessions s ON s.id = c.session_id
                LEFT JOIN mac_audio_uploads u ON u.chunk_id = c.id
                LEFT JOIN transcription_jobs j ON j.chunk_id = c.id
                WHERE c.retention = 'present' AND s.deleted = 0
                  AND (
                    u.upload_state = 'pending'
                    OR (u.upload_state IS NULL AND (j.state IS NULL OR j.state != 'complete'))
                  )
                """).first?.integer(0) ?? 0
        } else {
            pending = try database.rows("""
                SELECT COUNT(*) FROM chunks c
                JOIN sessions s ON s.id = c.session_id
                LEFT JOIN mac_audio_uploads u ON u.chunk_id = c.id
                LEFT JOIN transcription_jobs j ON j.chunk_id = c.id
                WHERE c.retention = 'present' AND s.deleted = 0
                  AND (
                    u.upload_state = 'pending'
                    OR (u.upload_state IS NULL AND (j.state IS NULL OR j.state != 'complete'))
                  )
                """).first?.integer(0) ?? 0
        }
        let uploaded = try database.rows(
            "SELECT COUNT(*) FROM mac_audio_uploads WHERE upload_state = 'uploaded'"
        ).first?.integer(0) ?? 0
        var failed: Int64 = 0
        var permanentFailed: Int64 = 0
        for row in try database.rows("""
            SELECT u.upload_state, COUNT(*) FROM mac_audio_uploads u
            JOIN chunks c ON c.id = u.chunk_id
            JOIN sessions s ON s.id = c.session_id
            WHERE c.retention = 'present' AND s.deleted = 0
              AND u.upload_state IN ('failed', 'permanent_failed')
            GROUP BY u.upload_state
            """) {
            switch row.string(0) {
            case "failed": failed = row.integer(1) ?? 0
            case "permanent_failed": permanentFailed = row.integer(1) ?? 0
            default: break
            }
        }
        let counts = MacAudioUploadCounts(
            pending: Int(pending),
            uploaded: Int(uploaded),
            failed: Int(failed),
            permanentFailed: Int(permanentFailed)
        )
        cachedMacAudioUploadCounts = (version.dataVersion, version.revision, counts)
        return counts
    }

    /// Returns session IDs whose audio has been uploaded to Mac so Mac owns their authoritative transcripts.
    public func macAuthoritativeSessionIDs() throws -> Set<UUID> {
        let version = try currentMacUploadVersion()
        if let cached = cachedMacAuthoritativeSessionIDs,
           cached.dataVersion == version.dataVersion,
           cached.revision == version.revision {
            return cached.value
        }
        let rows = try database.rows("""
            SELECT DISTINCT c.session_id
            FROM chunks c
            JOIN mac_audio_uploads u ON u.chunk_id = c.id
            WHERE u.upload_state = 'uploaded'
            """)
        var ids: Set<UUID> = []
        ids.reserveCapacity(rows.count)
        for row in rows {
            if let uuid = try? row.requireUUID(0) {
                ids.insert(uuid)
            }
        }
        cachedMacAuthoritativeSessionIDs = (version.dataVersion, version.revision, ids)
        return ids
    }

    /// Returns `(generation, transcriptVersion)` for all non-deleted local sessions so incremental
    /// Mac transcript sync can skip historical pre-migration sessions already up-to-date locally.
    public func localSessionVersions() throws -> [UUID: (generation: Int64, transcriptVersion: Int64)] {
        let rows = try database.rows(
            "SELECT id, generation, transcript_version FROM sessions WHERE deleted = 0"
        )
        var result: [UUID: (generation: Int64, transcriptVersion: Int64)] = [:]
        result.reserveCapacity(rows.count)
        for row in rows {
            if let id = try? row.requireUUID(0),
               let gen = try? row.requireInt(1),
               let ver = try? row.requireInt(2) {
                result[id] = (generation: gen, transcriptVersion: ver)
            }
        }
        return result
    }

    /// Returns session IDs explicitly deleted on this iPhone so Mac historical restore never resurrects them.
    public func localDeletedSessionIDs() throws -> Set<UUID> {
        let rows = try database.rows("SELECT id FROM sessions WHERE deleted = 1")
        var result = Set<UUID>()
        result.reserveCapacity(rows.count)
        for row in rows {
            if let id = try? row.requireUUID(0) {
                result.insert(id)
            }
        }
        return result
    }

    /// Returns the authoritative Mac `source_id` (`<library_id>/<session_id>`) persisted for a session, if any.
    public func remoteSourceID(forSession sessionID: UUID) throws -> String? {
        try database.rows("""
            SELECT u.remote_source_id
            FROM chunks c
            JOIN mac_audio_uploads u ON u.chunk_id = c.id
            WHERE c.session_id = ?
              AND u.upload_state = 'uploaded'
              AND u.remote_source_id IS NOT NULL
              AND u.remote_source_id != ''
            LIMIT 1
            """, [.text(sessionID.uuidString)]).first?.string(0)
    }

    /// Returns the `<library_id>` UUID prefix of a session's authoritative Mac `source_id`, if any.
    public func remoteSourceLibraryID(forSession sessionID: UUID) throws -> UUID? {
        guard let sid = try remoteSourceID(forSession: sessionID) else { return nil }
        let parts = sid.split(separator: "/", maxSplits: 1)
        guard parts.count == 2 else { return nil }
        return UUID(uuidString: String(parts[0]))
    }

    /// Returns a map from `sessionID` to persisted Mac `remote_source_id` across all Mac-owned sessions.
    public func macRestoredSourceIDsBySession() throws -> [UUID: String] {
        let rows = try database.rows("""
            SELECT DISTINCT c.session_id, u.remote_source_id
            FROM chunks c
            JOIN mac_audio_uploads u ON u.chunk_id = c.id
            WHERE u.upload_state = 'uploaded'
              AND u.remote_source_id IS NOT NULL
              AND u.remote_source_id != ''
            """)
        var result: [UUID: String] = [:]
        result.reserveCapacity(rows.count)
        for row in rows {
            if let sid = try? row.requireUUID(0), let remoteID = row.string(1), !remoteID.isEmpty {
                result[sid] = remoteID
            }
        }
        return result
    }

    private static let macRestoredAudioUnavailableMarker = "mac_audio_unavailable"

    private struct PlannedRemoteChunk {
        let chunkID: UUID
        let sequence: Int64
        let frames: FrameRange
        let codec: AudioCodec
        let byteCount: Int64
        let sealedAt: Date
        let playableOnMac: Bool
    }

    private func planRemoteAudioChunks(
        _ remoteAudioChunks: [MacRemoteAudioChunkInput],
        epochAnchor: Date,
        timebaseHz: Double
    ) throws -> (chunks: [PlannedRemoteChunk], endFrame: Int64) {
        let validRemoteChunks = remoteAudioChunks
            .filter { $0.existsOnMac && $0.recordedAt.timeIntervalSince1970.isFinite }
            .sorted { lhs, rhs in
                if lhs.recordedAt != rhs.recordedAt { return lhs.recordedAt < rhs.recordedAt }
                if lhs.sequence != rhs.sequence { return lhs.sequence < rhs.sequence }
                return lhs.chunkID.uuidString < rhs.chunkID.uuidString
            }
        var planned: [PlannedRemoteChunk] = []
        planned.reserveCapacity(validRemoteChunks.count)
        var seenChunkIDs = Set<UUID>()
        var nextFreeFrame: Int64 = 0
        for (idx, chunk) in validRemoteChunks.enumerated() {
            guard seenChunkIDs.insert(chunk.chunkID).inserted else { continue }
            let offsetSec = max(0.0, chunk.recordedAt.timeIntervalSince(epochAnchor))
            let rawStart = Int64((offsetSec * timebaseHz).rounded())
            let startFrame = max(nextFreeFrame, rawStart)
            let durSec = max(0.1, chunk.durationSeconds.isFinite ? chunk.durationSeconds : 1.0)
            let frameCount = max(1_600, Int64((durSec * timebaseHz).rounded()))
            let range = try FrameRange(start: startFrame, count: frameCount)
            nextFreeFrame = range.end
            let lowerCodec = chunk.codec.lowercased()
            let codec: AudioCodec = (lowerCodec.contains("aac") || lowerCodec.contains("m4a")) ? .aac : .pcmInt16
            let sealed = chunk.recordedAt.addingTimeInterval(durSec)
            planned.append(PlannedRemoteChunk(
                chunkID: chunk.chunkID,
                sequence: Int64(max(0, chunk.sequence >= 0 ? chunk.sequence : idx)),
                frames: range,
                codec: codec,
                byteCount: max(1, chunk.byteCount),
                sealedAt: sealed.timeIntervalSince1970.isFinite ? sealed : epochAnchor,
                playableOnMac: true
            ))
        }
        return (planned, nextFreeFrame)
    }

    private func insertPlannedRemoteChunks(
        _ planned: [PlannedRemoteChunk],
        sessionID: UUID,
        epochID: UUID,
        epochAnchor: Date,
        anchorSeconds: Double,
        timezoneOffset: Int,
        timebaseHz: Double,
        generation: Int64,
        normalizedSourceID: String,
        nowSeconds: Double,
        audioLookupConfirmed: Bool
    ) throws -> Bool {
        var insertedAnyChunk = false
        for item in planned {
            guard try database.rows("SELECT 1 FROM chunks WHERE id = ?", [.text(item.chunkID.uuidString)]).isEmpty else {
                continue
            }
            let syntheticSHA = ContentHash.sha256(Data("mac-remote-chunk:\(item.chunkID.uuidString.lowercased())".utf8))
            let manifest = try ChunkManifest(
                sessionID: sessionID,
                epochID: epochID,
                chunkID: item.chunkID,
                sourceDeviceID: receiverDeviceID,
                sourceBuild: "mac-remote-restore",
                sequence: item.sequence,
                frames: item.frames,
                timebaseHz: timebaseHz,
                wallClockAnchor: epochAnchor,
                timezoneOffset: timezoneOffset,
                codec: item.codec,
                sampleRate: timebaseHz,
                channels: 1,
                decodedFrameCount: item.frames.count,
                primingFrames: 0,
                paddingFrames: 0,
                byteCount: item.byteCount,
                audioSHA256: syntheticSHA,
                sealedAt: item.sealedAt,
                representation: .full,
                sourceRanges: [item.frames],
                sourceKind: .watch
            )
            let envelope = try ManifestEnvelope(manifest: manifest)
            let ext = item.codec == .aac ? "m4a" : "wav"
            let relative = "Library/Application Support/MoMoAgent/Audio/\(sessionID.uuidString)/\(item.chunkID.uuidString).\(ext)"
            try database.execute("""
                INSERT INTO chunks(
                    id, session_id, epoch_id, manifest, manifest_hash, audio_hash, relative_path,
                    start_frame, end_frame, byte_count, retention, sealed_at, wall_clock_anchor,
                    timezone_offset, timebase_hz
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'expired', ?, ?, ?, ?)
                """, [
                .text(item.chunkID.uuidString),
                .text(sessionID.uuidString),
                .text(epochID.uuidString),
                .blob(envelope.manifestData),
                .text(envelope.manifestSHA256),
                .text(manifest.audioSHA256),
                .text(relative),
                .integer(item.frames.start),
                .integer(item.frames.end),
                .integer(item.byteCount),
                .double(item.sealedAt.timeIntervalSince1970),
                .double(anchorSeconds),
                .integer(Int64(timezoneOffset)),
                .double(timebaseHz)
            ])
            try database.execute("""
                INSERT INTO transcription_jobs(id, chunk_id, generation, state, error_code)
                VALUES(?, ?, ?, 'complete', NULL)
                """, [
                .text(item.chunkID.uuidString),
                .text(item.chunkID.uuidString),
                .integer(generation)
            ])
            let placeholderMarker: SQLValue = (!item.playableOnMac && audioLookupConfirmed)
                ? .text(Self.macRestoredAudioUnavailableMarker)
                : .null
            try database.execute("""
                INSERT INTO mac_audio_uploads(
                    chunk_id, upload_state, remote_sha256, remote_source_id, uploaded_at,
                    last_error, retry_count, next_retry_at
                ) VALUES(?, 'uploaded', ?, ?, ?, ?, 0, NULL)
                """, [
                .text(item.chunkID.uuidString),
                item.playableOnMac ? .text(syntheticSHA) : .null,
                .text(normalizedSourceID),
                .double(nowSeconds),
                placeholderMarker
            ])
            insertedAnyChunk = true
        }
        return insertedAnyChunk
    }

    /// Returns previously restored sessions that still hold only a single unverified audio-less
    /// placeholder chunk (`chunk_id == session_id`, `remote_sha256 IS NULL`, `last_error IS NULL`),
    /// newest first, so clients can self-heal remote Mac audio playback metadata once.
    public func macRestoredPlaceholderSessions(limit: Int = 16) throws -> [MacRestoredPlaceholderSession] {
        guard limit > 0 else { return [] }
        let rows = try database.rows("""
            SELECT s.id, u.remote_source_id
            FROM sessions s
            JOIN chunks c ON c.session_id = s.id AND c.id = s.id
            JOIN mac_audio_uploads u ON u.chunk_id = c.id
            WHERE s.deleted = 0
              AND u.upload_state = 'uploaded'
              AND u.remote_sha256 IS NULL
              AND u.remote_source_id IS NOT NULL
              AND u.remote_source_id != ''
              AND u.last_error IS NULL
              AND (SELECT COUNT(*) FROM chunks c2 WHERE c2.session_id = s.id) = 1
            ORDER BY s.recorded_at DESC
            LIMIT ?
            """, [.integer(Int64(limit))])
        return rows.compactMap { row in
            guard let sid = try? row.requireUUID(0),
                  let remoteID = row.string(1), !remoteID.isEmpty else { return nil }
            return MacRestoredPlaceholderSession(sessionID: sid, remoteSourceID: remoteID)
        }
    }

    /// Records that Mac authoritatively reported no playable audio files for a restored placeholder session
    /// so future syncs stop re-probing it.
    public func markMacRestoredAudioUnavailable(sessionID: UUID) throws {
        try database.execute("""
            UPDATE mac_audio_uploads
            SET last_error = ?
            WHERE chunk_id = ?
              AND upload_state = 'uploaded'
              AND remote_sha256 IS NULL
            """, [.text(Self.macRestoredAudioUnavailableMarker), .text(sessionID.uuidString)])
    }

    /// Atomically upgrades a restored placeholder-only session (`chunk_id == session_id`, `remote_sha256 IS NULL`)
    /// to real Mac remote audio chunks and re-maps existing transcript spans onto those chunks without altering
    /// the session's `(generation, transcript_version)` so existing citations stay valid.
    @discardableResult
    public func upgradeRestoredSessionAudioChunks(
        sessionID: UUID,
        remoteSourceID: String,
        remoteAudioChunks: [MacRemoteAudioChunkInput]
    ) throws -> Bool {
        guard let sessionRow = try database.rows(
            "SELECT generation, transcript_version, deleted FROM sessions WHERE id = ?",
            [.text(sessionID.uuidString)]
        ).first, (sessionRow.integer(2) ?? 0) == 0 else {
            return false
        }
        let sessionGeneration = try sessionRow.requireInt(0)
        let sessionVersion = try sessionRow.requireInt(1)

        let existingChunks = try database.rows(
            "SELECT id, epoch_id, manifest FROM chunks WHERE session_id = ?",
            [.text(sessionID.uuidString)]
        )
        guard existingChunks.count == 1,
              let placeholderID = try? existingChunks[0].requireUUID(0),
              placeholderID == sessionID,
              let epochID = try? existingChunks[0].requireUUID(1),
              let placeholderManifestData = try? existingChunks[0].requireData(2),
              let placeholderManifest = try? WireJSON.decode(ChunkManifest.self, from: placeholderManifestData) else {
            return false
        }
        let uploadRow = try database.rows(
            "SELECT upload_state, remote_sha256 FROM mac_audio_uploads WHERE chunk_id = ?",
            [.text(sessionID.uuidString)]
        ).first
        guard uploadRow?.string(0) == "uploaded",
              (uploadRow?.string(1) ?? "").isEmpty else {
            return false
        }

        let validCandidates = remoteAudioChunks.filter { $0.existsOnMac && $0.recordedAt.timeIntervalSince1970.isFinite }
        guard !validCandidates.isEmpty else { return false }

        // Exclude any chunk IDs already owned by a different session before replacing the placeholder.
        var nonColliding: [MacRemoteAudioChunkInput] = []
        nonColliding.reserveCapacity(validCandidates.count)
        for candidate in validCandidates {
            let owner = try database.rows(
                "SELECT session_id FROM chunks WHERE id = ?",
                [.text(candidate.chunkID.uuidString)]
            ).first?.string(0)
            if owner == nil || owner == sessionID.uuidString {
                nonColliding.append(candidate)
            }
        }
        guard !nonColliding.isEmpty else { return false }

        let oldAnchor = placeholderManifest.wallClockAnchor
        let oldHz = placeholderManifest.timebaseHz > 0 ? placeholderManifest.timebaseHz : 16_000.0
        let timezoneOffset = placeholderManifest.timezoneOffset
        let timebaseHz = 16_000.0
        let existingDoc = sessionVersion > 0 ? try currentTranscriptOrNil(sessionID: sessionID) : nil

        let earliestSpanDate: Date? = existingDoc?.spans.map {
            oldAnchor.addingTimeInterval(Double($0.frames.start) / oldHz)
        }.min()
        let earliestChunkDate = nonColliding.map(\.recordedAt).min() ?? oldAnchor
        let epochAnchor = earliestSpanDate.map { min($0, earliestChunkDate) } ?? earliestChunkDate
        let anchorSeconds = epochAnchor.timeIntervalSince1970
        guard anchorSeconds.isFinite else { return false }

        let (planned, nextFreeFrame) = try planRemoteAudioChunks(
            nonColliding,
            epochAnchor: epochAnchor,
            timebaseHz: timebaseHz
        )
        guard !planned.isEmpty else { return false }

        let normalizedSourceID = remoteSourceID.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let nowSeconds = Date().timeIntervalSince1970

        try database.transaction {
            try database.execute("DELETE FROM transcription_jobs WHERE chunk_id = ?", [.text(sessionID.uuidString)])
            try database.execute("DELETE FROM receipt_outbox WHERE chunk_id = ?", [.text(sessionID.uuidString)])
            try database.execute("DELETE FROM mac_audio_uploads WHERE chunk_id = ?", [.text(sessionID.uuidString)])
            try database.execute("DELETE FROM chunks WHERE id = ?", [.text(sessionID.uuidString)])

            try database.execute(
                "UPDATE sessions SET recorded_at = ? WHERE id = ?",
                [.double(anchorSeconds), .text(sessionID.uuidString)]
            )
            try database.execute("""
                UPDATE epochs
                SET timebase = ?, max_received_end_frame = ?, wall_clock_anchor = ?, timezone_offset = ?
                WHERE id = ?
                """, [
                .double(timebaseHz),
                .integer(nextFreeFrame),
                .double(anchorSeconds),
                .integer(Int64(timezoneOffset)),
                .text(epochID.uuidString)
            ])

            let inserted = try insertPlannedRemoteChunks(
                planned,
                sessionID: sessionID,
                epochID: epochID,
                epochAnchor: epochAnchor,
                anchorSeconds: anchorSeconds,
                timezoneOffset: timezoneOffset,
                timebaseHz: timebaseHz,
                generation: max(1, sessionGeneration),
                normalizedSourceID: normalizedSourceID,
                nowSeconds: nowSeconds,
                audioLookupConfirmed: true
            )
            guard inserted else { throw ArchiveError.database(19) }

            try database.execute("""
                UPDATE epochs SET
                    min_chunk_rowid = (SELECT rowid FROM chunks WHERE epoch_id = ? ORDER BY start_frame ASC, rowid ASC LIMIT 1),
                    max_received_end_frame = COALESCE((SELECT MAX(end_frame) FROM chunks WHERE epoch_id = ?), max_received_end_frame)
                WHERE id = ?
                """, [.text(epochID.uuidString), .text(epochID.uuidString), .text(epochID.uuidString)])

            if let existingDoc, !existingDoc.spans.isEmpty {
                struct NewChunkAnchor {
                    let chunkID: UUID
                    let startDate: Date
                    let frames: FrameRange
                }
                let anchors = planned.map {
                    NewChunkAnchor(
                        chunkID: $0.chunkID,
                        startDate: epochAnchor.addingTimeInterval(Double($0.frames.start) / timebaseHz),
                        frames: $0.frames
                    )
                }
                let firstAnchor = anchors[0]
                var remappedSpans: [TranscriptSpan] = []
                remappedSpans.reserveCapacity(existingDoc.spans.count)
                for span in existingDoc.spans {
                    let recordedAt = oldAnchor.addingTimeInterval(Double(span.frames.start) / oldHz)
                    let durSec = max(0.2, Double(span.frames.count) / oldHz)
                    var lo = 0
                    var hi = anchors.count
                    while lo < hi {
                        let mid = (lo + hi) >> 1
                        if anchors[mid].startDate <= recordedAt {
                            lo = mid + 1
                        } else {
                            hi = mid
                        }
                    }
                    let anchor = lo > 0 ? anchors[lo - 1] : firstAnchor
                    let offsetSec = max(0.0, recordedAt.timeIntervalSince(anchor.startDate))
                    let maxStartOffset = max(0, anchor.frames.count - 1)
                    let startOffset = min(maxStartOffset, Int64((offsetSec * timebaseHz).rounded()))
                    let startFrame = anchor.frames.start + startOffset
                    let remaining = max(1, anchor.frames.end - startFrame)
                    let countFrames = min(remaining, max(1_600, Int64((durSec * timebaseHz).rounded())))
                    let range = try FrameRange(start: startFrame, count: max(1, countFrames))
                    remappedSpans.append(TranscriptSpan(
                        id: span.id,
                        chunkID: anchor.chunkID,
                        frames: range,
                        text: span.text,
                        speaker: span.speaker,
                        sourceRanges: [TranscriptAudioRange(chunkID: anchor.chunkID, frames: range)],
                        attribution: span.attribution,
                        startsNewSpeakerTurn: span.startsNewSpeakerTurn
                    ))
                }
                let remappedDoc = TranscriptDocument(
                    sessionID: existingDoc.sessionID,
                    version: existingDoc.version,
                    generation: existingDoc.generation,
                    spans: remappedSpans,
                    updatedAt: Date()
                )
                try database.execute(
                    "DELETE FROM transcript_versions WHERE session_id = ? AND version >= ?",
                    [.text(sessionID.uuidString), .integer(existingDoc.version)]
                )
                _ = try storeDocument(remappedDoc, invalidatesExistingSources: false)
            }
        }
        return true
    }

    /// Restores a historical Mac-authoritative recording onto a freshly installed / migrated iPhone
    /// (e.g. TestFlight switch or new phone) without requiring local audio files:
    /// - Creates `sessions`, `epochs`, `chunks` (`retention = 'expired'`), settled `transcription_jobs`
    ///   (`state = 'complete'`), and `mac_audio_uploads` (`upload_state = 'uploaded'`, `remote_source_id`).
    /// - Sessions whose chunks exist on Mac receive real chunk UUIDs and non-empty `remote_sha256`
    ///   so on-demand Mac streaming playback works immediately; transcript-only sessions receive a single
    ///   anchor chunk with `remote_sha256 = NULL` so Timeline renders full searchable text cleanly.
    /// - Never resurrects a locally deleted session and never marks restored chunks for re-upload.
    public func restoreMacRemoteSession(
        sessionID: UUID,
        remoteSourceID: String,
        spans: [MacRemoteTranscriptSpanInput],
        remoteAudioChunks: [MacRemoteAudioChunkInput] = [],
        macGeneration: Int64? = nil,
        macVersion: Int64? = nil,
        audioLookupConfirmed: Bool = true
    ) throws {
        guard !spans.isEmpty else { return }
        if let existing = try database.rows("SELECT deleted FROM sessions WHERE id = ?", [.text(sessionID.uuidString)]).first {
            guard (existing.integer(0) ?? 0) == 0 else { return }
            if !remoteAudioChunks.isEmpty {
                _ = try? upgradeRestoredSessionAudioChunks(
                    sessionID: sessionID,
                    remoteSourceID: remoteSourceID,
                    remoteAudioChunks: remoteAudioChunks
                )
            }
            try cacheMacRemoteTranscript(
                sessionID: sessionID,
                spans: spans,
                macGeneration: macGeneration,
                macVersion: macVersion
            )
            return
        }

        let normalizedSourceID = remoteSourceID.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let rawOffset = spans.compactMap(\.timezoneOffset).first ?? TimeZone.current.secondsFromGMT()
        let timezoneOffset = max(-50_400, min(50_400, rawOffset))
        let timebaseHz = 16_000.0
        let earliestSpan = spans.map(\.recordedAt).min() ?? Date()
        let latestSpan = spans.map { $0.endAt ?? $0.recordedAt.addingTimeInterval(1.5) }.max() ?? earliestSpan.addingTimeInterval(1.5)
        let earliestChunk = remoteAudioChunks
            .filter { $0.existsOnMac && $0.recordedAt.timeIntervalSince1970.isFinite }
            .map(\.recordedAt)
            .min()
        let epochAnchor = earliestChunk.map { min($0, earliestSpan) } ?? earliestSpan
        let anchorSeconds = epochAnchor.timeIntervalSince1970
        guard anchorSeconds.isFinite else { return }

        var (planned, nextFreeFrame) = try planRemoteAudioChunks(
            remoteAudioChunks,
            epochAnchor: epochAnchor,
            timebaseHz: timebaseHz
        )

        if planned.isEmpty {
            let totalSec = max(1.0, latestSpan.timeIntervalSince(epochAnchor) + 1.0)
            let totalFrames = max(16_000, Int64((totalSec * timebaseHz).rounded()))
            let range = try FrameRange(start: 0, count: totalFrames)
            nextFreeFrame = range.end
            planned.append(PlannedRemoteChunk(
                chunkID: sessionID,
                sequence: 0,
                frames: range,
                codec: .aac,
                byteCount: 1,
                sealedAt: latestSpan.timeIntervalSince1970.isFinite ? latestSpan : epochAnchor,
                playableOnMac: false
            ))
        }

        let initialGeneration = max(1, macGeneration ?? 1)
        let epochID = sessionID
        let nowSeconds = Date().timeIntervalSince1970

        try database.transaction {
            guard try database.rows("SELECT 1 FROM sessions WHERE id = ?", [.text(sessionID.uuidString)]).isEmpty else {
                return
            }
            try database.execute("""
                INSERT INTO sessions(id, source_device, recorded_at, generation, source_kind, document_directory)
                VALUES(?, ?, ?, ?, 'watch', NULL)
                """, [
                .text(sessionID.uuidString),
                .text(receiverDeviceID.uuidString),
                .double(anchorSeconds),
                .integer(initialGeneration)
            ])
            try database.execute("""
                INSERT INTO epochs(id, session_id, timebase, max_received_end_frame, wall_clock_anchor, timezone_offset)
                VALUES(?, ?, ?, ?, ?, ?)
                """, [
                .text(epochID.uuidString),
                .text(sessionID.uuidString),
                .double(timebaseHz),
                .integer(nextFreeFrame),
                .double(anchorSeconds),
                .integer(Int64(timezoneOffset))
            ])

            let insertedAnyChunk = try insertPlannedRemoteChunks(
                planned,
                sessionID: sessionID,
                epochID: epochID,
                epochAnchor: epochAnchor,
                anchorSeconds: anchorSeconds,
                timezoneOffset: timezoneOffset,
                timebaseHz: timebaseHz,
                generation: initialGeneration,
                normalizedSourceID: normalizedSourceID,
                nowSeconds: nowSeconds,
                audioLookupConfirmed: audioLookupConfirmed
            )
            guard insertedAnyChunk else {
                // Clean up empty session/epoch if every chunk ID collided with another session.
                try database.execute("DELETE FROM epochs WHERE id = ?", [.text(epochID.uuidString)])
                try database.execute("DELETE FROM sessions WHERE id = ?", [.text(sessionID.uuidString)])
                return
            }
            try database.execute("""
                UPDATE epochs SET
                    min_chunk_rowid = (SELECT rowid FROM chunks WHERE epoch_id = ? ORDER BY start_frame ASC, rowid ASC LIMIT 1),
                    max_received_end_frame = COALESCE((SELECT MAX(end_frame) FROM chunks WHERE epoch_id = ?), max_received_end_frame)
                WHERE id = ?
                """, [.text(epochID.uuidString), .text(epochID.uuidString), .text(epochID.uuidString)])
        }

        try cacheMacRemoteTranscript(
            sessionID: sessionID,
            spans: spans,
            macGeneration: macGeneration,
            macVersion: macVersion
        )
    }

    /// Caches a Mac-authoritative transcript into the local iPhone SQLite archive via `storeDocument`
    /// so Timeline, RecordingDetail, search, and "Discuss with MoMo" citations work seamlessly online & offline.
    public func cacheMacRemoteTranscript(
        sessionID: UUID,
        spans: [MacRemoteTranscriptSpanInput],
        macGeneration: Int64? = nil,
        macVersion: Int64? = nil
    ) throws {
        guard !spans.isEmpty else { return }
        guard let sessionRow = try database.rows(
            "SELECT generation, transcript_version, deleted FROM sessions WHERE id = ?",
            [.text(sessionID.uuidString)]
        ).first else { return }
        guard (sessionRow.integer(2) ?? 0) == 0 else { return }
        let currentGeneration = try sessionRow.requireInt(0)
        let currentVersion = try sessionRow.requireInt(1)

        // Load chunks ordered by their real wall-clock start (`wallClockAnchor + frames.start / timebaseHz`)
        let chunkRows = try database.rows("""
            SELECT id, epoch_id, manifest FROM chunks
            WHERE session_id = ?
            ORDER BY (wall_clock_anchor + CAST(start_frame AS REAL) / MAX(1.0, timebase_hz)) ASC, storage_sequence ASC
            """, [.text(sessionID.uuidString)])
        struct ChunkAnchor {
            let chunkID: UUID
            let epochID: UUID
            let chunkStartDate: Date
            let chunkEndDate: Date
            let timebaseHz: Double
            let frames: FrameRange
        }
        var anchors: [ChunkAnchor] = []
        anchors.reserveCapacity(chunkRows.count)
        var isMonotonic = true
        for r in chunkRows {
            guard let cid = try? r.requireUUID(0),
                  let eid = try? r.requireUUID(1),
                  let mdata = try? r.requireData(2),
                  let m = try? WireJSON.decode(ChunkManifest.self, from: mdata) else { continue }
            let hz = m.timebaseHz > 0 ? m.timebaseHz : Double(max(16_000, m.sampleRate))
            let start = m.wallClockAnchor.addingTimeInterval(Double(m.frames.start) / hz)
            let end = start.addingTimeInterval(Double(m.frames.count) / hz)
            if let prev = anchors.last, start < prev.chunkStartDate {
                isMonotonic = false
            }
            anchors.append(ChunkAnchor(chunkID: cid, epochID: eid, chunkStartDate: start, chunkEndDate: end, timebaseHz: hz, frames: m.frames))
        }
        guard !anchors.isEmpty else { return }
        if !isMonotonic {
            anchors = anchors.enumerated().sorted { lhs, rhs in
                lhs.element.chunkStartDate == rhs.element.chunkStartDate
                    ? lhs.offset < rhs.offset
                    : lhs.element.chunkStartDate < rhs.element.chunkStartDate
            }.map(\.element)
        }
        let firstAnchor = anchors[0]

        var transcriptSpans: [TranscriptSpan] = []
        transcriptSpans.reserveCapacity(spans.count)
        var lastSpeaker: String?
        for sp in spans {
            // Binary search for the last anchor whose `chunkStartDate <= sp.recordedAt` (O(log C)).
            var lo = 0
            var hi = anchors.count
            while lo < hi {
                let mid = (lo + hi) >> 1
                if anchors[mid].chunkStartDate <= sp.recordedAt {
                    lo = mid + 1
                } else {
                    hi = mid
                }
            }
            let anchor = lo > 0 ? anchors[lo - 1] : firstAnchor
            let offsetSec = max(0.0, sp.recordedAt.timeIntervalSince(anchor.chunkStartDate))
            let durSec = max(0.2, (sp.endAt ?? sp.recordedAt.addingTimeInterval(1.5)).timeIntervalSince(sp.recordedAt))
            let hz = anchor.timebaseHz
            let maxStartOffset = max(0, anchor.frames.count - 1)
            let startOffset = min(maxStartOffset, Int64((offsetSec * hz).rounded()))
            let startFrame = anchor.frames.start + startOffset
            let remaining = max(1, anchor.frames.end - startFrame)
            let countFrames = min(remaining, max(1600, Int64((durSec * hz).rounded())))
            let range = try FrameRange(start: startFrame, count: max(1, countFrames))
            let isNewTurn = sp.speaker != nil && sp.speaker != lastSpeaker
            lastSpeaker = sp.speaker
            transcriptSpans.append(TranscriptSpan(
                id: sp.id,
                chunkID: anchor.chunkID,
                frames: range,
                text: sp.text,
                speaker: sp.speaker,
                sourceRanges: [TranscriptAudioRange(chunkID: anchor.chunkID, frames: range)],
                attribution: nil,
                startsNewSpeakerTurn: isNewTurn
            ))
        }

        // Preserve Mac's exact (generation, version) when higher so "Discuss with MoMo" recording references match Mac 1:1.
        let targetGeneration = max(currentGeneration, macGeneration ?? currentGeneration)
        let targetVersion: Int64
        if targetGeneration > currentGeneration, let mv = macVersion, mv > 0 {
            targetVersion = mv
        } else if let mv = macVersion, mv > currentVersion {
            targetVersion = mv
        } else {
            targetVersion = currentVersion + 1
        }

        let doc = TranscriptDocument(
            sessionID: sessionID,
            version: targetVersion,
            generation: targetGeneration,
            spans: transcriptSpans,
            updatedAt: Date()
        )

        try database.transaction {
            if targetGeneration != currentGeneration {
                try database.execute(
                    "UPDATE sessions SET generation = ? WHERE id = ?",
                    [.integer(targetGeneration), .text(sessionID.uuidString)]
                )
            }
            // Remove any conflicting version row if targetVersion already existed from an older generation
            try database.execute(
                "DELETE FROM transcript_versions WHERE session_id = ? AND version >= ?",
                [.text(sessionID.uuidString), .integer(targetVersion)]
            )
            _ = try storeDocument(doc, invalidatesExistingSources: targetGeneration != currentGeneration)
            // Only mark uploaded chunks actually covered by received transcript spans as complete;
            // remaining uploaded/pending chunks stay unsettled until Mac batch-status confirms done/silent/failed.
            let coveredChunkIDs = Set(transcriptSpans.map(\.chunkID))
            for chunkID in coveredChunkIDs {
                try database.execute("""
                    UPDATE transcription_jobs
                    SET state = 'complete', error_code = NULL
                    WHERE chunk_id = ? AND state != 'complete'
                      AND chunk_id IN (SELECT chunk_id FROM mac_audio_uploads WHERE upload_state = 'uploaded')
                    """, [.text(chunkID.uuidString)])
            }
        }
    }
}
