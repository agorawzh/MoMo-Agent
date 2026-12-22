import Foundation

/// A single provider quota window (e.g. 5h rolling window, 7d weekly limit, or model-family bucket).
public struct ModelQuotaBucket: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public let name: String
    public let window: String
    public let remainingFraction: Double
    public let remainingPercent: Int
    public let usedPercent: Int
    public let resetTime: String
    public let description: String
    public let group: String

    enum CodingKeys: String, CodingKey {
        case id, name, window, description, group
        case remainingFraction = "remaining_fraction"
        case remainingPercent = "remaining_percent"
        case usedPercent = "used_percent"
        case resetTime = "reset_time"
    }

    public init(
        id: String,
        name: String,
        window: String = "",
        remainingFraction: Double? = nil,
        remainingPercent: Int,
        usedPercent: Int? = nil,
        resetTime: String = "",
        description: String = "",
        group: String = ""
    ) {
        let clampedRemaining = max(0, min(100, remainingPercent))
        self.id = id
        self.name = name
        self.window = window
        self.remainingFraction = remainingFraction ?? Double(clampedRemaining) / 100.0
        self.remainingPercent = clampedRemaining
        self.usedPercent = max(0, min(100, usedPercent ?? (100 - clampedRemaining)))
        self.resetTime = resetTime
        self.description = description
        self.group = group
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let id = try container.decodeIfPresent(String.self, forKey: .id) ?? ""
        let name = try container.decodeIfPresent(String.self, forKey: .name) ?? id
        let window = try container.decodeIfPresent(String.self, forKey: .window) ?? ""
        let decodedFraction = try container.decodeIfPresent(Double.self, forKey: .remainingFraction)
        let decodedRemaining = try container.decodeIfPresent(Int.self, forKey: .remainingPercent)
        let remainingPercent: Int
        if let decodedRemaining {
            remainingPercent = max(0, min(100, decodedRemaining))
        } else if let decodedFraction, decodedFraction.isFinite {
            remainingPercent = max(0, min(100, Int((decodedFraction * 100.0).rounded())))
        } else {
            remainingPercent = 0
        }
        let decodedUsed = try container.decodeIfPresent(Int.self, forKey: .usedPercent)
        self.id = id
        self.name = name
        self.window = window
        self.remainingFraction = decodedFraction ?? (Double(remainingPercent) / 100.0)
        self.remainingPercent = remainingPercent
        self.usedPercent = max(0, min(100, decodedUsed ?? (100 - remainingPercent)))
        self.resetTime = try container.decodeIfPresent(String.self, forKey: .resetTime) ?? ""
        self.description = try container.decodeIfPresent(String.self, forKey: .description) ?? ""
        self.group = try container.decodeIfPresent(String.self, forKey: .group) ?? ""
    }

    /// Returns either `remainingPercent` or `usedPercent` depending on the display preference.
    public func displayedPercent(showingRemaining: Bool) -> Int {
        showingRemaining ? remainingPercent : usedPercent
    }

    /// Formats `resetTime` (ISO-8601 UTC) into a concise relative countdown such as "2 小时 34 分钟后重置".
    public func formattedResetCountdown(now: Date = Date()) -> String? {
        guard !resetTime.isEmpty, let resetDate = Self.parseISO8601(resetTime) else { return nil }
        let seconds = Int(resetDate.timeIntervalSince(now))
        if seconds <= 0 { return "即将重置" }
        let totalMinutes = max(1, (seconds + 59) / 60)
        let days = totalMinutes / (24 * 60)
        let hours = (totalMinutes % (24 * 60)) / 60
        let minutes = totalMinutes % 60
        if days > 0 {
            return hours > 0 ? "\(days) 天 \(hours) 小时后重置" : "\(days) 天后重置"
        }
        if hours > 0 {
            return minutes > 0 ? "\(hours) 小时 \(minutes) 分钟后重置" : "\(hours) 小时后重置"
        }
        return "\(minutes) 分钟后重置"
    }

    private static func parseISO8601(_ raw: String) -> Date? {
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = fractional.date(from: raw) { return date }
        let standard = ISO8601DateFormatter()
        standard.formatOptions = [.withInternetDateTime]
        return standard.date(from: raw)
    }
}

/// Provider-agnostic model quota and balance snapshot returned by Mac gateway and `model_setup.py quota`.
public struct ModelQuotaSnapshot: Codable, Sendable, Equatable {
    public let provider: String
    public let providerLabel: String
    public let planType: String
    public let summary: String
    public let balanceText: String
    public let exhausted: Bool
    public let supported: Bool
    public let status: String
    public let error: String
    public let fetchedAt: Double
    public let buckets: [ModelQuotaBucket]

    enum CodingKeys: String, CodingKey {
        case provider, summary, exhausted, supported, status, error, buckets
        case providerLabel = "provider_label"
        case planType = "plan_type"
        case balanceText = "balance_text"
        case fetchedAt = "fetched_at"
    }

    public init(
        provider: String,
        providerLabel: String = "",
        planType: String = "",
        summary: String = "",
        balanceText: String = "",
        exhausted: Bool = false,
        supported: Bool = true,
        status: String = "ok",
        error: String = "",
        fetchedAt: Double = 0,
        buckets: [ModelQuotaBucket] = []
    ) {
        self.provider = provider
        self.providerLabel = providerLabel
        self.planType = planType
        self.summary = summary
        self.balanceText = balanceText
        self.exhausted = exhausted
        self.supported = supported
        self.status = status
        self.error = error
        self.fetchedAt = fetchedAt
        self.buckets = buckets
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.provider = try container.decodeIfPresent(String.self, forKey: .provider) ?? ""
        self.providerLabel = try container.decodeIfPresent(String.self, forKey: .providerLabel) ?? ""
        self.planType = try container.decodeIfPresent(String.self, forKey: .planType) ?? ""
        self.summary = try container.decodeIfPresent(String.self, forKey: .summary) ?? ""
        self.balanceText = try container.decodeIfPresent(String.self, forKey: .balanceText) ?? ""
        self.exhausted = try container.decodeIfPresent(Bool.self, forKey: .exhausted) ?? false
        self.supported = try container.decodeIfPresent(Bool.self, forKey: .supported) ?? true
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? "ok"
        self.error = try container.decodeIfPresent(String.self, forKey: .error) ?? ""
        self.fetchedAt = try container.decodeIfPresent(Double.self, forKey: .fetchedAt) ?? 0
        self.buckets = try container.decodeIfPresent([ModelQuotaBucket].self, forKey: .buckets) ?? []
    }

    public var displayProviderLabel: String {
        if !providerLabel.isEmpty { return providerLabel }
        switch provider.lowercased() {
        case "openai-codex", "codex": return "Codex"
        case "anthropic", "claude": return "Claude"
        case "agy", "antigravity": return "Antigravity"
        case "custom", "api": return "自定义 API"
        default: return provider
        }
    }

    public var hasDisplayContent: Bool {
        !buckets.isEmpty || !balanceText.isEmpty || !summary.isEmpty
    }

    public var fetchedDate: Date? {
        fetchedAt > 0 ? Date(timeIntervalSince1970: fetchedAt) : nil
    }

    /// Highest utilization percentage across all buckets (or 100 when exhausted).
    public var maxUsedPercent: Int {
        let bucketMax = buckets.map(\.usedPercent).max() ?? 0
        return exhausted ? max(bucketMax, 100) : bucketMax
    }

    /// Primary bucket for compact indicators: escalates to the tightest bucket once any bucket
    /// reaches >= 80% used so warning/critical windows are surfaced immediately; otherwise uses
    /// the first bucket (typically the 5h rolling session window).
    public var primaryBucket: ModelQuotaBucket? {
        guard !buckets.isEmpty else { return nil }
        if let tightest = buckets.max(by: { $0.usedPercent < $1.usedPercent }), tightest.usedPercent >= 80 {
            return tightest
        }
        return buckets.first
    }

    /// Extracts a concise balance token (e.g. "¥48.20" or "$12.50") for narrow chrome surfaces
    /// when a provider reports account balance instead of percentage buckets.
    public var compactBalanceLabel: String? {
        let trimmed = balanceText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let pattern = #"(?:[¥$€£]\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:CNY|USD|EUR|GBP|元))"#
        guard let range = trimmed.range(of: pattern, options: .regularExpression) else { return nil }
        let token = trimmed[range].replacingOccurrences(of: " ", with: "")
        if token.count <= 8 {
            return token
        }
        if let dot = token.firstIndex(of: ".") {
            let whole = String(token[..<dot])
            if whole.count <= 8 {
                return whole
            }
        }
        return String(token.prefix(8))
    }
}
