import Foundation

public enum ConversationDomainResource: String, CaseIterable, Sendable {
    case illustrations
    case memories
    case scheduledTasks = "scheduled_tasks"
    case summaries
    case today
    case transcripts
    case voiceprints
    case chatFeedback = "chat_feedback"
}

public struct SharedConversation: Codable, Sendable, Equatable {
    public let conversationID: String
    public let sessionID: String
    public let assistantID: UUID
    public let instanceID: UUID
    public var readThrough: Int? = nil
    public let capabilities: Capabilities
    public struct Capabilities: Codable, Sendable, Equatable {
        public let sharedConversation: Bool
        public let serverOwnedCompletion: Bool
        public let durableSteering: Bool
        public let independentChatWhileWaiting: Bool
        public let systemPush: Bool
        public var messageIdempotency: AgentCapabilities.Features.Idempotency? = nil
        public var messageStreaming: Bool? = nil
        public var conversationEvents: Bool? = nil
        public var domainEvents: Bool? = nil
        public var recordingReferences: Bool? = nil
        public var binaryAttachmentUpload: Bool? = nil
        public var chatFeedback: Bool? = nil
        enum CodingKeys: String, CodingKey {
            case sharedConversation = "shared_conversation", serverOwnedCompletion = "server_owned_completion"
            case durableSteering = "durable_steering", independentChatWhileWaiting = "independent_chat_while_waiting"
            case systemPush = "system_push"
            case messageIdempotency = "message_idempotency"
            case messageStreaming = "message_streaming"
            case conversationEvents = "conversation_events"
            case domainEvents = "domain_events"
            case recordingReferences = "recording_references"
            case binaryAttachmentUpload = "binary_attachment_upload"
            case chatFeedback = "chat_feedback"
        }
    }
    enum CodingKeys: String, CodingKey {
        case conversationID = "conversation_id", sessionID = "session_id", assistantID = "assistant_id"
        case instanceID = "instance_id", readThrough = "read_through", capabilities
    }
}

public struct ConversationMessage: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public let seq: Int
    public let role: String
    public let content: String
    public let createdAt: Double
    public let operationID: UUID?
    public let runID: String?
    var sourceKey: String? = nil
    public var sourceSession: String? = nil
    public var deliveryState: String? = nil
    public var attachments: [AgentAttachment]? = nil
    enum CodingKeys: String, CodingKey {
        case id, seq, role, content
        case createdAt = "created_at", operationID = "operation_id", runID = "run_id", sourceSession = "source_session"
        case sourceKey = "source_key", deliveryState = "delivery_state", attachments
    }
}

public struct ChatChoiceState: Codable, Sendable, Equatable {
    public let messageID: String
    public let cardKey: String
    public let cardID: String
    public let cardKind: String
    public let cardTopic: String
    public let cardTitle: String
    public let disposition: String
    public let status: String
    public let selectedOptionIDs: [String]
    public let selectedLabels: [String]
    public let unselectedLabels: [String]
    public let reason: String
    public let replyMessageID: String?
    public let operationID: String?
    public let updatedAt: Double?

    public init(
        messageID: String,
        cardKey: String,
        cardID: String = "",
        cardKind: String = "choice",
        cardTopic: String = "",
        cardTitle: String = "",
        disposition: String,
        status: String,
        selectedOptionIDs: [String] = [],
        selectedLabels: [String] = [],
        unselectedLabels: [String] = [],
        reason: String = "",
        replyMessageID: String? = nil,
        operationID: String? = nil,
        updatedAt: Double? = nil
    ) {
        self.messageID = messageID
        self.cardKey = cardKey
        self.cardID = cardID
        self.cardKind = cardKind
        self.cardTopic = cardTopic
        self.cardTitle = cardTitle
        self.disposition = disposition
        self.status = status
        self.selectedOptionIDs = selectedOptionIDs
        self.selectedLabels = selectedLabels
        self.unselectedLabels = unselectedLabels
        self.reason = reason
        self.replyMessageID = replyMessageID
        self.operationID = operationID
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        messageID = try container.decodeIfPresent(String.self, forKey: .messageID) ?? ""
        cardKey = try container.decodeIfPresent(String.self, forKey: .cardKey) ?? ""
        cardID = try container.decodeIfPresent(String.self, forKey: .cardID) ?? ""
        cardKind = try container.decodeIfPresent(String.self, forKey: .cardKind) ?? "choice"
        cardTopic = try container.decodeIfPresent(String.self, forKey: .cardTopic) ?? ""
        cardTitle = try container.decodeIfPresent(String.self, forKey: .cardTitle) ?? ""
        disposition = try container.decodeIfPresent(String.self, forKey: .disposition) ?? ""
        status = try container.decodeIfPresent(String.self, forKey: .status) ?? ""
        selectedOptionIDs = try container.decodeIfPresent([String].self, forKey: .selectedOptionIDs) ?? []
        selectedLabels = try container.decodeIfPresent([String].self, forKey: .selectedLabels) ?? []
        unselectedLabels = try container.decodeIfPresent([String].self, forKey: .unselectedLabels) ?? []
        reason = try container.decodeIfPresent(String.self, forKey: .reason) ?? ""
        replyMessageID = try container.decodeIfPresent(String.self, forKey: .replyMessageID)
        operationID = try container.decodeIfPresent(String.self, forKey: .operationID)
        updatedAt = try container.decodeIfPresent(Double.self, forKey: .updatedAt)
    }

    enum CodingKeys: String, CodingKey {
        case messageID = "message_id"
        case cardKey = "card_key"
        case cardID = "card_id"
        case cardKind = "card_kind"
        case cardTopic = "card_topic"
        case cardTitle = "card_title"
        case disposition, status, reason
        case selectedOptionIDs = "selected_option_ids"
        case selectedLabels = "selected_labels"
        case unselectedLabels = "unselected_labels"
        case replyMessageID = "reply_message_id"
        case operationID = "operation_id"
        case updatedAt = "updated_at"
    }
}

public struct ChatChoiceDecisionRequest: Sendable, Equatable {
    public let messageID: String
    public let cardKey: String
    public let cardID: String
    public let cardKind: String
    public let cardTopic: String
    public let cardTitle: String
    public let disposition: String
    public let selectedOptionIDs: [String]
    public let selectedLabels: [String]
    public let unselectedLabels: [String]
    public let replyText: String
    public let reason: String
    public let sendReply: Bool
    public let updateReason: Bool

    public init(
        messageID: String,
        cardKey: String,
        cardID: String = "",
        cardKind: String = "choice",
        cardTopic: String = "",
        cardTitle: String = "",
        disposition: String,
        selectedOptionIDs: [String] = [],
        selectedLabels: [String] = [],
        unselectedLabels: [String] = [],
        replyText: String = "",
        reason: String = "",
        sendReply: Bool = false,
        updateReason: Bool = false
    ) {
        self.messageID = messageID
        self.cardKey = cardKey
        self.cardID = cardID
        self.cardKind = cardKind
        self.cardTopic = cardTopic
        self.cardTitle = cardTitle
        self.disposition = disposition
        self.selectedOptionIDs = selectedOptionIDs
        self.selectedLabels = selectedLabels
        self.unselectedLabels = unselectedLabels
        self.replyText = replyText
        self.reason = reason
        self.sendReply = sendReply
        self.updateReason = updateReason
    }
}

public enum ChatMessageReaction: String, CaseIterable, Sendable, Codable {
    case thumbsUp = "thumbs_up"
    case heart = "heart"
    case thumbsDown = "thumbs_down"
    case spark = "spark"
    case smile = "smile"

    public static func normalize(_ raw: String?) -> String? {
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty,
              let parsed = ChatMessageReaction(rawValue: trimmed) else {
            return nil
        }
        return parsed.rawValue
    }
}

public struct MessageFeedbackResponse: Codable, Sendable, Equatable {
    public let ok: Bool
    public let idempotent: Bool
    public let changed: Bool
    public let messageID: String
    public let reaction: String?
    public let updatedAt: Double?

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        ok = try container.decodeIfPresent(Bool.self, forKey: .ok) ?? true
        idempotent = try container.decodeIfPresent(Bool.self, forKey: .idempotent) ?? false
        changed = try container.decodeIfPresent(Bool.self, forKey: .changed) ?? false
        messageID = try container.decodeIfPresent(String.self, forKey: .messageID) ?? ""
        reaction = try container.decodeIfPresent(String.self, forKey: .reaction)
        updatedAt = try container.decodeIfPresent(Double.self, forKey: .updatedAt)
    }

    enum CodingKeys: String, CodingKey {
        case ok, idempotent, changed, reaction
        case messageID = "message_id"
        case updatedAt = "updated_at"
    }
}

public struct ChoiceRespondResponse: Codable, Sendable, Equatable {
    public let ok: Bool
    public let idempotent: Bool
    public let changed: Bool
    public let alreadyDecided: Bool
    public let choiceState: ChatChoiceState?
    public let run: AgentRun?

    public init(
        ok: Bool = true,
        idempotent: Bool = false,
        changed: Bool = false,
        alreadyDecided: Bool = false,
        choiceState: ChatChoiceState? = nil,
        run: AgentRun? = nil
    ) {
        self.ok = ok
        self.idempotent = idempotent
        self.changed = changed
        self.alreadyDecided = alreadyDecided
        self.choiceState = choiceState
        self.run = run
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        ok = try container.decodeIfPresent(Bool.self, forKey: .ok) ?? true
        idempotent = try container.decodeIfPresent(Bool.self, forKey: .idempotent) ?? false
        changed = try container.decodeIfPresent(Bool.self, forKey: .changed) ?? false
        alreadyDecided = try container.decodeIfPresent(Bool.self, forKey: .alreadyDecided) ?? false
        choiceState = try container.decodeIfPresent(ChatChoiceState.self, forKey: .choiceState)
        run = try container.decodeIfPresent(AgentRun.self, forKey: .run)
    }

    enum CodingKeys: String, CodingKey {
        case ok, idempotent, changed, run
        case alreadyDecided = "already_decided"
        case choiceState = "choice_state"
    }
}

public struct ConversationFeedbackSnapshot: Codable, Sendable, Equatable {
    public let messageFeedback: [String: String]
    public let clearedMessageIDs: [String]
    public let choiceStates: [String: ChatChoiceState]
    public let serverTs: Double?
    public let hasMore: Bool

    public init(
        messageFeedback: [String: String] = [:],
        clearedMessageIDs: [String] = [],
        choiceStates: [String: ChatChoiceState] = [:],
        serverTs: Double? = nil,
        hasMore: Bool = false
    ) {
        self.messageFeedback = messageFeedback
        self.clearedMessageIDs = clearedMessageIDs
        self.choiceStates = choiceStates
        self.serverTs = serverTs
        self.hasMore = hasMore
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        messageFeedback = try container.decodeIfPresent([String: String].self, forKey: .messageFeedback) ?? [:]
        clearedMessageIDs = try container.decodeIfPresent([String].self, forKey: .clearedMessageIDs) ?? []
        choiceStates = try container.decodeIfPresent([String: ChatChoiceState].self, forKey: .choiceStates) ?? [:]
        serverTs = try container.decodeIfPresent(Double.self, forKey: .serverTs)
        hasMore = try container.decodeIfPresent(Bool.self, forKey: .hasMore) ?? false
    }

    enum CodingKeys: String, CodingKey {
        case messageFeedback = "message_feedback"
        case clearedMessageIDs = "cleared_message_ids"
        case choiceStates = "choice_states"
        case serverTs = "server_ts"
        case hasMore = "has_more"
    }
}

public struct LearnedPreferenceProposal: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public let ruleText: String
    public let targetFile: String
    public let category: String
    public let sourceTag: String
    public let evidenceQuote: String
    public let status: String
    public let createdAt: Double?
    public let decidedAt: Double?

    public init(
        id: String,
        ruleText: String,
        targetFile: String = "",
        category: String = "",
        sourceTag: String = "",
        evidenceQuote: String = "",
        status: String = "pending",
        createdAt: Double? = nil,
        decidedAt: Double? = nil
    ) {
        self.id = id
        self.ruleText = ruleText
        self.targetFile = targetFile
        self.category = category
        self.sourceTag = sourceTag
        self.evidenceQuote = evidenceQuote
        self.status = status
        self.createdAt = createdAt
        self.decidedAt = decidedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decodeIfPresent(String.self, forKey: .id) ?? ""
        ruleText = try container.decodeIfPresent(String.self, forKey: .ruleText) ?? ""
        targetFile = try container.decodeIfPresent(String.self, forKey: .targetFile) ?? ""
        category = try container.decodeIfPresent(String.self, forKey: .category) ?? ""
        sourceTag = try container.decodeIfPresent(String.self, forKey: .sourceTag) ?? ""
        evidenceQuote = try container.decodeIfPresent(String.self, forKey: .evidenceQuote) ?? ""
        status = try container.decodeIfPresent(String.self, forKey: .status) ?? "pending"
        createdAt = try container.decodeIfPresent(Double.self, forKey: .createdAt)
        decidedAt = try container.decodeIfPresent(Double.self, forKey: .decidedAt)
    }

    enum CodingKeys: String, CodingKey {
        case id, category, status
        case ruleText = "rule_text"
        case targetFile = "target_file"
        case sourceTag = "source_tag"
        case evidenceQuote = "evidence_quote"
        case createdAt = "created_at"
        case decidedAt = "decided_at"
    }
}

public struct LearnedPreferenceItem: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public var ruleText: String
    public let targetFile: String
    public let category: String
    public var status: String
    public var sourceTag: String
    public let evidenceQuote: String
    public let hitCount: Int
    public let distinctDays: Int
    public let lastEvidencedAt: Double?
    public var userEdited: Bool
    public let createdAt: Double?
    public let updatedAt: Double?

    public init(
        id: String,
        ruleText: String,
        targetFile: String = "",
        category: String = "decision",
        status: String = "active",
        sourceTag: String = "",
        evidenceQuote: String = "",
        hitCount: Int = 1,
        distinctDays: Int = 1,
        lastEvidencedAt: Double? = nil,
        userEdited: Bool = false,
        createdAt: Double? = nil,
        updatedAt: Double? = nil
    ) {
        self.id = id
        self.ruleText = ruleText
        self.targetFile = targetFile
        self.category = category
        self.status = status
        self.sourceTag = sourceTag
        self.evidenceQuote = evidenceQuote
        self.hitCount = hitCount
        self.distinctDays = distinctDays
        self.lastEvidencedAt = lastEvidencedAt
        self.userEdited = userEdited
        self.createdAt = createdAt
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decodeIfPresent(String.self, forKey: .id) ?? ""
        ruleText = try container.decodeIfPresent(String.self, forKey: .ruleText) ?? ""
        targetFile = try container.decodeIfPresent(String.self, forKey: .targetFile) ?? ""
        category = try container.decodeIfPresent(String.self, forKey: .category) ?? "decision"
        status = try container.decodeIfPresent(String.self, forKey: .status) ?? "active"
        sourceTag = try container.decodeIfPresent(String.self, forKey: .sourceTag) ?? ""
        evidenceQuote = try container.decodeIfPresent(String.self, forKey: .evidenceQuote) ?? ""
        hitCount = try container.decodeIfPresent(Int.self, forKey: .hitCount) ?? 1
        distinctDays = try container.decodeIfPresent(Int.self, forKey: .distinctDays) ?? 1
        lastEvidencedAt = try container.decodeIfPresent(Double.self, forKey: .lastEvidencedAt)
        userEdited = try container.decodeIfPresent(Bool.self, forKey: .userEdited) ?? false
        createdAt = try container.decodeIfPresent(Double.self, forKey: .createdAt)
        updatedAt = try container.decodeIfPresent(Double.self, forKey: .updatedAt)
    }

    enum CodingKeys: String, CodingKey {
        case id, category, status
        case ruleText = "rule_text"
        case targetFile = "target_file"
        case sourceTag = "source_tag"
        case evidenceQuote = "evidence_quote"
        case hitCount = "hit_count"
        case distinctDays = "distinct_days"
        case lastEvidencedAt = "last_evidenced_at"
        case userEdited = "user_edited"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct LearnedPreferencesCounts: Codable, Sendable, Equatable {
    public let pending: Int
    public let active: Int
    public let observing: Int

    public init(pending: Int = 0, active: Int = 0, observing: Int = 0) {
        self.pending = pending
        self.active = active
        self.observing = observing
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        pending = try container.decodeIfPresent(Int.self, forKey: .pending) ?? 0
        active = try container.decodeIfPresent(Int.self, forKey: .active) ?? 0
        observing = try container.decodeIfPresent(Int.self, forKey: .observing) ?? 0
    }
}

public struct LearnedPreferencesResponse: Codable, Sendable, Equatable {
    public let pendingProposals: [LearnedPreferenceProposal]
    public let items: [LearnedPreferenceItem]
    public let counts: LearnedPreferencesCounts

    public init(
        pendingProposals: [LearnedPreferenceProposal] = [],
        items: [LearnedPreferenceItem] = [],
        counts: LearnedPreferencesCounts = LearnedPreferencesCounts()
    ) {
        self.pendingProposals = pendingProposals
        self.items = items
        self.counts = counts
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        pendingProposals = try container.decodeIfPresent([LearnedPreferenceProposal].self, forKey: .pendingProposals) ?? []
        items = try container.decodeIfPresent([LearnedPreferenceItem].self, forKey: .items) ?? []
        counts = try container.decodeIfPresent(LearnedPreferencesCounts.self, forKey: .counts) ?? LearnedPreferencesCounts()
    }

    enum CodingKeys: String, CodingKey {
        case items, counts
        case pendingProposals = "pending_proposals"
    }
}

public struct LearnedPreferenceDecideResponse: Codable, Sendable, Equatable {
    public let ok: Bool
    public let changed: Bool
    public let proposal: LearnedPreferenceProposal?
    public let item: LearnedPreferenceItem?

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        ok = try container.decodeIfPresent(Bool.self, forKey: .ok) ?? true
        changed = try container.decodeIfPresent(Bool.self, forKey: .changed) ?? false
        proposal = try container.decodeIfPresent(LearnedPreferenceProposal.self, forKey: .proposal)
        item = try container.decodeIfPresent(LearnedPreferenceItem.self, forKey: .item)
    }
}

public struct LearnedPreferenceEditResponse: Codable, Sendable, Equatable {
    public let ok: Bool
    public let changed: Bool
    public let item: LearnedPreferenceItem?

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        ok = try container.decodeIfPresent(Bool.self, forKey: .ok) ?? true
        changed = try container.decodeIfPresent(Bool.self, forKey: .changed) ?? false
        item = try container.decodeIfPresent(LearnedPreferenceItem.self, forKey: .item)
    }
}

public struct LearnedPreferenceRevokeResponse: Codable, Sendable, Equatable {
    public let ok: Bool
    public let changed: Bool
    public let restored: Bool
    public let item: LearnedPreferenceItem?

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        ok = try container.decodeIfPresent(Bool.self, forKey: .ok) ?? true
        changed = try container.decodeIfPresent(Bool.self, forKey: .changed) ?? false
        restored = try container.decodeIfPresent(Bool.self, forKey: .restored) ?? false
        item = try container.decodeIfPresent(LearnedPreferenceItem.self, forKey: .item)
    }
}

public struct ConversationPage: Codable, Sendable {
    public let data: [ConversationMessage]
    public let nextCursor: Int
    public let hasMore: Bool
    public var messageFeedback: [String: String]? = nil
    public var choiceStates: [String: ChatChoiceState]? = nil
    enum CodingKeys: String, CodingKey {
        case data
        case nextCursor = "next_cursor"
        case hasMore = "has_more"
        case messageFeedback = "message_feedback"
        case choiceStates = "choice_states"
    }
}

public struct ConversationWork: Codable, Sendable, Identifiable, Equatable {
    public let id: String
    public let state: String
    public let reportState: String
    public var kind: String? = nil
    public var workID: String? = nil
    public var title: String? = nil
    public var originRunID: String? = nil
    public var executionGeneration: Int? = nil
    public var nativeState: String? = nil
    public var cancellable: Bool? = nil
    public var cancelRequested: Bool? = nil
    public var cancelState: String? = nil
    public var waitReason: String? = nil
    public var blockingWorkID: String? = nil
    public var reportRetryAvailable: Bool? = nil
    public var createdAt: Double? = nil
    public var updatedAt: Double? = nil
    public var sourceRecordedAt: Double? = nil
    public var originKind: String? = nil
    public var originLabel: String? = nil
    public var summary: String? = nil
    public var isPending: Bool { reportState != "reported" }
    enum CodingKeys: String, CodingKey {
        case id, state, reportState = "report_state", kind, title, workID = "work_id", originRunID = "origin_run_id"
        case executionGeneration = "execution_generation", nativeState = "native_state", cancellable
        case cancelRequested = "cancel_requested", cancelState = "cancel_state"
        case waitReason = "wait_reason", blockingWorkID = "blocking_work_id", reportRetryAvailable = "report_retry_available"
        case createdAt = "created_at", updatedAt = "updated_at", sourceRecordedAt = "source_recorded_at"
        case originKind = "origin_kind", originLabel = "origin_label", summary
    }
}

public struct ConversationWorkOverview: Codable, Sendable, Equatable {
    public let active: [ConversationWork]
    public let recent: [ConversationWork]
    public let skipped: [ConversationWork]
    public init(active: [ConversationWork] = [], recent: [ConversationWork] = [], skipped: [ConversationWork] = []) {
        self.active = active
        self.recent = recent
        self.skipped = skipped
    }
    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.active = try container.decodeIfPresent([ConversationWork].self, forKey: .active) ?? []
        self.recent = try container.decodeIfPresent([ConversationWork].self, forKey: .recent) ?? []
        self.skipped = try container.decodeIfPresent([ConversationWork].self, forKey: .skipped) ?? []
    }
}

public struct ConversationWorkDetail: Codable, Sendable, Equatable, Identifiable {
    public struct TodoItem: Codable, Sendable, Equatable, Identifiable {
        public let id: String
        public let content: String
        public let status: String
    }

    public struct ActivityItem: Codable, Sendable, Equatable, Identifiable {
        public let id: String
        public let kind: String
        public let title: String
        public let detail: String?
        public let status: String
        public let timestamp: Double?
    }

    public let id: String
    public let ticketID: String?
    public let title: String
    public let status: String
    public let statusLabel: String
    public let originKind: String
    public let originLabel: String
    public let createdAt: Double?
    public let updatedAt: Double?
    public let endedAt: Double?
    public let sourceID: String?
    public let sourceTitle: String?
    public let sourceRecordedAt: Double?
    public let triggerPreview: String?
    public let scope: String?
    public let matchedRules: [String]
    public let summary: String?
    public let attentionQuestion: String?
    public let workspacePath: String?
    public let cancellable: Bool
    public let turnCount: Int
    public let stepCount: Int
    public let todos: [TodoItem]
    public let activities: [ActivityItem]
    public let attachments: [AgentAttachment]

    public var isActive: Bool {
        ["queued", "running", "waiting_for_input", "finalizing"].contains(status)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        ticketID = try container.decodeIfPresent(String.self, forKey: .ticketID)
        title = try container.decode(String.self, forKey: .title)
        status = try container.decode(String.self, forKey: .status)
        statusLabel = try container.decode(String.self, forKey: .statusLabel)
        originKind = try container.decode(String.self, forKey: .originKind)
        originLabel = try container.decode(String.self, forKey: .originLabel)
        createdAt = try container.decodeIfPresent(Double.self, forKey: .createdAt)
        updatedAt = try container.decodeIfPresent(Double.self, forKey: .updatedAt)
        endedAt = try container.decodeIfPresent(Double.self, forKey: .endedAt)
        sourceID = try container.decodeIfPresent(String.self, forKey: .sourceID)
        sourceTitle = try container.decodeIfPresent(String.self, forKey: .sourceTitle)
        sourceRecordedAt = try container.decodeIfPresent(Double.self, forKey: .sourceRecordedAt)
        triggerPreview = try container.decodeIfPresent(String.self, forKey: .triggerPreview)
        scope = try container.decodeIfPresent(String.self, forKey: .scope)
        matchedRules = try container.decodeIfPresent([String].self, forKey: .matchedRules) ?? []
        summary = try container.decodeIfPresent(String.self, forKey: .summary)
        attentionQuestion = try container.decodeIfPresent(String.self, forKey: .attentionQuestion)
        workspacePath = try container.decodeIfPresent(String.self, forKey: .workspacePath)
        cancellable = try container.decode(Bool.self, forKey: .cancellable)
        turnCount = try container.decodeIfPresent(Int.self, forKey: .turnCount) ?? 0
        stepCount = try container.decodeIfPresent(Int.self, forKey: .stepCount) ?? 0
        todos = try container.decodeIfPresent([TodoItem].self, forKey: .todos) ?? []
        activities = try container.decodeIfPresent([ActivityItem].self, forKey: .activities) ?? []
        attachments = try container.decodeIfPresent([AgentAttachment].self, forKey: .attachments) ?? []
    }

    enum CodingKeys: String, CodingKey {
        case id, title, status, scope, summary, cancellable, todos, activities, attachments
        case ticketID = "ticket_id"
        case statusLabel = "status_label"
        case originKind = "origin_kind"
        case originLabel = "origin_label"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case endedAt = "ended_at"
        case sourceID = "source_id"
        case sourceTitle = "source_title"
        case sourceRecordedAt = "source_recorded_at"
        case triggerPreview = "trigger_preview"
        case matchedRules = "matched_rules"
        case attentionQuestion = "attention_question"
        case workspacePath = "workspace_path"
        case turnCount = "turn_count"
        case stepCount = "step_count"
    }
}

public struct ProviderServiceNotice: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public let kind: String
    public let provider: String
    public let providerLabel: String
    public let title: String
    public let message: String
    public var shortError: String? = nil
    public let createdAt: Double
    public var updatedAt: Double? = nil

    public init(
        id: String,
        kind: String,
        provider: String,
        providerLabel: String,
        title: String,
        message: String,
        shortError: String? = nil,
        createdAt: Double,
        updatedAt: Double? = nil
    ) {
        self.id = id
        self.kind = kind
        self.provider = provider
        self.providerLabel = providerLabel
        self.title = title
        self.message = message
        self.shortError = shortError
        self.createdAt = createdAt
        self.updatedAt = updatedAt
    }

    enum CodingKeys: String, CodingKey {
        case id, kind, provider, title, message
        case providerLabel = "provider_label"
        case shortError = "short_error"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }
}

public struct ConversationRuns: Decodable, Sendable {
    public let data: [AgentRun]
    public let backgroundWork: [ConversationWork]?
    public let nextCursor: Int?
    public let hasMore: Bool?
    public var messageStates: [String: String]? = nil
    public var providerNotice: ProviderServiceNotice? = nil
    enum CodingKeys: String, CodingKey {
        case data
        case backgroundWork = "background_work"
        case nextCursor = "next_cursor"
        case hasMore = "has_more"
        case messageStates = "message_states"
        case providerNotice = "provider_notice"
    }
}

public struct AgentControl: Codable, Sendable, Equatable, Identifiable {
    public let promptID: String
    public let kind: String
    public let prompt: String?
    public let command: String?
    public var question: String? = nil
    public let choices: [String]?
    public var id: String { promptID }
    enum CodingKeys: String, CodingKey { case promptID = "prompt_id", kind, prompt, command, choices, question }
}

public struct LegacyConsumption: Codable, Sendable {
    let runID: String
    let messageIDs: [Int]
    enum CodingKeys: String, CodingKey { case runID = "run_id", messageIDs = "message_ids" }
}

extension AgentClient {
    public func conversation(timeout: TimeInterval? = nil) async throws -> SharedConversation {
        try JSONDecoder().decode(SharedConversation.self, from: await request(path: ["momo", "v1", "conversation"], timeout: timeout))
    }
    public func conversationMessages(after cursor: Int) async throws -> ConversationPage {
        try JSONDecoder().decode(ConversationPage.self, from: await request(path: ["momo", "v1", "conversation", "messages"],
            query: [.init(name: "after", value: String(cursor)), .init(name: "limit", value: "100")]))
    }
    public func conversationMessages(before cursor: Int, limit: Int = 50) async throws -> ConversationPage {
        let clampedLimit = max(1, min(100, limit))
        return try JSONDecoder().decode(ConversationPage.self, from: await request(path: ["momo", "v1", "conversation", "messages"],
            query: [.init(name: "before", value: String(cursor)), .init(name: "limit", value: String(clampedLimit))]))
    }
    public func conversationRuns() async throws -> [AgentRun] {
        try await conversationRunSnapshot().data
    }
    public func conversationRunSnapshot(after cursor: Int = 0) async throws -> ConversationRuns {
        try JSONDecoder().decode(ConversationRuns.self, from: await request(path: ["momo", "v1", "conversation", "runs"],
            query: [.init(name: "after", value: String(cursor)), .init(name: "limit", value: "100")]))
    }
    public func submitMessage(input: String, operationID: UUID, targetRunID: String? = nil, generation: Int? = nil, workID: String? = nil, attachments: [AgentAttachment]? = nil) async throws -> AgentRun {
        let body = try messageBody(input: input, operationID: operationID, targetRunID: targetRunID, generation: generation, workID: workID, attachments: attachments)
        // Always include Idempotency-Key so EmbeddedTailnetTransport can absorb transient pre-header
        // link errors without duplicating runs; scale timeout for larger attachments over high-RTT DERP.
        let timeout: TimeInterval = body.count > 32 * 1024
            ? min(90, max(45, 30 + TimeInterval(body.count) / 4096.0))
            : 30
        return try JSONDecoder().decode(AgentRun.self, from: await request(
            path: ["momo", "v1", "conversation", "messages"],
            method: "POST",
            body: body,
            operationID: operationID,
            timeout: timeout
        ))
    }
    func messageBody(input: String, operationID: UUID, targetRunID: String?, generation: Int?, workID: String?, attachments: [AgentAttachment]? = nil) throws -> Data {
        var value: [String: Any] = ["operation_id": operationID.uuidString.lowercased(), "content": input, "intent": targetRunID == nil ? "new" : "steer"]
        if let targetRunID, let generation { value["target_run_id"] = targetRunID; value["execution_generation"] = generation; value["work_id"] = workID }
        if let attachments, !attachments.isEmpty {
            value["attachments"] = try attachments.map { item -> [String: Any] in
                var dict: [String: Any] = [
                    "id": item.id.uuidString.lowercased(),
                    "name": item.name,
                    "kind": item.kind.rawValue,
                    "media_type": item.mediaType,
                    "byte_count": item.byteCount
                ]
                if let sha = item.assetSHA256 {
                    dict["asset_sha256"] = sha
                } else if let data = item.data {
                    dict["data"] = data.base64EncodedString()
                }
                if let text = item.text { dict["text"] = text }
                if let preview = item.preview { dict["preview"] = preview.base64EncodedString() }
                if let recording = item.recording {
                    dict["recording"] = try JSONSerialization.jsonObject(with: JSONEncoder().encode(recording))
                }
                return dict
            }
        }
        return try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
    }
    public func cancelWork(id: String, operationID: UUID, generation: Int, targetRunID: String? = nil) async throws {
        var value: [String: Any] = ["operation_id": operationID.uuidString.lowercased(), "execution_generation": generation]
        if let targetRunID { value["target_run_id"] = targetRunID }
        let body = try JSONSerialization.data(withJSONObject: value)
        _ = try await request(path: ["momo", "v1", "conversation", "work", id, "cancel"], method: "POST", body: body)
    }
    public func retryReport(id: String, operationID: UUID) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["operation_id": operationID.uuidString.lowercased()])
        _ = try await request(path: ["momo", "v1", "conversation", "work", id, "report-retry"], method: "POST", body: body)
    }
    public func respond(runID: String, control: AgentControl, generation: Int, answer: String) async throws {
        let field = control.kind == "approval" ? "choice" : "answer"
        let body = try JSONSerialization.data(withJSONObject: ["request_id": control.promptID, "execution_generation": generation, field: answer])
        _ = try await request(path: ["v1", "runs", runID, control.kind == "approval" ? "approval" : "clarify"], method: "POST", body: body)
    }
    public func adoptLegacyConversation(sessionID: String, consumptions: [LegacyConsumption] = []) async throws -> Bool {
        struct Body: Encodable { let session_id: String; let consumptions: [LegacyConsumption] }
        struct Response: Decodable { let adopted: Bool }
        let body = try JSONEncoder().encode(Body(session_id: sessionID, consumptions: consumptions))
        return try JSONDecoder().decode(Response.self, from: await request(
            path: ["momo", "v1", "conversation", "adopt"], method: "POST", body: body)).adopted
    }
    public func resolveUnknown(run: AgentRun) async throws {
        guard let admission = run.admissionID, let generation = run.executionGeneration else { throw RemoteTaskStore.StoreError.invalidResponse }
        let body = try JSONSerialization.data(withJSONObject: ["admission_id": admission, "execution_generation": generation])
        _ = try await request(path: ["v1", "runs", run.runID, "resolve-unknown"], method: "POST", body: body)
    }
    public func markConversationRead(through seq: Int) async throws {
        let body = try JSONSerialization.data(withJSONObject: ["through_seq": seq])
        _ = try await request(path: ["momo", "v1", "conversation", "read"], method: "POST", body: body)
    }
    public func workOverview(limit: Int = 15) async throws -> ConversationWorkOverview {
        let clamped = max(1, min(50, limit))
        let data = try await request(
            path: ["momo", "v1", "conversation", "works"],
            query: [.init(name: "limit", value: String(clamped))]
        )
        return try JSONDecoder().decode(ConversationWorkOverview.self, from: data)
    }
    public func workDetail(id: String) async throws -> ConversationWorkDetail {
        let data = try await request(path: ["momo", "v1", "conversation", "work", id])
        return try JSONDecoder().decode(ConversationWorkDetail.self, from: data)
    }
    public func setMessageFeedback(
        messageID: String,
        reaction: String?,
        operationID: UUID = UUID(),
        note: String = ""
    ) async throws -> MessageFeedbackResponse {
        guard !messageID.isEmpty else { throw AgentClientError.invalidInput }
        let payload: [String: Any] = [
            "operation_id": operationID.uuidString.lowercased(),
            "message_id": messageID,
            "reaction": reaction.flatMap { $0.isEmpty ? nil : $0 } ?? NSNull(),
            "note": note
        ]
        let body = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
        let data = try await request(
            path: ["momo", "v1", "conversation", "feedback"],
            method: "POST",
            body: body,
            operationID: operationID
        )
        return try JSONDecoder().decode(MessageFeedbackResponse.self, from: data)
    }
    public func respondToChoice(
        _ choice: ChatChoiceDecisionRequest,
        operationID: UUID = UUID()
    ) async throws -> ChoiceRespondResponse {
        guard !choice.messageID.isEmpty, !choice.cardKey.isEmpty else { throw AgentClientError.invalidInput }
        let payload: [String: Any] = [
            "operation_id": operationID.uuidString.lowercased(),
            "message_id": choice.messageID,
            "card_key": choice.cardKey,
            "card_id": choice.cardID,
            "card_kind": choice.cardKind,
            "card_topic": choice.cardTopic,
            "card_title": choice.cardTitle,
            "disposition": choice.disposition,
            "selected_option_ids": choice.selectedOptionIDs,
            "selected_labels": choice.selectedLabels,
            "unselected_labels": choice.unselectedLabels,
            "reply_text": choice.replyText,
            "reason": choice.reason,
            "send_reply": choice.disposition == "proceed" ? choice.sendReply : false,
            "update_reason": choice.disposition == "proceed" ? false : choice.updateReason
        ]
        let body = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
        let data = try await request(
            path: ["momo", "v1", "conversation", "choices", "respond"],
            method: "POST",
            body: body,
            operationID: operationID
        )
        return try JSONDecoder().decode(ChoiceRespondResponse.self, from: data)
    }
    public func fetchConversationFeedback(afterTs: Double? = nil) async throws -> ConversationFeedbackSnapshot {
        var query: [URLQueryItem] = []
        if let afterTs, afterTs.isFinite, afterTs >= 0 {
            query.append(.init(name: "after_ts", value: String(format: "%.9f", locale: Locale(identifier: "en_US_POSIX"), afterTs)))
        }
        let data = try await request(path: ["momo", "v1", "conversation", "feedback"], query: query)
        return try JSONDecoder().decode(ConversationFeedbackSnapshot.self, from: data)
    }
    public func fetchLearnedPreferences() async throws -> LearnedPreferencesResponse {
        let data = try await request(path: ["momo", "v1", "memories", "learned-preferences"])
        return try JSONDecoder().decode(LearnedPreferencesResponse.self, from: data)
    }
    public func decideLearnedPreferenceProposal(
        proposalID: String,
        action: String,
        operationID: UUID = UUID()
    ) async throws -> LearnedPreferenceDecideResponse {
        guard !proposalID.isEmpty, ["approve", "reject"].contains(action) else { throw AgentClientError.invalidInput }
        let body = try JSONSerialization.data(
            withJSONObject: ["proposal_id": proposalID, "action": action],
            options: [.sortedKeys]
        )
        let data = try await request(
            path: ["momo", "v1", "memories", "learned-preferences", "decide"],
            method: "POST",
            body: body,
            operationID: operationID
        )
        return try JSONDecoder().decode(LearnedPreferenceDecideResponse.self, from: data)
    }
    public func editLearnedPreference(
        ruleID: String,
        ruleText: String,
        operationID: UUID = UUID()
    ) async throws -> LearnedPreferenceEditResponse {
        let trimmed = ruleText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !ruleID.isEmpty, !trimmed.isEmpty, trimmed.count <= 400 else { throw AgentClientError.invalidInput }
        let body = try JSONSerialization.data(
            withJSONObject: ["rule_id": ruleID, "rule_text": trimmed],
            options: [.sortedKeys]
        )
        let data = try await request(
            path: ["momo", "v1", "memories", "learned-preferences", "edit"],
            method: "POST",
            body: body,
            operationID: operationID
        )
        return try JSONDecoder().decode(LearnedPreferenceEditResponse.self, from: data)
    }
    public func revokeLearnedPreference(
        ruleID: String,
        restore: Bool = false,
        operationID: UUID = UUID()
    ) async throws -> LearnedPreferenceRevokeResponse {
        guard !ruleID.isEmpty else { throw AgentClientError.invalidInput }
        let body = try JSONSerialization.data(
            withJSONObject: ["rule_id": ruleID, "restore": restore],
            options: [.sortedKeys]
        )
        let data = try await request(
            path: ["momo", "v1", "memories", "learned-preferences", "revoke"],
            method: "POST",
            body: body,
            operationID: operationID
        )
        return try JSONDecoder().decode(LearnedPreferenceRevokeResponse.self, from: data)
    }
}
