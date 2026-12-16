import Foundation

public enum InterestReadingFeedbackAction: String, Codable, Sendable {
    case opened
    case saved
    case dismissed
}

public struct InterestReadingItem: Codable, Identifiable, Equatable, Sendable {
    public let id: String
    public let day: String
    public let title: String
    public let source: String
    public let url: String
    public let hook: String
    public let reason: String
    public let minutes: Int?
    public let topicSlug: String
    public let angle: String
    public let imageFile: String?
    public let imageIsTitleCard: Bool
    public var opened: Bool
    public var saved: Bool

    public var directURL: URL? {
        guard let parsed = URL(string: url),
              let scheme = parsed.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              parsed.host != nil else { return nil }
        return parsed
    }

    public init(
        id: String,
        day: String,
        title: String,
        source: String,
        url: String,
        hook: String,
        reason: String,
        minutes: Int? = nil,
        topicSlug: String = "",
        angle: String = "",
        imageFile: String? = nil,
        imageIsTitleCard: Bool = false,
        opened: Bool = false,
        saved: Bool = false
    ) {
        self.id = id
        self.day = day
        self.title = title
        self.source = source
        self.url = url
        self.hook = hook
        self.reason = reason
        self.minutes = minutes
        self.topicSlug = topicSlug
        self.angle = angle
        self.imageFile = imageFile
        self.imageIsTitleCard = imageIsTitleCard
        self.opened = opened
        self.saved = saved
    }

    private enum CodingKeys: String, CodingKey {
        case id, day, title, source, url, hook, reason, minutes, angle, opened, saved
        case topicSlug = "topic_slug"
        case imageFile = "image_file"
        case imageIsTitleCard = "image_is_title_card"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        day = try c.decodeIfPresent(String.self, forKey: .day) ?? ""
        title = try c.decode(String.self, forKey: .title)
        source = try c.decodeIfPresent(String.self, forKey: .source) ?? ""
        url = try c.decode(String.self, forKey: .url)
        hook = try c.decode(String.self, forKey: .hook)
        reason = try c.decodeIfPresent(String.self, forKey: .reason) ?? ""
        minutes = try c.decodeIfPresent(Int.self, forKey: .minutes)
        topicSlug = try c.decodeIfPresent(String.self, forKey: .topicSlug) ?? ""
        angle = try c.decodeIfPresent(String.self, forKey: .angle) ?? ""
        imageFile = try c.decodeIfPresent(String.self, forKey: .imageFile)
        imageIsTitleCard = try c.decodeIfPresent(Bool.self, forKey: .imageIsTitleCard) ?? false
        opened = try c.decodeIfPresent(Bool.self, forKey: .opened) ?? false
        saved = try c.decodeIfPresent(Bool.self, forKey: .saved) ?? false
    }
}

public struct InterestReadingFeed: Codable, Equatable, Sendable {
    public let day: String
    public let status: String
    public let generatedAt: Double?
    public let items: [InterestReadingItem]
    public let generating: Bool

    public static let empty = InterestReadingFeed(day: "", status: "idle", generatedAt: nil, items: [], generating: false)

    public init(day: String, status: String, generatedAt: Double?, items: [InterestReadingItem], generating: Bool) {
        self.day = day
        self.status = status
        self.generatedAt = generatedAt
        self.items = items
        self.generating = generating
    }

    private enum CodingKeys: String, CodingKey {
        case day, status, items, generating
        case generatedAt = "generated_at"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        day = try c.decodeIfPresent(String.self, forKey: .day) ?? ""
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "idle"
        generatedAt = try c.decodeIfPresent(Double.self, forKey: .generatedAt)
        items = try c.decodeIfPresent([InterestReadingItem].self, forKey: .items) ?? []
        generating = try c.decodeIfPresent(Bool.self, forKey: .generating) ?? (status == "generating")
    }
}

public struct TodayEditionSummary: Codable, Identifiable, Equatable, Sendable {
    public var id: String { day }
    public let day: String
    public let hasBriefing: Bool
    public let readingCount: Int
    public let preview: String
    public let generatedAt: Double?

    public init(day: String, hasBriefing: Bool, readingCount: Int, preview: String = "", generatedAt: Double? = nil) {
        self.day = day
        self.hasBriefing = hasBriefing
        self.readingCount = readingCount
        self.preview = preview
        self.generatedAt = generatedAt
    }

    private enum CodingKeys: String, CodingKey {
        case day, preview
        case hasBriefing = "has_briefing"
        case readingCount = "reading_count"
        case generatedAt = "generated_at"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        day = try c.decode(String.self, forKey: .day)
        hasBriefing = try c.decodeIfPresent(Bool.self, forKey: .hasBriefing) ?? false
        readingCount = try c.decodeIfPresent(Int.self, forKey: .readingCount) ?? 0
        preview = try c.decodeIfPresent(String.self, forKey: .preview) ?? ""
        generatedAt = try c.decodeIfPresent(Double.self, forKey: .generatedAt)
    }
}

public enum TodayTodoCategory: String, Codable, Equatable, Sendable {
    case work
    case life
}

public enum TodayTodoStatus: String, Codable, Equatable, Sendable {
    case suggested
    case confirmed
}

public struct TodayTodoItem: Codable, Identifiable, Equatable, Sendable {
    public static let agingCollapseThresholdDays = 3

    public let id: String
    public var day: String
    public let category: TodayTodoCategory
    public let title: String
    public let detail: String
    public let due: String
    public let source: String
    public var status: TodayTodoStatus
    public var completed: Bool
    public let origin: String
    public let originDay: String
    public var carriedDays: Int
    public var completionHint: String

    public var isSuggested: Bool {
        status == .suggested && !completed
    }

    public var isCarriedOver: Bool {
        carriedDays > 0
    }

    /// Carried-over todos always stay directly in the active Work / Life sections without collapsing.
    public var isAgingBacklog: Bool {
        false
    }

    /// Whisper-quiet rollover age tag ("昨日" / "N天前"), nil for same-day or renewed items.
    public var carriedLabel: String? {
        guard carriedDays > 0 else { return nil }
        return carriedDays == 1 ? String(localized: "昨日") : String(localized: "\(carriedDays)天前")
    }

    private enum CodingKeys: String, CodingKey {
        case id, day, category, title, detail, due, source, status, completed, origin
        case originDay = "origin_day"
        case carriedDays = "carried_days"
        case completionHint = "completion_hint"
    }

    public init(
        id: String,
        day: String,
        category: TodayTodoCategory,
        title: String,
        detail: String = "",
        due: String = "",
        source: String = "",
        status: TodayTodoStatus = .confirmed,
        completed: Bool = false,
        origin: String = "auto",
        originDay: String? = nil,
        carriedDays: Int = 0,
        completionHint: String = ""
    ) {
        self.id = id
        self.day = day
        self.category = category
        self.title = title
        self.detail = detail
        self.due = due
        self.source = source
        self.status = completed ? .confirmed : status
        self.completed = completed
        self.origin = origin
        self.originDay = (originDay?.isEmpty == false) ? originDay! : day
        self.carriedDays = max(0, carriedDays)
        self.completionHint = completed ? "" : completionHint
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        day = try c.decodeIfPresent(String.self, forKey: .day) ?? ""
        let rawCat = try c.decodeIfPresent(String.self, forKey: .category) ?? "work"
        category = TodayTodoCategory(rawValue: rawCat) ?? .work
        title = try c.decode(String.self, forKey: .title)
        detail = try c.decodeIfPresent(String.self, forKey: .detail) ?? ""
        due = try c.decodeIfPresent(String.self, forKey: .due) ?? ""
        source = try c.decodeIfPresent(String.self, forKey: .source) ?? ""
        completed = try c.decodeIfPresent(Bool.self, forKey: .completed) ?? false
        origin = try c.decodeIfPresent(String.self, forKey: .origin) ?? "auto"
        let decodedOriginDay = try c.decodeIfPresent(String.self, forKey: .originDay) ?? ""
        originDay = decodedOriginDay.isEmpty ? day : decodedOriginDay
        carriedDays = max(0, try c.decodeIfPresent(Int.self, forKey: .carriedDays) ?? 0)
        let decodedHint = try c.decodeIfPresent(String.self, forKey: .completionHint) ?? ""
        completionHint = completed ? "" : decodedHint
        let rawStatus = try c.decodeIfPresent(String.self, forKey: .status)
        if completed || origin == "manual" {
            status = .confirmed
        } else if let rawStatus, let parsed = TodayTodoStatus(rawValue: rawStatus) {
            status = parsed
        } else {
            status = .confirmed
        }
    }
}

public struct TodayEdition: Codable, Equatable, Sendable {
    public let day: String
    public let briefingMarkdown: String?
    public let briefingGeneratedAt: Double?
    public let todosUpdatedAt: Double?
    public let updatedAt: Double?
    public let reading: InterestReadingFeed
    public let todos: [TodayTodoItem]
    public let todosGenerating: Bool
    public let availableDays: [String]
    public let editionSummaries: [TodayEditionSummary]

    public init(
        day: String,
        briefingMarkdown: String?,
        briefingGeneratedAt: Double?,
        todosUpdatedAt: Double? = nil,
        updatedAt: Double? = nil,
        reading: InterestReadingFeed,
        todos: [TodayTodoItem] = [],
        todosGenerating: Bool = false,
        availableDays: [String],
        editionSummaries: [TodayEditionSummary] = []
    ) {
        self.day = day
        self.briefingMarkdown = briefingMarkdown
        self.briefingGeneratedAt = briefingGeneratedAt
        self.todosUpdatedAt = todosUpdatedAt
        self.updatedAt = updatedAt
        self.reading = reading
        self.todos = todos
        self.todosGenerating = todosGenerating
        self.availableDays = availableDays
        self.editionSummaries = editionSummaries
    }

    private enum CodingKeys: String, CodingKey {
        case day, reading, todos
        case briefingMarkdown = "briefing_markdown"
        case briefingGeneratedAt = "briefing_generated_at"
        case todosUpdatedAt = "todos_updated_at"
        case updatedAt = "updated_at"
        case todosGenerating = "todos_generating"
        case availableDays = "available_days"
        case editionSummaries = "edition_summaries"
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        day = try c.decodeIfPresent(String.self, forKey: .day) ?? ""
        briefingMarkdown = try c.decodeIfPresent(String.self, forKey: .briefingMarkdown)
        briefingGeneratedAt = try c.decodeIfPresent(Double.self, forKey: .briefingGeneratedAt)
        todosUpdatedAt = try c.decodeIfPresent(Double.self, forKey: .todosUpdatedAt)
        updatedAt = try c.decodeIfPresent(Double.self, forKey: .updatedAt)
        reading = try c.decodeIfPresent(InterestReadingFeed.self, forKey: .reading) ?? .empty
        todos = try c.decodeIfPresent([TodayTodoItem].self, forKey: .todos) ?? []
        todosGenerating = try c.decodeIfPresent(Bool.self, forKey: .todosGenerating) ?? false
        availableDays = try c.decodeIfPresent([String].self, forKey: .availableDays) ?? []
        editionSummaries = try c.decodeIfPresent([TodayEditionSummary].self, forKey: .editionSummaries) ?? []
    }
}
