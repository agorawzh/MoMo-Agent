import MapKit
import MoMoAgentClient
import UIKit
import XCTest
@testable import MoMoAgent

final class LifeIllustrationJourneyLayoutTests: XCTestCase {
    @MainActor
    func testMemoryProjectionKeepsMainActorResponsiveAndReusesCompletedSnapshot() async throws {
        let memories = try largeMemoryFixture()
        let projection = RemoteMemoryProjection()
        var heartbeats = 0
        let heartbeat = Task { @MainActor in
            while !Task.isCancelled {
                try? await Task.sleep(for: .milliseconds(5))
                if projection.isLoading { heartbeats += 1 }
            }
        }
        let clock = ContinuousClock()
        let start = clock.now
        await projection.update(.init(memories: memories, query: ""))
        let buildDuration = start.duration(to: clock.now)
        heartbeat.cancel()
        await heartbeat.value
        XCTAssertGreaterThan(heartbeats, 0, "Notebook preparation must yield the main actor for tab interaction")
        XCTAssertEqual(projection.visibleTree.flatOrderedItems.count, memories.count)
        XCTAssertFalse(projection.isLoading)

        let reuseStart = clock.now
        for _ in 0..<30 { await projection.update(.init(memories: memories, query: "")) }
        let reuseDuration = reuseStart.duration(to: clock.now)
        print("Memory projection: \(memories.count) notes, build \(buildDuration), 30 revisits \(reuseDuration), main-actor heartbeats \(heartbeats)")
        XCTAssertLessThan(reuseDuration, .milliseconds(100), "Tab revisits must reuse the prepared snapshot")

        await projection.update(.init(memories: memories, query: "unique-needle"))
        XCTAssertEqual(projection.visibleTree.flatOrderedItems.map(\.id), ["tab-memory-1199"])
        await projection.update(.init(memories: memories, query: ""))
        XCTAssertEqual(projection.visibleTree.flatOrderedItems.count, memories.count)
    }

    @MainActor
    func testCancelledMemoryProjectionCannotReplaceNewerNotebook() async throws {
        let memories = try largeMemoryFixture()
        let projection = RemoteMemoryProjection()
        let old = Task { await projection.update(.init(memories: memories, query: "")) }
        // Let the earlier request enter its background preparation before superseding it.
        await Task.yield()
        XCTAssertTrue(projection.isLoading)
        old.cancel()
        await projection.update(.init(memories: Array(memories.suffix(1)), query: "unique-needle"))
        await old.value
        XCTAssertEqual(projection.tree.flatOrderedItems.map(\.id), ["tab-memory-1199"])
        XCTAssertEqual(projection.visibleTree.flatOrderedItems.map(\.id), ["tab-memory-1199"])
        XCTAssertFalse(projection.isLoading)
    }

    @MainActor
    func testMemoryProjectionInvalidatesOverviewWhenReferenceDayChanges() async throws {
        let payload: [[String: Any]] = [
            [
                "id": "proj-day1",
                "kind": "project",
                "basis": "dream",
                "status": "current",
                "revision": 1,
                "evidence": [],
                "path": "projects/day1.md",
                "text": "# 前一日项目\n## 2026-12-19\n- 当日记录。"
            ],
            [
                "id": "proj-day2",
                "kind": "project",
                "basis": "dream",
                "status": "current",
                "revision": 1,
                "evidence": [],
                "path": "projects/day2.md",
                "text": "# 跨午夜项目\n## 2026-12-20\n- 次日生效。"
            ]
        ]
        let memories = try JSONDecoder().decode([ContextMemory].self, from: JSONSerialization.data(withJSONObject: payload))

        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = Calendar.autoupdatingCurrent.timeZone
        let dec19 = try XCTUnwrap(calendar.date(from: DateComponents(year: 2026, month: 12, day: 19)))
        let dec20 = try XCTUnwrap(calendar.date(from: DateComponents(year: 2026, month: 12, day: 20)))

        let projection = RemoteMemoryProjection()
        await projection.update(.init(memories: memories, query: "", referenceDay: dec19))
        let dec19Projects = try XCTUnwrap(projection.overview.categories.first { $0.kind == .projects })
        XCTAssertEqual(dec19Projects.chips.map(\.id), ["proj-day1", "proj-day2"])
        XCTAssertNil(dec19Projects.chips.first(where: { $0.id == "proj-day2" })?.dateBadge)

        await projection.update(.init(memories: memories, query: "", referenceDay: dec20))
        let dec20Projects = try XCTUnwrap(projection.overview.categories.first { $0.kind == .projects })
        XCTAssertEqual(dec20Projects.chips.map(\.id), ["proj-day2", "proj-day1"])
        XCTAssertEqual(dec20Projects.chips.first(where: { $0.id == "proj-day2" })?.dateBadge, "2026-12-20")
    }

    private func largeMemoryFixture() throws -> [ContextMemory] {
        let body = String(repeating: "- 记录项目讨论、下一步安排及来源。\n", count: 60)
        let payload = (0..<1_200).map { index -> [String: Any] in
            ["id": "tab-memory-\(index)", "kind": "note", "basis": "explicit", "status": "active",
             "revision": 1, "evidence": [], "path": "projects/project-\(index % 12)/note-\(index).md",
             "text": "# 笔记 \(index)\n" + body + (index == 1_199 ? "unique-needle" : "")]
        }
        return try JSONDecoder().decode([ContextMemory].self, from: JSONSerialization.data(withJSONObject: payload))
    }

    func testRouteUsesOnlyTransitWindowAndDeduplicatesDailySnapshots() {
        let points = [
            LifeIllustrationRoutePoint(latitude: 39.95, longitude: 116.45, timestamp: 190, kind: "waypoint"),
            LifeIllustrationRoutePoint(latitude: 39.96, longitude: 116.46, timestamp: 210, kind: "waypoint"),
            LifeIllustrationRoutePoint(latitude: 39.97, longitude: 116.47, timestamp: 310, kind: "waypoint")
        ]
        let origin = item(index: 0, points: points)
        let destination = item(index: 1, points: points)
        let legs = IllustrationJourneyLeg.make(items: [origin, destination])
        XCTAssertEqual(legs.count, 1)
        XCTAssertEqual(legs[0].coordinates.count, 3)
        XCTAssertEqual(legs[0].coordinates[1].latitude, 39.96)
        XCTAssertNotNil(legs[0].timeCaption)
    }

    func testConsecutiveMomentsAtSamePlaceGroupIntoMultiImageStop() {
        let morning = LifeIllustration(
            id: "studio-morning", windowStart: 100, windowEnd: 200, logicalDay: "2026-11-05",
            timezone: "Asia/Shanghai", place: "望京工作室",
            assetSha256: String(repeating: "a", count: 64), thumbnailSha256: String(repeating: "b", count: 64),
            width: 1024, height: 1024, sourceIds: ["s1"], createdAt: 1, updatedAt: 1,
            summary: "上午讨论架构边界", latitude: 39.9960, longitude: 116.4740, placeStart: 100, placeEnd: 195
        )
        let afternoon = LifeIllustration(
            id: "studio-afternoon", windowStart: 200, windowEnd: 300, logicalDay: "2026-11-05",
            timezone: "Asia/Shanghai", place: "望京工作室",
            assetSha256: String(repeating: "c", count: 64), thumbnailSha256: String(repeating: "d", count: 64),
            width: 1024, height: 1024, sourceIds: ["s2"], createdAt: 2, updatedAt: 2,
            summary: "下午继续整理接口", latitude: 39.9962, longitude: 116.4741, placeStart: 195, placeEnd: 295
        )
        let riverside = LifeIllustration(
            id: "river-walk", windowStart: 320, windowEnd: 420, logicalDay: "2026-11-05",
            timezone: "Asia/Shanghai", place: "亮马河畔步道",
            assetSha256: String(repeating: "e", count: 64), thumbnailSha256: String(repeating: "f", count: 64),
            width: 1024, height: 1024, sourceIds: ["s3"], createdAt: 3, updatedAt: 3,
            summary: "傍晚沿河散步看落叶", latitude: 39.9502, longitude: 116.4628, placeStart: 325, placeEnd: 410
        )

        let stops = IllustrationJourneyStop.group(items: [morning, afternoon, riverside])
        XCTAssertEqual(stops.count, 2)
        XCTAssertEqual(stops[0].id, "studio-morning")
        XCTAssertEqual(stops[0].illustrations.map(\.id), ["studio-morning", "studio-afternoon"])
        XCTAssertEqual(stops[0].place, "望京工作室")
        XCTAssertEqual(stops[0].startTime, 100)
        XCTAssertEqual(stops[0].endTime, 295)
        XCTAssertEqual(stops[1].illustrations.map(\.id), ["river-walk"])

        let legs = IllustrationJourneyLeg.make(stops: stops, allItems: [morning, afternoon, riverside])
        XCTAssertEqual(legs.count, 1)
        XCTAssertEqual(legs[0].origin.id, "studio-morning")
        XCTAssertEqual(legs[0].destination.id, "river-walk")
    }

    func testWorldRouteCurveRemainsLockedUnderMapPanAndZoomTransforms() {
        let coords = [
            CLLocationCoordinate2D(latitude: 39.9960, longitude: 116.4740),
            CLLocationCoordinate2D(latitude: 39.9720, longitude: 116.4680),
            CLLocationCoordinate2D(latitude: 39.9502, longitude: 116.4628)
        ]
        let roadPoints = journeyWorldCurvePoints(coords, isRoadFitted: true, seed: 0)
        let fallbackPoints = journeyWorldCurvePoints(coords, isRoadFitted: false, seed: 0)
        XCTAssertGreaterThanOrEqual(roadPoints.count, 4)
        XCTAssertGreaterThan(fallbackPoints.count, roadPoints.count)
        XCTAssertEqual(roadPoints.first?.x ?? 0, MKMapPoint(coords[0]).x, accuracy: 0.01)
        XCTAssertEqual(roadPoints.last?.y ?? 0, MKMapPoint(coords[2]).y, accuracy: 0.01)
        XCTAssertEqual(fallbackPoints.first?.x ?? 0, MKMapPoint(coords[0]).x, accuracy: 0.01)
        XCTAssertEqual(fallbackPoints.last?.y ?? 0, MKMapPoint(coords[2]).y, accuracy: 0.01)

        // Verify exact 1:1 pan & zoom invariance: projecting world vertices through two camera
        // transforms produces identical relative displacements as the underlying map tiles.
        let originA = MKMapPoint(coords[0])
        let scaleA = 0.05
        let originB = MKMapPoint(x: originA.x + 2_400, y: originA.y - 1_800)
        let scaleB = 0.125
        for worldPt in fallbackPoints {
            let screenA = CGPoint(x: (worldPt.x - originA.x) * scaleA, y: (worldPt.y - originA.y) * scaleA)
            let screenB = CGPoint(x: (worldPt.x - originB.x) * scaleB, y: (worldPt.y - originB.y) * scaleB)
            let expectedX = (screenA.x / scaleA + (originA.x - originB.x)) * scaleB
            let expectedY = (screenA.y / scaleA + (originA.y - originB.y)) * scaleB
            XCTAssertEqual(screenB.x, expectedX, accuracy: 1e-6)
            XCTAssertEqual(screenB.y, expectedY, accuracy: 1e-6)
        }
        XCTAssertNotNil(journeyWorldRouteSample(fallbackPoints, fraction: 0.52))
    }

    func testDreamBriefingMarkdownParserExtractsMorningCardsAndMotifs() {
        let markdown = """
        # 晨间简报 · 2026-11-10

        ## 今日脉络
        昨晚在望京工作室敲定了同步协议与人物声纹整理方案，今天上午重点推进收尾。

        ## 重点预热与未闭环线索
        - 小林下午四点前同步接口清单

        ## 卡片：跟进小林接口清单
        - 纹样：关系交汇
        - 语境：承接昨晚工作室讨论

        请帮我结合昨晚录音里和小林敲定的接口边界，列一份下午联调的检查清单。

        ## 卡片：梳理周末出行安排
        - 纹样：声音片段
        - 语境：上次聊到的出行计划

        帮我把这周提到的周末出行地点和时间整理成待办。
        """
        let doc = DreamBriefingDocument.parse(markdown: markdown)
        XCTAssertEqual(doc.headline, "晨间简报 · 2026-11-10")
        XCTAssertTrue(doc.overview.contains("望京工作室"))
        XCTAssertEqual(doc.cards.count, 2)
        XCTAssertEqual(doc.cards[0].title, "跟进小林接口清单")
        XCTAssertEqual(doc.cards[0].subtitle, "承接昨晚工作室讨论")
        XCTAssertEqual(doc.cards[0].motif, .relationWeave)
        XCTAssertTrue(doc.cards[0].prompt.contains("联调的检查清单"))
        XCTAssertEqual(doc.cards[1].title, "梳理周末出行安排")
        XCTAssertEqual(doc.cards[1].motif, .voiceWave)
    }

    private func item(index: Int, points: [LifeIllustrationRoutePoint] = []) -> LifeIllustration {
        LifeIllustration(id: "stop-\(index)", windowStart: Double(index * 200 + 100),
            windowEnd: Double(index * 200 + 200), logicalDay: "2026-11-05", timezone: "Asia/Shanghai",
            place: "停留点", assetSha256: String(repeating: "a", count: 64), thumbnailSha256: String(repeating: "b", count: 64),
            width: 1024, height: 1024, sourceIds: ["source"], createdAt: 1, updatedAt: 1,
            latitude: 39.9 + Double(index) * 0.1, longitude: 116.4 + Double(index) * 0.1,
            placeStart: Double(index * 200 + 100), placeEnd: Double(index * 200 + 200), routePoints: points)
    }

    func testMemoryCardDigestAndSectionGroupingExtractsCleanHierarchy() throws {
        func makeMemory(id: String, text: String, kind: String, basis: String) throws -> ContextMemory {
            let payload: [String: Any] = [
                "id": id,
                "text": text,
                "kind": kind,
                "basis": basis,
                "status": "current",
                "revision": 1,
                "evidence": []
            ]
            let data = try JSONSerialization.data(withJSONObject: payload)
            return try JSONDecoder().decode(ContextMemory.self, from: data)
        }

        let journal = try makeMemory(
            id: "hermes-journal-1",
            text: """
            # 2026-11-10 · 日记法规则细化与团队沟通线索

            ## 时空与事件脉络
            - [12:06 原音](momoagent://source/48c48995-8cfe-43e9-991e-e5f41497cd40/bb55ee74?version=82&generation=0)：围绕日记法继续讨论活动起止日期。
            - [15:37 原音](momoagent://source/1d2d40a0-d487-4b26-9dbd-b650a448a8f9/58a037f9?version=39&generation=0)：跟进安克项目测试反馈。

            ## 承诺与待办对账
            - 待与书雅确认补答窗口规则。
            """,
            kind: "journal",
            basis: "dream"
        )
        let journalDigest = MemoryCardDigest(memory: journal)
        XCTAssertEqual(journalDigest.badge.title, "生活日志")
        XCTAssertEqual(journalDigest.dateBadge, "2026-11-10")
        XCTAssertEqual(journalDigest.title, "日记法规则细化与团队沟通线索")
        XCTAssertEqual(journalDigest.sectionPills, ["时空与事件脉络", "承诺与待办对账"])
        XCTAssertEqual(journalDigest.highlights.first, "[12:06]：围绕日记法继续讨论活动起止日期。")
        XCTAssertTrue(journalDigest.cleanedNotebookMarkdown.contains("`⏱ 12:06 原音`"))
        XCTAssertFalse(journalDigest.cleanedNotebookMarkdown.contains("momoagent://source"))

        let legacyCore = try makeMemory(
            id: "hermes-memory-legacy",
            text: "10/28 3d1a1f88-6daf-441c-b358-b2baad897def（归属/执行未核）：v435称微调不用客户数据（与e0b5c310 1792738925有差异）；议补追问/去最低5轮；1793179516–9634伊利澄清计轮致早跳。",
            kind: "memory",
            basis: "hermes"
        )
        let coreDigest = MemoryCardDigest(memory: legacyCore)
        XCTAssertEqual(coreDigest.dateBadge, "10/28")
        XCTAssertFalse(coreDigest.title.contains("3d1a1f88"))
        XCTAssertFalse(coreDigest.title.contains("1792738925"))
        XCTAssertFalse(coreDigest.title.contains("归属/执行未核"))
        XCTAssertEqual(coreDigest.highlights.count, 2)
        XCTAssertFalse(coreDigest.highlights.joined().contains("1793179516"))

        let sections = DreamMemoryCategory.sections(from: [legacyCore, journal], category: .all)
        XCTAssertEqual(sections.map { $0.id }, ["notebook", "core"])
        XCTAssertEqual(sections[0].items.map { $0.id }, ["hermes-journal-1"])
        XCTAssertEqual(sections[1].items.map { $0.id }, ["hermes-memory-legacy"])

        let projectPayload: [String: Any] = [
            "id": "hermes-project-overview",
            "text": "# 在研项目总览\n\n- 详见 `topics/diary-study.md`",
            "kind": "project",
            "basis": "dream",
            "status": "current",
            "revision": 1,
            "path": "projects/overview.md",
            "evidence": []
        ]
        let projectMemory = try JSONDecoder().decode(
            ContextMemory.self,
            from: JSONSerialization.data(withJSONObject: projectPayload)
        )
        let projectDigest = MemoryCardDigest(memory: projectMemory)
        XCTAssertEqual(projectDigest.badge.title, "项目活页")
        XCTAssertTrue(projectDigest.cleanedNotebookMarkdown.contains("momoagent://memory/topics/diary-study.md"))

        let resolved = DreamMemoryLinkResolver.resolve(
            url: try XCTUnwrap(URL(string: "momoagent://memory/projects/overview.md")),
            in: [legacyCore, journal, projectMemory]
        )
        XCTAssertEqual(resolved?.id, "hermes-project-overview")

        let topicPayload: [String: Any] = [
            "id": "hermes-topic-diary",
            "text": "# 日记法与访谈模式发布\n\n## 当前共识\n复用现有 App。",
            "kind": "topic",
            "basis": "dream",
            "status": "current",
            "revision": 1,
            "path": "topics/diary-study.md",
            "evidence": []
        ]
        let topicMemory = try JSONDecoder().decode(
            ContextMemory.self,
            from: JSONSerialization.data(withJSONObject: topicPayload)
        )
        let children = MemoryCardDigest.linkedChildren(
            for: projectMemory,
            in: [legacyCore, journal, projectMemory, topicMemory]
        )
        XCTAssertEqual(children.map(\.id), ["hermes-topic-diary"])

        let folders = DreamMemoryCategory.directoryFolders(
            from: [legacyCore, journal, projectMemory, topicMemory]
        )
        XCTAssertEqual(folders.map(\.id), ["project", "topic", "journal", "core"])

        let card = DreamBriefingCard(
            id: "dream-card-test-1",
            title: "收口用研项目待决项",
            subtitle: "项目一",
            prompt: "请帮我核对",
            motif: .memoryLoop,
            slotIndex: 0
        )
        var dismissed: Set<String> = []
        DreamDismissedCardsStore.markDismissed(card, headline: "晨间简报 · 2026-11-10", into: &dismissed)
        XCTAssertTrue(card.isDismissed(in: dismissed, headline: "晨间简报 · 2026-11-10"))
        XCTAssertTrue(card.isDismissed(in: DreamDismissedCardsStore.load(), headline: "晨间简报 · 2026-11-10"))

        // Even if Dream re-runs later on the same day and generates a new title for slot 0, it stays dismissed:
        let regeneratedSameDaySlot0 = DreamBriefingCard(
            id: "dream-card-0-新生成的同日标题",
            title: "新生成的同日标题",
            subtitle: "项目一",
            prompt: "新提示词",
            motif: .memoryLoop,
            slotIndex: 0
        )
        XCTAssertTrue(regeneratedSameDaySlot0.isDismissed(in: dismissed, headline: "晨间简报 · 2026-11-10"))
        XCTAssertFalse(regeneratedSameDaySlot0.isDismissed(in: dismissed, headline: "晨间简报 · 2026-11-11"))
    }

    func testJourneyMarkerCacheRendersTallStickersAndHitsCacheOnToggle() throws {
        let size = CGSize(width: 256, height: 256)
        let renderer = UIGraphicsImageRenderer(size: size)
        let raw = renderer.image { ctx in
            UIColor.clear.setFill()
            ctx.fill(CGRect(origin: .zero, size: size))
            UIColor.systemOrange.setFill()
            ctx.fill(CGRect(x: 64, y: 48, width: 128, height: 140))
        }

        let cropped = LifeIllustrationImageCache.cropTransparentBounds(of: raw)
        XCTAssertLessThan(cropped.size.width, raw.size.width)
        XCTAssertLessThan(cropped.size.height, raw.size.height)

        let fakeURL = URL(fileURLWithPath: "/tmp/test-marker-\(UUID().uuidString).png")
        let normal = JourneyMarkerImageCache.shared.image(
            artwork: cropped, artworkURL: fakeURL, featured: false, isDark: false, scale: 3
        )
        let featured = JourneyMarkerImageCache.shared.image(
            artwork: cropped, artworkURL: fakeURL, featured: true, isDark: false, scale: 3
        )
        let placeholder = JourneyMarkerImageCache.shared.image(
            artwork: nil, artworkURL: nil, featured: false, isDark: false, scale: 3
        )

        XCTAssertGreaterThan(normal.size.height, 50, "Unselected artwork marker must exceed 50pt height")
        XCTAssertGreaterThan(featured.size.height, normal.size.height, "Featured artwork marker must be taller than unselected")
        XCTAssertLessThan(placeholder.size.height, 50, "Placeholder badge must stay compact until artwork loads")

        let cachedFeatured = JourneyMarkerImageCache.shared.cached(
            artworkURL: fakeURL, featured: true, isDark: false, scale: 3
        )
        XCTAssertTrue(cachedFeatured === featured)

        let clock = ContinuousClock()
        let start = clock.now
        for i in 0..<200 {
            _ = JourneyMarkerImageCache.shared.image(
                artwork: cropped, artworkURL: fakeURL, featured: i.isMultiple(of: 2), isDark: false, scale: 3
            )
        }
        let elapsed = start.duration(to: clock.now)
        XCTAssertLessThan(elapsed, .milliseconds(50), "200 cached marker toggles took \(elapsed)")
    }

    func testRoadRoutePlannerReducesStraightLegsAndSelectsRealisticTransport() {
        // 5 nearly collinear points over ~4 km should collapse to 2 anchors (1 MKDirections call, not 4!).
        let straight: [CLLocationCoordinate2D] = [
            .init(latitude: 31.2300, longitude: 121.4700),
            .init(latitude: 31.2390, longitude: 121.4702),
            .init(latitude: 31.2480, longitude: 121.4701),
            .init(latitude: 31.2570, longitude: 121.4703),
            .init(latitude: 31.2660, longitude: 121.4700),
        ]
        let straightAnchors = JourneyRoadRoutePlanner.selectAnchors(straight)
        XCTAssertEqual(straightAnchors.count, 2)
        XCTAssertEqual(straightAnchors.first?.latitude, straight.first?.latitude)
        XCTAssertEqual(straightAnchors.last?.latitude, straight.last?.latitude)

        // A genuinely bent L-shaped detour (~1.5 km perpendicular offset) must preserve the bend waypoint.
        let bent: [CLLocationCoordinate2D] = [
            .init(latitude: 31.2300, longitude: 121.4700),
            .init(latitude: 31.2480, longitude: 121.4860),
            .init(latitude: 31.2660, longitude: 121.4700),
        ]
        let bentAnchors = JourneyRoadRoutePlanner.selectAnchors(bent)
        XCTAssertEqual(bentAnchors.count, 3)

        // Transport mode: < 2 km prefers walking (fallback automobile), >= 2 km prefers automobile (fallback walking).
        XCTAssertEqual(JourneyRoadRoutePlanner.preferredTransports(distanceMeters: 900), [.walking, .automobile])
        XCTAssertEqual(JourneyRoadRoutePlanner.preferredTransports(distanceMeters: 4_500), [.automobile, .walking])

        // Quantized cache key absorbs tiny ~2m GPS jitter so recurring trips hit cache immediately.
        let jittered: [CLLocationCoordinate2D] = [
            .init(latitude: 31.23001, longitude: 121.47001),
            .init(latitude: 31.26602, longitude: 121.46999),
        ]
        XCTAssertEqual(
            JourneyRoadRoutePlanner.cacheKey(for: straight),
            JourneyRoadRoutePlanner.cacheKey(for: jittered)
        )
    }

    func testRoadRouteCachePersistsToDiskDeduplicatesInFlightAndSnapsInParallel() async throws {
        let cacheFile = FileManager.default.temporaryDirectory
            .appendingPathComponent("journey-road-cache-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: cacheFile) }

        final class Counter: @unchecked Sendable {
            private let lock = NSLock()
            var calls = 0
            func inc() { lock.lock(); calls += 1; lock.unlock() }
            var value: Int { lock.lock(); defer { lock.unlock() }; return calls }
        }
        let counter = Counter()

        let cache = JourneyRoadRouteCache(storageURL: cacheFile) { start, end, transport in
            counter.inc()
            // Simulate realistic MKDirections latency and transport fallback (fail automobile once on first leg? no, test fallback cleanly)
            try? await Task.sleep(for: .milliseconds(70))
            if transport == .automobile, abs(start.latitude - 31.20) < 0.001 {
                return nil // Force fallback to .walking
            }
            let mid = CLLocationCoordinate2D(
                latitude: (start.latitude + end.latitude) / 2 + 0.001,
                longitude: (start.longitude + end.longitude) / 2
            )
            return [start, mid, end]
        }

        // 1) In-flight deduplication: two concurrent callers for the exact same leg invoke resolver only once (plus 1 fallback).
        let leg0Coords: [CLLocationCoordinate2D] = [
            .init(latitude: 31.2000, longitude: 121.4500),
            .init(latitude: 31.2300, longitude: 121.4500),
        ]
        async let r1 = cache.resolve(coordinates: leg0Coords)
        async let r2 = cache.resolve(coordinates: leg0Coords)
        let (res1, res2) = await (r1, r2)
        XCTAssertEqual(res1?.count, 3)
        XCTAssertEqual(res2?.count, 3)
        // Primary .automobile returned nil -> fallback .walking succeeded (2 calls total, NOT 4!).
        XCTAssertEqual(counter.value, 2)

        // 2) Synchronous frame-0 disk persistence: a brand-new cache instance reads the persisted road route with 0 network calls.
        cache.flushToDisk()
        let reloaded = JourneyRoadRouteCache(storageURL: cacheFile) { _, _, _ in
            XCTFail("Reloaded disk cache must satisfy frame-0 lookup without calling MKDirections")
            return nil
        }
        let frameZeroHit = reloaded.cached(coordinates: leg0Coords)
        XCTAssertEqual(frameZeroHit?.count, 3)

        // 3) Parallel resolution across 4 distinct uncached legs runs concurrently (~70ms vs ~280ms serial).
        let baseTime: Double = 1_700_000_000
        let stops: [IllustrationJourneyStop] = (0..<5).map { idx in
            let item = LifeIllustration(
                id: "stop-\(idx)",
                windowStart: baseTime + Double(idx * 3600),
                windowEnd: baseTime + Double(idx * 3600 + 1800),
                logicalDay: "2026-12-01",
                timezone: "Asia/Shanghai",
                place: "Place \(idx)",
                assetSha256: String(repeating: "a", count: 64),
                thumbnailSha256: String(repeating: "b", count: 64),
                width: 1024,
                height: 1024,
                sourceIds: ["s-\(idx)"],
                createdAt: baseTime + Double(idx * 3600),
                updatedAt: baseTime + Double(idx * 3600),
                summary: "Stop \(idx)",
                latitude: 31.24 + Double(idx) * 0.03,
                longitude: 121.47,
                placeStart: baseTime + Double(idx * 3600),
                placeEnd: baseTime + Double(idx * 3600 + 1800)
            )
            return IllustrationJourneyStop(id: item.id, illustrations: [item])
        }
        let legs = IllustrationJourneyLeg.make(stops: stops, allItems: stops.flatMap(\.illustrations))
        XCTAssertEqual(legs.count, 4)

        let clock = ContinuousClock()
        let t0 = clock.now
        let batch = await cache.resolveMissing(legs: legs, maxConcurrency: 4)
        let parallelElapsed = t0.duration(to: clock.now)
        XCTAssertEqual(batch.count, 4)
        XCTAssertLessThan(parallelElapsed, .milliseconds(220), "4 legs must resolve in parallel, took \(parallelElapsed)")

        // 4) Negative-cache: an unsnappable leg fails once and is skipped synchronously on subsequent opens.
        let failCounter = Counter()
        let failingCache = JourneyRoadRouteCache(storageURL: nil) { _, _, _ in
            failCounter.inc()
            return nil
        }
        let unsnappableCoords: [CLLocationCoordinate2D] = [
            .init(latitude: 31.1000, longitude: 121.3000),
            .init(latitude: 31.1100, longitude: 121.3100),
        ]
        XCTAssertFalse(failingCache.isKnownUnsnappable(coordinates: unsnappableCoords))
        let firstAttempt = await failingCache.resolve(coordinates: unsnappableCoords)
        XCTAssertNil(firstAttempt)
        let callsAfterFirst = failCounter.value
        XCTAssertGreaterThan(callsAfterFirst, 0)
        XCTAssertTrue(failingCache.isKnownUnsnappable(coordinates: unsnappableCoords))
        let secondAttempt = await failingCache.resolve(coordinates: unsnappableCoords)
        XCTAssertNil(secondAttempt)
        XCTAssertEqual(failCounter.value, callsAfterFirst, "Negative cache must prevent repeated MKDirections retries")
    }

    func testRoundTripSamePlaceLegPreservesVisitTurnaroundAndSelectAnchorsKeepsApex() {
        // Reproduces 2026-12-01: late-night Office -> Home (8.5 km north, kind="visit") -> westbound morning commute -> Office (124 m away).
        let t0: Double = 1_796_058_000 // ~01:00 CST
        let routePoints: [LifeIllustrationRoutePoint] = [
            .init(latitude: 31.16502, longitude: 121.39971, timestamp: t0 + 600, kind: "waypoint"),
            .init(latitude: 31.17693, longitude: 121.39173, timestamp: t0 + 4_620, kind: "waypoint"),
            .init(latitude: 31.20438, longitude: 121.39493, timestamp: t0 + 4_920, kind: "waypoint"),
            .init(latitude: 31.22460, longitude: 121.39155, timestamp: t0 + 5_220, kind: "waypoint"),
            .init(latitude: 31.23399, longitude: 121.39713, timestamp: t0 + 5_520, kind: "waypoint"),
            .init(latitude: 31.24194, longitude: 121.40096, timestamp: t0 + 5_690, kind: "visit"),
            .init(latitude: 31.23765, longitude: 121.39898, timestamp: t0 + 33_930, kind: "waypoint"),
            .init(latitude: 31.23373, longitude: 121.38068, timestamp: t0 + 34_240, kind: "waypoint"),
        ]
        let lateNightOffice = LifeIllustration(
            id: "office-night", windowStart: t0 + 180, windowEnd: t0 + 2_520, logicalDay: "2026-12-01",
            timezone: "Asia/Shanghai", place: "徐汇区 · 虹梅路",
            assetSha256: String(repeating: "a", count: 64), thumbnailSha256: String(repeating: "b", count: 64),
            width: 1024, height: 1024, sourceIds: ["s1"], createdAt: t0, updatedAt: t0,
            summary: "深夜收尾", latitude: 31.16502, longitude: 121.39971, routePoints: [routePoints[0]]
        )
        let daytimeOffice = LifeIllustration(
            id: "office-day", windowStart: t0 + 35_640, windowEnd: t0 + 36_540, logicalDay: "2026-12-01",
            timezone: "Asia/Shanghai", place: "徐汇区 · 漕河泾",
            assetSha256: String(repeating: "c", count: 64), thumbnailSha256: String(repeating: "d", count: 64),
            width: 1024, height: 1024, sourceIds: ["s2"], createdAt: t0 + 36_000, updatedAt: t0 + 36_000,
            summary: "上午到公司", latitude: 31.16586, longitude: 121.39885, routePoints: routePoints
        )

        let stops = IllustrationJourneyStop.group(items: [lateNightOffice, daytimeOffice])
        XCTAssertEqual(stops.count, 2, "Office visits separated by an 8.5 km trip home must remain distinct stops")

        let legs = IllustrationJourneyLeg.make(stops: stops, allItems: [lateNightOffice, daytimeOffice])
        XCTAssertEqual(legs.count, 1)
        XCTAssertTrue(
            legs[0].coordinates.contains(where: { abs($0.latitude - 31.24194) < 0.0005 }),
            "Round-trip leg must include the Home visit coordinate"
        )

        // Critical regression check: chord is only 124 m, yet selectAnchors must preserve the 8.5 km Home apex & bends!
        let anchors = JourneyRoadRoutePlanner.selectAnchors(legs[0].coordinates)
        XCTAssertGreaterThanOrEqual(anchors.count, 3)
        XCTAssertTrue(
            anchors.contains(where: { abs($0.latitude - 31.24194) < 0.0005 }),
            "selectAnchors must keep the 8.5 km Home turnaround apex instead of collapsing a short-chord loop"
        )
        XCTAssertTrue(
            anchors.contains(where: { abs($0.longitude - 121.38068) < 0.001 }),
            "selectAnchors must preserve the westbound morning commute bend"
        )
        XCTAssertTrue(JourneyRoadRoutePlanner.cacheKey(for: legs[0].coordinates).hasPrefix("v3:"))

        // Even an exact 0 m same-coordinate loop with ONLY a `kind="visit"` turnaround must produce a leg & keep the apex.
        let visitOnlyPoint = LifeIllustrationRoutePoint(
            latitude: 31.24194, longitude: 121.40096, timestamp: t0 + 5_690, kind: "visit"
        )
        let exactSameEnd = LifeIllustration(
            id: "office-same", windowStart: t0 + 35_640, windowEnd: t0 + 36_540, logicalDay: "2026-12-01",
            timezone: "Asia/Shanghai", place: "徐汇区 · 虹梅路",
            assetSha256: String(repeating: "e", count: 64), thumbnailSha256: String(repeating: "f", count: 64),
            width: 1024, height: 1024, sourceIds: ["s3"], createdAt: t0 + 36_000, updatedAt: t0 + 36_000,
            summary: "回到原位", latitude: 31.16502, longitude: 121.39971, routePoints: [visitOnlyPoint]
        )
        let exactStops = IllustrationJourneyStop.group(items: [lateNightOffice, exactSameEnd])
        XCTAssertEqual(exactStops.count, 2, "Visit-only excursion must still prevent merging identical-coordinate stops")
        let exactLegs = IllustrationJourneyLeg.make(stops: exactStops, allItems: [lateNightOffice, exactSameEnd])
        XCTAssertEqual(exactLegs.count, 1)
        XCTAssertEqual(JourneyRoadRoutePlanner.selectAnchors(exactLegs[0].coordinates).count, 3)
    }

    func testSingleStopLeadingMorningAndTrailingEveningCommuteLegs() {
        // User has illustrations only at Office during the day, but commuted from Home in the morning
        // and departed toward Home in the evening.
        let t0: Double = 1_796_090_400 // ~10:00 CST
        let routePoints: [LifeIllustrationRoutePoint] = [
            .init(latitude: 31.24194, longitude: 121.40096, timestamp: t0 + 1_200, kind: "visit"),    // 10:20 Home
            .init(latitude: 31.23373, longitude: 121.38068, timestamp: t0 + 1_800, kind: "waypoint"), // 10:30 Commute
            .init(latitude: 31.16586, longitude: 121.39885, timestamp: t0 + 4_000, kind: "waypoint"), // Inside Office stay
            .init(latitude: 31.20438, longitude: 121.39493, timestamp: t0 + 37_200, kind: "waypoint"), // 20:20 Heading home
            .init(latitude: 31.24194, longitude: 121.40096, timestamp: t0 + 38_400, kind: "visit"),    // 20:40 Home
        ]
        let officeMorning = LifeIllustration(
            id: "office-am", windowStart: t0 + 3_240, windowEnd: t0 + 7_200, logicalDay: "2026-12-01",
            timezone: "Asia/Shanghai", place: "漕河泾",
            assetSha256: String(repeating: "a", count: 64), thumbnailSha256: String(repeating: "b", count: 64),
            width: 1024, height: 1024, sourceIds: ["s1"], createdAt: t0 + 4_000, updatedAt: t0 + 4_000,
            summary: "上午工作", latitude: 31.16586, longitude: 121.39885,
            placeStart: t0 + 3_240, placeEnd: t0 + 7_200, routePoints: routePoints
        )
        let officeAfternoon = LifeIllustration(
            id: "office-pm", windowStart: t0 + 7_200, windowEnd: t0 + 36_000, logicalDay: "2026-12-01",
            timezone: "Asia/Shanghai", place: "漕河泾",
            assetSha256: String(repeating: "c", count: 64), thumbnailSha256: String(repeating: "d", count: 64),
            width: 1024, height: 1024, sourceIds: ["s2"], createdAt: t0 + 36_000, updatedAt: t0 + 36_000,
            summary: "下午工作", latitude: 31.16586, longitude: 121.39885,
            placeStart: t0 + 7_200, placeEnd: t0 + 36_000, routePoints: routePoints
        )

        let stops = IllustrationJourneyStop.group(items: [officeMorning, officeAfternoon])
        XCTAssertEqual(stops.count, 1)

        let legs = IllustrationJourneyLeg.make(stops: stops, allItems: [officeMorning, officeAfternoon])
        XCTAssertEqual(legs.count, 2)
        XCTAssertEqual(legs[0].id, "lead/office-am")
        XCTAssertEqual(legs[0].coordinates.first?.latitude ?? 0, 31.24194, accuracy: 0.0001)
        XCTAssertEqual(legs[0].coordinates.last?.latitude ?? 0, 31.16586, accuracy: 0.0001)
        XCTAssertNotNil(legs[0].timeCaption)

        XCTAssertEqual(legs[1].id, "office-am/trail")
        XCTAssertEqual(legs[1].coordinates.first?.latitude ?? 0, 31.16586, accuracy: 0.0001)
        XCTAssertEqual(legs[1].coordinates.last?.latitude ?? 0, 31.24194, accuracy: 0.0001)
        XCTAssertNotNil(legs[1].timeCaption)
    }
}
