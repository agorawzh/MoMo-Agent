import Foundation

/// Pure, Foundation-only snapshot powering the iOS Memory tab's v2 overview cards
/// (real category counts + top highlight chips).
///
/// All statistics, chips, and recency ranking are derived strictly from real
/// `ContextMemory` records (`path`, `kind`, `text`, `evidence`, and journal
/// cross-references) without fabricating placeholder counts or timestamps.
public struct MemoryOverviewSnapshot: Equatable, Sendable {
    public struct CategoryCard: Identifiable, Equatable, Sendable {
        public enum Kind: String, Equatable, Sendable {
            case projects
            case people
            case life
            case topics
            case journal
            case core
            case custom
        }

        public struct Chip: Identifiable, Equatable, Sendable {
            public let id: String
            public let label: String
            public let fullTitle: String
            public let excerpt: String
            public let dateBadge: String?

            public init(
                id: String,
                label: String,
                fullTitle: String,
                excerpt: String,
                dateBadge: String?
            ) {
                self.id = id
                self.label = label
                self.fullTitle = fullTitle
                self.excerpt = excerpt
                self.dateBadge = dateBadge
            }
        }

        public let id: String
        public let kind: Kind
        public let rawFolderSegment: String
        public let totalCount: Int
        public let chips: [Chip]

        public var visualTone: MemoryCategoryVisualTone {
            MemoryCategoryVisualTone.tone(for: kind)
        }

        public init(
            id: String,
            kind: Kind,
            rawFolderSegment: String,
            totalCount: Int,
            chips: [Chip]
        ) {
            self.id = id
            self.kind = kind
            self.rawFolderSegment = rawFolderSegment
            self.totalCount = totalCount
            self.chips = chips
        }
    }

    public let categories: [CategoryCard]

    public init(categories: [CategoryCard]) {
        self.categories = categories
    }

    public static let empty = MemoryOverviewSnapshot(categories: [])

    public static func build(
        from memories: [ContextMemory],
        referenceDate: Date = Date(),
        calendar: Calendar = .autoupdatingCurrent,
        maxOverviewCategories: Int = 4,
        maxChipsPerCategory: Int = 4
    ) -> MemoryOverviewSnapshot {
        let active = memories.filter { $0.status != "forgotten" && $0.kind != "briefing" }
        guard !active.isEmpty else {
            return .empty
        }

        let endDay = calendar.startOfDay(for: referenceDate)

        // Build lookup tables for cross-referencing journal links back to target notebooks.
        var byNormalizedPath: [String: String] = [:]
        var byPathWithoutExt: [String: String] = [:]
        var byUniqueBasename: [String: String?] = [:]
        for item in active {
            guard let rawPath = item.path?.trimmingCharacters(in: CharacterSet(charactersIn: "/")),
                  !rawPath.isEmpty else { continue }
            let lower = rawPath.lowercased()
            byNormalizedPath[lower] = item.id
            let noExt = lower.hasSuffix(".md") ? String(lower.dropLast(3)) : lower
            byPathWithoutExt[noExt] = item.id
            let base = (noExt as NSString).lastPathComponent
            if !base.isEmpty {
                if byUniqueBasename[base] == nil {
                    byUniqueBasename[base] = item.id
                } else if byUniqueBasename[base] != item.id {
                    byUniqueBasename[base] = .some(nil) // Ambiguous basename
                }
            }
        }

        struct AnalyzedItem {
            let memory: ContextMemory
            let rootSegment: String?
            let categoryKind: CategoryCard.Kind?
            let fullTitle: String
            let chipLabel: String
            let excerpt: String
            let dateBadge: String?
            let isIndexDocument: Bool
            var activityDays: Set<Date>
        }

        var analyzedByID: [String: AnalyzedItem] = [:]
        analyzedByID.reserveCapacity(active.count)
        var analyzedOrder: [String] = []
        analyzedOrder.reserveCapacity(active.count)

        for memory in active {
            let rootSegment = rootFolderSegment(for: memory)
            let kind = rootSegment.map(categoryKind(forRootSegment:))
            let summary = summarize(
                memory: memory,
                categoryKind: kind,
                endDay: endDay,
                calendar: calendar
            )
            var days = extractActivityDays(
                for: memory,
                endDay: endDay,
                calendar: calendar
            )
            if let badge = summary.dateBadge,
               let badgeDay = parseFlexibleDate(badge, endDay: endDay, calendar: calendar) {
                days.insert(badgeDay)
            }

            let fileName = (memory.path as NSString?)?.lastPathComponent.lowercased() ?? ""
            let isIndex = fileName == "overview.md" || fileName == "index.md" || fileName == "readme.md"

            if analyzedByID[memory.id] == nil {
                analyzedOrder.append(memory.id)
            }
            analyzedByID[memory.id] = AnalyzedItem(
                memory: memory,
                rootSegment: rootSegment,
                categoryKind: kind,
                fullTitle: summary.fullTitle,
                chipLabel: summary.chipLabel,
                excerpt: summary.excerpt,
                dateBadge: summary.dateBadge,
                isIndexDocument: isIndex,
                activityDays: days
            )
        }

        // Propagate real activity days from dated journal notebooks to the notebooks they reference.
        for id in analyzedOrder {
            guard let item = analyzedByID[id], item.categoryKind == .journal else { continue }
            guard let journalDay = primaryJournalDate(for: item.memory, calendar: calendar),
                  journalDay <= endDay else {
                continue
            }
            for ref in extractLinkedPaths(from: item.memory.text) {
                let normalized = ref
                    .trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
                    .lowercased()
                let noExt = normalized.hasSuffix(".md") ? String(normalized.dropLast(3)) : normalized
                let targetID: String?
                if let direct = byNormalizedPath[normalized] {
                    targetID = direct
                } else if let directNoExt = byPathWithoutExt[noExt] {
                    targetID = directNoExt
                } else if !noExt.contains("/"),
                          let resolved = byUniqueBasename[noExt],
                          let uniqueID = resolved {
                    targetID = uniqueID
                } else {
                    targetID = nil
                }
                if let targetID, targetID != id {
                    analyzedByID[targetID]?.activityDays.insert(journalDay)
                }
            }
        }

        // Group items by top-level folder segment (mirroring MemoryVaultTree).
        var rootItemCount = 0
        var folderBuckets: [String: (rawSegment: String, kind: CategoryCard.Kind, ids: [String])] = [:]
        for id in analyzedOrder {
            guard let item = analyzedByID[id] else { continue }
            guard let seg = item.rootSegment, let kind = item.categoryKind else {
                rootItemCount += 1
                continue
            }
            let key = seg.lowercased()
            if var existing = folderBuckets[key] {
                existing.ids.append(id)
                folderBuckets[key] = existing
            } else {
                folderBuckets[key] = (rawSegment: seg, kind: kind, ids: [id])
            }
        }

        // Keep legacy flat core-only vaults uncluttered (matches MemoryVaultTree's single-flat-core mode).
        let isSingleFlatCoreOnly = rootItemCount == 0
            && folderBuckets.count == 1
            && folderBuckets["core"] != nil

        let categories: [CategoryCard]
        if isSingleFlatCoreOnly || maxOverviewCategories <= 0 {
            categories = []
        } else {
            let sortedBuckets = folderBuckets.values.sorted { lhs, rhs in
                let lr = overviewCategoryRank(lhs.kind)
                let rr = overviewCategoryRank(rhs.kind)
                if lr != rr { return lr < rr }
                return lhs.rawSegment.localizedStandardCompare(rhs.rawSegment) == .orderedAscending
            }
            let primaryBuckets = sortedBuckets.filter { $0.kind != .journal && $0.kind != .core }
            let chosenBuckets = Array((primaryBuckets.isEmpty ? sortedBuckets : primaryBuckets).prefix(maxOverviewCategories))

            categories = chosenBuckets.map { bucket in
                let bucketItems = bucket.ids.compactMap { analyzedByID[$0] }
                let hasNonIndex = bucketItems.contains { !$0.isIndexDocument }
                let rankedForChips = bucketItems.sorted { lhs, rhs in
                    if hasNonIndex && lhs.isIndexDocument != rhs.isIndexDocument {
                        return !lhs.isIndexDocument
                    }
                    let lLast = lhs.activityDays.max()
                    let rLast = rhs.activityDays.max()
                    if lLast != rLast {
                        switch (lLast, rLast) {
                        case let (l?, r?): return l > r
                        case (_?, nil): return true
                        case (nil, _?): return false
                        case (nil, nil): break
                        }
                    }
                    if lhs.activityDays.count != rhs.activityDays.count {
                        return lhs.activityDays.count > rhs.activityDays.count
                    }
                    let titleOrder = lhs.fullTitle.localizedStandardCompare(rhs.fullTitle)
                    if titleOrder != .orderedSame { return titleOrder == .orderedAscending }
                    return lhs.memory.id < rhs.memory.id
                }
                let chips = rankedForChips.prefix(max(0, maxChipsPerCategory)).map { item in
                    CategoryCard.Chip(
                        id: item.memory.id,
                        label: item.chipLabel,
                        fullTitle: item.fullTitle,
                        excerpt: item.excerpt,
                        dateBadge: item.dateBadge
                    )
                }
                return CategoryCard(
                    id: bucket.rawSegment,
                    kind: bucket.kind,
                    rawFolderSegment: bucket.rawSegment,
                    totalCount: bucketItems.count,
                    chips: chips
                )
            }
        }

        return MemoryOverviewSnapshot(categories: categories)
    }

    // MARK: - Classification & Ordering Helpers

    public static func rootFolderSegment(for memory: ContextMemory) -> String? {
        if memory.kind == "memory" || memory.kind == "user" {
            return "core"
        }
        if let rawPath = memory.path?.trimmingCharacters(in: CharacterSet(charactersIn: "/")), !rawPath.isEmpty {
            let parts = rawPath.split(separator: "/").map(String.init)
            if parts.count <= 1 {
                return nil
            }
            return parts[0]
        }
        switch memory.kind {
        case "briefing", "note": return nil
        case "project": return "projects"
        case "journal": return "journal"
        case "person": return "people"
        case "topic": return "topics"
        default: return "core"
        }
    }

    public static func categoryKind(forRootSegment raw: String) -> CategoryCard.Kind {
        switch raw.lowercased() {
        case "projects", "project": return .projects
        case "people", "person": return .people
        case "life": return .life
        case "topics", "topic": return .topics
        case "journal", "journals": return .journal
        case "core": return .core
        default: return .custom
        }
    }

    private static func overviewCategoryRank(_ kind: CategoryCard.Kind) -> Int {
        switch kind {
        case .projects: return 0
        case .people: return 1
        case .life: return 2
        case .topics: return 3
        case .custom: return 4
        case .journal: return 5
        case .core: return 6
        }
    }

    // MARK: - Date & Activity Extraction

    private static let isoDateRegex = try? NSRegularExpression(
        pattern: #"(?<![0-9])(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![0-9])"#
    )
    private static let stampRegex = try? NSRegularExpression(
        pattern: #"^(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:[–—-]\d{1,2})?)\s*(?:录音\s*)?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?:\s+v\d+(?:[–—-]\d+)?)?\s*(?:[（(][^）)]*[）)])?\s*[：:]?\s*"#
    )
    private static let boldHeaderRegex = try? NSRegularExpression(
        pattern: #"^\*\*【?([^】*]+)】?\*\*\s*(?:[（(](\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:[–—-]\d{1,2})?)[）)])?\s*[：:]\s*"#
    )
    private static let sourceLinkRegex = try? NSRegularExpression(
        pattern: #"\[([^\]]+)\]\(momoagent://source/[^)]+\)"#
    )
    private static let markdownLinkRegex = try? NSRegularExpression(
        pattern: #"\[([^\]]+)\]\(https?://[^)]+\)"#
    )
    private static let wikiLinkRegex = try? NSRegularExpression(
        pattern: #"\[\[([^\]\n]+)\]\]"#
    )
    private static let notebookRefRegex = try? NSRegularExpression(
        pattern: #"`((?:[\p{L}\p{N}_.-]+/)+[\p{L}\p{N}_.-]+\.md)`"#,
        options: [.caseInsensitive]
    )
    private static let uuidRegex = try? NSRegularExpression(
        pattern: #"(?:录音\s*)?(?<!/)[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?:\s+v\d+(?:[–—-]\d+)?)?"#
    )
    private static let multiSpaceRegex = try? NSRegularExpression(pattern: #"\s{2,}"#)

    private static func extractActivityDays(
        for memory: ContextMemory,
        endDay: Date,
        calendar: Calendar
    ) -> Set<Date> {
        var days: Set<Date> = []

        for ev in memory.evidence {
            if let recordedAt = ev.recordedAt, recordedAt.isFinite {
                let day = calendar.startOfDay(for: Date(timeIntervalSince1970: recordedAt))
                if day <= endDay {
                    days.insert(day)
                }
            }
        }

        if let path = memory.path {
            for day in extractISODates(in: path, calendar: calendar) where day <= endDay {
                days.insert(day)
            }
        }

        for day in extractISODates(in: memory.text, calendar: calendar) where day <= endDay {
            days.insert(day)
        }

        return days
    }

    private static func primaryJournalDate(for memory: ContextMemory, calendar: Calendar) -> Date? {
        if let path = memory.path, let first = extractISODates(in: path, calendar: calendar).first {
            return first
        }
        let firstLine = memory.text
            .components(separatedBy: .newlines)
            .first(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }) ?? ""
        return extractISODates(in: firstLine, calendar: calendar).first
    }

    private static func extractISODates(in text: String, calendar: Calendar) -> [Date] {
        extractValidatedISODates(in: text, calendar: calendar).map(\.date)
    }

    private static func extractValidatedISODates(in text: String, calendar: Calendar) -> [(date: Date, iso: String)] {
        guard let regex = isoDateRegex, !text.isEmpty else { return [] }
        let ns = text as NSString
        let matches = regex.matches(in: text, range: NSRange(location: 0, length: ns.length))
        var results: [(date: Date, iso: String)] = []
        results.reserveCapacity(matches.count)
        for match in matches {
            guard match.numberOfRanges == 4,
                  let y = Int(ns.substring(with: match.range(at: 1))),
                  let m = Int(ns.substring(with: match.range(at: 2))),
                  let d = Int(ns.substring(with: match.range(at: 3))) else { continue }
            var comps = DateComponents()
            comps.year = y
            comps.month = m
            comps.day = d
            if let date = calendar.date(from: comps) {
                let verified = calendar.dateComponents([.year, .month, .day], from: date)
                if verified.year == y && verified.month == m && verified.day == d {
                    results.append((calendar.startOfDay(for: date), ns.substring(with: match.range)))
                }
            }
        }
        return results
    }

    private static func extractPastOrTodayISOStrings(
        in text: String,
        endDay: Date,
        calendar: Calendar
    ) -> [String] {
        extractValidatedISODates(in: text, calendar: calendar)
            .filter { $0.date <= endDay }
            .map(\.iso)
    }

    private static func parseFlexibleDate(_ raw: String, endDay: Date, calendar: Calendar) -> Date? {
        if let exact = extractISODates(in: raw, calendar: calendar).first {
            return exact <= endDay ? exact : nil
        }
        let parts = raw.split(separator: "/")
        guard parts.count >= 2,
              let month = Int(parts[0]), (1...12).contains(month),
              let day = Int(parts[1].prefix(while: { $0.isNumber })), (1...31).contains(day) else {
            return nil
        }
        let refYear = calendar.component(.year, from: endDay)
        for year in [refYear, refYear - 1] {
            var comps = DateComponents()
            comps.year = year
            comps.month = month
            comps.day = day
            if let candidate = calendar.date(from: comps) {
                let verified = calendar.dateComponents([.year, .month, .day], from: candidate)
                guard verified.year == year && verified.month == month && verified.day == day else { continue }
                let start = calendar.startOfDay(for: candidate)
                if start <= endDay {
                    return start
                }
            }
        }
        return nil
    }

    private static func extractLinkedPaths(from text: String) -> [String] {
        guard !text.isEmpty else { return [] }
        let ns = text as NSString
        let range = NSRange(location: 0, length: ns.length)
        var refs: [String] = []
        var seen: Set<String> = []

        if let wiki = wikiLinkRegex {
            for match in wiki.matches(in: text, range: range) where match.numberOfRanges > 1 {
                let inner = ns.substring(with: match.range(at: 1))
                let target = inner.components(separatedBy: "|").first?
                    .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                guard !target.isEmpty else { continue }
                let normalized = (!target.lowercased().hasSuffix(".md") && target.contains("/"))
                    ? "\(target).md"
                    : target
                if seen.insert(normalized.lowercased()).inserted {
                    refs.append(normalized)
                }
            }
        }
        if let codeRef = notebookRefRegex {
            for match in codeRef.matches(in: text, range: range) where match.numberOfRanges > 1 {
                let target = ns.substring(with: match.range(at: 1))
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                if !target.isEmpty, seen.insert(target.lowercased()).inserted {
                    refs.append(target)
                }
            }
        }
        return refs
    }

    // MARK: - Title, Chip Label & Excerpt Derivation

    private struct SummarizedMemory {
        let fullTitle: String
        let chipLabel: String
        let excerpt: String
        let dateBadge: String?
    }

    private static func summarize(
        memory: ContextMemory,
        categoryKind: CategoryCard.Kind?,
        endDay: Date,
        calendar: Calendar
    ) -> SummarizedMemory {
        let trimmed = memory.text.trimmingCharacters(in: .whitespacesAndNewlines)
        let isNotebook = ["briefing", "project", "journal", "person", "topic", "note"].contains(memory.kind)
            || (memory.path?.lowercased().hasSuffix(".md") == true)

        var dateBadge: String? = nil
        var working = trimmed

        if let regex = stampRegex,
           let m = regex.firstMatch(in: working, range: NSRange(working.startIndex..., in: working)),
           let fullRange = Range(m.range, in: working),
           let dRange = Range(m.range(at: 1), in: working) {
            let rem = String(working[fullRange.upperBound...]).trimmingCharacters(in: .whitespacesAndNewlines)
            if !rem.isEmpty {
                let candidate = String(working[dRange])
                if parseFlexibleDate(candidate, endDay: endDay, calendar: calendar) != nil {
                    dateBadge = candidate
                }
                working = rem
            }
        }

        let fullTitle: String
        let excerpt: String

        if isNotebook {
            var rawHeading: String? = nil
            var firstBullet: String? = nil
            var firstParagraph: String? = nil

            let lines = stripLeadingFrontmatter(working.components(separatedBy: .newlines))
            for rawLine in lines {
                let line = rawLine.trimmingCharacters(in: .whitespaces)
                guard !line.isEmpty,
                      !line.hasPrefix("```"),
                      !isMarkdownThematicBreak(line) else {
                    continue
                }
                if line.hasPrefix("# ") && rawHeading == nil {
                    rawHeading = String(line.dropFirst(2)).trimmingCharacters(in: .whitespaces)
                    continue
                }
                if line.hasPrefix("#") { continue }
                if line.hasPrefix("- 纹样：") || line.hasPrefix("- 纹样:") || line.hasPrefix("- 语境：") || line.hasPrefix("- 语境:") {
                    continue
                }
                if (line.hasPrefix("- ") || line.hasPrefix("* ")) && firstBullet == nil {
                    let cleaned = cleanText(String(line.dropFirst(2)))
                    if !cleaned.isEmpty { firstBullet = cleaned }
                } else if firstParagraph == nil {
                    let cleaned = cleanText(line)
                    if !cleaned.isEmpty { firstParagraph = cleaned }
                }
                if rawHeading != nil && firstBullet != nil {
                    break
                }
            }

            var resolved = rawHeading ?? humanizedPath(memory.path) ?? memory.id
            if dateBadge == nil,
               let headingISO = extractPastOrTodayISOStrings(in: resolved, endDay: endDay, calendar: calendar).first {
                dateBadge = headingISO
                let stripped = resolved
                    .replacingOccurrences(of: headingISO, with: "")
                    .trimmingCharacters(in: CharacterSet(charactersIn: " ·•-—–:："))
                if !stripped.isEmpty {
                    resolved = stripped
                }
            }
            if dateBadge == nil {
                let bodyISOs = extractPastOrTodayISOStrings(in: working, endDay: endDay, calendar: calendar)
                let pathISOs = memory.path.map {
                    extractPastOrTodayISOStrings(in: $0, endDay: endDay, calendar: calendar)
                } ?? []
                if let latestISO = (bodyISOs + pathISOs).max(), !latestISO.isEmpty {
                    dateBadge = latestISO
                }
            }
            fullTitle = cleanText(resolved)
            excerpt = firstBullet ?? firstParagraph ?? ""
        } else {
            if let regex = boldHeaderRegex,
               let m = regex.firstMatch(in: working, range: NSRange(working.startIndex..., in: working)),
               let fullRange = Range(m.range, in: working),
               let tRange = Range(m.range(at: 1), in: working) {
                fullTitle = cleanText(String(working[tRange]))
                if dateBadge == nil, let dRange = Range(m.range(at: 2), in: working) {
                    let candidate = String(working[dRange])
                    if parseFlexibleDate(candidate, endDay: endDay, calendar: calendar) != nil {
                        dateBadge = candidate
                    }
                }
                excerpt = cleanText(String(working[fullRange.upperBound...]))
            } else {
                let cleaned = cleanText(working)
                let clauses = cleaned
                    .components(separatedBy: CharacterSet(charactersIn: "；;\n。"))
                    .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                    .filter { !$0.isEmpty }
                if clauses.count >= 2 {
                    fullTitle = clauses[0]
                    excerpt = clauses[1]
                } else {
                    fullTitle = cleaned.isEmpty ? memory.id : cleaned
                    excerpt = ""
                }
            }
        }

        let chipLabel = conciseChipLabel(from: fullTitle, categoryKind: categoryKind)
        return SummarizedMemory(
            fullTitle: fullTitle,
            chipLabel: chipLabel,
            excerpt: excerpt,
            dateBadge: dateBadge
        )
    }

    public static func conciseChipLabel(
        from fullTitle: String,
        categoryKind: CategoryCard.Kind?
    ) -> String {
        var label = fullTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !label.isEmpty else { return fullTitle }

        for separator in [" · ", "｜", " | ", " — ", " - ", "：", ": "] {
            if let range = label.range(of: separator) {
                let head = String(label[..<range.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
                if head.count >= 2 {
                    label = head
                    break
                }
            }
        }

        for open in ["（", "("] {
            if let range = label.range(of: open) {
                let base = String(label[..<range.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
                let isMeaningfulPrefix = categoryKind == .people
                    ? base.count >= 2
                    : visualWidth(of: base) >= 4
                if isMeaningfulPrefix {
                    label = base
                    break
                }
            }
        }

        let maxVisualWidth = 22
        guard visualWidth(of: label) > maxVisualWidth else {
            return label
        }

        let budget = maxVisualWidth - 1
        var usedWidth = 0
        var keptChars: [Character] = []
        var firstDropped: Character?

        for ch in label {
            let w = characterVisualWidth(ch)
            if usedWidth + w > budget {
                firstDropped = ch
                break
            }
            keptChars.append(ch)
            usedWidth += w
        }

        // Avoid slicing an English/ASCII word mid-word when a clean word boundary keeps enough context.
        if let lastKept = keptChars.last,
           let nextDropped = firstDropped,
           isASCIIWordCharacter(lastKept),
           isASCIIWordCharacter(nextDropped),
           let lastSpaceIndex = keptChars.lastIndex(where: { $0.isWhitespace }) {
            let candidatePrefix = Array(keptChars[..<lastSpaceIndex])
            let candidateString = String(candidatePrefix).trimmingCharacters(in: .whitespacesAndNewlines)
            if visualWidth(of: candidateString) >= maxVisualWidth / 2 {
                keptChars = Array(candidateString)
            }
        }

        let trailingTrim = CharacterSet.whitespacesAndNewlines
            .union(CharacterSet(charactersIn: "-–—·•,，、/:："))
        let prefix = String(keptChars).trimmingCharacters(in: trailingTrim)
        return (prefix.isEmpty ? String(keptChars) : prefix) + "…"
    }

    private static func visualWidth(of text: String) -> Int {
        text.reduce(0) { $0 + characterVisualWidth($1) }
    }

    private static func characterVisualWidth(_ character: Character) -> Int {
        for scalar in character.unicodeScalars {
            let v = scalar.value
            if (0x1100...0x115F).contains(v)
                || (0x2E80...0x303E).contains(v)
                || (0x3040...0x33FF).contains(v)
                || (0x3400...0x4DBF).contains(v)
                || (0x4E00...0x9FFF).contains(v)
                || (0xA000...0xA4CF).contains(v)
                || (0xAC00...0xD7A3).contains(v)
                || (0xF900...0xFAFF).contains(v)
                || (0xFE10...0xFE6F).contains(v)
                || (0xFF00...0xFF60).contains(v)
                || (0xFFE0...0xFFE6).contains(v)
                || v >= 0x1F300 {
                return 2
            }
        }
        return 1
    }

    private static func isASCIIWordCharacter(_ character: Character) -> Bool {
        guard let scalar = character.unicodeScalars.first, character.unicodeScalars.count == 1 else {
            return false
        }
        return CharacterSet.alphanumerics.contains(scalar) && scalar.isASCII
    }

    private static func stripLeadingFrontmatter(_ lines: [String]) -> ArraySlice<String> {
        guard let firstNonEmpty = lines.firstIndex(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }),
              lines[firstNonEmpty].trimmingCharacters(in: .whitespaces) == "---" else {
            return lines[...]
        }
        var index = lines.index(after: firstNonEmpty)
        while index < lines.endIndex {
            let trimmed = lines[index].trimmingCharacters(in: .whitespaces)
            if trimmed == "---" || trimmed == "..." {
                return lines[lines.index(after: index)...]
            }
            if trimmed.hasPrefix("# ") {
                // Not valid YAML frontmatter — fall back to treating the leading --- as a thematic break.
                return lines[...]
            }
            index = lines.index(after: index)
        }
        return lines[...]
    }

    private static func isMarkdownThematicBreak(_ line: String) -> Bool {
        let stripped = line.filter { $0 != " " && $0 != "\t" }
        guard stripped.count >= 3, let marker = stripped.first,
              marker == "-" || marker == "*" || marker == "_" else {
            return false
        }
        return stripped.allSatisfy { $0 == marker }
    }

    private static func humanizedPath(_ rawPath: String?) -> String? {
        guard let rawPath, !rawPath.isEmpty else { return nil }
        let base = (rawPath as NSString).lastPathComponent
        let stem = base.lowercased().hasSuffix(".md") ? String(base.dropLast(3)) : base
        let cleaned = stem.replacingOccurrences(of: "-", with: " ").replacingOccurrences(of: "_", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return cleaned.isEmpty ? nil : cleaned
    }

    private static func cleanText(_ raw: String) -> String {
        var s = raw
        if let regex = sourceLinkRegex {
            s = regex.stringByReplacingMatches(in: s, range: NSRange(s.startIndex..., in: s), withTemplate: "")
        }
        if let regex = markdownLinkRegex {
            s = regex.stringByReplacingMatches(in: s, range: NSRange(s.startIndex..., in: s), withTemplate: "$1")
        }
        if let regex = wikiLinkRegex {
            let ns = s as NSString
            let matches = regex.matches(in: s, range: NSRange(location: 0, length: ns.length))
            for match in matches.reversed() where match.numberOfRanges > 1 {
                let inner = ns.substring(with: match.range(at: 1))
                let display = inner
                    .components(separatedBy: "|").last?
                    .components(separatedBy: "/").last?
                    .replacingOccurrences(of: ".md", with: "") ?? inner
                if let range = Range(match.range, in: s) {
                    s.replaceSubrange(range, with: display)
                }
            }
        }
        if let regex = uuidRegex {
            s = regex.stringByReplacingMatches(in: s, range: NSRange(s.startIndex..., in: s), withTemplate: "")
        }
        s = s.replacingOccurrences(of: "**", with: "")
            .replacingOccurrences(of: "`", with: "")
        if let regex = multiSpaceRegex {
            s = regex.stringByReplacingMatches(in: s, range: NSRange(s.startIndex..., in: s), withTemplate: " ")
        }
        return s.trimmingCharacters(in: CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: "·•")))
    }
}

/// Pure, Foundation-only sRGB color token with optional alpha so category palettes
/// can be verified deterministically in unit tests without importing SwiftUI.
public struct MemorySRGBColorToken: Equatable, Sendable {
    public let hex: UInt32
    public let opacity: Double

    public init(hex: UInt32, opacity: Double = 1.0) {
        self.hex = hex
        self.opacity = opacity
    }

    public var red: Double { Double((hex >> 16) & 0xFF) / 255.0 }
    public var green: Double { Double((hex >> 8) & 0xFF) / 255.0 }
    public var blue: Double { Double(hex & 0xFF) / 255.0 }

    /// Relative luminance (ITU-R BT.709 / WCAG 2.1) of the base RGB color in [0, 1].
    public var relativeLuminance: Double {
        func linearize(_ channel: Double) -> Double {
            channel <= 0.03928 ? (channel / 12.92) : pow((channel + 0.055) / 1.055, 2.4)
        }
        return 0.2126 * linearize(red) + 0.7152 * linearize(green) + 0.0722 * linearize(blue)
    }

    /// HSV saturation in [0, 1] of the base RGB color.
    public var hsvSaturation: Double {
        let maxChannel = max(red, max(green, blue))
        let minChannel = min(red, min(green, blue))
        guard maxChannel > 0 else { return 0 }
        return (maxChannel - minChannel) / maxChannel
    }

    /// WCAG contrast ratio between two opaque base RGB tokens.
    public func contrastRatio(against other: MemorySRGBColorToken) -> Double {
        let l1 = max(relativeLuminance, other.relativeLuminance)
        let l2 = min(relativeLuminance, other.relativeLuminance)
        return (l1 + 0.05) / (l2 + 0.05)
    }
}

/// Restrained "ink-on-tinted-xuan-paper" semantic palette for Memory overview category cards.
///
/// Each primary category carries a subtle, mineral-pigment wash (low saturation in light mode,
/// deep muted charcoal wash in dark mode) while leaving headline counts in pure ink so the
/// overview reads with natural differentiation and editorial calm.
public struct MemoryCategoryVisualTone: Equatable, Sendable {
    public struct ModeTokens: Equatable, Sendable {
        public let surface: MemorySRGBColorToken
        public let border: MemorySRGBColorToken
        public let accentInk: MemorySRGBColorToken
        public let labelInk: MemorySRGBColorToken
        public let indicatorDot: MemorySRGBColorToken
        public let chipFill: MemorySRGBColorToken
        public let chipSelectedFill: MemorySRGBColorToken
        public let chipSelectedBorder: MemorySRGBColorToken
        public let chipSelectedInk: MemorySRGBColorToken

        public init(
            surface: MemorySRGBColorToken,
            border: MemorySRGBColorToken,
            accentInk: MemorySRGBColorToken,
            labelInk: MemorySRGBColorToken,
            indicatorDot: MemorySRGBColorToken,
            chipFill: MemorySRGBColorToken,
            chipSelectedFill: MemorySRGBColorToken,
            chipSelectedBorder: MemorySRGBColorToken,
            chipSelectedInk: MemorySRGBColorToken
        ) {
            self.surface = surface
            self.border = border
            self.accentInk = accentInk
            self.labelInk = labelInk
            self.indicatorDot = indicatorDot
            self.chipFill = chipFill
            self.chipSelectedFill = chipSelectedFill
            self.chipSelectedBorder = chipSelectedBorder
            self.chipSelectedInk = chipSelectedInk
        }
    }

    public let kind: MemoryOverviewSnapshot.CategoryCard.Kind
    public let light: ModeTokens
    public let dark: ModeTokens

    public init(
        kind: MemoryOverviewSnapshot.CategoryCard.Kind,
        light: ModeTokens,
        dark: ModeTokens
    ) {
        self.kind = kind
        self.light = light
        self.dark = dark
    }

    public func tokens(dark isDark: Bool) -> ModeTokens {
        isDark ? dark : light
    }

    public static func tone(for kind: MemoryOverviewSnapshot.CategoryCard.Kind) -> MemoryCategoryVisualTone {
        switch kind {
        case .projects:
            // MoMo signature sticker slate blue (#566D82 family)
            return MemoryCategoryVisualTone(
                kind: .projects,
                light: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0xF3F7FC),
                    border: MemorySRGBColorToken(hex: 0x566D82, opacity: 0.14),
                    accentInk: MemorySRGBColorToken(hex: 0x566D82),
                    labelInk: MemorySRGBColorToken(hex: 0x4B6073),
                    indicatorDot: MemorySRGBColorToken(hex: 0x566D82, opacity: 0.48),
                    chipFill: MemorySRGBColorToken(hex: 0xE7EFF7),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x566D82, opacity: 0.14),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x566D82, opacity: 0.34),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0x425669)
                ),
                dark: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0x181D24),
                    border: MemorySRGBColorToken(hex: 0x8FA7BE, opacity: 0.18),
                    accentInk: MemorySRGBColorToken(hex: 0x8FA7BE),
                    labelInk: MemorySRGBColorToken(hex: 0x9CB2C7),
                    indicatorDot: MemorySRGBColorToken(hex: 0x8FA7BE, opacity: 0.56),
                    chipFill: MemorySRGBColorToken(hex: 0x222B35),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x8FA7BE, opacity: 0.20),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x8FA7BE, opacity: 0.42),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0xACC2D6)
                )
            )

        case .people:
            // Warm terracotta / soft apricot xuan paper
            return MemoryCategoryVisualTone(
                kind: .people,
                light: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0xFDF6F1),
                    border: MemorySRGBColorToken(hex: 0x965E4D, opacity: 0.14),
                    accentInk: MemorySRGBColorToken(hex: 0x965E4D),
                    labelInk: MemorySRGBColorToken(hex: 0x7F5143),
                    indicatorDot: MemorySRGBColorToken(hex: 0x965E4D, opacity: 0.48),
                    chipFill: MemorySRGBColorToken(hex: 0xF5E9E0),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x965E4D, opacity: 0.13),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x965E4D, opacity: 0.34),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0x78493B)
                ),
                dark: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0x221B18),
                    border: MemorySRGBColorToken(hex: 0xCFA08E, opacity: 0.18),
                    accentInk: MemorySRGBColorToken(hex: 0xCFA08E),
                    labelInk: MemorySRGBColorToken(hex: 0xD4ABA0),
                    indicatorDot: MemorySRGBColorToken(hex: 0xCFA08E, opacity: 0.56),
                    chipFill: MemorySRGBColorToken(hex: 0x2E241F),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0xCFA08E, opacity: 0.20),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0xCFA08E, opacity: 0.42),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0xE2BAAB)
                )
            )

        case .life:
            // Warm oat-moss / pale botanical linen
            return MemoryCategoryVisualTone(
                kind: .life,
                light: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0xF7F9F0),
                    border: MemorySRGBColorToken(hex: 0x62734E, opacity: 0.14),
                    accentInk: MemorySRGBColorToken(hex: 0x62734E),
                    labelInk: MemorySRGBColorToken(hex: 0x526142),
                    indicatorDot: MemorySRGBColorToken(hex: 0x62734E, opacity: 0.48),
                    chipFill: MemorySRGBColorToken(hex: 0xECF1E2),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x62734E, opacity: 0.14),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x62734E, opacity: 0.34),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0x465537)
                ),
                dark: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0x1A2018),
                    border: MemorySRGBColorToken(hex: 0x9CB388, opacity: 0.18),
                    accentInk: MemorySRGBColorToken(hex: 0x9CB388),
                    labelInk: MemorySRGBColorToken(hex: 0xA8BD96),
                    indicatorDot: MemorySRGBColorToken(hex: 0x9CB388, opacity: 0.56),
                    chipFill: MemorySRGBColorToken(hex: 0x252D22),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x9CB388, opacity: 0.20),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x9CB388, opacity: 0.42),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0xB8CCA7)
                )
            )

        case .topics:
            // Misty celadon / sage-slate stone
            return MemoryCategoryVisualTone(
                kind: .topics,
                light: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0xF1F8F7),
                    border: MemorySRGBColorToken(hex: 0x4C706D, opacity: 0.14),
                    accentInk: MemorySRGBColorToken(hex: 0x4C706D),
                    labelInk: MemorySRGBColorToken(hex: 0x42615F),
                    indicatorDot: MemorySRGBColorToken(hex: 0x4C706D, opacity: 0.48),
                    chipFill: MemorySRGBColorToken(hex: 0xE5F0EE),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x4C706D, opacity: 0.14),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x4C706D, opacity: 0.34),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0x385754)
                ),
                dark: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0x161F1F),
                    border: MemorySRGBColorToken(hex: 0x89B0AD, opacity: 0.18),
                    accentInk: MemorySRGBColorToken(hex: 0x89B0AD),
                    labelInk: MemorySRGBColorToken(hex: 0x97BBB8),
                    indicatorDot: MemorySRGBColorToken(hex: 0x89B0AD, opacity: 0.56),
                    chipFill: MemorySRGBColorToken(hex: 0x202C2C),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x89B0AD, opacity: 0.20),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x89B0AD, opacity: 0.42),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0xA8CAC7)
                )
            )

        case .journal:
            // Warm sepia-parchment fallback
            return MemoryCategoryVisualTone(
                kind: .journal,
                light: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0xFAF8F3),
                    border: MemorySRGBColorToken(hex: 0x7A6D5B, opacity: 0.14),
                    accentInk: MemorySRGBColorToken(hex: 0x7A6D5B),
                    labelInk: MemorySRGBColorToken(hex: 0x695E4F),
                    indicatorDot: MemorySRGBColorToken(hex: 0x7A6D5B, opacity: 0.46),
                    chipFill: MemorySRGBColorToken(hex: 0xF1EDE3),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x7A6D5B, opacity: 0.14),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x7A6D5B, opacity: 0.34),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0x5C5244)
                ),
                dark: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0x1E1C19),
                    border: MemorySRGBColorToken(hex: 0xB8AA97, opacity: 0.18),
                    accentInk: MemorySRGBColorToken(hex: 0xB8AA97),
                    labelInk: MemorySRGBColorToken(hex: 0xC2B6A6),
                    indicatorDot: MemorySRGBColorToken(hex: 0xB8AA97, opacity: 0.54),
                    chipFill: MemorySRGBColorToken(hex: 0x292622),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0xB8AA97, opacity: 0.20),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0xB8AA97, opacity: 0.40),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0xD2C6B7)
                )
            )

        case .core:
            // Quiet ink-stone neutral fallback
            return MemoryCategoryVisualTone(
                kind: .core,
                light: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0xF7F7F8),
                    border: MemorySRGBColorToken(hex: 0x5F646D, opacity: 0.14),
                    accentInk: MemorySRGBColorToken(hex: 0x5F646D),
                    labelInk: MemorySRGBColorToken(hex: 0x525760),
                    indicatorDot: MemorySRGBColorToken(hex: 0x5F646D, opacity: 0.45),
                    chipFill: MemorySRGBColorToken(hex: 0xECECEE),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x5F646D, opacity: 0.13),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x5F646D, opacity: 0.32),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0x464B54)
                ),
                dark: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0x1B1C1E),
                    border: MemorySRGBColorToken(hex: 0xA0A6B0, opacity: 0.18),
                    accentInk: MemorySRGBColorToken(hex: 0xA0A6B0),
                    labelInk: MemorySRGBColorToken(hex: 0xACB2BC),
                    indicatorDot: MemorySRGBColorToken(hex: 0xA0A6B0, opacity: 0.52),
                    chipFill: MemorySRGBColorToken(hex: 0x25272A),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0xA0A6B0, opacity: 0.20),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0xA0A6B0, opacity: 0.40),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0xBCC2CC)
                )
            )

        case .custom:
            // Neutral warm paper fallback
            return MemoryCategoryVisualTone(
                kind: .custom,
                light: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0xF9F8F6),
                    border: MemorySRGBColorToken(hex: 0x6A6760, opacity: 0.14),
                    accentInk: MemorySRGBColorToken(hex: 0x6A6760),
                    labelInk: MemorySRGBColorToken(hex: 0x5B5852),
                    indicatorDot: MemorySRGBColorToken(hex: 0x6A6760, opacity: 0.45),
                    chipFill: MemorySRGBColorToken(hex: 0xF0EEEA),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0x6A6760, opacity: 0.13),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0x6A6760, opacity: 0.32),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0x4E4B46)
                ),
                dark: ModeTokens(
                    surface: MemorySRGBColorToken(hex: 0x1C1C1B),
                    border: MemorySRGBColorToken(hex: 0xA9A59D, opacity: 0.18),
                    accentInk: MemorySRGBColorToken(hex: 0xA9A59D),
                    labelInk: MemorySRGBColorToken(hex: 0xB5B1AA),
                    indicatorDot: MemorySRGBColorToken(hex: 0xA9A59D, opacity: 0.52),
                    chipFill: MemorySRGBColorToken(hex: 0x262624),
                    chipSelectedFill: MemorySRGBColorToken(hex: 0xA9A59D, opacity: 0.20),
                    chipSelectedBorder: MemorySRGBColorToken(hex: 0xA9A59D, opacity: 0.40),
                    chipSelectedInk: MemorySRGBColorToken(hex: 0xC5C1BA)
                )
            )
        }
    }
}
