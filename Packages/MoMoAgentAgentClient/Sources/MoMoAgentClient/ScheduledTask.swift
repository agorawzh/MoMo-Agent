import Foundation

public struct ScheduledTask: Codable, Sendable, Equatable, Identifiable {
    public enum RunStatus: String, Sendable, Equatable {
        case running
        case completed
        case skipped
        case cancelled
        case failed
        case unknown

        public init(rawStatus: String) {
            self = Self(rawValue: rawStatus.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()) ?? .unknown
        }
    }

    public let id: String
    public var title: String
    public var prompt: String
    public var scheduleKind: String
    public var time: String
    public var weekdays: [Int]
    public var onceDate: String?
    public var enabled: Bool
    public var nextRunAt: Double?
    public var createdAt: Double
    public var updatedAt: Double
    public var lastRunAt: Double?
    public var lastRunStatus: String?
    public var lastRunSummary: String?
    public var scheduleLabel: String

    public var runStatus: RunStatus? {
        guard let lastRunStatus, !lastRunStatus.isEmpty else { return nil }
        return RunStatus(rawStatus: lastRunStatus)
    }

    public var isRunning: Bool {
        runStatus == .running
    }

    public init(
        id: String,
        title: String,
        prompt: String,
        scheduleKind: String = "daily",
        time: String = "22:00",
        weekdays: [Int] = [],
        onceDate: String? = nil,
        enabled: Bool = true,
        nextRunAt: Double? = nil,
        createdAt: Double = 0,
        updatedAt: Double = 0,
        lastRunAt: Double? = nil,
        lastRunStatus: String? = nil,
        lastRunSummary: String? = nil,
        scheduleLabel: String? = nil
    ) {
        self.id = id
        self.title = title
        self.prompt = prompt
        self.scheduleKind = scheduleKind
        self.time = time
        self.weekdays = weekdays
        self.onceDate = onceDate
        self.enabled = enabled
        self.nextRunAt = nextRunAt
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.lastRunAt = lastRunAt
        self.lastRunStatus = lastRunStatus
        self.lastRunSummary = lastRunSummary
        self.scheduleLabel = scheduleLabel ?? time
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        title = try c.decode(String.self, forKey: .title)
        prompt = try c.decode(String.self, forKey: .prompt)
        scheduleKind = try c.decodeIfPresent(String.self, forKey: .scheduleKind) ?? "daily"
        time = try c.decodeIfPresent(String.self, forKey: .time) ?? "22:00"
        weekdays = try c.decodeIfPresent([Int].self, forKey: .weekdays) ?? []
        onceDate = try c.decodeIfPresent(String.self, forKey: .onceDate)
        enabled = try c.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
        nextRunAt = try c.decodeIfPresent(Double.self, forKey: .nextRunAt)
        createdAt = try c.decodeIfPresent(Double.self, forKey: .createdAt) ?? 0
        updatedAt = try c.decodeIfPresent(Double.self, forKey: .updatedAt) ?? 0
        lastRunAt = try c.decodeIfPresent(Double.self, forKey: .lastRunAt)
        lastRunStatus = try c.decodeIfPresent(String.self, forKey: .lastRunStatus)
        lastRunSummary = try c.decodeIfPresent(String.self, forKey: .lastRunSummary)
        scheduleLabel = try c.decodeIfPresent(String.self, forKey: .scheduleLabel) ?? time
    }

    enum CodingKeys: String, CodingKey {
        case id, title, prompt, time, weekdays, enabled
        case scheduleKind = "schedule_kind"
        case onceDate = "once_date"
        case nextRunAt = "next_run_at"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case lastRunAt = "last_run_at"
        case lastRunStatus = "last_run_status"
        case lastRunSummary = "last_run_summary"
        case scheduleLabel = "schedule_label"
    }
}

public struct ScheduledTaskRunReceipt: Codable, Sendable, Equatable {
    public let runID: String
    public let taskID: String
    public let state: String
    public let startedAt: Double

    enum CodingKeys: String, CodingKey {
        case runID = "run_id"
        case taskID = "task_id"
        case state
        case startedAt = "started_at"
    }
}

private struct ScheduledTasksListEnvelope: Decodable {
    let tasks: [ScheduledTask]
}

private struct ScheduledTaskEnvelope: Decodable {
    let task: ScheduledTask
}

private struct ScheduledTaskRunEnvelope: Decodable {
    let run: ScheduledTaskRunReceipt
}

extension AgentClient {
    public func scheduledTasks(timeout: TimeInterval = 12) async throws -> [ScheduledTask] {
        let data = try await request(path: ["momo", "v1", "scheduled-tasks"], timeout: timeout)
        return try JSONDecoder().decode(ScheduledTasksListEnvelope.self, from: data).tasks
    }

    public func toggleScheduledTask(id: String, enabled: Bool, timeout: TimeInterval = 15) async throws -> ScheduledTask {
        let body = try JSONSerialization.data(withJSONObject: ["enabled": enabled])
        let data = try await request(
            path: ["momo", "v1", "scheduled-tasks", id, "toggle"],
            method: "POST",
            body: body,
            timeout: timeout
        )
        return try JSONDecoder().decode(ScheduledTaskEnvelope.self, from: data).task
    }

    public func deleteScheduledTask(id: String, timeout: TimeInterval = 15) async throws {
        _ = try await request(
            path: ["momo", "v1", "scheduled-tasks", id, "delete"],
            method: "POST",
            body: Data("{}".utf8),
            timeout: timeout
        )
    }

    public func runScheduledTask(id: String, timeout: TimeInterval = 15) async throws -> ScheduledTaskRunReceipt {
        let data = try await request(
            path: ["momo", "v1", "scheduled-tasks", id, "run"],
            method: "POST",
            body: Data("{}".utf8),
            timeout: timeout
        )
        return try JSONDecoder().decode(ScheduledTaskRunEnvelope.self, from: data).run
    }
}
