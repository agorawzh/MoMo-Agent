import Foundation
import XCTest
@testable import MoMoAgentClient

final class ModelQuotaTests: XCTestCase {
    private final class CapturingTransport: AgentTransport, @unchecked Sendable {
        let responseBody: Data
        let status: Int
        var capturedRequests: [URLRequest] = []

        init(status: Int = 200, body: String) {
            self.status = status
            self.responseBody = Data(body.utf8)
        }

        func open(_ request: URLRequest) async throws -> AgentByteStream? {
            capturedRequests.append(request)
            let body = responseBody
            return AgentByteStream(
                status: status,
                contentType: "application/json",
                retryAfter: nil,
                chunks: AsyncThrowingStream { continuation in
                    continuation.yield(body)
                    continuation.finish()
                },
                cancel: {}
            )
        }
    }

    func testDecodesFullMultiWindowQuotaSnapshot() throws {
        let json = """
        {
          "provider": "custom",
          "provider_label": "MiniMax",
          "plan_type": "Token Plan",
          "summary": "5h 限额 已用 27% · 周限额 已用 64%",
          "balance_text": "",
          "exhausted": false,
          "supported": true,
          "status": "ok",
          "error": "",
          "fetched_at": 1800000000.0,
          "buckets": [
            {
              "id": "session",
              "name": "5h 限额",
              "window": "5h",
              "remaining_fraction": 0.73,
              "remaining_percent": 73,
              "used_percent": 27,
              "reset_time": "2026-12-16T08:00:00Z",
              "description": "",
              "group": ""
            },
            {
              "id": "weekly",
              "name": "周限额",
              "window": "7d",
              "remaining_fraction": 0.36,
              "remaining_percent": 36,
              "used_percent": 64,
              "reset_time": "2026-12-20T16:00:00Z",
              "description": "",
              "group": ""
            }
          ]
        }
        """
        let snap = try JSONDecoder().decode(ModelQuotaSnapshot.self, from: Data(json.utf8))
        XCTAssertEqual(snap.provider, "custom")
        XCTAssertEqual(snap.displayProviderLabel, "MiniMax")
        XCTAssertEqual(snap.planType, "Token Plan")
        XCTAssertTrue(snap.supported)
        XCTAssertTrue(snap.hasDisplayContent)
        XCTAssertFalse(snap.exhausted)
        XCTAssertEqual(snap.buckets.count, 2)
        XCTAssertEqual(snap.buckets[0].usedPercent, 27)
        XCTAssertEqual(snap.buckets[0].remainingPercent, 73)
        XCTAssertEqual(snap.buckets[1].usedPercent, 64)
        XCTAssertNotNil(snap.fetchedDate)
    }

    func testDecodesMinimalLegacyAgyPayloadWithFallbackUsedPercent() throws {
        let legacyJSON = """
        {
          "provider": "agy",
          "summary": "5h 80%",
          "exhausted": false,
          "buckets": [
            {
              "id": "gemini-5h",
              "name": "5h",
              "window": "5h",
              "remaining_percent": 80,
              "reset_time": "",
              "group": "Gemini Models"
            }
          ]
        }
        """
        let snap = try JSONDecoder().decode(ModelQuotaSnapshot.self, from: Data(legacyJSON.utf8))
        XCTAssertEqual(snap.displayProviderLabel, "Antigravity")
        XCTAssertTrue(snap.supported)
        XCTAssertEqual(snap.status, "ok")
        XCTAssertEqual(snap.buckets.count, 1)
        XCTAssertEqual(snap.buckets[0].usedPercent, 20)
        XCTAssertEqual(snap.buckets[0].remainingPercent, 80)
    }

    func testDecodesBalanceOnlyAndUnsupportedPayloads() throws {
        let deepseekJSON = """
        {
          "provider": "custom",
          "provider_label": "DeepSeek",
          "plan_type": "按量余额",
          "balance_text": "可用余额 ¥48.20",
          "exhausted": false,
          "supported": true,
          "status": "ok",
          "buckets": []
        }
        """
        let ds = try JSONDecoder().decode(ModelQuotaSnapshot.self, from: Data(deepseekJSON.utf8))
        XCTAssertEqual(ds.balanceText, "可用余额 ¥48.20")
        XCTAssertTrue(ds.hasDisplayContent)
        XCTAssertTrue(ds.buckets.isEmpty)

        let unsupportedJSON = """
        {
          "provider": "custom",
          "provider_label": "自定义 API",
          "supported": false,
          "status": "unavailable",
          "buckets": []
        }
        """
        let unsupported = try JSONDecoder().decode(ModelQuotaSnapshot.self, from: Data(unsupportedJSON.utf8))
        XCTAssertFalse(unsupported.supported)
        XCTAssertFalse(unsupported.hasDisplayContent)
    }

    func testFormattedResetCountdown() {
        let base = Date(timeIntervalSince1970: 1_800_000_000)
        let iso = ISO8601DateFormatter()
        iso.formatOptions = [.withInternetDateTime]

        let in2h34m = ModelQuotaBucket(
            id: "s",
            name: "5h",
            remainingPercent: 73,
            resetTime: iso.string(from: base.addingTimeInterval(2 * 3600 + 34 * 60))
        )
        XCTAssertEqual(in2h34m.formattedResetCountdown(now: base), "2 小时 34 分钟后重置")

        let in4d11h = ModelQuotaBucket(
            id: "w",
            name: "7d",
            remainingPercent: 36,
            resetTime: iso.string(from: base.addingTimeInterval(4 * 86400 + 11 * 3600))
        )
        XCTAssertEqual(in4d11h.formattedResetCountdown(now: base), "4 天 11 小时后重置")

        let in15m = ModelQuotaBucket(
            id: "m",
            name: "5h",
            remainingPercent: 50,
            resetTime: iso.string(from: base.addingTimeInterval(15 * 60))
        )
        XCTAssertEqual(in15m.formattedResetCountdown(now: base), "15 分钟后重置")

        let past = ModelQuotaBucket(
            id: "p",
            name: "5h",
            remainingPercent: 0,
            resetTime: iso.string(from: base.addingTimeInterval(-60))
        )
        XCTAssertEqual(past.formattedResetCountdown(now: base), "即将重置")

        let empty = ModelQuotaBucket(id: "e", name: "5h", remainingPercent: 50, resetTime: "")
        XCTAssertNil(empty.formattedResetCountdown(now: base))
    }

    func testAgentClientModelQuotaRequestWireFormat() async throws {
        let transport = CapturingTransport(body: """
            {"provider":"openai-codex","provider_label":"Codex","plan_type":"Plus","supported":true,"status":"ok","buckets":[{"id":"session","name":"5h 限额","window":"5h","remaining_percent":65,"used_percent":35}]}
            """)
        let client = try AgentClient(
            baseURL: URL(string: "http://127.0.0.1:8765")!,
            credential: "test-secret",
            assistantID: UUID(uuidString: "00000000-0000-0000-0000-000000000001")!,
            transport: transport
        )

        let snap1 = try await client.modelQuota(refresh: false)
        XCTAssertEqual(snap1.displayProviderLabel, "Codex")
        XCTAssertEqual(snap1.buckets.first?.usedPercent, 35)

        _ = try await client.modelQuota(refresh: true)

        XCTAssertEqual(transport.capturedRequests.count, 2)
        XCTAssertEqual(transport.capturedRequests[0].httpMethod, "GET")
        XCTAssertEqual(transport.capturedRequests[0].url?.path, "/momo/v1/model/quota")
        XCTAssertNil(transport.capturedRequests[0].url?.query)
        XCTAssertEqual(transport.capturedRequests[0].timeoutInterval, 15, accuracy: 0.01)
        XCTAssertEqual(transport.capturedRequests[0].value(forHTTPHeaderField: "Authorization"), "Bearer test-secret")
        XCTAssertEqual(transport.capturedRequests[1].url?.query, "refresh=1")
    }

    func testPrimaryBucketEscalatesOnWarningAndDisplayedPercentToggles() {
        let sessionCalm = ModelQuotaBucket(id: "5h", name: "5h 限额", window: "5h", remainingPercent: 73, usedPercent: 27)
        let weeklyCalm = ModelQuotaBucket(id: "7d", name: "周限额", window: "7d", remainingPercent: 36, usedPercent: 64)
        let calmSnap = ModelQuotaSnapshot(provider: "custom", providerLabel: "MiniMax", buckets: [sessionCalm, weeklyCalm])

        XCTAssertEqual(calmSnap.primaryBucket?.id, "5h")
        XCTAssertEqual(calmSnap.maxUsedPercent, 64)
        XCTAssertEqual(sessionCalm.displayedPercent(showingRemaining: false), 27)
        XCTAssertEqual(sessionCalm.displayedPercent(showingRemaining: true), 73)

        let sessionOk = ModelQuotaBucket(id: "5h", name: "5h 限额", window: "5h", remainingPercent: 58, usedPercent: 42)
        let weeklyWarning = ModelQuotaBucket(id: "7d", name: "周限额", window: "7d", remainingPercent: 17, usedPercent: 83)
        let warningSnap = ModelQuotaSnapshot(provider: "openai-codex", buckets: [sessionOk, weeklyWarning])

        XCTAssertEqual(warningSnap.primaryBucket?.id, "7d")
        XCTAssertEqual(warningSnap.maxUsedPercent, 83)

        let exhaustedSnap = ModelQuotaSnapshot(provider: "custom", balanceText: "可用余额 ¥0.00", exhausted: true, buckets: [])
        XCTAssertNil(exhaustedSnap.primaryBucket)
        XCTAssertEqual(exhaustedSnap.maxUsedPercent, 100)
        XCTAssertEqual(exhaustedSnap.compactBalanceLabel, "¥0.00")
    }

    func testCompactBalanceLabelExtraction() {
        let rmb = ModelQuotaSnapshot(provider: "custom", providerLabel: "DeepSeek", balanceText: "可用余额 ¥48.20")
        XCTAssertEqual(rmb.compactBalanceLabel, "¥48.20")

        let usd = ModelQuotaSnapshot(provider: "anthropic", balanceText: "额外用量 $12.50 / $20.00")
        XCTAssertEqual(usd.compactBalanceLabel, "$12.50")

        let large = ModelQuotaSnapshot(provider: "custom", balanceText: "可用余额 ¥12345.67")
        XCTAssertEqual(large.compactBalanceLabel, "¥12345")

        let cny = ModelQuotaSnapshot(provider: "custom", balanceText: "余额 88.5 CNY")
        XCTAssertEqual(cny.compactBalanceLabel, "88.5CNY")

        let nonCurrency = ModelQuotaSnapshot(provider: "custom", balanceText: "套餐有效")
        XCTAssertNil(nonCurrency.compactBalanceLabel)
    }
}
