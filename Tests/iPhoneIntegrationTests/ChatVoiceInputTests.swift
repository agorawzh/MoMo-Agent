import ImageIO
import SwiftUI
import UIKit
import UniformTypeIdentifiers
import WebKit
import CoreMotion
import Security
import Network
import XCTest
import MoMoAgentClient
import MoMoArchive
import MoMoContracts
import MoMoLink
@testable import MoMoAgent

@MainActor
final class LiveVoiceModeTests: XCTestCase {
    private func response(_ status: String) throws -> VoiceWindowReply {
        try JSONDecoder().decode(VoiceWindowReply.self, from: JSONSerialization.data(withJSONObject: [
            "status": status, "scope": "display", "leaseSeconds": 120
        ]))
    }

    func testModeAndGrantMustMatchBeforeJoining() throws {
        let session = LiveVoiceSession()
        XCTAssertEqual(session.mode, .convai)
        session.toggleDive()
        XCTAssertEqual(session.mode, .convai)
        var credentials = LiveVoiceCredentials(appID: "fixture", channel: "test", uid: 1, agentUID: 2,
                                               token: "fixture", expiresAt: 12345)
        XCTAssertThrowsError(try credentials.checkMode(.convai))
        credentials.mode = .convai
        XCTAssertNoThrow(try credentials.checkMode(.convai))
        XCTAssertThrowsError(try credentials.checkMode(.dive))
        credentials.mode = .dive
        XCTAssertThrowsError(try credentials.checkMode(.dive))
        credentials.windowProof = "fixture"
        XCTAssertNoThrow(try credentials.checkMode(.dive))
        XCTAssertThrowsError(try credentials.checkMode(.convai))
    }

    func testDirectGrantAndRevokeUseOneRevision() async throws {
        var actions: [String] = []
        var revisions: Set<UUID> = []
        let share = VoiceWindowShare(control: { action, revision in
            actions.append(action)
            revisions.insert(revision)
            switch action {
            case "preview_display": return try self.response("preview")
            case "allow_computer_direct": return try self.response("shared_direct")
            default: return try self.response("private")
            }
        }, observation: { _, _ in })
        try await share.authorize { _ in XCTFail("Unexpected lease loss") }
        let revoked = await share.close().value
        XCTAssertTrue(revoked)
        XCTAssertEqual(actions, ["preview_display", "allow_computer_direct", "revoke"])
        XCTAssertEqual(revisions.count, 1)
    }

    func testDeniedOrReadOnlyResponseNeverStartsDive() async throws {
        for status in ["locked", "shared", "shared_navigation", "busy"] {
            let share = VoiceWindowShare(control: { action, _ in
                try self.response(action == "preview_display" ? "preview" : status)
            }, observation: { _, _ in XCTFail("No screen preparation without direct access") })
            do {
                try await share.authorize { _ in }
                XCTFail("Accepted \(status)")
            } catch {
                XCTAssertFalse(error.localizedDescription.isEmpty)
            }
        }
    }

    func testCloseDuringApprovalRejectsLateGrant() async throws {
        final class CurrentShare { weak var value: VoiceWindowShare? }
        let current = CurrentShare()
        var revokes = 0
        let share = VoiceWindowShare(control: { action, _ in
            switch action {
            case "preview_display": return try self.response("preview")
            case "allow_computer_direct":
                _ = await current.value?.close().value
                return try self.response("shared_direct")
            default:
                revokes += 1
                return try self.response("private")
            }
        }, observation: { _, _ in XCTFail("Stale grant generated a signal") })
        current.value = share
        do {
            try await share.authorize { _ in XCTFail("Stale grant created a lease") }
            XCTFail("Late grant survived hangup")
        } catch is CancellationError {
            XCTAssertEqual(revokes, 2)
        }
    }
}

@MainActor
final class ChatVoiceInputTests: XCTestCase {
    func testRecognitionTimeoutRestoresComposerAndIgnoresLateResult() async throws {
        let gate = VoiceRecognitionGate()
        let voice = ChatVoiceInput(permission: { true }, makeRecording: { VoiceCaptureFake() },
                                   recognitionTimeout: .milliseconds(50))
        var draft = "原有草稿"
        voice.start(recognize: { _ in await gate.wait() }, stopPlayback: {}) { draft += $0 }
        try await eventually { voice.phase == .recording }
        voice.finish()
        try await eventually { await gate.waiting }
        try await eventually { !voice.isActive }
        XCTAssertEqual(voice.failure, ChatVoiceFailure.timedOut.localizedDescription)
        XCTAssertEqual(draft, "原有草稿")
        await gate.release()
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertEqual(draft, "原有草稿")
        voice.start(recognize: { _ in "补充" }, stopPlayback: {}) { draft += $0 }
        try await eventually { voice.phase == .recording }
        voice.finish()
        try await eventually { !voice.isActive }
        XCTAssertEqual(draft, "原有草稿补充")
        XCTAssertNil(voice.failure)
    }

    func testFinishKeepsCaptureUntilReadAndCompletesOnlyOnce() async throws {
        let capture = VoiceCaptureFake()
        let voice = ChatVoiceInput(permission: { true }, makeRecording: { capture })
        var results: [String] = []
        voice.start(recognize: { _ in "测试文字" }, stopPlayback: {}) { results.append($0) }
        try await eventually { voice.phase == .recording }
        voice.finish()
        voice.finish()
        try await eventually { !voice.isActive }
        XCTAssertEqual(results, ["测试文字"])
        let finished = await capture.finished, cancelled = await capture.cancelled
        XCTAssertEqual(finished, 1)
        XCTAssertEqual(cancelled, 0, "The cancelled metering task must not stop a capture handed to transcription.")
    }

    func testCancelledRecognitionCannotWriteIntoAnotherConversation() async throws {
        let capture = VoiceCaptureFake(), gate = VoiceRecognitionGate()
        let voice = ChatVoiceInput(permission: { true }, makeRecording: { capture })
        var results: [String] = []
        voice.start(recognize: { _ in await gate.wait() }, stopPlayback: {}) { results.append($0) }
        try await eventually { voice.phase == .recording }
        voice.finish()
        try await eventually { await gate.waiting }
        voice.cancel()
        await gate.release()
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertTrue(results.isEmpty)
        XCTAssertFalse(voice.isActive)
    }

    func testPermissionDenialDoesNotOpenMicrophoneOrReplaceDraft() async throws {
        let capture = VoiceCaptureFake()
        let voice = ChatVoiceInput(permission: { false }, makeRecording: { capture })
        var draft = "原有草稿"
        voice.start(recognize: { _ in "不应识别" }, stopPlayback: {}) { draft += $0 }
        try await eventually { !voice.isActive }
        XCTAssertTrue(voice.permissionDenied)
        XCTAssertNotNil(voice.failure)
        let started = await capture.started
        XCTAssertEqual(started, 0)
        XCTAssertEqual(draft, "原有草稿")
    }

    func testLatePermissionGrantAfterCancellationDoesNotStartCapture() async throws {
        let capture = VoiceCaptureFake(), gate = VoiceRecognitionGate()
        let voice = ChatVoiceInput(permission: { _ = await gate.wait(); return true }, makeRecording: { capture })
        voice.start(recognize: { _ in "不应识别" }, stopPlayback: {}) { _ in XCTFail("Cancelled input completed.") }
        try await eventually { await gate.waiting }
        voice.cancel()
        await gate.release()
        try await Task.sleep(for: .milliseconds(30))
        let started = await capture.started
        XCTAssertEqual(started, 0)
        XCTAssertFalse(voice.isActive)
    }

    func testNoSpeechPreservesDraftAndAllowsRetry() async throws {
        let voice = ChatVoiceInput(permission: { true }, makeRecording: { VoiceCaptureFake() })
        var draft = "原有草稿"
        voice.start(recognize: { _ in "" }, stopPlayback: {}) { draft += $0 }
        try await eventually { voice.phase == .recording }
        voice.finish()
        try await eventually { !voice.isActive }
        XCTAssertEqual(draft, "原有草稿")
        XCTAssertNotNil(voice.failure)
        voice.start(recognize: { _ in "补充" }, stopPlayback: {}) { draft += $0 }
        try await eventually { voice.phase == .recording }
        XCTAssertNil(voice.failure)
        voice.finish()
        try await eventually { !voice.isActive }
        XCTAssertEqual(draft, "原有草稿补充")
    }

    func testNativeComposerLaysOutMarkedTextAndShrinksAfterCommit() {
        let controller = NativeComposerController()
        var commits: [String] = []
        let bar = NativeChatComposerBarView(
            store: nil,
            controller: controller,
            onFallbackCommitText: { commits.append($0) },
            onSend: {}
        )
        let container = UIView(frame: CGRect(x: 0, y: 0, width: 320, height: 400))
        bar.translatesAutoresizingMaskIntoConstraints = false
        container.addSubview(bar)
        NSLayoutConstraint.activate([
            bar.leadingAnchor.constraint(equalTo: container.leadingAnchor),
            bar.trailingAnchor.constraint(equalTo: container.trailingAnchor),
            bar.bottomAnchor.constraint(equalTo: container.bottomAnchor),
        ])
        container.layoutIfNeeded()

        let view = bar.textView
        XCTAssertNil(view.textLayoutManager, "ComposerUITextView must use synchronous TextKit 1 (NSLayoutManager) for CJK IME stability")
        XCTAssertTrue(view.textContainer.layoutManager === view.layoutManager)

        let marked = String(repeating: "nihao", count: 30)
        view.setMarkedText(marked, selectedRange: NSRange(location: marked.utf16.count, length: 0))
        container.layoutIfNeeded()
        XCTAssertTrue(commits.isEmpty, "Uncommitted Chinese Pinyin must never be written to backing draft store")
        XCTAssertGreaterThan(view.targetBoxHeight, view.minBoxHeight)
        XCTAssertGreaterThan(view.bounds.height, view.minBoxHeight)
        XCTAssertGreaterThan(view.contentSize.height, view.targetBoxHeight)

        view.insertText("你好")
        container.layoutIfNeeded()
        XCTAssertEqual(commits.last, "你好")
        XCTAssertEqual(view.targetBoxHeight, view.minBoxHeight, accuracy: 1)
        XCTAssertEqual(view.bounds.height, view.minBoxHeight, accuracy: 1)
    }

    func testStoreBackedComposerRestoresDraftWithoutLiveBinding() throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: folder) }
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://unsent.invalid")!)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "fixture", assistantID: connection.assistantID)
        let store = try RemoteTaskStore(file: folder.appendingPathComponent("tasks.json"), connection: connection, client: client)
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 393, height: 852))
        func mount() throws -> ComposerUITextView {
            let host = UIHostingController(rootView: ClientComposer(text: .constant(""), store: store, send: {}))
            window.rootViewController = host
            window.makeKeyAndVisible()
            host.view.layoutIfNeeded()
            return try XCTUnwrap(findSubview(ofType: ComposerUITextView.self, in: host.view))
        }

        let revision = store.draftExternalRevision
        try mount().insertText("你好")
        XCTAssertEqual(store.draft, "你好")
        let restored = try mount()
        XCTAssertEqual(restored.text, "你好")
        restored.selectedRange = NSRange(location: restored.textStorage.length, length: 0)
        restored.insertText("世界")
        XCTAssertEqual(store.draft, "你好世界")
        XCTAssertEqual(store.draftExternalRevision, revision)
        store.flushDraft()
    }

    func testNativeComposerWrapsLongDispatchedTodoWithinScreenWidth() async throws {
        let longTodoPrompt = "帮我推进「把晓敏反馈的案例纳入 Benchmark」（从飞书原对话找回案例详情、补齐边界用例并与最新评测基线对齐）"
        let textView = ComposerUITextView()
        textView.text = longTodoPrompt
        XCTAssertEqual(
            textView.intrinsicContentSize.width,
            UIView.noIntrinsicMetric,
            "ComposerUITextView must never advertise unwrapped single-line text width"
        )
        XCTAssertEqual(textView.contentCompressionResistancePriority(for: .horizontal), .defaultLow)

        let screenWidth: CGFloat = 393
        let host = UIHostingController(
            rootView: StatefulComposerProbe(initialText: longTodoPrompt)
                .padding(.horizontal, 16)
                .frame(width: screenWidth)
        )
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: screenWidth, height: 852))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.setNeedsLayout()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(120))
        host.view.layoutIfNeeded()

        let fitting = host.sizeThatFits(in: CGSize(width: screenWidth, height: UIView.layoutFittingCompressedSize.height))
        XCTAssertLessThanOrEqual(fitting.width, screenWidth + 0.5, "Long dispatched Today draft must never blow out composer width past screen bounds")

        let embedded = findSubview(ofType: ComposerUITextView.self, in: host.view)
        let composerView = try XCTUnwrap(embedded)
        XCTAssertGreaterThan(composerView.bounds.width, 100)
        XCTAssertLessThan(composerView.bounds.width, screenWidth - 80, "TextView must leave room for surrounding composer controls inside screen width")
        // Verify direct height calculation AND SwiftUI state propagation after main RunLoop tick.
        let expectedWrappedHeight = composerView.fittedBoxHeight(forWidth: composerView.bounds.width)
        XCTAssertGreaterThan(expectedWrappedHeight, 50, "fittedBoxHeight for long Chinese draft at width \(composerView.bounds.width) must exceed single-line height")
        try await Task.sleep(for: .milliseconds(150))
        host.view.setNeedsLayout()
        host.view.layoutIfNeeded()
        XCTAssertGreaterThan(
            composerView.bounds.height,
            50,
            "Long dispatched Today draft must wrap vertically into multiple lines (bounds=\(composerView.bounds), target=\(composerView.targetBoxHeight), expected=\(expectedWrappedHeight))"
        )
        XCTAssertEqual(composerView.contentOffset.x, 0, accuracy: 0.5)
    }

    func testTodayTodoDispatchKeepsScrollModeStableAndDefersFocusCleanly() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let file = folder.appendingPathComponent("tasks.json")
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://unsent.invalid")!)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "fixture", assistantID: connection.assistantID)
        let store = try RemoteTaskStore(file: file, connection: connection, client: client)

        let driver = TodayDispatchRegressionDriver()
        let host = UIHostingController(rootView: TodayDispatchRegressionProbe(store: store, driver: driver))
        let scene = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first
        let window: UIWindow
        let previousRoot: UIViewController?
        if let existing = scene?.windows.first {
            window = existing
            previousRoot = existing.rootViewController
            existing.rootViewController = host
            existing.makeKeyAndVisible()
        } else if let scene {
            window = UIWindow(windowScene: scene)
            previousRoot = nil
            window.rootViewController = host
            window.makeKeyAndVisible()
        } else {
            window = UIWindow(frame: CGRect(x: 0, y: 0, width: 393, height: 852))
            previousRoot = nil
            window.rootViewController = host
            window.makeKeyAndVisible()
        }
        defer {
            if let previousRoot { window.rootViewController = previousRoot }
        }

        try await Task.sleep(for: .milliseconds(250))
        let initialComposer = try XCTUnwrap(findSubview(ofType: ComposerUITextView.self, in: window))
        XCTAssertTrue(initialComposer.isScrollEnabled, "ComposerUITextView must keep isScrollEnabled=true from init to avoid TextKit 2 mode flips on long Today drafts")
        XCTAssertFalse(initialComposer.bounces, "Single-line composer must not bounce vertically")
        if #available(iOS 18.0, *) {
            XCTAssertFalse(initialComposer.supportsAdaptiveImageGlyph, "Plain-text chat composer must disable adaptive image glyphs")
        }

        // Switch to Today tab and dispatch a >5-line todo draft back to Chat
        driver.selectToday?()
        try await Task.sleep(for: .milliseconds(200))

        let longTodoPrompt = "帮我推进这项待办：「梳理客户反馈重点并同步团队」（结合昨日会议记录整理优先级、负责人与本周推进节点，核对尚未回复的外部跟进事项，补充下周验收清单与风险边界，再整理一版可直接发群的简短同步结论形成行动清单）"
        driver.dispatchTodo?(longTodoPrompt)

        // Immediately after synchronous dispatch, deferred focus must not have synchronously fired inside the tab-switch transaction.
        XCTAssertFalse(initialComposer.isFirstResponder, "Programmatic focus must defer past the tab-switch transaction")
        try await Task.sleep(for: .milliseconds(450))
        let composer = try XCTUnwrap(findSubview(ofType: ComposerUITextView.self, in: window))
        XCTAssertTrue(composer.isScrollEnabled, "isScrollEnabled must remain true after importing a >5-line Today todo")
        XCTAssertFalse(composer.bounces, "Composer must keep bounces=false permanently so layoutSubviews never mutates scroll mode")
        XCTAssertTrue(composer.showsVerticalScrollIndicator)
        XCTAssertEqual(composer.text, longTodoPrompt)
        XCTAssertGreaterThan(composer.bounds.height, 80)
        XCTAssertGreaterThan(composer.contentSize.height, composer.bounds.height, "Overflowing >5-line draft must remain vertically scrollable")
        XCTAssertLessThan(composer.bounds.width, window.bounds.width - 80)
        XCTAssertEqual(composer.contentOffset.x, 0, accuracy: 0.5)
        XCTAssertTrue(composer.isFirstResponder, "Deferred Today todo dispatch must focus composer after transition settles")
        XCTAssertEqual(composer.selectedRange.location, (longTodoPrompt as NSString).length, "Caret must land at the end of the prefilled Today todo")

        // Clearing draft back to empty must still keep isScrollEnabled=true and reset vertical offset cleanly
        store.setDraft("")
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertTrue(composer.isScrollEnabled, "Clearing draft must not toggle isScrollEnabled back to false")
        XCTAssertFalse(composer.bounces, "Cleared composer must not bounce vertically")
        XCTAssertEqual(composer.contentOffset.y, 0, accuracy: 0.5)
        _ = composer.resignFirstResponder()
    }

    func testObservationReentryDuringQueuedSyncNeverDeadlocksFutureUpdates() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://unsent.invalid")!)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "fixture", assistantID: connection.assistantID)
        let store = try RemoteTaskStore(file: folder.appendingPathComponent("tasks.json"), connection: connection, client: client)

        let controller = NativeComposerController()
        let bridge1 = ComposerHostBridge()
        let bridge2 = ComposerHostBridge()
        let bar = NativeChatComposerBarView(store: store, controller: controller, bridge: bridge1, onSend: {})

        let hostVC = UIViewController()
        bar.translatesAutoresizingMaskIntoConstraints = false
        hostVC.view.addSubview(bar)
        NSLayoutConstraint.activate([
            bar.leadingAnchor.constraint(equalTo: hostVC.view.leadingAnchor, constant: 16),
            bar.trailingAnchor.constraint(equalTo: hostVC.view.trailingAnchor, constant: -16),
            bar.bottomAnchor.constraint(equalTo: hostVC.view.safeAreaLayoutGuide.bottomAnchor, constant: -8),
        ])

        let scene = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first
        let window: UIWindow
        let previousRoot: UIViewController?
        if let existing = scene?.keyWindow ?? scene?.windows.first {
            window = existing
            previousRoot = existing.rootViewController
        } else if let scene {
            window = UIWindow(windowScene: scene)
            previousRoot = nil
        } else {
            window = UIWindow(frame: CGRect(x: 0, y: 0, width: 393, height: 852))
            previousRoot = nil
        }
        window.rootViewController = hostVC
        window.makeKeyAndVisible()
        defer { if let previousRoot { window.rootViewController = previousRoot } }
        hostVC.view.layoutIfNeeded()

        // Mutate store (queues DispatchQueue.main.async sync on current generation), then synchronously
        // re-enter startObserving() via bridge swap on the SAME RunLoop turn before the queued block runs.
        store.setDraft("首次外部更新")
        bar.updateConfiguration(store: store, controller: controller, bridge: bridge2, onSend: {})
        XCTAssertEqual(bar.textView.text, "首次外部更新", "Same-turn external draft before bridge swap must sync immediately instead of being dropped")
        try await Task.sleep(for: .milliseconds(80))

        // Subsequent mutations MUST still be observed (no deadlocked pendingObservationGeneration).
        store.setDraft("二次外部更新")
        bridge2.focusRequestToken &+= 1
        let doc = AgentAttachment(name: "plan.txt", kind: .document, mediaType: "text/plain", byteCount: 4, text: "plan")
        try store.addAttachments([doc])

        try await eventually {
            bar.textView.text == "二次外部更新"
                && bar.textView.isFirstResponder
                && self.findSubview(withAccessibilityIdentifier: "assistant.attachment.\(doc.id)", in: bar) != nil
        }
        _ = bar.textView.resignFirstResponder()
        store.flushDraft()
    }

    func testVoiceOverlayUsesOwningViewControllerWhileModalPresentedAndCleansUpSynchronously() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://unsent.invalid")!)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "fixture", assistantID: connection.assistantID)
        let store = try RemoteTaskStore(file: folder.appendingPathComponent("tasks.json"), connection: connection, client: client)

        let controller = NativeComposerController()
        let bridge = ComposerHostBridge()
        bridge.canDictate = { true }
        bridge.dictate = { _ in "语音识别内容" }
        let fakeVoice = ChatVoiceInput(permission: { true }, makeRecording: { VoiceCaptureFake() })
        let bar = NativeChatComposerBarView(store: store, controller: controller, bridge: bridge, voice: fakeVoice, onSend: {})

        let owningVC = UIViewController()
        bar.presentingViewController = { [weak owningVC] in owningVC }
        bar.translatesAutoresizingMaskIntoConstraints = false
        owningVC.view.addSubview(bar)
        NSLayoutConstraint.activate([
            bar.leadingAnchor.constraint(equalTo: owningVC.view.leadingAnchor, constant: 16),
            bar.trailingAnchor.constraint(equalTo: owningVC.view.trailingAnchor, constant: -16),
            bar.bottomAnchor.constraint(equalTo: owningVC.view.safeAreaLayoutGuide.bottomAnchor, constant: -8),
        ])

        let scene = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first
        let window: UIWindow
        let previousRoot: UIViewController?
        if let existing = scene?.keyWindow ?? scene?.windows.first {
            window = existing
            previousRoot = existing.rootViewController
        } else if let scene {
            window = UIWindow(windowScene: scene)
            previousRoot = nil
        } else {
            window = UIWindow(frame: CGRect(x: 0, y: 0, width: 393, height: 852))
            previousRoot = nil
        }
        window.rootViewController = owningVC
        window.makeKeyAndVisible()
        defer {
            owningVC.dismiss(animated: false)
            if let previousRoot { window.rootViewController = previousRoot }
        }
        owningVC.view.layoutIfNeeded()

        // Present a modal over owningVC; voiceHostController must still attach to owningVC, never modalVC.
        let modalVC = UIViewController()
        owningVC.present(modalVC, animated: false)
        XCTAssertTrue(owningVC.presentedViewController === modalVC)

        let micButton = try XCTUnwrap(findSubview(withAccessibilityIdentifier: "assistant.voice.start", in: bar) as? UIButton)
        micButton.sendActions(for: .touchUpInside)

        let host1 = try XCTUnwrap(bar.voiceHostController, "Starting voice input must mount voiceHostController synchronously")
        XCTAssertTrue(host1.parent === owningVC, "voiceHostController must attach to owningVC, never to presentedViewController")
        XCTAssertFalse(host1.parent === modalVC)
        XCTAssertEqual(host1.safeAreaRegions, [])

        // cancelTransientInputs() must tear down voiceHostController synchronously.
        bar.cancelTransientInputs()
        XCTAssertNil(bar.voiceHostController)
        XCTAssertTrue(owningVC.children.isEmpty)

        // Starting again and entering background must also tear down voiceHostController synchronously.
        micButton.sendActions(for: .touchUpInside)
        XCTAssertNotNil(bar.voiceHostController)
        NotificationCenter.default.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        XCTAssertNil(bar.voiceHostController)
        XCTAssertTrue(owningVC.children.isEmpty)
        store.flushDraft()
    }

    func testAttachmentRemoveButtonsStayTappableInOverhangWithoutNeighborStealing() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://unsent.invalid")!)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "fixture", assistantID: connection.assistantID)
        let store = try RemoteTaskStore(file: folder.appendingPathComponent("tasks.json"), connection: connection, client: client)

        let controller = NativeComposerController()
        let bar = NativeChatComposerBarView(store: store, controller: controller, onSend: {})
        let hostVC = UIViewController()
        bar.translatesAutoresizingMaskIntoConstraints = false
        hostVC.view.addSubview(bar)
        NSLayoutConstraint.activate([
            bar.leadingAnchor.constraint(equalTo: hostVC.view.leadingAnchor, constant: 16),
            bar.trailingAnchor.constraint(equalTo: hostVC.view.trailingAnchor, constant: -16),
            bar.bottomAnchor.constraint(equalTo: hostVC.view.safeAreaLayoutGuide.bottomAnchor, constant: -8),
        ])

        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 393, height: 852))
        window.rootViewController = hostVC
        window.makeKeyAndVisible()
        hostVC.view.layoutIfNeeded()

        let doc0 = AgentAttachment(name: "first.txt", kind: .document, mediaType: "text/plain", byteCount: 5, text: "first")
        let doc1 = AgentAttachment(name: "second.txt", kind: .document, mediaType: "text/plain", byteCount: 6, text: "second")
        try store.addAttachments([doc0, doc1])

        try await eventually {
            self.findSubview(withAccessibilityIdentifier: "assistant.attachment.\(doc0.id)", in: bar) != nil
                && self.findSubview(withAccessibilityIdentifier: "assistant.attachment.\(doc1.id)", in: bar) != nil
        }
        window.layoutIfNeeded()

        for doc in [doc0, doc1] {
            let chip = try XCTUnwrap(findSubview(withAccessibilityIdentifier: "assistant.attachment.\(doc.id)", in: bar))
            let removeBtn = try XCTUnwrap(findButton(withAccessibilityLabel: String(localized: "移除\(doc.name)"), in: chip))
            let topOverhangInBar = removeBtn.convert(CGPoint(x: removeBtn.bounds.midX, y: 2), to: bar)
            let rightOverhangInBar = removeBtn.convert(CGPoint(x: removeBtn.bounds.maxX - 2, y: removeBtn.bounds.midY), to: bar)
            XCTAssertTrue(
                bar.hitTest(topOverhangInBar, with: nil) === removeBtn,
                "Top overhanging remove target for \(doc.name) must resolve to its own removeButton"
            )
            XCTAssertTrue(
                bar.hitTest(rightOverhangInBar, with: nil) === removeBtn,
                "Right overhanging remove target for \(doc.name) must resolve to its own removeButton without neighbor stealing"
            )
        }

        // Verify compact 44pt recording chip strip (height 68) also preserves overhanging removeButton hit-testing.
        store.removeAttachment(doc0.id)
        store.removeAttachment(doc1.id)
        let rec = AgentAttachment(
            name: "录音 · 11:00–11:05",
            kind: .document,
            mediaType: "application/vnd.momo.recording-reference",
            byteCount: 0,
            recording: .init(
                libraryID: UUID(),
                sessions: [.init(sessionID: UUID(), version: 1, generation: 0, spanIDs: [UUID()])]
            )
        )
        try store.setRecordingAttachment(rec)
        try await eventually {
            self.findSubview(withAccessibilityIdentifier: "assistant.attachment.\(rec.id)", in: bar) != nil
        }
        window.layoutIfNeeded()

        let recChip = try XCTUnwrap(findSubview(withAccessibilityIdentifier: "assistant.attachment.\(rec.id)", in: bar))
        let recRemove = try XCTUnwrap(findButton(withAccessibilityLabel: String(localized: "移除\(rec.name)"), in: recChip))
        let recTop = recRemove.convert(CGPoint(x: recRemove.bounds.midX, y: 2), to: bar)
        let recRight = recRemove.convert(CGPoint(x: recRemove.bounds.maxX - 2, y: recRemove.bounds.midY), to: bar)
        XCTAssertTrue(bar.hitTest(recTop, with: nil) === recRemove)
        XCTAssertTrue(bar.hitTest(recRight, with: nil) === recRemove)
        store.flushDraft()
    }

    func testEmptyDraftPreservesActiveMarkedTextOnAsyncRecordingAttachment() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://unsent.invalid")!)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "fixture", assistantID: connection.assistantID)
        let store = try RemoteTaskStore(file: folder.appendingPathComponent("tasks.json"), connection: connection, client: client)

        let controller = NativeComposerController()
        let bar = NativeChatComposerBarView(store: store, controller: controller, onSend: {})
        let hostVC = UIViewController()
        bar.translatesAutoresizingMaskIntoConstraints = false
        hostVC.view.addSubview(bar)
        NSLayoutConstraint.activate([
            bar.leadingAnchor.constraint(equalTo: hostVC.view.leadingAnchor, constant: 16),
            bar.trailingAnchor.constraint(equalTo: hostVC.view.trailingAnchor, constant: -16),
            bar.bottomAnchor.constraint(equalTo: hostVC.view.safeAreaLayoutGuide.bottomAnchor, constant: -8),
        ])
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 393, height: 852))
        window.rootViewController = hostVC
        window.makeKeyAndVisible()
        hostVC.view.layoutIfNeeded()

        let tv = bar.textView
        XCTAssertEqual(store.draft, "")
        tv.setMarkedText("nihao", selectedRange: NSRange(location: 5, length: 0))
        XCTAssertNotNil(tv.markedTextRange)

        let rec = AgentAttachment(
            name: "录音 · 12:00–12:05",
            kind: .document,
            mediaType: "application/vnd.momo.recording-reference",
            byteCount: 0,
            recording: .init(
                libraryID: UUID(),
                sessions: [.init(sessionID: UUID(), version: 1, generation: 0, spanIDs: [UUID()])]
            )
        )
        try store.setRecordingAttachment(rec)
        try await eventually {
            self.findSubview(withAccessibilityIdentifier: "assistant.attachment.\(rec.id)", in: bar) != nil
        }
        XCTAssertEqual(tv.text, "nihao", "Empty-draft async recording attachment must never wipe active Chinese Pinyin")
        XCTAssertEqual(tv.markedTextRange.flatMap { tv.text(in: $0) }, "nihao")
        store.flushDraft()
    }

    private func findSubview<T: UIView>(ofType type: T.Type, in root: UIView) -> T? {
        if let match = root as? T { return match }
        for child in root.subviews {
            if let found = findSubview(ofType: type, in: child) { return found }
        }
        return nil
    }

    private func findSubview(withAccessibilityIdentifier identifier: String, in root: UIView) -> UIView? {
        if root.accessibilityIdentifier == identifier { return root }
        for child in root.subviews {
            if let found = findSubview(withAccessibilityIdentifier: identifier, in: child) { return found }
        }
        return nil
    }

    private func findButton(withAccessibilityLabel label: String, in root: UIView) -> UIButton? {
        if let btn = root as? UIButton, btn.accessibilityLabel == label { return btn }
        for child in root.subviews {
            if let found = findButton(withAccessibilityLabel: label, in: child) { return found }
        }
        return nil
    }

    private func eventually(_ condition: () async -> Bool) async throws {
        for _ in 0..<200 {
            if await condition() { return }
            try await Task.sleep(for: .milliseconds(5))
        }
        XCTFail("Voice input state did not settle.")
    }
}

private actor VoiceCaptureFake: ChatVoiceRecording {
    let samples: [Float]
    var started = 0, finished = 0, cancelled = 0
    init(samples: [Float] = [0.1]) { self.samples = samples }
    func start() { started += 1 }
    func meter() -> ChatVoiceMeter { .init(level: 0.3, seconds: 1, recording: true) }
    func finish() throws -> [Float] {
        guard cancelled == 0 else { throw ChatVoiceFailure.interrupted }
        finished += 1
        return samples
    }
    func cancel() { cancelled += 1 }
}

private actor VoiceRecognitionGate {
    private var continuation: CheckedContinuation<String, Never>?
    var waiting: Bool { continuation != nil }
    func wait() async -> String { await withCheckedContinuation { continuation = $0 } }
    func release() { continuation?.resume(returning: "旧会话文字"); continuation = nil }
}

private struct StatefulComposerProbe: View {
    @State private var text: String
    init(initialText: String) {
        _text = State(initialValue: initialText)
    }
    var body: some View {
        ClientComposer(
            text: $text,
            inputID: "probe.composer.input",
            prompt: "发消息给 MoMo",
            send: {}
        )
    }
}

@MainActor
private final class TodayDispatchRegressionDriver {
    var selectToday: (() -> Void)?
    var dispatchTodo: ((String) -> Void)?
}

private enum RegressionProbeTab: Hashable { case chat, today }

private struct TodayDispatchRegressionProbe: View {
    let store: RemoteTaskStore
    let driver: TodayDispatchRegressionDriver
    @State private var selectedTab: RegressionProbeTab = .chat
    @State private var composerFocusToken: UInt64 = 0
    @State private var todoFocusTask: Task<Void, Never>?

    var body: some View {
        TabView(selection: $selectedTab) {
            Tab("聊天", systemImage: "bubble.left.and.bubble.right", value: .chat) {
                NavigationStack {
                    Color.clear
                        .safeAreaInset(edge: .bottom) {
                            ClientComposer(
                                text: Binding(get: { store.draft }, set: { store.setDraft($0) }),
                                store: store,
                                prompt: "发消息给 MoMo",
                                focusRequestToken: composerFocusToken,
                                send: {}
                            )
                            .padding(.horizontal, 16)
                            .padding(.vertical, 8)
                        }
                }
            }
            Tab("今日", systemImage: "sun.horizon", value: .today) {
                NavigationStack { Text("今日待办") }
            }
        }
        .onAppear {
            driver.selectToday = { selectedTab = .today }
            driver.dispatchTodo = { draft in
                store.setDraft(draft)
                selectedTab = .chat
                todoFocusTask?.cancel()
                todoFocusTask = Task { @MainActor in
                    try? await Task.sleep(for: .milliseconds(220))
                    guard !Task.isCancelled, selectedTab == .chat else { return }
                    composerFocusToken &+= 1
                }
            }
        }
    }
}

private final class ReproHTTPServer: @unchecked Sendable {
    private let listener: NWListener
    private let queue: DispatchQueue
    private let lock = NSLock()
    let port: UInt16
    var workspaceID = UUID()
    var assistantID = UUID()
    var instanceID = UUID()
    var messagesPayload: [[String: Any]] = []
    var memoriesPayload: [[String: Any]] = []
    private var holdNextCapabilitiesFlag = false
    private var pendingCapabilities: [(@Sendable () -> Void)] = []
    private var holdBriefingEditionFlag = false
    private var pendingBriefingEditions: [(@Sendable () -> Void)] = []
    var todayEditionDayCount = 1
    var todayEditionTodoCount = 1
    var todayEditionReadingCount = 0
    var todayEditionIncludeImages = false
    var briefingImagePayload: Data = Data()
    private var activeConnections: [NWConnection] = []
    private var _requestedPaths: [String] = []
    var requestedPaths: [String] { lock.withLock { _requestedPaths } }

    init() async throws {
        let queue = DispatchQueue(label: "repro.http.server")
        let params = NWParameters.tcp
        params.allowLocalEndpointReuse = true
        let listener = try NWListener(using: params, on: .any)
        final class ServerBox: @unchecked Sendable {
            let lock = NSLock()
            var server: ReproHTTPServer?
        }
        let box = ServerBox()
        let readyPort = try await Self.startListener(listener, queue: queue) { conn in
            if let server = box.lock.withLock({ box.server }) {
                server.handle(conn)
            } else {
                conn.cancel()
            }
        }
        self.queue = queue
        self.listener = listener
        self.port = readyPort
        box.lock.withLock { box.server = self }
    }

    private static func startListener(
        _ listener: NWListener,
        queue: DispatchQueue,
        onConnection: @escaping @Sendable (NWConnection) -> Void
    ) async throws -> UInt16 {
        try await withCheckedThrowingContinuation { cont in
            final class Gate: @unchecked Sendable {
                let lock = NSLock()
                var done = false
            }
            let gate = Gate()
            listener.newConnectionHandler = onConnection
            listener.stateUpdateHandler = { state in
                gate.lock.lock()
                defer { gate.lock.unlock() }
                guard !gate.done else { return }
                switch state {
                case .ready:
                    gate.done = true
                    cont.resume(returning: listener.port?.rawValue ?? 0)
                case .failed(let err):
                    gate.done = true
                    cont.resume(throwing: err)
                default: break
                }
            }
            listener.start(queue: queue)
        }
    }

    func setHoldNextCapabilities(_ hold: Bool) {
        lock.withLock { holdNextCapabilitiesFlag = hold }
    }

    func releaseHeldCapabilities() {
        let waiters = lock.withLock { () -> [(@Sendable () -> Void)] in
            holdNextCapabilitiesFlag = false
            let copy = pendingCapabilities
            pendingCapabilities.removeAll()
            return copy
        }
        for w in waiters { w() }
    }

    func setHoldBriefingEdition(_ hold: Bool) {
        lock.withLock { holdBriefingEditionFlag = hold }
    }

    func releaseHeldBriefingEditions() {
        let waiters = lock.withLock { () -> [(@Sendable () -> Void)] in
            holdBriefingEditionFlag = false
            let copy = pendingBriefingEditions
            pendingBriefingEditions.removeAll()
            return copy
        }
        for w in waiters { w() }
    }

    func stop() {
        releaseHeldCapabilities()
        releaseHeldBriefingEditions()
        listener.cancel()
        let conns = lock.withLock { () -> [NWConnection] in
            let copy = activeConnections
            activeConnections.removeAll()
            return copy
        }
        for c in conns { c.cancel() }
    }

    private func handle(_ conn: NWConnection) {
        lock.withLock { activeConnections.append(conn) }
        conn.start(queue: queue)
        receiveLoop(conn, buffer: Data())
    }

    private func receiveLoop(_ conn: NWConnection, buffer: Data) {
        conn.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [weak self] data, _, isComplete, error in
            guard let self else { return }
            var buf = buffer
            if let data { buf.append(data) }
            while let range = buf.range(of: Data("\r\n\r\n".utf8)) {
                let headerData = buf[..<range.lowerBound]
                let headerStr = String(decoding: headerData, as: UTF8.self)
                let lines = headerStr.components(separatedBy: "\r\n")
                let firstLine = lines.first ?? ""
                let parts = firstLine.split(separator: " ")
                let pathWithQuery = parts.count >= 2 ? String(parts[1]) : "/"
                let split = pathWithQuery.split(separator: "?", maxSplits: 1)
                let path = split.first.map(String.init) ?? "/"
                let query = split.count > 1 ? String(split[1]) : ""
                let contentLength = lines.dropFirst().compactMap { line -> Int? in
                    let kv = line.split(separator: ":", maxSplits: 1)
                    guard kv.count == 2, kv[0].trimmingCharacters(in: .whitespaces).lowercased() == "content-length" else { return nil }
                    return Int(kv[1].trimmingCharacters(in: .whitespaces))
                }.first ?? 0
                let bodyStart = range.upperBound
                let neededEnd = bodyStart + contentLength
                guard buf.count >= neededEnd else { break }
                buf.removeSubrange(..<neededEnd)
                self.route(path: path, query: query, on: conn)
                if path.hasSuffix("/events") { return }
            }
            if isComplete || error != nil {
                conn.cancel()
                return
            }
            self.receiveLoop(conn, buffer: buf)
        }
    }

    private func route(path: String, query: String = "", on conn: NWConnection) {
        lock.withLock { _requestedPaths.append(path) }
        if lock.withLock({ holdNextCapabilitiesFlag }),
           path == "/v1/capabilities"
            || path == "/transport/v1/config"
            || path.hasPrefix("/context/v1/")
            || path.hasPrefix("/momo/v1/") {
            let respond: @Sendable () -> Void = { [weak self] in
                self?.sendJSON(on: conn, status: 503, object: ["error": "held"])
            }
            lock.withLock { pendingCapabilities.append(respond) }
            return
        }
        if path == "/v1/capabilities" {
            sendJSON(on: conn, status: 200, object: [
                "features": [
                    "run_submission": true,
                    "runs_idempotency": ["supported": true, "durable": true, "retention_seconds": 86400]
                ]
            ])
            return
        }
        if path == "/transport/v1/config" {
            sendJSON(on: conn, status: 200, object: ["enabled": false])
            return
        }
        if path == "/context/v1/status" {
            let ws = lock.withLock { workspaceID.uuidString }
            sendJSON(on: conn, status: 200, object: [
                "workspace_id": ws,
                "source_sync": true,
                "memory_writer": "SuperAgent",
                "memory_pending": 0,
                "memory_needs_review": 0
            ])
            return
        }
        if path == "/momo/v1/conversation" {
            let (aid, iid) = lock.withLock { (assistantID.uuidString, instanceID.uuidString) }
            sendJSON(on: conn, status: 200, object: [
                "conversation_id": "conv-repro",
                "session_id": "momo-main-" + aid.lowercased(),
                "assistant_id": aid,
                "instance_id": iid,
                "capabilities": [
                    "shared_conversation": true,
                    "server_owned_completion": true,
                    "durable_steering": true,
                    "independent_chat_while_waiting": true,
                    "system_push": false,
                    "conversation_events": true,
                    "message_idempotency": ["supported": true, "durable": true, "retention_seconds": 86400]
                ]
            ])
            return
        }
        if path == "/momo/v1/conversation/snapshot" {
            let msgs = lock.withLock { messagesPayload }
            sendJSON(on: conn, status: 200, object: [
                "conversation_id": "conv-repro",
                "cursor": msgs.count,
                "messages": [
                    "data": msgs,
                    "next_cursor": msgs.first?["seq"] ?? 0,
                    "has_more": false
                ],
                "runs": [],
                "background_work": [],
                "message_states": [:]
            ])
            return
        }
        if path.hasSuffix("/messages") {
            let msgs = lock.withLock { messagesPayload }
            sendJSON(on: conn, status: 200, object: ["data": msgs, "next_cursor": msgs.count, "has_more": false])
            return
        }
        if path.hasSuffix("/runs") {
            sendJSON(on: conn, status: 200, object: ["data": [], "background_work": [], "message_states": [:], "next_cursor": 0, "has_more": false])
            return
        }
        if path.hasSuffix("/subscribe") || path.hasSuffix("/events") {
            let payload = #"{"conversation_id":"conv-repro","kind":"ready","head_cursor":\#(lock.withLock { messagesPayload.count })}"#
            let header = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\ndata: \(payload)\n\n: heartbeat\n\n"
            conn.send(content: Data(header.utf8), completion: .contentProcessed { _ in })
            return
        }
        if path == "/context/v1/memories" {
            let (ws, items) = lock.withLock { (workspaceID.uuidString, memoriesPayload) }
            sendJSON(on: conn, status: 200, object: [
                "workspace_id": ws,
                "revision": 1,
                "items": items,
                "next_cursor": NSNull()
            ])
            return
        }
        if path == "/context/v1/sources" {
            sendJSON(on: conn, status: 200, object: ["revision": 1, "items": [], "next_cursor": NSNull()])
            return
        }
        if path.hasPrefix("/momo/v1/briefing/reading/image/") {
            let body = lock.withLock { briefingImagePayload }
            let header = "HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: \(body.count)\r\n\r\n"
            var payload = Data(header.utf8)
            payload.append(body)
            conn.send(content: payload, completion: .contentProcessed { _ in })
            return
        }
        if path == "/momo/v1/briefing/edition" {
            let requestedDay: String? = query
                .split(separator: "&")
                .compactMap { pair -> String? in
                    let kv = pair.split(separator: "=", maxSplits: 1)
                    guard kv.count == 2, kv[0] == "day" else { return nil }
                    return String(kv[1]).removingPercentEncoding
                }
                .first
            let respond: @Sendable () -> Void = { [weak self] in
                guard let self else { return }
                let (dayCount, todoCount, readingCount, includeImages) = self.lock.withLock {
                    (self.todayEditionDayCount, self.todayEditionTodoCount, self.todayEditionReadingCount, self.todayEditionIncludeImages)
                }
                let now = Int(Date().timeIntervalSince1970)
                let formatter = DateFormatter()
                formatter.calendar = Calendar(identifier: .gregorian)
                formatter.locale = Locale(identifier: "en_US_POSIX")
                formatter.dateFormat = "yyyy-MM-dd"
                let baseDate = formatter.date(from: "2026-12-08") ?? Date()
                var days: [String] = []
                var summaries: [[String: Any]] = []
                for offset in 0..<max(1, dayCount) {
                    let d = Calendar(identifier: .gregorian).date(byAdding: .day, value: -offset, to: baseDate) ?? baseDate
                    let dayStr = formatter.string(from: d)
                    days.append(dayStr)
                    summaries.append([
                        "day": dayStr,
                        "has_briefing": true,
                        "reading_count": readingCount,
                        "preview": "今日简报 \(dayStr)",
                        "generated_at": now - offset * 86400
                    ])
                }
                let latestDay = requestedDay ?? days.first ?? "2026-12-08"
                let todos: [[String: Any]] = (0..<max(1, todoCount)).map { idx in
                    [
                        "id": "t-\(latestDay)-\(idx)",
                        "day": latestDay,
                        "title": "待办事项 \(idx)：核对推进节奏与核心边界",
                        "detail": "确认上下游依赖与验证指标，避免阻塞下一阶段发布。",
                        "category": idx.isMultiple(of: 2) ? "work" : "life",
                        "status": "confirmed",
                        "completed": idx >= todoCount - 2
                    ]
                }
                let readingItems: [[String: Any]] = (0..<max(0, readingCount)).map { idx in
                    var dict: [String: Any] = [
                        "id": "r-\(latestDay)-\(idx)",
                        "day": latestDay,
                        "title": "延伸阅读文章 \(idx)：深入理解移动系统性能与并发架构",
                        "source": "Engineering Weekly",
                        "url": "https://example.com/article-\(latestDay)-\(idx)",
                        "hook": "为什么移动端的布局反馈环与主线程图片分类会导致滑动掉帧（\(latestDay) #\(idx)）",
                        "reason": "与你近期关注的 iOS / watchOS 稳定性排查高度相关",
                        "topic_slug": "systems-\(idx)",
                        "minutes": 6,
                        "opened": false
                    ]
                    if includeImages {
                        dict["image_file"] = "cover-\(latestDay)-\(idx).jpg"
                    }
                    return dict
                }
                let markdown = """
                # 晨间简报 · \(latestDay)

                ## 状态与节律
                今天整体推进节奏紧凑，重点围绕手表录音稳定性、iPhone 切换流畅度与真机验证展开。

                ## 今日脉络
                - **手表录音可靠性** · 已定位并修复后台音频中断与历史回执对账风暴两个根因。
                - **移动端交互性能** · 正在核对今日刊与转录标签切换期间的布局与异步刷新路径。
                - **发布与交付** · 保持正常提交历史，完成真机安装与自动化回归校验。
                """
                self.sendJSON(on: conn, status: 200, object: [
                    "day": latestDay,
                    "briefing_markdown": markdown,
                    "briefing_generated_at": now,
                    "todos_updated_at": now,
                    "updated_at": now,
                    "reading": [
                        "day": latestDay,
                        "status": readingItems.isEmpty ? "empty" : "ready",
                        "generated_at": now,
                        "items": readingItems,
                        "generating": false
                    ],
                    "todos": todos,
                    "todos_generating": false,
                    "available_days": days,
                    "edition_summaries": summaries
                ])
            }
            if lock.withLock({ holdBriefingEditionFlag }) {
                lock.withLock { pendingBriefingEditions.append(respond) }
            } else {
                respond()
            }
            return
        }
        if path == "/momo/v1/briefing/editions" {
            sendJSON(on: conn, status: 200, object: ["editions": []])
            return
        }
        if path.hasPrefix("/momo/v1/briefing") {
            let now = Int(Date().timeIntervalSince1970)
            sendJSON(on: conn, status: 200, object: ["day": "2026-12-07", "status": "empty", "generated_at": now, "items": [], "generating": false])
            return
        }
        if path == "/transport/v1/config" {
            sendJSON(on: conn, status: 200, object: ["enabled": false])
            return
        }
        sendJSON(on: conn, status: 200, object: [:])
    }

    private func sendJSON(on conn: NWConnection, status: Int, object: Any) {
        let body = (try? JSONSerialization.data(withJSONObject: object)) ?? Data("{}".utf8)
        let header = "HTTP/1.1 \(status) OK\r\nContent-Type: application/json\r\nContent-Length: \(body.count)\r\n\r\n"
        var payload = Data(header.utf8)
        payload.append(body)
        conn.send(content: payload, completion: .contentProcessed { _ in })
    }
}

@MainActor
private final class MainThreadFrameProbe: NSObject {
    private var displayLink: CADisplayLink?
    private var observer: CFRunLoopObserver?
    private var lastFrameTS: CFTimeInterval = 0
    private var turnStartTS: CFTimeInterval = 0
    private var startCPU: UInt64 = 0
    var frameDeltasMs: [Double] = []
    var busyTurnsMs: [Double] = []

    func start() {
        lastFrameTS = 0
        frameDeltasMs.removeAll()
        busyTurnsMs.removeAll()
        startCPU = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID)
        let link = CADisplayLink(target: self, selector: #selector(tick(_:)))
        link.add(to: .main, forMode: .common)
        displayLink = link

        let activities: CFRunLoopActivity = [.beforeTimers, .afterWaiting, .beforeWaiting]
        let obs = CFRunLoopObserverCreateWithHandler(kCFAllocatorDefault, activities.rawValue, true, 0) { [weak self] _, activity in
            guard let self else { return }
            let t = CFAbsoluteTimeGetCurrent()
            if activity.contains(.beforeTimers) || activity.contains(.afterWaiting) {
                if self.turnStartTS == 0 { self.turnStartTS = t }
            } else if activity.contains(.beforeWaiting), self.turnStartTS > 0 {
                self.busyTurnsMs.append((t - self.turnStartTS) * 1000.0)
                self.turnStartTS = 0
            }
        }
        if let obs {
            CFRunLoopAddObserver(CFRunLoopGetMain(), obs, .commonModes)
            observer = obs
        }
    }

    @objc private func tick(_ link: CADisplayLink) {
        if lastFrameTS > 0 {
            frameDeltasMs.append((link.timestamp - lastFrameTS) * 1000.0)
        }
        lastFrameTS = link.timestamp
    }

    func stopAndReset() -> (maxFrameMs: Double, drops33: Int, drops100: Int, maxTurnMs: Double, turns16: Int, frameCount: Int, cpuMs: Double) {
        let cpuNs = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID) &- startCPU
        displayLink?.invalidate()
        displayLink = nil
        if let obs = observer {
            CFRunLoopRemoveObserver(CFRunLoopGetMain(), obs, .commonModes)
            observer = nil
        }
        let maxFrame = frameDeltasMs.max() ?? 0
        let d33 = frameDeltasMs.filter { $0 > 33.4 }.count
        let d100 = frameDeltasMs.filter { $0 > 100.0 }.count
        let maxTurn = busyTurnsMs.max() ?? 0
        let t16 = busyTurnsMs.filter { $0 > 16.7 }.count
        let count = frameDeltasMs.count
        frameDeltasMs.removeAll()
        busyTurnsMs.removeAll()
        turnStartTS = 0
        lastFrameTS = 0
        return (maxFrame, d33, d100, maxTurn, t16, count, Double(cpuNs) / 1_000_000.0)
    }
}

@MainActor
final class ChatComposerAndTodayTabTests: XCTestCase {
    private func activeWindow() throws -> (window: UIWindow, originalRoot: UIViewController?) {
        let scene = UIApplication.shared.connectedScenes
            .compactMap { $0 as? UIWindowScene }
            .first
        if let scene, let key = scene.keyWindow {
            return (key, key.rootViewController)
        }
        if let scene {
            let win = UIWindow(windowScene: scene)
            win.frame = scene.coordinateSpace.bounds
            return (win, nil)
        }
        throw XCTSkip("No UIWindowScene available")
    }

    private func makeFixtureRuntime(messages: [[String: Any]] = []) async throws -> (root: URL, runtime: PhoneRuntime, server: ReproHTTPServer, instanceID: UUID) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("Repro-\(UUID())")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let deviceID = UUID()
        let workspaceID = UUID(), assistantID = UUID(), instanceID = UUID()
        let server = try await ReproHTTPServer()
        server.workspaceID = workspaceID
        server.assistantID = assistantID
        server.instanceID = instanceID
        server.messagesPayload = messages

        let archive = try ArchiveStore(rootURL: root.appendingPathComponent("archive"), receiverDeviceID: deviceID)
        let controls = try ControlInbox(directory: root.appendingPathComponent("controls"))
        let identity = ReceiverIdentity(messageID: archive.libraryInstanceID, receiverDeviceID: deviceID, libraryInstanceID: archive.libraryInstanceID)
        let receiver = PhoneReceiveCoordinator(archive: archive, controls: controls, identity: identity)
        let remoteDir = root.appendingPathComponent("remote")
        let agent = try PhoneRemoteAgent(directory: remoteDir, archive: archive, deviceID: deviceID)
        agent.advanceSetup(.completed)
        let connJSON = """
        {"workspace_id":"\(workspaceID.uuidString)","assistant_id":"\(assistantID.uuidString)","instance_id":"\(instanceID.uuidString)","base_url":"http://127.0.0.1:\(server.port)","data_url":"http://127.0.0.1:\(server.port)/context"}
        """
        let connected = await agent.connect(configuration: connJSON, credential: "repro-secret")
        XCTAssertTrue(connected)
        agent.advanceSetup(.completed)
        let runtime = try PhoneRuntime(archive: archive, remoteAgent: agent, playback: AudioPlaybackController(archive: archive), receiver: receiver, transport: nil, deviceID: deviceID)
        return (root, runtime, server, instanceID)
    }

    private func cleanup(root: URL, server: ReproHTTPServer, instanceID: UUID) {
        server.stop()
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: "MoMoAgent.MacConnection",
            kSecAttrAccount as String: instanceID.uuidString
        ]
        SecItemDelete(query as CFDictionary)
        try? FileManager.default.removeItem(at: root)
    }

    private func pump(_ seconds: TimeInterval = 0.05) {
        RunLoop.main.run(until: Date().addingTimeInterval(seconds))
    }

    private func findSubview<T: UIView>(ofType type: T.Type, in root: UIView) -> T? {
        if let match = root as? T { return match }
        for child in root.subviews {
            if let found = findSubview(ofType: type, in: child) { return found }
        }
        return nil
    }

    func testBug1_ChineseIMEAndMiddleInsertionInPhoneRemoteView() async throws {
        let sampleMessages: [[String: Any]] = [
            ["id": "u1", "seq": 1, "role": "user", "content": "早安", "created_at": 100.0],
            ["id": "a1", "seq": 2, "role": "assistant", "content": "早安，今天有什么安排？", "created_at": 101.0]
        ]
        for (label, msgs) in [("empty", [[String: Any]]()), ("with-history", sampleMessages)] {
            let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: msgs)
            let (window, origRoot) = try activeWindow()
            defer {
                window.rootViewController = origRoot
                cleanup(root: root, server: server, instanceID: instanceID)
            }
            let agent = runtime.remoteAgent
            let store = try XCTUnwrap(agent.store)
            if !msgs.isEmpty {
                store.foreground()
                for _ in 0..<40 {
                    if store.messages.count == msgs.count { break }
                    try await Task.sleep(for: .milliseconds(50))
                }
                XCTAssertEqual(store.messages.count, msgs.count, "\(label): messages failed to load, failure=\(String(describing: store.failure)), paths=\(server.requestedPaths)")
                XCTAssertFalse(store.isEmpty, "\(label): expected non-empty conversation")
            }

            let view = PhoneRemoteView(agent: agent, openSettings: {}, library: runtime.library, openLibrary: {})
            let host = UIHostingController(rootView: view.environment(runtime.remoteAgent).environment(runtime.uploader))
            window.rootViewController = host
            window.makeKeyAndVisible()
            host.view.layoutIfNeeded()
            try await Task.sleep(for: .milliseconds(400))

            if !msgs.isEmpty {
                XCTAssertNotNil(findSubview(ofType: WKWebView.self, in: host.view), "\(label): expected ChatRendererView WKWebView")
            }

            let composer = try XCTUnwrap(findSubview(ofType: ComposerUITextView.self, in: host.view), "\(label): missing ComposerUITextView")
            XCTAssertTrue(composer.becomeFirstResponder(), "\(label): composer must become first responder")
            try await Task.sleep(for: .milliseconds(350))

            server.setHoldNextCapabilities(true)
            let probeTask = agent.connectionManager.request(.manual)
            try await Task.sleep(for: .milliseconds(50))
            XCTAssertEqual(agent.connectionManager.state, .checking, "\(label): expected .checking")

            composer.setMarkedText("ni", selectedRange: NSRange(location: 2, length: 0))
            try await Task.sleep(for: .milliseconds(50))
            XCTAssertNotNil(composer.markedTextRange, "\(label): markedTextRange dropped while checking")
            XCTAssertEqual(composer.text, "ni", "\(label): marked text lost while checking")

            server.releaseHeldCapabilities()
            await probeTask?.value
            if agent.connectionManager.state != .ready {
                let retryTask = agent.connectionManager.request(.manual)
                await retryTask?.value
            }
            XCTAssertEqual(agent.connectionManager.state, .ready, "\(label): expected .ready, failure=\(String(describing: agent.failure)), paths=\(server.requestedPaths)")
            XCTAssertNotNil(composer.markedTextRange, "\(label): markedTextRange dropped when connection transitioned to .ready")
            XCTAssertTrue(composer.isFirstResponder, "\(label): firstResponder lost on .ready transition")

            composer.setMarkedText("nihao", selectedRange: NSRange(location: 5, length: 0))
            try await Task.sleep(for: .milliseconds(50))
            composer.insertText("你好")
            try await Task.sleep(for: .milliseconds(50))
            XCTAssertNil(composer.markedTextRange)
            XCTAssertEqual(composer.text, "你好", "\(label): Pinyin commit failed")
            XCTAssertEqual(store.draft, "你好", "\(label): store draft did not sync")

            // Move cursor between "你" and "好" and insert Chinese via IME while .ready
            composer.selectedRange = NSRange(location: 1, length: 0)
            try await Task.sleep(for: .milliseconds(50))
            XCTAssertEqual(composer.selectedRange, NSRange(location: 1, length: 0), "\(label): cursor moved away from middle")
            composer.setMarkedText("hen", selectedRange: NSRange(location: 3, length: 0))
            try await Task.sleep(for: .milliseconds(50))
            XCTAssertEqual(composer.text, "你hen好", "\(label): middle marked text failed")
            XCTAssertNotNil(composer.markedTextRange, "\(label): middle markedTextRange lost")
            composer.insertText("很")
            try await Task.sleep(for: .milliseconds(50))
            XCTAssertEqual(composer.text, "你很好", "\(label): middle insertion failed")
            XCTAssertEqual(composer.selectedRange, NSRange(location: 2, length: 0), "\(label): cursor after middle insertion wrong")
            XCTAssertEqual(store.draft, "你很好")
        }
    }


    func testComposerMiddleTapAcrossFullPillHeightAndShrinkTransition() async throws {
        let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: [])
        let (window, origRoot) = try activeWindow()
        defer {
            window.rootViewController = origRoot
            cleanup(root: root, server: server, instanceID: instanceID)
        }
        let host = UIHostingController(rootView: PhoneRootView(runtime: runtime).environment(\.scenePhase, .active))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(120))

        let composer = try XCTUnwrap(findSubview(ofType: ComposerUITextView.self, in: window))
        XCTAssertTrue(composer.becomeFirstResponder())
        composer.insertText("你好")
        composer.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(120))

        XCTAssertEqual(composer.contentOffset.y, 0, accuracy: 0.5)
        let insetSum = composer.textContainerInset.top + composer.textContainerInset.bottom
            + ceil((composer.font ?? .systemFont(ofSize: 17)).lineHeight)
        XCTAssertLessThanOrEqual(insetSum, composer.minBoxHeight + 0.5)

        let caret1 = composer.caretRect(for: try XCTUnwrap(composer.position(from: composer.beginningOfDocument, offset: 1)))
        // Stock TextKit 1 UITextView maps taps anywhere across the character line height cleanly between 你 and 好.
        for y in [caret1.minY + 1, caret1.midY, caret1.maxY - 1] {
            let pos = try XCTUnwrap(composer.closestPosition(to: CGPoint(x: caret1.midX, y: y)))
            let off = composer.offset(from: composer.beginningOfDocument, to: pos)
            XCTAssertEqual(off, 1, "Expected middle offset 1 at y=\(y), got \(off)")
        }
        // Taps far to the right of text still place caret at end.
        let rightPos = try XCTUnwrap(composer.closestPosition(to: CGPoint(x: 140, y: caret1.midY)))
        XCTAssertEqual(composer.offset(from: composer.beginningOfDocument, to: rightPos), 2)

        // Expand to multiple lines and shrink back to 1 line: even before SwiftUI async shrink completes,
        // tapping at bounds.midY between characters must still select offset 1.
        composer.text = "第一行测试长文本自动换行\n第二行"
        composer.delegate?.textViewDidChange?(composer)
        composer.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(120))
        XCTAssertGreaterThan(composer.bounds.height, 48)

        composer.unmarkText()
        composer.text = "你好"
        composer.delegate?.textViewDidChange?(composer)
        composer.layoutIfNeeded()
        let immediatePos = try XCTUnwrap(composer.closestPosition(to: CGPoint(x: caret1.midX, y: composer.bounds.midY)))
        XCTAssertEqual(composer.offset(from: composer.beginningOfDocument, to: immediatePos), 1)
    }

    func testChineseIMECompositionResistsExternalRevisionAndStoreSwap() async throws {
        let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: [])
        let (window, origRoot) = try activeWindow()
        defer {
            window.rootViewController = origRoot
            cleanup(root: root, server: server, instanceID: instanceID)
        }
        let host = UIHostingController(rootView: PhoneRootView(runtime: runtime).environment(\.scenePhase, .active))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(120))

        let composer = try XCTUnwrap(findSubview(ofType: ComposerUITextView.self, in: window))
        let store = try XCTUnwrap(runtime.remoteAgent.store)
        let controller = NativeComposerController()
        controller.attach(composer)

        XCTAssertTrue(composer.becomeFirstResponder())
        composer.insertText("你好")
        XCTAssertEqual(store.draft, "你好")

        // Place cursor in the middle and start Chinese Pinyin composition; verify focus(moveCaretToEnd: true)
        // while already editing preserves active composition & caret instead of jumping to the end.
        composer.selectedRange = NSRange(location: 1, length: 0)
        composer.setMarkedText("hen", selectedRange: NSRange(location: 3, length: 0))
        controller.focus(moveCaretToEnd: true)
        XCTAssertEqual(composer.selectedRange, NSRange(location: 4, length: 0))
        XCTAssertEqual(composer.markedTextRange.flatMap { composer.text(in: $0) }, "hen")

        composer.insertText("很")
        try await Task.sleep(for: .milliseconds(80))
        XCTAssertEqual(composer.text, "你很好")
        XCTAssertEqual(store.draft, "你很好")

        // Verify middle cursor is preserved if already focused without marked text too.
        composer.selectedRange = NSRange(location: 1, length: 0)
        controller.focus(moveCaretToEnd: true)
        XCTAssertEqual(composer.selectedRange, NSRange(location: 1, length: 0))

        // Verify ending editing with active marked text cleanly unmarks & commits.
        composer.setMarkedText("ma", selectedRange: NSRange(location: 2, length: 0))
        XCTAssertNotNil(composer.markedTextRange)
        composer.delegate?.textViewDidEndEditing?(composer)
        XCTAssertNil(composer.markedTextRange)
        XCTAssertEqual(store.draft, "你ma很好")

        // Verify non-divergent externalRevision bump does NOT wipe active markedTextRange,
        // while store replacement with matching externalRevision == 0 DOES sync saved draft.
        let (root2, runtime2, server2, instanceID2) = try await makeFixtureRuntime(messages: [])
        defer { cleanup(root: root2, server: server2, instanceID: instanceID2) }
        let store2 = try XCTUnwrap(runtime2.remoteAgent.store)
        store2.setDraft("跨会话保留草稿")

        let isolatedController = NativeComposerController()
        let bar = NativeChatComposerBarView(store: store, controller: isolatedController, onSend: {})
        let vc = UIViewController()
        bar.translatesAutoresizingMaskIntoConstraints = false
        vc.view.addSubview(bar)
        NSLayoutConstraint.activate([
            bar.leadingAnchor.constraint(equalTo: vc.view.leadingAnchor, constant: 16),
            bar.trailingAnchor.constraint(equalTo: vc.view.trailingAnchor, constant: -16),
            bar.bottomAnchor.constraint(equalTo: vc.view.safeAreaLayoutGuide.bottomAnchor, constant: -8),
        ])
        window.rootViewController = vc
        window.makeKeyAndVisible()
        vc.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(50))

        let tv = bar.textView
        store.setDraft("你好")
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(tv.text, "你好")

        // Bump revision without changing committed text while user is composing Pinyin in the middle
        // (e.g. attaching a recording reference mid-syllable).
        tv.selectedRange = NSRange(location: 1, length: 0)
        tv.setMarkedText("hen", selectedRange: NSRange(location: 3, length: 0))
        let recAttachment = AgentAttachment(
            name: "录音 · 10:00–10:05",
            kind: .document,
            mediaType: "application/vnd.momo.recording-reference",
            byteCount: 0,
            recording: .init(
                libraryID: UUID(),
                sessions: [.init(sessionID: UUID(), version: 1, generation: 0, spanIDs: [UUID()])]
            )
        )
        try store.setRecordingAttachment(recAttachment)
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(tv.text, "你hen好", "Non-divergent revision bump must never wipe active Chinese Pinyin")
        XCTAssertEqual(tv.markedTextRange.flatMap { tv.text(in: $0) }, "hen")

        // Swap store when view is cleared picks up saved draft from store2.
        tv.unmarkText()
        tv.text = ""
        bar.updateConfiguration(store: store2, controller: isolatedController, onSend: {})
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(tv.text, "跨会话保留草稿")

        // Explicit divergent revision replacement cleanly unmarks active IME and loads the external text.
        tv.setMarkedText("ma", selectedRange: NSRange(location: 2, length: 0))
        store2.setDraft("来自今日待办")
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertNil(tv.markedTextRange)
        XCTAssertEqual(tv.text, "来自今日待办")
    }

    func testTodayConnectingTabBarEdgesAndCenterHitTabBarWithoutFallingThrough() async throws {
        let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: [])
        let (window, origRoot) = try activeWindow()
        defer {
            window.rootViewController = origRoot
            cleanup(root: root, server: server, instanceID: instanceID)
        }
        setenv("MOMO_UI_TEST_INITIAL_TAB", "today", 1)
        defer { unsetenv("MOMO_UI_TEST_INITIAL_TAB") }

        await runtime.remoteAgent.interestReading.refresh(minimumInterval: 0)
        server.setHoldNextCapabilities(true)
        runtime.remoteAgent.connectionManager.reset()
        let fgTask = Task { await runtime.foreground() }
        for _ in 0..<80 {
            if runtime.remoteAgent.connectionManager.state == .checking { break }
            try await Task.sleep(for: .milliseconds(25))
        }
        let host = UIHostingController(rootView: PhoneRootView(runtime: runtime).environment(\.scenePhase, .active))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(250))

        XCTAssertEqual(runtime.remoteAgent.connectionManager.state, .checking)
        let tabBar = try XCTUnwrap(findSubview(ofType: UITabBar.self, in: window))
        let tabBarWinFrame = tabBar.convert(tabBar.bounds, to: window)
        let scrollHostTypeName = "PlatformGroupContainer"

        // Center of "聊天" tab button still hits native _UITabButton directly.
        let centerHit = try XCTUnwrap(window.hitTest(CGPoint(x: 74, y: tabBarWinFrame.minY + 28), with: nil))
        XCTAssertTrue(centerHit.isDescendant(of: tabBar), "Center hit must stay on native UITabBar control")

        // Left gutter, pill border, and bottom safe-area margin beneath "聊天" must NEVER fall through
        // to Today's HostingScrollView PlatformGroupContainer.
        for pt in [
            CGPoint(x: 10, y: tabBarWinFrame.minY + 28),
            CGPoint(x: 24, y: tabBarWinFrame.minY + 28),
            CGPoint(x: 74, y: window.bounds.maxY - 16),
            CGPoint(x: 74, y: window.bounds.maxY - 6)
        ] {
            let hit = try XCTUnwrap(window.hitTest(pt, with: nil), "Expected non-nil hit at \(pt)")
            XCTAssertFalse(String(describing: type(of: hit)).contains(scrollHostTypeName),
                           "Bottom tab bar zone \(pt) fell through to Today scroll view: \(hit)")
        }

        // Above the tab bar, Today scroll content remains normally hit-testable.
        let contentHit = try XCTUnwrap(window.hitTest(CGPoint(x: 180, y: tabBarWinFrame.minY - 40), with: nil))
        XCTAssertFalse(contentHit.isDescendant(of: tabBar))

        server.releaseHeldCapabilities()
        await fgTask.value
    }

    func testConnectingTabSwitchesSkipAncillaryRefreshesAndStayResponsive() async throws {
        var sampleMessages: [[String: Any]] = []
        let now = Date().timeIntervalSince1970
        for i in 1...24 {
            sampleMessages.append([
                "id": "m-\(i)",
                "seq": i,
                "role": i.isMultiple(of: 2) ? "assistant" : "user",
                "content": "这是第 \(i) 条历史对话消息，用于验证连接中切换页面时的列表与 WebView 响应性。",
                "created_at": now - Double(30 - i) * 60
            ])
        }
        var sampleMemories: [[String: Any]] = [[
            "id": "mem-briefing",
            "kind": "briefing",
            "basis": "explicit",
            "status": "current",
            "revision": 1,
            "evidence": [],
            "path": "BRIEFING.md",
            "text": "# 晨间简报 · 2026-12-08\n\n## 状态与节律\n今日简报已缓存，离线或连接中仍可直接查看。\n\n## 卡片：核对连接体验\n确认切换标签页不阻塞主线程。\n"
        ]]
        for i in 0..<150 {
            sampleMemories.append([
                "id": "mem-\(i)",
                "kind": "note",
                "basis": "explicit",
                "status": "current",
                "revision": 1,
                "evidence": [],
                "path": "projects/project-\(i % 10)/note-\(i).md",
                "text": "# 笔记 \(i)\n" + String(repeating: "- 记录项目讨论、上下文、承诺与近期动作。\n", count: 16)
            ])
        }

        let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: sampleMessages)
        server.memoriesPayload = sampleMemories
        let (window, origRoot) = try activeWindow()
        defer {
            window.rootViewController = origRoot
            cleanup(root: root, server: server, instanceID: instanceID)
        }

        await runtime.start()
        runtime.leavingForeground()
        await runtime.background()
        try await Task.sleep(for: .milliseconds(50))

        let host = UIHostingController(rootView: PhoneRootView(runtime: runtime).environment(\.scenePhase, .active))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(350))

        for _ in 0..<40 {
            if runtime.remoteAgent.connectionManager.state == .ready { break }
            try await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertEqual(runtime.remoteAgent.connectionManager.state, .ready)

        // Warm Today briefing, memories (including BRIEFING.md fallback), and recent messages while active in .ready
        await runtime.remoteAgent.interestReading.refresh(minimumInterval: 0)
        await runtime.remoteAgent.context?.refreshMemories(minimumInterval: 0)
        for _ in 0..<40 {
            if runtime.remoteAgent.context?.cachedFallbackBriefing != nil,
               (runtime.remoteAgent.store?.messages.count ?? 0) == sampleMessages.count {
                break
            }
            try await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertNotNil(
            runtime.remoteAgent.context?.cachedFallbackBriefing,
            "contextFailure=\(String(describing: runtime.remoteAgent.context?.failure)) memories=\(runtime.remoteAgent.context?.memories.count ?? -1) paths=\(server.requestedPaths)"
        )
        XCTAssertEqual(runtime.remoteAgent.store?.messages.count, sampleMessages.count)

        let probe = MainThreadFrameProbe()
        let tbc = try XCTUnwrap(findViewController(ofType: UITabBarController.self, in: host), "Missing UITabBarController")
        let tabBar = try XCTUnwrap(findSubview(ofType: UITabBar.self, in: window), "Missing UITabBar")

        // Mount & warm all tabs in .ready first
        await switchTabs([1, 2, 3, 0], tbc: tbc, tabBar: tabBar, window: window, probe: nil)

        // Transition into genuine foreground .checking with held /capabilities
        runtime.leavingForeground()
        await runtime.background()
        try await Task.sleep(for: .milliseconds(50))
        server.setHoldNextCapabilities(true)
        runtime.remoteAgent.connectionManager.reset()
        let fgTask = Task { await runtime.foreground() }
        for _ in 0..<80 {
            if runtime.remoteAgent.connectionManager.state == .checking { break }
            try await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertEqual(runtime.remoteAgent.connectionManager.state, .checking)
        try await Task.sleep(for: .milliseconds(100))

        let requestedCountBeforeCheckingSwitches = server.requestedPaths.count
        var visitedSelections: [Int] = []
        var chatVisibleStates: [Bool] = []
        var spinnerSeenDuringChecking = false

        await switchTabs([1, 2, 3, 0, 1, 0], tbc: tbc, tabBar: tabBar, window: window, probe: probe) { target in
            visitedSelections.append(tbc.selectedIndex)
            chatVisibleStates.append(runtime.remoteAgent.notifications.chatVisible)
            if self.findSubview(ofType: UIActivityIndicatorView.self, in: host.view) != nil {
                spinnerSeenDuringChecking = true
            }
            XCTAssertEqual(tbc.selectedIndex, target, "Expected tab switch to land on tab \(target) while .checking")
        }
        let warmSwitchStats = probe.stopAndReset()

        XCTAssertEqual(visitedSelections, [1, 2, 3, 0, 1, 0])
        XCTAssertEqual(chatVisibleStates, [false, false, false, true, false, true],
                       "chatVisible must gate avatar/watch activity off when leaving Chat tab during .checking")
        XCTAssertFalse(spinnerSeenDuringChecking,
                       "Connecting overlay and Today/Memory views must not mount UIActivityIndicatorView spinners while .checking")
        XCTAssertEqual(runtime.remoteAgent.connectionManager.state, .checking)

        let pathsDuringCheckingSwitches = Array(server.requestedPaths.dropFirst(requestedCountBeforeCheckingSwitches))
        for forbiddenPath in [
            "/momo/v1/briefing/edition",
            "/context/v1/memories",
            "/context/v1/status",
            "/context/v1/sources",
            "/context/v1/audio/chunks"
        ] {
            XCTAssertFalse(
                pathsDuringCheckingSwitches.contains { $0.contains(forbiddenPath) },
                "Tab switch while .checking must skip unguarded ancillary refresh \(forbiddenPath); got \(pathsDuringCheckingSwitches)"
            )
        }

        // Verify cached Today content remains backed by cached data & Today remains idle without >16.7ms turns
        if #available(iOS 18.0, *), tbc.tabs.count > 1 { tbc.selectedTab = tbc.tabs[1] }
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertTrue(
            runtime.remoteAgent.interestReading.currentEdition != nil || runtime.remoteAgent.context?.cachedFallbackBriefing != nil,
            "Expected cached Today edition or cachedFallbackBriefing before offline .checking switch"
        )
        XCTAssertNotNil(findSubview(ofType: UIScrollView.self, in: tbc.view),
                        "Expected Today tab scroll container to render cached content while .checking")

        probe.start()
        try await Task.sleep(for: .milliseconds(600))
        let idleTodayStats = probe.stopAndReset()
        XCTAssertEqual(idleTodayStats.turns16, 0, "Idle Today tab while .checking should have 0 main-thread turns >16.7ms, got maxTurn=\(idleTodayStats.maxTurnMs)ms")
        XCTAssertLessThan(warmSwitchStats.maxTurnMs, 200.0, "Warm tab switches while .checking exceeded main-thread responsiveness budget (maxTurn=\(warmSwitchStats.maxTurnMs)ms maxFrame=\(warmSwitchStats.maxFrameMs)ms drops100=\(warmSwitchStats.drops100) cpu=\(warmSwitchStats.cpuMs)ms)")
        XCTAssertEqual(warmSwitchStats.drops100, 0, "Warm tab switches while .checking dropped >=100ms frame(s) (maxFrame=\(warmSwitchStats.maxFrameMs)ms maxTurn=\(warmSwitchStats.maxTurnMs)ms drops33=\(warmSwitchStats.drops33) frames=\(warmSwitchStats.frameCount) cpu=\(warmSwitchStats.cpuMs)ms)")

        if #available(iOS 18.0, *), !tbc.tabs.isEmpty { tbc.selectedTab = tbc.tabs[0] }
        server.releaseHeldCapabilities()
        await fgTask.value
        for _ in 0..<40 {
            if runtime.remoteAgent.connectionManager.state == .ready { break }
            try await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertEqual(runtime.remoteAgent.connectionManager.state, .ready)
    }

    func testChatKeyboardDismissAndConnectingFocusHygiene() async throws {
        final class SyntheticPanGestureRecognizer: UIPanGestureRecognizer {
            var simulatedState: UIGestureRecognizer.State = .possible
            var simulatedTranslation: CGPoint = .zero
            override var state: UIGestureRecognizer.State {
                get { simulatedState }
                set { simulatedState = newValue }
            }
            override func translation(in view: UIView?) -> CGPoint {
                simulatedTranslation
            }
        }

        func collectSubviews<T: UIView>(ofType type: T.Type, in root: UIView) -> [T] {
            var result: [T] = []
            if let match = root as? T { result.append(match) }
            for sub in root.subviews {
                result.append(contentsOf: collectSubviews(ofType: type, in: sub))
            }
            return result
        }

        func hasLayerAnimation(named key: String, in root: CALayer) -> Bool {
            if root.animation(forKey: key) != nil { return true }
            for sub in root.sublayers ?? [] {
                if hasLayerAnimation(named: key, in: sub) { return true }
            }
            return false
        }

        var sampleMessages: [[String: Any]] = []
        let now = Date().timeIntervalSince1970
        for i in 1...24 {
            sampleMessages.append([
                "id": "m-\(i)",
                "seq": i,
                "role": i.isMultiple(of: 2) ? "assistant" : "user",
                "content": "这是第 \(i) 条对话消息，用于验证聊天页键盘收起展开与连接态输入稳定性。",
                "created_at": now - Double(30 - i) * 60
            ])
        }
        let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: sampleMessages)
        let (window, origRoot) = try activeWindow()
        defer {
            window.endEditing(true)
            window.rootViewController = origRoot
            cleanup(root: root, server: server, instanceID: instanceID)
        }

        await runtime.start()
        runtime.leavingForeground()
        await runtime.background()
        try await Task.sleep(for: .milliseconds(50))

        let host = UIHostingController(rootView: PhoneRootView(runtime: runtime).environment(\.scenePhase, .active))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(450))

        for _ in 0..<40 {
            if runtime.remoteAgent.connectionManager.state == .ready,
               (runtime.remoteAgent.store?.messages.count ?? 0) == sampleMessages.count {
                break
            }
            try await Task.sleep(for: .milliseconds(25))
        }
        try await Task.sleep(for: .milliseconds(350))

        let composer = try XCTUnwrap(findSubview(ofType: ComposerUITextView.self, in: host.view))
        let chatWeb = try XCTUnwrap(
            collectSubviews(ofType: WKWebView.self, in: host.view).first(where: \.isUserInteractionEnabled),
            "Expected interactive ChatWKWebView"
        )
        // 1. WKWebView.scrollView must not use .interactive dismiss alongside custom downward pan dismissal.
        XCTAssertEqual(chatWeb.scrollView.keyboardDismissMode, .none)

        let pan = try XCTUnwrap(chatWeb.gestureRecognizers?.compactMap { $0 as? UIPanGestureRecognizer }.first)
        let coordinator = try XCTUnwrap(pan.delegate as? ChatWebCoordinator)

        // 2. Single-shot downward drag dismissal: ignores small jitter, fires once on .changed, never fires on .ended.
        let syntheticPan = SyntheticPanGestureRecognizer()
        XCTAssertTrue(composer.becomeFirstResponder())
        XCTAssertTrue(composer.isFirstResponder)

        syntheticPan.simulatedState = .began
        syntheticPan.simulatedTranslation = .zero
        coordinator.dismissKeyboardOnDrag(syntheticPan)
        XCTAssertTrue(composer.isFirstResponder, ".began must not dismiss")

        syntheticPan.simulatedState = .changed
        syntheticPan.simulatedTranslation = CGPoint(x: 0, y: 10)
        coordinator.dismissKeyboardOnDrag(syntheticPan)
        XCTAssertTrue(composer.isFirstResponder, "Sub-threshold drag must not dismiss")

        syntheticPan.simulatedTranslation = CGPoint(x: 2, y: 24)
        coordinator.dismissKeyboardOnDrag(syntheticPan)
        XCTAssertFalse(composer.isFirstResponder, "Downward drag past threshold must dismiss composer once")

        // If user immediately re-focuses before the drag finishes, subsequent .changed / .ended must NOT kill focus!
        XCTAssertTrue(composer.becomeFirstResponder())
        XCTAssertTrue(composer.isFirstResponder)
        syntheticPan.simulatedTranslation = CGPoint(x: 0, y: 48)
        coordinator.dismissKeyboardOnDrag(syntheticPan)
        XCTAssertTrue(composer.isFirstResponder, "Subsequent .changed frame in same drag must not dismiss again")

        syntheticPan.simulatedState = .ended
        syntheticPan.simulatedTranslation = CGPoint(x: 0, y: 80)
        coordinator.dismissKeyboardOnDrag(syntheticPan)
        XCTAssertTrue(composer.isFirstResponder, ".ended must never dismiss a newly focused composer")

        // Next fresh drag resets cleanly and dismisses once again.
        syntheticPan.simulatedState = .began
        syntheticPan.simulatedTranslation = .zero
        coordinator.dismissKeyboardOnDrag(syntheticPan)
        syntheticPan.simulatedState = .changed
        syntheticPan.simulatedTranslation = CGPoint(x: 0, y: 26)
        coordinator.dismissKeyboardOnDrag(syntheticPan)
        XCTAssertFalse(composer.isFirstResponder, "New drag gesture must dismiss again")
        syntheticPan.simulatedState = .ended
        coordinator.dismissKeyboardOnDrag(syntheticPan)

        // 3. PhoneTabBarEdgeTouchOverlay yields while keyboard is visible and resumes when hidden.
        let tabBar = try XCTUnwrap(findSubview(ofType: UITabBar.self, in: window))
        let tabBarFrame = tabBar.convert(tabBar.bounds, to: window)
        let bottomEdgePoint = CGPoint(x: 74, y: window.bounds.maxY - 6)
        let edgeOverlay = try XCTUnwrap(
            collectSubviews(ofType: UIView.self, in: window).first {
                String(describing: type(of: $0)).contains("PhoneTabBarEdgeTouchView")
            }
        )
        XCTAssertTrue(edgeOverlay.hitTest(edgeOverlay.convert(bottomEdgePoint, from: window), with: nil) === edgeOverlay)
        XCTAssertTrue(composer.becomeFirstResponder())
        try await Task.sleep(for: .milliseconds(350))
        XCTAssertNil(
            edgeOverlay.hitTest(edgeOverlay.convert(bottomEdgePoint, from: window), with: nil),
            "Tab-bar edge overlay must yield while keyboard is visible"
        )
        window.endEditing(true)
        try await Task.sleep(for: .milliseconds(350))
        XCTAssertTrue(
            edgeOverlay.hitTest(edgeOverlay.convert(bottomEdgePoint, from: window), with: nil) === edgeOverlay,
            "Tab-bar edge overlay must resume after keyboard hides (tabBarFrame=\(tabBarFrame))"
        )

        // 4. Connecting state (.checking) mounts Render-Server CABasicAnimation layers and keeps focus/resign fast.
        runtime.leavingForeground()
        await runtime.background()
        try await Task.sleep(for: .milliseconds(50))
        server.setHoldNextCapabilities(true)
        runtime.remoteAgent.connectionManager.reset()
        runtime.remoteAgent.connectionManager.activeRouteKind = .tailnet
        let fgTask = Task { await runtime.foreground() }
        for _ in 0..<80 {
            if runtime.remoteAgent.connectionManager.state == .checking { break }
            try await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertEqual(runtime.remoteAgent.connectionManager.state, .checking)
        try await Task.sleep(for: .milliseconds(350))
        defer {
            window.endEditing(true)
            server.releaseHeldCapabilities()
            _ = fgTask
        }

        XCTAssertTrue(hasLayerAnimation(named: "orbitSpin", in: host.view.layer), "Expected Render-Server orbitSpin CAAnimation")
        XCTAssertTrue(hasLayerAnimation(named: "shimmerSweep", in: host.view.layer), "Expected Render-Server shimmerSweep CAAnimation")
        XCTAssertTrue(hasLayerAnimation(named: "wavePulse", in: host.view.layer), "Expected Render-Server wavePulse CAAnimation")

        let probe = MainThreadFrameProbe()
        var warmResignTurns: [Double] = []
        for cycle in 1...4 {
            XCTAssertTrue(composer.becomeFirstResponder())
            XCTAssertTrue(composer.isFirstResponder)
            try await Task.sleep(for: .milliseconds(350))

            probe.start()
            window.endEditing(true)
            XCTAssertFalse(composer.isFirstResponder)
            try await Task.sleep(for: .milliseconds(350))
            let resignStats = probe.stopAndReset()
            if cycle >= 2 {
                warmResignTurns.append(resignStats.maxTurnMs)
            }
        }
        let maxWarmResignTurn = warmResignTurns.max() ?? 0
        XCTAssertLessThan(
            maxWarmResignTurn,
            45.0,
            "Connecting-state keyboard resign should stay responsive without SwiftUI repeatForever churn (turns=\(warmResignTurns))"
        )

        window.endEditing(true)
        server.releaseHeldCapabilities()
        await fgTask.value
    }

    func testComposerEditingStatePausesAvatarDuringTypingAndResumesAfterBlurSettle() async throws {
        let controller = NativeComposerController()
        controller.avatarPauseDelay = .milliseconds(80)
        controller.avatarResumeSettleDelay = .milliseconds(120)
        let editingState = ComposerEditingState()
        controller.editingState = editingState
        XCTAssertFalse(editingState.isEditing)

        // Focus does NOT pause Avatar synchronously inside textViewDidBeginEditing (avoiding WebKit
        // JS IPC during 3rd-party IME RTIInputSystemSession handshakes).
        controller.handleFocusChange(true, onCompose: {})
        XCTAssertFalse(editingState.isEditing)
        try await Task.sleep(for: .milliseconds(25))
        XCTAssertFalse(editingState.isEditing, "Avatar must wait past the initial IME handshake window")
        try await Task.sleep(for: .milliseconds(90))
        XCTAssertTrue(editingState.isEditing, "Avatar WKWebView must pause once editing settles")

        // Rapid blur -> re-focus within settle window keeps Avatar paused without waking WebKit DisplayLink.
        controller.handleFocusChange(false, onCompose: {})
        try await Task.sleep(for: .milliseconds(40))
        XCTAssertTrue(editingState.isEditing, "Rapid collapse/expand must not bounce Avatar active mid-transition")
        controller.handleFocusChange(true, onCompose: {})
        try await Task.sleep(for: .milliseconds(120))
        XCTAssertTrue(editingState.isEditing)

        // Settled blur resumes Avatar cleanly after the settle window.
        controller.handleFocusChange(false, onCompose: {})
        try await Task.sleep(for: .milliseconds(180))
        XCTAssertFalse(editingState.isEditing, "Avatar must resume once keyboard dismissal settles")
    }

    func testTodayLoadingAndRapidTabSwitchingNeverFreezesMainThread() async throws {
        var sampleMessages: [[String: Any]] = []
        let now = Date().timeIntervalSince1970
        for i in 1...16 {
            sampleMessages.append([
                "id": "m-\(i)",
                "seq": i,
                "role": i.isMultiple(of: 2) ? "assistant" : "user",
                "content": "消息 \(i) 用于模拟真实对话状态。",
                "created_at": now - Double(20 - i) * 60
            ])
        }
        let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: sampleMessages)
        server.todayEditionDayCount = 28
        server.todayEditionTodoCount = 11
        server.todayEditionReadingCount = 2
        server.setHoldBriefingEdition(true)

        let (window, origRoot) = try activeWindow()
        defer {
            window.rootViewController = origRoot
            cleanup(root: root, server: server, instanceID: instanceID)
        }

        // Start runtime first so local archive & remote connection are ready before hosting tabs.
        await runtime.start()
        let host = UIHostingController(rootView: PhoneRootView(runtime: runtime).environment(\.scenePhase, .active))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(400))

        for _ in 0..<40 {
            if runtime.remoteAgent.connectionManager.state == .ready { break }
            try await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertEqual(runtime.remoteAgent.connectionManager.state, .ready)

        let tbc = try XCTUnwrap(findViewController(ofType: UITabBarController.self, in: host), "Missing UITabBarController")
        let tabBar = try XCTUnwrap(findSubview(ofType: UITabBar.self, in: window), "Missing UITabBar")

        // Background watchdog checking main-thread responsiveness every 50ms
        final class WatchdogState: @unchecked Sendable {
            let lock = NSLock()
            var running = true
            var maxStallMs: Double = 0
            var stallsOver300: [Double] = []
            func resetMetrics() {
                lock.withLock {
                    maxStallMs = 0
                    stallsOver300.removeAll()
                }
            }
        }
        let watchdog = WatchdogState()
        let watchdogQueue = DispatchQueue(label: "repro.main.watchdog", qos: .userInteractive)
        watchdogQueue.async {
            while watchdog.lock.withLock({ watchdog.running }) {
                let sem = DispatchSemaphore(value: 0)
                let start = CFAbsoluteTimeGetCurrent()
                DispatchQueue.main.async { sem.signal() }
                let waitResult = sem.wait(timeout: .now() + .seconds(3))
                let elapsedMs = (CFAbsoluteTimeGetCurrent() - start) * 1000.0
                watchdog.lock.withLock {
                    if elapsedMs > watchdog.maxStallMs { watchdog.maxStallMs = elapsedMs }
                    if elapsedMs > 300 { watchdog.stallsOver300.append(elapsedMs) }
                }
                if waitResult == .timedOut {
                    fputs("[REPRO_WATCHDOG] MAIN THREAD FROZEN > 3000ms!\n", stderr)
                }
                Thread.sleep(forTimeInterval: 0.05)
            }
        }
        defer { watchdog.lock.withLock { watchdog.running = false } }

        // Phase 1: Cold-mount Today while /momo/v1/briefing/edition is HELD, switch across all tabs,
        // and release the 28-day edition mid-switch.
        for (idx, target) in [1, 2, 1, 2, 3, 1].enumerated() {
            if #available(iOS 18.0, *), target < tbc.tabs.count {
                tbc.selectedTab = tbc.tabs[target]
            }
            if idx == 2 {
                server.releaseHeldBriefingEditions()
            }
            try await Task.sleep(for: .milliseconds(120))
        }
        try await Task.sleep(for: .milliseconds(350))
        XCTAssertEqual(runtime.remoteAgent.interestReading.availableDays.count, 28)
        XCTAssertEqual(runtime.remoteAgent.interestReading.editionSummaryByDay.count, 28)

        // Phase 2A: Warm human-cadence tab switches across Today(1), Transcripts(2), Memory(3), and Chat(0)
        // while a 28-day Today refresh is actively in-flight and finishes mid-sequence.
        watchdog.resetMetrics()
        let probe = MainThreadFrameProbe()
        server.setHoldBriefingEdition(true)
        runtime.remoteAgent.interestReading.markStale()
        let refreshTaskA = Task { await runtime.remoteAgent.interestReading.refresh(minimumInterval: 0) }
        try await Task.sleep(for: .milliseconds(30))
        var stepCountA = 0
        await switchTabs([2, 1, 2, 0, 1, 2, 3, 0], tbc: tbc, tabBar: tabBar, window: window, probe: probe) { target in
            XCTAssertEqual(tbc.selectedIndex, target)
            stepCountA += 1
            if stepCountA == 3 {
                server.releaseHeldBriefingEditions()
            }
        }
        await refreshTaskA.value
        let warmStats = probe.stopAndReset()
        let (warmMaxStall, warmStallsOver300) = watchdog.lock.withLock { (watchdog.maxStallMs, watchdog.stallsOver300) }

        // Verify Chat WKWebView returned intact and visible (not stranded hidden on UIWindow).
        let chatWebViews = Self.findAllSubviews(ofType: WKWebView.self, in: host.view)
        XCTAssertFalse(chatWebViews.isEmpty, "Expected Chat WKWebViews re-adopted into host hierarchy after returning to Chat tab")
        XCTAssertTrue(chatWebViews.allSatisfy { !$0.isHidden }, "Expected re-adopted Chat WKWebViews to be visible")

        // Phase 2B: Rapid burst tab switching (60ms cadence) while Today refreshes — must never freeze or trigger
        // synchronous WKWebView didMoveToWindow IPC blocks (>150ms).
        watchdog.resetMetrics()
        server.setHoldBriefingEdition(true)
        runtime.remoteAgent.interestReading.markStale()
        let refreshTaskB = Task { await runtime.remoteAgent.interestReading.refresh(minimumInterval: 0) }
        try await Task.sleep(for: .milliseconds(30))
        for (idx, target) in [1, 2, 1, 2, 0, 1, 2, 3, 1, 2, 0].enumerated() {
            if #available(iOS 18.0, *), target < tbc.tabs.count {
                tbc.selectedTab = tbc.tabs[target]
            }
            if idx == 4 {
                server.releaseHeldBriefingEditions()
            }
            try await Task.sleep(for: .milliseconds(60))
        }
        await refreshTaskB.value
        try await Task.sleep(for: .milliseconds(200))
        let (burstMaxStall, burstStallsOver300) = watchdog.lock.withLock { (watchdog.maxStallMs, watchdog.stallsOver300) }
        watchdog.lock.withLock { watchdog.running = false }

        // Switch away to Today before tearing down rootViewController, then confirm zero parked WKWebViews leak on window.
        if #available(iOS 18.0, *), tbc.tabs.count > 1 {
            tbc.selectedTab = tbc.tabs[1]
        }
        try await Task.sleep(for: .milliseconds(80))
        runtime.leavingForeground()
        await runtime.background()
        window.rootViewController = origRoot
        window.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(100))
        let leakedWebViews = window.subviews.filter { $0 is WKWebView }
        XCTAssertTrue(leakedWebViews.isEmpty, "Expected zero parked WKWebViews remaining directly on UIWindow after teardown")

        fputs("[REPRO_WARM] maxWatchdogStallMs=\(warmMaxStall) stallsOver300=\(warmStallsOver300) maxFrameMs=\(warmStats.maxFrameMs) maxTurnMs=\(warmStats.maxTurnMs) drops100=\(warmStats.drops100) cpuMs=\(warmStats.cpuMs)\n", stderr)
        fputs("[REPRO_BURST] maxWatchdogStallMs=\(burstMaxStall) stallsOver300=\(burstStallsOver300)\n", stderr)
        XCTAssertTrue(warmStallsOver300.isEmpty, "Warm Today-loading tab switches had >300ms watchdog stalls: \(warmStallsOver300)")
        XCTAssertLessThan(warmMaxStall, 150.0, "Warm Today-loading tab switches stalled main thread \(warmMaxStall)ms")
        XCTAssertLessThan(warmStats.maxTurnMs, 200.0, "Warm Today-loading tab switches maxTurnMs=\(warmStats.maxTurnMs)ms")
        XCTAssertEqual(warmStats.drops100, 0, "Warm Today-loading tab switches had \(warmStats.drops100) >100ms frame drops (maxFrame=\(warmStats.maxFrameMs)ms)")
        XCTAssertTrue(burstStallsOver300.isEmpty, "Burst Today-loading tab switches had >300ms watchdog stalls: \(burstStallsOver300)")
        XCTAssertLessThan(burstMaxStall, 150.0, "Burst Today-loading tab switches stalled main thread \(burstMaxStall)ms")
    }

    func testTodayVerticalScrollWhileLoadingStaysSmooth() async throws {
        // Generate a realistic 1280x800 JPEG photograph (non-title-card) to exercise cover download,
        // Vision OCR classification, downsampled decode, and vertical scrolling concurrently.
        let renderer = UIGraphicsImageRenderer(size: CGSize(width: 1280, height: 800))
        let syntheticPhoto = renderer.image { ctx in
            let colors = [UIColor(red: 0.18, green: 0.34, blue: 0.48, alpha: 1).cgColor,
                          UIColor(red: 0.86, green: 0.54, blue: 0.32, alpha: 1).cgColor] as CFArray
            if let gradient = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: colors, locations: [0, 1]) {
                ctx.cgContext.drawLinearGradient(gradient, start: .zero, end: CGPoint(x: 1280, y: 800), options: [])
            }
            UIColor.white.withAlphaComponent(0.25).setFill()
            ctx.cgContext.fillEllipse(in: CGRect(x: 240, y: 180, width: 420, height: 420))
        }
        let jpegData = try XCTUnwrap(syntheticPhoto.jpegData(compressionQuality: 0.85))

        let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: [])
        server.todayEditionDayCount = 28
        server.todayEditionTodoCount = 11
        server.todayEditionReadingCount = 4
        server.todayEditionIncludeImages = true
        server.briefingImagePayload = jpegData

        let (window, origRoot) = try activeWindow()
        defer {
            window.rootViewController = origRoot
            cleanup(root: root, server: server, instanceID: instanceID)
        }

        await runtime.start()
        let host = UIHostingController(rootView: PhoneRootView(runtime: runtime).environment(\.scenePhase, .active))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(350))

        for _ in 0..<40 {
            if runtime.remoteAgent.connectionManager.state == .ready { break }
            try await Task.sleep(for: .milliseconds(25))
        }
        XCTAssertEqual(runtime.remoteAgent.connectionManager.state, .ready)

        let tbc = try XCTUnwrap(findViewController(ofType: UITabBarController.self, in: host))
        // Switch to Today tab first and wait for initial layout to populate the vertical ScrollView.
        if #available(iOS 18.0, *), tbc.tabs.count > 1 {
            tbc.selectedTab = tbc.tabs[1]
        }
        for _ in 0..<60 {
            if !runtime.remoteAgent.interestReading.items.isEmpty { break }
            try await Task.sleep(for: .milliseconds(25))
        }
        try await Task.sleep(for: .milliseconds(150))

        // Trigger a fresh Today reload + adjacent-day prefetch + memory sync while actively scrolling vertically!
        server.setHoldBriefingEdition(true)
        runtime.remoteAgent.interestReading.markStale()
        let reloadTask = Task {
            async let today: Void = runtime.remoteAgent.interestReading.refresh(minimumInterval: 0)
            async let mems: Void = runtime.remoteAgent.context?.refreshMemories(minimumInterval: 0) ?? ()
            await today
            await mems
        }

        let probe = MainThreadFrameProbe()
        probe.start()

        // Find the active Today vertical UIScrollView (tallest contentSize.height among visible scroll views)
        let scrollViews = Self.findAllSubviews(ofType: UIScrollView.self, in: host.view)
        let verticalScroll = try XCTUnwrap(
            scrollViews
                .filter { $0.window != nil && !$0.isHidden && $0.bounds.height > 200 && $0.contentSize.height > $0.bounds.height + 50 }
                .max { $0.contentSize.height < $1.contentSize.height },
            "Expected scrollable Today vertical UIScrollView (found=\(scrollViews.map { "\($0.bounds.size)/\($0.contentSize)" }))"
        )

        var maxHeightJump: CGFloat = 0
        var prevContentHeight = verticalScroll.contentSize.height
        // Programmatic setContentOffset does not synthesize UIScrollView gesture phases;
        // mirror SwiftUI's onScrollPhaseChange(.interacting -> .idle) during the active drag window.
        runtime.remoteAgent.interestReading.setVerticalScrolling(true)
        defer { runtime.remoteAgent.interestReading.setVerticalScrolling(false) }
        let totalSteps = 120 // ~1.9s of continuous 60Hz vertical dragging during active load + prefetch + OCR
        for step in 0..<totalSteps {
            if step == 12 {
                server.releaseHeldBriefingEditions()
            }
            let maxY = max(0, verticalScroll.contentSize.height - verticalScroll.bounds.height)
            let progress = Double(step) / Double(max(1, totalSteps - 1))
            let wave = progress < 0.5 ? (progress * 2.0) : ((1.0 - progress) * 2.0)
            let targetY = CGFloat(wave) * maxY
            verticalScroll.setContentOffset(CGPoint(x: 0, y: targetY), animated: false)
            verticalScroll.layoutIfNeeded()
            let curHeight = verticalScroll.contentSize.height
            let delta = abs(curHeight - prevContentHeight)
            if delta > maxHeightJump { maxHeightJump = delta }
            prevContentHeight = curHeight
            try await Task.sleep(for: .milliseconds(16))
        }
        await reloadTask.value
        let stats = probe.stopAndReset()
        runtime.remoteAgent.interestReading.setVerticalScrolling(false)
        // Confirm deferred neighbor-day prefetch still warms cleanly once scrolling settles.
        try await Task.sleep(for: .milliseconds(350))
        runtime.leavingForeground()
        await runtime.background()

        fputs("[REPRO_TODAY_SCROLL] maxFrameMs=\(stats.maxFrameMs) maxTurnMs=\(stats.maxTurnMs) drops33=\(stats.drops33) drops100=\(stats.drops100) cpuMs=\(stats.cpuMs) maxHeightJump=\(maxHeightJump) contentH=\(verticalScroll.contentSize.height)\n", stderr)
        XCTAssertLessThan(maxHeightJump, 1.0, "Today vertical scroll content height jumped \(maxHeightJump)pt during refresh/image arrival")
        XCTAssertEqual(stats.drops100, 0, "Today vertical scroll while loading dropped >100ms frames: maxFrameMs=\(stats.maxFrameMs) drops100=\(stats.drops100)")
        XCTAssertLessThan(stats.maxTurnMs, 45.0, "Today vertical scroll while loading had main-thread turn stall \(stats.maxTurnMs)ms (maxFrameMs=\(stats.maxFrameMs), drops33=\(stats.drops33))")
        XCTAssertLessThan(stats.drops33, 3, "Today vertical scroll while loading had \(stats.drops33) >33ms frame drops (maxFrameMs=\(stats.maxFrameMs))")
    }

    func testChatKeyboardDockedContainerEliminatesSafeAreaInsetAndRecoversZombieSessions() async throws {
        var sampleMessages: [[String: Any]] = []
        let now = Date().timeIntervalSince1970
        for i in 1...16 {
            sampleMessages.append([
                "id": "m-\(i)",
                "seq": i,
                "role": i.isMultiple(of: 2) ? "assistant" : "user",
                "content": "消息 \(i) 用于验证原生 UIKit composerBottomConstraint 聊天键盘架构。",
                "created_at": now - Double(20 - i) * 60
            ])
        }
        let (root, runtime, server, instanceID) = try await makeFixtureRuntime(messages: sampleMessages)
        let (window, origRoot) = try activeWindow()
        defer {
            window.endEditing(true)
            window.rootViewController = origRoot
            cleanup(root: root, server: server, instanceID: instanceID)
        }

        await runtime.start()
        let host = UIHostingController(rootView: PhoneRootView(runtime: runtime).environment(\.scenePhase, .active))
        window.rootViewController = host
        window.makeKeyAndVisible()
        host.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(450))

        let tbc = try XCTUnwrap(findViewController(ofType: UITabBarController.self, in: host))
        let composer = try XCTUnwrap(findSubview(ofType: ComposerUITextView.self, in: host.view))
        let tabBar = try XCTUnwrap(findSubview(ofType: UITabBar.self, in: window))
        let allWebs = Self.findAllSubviews(ofType: WKWebView.self, in: host.view)
        XCTAssertFalse(allWebs.isEmpty)
        for web in allWebs {
            XCTAssertFalse(web.canBecomeFirstResponder, "Read-only chat and avatar WKWebViews must never steal first responder from ComposerUITextView")
        }

        // 1. Verify responder chain routes directly from ComposerUITextView -> NativeChatComposerBarView ->
        //    ChatKeyboardDockedViewController with ZERO UIHostingController and ZERO NavigationStack in between.
        let chainNames = sequence(first: composer as UIResponder) { $0.next }
            .prefix(20)
            .map { String(describing: type(of: $0)) }
        let dockedIndex = try XCTUnwrap(
            chainNames.firstIndex { $0.contains("ChatKeyboardDockedViewController") },
            "Expected ChatKeyboardDockedViewController in composer responder chain: \(chainNames)"
        )
        let prefixBeforeDocked = Array(chainNames.prefix(dockedIndex))
        XCTAssertTrue(
            prefixBeforeDocked.contains { $0.contains("NativeChatComposerBarView") },
            "Expected pure-UIKit NativeChatComposerBarView directly below ChatKeyboardDockedViewController: \(prefixBeforeDocked)"
        )
        XCTAssertFalse(
            prefixBeforeDocked.contains { $0.contains("UIHostingController") || $0.contains("HostingView") },
            "Pure-UIKit composer must have ZERO UIHostingController between ComposerUITextView and ChatKeyboardDockedViewController: \(prefixBeforeDocked)"
        )
        XCTAssertFalse(
            chainNames.contains { $0.contains("NavigationStackHostingController") || $0.contains("UIKitNavigationController") },
            "Chat tab must not wrap PhoneRemoteView in an empty NavigationStack: \(chainNames)"
        )
        XCTAssertNil(composer.textLayoutManager, "ComposerUITextView must run on deterministic TextKit 1 (NSLayoutManager)")

        // 2. Baseline geometry: composer sits cleanly above floating TabBar (no gap, no overlap).
        let tabBarFrame = tabBar.convert(tabBar.bounds, to: window)
        let baselineFrame = composer.convert(composer.bounds, to: window)
        XCTAssertLessThanOrEqual(baselineFrame.maxY, tabBarFrame.minY, "Composer must rest above UITabBar at baseline")
        XCTAssertGreaterThan(baselineFrame.maxY, tabBarFrame.minY - 40, "Baseline composer should sit snugly above UITabBar (composer=\(baselineFrame), tabBar=\(tabBarFrame))")

        // 3. Focus lifts composer via UIKit composerBottomConstraint; tab switch resigns cleanly;
        //    returning to Chat lands back at exact baseline (never stranded with a blank white gap).
        XCTAssertTrue(composer.becomeFirstResponder())
        var focusedFrame = composer.convert(composer.bounds, to: window)
        for _ in 0..<30 {
            try await Task.sleep(for: .milliseconds(50))
            focusedFrame = composer.convert(composer.bounds, to: window)
            if focusedFrame.maxY < baselineFrame.maxY - 120 { break }
        }
        XCTAssertTrue(composer.isFirstResponder)
        XCTAssertLessThan(focusedFrame.maxY, baselineFrame.maxY - 120, "Explicit composerBottomConstraint must lift composer above keyboard (focused=\(focusedFrame), baseline=\(baselineFrame))")

        // Edge touch overlay must yield while composer is first responder.
        let edgeOverlay = try XCTUnwrap(
            Self.findAllSubviews(ofType: UIView.self, in: window).first {
                String(describing: type(of: $0)).contains("PhoneTabBarEdgeTouchView")
            }
        )
        let bottomEdge = CGPoint(x: 74, y: window.bounds.maxY - 6)
        XCTAssertNil(edgeOverlay.hitTest(edgeOverlay.convert(bottomEdge, from: window), with: nil))

        if #available(iOS 18.0, *), tbc.tabs.count > 1 { tbc.selectedTab = tbc.tabs[1] }
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertFalse(composer.isFirstResponder, "Leaving Chat tab must cleanly resign composer before detachment")

        if #available(iOS 18.0, *), tbc.tabs.count > 0 { tbc.selectedTab = tbc.tabs[0] }
        try await Task.sleep(for: .milliseconds(250))
        let returnedFrame = composer.convert(composer.bounds, to: window)
        XCTAssertEqual(returnedFrame.maxY, baselineFrame.maxY, accuracy: 2.0, "Returning to Chat must restore exact baseline without stale blank gap")

        // Re-focus and verify IME commit works cleanly after tab round-trip.
        XCTAssertTrue(composer.becomeFirstResponder())
        try await Task.sleep(for: .milliseconds(200))
        composer.setMarkedText("jiagou", selectedRange: NSRange(location: 6, length: 0))
        composer.insertText("架构重构验证")
        XCTAssertEqual(composer.text, "架构重构验证")
        XCTAssertEqual(runtime.remoteAgent.store?.draft, "架构重构验证")

        // Background notification cleanly resigns active first responder before another app claims 3rd-party IME.
        NotificationCenter.default.post(name: UIApplication.didEnterBackgroundNotification, object: nil)
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertFalse(composer.isFirstResponder, "didEnterBackground must resign active composer cleanly")

        runtime.leavingForeground()
        await runtime.background()

        // 4. Transient 3rd-party IME recycle (didShow 361 -> didHide 0 -> didShow 361, e.g. WeType)
        //    must NEVER trigger auto-resign (zombieResign) or timer-driven reloadInputViews/session resets.
        let isolatedTV = ComposerUITextView(frame: CGRect(x: 0, y: 0, width: 260, height: 44), textContainer: nil)
        let testVC = UIViewController()
        testVC.view.addSubview(isolatedTV)
        window.rootViewController = testVC
        window.makeKeyAndVisible()

        let ctrl = NativeComposerController()
        let editingState = ComposerEditingState()
        ctrl.editingState = editingState
        ctrl.attach(isolatedTV)

        XCTAssertTrue(isolatedTV.becomeFirstResponder())
        ctrl.handleFocusChange(true, onCompose: {})
        XCTAssertFalse(editingState.isEditing, "Avatar pause must not fire synchronously during beginEditing")

        // Software keyboard settles at 361pt -> pauses Avatar cleanly.
        ctrl.handleKeyboardNotification(
            name: "didShow",
            endFrame: CGRect(x: 0, y: window.bounds.maxY - 361, width: window.bounds.width, height: 361),
            isDidShow: true,
            isDidHide: false
        )
        XCTAssertTrue(editingState.isEditing)
        XCTAssertTrue(isolatedTV.isFirstResponder)

        // WeType transient recycle emits didHide while still first responder -> MUST KEEP firstResponder!
        try await Task.sleep(for: .milliseconds(350))
        ctrl.handleKeyboardNotification(
            name: "didHide",
            endFrame: CGRect(x: 0, y: window.bounds.maxY, width: window.bounds.width, height: 0),
            isDidShow: false,
            isDidHide: true
        )
        XCTAssertTrue(isolatedTV.isFirstResponder, "Transient 3rd-party IME didHide must NEVER auto-resign firstResponder")

        // When WeType re-presents 75pt dock bar then 361pt panel, composer stays firstResponder with zero reset churn.
        ctrl.handleKeyboardNotification(
            name: "didShow",
            endFrame: CGRect(x: 0, y: window.bounds.maxY - 75, width: window.bounds.width, height: 75),
            isDidShow: true,
            isDidHide: false
        )
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertTrue(isolatedTV.isFirstResponder)
        ctrl.handleKeyboardNotification(
            name: "didShow",
            endFrame: CGRect(x: 0, y: window.bounds.maxY - 361, width: window.bounds.width, height: 361),
            isDidShow: true,
            isDidHide: false
        )
        XCTAssertTrue(isolatedTV.isFirstResponder)
        ctrl.detach(isolatedTV)
    }

    func testPhoneSourcesReaderOffMainMotionCallbackNeverTrapsSwift6Isolation() async throws {
        final class BackgroundMotionManagerFake: CMMotionActivityManager, @unchecked Sendable {
            override func queryActivityStarting(
                from start: Date,
                to end: Date,
                to queue: OperationQueue,
                withHandler handler: @escaping CMMotionActivityQueryHandler
            ) {
                queue.addOperation {
                    XCTAssertFalse(Thread.isMainThread, "Motion query callback must execute on background utility OperationQueue")
                    handler([], nil)
                }
            }
        }
        let bgQueue = OperationQueue()
        bgQueue.name = "test.phone-sources.motion"
        bgQueue.maxConcurrentOperationCount = 1
        bgQueue.qualityOfService = .utility

        let fake = BackgroundMotionManagerFake()
        let now = Date()
        let records = try await PhoneSourcesReader.queryMergedMotionRecords(
            using: fake,
            queue: bgQueue,
            from: now.addingTimeInterval(-3600),
            to: now
        )
        XCTAssertEqual(records.count, 0)
    }

    func testComposerPasteSurvivesConnectingChurnAndRouteStoreSwap() async throws {
        // 1. ComposerUITextView must stay 100% stock UIKit: TextKit 1 (NSLayoutManager), zero
        //    UIGestureRecognizerDelegate shadowing, zero closestPosition(to:) override, and zero
        //    custom UITapGestureRecognizer attached to the UITextView.
        let tv = ComposerUITextView(frame: CGRect(x: 0, y: 0, width: 260, height: 44), textContainer: nil)
        XCTAssertNil(tv.textLayoutManager, "ComposerUITextView must use TextKit 1 (NSLayoutManager)")
        let simSel = #selector(UIGestureRecognizerDelegate.gestureRecognizer(_:shouldRecognizeSimultaneouslyWith:))
        XCTAssertEqual(
            ComposerUITextView.instanceMethod(for: simSel),
            UITextView.instanceMethod(for: simSel),
            "ComposerUITextView must never shadow UITextView's internal gestureRecognizer(_:shouldRecognizeSimultaneouslyWith:) implementation"
        )
        let closestSel = #selector(UITextInput.closestPosition(to:))
        XCTAssertEqual(
            ComposerUITextView.instanceMethod(for: closestSel),
            UITextView.instanceMethod(for: closestSel),
            "ComposerUITextView must not override UITextView's native closestPosition(to:)"
        )
        let stockTV = UITextView(usingTextLayoutManager: false)
        XCTAssertEqual(
            tv.gestureRecognizers?.count ?? 0,
            stockTV.gestureRecognizers?.count ?? 0,
            "ComposerUITextView must not attach extra custom gesture recognizers"
        )

        let (window, origRoot) = try activeWindow()
        defer { window.rootViewController = origRoot }
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://unsent.invalid")!)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "fixture", assistantID: connection.assistantID)
        let store1 = try RemoteTaskStore(file: folder.appendingPathComponent("tasks.json"), connection: connection, client: client)
        // Advance store1's external revision (simulating a previously sent message in this session).
        store1.setDraft("上一条消息")
        _ = try store1.enqueue()
        XCTAssertGreaterThan(store1.draftExternalRevision, 0)

        let controller = NativeComposerController()
        let bridge = ComposerHostBridge()
        let dockedVC = ChatKeyboardDockedViewController(
            store: store1,
            composerController: controller,
            bridge: bridge,
            content: Text("connecting-v1")
        )
        window.rootViewController = dockedVC
        window.makeKeyAndVisible()
        dockedVC.view.layoutIfNeeded()

        let composer = dockedVC.composerBar.textView
        let initialComposerIdentity = ObjectIdentifier(composer)
        XCTAssertTrue(composer.becomeFirstResponder())

        // 2. Repeated parent content updates, bridge signal changes, AND in-place route rebind
        //    keep the exact same pure-UIKit ComposerUITextView instance alive with zero UIHostingController.
        for tick in 0..<5 {
            bridge.voiceInputEnabled = (tick % 2 == 0)
            dockedVC.update(
                content: Text("connecting-v\(tick + 2)"),
                store: store1,
                composerController: controller,
                bridge: bridge
            )
        }
        let relayConnection = AgentConnection(
            workspaceID: connection.workspaceID,
            assistantID: connection.assistantID,
            instanceID: connection.instanceID,
            baseURL: URL(string: "https://relay-failover.invalid")!,
            network: "relay",
            relayCode: "FAILOVER"
        )
        let relayClient = try AgentClient(baseURL: relayConnection.baseURL, credential: "fixture", assistantID: relayConnection.assistantID)
        try store1.rebindConnection(relayConnection, client: relayClient)
        dockedVC.update(
            content: Text("rebound-relay"),
            store: store1,
            composerController: controller,
            bridge: bridge
        )
        XCTAssertEqual(ObjectIdentifier(dockedVC.composerBar.textView), initialComposerIdentity)

        // 3. Pasting both plain text and rich-text payload into the focused composer commits
        //    cleanly to store1 even with allowsEditingTextAttributes = false.
        let pastedPayload = "连接中粘贴的测试文本 123"
        UIPasteboard.general.string = pastedPayload
        XCTAssertTrue(composer.canPerformAction(#selector(UIResponderStandardEditActions.paste(_:)), withSender: nil))
        composer.paste(nil)
        for _ in 0..<25 {
            if composer.text == pastedPayload { break }
            try await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertEqual(composer.text, pastedPayload)
        XCTAssertEqual(store1.draft, pastedPayload)

        let richSuffix = " 富文本补充"
        let richAttr = NSAttributedString(
            string: richSuffix,
            attributes: [.font: UIFont.boldSystemFont(ofSize: 20)]
        )
        if let rtfData = try? richAttr.data(
            from: NSRange(location: 0, length: richAttr.length),
            documentAttributes: [.documentType: NSAttributedString.DocumentType.rtf]
        ) {
            UIPasteboard.general.setItems([[
                "public.rtf": rtfData,
                "public.utf8-plain-text": richSuffix,
            ]])
            composer.selectedRange = NSRange(location: (composer.text as NSString).length, length: 0)
            composer.paste(nil)
            let expectedCombined = pastedPayload + richSuffix
            for _ in 0..<25 {
                if composer.text == expectedCombined { break }
                try await Task.sleep(for: .milliseconds(20))
            }
            XCTAssertEqual(composer.text, expectedCombined)
            XCTAssertEqual(store1.draft, expectedCombined)
        }

        // 4. Genuine store replacement (e.g. re-pairing with reset externalRevision=0) must
        //    preserve live pasted text and active Chinese IME markedTextRange cleanly.
        let expectedTextBeforeSwap = composer.text ?? ""
        let store2 = try RemoteTaskStore(file: folder.appendingPathComponent("tasks-route2.json"), connection: connection, client: client)
        XCTAssertEqual(store2.draftExternalRevision, 0)
        XCTAssertEqual(store2.draft, "")
        dockedVC.update(
            content: Text("repaired-store2"),
            store: store2,
            composerController: controller,
            bridge: bridge
        )
        dockedVC.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(ObjectIdentifier(dockedVC.composerBar.textView), initialComposerIdentity)
        XCTAssertEqual(composer.text, expectedTextBeforeSwap, "Store swap with reset externalRevision=0 must not erase pasted text")
        XCTAssertEqual(store2.draft, expectedTextBeforeSwap, "Live pasted text must be committed into the replacement RemoteTaskStore")

        // 5. Store swap during active Chinese Pinyin markedTextRange must keep lastSyncedText
        //    aligned with the replacement store's committed draft so ending editing commits it.
        if !composer.isFirstResponder {
            XCTAssertTrue(composer.becomeFirstResponder())
        }
        composer.text = ""
        composer.setMarkedText("nihao", selectedRange: NSRange(location: 5, length: 0))
        XCTAssertNotNil(composer.markedTextRange)
        let store3 = try RemoteTaskStore(file: folder.appendingPathComponent("tasks-route3.json"), connection: connection, client: client)
        dockedVC.update(
            content: Text("repaired-store3"),
            store: store3,
            composerController: controller,
            bridge: bridge
        )
        dockedVC.view.layoutIfNeeded()
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertEqual(composer.text, "nihao")
        XCTAssertEqual(store3.draft, "", "Uncommitted Pinyin must not be prematurely written to store3")
        _ = composer.resignFirstResponder()
        XCTAssertEqual(store3.draft, "nihao", "Ending editing after a mid-IME store swap must still commit the final text to store3")

        store1.flushDraft()
        store2.flushDraft()
        store3.flushDraft()
    }

    func testWeTypeMidBootDockHoldsComposeAndSendPreservesLateArrivingSuffix() async throws {
        let (window, origRoot) = try activeWindow()
        defer { window.rootViewController = origRoot }

        // 1. While WeType is mid-boot at the 75pt accessory dock bar (overlap=75 < 120),
        //    NativeComposerController must hold BOTH onCompose() and Avatar pause until didShow >= 120.
        let tv = ComposerUITextView(frame: CGRect(x: 0, y: 0, width: 260, height: 44), textContainer: nil)
        let hostVC = UIViewController()
        hostVC.view.addSubview(tv)
        window.rootViewController = hostVC
        window.makeKeyAndVisible()

        let controller = NativeComposerController()
        controller.avatarPauseDelay = .milliseconds(80)
        let editingState = ComposerEditingState()
        controller.editingState = editingState
        controller.attach(tv)
        XCTAssertTrue(tv.becomeFirstResponder())

        var composeCalls = 0
        controller.handleFocusChange(true, onCompose: { composeCalls += 1 })
        controller.handleKeyboardNotification(
            name: "didShow",
            endFrame: CGRect(x: 0, y: window.bounds.maxY - 75, width: window.bounds.width, height: 75),
            isDidShow: true,
            isDidHide: false
        )
        try await Task.sleep(for: .milliseconds(420))
        XCTAssertEqual(composeCalls, 0, "onCompose must not fire while WeType is mid-boot at the 75pt dock bar")
        XCTAssertFalse(editingState.isEditing, "Avatar pause must wait until full software keyboard settles")

        // Once WeType finishes booting from 75pt -> 361pt via didChangeFrame (even without a second
        // didShow), BOTH Avatar pause and onCompose fire cleanly once.
        controller.handleKeyboardNotification(
            name: "didChange",
            endFrame: CGRect(x: 0, y: window.bounds.maxY - 361, width: window.bounds.width, height: 361),
            isDidShow: false,
            isDidSettle: true,
            isDidHide: false
        )
        XCTAssertTrue(editingState.isEditing)
        XCTAssertEqual(composeCalls, 1)

        // Hardware/Bluetooth keyboard staying at the 75pt shortcut bar still settles after dockBootMaxWait.
        controller.handleFocusChange(false, onCompose: {})
        controller.resetEditingState()
        controller.dockBootMaxWait = .milliseconds(120)
        var hwComposeCalls = 0
        controller.handleFocusChange(true, onCompose: { hwComposeCalls += 1 })
        controller.handleKeyboardNotification(
            name: "didShow",
            endFrame: CGRect(x: 0, y: window.bounds.maxY - 75, width: window.bounds.width, height: 75),
            isDidShow: true,
            isDidSettle: true,
            isDidHide: false
        )
        try await Task.sleep(for: .milliseconds(550))
        XCTAssertEqual(hwComposeCalls, 1, "Hardware keyboard staying at 75pt dock must still settle onCompose after dockBootMaxWait")
        XCTAssertTrue(editingState.isEditing, "Hardware keyboard staying at 75pt dock must still pause Avatar after dockBootMaxWait")
        controller.detach(tv)

        // 2. When a trailing sentence arrives into textView during Send (e.g. WeType fast-typing XPC
        //    landing mid-send), NativeChatComposerBarView must preserve that trailing suffix instead
        //    of wiping textView.text to "".
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let connection = AgentConnection(workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
                                         baseURL: URL(string: "https://unsent.invalid")!)
        let client = try AgentClient(baseURL: connection.baseURL, credential: "fixture", assistantID: connection.assistantID)
        let store = try RemoteTaskStore(file: folder.appendingPathComponent("tasks.json"), connection: connection, client: client)

        let barController = NativeComposerController()
        let bridge = ComposerHostBridge()
        var barRef: NativeChatComposerBarView?
        let bar = NativeChatComposerBarView(
            store: store,
            controller: barController,
            bridge: bridge,
            onSend: {
                _ = try? store.enqueue()
                // Simulate late-arriving WeType insertText appending sentence #2 before send clear runs.
                barRef?.textView.text = (barRef?.textView.text ?? "") + "第二句话也别丢。"
            }
        )
        barRef = bar
        let barVC = UIViewController()
        bar.translatesAutoresizingMaskIntoConstraints = false
        barVC.view.addSubview(bar)
        NSLayoutConstraint.activate([
            bar.leadingAnchor.constraint(equalTo: barVC.view.leadingAnchor, constant: 16),
            bar.trailingAnchor.constraint(equalTo: barVC.view.trailingAnchor, constant: -16),
            bar.bottomAnchor.constraint(equalTo: barVC.view.safeAreaLayoutGuide.bottomAnchor, constant: -8),
        ])
        window.rootViewController = barVC
        window.makeKeyAndVisible()
        barVC.view.layoutIfNeeded()

        XCTAssertTrue(bar.textView.becomeFirstResponder())
        bar.textView.insertText("第一句话。")
        XCTAssertEqual(store.draft, "第一句话。")

        let sendButton = try XCTUnwrap(
            Self.findAllSubviews(ofType: UIButton.self, in: bar).first {
                $0.accessibilityIdentifier == "assistant.send"
            }
        )
        sendButton.sendActions(for: .touchUpInside)

        XCTAssertEqual(store.tasks.last?.input, "第一句话。")
        XCTAssertEqual(bar.textView.text, "第二句话也别丢。", "Late-arriving trailing text during send must be preserved in composer")
        XCTAssertEqual(store.draft, "第二句话也别丢。", "Preserved trailing text must sync back into store.draft")
        store.background()
    }

    func testDockedKeyboardDecouplesContentHostResizeAndImportsImageFromFileURL() async throws {
        let (window, origRoot) = try activeWindow()
        defer { window.rootViewController = origRoot }

        let controller = NativeComposerController()
        let bridge = ComposerHostBridge()
        var reportedInsets: [CGFloat] = []
        bridge.onBottomInsetChange = { inset in reportedInsets.append(inset) }

        let dockVC = ChatKeyboardDockedViewController(
            store: nil,
            composerController: controller,
            bridge: bridge,
            content: Color.clear.frame(maxWidth: .infinity, maxHeight: .infinity)
        )
        window.rootViewController = dockVC
        window.makeKeyAndVisible()
        dockVC.view.layoutIfNeeded()

        let contentView = try XCTUnwrap(dockVC.children.first?.view)
        let baselineContentSize = contentView.bounds.size
        let baselineComposerMaxY = dockVC.composerBar.frame.maxY
        XCTAssertGreaterThan(baselineContentSize.height, 200)

        XCTAssertTrue(dockVC.composerBar.textView.becomeFirstResponder())
        let bounds = window.bounds
        let postFrame = { (name: Notification.Name, height: CGFloat) in
            let end = CGRect(x: 0, y: bounds.maxY - height, width: bounds.width, height: height)
            NotificationCenter.default.post(
                name: name,
                object: nil,
                userInfo: [
                    UIResponder.keyboardFrameEndUserInfoKey: NSValue(cgRect: end),
                    UIResponder.keyboardAnimationDurationUserInfoKey: 0.0,
                    UIResponder.keyboardAnimationCurveUserInfoKey: UInt(7),
                ]
            )
        }

        // WeType 75pt cold-boot dock bar: must NOT resize contentHost and must NOT emit bottom-inset JS IPC.
        postFrame(UIResponder.keyboardWillShowNotification, 75)
        dockVC.view.layoutIfNeeded()
        XCTAssertEqual(contentView.bounds.size.height, baselineContentSize.height, accuracy: 0.5, "contentHost must never resize during 75pt WeType dock")
        try await Task.sleep(for: .milliseconds(210))
        XCTAssertTrue(reportedInsets.isEmpty, "75pt WeType dock must hold bottom-inset JS IPC: \(reportedInsets)")

        // WeType full expand + IME panel switch (361 -> 320 -> 361): composerBar moves, contentHost NEVER resizes,
        // and rapid panel changes coalesce into a single settled bottom inset.
        postFrame(UIResponder.keyboardWillChangeFrameNotification, 361)
        dockVC.view.layoutIfNeeded()
        XCTAssertEqual(contentView.bounds.size.height, baselineContentSize.height, accuracy: 0.5, "contentHost must stay fixed height at 361pt keyboard")
        XCTAssertLessThan(dockVC.composerBar.frame.maxY, baselineComposerMaxY - 120, "composerBar must lift above 361pt keyboard")

        postFrame(UIResponder.keyboardWillChangeFrameNotification, 320)
        dockVC.view.layoutIfNeeded()
        postFrame(UIResponder.keyboardWillChangeFrameNotification, 361)
        dockVC.view.layoutIfNeeded()
        XCTAssertEqual(contentView.bounds.size.height, baselineContentSize.height, accuracy: 0.5, "contentHost must stay fixed height across 361 -> 320 -> 361 IME panel changes")

        try await Task.sleep(for: .milliseconds(240))
        XCTAssertEqual(reportedInsets.count, 1, "Rapid 361 -> 320 -> 361 transitions should coalesce into one settled bottom inset: \(reportedInsets)")
        XCTAssertGreaterThan(reportedInsets.last ?? 0, 120)

        // Hide resets composerBar and bottom inset cleanly while contentHost remains fixed.
        NotificationCenter.default.post(
            name: UIResponder.keyboardWillHideNotification,
            object: nil,
            userInfo: [UIResponder.keyboardAnimationDurationUserInfoKey: 0.0]
        )
        dockVC.view.layoutIfNeeded()
        XCTAssertEqual(contentView.bounds.size.height, baselineContentSize.height, accuracy: 0.5)
        XCTAssertEqual(reportedInsets.last ?? -1, 0, accuracy: 0.5)
        dockVC.composerBar.textView.resignFirstResponder()

        // Verify lossless file URL image importer preserves original bytes and generates a 320px thumbnail preview.
        let renderer = UIGraphicsImageRenderer(size: CGSize(width: 640, height: 480))
        let imgData = renderer.jpegData(withCompressionQuality: 0.85) { ctx in
            UIColor.systemTeal.setFill()
            ctx.fill(CGRect(x: 0, y: 0, width: 640, height: 480))
        }
        let tempFile = FileManager.default.temporaryDirectory.appendingPathComponent("\(UUID().uuidString).jpg")
        try imgData.write(to: tempFile)
        defer { try? FileManager.default.removeItem(at: tempFile) }

        let imported = try ClientAttachmentImporter.image(at: tempFile, name: "sample.jpg")
        XCTAssertEqual(imported.kind, .image)
        XCTAssertEqual(imported.mediaType, "image/jpeg")
        XCTAssertEqual(imported.data, imgData)
        XCTAssertNotNil(imported.preview)
        XCTAssertLessThanOrEqual(imported.preview?.count ?? .max, 64_000)

        // Verify exotic image fallback transcoding updates the file extension to match the transcoded mediaType.
        if let cgImage = UIImage(data: imgData)?.cgImage {
            let tiffData = NSMutableData()
            if let dest = CGImageDestinationCreateWithData(tiffData, UTType.tiff.identifier as CFString, 1, nil) {
                CGImageDestinationAddImage(dest, cgImage, nil)
                XCTAssertTrue(CGImageDestinationFinalize(dest))
                let transcoded = try ClientAttachmentImporter.image(tiffData as Data, name: "scan.tiff")
                XCTAssertEqual(transcoded.kind, .image)
                XCTAssertTrue(["image/jpeg", "image/png"].contains(transcoded.mediaType))
                let expectedExt = transcoded.mediaType == "image/png" ? "png" : "jpg"
                XCTAssertEqual(transcoded.name, "scan.\(expectedExt)")
            }
        }
    }

    func testPhoneSourcesSyncCoalescesPerKindChangesAndSkipsUnchangedDigestUploads() async throws {
        @MainActor final class FakeSourcesReader: PhoneSourcesReading {
            var onChange: (() -> Void)?
            var onKindsChanged: ((Set<PhoneSourceKind>) -> Void)?
            var readCounts: [PhoneSourceKind: Int] = [:]
            var recordsByKind: [PhoneSourceKind: [PhoneSourceSnapshot.Record]] = [
                .calendar: [.init(id: "cal-1", title: "Standup", sourceName: "Work", start: 1000, end: 2000)],
                .visits: [.init(id: "vis-1", title: "Home", sourceName: "CoreLocation visits", start: 500, end: 900)],
            ]
            func authorization(_ kind: PhoneSourceKind) -> String { "enabled" }
            func authorize(_ kind: PhoneSourceKind) async throws {}
            func setVisitsEnabled(_ enabled: Bool) throws {}
            func requestBackgroundVisits() {}
            func read(_ kind: PhoneSourceKind, from: Date, to: Date) async throws -> [PhoneSourceSnapshot.Record] {
                readCounts[kind, default: 0] += 1
                return recordsByKind[kind] ?? []
            }
        }

        actor CountingSourcesTransport: AgentTransport {
            nonisolated let requiresExclusiveRouting = true
            var uploadedKinds: [PhoneSourceKind] = []
            func open(_ request: URLRequest) async throws -> AgentByteStream? {
                let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
                let snapshot = try decoder.decode(PhoneSourceSnapshot.self, from: request.httpBody ?? Data())
                uploadedKinds.append(snapshot.kind)
                let receipt = try JSONSerialization.data(withJSONObject: [
                    "device_id": snapshot.deviceId,
                    "kind": snapshot.kind.rawValue,
                    "revision": snapshot.revision
                ])
                return AgentByteStream(status: 200, contentType: "application/json", chunks: AsyncThrowingStream {
                    $0.yield(receipt); $0.finish()
                })
            }
            func uploads() -> [PhoneSourceKind] { uploadedKinds }
        }

        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("sources-coalesce-\(UUID())")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let reader = FakeSourcesReader()
        let transport = CountingSourcesTransport()
        let connection = AgentConnection(
            workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
            baseURL: URL(string: "http://127.0.0.1:8765")!,
            dataURL: URL(string: "http://127.0.0.1:8765/context")!
        )
        let sync = try PhoneSourcesSync(
            directory: dir, deviceID: UUID(), connection: connection,
            key: "fixture", transport: transport, reader: reader
        )
        await sync.enable(.calendar)
        await sync.enable(.visits)
        let initialUploads = await transport.uploads()
        XCTAssertEqual(initialUploads, [.calendar, .visits])

        // skipIfUnchanged: true must skip redundant POST when snapshot content digest is identical.
        await sync.refresh(.calendar, skipIfUnchanged: true)
        let afterUnchanged = await transport.uploads()
        XCTAssertEqual(afterUnchanged.count, 2, "Unchanged snapshot must not redundantly POST /phone-sources")

        // Mutating calendar content must trigger an upload even with skipIfUnchanged: true.
        reader.recordsByKind[.calendar] = [.init(id: "cal-2", title: "Review", sourceName: "Work", start: 3000, end: 4000)]
        await sync.refresh(.calendar, skipIfUnchanged: true)
        let afterChanged = await transport.uploads()
        XCTAssertEqual(afterChanged, [.calendar, .visits, .calendar])

        // Coalesced per-kind change storm: 5 rapid calendar notifications must ONLY refresh .calendar
        // once (never .visits), and skip upload when content didn't change.
        sync.foreground()
        defer { sync.background() }
        let visitsReadsBefore = reader.readCounts[.visits, default: 0]
        let calReadsBefore = reader.readCounts[.calendar, default: 0]
        for _ in 0..<5 {
            reader.onKindsChanged?([.calendar])
        }
        try await Task.sleep(for: .milliseconds(1900))
        XCTAssertEqual(reader.readCounts[.visits, default: 0], visitsReadsBefore, "Calendar notification must never trigger a .visits read")
        XCTAssertEqual(reader.readCounts[.calendar, default: 0], calReadsBefore + 1, "5 rapid calendar notifications must coalesce into 1 read")
        let uploadsAfterStorm = await transport.uploads()
        XCTAssertEqual(uploadsAfterStorm.count, 3, "Coalesced no-op read must not upload unchanged calendar data")
    }

    func testPhoneHealthSyncSkipsUnchangedNormalizedSnapshotUploads() async throws {
        @MainActor final class FakeHealthReader: PhoneHealthReading {
            var available: Bool { true }
            var stepsValue: Double = 4200
            func authorize() async throws {}
            func read(now: Date, start: Date, calendar: Calendar) async throws -> [HealthSnapshot.Observation] {
                let dayStart = calendar.startOfDay(for: now)
                return [
                    .init(metric: "steps", unit: "count", value: stepsValue, start: dayStart, end: now,
                          sourceName: "Apple Health · 每日合计", sourceBundle: "com.apple.Health")
                ]
            }
        }

        actor CountingHealthTransport: AgentTransport {
            nonisolated let requiresExclusiveRouting = true
            var count = 0
            func open(_ request: URLRequest) async throws -> AgentByteStream? {
                count += 1
                let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
                let snapshot = try decoder.decode(HealthSnapshot.self, from: request.httpBody ?? Data())
                let receipt = try JSONSerialization.data(withJSONObject: [
                    "device_id": snapshot.deviceId,
                    "revision": snapshot.revision
                ])
                return AgentByteStream(status: 200, contentType: "application/json", chunks: AsyncThrowingStream {
                    $0.yield(receipt); $0.finish()
                })
            }
            func uploads() -> Int { count }
        }

        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("health-digest-\(UUID())")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let reader = FakeHealthReader()
        let transport = CountingHealthTransport()
        let connection = AgentConnection(
            workspaceID: UUID(), assistantID: UUID(), instanceID: UUID(),
            baseURL: URL(string: "http://127.0.0.1:8765")!,
            dataURL: URL(string: "http://127.0.0.1:8765/context")!
        )
        let sync = try PhoneHealthSync(
            directory: dir, deviceID: UUID(), connection: connection,
            key: "fixture", transport: transport, reader: reader
        )
        await sync.enable()
        let count1 = await transport.uploads()
        XCTAssertEqual(count1, 1)

        // Even as `now` advances (changing daily bucket `end`), identical step value must skip upload.
        try await Task.sleep(for: .milliseconds(50))
        await sync.refresh(skipIfUnchanged: true)
        let count2 = await transport.uploads()
        XCTAssertEqual(count2, 1, "Unchanged normalized health snapshot must not redundantly POST /context/v1/health")

        // When steps increase, skipIfUnchanged: true must upload the updated snapshot.
        reader.stepsValue = 4500
        await sync.refresh(skipIfUnchanged: true)
        let count3 = await transport.uploads()
        XCTAssertEqual(count3, 2, "Changed health metric must upload immediately")
    }

    func testComposerUITextViewDisablesSpellCheckAndInlinePredictionForFastCJKBackspace() {
        let tv = ComposerUITextView(frame: CGRect(x: 0, y: 0, width: 260, height: 44), textContainer: nil)
        XCTAssertNil(tv.textLayoutManager, "ComposerUITextView must keep TextKit 1 (NSLayoutManager)")
        XCTAssertEqual(tv.autocorrectionType, .default)
        XCTAssertEqual(tv.spellCheckingType, .no)
        if #available(iOS 17.0, *) {
            XCTAssertEqual(tv.inlinePredictionType, .no)
        }
        XCTAssertEqual(tv.fittedBoxHeight(forWidth: 260), tv.minBoxHeight)
    }

    private func switchTabs(
        _ sequence: [Int],
        tbc: UITabBarController,
        tabBar: UITabBar,
        window: UIWindow,
        probe: MainThreadFrameProbe?,
        onSettled: ((Int) -> Void)? = nil
    ) async {
        let rawControls = Self.findControls(in: tabBar).sorted { $0.convert($0.bounds, to: window).minX < $1.convert($1.bounds, to: window).minX }
        var slotControls: [UIControl] = []
        for ctrl in rawControls where ctrl.isUserInteractionEnabled && !ctrl.isHidden && ctrl.alpha > 0.01 {
            let frame = ctrl.convert(ctrl.bounds, to: window)
            guard frame.width > 12, frame.height > 12 else { continue }
            if let last = slotControls.last, abs(last.convert(last.bounds, to: window).midX - frame.midX) < 12 {
                continue
            }
            slotControls.append(ctrl)
        }
        probe?.start()
        for target in sequence {
            if #available(iOS 18.0, *), target < tbc.tabs.count {
                tbc.selectedTab = tbc.tabs[target]
            }
            if target < slotControls.count {
                slotControls[target].sendActions(for: .touchUpInside)
            }
            try? await Task.sleep(for: .milliseconds(220))
            onSettled?(target)
        }
    }

    private static func findControls(in root: UIView) -> [UIControl] {
        findAllSubviews(ofType: UIControl.self, in: root)
    }

    private static func findAllSubviews<T: UIView>(ofType type: T.Type, in root: UIView) -> [T] {
        var found: [T] = []
        if let v = root as? T { found.append(v) }
        for child in root.subviews { found.append(contentsOf: findAllSubviews(ofType: type, in: child)) }
        return found
    }

    private func findViewController<T: UIViewController>(ofType type: T.Type, in root: UIViewController) -> T? {
        if let match = root as? T { return match }
        for child in root.children {
            if let found = findViewController(ofType: type, in: child) { return found }
        }
        if let presented = root.presentedViewController {
            if let found = findViewController(ofType: type, in: presented) { return found }
        }
        return nil
    }
}
