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
