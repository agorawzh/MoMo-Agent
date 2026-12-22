import Foundation
import XCTest
@testable import MoMoAgentClient

final class VoiceprintClientTests: XCTestCase, @unchecked Sendable {
    private actor CaptureTransport: AgentTransport {
        let status: Int
        let responseJSON: String
        private(set) var lastRequest: URLRequest?

        init(status: Int = 200, responseJSON: String) {
            self.status = status
            self.responseJSON = responseJSON
        }

        func open(_ request: URLRequest) async throws -> AgentByteStream? {
            lastRequest = request
            let data = Data(responseJSON.utf8)
            return AgentByteStream(status: status, contentType: "application/json", chunks: AsyncThrowingStream { continuation in
                continuation.yield(data)
                continuation.finish()
            })
        }
    }

    private func makeClient(transport: any AgentTransport) throws -> AgentClient {
        try AgentClient(
            baseURL: URL(string: "http://127.0.0.1:8765")!,
            credential: "test-secret",
            assistantID: UUID(uuidString: "00000000-0000-0000-0000-000000000001")!,
            configuration: .ephemeral,
            transport: transport
        )
    }

    func testSpeechSettingsBackwardCompatibleAutoAdaptDefault() throws {
        let legacyJSON = """
        {
          "enabled": true,
          "paused": false,
          "vad_threshold": 0.45,
          "speaker_lock_threshold": 0.56,
          "speaker_lock_margin": 0.08,
          "window_max_seconds": 180,
          "window_flush_silence_seconds": 12,
          "language_hint": "auto",
          "custom_hotwords": ["MoMo"],
          "audio_retention_days": 30,
          "audio_max_gb": 10.0,
          "auto_enroll_from_confirm": true
        }
        """
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let decoded = try decoder.decode(MacSpeechSettings.self, from: Data(legacyJSON.utf8))
        XCTAssertTrue(decoded.autoAdaptVoiceprints)
        XCTAssertTrue(decoded.autoClaimGuests)
        XCTAssertEqual(decoded.customHotwords, ["MoMo"])
    }

    func testVoiceprintRosterSingleRTTIncludesGuests() async throws {
        let responseJSON = """
        {
          "profiles": [
            {
              "id": "p-1",
              "name": "我",
              "is_owner": true,
              "aliases": [],
              "memory_file": null,
              "notes": "",
              "sample_count": 2,
              "total_clean_seconds": 8.4,
              "rejection_count": 0,
              "created_at": 1700000000,
              "updated_at": 1700000100,
              "samples": []
            }
          ],
          "unclaimed_guests": [
            {
              "id": "guest_abcdef0123456789",
              "recording_count": 3,
              "day_count": 2,
              "cluster_count": 4,
              "span_count": 9,
              "total_clean_seconds": 18.5,
              "last_seen_at": 1700001000,
              "sample_excerpt": "明天上午十点我们同步一下。",
              "representative_source_id": "lib/sess1",
              "representative_cluster_key": "w1:S02",
              "preview_clip": {
                "chunk_id": "chunk-1",
                "start_us": 2000000,
                "end_us": 5200000,
                "duration_sec": 3.2
              },
              "clusters": [
                {
                  "source_id": "lib/sess1",
                  "cluster_key": "w1:S02",
                  "span_ids": ["sp-1"]
                }
              ]
            }
          ]
        }
        """
        let transport = CaptureTransport(responseJSON: responseJSON)
        let client = try makeClient(transport: transport)
        let roster = try await client.voiceprintRoster(includeGuests: true)
        XCTAssertEqual(roster.profiles.count, 1)
        XCTAssertFalse(roster.profiles[0].autoClaimed)
        XCTAssertEqual(roster.unclaimedGuests?.count, 1)
        XCTAssertEqual(roster.unclaimedGuests?.first?.previewClip?.chunkId, "chunk-1")
        XCTAssertEqual(roster.unclaimedGuests?.first?.recordingCount, 3)

        let req = await transport.lastRequest
        XCTAssertEqual(req?.url?.path, "/v1/voiceprints/profiles")
        XCTAssertEqual(req?.url?.query, "include_guests=1")
    }

    func testClaimAndDismissGuestSetIdempotencyKey() async throws {
        let claimJSON = """
        {
          "success": true,
          "profile_id": "p-2",
          "target_name": "Alex",
          "is_owner": false,
          "claimed_clusters": 2,
          "enrolled_samples": 2,
          "updated_span_count": 5,
          "touched_sources": ["lib/s1", "lib/s2"],
          "rematch": null,
          "rematch_scheduled": false
        }
        """
        let claimTransport = CaptureTransport(responseJSON: claimJSON)
        let claimClient = try makeClient(transport: claimTransport)
        let refs = [VoiceprintGuestClusterRef(sourceId: "lib/s1", clusterKey: "w1:S02", spanIds: ["sp-1"])]
        let claimed = try await claimClient.claimUnclaimedGuest(clusters: refs, targetName: "Alex")
        XCTAssertTrue(claimed.success)
        XCTAssertEqual(claimed.targetName, "Alex")

        let claimReq = await claimTransport.lastRequest
        XCTAssertEqual(claimReq?.httpMethod, "POST")
        XCTAssertEqual(claimReq?.url?.path, "/v1/voiceprints/guests/claim")
        XCTAssertTrue(claimReq?.value(forHTTPHeaderField: "Idempotency-Key")?.hasPrefix("claim-guest-") == true)

        let dismissTransport = CaptureTransport(responseJSON: #"{"success":true,"dismissal_id":"d-1"}"#)
        let dismissClient = try makeClient(transport: dismissTransport)
        let dismissed = try await dismissClient.dismissUnclaimedGuest(clusters: refs)
        XCTAssertTrue(dismissed.success)

        let dismissReq = await dismissTransport.lastRequest
        XCTAssertEqual(dismissReq?.httpMethod, "POST")
        XCTAssertEqual(dismissReq?.url?.path, "/v1/voiceprints/guests/dismiss")
        XCTAssertTrue(dismissReq?.value(forHTTPHeaderField: "Idempotency-Key")?.hasPrefix("dismiss-guest-") == true)
    }
}
